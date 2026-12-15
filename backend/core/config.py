"""Machine configuration loader, validator, backup manager, and TBD placeholder audit."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
from typing import Any, Literal

from pydantic import BaseModel, Field
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = BACKEND_DIR / "config" / "machine.yaml"
DEFAULT_BACKUP_DIR = BACKEND_DIR / "config" / "backups"
RECIPES_DIR = REPO_ROOT / "recipes"


class CycleDefaults(BaseModel):
    cycle_count: int = Field(5, ge=1, le=10000)
    batch_pause_s: float = Field(10.0, ge=0.0, le=3600.0)
    ball_count: int = Field(7, ge=1, le=30)


class MachineInfoConfig(BaseModel):
    name: str = "JANATICS Bearing Cell 01"
    footprint_mm: list[int] = Field(default_factory=lambda: [700, 500])
    mode: Literal["sim", "real"] = "sim"
    active_recipe: str = "default"
    engineer_pin: str = "1234"
    tablet_screen_size: str = "TBD_TABLET_SCREEN_SIZE"
    yield_warn_pct: float = 90.0
    yield_alarm_pct: float = 75.0
    cycle_defaults: CycleDefaults = Field(default_factory=CycleDefaults)


class NetworkConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8000
    ws_rate_hz: float = Field(50.0, ge=1.0, le=200.0)
    uno_q_ip: str = "TBD_UNO_Q_LAN_IP"
    ssid: str = "TBD_PRIVATE_ROUTER_SSID"


class SerialControllerConfig(BaseModel):
    enabled: bool = True
    serial_port: str
    baudrate: int = 115200
    timeout_s: float = 5.0
    reconnect_initial_s: float = 0.5
    reconnect_max_s: float = 10.0
    poll_moving_hz: float = 8.0
    poll_idle_hz: float = 1.5
    driver_slots: int = 5
    board_model: str = "TBD_BOARD_MODEL"


class ControllersConfig(BaseModel):
    marlin: SerialControllerConfig
    grbl: SerialControllerConfig
    # The UNO Q sketch (unoq6) answers GRBL over the board's TCP bridge.  The
    # relay module and the MCU outputs live there, not on the Mega, so they
    # get their own link instead of riding on the GRBL/Mega port.
    uno_q: SerialControllerConfig = Field(
        default_factory=lambda: SerialControllerConfig(
            serial_port="socket://127.0.0.1:8890",
            baudrate=115200,
            driver_slots=8,
            board_model="Arduino UNO Q (unoq6 firmware over the USB router bridge)",
        )
    )


class SpeedLimits(BaseModel):
    min_feed: float = Field(50.0, gt=0)
    max_feed: float = Field(6000.0, gt=0)


class AxisConfig(BaseModel):
    label: str
    subsystem: str
    controller: Literal["marlin", "grbl"]
    physical_axis: str
    hardware_tag: str = "TBD_MOTOR_SPEC"
    units: str = "mm"
    steps_per_mm: float = Field(80.0, gt=0)
    # Acceleration in axis units/s^2 (mm/s^2 or deg/s^2). Both firmwares use
    # one accel value for accel and decel (Marlin M201, GRBL $120-$126);
    # saved values are written through to the controller like steps_per_mm.
    accel: float = Field(1000.0, gt=0)
    max_travel: float = Field(100.0, gt=0)
    min_travel: float = 0.0
    home_dir: int = -1
    # Home by searching for this axis's endstop switch in software (guarded
    # small steps, zero set where it triggers) instead of firmware G28/$H.
    # For cells whose switches sit opposite the firmware home direction.
    soft_home: bool = False
    # Which endstop soft home looks for (a M119 key, e.g. "z_max"). Empty
    # means the min switch of the physical axis ("z_min" for Z).
    home_endstop: str | None = None
    # Soft home: search only in home_dir (True) or try the other way too
    # (False). One-way is right when the switch is known to sit on that side.
    home_search_one_way: bool = False
    # Software direction invert. When true the value sent to the controller is
    # the negative of the logical position, and the reported position is flipped
    # back, so the motor turns the other way without a firmware change.
    invert: bool = False
    # Manual zero reference (software homing without switches): the physical
    # controller value that counts as logical 0. Set from the Jog screen's
    # "Set 0" button after moving the axis to its zero position by hand.
    zero_offset: float = 0.0
    home_feed: float = Field(1500.0, gt=0)
    speed_limits: SpeedLimits = Field(default_factory=SpeedLimits)
    sim_speed_scale: float = Field(1.0, gt=0)


class OutputConfig(BaseModel):
    label: str
    subsystem: str
    kind: Literal["valve", "mosfet", "servo", "relay", "pwm"] = "valve"
    controller: Literal["marlin", "grbl", "uno_q"] = "marlin"
    pin: int = -1
    pin_tag: str = "TBD_PIN"
    cylinder_spec: str = "TBD_CYLINDER_SPEC"
    active_high: bool = True
    closed_angle: int = 0
    open_angle: int = 90
    travel_time_s: float = Field(0.25, ge=0.0)
    # One solenoid, spring return: dropping the pin returns the cylinder.
    spring_return: bool = False


class InputConfig(BaseModel):
    label: str
    kind: Literal["safety", "endstop", "sensor"] = "sensor"
    controller: Literal["marlin", "grbl"] = "marlin"
    pin_tag: str = "TBD_PIN"
    normally_closed: bool = False
    endstop_key: str | None = None
    active_label: str = "TRIGGERED"
    clear_label: str = "CLEAR"
    abnormal_when: bool | None = None


class VisionRoiConfig(BaseModel):
    cx: int = 320
    cy: int = 240
    r_inner: int = 84
    r_outer: int = 119
    # Keep the circle near the one that is set here. Turn it off when the part
    # moves a long way and the ring search must be free to follow it.
    lock_to_configured: bool = False


class VisionThresholdsConfig(BaseModel):
    expected_ball_count: int = 7
    ball_mode: int = 1
    ball_r_min: int = 3
    ball_r_max: int = 26
    hough_p2: int = 22
    ball_v_min: int = 115
    ball_v_max: int = 70
    ball_s_max: int = 140
    h_min: int = 0
    h_max: int = 179
    s_min: int = 0
    s_max: int = 120
    v_min: int = 0
    v_max: int = 75
    min_crown_area: int = 3500
    min_presence_edges: int = 500
    min_angular_uniformity: float = 0.72
    consensus_frames: int = Field(3, ge=1, le=9)
    min_luma: float = Field(25.0, ge=0.0, le=255.0)
    max_luma: float = Field(235.0, ge=0.0, le=255.0)


class VisionConfig(BaseModel):
    camera_model: str = "USB AVC Streamer on phone (H.264 over USB)"
    stream_url: str = "tcp://127.0.0.1:8899"
    # Stretch the picture up by this factor before it is used or shown.
    # A camera that looks at the plate from the side turns the round bearing
    # into a wide ellipse. 1.0 keeps the camera picture as it comes.
    aspect_y_scale: float = Field(1.0, ge=0.5, le=4.0)
    led_output: str = "inspection_led"
    led_settle_ms: int = 150
    capture_timeout_s: float = 3.0
    sim_pass_probability: float = Field(0.80, ge=0.0, le=1.0)
    sim_sample_dir: str = ""
    roi: VisionRoiConfig = Field(default_factory=VisionRoiConfig)
    thresholds: VisionThresholdsConfig = Field(default_factory=VisionThresholdsConfig)


class TwinNodeBinding(BaseModel):
    glb_node: str
    motion: Literal["linear", "rotary"] = "linear"
    direction: list[float] = Field(default_factory=lambda: [1.0, 0.0, 0.0])
    scale: float = 0.001
    offset: float = 0.0


class TwinActuatorBinding(BaseModel):
    glb_node: str
    travel_distance: float = 0.05
    motion: Literal["linear", "rotary"] = "linear"
    direction: list[float] = Field(default_factory=lambda: [0.0, -1.0, 0.0])


class TwinConfig(BaseModel):
    glb_url: str = "/model/machine.glb"
    glb_file_status: str = "TBD_FUSION_GLB_EXPORT"
    default_renderer: Literal["3d", "2d"] = "3d"
    nodes: dict[str, TwinNodeBinding] = Field(default_factory=dict)
    actuators: dict[str, TwinActuatorBinding] = Field(default_factory=dict)


class LoggingConfig(BaseModel):
    sqlite_path: str = "data/hmi_logs.db"
    serial_log_dir: str = "data/serial_logs"
    serial_log_max_bytes: int = 1048576
    serial_log_backups: int = 5
    images_dir: str = "data/images"
    max_saved_images: int = 500
    max_db_events: int = 50000


class MachineConfig(BaseModel):
    machine: MachineInfoConfig
    network: NetworkConfig
    controllers: ControllersConfig
    axes: dict[str, AxisConfig]
    outputs: dict[str, OutputConfig]
    inputs: dict[str, InputConfig]
    vision: VisionConfig
    twin: TwinConfig
    logging: LoggingConfig


def collect_tbd_items(data: Any, prefix: str = "") -> list[dict[str, str]]:
    """Recursively collect every config field containing a TBD_ placeholder."""
    found: list[dict[str, str]] = []
    if isinstance(data, dict):
        for key, value in data.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            found.extend(collect_tbd_items(value, path))
    elif isinstance(data, list):
        for idx, item in enumerate(data):
            found.extend(collect_tbd_items(item, f"{prefix}[{idx}]"))
    elif isinstance(data, str) and "TBD_" in data:
        found.append({"path": prefix, "value": data})
    return found


class ConfigManager:
    """Thread/async-friendly manager for loading, validating, backing up, and saving machine.yaml."""

    def __init__(self, config_path: Path | None = None, backup_dir: Path | None = None) -> None:
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        self.backup_dir = Path(backup_dir) if backup_dir else DEFAULT_BACKUP_DIR
        self._config: MachineConfig = self.load()

    @property
    def config(self) -> MachineConfig:
        return self._config

    def load(self) -> MachineConfig:
        raw = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        cfg = MachineConfig.model_validate(raw)
        env_mode = os.getenv("MODE", "").strip().lower()
        if env_mode in ("sim", "real"):
            cfg.machine.mode = env_mode  # type: ignore[assignment]
        self._config = cfg
        return cfg

    def create_backup(self, tag: str = "auto") -> Path:
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest = self.backup_dir / f"machine_{ts}_{tag}.yaml"
        if self.config_path.exists():
            shutil.copy2(self.config_path, dest)
        else:
            dest.write_text(
                yaml.safe_dump(self._config.model_dump(mode="json"), sort_keys=False),
                encoding="utf-8",
            )
        return dest

    def list_backups(self) -> list[dict[str, Any]]:
        if not self.backup_dir.exists():
            return []
        files = sorted(self.backup_dir.glob("machine_*.yaml"), reverse=True)
        return [
            {
                "name": f.name,
                "size_bytes": f.stat().st_size,
                "modified_ts": f.stat().st_mtime,
            }
            for f in files
        ]

    def update(self, new_payload: dict[str, Any]) -> tuple[MachineConfig, Path]:
        """Validate new config payload, backup previous file, and persist atomically."""
        validated = MachineConfig.model_validate(new_payload)
        backup_path = self.create_backup(tag="pre_save")
        yaml_text = yaml.safe_dump(validated.model_dump(mode="json"), sort_keys=False)
        tmp_path = self.config_path.with_suffix(".yaml.tmp")
        tmp_path.write_text(yaml_text, encoding="utf-8")
        tmp_path.replace(self.config_path)
        self._config = validated
        return validated, backup_path

    def restore_backup(self, backup_name: str) -> MachineConfig:
        safe_name = Path(backup_name).name
        target = self.backup_dir / safe_name
        if not target.exists():
            raise FileNotFoundError(f"Backup not found: {safe_name}")
        raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
        validated = MachineConfig.model_validate(raw)
        self.create_backup(tag="pre_restore")
        shutil.copy2(target, self.config_path)
        self._config = validated
        return validated

    def resolve_path(self, relative_or_abs: str) -> Path:
        p = Path(relative_or_abs)
        return p if p.is_absolute() else (BACKEND_DIR / p)

    def tbd_items(self) -> list[dict[str, str]]:
        return collect_tbd_items(self._config.model_dump(mode="json"))
