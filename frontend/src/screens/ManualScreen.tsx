import React, { useCallback, useEffect, useRef, useState } from "react";
import { IconArrowLeft, IconArrowRight } from "../components/Icons";
import { LimitsLivePanel } from "../components/LimitsLivePanel";
import { SerialConsole } from "../components/SerialConsole";
import { Panel } from "../components/Panel";
import { Recipe, RecipeStep, useHmi } from "../store/hmiStore";
import { axisUnit, displayToFeed, feedToDisplay, formatDateTime, speedUnitLabel } from "../utils/format";

const STEP_SIZES = [0.1, 1, 10, 50];
const FEED_PRESETS = [
  { label: "Slow", mult: 0.35 },
  { label: "Med", mult: 0.7 },
  { label: "Fast", mult: 1.0 },
];
const STEP_PRESET_TYPES = ["Pick", "Place", "Clearance", "Home point"] as const;

interface SavedLogEntry {
  axisLabel: string;
  posText: string;
  stepName: string;
  program: string;
  ts: number;
}

export const ManualScreen: React.FC = () => {
  const { telemetry, config, refreshRecipe, pushFeedback, apiCall } = useHmi();
  const axesList = Object.entries(config?.axes ?? {});

  const [stepSize, setStepSize] = useState<number>(10);
  // Per-axis typed jog amount in the axis's own units (mm or deg). Absent
  // means "use the Step preset".
  const [customStep, setCustomStep] = useState<Record<string, string>>({});
  const [feedMult, setFeedMult] = useState<number>(0.7);
  // Per-axis operator speed override, typed in display units (mm/min or deg/s).
  // Empty/absent means "use the Slow/Med/Fast preset".
  const [customFeed, setCustomFeed] = useState<Record<string, string>>({});
  const [selectedAxis, setSelectedAxis] = useState<string>("transfer_x");
  const [gotoTarget, setGotoTarget] = useState<string>("0");
  const [busy, setBusy] = useState(false);
  // Every press is kept and sent in turn. A single request can take a second,
  // so fast presses used to be dropped while the buttons were disabled.
  const [jogQueue, setJogQueue] = useState(0);
  const jogChain = useRef<Promise<void>>(Promise.resolve());

  const [programs, setPrograms] = useState<string[]>(["default"]);
  const [targetProg, setTargetProg] = useState<string>(telemetry.machine.recipe || "default");
  const [presetType, setPresetType] = useState<string>("Pick");
  const [stepName, setStepName] = useState<string>("");
  const [recentSaved, setRecentSaved] = useState<SavedLogEntry[]>([]);

  useEffect(() => {
    if (axesList.length > 0 && !axesList.some(([k]) => k === selectedAxis)) {
      setSelectedAxis(axesList[0][0]);
    }
  }, [axesList, selectedAxis]);

  useEffect(() => {
    const pos = telemetry.axes[selectedAxis]?.pos;
    if (pos !== undefined) {
      setGotoTarget(pos.toFixed(1));
    }
  }, [selectedAxis]);

  const loadPrograms = useCallback(async () => {
    try {
      const res = await apiCall<{ active: string; recipes: string[] }>("/recipes", { silent: true });
      setPrograms(res.recipes);
      setTargetProg((prev) => (res.recipes.includes(prev) ? prev : res.active));
    } catch {
      // ignore
    }
  }, [apiCall]);

  useEffect(() => {
    loadPrograms();
  }, [loadPrograms]);

  const st = telemetry.machine.state;
  const inManual = st === "MANUAL";
  const isCycleBusy = st === "RUNNING" || st === "PAUSED" || st === "CYCLE_PAUSE";
  const estopActive = Boolean(telemetry.inputs.estop);
  const canSwitchManual = !estopActive && (st === "IDLE" || st === "HOMING_REQUIRED");

  const selCfg = config?.axes[selectedAxis];
  const selUnit = axisUnit(selCfg?.units);
  const selSpeedUnit = speedUnitLabel(selCfg?.units);
  const selBaseFeed = selCfg?.home_feed ?? 2400;

  // Effective feed (firmware units/min) for an axis: the typed override if
  // present, otherwise the preset multiplier. The typed value is clamped to
  // the axis speed_limits from machine.yaml so an operator cannot command a
  // feed the machine is not allowed to run.
  const feedFor = (axisName: string): number => {
    const axCfg = config?.axes[axisName];
    const fallback = Math.round((axCfg?.home_feed ?? 2400) * feedMult);
    const text = customFeed[axisName];
    if (text === undefined || text.trim() === "" || !axCfg) return fallback;
    const disp = Number(text);
    if (!Number.isFinite(disp)) return fallback;
    const feed = displayToFeed(disp, axCfg.units);
    const { min_feed, max_feed } = axCfg.speed_limits;
    return Math.min(max_feed, Math.max(min_feed, feed));
  };

  // Display-unit range hint for the speed box of the selected axis.
  const selSpeedRange = selCfg
    ? `${feedToDisplay(selCfg.speed_limits.min_feed, selCfg.units)}–${feedToDisplay(
        selCfg.speed_limits.max_feed,
        selCfg.units
      )}`
    : "";

  // Effective jog amount for an axis: the typed custom step if present and
  // positive, otherwise the Step preset.
  const stepFor = (axisName: string): number => {
    const text = customStep[axisName];
    if (text === undefined || text.trim() === "") return stepSize;
    const v = Number(text);
    return Number.isFinite(v) && v > 0 ? v : stepSize;
  };

  const jogAxis = (axis: string, delta: number) => {
    setSelectedAxis(axis);
    const feed = feedFor(axis);
    setJogQueue((n) => n + 1);
    jogChain.current = jogChain.current
      .catch(() => undefined)
      .then(async () => {
        try {
          await apiCall("/manual/jog", { method: "POST", body: { axis, delta, feed } });
        } catch {
          // handled
        } finally {
          setJogQueue((n) => Math.max(0, n - 1));
        }
      });
  };

  const goToPosition = async () => {
    const num = Number(gotoTarget);
    if (!Number.isFinite(num)) {
      pushFeedback("alarm", "Enter a valid numeric target position");
      return;
    }
    const feed = feedFor(selectedAxis);
    setBusy(true);
    try {
      await apiCall("/manual/jog", { method: "POST", body: { axis: selectedAxis, target: num, feed } });
    } catch {
      // handled
    } finally {
      setBusy(false);
    }
  };

  const setZero = async (axis: string | null) => {
    try {
      const res = await apiCall<{ zeroed: { axis: string; zero_offset: number }[] }>(
        "/manual/set-zero",
        { method: "POST", body: { axis } }
      );
      if (axis) {
        const hit = res.zeroed.find((z) => z.axis === axis);
        pushFeedback("ok", `${config?.axes[axis]?.label ?? axis} zero set (offset ${hit?.zero_offset ?? "?"})`);
      } else {
        pushFeedback("ok", "All axes zeroed at current positions");
      }
    } catch {
      // handled
    }
  };

  const homeSingleAxis = async (axis: string) => {
    setBusy(true);
    try {
      await apiCall("/cmd/home", { method: "POST", body: { axes: [axis] } });
    } catch {
      // handled
    } finally {
      setBusy(false);
    }
  };

  const posOf = (axis: string) => Number((telemetry.axes[axis]?.pos ?? 0).toFixed(2));

  const teachSelectedMotor = async () => {
    const name = stepName.trim();
    if (!name) {
      pushFeedback("alarm", "Enter a step name before saving position");
      return;
    }
    const axCfg = config?.axes[selectedAxis];
    if (!axCfg) return;

    setBusy(true);
    try {
      const rec = await apiCall<Recipe>(`/recipes/${encodeURIComponent(targetProg)}`);
      const nextId = rec.steps.reduce((m, s) => Math.max(m, s.id), 0) + 1;
      const savedPos = posOf(selectedAxis);
      const unit = axisUnit(axCfg.units);
      const newStep: RecipeStep = {
        id: nextId,
        name,
        subsystem: axCfg.subsystem,
        action: "move",
        params: {
          axis: selectedAxis,
          to: savedPos,
          feed: feedFor(selectedAxis),
        },
        wait: "move_complete",
        timeout: 5.0,
        on_timeout: "halt",
      };

      const updated: Recipe = { ...rec, steps: [...rec.steps, newStep] };
      await apiCall(`/recipes/${encodeURIComponent(targetProg)}`, { method: "PUT", body: updated });
      await refreshRecipe(targetProg);
      setRecentSaved((prev) => [
        {
          axisLabel: axCfg.label,
          posText: `${savedPos.toFixed(1)} ${unit}`,
          stepName: name,
          program: targetProg,
          ts: Date.now(),
        },
        ...prev.slice(0, 4),
      ]);
      setStepName("");
      pushFeedback("ok", `Saved "${name}" (${savedPos} ${unit}) to "${targetProg}"`);
    } catch {
      // handled
    } finally {
      setBusy(false);
    }
  };

  const disabled = !inManual || estopActive || busy;
  const jogDisabled = !inManual || estopActive;

  // UNO Q relay (on/off) and PWM (0..100 %) channels, from machine.yaml.
  const relayOutputs = Object.entries(config?.outputs ?? {}).filter(([, o]) => o.kind === "relay");
  const pwmOutputs = Object.entries(config?.outputs ?? {}).filter(([, o]) => o.kind === "pwm");
  const [pwmLevels, setPwmLevels] = useState<Record<string, number>>({});
  const pwmEditing = useRef<Record<string, boolean>>({});

  useEffect(() => {
    setPwmLevels((prev) => {
      const next: Record<string, number> = {};
      for (const [name] of Object.entries(config?.outputs ?? {})) {
        if (config?.outputs[name].kind !== "pwm") continue;
        // Do not fight the slider while the user is dragging it.
        next[name] = pwmEditing.current[name] ? prev[name] ?? 0 : Number(telemetry.outputs[name] ?? 0);
      }
      return next;
    });
  }, [telemetry.outputs, config]);

  const relayOn = (name: string) => Boolean(telemetry.outputs[name]);

  const setRelay = async (name: string, on: boolean) => {
    try {
      await apiCall("/manual/output", { method: "POST", body: { output: name, state: on } });
    } catch {
      // handled
    }
  };

  const commitPwm = async (name: string, level: number) => {
    pwmEditing.current[name] = false;
    try {
      await apiCall("/manual/output", { method: "POST", body: { output: name, level } });
    } catch {
      // handled
    }
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "var(--gap)", height: "100%", minHeight: 0 }}>
      {/* Calm Status Bar (amber ONLY when cycle is running; neutral otherwise per section 5.3) */}
      <div
        className="notice-bar"
        style={{
          borderColor: estopActive
            ? "var(--alarm)"
            : isCycleBusy
            ? "var(--warn)"
            : inManual
            ? "var(--info)"
            : "var(--border-strong)",
          background: estopActive
            ? "var(--alarm-bg)"
            : isCycleBusy
            ? "var(--warn-bg)"
            : inManual
            ? "var(--info-bg)"
            : "var(--bg-1)",
        }}
      >
        <span>
          {estopActive
            ? "Jog blocked: hardware E-Stop is active."
            : isCycleBusy
            ? `Jog blocked while machine is ${st.toLowerCase()}.`
            : inManual
            ? "Manual jog is active. Select a motor row to jog or command a target."
            : "Manual jog is off. Enable to move axes."}
          {jogQueue > 0 && (
            <strong className="mono" style={{ color: "var(--info)" }}>
              {"  "}
              {jogQueue} jog{jogQueue === 1 ? "" : "s"} still sending.
            </strong>
          )}
        </span>

        {canSwitchManual && (
          <button
            className="btn-sm"
            onClick={() => apiCall("/cmd/mode", { method: "POST", body: { mode: "MANUAL" } })}
            style={{ minHeight: "40px" }}
          >
            Enable manual jog
          </button>
        )}
        {inManual && (
          <button
            className="btn-sm"
            onClick={() => apiCall("/cmd/mode", { method: "POST", body: { mode: "AUTO" } })}
            style={{ minHeight: "40px" }}
          >
            Exit manual mode
          </button>
        )}
      </div>

      <div style={{ display: "grid", gridTemplateColumns: "64% minmax(0, 1fr)", gap: "var(--gap)", flex: 1, minHeight: 0 }}>
        {/* Left: Uniform 8-Motor Jog Rows + Go To Position */}
        <Panel
          title={`Axis Jog Control (${axesList.length} Axes)`}
          right={
            <span style={{ display: "flex", alignItems: "center", gap: "8px" }}>
              <button
                className="btn-sm"
                disabled={jogDisabled}
                title="Set every axis's current position as zero (manual homing without switches)"
                onClick={() => setZero(null)}
              >
                Zero all axes
              </button>
              <span className="mono" style={{ fontSize: "13px", color: "var(--text-1)" }}>
                Selected: <strong style={{ color: "var(--text-0)" }}>{selCfg?.label ?? selectedAxis}</strong>
              </span>
            </span>
          }
          bodyClassName="flush"
          bodyStyle={{ display: "flex", flexDirection: "column", overflow: "hidden" }}
        >
          {/* Step & Speed Bar (unit-aware!) */}
          <div
            style={{
              display: "flex",
              flexWrap: "wrap",
              alignItems: "center",
              gap: "8px",
              padding: "8px 10px",
              borderBottom: "1px solid var(--border)",
              background: "var(--bg-2)",
              flexShrink: 0,
            }}
          >
            <span style={{ fontSize: "14px", color: "var(--text-1)", fontWeight: 600 }}>Step</span>
            <div className="btn-segmented-group">
              {STEP_SIZES.map((s) => (
                <button
                  key={s}
                  className={`btn-seg mono ${customStep[selectedAxis] === undefined && stepSize === s ? "active" : ""}`}
                  style={{ minHeight: "38px", padding: "3px 10px", fontSize: "14px" }}
                  onClick={() => {
                    setStepSize(s);
                    setCustomStep((prev) => {
                      if (!(selectedAxis in prev)) return prev;
                      const next = { ...prev };
                      delete next[selectedAxis];
                      return next;
                    });
                  }}
                >
                  {s} {selUnit}
                </button>
              ))}
            </div>

            {/* Custom jog amount for the selected axis (mm or deg by axis unit). */}
            <input
              type="number"
              step="any"
              min={0}
              disabled={estopActive}
              title={`Custom jog amount for ${selCfg?.label ?? selectedAxis} in ${selUnit}. The −/+ jog buttons (or Enter) move by this amount.`}
              value={customStep[selectedAxis] ?? String(stepSize)}
              onChange={(e) => setCustomStep((prev) => ({ ...prev, [selectedAxis]: e.target.value }))}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !jogDisabled) jogAxis(selectedAxis, stepFor(selectedAxis));
              }}
              className="mono"
              style={{ width: "92px", minHeight: "38px", padding: "3px 8px", fontSize: "14px" }}
            />
            <span className="mono" style={{ fontSize: "12px", color: "var(--text-dim)" }}>
              {selUnit} custom
            </span>

            <span style={{ fontSize: "14px", color: "var(--text-1)", fontWeight: 600, marginLeft: "6px" }}>Speed</span>
            <div className="btn-segmented-group">
              {FEED_PRESETS.map((f) => {
                const disp = feedToDisplay(selBaseFeed * f.mult, selCfg?.units);
                // A preset click drops the typed override for the selected axis.
                const active = customFeed[selectedAxis] === undefined && feedMult === f.mult;
                return (
                  <button
                    key={f.label}
                    className={`btn-seg mono ${active ? "active" : ""}`}
                    style={{ minHeight: "38px", padding: "3px 10px", fontSize: "14px" }}
                    onClick={() => {
                      setFeedMult(f.mult);
                      setCustomFeed((prev) => {
                        if (!(selectedAxis in prev)) return prev;
                        const next = { ...prev };
                        delete next[selectedAxis];
                        return next;
                      });
                    }}
                  >
                    {f.label} {disp}
                  </button>
                );
              })}
            </div>

            {/* Exact numeric speed for the selected axis (display units). */}
            <input
              type="number"
              step="any"
              min={selCfg ? feedToDisplay(selCfg.speed_limits.min_feed, selCfg.units) : undefined}
              max={selCfg ? feedToDisplay(selCfg.speed_limits.max_feed, selCfg.units) : undefined}
              disabled={estopActive}
              title={`Exact jog speed for ${selCfg?.label ?? selectedAxis} (${selSpeedUnit}). Allowed: ${selSpeedRange}`}
              value={customFeed[selectedAxis] ?? String(feedToDisplay(selBaseFeed * feedMult, selCfg?.units))}
              onChange={(e) => setCustomFeed((prev) => ({ ...prev, [selectedAxis]: e.target.value }))}
              className="mono"
              style={{ width: "92px", minHeight: "38px", padding: "3px 8px", fontSize: "14px" }}
            />
            <span className="mono" style={{ fontSize: "12px", color: "var(--text-dim)" }}>
              {selSpeedUnit}
            </span>
            <span className="mono" style={{ fontSize: "11px", color: "var(--text-dim)" }}>
              {selSpeedRange}
            </span>
          </div>

          {/* 8 Axis Rows */}
          <div style={{ flex: 1, overflowY: "auto", padding: "6px 8px", display: "flex", flexDirection: "column", gap: "5px" }}>
            {axesList.map(([name, ax]) => {
              const t = telemetry.axes[name];
              const p = t?.pos ?? 0;
              const isHomed = Boolean(t?.homed);
              const unit = axisUnit(ax.units);
              const minT = ax.min_travel ?? 0;
              const maxT = ax.max_travel ?? 100;
              const pct = Math.min(100, Math.max(0, ((p - minT) / Math.max(1, maxT - minT)) * 100));
              const isSelected = name === selectedAxis;
              const step = stepFor(name);

              return (
                <div
                  key={name}
                  onClick={() => setSelectedAxis(name)}
                  style={{
                    display: "grid",
                    gridTemplateColumns: "minmax(130px, 1.15fr) minmax(90px, 1fr) 92px auto auto auto auto",
                    alignItems: "center",
                    gap: "8px",
                    padding: "6px 10px",
                    borderRadius: "var(--radius-panel)",
                    border: "1px solid var(--border)",
                    borderLeft: isSelected ? "4px solid var(--info)" : "1px solid var(--border)",
                    paddingLeft: isSelected ? "7px" : "10px",
                    background: isSelected ? "var(--info-bg)" : "var(--bg-2)",
                    cursor: "pointer",
                  }}
                >
                  {/* Axis Name + Homed LED */}
                  <div style={{ display: "flex", alignItems: "center", gap: "7px", minWidth: 0 }}>
                    <span
                      title={isHomed ? "Homed" : "Unverified"}
                      className="status-dot"
                      style={{ background: isHomed ? "var(--ok)" : "var(--warn)" }}
                    />
                    <span style={{ fontWeight: 600, fontSize: "15px", lineHeight: 1.2 }}>{ax.label}</span>
                  </div>

                  {/* Position Bar with Min / Max & Soft-limit Markers */}
                  <div style={{ display: "flex", flexDirection: "column", gap: "3px" }}>
                    <div className="bar-track" style={{ height: "8px" }}>
                      <div
                        className={`bar-fill ${isHomed ? (isSelected ? "active" : "") : "warn"}`}
                        style={{ width: `${isHomed ? pct : 0}%` }}
                      />
                      <div className="bar-thresh" style={{ left: "2px", background: "var(--warn)" }} title={`Min ${minT}`} />
                      <div className="bar-thresh" style={{ right: "2px", background: "var(--warn)" }} title={`Max ${maxT}`} />
                    </div>
                    <div
                      className="mono"
                      style={{
                        display: "flex",
                        justifyContent: "space-between",
                        fontSize: "11px",
                        color: "var(--text-dim)",
                      }}
                    >
                      <span>{minT}</span>
                      <span>
                        {maxT} {unit}
                      </span>
                    </div>
                  </div>

                  {/* Position Readout */}
                  <div style={{ textAlign: "right" }}>
                    <span className="num-val" style={{ fontSize: "16px", color: isHomed ? "var(--text-0)" : "var(--text-dim)" }}>
                      {isHomed ? p.toFixed(1) : "?"}
                    </span>
                    <span className="num-unit">{unit}</span>
                  </div>

                  {/* Neutral Jog - Button */}
                  <button
                    disabled={jogDisabled}
                    onClick={(e) => {
                      e.stopPropagation();
                      jogAxis(name, -step);
                    }}
                    style={{ minHeight: "48px", minWidth: "96px", padding: "4px 8px", fontSize: "14px" }}
                  >
                    <IconArrowLeft size={14} />
                    <span className="mono">
                      -{step} {unit}
                    </span>
                  </button>

                  {/* Neutral Jog + Button */}
                  <button
                    disabled={jogDisabled}
                    onClick={(e) => {
                      e.stopPropagation();
                      jogAxis(name, step);
                    }}
                    style={{ minHeight: "48px", minWidth: "96px", padding: "4px 8px", fontSize: "14px" }}
                  >
                    <span className="mono">
                      +{step} {unit}
                    </span>
                    <IconArrowRight size={14} />
                  </button>

                  {/* Set current position as zero (manual homing, no switches) */}
                  <button
                    disabled={jogDisabled}
                    title="Set current position as zero"
                    onClick={(e) => {
                      e.stopPropagation();
                      setZero(name);
                    }}
                    style={{ minHeight: "48px", minWidth: "60px", padding: "4px 8px", fontSize: "14px" }}
                  >
                    Set 0
                  </button>

                  {/* Single Axis Home Button */}
                  <button
                    disabled={disabled}
                    onClick={(e) => {
                      e.stopPropagation();
                      homeSingleAxis(name);
                    }}
                    style={{ minHeight: "48px", minWidth: "60px", padding: "4px 8px", fontSize: "14px" }}
                  >
                    Home
                  </button>
                </div>
              );
            })}
          </div>

          {/* Go to position bar for selected axis (section 5.3) */}
          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: "10px",
              padding: "8px 10px",
              borderTop: "1px solid var(--border)",
              background: "var(--bg-2)",
              flexShrink: 0,
            }}
          >
            <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
              <span style={{ fontSize: "15px", fontWeight: 600 }}>Go to position:</span>
              <span style={{ fontSize: "14px", color: "var(--text-1)" }}>{selCfg?.label}</span>
              <input
                type="number"
                step="0.5"
                min={selCfg?.min_travel ?? 0}
                max={selCfg?.max_travel ?? 620}
                disabled={disabled}
                value={gotoTarget}
                onChange={(e) => setGotoTarget(e.target.value)}
                className="mono"
                style={{ width: "100px", minHeight: "42px" }}
              />
              <span className="mono" style={{ color: "var(--text-dim)" }}>
                {selUnit}
              </span>
            </div>

            <button
              disabled={disabled}
              onClick={goToPosition}
              style={{ minHeight: "44px", minWidth: "110px" }}
            >
              Move to target
            </button>
          </div>
        </Panel>

        {/* Right: Save Position to Program + Last 5 Saved Positions */}
        <Panel
          title="Save Position to Program"
          bodyStyle={{ display: "flex", flexDirection: "column", gap: "10px" }}
        >
          {/* Selected Motor Readout */}
          <div
            style={{
              padding: "10px 12px",
              borderRadius: "var(--radius-panel)",
              background: "var(--bg-0)",
              border: "1px solid var(--border-strong)",
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
            }}
          >
            <div>
              <div style={{ fontSize: "13px", color: "var(--text-1)" }}>Selected Motor</div>
              <div style={{ fontWeight: 700, fontSize: "16px" }}>{selCfg?.label ?? selectedAxis}</div>
            </div>
            <div style={{ textAlign: "right" }}>
              <span
                className="num-val"
                style={{
                  fontSize: "22px",
                  color: telemetry.axes[selectedAxis]?.homed ? "var(--text-0)" : "var(--text-dim)",
                }}
              >
                {telemetry.axes[selectedAxis]?.homed ? posOf(selectedAxis).toFixed(1) : "?"}
              </span>
              <span className="num-unit">{selUnit}</span>
              {!telemetry.axes[selectedAxis]?.homed && (
                <div style={{ fontSize: "11px", color: "var(--warn)" }}>unverified</div>
              )}
            </div>
          </div>

          <LimitsLivePanel />

          <SerialConsole />

          <label style={{ display: "flex", flexDirection: "column", gap: "4px" }}>
            <span style={{ fontSize: "14px", color: "var(--text-1)", fontWeight: 600 }}>Target program</span>
            <select value={targetProg} onChange={(e) => setTargetProg(e.target.value)}>
              {programs.map((p) => (
                <option key={p} value={p}>
                  {p} {p === telemetry.machine.recipe ? "(Active)" : ""}
                </option>
              ))}
            </select>
          </label>

          {/* Segmented Single-Choice Point Type Control */}
          <div style={{ display: "flex", flexDirection: "column", gap: "4px" }}>
            <span style={{ fontSize: "14px", color: "var(--text-1)", fontWeight: 600 }}>Point type</span>
            <div className="btn-segmented-group" style={{ width: "100%" }}>
              {STEP_PRESET_TYPES.map((pt) => (
                <button
                  key={pt}
                  className={`btn-seg ${presetType === pt ? "active" : ""}`}
                  style={{ flex: 1, padding: "4px 6px", fontSize: "13px" }}
                  onClick={() => {
                    setPresetType(pt);
                    setStepName(`${selCfg?.label.split(" ")[0] ?? ""} ${pt}`.trim());
                  }}
                >
                  {pt}
                </button>
              ))}
            </div>
          </div>

          <label style={{ display: "flex", flexDirection: "column", gap: "4px" }}>
            <span style={{ fontSize: "14px", color: "var(--text-1)", fontWeight: 600 }}>Step name</span>
            <input
              placeholder="Enter step name..."
              value={stepName}
              onChange={(e) => setStepName(e.target.value)}
            />
          </label>

          {/* Fill Middle Space with Last 5 Saved Positions (section 5.3) */}
          <div
            style={{
              flex: 1,
              minHeight: "80px",
              display: "flex",
              flexDirection: "column",
              gap: "4px",
              borderTop: "1px solid var(--border)",
              paddingTop: "8px",
              overflowY: "auto",
            }}
          >
            <div style={{ fontSize: "13px", fontWeight: 700, color: "var(--text-1)", textTransform: "uppercase", letterSpacing: "0.05em" }}>
              Last 5 Saved Positions
            </div>
            {recentSaved.length === 0 ? (
              <div style={{ fontSize: "14px", color: "var(--text-dim)", paddingTop: "6px" }}>
                No positions saved in this session yet.
              </div>
            ) : (
              recentSaved.map((entry, idx) => (
                <div
                  key={idx}
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "center",
                    gap: "6px",
                    padding: "5px 8px",
                    background: "var(--bg-0)",
                    border: "1px solid var(--border)",
                    borderRadius: "var(--radius-tag)",
                    fontSize: "13px",
                  }}
                >
                  <div style={{ minWidth: 0 }}>
                    <div style={{ fontWeight: 600, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                      {entry.stepName}
                    </div>
                    <div style={{ color: "var(--text-dim)", fontSize: "12px" }}>
                      {entry.axisLabel} · {entry.program} · {formatDateTime(entry.ts)}
                    </div>
                  </div>
                  <span className="mono" style={{ fontWeight: 700, flexShrink: 0 }}>
                    {entry.posText}
                  </span>
                </div>
              ))
            )}
          </div>

          <button
            className="btn-primary"
            disabled={busy || !stepName.trim()}
            onClick={teachSelectedMotor}
            style={{ minHeight: "56px" }}
          >
            Save position to {targetProg}
          </button>
        </Panel>
      </div>

      {/* UNO Q relay module (8 channels on D2..D9) and PWM (none on 2.3) */}
      {(relayOutputs.length > 0 || pwmOutputs.length > 0) && (
        <Panel
          title={`UNO Q Outputs — ${relayOutputs.length} Relays, ${pwmOutputs.length} PWM`}
          right={<span style={{ fontSize: "13px", color: "var(--text-dim)" }}>{inManual ? "Manual control active" : "Enable manual jog to switch"}</span>}
        >
          <div style={{ display: "flex", flexWrap: "wrap", gap: "16px", opacity: inManual ? 1 : 0.55 }}>
            {relayOutputs.length > 0 && (
              <div style={{ display: "flex", flexWrap: "wrap", gap: "8px", alignItems: "stretch" }}>
                {relayOutputs.map(([name, o]) => {
                  const on = relayOn(name);
                  return (
                    <button
                      key={name}
                      disabled={disabled}
                      onClick={() => setRelay(name, !on)}
                      style={{ minHeight: "52px", minWidth: "150px", justifyContent: "space-between" }}
                    >
                      <span style={{ display: "flex", alignItems: "center", gap: "8px" }}>
                        <span className="status-dot" style={{ background: on ? "var(--ok)" : "var(--idle)" }} />
                        <span style={{ textAlign: "left" }}>
                          <span style={{ display: "block", fontSize: "15px", fontWeight: 600 }}>{o.label}</span>
                          <span className="mono" style={{ fontSize: "11px", color: "var(--text-dim)" }}>{o.pin_tag}</span>
                        </span>
                      </span>
                      <span className="mono" style={{ fontSize: "14px", color: on ? "var(--ok)" : "var(--text-1)" }}>
                        {on ? "ON" : "OFF"}
                      </span>
                    </button>
                  );
                })}
              </div>
            )}

            {pwmOutputs.length > 0 && (
              <div style={{ display: "flex", flexWrap: "wrap", gap: "12px", flex: 1, minWidth: "260px" }}>
                {pwmOutputs.map(([name, o]) => (
                  <div
                    key={name}
                    style={{
                      display: "flex",
                      flexDirection: "column",
                      gap: "4px",
                      minWidth: "180px",
                      flex: 1,
                      padding: "6px 10px",
                      border: "1px solid var(--border)",
                      borderRadius: "var(--radius-panel)",
                      background: "var(--bg-2)",
                    }}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline" }}>
                      <span style={{ fontSize: "15px", fontWeight: 600 }}>{o.label}</span>
                      <span className="mono" style={{ fontSize: "15px", color: "var(--info)" }}>
                        {pwmLevels[name] ?? 0}%
                      </span>
                    </div>
                    <input
                      type="range"
                      min={0}
                      max={100}
                      step={1}
                      disabled={disabled}
                      value={pwmLevels[name] ?? 0}
                      onChange={(e) => {
                        const level = Number(e.target.value);
                        pwmEditing.current[name] = true;
                        setPwmLevels((prev) => ({ ...prev, [name]: level }));
                      }}
                      onPointerUp={(e) => commitPwm(name, Number((e.target as HTMLInputElement).value))}
                      onKeyUp={(e) => commitPwm(name, Number((e.target as HTMLInputElement).value))}
                      style={{ width: "100%" }}
                    />
                    <span className="mono" style={{ fontSize: "11px", color: "var(--text-dim)" }}>
                      {o.pin_tag}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>
        </Panel>
      )}
    </div>
  );
};
