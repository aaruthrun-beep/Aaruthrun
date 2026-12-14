"""REST API routes for commands, jog control, program CRUD, config, vision, logs, and sim controls."""

from __future__ import annotations

import asyncio
import base64
import csv
import io
import os
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

import cv2
import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response as FastAPIResponse, StreamingResponse
from pydantic import BaseModel, Field

from backend.core.recipes import RecipeValidationError
from backend.core.state_machine import (
    CommandRejectedError,
    MachineEngine,
    MachineState,
)
from backend.drivers.base import ConnState
from backend.drivers.sim.vision_sim import SimVisionSource
from backend.vision.pipeline import build_bearing_cv_dict
from bearing_vision.bearing_cv import auto_center_roi


def get_engine(request: Request) -> MachineEngine:
    return request.app.state.engine


# ----------------------------------------------------------------------
# Request Schemas
# ----------------------------------------------------------------------
class HomeReq(BaseModel):
    axes: list[str] | None = None


class ModeReq(BaseModel):
    mode: Literal["AUTO", "MANUAL"]


class JogReq(BaseModel):
    axis: str
    delta: float | None = None
    target: float | None = None
    feed: float | None = None


class SetZeroReq(BaseModel):
    axis: str | None = None


class OutputReq(BaseModel):
    output: str
    state: bool | None = None
    angle: int | None = None
    level: int | None = Field(default=None, ge=0, le=100, description="PWM level, 0..100 percent")


class AckAlarmReq(BaseModel):
    alarm_id: str | None = None


class ClearSimReq(BaseModel):
    """Kept so an old client that still sends a body does not get a 422."""

    pass


class CreateRecipeReq(BaseModel):
    name: str = Field(..., min_length=1)
    description: str = ""
    cycle_count: int = Field(5, ge=1, le=10000)
    batch_pause_s: float = Field(10.0, ge=0.0, le=3600.0)
    ball_count: int = Field(7, ge=1, le=30)
    steps: list[dict[str, Any]] | None = None


class DuplicateRecipeReq(BaseModel):
    new_name: str = Field(..., min_length=1)


class RestoreBackupReq(BaseModel):
    backup_name: str


class PinVerifyReq(BaseModel):
    pin: str


class VisionCalibrateReq(BaseModel):
    cx: int | None = None
    cy: int | None = None
    r_inner: int | None = None
    r_outer: int | None = None
    ball_mode: int | None = None
    ball_r_min: int | None = None
    ball_r_max: int | None = None
    hough_p2: int | None = None
    ball_v_min: int | None = None
    ball_v_max: int | None = None
    ball_s_max: int | None = None
    h_min: int | None = None
    h_max: int | None = None
    s_min: int | None = None
    s_max: int | None = None
    v_min: int | None = None
    v_max: int | None = None
    min_crown_area: int | None = None
    min_presence_edges: int | None = None
    min_angular_uniformity: float | None = None
    expected_ball_count: int | None = None
    consensus_frames: int | None = Field(default=None, ge=1, le=9)
    min_luma: float | None = Field(default=None, ge=0.0, le=255.0)
    max_luma: float | None = Field(default=None, ge=0.0, le=255.0)
    save: bool = True


class VisionSampleReq(BaseModel):
    image_name: str | None = None
    image_b64: str | None = None
    clear: bool = False


class RawSerialReq(BaseModel):
    command: str = Field(..., min_length=1)


class SimEstopReq(BaseModel):
    active: bool


class SimDisconnectReq(BaseModel):
    target: Literal["marlin", "grbl", "camera"]
    disconnected: bool


class SimInputReq(BaseModel):
    input: str
    value: bool | None = None


class SimVisionDefectReq(BaseModel):
    mode: Literal["auto", "pass", "missing_ball", "missing_spacer", "skewed_balls", "empty_bed"]


router = APIRouter()


def _require_recipe_editable(engine: MachineEngine, action: str) -> None:
    if engine.state not in (MachineState.IDLE, MachineState.HOMING_REQUIRED, MachineState.MANUAL):
        raise HTTPException(status_code=409, detail=f"Cannot {action} while machine is {engine.state.value}")


def _apply_config(engine: MachineEngine, new_cfg: Any) -> None:
    engine.cfg = new_cfg
    engine.io.update_config(new_cfg)
    engine.vision_src.update_config(new_cfg.vision)


def _effective_mode(mode: str | None, engine: MachineEngine) -> str | None:
    if mode == "all":
        return None
    if mode in ("sim", "real"):
        return mode
    return "sim" if engine.sim_mode else "real"


# ----------------------------------------------------------------------
# Health & Auth
# ----------------------------------------------------------------------
@router.get("/health")
async def health(engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    return {
        "ok": True,
        "mode": "sim" if engine.sim_mode else "real",
        "state": engine.state.value,
    }


@router.post("/auth/verify-pin")
async def verify_pin(req: PinVerifyReq, engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    if req.pin != engine.cfg.machine.engineer_pin:
        raise HTTPException(status_code=403, detail="Invalid Engineer PIN")
    return {"ok": True, "role": "ENGINEER"}


# ----------------------------------------------------------------------
# Machine Commands
# ----------------------------------------------------------------------
@router.post("/cmd/start")
async def cmd_start(engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    await engine.cmd_start()
    return {"ok": True, "state": engine.state.value}


@router.post("/cmd/pause")
async def cmd_pause(engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    await engine.cmd_pause()
    return {"ok": True, "state": engine.state.value}


@router.post("/cmd/resume")
async def cmd_resume(engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    await engine.cmd_resume()
    return {"ok": True, "state": engine.state.value}


@router.post("/cmd/stop")
async def cmd_stop(engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    await engine.cmd_stop()
    return {"ok": True, "state": engine.state.value}


@router.post("/cmd/reset")
async def cmd_reset(engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    await engine.cmd_reset()
    return {"ok": True, "state": engine.state.value}


@router.post("/cmd/home")
async def cmd_home(
    req: HomeReq | None = None,
    engine: MachineEngine = Depends(get_engine),
) -> dict[str, Any]:
    await engine.home_axes(req.axes if req else None)
    return {"ok": True, "state": engine.state.value, "axes": engine.axes_state}


@router.post("/cmd/mode")
async def cmd_mode(req: ModeReq, engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    await engine.cmd_set_mode(req.mode)
    return {"ok": True, "state": engine.state.value, "mode": engine.mode_label}


@router.post("/cmd/ack_alarm")
async def cmd_ack_alarm(
    req: AckAlarmReq | None = None,
    engine: MachineEngine = Depends(get_engine),
) -> dict[str, Any]:
    acked = await engine.cmd_ack_alarm(req.alarm_id if req else None)
    return {"ok": True, "acked": acked, "alarms": engine.alarm_mgr.list_active()}


@router.get("/alarms")
async def get_alarms(
    limit: int = Query(200, ge=1, le=1000),
    level: str | None = Query(None),
    code: str | None = Query(None),
    engine: MachineEngine = Depends(get_engine),
) -> dict[str, Any]:
    return {
        "active": engine.alarm_mgr.list_active(),
        "history": engine.logger.get_alarm_history(limit=limit, level=level, code=code),
    }


@router.get("/alarms/history")
async def get_alarms_history(
    limit: int = Query(200, ge=1, le=1000),
    level: str | None = Query(None),
    code: str | None = Query(None),
    engine: MachineEngine = Depends(get_engine),
) -> dict[str, Any]:
    return {"history": engine.logger.get_alarm_history(limit=limit, level=level, code=code)}


# ----------------------------------------------------------------------
# Manual Jog & Output Controls (Interlocked to MANUAL + no E-Stop)
# ----------------------------------------------------------------------
@router.post("/manual/jog")
async def manual_jog(req: JogReq, engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    if req.target is not None:
        res = await engine.manual_move_to(req.axis, req.target, req.feed)
    elif req.delta is not None:
        res = await engine.manual_jog(req.axis, req.delta, req.feed)
    else:
        raise CommandRejectedError("Specify delta or target for jog command")
    return {"ok": True, **res}


@router.post("/manual/set-zero")
async def manual_set_zero(req: SetZeroReq, engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    """Set the current position as zero (manual homing without switches)."""
    res = await engine.set_axis_zero(req.axis)
    _apply_config(engine, engine.cfg)
    return {"ok": True, **res}


@router.post("/manual/output")
async def manual_output(req: OutputReq, engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    res = await engine.manual_output(req.output, req.state, req.angle, req.level)
    return {"ok": True, **res}


# ----------------------------------------------------------------------
# Programs / Recipes (List, Load, Add/Create, Store/Save, Delete, Activate)
# ----------------------------------------------------------------------
@router.get("/recipes")
async def list_recipes(engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    return {
        "active": engine.active_recipe.name,
        "recipes": engine.recipe_mgr.list_recipes(),
    }


@router.post("/recipes")
async def create_recipe(req: CreateRecipeReq, engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    _require_recipe_editable(engine, "add program")
    created = engine.recipe_mgr.create(
        req.name,
        {
            "description": req.description,
            "cycle_count": req.cycle_count,
            "batch_pause_s": req.batch_pause_s,
            "ball_count": req.ball_count,
            "steps": req.steps,
        },
        engine.cfg,
    )
    engine.logger.log_event("INFO", "recipe", "PROGRAM_CREATED", f"Created program '{created.name}'")
    return {"ok": True, "recipe": created.model_dump(mode="json")}


@router.get("/recipes/{name}")
async def get_recipe(name: str, engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    return engine.recipe_mgr.load(name, cfg=None).model_dump(mode="json")


@router.put("/recipes/{name}")
async def put_recipe(
    name: str,
    payload: dict[str, Any],
    engine: MachineEngine = Depends(get_engine),
) -> dict[str, Any]:
    _require_recipe_editable(engine, "modify programs")
    saved = engine.recipe_mgr.save(name, payload, engine.cfg)
    if name == engine.active_recipe.name:
        engine.active_recipe = saved
    engine.logger.log_event("INFO", "recipe", "PROGRAM_STORED", f"Saved program '{name}'")
    return {"ok": True, "recipe": saved.model_dump(mode="json")}


@router.delete("/recipes/{name}")
async def delete_recipe(name: str, engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    _require_recipe_editable(engine, "delete program")
    engine.recipe_mgr.delete(name, active_name=engine.active_recipe.name)
    engine.logger.log_event("INFO", "recipe", "PROGRAM_DELETED", f"Deleted program '{name}'")
    return {"ok": True, "deleted": name, "recipes": engine.recipe_mgr.list_recipes()}


@router.post("/recipes/{name}/activate")
async def activate_recipe(name: str, engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    if engine.state not in (MachineState.IDLE, MachineState.HOMING_REQUIRED):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot switch active program while {engine.state.value}",
        )
    rec = engine.recipe_mgr.load(name, engine.cfg)
    engine.active_recipe = rec
    data = engine.cfg.model_dump(mode="json")
    data["machine"]["active_recipe"] = name
    new_cfg, _ = engine.config_mgr.update(data)
    engine.cfg = new_cfg
    return {"ok": True, "active": name, "recipe": rec.model_dump(mode="json")}


@router.post("/recipes/{name}/duplicate")
async def duplicate_recipe(
    name: str,
    req: DuplicateRecipeReq,
    engine: MachineEngine = Depends(get_engine),
) -> dict[str, Any]:
    src = engine.recipe_mgr.load(name, cfg=None)
    payload = src.model_dump(mode="json")
    payload["name"] = req.new_name
    saved = engine.recipe_mgr.save(req.new_name, payload, engine.cfg)
    return {"ok": True, "recipe": saved.model_dump(mode="json")}


# ----------------------------------------------------------------------
# Machine Configuration & Backups
# ----------------------------------------------------------------------
@router.get("/config")
async def get_config(engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    return {
        "config": engine.cfg.model_dump(mode="json"),
        "tbd_items": engine.config_mgr.tbd_items(),
    }


_GRBL_AXIS_INDEX = {"X": 0, "Y": 1, "Z": 2, "A": 3, "B": 4, "C": 5, "U": 6}


async def _apply_axis_firmware_settings(engine: MachineEngine, old_cfg: Any, new_cfg: Any) -> list[str]:
    """Push changed Resolution/Acceleration values to the controller firmware.

    Motion itself is scaled by the firmware (steps/unit and accel live
    there), not by this config, so a saved steps_per_mm/accel change must be
    written through or the Settings fields silently do nothing. Marlin
    changes are persisted with M500; GRBL $ writes are immediate. Both
    firmwares use the one accel value for acceleration and deceleration.
    """
    applied: list[str] = []
    marlin_steps: dict[str, float] = {}
    marlin_accel: dict[str, float] = {}
    marlin_rate: dict[str, float] = {}
    for name, ax in new_cfg.axes.items():
        old = old_cfg.axes.get(name)
        if old is None:
            continue
        letter = ax.physical_axis.upper()
        if ax.controller == "marlin":
            if float(old.steps_per_mm) != float(ax.steps_per_mm):
                marlin_steps[letter] = float(ax.steps_per_mm)
            if float(getattr(old, "accel", 0.0)) != float(ax.accel):
                marlin_accel[letter] = float(ax.accel)
            if float(old.speed_limits.max_feed) != float(ax.speed_limits.max_feed):
                marlin_rate[letter] = float(ax.speed_limits.max_feed)
        elif ax.controller == "grbl" and letter in _GRBL_AXIS_INDEX and engine.grbl.status == ConnState.READY:
            idx = _GRBL_AXIS_INDEX[letter]
            if float(old.steps_per_mm) != float(ax.steps_per_mm):
                cmd = f"$10{idx}={float(ax.steps_per_mm):g}"
                with suppress(Exception):
                    await engine.grbl.send(cmd, timeout=5.0)
                    applied.append(cmd)
            if float(getattr(old, "accel", 0.0)) != float(ax.accel):
                cmd = f"$12{idx}={float(ax.accel):g}"
                with suppress(Exception):
                    await engine.grbl.send(cmd, timeout=5.0)
                    applied.append(cmd)
            if float(old.speed_limits.max_feed) != float(ax.speed_limits.max_feed):
                # Firmware max rate ($110+) silently caps feed below the HMI
                # value (e.g. $110=1000 vs a 5000 step): write it through.
                cmd = f"$11{idx}={float(ax.speed_limits.max_feed):g}"
                with suppress(Exception):
                    await engine.grbl.send(cmd, timeout=5.0)
                    applied.append(cmd)
    if (marlin_steps or marlin_accel or marlin_rate) and engine.marlin.status == ConnState.READY:
        for letter, value in marlin_steps.items():
            cmd = f"M92 {letter}{value:g}"
            with suppress(Exception):
                await engine.marlin.send(cmd, timeout=5.0)
                applied.append(cmd)
        for letter, value in marlin_accel.items():
            cmd = f"M201 {letter}{value:g}"
            with suppress(Exception):
                await engine.marlin.send(cmd, timeout=5.0)
                applied.append(cmd)
        for letter, value in marlin_rate.items():
            cmd = f"M203 {letter}{value:g}"
            with suppress(Exception):
                await engine.marlin.send(cmd, timeout=5.0)
                applied.append(cmd)
        with suppress(Exception):
            await engine.marlin.send("M500", timeout=5.0)
            applied.append("M500")
    return applied


@router.put("/config")
async def put_config(payload: dict[str, Any], engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    if engine.state in (MachineState.RUNNING, MachineState.PAUSED):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot update machine config while {engine.state.value}",
        )
    old_cfg = engine.cfg
    new_cfg, backup_path = engine.config_mgr.update(payload)
    _apply_config(engine, new_cfg)
    applied_steps = await _apply_axis_firmware_settings(engine, old_cfg, new_cfg)
    engine.logger.log_event("INFO", "config", "CONFIG_UPDATED", f"Saved config (backup: {backup_path.name})")
    return {
        "ok": True,
        "backup": backup_path.name,
        "applied_steps": applied_steps,
        "config": new_cfg.model_dump(mode="json"),
        "tbd_items": engine.config_mgr.tbd_items(),
    }


@router.get("/config/backups")
async def list_config_backups(engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    return {"backups": engine.config_mgr.list_backups()}


@router.post("/config/restore")
async def restore_config_backup(
    req: RestoreBackupReq,
    engine: MachineEngine = Depends(get_engine),
) -> dict[str, Any]:
    if engine.state in (MachineState.RUNNING, MachineState.PAUSED):
        raise HTTPException(status_code=409, detail="Stop machine before restoring config backup")
    old_cfg = engine.cfg
    restored = engine.config_mgr.restore_backup(req.backup_name)
    _apply_config(engine, restored)
    applied_steps = await _apply_axis_firmware_settings(engine, old_cfg, restored)
    return {"ok": True, "applied_steps": applied_steps, "config": restored.model_dump(mode="json")}


@router.get("/config/tbd")
async def get_tbd_items(engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    return {"tbd_items": engine.config_mgr.tbd_items()}


# ----------------------------------------------------------------------
# Vision Live Feed, Calibration & Manual Trigger
# ----------------------------------------------------------------------
def _update_vision_config(engine: MachineEngine, updates: dict[str, Any], save: bool) -> None:
    data = engine.cfg.model_dump(mode="json")
    roi_keys = {"cx", "cy", "r_inner", "r_outer"}
    for k, v in updates.items():
        if k in roi_keys:
            data["vision"]["roi"][k] = v
        else:
            data["vision"]["thresholds"][k] = v
    if save:
        new_cfg, _ = engine.config_mgr.update(data)
    else:
        from backend.core.config import MachineConfig

        new_cfg = MachineConfig.model_validate(data)
    engine.cfg = new_cfg
    engine.vision_src.update_config(new_cfg.vision)


@router.post("/vision/calibrate")
async def vision_calibrate(
    req: VisionCalibrateReq,
    engine: MachineEngine = Depends(get_engine),
) -> dict[str, Any]:
    updates = req.model_dump(exclude_none=True)
    save = updates.pop("save", True)
    _update_vision_config(engine, updates, save)

    frame, _ = engine.get_active_vision_frame()
    preview_result = None
    if frame is not None:
        outcome = await asyncio.to_thread(engine.vision_pipeline.inspect, frame, engine.cfg.vision)
        preview_result = outcome.to_summary(engine.last_vision_image)

    return {
        "ok": True,
        "saved": save,
        "vision": engine.cfg.vision.model_dump(mode="json"),
        "preview": preview_result,
    }


@router.post("/vision/auto-center")
async def vision_auto_center(
    save: bool = Query(False),
    engine: MachineEngine = Depends(get_engine),
) -> dict[str, Any]:
    frame, _ = engine.get_active_vision_frame()
    if frame is None:
        raise HTTPException(status_code=503, detail="Camera frame unavailable")
    cx, cy, detected_r = await asyncio.to_thread(
        auto_center_roi, frame, build_bearing_cv_dict(engine.cfg.vision)
    )
    if detected_r is None:
        return {
            "ok": False,
            "detail": "No circular bearing ring detected in frame",
            "cx": cx,
            "cy": cy,
        }
    _update_vision_config(engine, {"cx": cx, "cy": cy}, save)
    outcome = await asyncio.to_thread(engine.vision_pipeline.inspect, frame, engine.cfg.vision)
    return {
        "ok": True,
        "cx": cx,
        "cy": cy,
        "detected_radius": detected_r,
        "vision": engine.cfg.vision.model_dump(mode="json"),
        "preview": outcome.to_summary(engine.last_vision_image),
    }


@router.get("/vision/samples")
async def list_vision_samples(engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    images_dir = engine.config_mgr.resolve_path(engine.cfg.logging.images_dir)
    if not images_dir.exists():
        return {"samples": []}
    entries = [
        e for e in os.scandir(images_dir)
        if e.is_file() and e.name.lower().endswith((".jpg", ".jpeg", ".png"))
    ]
    entries.sort(key=lambda e: e.stat().st_mtime, reverse=True)
    return {"samples": [e.name for e in entries[:30]]}


@router.post("/vision/sample")
async def vision_sample(
    req: VisionSampleReq,
    engine: MachineEngine = Depends(get_engine),
) -> dict[str, Any]:
    if req.clear:
        engine.set_sample_frame(None)
        return {"ok": True, "sample_active": False}

    if req.image_name:
        images_dir = engine.config_mgr.resolve_path(engine.cfg.logging.images_dir)
        target = images_dir / Path(req.image_name).name
        if not target.exists():
            raise FileNotFoundError(f"Sample image not found: {target.name}")
        img = cv2.imread(str(target))
        source = target.name
    elif req.image_b64:
        b64 = req.image_b64.split(",", 1)[-1]
        if len(b64) > 10_000_000:
            raise HTTPException(status_code=413, detail="Image payload too large")
        try:
            raw = base64.b64decode(b64, validate=True)
        except Exception as exc:
            raise CommandRejectedError(f"Invalid base64 image: {exc}") from exc
        arr = np.frombuffer(raw, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        source = "upload"
    else:
        raise CommandRejectedError("Specify image_name, image_b64, or clear=true")

    if img is None:
        raise CommandRejectedError("Failed to decode image")

    engine.set_sample_frame(img)
    outcome = await asyncio.to_thread(engine.vision_pipeline.inspect, img, engine.cfg.vision)
    return {
        "ok": True,
        "sample_active": True,
        "source": source,
        "preview": outcome.to_summary(None),
    }


@router.post("/vision/trigger")
async def vision_trigger(engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    summary = await engine.run_vision_inspection(from_cycle=True)
    return {"ok": True, "result": summary}


async def _encode_frame_jpeg(
    engine: MachineEngine,
    frame: Any,
    annotated: bool,
    mask: bool,
    quality: int,
) -> bytes:
    img = frame
    if annotated or mask:
        outcome = await asyncio.to_thread(
            engine.vision_pipeline.inspect, frame, engine.cfg.vision, include_mask=mask
        )
        img = outcome.annotated_bgr
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise HTTPException(status_code=500, detail="JPEG encode failed")
    return buf.tobytes()


@router.get("/vision/latest.jpg")
async def vision_latest_jpeg(
    request: Request,
    annotated: bool = Query(False),
    mask: bool = Query(False),
    engine: MachineEngine = Depends(get_engine),
) -> FastAPIResponse:
    frame, seq = engine.get_active_vision_frame()
    if frame is None:
        raise HTTPException(status_code=503, detail="Camera frame unavailable")
    cache_key = (seq, id(engine.cfg.vision))
    cache: dict[tuple[bool, bool], tuple[tuple[int, int], bytes]] = request.app.state.jpeg_cache
    # Never let a browser keep an old picture: the URL is the same, the frame is not.
    headers = {"Cache-Control": "no-store, must-revalidate"}
    cached = cache.get((annotated, mask))
    if cached and cached[0] == cache_key:
        return FastAPIResponse(content=cached[1], media_type="image/jpeg", headers=headers)
    jpeg = await _encode_frame_jpeg(engine, frame, annotated, mask, 85)
    cache[(annotated, mask)] = (cache_key, jpeg)
    return FastAPIResponse(content=jpeg, media_type="image/jpeg", headers=headers)


@router.get("/vision/mjpeg")
async def vision_mjpeg(
    request: Request,
    annotated: bool = Query(False),
    mask: bool = Query(False),
    engine: MachineEngine = Depends(get_engine),
) -> StreamingResponse:
    """Live view: push every new frame to the page as one open response.

    Raw frames go out at camera speed. Running the whole inspection on every
    frame costs ~40 ms on the UNO Q, which held the view at 8 fps and left the
    stream seconds behind the machine. The live page needs the picture, not a
    fresh verdict 20 times a second; /vision/trigger still inspects on demand.

    `annotated=1` (Mask or calibration) still runs the pipeline, but only every
    `_ANNOTATED_GAP_S`, so an overlay can never stall the stream. The encoded
    JPEG is shared through the same cache as /vision/latest.jpg.
    """
    cache: dict[tuple[bool, bool], tuple[tuple[int, int], bytes]] = request.app.state.jpeg_cache
    _ANNOTATED_GAP_S = 0.2
    gap = _ANNOTATED_GAP_S if (annotated or mask) else 0.0
    quality = 75 if (annotated or mask) else 80

    async def frame_gen():
        last_key: tuple[int, int] | None = None
        last_emit = 0.0
        try:
            while True:
                seq_now = engine.active_vision_seq()
                cfg_id = id(engine.cfg.vision)
                if (last_key is None or last_key != (seq_now, cfg_id)) and (
                    time.monotonic() - last_emit >= gap
                ):
                    frame, seq = engine.get_active_vision_frame()
                    if frame is not None:
                        key = (seq, cfg_id)
                        if key != last_key:
                            cached = cache.get((annotated, mask))
                            if cached and cached[0] == key:
                                jpeg = cached[1]
                            else:
                                jpeg = await _encode_frame_jpeg(engine, frame, annotated, mask, quality)
                                cache[(annotated, mask)] = (key, jpeg)
                            last_key = key
                            last_emit = time.monotonic()
                            yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            raise

    return StreamingResponse(
        frame_gen(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


# ----------------------------------------------------------------------
# Logs, Production Log & CSV Export
# ----------------------------------------------------------------------
@router.get("/logs")
async def get_logs(
    limit: int = Query(150, ge=1, le=1000),
    level: str | None = Query(None),
    engine: MachineEngine = Depends(get_engine),
) -> dict[str, Any]:
    return {"events": engine.logger.get_events(limit=limit, level=level)}


@router.get("/production")
async def get_production(
    limit: int = Query(100, ge=1, le=5000),
    mode: str | None = Query(None),
    verdict: str | None = Query(None),
    start_ts: float | None = Query(None),
    end_ts: float | None = Query(None),
    engine: MachineEngine = Depends(get_engine),
) -> dict[str, Any]:
    effective_mode = _effective_mode(mode, engine)
    return {
        "mode": effective_mode or "all",
        "stats": engine.counts,
        "records": engine.logger.get_production(
            limit=limit,
            mode=effective_mode,
            verdict=verdict,
            start_ts=start_ts,
            end_ts=end_ts,
        ),
    }


@router.post("/production/clear-sim")
async def clear_sim_production(
    req: ClearSimReq | None = None,
    engine: MachineEngine = Depends(get_engine),
) -> dict[str, Any]:
    res = engine.clear_sim_counts()
    engine.logger.log_event("INFO", "production", "CLEAR_SIM", f"Cleared {res['deleted']} simulation records")
    return {"ok": True, **res}


@router.post("/production/load-history")
async def load_historical_production(engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    return {"ok": True, "stats": engine.load_historical_counts()}


@router.get("/production/export.csv")
async def export_production_csv(
    mode: str | None = Query(None),
    verdict: str | None = Query(None),
    start_ts: float | None = Query(None),
    end_ts: float | None = Query(None),
    engine: MachineEngine = Depends(get_engine),
) -> StreamingResponse:
    records = engine.logger.get_production(
        limit=5000,
        mode=_effective_mode(mode, engine),
        verdict=verdict,
        start_ts=start_ts,
        end_ts=end_ts,
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "timestamp", "mode", "cycle", "verdict", "cycle_time_s", "image_path", "checks"])
    for r in records:
        writer.writerow(
            [
                r["id"],
                r["ts"],
                r.get("mode", "sim"),
                r["cycle"],
                r["verdict"],
                r["cycle_time_s"],
                r["image_path"] or "",
                "; ".join(f"{c['name']}={c['value']}({c['pass']})" for c in r.get("checks", [])),
            ]
        )
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=production_log.csv"},
    )


# ----------------------------------------------------------------------
# I/O & Controller Diagnostics (Integrated with Recipe & I/O Tab)
# ----------------------------------------------------------------------
@router.get("/diagnostics")
async def get_diagnostics(engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    marlin_settings = {}
    grbl_settings = {}
    # A controller in reconnect keeps the command lock, so never wait on it:
    # the panel must answer even when a board is unplugged.
    try:
        marlin_settings = await asyncio.wait_for(
            engine.marlin.read_settings(force=False), timeout=2.0
        )
    except Exception:
        pass
    try:
        grbl_settings = await asyncio.wait_for(
            engine.grbl.read_settings(force=False), timeout=2.0
        )
    except Exception:
        pass
    return {
        "controllers": {
            "marlin": {
                **engine.marlin.get_stats(),
                "serial_log": engine.marlin.get_serial_log(120),
                "settings": marlin_settings,
            },
            "grbl": {
                **engine.grbl.get_stats(),
                "serial_log": engine.grbl.get_serial_log(120),
                "settings": grbl_settings,
            },
            "uno_q": {
                **engine.uno_q.get_stats(),
                "serial_log": engine.uno_q.get_serial_log(120),
            },
            "camera": engine.vision_src.get_stats(),
        },
        "inputs": engine.io.inputs,
        "outputs": engine.io.outputs,
        "tbd_items": engine.config_mgr.tbd_items(),
        "vision_debug_line": engine.last_vision_debug_line,
    }


@router.post("/diagnostics/reconnect/{target}")
async def reconnect_target(
    target: Literal["marlin", "grbl", "uno_q", "camera"],
    engine: MachineEngine = Depends(get_engine),
) -> dict[str, Any]:
    """Manual refresh: drop the link now and reconnect, on operator demand.

    For serial controllers a READY link is dropped through the normal
    transport-drop path (close + reconnect loop, alarm grace applies); a link
    that is already down gets an immediate open attempt instead of waiting
    out the reconnect backoff. The camera capture thread is restarted, which
    also re-establishes the USB adb forward for the phone stream.
    """
    if engine.state in (MachineState.RUNNING, MachineState.PAUSED):
        raise HTTPException(status_code=409, detail="Stop automatic cycle before refreshing a link")

    if target == "camera":
        src = engine.vision_src
        if engine.sim_mode:
            src.simulate_reconnect()  # type: ignore[attr-defined]
        else:
            def _restart() -> None:
                src.stop()
                src.start()

            await asyncio.to_thread(_restart)
        stats = src.get_stats()
        return {"ok": True, "target": target, "status": stats.get("status")}

    ctrl = {"marlin": engine.marlin, "grbl": engine.grbl, "uno_q": engine.uno_q}[target]
    if engine.sim_mode and hasattr(ctrl, "simulate_reconnect"):
        await ctrl.simulate_reconnect()  # type: ignore[attr-defined]
    elif hasattr(ctrl, "_handle_transport_drop"):
        if ctrl.status == ConnState.READY:
            await ctrl._handle_transport_drop(f"manual refresh requested for {target}")  # noqa: SLF001
        else:
            asyncio.create_task(ctrl._open_connection())  # noqa: SLF001
    else:
        raise HTTPException(status_code=400, detail=f"{target} controller does not support manual reconnect")
    return {"ok": True, "target": target, "status": ctrl.status.value}


@router.post("/diagnostics/serial/{controller}")
async def send_raw_serial(
    controller: Literal["marlin", "grbl", "uno_q"],
    req: RawSerialReq,
    engine: MachineEngine = Depends(get_engine),
) -> dict[str, Any]:
    # One access level: the HMI has no Operator/Engineer switch, so no PIN here.
    # The cycle guard stays, so motion cannot be started from a console command.
    if engine.state in (MachineState.RUNNING, MachineState.PAUSED):
        raise HTTPException(status_code=409, detail="Stop automatic cycle before sending raw serial commands")
    ctrl = {"marlin": engine.marlin, "grbl": engine.grbl, "uno_q": engine.uno_q}[controller]
    resp = await ctrl.send(req.command, timeout=5.0)
    return {"ok": resp.ok, "lines": resp.lines, "error": resp.error, "latency_ms": resp.latency_ms}


# ----------------------------------------------------------------------
# Simulation Mode Fault / Sensor Injection Endpoints
# ----------------------------------------------------------------------
def _require_sim(engine: MachineEngine) -> None:
    if not engine.sim_mode:
        raise HTTPException(status_code=403, detail="Simulation endpoints disabled in MODE=real")


@router.post("/sim/estop")
async def sim_estop(req: SimEstopReq, engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    _require_sim(engine)
    engine.io.set_sim_estop(req.active)
    return {"ok": True, "estop": req.active}


@router.post("/sim/disconnect")
async def sim_disconnect(req: SimDisconnectReq, engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    _require_sim(engine)
    if req.target == "marlin":
        if req.disconnected:
            await engine.marlin.simulate_disconnect()  # type: ignore[attr-defined]
        else:
            await engine.marlin.simulate_reconnect()  # type: ignore[attr-defined]
    elif req.target == "grbl":
        if req.disconnected:
            await engine.grbl.simulate_disconnect()  # type: ignore[attr-defined]
        else:
            await engine.grbl.simulate_reconnect()  # type: ignore[attr-defined]
    else:
        assert isinstance(engine.vision_src, SimVisionSource)
        if req.disconnected:
            engine.vision_src.simulate_disconnect()
        else:
            engine.vision_src.simulate_reconnect()
    return {"ok": True, "target": req.target, "disconnected": req.disconnected}


@router.post("/sim/input")
async def sim_input(req: SimInputReq, engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    _require_sim(engine)
    if req.input not in engine.cfg.inputs:
        raise HTTPException(status_code=404, detail=f"Unknown input '{req.input}'")
    engine.io.set_sim_input_override(req.input, req.value)
    return {"ok": True, "input": req.input, "value": req.value}


@router.post("/sim/vision-defect")
async def sim_vision_defect(req: SimVisionDefectReq, engine: MachineEngine = Depends(get_engine)) -> dict[str, Any]:
    _require_sim(engine)
    assert isinstance(engine.vision_src, SimVisionSource)
    engine.vision_src.defect_mode = req.mode
    return {"ok": True, "mode": req.mode}
