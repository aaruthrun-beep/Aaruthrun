"""Real Arduino Mega + GRBL USB-serial driver using pyserial-asyncio.

Serial Protocol Notes (GRBL 1.1 & Mega 5X/6X forks):
- Two distinct traffic classes share the serial stream:
  1. Queued G-code / '$' system lines (`$H`, `$X`, `G1 X10 F1000`, `$$`), sent one
     at a time under a strict send-and-wait-for-`ok`/`error:n` discipline.
  2. Unbuffered single-byte real-time commands (`?`, `!`, `~`, `0x18`), written
     immediately without newline and without waiting for `ok`.
- Because `?` status reports (`<Idle|MPos:0.000,0.000,0.000|FS:0,0>`) and `ALARM:n`
  messages can arrive asynchronously at any time, a single dedicated `_reader_loop`
  demultiplexes incoming lines between status updates, alarms, and the active command.
- Mega GRBL ports (e.g. grbl-Mega-5X) may emit 4, 5, or 6 coordinates in `MPos:` /
  `WPos:` and omit optional fields (`Bf:`, `FS:`, `WCO:`, `Pn:`). The parser tolerates
  variable axis counts cleanly (default mapping X, Y, Z, A, B, C).
"""

from __future__ import annotations

import asyncio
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
    PendingCmd,
    Response,
    SerialController,
    StreamFactory,
)

GRBL_AXIS_ORDER = ("X", "Y", "Z", "A", "B", "C", "U")

GRBL_ALARM_CODES: dict[int, str] = {
    1: "Hard limit triggered. Machine position likely lost due to sudden halt; re-homing recommended.",
    2: "G-code motion target exceeds machine travel.",
    3: "Reset while in motion. Machine position may be lost; re-homing recommended.",
    4: "Probe fail. Probe is not in expected initial state before starting probe cycle.",
    5: "Probe fail. Probe did not contact workpiece within programmed travel.",
    6: "Homing fail. Reset during active homing cycle.",
    7: "Homing fail. Safety door opened during active homing cycle.",
    8: "Homing fail. Cycle failed to clear limit switch when pulling off.",
    9: "Homing fail. Could not find limit switch within search distance.",
    10: "Homing fail. Dual-axis squaring limit switch mismatch.",
    11: "Homing fail. Unconfigured or unsupported homing axis on Mega fork.",
}

GRBL_ERROR_CODES: dict[int, str] = {
    1: "G-code words consist of a letter and a value. Letter was not found.",
    2: "Numeric value format is not valid or missing an expected value.",
    3: "Grbl '$' system command was not recognized or supported.",
    4: "Negative value received for an expected positive value.",
    5: "Homing cycle is not enabled via settings ($22).",
    6: "Minimum step pulse time must be greater than 3usec.",
    7: "EEPROM read failed. Reset and restored to default values.",
    8: "Grbl '$' command cannot be used unless Grbl is IDLE.",
    9: "G-code locked out during alarm or jog state.",
    10: "Soft limits cannot be enabled without homing also enabled.",
    11: "Max characters per line exceeded. Line was not processed.",
    12: "Grbl '$' setting value exceeds the maximum step rate supported.",
    13: "Safety door detected as opened and door state initiated.",
    14: "Build info or startup line exceeded EEPROM line length limit.",
    15: "Jog target exceeds machine travel. Command ignored.",
    16: "Jog command with no '=' or contains prohibited g-code.",
    17: "Laser mode requires PWM output.",
    20: "Unsupported or invalid g-code command found in block.",
    21: "More than one g-code command from same modal group found in block.",
    22: "Feed rate has not yet been set or is undefined.",
    23: "G-code command in block requires an integer value.",
    24: "Two G-code commands that both require the use of the XYZ axis words were detected.",
    25: "A G-code word was repeated in the block.",
    26: "A G-code command implicitly or explicitly requires XYZ axis words in the block.",
    27: "N line number value is not within the valid range of 1 - 9,999,999.",
    28: "A G-code command was sent, but is missing some required P or L value words.",
    29: "Grbl supports six work coordinate systems G54-G59.",
    30: "The G53 G-code command requires either a G0 seek or G1 linear motion mode.",
    31: "There are unused axis words in the block and G80 motion mode cancel is active.",
    32: "A G2 or G3 arc was commanded but there are no XYZ axis words in the selected plane.",
    33: "The motion command has an invalid target.",
    34: "A G2 or G3 arc calculation failed.",
    35: "A G2 or G3 arc is missing an I, J, or K offset in the selected plane.",
    36: "There are unused, leftover G-code words that aren't used by any command.",
    37: "The G43.1 dynamic tool length offset command cannot apply to an axis other than Z.",
    38: "Tool number greater than max supported value.",
}

_SETTING_RE = re.compile(r"^(\$\d+)=(.+)$")
_ERROR_RE = re.compile(r"^error:(\d+)$", re.IGNORECASE)
_ALARM_RE = re.compile(r"^ALARM:(\d+)$", re.IGNORECASE)


def parse_grbl_status(line: str, prev_wco: dict[str, float] | None = None) -> dict[str, Any] | None:
    """Tolerantly parse GRBL `<State|MPos:...|FS:...>` or legacy `<State,MPos:...>` report."""
    stripped = line.strip()
    if not (stripped.startswith("<") and stripped.endswith(">")):
        return None
    body = stripped[1:-1]
    parts = body.split("|") if "|" in body else body.split(",")
    if not parts:
        return None

    raw_state = parts[0].split(":", 1)[0].strip()
    state_norm = raw_state.capitalize() if raw_state else "Unknown"
    mpos: dict[str, float] = {}
    wpos: dict[str, float] = {}
    wco: dict[str, float] = dict(prev_wco or {})
    pins = ""
    feed = 0.0

    for token in parts[1:]:
        if ":" not in token:
            continue
        k, v = token.split(":", 1)
        key = k.strip()
        vals = v.strip().split(",")
        if key == "MPos":
            for idx, num in enumerate(vals):
                if idx < len(GRBL_AXIS_ORDER):
                    with suppress(ValueError):
                        mpos[GRBL_AXIS_ORDER[idx]] = float(num)
        elif key == "WPos":
            for idx, num in enumerate(vals):
                if idx < len(GRBL_AXIS_ORDER):
                    with suppress(ValueError):
                        wpos[GRBL_AXIS_ORDER[idx]] = float(num)
        elif key == "WCO":
            for idx, num in enumerate(vals):
                if idx < len(GRBL_AXIS_ORDER):
                    with suppress(ValueError):
                        wco[GRBL_AXIS_ORDER[idx]] = float(num)
        elif key == "FS" and vals:
            with suppress(ValueError):
                feed = float(vals[0])
        elif key == "Pn":
            pins = v.strip()

    if not mpos and wpos:
        for ax, val in wpos.items():
            mpos[ax] = val + wco.get(ax, 0.0)

    return {
        "state": state_norm,
        "raw_state": parts[0],
        "mpos": mpos,
        "wpos": wpos,
        "wco": wco,
        "pins": pins,
        "feed": feed,
    }


class GrblController(SerialController):
    """Asyncio Arduino Mega + GRBL driver with real-time status/hold/resume & demuxed RX."""

    def __init__(
        self,
        cfg: SerialControllerConfig,
        log_buffer: SerialLogBuffer | None = None,
        *,
        name: str = "grbl",
        stream_factory: StreamFactory | None = None,
    ) -> None:
        super().__init__(cfg, log_buffer, name=name, stream_factory=stream_factory)
        self._active_cmd: PendingCmd | None = None
        self._active_lines: list[str] = []
        self._active_t0: float = 0.0
        self._reader_task: asyncio.Task[None] | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self._ready_since: float = 0.0

        self._grbl_state: str = "Unknown"
        self._positions = {"X": 0.0, "Y": 0.0, "Z": 0.0, "A": 0.0, "B": 0.0, "C": 0.0, "U": 0.0}
        self._wco: dict[str, float] = {}
        self._pins: str = ""
        self._status_event = asyncio.Event()
        # The 500 ms status poll is not logged line by line, or the console would
        # flood. One request and one reply per second still show the link is
        # alive, and a reply without its request is visible too (separate clocks).
        self._poll_tx_ts: float = 0.0
        self._poll_rx_ts: float = 0.0

    def _log_poll(self, direction: str, line: str) -> None:
        now = time.time()
        field = "_poll_rx_ts" if direction.startswith("RX") else "_poll_tx_ts"
        if now - getattr(self, field) < 1.0:
            return
        setattr(self, field, now)
        self._log(direction, line)

    def is_moving(self) -> bool:
        return self._grbl_state in ("Run", "Home", "Jog")

    def state_label(self) -> str:
        if self.status != ConnState.READY:
            return self.status.value
        return self._grbl_state

    def _extra_tasks(self) -> tuple[asyncio.Task[None] | None, ...]:
        return (self._reader_task, self._watchdog_task)

    async def _after_ready(self) -> None:
        self._grbl_state = "Idle"
        self._ready_since = time.time()
        if self._reader_task is None or self._reader_task.done():
            self._reader_task = asyncio.create_task(self._reader_loop(), name=f"{self.name}-rx")
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._watchdog_loop(), name=f"{self.name}-watchdog")
        await self.send_realtime(b"?")

    async def _watchdog_loop(self) -> None:
        """Drop and reconnect when the board stops answering.

        A dead socket to the serial proxy does not always raise: writes are
        accepted and nothing comes back. So watch the silence itself: the
        link is dropped only after REPLY_SILENCE_LIMIT_S (5 s) with no reply
        byte at all, probing once more before giving up. The old single
        2.5 s probe window dropped healthy links whenever the board or the
        event loop was briefly busy. A drop schedules the reconnect loop,
        which keeps trying until the board answers again.
        """
        while not self._closing:
            await asyncio.sleep(1.0)
            if self.status != ConnState.READY:
                continue
            if self._reader is not None and self._reader.at_eof():
                await self._handle_transport_drop("EOF from GRBL link")
                continue
            # A queued command (e.g. $H homing, a long move) legitimately keeps
            # the board busy without answering for a while: never drop it then.
            if self._active_cmd is not None:
                continue
            if self._silence_s(self._ready_since) < REPLY_SILENCE_LIMIT_S:
                continue
            before = self.last_rx_ts
            await self.send_realtime(b"?")
            await asyncio.sleep(1.0)
            if (
                self.status == ConnState.READY
                and self.last_rx_ts == before
                and self._silence_s(self._ready_since) >= REPLY_SILENCE_LIMIT_S
            ):
                await self._handle_transport_drop("GRBL stopped answering (no reply for 5 s)")

    def _on_transport_dropped(self, reason: str) -> None:
        self._grbl_state = "Unknown"
        if self._active_cmd and not self._active_cmd.future.done():
            self._active_cmd.future.set_exception(ControllerError(f"{self.name} disconnected: {reason}"))
            self._active_cmd = None

    async def send_realtime(self, byte_cmd: bytes) -> None:
        """Send an unbuffered GRBL real-time command (`?`, `!`, `~`, `0x18`) immediately."""
        if self.status != ConnState.READY or self._writer is None:
            return
        try:
            self._writer.write(byte_cmd)
            await self._writer.drain()
            self.tx_count += 1
            if byte_cmd == b"?":
                self._log_poll("TX-RT", "?")
            else:
                label = repr(byte_cmd) if byte_cmd == b"\x18" else byte_cmd.decode("ascii", errors="replace")
                self._log("TX-RT", label)
        except Exception as exc:
            await self._handle_transport_drop(f"Real-time TX error: {exc}")

    async def _reader_loop(self) -> None:
        while not self._closing and self._reader is not None:
            try:
                raw = await self._reader.readline()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self._handle_transport_drop(f"RX error: {exc}")
                return

            if not raw:
                await self._handle_transport_drop("EOF from serial port")
                return

            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue

            self.rx_count += 1
            self.last_rx_ts = time.time()

            # 1. Status report <Idle|MPos:...|FS:...>
            if line.startswith("<") and line.endswith(">"):
                self._log_poll("RX-ST", line)
                parsed = parse_grbl_status(line, self._wco)
                if parsed:
                    self._grbl_state = parsed["state"]
                    if parsed["mpos"]:
                        self._positions.update(parsed["mpos"])
                    self._wco = parsed["wco"]
                    self._pins = parsed["pins"]
                    self._status_event.set()
                continue

            self._log("RX", line)

            # 2. Asynchronous ALARM:n
            alarm_match = _ALARM_RE.match(line)
            if alarm_match:
                alarm_num = int(alarm_match.group(1))
                desc = GRBL_ALARM_CODES.get(alarm_num, "Unknown GRBL alarm")
                self._grbl_state = "Alarm"
                self.error_count += 1
                self.last_error = f"ALARM:{alarm_num} ({desc})"
                await self._invoke_cb(self._on_fault, f"GRBL_ALARM({alarm_num})", desc)
                if self._active_cmd and not self._active_cmd.future.done():
                    self._active_cmd.future.set_result(
                        Response(
                            ok=False,
                            lines=list(self._active_lines) + [line],
                            error=self.last_error,
                            raw="\n".join(self._active_lines + [line]),
                            latency_ms=(time.monotonic() - self._active_t0) * 1000.0,
                        )
                    )
                    self._active_cmd = None
                continue

            # 3. Settings lines ($0=10)
            sm = _SETTING_RE.match(line)
            if sm:
                self._settings[sm.group(1)] = sm.group(2).strip()

            # 4. Command completion (`ok` or `error:n`)
            if line == "ok":
                if self._active_cmd and not self._active_cmd.future.done():
                    self._active_cmd.future.set_result(
                        Response(
                            ok=True,
                            lines=list(self._active_lines),
                            raw="\n".join(self._active_lines),
                            latency_ms=(time.monotonic() - self._active_t0) * 1000.0,
                        )
                    )
                    self._active_cmd = None
                continue

            err_match = _ERROR_RE.match(line)
            if err_match:
                err_num = int(err_match.group(1))
                err_desc = GRBL_ERROR_CODES.get(err_num, "Unknown GRBL error")
                msg = f"error:{err_num} ({err_desc})"
                self.error_count += 1
                self.last_error = msg
                if self._active_cmd and not self._active_cmd.future.done():
                    self._active_cmd.future.set_result(
                        Response(
                            ok=False,
                            lines=list(self._active_lines) + [line],
                            error=msg,
                            raw="\n".join(self._active_lines + [line]),
                            latency_ms=(time.monotonic() - self._active_t0) * 1000.0,
                        )
                    )
                    self._active_cmd = None
                continue

            # Collect informational lines (e.g. $$ settings, $I build info)
            if self._active_cmd is not None:
                self._active_lines.append(line)

    async def send(self, cmd: str, timeout: float = 5.0) -> Response:
        if cmd.strip().startswith("$") and "=" in cmd:
            self._settings.clear()
        return await super().send(cmd, timeout=timeout)

    async def _command_worker(self) -> None:
        while not self._closing:
            pending = await self._cmd_queue.get()
            try:
                if self.status != ConnState.READY or self._writer is None:
                    raise ControllerError(f"{self.name} transport unavailable")
                self._active_cmd = pending
                self._active_lines = []
                self._active_t0 = time.monotonic()

                wire = f"{pending.cmd}\n".encode("ascii", errors="replace")
                self._writer.write(wire)
                await self._writer.drain()
                self.tx_count += 1
                self._log("TX", pending.cmd)

                resp = await asyncio.wait_for(asyncio.shield(pending.future), timeout=pending.timeout)
                self.last_latency_ms = resp.latency_ms
            except asyncio.TimeoutError:
                self.error_count += 1
                self.last_error = f"Timeout waiting for ok on '{pending.cmd}'"
                if not pending.future.done():
                    pending.future.set_exception(ControllerError(self.last_error))
                self._active_cmd = None
            except Exception as exc:
                if not pending.future.done():
                    pending.future.set_exception(exc)
                self._active_cmd = None
            finally:
                self._cmd_queue.task_done()

    async def _poll_loop(self) -> None:
        while not self._closing:
            rate = self.cfg.poll_moving_hz if self.is_moving() else self.cfg.poll_idle_hz
            await asyncio.sleep(1.0 / max(0.5, rate))
            if self.status == ConnState.READY:
                await self.send_realtime(b"?")

    async def _resume_if_held(self) -> None:
        """Send cycle resume when the board reports Hold.

        In Hold the GRBL planner is paused, so queued line commands (G90,
        G1, $H) never execute and simply time out waiting for `ok` -- while
        realtime `?` reports keep flowing, which made the link look healthy
        as errors piled up. Any explicit motion request resumes first.
        """
        if self._grbl_state == "Hold":
            await self.resume()

    async def home(self, axes: list[str] | None = None) -> None:
        if self._grbl_state == "Alarm":
            await self.send("$X", timeout=3.0)
        # $H is only accepted while IDLE: wait out any queued motion (a return
        # move from a previous search left the board in Run and $H failed with
        # error:8).
        deadline = time.monotonic() + 60.0
        while self.status == ConnState.READY and time.monotonic() < deadline:
            await self.send_realtime(b"?")
            await asyncio.sleep(0.25)
            if self._grbl_state in ("Idle", "Hold"):
                break
        await self._resume_if_held()
        # GRBL 1.2 accepts axis letters after $H ($HX, $HXY, ...): home only
        # the requested axes instead of every configured one.
        cmd = "$H" + "".join(a.upper() for a in axes) if axes else "$H"
        resp = await self.send(cmd, timeout=180.0)
        if not resp.ok:
            raise ControllerError(resp.error or "GRBL $H homing failed")
        # Best effort: the board can be busy right after homing.
        with suppress(Exception):
            await self.send("G90", timeout=5.0)
        await self.send_realtime(b"?")

    async def move(self, axes: dict[str, float], feed: float) -> None:
        if not axes:
            return
        if self._grbl_state == "Alarm":
            raise ControllerError("GRBL is in Alarm state ($X unlock and $H home required)")
        await self._resume_if_held()
        await self.send("G90", timeout=3.0)
        parts = [f"{k.upper()}{v:.3f}" for k, v in axes.items()]
        cmd = f"G1 {' '.join(parts)} F{feed:.1f}"
        resp = await self.send(cmd, timeout=15.0)
        if not resp.ok:
            raise ControllerError(resp.error or f"GRBL move failed: {cmd}")
        self._grbl_state = "Run"

    async def wait_idle(self, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.status != ConnState.READY:
                raise ControllerError(f"{self.name} disconnected while waiting for Idle")
            if self._grbl_state == "Alarm":
                raise ControllerError(self.last_error or "GRBL entered Alarm state during move")
            if self._grbl_state == "Idle":
                return
            self._status_event.clear()
            await self.send_realtime(b"?")
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._status_event.wait(), timeout=0.15)
        raise ControllerError(f"{self.name} wait_idle timed out after {timeout}s (state={self._grbl_state})")

    async def get_position(self) -> dict[str, float]:
        await self.send_realtime(b"?")
        return dict(self._positions)

    async def hold(self) -> None:
        await self.send_realtime(b"!")
        self._grbl_state = "Hold"

    async def resume(self) -> None:
        await self.send_realtime(b"~")
        await self.send_realtime(b"?")

    async def estop_reset(self) -> None:
        self._settings.clear()
        if self.status != ConnState.READY:
            await self._open_connection()
            return
        await self.send_realtime(b"\x18")
        await asyncio.sleep(0.2)
        if self._grbl_state == "Alarm":
            with suppress(Exception):
                await self.send("$X", timeout=3.0)
        await self.send_realtime(b"?")

    async def read_endstops(self) -> dict[str, bool]:
        # GRBL reports triggered limit pins in status Pn:XYZ
        return {
            "x_limit": "X" in self._pins,
            "y_limit": "Y" in self._pins,
            "z_limit": "Z" in self._pins,
            "door": "D" in self._pins,
            "probe": "P" in self._pins,
        }

    def command_pending(self) -> bool:
        """True while a queued command waits for its `ok`/`error` reply.

        The limit stream uses this to stay out of the way, so a 50 Hz `?`
        poll never delays a jog, home or settings command.
        """
        return self._active_cmd is not None

    def pins_snapshot(self) -> str:
        """Last raw `Pn:` field from a status report (e.g. "XYZ").

        The reader loop stores it on every `<...>` line, so a 50 Hz stream only
        has to send `?` and read this back.
        """
        return self._pins

    def limit_state(self) -> dict[str, bool]:
        """Per-axis limit flags from the last `Pn:` field."""
        pins = self._pins or ""
        return {axis: axis in pins for axis in ("X", "Y", "Z", "A", "B", "C")}

    async def read_settings(self, *, force: bool = True) -> dict[str, str]:
        # force=False returns the cache without sending (see Marlin driver):
        # diagnostics polls this continuously, and re-sending $$ on an empty
        # cache queues a timeout cycle behind every poll.
        if not force:
            return dict(self._settings)
        resp = await self.send("$$", timeout=5.0)
        if not resp.ok:
            raise ControllerError(resp.error or "Failed to read GRBL settings")
        return dict(self._settings)

    async def set_output(self, pin: int, value: bool) -> None:
        """Valve / MOSFET output on the Mega: M42 P<index> S<0|255>."""
        if pin < 0:
            raise ControllerError(f"{self.name} output pin is not configured (pin={pin})")
        resp = await self.send(f"M42 P{int(pin)} S{255 if value else 0}", timeout=5.0)
        if not resp.ok:
            raise ControllerError(resp.error or f"GRBL output M42 P{pin} failed")

    async def set_pwm(self, pin: int, value: int) -> None:
        """PWM level on an output pin: M42 P<pin> S<0..255>."""
        if pin < 0:
            raise ControllerError(f"{self.name} PWM pin is not configured (pin={pin})")
        level = max(0, min(255, int(value)))
        resp = await self.send(f"M42 P{int(pin)} S{level}", timeout=5.0)
        if not resp.ok:
            raise ControllerError(resp.error or f"GRBL PWM M42 P{pin} failed")

    async def set_servo(self, index: int, angle: int) -> None:
        """Servo angle on the Mega: M280 P<index> S<degrees>."""
        angle = max(0, min(180, int(angle)))
        resp = await self.send(f"M280 P{int(index)} S{angle}", timeout=5.0)
        if not resp.ok:
            raise ControllerError(resp.error or f"GRBL servo M280 P{index} failed")
