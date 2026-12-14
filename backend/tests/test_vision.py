"""Tests for pluggable OpenCV VisionPipeline integrating bearing_vision.bearing_cv."""

from __future__ import annotations

import math
from pathlib import Path

from backend.core.config import VisionConfig
from backend.drivers.sim.vision_sim import synthesize_bearing_frame
from backend.vision.pipeline import VisionPipeline


def test_vision_pipeline_pass_and_defects(tmp_path: Path) -> None:
    cfg = VisionConfig()
    pipeline = VisionPipeline()

    # 1. Nominal PASS bearing (outer + inner ring, dark crown, 7 evenly spaced metallic balls)
    pass_frame = synthesize_bearing_frame(cfg, defect="pass", seed=7)
    pass_out = pipeline.inspect(pass_frame, cfg)
    assert pass_out.verdict == "PASS"
    assert len(pass_out.checks) == 3
    for chk in pass_out.checks:
        d = chk.to_dict()
        assert {"name", "pass", "value", "threshold", "roi"}.issubset(d.keys())
        assert d["pass"] is True

    saved_path, url = pipeline.save_annotated(pass_out, tmp_path, seq_number=1)
    assert saved_path.exists()
    assert url.startswith("/img/00001_PASS_")

    # 2. Missing ball defect -> presence fails
    missing_ball = synthesize_bearing_frame(cfg, defect="missing_ball", seed=7)
    mb_out = pipeline.inspect(missing_ball, cfg)
    assert mb_out.verdict == "FAIL"
    checks_by_name = {c.name: c for c in mb_out.checks}
    assert checks_by_name["presence"].passed is False

    # 3. Missing spacer crown -> engagement fails
    missing_spacer = synthesize_bearing_frame(cfg, defect="missing_spacer", seed=7)
    ms_out = pipeline.inspect(missing_spacer, cfg)
    assert ms_out.verdict == "FAIL"
    assert {c.name: c for c in ms_out.checks}["engagement"].passed is False

    # 4. Skewed ball spacing -> orientation fails
    skewed = synthesize_bearing_frame(cfg, defect="skewed_balls", seed=7)
    sk_out = pipeline.inspect(skewed, cfg)
    assert sk_out.verdict == "FAIL"
    assert {c.name: c for c in sk_out.checks}["orientation"].passed is False

    # 5. Empty glass bed -> presence fails
    empty = synthesize_bearing_frame(cfg, defect="empty_bed", seed=7)
    em_out = pipeline.inspect(empty, cfg)
    assert em_out.verdict == "FAIL"
    assert {c.name: c for c in em_out.checks}["presence"].passed is False

    # 6. An ROI that points away from the part is corrected by the ring fit, so
    # the same frame still passes instead of being reported empty.
    oof_cfg = cfg.model_copy(deep=True)
    oof_cfg.roi.cx = -500
    oof_cfg.roi.cy = -500
    pipeline_2 = VisionPipeline()
    oof_out = pipeline_2.inspect(pass_frame, oof_cfg)
    assert oof_out.verdict == "PASS"
    assert oof_out.raw_metrics["ring_found"] is True

    # 7. Mask overlay + lighting sanity checks (TOO_DARK / OVEREXPOSED)
    import numpy as np
    from backend.vision.pipeline import build_bearing_cv_dict
    from bearing_vision.bearing_cv import auto_center_roi

    mask_out = pipeline.inspect(pass_frame, cfg, include_mask=True)
    assert mask_out.verdict == "PASS"
    assert mask_out.raw_metrics["lighting"] == "OK"

    dark_out = pipeline.inspect(np.zeros_like(pass_frame), cfg)
    assert dark_out.verdict == "FAIL"
    assert dark_out.raw_metrics["lighting"] == "TOO_DARK"

    bright_out = pipeline.inspect(np.full_like(pass_frame, 255), cfg)
    assert bright_out.verdict == "FAIL"
    assert bright_out.raw_metrics["lighting"] == "OVEREXPOSED"

    # 8. Auto-center detects shifted bearing ring center accurately
    shifted_cfg = cfg.model_copy(deep=True)
    shifted_cfg.roi.cx = 285
    shifted_cfg.roi.cy = 215
    shifted_frame = synthesize_bearing_frame(shifted_cfg, defect="pass")
    cx, cy, det_r = auto_center_roi(shifted_frame, build_bearing_cv_dict(cfg))
    assert det_r is not None
    assert abs(cx - 285) <= 5 and abs(cy - 215) <= 5

    # 9. A ring lock that is far from the new detection re-acquires immediately
    #    instead of easing halfway, which would strand the ROI between bearings.
    jumping_pipeline = VisionPipeline()
    jumping_pipeline.inspect(pass_frame, cfg)
    jump_out = jumping_pipeline.inspect(shifted_frame, cfg)
    assert jump_out.verdict == "PASS"
    assert jump_out.raw_metrics["ring_found"] is True


def test_dark_ball_mode_finds_every_ball() -> None:
    """ball_mode=2 reads dark ball bodies, for lighting where only a crescent is bright."""
    import cv2
    import numpy as np

    from bearing_vision.bearing_cv import DEFAULT_CONFIG, analyze_bearing

    size = 240
    cx = cy = size // 2
    frame = np.full((size, size, 3), (160, 40, 40), dtype=np.uint8)  # blue bed
    cv2.circle(frame, (cx, cy), 78, (60, 40, 140), 14)  # maroon spacer crown
    for i in range(7):
        angle = math.radians(i * 360.0 / 7.0)
        bx = int(round(cx + 60 * math.cos(angle)))
        by = int(round(cy + 60 * math.sin(angle)))
        cv2.circle(frame, (bx, by), 7, (30, 30, 30), -1)  # near-black steel ball

    cfg = {
        **DEFAULT_CONFIG,
        "cx": cx,
        "cy": cy,
        "r_inner": 45,
        "r_outer": 90,
        "ball_mode": 2,
        "ball_r_min": 2,
        "ball_r_max": 10,
        "ball_v_max": 70,
        "h_min": 168,
        "h_max": 12,
        "s_min": 70,
        "s_max": 255,
        "v_min": 35,
        "v_max": 170,
        "min_crown_area": 1000,
    }
    out = analyze_bearing(frame, cfg, check_presence=False)
    assert out["crown_present"] is True, out["crown_area"]
    assert len(out["balls"]) == 7, out["balls"]

    # The metallic mode only sees the specular crescents, so it still undercounts.
    metallic = analyze_bearing(frame, {**cfg, "ball_mode": 1}, check_presence=False)
    assert len(metallic["balls"]) < 7
