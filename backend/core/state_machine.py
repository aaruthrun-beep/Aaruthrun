"""Explicit machine state machine, continuous cycle loop, motion safety, and telemetry builder."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import os
from enum import Enum
import time
from typing import Any, Awaitable, Callable

from backend.core.alarms import ActiveAlarm, AlarmManager
from backend.core.config import ConfigManager, MachineConfig
from backend.core.logger import ProductionLogger, SerialLogBuffer
from backend.core.recipes import Recipe, RecipeManager
from backend.core.sequence import SequenceExecutor, StepFailure
from backend.drivers.base import REPLY_SILENCE_LIMIT_S, ConnState, Controller
from backend.drivers.disabled import DisabledController
from backend.drivers.grbl import GrblController
from backend.drivers.io_mock import IOControllerBridge
from backend.drivers.marlin import MarlinController
from backend.drivers.sim.grbl_sim import SimGrblController
from backend.drivers.sim.marlin_sim import SimMarlinController
from backend.drivers.sim.vision_sim import SimVisionSource
from backend.drivers.vision import MjpegVisionSource
from backend.vision.pipeline import VisionPipeline


class MachineState(str, Enum):
    BOOT = "BOOT"
    HOMING_REQUIRED = "HOMING_REQUIRED"
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    CYCLE_PAUSE = "CYCLE_PAUSE"
    ALARM = "ALARM"
    ESTOP = "ESTOP"
    MANUAL = "MANUAL"


# Explicit state transition table — illegal transitions are rejected cleanly.
ALLOWED_TRANSITIONS: dict[MachineState, set[MachineState]] = {
    MachineState.BOOT: {MachineState.HOMING_REQUIRED, MachineState.ALARM, MachineState.ESTOP},
    MachineState.HOMING_REQUIRED: {
        MachineState.IDLE,
        MachineState.MANUAL,
        MachineState.ALARM,
        MachineState.ESTOP,
    },
    MachineState.IDLE: {
        MachineState.RUNNING,
        MachineState.MANUAL,
        MachineState.HOMING_REQUIRED,
        MachineState.ALARM,
        MachineState.ESTOP,
    },
    MachineState.RUNNING: {
        MachineState.PAUSED,
        MachineState.CYCLE_PAUSE,
        MachineState.IDLE,
        MachineState.HOMING_REQUIRED,
        MachineState.ALARM,
        MachineState.ESTOP,
    },
    MachineState.PAUSED: {
        MachineState.RUNNING,
        MachineState.CYCLE_PAUSE,
        MachineState.IDLE,
        MachineState.HOMING_REQUIRED,
        MachineState.ALARM,
        MachineState.ESTOP,
    },
    MachineState.CYCLE_PAUSE: {
        MachineState.RUNNING,
        MachineState.PAUSED,
        MachineState.IDLE,
        MachineState.HOMING_REQUIRED,
        MachineState.ALARM,
        MachineState.ESTOP,
    },
    MachineState.ALARM: {
        MachineState.HOMING_REQUIRED,
        MachineState.IDLE,
        MachineState.ESTOP,
    },
    MachineState.ESTOP: {
        MachineState.HOMING_REQUIRED,
        MachineState.ALARM,
    },
    MachineState.MANUAL: {
        MachineState.IDLE,
        MachineState.HOMING_REQUIRED,
        MachineState.ALARM,
        MachineState.ESTOP,
    },
}


class IllegalTransitionError(RuntimeError):
    """Raised when an operator command violates machine state or interlock rules."""


class CommandRejectedError(RuntimeError):
    """Raised when a command violates safety interlocks, limits, or access mode."""


class MachineEngine:
    """Top-level orchestrator owning drivers, state machine, cycle loop, and telemetry."""

    def __init__(
        self,
        config_mgr: ConfigManager,
        recipe_mgr: RecipeManager,
        *,
        sim_speed_multiplier: float = 1.0,
    ) -> None:
        self.config_mgr = config_mgr
        self.recipe_mgr = recipe_mgr
        self.cfg: MachineConfig = config_mgr.config
        # Simulation is removed from the HMI: it always drives the real machine.
        # A leftover `mode: sim` in the config, or MODE=sim, no longer turns the
        # simulated drivers on. Only the automated tests set JANATICS_ALLOW_SIM=1,
        # so they can run with no hardware on the bench.
        self.sim_mode: bool = os.environ.get("JANATICS_ALLOW_SIM", "0") == "1"
        self.sim_speed_multiplier = sim_speed_multiplier

        db_path = config_mgr.resolve_path(self.cfg.logging.sqlite_path)
        images_dir = config_mgr.resolve_path(self.cfg.logging.images_dir)
        serial_dir = config_mgr.resolve_path(self.cfg.logging.serial_log_dir)

        self.logger = ProductionLogger(
            db_path=db_path,
            images_dir=images_dir,
            max_events=self.cfg.logging.max_db_events,
            max_saved_images=self.cfg.logging.max_saved_images,
        )
        self.marlin_log = SerialLogBuffer(
            "marlin",
            serial_dir,
            max_bytes=self.cfg.logging.serial_log_max_bytes,
            backup_count=self.cfg.logging.serial_log_backups,
        )
        self.grbl_log = SerialLogBuffer(
            "grbl",
            serial_dir,
            max_bytes=self.cfg.logging.serial_log_max_bytes,
            backup_count=self.cfg.logging.serial_log_backups,
        )
        self.uno_q_log = SerialLogBuffer(
            "uno_q",
            serial_dir,
            max_bytes=self.cfg.logging.serial_log_max_bytes,
            backup_count=self.cfg.logging.serial_log_backups,
        )

        self._event_listeners: list[Callable[[dict[str, Any]], Awaitable[None] | None]] = []

        if self.sim_mode:
            self.marlin: Controller = SimMarlinController(
                self.marlin_log, speed_multiplier=sim_speed_multiplier
            )
            self.grbl: Controller = SimGrblController(
                self.grbl_log, speed_multiplier=sim_speed_multiplier
            )
            self.uno_q: Controller = self.grbl
            self.vision_src: SimVisionSource | MjpegVisionSource = SimVisionSource(self.cfg.vision)
        else:
            if self.cfg.controllers.marlin.enabled:
                self.marlin = MarlinController(self.cfg.controllers.marlin, self.marlin_log)
            else:
                self.marlin = DisabledController(
                    "marlin", "Marlin controller disabled in machine.yaml"
                )
            if self.cfg.controllers.grbl.enabled:
                self.grbl = GrblController(self.cfg.controllers.grbl, self.grbl_log)
            else:
                self.grbl = DisabledController(
                    "grbl", "GRBL controller disabled in machine.yaml"
                )
            if self.cfg.controllers.uno_q.enabled:
                self.uno_q = GrblController(
                    self.cfg.controllers.uno_q, self.uno_q_log, name="uno_q"
                )
            else:
                self.uno_q = DisabledController(
                    "uno_q", "UNO Q relay bridge disabled in machine.yaml"
                )
            self.vision_src = MjpegVisionSource(self.cfg.vision)

        self.marlin.set_callbacks(
            on_disconnect=self._on_controller_disconnect,
            on_fault=self._on_controller_fault,
        )
        self.grbl.set_callbacks(
            on_disconnect=self._on_controller_disconnect,
            on_fault=self._on_controller_fault,
        )

        self.io = IOControllerBridge(
            self.cfg, self.marlin, self.grbl, self.uno_q, sim_mode=self.sim_mode
        )
        self.vision_pipeline = VisionPipeline()
        self.executor = SequenceExecutor(self)
        self.alarm_mgr = AlarmManager(on_alarm_event=self._on_alarm_event)

        self.state: MachineState = MachineState.BOOT
        self.mode_label: str = "AUTO"
        self.last_error: str | None = None
        self.active_recipe: Recipe = self._load_initial_recipe()

        self.axes_state: dict[str, dict[str, Any]] = {
            name: {"pos": 0.0, "state": "idle", "homed": False}
            for name in self.cfg.axes
        }
        self._motion_in_flight: bool = False
        self._position_confidence_lost: bool = True
        self._last_alarm_raise_ts: dict[str, float] = {}
        self._disconnect_watchers: set[str] = set()
        self._auto_clear_since: float = 0.0

        # Cycle & batch progress
        self.current_step_id: int | None = None
        self.current_step_name: str = ""
        self.current_subsystem: str = ""
        self.completed_step_ids: list[int] = []
        self.step_started_ts: float | None = None
        self.step_elapsed_map: dict[int, float] = {}
        self.cycle_num: int = 0
        self.pause_remaining_s: float = 0.0
        self.pause_total_s: float = 0.0
        self._skip_cycle_pause: bool = False
        self._cycle_started_ts: float = 0.0

        # Session-scoped counters & vision telemetry (never show old sim totals on fresh boot)
        self._session_start_ts: float = time.time()
        self._stats_since_ts: float | None = self._session_start_ts
        self.counts: dict[str, Any] = {
            "total": 0,
            "accept": 0,
            "reject": 0,
            "avg_cycle_time_s": 0.0,
            "last_cycle_time_s": 0.0,
        }
        self.last_vision_verdict: str | None = None
        self.last_vision_image: str | None = None
        self.last_vision_checks: list[dict[str, Any]] = []
        self.last_vision_ts: float | None = None
        self.last_vision_debug_line: str = ""
        self.last_vision_metrics: dict[str, Any] = {}
        self._sample_frame: Any = None
        self._sample_seq: int = 0
        all_stats = self.logger.get_production_stats()
        self._inspection_seq: int = int(all_stats.get("total", 0))

        self._cycle_task: asyncio.Task[None] | None = None
        self._monitor_task: asyncio.Task[None] | None = None
        self._running_stop_flag = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._led_mode: int | None = None
        self._led_ts: float = 0.0

    def _on_alarm_event(self, event_type: str, alarm: ActiveAlarm) -> None:
        payload = alarm.to_dict()
        self.logger.log_alarm_event(event_type, payload)
        self._emit_ws_event({"type": "alarm", "event": event_type, "alarm": payload})

    def _reset_step_state(self) -> None:
        self.current_step_id = None
        self.current_step_name = ""
        self.current_subsystem = ""
        self.step_started_ts = None
        self.pause_remaining_s = 0.0
        self.pause_total_s = 0.0

    def _clear_run_progress(self, *, clear_vision: bool = False) -> None:
        self.completed_step_ids = []
        self.step_elapsed_map = {}
        self._reset_step_state()
        if clear_vision:
            self.last_vision_verdict = None
            self.last_vision_image = None
            self.last_vision_checks = []
            self.last_vision_ts = None

    def _load_initial_recipe(self) -> Recipe:
        try:
            return self.recipe_mgr.load(self.cfg.machine.active_recipe, self.cfg)
        except FileNotFoundError:
            fallback = (self.recipe_mgr.list_recipes() or ["default"])[0]
            self.last_error = f"Program '{self.cfg.machine.active_recipe}' missing; loaded '{fallback}'"
            self.logger.log_event("WARN", "recipe", "RECIPE_FALLBACK", self.last_error)
            return self.recipe_mgr.load(fallback, cfg=None)
        except Exception as exc:
            self.last_error = f"Recipe '{self.cfg.machine.active_recipe}' invalid: {exc}"
            self.logger.log_event("WARN", "recipe", "RECIPE_INVALID", self.last_error)
            return self.recipe_mgr.load(self.cfg.machine.active_recipe, cfg=None)

    def add_event_listener(self, cb: Callable[[dict[str, Any]], Awaitable[None] | None]) -> None:
        self._event_listeners.append(cb)

    def _emit_ws_event(self, event: dict[str, Any]) -> None:
        for cb in list(self._event_listeners):
            try:
                res = cb(event)
                if asyncio.iscoroutine(res) and self._loop is not None:
                    self._loop.create_task(res)
            except Exception:
                pass

    def _transition(self, target: MachineState, reason: str = "") -> None:
        if target == self.state:
            return
        allowed = ALLOWED_TRANSITIONS.get(self.state, set())
        if target not in allowed:
            raise IllegalTransitionError(
                f"Illegal state transition {self.state.value} -> {target.value}"
                + (f" ({reason})" if reason else "")
            )
        prev = self.state
        self.state = target
        if target == MachineState.MANUAL:
            self.mode_label = "MANUAL"
        elif target in (
            MachineState.IDLE,
            MachineState.RUNNING,
            MachineState.CYCLE_PAUSE,
            MachineState.HOMING_REQUIRED,
        ):
            self.mode_label = "AUTO"
        if target == MachineState.HOMING_REQUIRED:
            self._clear_run_progress(clear_vision=True)
        self.logger.log_event("INFO", "state_machine", "STATE_CHANGE", f"{prev.value} -> {target.value}: {reason}")
        self._emit_ws_event({"type": "state", "from": prev.value, "to": target.value, "reason": reason})

    async def start_engine(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.vision_src.start()
        await asyncio.gather(self.marlin.connect(), self.grbl.connect(), self.uno_q.connect())
        await self.io.refresh_inputs()

        if self.io.inputs.get("estop"):
            self.last_error = "Hardware Emergency Stop is active"
            self.alarm_mgr.raise_alarm("ESTOP_ACTIVE", "Booted with hardware E-stop asserted")
            self._transition(MachineState.ESTOP, "Booted with hardware E-stop asserted")
        else:
            self._transition(MachineState.HOMING_REQUIRED, "Startup complete, homing required")

        self._monitor_task = asyncio.create_task(self._telemetry_monitor_loop(), name="machine-monitor")

    async def shutdown(self) -> None:
        if self._cycle_task and not self._cycle_task.done():
            self._cycle_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._cycle_task
        if self._monitor_task and not self._monitor_task.done():
            self._monitor_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._monitor_task
        self.vision_src.stop()
        await asyncio.gather(self.marlin.close(), self.grbl.close(), self.uno_q.close())
        self.logger.close()

    # A dropped link first gets this long to reconnect on its own (the driver
    # reconnect loop starts as soon as the drop is handled). Only a link that
    # is still down afterwards raises the CONTROLLER_LOST alarm and halts, so
    # a brief stall on a healthy cable no longer flags a disconnect.
    _DISCONNECT_GRACE_S = 6.0

    async def _on_controller_disconnect(self, controller_name: str) -> None:
        if controller_name in self._disconnect_watchers:
            return  # a confirmation is already pending for this link
        self._disconnect_watchers.add(controller_name)
        ctrl = self.marlin if controller_name == "marlin" else self.grbl
        try:
            asyncio.create_task(
                self._confirm_disconnect_later(controller_name, ctrl),
                name=f"disconnect-confirm-{controller_name}",
            )
        except RuntimeError:
            self._disconnect_watchers.discard(controller_name)
            await self._raise_controller_lost(controller_name)

    async def _confirm_disconnect_later(self, controller_name: str, ctrl: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self._DISCONNECT_GRACE_S
            while loop.time() < deadline:
                if ctrl.status == ConnState.READY:
                    self.logger.log_event(
                        "WARN", "fault", "CONTROLLER_RECOVERED",
                        f"{controller_name.upper()} link recovered during reconnect grace",
                    )
                    return
                if getattr(ctrl, "_closing", False):
                    return  # engine shutting down; nothing to alarm about
                await asyncio.sleep(0.5)
            # Still down at the deadline — but a link that is flapping at the
            # bridge (READY between polls) is not lost either. Confirm with
            # the reply-silence clock when the driver exposes one.
            silence_fn = getattr(ctrl, "_silence_s", None)
            recovered = ctrl.status == ConnState.READY or (
                callable(silence_fn)
                and silence_fn(getattr(ctrl, "_ready_since", 0.0)) < REPLY_SILENCE_LIMIT_S
            )
            if not recovered and not getattr(ctrl, "_closing", False):
                await self._raise_controller_lost(controller_name)
        finally:
            self._disconnect_watchers.discard(controller_name)

    async def _raise_controller_lost(self, controller_name: str) -> None:
        msg = f"{controller_name.upper()} serial link lost"
        code = f"CONTROLLER_LOST_{controller_name.upper()}"
        self.mark_position_unverified(msg)
        await self._halt_for_fault(msg, alarm_code=code)

    async def _on_controller_fault(self, fault_code: str, detail: str) -> None:
        msg = f"{fault_code}: {detail}"
        self.mark_position_unverified(msg)
        await self._halt_for_fault(msg, alarm_code=fault_code)

    async def _halt_for_fault(self, reason: str, *, alarm_code: str = "MOVE_TIMEOUT") -> None:
        self.last_error = reason
        # A link that keeps dropping and coming back must not create one alarm
        # per drop, so raise the same code at most once every 20 s.
        if time.time() - self._last_alarm_raise_ts.get(alarm_code, 0.0) >= 20.0:
            self._last_alarm_raise_ts[alarm_code] = time.time()
            self.alarm_mgr.raise_alarm(alarm_code, reason)
        self.logger.log_event("ERROR", "fault", alarm_code, reason)
        # Stop the cycle unless WE are the cycle task: a step fault halts from
        # inside _auto_cycle_loop, and cancelling ourselves aborted this
        # coroutine before the ALARM transition below -- leaving the machine
        # stuck in RUNNING with a dead cycle task and a forever-counting step
        # timer.
        if (
            self._cycle_task
            and not self._cycle_task.done()
            and self._cycle_task is not asyncio.current_task()
        ):
            self._cycle_task.cancel()
        with suppress(Exception):
            await self.marlin.hold()
        with suppress(Exception):
            await self.grbl.hold()
        self._motion_in_flight = False
        self._reset_step_state()
        if self.state not in (MachineState.ESTOP, MachineState.ALARM):
            with suppress(IllegalTransitionError):
                self._transition(MachineState.ALARM, reason)

    def mark_position_unverified(self, reason: str) -> None:
        self._position_confidence_lost = True
        for ax in self.axes_state.values():
            ax["homed"] = False
        self.logger.log_event("WARN", "state_machine", "POSITION_UNVERIFIED", reason)

    def all_axes_homed(self) -> bool:
        return (not self._position_confidence_lost) and all(a["homed"] for a in self.axes_state.values())

    def is_paused(self) -> bool:
        return self.state == MachineState.PAUSED

    async def _telemetry_monitor_loop(self) -> None:
        """Continuously updates input sensors, axis positions, alarms, and hardware E-stop state."""
        while True:
            try:
                inputs = await self.io.refresh_inputs()

                if inputs.get("estop"):
                    if self.state != MachineState.ESTOP:
                        self.last_error = "Hardware Emergency Stop triggered"
                        self.alarm_mgr.raise_alarm("ESTOP_ACTIVE", "Physical E-stop loop opened")
                        self.mark_position_unverified("Hardware E-Stop activated")
                        if self._cycle_task and not self._cycle_task.done():
                            self._cycle_task.cancel()
                        with suppress(Exception):
                            await self.marlin.hold()
                        with suppress(Exception):
                            await self.grbl.hold()
                        self._transition(MachineState.ESTOP, "Physical E-stop asserted")
                else:
                    self.alarm_mgr.clear_code("ESTOP_ACTIVE")

                if self.marlin.status == ConnState.READY:
                    self.alarm_mgr.clear_code("CONTROLLER_LOST_MARLIN")
                if self.grbl.status == ConnState.READY:
                    self.alarm_mgr.clear_code("CONTROLLER_LOST_GRBL")
                if self.vision_src.status == ConnState.READY:
                    self.alarm_mgr.clear_code("CAMERA_LOST")

                await self._sync_axes_positions()
                await self._sync_status_led()
                await self._maybe_auto_clear_alarm()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(0.05)

    # How long an ALARM must persist with all links healthy before it is
    # cleared automatically (the HMI no longer has Acknowledge/Reset).
    _AUTO_CLEAR_DELAY_S = 5.0

    async def _maybe_auto_clear_alarm(self) -> None:
        """Clear a latched ALARM once its cause is gone.

        Conditions: machine in ALARM, no E-stop, both motion links READY, no
        cycle task still unwinding. After the delay it acknowledges the
        alarms and resets. This never restarts a cycle: the fault marked the
        position unverified, so reset lands in HOMING_REQUIRED and an
        operator must home and start again.
        """
        if (
            self.state != MachineState.ALARM
            or self.io.inputs.get("estop")
            or self.marlin.status != ConnState.READY
            or self.grbl.status != ConnState.READY
            or (self._cycle_task and not self._cycle_task.done())
        ):
            self._auto_clear_since = 0.0
            return
        now = time.monotonic()
        if not self._auto_clear_since:
            self._auto_clear_since = now
            return
        if now - self._auto_clear_since < self._AUTO_CLEAR_DELAY_S:
            return
        self._auto_clear_since = 0.0
        try:
            self.alarm_mgr.acknowledge()
            self.alarm_mgr.clear_acknowledged()
            # An alarm always invalidates the homing reference: the reset must
            # land in HOMING_REQUIRED, never straight back in IDLE where a
            # cycle could be started without re-homing.
            self.mark_position_unverified("Alarm auto-cleared; re-home required")
            self.logger.log_event(
                "WARN", "state_machine", "ALARM_AUTO_CLEARED",
                "Alarm cleared automatically: controller links recovered",
            )
            await self.cmd_reset()
        except Exception as exc:
            self.logger.log_event(
                "WARN", "state_machine", "ALARM_AUTO_CLEAR_FAILED", str(exc)
            )

    async def _sync_status_led(self) -> None:
        """Show the machine status on the UNO Q built-in LED.

        0 = off, 1 = heartbeat (links up), 2 = working, 3 = error or a board
        link lost.  The sketch runs the blink pattern, so this only sends a
        command when the mode changes.  The LED reports on its own even when
        the HMI page is closed.
        """
        if self.uno_q.status != ConnState.READY:
            return
        # The camera is a separate add-on, so it does not set the error pattern.
        link_down = (
            self.marlin.status != ConnState.READY
            or self.grbl.status != ConnState.READY
        )
        if self.state in (MachineState.ESTOP, MachineState.ALARM) or link_down:
            mode = 3
        elif self.state == MachineState.RUNNING or self._moving_any():
            mode = 2
        else:
            mode = 1
        # Resend every 10 s: the MCU may have rebooted behind our back.
        now = time.monotonic()
        if mode == self._led_mode and now - self._led_ts < 10.0:
            return
        self._led_mode = mode
        self._led_ts = now
        with suppress(Exception):
            await self.uno_q.send(f"M42 P30 S{mode}", timeout=2.0)

    def _moving_any(self) -> bool:
        with suppress(Exception):
            return bool(self.marlin.is_moving() or self.grbl.is_moving())
        return False

    async def _sync_axes_positions(self) -> None:
        marlin_pos: dict[str, float] = {}
        grbl_pos: dict[str, float] = {}
        if self.marlin.status == ConnState.READY:
            with suppress(Exception):
                marlin_pos = await self.marlin.cached_position()
        if self.grbl.status == ConnState.READY:
            with suppress(Exception):
                grbl_pos = await self.grbl.cached_position()

        marlin_moving = self.marlin.is_moving()
        grbl_moving = self.grbl.is_moving()

        for ax_name, ax_cfg in self.cfg.axes.items():
            src = marlin_pos if ax_cfg.controller == "marlin" else grbl_pos
            ctrl = self.marlin if ax_cfg.controller == "marlin" else self.grbl
            moving = marlin_moving if ax_cfg.controller == "marlin" else grbl_moving

            if ax_cfg.physical_axis.upper() in src:
                pos = self._physical_to_axis(ax_cfg, float(src[ax_cfg.physical_axis.upper()]))
                self.axes_state[ax_name]["pos"] = round(pos, 3)
            if ctrl.status != ConnState.READY:
                self.axes_state[ax_name]["state"] = "error"
            elif moving:
                self.axes_state[ax_name]["state"] = "moving"
            else:
                self.axes_state[ax_name]["state"] = "idle"

    # ------------------------------------------------------------------
    # Motion helpers shared by SequenceExecutor and Jog Control
    # ------------------------------------------------------------------
    async def home_axes(self, logical_axes: list[str] | None = None) -> None:
        if self.io.inputs.get("estop") or self.state == MachineState.ESTOP:
            raise CommandRejectedError("Cannot home while hardware E-Stop is active")
        if self.state not in (MachineState.HOMING_REQUIRED, MachineState.IDLE, MachineState.MANUAL, MachineState.RUNNING):
            raise IllegalTransitionError(f"Cannot home while in state {self.state.value}")

        target_names = logical_axes or list(self.cfg.axes.keys())
        marlin_phys: list[str] = []
        grbl_letters: list[str] = []

        for name in target_names:
            if name not in self.cfg.axes:
                raise CommandRejectedError(f"Unknown axis '{name}'")
            ax_cfg = self.cfg.axes[name]
            if getattr(ax_cfg, "soft_home", False):
                continue  # handled by the guarded switch search below
            if ax_cfg.controller == "marlin":
                # Marlin cannot home the extruder (E); the ring dispenser has no
                # endstop, so leave it out of G28 instead of failing the homing.
                if ax_cfg.physical_axis.upper() != "E":
                    marlin_phys.append(ax_cfg.physical_axis.upper())
            else:
                grbl_letters.append(ax_cfg.physical_axis.upper())

        errors: list[str] = []
        grbl_skipped = False
        if marlin_phys:
            try:
                await self.marlin.home(marlin_phys)
            except Exception as exc:
                errors.append(f"Marlin G28: {exc}")
        if grbl_letters:
            try:
                # $HXY (combined) is rejected by this firmware (error:3), but
                # single letters work: $HX, $HY, ... one at a time.
                for letter in grbl_letters:
                    try:
                        await self.grbl.home([letter])
                    except Exception as exc:
                        # The engine occasionally aborts a cycle with ALARM:6
                        # (reset during homing). Unlock and retry once.
                        msg = str(exc).lower()
                        if "alarm:6" not in msg and "reset during active homing" not in msg:
                            raise
                        with suppress(Exception):
                            await self.grbl.send("$X", timeout=3.0)
                        await asyncio.sleep(0.5)
                        await self.grbl.home([letter])
            except Exception as exc:
                msg = str(exc).lower()
                # $22=0 means the Mega has no homing cycle configured (no
                # switches). That must not fail homing of the other axes.
                if "$22" in msg or "homing cycle is not enabled" in msg:
                    grbl_skipped = True
                    self.logger.log_event(
                        "WARN", "state_machine", "GRBL_HOMING_DISABLED",
                        "GRBL homing is disabled (settings $22=0): GRBL axes skipped. "
                        "Enable $22=1 (and set $23) if they have home switches.",
                    )
                else:
                    errors.append(f"GRBL $H: {exc}")
        if errors:
            reason = "; ".join(errors)
            self.mark_position_unverified(f"Homing failed: {reason}")
            await self._halt_for_fault(f"Homing failed: {reason}")
            raise CommandRejectedError(f"Homing failed: {reason}")

        soft_failed: list[str] = []
        soft_reasons: list[str] = []
        for name in target_names:
            if getattr(self.cfg.axes[name], "soft_home", False):
                ok = False
                try:
                    ok = await self._soft_home_axis(name)
                except Exception as exc:
                    soft_reasons.append(f"{name}: {exc}")
                if not ok:
                    soft_failed.append(name)

        skipped = set(soft_failed)
        if grbl_skipped:
            skipped.update(n for n in target_names if self.cfg.axes[n].controller != "marlin")
        for name in target_names:
            if name in skipped:
                continue
            self.axes_state[name]["homed"] = True
        if all(a["homed"] for a in self.axes_state.values()):
            self._position_confidence_lost = False
            self.last_error = None
            if self.state == MachineState.HOMING_REQUIRED:
                self._transition(MachineState.IDLE, "All axes homed")

        await self._sync_axes_positions()
        if soft_failed:
            # Never fail silently: the HMI shows this as a rejected command.
            detail = "; ".join(soft_reasons) if soft_reasons else "switch not found within travel"
            raise CommandRejectedError(f"Soft home failed for {', '.join(soft_failed)} ({detail})")

    @staticmethod
    def _axis_to_physical(ax_cfg: Any, pos: float) -> float:
        """Logical position -> value sent to the controller.

        Applies the software invert and the manual zero offset, so logical 0
        is sent as the physical value recorded when zero was set by hand.
        """
        base = -pos if getattr(ax_cfg, "invert", False) else pos
        return base + float(getattr(ax_cfg, "zero_offset", 0.0) or 0.0)

    @staticmethod
    def _physical_to_axis(ax_cfg: Any, pos: float) -> float:
        """Value reported by the controller -> logical position."""
        rel = pos - float(getattr(ax_cfg, "zero_offset", 0.0) or 0.0)
        return -rel if getattr(ax_cfg, "invert", False) else rel

    async def move_logical_axes(
        self,
        targets: dict[str, float],
        feed: float,
        *,
        wait: bool = True,
    ) -> None:
        if self.io.inputs.get("estop"):
            raise CommandRejectedError("Motion blocked: E-Stop active")

        marlin_targets: dict[str, float] = {}
        grbl_targets: dict[str, float] = {}
        effective_feed = feed

        for ax_name, pos in targets.items():
            if ax_name not in self.cfg.axes:
                raise CommandRejectedError(f"Unknown logical axis '{ax_name}'")
            ax_cfg = self.cfg.axes[ax_name]
            # Travel limits are not enforced: the operator commands the full
            # range on the real machine.
            effective_feed = max(ax_cfg.speed_limits.min_feed, min(ax_cfg.speed_limits.max_feed, effective_feed))
            if ax_cfg.controller == "marlin":
                marlin_targets[ax_cfg.physical_axis.upper()] = self._axis_to_physical(ax_cfg, pos)
            else:
                grbl_targets[ax_cfg.physical_axis.upper()] = self._axis_to_physical(ax_cfg, pos)

        self._motion_in_flight = True
        try:
            if marlin_targets:
                await self.marlin.move(marlin_targets, effective_feed)
            if grbl_targets:
                await self.grbl.move(grbl_targets, effective_feed)
            if wait:
                waiters = []
                if marlin_targets:
                    waiters.append(self.marlin.wait_idle())
                if grbl_targets:
                    waiters.append(self.grbl.wait_idle())
                if waiters:
                    await asyncio.gather(*waiters)
        finally:
            self._motion_in_flight = False
            await self._sync_axes_positions()

    # ------------------------------------------------------------------
    # Operator Commands (START, PAUSE, RESUME, STOP, RESET, MODE, JOG)
    # ------------------------------------------------------------------
    async def _all_relays_off(self, reason: str) -> None:
        """Turn every relay output off (logical False; the IO layer applies
        active-low). Called on RESET and at program start so a relay left on
        by a previous run/manual session never carries into a new cycle."""
        for out_name, out_cfg in self.cfg.outputs.items():
            if out_cfg.kind == "relay":
                with suppress(Exception):
                    await self.io.set_output(out_name, False)
        self.logger.log_event("INFO", "io", "RELAYS_OFF", reason)

    async def cmd_start(self) -> None:
        if self.io.inputs.get("estop") or self.state == MachineState.ESTOP:
            raise CommandRejectedError("Cannot start: physical E-Stop is active")
        if self.state == MachineState.HOMING_REQUIRED or not self.all_axes_homed():
            raise CommandRejectedError("Cannot start: homing required before automatic cycle")
        if self.state != MachineState.IDLE:
            raise IllegalTransitionError(f"Cannot START from state {self.state.value} (must be IDLE)")
        if self.marlin.status != ConnState.READY or self.grbl.status != ConnState.READY:
            raise CommandRejectedError("Cannot start: one or more motion controllers are not READY")

        try:
            self.active_recipe = self.recipe_mgr.load(self.cfg.machine.active_recipe, self.cfg)
        except Exception as exc:
            self.last_error = f"Active recipe invalid: {exc}"
            raise CommandRejectedError(self.last_error) from exc

        self.set_sample_frame(None)
        self.last_error = None
        self._running_stop_flag = False
        self._skip_cycle_pause = False
        self.cycle_num = 0
        await self._all_relays_off("All relays off at program start")
        self._clear_run_progress(clear_vision=True)
        self._transition(MachineState.RUNNING, f"Started program '{self.active_recipe.name}'")
        self._cycle_task = asyncio.create_task(self._auto_cycle_loop(), name="auto-cycle")

    async def cmd_pause(self) -> None:
        if self.state not in (MachineState.RUNNING, MachineState.CYCLE_PAUSE):
            raise IllegalTransitionError(f"Cannot PAUSE from state {self.state.value}")
        self._transition(MachineState.PAUSED, "Operator paused cycle")
        await asyncio.gather(self.marlin.hold(), self.grbl.hold(), return_exceptions=True)

    async def cmd_resume(self) -> None:
        if self.state == MachineState.CYCLE_PAUSE:
            self._skip_cycle_pause = True
            self.pause_remaining_s = 0.0
            self.pause_total_s = 0.0
            self._transition(MachineState.RUNNING, "Operator resumed early from cycle pause")
            return
        if self.state != MachineState.PAUSED:
            raise IllegalTransitionError(f"Cannot RESUME from state {self.state.value}")
        await asyncio.gather(self.marlin.resume(), self.grbl.resume(), return_exceptions=True)
        self._transition(MachineState.RUNNING, "Operator resumed cycle")

    async def cmd_stop(self) -> None:
        was_moving = self._motion_in_flight or self.marlin.is_moving() or self.grbl.is_moving()
        if self.state not in (MachineState.RUNNING, MachineState.PAUSED, MachineState.CYCLE_PAUSE):
            if not (self.state == MachineState.MANUAL and was_moving):
                raise IllegalTransitionError(f"Cannot STOP from state {self.state.value}")

        self._running_stop_flag = True
        self._skip_cycle_pause = True

        if self._cycle_task and not self._cycle_task.done():
            self._cycle_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._cycle_task

        await asyncio.gather(self.marlin.hold(), self.grbl.hold(), return_exceptions=True)
        await asyncio.gather(self.marlin.resume(), self.grbl.resume(), return_exceptions=True)
        for out_name, out_cfg in self.cfg.outputs.items():
            if out_cfg.kind in ("valve", "mosfet", "relay"):
                with suppress(Exception):
                    await self.io.set_output(out_name, False)

        self._reset_step_state()

        if was_moving:
            self.mark_position_unverified("Cycle stopped mid-motion")
            self._transition(MachineState.HOMING_REQUIRED, "Stopped mid-motion; re-homing required")
        elif self.state in (MachineState.RUNNING, MachineState.PAUSED, MachineState.CYCLE_PAUSE):
            self._transition(MachineState.IDLE, "Operator stopped cycle cleanly")

    async def cmd_ack_alarm(self, alarm_id: str | None = None) -> list[dict[str, Any]]:
        acked = self.alarm_mgr.acknowledge(alarm_id)
        return [a.to_dict() for a in acked]

    async def cmd_reset(self) -> None:
        if self.io.inputs.get("estop"):
            raise CommandRejectedError("Release physical E-Stop button before RESET")

        if self.state in (MachineState.RUNNING, MachineState.PAUSED, MachineState.CYCLE_PAUSE):
            raise IllegalTransitionError(f"STOP cycle before RESET (current: {self.state.value})")

        if self.state == MachineState.ESTOP:
            self.alarm_mgr.acknowledge()
            self.alarm_mgr.clear_code("ESTOP_ACTIVE")
        elif self.state == MachineState.ALARM and self.alarm_mgr.has_unacked():
            raise CommandRejectedError("Acknowledge active alarms before RESET")

        self.alarm_mgr.clear_acknowledged()
        if self.alarm_mgr.has_halting_alarm():
            raise CommandRejectedError("Active halting fault still present — resolve before RESET")

        self.set_sample_frame(None)
        self.last_error = None
        await asyncio.gather(self.marlin.estop_reset(), self.grbl.estop_reset(), return_exceptions=True)
        await self._all_relays_off("All relays off on RESET")
        self._clear_run_progress(clear_vision=True)

        if self.state in (MachineState.ESTOP, MachineState.ALARM):
            dest = MachineState.IDLE if self.all_axes_homed() else MachineState.HOMING_REQUIRED
            self._transition(dest, "Reset complete")
        elif self.state == MachineState.HOMING_REQUIRED and self.all_axes_homed():
            self._transition(MachineState.IDLE, "Reset complete")

    async def cmd_set_mode(self, mode: str) -> None:
        target_mode = mode.strip().upper()
        if target_mode == "MANUAL":
            if self.state not in (MachineState.IDLE, MachineState.HOMING_REQUIRED):
                raise IllegalTransitionError(f"Cannot enter MANUAL while state is {self.state.value}")
            if self.io.inputs.get("estop"):
                raise CommandRejectedError("Cannot enter MANUAL while E-Stop is active")
            self._transition(MachineState.MANUAL, "Entered MANUAL jog mode")
        elif target_mode == "AUTO":
            if self.state != MachineState.MANUAL:
                raise IllegalTransitionError(f"Cannot exit MANUAL from state {self.state.value}")
            dest = MachineState.IDLE if self.all_axes_homed() else MachineState.HOMING_REQUIRED
            self._transition(dest, "Exited MANUAL mode to AUTO")
        else:
            raise CommandRejectedError(f"Invalid mode '{mode}' (expected AUTO | MANUAL)")

    def _assert_manual_ready(self) -> None:
        if self.state != MachineState.MANUAL:
            raise CommandRejectedError(
                f"Jog controls disabled: machine is in {self.state.value} (enable MANUAL mode first)"
            )
        if self.io.inputs.get("estop"):
            raise CommandRejectedError("Jog controls disabled: physical E-Stop active")

    async def set_axis_zero(self, axis: str | None = None) -> dict[str, Any]:
        """Declare the axis's current position as logical zero (manual homing).

        For cells without home/endstop switches: the operator jogs the axis
        to its zero position by hand, then sets zero here. The physical
        controller value at that moment is stored as the axis zero_offset
        (persisted in machine.yaml), the axis counts as homed, and all later
        moves/readbacks are relative to it. With no axis, every axis is zeroed.

        Allowed from HOMING_REQUIRED/IDLE/MANUAL (the start-of-shift flow:
        jog axes to their zero marks, then zero them here); refused while a
        cycle is running/paused or the E-stop is active.
        """
        if self.io.inputs.get("estop") or self.state == MachineState.ESTOP:
            raise CommandRejectedError("Cannot set zero while E-Stop is active")
        if self.state in (
            MachineState.BOOT,
            MachineState.RUNNING,
            MachineState.PAUSED,
            MachineState.CYCLE_PAUSE,
            MachineState.ALARM,
        ):
            raise CommandRejectedError(f"Cannot set zero while machine is {self.state.value}")
        targets = [axis] if axis else list(self.cfg.axes.keys())
        for name in targets:
            if name not in self.cfg.axes:
                raise CommandRejectedError(f"Unknown axis '{name}'")

        await self._sync_axes_positions()
        payload = self.cfg.model_dump(mode="json")
        results: list[dict[str, Any]] = []
        for name in targets:
            offset = await self._store_axis_zero(name, payload)
            results.append({"axis": name, "zero_offset": offset, "pos": 0.0})

        validated, _backup = self.config_mgr.update(payload)
        self.cfg = validated
        if all(a["homed"] for a in self.axes_state.values()):
            self._position_confidence_lost = False
            self.last_error = None
            if self.state == MachineState.HOMING_REQUIRED:
                self._transition(MachineState.IDLE, "All axes zeroed (manual)")

        await self._sync_axes_positions()
        return {"zeroed": results}

    async def _store_axis_zero(self, name: str, payload: dict[str, Any]) -> float:
        """Record the axis's current physical position as its logical zero.

        Fills `payload` (a config dump) but does not save it: the caller
        saves once for a batch. Marks the axis homed and shows pos 0.
        """
        ax_cfg = self.cfg.axes[name]
        physical = self._axis_to_physical(ax_cfg, float(self.axes_state[name]["pos"]))
        offset = round(float(physical), 3)
        payload["axes"][name]["zero_offset"] = offset
        self.axes_state[name]["pos"] = 0.0
        self.axes_state[name]["homed"] = True
        return offset

    async def _endstop_state(self, ax_cfg: Any, key: str) -> bool:
        if ax_cfg.controller == "marlin":
            state = False
            for _ in range(2):
                endstops = await self.marlin.read_endstops()
                state = bool(endstops.get(key))
            return state
        letter = ax_cfg.physical_axis.upper()
        await self.grbl.send_realtime(b"?")
        await asyncio.sleep(0.35)
        return bool(self.grbl.limit_state().get(letter))

    async def _zero_at_current(self, name: str, key: str, note: str) -> bool:
        payload = self.cfg.model_dump(mode="json")
        await self._store_axis_zero(name, payload)
        validated, _backup = self.config_mgr.update(payload)
        self.cfg = validated
        self.logger.log_event("INFO", "state_machine", "SOFT_HOME", f"{name}: {note}")
        return True

    async def _soft_home_axis(self, name: str, *, step: float = 5.0) -> bool:
        """Home one axis against its endstop switch (software homing).

        Works for Marlin (M119) and GRBL (Pn: in the status report). The
        switch coordinate is logical 0 (that is what the last successful home
        stored), so the normal case is ONE continuous move to 0 followed by a
        switch check. Only when that check fails does it fall back to a
        guarded step search from home_dir (and the other way unless
        home_search_one_way), storing the trigger point as the new zero.
        """
        ax_cfg = self.cfg.axes[name]
        key = (ax_cfg.home_endstop or f"{ax_cfg.physical_axis.lower()}_min").lower()

        if ax_cfg.controller == "marlin":
            # M119 replies are demuxed one command behind; a single read can
            # come back empty even though the endstops are fine. Retry before
            # deciding the switch does not exist.
            endstops: dict[str, bool] = {}
            for _ in range(6):
                try:
                    endstops = await self.marlin.read_endstops()
                except Exception:
                    endstops = {}
                if endstops:
                    break
                await asyncio.sleep(0.25)
            if key not in endstops:
                raise CommandRejectedError(
                    f"{name}: endstop '{key}' is not reported by the controller "
                    f"(M119 keys: {', '.join(sorted(endstops)) or 'none'})"
                )
        else:
            step = max(step, 10.0)  # fewer, larger blind steps through the bridge

        feed = max(ax_cfg.speed_limits.min_feed, min(900.0, ax_cfg.speed_limits.max_feed))
        start = float(self.axes_state[name]["pos"])
        # home_dir is the physical direction; invert flips the logical sign.
        sign = (1.0 if int(getattr(ax_cfg, "home_dir", -1)) > 0 else -1.0)
        if getattr(ax_cfg, "invert", False):
            sign = -sign

        if await self._endstop_state(ax_cfg, key):
            # On the switch: it defines zero, whatever the controller's
            # coordinate or the stored offset says (a board reset loses the
            # controller coordinate). Re-zero here.
            return await self._zero_at_current(name, key, f"already on switch {key}; zero set here")

        # Continuous approach to the stored switch coordinate (logical 0).
        if abs(start) <= ax_cfg.max_travel:
            try:
                await self.move_logical_axes({name: 0.0}, feed, wait=True)
                if await self._endstop_state(ax_cfg, key):
                    return await self._zero_at_current(
                        name, key, f"continuous home to stored zero, switch {key} confirmed"
                    )
            except Exception:
                pass

        # Fine pass around the stored zero (both ways, 1 mm): the switch zone
        # can be narrower than a coarse step, and overshooting it made the
        # search run away from the switch for the whole travel.
        current = float(self.axes_state[name]["pos"])
        fine_dirs: tuple[float, ...] = (sign,)
        if not getattr(ax_cfg, "home_search_one_way", False):
            fine_dirs = (sign, -sign)
        for direction in fine_dirs:
            probe = current
            for _ in range(10):
                if await self._endstop_state(ax_cfg, key):
                    return await self._zero_at_current(
                        name, key, f"switch {key} found in fine pass; zero set there"
                    )
                probe += direction * 1.0
                await self.move_logical_axes({name: probe}, feed, wait=True)
        if float(self.axes_state[name]["pos"]) != start:
            await self.move_logical_axes({name: start}, feed, wait=True)

        # Fallback: guarded search. home_dir is the physical direction;
        # invert flips the logical sign.
        current = float(self.axes_state[name]["pos"])
        directions: tuple[float, ...] = (sign,)
        if not getattr(ax_cfg, "home_search_one_way", False):
            directions = (sign, -sign)
        for direction in directions:
            traveled = 0.0
            while traveled < ax_cfg.max_travel:
                if await self._endstop_state(ax_cfg, key):
                    return await self._zero_at_current(
                        name, key, f"switch {key} found after {traveled:.0f} {ax_cfg.units}; zero set there"
                    )
                # Fine steps near the expected spot (Marlin only: the GRBL
                # bridge round-trip is slow).
                step_now = 1.0 if (traveled < 10.0 and ax_cfg.controller == "marlin") else step
                current += direction * step_now
                await self.move_logical_axes({name: current}, feed, wait=True)
                traveled += step_now
            # Not this way: go back to the start before searching the other.
            if current != start:
                await self.move_logical_axes({name: start}, feed, wait=True)
                current = start
        return False

    async def manual_jog(self, axis: str, delta: float, feed: float | None = None) -> dict[str, Any]:
        self._assert_manual_ready()
        if axis not in self.cfg.axes:
            raise CommandRejectedError(f"Unknown axis '{axis}'")
        ax_cfg = self.cfg.axes[axis]
        current = float(self.axes_state[axis]["pos"])
        target = current + float(delta)
        use_feed = float(feed or ax_cfg.home_feed)
        await self.move_logical_axes({axis: target}, use_feed, wait=True)
        return {"axis": axis, "pos": self.axes_state[axis]["pos"]}

    async def manual_move_to(self, axis: str, target: float, feed: float | None = None) -> dict[str, Any]:
        self._assert_manual_ready()
        if axis not in self.cfg.axes:
            raise CommandRejectedError(f"Unknown axis '{axis}'")
        ax_cfg = self.cfg.axes[axis]
        use_feed = float(feed or ax_cfg.home_feed)
        await self.move_logical_axes({axis: float(target)}, use_feed, wait=True)
        return {"axis": axis, "pos": self.axes_state[axis]["pos"]}

    async def manual_output(
        self,
        output: str,
        state: bool | None = None,
        angle: int | None = None,
        level: int | None = None,
    ) -> dict[str, Any]:
        self._assert_manual_ready()
        if output not in self.cfg.outputs:
            raise CommandRejectedError(f"Unknown output '{output}'")
        out_cfg = self.cfg.outputs[output]
        if out_cfg.kind == "servo" and angle is not None:
            await self.io.set_servo_angle(output, angle)
        elif out_cfg.kind == "pwm":
            pct = level if level is not None else (100 if state else 0)
            await self.io.set_pwm_level(output, pct)
        else:
            await self.io.set_output(output, bool(state))
        return {"output": output, "value": self.io.outputs.get(output)}

    # ------------------------------------------------------------------
    # Vision & Continuous Cycle Loop
    # ------------------------------------------------------------------
    def set_sample_frame(self, frame: Any | None) -> None:
        self._sample_frame = None if frame is None else frame.copy()
        self._sample_seq += 1

    def active_vision_seq(self) -> int:
        """Cheap change marker for the live view (no frame copy)."""
        if self._sample_frame is not None:
            return -1 - self._sample_seq
        return self.vision_src.frame_count

    def get_active_vision_frame(self) -> tuple[Any | None, int]:
        seq = self.active_vision_seq()
        if self._sample_frame is not None:
            return self._sample_frame.copy(), seq
        return self.vision_src.get_latest_frame(), seq

    async def run_vision_inspection(self, *, from_cycle: bool = False) -> dict[str, Any]:
        if self._sample_frame is not None:
            frames = [self._sample_frame.copy()]
        elif isinstance(self.vision_src, SimVisionSource):
            if from_cycle:
                self.vision_src.prepare_next_inspection_frame()
            frame = self.vision_src.get_latest_frame()
            frames = [frame] if frame is not None else []
        else:
            target_n = max(1, int(self.cfg.vision.thresholds.consensus_frames)) if from_cycle else 1
            frames = []
            last_seq = -1
            deadline = time.monotonic() + 0.5
            while len(frames) < target_n:
                if self.vision_src.frame_count != last_seq:
                    f = self.vision_src.get_latest_frame()
                    if f is not None:
                        frames.append(f)
                        last_seq = self.vision_src.frame_count
                        continue
                if frames and time.monotonic() >= deadline:
                    break
                if not frames and time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.025)

        if not frames:
            raise StepFailure("CAMERA_LOST", "Camera frame unavailable")

        outcomes = []
        pass_votes = 0
        fail_votes = 0
        majority = len(frames) // 2 + 1
        for frame in frames:
            out = await asyncio.to_thread(self.vision_pipeline.inspect, frame, self.cfg.vision)
            outcomes.append(out)
            if out.verdict == "PASS":
                pass_votes += 1
            else:
                fail_votes += 1
            if pass_votes >= majority or fail_votes >= majority:
                break

        verdict = "PASS" if pass_votes > fail_votes else "FAIL"
        outcome = next((o for o in reversed(outcomes) if o.verdict == verdict), outcomes[-1])
        outcome.raw_metrics["consensus"] = f"{pass_votes}/{len(outcomes)}"
        self._inspection_seq += 1
        images_dir = self.config_mgr.resolve_path(self.cfg.logging.images_dir)
        _, img_url = await asyncio.to_thread(
            self.vision_pipeline.save_annotated, outcome, images_dir, self._inspection_seq
        )
        self.logger.prune_old_images()

        self.last_vision_verdict = outcome.verdict
        self.last_vision_image = img_url
        self.last_vision_checks = [c.to_dict() for c in outcome.checks]
        self.last_vision_ts = outcome.ts
        self.last_vision_metrics = dict(outcome.raw_metrics)
        self.last_vision_debug_line = str(outcome.raw_metrics.get("debug_line") or "")

        summary = outcome.to_summary(img_url)
        self._emit_ws_event({"type": "vision", "result": summary})
        return summary

    def refresh_counts(self) -> dict[str, Any]:
        mode_tag = "sim" if self.sim_mode else "real"
        stats = self.logger.get_production_stats(mode=mode_tag, since_ts=self._stats_since_ts)
        self.counts = {
            "total": stats["total"],
            "accept": stats["accept"],
            "reject": stats["reject"],
            "avg_cycle_time_s": stats["avg_cycle_time_s"],
            "last_cycle_time_s": stats["last_cycle_time_s"],
        }
        return dict(self.counts)

    def load_historical_counts(self) -> dict[str, Any]:
        self._stats_since_ts = None
        return self.refresh_counts()

    def clear_sim_counts(self) -> dict[str, Any]:
        deleted = self.logger.clear_sim_production()
        self._session_start_ts = time.time()
        self._stats_since_ts = self._session_start_ts
        if self.sim_mode:
            self.counts = {
                "total": 0,
                "accept": 0,
                "reject": 0,
                "avg_cycle_time_s": 0.0,
                "last_cycle_time_s": 0.0,
            }
            if self.state in (MachineState.HOMING_REQUIRED, MachineState.IDLE):
                self._clear_run_progress(clear_vision=True)
        return {"deleted": deleted, "counts": dict(self.counts)}

    def record_completed_cycle(self) -> None:
        cycle_time = time.monotonic() - self._cycle_started_ts if self._cycle_started_ts else 0.0
        verdict = self.last_vision_verdict or "PASS"
        mode_tag = "sim" if self.sim_mode else "real"
        self.logger.log_production(
            cycle=self.counts["total"] + 1,
            batch_cycle=self.cycle_num,
            verdict=verdict,
            cycle_time_s=cycle_time,
            checks=self.last_vision_checks,
            image_path=self.last_vision_image,
            mode=mode_tag,
        )
        self.refresh_counts()
        self._emit_ws_event({"type": "production", "counts": self.counts, "verdict": verdict})

    async def _run_cycle_pause(self, duration_s: float) -> None:
        self.pause_total_s = round(duration_s, 2)
        self.pause_remaining_s = round(duration_s, 2)
        remaining = max(0.0, duration_s)
        while remaining > 0.0 and not self._running_stop_flag and not self._skip_cycle_pause:
            if self.state == MachineState.PAUSED:
                await asyncio.sleep(0.05)
                continue
            chunk = min(0.05, remaining)
            await asyncio.sleep(chunk)
            remaining = max(0.0, remaining - chunk)
            self.pause_remaining_s = round(remaining, 2)
        self.pause_remaining_s = 0.0
        self.pause_total_s = 0.0
        self._skip_cycle_pause = False

    async def _auto_cycle_loop(self) -> None:
        """Runs batch cycles (cycle_count with batch_pause_s) until completion, STOP, or fault."""
        cycle_total = max(1, int(self.active_recipe.cycle_count))
        try:
            while not self._running_stop_flag and self.cycle_num < cycle_total:
                self.cycle_num += 1
                self.completed_step_ids = []
                self.step_elapsed_map = {}
                self._cycle_started_ts = time.monotonic()

                for step in self.active_recipe.steps:
                    while self.state == MachineState.PAUSED:
                        await asyncio.sleep(0.05)

                    self.current_step_id = step.id
                    self.current_step_name = step.name
                    self.current_subsystem = step.subsystem
                    self.step_started_ts = time.monotonic()

                    await self.executor.execute_step(step)

                    self.step_elapsed_map[step.id] = round(time.monotonic() - self.step_started_ts, 3)
                    self.completed_step_ids.append(step.id)

                if self._running_stop_flag or self.cycle_num >= cycle_total:
                    break

                pause_s = float(self.active_recipe.batch_pause_s)
                if pause_s > 0.0:
                    self._skip_cycle_pause = False
                    self._transition(MachineState.CYCLE_PAUSE, f"Cycle pause ({pause_s:.0f}s)")
                    await self._run_cycle_pause(pause_s)
                    if self._running_stop_flag:
                        break
                    if self.state == MachineState.CYCLE_PAUSE:
                        self._transition(
                            MachineState.RUNNING,
                            f"Resuming batch ({self.cycle_num + 1}/{cycle_total})",
                        )

            if not self._running_stop_flag and self.state in (
                MachineState.RUNNING,
                MachineState.CYCLE_PAUSE,
            ):
                self._reset_step_state()
                self._transition(MachineState.IDLE, f"Batch complete ({self.cycle_num}/{cycle_total})")

        except asyncio.CancelledError:
            raise
        except StepFailure as exc:
            self.mark_position_unverified(exc.message)
            await self._halt_for_fault(exc.message, alarm_code=exc.alarm_code)
        except Exception as exc:
            self.mark_position_unverified(str(exc))
            await self._halt_for_fault(str(exc), alarm_code="MOVE_TIMEOUT")

    # ------------------------------------------------------------------
    # State Snapshot (10 Hz WebSocket Message)
    # ------------------------------------------------------------------
    def build_state_snapshot(self) -> dict[str, Any]:
        cam_stats = self.vision_src.get_stats()
        marlin_stats = self.marlin.get_stats()
        grbl_stats = self.grbl.get_stats()
        return {
            "t": round(time.time(), 3),
            "machine": {
                "name": self.cfg.machine.name,
                "state": self.state.value,
                "step_id": self.current_step_id,
                "step_name": self.current_step_name,
                "subsystem": self.current_subsystem,
                "completed_steps": list(self.completed_step_ids),
                "step_times": dict(self.step_elapsed_map),
                "step_elapsed_s": (
                    round(time.monotonic() - self.step_started_ts, 2)
                    if (self.step_started_ts and self.current_step_id is not None)
                    else 0.0
                ),
                "cycle": self.cycle_num,
                "cycle_total": int(self.active_recipe.cycle_count),
                "pause_remaining": self.pause_remaining_s,
                "pause_total": self.pause_total_s,
                "mode": self.mode_label,
                "sim_mode": self.sim_mode,
                "recipe": self.active_recipe.name,
                "homed": self.all_axes_homed(),
                "last_error": self.last_error,
                "yield_warn_pct": float(self.cfg.machine.yield_warn_pct),
                "yield_alarm_pct": float(self.cfg.machine.yield_alarm_pct),
            },
            "axes": {k: dict(v) for k, v in self.axes_state.items()},
            "outputs": dict(self.io.outputs),
            "inputs": dict(self.io.inputs),
            "controllers": {
                "marlin": self.marlin.status.value,
                "grbl": self.grbl.status.value,
                "camera": self.vision_src.status.value,
                "details": {
                    "marlin": marlin_stats,
                    "grbl": grbl_stats,
                    "camera": cam_stats,
                },
            },
            "counts": dict(self.counts),
            "vision": {
                "last_verdict": self.last_vision_verdict,
                "last_image": self.last_vision_image,
                "checks": list(self.last_vision_checks),
                "last_ts": self.last_vision_ts,
                "debug_line": self.last_vision_debug_line,
                "metrics": dict(self.last_vision_metrics),
                "sample_active": self._sample_frame is not None,
            },
            "alarms": self.alarm_mgr.list_active(),
        }
