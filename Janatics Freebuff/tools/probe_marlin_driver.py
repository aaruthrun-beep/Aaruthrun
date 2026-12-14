"""Try the real Marlin driver against the real port, outside the HMI.

Run on the board with the HMI stopped:
    python3 ~/janatics/tools/probe_marlin_driver.py
"""

import asyncio
import sys

sys.path.insert(0, "/home/arduino/janatics")

from backend.core.config import SerialControllerConfig  # noqa: E402
from backend.core.logger import SerialLogBuffer  # noqa: E402
from backend.drivers.marlin import MarlinController  # noqa: E402

PORT = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_AL03EGWB-if00-port0"


async def main() -> None:
    cfg = SerialControllerConfig(serial_port=PORT, baudrate=250000)
    buf = SerialLogBuffer("probe", "/tmp")
    ctrl = MarlinController(cfg, buf)
    await ctrl.connect()
    print("status:", ctrl.status, "err:", ctrl.last_error)
    for e in buf.recent(12):
        print("  log", e["dir"], repr(e["line"][:60]))
    try:
        resp = await ctrl.send("M115", timeout=4.0)
        print("M115 ok:", resp.ok, "lines:", resp.lines[:3])
    except Exception as exc:
        print("M115 failed:", type(exc).__name__, exc)
    for e in buf.recent(12):
        print("  log", e["dir"], repr(e["line"][:60]))
    await ctrl.close()


asyncio.run(main())
