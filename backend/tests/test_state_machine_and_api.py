"""End-to-end tests for state machine, continuous cycle loop, program CRUD, jog control, and API."""

from __future__ import annotations

from pathlib import Path
import time
import yaml

from fastapi.testclient import TestClient

from backend.core.config import DEFAULT_CONFIG_PATH
from backend.core.recipes import RECIPES_DIR
from backend.main import create_app


def _make_isolated_env(tmp_path: Path) -> tuple[Path, Path]:
    raw_cfg = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    raw_cfg["machine"]["mode"] = "sim"
    raw_cfg["machine"]["active_recipe"] = "default"
    raw_cfg["logging"]["sqlite_path"] = str(tmp_path / "test.db")
    raw_cfg["logging"]["serial_log_dir"] = str(tmp_path / "serial")
    raw_cfg["logging"]["images_dir"] = str(tmp_path / "images")
    cfg_path = tmp_path / "machine.yaml"
    cfg_path.write_text(yaml.safe_dump(raw_cfg), encoding="utf-8")

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir(parents=True, exist_ok=True)
    default_yaml = yaml.safe_load((RECIPES_DIR / "default.yaml").read_text(encoding="utf-8"))
    (recipes_dir / "default.yaml").write_text(yaml.safe_dump(default_yaml), encoding="utf-8")

    fast_recipe = {
        "name": "fast_acceptance",
        "description": "Fast batch cycle test recipe",
        "cycle_count": 3,
        "batch_pause_s": 0.15,
        "ball_count": 7,
        "steps": [
            {
                "id": 1,
                "name": "Dispense ring",
                "subsystem": "dispenser",
                "action": "move",
                "params": {"axis": "dispenser_arm", "to": 60.0, "feed": 6000},
                "wait": "move_complete",
                "timeout": 3.0,
                "on_timeout": "halt",
            },
            {
                "id": 2,
                "name": "Transfer shuttle",
                "subsystem": "transfer",
                "action": "move",
                "params": {"axis": "transfer_x", "to": 200.0, "feed": 8000},
                "wait": "move_complete",
                "timeout": 3.0,
                "on_timeout": "halt",
            },
            {
                "id": 3,
                "name": "Ball gate pulse",
                "subsystem": "ball_feed",
                "action": "servo",
                "params": {"output": "servo_ball_gate", "angle": 95, "return_angle": 15, "dwell_s": 0.02},
                "wait": "delay",
                "timeout": 2.0,
                "on_timeout": "halt",
            },
            {
                "id": 4,
                "name": "Press spacer",
                "subsystem": "press",
                "action": "valve",
                "params": {"output": "valve_press", "state": "pulse", "duration_s": 0.05},
                "wait": "delay",
                "timeout": 3.0,
                "on_timeout": "halt",
            },
            {
                "id": 5,
                "name": "Vision inspect",
                "subsystem": "vision",
                "action": "vision_inspect",
                "params": {"led_output": "inspection_led", "settle_s": 0.02},
                "wait": "vision_result",
                "timeout": 3.0,
                "on_timeout": "halt",
            },
            {
                "id": 6,
                "name": "Divert",
                "subsystem": "diverter",
                "action": "divert",
                "params": {"output": "valve_diverter", "pass_state": False, "fail_state": True, "dwell_s": 0.02},
                "wait": "delay",
                "timeout": 2.0,
                "on_timeout": "halt",
            },
            {
                "id": 7,
                "name": "Counter & return",
                "subsystem": "transfer",
                "action": "counter",
                "params": {"return_axis": "transfer_x", "return_to": 0.0, "return_feed": 8000},
                "wait": "move_complete",
                "timeout": 3.0,
                "on_timeout": "halt",
            },
        ],
    }
    (recipes_dir / "fast_acceptance.yaml").write_text(yaml.safe_dump(fast_recipe), encoding="utf-8")
    return cfg_path, recipes_dir


def test_default_recipe_27_steps_and_program_crud(tmp_path: Path) -> None:
    cfg_path, recipes_dir = _make_isolated_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=5.0)
    with TestClient(app) as client:
        assert client.get("/health").json()["state"] == "HOMING_REQUIRED"
        r = client.get("/recipes/default")
        assert r.status_code == 200
        data = r.json()
        assert len(data["steps"]) == 27
        assert data["ball_count"] == 7
        assert all(s["action"] != "wait_input" for s in data["steps"])

        # Line order: rings, balls, spacer, crown press, arm 180, rail 2, vision, push
        actions = [s["action"] for s in data["steps"]]
        actions_all = [s["action"] for s in data["steps"]]
        assert actions_all[actions_all.index("vision_inspect") + 1] == "divert"
        arm_step = next(s for s in data["steps"] if s["params"].get("axis") == "pick_place_arm")
        rail2_park = next(
            s for s in data["steps"]
            if s["params"].get("axis") == "rail_2_x" and s["params"].get("to") == 300
        )
        rail2_run = next(
            s for s in data["steps"]
            if s["params"].get("axis") == "rail_2_x" and s["params"].get("to") == 0
        )
        shuttle_to_arm = next(
            s for s in data["steps"]
            if s["params"].get("axis") == "transfer_x" and s["params"].get("to") == 620
        )
        assert arm_step["params"]["to"] == 180
        # rail 2 waits at the far end, the shuttle comes to the arm, then the arm drops the part
        assert rail2_park["id"] == 4
        assert rail2_park["id"] < shuttle_to_arm["id"] < arm_step["id"] < rail2_run["id"]
        # Both sorting pistons start retracted, before any rail motion
        retract = [
            s for s in data["steps"]
            if s["action"] == "valve"
            and s["params"].get("output") in ("valve_accept_push", "valve_reject_push")
        ]
        assert [s["params"]["output"] for s in retract] == ["valve_accept_push", "valve_reject_push"]
        assert all(s["params"]["state"] is False for s in retract)
        assert all(s["id"] < rail2_park["id"] for s in retract)
        # The second rail stops at the vision station before the piston push
        vision_idx = actions_all.index("vision_inspect")
        assert data["steps"][vision_idx - 2]["params"].get("axis") == "rail_2_x"
        assert data["steps"][vision_idx - 1]["action"] == "delay"
        assert data["steps"][vision_idx - 1]["subsystem"] == "transfer"
        divert = next(s for s in data["steps"] if s["action"] == "divert")["params"]
        assert divert["pass_output"] == "valve_accept_push"
        assert divert["fail_output"] == "valve_reject_push"
        assert [s["params"].get("output") for s in data["steps"] if s["action"] == "valve"] == [
            "valve_accept_push",
            "valve_reject_push",
            "valve_inner_shift",
            "gripper_jaw",
            "gripper_jaw",
            "valve_press",
        ]

        # Add a new program
        c = client.post(
            "/recipes",
            json={
                "name": "bearing_6205",
                "description": "6205 variant",
                "cycle_count": 5,
                "batch_pause_s": 10.0,
                "ball_count": 9,
            },
        )
        assert c.status_code == 200
        assert "bearing_6205" in client.get("/recipes").json()["recipes"]

        # Store updated step into bearing_6205
        prog = c.json()["recipe"]
        prog["steps"][0]["name"] = "Updated wait"
        u = client.put("/recipes/bearing_6205", json=prog)
        assert u.status_code == 200
        assert u.json()["recipe"]["steps"][0]["name"] == "Updated wait"

        # Cannot delete active program ('default')
        assert client.delete("/recipes/default").status_code == 422

        # Delete custom program
        d = client.delete("/recipes/bearing_6205")
        assert d.status_code == 200
        assert "bearing_6205" not in d.json()["recipes"]


def test_batch_cycles_cycle_pause_and_ws(tmp_path: Path) -> None:
    cfg_path, recipes_dir = _make_isolated_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=12.0)

    with TestClient(app) as client:
        r_start_bad = client.post("/cmd/start")
        assert r_start_bad.status_code == 400
        assert "homing required" in r_start_bad.json()["detail"].lower()

        assert client.post("/recipes/fast_acceptance/activate").status_code == 200
        assert client.post("/cmd/home").status_code == 200

        r_jog_bad = client.post("/manual/jog", json={"axis": "transfer_x", "delta": 10.0})
        assert r_jog_bad.status_code == 400
        assert "MANUAL" in r_jog_bad.json()["detail"]

        # Session starts at 0 even if historical DB rows exist
        assert client.get("/production").json()["stats"]["total"] == 0

        assert client.post("/cmd/start").status_code == 200

        r_jog_running = client.post("/manual/jog", json={"axis": "transfer_x", "delta": 5.0})
        assert r_jog_running.status_code == 400
        assert "RUNNING" in r_jog_running.json()["detail"]

        deadline = time.monotonic() + 18.0
        saw_pause = False
        finished_batch = False
        with client.websocket_connect("/ws") as ws:
            while time.monotonic() < deadline:
                msg = ws.receive_json()
                if msg.get("kind") == "event":
                    continue
                assert msg["machine"]["cycle_total"] == 3
                if msg["machine"]["state"] == "CYCLE_PAUSE":
                    saw_pause = True
                if msg["counts"]["total"] == 3 and msg["machine"]["state"] == "IDLE":
                    finished_batch = True
                    break

        assert saw_pause
        assert finished_batch
        prod = client.get("/production").json()
        assert prod["stats"]["total"] == 3
        csv_resp = client.get("/production/export.csv")
        assert csv_resp.status_code == 200
        assert "verdict" in csv_resp.text

        # Test clear-sim + load-history isolation
        clr = client.post("/production/clear-sim", json={"pin": "1234"})
        assert clr.status_code == 200
        assert clr.json()["deleted"] == 3
        assert client.get("/production").json()["stats"]["total"] == 0


def test_config_save_applies_steps_per_mm_to_firmware(tmp_path: Path) -> None:
    cfg_path, recipes_dir = _make_isolated_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=6.0)
    with TestClient(app) as client:
        cfg = client.get("/config").json()["config"]
        cfg["axes"]["gripper_y"]["steps_per_mm"] = 81.0
        cfg["axes"]["transfer_x"]["steps_per_mm"] = 22.0
        cfg["axes"]["gripper_y"]["accel"] = 3100.0
        cfg["axes"]["transfer_x"]["accel"] = 9.0
        cfg["axes"]["gripper_y"]["speed_limits"]["max_feed"] = 4600.0
        cfg["axes"]["transfer_x"]["speed_limits"]["max_feed"] = 9500.0
        r = client.put("/config", json=cfg)
        assert r.status_code == 200, r.text
        applied = r.json()["applied_steps"]
        assert "M92 Y81" in applied
        assert "M201 Y3100" in applied
        assert "M203 Y4600" in applied
        assert "M500" in applied
        assert "$100=22" in applied
        assert "$120=9" in applied
        assert "$110=9500" in applied


def test_relay_and_pwm_program_steps(tmp_path: Path) -> None:
    cfg_path, recipes_dir = _make_isolated_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=6.0)
    steps = [
        {
            "id": 1, "name": "Relay 1 on", "subsystem": "ball_feed", "action": "relay",
            "params": {"output": "relay_1", "state": True},
            "wait": "delay", "timeout": 3.0, "on_timeout": "halt",
        },
        {
            "id": 2, "name": "LED half", "subsystem": "vision", "action": "pwm",
            "params": {"output": "inspection_led", "level": 50},
            "wait": "delay", "timeout": 3.0, "on_timeout": "halt",
        },
    ]
    with TestClient(app) as client:
        r = client.post("/recipes", json={
            "name": "io_steps", "description": "io test", "cycle_count": 1,
            "batch_pause_s": 1, "ball_count": 7, "steps": steps,
        })
        assert r.status_code == 200, r.text

        bad = [dict(steps[1], params={"output": "relay_1", "level": 50})]
        r2 = client.post("/recipes", json={
            "name": "io_bad", "description": "bad", "cycle_count": 1,
            "batch_pause_s": 1, "ball_count": 7, "steps": bad,
        })
        assert r2.status_code == 422, r2.text


def test_cycle_step_fault_reaches_alarm_not_stuck_running(tmp_path: Path) -> None:
    """A step fault halts from inside the cycle task; cancelling that task
    from _halt_for_fault used to abort the halt before the ALARM transition,
    leaving the machine stuck in RUNNING with a forever-counting step."""
    cfg_path, recipes_dir = _make_isolated_env(tmp_path)
    fault_recipe = {
        "name": "faultprog",
        "description": "waits forever",
        "cycle_count": 1,
        "batch_pause_s": 1,
        "ball_count": 7,
        "steps": [
            {
                "id": 1,
                "name": "Wait estop true",
                "subsystem": "transfer",
                "action": "wait_input",
                "params": {"input": "estop", "state": True},
                "wait": "delay",
                "timeout": 0.5,
                "on_timeout": "halt",
            }
        ],
    }
    (recipes_dir / "faultprog.yaml").write_text(yaml.safe_dump(fault_recipe), encoding="utf-8")
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=6.0)
    with TestClient(app) as client:
        assert client.post("/recipes/fast_acceptance/activate").status_code == 200
        assert client.post("/cmd/home").status_code == 200
        assert client.post("/recipes/faultprog/activate").status_code == 200
        assert client.post("/cmd/start").status_code == 200
        deadline = time.time() + 15.0
        state = ""
        while time.time() < deadline:
            state = client.get("/health").json().get("state", "")
            if state == "ALARM":
                break
            time.sleep(0.25)
        assert state == "ALARM"


def test_manual_set_zero_references_axis_to_current_position(tmp_path: Path) -> None:
    cfg_path, recipes_dir = _make_isolated_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=6.0)
    with TestClient(app) as client:
        assert client.post("/cmd/home").status_code == 200
        assert client.post("/cmd/mode", json={"mode": "MANUAL"}).status_code == 200
        assert client.post("/manual/jog", json={"axis": "transfer_x", "delta": 25.0}).status_code == 200

        r = client.post("/manual/set-zero", json={"axis": "transfer_x"})
        assert r.status_code == 200, r.text
        zeroed = r.json()["zeroed"]
        # transfer_x is inverted in config, so logical +25 is physical -25.
        assert zeroed == [{"axis": "transfer_x", "zero_offset": -25.0, "pos": 0.0}]

        # Also allowed outside Manual (start-of-shift flow from the rail button).
        assert client.post("/cmd/mode", json={"mode": "AUTO"}).status_code == 200
        r2 = client.post("/manual/set-zero", json={"axis": "transfer_x"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["zeroed"][0]["pos"] == 0.0
        assert client.post("/cmd/mode", json={"mode": "MANUAL"}).status_code == 200

        assert client.post("/manual/jog", json={"axis": "transfer_x", "delta": 10.0}).status_code == 200
        deadline = time.time() + 8.0
        pos = None
        while time.time() < deadline:
            with client.websocket_connect("/ws") as ws:
                snap = ws.receive_json()
            pos = snap["axes"]["transfer_x"]["pos"]
            if pos == 10.0 and snap["axes"]["transfer_x"]["homed"]:
                break
            time.sleep(0.2)
        assert pos == 10.0


def test_soft_home_searches_for_switch(tmp_path: Path) -> None:
    """gripper_y is soft_home: Home must search the endstop in guarded steps
    (both directions when needed) and zero the axis where it triggers."""
    cfg_path, recipes_dir = _make_isolated_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=6.0)
    with TestClient(app) as client:
        engine = app.state.engine
        cfg = client.get("/config").json()["config"]
        cfg["axes"]["gripper_y"]["soft_home"] = True
        assert client.put("/config", json=cfg).status_code == 200
        calls = {"n": 0}

        async def fake_read_endstops():
            calls["n"] += 1
            return {"y_min": calls["n"] > 4}

        engine.marlin.read_endstops = fake_read_endstops  # type: ignore[method-assign]
        r = client.post("/cmd/home", json={"axes": ["gripper_y"]})
        assert r.status_code == 200, r.text
        assert calls["n"] > 4
        assert engine.axes_state["gripper_y"]["homed"] is True
        assert engine.axes_state["gripper_y"]["pos"] == 0.0


def test_relative_move_step(tmp_path: Path) -> None:
    cfg_path, recipes_dir = _make_isolated_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=6.0)
    rel = {
        "name": "relprog", "description": "relative", "cycle_count": 1,
        "batch_pause_s": 1, "ball_count": 7,
        "steps": [
            {"id": 1, "name": "Go to 100", "subsystem": "transfer", "action": "move",
             "params": {"axis": "transfer_x", "to": 100.0, "feed": 3000},
             "wait": "move_complete", "timeout": 10.0, "on_timeout": "halt"},
            {"id": 2, "name": "Step +25", "subsystem": "transfer", "action": "move",
             "params": {"axis": "transfer_x", "delta": 25.0, "feed": 3000},
             "wait": "move_complete", "timeout": 10.0, "on_timeout": "halt"},
        ],
    }
    (recipes_dir / "relprog.yaml").write_text(yaml.safe_dump(rel), encoding="utf-8")
    with TestClient(app) as client:
        assert client.post("/cmd/home").status_code == 200
        assert client.post("/recipes/relprog/activate").status_code == 200
        assert client.post("/cmd/start").status_code == 200
        deadline = time.time() + 30.0
        pos = None
        while time.time() < deadline:
            with client.websocket_connect("/ws") as ws:
                snap = ws.receive_json()
            pos = snap["axes"]["transfer_x"]["pos"]
            if snap["machine"]["state"] == "IDLE" and pos == 125.0:
                break
            time.sleep(0.25)
        assert pos == 125.0


def test_alarm_auto_clears_when_links_recover(tmp_path: Path) -> None:
    cfg_path, recipes_dir = _make_isolated_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=6.0)
    with TestClient(app) as client:
        engine = app.state.engine
        engine._AUTO_CLEAR_DELAY_S = 0.5
        assert client.post("/cmd/home").status_code == 200
        assert client.post("/sim/disconnect", json={"target": "marlin", "disconnected": True}).status_code == 200

        # The alarm is only confirmed after the reconnect grace, so wait for it.
        deadline = time.time() + 25.0
        state = ""
        while time.time() < deadline:
            state = client.get("/health").json().get("state", "")
            if state == "ALARM":
                break
            time.sleep(0.25)
        assert state == "ALARM"

        assert client.post("/sim/disconnect", json={"target": "marlin", "disconnected": False}).status_code == 200
        deadline = time.time() + 25.0
        while time.time() < deadline:
            state = client.get("/health").json().get("state", "")
            if state == "HOMING_REQUIRED":
                break
            time.sleep(0.25)
        assert state == "HOMING_REQUIRED"


def test_soft_home_uses_configured_endstop(tmp_path: Path) -> None:
    """home_endstop selects which M119 key soft home watches (e.g. z_max)."""
    cfg_path, recipes_dir = _make_isolated_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=6.0)
    with TestClient(app) as client:
        engine = app.state.engine
        cfg = client.get("/config").json()["config"]
        cfg["axes"]["gripper_z"]["soft_home"] = True
        cfg["axes"]["gripper_z"]["home_search_one_way"] = True
        cfg["axes"]["gripper_z"]["home_endstop"] = "z_max"
        assert client.put("/config", json=cfg).status_code == 200

        async def fake_read_endstops():
            return {"z_min": False, "z_max": True}

        engine.marlin.read_endstops = fake_read_endstops  # type: ignore[method-assign]
        r = client.post("/cmd/home", json={"axes": ["gripper_z"]})
        assert r.status_code == 200, r.text
        assert engine.axes_state["gripper_z"]["homed"] is True


def test_reset_turns_all_relays_off(tmp_path: Path) -> None:
    cfg_path, recipes_dir = _make_isolated_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=6.0)
    with TestClient(app) as client:
        assert client.post("/cmd/home").status_code == 200
        assert client.post("/cmd/mode", json={"mode": "MANUAL"}).status_code == 200
        assert client.post("/manual/output", json={"output": "relay_1", "state": True}).status_code == 200
        assert client.post("/manual/output", json={"output": "relay_2", "state": True}).status_code == 200

        assert client.post("/cmd/reset").status_code == 200

        deadline = time.time() + 8.0
        relays = None
        while time.time() < deadline:
            with client.websocket_connect("/ws") as ws:
                snap = ws.receive_json()
            relays = (snap["outputs"].get("relay_1"), snap["outputs"].get("relay_2"))
            if relays == (False, False):
                break
            time.sleep(0.2)
        assert relays == (False, False)


def test_manual_reconnect_endpoints(tmp_path: Path) -> None:
    cfg_path, recipes_dir = _make_isolated_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=6.0)
    with TestClient(app) as client:
        for target in ("marlin", "grbl", "camera"):
            r = client.post(f"/diagnostics/reconnect/{target}")
            assert r.status_code == 200, (target, r.text)
            assert r.json()["ok"] is True
            assert r.json()["target"] == target


def test_unplug_controller_alarm_ack_jog_goto_and_estop(tmp_path: Path) -> None:
    cfg_path, recipes_dir = _make_isolated_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=6.0)

    with TestClient(app) as client:
        assert client.post("/recipes/fast_acceptance/activate").status_code == 200
        assert client.post("/cmd/home").status_code == 200
        assert client.post("/cmd/start").status_code == 200

        assert client.post("/sim/disconnect", json={"target": "marlin", "disconnected": True}).status_code == 200
        # The CONTROLLER_LOST alarm is raised only after the reconnect grace
        # expires (~6 s) with the link still down; the cycle's own move
        # failure may put the machine in ALARM first, so poll for the alarm.
        deadline = time.time() + 15.0
        while time.time() < deadline:
            with client.websocket_connect("/ws") as ws:
                snap = ws.receive_json()
            if any(a["code"] == "CONTROLLER_LOST_MARLIN" for a in snap["alarms"]):
                break
            time.sleep(0.25)

        with client.websocket_connect("/ws") as ws:
            snap = ws.receive_json()
            assert snap["machine"]["state"] == "ALARM"
            assert "MARLIN" in (snap["machine"]["last_error"] or "")
            assert snap["controllers"]["marlin"] == "DISCONNECTED"
            assert any(a["code"] == "CONTROLLER_LOST_MARLIN" for a in snap["alarms"])

        # Reconnect, then ACK + RESET -> HOMING_REQUIRED (clears step ticks and vision)
        assert client.post("/sim/disconnect", json={"target": "marlin", "disconnected": False}).status_code == 200
        time.sleep(0.12)
        assert client.post("/cmd/reset").status_code == 400
        assert client.post("/cmd/ack_alarm", json={}).status_code == 200
        assert client.post("/cmd/reset").status_code == 200
        assert client.get("/health").json()["state"] == "HOMING_REQUIRED"
        with client.websocket_connect("/ws") as ws:
            snap_rst = ws.receive_json()
            assert snap_rst["machine"]["completed_steps"] == []
            assert snap_rst["vision"]["last_verdict"] is None

        assert client.post("/cmd/home").status_code == 200

        # Jog control (relative delta & absolute Go to position) works in MANUAL mode
        assert client.post("/cmd/mode", json={"mode": "MANUAL"}).status_code == 200
        assert client.post("/manual/jog", json={"axis": "transfer_x", "delta": 25.0}).status_code == 200
        goto = client.post("/manual/jog", json={"axis": "transfer_x", "target": 110.0})
        assert goto.status_code == 200
        assert abs(goto.json()["pos"] - 110.0) < 0.05
        jog7 = client.post("/manual/jog", json={"axis": "pick_place_arm", "delta": 15.0})
        assert jog7.status_code == 200
        assert abs(jog7.json()["pos"] - 15.0) < 0.05
        # Travel limits are not enforced, so a big jog is accepted.
        assert client.post("/manual/jog", json={"axis": "transfer_x", "delta": 9999.0}).status_code == 200

        # Hardware E-Stop sets ESTOP; RESET blocked until E-stop released
        assert client.post("/sim/estop", json={"active": True}).status_code == 200
        time.sleep(0.12)
        assert client.get("/health").json()["state"] == "ESTOP"
        assert client.post("/cmd/reset").status_code == 400

        assert client.post("/sim/estop", json={"active": False}).status_code == 200
        time.sleep(0.12)
        assert client.post("/cmd/reset").status_code == 200
        assert client.get("/health").json()["state"] == "HOMING_REQUIRED"


def test_camera_fault_and_config_backup(tmp_path: Path) -> None:
    cfg_path, recipes_dir = _make_isolated_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=8.0)

    with TestClient(app) as client:
        assert client.post("/recipes/fast_acceptance/activate").status_code == 200
        assert client.post("/cmd/home").status_code == 200
        assert client.post("/sim/disconnect", json={"target": "camera", "disconnected": True}).status_code == 200
        assert client.post("/cmd/start").status_code == 200

        deadline = time.monotonic() + 6.0
        alarm_codes: list[str] = []
        machine_state = ""
        while time.monotonic() < deadline:
            with client.websocket_connect("/ws") as ws:
                snap = ws.receive_json()
                if snap["machine"]["state"] == "ALARM" and snap["alarms"]:
                    alarm_codes = [a["code"] for a in snap["alarms"]]
                    machine_state = snap["machine"]["state"]
                    break
            time.sleep(0.1)
        assert machine_state == "ALARM"
        assert "CAMERA_LOST" in alarm_codes

        cal = client.post("/vision/calibrate", json={"min_crown_area": 3200, "save": True})
        assert cal.status_code == 200
        backups = client.get("/config/backups").json()["backups"]
        assert len(backups) >= 1


def test_diagnostics_vision_endpoints_and_spa_bundle(tmp_path: Path) -> None:
    cfg_path, recipes_dir = _make_isolated_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=5.0)

    with TestClient(app) as client:
        root = client.get("/")
        assert root.status_code == 200
        assert "JANATICS Bearing Cell HMI" in root.text
        assert "http://" not in root.text and "https://" not in root.text

        assert client.post("/auth/verify-pin", json={"pin": "0000"}).status_code == 403
        assert client.post("/auth/verify-pin", json={"pin": "1234"}).status_code == 200

        # Simulation is removed, so a frame only exists when the camera sends
        # one. Without a camera the app answers 503, which is the real answer.
        snap = client.get("/vision/latest.jpg?annotated=1")
        assert snap.status_code in (200, 503)
        if snap.status_code == 200:
            assert snap.headers["content-type"] == "image/jpeg"
        snap_mask = client.get("/vision/latest.jpg?annotated=1&mask=1")
        assert snap_mask.status_code in (200, 503)
        if snap_mask.status_code == 200:
            assert snap_mask.headers["content-type"] == "image/jpeg"

        # Auto-centre needs a camera frame too.
        ac = client.post("/vision/auto-center")
        assert ac.status_code in (200, 503)
        if ac.status_code == 200:
            assert ac.json()["ok"] is True

        trig = client.post("/vision/trigger")
        assert trig.status_code == 200
        assert trig.json()["result"]["verdict"] in ("PASS", "FAIL")

        import base64
        b64_img = base64.b64encode(snap.content).decode("ascii")
        smp = client.post("/vision/sample", json={"image_b64": b64_img})
        assert smp.status_code == 200
        assert smp.json()["sample_active"] is True
        assert client.get("/vision/samples").status_code == 200
        assert client.post("/vision/sample", json={"clear": True}).json()["sample_active"] is False

        diag = client.get("/diagnostics").json()
        assert diag["controllers"]["marlin"]["status"] == "READY"
        assert diag["controllers"]["grbl"]["status"] == "READY"
        assert list(diag["inputs"].keys()) == ["estop"]
        # Every TBD placeholder is filled in the shipped config; the field stays
        # for configs that still have pending values.
        assert isinstance(diag["tbd_items"], list)

        # One access level: the raw console takes a command without a PIN.
        raw_ok = client.post("/diagnostics/serial/marlin", json={"command": "M114"})
        assert raw_ok.status_code == 200
        assert raw_ok.json()["ok"] is True
        assert client.get("/logs").status_code == 200
