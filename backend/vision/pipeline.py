"""Pluggable bearing vision inspection pipeline integrating bearing_vision.bearing_cv.

Each registered check returns:
    {"name": str, "pass": bool, "value": float, "threshold": float, "roi": dict}
Overall verdict is PASS only when every enabled check passes.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import math
from pathlib import Path
import sys
import time
from typing import Any

import cv2
import numpy as np

from backend.core.config import REPO_ROOT, VisionConfig, VisionRoiConfig

# Ensure existing bearing_vision package at repo root is importable
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bearing_vision.bearing_cv import (  # noqa: E402
    BALL_MODE_DARK,
    BALL_MODE_METALLIC,
    analyze_bearing,
    auto_center_roi,
)


@dataclass
class CheckResult:
    name: str
    passed: bool
    value: float
    threshold: float
    roi: dict[str, int]
    unit: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "pass": self.passed,
            "value": round(float(self.value), 3),
            "threshold": round(float(self.threshold), 3),
            "roi": self.roi,
            "unit": self.unit,
            "detail": self.detail,
        }


@dataclass
class InspectionOutcome:
    verdict: str               # "PASS" | "FAIL"
    checks: list[CheckResult]
    annotated_bgr: np.ndarray
    raw_metrics: dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

    def to_summary(self, image_url: str | None = None) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "ts": self.ts,
            "image_url": image_url,
            "checks": [c.to_dict() for c in self.checks],
            "metrics": self.raw_metrics,
        }


class VisionCheck(ABC):
    """Base interface for pluggable vision inspection checks."""

    name: str

    @abstractmethod
    def evaluate(
        self,
        frame: np.ndarray,
        analysis: dict[str, Any],
        cfg: VisionConfig,
    ) -> CheckResult:
        """Evaluate one inspection criterion against the analyzed bearing frame."""


def _roi_dict(cfg: VisionConfig) -> dict[str, int]:
    return {
        "cx": cfg.roi.cx,
        "cy": cfg.roi.cy,
        "r_inner": cfg.roi.r_inner,
        "r_outer": cfg.roi.r_outer,
    }


def lighting_status(luma: float, cfg: VisionConfig) -> str:
    if luma < cfg.thresholds.min_luma:
        return "TOO_DARK"
    if luma > cfg.thresholds.max_luma:
        return "OVEREXPOSED"
    return "OK"


class PresenceCheck(VisionCheck):
    """Verify ring raceway edges, lighting, and all expected balls on the glass bed."""

    name = "presence"

    def evaluate(
        self,
        frame: np.ndarray,
        analysis: dict[str, Any],
        cfg: VisionConfig,
    ) -> CheckResult:
        balls = analysis["balls"]
        edge_count = int(analysis["edge_count"])
        luma = float(analysis.get("roi_luma", 128.0))
        lighting = lighting_status(luma, cfg)
        expected_balls = cfg.thresholds.expected_ball_count
        min_edges = cfg.thresholds.min_presence_edges
        ring_ok = bool(analysis.get("ring_present"))
        edges_ok = edge_count >= min_edges
        balls_ok = len(balls) == expected_balls
        lighting_ok = lighting == "OK"
        passed = edges_ok and balls_ok and lighting_ok
        # Report detected ball count as primary value when ring edges are present, else 0
        reported_value = float(len(balls)) if edges_ok else 0.0
        detail = f"balls={len(balls)}/{expected_balls}, edges={edge_count} (min {min_edges})"
        ring = analysis.get("ring")
        if ring:
            detail += f", ring={'found' if ring_ok else 'missing'} r={ring.get('r')}"
        if not lighting_ok:
            detail += f", lighting={lighting} (luma={luma:.0f})"
        return CheckResult(
            name=self.name,
            passed=passed,
            value=reported_value,
            threshold=float(expected_balls),
            roi=_roi_dict(cfg),
            unit="balls",
            detail=detail,
        )


class EngagementCheck(VisionCheck):
    """Verify spacer crown & balls are seated inside the annular raceway."""

    name = "engagement"

    def evaluate(
        self,
        frame: np.ndarray,
        analysis: dict[str, Any],
        cfg: VisionConfig,
    ) -> CheckResult:
        crown_area = int(analysis["crown_area"])
        min_area = cfg.thresholds.min_crown_area
        balls = analysis["balls"]
        cx, cy = cfg.roi.cx, cfg.roi.cy
        r_in, r_out = cfg.roi.r_inner, cfg.roi.r_outer

        seated_balls = 0
        for bx, by, _br in balls:
            d = math.hypot(bx - cx, by - cy)
            if r_in <= d <= r_out:
                seated_balls += 1

        crown_ok = crown_area >= min_area
        balls_seated_ok = seated_balls == cfg.thresholds.expected_ball_count
        passed = crown_ok and balls_seated_ok
        return CheckResult(
            name=self.name,
            passed=passed,
            value=float(crown_area),
            threshold=float(min_area),
            roi=_roi_dict(cfg),
            unit="px",
            detail=f"crown_area={crown_area}px (min {min_area}), seated_balls={seated_balls}/{cfg.thresholds.expected_ball_count}",
        )


class OrientationCheck(VisionCheck):
    """Verify uniform angular spacing of seated balls and concentric spacer alignment."""

    name = "orientation"

    def evaluate(
        self,
        frame: np.ndarray,
        analysis: dict[str, Any],
        cfg: VisionConfig,
    ) -> CheckResult:
        balls = analysis["balls"]
        cx, cy = cfg.roi.cx, cfg.roi.cy
        expected = max(1, cfg.thresholds.expected_ball_count)
        ideal_step = 360.0 / expected

        if len(balls) < 2:
            uniformity = 0.0
        else:
            angles = sorted((math.degrees(math.atan2(by - cy, bx - cx)) % 360.0) for bx, by, _ in balls)
            gaps = [angles[i + 1] - angles[i] for i in range(len(angles) - 1)]
            gaps.append(360.0 - angles[-1] + angles[0])
            mean_abs_err = sum(abs(g - ideal_step) for g in gaps) / len(gaps)
            # Penalize missing/extra balls as well
            count_penalty = abs(len(balls) - expected) / expected
            uniformity = max(0.0, 1.0 - (mean_abs_err / ideal_step) - count_penalty)

        thresh = cfg.thresholds.min_angular_uniformity
        passed = (len(balls) == expected) and (uniformity >= thresh)
        return CheckResult(
            name=self.name,
            passed=passed,
            value=uniformity,
            threshold=thresh,
            roi=_roi_dict(cfg),
            unit="score",
            detail=f"angular_uniformity={uniformity:.3f} (min {thresh:.2f})",
        )


def build_bearing_cv_dict(cfg: VisionConfig) -> dict[str, int]:
    """Translate VisionConfig into bearing_vision.bearing_cv dictionary."""
    return {
        "cx": cfg.roi.cx,
        "cy": cfg.roi.cy,
        "r_inner": cfg.roi.r_inner,
        "r_outer": cfg.roi.r_outer,
        "ball_mode": cfg.thresholds.ball_mode,
        "ball_r_min": cfg.thresholds.ball_r_min,
        "ball_r_max": cfg.thresholds.ball_r_max,
        "hough_p2": cfg.thresholds.hough_p2,
        "ball_v_min": cfg.thresholds.ball_v_min,
        "ball_v_max": cfg.thresholds.ball_v_max,
        "ball_s_max": cfg.thresholds.ball_s_max,
        "h_min": cfg.thresholds.h_min,
        "h_max": cfg.thresholds.h_max,
        "s_min": cfg.thresholds.s_min,
        "s_max": cfg.thresholds.s_max,
        "v_min": cfg.thresholds.v_min,
        "v_max": cfg.thresholds.v_max,
        "min_crown_area": cfg.thresholds.min_crown_area,
        "min_presence_edges": cfg.thresholds.min_presence_edges,
    }


_CROWN_TINT_ADD = np.array([58, 35, 13], dtype=np.uint16)


def _blend_mask_roi(
    canvas: np.ndarray,
    mask: np.ndarray | None,
    cx: int,
    cy: int,
    r_out: int,
    color_bgr: tuple[int, int, int],
    *,
    solid: bool = False,
) -> None:
    if mask is None or mask.shape[:2] != canvas.shape[:2]:
        return
    h, w = canvas.shape[:2]
    r = r_out + 2
    x0, y0 = max(0, cx - r), max(0, cy - r)
    x1, y1 = min(w, cx + r + 1), min(h, cy + r + 1)
    if x1 <= x0 or y1 <= y0:
        return
    sub_mask = mask[y0:y1, x0:x1] > 0
    if not np.any(sub_mask):
        return
    sub = canvas[y0:y1, x0:x1]
    if solid:
        sub[sub_mask] = color_bgr
    else:
        add = np.array(color_bgr, dtype=np.uint16)
        sub[sub_mask] = np.minimum(sub[sub_mask].astype(np.uint16) + add, 255).astype(np.uint8)


def annotate_frame(
    frame: np.ndarray,
    analysis: dict[str, Any],
    checks: list[CheckResult],
    verdict: str,
    *,
    show_mask: bool = False,
) -> np.ndarray:
    """Render inspection ROI, detected balls, crown overlay, and check verdicts onto BGR image."""
    canvas = frame.copy()
    cfg = analysis["cfg"]
    cx, cy = cfg["cx"], cfg["cy"]
    balls = analysis["balls"]

    if show_mask:
        canvas = (canvas // 2).astype(np.uint8)
        _blend_mask_roi(canvas, analysis.get("crown_mask"), cx, cy, cfg["r_outer"], (240, 170, 40), solid=True)
        _blend_mask_roi(canvas, analysis.get("ball_mask"), cx, cy, cfg["r_outer"], (0, 210, 255), solid=True)
    else:
        _blend_mask_roi(canvas, analysis.get("crown_mask"), cx, cy, cfg["r_outer"], (58, 35, 13))

    cv2.circle(canvas, (cx, cy), cfg["r_inner"], (235, 200, 40), 2)
    cv2.circle(canvas, (cx, cy), cfg["r_outer"], (235, 200, 40), 2)
    cv2.drawMarker(canvas, (cx, cy), (235, 200, 40), cv2.MARKER_CROSS, 14, 1)

    color = (107, 178, 47) if verdict == "PASS" else (77, 72, 229)  # BGR: green / red
    for idx, (bx, by, br) in enumerate(balls, start=1):
        cv2.circle(canvas, (bx, by), max(6, br), color, 2)
        cv2.circle(canvas, (bx, by), 2, (255, 255, 255), -1)
        cv2.putText(
            canvas,
            str(idx),
            (bx - 5, by - max(6, br) - 5),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.45,
            color,
            1,
            cv2.LINE_AA,
        )

    return canvas


def format_debug_line(checks: list[CheckResult], verdict: str, raw_metrics: dict[str, Any] | None = None) -> str:
    parts = " | ".join(
        f"{c.name}:{'OK' if c.passed else 'FAIL'}({c.value:.2f}/{c.threshold:.2f})"
        for c in checks
    )
    extra = ""
    if raw_metrics:
        extra = (
            f" | balls={raw_metrics.get('ball_count', 0)} crown={raw_metrics.get('crown_area', 0)}px"
            f" ring={'FOUND' if raw_metrics.get('ring_found') else 'MISSING'}"
            f" r={raw_metrics.get('ring_radius', 0)}"
        )
    return f"VERDICT={verdict}{extra} | {parts}"


class VisionPipeline:
    """Orchestrates pluggable checks and saves timestamped annotated inspection images."""

    def __init__(self, checks: list[VisionCheck] | None = None) -> None:
        self.checks: list[VisionCheck] = checks or [
            PresenceCheck(),
            EngagementCheck(),
            OrientationCheck(),
        ]
        # Smoothed position of the bearing ring. The camera does not move, so a
        # ring that was found once stays usable when one frame is too soft.
        self._ring: tuple[int, int, int] | None = None

    def _locate_ring(self, frame: np.ndarray, cv_dict: dict[str, Any], cfg: VisionConfig) -> tuple[int, int, int, bool]:
        """Fit a circle to the bearing ring; fall back to the configured ROI."""
        cx, cy, r = auto_center_roi(frame, cv_dict)
        if r and getattr(cfg.roi, "lock_to_configured", False):
            # On a fixed camera this keeps the circle on the bearing. Without it
            # the fit jumped to the cables under the plate and the check then
            # looked at empty space next to the part.
            cfg_r = max(1.0, float(cfg.roi.r_outer))
            if (
                math.hypot(cx - cfg.roi.cx, cy - cfg.roi.cy) > 0.5 * cfg_r
                or r < 0.6 * cfg_r
                or r > 1.6 * cfg_r
            ):
                r = 0
            elif r:
                # Locked ROI: the fitted circle wanders between the groove and
                # the seal edge (114-146 px on the same part), which scaled the
                # annulus and dropped balls at the outer edge. Keep the
                # calibrated radius; only the centre may follow the fit.
                r = int(round(cfg_r))
        if r:
            if self._ring is None:
                self._ring = (int(cx), int(cy), int(r))
            else:
                px, py, pr = self._ring
                # A large disagreement means the part or the camera moved. Re-acquire
                # at once: easing halfway there would leave the ROI stranded between
                # the old and new bearing for several inspections.
                if math.hypot(cx - px, cy - py) > max(12.0, 0.3 * r):
                    self._ring = (int(cx), int(cy), int(r))
                else:
                    # Ease 0.35, not halfway: on the torch-lit feed the Hough
                    # centre alternates between two edges ~15 px apart, and a
                    # 0.5 ease oscillated the annulus enough to flip 7/6 balls
                    # between consecutive inspections.
                    self._ring = (
                        int(round(px + 0.35 * (cx - px))),
                        int(round(py + 0.35 * (cy - py))),
                        int(round(pr + 0.35 * (r - pr))),
                    )
            return self._ring[0], self._ring[1], self._ring[2], True
        if self._ring is not None:
            return self._ring[0], self._ring[1], self._ring[2], True
        return cfg.roi.cx, cfg.roi.cy, cfg.roi.r_outer, False

    def inspect(
        self,
        frame: np.ndarray,
        cfg: VisionConfig,
        *,
        include_mask: bool = False,
    ) -> InspectionOutcome:
        cv_dict = build_bearing_cv_dict(cfg)
        # Follow the ring, so a part that sits a little off centre is still seen.
        cx, cy, r_out, ring_found = self._locate_ring(frame, cv_dict, cfg)
        ratio = cfg.roi.r_inner / max(1, cfg.roi.r_outer)
        r_in = max(4, int(round(r_out * ratio)))
        cv_dict = {**cv_dict, "cx": cx, "cy": cy, "r_outer": int(r_out), "r_inner": r_in}
        if ring_found:
            cfg = cfg.model_copy(
                update={"roi": VisionRoiConfig(cx=cx, cy=cy, r_inner=r_in, r_outer=int(r_out))}
            )
        # Analyze without early exit so all 3 checks report diagnostic values for calibration UI
        analysis = analyze_bearing(frame, cv_dict, check_presence=False, include_ball_mask=include_mask)
        analysis["ring_present"] = ring_found
        analysis["ring"] = {"cx": cx, "cy": cy, "r": int(r_out), "found": ring_found}
        results = [chk.evaluate(frame, analysis, cfg) for chk in self.checks]
        verdict = "PASS" if all(r.passed for r in results) else "FAIL"
        annotated = annotate_frame(frame, analysis, results, verdict, show_mask=include_mask)
        luma = float(analysis.get("roi_luma", 0.0))
        lighting = lighting_status(luma, cfg)
        metrics = {
            "edge_count": int(analysis["edge_count"]),
            "crown_area": int(analysis["crown_area"]),
            "ball_count": len(analysis["balls"]),
            "roi_luma": round(luma, 1),
            "lighting": lighting,
            "mode": {
                BALL_MODE_METALLIC: "metallic",
                BALL_MODE_DARK: "dark",
            }.get(cv_dict["ball_mode"], "hough"),
            "ring_found": ring_found,
            "ring_center": [cx, cy],
            "ring_radius": int(r_out),
        }
        metrics["debug_line"] = format_debug_line(results, verdict, metrics)
        return InspectionOutcome(
            verdict=verdict,
            checks=results,
            annotated_bgr=annotated,
            raw_metrics=metrics,
        )

    def save_annotated(
        self,
        outcome: InspectionOutcome,
        images_dir: Path,
        seq_number: int,
    ) -> tuple[Path, str]:
        images_dir.mkdir(parents=True, exist_ok=True)
        ts_ms = int(outcome.ts * 1000)
        filename = f"{seq_number:05d}_{outcome.verdict}_{ts_ms}.jpg"
        dest = images_dir / filename
        cv2.imwrite(str(dest), outcome.annotated_bgr, [cv2.IMWRITE_JPEG_QUALITY, 90])
        return dest, f"/img/{filename}"
