"""Loopback / mock serial stream tests for real Marlin and GRBL drivers."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
import pytest

from backend.core.config import SerialControllerConfig
from backend.core.logger import SerialLogBuffer
from backend.drivers.base import ConnState
from backend.drivers.grbl import GrblController, parse_grbl_status
from backend.drivers.marlin import MarlinController, parse_m114, parse_m119


class LoopbackEndpoint:
    """In-memory bidirectional asyncio stream pair mimicking a USB serial port."""

    def __init__(self) -> None:
        self.host_reader = asyncio.StreamReader()
        self.dev_reader = asyncio.StreamReader()
        self.closed = False

        class _Writer:
            def __init__(self, target_reader: asyncio.StreamReader, owner: LoopbackEndpoint) -> None:
                self._target = target_reader
                self._owner = owner

            def write(self, data: bytes) -> None:
                if self._owner.closed:
                    raise OSError("Port closed")
                self._target.feed_data(data)

            async def drain(self) -> None:
                await asyncio.sleep(0)

            def close(self) -> None:
                self._owner.closed = True
                self._target.feed_eof()

            async def wait_closed(self) -> None:
                await asyncio.sleep(0)

        self.host_writer: asyncio.StreamWriter = _Writer(self.dev_reader, self)  # type: ignore[assignment]
        self.dev_writer: asyncio.StreamWriter = _Writer(self.host_reader, self)  # type: ignore[assignment]

    def send_to_host(self, text: str) -> None:
        self.host_reader.feed_data(text.encode("utf-8"))


def test_parsers_m114_m119_grbl() -> None:
    pos = parse_m114("X:42.50 Y:120.00 Z:0.00 E:15.25 Count X:3400 Y:9600 Z:0 E:1220")
    assert pos == {"X": 42.5, "Y": 120.0, "Z": 0.0, "E": 15.25}

    endstops = parse_m119(["x_min: TRIGGERED", "x_max: open", "e_min: open"])
    assert endstops == {"x_min": True, "x_max": False, "e_min": False}

    st7 = parse_grbl_status("<Run|MPos:40.000,35.000,65.000,12.000,0.000,5.000,2.500|FS:4200,0|Pn:XZ>")
    assert st7 is not None
    assert st7["state"] == "Run"
    assert st7["mpos"]["X"] == 40.0
    assert st7["mpos"]["A"] == 12.0
    assert st7["mpos"]["U"] == 2.5
    assert st7["pins"] == "XZ"

    st_wpos = parse_grbl_status("<Hold:0|WPos:10.0,20.0,30.0|WCO:1.0,2.0,3.0>")
    assert st_wpos is not None
    assert st_wpos["state"] == "Hold"
    assert st_wpos["mpos"] == {"X": 11.0, "Y": 22.0, "Z": 33.0}


@pytest.mark.asyncio
async def test_marlin_real_driver_protocol_and_disconnect(tmp_path: Path) -> None:
    loopback = LoopbackEndpoint()
    sent_commands: list[str] = []
    disconnects: list[str] = []
    faults: list[tuple[str, str]] = []

    async def fake_device() -> None:
        loopback.send_to_host("start\necho:Marlin 2.1.2\n")
        while not loopback.closed:
            raw = await loopback.dev_reader.readline()
            if not raw:
                break
            cmd = raw.decode().strip()
            sent_commands.append(cmd)
            if cmd == "G28 X":
                loopback.send_to_host("echo:busy: processing\n")
                await asyncio.sleep(0.03)
                loopback.send_to_host("ok\n")
            elif cmd == "M114":
                loopback.send_to_host("X:120.00 Y:0.00 Z:0.00 E:90.00 Count X:0 Y:0 Z:0\nok\n")
            elif cmd == "M119":
                loopback.send_to_host("x_min: open\ny_min: TRIGGERED\nok\n")
            elif cmd == "M503":
                loopback.send_to_host("echo:  M92 X80.00 Y80.00\nok\n")
            elif cmd == "G1 X999.000 F1000.0":
                loopback.send_to_host("Error:Soft limit exceeded\nok\n")
            else:
                loopback.send_to_host("ok\n")

    dev_task = asyncio.create_task(fake_device())
    cfg = SerialControllerConfig(
        serial_port="/dev/serial/by-id/usb-test-marlin",
        baudrate=115200,
        poll_idle_hz=2.0,
        poll_moving_hz=5.0,
    )
    ctrl = MarlinController(
        cfg,
        SerialLogBuffer("test_marlin", tmp_path),
        stream_factory=lambda _p, _b: (loopback.host_reader, loopback.host_writer),
    )
    ctrl.set_callbacks(
        on_disconnect=lambda name: disconnects.append(name),
        on_fault=lambda code, msg: faults.append((code, msg)),
    )

    await ctrl.connect()
    assert ctrl.status == ConnState.READY

    await ctrl.home(["X"])
    pos = await ctrl.get_position()
    assert pos["X"] == 120.0
    assert pos["E"] == 90.0

    es = await ctrl.read_endstops()
    assert es["y_min"] is True
    assert es["x_min"] is False

    await ctrl.set_output(12, True)
    await ctrl.set_servo(0, 95)
    assert "M42 P12 S255" in sent_commands
    assert "M280 P0 S95" in sent_commands

    settings = await ctrl.read_settings()
    assert any("M92" in v for v in settings.values())

    resp = await ctrl.send("G1 X999.000 F1000.0")
    assert resp.ok is False
    assert faults and faults[0][0] == "MARLIN_ERROR"

    # Simulate physical USB disconnect -> EOF triggers on_disconnect
    loopback.host_reader.feed_eof()
    await asyncio.sleep(0.08)
    assert disconnects == ["marlin"]
    assert ctrl.status == ConnState.DISCONNECTED

    await ctrl.close()
    dev_task.cancel()


@pytest.mark.asyncio
async def test_marlin_long_e_move_is_chunked(tmp_path: Path) -> None:
    """The dispenser rides E but is not an extruder: Marlin blocks single E
    moves over EXTRUDE_MAXLENGTH ("too long extrusion prevented"). A long
    E move must be sent as <=150-unit segments ending at the target."""
    loopback = LoopbackEndpoint()
    sent_commands: list[str] = []

    async def fake_device() -> None:
        loopback.send_to_host("start\necho:Marlin 2.1.3\n")
        while not loopback.closed:
            raw = await loopback.dev_reader.readline()
            if not raw:
                break
            cmd = raw.decode().strip()
            sent_commands.append(cmd)
            if cmd == "M114":
                loopback.send_to_host("X:0.00 Y:0.00 Z:0.00 E:90.00 Count X:0 Y:0 Z:0\nok\n")
            else:
                loopback.send_to_host("ok\n")

    dev_task = asyncio.create_task(fake_device())
    cfg = SerialControllerConfig(
        serial_port="/dev/serial/by-id/usb-test-marlin",
        baudrate=115200,
        poll_idle_hz=2.0,
        poll_moving_hz=5.0,
    )
    ctrl = MarlinController(
        cfg,
        SerialLogBuffer("test_marlin_echunk", tmp_path),
        stream_factory=lambda _p, _b: (loopback.host_reader, loopback.host_writer),
    )
    await ctrl.connect()
    pos = await ctrl.get_position()
    assert pos["E"] == 90.0

    sent_commands.clear()
    await ctrl.move({"E": 3220.0}, feed=1260.0)

    e_moves = [c for c in sent_commands if c.startswith("G1 E")]
    assert e_moves, sent_commands
    prev = 90.0
    for cmd in e_moves:
        value = float(cmd.split("E", 1)[1].split()[0])
        assert abs(value - prev) <= 150.0, cmd
        prev = value
    assert e_moves[-1] == "G1 E3220.000 F1260.0"

    await ctrl.close()
    dev_task.cancel()


@pytest.mark.asyncio
async def test_marlin_late_m114_report_and_quiet_kwarg(tmp_path: Path) -> None:
    """Marlin flushes the M114 position report AFTER the `ok`.

    It therefore lands in the *next* command's read loop. The driver used to
    match the report against the command in flight, threw it away, and kept a
    stale position -- so every jog recomputed the same absolute target and the
    axis only ever moved once.

    Also covers `send(..., quiet=True)`: MarlinController.send() dropped that
    kwarg, raising TypeError inside `suppress(Exception)`, which silently
    killed both the background M114 poll and the watchdog's M105 probe (the
    watchdog then flapped the link every few seconds).
    """
    loopback = LoopbackEndpoint()

    async def fake_device() -> None:
        loopback.send_to_host("start\necho:Marlin 2.1.3\n")
        while not loopback.closed:
            raw = await loopback.dev_reader.readline()
            if not raw:
                break
            cmd = raw.decode().strip()
            if cmd == "M114":
                loopback.send_to_host("ok\n")
                # The report is flushed after the ack, so it is read by whatever
                # command the host sends next.
                await asyncio.sleep(0.02)
                loopback.send_to_host("X:0.00 Y:0.00 Z:0.00 E:10.00 Count X:0 Y:0 Z:0\n")
            else:
                loopback.send_to_host("ok\n")

    dev_task = asyncio.create_task(fake_device())
    cfg = SerialControllerConfig(
        serial_port="/dev/serial/by-id/usb-test-marlin-late-report",
        baudrate=115200,
        poll_idle_hz=0.5,
        poll_moving_hz=0.5,
    )
    ctrl = MarlinController(
        cfg,
        SerialLogBuffer("test_marlin_late", tmp_path),
        stream_factory=lambda _p, _b: (loopback.host_reader, loopback.host_writer),
    )

    await ctrl.connect()
    assert ctrl.status == ConnState.READY

    # Regression: this used to raise TypeError (unexpected keyword 'quiet').
    resp = await ctrl.send("M114", timeout=2.0, quiet=True)
    assert resp.ok is True

    # Let the late report land, then drain it with the next command.
    await asyncio.sleep(0.05)
    await ctrl.send("G90", timeout=2.0)

    pos = await ctrl.cached_position()
    assert pos.get("E") == 10.0, f"late M114 report was dropped, positions={pos}"

    await ctrl.close()
    dev_task.cancel()


@pytest.mark.asyncio
async def test_grbl_real_driver_protocol_and_tbd_guard(tmp_path: Path) -> None:
    # 1. Verify TBD port is never opened as ttyACM0 and enters ERROR state cleanly
    tbd_cfg = SerialControllerConfig(serial_port="/dev/serial/by-id/TBD_GRBL_MEGA_USB_ID")
    tbd_ctrl = GrblController(tbd_cfg, SerialLogBuffer("tbd_grbl", tmp_path))
    await tbd_ctrl.connect()
    assert tbd_ctrl.status == ConnState.ERROR
    await tbd_ctrl.close()

    # 2. Loopback protocol test for Mega GRBL
    loopback = LoopbackEndpoint()
    faults: list[tuple[str, str]] = []
    disconnects: list[str] = []

    async def fake_grbl() -> None:
        state = "Idle"
        mpos = [0.0, 0.0, 0.0]
        buf = bytearray()
        while not loopback.closed:
            chunk = await loopback.dev_reader.read(1)
            if not chunk:
                break
            b = chunk[0]
            if b == ord("?"):
                loopback.send_to_host(f"<{state}|MPos:{mpos[0]:.3f},{mpos[1]:.3f},{mpos[2]:.3f}|FS:0,0>\n")
                continue
            if b == ord("!"):
                state = "Hold"
                continue
            if b == ord("~"):
                state = "Idle"
                continue
            if b == 0x18:
                state = "Idle"
                loopback.send_to_host("Grbl 1.1f ['$' for help]\n")
                continue
            if b == ord("\n"):
                line = buf.decode().strip()
                buf.clear()
                if line == "$H":
                    mpos = [0.0, 0.0, 0.0]
                    state = "Idle"
                    loopback.send_to_host("ok\n")
                elif line == "$$":
                    loopback.send_to_host("$100=80.000\n$101=80.000\nok\n")
                elif line.startswith("G1"):
                    mpos = [40.0, 35.0, 65.0]
                    state = "Idle"
                    loopback.send_to_host("ok\n")
                elif line == "TRIGGER_ALARM":
                    state = "Alarm"
                    loopback.send_to_host("ALARM:1\n")
                else:
                    loopback.send_to_host("ok\n")
            else:
                buf.append(b)

    dev_task = asyncio.create_task(fake_grbl())
    cfg = SerialControllerConfig(
        serial_port="/dev/serial/by-id/usb-test-grbl",
        baudrate=115200,
        poll_idle_hz=2.0,
        poll_moving_hz=8.0,
    )
    ctrl = GrblController(
        cfg,
        SerialLogBuffer("test_grbl", tmp_path),
        stream_factory=lambda _p, _b: (loopback.host_reader, loopback.host_writer),
    )
    ctrl.set_callbacks(
        on_disconnect=lambda name: disconnects.append(name),
        on_fault=lambda code, msg: faults.append((code, msg)),
    )

    await ctrl.connect()
    assert ctrl.status == ConnState.READY

    await ctrl.home()
    await ctrl.move({"X": 40.0, "Y": 35.0, "Z": 65.0}, 4000.0)
    await ctrl.wait_idle(timeout=2.0)
    pos = await ctrl.get_position()
    assert pos["X"] == 40.0 and pos["Y"] == 35.0 and pos["Z"] == 65.0

    settings = await ctrl.read_settings()
    assert settings["$100"] == "80.000"
    tx_before = ctrl.tx_count
    cached_settings = await ctrl.read_settings(force=False)
    assert cached_settings["$100"] == "80.000"
    assert ctrl.tx_count == tx_before
    cached_pos = await ctrl.cached_position()
    assert cached_pos["X"] == 40.0
    assert ctrl.tx_count == tx_before

    await ctrl.hold()
    await asyncio.sleep(0.05)
    await ctrl.send_realtime(b"?")
    await asyncio.sleep(0.05)
    assert ctrl.state_label() == "Hold"
    await ctrl.resume()

    alarm_resp = await ctrl.send("TRIGGER_ALARM")
    assert alarm_resp.ok is False
    assert faults and faults[0][0] == "GRBL_ALARM(1)"

    loopback.host_reader.feed_eof()
    await asyncio.sleep(0.08)
    assert disconnects == ["grbl"]

    await ctrl.close()
    dev_task.cancel()


@pytest.mark.asyncio
async def test_grbl_move_resumes_from_hold(tmp_path: Path) -> None:
    """In Hold the planner is paused, so G90/G1 never get their `ok`. A move
    requested while held must send cycle resume (~) first instead of timing
    out on G90."""
    loopback = LoopbackEndpoint()
    held = {"on": False}

    async def fake_grbl() -> None:
        buf = bytearray()
        while not loopback.closed:
            chunk = await loopback.dev_reader.read(1)
            if not chunk:
                break
            b = chunk[0]
            if b == ord("?"):
                state = "Hold" if held["on"] else "Idle"
                loopback.send_to_host(f"<{state}|MPos:0.000,0.000,0.000|FS:0,0>\n")
                continue
            if b == ord("!"):
                held["on"] = True
                continue
            if b == ord("~"):
                held["on"] = False
                continue
            if b == ord("\n"):
                line = buf.decode().strip()
                buf.clear()
                if held["on"]:
                    continue  # planner paused: queued commands never execute
                loopback.send_to_host("ok\n")
            else:
                buf.append(b)

    dev_task = asyncio.create_task(fake_grbl())
    cfg = SerialControllerConfig(
        serial_port="/dev/serial/by-id/usb-test-grbl",
        baudrate=115200,
        poll_idle_hz=5.0,
        poll_moving_hz=8.0,
    )
    ctrl = GrblController(
        cfg,
        SerialLogBuffer("test_grbl_hold", tmp_path),
        stream_factory=lambda _p, _b: (loopback.host_reader, loopback.host_writer),
    )
    await ctrl.connect()
    await ctrl.hold()
    await asyncio.sleep(0.6)  # let a ? report land with state Hold
    assert ctrl.state_label() == "Hold"

    await ctrl.move({"X": 40.0}, feed=1000.0)

    await ctrl.close()
    dev_task.cancel()


@pytest.mark.asyncio
async def test_marlin_wait_idle_survives_busy_deferred_m114(tmp_path: Path) -> None:
    """M400 returns ok instantly here while E motion is still buffered, and
    M114 replies are deferred (echo:busy) until the move ends. wait_idle must
    poll through the deferrals until position is stable instead of faulting
    on the first 3 s M114 timeout."""
    loopback = LoopbackEndpoint()
    busy_until = {"t": 0.0}

    async def fake_device() -> None:
        loopback.send_to_host("start\necho:Marlin 2.1.3\n")
        while not loopback.closed:
            raw = await loopback.dev_reader.readline()
            if not raw:
                break
            cmd = raw.decode().strip()
            if cmd.startswith("G1"):
                busy_until["t"] = time.monotonic() + 2.5
                loopback.send_to_host("ok\n")
            elif cmd == "M114":
                if time.monotonic() < busy_until["t"]:
                    continue  # deferred while planner busy: no reply at all
                loopback.send_to_host("X:0.00 Y:0.00 Z:0.00 E:-280.00 Count X:0 Y:0 Z:0\nok\n")
            else:
                loopback.send_to_host("ok\n")

    dev_task = asyncio.create_task(fake_device())
    cfg = SerialControllerConfig(
        serial_port="/dev/serial/by-id/usb-test-marlin",
        baudrate=115200,
        poll_idle_hz=2.0,
        poll_moving_hz=5.0,
    )
    ctrl = MarlinController(
        cfg,
        SerialLogBuffer("test_marlin_waitidle", tmp_path),
        stream_factory=lambda _p, _b: (loopback.host_reader, loopback.host_writer),
    )
    await ctrl.connect()
    await ctrl.move({"E": -280.0}, feed=1260.0)
    await ctrl.wait_idle(timeout=15.0)
    assert ctrl._positions.get("E") == -280.0

    await ctrl.close()
    dev_task.cancel()
