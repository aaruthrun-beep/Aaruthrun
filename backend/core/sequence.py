"""Sequence step executor supporting all bearing cell recipe actions and timeout policies."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import time
from typing import TYPE_CHECKING, Any

from backend.core.recipes import RecipeStep, extract_move_deltas, extract_move_targets
from backend.drivers.base import ControllerError

if TYPE_CHECKING:
    from backend.core.state_machine import MachineEngine


MOVE_MARGIN_S = 3.0
"""Extra time for acceleration, command latency and the idle poll."""

SERVO_MIN_TIMEOUT_S = 6.0
# Relay/PWM/valve steps go through a controller queue + bridge round-trip;
# a 0.1 s step timeout cancels them mid-send. Never let them be that short.
OUTPUT_MIN_TIMEOUT_S = 3.0
"""A servo step can send two M280 commands, each with a 5 s limit."""


class StepFailure(RuntimeError):
    """Structured step failure mapped to an alarm code."""

    def __init__(self, alarm_code: str, message: str) -> None:
        super().__init__(message)
        self.alarm_code = alarm_code
        self.message = message


class SequenceExecutor:
    """Executes individual RecipeStep items against logical axes, I/O, and vision."""

    def __init__(self, engine: MachineEngine) -> None:
        self.engine = engine

    async def execute_step(self, step: RecipeStep) -> None:
        policy, max_retries = step.parse_on_timeout()
        limit_s = self._effective_timeout(step)
        attempts = 0

        while True:
            attempts += 1
            try:
                await asyncio.wait_for(self._run_action(step), timeout=limit_s)
                return
            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError, StepFailure, ControllerError) as exc:
                alarm_code = self._classify_alarm(step, exc)
                detail = str(exc) or f"Step {step.id} ({step.name}) timed out after {limit_s}s"

                if policy == "retry" and attempts <= max_retries:
                    self.engine.logger.log_event(
                        "WARN",
                        "sequence",
                        "STEP_RETRY",
                        f"Retrying step {step.id} ({step.name}) attempt {attempts}/{max_retries}: {detail}",
                    )
                    await asyncio.sleep(0.1)
                    continue

                if policy == "skip":
                    self.engine.logger.log_event(
                        "WARN",
                        "sequence",
                        "STEP_SKIPPED",
                        f"Skipped step {step.id} ({step.name}) on timeout/error: {detail}",
                    )
                    return

                raise StepFailure(alarm_code, detail) from exc

    def _effective_timeout(self, step: RecipeStep) -> float:
        """Never let the step limit be shorter than the motion it asks for."""
        limit_s = float(step.timeout)
        if step.action == "move":
            floor = self._move_timeout(step.params)
        elif step.action == "counter" and step.params.get("return_axis"):
            floor = self._move_timeout(
                {
                    "axis": str(step.params["return_axis"]),
                    "to": float(step.params.get("return_to", 0.0)),
                    "feed": float(step.params.get("return_feed", 6000.0)),
                }
            )
        elif step.action == "servo":
            floor = SERVO_MIN_TIMEOUT_S
        elif step.action in ("valve", "relay", "pwm"):
            floor = OUTPUT_MIN_TIMEOUT_S
        else:
            return limit_s

        if floor > limit_s:
            self.engine.logger.log_event(
                "INFO",
                "sequence",
                "STEP_TIMEOUT_FLOOR",
                f"Step {step.id} ({step.name}): timeout raised from {limit_s}s "
                f"to {round(floor, 2)}s to cover the action",
            )
            return floor
        return limit_s

    def _move_timeout(self, params: dict[str, Any]) -> float:
        targets = extract_move_targets(params)
        deltas = extract_move_deltas(params)
        feed = float(params.get("feed", 3000.0))
        travel_s = 0.0
        distances = {ax: abs(t - float(self.engine.axes_state.get(ax, {}).get("pos") or 0.0))
                     for ax, t in targets.items()}
        for ax, d in deltas.items():
            distances[ax] = max(distances.get(ax, 0.0), abs(d))
        for ax_name, distance in distances.items():
            ax_cfg = self.engine.cfg.axes.get(ax_name)
            if ax_cfg is None:
                continue
            axis_feed = max(
                ax_cfg.speed_limits.min_feed,
                min(ax_cfg.speed_limits.max_feed, feed),
            )
            # Trapezoid upper bound: cruise time plus one full ramp to feed.
            # Ignoring accel underestimated slow-ramp axes (8 mm/s² needs
            # ~5 s just to reach speed) and faulted moves mid-travel.
            accel = float(getattr(ax_cfg, "accel", 1000.0) or 1000.0)
            ramp_s = (axis_feed / 60.0) / accel if accel > 0 else 0.0
            travel_s = max(travel_s, distance / axis_feed * 60.0 + ramp_s)
        return travel_s + MOVE_MARGIN_S

    def _classify_alarm(self, step: RecipeStep, exc: BaseException) -> str:
        if isinstance(exc, StepFailure):
            return exc.alarm_code
        if step.action in ("move", "home"):
            return "MOVE_TIMEOUT"
        if step.action == "wait_input":
            return "SENSOR_TIMEOUT"
        if step.action == "vision_inspect":
            return "VISION_TIMEOUT"
        if step.action in ("valve", "relay") and step.params.get("confirm_input"):
            return "SENSOR_TIMEOUT"
        return "MOVE_TIMEOUT"

    async def _wait_while_paused(self) -> None:
        while self.engine.is_paused():
            await asyncio.sleep(0.05)

    async def _run_action(self, step: RecipeStep) -> None:
        await self._wait_while_paused()
        p = step.params

        if step.action == "move":
            targets = extract_move_targets(p)
            deltas = extract_move_deltas(p)
            if deltas:
                # Relative move: resolve against the live position when the
                # step runs, so a program can step by an amount rather than to
                # a fixed point.
                for ax_name, delta in deltas.items():
                    current = float(self.engine.axes_state.get(ax_name, {}).get("pos") or 0.0)
                    targets[ax_name] = current + delta
            feed = float(p.get("feed", 3000.0))
            await self.engine.move_logical_axes(targets, feed, wait=True)

        elif step.action == "home":
            axes = p.get("axes")
            if isinstance(p.get("axis"), str):
                axes = [p["axis"]]
            await self.engine.home_axes(axes)

        elif step.action == "delay":
            secs = float(p.get("seconds", p.get("duration_s", 0.2)))
            await self._interruptible_sleep(secs)

        elif step.action == "wait_input":
            in_name = str(p["input"])
            expected = bool(p.get("state", True))
            while True:
                await self._wait_while_paused()
                inputs = await self.engine.io.refresh_inputs()
                if inputs.get(in_name) == expected:
                    return
                await asyncio.sleep(0.04)

        elif step.action in ("valve", "relay"):
            out_name = str(p["output"])
            raw_state = p.get("state", True)
            confirm_in = p.get("confirm_input")
            confirm_timeout = float(p.get("confirm_timeout_s", step.timeout))
            # Optional PWM level (0-100 %) for pwm/mosfet outputs: drives the
            # channel proportionally instead of plain on/off.
            level = p.get("level")

            if str(raw_state).lower() == "pulse":
                dur = float(p.get("duration_s", 0.3))
                if level is not None:
                    await self.engine.io.set_pwm_level(out_name, int(float(level)))
                else:
                    await self.engine.io.set_output(out_name, True)
                try:
                    if confirm_in:
                        await self._wait_for_confirmation(str(confirm_in), confirm_timeout, out_name)
                    else:
                        await self._interruptible_sleep(dur)
                finally:
                    if level is not None:
                        await self.engine.io.set_pwm_level(out_name, 0)
                    else:
                        await self.engine.io.set_output(out_name, False)
                    await self._interruptible_sleep(0.08)
            else:
                target_state = bool(raw_state)
                if level is not None:
                    await self.engine.io.set_pwm_level(out_name, int(float(level)))
                else:
                    await self.engine.io.set_output(out_name, target_state)
                if confirm_in:
                    await self._wait_for_confirmation(str(confirm_in), confirm_timeout, out_name)
                dwell = float(p.get("dwell_s", 0.1))
                if dwell > 0:
                    await self._interruptible_sleep(dwell)

        elif step.action == "pwm":
            out_name = str(p["output"])
            await self.engine.io.set_pwm_level(out_name, int(float(p.get("level", 100))))
            dwell = float(p.get("dwell_s", 0.1))
            if dwell > 0:
                await self._interruptible_sleep(dwell)

        elif step.action == "servo":
            out_name = str(p.get("output", "servo_ball_gate"))
            angle = int(p.get("angle", 95))
            await self.engine.io.set_servo_angle(out_name, angle)
            dwell = float(p.get("dwell_s", p.get("settle_s", 0.2)))
            await self._interruptible_sleep(dwell)
            if "return_angle" in p and p["return_angle"] is not None:
                await self.engine.io.set_servo_angle(out_name, int(p["return_angle"]))
                await self._interruptible_sleep(float(p.get("settle_s", 0.15)))

        elif step.action == "vision_inspect":
            led_out = str(p.get("led_output", self.engine.cfg.vision.led_output))
            settle_s = float(p.get("settle_s", self.engine.cfg.vision.led_settle_ms / 1000.0))
            if led_out and led_out in self.engine.cfg.outputs:
                await self.engine.io.set_output(led_out, True)
            try:
                await self._interruptible_sleep(settle_s)
                await self.engine.run_vision_inspection(from_cycle=True)
            finally:
                if led_out and led_out in self.engine.cfg.outputs:
                    with suppress(Exception):
                        await self.engine.io.set_output(led_out, False)

        elif step.action == "divert":
            verdict = self.engine.last_vision_verdict or "FAIL"
            dwell = float(p.get("dwell_s", 0.3))
            pass_out = p.get("pass_output")
            fail_out = p.get("fail_output")
            if pass_out and fail_out:
                # Two separate cylinders: keep both retracted, then extend only the one for this verdict.
                for name in (str(pass_out), str(fail_out)):
                    await self.engine.io.set_output(name, False)
                chosen = str(pass_out) if verdict == "PASS" else str(fail_out)
                await self.engine.io.set_output(chosen, True)
                try:
                    await self._interruptible_sleep(dwell)
                finally:
                    await self.engine.io.set_output(chosen, False)
                    await self._interruptible_sleep(0.08)
            else:
                out_name = str(p.get("output", "valve_diverter"))
                pass_state = bool(p.get("pass_state", False))
                fail_state = bool(p.get("fail_state", True))
                target_state = pass_state if verdict == "PASS" else fail_state
                await self.engine.io.set_output(out_name, target_state)
                await self._interruptible_sleep(dwell)
                # Return diverter back to neutral pass position after dwell
                if target_state != pass_state:
                    await self.engine.io.set_output(out_name, pass_state)

        elif step.action == "counter":
            return_axis = p.get("return_axis")
            if return_axis:
                to_val = float(p.get("return_to", 0.0))
                feed = float(p.get("return_feed", 6000.0))
                await self.engine.move_logical_axes({str(return_axis): to_val}, feed, wait=True)
            self.engine.record_completed_cycle()

    async def _wait_for_confirmation(self, input_name: str, timeout_s: float, output_name: str) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            await self._wait_while_paused()
            inputs = await self.engine.io.refresh_inputs()
            if inputs.get(input_name, False):
                return
            await asyncio.sleep(0.03)
        raise StepFailure("SENSOR_TIMEOUT", f"Output '{output_name}' was not confirmed by '{input_name}' within {timeout_s}s")

    async def _interruptible_sleep(self, duration_s: float) -> None:
        remaining = max(0.0, duration_s)
        while remaining > 0.0:
            await self._wait_while_paused()
            chunk = min(0.05, remaining)
            await asyncio.sleep(chunk)
            remaining -= chunk
