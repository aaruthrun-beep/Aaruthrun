"""Real Marlin USB-serial G-code driver using pyserial-asyncio.

Serial Protocol Notes (Marlin 2.x):
- Host sends newline-terminated ASCII G-code lines (`G1 X120 F3000\\n`).
- Marlin enforces sequential execution via `ok` acknowledgments; host MUST NOT
  flood the planner/RX ring buffer without receiving `ok`.
- During blocking operations (`G28`, `M400`, slow moves), Marlin periodically emits
  `echo:busy: processing` (~every 2 s). The receiver keeps waiting until `ok` or
  the overall command deadline expires.
- Fatal conditions emit `Error:<reason>` (sometimes followed by `ok` or halt).
  `M112` halts Marlin immediately and requires `M999` or USB/hardware reset.
- Position query `M114` responds with: `X:0.00 Y:0.00 Z:0.00 E:0.00 Count X:0 Y:0 Z:0`.
  We parse ONLY the segment before `Count` so step counts are not confused with mm/deg.
"""

from __future__ import annotations

import asyncio
import math
from contextlib import suppress
import re
import time
from typing import Any

from backend.core.config import SerialControllerConfig
from backend.core.logger import SerialLogBuffer
from backend.drivers.base import (
    REPLY_SILENCE_LIMIT_S,
    ConnState,
    ControllerError,
    Response,
    SerialController,
    StreamFactory,
)

# Match axis:value pairs BEFORE 'Count' in Marlin M114 output
_M114_PAIR_RE = re.compile(r"\b([XYZABCDE]):\s*(-?\d+(?:\.\d+)?)")
_M119_LINE_RE = re.compile(r"^\s*([a-zA-Z0-9_]+)\s*:\s*(TRIGGERED|open)\s*$", re.IGNORECASE)


def parse_m114(line: str) -> dict[str, float]:
    """Parse Marlin `M114` response line into physical axis coordinates."""
    head = line.split("Count", 1)[0]
    coords: dict[str, float] = {}
    for axis, val in _M114_PAIR_RE.findall(head):
        coords[axis.upper()] = float(val)
    return coords


def parse_m119(lines: list[str]) -> dict[str, bool]:
    """Parse Marlin `M119` endstop report lines into {switch_name: is_triggered}."""
    result: dict[str, bool] = {}
    for line in lines:
        m = _M119_LINE_RE.match(line)
        if m:
            result[m.group(1).lower()] = m.group(2).upper() == "TRIGGERED"
    return result


class MarlinController(SerialController):
    """Asyncio Marlin serial controller with single command queue and auto-reconnect."""

    def __init__(
        self,
        cfg: SerialControllerConfig,
        log_buffer: SerialLogBuffer | None = None,
        *,
        name: str = "marlin",
        stream_factory: StreamFactory | None = None,
    ) -> None:
        super().__init__(cfg, log_buffer, name=name, stream_factory=stream_factory)
        self._moving = False
        self._held = False
        self._m112_triggered = False
        self._halted = False
        self._watchdog_task: asyncio.Task[None] | None = None
        self._ready_since: float = 0.0

        self._positions = {"X": 0.0, "Y": 0.0, "Z": 0.0, "E": 0.0}
        self._endstops: dict[str, bool] = {}

    def is_moving(self) -> bool:
        return self._moving

    def state_label(self) -> str:
        if self._m112_triggered:
            return "M112_HALTED"
        if self._held:
            return "HOLD"
        if self._moving:
            return "MOVING"
        return self.status.value

    async def _before_ready(self) -> None:
        # Drain Marlin startup banner lines briefly without blocking indefinitely
        await self._drain_banner()

    # The FTDI adapter is wired so the Marlin board is held in reset while DTR
    # is high. pyserial raises DTR and RTS when it opens the port, so the board
    # never answered: the link looked empty and the watchdog dropped it every
    # few seconds. Open with both lines low and let the board boot.
    dtr_low_on_open: bool = True
    open_settle_s: float = 1.5

    def _apply_serial_options(self) -> None:
        port = self._serial_instance()
        if port is None:
            self._log("SYS", "DTR/RTS not lowered: no serial port object")
            return
        done: list[str] = []
        for line in ("dtr", "rts"):
            try:
                setattr(port, line, False)
                done.append(line)
            except Exception as exc:
                self._log("SYS", f"{line} low failed: {exc}")
        self._log("SYS", f"Opened with {', '.join(done)} low" if done else "control lines not changed")

    def _extra_tasks(self) -> tuple[asyncio.Task[None] | None, ...]:
        return (self._watchdog_task,)

    async def _after_ready(self) -> None:
        self._m112_triggered = False
        self._ready_since = time.time()
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._watchdog_loop(), name=f"{self.name}-watchdog")

    async def _watchdog_loop(self) -> None:
        """Drop and reconnect when the board behind the USB adapter stops answering.

        The adapter stays open after the board is gone: writes are accepted and
        no reply ever comes back. So watch the silence itself: the link is
        dropped only after REPLY_SILENCE_LIMIT_S (5 s) with no reply byte at
        all, probing once more before giving up. The old single probe window
        dropped healthy links whenever the board was busy or the event loop
        stalled for a few seconds. A drop schedules the reconnect loop in the
        base class, which keeps trying until the board answers again.
        """
        while not self._closing:
            await asyncio.sleep(1.0)
            if self.status != ConnState.READY:
                continue
            if self._reader is not None and self._reader.at_eof():
                await self._handle_transport_drop("EOF from Marlin link")
                continue
            if not self._cmd_queue.empty() or self._moving:
                continue  # a real command / home move is in flight, never cut it short
            if self._silence_s(self._ready_since) < REPLY_SILENCE_LIMIT_S:
                continue
            before = self.last_rx_ts
            with suppress(Exception):
                await asyncio.wait_for(self.send("M105", timeout=2.0, quiet=True), timeout=3.0)
            await asyncio.sleep(1.0)
            if (
                self.status == ConnState.READY
                and self.last_rx_ts == before
                and self._silence_s(self._ready_since) >= REPLY_SILENCE_LIMIT_S
            ):
                await self._handle_transport_drop("Marlin stopped answering (no reply for 5 s)")

    def _on_transport_dropped(self, reason: str) -> None:
        self._moving = False

    async def _drain_banner(self) -> None:
        if self._reader is None:
            return
        deadline = time.monotonic() + 0.35
        while time.monotonic() < deadline:
            try:
                raw = await asyncio.wait_for(self._reader.readline(), timeout=0.1)
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").strip()
                if text:
                    self.rx_count += 1
                    self.last_rx_ts = time.time()
                    self._log("RX", text)
            except asyncio.TimeoutError:
                break

    async def send(self, cmd: str, timeout: float = 5.0, *, quiet: bool = False) -> Response:
        # `quiet` must be forwarded. This override used to drop it, so every
        # `send(..., quiet=True)` call raised TypeError -- and both of those
        # calls sit inside `suppress(Exception)`, so the background M114 poll
        # and the watchdog's M105 probe silently never ran. The watchdog then
        # concluded "Marlin stopped answering" every few seconds and flapped
        # the link, which is what stopped the jog buttons working.
        if cmd.strip().upper().startswith(("M92", "M201", "M203", "M500", "M502")):
            self._settings.clear()
        return await super().send(cmd, timeout=timeout, quiet=quiet)

    async def _command_worker(self) -> None:
        """Strictly serialize G-code lines: send one command, wait for `ok` before sending next."""
        while not self._closing:
            pending = await self._cmd_queue.get()
            try:
                resp = await self._execute_one(pending.cmd, pending.timeout, pending.quiet)
                if not pending.future.done():
                    pending.future.set_result(resp)
            except Exception as exc:
                if not pending.future.done():
                    pending.future.set_exception(exc)
            finally:
                self._cmd_queue.task_done()

    async def _execute_one(self, cmd: str, timeout: float, quiet: bool = False) -> Response:
        if self._writer is None or self._reader is None or self.status != ConnState.READY:
            raise ControllerError(f"{self.name} serial transport unavailable")
        if self._halted and not cmd.upper().startswith("M999"):
            raise ControllerError("Marlin is halted (kill); send M999 or reset the board")

        t0 = time.monotonic()
        wire = f"{cmd}\n".encode("ascii", errors="replace")
        try:
            self._writer.write(wire)
            await self._writer.drain()
            self.tx_count += 1
            self._log("TX", cmd)
        except Exception as exc:
            await self._handle_transport_drop(f"TX error: {exc}")
            raise ControllerError(f"{self.name} write failed: {exc}") from exc

        lines: list[str] = []
        deadline = time.monotonic() + max(0.5, timeout)
        error_text: str | None = None

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ControllerError(self._timeout(cmd, quiet))

            try:
                raw = await asyncio.wait_for(self._reader.readline(), timeout=remaining)
            except asyncio.TimeoutError:
                raise ControllerError(self._timeout(cmd, quiet))
            except Exception as exc:
                await self._handle_transport_drop(f"RX error: {exc}")
                raise ControllerError(f"{self.name} read failed: {exc}") from exc

            if not raw:
                await self._handle_transport_drop("EOF from serial port")
                raise ControllerError(f"{self.name} EOF")

            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue

            self.rx_count += 1
            self.last_rx_ts = time.time()
            self._log("RX", line)

            # Busy lines mean Marlin is still working (e.g. G28 or M400) — keep waiting
            if line.lower().startswith("echo:busy"):
                continue

            # A boot banner means the board restarted (DTR reset / power), which
            # also clears a previous kill state.
            if line.lower() == "start":
                self._halted = False

            if line.lower().startswith("error:") or line.startswith("!!"):
                error_text = line
                self.error_count += 1
                self.last_error = line
                await self._invoke_cb(self._on_fault, "MARLIN_ERROR", line)
                lines.append(line)
                # Some Marlin builds follow Error: with `ok`, others halt; break after brief check
                if "halted" in line.lower() or "kill" in line.lower():
                    # Latched: a killed printer ignores everything until M999
                    # or a board reset. Without this flag the poll loop kept
                    # queuing commands into a dead board.
                    self._halted = True
                    return Response(
                        ok=False,
                        lines=lines,
                        error=error_text,
                        raw="\n".join(lines),
                        latency_ms=(time.monotonic() - t0) * 1000.0,
                    )
                continue

            # Parse the M114 position report wherever it turns up.
            #
            # Marlin flushes that report AFTER the `ok`, so it usually lands in
            # the *next* command's read loop. Matching on `cmd` meant the report
            # was thrown away, `self._positions` never advanced, and every jog
            # recomputed its target from a stale position: press +10 twice and
            # both presses command the same absolute target, so the axis only
            # ever moves once. Match the report itself instead of the command
            # that happens to be in flight.
            if "Count" in line or (cmd.upper().startswith("M114") and "X:" in line):
                parsed = parse_m114(line)
                if parsed:
                    self._positions.update(parsed)
                    # Keep it only for the M114 that asked for it, so a stray
                    # report cannot leak into M503 settings parsing.
                    if cmd.upper().startswith("M114"):
                        lines.append(line)
                    continue

            if line == "ok" or line.startswith("ok "):
                if cmd.upper().startswith("M999"):
                    self._halted = False  # M999 restarts a killed printer
                latency = (time.monotonic() - t0) * 1000.0
                self.last_latency_ms = latency
                return Response(
                    ok=(error_text is None),
                    lines=lines,
                    error=error_text,
                    raw="\n".join(lines),
                    latency_ms=latency,
                )

            lines.append(line)

    def _timeout(self, cmd: str, quiet: bool) -> str:
        """Record a command timeout, unless it is a poll the board was too busy for."""
        text = f"Timeout waiting for ok on '{cmd}'"
        if quiet:
            return text
        self.error_count += 1
        self.last_error = text
        self._log("SYS", text)
        return text

    async def _poll_loop(self) -> None:
        while not self._closing:
            rate = self.cfg.poll_moving_hz if self._moving else self.cfg.poll_idle_hz
            interval = 1.0 / max(0.5, rate)
            # Check for idle transport EOF at 50 ms granularity so unplug triggers fast
            elapsed = 0.0
            while elapsed < interval and not self._closing:
                if self.status == ConnState.READY and self._reader is not None and self._reader.at_eof():
                    await self._handle_transport_drop("EOF from serial port")
                    break
                step = min(0.05, interval - elapsed)
                await asyncio.sleep(step)
                elapsed += step
            if self.status != ConnState.READY or self._held or self._halted:
                continue
            # Never queue M114 behind pending moves or block active queue.
            # While a home/move is in flight the board must be left alone: the
            # queued polls filled Marlin's buffer during G28, drowning the
            # homing switch handling.
            if self._moving or not self._cmd_queue.empty():
                continue
            with suppress(Exception):
                await self.send("M114", timeout=2.0, quiet=True)

    async def home(self, axes: list[str] | None = None) -> None:
        self._moving = True
        try:
            cmd = "G28" if not axes else "G28 " + " ".join(a.upper() for a in axes)
            # Homing has a fast approach plus a slow re-approach; on a long
            # axis that easily exceeds a minute, and 45 s used to time out just
            # before the switch triggered, raising a false MOVE_TIMEOUT.
            try:
                resp = await self.send(cmd, timeout=180.0)
                if not resp.ok:
                    raise ControllerError(resp.error or "Marlin G28 failed")
            except Exception:
                # A late `ok` is still a finished home: accept it when the
                # endstop of a homed axis is now hit, otherwise re-raise.
                letters = [a.upper() for a in (axes or [])]
                try:
                    es = await self.read_endstops()
                except Exception:
                    es = {}
                if not any(
                    es.get(f"{letter.lower()}_{side}")
                    for letter in letters
                    for side in ("min", "max")
                ):
                    raise
            # G90/M114 right after homing are best effort: the board is often
            # still busy finalising the home move and defers them past their
            # deadline. Timing out there must not fail a homing that
            # physically succeeded (it raised MOVE_TIMEOUT before).
            with suppress(Exception):
                await self.send("G90", timeout=5.0)
            # Quiet read: a busy board may defer M114, and a leftover
            # last_error would show a red banner after a successful home.
            with suppress(Exception):
                resp = await self.send("M114", timeout=2.0, quiet=True)
                for line in resp.lines:
                    parsed = parse_m114(line)
                    if parsed:
                        self._positions.update(parsed)
            self.last_error = None
        finally:
            self._moving = False

    # The ring dispenser rides the E axis but is not an extruder: Marlin
    # blocks any single E move longer than EXTRUDE_MAXLENGTH (200 units) with
    # "too long extrusion prevented", and that limit is compile-time only.
    # Long E travel is therefore sent as <=150-unit segments.
    _E_SEGMENT_MAX = 150.0

    async def move(self, axes: dict[str, float], feed: float) -> None:
        if not axes:
            return
        self._moving = True
        try:
            await self.send("G90", timeout=3.0)
            segments: list[dict[str, float]] = []
            e_key = next((k for k in axes if k.upper() == "E"), None)
            if e_key is not None:
                current = float(self._positions.get("E", 0.0))
                total = float(axes[e_key]) - current
                chunks = max(1, math.ceil(abs(total) / self._E_SEGMENT_MAX)) if total else 1
                if chunks > 1:
                    step = total / chunks
                    for i in range(1, chunks + 1):
                        seg: dict[str, float] = (
                            {k: v for k, v in axes.items() if k.upper() != "E"} if i == 1 else {}
                        )
                        seg[e_key] = float(axes[e_key]) if i == chunks else round(current + step * i, 3)
                        segments.append(seg)
            if not segments:
                segments = [dict(axes)]
            for seg in segments:
                parts = [f"{k.upper()}{v:.3f}" for k, v in seg.items()]
                cmd = f"G1 {' '.join(parts)} F{feed:.1f}"
                resp = await self.send(cmd, timeout=15.0)
                if not resp.ok:
                    raise ControllerError(resp.error or f"Marlin move failed: {cmd}")
                for key, value in seg.items():
                    self._positions[key.upper()] = float(value)
        finally:
            pass

    async def wait_idle(self, timeout: float = 30.0) -> None:
        if self._halted:
            raise ControllerError("Marlin is halted (kill); send M999 or reset the board")
        try:
            # M400 alone is not proof of idle on this firmware: it returns ok
            # immediately with E motion still buffered, and the M114 after it
            # is then deferred ("echo:busy") past its 3 s deadline -- which
            # faulted healthy long dispenser moves mid-travel. Poll position
            # (quiet short M114s, retrying through busy deferrals) until two
            # consecutive reads agree, then the planner really is empty.
            with suppress(Exception):
                await self.send("M400", timeout=timeout)
            deadline = time.monotonic() + timeout
            last: dict[str, float] | None = None
            while time.monotonic() < deadline:
                if self.status != ConnState.READY:
                    raise ControllerError(f"{self.name} disconnected while waiting for Idle")
                try:
                    resp = await self.send("M114", timeout=2.0, quiet=True)
                    for line in resp.lines:
                        parsed = parse_m114(line)
                        if parsed:
                            self._positions.update(parsed)
                except Exception:
                    await asyncio.sleep(0.2)
                    continue
                current = {k: self._positions[k] for k in ("X", "Y", "Z", "E") if k in self._positions}
                if current and current == last:
                    return
                last = current
                await asyncio.sleep(0.2)
            raise ControllerError(f"Marlin wait_idle timed out after {timeout}s")
        finally:
            self._moving = False

    async def get_position(self) -> dict[str, float]:
        resp = await self.send("M114", timeout=3.0)
        for line in resp.lines:
            parsed = parse_m114(line)
            if parsed:
                self._positions.update(parsed)
        return dict(self._positions)

    async def set_output(self, pin: int, value: bool) -> None:
        if pin < 0:
            raise ControllerError(f"Cannot command unconfigured TBD pin ({pin}) on Marlin")
        s_val = 255 if value else 0
        resp = await self.send(f"M42 P{pin} S{s_val}", timeout=3.0)
        if not resp.ok:
            raise ControllerError(resp.error or f"M42 failed on pin {pin}")

    async def set_servo(self, index: int, angle: int) -> None:
        if index < 0:
            raise ControllerError(f"Cannot command unconfigured TBD servo index ({index})")
        clamped = max(0, min(180, int(angle)))
        resp = await self.send(f"M280 P{index} S{clamped}", timeout=3.0)
        if not resp.ok:
            raise ControllerError(resp.error or f"M280 failed on servo {index}")

    async def read_endstops(self) -> dict[str, bool]:
        resp = await self.send("M119", timeout=3.0)
        parsed = parse_m119(resp.lines)
        if parsed:
            self._endstops.update(parsed)
        return dict(self._endstops)

    async def read_settings(self, *, force: bool = True) -> dict[str, str]:
        # force=False must NOT send: the diagnostics endpoint polls this every
        # ~1.5 s, and with an empty cache (e.g. after an M92/M500 cleared it,
        # or a board that never answers) that queued an M503 timeout cycle
        # forever -- spamming the log and starving the watchdog/poll loop.
        # Return whatever is cached (possibly empty); explicit refreshes use
        # force=True.
        if not force:
            return dict(self._settings)
        resp = await self.send("M503", timeout=5.0, quiet=True)
        settings: dict[str, str] = {}
        for idx, line in enumerate(resp.lines):
            clean = line.replace("echo:", "").strip()
            if clean:
                key = clean.split(" ", 1)[0]
                if key in settings:
                    key = f"{key}_{idx}"
                settings[key] = clean
        self._settings = settings
        return dict(settings)

    async def hold(self) -> None:
        """Marlin quickstop (M410) halts planned moves cleanly.

        M410 is not a hold: the planner is cleared and Marlin stays ready. So the
        HOLD flag lasts only for this call. It used to stay set, and then the HMI
        showed "Marlin (HOLD)" forever and the position poll stopped.
        """
        self._held = True
        self._moving = False
        try:
            if self.status == ConnState.READY:
                with suppress(Exception):
                    await self.send("M410", timeout=2.0)
        finally:
            self._held = False

    async def resume(self) -> None:
        self._held = False

    async def estop_reset(self) -> None:
        self._held = False
        self._moving = False
        self._m112_triggered = False
        self._settings.clear()
        if self.status == ConnState.READY:
            with suppress(Exception):
                await self.send("M999", timeout=3.0)
        else:
            await self._open_connection()

    async def emergency_stop_m112(self) -> None:
        """Send Marlin M112 immediate emergency stop bypassing queue."""
        self._m112_triggered = True
        self._moving = False
        if self._writer is not None:
            with suppress(Exception):
                self._writer.write(b"M112\n")
                await self._writer.drain()
                self._log("TX", "M112")
