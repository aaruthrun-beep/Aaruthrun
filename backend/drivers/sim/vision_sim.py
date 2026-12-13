"""Simulated ESP32-CAM frame source generating realistic bearing inspection frames.

Supports:
- Synthesizing glass-bed bearing images (PASS or specific defect modes) that genuinely
  exercise bearing_vision.bearing_cv OpenCV edge/crown/ball/orientation checks.
- Replaying real sample images from `sim_sample_dir` if configured.
"""

from __future__ import annotations

from functools import lru_cache
import math
from pathlib import Path
import random
import threading
import time
from typing import Any, Literal

import cv2
import numpy as np

from backend.core.config import VisionConfig
from backend.drivers.base import ConnState

SimDefectMode = Literal["auto", "pass", "missing_ball", "missing_spacer", "skewed_balls", "empty_bed"]
_RNG = np.random.default_rng()


@lru_cache(maxsize=4)
def _base_bed_bg(width: int, height: int, cx: int, cy: int) -> np.ndarray:
    yy, xx = np.ogrid[:height, :width]
    dist = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    halo = np.clip(1.0 - dist / 280.0, 0.0, 1.0)
    bg = np.zeros((height, width, 3), dtype=np.uint8)
    bg[:, :, 0] = (32 + halo * 22).astype(np.uint8)
    bg[:, :, 1] = (36 + halo * 24).astype(np.uint8)
    bg[:, :, 2] = (40 + halo * 24).astype(np.uint8)
    bg.setflags(write=False)
    return bg


def synthesize_bearing_frame(
    cfg: VisionConfig,
    defect: Literal["pass", "missing_ball", "missing_spacer", "skewed_balls", "empty_bed"] = "pass",
    width: int = 640,
    height: int = 480,
    seed: int | None = None,
) -> np.ndarray:
    """Generate a synthetic 640x480 glass-bed bearing image matching calibrated ROI.

    Pass a seed to get the same picture every time; without one the ball jitter
    changes on each call.
    """
    rng = random.Random(seed)
    cx, cy = cfg.roi.cx, cfg.roi.cy
    r_in, r_out = cfg.roi.r_inner, cfg.roi.r_outer
    r_mid = (r_in + r_out) // 2

    # Dark anti-reflective glass bed background with cached LED radial illumination
    base = _base_bed_bg(width, height, cx, cy).copy()

    if defect == "empty_bed":
        # Subtle glass reflections only
        cv2.circle(base, (cx, cy), r_out + 30, (48, 52, 56), 1)
        return base

    # Outer steel bearing ring (clear of raceway annulus [r_in, r_out] so ring faces don't merge with balls)
    cv2.circle(base, (cx, cy), r_out + 24, (175, 180, 186), -1, cv2.LINE_AA)
    cv2.circle(base, (cx, cy), r_out + 24, (220, 225, 230), 2, cv2.LINE_AA)
    cv2.circle(base, (cx, cy), r_out + 4, (88, 92, 96), -1, cv2.LINE_AA)

    # Glass-bed lit raceway cavity (75 < V < 115 so it neither fakes dark crown nor specular ball)
    cv2.circle(base, (cx, cy), r_out + 2, (84, 88, 92), -1, cv2.LINE_AA)

    # Inner steel bearing ring (kept inside r_in - 4 so inner wall stays outside metallic ball mask)
    cv2.circle(base, (cx, cy), max(14, r_in - 3), (175, 180, 186), -1, cv2.LINE_AA)
    cv2.circle(base, (cx, cy), max(10, r_in - 26), (34, 38, 42), -1, cv2.LINE_AA)
    cv2.circle(base, (cx, cy), max(14, r_in - 3), (225, 230, 235), 2, cv2.LINE_AA)

    # Black polymer spacer crown inside raceway annulus (unless missing_spacer defect)
    if defect != "missing_spacer":
        crown_thickness = max(14, int((r_out - r_in) * 0.58))
        cv2.circle(base, (cx, cy), r_mid, (26, 26, 28), crown_thickness, cv2.LINE_AA)

    # 7 steel balls seated in raceway
    expected = max(1, cfg.thresholds.expected_ball_count)
    angle_offset = rng.uniform(0.0, 360.0)
    if defect == "missing_ball":
        angles = [angle_offset + i * (360.0 / expected) for i in range(expected - 1)]
    elif defect == "skewed_balls":
        # Bunch balls together on one side so angular uniformity drops well below threshold
        angles = [angle_offset + i * 31.0 for i in range(expected)]
    else:
        angles = [angle_offset + i * (360.0 / expected) + rng.uniform(-1.5, 1.5) for i in range(expected)]

    ball_radius = max(9, min(14, (r_out - r_in) // 2 - 4))
    for ang in angles:
        rad = math.radians(ang)
        bx = int(round(cx + r_mid * math.cos(rad)))
        by = int(round(cy + r_mid * math.sin(rad)))
        # Shaded metallic ball shell (V < 115) + crisp bright specular highlight (V=242)
        cv2.circle(base, (bx, by), ball_radius, (86, 90, 96), -1, cv2.LINE_AA)
        cv2.circle(base, (bx, by), ball_radius, (54, 58, 64), 1, cv2.LINE_AA)
        cv2.circle(
            base,
            (bx - max(1, ball_radius // 5), by - max(1, ball_radius // 5)),
            max(5, int(ball_radius * 0.65)),
            (238, 240, 244),
            -1,
            cv2.LINE_AA,
        )

    # Light realistic sensor noise
    noise = _RNG.integers(-4, 5, size=base.shape, dtype=np.int16)
    return np.clip(base.astype(np.int16) + noise, 0, 255).astype(np.uint8)


class SimVisionSource:
    """Simulated camera thread keeping latest synthetic or replayed frame."""

    def __init__(self, cfg: VisionConfig) -> None:
        self.cfg = cfg
        self.status: ConnState = ConnState.DISCONNECTED
        self.last_error: str | None = None
        self.fps: float = 15.0
        self.frame_count: int = 0
        self.last_frame_ts: float = 0.0
        self.defect_mode: SimDefectMode = "auto"

        self._lock = threading.Lock()
        self._latest_frame: np.ndarray | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._sample_paths: list[Path] = []
        self._sample_idx = 0
        self._rng = random.Random()
        self._force_next_defect: Literal["pass", "missing_ball", "missing_spacer", "skewed_balls", "empty_bed"] | None = None

    def update_config(self, cfg: VisionConfig) -> None:
        self.cfg = cfg
        self._load_samples()

    def _load_samples(self) -> None:
        self._sample_paths = []
        if self.cfg.sim_sample_dir:
            p = Path(self.cfg.sim_sample_dir)
            if p.exists() and p.is_dir():
                self._sample_paths = sorted(
                    f for f in p.iterdir() if f.suffix.lower() in {".jpg", ".jpeg", ".png", ".bmp"}
                )

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._load_samples()
        self._stop_event.clear()
        self.status = ConnState.READY
        self.last_error = None
        # Generate an immediate first frame synchronously
        self._latest_frame = self._produce_frame("pass")
        self.last_frame_ts = time.time()
        self._thread = threading.Thread(target=self._run_loop, name="sim-vision", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self.status = ConnState.DISCONNECTED

    def simulate_disconnect(self) -> None:
        self.status = ConnState.DISCONNECTED
        self.last_error = "Simulated camera stream lost"

    def simulate_reconnect(self) -> None:
        self.status = ConnState.READY
        self.last_error = None
        self.last_frame_ts = time.time()

    def prepare_next_inspection_frame(self) -> None:
        """Pick PASS/FAIL according to sim_pass_probability (or defect_mode) for the next cycle."""
        if self.status != ConnState.READY:
            return
        if self.defect_mode != "auto":
            choice = self.defect_mode
        else:
            if self._rng.random() <= self.cfg.sim_pass_probability:
                choice = "pass"
            else:
                choice = self._rng.choice(["missing_ball", "missing_spacer", "skewed_balls"])
        frame = self._produce_frame(choice)
        with self._lock:
            self._latest_frame = frame
            self.last_frame_ts = time.time()
            self.frame_count += 1

    def _produce_frame(
        self, defect: Literal["pass", "missing_ball", "missing_spacer", "skewed_balls", "empty_bed"]
    ) -> np.ndarray:
        if self._sample_paths:
            path = self._sample_paths[self._sample_idx % len(self._sample_paths)]
            self._sample_idx += 1
            img = cv2.imread(str(path))
            if img is not None:
                return img
        return synthesize_bearing_frame(self.cfg, defect=defect)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            if self.status == ConnState.READY:
                # Refresh subtle noise on live preview while keeping steady mode
                mode = "pass" if self.defect_mode == "auto" else self.defect_mode
                if self._latest_frame is None:
                    frame = self._produce_frame(mode)
                    with self._lock:
                        self._latest_frame = frame
                with self._lock:
                    self.last_frame_ts = time.time()
                    self.frame_count += 1
            time.sleep(0.25)

    def get_latest_frame(self) -> np.ndarray | None:
        if self.status != ConnState.READY:
            return None
        with self._lock:
            return None if self._latest_frame is None else self._latest_frame.copy()

    def get_stats(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "stream_url": "sim://synthetic-bearing-cam",
            "frame_count": self.frame_count,
            "last_frame_age_s": round(time.time() - self.last_frame_ts, 2) if self.last_frame_ts else None,
            "defect_mode": self.defect_mode,
            "last_error": self.last_error,
        }
