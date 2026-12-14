"""Abstract controller, I/O, and vision interfaces (Section 5.1)."""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from enum import Enum
import inspect
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable

import serial_asyncio

if TYPE_CHECKING:
    from backend.core.config import SerialControllerConfig
    from backend.core.logger import SerialLogBuffer


class ConnState(str, Enum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    READY = "READY"
    ERROR = "ERROR"


@dataclass
class Response:
    ok: bool
    lines: list[str] = field(default_factory=list)
    error: str | None = None
    raw: str = ""
    latency_ms: float = 0.0


class ControllerError(RuntimeError):
    """Raised when a controller rejects a command or fails to respond."""


class Controller(ABC):
    """Unified motion/I-O controller interface shared by Marlin, GRBL, and Sim drivers."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.status: ConnState = ConnState.DISCONNECTED
        self.last_error: str | None = None
        self.error_count: int = 0
        self.last_latency_ms: float = 0.0
        self.tx_count: int = 0
        self.rx_count: int = 0
        self.last_rx_ts: float = 0.0
        self._on_disconnect: Callable[[str], Awaitable[None] | None] | None = None
        self._on_fault: Callable[[str, str], Awaitable[None] | None] | None = None

    def set_callbacks(
        self,
        *,
        on_disconnect: Callable[[str], Awaitable[None] | None] | None = None,
        on_fault: Callable[[str, str], Awaitable[None] | None] | None = None,
    ) -> None:
        self._on_disconnect = on_disconnect
        self._on_fault = on_fault

    @abstractmethod
    async def connect(self) -> None:
        """Establish connection (or start reconnect loop) to the controller."""

    @abstractmethod
    async def close(self) -> None:
        """Cleanly shut down tasks and close transport."""

    @abstractmethod
    async def send(self, cmd: str, timeout: float = 5.0) -> Response:
        """Enqueue a single line command and wait for 'ok' / completion."""

    @abstractmethod
    async def home(self, axes: list[str] | None = None) -> None:
        """Home specified physical axes (or all configured axes if None)."""

    @abstractmethod
    async def move(self, axes: dict[str, float], feed: float) -> None:
        """Command an absolute move on physical axes (e.g. {'X': 120.0}) at feed."""

    @abstractmethod
    async def wait_idle(self, timeout: float = 30.0) -> None:
        """Block until active motion planner finishes and axes are idle."""

    @abstractmethod
    async def get_position(self) -> dict[str, float]:
        """Return latest physical axis positions."""

    @abstractmethod
    async def estop_reset(self) -> None:
        """Recover controller state after E-stop release / soft reset."""

    @abstractmethod
    async def hold(self) -> None:
        """Pause/hold active motion safely."""

    @abstractmethod
    async def resume(self) -> None:
        """Resume held motion."""

    async def set_output(self, pin: int, value: bool) -> None:
        """Set a digital/MOSFET output pin (supported on Marlin)."""
        raise NotImplementedError(f"{self.name} does not implement set_output")

    async def set_servo(self, index: int, angle: int) -> None:
        """Command a servo angle (supported on Marlin via M280)."""
        raise NotImplementedError(f"{self.name} does not implement set_servo")

    async def set_pwm(self, pin: int, value: int) -> None:
        """Set a PWM output level, 0..255 (GRBL: M42 P<pin> S<value>)."""
        raise NotImplementedError(f"{self.name} does not implement set_pwm")

    async def read_endstops(self) -> dict[str, bool]:
        """Return endstop triggered flags keyed by switch name."""
        return {}

    async def read_settings(self, *, force: bool = True) -> dict[str, str]:
        """Return controller firmware settings (read-only view for Diagnostics)."""
        return {}

    async def cached_position(self) -> dict[str, float]:
        """Return latest known axis positions without forcing extra serial I/O."""
        return await self.get_position()

    def is_moving(self) -> bool:
        return False

    def state_label(self) -> str:
        return self.status.value

    def get_stats(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status.value,
            "state": self.state_label(),
            "latency_ms": round(self.last_latency_ms, 2),
            "error_count": self.error_count,
            "tx_count": self.tx_count,
            "rx_count": self.rx_count,
            "last_error": self.last_error,
            "last_rx_age_s": round(time.time() - self.last_rx_ts, 2) if self.last_rx_ts else None,
        }

    def get_serial_log(self, limit: int = 150) -> list[dict[str, Any]]:
        return []


@dataclass
class PendingCmd:
    cmd: str
    timeout: float
    future: asyncio.Future[Response]
    # A poll (M105/M114) must not flag the board as faulty when it is late:
    # the board is busy, not broken, and the link watchdog decides that.
    quiet: bool = False


StreamFactory = Callable[[str, int], Any]

# A controller is declared lost only after this many seconds without a single
# reply byte. While silent the watchdog keeps probing; the drop that follows
# schedules the reconnect loop, and the state machine raises its alarm only
# if the link is still down after a further grace period.
REPLY_SILENCE_LIMIT_S = 5.0


class SerialController(Controller):
    """Shared asyncio serial transport, command queue, reconnect loop, and log buffer."""

    def __init__(
        self,
        cfg: SerialControllerConfig,
        log_buffer: SerialLogBuffer | None = None,
        *,
        name: str,
        stream_factory: StreamFactory | None = None,
    ) -> None:
        super().__init__(name=name)
        self.cfg = cfg
        self.log_buffer = log_buffer
        self._stream_factory = stream_factory

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._cmd_queue: asyncio.Queue[PendingCmd] = asyncio.Queue()
        self._worker_task: asyncio.Task[None] | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._closing = False

        self._positions: dict[str, float] = {}
        self._settings: dict[str, str] = {}

    def _log(self, direction: str, line: str) -> None:
        if self.log_buffer:
            self.log_buffer.record(direction, line)

    def _silence_s(self, since: float = 0.0) -> float:
        """Seconds since the last byte arrived (or `since`, if that is later).

        Watchdogs drop the link only after this reaches REPLY_SILENCE_LIMIT_S:
        a busy board or a stalled event loop can miss one probe window without
        being dead, and dropping it then flapped healthy links into alarms.
        """
        return time.time() - max(self.last_rx_ts, since)

    def get_serial_log(self, limit: int = 150) -> list[dict[str, Any]]:
        return self.log_buffer.recent(limit) if self.log_buffer else []

    async def cached_position(self) -> dict[str, float]:
        return dict(self._positions)

    async def _invoke_cb(self, cb: Callable[..., Any] | None, *args: Any) -> None:
        if cb is None:
            return
        res = cb(*args)
        if inspect.isawaitable(res):
            await res

    def _serial_instance(self) -> Any | None:
        """The pyserial port under the asyncio transport (None for sockets)."""
        transport = getattr(self._writer, "transport", None)
        for attr in ("_serial", "serial"):
            port = getattr(transport, attr, None)
            if port is not None:
                return port
        return None

    def _apply_serial_options(self) -> None:
        """Adjust the port right after it opens. Controllers override this."""
        return None

    async def _before_ready(self) -> None:
        pass

    async def _after_ready(self) -> None:
        pass

    def _on_transport_dropped(self, reason: str) -> None:
        pass

    def _extra_tasks(self) -> tuple[asyncio.Task[None] | None, ...]:
        return ()

    async def _command_worker(self) -> None:
        raise NotImplementedError

    async def _poll_loop(self) -> None:
        raise NotImplementedError

    async def connect(self) -> None:
        self._closing = False
        await self._open_connection()
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._command_worker(), name=f"{self.name}-worker")
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll_loop(), name=f"{self.name}-poll")

    async def _open_connection(self) -> None:
        if "TBD_" in self.cfg.serial_port:
            self.status = ConnState.ERROR
            self.last_error = f"Serial port is still a placeholder: {self.cfg.serial_port}"
            self._log("SYS", self.last_error)
            return

        self.status = ConnState.CONNECTING
        try:
            if self._stream_factory is not None:
                res = self._stream_factory(self.cfg.serial_port, self.cfg.baudrate)
                self._reader, self._writer = await res if inspect.isawaitable(res) else res
            else:
                self._reader, self._writer = await serial_asyncio.open_serial_connection(
                    url=self.cfg.serial_port,
                    baudrate=self.cfg.baudrate,
                )
            self._apply_serial_options()
            # Some boards reboot when a control line changes: give them time.
            settle = float(getattr(self, "open_settle_s", 0.0) or 0.0)
            if settle > 0:
                await asyncio.sleep(settle)
            await self._before_ready()
            self.status = ConnState.READY
            self.last_error = None
            self._log("SYS", f"Connected to {self.cfg.serial_port} @ {self.cfg.baudrate}")
            await self._after_ready()
        except Exception as exc:
            self.status = ConnState.DISCONNECTED
            self.error_count += 1
            self.last_error = str(exc)
            self._log("SYS", f"Connect failed: {exc}")
            self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        if not self._closing and (self._reconnect_task is None or self._reconnect_task.done()):
            self._reconnect_task = asyncio.create_task(self._reconnect_loop(), name=f"{self.name}-reconnect")

    async def _reconnect_loop(self) -> None:
        delay = self.cfg.reconnect_initial_s
        while not self._closing and self.status != ConnState.READY:
            await asyncio.sleep(delay)
            if self._closing:
                return
            await self._open_connection()
            delay = min(self.cfg.reconnect_max_s, delay * 2.0)

    async def _handle_transport_drop(self, reason: str) -> None:
        was_ready = self.status == ConnState.READY
        self.status = ConnState.DISCONNECTED
        self.last_error = reason
        self.error_count += 1
        self._settings.clear()
        self._log("SYS", f"Connection lost: {reason}")
        self._on_transport_dropped(reason)
        await self._close_transport()
        if was_ready and not self._closing:
            await self._invoke_cb(self._on_disconnect, self.name)
        self._schedule_reconnect()

    async def _close_transport(self) -> None:
        if self._writer is not None:
            with suppress(Exception):
                self._writer.close()
                await self._writer.wait_closed()
        self._reader = None
        self._writer = None

    async def close(self) -> None:
        self._closing = True
        for task in (self._poll_task, self._worker_task, *self._extra_tasks(), self._reconnect_task):
            if task and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        self._on_transport_dropped("Controller closed")
        while not self._cmd_queue.empty():
            item = self._cmd_queue.get_nowait()
            if not item.future.done():
                item.future.set_exception(ControllerError("Controller closed"))
            self._cmd_queue.task_done()
        await self._close_transport()
        self.status = ConnState.DISCONNECTED

    async def send(self, cmd: str, timeout: float = 5.0, *, quiet: bool = False) -> Response:
        if self.status != ConnState.READY or self._writer is None or self._reader is None:
            raise ControllerError(f"{self.name} is not READY (status={self.status.value})")
        fut: asyncio.Future[Response] = asyncio.get_running_loop().create_future()
        await self._cmd_queue.put(
            PendingCmd(cmd=cmd.strip(), timeout=timeout, future=fut, quiet=quiet)
        )
        # The worker bounds its own wait, but it can be busy behind a long or
        # stuck command. Cap the queue wait too, or an API call hangs forever.
        try:
            return await asyncio.wait_for(fut, timeout=max(1.0, timeout) + 10.0)
        except asyncio.TimeoutError:
            fut.cancel()
            raise ControllerError(
                f"{self.name} did not run '{cmd}' in time (queue busy)"
            ) from None
