"""Real camera background reader (never blocks asyncio event loop)."""

from __future__ import annotations

import glob as _glob
import shutil
import subprocess
import threading
import time
from typing import Any

import cv2
import numpy as np

from backend.core.config import VisionConfig
from backend.drivers.base import ConnState


def _tcp_port_from_url(url: str) -> int | None:
    try:
        if url.startswith("tcp://"):
            return int(url.rsplit(":", 1)[-1].split("/")[0])
    except Exception:
        return None
    return None


def _find_adb() -> str | None:
    found = shutil.which("adb")
    if found:
        return found
    for pattern in (
        "/home/arduino/.arduino15/internal/arduino_adb_*/adb",
        "/usr/lib/android-sdk/platform-tools/adb",
        "/opt/android-sdk/platform-tools/adb",
    ):
        hits = sorted(_glob.glob(pattern))
        for hit in hits:
            try:
                open(hit, "rb").close()
                return hit
            except Exception:
                continue
    return None


def ensure_usb_avc_forward(url: str) -> None:
    """Best effort: set up adb forward for a local tcp:// phone AVC URL.

    The phone sends H.264 on its own port 8899. adb forward exposes that
    port on this host. The desktop reliable viewer does the same job on PC.
    This helper is a no-op for http MJPEG URLs and when adb is missing.
    """
    port = _tcp_port_from_url(url)
    if port is None:
        return
    adb = _find_adb()
    if not adb:
        return
    try:
        subprocess.run(
            [adb, "forward", f"tcp:{port}", f"tcp:{port}"],
            capture_output=True,
            timeout=8,
            check=False,
        )
    except Exception:
        return


def stretch_up(frame: np.ndarray, scale: float) -> np.ndarray:
    """Make a ring that is seen at an angle round again.

    A camera that looks at the plate from the side turns the round bearing into
    a wide ellipse. Stretching the picture up by the same ratio turns the ring
    back into a circle, so one radius fits all the way round it.
    """
    if not scale or abs(float(scale) - 1.0) < 0.01:
        return frame
    h, w = frame.shape[:2]
    new_h = int(round(h * float(scale)))
    if new_h <= 0 or new_h == h:
        return frame
    return cv2.resize(frame, (w, new_h), interpolation=cv2.INTER_LINEAR)


def _open_capture(url: str) -> cv2.VideoCapture:
    """Open a camera/video URL with OpenCV defaults that fit live streams."""
    cap = cv2.VideoCapture(url)
    # Keep the latest frame and do not wait long when the stream is gone.
    try:
        if hasattr(cv2, "CAP_PROP_BUFFERSIZE"):
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    except Exception:
        pass
    try:
        if hasattr(cv2, "CAP_PROP_OPEN_TIMEOUT_MSEC"):
            cap.set(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000)
    except Exception:
        pass
    try:
        if hasattr(cv2, "CAP_PROP_READ_TIMEOUT_MSEC"):
            cap.set(cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000)
    except Exception:
        pass
    return cap


class MjpegVisionSource:
    """Dedicated background thread consuming a live camera stream."""

    def __init__(self, cfg: VisionConfig) -> None:
        self.cfg = cfg
        self.status: ConnState = ConnState.DISCONNECTED
        self.last_error: str | None = None
        self.frame_count: int = 0
        self.last_frame_ts: float = 0.0

        self._lock = threading.Lock()
        self._latest_frame: np.ndarray | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def update_config(self, cfg: VisionConfig) -> None:
        self.cfg = cfg

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._capture_loop, name="vision-capture", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self.status = ConnState.DISCONNECTED

    def _capture_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            url = (self.cfg.stream_url or "").strip()
            if not url or "TBD_" in url:
                self.status = ConnState.ERROR
                self.last_error = f"Camera stream URL is still a placeholder: {url}"
                time.sleep(2.0)
                continue

            self.status = ConnState.CONNECTING
            ensure_usb_avc_forward(url)
            cap = _open_capture(url)
            if not cap.isOpened():
                self.status = ConnState.DISCONNECTED
                self.last_error = f"Unable to open camera stream at {url}"
                cap.release()
                time.sleep(backoff)
                backoff = min(10.0, backoff * 2.0)
                continue

            backoff = 1.0
            self.status = ConnState.READY
            self.last_error = None
            try:
                while not self._stop_event.is_set():
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        self.status = ConnState.DISCONNECTED
                        self.last_error = "Camera stream read interrupted"
                        break
                    frame = stretch_up(frame, getattr(self.cfg, "aspect_y_scale", 1.0))
                    with self._lock:
                        self._latest_frame = frame
                        self.last_frame_ts = time.time()
                        self.frame_count += 1
            finally:
                cap.release()

    def get_latest_frame(self) -> np.ndarray | None:
        if self.status != ConnState.READY:
            return None
        with self._lock:
            return None if self._latest_frame is None else self._latest_frame.copy()

    def get_stats(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "stream_url": self.cfg.stream_url,
            "frame_count": self.frame_count,
            "last_frame_age_s": round(time.time() - self.last_frame_ts, 2) if self.last_frame_ts else None,
            "last_error": self.last_error,
        }
