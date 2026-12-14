"""Shared computer vision pipeline and frame source utilities for ball bearing inspection."""

from __future__ import annotations

from functools import lru_cache
import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}
EXPECTED_BALL_COUNT = 7
MIN_ANGLE_SEPARATION_DEG = 28.0
HOUGH_DP = 1.2
HOUGH_PARAM1 = 100
HOUGH_DILATE_KERNEL_SIZE = 5
METALLIC_DILATE_KERNEL_SIZE = 3
METALLIC_CLOSE_KERNEL_SIZE = 5
DARK_OPEN_KERNEL_SIZE = 3
DARK_BALL_MIN_AREA = 25
# One steel ball is often split into two dark lobes by its bright specular
# highlight. Lobes of the same ball sit ~12-18 deg apart, while neighbouring
# balls are ~50 deg apart, so lobes closer than this are merged back into one
# ball. Calibrated on the torch-lit phone feed: 20 deg / fill 0.25 counts 7/7
# on every captured frame, where 24 deg let a groove-shadow lobe between two
# balls chain them into one group.
DARK_LOBE_MERGE_DEG = 20.0
DARK_LOBE_MAX_ASPECT = 3.0
DARK_LOBE_MIN_FILL = 0.25
_ROI_PAD = 8

_HOUGH_DILATE_KERNEL = cv2.getStructuringElement(
    cv2.MORPH_ELLIPSE, (HOUGH_DILATE_KERNEL_SIZE, HOUGH_DILATE_KERNEL_SIZE)
)
_METALLIC_DILATE_KERNEL = cv2.getStructuringElement(
    cv2.MORPH_ELLIPSE, (METALLIC_DILATE_KERNEL_SIZE, METALLIC_DILATE_KERNEL_SIZE)
)
_METALLIC_CLOSE_KERNEL = cv2.getStructuringElement(
    cv2.MORPH_ELLIPSE, (METALLIC_CLOSE_KERNEL_SIZE, METALLIC_CLOSE_KERNEL_SIZE)
)
_DARK_OPEN_KERNEL = cv2.getStructuringElement(
    cv2.MORPH_ELLIPSE, (DARK_OPEN_KERNEL_SIZE, DARK_OPEN_KERNEL_SIZE)
)

BALL_MODE_HOUGH = 0
BALL_MODE_METALLIC = 1
BALL_MODE_DARK = 2

# Defaults tuned for a black spacer crown and crown-occluded metallic steel balls,
# while still supporting colored crowns (adjust H/S/V bounds) and full-circle Hough mode.
DEFAULT_CONFIG: dict[str, int] = {
    "cx": 320,
    "cy": 240,
    "r_inner": 84,
    "r_outer": 119,
    "ball_mode": BALL_MODE_METALLIC,
    "ball_r_min": 3,
    "ball_r_max": 26,
    "hough_p2": 22,
    "ball_v_min": 115,
    "ball_v_max": 70,
    "ball_s_max": 140,
    "h_min": 0,
    "h_max": 179,
    "s_min": 0,
    "s_max": 120,
    "v_min": 0,
    "v_max": 75,
    "min_crown_area": 3500,
    "min_presence_edges": 500,
}

CALIBRATION_KEYS = (
    "cx",
    "cy",
    "r_inner",
    "r_outer",
    "ball_mode",
    "ball_r_min",
    "ball_r_max",
    "hough_p2",
    "ball_v_min",
    "ball_v_max",
    "ball_s_max",
    "h_min",
    "h_max",
    "s_min",
    "s_max",
    "v_min",
    "v_max",
    "min_crown_area",
)


def resolve_source(source: str | int) -> str | int:
    """Resolve a camera index, network stream URL, or local media file path."""
    if isinstance(source, int):
        return source
    if isinstance(source, str) and source.isdigit():
        return int(source)
    if isinstance(source, str) and "://" in source:
        return source

    candidate = Path(source)
    if candidate.exists():
        return str(candidate)

    module_relative = Path(__file__).resolve().parent / source
    if module_relative.exists():
        return str(module_relative)

    raise FileNotFoundError(f"Source file not found: {source}")


class FrameSource:
    """Unified frame reader supporting static images, looping video files, and live streams."""

    def __init__(self, source: str | int) -> None:
        self.resolved = resolve_source(source)
        self.is_stream = isinstance(self.resolved, int) or (
            isinstance(self.resolved, str) and "://" in self.resolved
        )
        self.is_image = (
            isinstance(self.resolved, str)
            and not self.is_stream
            and Path(self.resolved).suffix.lower() in IMAGE_EXTENSIONS
        )
        self._image: np.ndarray | None = None
        self._cap: cv2.VideoCapture | None = None

        if self.is_image:
            image = cv2.imread(str(self.resolved))
            if image is None:
                raise RuntimeError(f"Failed to load image file: {self.resolved}")
            self._image = image
        else:
            cap = cv2.VideoCapture(self.resolved)
            if not cap.isOpened():
                raise RuntimeError(f"Failed to open video or stream source: {self.resolved}")
            self._cap = cap

    def __enter__(self) -> FrameSource:
        return self

    def __exit__(self, *_args: object) -> None:
        self.release()

    def read(self) -> tuple[bool, np.ndarray | None]:
        """Return (ok, bgr_frame). Local videos automatically loop at EOF."""
        if self._image is not None:
            return True, self._image.copy()

        if self._cap is None:
            return False, None

        ok, frame = self._cap.read()
        if ok and frame is not None:
            return True, frame

        # Rewind local video files seamlessly; live streams should not rewind.
        if not self.is_stream:
            self._cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, frame = self._cap.read()
            if ok and frame is not None:
                return True, frame

        return False, None

    def release(self) -> None:
        """Release underlying capture resources."""
        if self._cap is not None:
            self._cap.release()
            self._cap = None


def normalize_config(config: dict[str, Any]) -> dict[str, int]:
    """Clamp and sanitize calibration parameters into safe OpenCV bounds."""
    r_inner = max(0, int(config["r_inner"]))
    r_outer = max(r_inner + 2, int(config["r_outer"]))
    ball_r_min = max(1, int(config["ball_r_min"]))
    ball_r_max = max(ball_r_min + 1, int(config["ball_r_max"]))

    s_min = int(np.clip(int(config["s_min"]), 0, 255))
    s_max = max(s_min, int(np.clip(int(config.get("s_max", 255)), 0, 255)))
    v_min = int(np.clip(int(config["v_min"]), 0, 255))
    v_max = max(v_min, int(np.clip(int(config.get("v_max", 255)), 0, 255)))

    mode = int(config.get("ball_mode", BALL_MODE_HOUGH))
    ball_mode = (
        mode
        if mode in (BALL_MODE_HOUGH, BALL_MODE_METALLIC, BALL_MODE_DARK)
        else BALL_MODE_METALLIC
    )

    return {
        "cx": int(config["cx"]),
        "cy": int(config["cy"]),
        "r_inner": r_inner,
        "r_outer": r_outer,
        "ball_mode": ball_mode,
        "ball_r_min": ball_r_min,
        "ball_r_max": ball_r_max,
        "hough_p2": max(1, int(config.get("hough_p2", 22))),
        "ball_v_min": int(np.clip(int(config.get("ball_v_min", 115)), 0, 255)),
        "ball_v_max": int(np.clip(int(config.get("ball_v_max", 70)), 0, 255)),
        "ball_s_max": int(np.clip(int(config.get("ball_s_max", 140)), 0, 255)),
        "h_min": int(np.clip(int(config["h_min"]), 0, 179)),
        "h_max": int(np.clip(int(config["h_max"]), 0, 179)),
        "s_min": s_min,
        "s_max": s_max,
        "v_min": v_min,
        "v_max": v_max,
        "min_crown_area": max(0, int(config["min_crown_area"])),
        "min_presence_edges": max(0, int(config.get("min_presence_edges", 0))),
    }


@lru_cache(maxsize=8)
def build_raceway_mask(
    shape_hw: tuple[int, int], cx: int, cy: int, r_inner: int, r_outer: int
) -> np.ndarray:
    """Create a cached read-only binary mask for the annular raceway region."""
    h, w = shape_hw
    mask = np.zeros((h, w), dtype=np.uint8)
    cv2.circle(mask, (cx, cy), r_outer, 255, -1)
    if r_inner > 0:
        cv2.circle(mask, (cx, cy), r_inner, 0, -1)
    mask.setflags(write=False)
    return mask


def count_raceway_edges(gray: np.ndarray, raceway_mask: np.ndarray) -> int:
    """Count Canny edge pixels inside the annular raceway mask."""
    blurred = cv2.GaussianBlur(gray, (5, 5), 1.0)
    edges = cv2.Canny(blurred, 50, 150)
    edges[raceway_mask == 0] = 0
    return int(cv2.countNonZero(edges))


def detect_crown_mask(
    hsv: np.ndarray,
    raceway_mask: np.ndarray,
    h_min: int,
    h_max: int,
    s_min: int,
    s_max: int,
    v_min: int,
    v_max: int,
) -> np.ndarray:
    """Detect a colored or black spacer crown in HSV space within the raceway annulus."""
    if h_min <= h_max:
        crown = cv2.inRange(
            hsv,
            np.array([h_min, s_min, v_min], dtype=np.uint8),
            np.array([h_max, s_max, v_max], dtype=np.uint8),
        )
    else:
        # Handle hue wrap-around across the 179 -> 0 red boundary.
        upper_band = cv2.inRange(
            hsv,
            np.array([h_min, s_min, v_min], dtype=np.uint8),
            np.array([179, s_max, v_max], dtype=np.uint8),
        )
        lower_band = cv2.inRange(
            hsv,
            np.array([0, s_min, v_min], dtype=np.uint8),
            np.array([h_max, s_max, v_max], dtype=np.uint8),
        )
        crown = cv2.bitwise_or(upper_band, lower_band)

    return cv2.bitwise_and(crown, raceway_mask)


def _filter_and_deduplicate_candidates(
    candidates: list[tuple[float, float, float]],
    cx: int,
    cy: int,
    r_inner: int,
    r_outer: int,
) -> list[tuple[int, int, int]]:
    """Filter candidate ball centers to [r_inner, r_outer] and enforce >= 28 deg separation."""
    kept: list[tuple[int, int, int]] = []
    kept_angles: list[float] = []
    for x, y, r in candidates:
        radial_dist = math.hypot(x - cx, y - cy)
        if not (r_inner <= radial_dist <= r_outer):
            continue

        angle_deg = math.degrees(math.atan2(y - cy, x - cx)) % 360.0
        if any(
            min(abs(angle_deg - prev), 360.0 - abs(angle_deg - prev))
            < MIN_ANGLE_SEPARATION_DEG
            for prev in kept_angles
        ):
            continue

        kept.append((int(round(x)), int(round(y)), max(4, int(round(r)))))
        kept_angles.append(angle_deg)

    return kept


def detect_balls_hough(
    gray: np.ndarray,
    crown_mask: np.ndarray,
    cx: int,
    cy: int,
    r_inner: int,
    r_outer: int,
    ball_r_min: int,
    ball_r_max: int,
    hough_p2: int,
) -> list[tuple[int, int, int]]:
    """Suppress dilated crown regions and detect circular balls via HoughCircles."""
    dilated_crown = cv2.dilate(crown_mask, _HOUGH_DILATE_KERNEL, iterations=1)

    suppressed_gray = gray.copy()
    suppressed_gray[dilated_crown > 0] = 0
    blurred = cv2.GaussianBlur(suppressed_gray, (5, 5), 1.2)

    min_dist = max(10, int(ball_r_min * 1.5))
    circles = cv2.HoughCircles(
        blurred,
        cv2.HOUGH_GRADIENT,
        dp=HOUGH_DP,
        minDist=min_dist,
        param1=HOUGH_PARAM1,
        param2=hough_p2,
        minRadius=ball_r_min,
        maxRadius=ball_r_max,
    )
    if circles is None:
        return []

    candidates = [(float(x), float(y), float(r)) for x, y, r in circles[0]]
    return _filter_and_deduplicate_candidates(candidates, cx, cy, r_inner, r_outer)


def compute_metallic_mask(
    hsv: np.ndarray,
    raceway_mask: np.ndarray,
    crown_mask: np.ndarray,
    ball_v_min: int,
    ball_s_max: int,
) -> np.ndarray:
    """Compute binary mask of shiny metallic specular blobs outside the dilated crown."""
    dilated_crown = cv2.dilate(crown_mask, _METALLIC_DILATE_KERNEL, iterations=1)
    metal = cv2.inRange(hsv, (0, 0, ball_v_min), (179, ball_s_max, 255))
    metal[raceway_mask == 0] = 0
    metal[dilated_crown > 0] = 0
    return cv2.morphologyEx(metal, cv2.MORPH_CLOSE, _METALLIC_CLOSE_KERNEL)


def detect_balls_metallic(
    hsv: np.ndarray,
    raceway_mask: np.ndarray,
    crown_mask: np.ndarray,
    cx: int,
    cy: int,
    r_inner: int,
    r_outer: int,
    ball_r_min: int,
    ball_r_max: int,
    ball_v_min: int,
    ball_s_max: int,
    *,
    metal_mask: np.ndarray | None = None,
) -> list[tuple[int, int, int]]:
    """Detect shiny metallic steel ball crescents outside the dilated crown mask."""
    metal = (
        metal_mask
        if metal_mask is not None
        else compute_metallic_mask(hsv, raceway_mask, crown_mask, ball_v_min, ball_s_max)
    )

    num_labels, _labels, stats, centroids = cv2.connectedComponentsWithStats(metal)
    min_area = math.pi * (ball_r_min ** 2)
    max_area = math.pi * (ball_r_max ** 2)

    blobs: list[tuple[int, float, float]] = []
    for idx in range(1, num_labels):
        area = int(stats[idx, cv2.CC_STAT_AREA])
        if not (min_area <= area <= max_area):
            continue
        # A ball is round and fills its box. A shine on the blue ring is a long
        # thin streak, and that is what used to be counted as a ball.
        bw = int(stats[idx, cv2.CC_STAT_WIDTH])
        bh = int(stats[idx, cv2.CC_STAT_HEIGHT])
        if bw > 0 and bh > 0:
            aspect = max(bw, bh) / float(min(bw, bh))
            fill = area / float(bw * bh)
            if aspect > 2.0 or fill < 0.40:
                continue
        blobs.append((area, float(centroids[idx][0]), float(centroids[idx][1])))

    # Prioritize larger specular blobs when deduplicating angularly close detections.
    blobs.sort(key=lambda item: item[0], reverse=True)
    candidates = [(x, y, math.sqrt(area / math.pi)) for area, x, y in blobs]
    return _filter_and_deduplicate_candidates(candidates, cx, cy, r_inner, r_outer)


def compute_dark_ball_mask(
    hsv: np.ndarray,
    raceway_mask: np.ndarray,
    ball_v_max: int,
) -> np.ndarray:
    """Compute binary mask of dark ball bodies inside the raceway annulus."""
    _hue, _sat, value = cv2.split(hsv)
    dark = np.zeros(value.shape, dtype=np.uint8)
    dark[value <= ball_v_max] = 255
    dark[raceway_mask == 0] = 0
    return cv2.morphologyEx(dark, cv2.MORPH_OPEN, _DARK_OPEN_KERNEL)


def detect_balls_dark(
    hsv: np.ndarray,
    raceway_mask: np.ndarray,
    cx: int,
    cy: int,
    r_inner: int,
    r_outer: int,
    ball_r_min: int,
    ball_r_max: int,
    ball_v_max: int,
    *,
    dark_mask: np.ndarray | None = None,
) -> list[tuple[int, int, int]]:
    """Detect dark ball bodies as compact low-value blobs inside the raceway.

    Under this lighting the steel balls read as near-black discs, so only a small
    specular crescent of each ball is bright enough for the metallic mode and most
    balls are missed. Thresholding on darkness instead finds the bodies.

    A ball is not one blob: the light leaves a bright streak across it, so the
    body appears as two dark lobes either side of that streak. Keeping each lobe
    as a separate ball fails the count, and requiring one blob makes the groove
    shadow swallow the ball. So the lobes are detected first and then grouped by
    angle; every group within ``DARK_LOBE_MERGE_DEG`` is one ball.
    """
    mask = (
        dark_mask
        if dark_mask is not None
        else compute_dark_ball_mask(hsv, raceway_mask, ball_v_max)
    )

    num_labels, _labels, stats, centroids = cv2.connectedComponentsWithStats(mask)
    # The 25 px minimum applies to a whole ball (all its lobes together), not
    # to each lobe: a ball split by a wide highlight can leave two lobes of
    # 23 px and 14 px, and dropping both lost the ball entirely. Lobes are
    # therefore collected down to a small floor, grouped, and only groups
    # whose total area reaches the minimum are kept -- a lone groove fleck
    # still fails, but the two halves of a real ball pass together.
    min_group_area = max(DARK_BALL_MIN_AREA, math.pi * (ball_r_min ** 2))
    min_lobe_area = 8
    # A lobe is only part of a ball, so allow up to three full discs; this keeps
    # a solid ball when there is no highlight, but rejects the long groove arcs.
    max_area = 3.0 * math.pi * (ball_r_max ** 2)

    lobes: list[tuple[int, float, float, float]] = []
    for idx in range(1, num_labels):
        area = int(stats[idx, cv2.CC_STAT_AREA])
        if not (min_lobe_area <= area <= max_area):
            continue
        bw = int(stats[idx, cv2.CC_STAT_WIDTH])
        bh = int(stats[idx, cv2.CC_STAT_HEIGHT])
        if bw > 0 and bh > 0:
            aspect = max(bw, bh) / float(min(bw, bh))
            fill = area / float(bw * bh)
            # Groove shadows are thin, hollow slivers; a ball lobe is convex.
            if aspect > DARK_LOBE_MAX_ASPECT or fill < DARK_LOBE_MIN_FILL:
                continue
        x = float(centroids[idx][0])
        y = float(centroids[idx][1])
        radial = math.hypot(x - cx, y - cy)
        if not (r_inner - 2 <= radial <= r_outer + 3):
            continue
        angle = math.degrees(math.atan2(y - cy, x - cx)) % 360.0
        lobes.append((area, x, y, angle))

    # Group the lobes of one ball, then report one centre per group.
    def _group(items: list[tuple[int, float, float, float]]) -> list[list[tuple[int, float, float, float]]]:
        grouped: list[list[tuple[int, float, float, float]]] = []
        for lobe in sorted(items, key=lambda item: item[3]):
            if grouped and _angular_gap(lobe[3], grouped[-1][-1][3]) < DARK_LOBE_MERGE_DEG:
                grouped[-1].append(lobe)
            else:
                grouped.append([lobe])
        if len(grouped) > 1 and _angular_gap(grouped[-1][-1][3], grouped[0][0][3]) < DARK_LOBE_MERGE_DEG:
            grouped[0] = grouped[-1] + grouped[0]
            grouped.pop()
        return grouped

    # Core lobes (big enough to be a ball on their own) form the groups.
    # Small lobes may only join a core group, or pair up with another small
    # lobe into a rescue group -- a ball split by a wide highlight whose two
    # halves are each under the minimum. A lone small fleck is groove noise
    # and is dropped; letting flecks group freely chained neighbouring balls
    # together through a fleck midway between them.
    core_groups = _group([lobe for lobe in lobes if lobe[0] >= min_group_area])
    orphans: list[tuple[int, float, float, float]] = []
    for lobe in lobes:
        if lobe[0] >= min_group_area:
            continue
        best: list[tuple[int, float, float, float]] | None = None
        best_gap = DARK_LOBE_MERGE_DEG
        for group in core_groups:
            gap = min(_angular_gap(lobe[3], member[3]) for member in group)
            if gap < best_gap:
                best, best_gap = group, gap
        if best is not None:
            best.append(lobe)
        else:
            orphans.append(lobe)
    groups = list(core_groups)
    for group in _group(orphans):
        if len(group) >= 2 and sum(member[0] for member in group) >= min_group_area:
            groups.append(group)

    balls: list[tuple[int, int, int]] = []
    for group in groups:
        total = float(sum(lobe[0] for lobe in group))
        if total < min_group_area:
            continue
        bx = sum(lobe[1] * lobe[0] for lobe in group) / total
        by = sum(lobe[2] * lobe[0] for lobe in group) / total
        radius = int(round(math.sqrt(total / math.pi)))
        balls.append((int(round(bx)), int(round(by)), max(4, min(ball_r_max, radius))))
    return balls


def _angular_gap(a: float, b: float) -> float:
    """Smallest angle between two bearings, in degrees."""
    diff = abs(a - b) % 360.0
    return min(diff, 360.0 - diff)



def auto_center_roi(frame: np.ndarray, config: dict[str, Any]) -> tuple[int, int, int | None]:
    """Detect outer bearing ring center in frame; falls back to existing (cx, cy, None)."""
    cfg = normalize_config(config)
    h, w = frame.shape[:2]
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    blurred = cv2.GaussianBlur(gray, (9, 9), 1.5)
    min_r = max(20, int(cfg["r_outer"] * 0.8))
    max_r = min(min(h, w) // 2, int(cfg["r_outer"] * 1.75))
    if max_r <= min_r:
        return cfg["cx"], cfg["cy"], None
    circles = cv2.HoughCircles(
        blurred,
        cv2.HOUGH_GRADIENT,
        dp=1.2,
        minDist=max(40, min(h, w) // 4),
        param1=100,
        param2=35,
        minRadius=min_r,
        maxRadius=max_r,
    )
    if circles is None:
        return cfg["cx"], cfg["cy"], None
    for x, y, r in circles[0]:
        ix, iy, ir = int(round(float(x))), int(round(float(y))), int(round(float(r)))
        if 20 <= ix <= w - 20 and 20 <= iy <= h - 20:
            return ix, iy, ir
    return cfg["cx"], cfg["cy"], None


def analyze_bearing(
    frame: np.ndarray,
    config: dict[str, Any],
    check_presence: bool = True,
    *,
    include_ball_mask: bool = False,
) -> dict[str, Any]:
    """Run full annular presence, HSV crown, and ball inspection on one frame."""
    cfg = normalize_config(config)
    h, w = frame.shape[:2]
    pad = cfg["r_outer"] + _ROI_PAD
    x0 = max(0, cfg["cx"] - pad)
    y0 = max(0, cfg["cy"] - pad)
    x1 = min(w, cfg["cx"] + pad + 1)
    y1 = min(h, cfg["cy"] + pad + 1)

    crown_mask = np.zeros((h, w), dtype=np.uint8)
    ball_mask = np.zeros((h, w), dtype=np.uint8) if include_ball_mask else None
    if x1 <= x0 or y1 <= y0:
        out: dict[str, Any] = {
            "state": "IDLE" if check_presence else "F",
            "edge_count": 0,
            "crown_area": 0,
            "crown_present": False,
            "balls": [],
            "crown_mask": crown_mask,
            "roi_luma": 0.0,
            "cfg": cfg,
        }
        if ball_mask is not None:
            out["ball_mask"] = ball_mask
        return out

    roi_bgr = frame[y0:y1, x0:x1]
    lcx, lcy = cfg["cx"] - x0, cfg["cy"] - y0
    gray = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY)
    raceway_mask = build_raceway_mask(gray.shape, lcx, lcy, cfg["r_inner"], cfg["r_outer"])
    roi_luma = float(cv2.mean(gray, mask=raceway_mask)[0])
    edge_count = count_raceway_edges(gray, raceway_mask)

    if check_presence and edge_count < cfg["min_presence_edges"]:
        out = {
            "state": "IDLE",
            "edge_count": edge_count,
            "crown_area": 0,
            "crown_present": False,
            "balls": [],
            "crown_mask": crown_mask,
            "roi_luma": roi_luma,
            "cfg": cfg,
        }
        if ball_mask is not None:
            out["ball_mask"] = ball_mask
        return out

    hsv = cv2.cvtColor(cv2.GaussianBlur(roi_bgr, (3, 3), 0), cv2.COLOR_BGR2HSV)
    roi_crown = detect_crown_mask(
        hsv,
        raceway_mask,
        cfg["h_min"],
        cfg["h_max"],
        cfg["s_min"],
        cfg["s_max"],
        cfg["v_min"],
        cfg["v_max"],
    )
    crown_mask[y0:y1, x0:x1] = roi_crown
    crown_area = int(cv2.countNonZero(roi_crown))
    crown_present = crown_area >= cfg["min_crown_area"]

    if cfg["ball_mode"] == BALL_MODE_METALLIC:
        roi_metal = compute_metallic_mask(
            hsv, raceway_mask, roi_crown, cfg["ball_v_min"], cfg["ball_s_max"]
        )
        if ball_mask is not None:
            ball_mask[y0:y1, x0:x1] = roi_metal
        local_balls = detect_balls_metallic(
            hsv,
            raceway_mask,
            roi_crown,
            lcx,
            lcy,
            cfg["r_inner"],
            cfg["r_outer"],
            cfg["ball_r_min"],
            cfg["ball_r_max"],
            cfg["ball_v_min"],
            cfg["ball_s_max"],
            metal_mask=roi_metal,
        )
    elif cfg["ball_mode"] == BALL_MODE_DARK:
        roi_dark = compute_dark_ball_mask(hsv, raceway_mask, cfg["ball_v_max"])
        if ball_mask is not None:
            ball_mask[y0:y1, x0:x1] = roi_dark
        local_balls = detect_balls_dark(
            hsv,
            raceway_mask,
            lcx,
            lcy,
            cfg["r_inner"],
            cfg["r_outer"],
            cfg["ball_r_min"],
            cfg["ball_r_max"],
            cfg["ball_v_max"],
            dark_mask=roi_dark,
        )
    else:
        local_balls = detect_balls_hough(
            gray,
            roi_crown,
            lcx,
            lcy,
            cfg["r_inner"],
            cfg["r_outer"],
            cfg["ball_r_min"],
            cfg["ball_r_max"],
            cfg["hough_p2"],
        )

    balls = [(bx + x0, by + y0, br) for bx, by, br in local_balls]
    state = "P" if (len(balls) == EXPECTED_BALL_COUNT and crown_present) else "F"

    out = {
        "state": state,
        "edge_count": edge_count,
        "crown_area": crown_area,
        "crown_present": crown_present,
        "balls": balls,
        "crown_mask": crown_mask,
        "roi_luma": roi_luma,
        "cfg": cfg,
    }
    if ball_mask is not None:
        out["ball_mask"] = ball_mask
    return out


def format_config_block(
    config: dict[str, Any], include_presence_edges: bool = False
) -> str:
    """Format a ready-to-paste CONFIG dictionary string."""
    cfg = normalize_config(config)
    keys = list(CALIBRATION_KEYS)
    if include_presence_edges:
        keys.append("min_presence_edges")

    lines = ["CONFIG = {"]
    for key in keys:
        lines.append(f'    "{key}": {cfg[key]},')
    lines.append("}")
    return "\n".join(lines)


def fit_display_size(
    shape_hw: tuple[int, int], max_width: int = 1100, max_height: int = 760
) -> tuple[int, int]:
    """Compute a display window size that fits within screen bounds while preserving aspect."""
    h, w = shape_hw
    scale = min(1.0, max_width / max(1, w), max_height / max(1, h))
    return max(1, int(round(w * scale))), max(1, int(round(h * scale)))


def window_closed(window_name: str) -> bool:
    """Return True if an OpenCV HighGUI window was closed by the user."""
    try:
        return cv2.getWindowProperty(window_name, cv2.WND_PROP_VISIBLE) < 1
    except cv2.error:
        return True
