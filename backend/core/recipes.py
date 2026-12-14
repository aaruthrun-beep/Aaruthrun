"""Recipe (program) YAML loader, schema validator, create/store/delete manager."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
import yaml

from backend.core.config import MachineConfig, RECIPES_DIR

_RETRY_RE = re.compile(r"^retry\s+(\d+)$", re.IGNORECASE)


def extract_move_targets(params: dict[str, Any]) -> dict[str, float]:
    if "axes" in params and isinstance(params["axes"], dict):
        return {str(ax): float(val) for ax, val in params["axes"].items()}
    if "axis" in params and "to" in params:
        return {str(params["axis"]): float(params["to"])}
    return {}


def extract_move_deltas(params: dict[str, Any]) -> dict[str, float]:
    """Relative move amounts: `{axis, delta}` or `{deltas: {axis: delta}}`.

    A step with deltas moves that far from wherever the axis is when the
    step runs, instead of to an absolute target.
    """
    if "deltas" in params and isinstance(params["deltas"], dict):
        return {str(ax): float(val) for ax, val in params["deltas"].items()}
    if "axis" in params and "delta" in params:
        return {str(params["axis"]): float(params["delta"])}
    return {}


class RecipeValidationError(ValueError):
    """Raised when a recipe fails structural or machine-bounds validation."""


class RecipeStep(BaseModel):
    id: int = Field(..., ge=1)
    name: str = Field(..., min_length=1)
    subsystem: str = Field(..., min_length=1)
    action: Literal[
        "move",
        "home",
        "valve",
        "relay",
        "pwm",
        "servo",
        "delay",
        "wait_input",
        "vision_inspect",
        "divert",
        "counter",
    ]
    params: dict[str, Any] = Field(default_factory=dict)
    wait: str = "none"
    timeout: float = Field(5.0, gt=0.0, le=300.0)
    on_timeout: str = "alarm"

    @model_validator(mode="before")
    @classmethod
    def _normalize_wait_alias(cls, data: Any) -> Any:
        if isinstance(data, dict) and "wait_condition" in data and "wait" not in data:
            copied = dict(data)
            copied["wait"] = copied.pop("wait_condition")
            return copied
        return data

    def parse_on_timeout(self) -> tuple[str, int]:
        raw = self.on_timeout.strip().lower()
        if raw in ("alarm", "halt", "stop", "skip"):
            return ("skip" if raw == "skip" else "halt"), 0
        m = _RETRY_RE.match(raw)
        if m:
            retries = int(m.group(1))
            if retries >= 1:
                return "retry", retries
        raise RecipeValidationError(
            f"Step {self.id} '{self.name}': invalid on_timeout '{self.on_timeout}' (expected halt | retry N | skip)"
        )


class Recipe(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = "default"
    description: str = ""
    cycle_count: int = Field(5, ge=1, le=10000)
    batch_pause_s: float = Field(10.0, ge=0.0, le=3600.0)
    ball_count: int = Field(7, ge=1, le=30)
    steps: list[RecipeStep] = Field(..., min_length=1)


def validate_recipe_against_machine(recipe: Recipe, cfg: MachineConfig) -> list[str]:
    """Validate step IDs, logical axis/output/input names, travel limits, and speeds."""
    errors: list[str] = []
    seen_ids: set[int] = set()

    for step in recipe.steps:
        if step.id in seen_ids:
            errors.append(f"Duplicate step id {step.id}")
        seen_ids.add(step.id)

        try:
            step.parse_on_timeout()
        except RecipeValidationError as exc:
            errors.append(str(exc))

        p = step.params
        if step.action == "move":
            targets = extract_move_targets(p)
            deltas = extract_move_deltas(p)
            if not targets and not deltas:
                errors.append(
                    f"Step {step.id}: move requires {{axis, to}}, {{axes: {{...}}}}, "
                    f"{{axis, delta}} or {{deltas: {{...}}}}"
                )
                continue
            if targets and deltas:
                errors.append(f"Step {step.id}: use either absolute targets or deltas, not both")

            feed = p.get("feed")
            for ax_name in {**targets, **deltas}:
                if ax_name not in cfg.axes:
                    errors.append(f"Step {step.id}: unknown logical axis '{ax_name}'")
                    continue
                ax_cfg = cfg.axes[ax_name]
                # Travel limits are not checked: a program may command any value.
                if feed is not None:
                    fval = float(feed)
                    if not (ax_cfg.speed_limits.min_feed <= fval <= ax_cfg.speed_limits.max_feed):
                        errors.append(
                            f"Step {step.id}: feed {fval} for {ax_name} outside "
                            f"[{ax_cfg.speed_limits.min_feed}, {ax_cfg.speed_limits.max_feed}]"
                        )

        elif step.action == "home":
            axes_list = p.get("axes")
            if axes_list is not None:
                for ax_name in axes_list:
                    if ax_name not in cfg.axes:
                        errors.append(f"Step {step.id}: unknown axis '{ax_name}' in home")

        elif step.action in ("valve", "relay", "pwm"):
            out_name = p.get("output")
            if out_name not in cfg.outputs:
                errors.append(f"Step {step.id}: unknown output '{out_name}'")
            else:
                kind = cfg.outputs[out_name].kind
                if step.action == "relay" and kind != "relay":
                    errors.append(f"Step {step.id}: relay action needs a relay output, '{out_name}' is {kind}")
                if step.action == "pwm" and kind not in ("pwm", "mosfet"):
                    errors.append(f"Step {step.id}: pwm action needs a pwm/mosfet output, '{out_name}' is {kind}")
                if step.action == "valve" and kind == "servo":
                    errors.append(f"Step {step.id}: use the servo action for servo output '{out_name}'")
                level = p.get("level")
                if level is not None:
                    try:
                        lv = float(level)
                    except (TypeError, ValueError):
                        errors.append(f"Step {step.id}: pwm level {level!r} is not a number")
                    else:
                        if not (0.0 <= lv <= 100.0):
                            errors.append(f"Step {step.id}: pwm level {level} must be 0..100")
                        elif kind not in ("pwm", "mosfet"):
                            errors.append(f"Step {step.id}: level only applies to pwm/mosfet outputs, '{out_name}' is {kind}")
            confirm = p.get("confirm_input")
            if confirm and confirm not in cfg.inputs:
                errors.append(f"Step {step.id}: unknown confirm_input '{confirm}'")

        elif step.action == "servo":
            out_name = p.get("output", "servo_ball_gate")
            if out_name not in cfg.outputs:
                errors.append(f"Step {step.id}: unknown servo output '{out_name}'")
            angle = p.get("angle")
            if angle is not None and not (0 <= int(angle) <= 180):
                errors.append(f"Step {step.id}: servo angle {angle} must be 0..180")

        elif step.action == "wait_input":
            in_name = p.get("input")
            if in_name not in cfg.inputs:
                errors.append(f"Step {step.id}: unknown input '{in_name}'")

        elif step.action == "divert":
            pass_out = p.get("pass_output")
            fail_out = p.get("fail_output")
            if pass_out or fail_out:
                # Two-cylinder mode: each verdict has its own output.
                for key, name in (("pass_output", pass_out), ("fail_output", fail_out)):
                    if name and name not in cfg.outputs:
                        errors.append(f"Step {step.id}: unknown {key} '{name}'")
            else:
                out_name = p.get("output", "valve_diverter")
                if out_name not in cfg.outputs:
                    errors.append(f"Step {step.id}: unknown diverter output '{out_name}'")

    return errors


class RecipeManager:
    """Loads, validates, lists, creates, saves, and deletes YAML programs in /recipes."""

    def __init__(self, recipes_dir: Path | None = None) -> None:
        self.recipes_dir = Path(recipes_dir) if recipes_dir else RECIPES_DIR
        self.recipes_dir.mkdir(parents=True, exist_ok=True)

    def _safe_path(self, name: str) -> Path:
        clean = re.sub(r"[^a-zA-Z0-9_-]", "", name.strip())
        if not clean:
            raise RecipeValidationError("Invalid program name (use letters, digits, '-' or '_')")
        return self.recipes_dir / f"{clean}.yaml"

    def list_recipes(self) -> list[str]:
        return sorted(p.stem for p in self.recipes_dir.glob("*.yaml"))

    def load(self, name: str, cfg: MachineConfig | None = None) -> Recipe:
        path = self._safe_path(name)
        if not path.exists():
            raise FileNotFoundError(f"Program '{name}' not found")
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        raw.setdefault("name", path.stem)
        recipe = Recipe.model_validate(raw)
        if cfg is not None:
            errs = validate_recipe_against_machine(recipe, cfg)
            if errs:
                raise RecipeValidationError("; ".join(errs))
        return recipe

    def create(self, name: str, payload: dict[str, Any] | None, cfg: MachineConfig) -> Recipe:
        path = self._safe_path(name)
        if path.exists():
            raise RecipeValidationError(f"Program '{path.stem}' already exists")
        base_payload = dict(payload or {})
        base_payload["name"] = path.stem
        if not base_payload.get("steps"):
            base_payload.setdefault("description", f"Custom program {path.stem}")
            base_payload.setdefault("ball_count", 7)
            base_payload["steps"] = [
                {
                    "id": 1,
                    "name": "Home or delay check",
                    "subsystem": "transfer",
                    "action": "delay",
                    "params": {"seconds": 0.2},
                    "wait": "delay",
                    "timeout": 3.0,
                    "on_timeout": "halt",
                }
            ]
        return self.save(path.stem, base_payload, cfg)

    def save(self, name: str, payload: dict[str, Any], cfg: MachineConfig) -> Recipe:
        path = self._safe_path(name)
        data = dict(payload)
        data["name"] = path.stem
        recipe = Recipe.model_validate(data)
        errs = validate_recipe_against_machine(recipe, cfg)
        if errs:
            raise RecipeValidationError("; ".join(errs))
        tmp = path.with_suffix(".yaml.tmp")
        tmp.write_text(yaml.safe_dump(recipe.model_dump(mode="json"), sort_keys=False), encoding="utf-8")
        tmp.replace(path)
        return recipe

    def delete(self, name: str, active_name: str) -> None:
        path = self._safe_path(name)
        if not path.exists():
            raise FileNotFoundError(f"Program '{name}' not found")
        existing = self.list_recipes()
        if len(existing) <= 1:
            raise RecipeValidationError("Cannot delete the last remaining program")
        if path.stem == active_name:
            raise RecipeValidationError(f"Program '{path.stem}' is currently active — activate another program first")
        path.unlink()
