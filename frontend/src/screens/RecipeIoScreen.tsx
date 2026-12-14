import React, { useCallback, useEffect, useMemo, useState } from "react";
import { Panel } from "../components/Panel";
import { Recipe, RecipeStep, useHmi } from "../store/hmiStore";
import { axisUnit, feedToDisplay, speedUnitLabel } from "../utils/format";

const ACTIONS = [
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
];

const SUBSYSTEMS = [
  "dispenser",
  "inner_shift",
  "transfer",
  "ball_feed",
  "distancer",
  "gripper",
  "press",
  "vision",
  "diverter",
  "conveyor",
  "ball_puller",
];

interface SerialEntry {
  ts: number;
  dir: string;
  line: string;
}

interface DiagnosticsPayload {
  controllers: {
    marlin: {
      status: string;
      state: string;
      latency_ms: number;
      error_count: number;
      tx_count: number;
      rx_count: number;
      serial_log: SerialEntry[];
    };
    grbl: {
      status: string;
      state: string;
      latency_ms: number;
      error_count: number;
      tx_count: number;
      rx_count: number;
      serial_log: SerialEntry[];
    };
  };
  vision_debug_line?: string;
}

function moveTargets(params: Record<string, unknown> | undefined): Array<{ axis: string; to: number }> {
  const p = params || {};
  const axesParam = p.axes;
  if (axesParam && typeof axesParam === "object" && !Array.isArray(axesParam)) {
    return Object.entries(axesParam as Record<string, unknown>).map(([axis, to]) => ({
      axis,
      to: Number(to),
    }));
  }
  const ax = String(p.axis ?? "");
  return ax ? [{ axis: ax, to: Number(p.to ?? p.delta ?? 0) }] : [];
}

function moveDeltas(params: Record<string, unknown> | undefined): Array<{ axis: string; delta: number }> {
  const p = params || {};
  const deltasParam = p.deltas;
  if (deltasParam && typeof deltasParam === "object" && !Array.isArray(deltasParam)) {
    return Object.entries(deltasParam as Record<string, unknown>).map(([axis, delta]) => ({
      axis,
      delta: Number(delta),
    }));
  }
  const ax = String(p.axis ?? "");
  return ax && p.delta !== undefined ? [{ axis: ax, delta: Number(p.delta) }] : [];
}

function summarizeStepParams(step: RecipeStep, axesCfg?: Record<string, { label: string; units: string }>): string {
  const p = step.params || {};
  switch (step.action) {
    case "move": {
      const deltas = moveDeltas(p);
      const unit = axisUnit(axesCfg?.[String(p.axis ?? "")]?.units);
      const feedRaw = Number(p.feed ?? 3000);
      if (deltas.length > 0) {
        const parts = deltas.map((t) => {
          const info = axesCfg?.[t.axis];
          const sign = t.delta >= 0 ? "+" : "";
          return `${info?.label ?? t.axis} ${sign}${t.delta} ${axisUnit(info?.units)}`;
        });
        return `Relative: ${parts.join(", ")} @ ${feedToDisplay(feedRaw, unit)} ${speedUnitLabel(unit)}`;
      }
      const targets = moveTargets(p);
      if (targets.length === 0) return "Move (no target)";
      const parts = targets.map((t) => {
        const info = axesCfg?.[t.axis];
        return `${info?.label ?? t.axis} -> ${t.to} ${axisUnit(info?.units)}`;
      });
      return `${parts.join(", ")} @ ${feedToDisplay(feedRaw, unit)} ${speedUnitLabel(unit)}`;
    }
    case "valve":
    case "relay": {
      const out = String(p.output ?? "");
      const st = String(p.state ?? "true");
      if (p.level !== undefined && p.level !== null) {
        return `${out} PWM ${p.level}%`;
      }
      if (st === "pulse") {
        return `${out} pulse (${Number(p.duration_s ?? 0.3)}s${p.confirm_input ? `, wait ${p.confirm_input}` : ""})`;
      }
      return `${out} = ${p.state ? "ON" : "OFF"}`;
    }
    case "pwm": {
      return `${p.output ?? ""} PWM ${Number(p.level ?? 100)}%`;
    }
    case "servo":
      return `${p.output ?? "servo_ball_gate"} -> ${p.angle ?? 95}°${
        p.return_angle !== undefined && p.return_angle !== null ? ` (return ${p.return_angle}°)` : ""
      }`;
    case "wait_input":
      return `Wait ${p.input ?? "?"} = ${p.state === false ? "CLEAR" : "TRIGGERED"}`;
    case "delay":
      return `Wait ${Math.round(Number(p.seconds ?? p.duration_s ?? 0.2) * 1000)} ms`;
    case "vision_inspect":
      return `LED ${p.led_output ?? "inspection_led"} · settle ${Math.round(Number(p.settle_s ?? 0.15) * 1000)} ms`;
    case "divert":
      return `${p.output ?? "valve_diverter"} · dwell ${Math.round(Number(p.dwell_s ?? 0.3) * 1000)} ms`;
    case "home":
      return p.axis ? `Home ${p.axis}` : "Home all axes";
    case "counter":
      return p.return_axis
        ? `Record cycle & return ${p.return_axis} -> ${p.return_to ?? 0}`
        : "Record completed cycle";
    default:
      return JSON.stringify(p);
  }
}

function defaultParamsForAction(action: string, axesKeys: string[], outputKeys: string[], inputKeys: string[]): Record<string, unknown> {
  switch (action) {
    case "move":
      return { axis: axesKeys[0] ?? "transfer_x", to: 0, feed: 3000 };
    case "valve":
      return { output: outputKeys[0] ?? "valve_press", state: "pulse", duration_s: 0.3 };
    case "relay":
      return { output: "relay_1", state: true };
    case "pwm":
      return { output: "inspection_led", level: 100 };
    case "servo":
      return { output: "servo_ball_gate", angle: 95, return_angle: 15, dwell_s: 0.2 };
    case "wait_input":
      return { input: inputKeys[0] ?? "estop", state: true };
    case "delay":
      return { seconds: 0.25 };
    case "vision_inspect":
      return { led_output: "inspection_led", settle_s: 0.15 };
    case "divert":
      return { output: "valve_diverter", pass_state: false, fail_state: true, dwell_s: 0.3 };
    case "counter":
      return { return_axis: "transfer_x", return_to: 0, return_feed: 6000 };
    case "home":
      return {};
    default:
      return {};
  }
}

export const RecipeIoScreen: React.FC = () => {
  const { telemetry, config, role, refreshRecipe, pushFeedback, apiCall } = useHmi();
  const isEngineer = role === "ENGINEER";

  const [subTab, setSubTab] = useState<"programs" | "io">("programs");
  const [recipes, setRecipes] = useState<string[]>(["default"]);
  const [selectedName, setSelectedName] = useState<string>(telemetry.machine.recipe || "default");
  const [savedSnapshot, setSavedSnapshot] = useState<string>("");
  const [draft, setDraft] = useState<Recipe | null>(null);
  const [rawJsonMode, setRawJsonMode] = useState(false);
  const [paramDrafts, setParamDrafts] = useState<Record<number, string>>({});
  const [editingCell, setEditingCell] = useState<{ idx: number; field: "name" | "subsystem" | "timeout" | "params" } | null>(null);
  const [dragIdx, setDragIdx] = useState<number | null>(null);
  const [newProgName, setNewProgName] = useState("");
  const [confirmDelete, setConfirmDelete] = useState(false);

  // I/O tab states
  const [ioGroup, setIoGroup] = useState<"io" | "serial">("io");
  const [diag, setDiag] = useState<DiagnosticsPayload | null>(null);
  const [serialCtrl, setSerialCtrl] = useState<"marlin" | "grbl">("marlin");
  const [rawCmd, setRawCmd] = useState("");
  const [rawReply, setRawReply] = useState("");
  const [refreshing, setRefreshing] = useState<string | null>(null);

  const loadList = useCallback(async () => {
    try {
      const res = await apiCall<{ active: string; recipes: string[] }>("/recipes", { silent: true });
      setRecipes(res.recipes);
      setSelectedName((prev) => (res.recipes.includes(prev) ? prev : res.active));
    } catch {
      // ignore
    }
  }, [apiCall]);

  const applyLoadedRecipe = useCallback((data: Recipe) => {
    setDraft(data);
    setSavedSnapshot(JSON.stringify(data));
    const pMap: Record<number, string> = {};
    data.steps.forEach((s) => {
      pMap[s.id] = JSON.stringify(s.params);
    });
    setParamDrafts(pMap);
  }, []);

  const loadProgram = useCallback(
    async (name: string) => {
      setSelectedName(name);
      setConfirmDelete(false);
      setEditingCell(null);
      const data = await apiCall<Recipe>(`/recipes/${encodeURIComponent(name)}`);
      applyLoadedRecipe(data);
    },
    [apiCall, applyLoadedRecipe]
  );

  useEffect(() => {
    loadList();
  }, [loadList]);

  useEffect(() => {
    if (!draft) {
      loadProgram(selectedName).catch(() => {});
    }
  }, [draft, selectedName, loadProgram]);

  const fetchDiag = useCallback(async () => {
    try {
      const data = await apiCall<DiagnosticsPayload>("/diagnostics", { silent: true });
      setDiag(data);
    } catch {
      // ignore
    }
  }, [apiCall]);

  useEffect(() => {
    if (subTab === "io") {
      fetchDiag();
      const id = window.setInterval(fetchDiag, 1500);
      return () => window.clearInterval(id);
    }
  }, [subTab, fetchDiag]);

  const isIdle =
    telemetry.machine.state === "IDLE" ||
    telemetry.machine.state === "HOMING_REQUIRED" ||
    telemetry.machine.state === "MANUAL";
  const inManual = telemetry.machine.state === "MANUAL";

  const isDirty = useMemo(() => {
    if (!draft) return false;
    return JSON.stringify(draft) !== savedSnapshot;
  }, [draft, savedSnapshot]);

  // Per-row validation (item 10)
  const stepErrors = useMemo(() => {
    const errs: Record<number, string> = {};
    if (!draft) return errs;
    draft.steps.forEach((st, idx) => {
      if (!st.name.trim()) {
        errs[idx] = "Step name required";
      } else if (!(st.timeout > 0)) {
        errs[idx] = "Timeout must be > 0 s";
      } else if (st.action === "move") {
        const targets = moveTargets(st.params);
        const deltas = moveDeltas(st.params);
        if (targets.length === 0 && deltas.length === 0) {
          errs[idx] = "Move needs an axis and a target (or delta)";
        }
        for (const t of targets) {
          const axCfg = config?.axes[t.axis];
          if (!axCfg) {
            errs[idx] = `Unknown axis \"${t.axis}\"`;
            break;
          }
          if (!Number.isFinite(t.to)) {
            errs[idx] = `${axCfg.label} target is not a number`;
            break;
          }
        }
        for (const t of deltas) {
          const axCfg = config?.axes[t.axis];
          if (!axCfg) {
            errs[idx] = `Unknown axis \"${t.axis}\"`;
            break;
          }
          if (!Number.isFinite(t.delta)) {
            errs[idx] = `${axCfg.label} delta is not a number`;
            break;
          }
        }
      }    });
    return errs;
  }, [draft, config?.axes]);

  const addProgram = async () => {
    const clean = newProgName.trim();
    if (!clean) return;
    try {
      const res = await apiCall<{ ok: boolean; recipe: Recipe }>("/recipes", {
        method: "POST",
        body: { name: clean, description: `Program ${clean}`, cycle_count: 5, batch_pause_s: 10, ball_count: 7 },
      });
      setNewProgName("");
      await loadList();
      setSelectedName(res.recipe.name);
      applyLoadedRecipe(res.recipe);
      pushFeedback("ok", `Created program "${res.recipe.name}"`);
    } catch {
      // handled
    }
  };

  const storeProgram = async () => {
    if (!draft) return;
    if (Object.keys(stepErrors).length > 0) {
      pushFeedback("alarm", "Fix highlighted step validation errors before saving");
      return;
    }
    const parsedSteps: RecipeStep[] = [];
    for (const st of draft.steps) {
      if (rawJsonMode && paramDrafts[st.id] !== undefined) {
        try {
          parsedSteps.push({ ...st, params: JSON.parse(paramDrafts[st.id]) });
        } catch {
          pushFeedback("alarm", `Step #${st.id}: Invalid JSON parameters`);
          return;
        }
      } else {
        parsedSteps.push(st);
      }
    }
    try {
      const res = await apiCall<{ ok: boolean; recipe: Recipe }>(
        `/recipes/${encodeURIComponent(selectedName)}`,
        { method: "PUT", body: { ...draft, steps: parsedSteps } }
      );
      applyLoadedRecipe(res.recipe);
      await refreshRecipe(selectedName);
      pushFeedback("ok", `Saved program "${selectedName}"`);
    } catch {
      // handled
    }
  };

  const deleteProgram = async () => {
    try {
      const res = await apiCall<{ recipes: string[] }>(`/recipes/${encodeURIComponent(selectedName)}`, {
        method: "DELETE",
      });
      setConfirmDelete(false);
      setRecipes(res.recipes);
      const nextName = res.recipes[0] || "default";
      await loadProgram(nextName);
      pushFeedback("ok", `Deleted "${selectedName}"`);
    } catch {
      setConfirmDelete(false);
    }
  };

  const activateProgram = async () => {
    try {
      await apiCall(`/recipes/${encodeURIComponent(selectedName)}/activate`, { method: "POST" });
      await refreshRecipe(selectedName);
      pushFeedback("ok", `Active program switched to "${selectedName}"`);
    } catch {
      // handled
    }
  };

  const reorderStep = (fromIdx: number, toIdx: number) => {
    if (!draft || fromIdx === toIdx || toIdx < 0 || toIdx >= draft.steps.length) return;
    const copy = [...draft.steps];
    const [moved] = copy.splice(fromIdx, 1);
    copy.splice(toIdx, 0, moved);
    setDraft({ ...draft, steps: copy });
  };

  const updateStep = (idx: number, patch: Partial<RecipeStep>) => {
    if (!draft) return;
    const copy = [...draft.steps];
    const updated = { ...copy[idx], ...patch };
    copy[idx] = updated;
    setDraft({ ...draft, steps: copy });
    if (patch.params) {
      setParamDrafts((p) => ({ ...p, [updated.id]: JSON.stringify(patch.params) }));
    }
  };

  const insertStepBelow = (afterIdx: number | null, template?: RecipeStep) => {
    if (!draft) return;
    const maxId = draft.steps.reduce((m, s) => Math.max(m, s.id), 0);
    const nextId = maxId + 1;
    const newStep: RecipeStep = template
      ? { ...template, id: nextId, name: `${template.name} (copy)`, params: { ...template.params } }
      : {
          id: nextId,
          name: "New Step",
          subsystem: "transfer",
          action: "delay",
          params: { seconds: 0.25 },
          wait: "delay",
          timeout: 3.0,
          on_timeout: "halt",
        };
    const copy = [...draft.steps];
    if (afterIdx === null) copy.push(newStep);
    else copy.splice(afterIdx + 1, 0, newStep);
    setDraft({ ...draft, steps: copy });
    setParamDrafts((p) => ({ ...p, [nextId]: JSON.stringify(newStep.params) }));
  };

  const removeStep = (idx: number) => {
    if (!draft || draft.steps.length <= 1) return;
    setDraft({ ...draft, steps: draft.steps.filter((_, i) => i !== idx) });
    setEditingCell(null);
  };

  const toggleOutput = async (name: string, next: boolean) => {
    await apiCall("/manual/output", { method: "POST", body: { output: name, state: next } });
  };

  const refreshLink = async (target: "marlin" | "grbl" | "camera") => {
    setRefreshing(target);
    try {
      const res = await apiCall<{ ok: boolean; target: string; status?: string }>(
        `/diagnostics/reconnect/${target}`,
        { method: "POST" }
      );
      setRawReply(
        `Refresh ${target.toUpperCase()}: reconnect requested (status ${res.status ?? "?"}) — link recovers within a few seconds`
      );
      fetchDiag();
    } catch (e) {
      setRawReply(e instanceof Error ? e.message : "Refresh failed");
    } finally {
      setRefreshing(null);
    }
  };

  const sendSerial = async () => {
    if (!rawCmd.trim()) return;
    try {
      const res = await apiCall<{ ok: boolean; lines: string[]; error?: string }>(
        `/diagnostics/serial/${serialCtrl}`,
        { method: "POST", body: { command: rawCmd.trim() } }
      );
      setRawReply(res.lines.join(" | ") || (res.ok ? "ok" : res.error || "ERR"));
      setRawCmd("");
      fetchDiag();
    } catch (e) {
      setRawReply(e instanceof Error ? e.message : "Failed");
    }
  };

  const axesEntries = Object.entries(config?.axes ?? {});
  const outputEntries = Object.entries(config?.outputs ?? {});
  const inputKeys = Object.keys(config?.inputs ?? {});
  const ctrlDiag = diag?.controllers[serialCtrl];

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "var(--gap)", height: "100%", minHeight: 0 }}>
      {/* Top Sub-Tab Switcher: Programs | I/O */}
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "10px", flexShrink: 0 }}>
        <div className="btn-segmented-group">
          <button
            className={`btn-seg ${subTab === "programs" ? "active" : ""}`}
            onClick={() => setSubTab("programs")}
          >
            Programs
          </button>
          <button
            className={`btn-seg ${subTab === "io" ? "active" : ""}`}
            onClick={() => setSubTab("io")}
          >
            I/O & Diagnostics
          </button>
        </div>

        {subTab === "programs" && isDirty && (
          <span className="tag tag-warn">Unsaved changes</span>
        )}
      </div>

      {subTab === "programs" ? (
        <div style={{ display: "flex", flexDirection: "column", gap: "var(--gap)", flex: 1, minHeight: 0 }}>
          {/* Program Toolbar */}
          <Panel
            title="Program Manager"
            right={
              <>
                {isEngineer && (
                  <button
                    className={`btn-sm ${rawJsonMode ? "btn-primary" : ""}`}
                    onClick={() => setRawJsonMode(!rawJsonMode)}
                  >
                    {rawJsonMode ? "Structured View" : "Edit Raw JSON"}
                  </button>
                )}
              </>
            }
            bodyStyle={{
              display: "flex",
              flexWrap: "wrap",
              alignItems: "center",
              gap: "6px",
              padding: "6px 8px",
              overflow: "visible",
            }}
          >
            <label style={{ display: "flex", alignItems: "center", gap: "6px", fontSize: "15px" }}>
              <span style={{ color: "var(--text-1)" }}>Program</span>
              <select value={selectedName} onChange={(e) => loadProgram(e.target.value)}>
                {recipes.map((r) => (
                  <option key={r} value={r}>
                    {r} {r === telemetry.machine.recipe ? "(Active)" : ""}
                  </option>
                ))}
              </select>
            </label>

            {draft && (
              <>
                <label style={{ display: "flex", alignItems: "center", gap: "6px", fontSize: "15px" }}>
                  <span style={{ color: "var(--text-1)" }}>Cycles</span>
                  <input
                    type="number"
                    min={1}
                    max={10000}
                    disabled={!isIdle}
                    value={draft.cycle_count ?? 5}
                    onChange={(e) => setDraft({ ...draft, cycle_count: Math.max(1, Number(e.target.value)) })}
                    className="mono"
                    style={{ width: "68px" }}
                  />
                </label>

                <label style={{ display: "flex", alignItems: "center", gap: "6px", fontSize: "15px" }}>
                  <span style={{ color: "var(--text-1)" }}>Pause (s)</span>
                  <input
                    type="number"
                    min={0}
                    max={3600}
                    step="1"
                    disabled={!isIdle}
                    value={draft.batch_pause_s ?? 10}
                    onChange={(e) => setDraft({ ...draft, batch_pause_s: Math.max(0, Number(e.target.value)) })}
                    className="mono"
                    style={{ width: "68px" }}
                  />
                </label>

                <label style={{ display: "flex", alignItems: "center", gap: "6px", fontSize: "15px" }}>
                  <span style={{ color: "var(--text-1)" }}>Balls</span>
                  <input
                    type="number"
                    min={1}
                    disabled={!isIdle}
                    value={draft.ball_count}
                    onChange={(e) => setDraft({ ...draft, ball_count: Number(e.target.value) })}
                    className="mono"
                    style={{ width: "62px" }}
                  />
                </label>
              </>
            )}

            <button
              className="btn-sm"
              disabled={!isIdle || selectedName === telemetry.machine.recipe}
              onClick={activateProgram}
              style={{ minHeight: "44px" }}
            >
              Set Active
            </button>

            <button
              className="btn-primary"
              disabled={!isIdle || !isDirty || Object.keys(stepErrors).length > 0}
              onClick={storeProgram}
              style={{ minHeight: "44px" }}
            >
              Save changes
            </button>

            {!confirmDelete ? (
              <button
                className="btn-sm"
                disabled={!isIdle || recipes.length <= 1 || selectedName === telemetry.machine.recipe}
                onClick={() => setConfirmDelete(true)}
                style={{ minHeight: "44px" }}
              >
                Delete
              </button>
            ) : (
              <div style={{ display: "flex", gap: "4px" }}>
                <button className="btn-alarm btn-sm" onClick={deleteProgram} style={{ minHeight: "44px" }}>
                  Confirm delete
                </button>
                <button className="btn-sm" onClick={() => setConfirmDelete(false)} style={{ minHeight: "44px" }}>
                  Cancel
                </button>
              </div>
            )}

            <div style={{ marginLeft: "auto", display: "flex", gap: "6px", alignItems: "center" }}>
              <input
                placeholder="New program"
                disabled={!isIdle}
                value={newProgName}
                onChange={(e) => setNewProgName(e.target.value)}
                style={{ width: "132px" }}
              />
              <button
                className="btn-sm"
                disabled={!isIdle || !newProgName.trim()}
                onClick={addProgram}
                style={{ minHeight: "44px" }}
              >
                New
              </button>
            </div>
          </Panel>

          {!isIdle && (
            <div className="notice-bar">
              <span>Machine is not idle — stop active cycle to edit programs.</span>
            </div>
          )}

          {/* Full-Width Programs Table (item 10 & Section 5.5) */}
          <Panel
            title={`Program Steps (${draft?.steps.length ?? 0})`}
            right={
              <button
                className="btn-sm"
                disabled={!isIdle}
                onClick={() => insertStepBelow(null)}
              >
                + Add step
              </button>
            }
            bodyClassName="flush"
            bodyStyle={{ overflowY: "auto" }}
            style={{ flex: 1, minHeight: 0 }}
          >
            <table className="hmi-table steps-table">
              <thead>
                <tr>
                  <th style={{ width: "30px" }}></th>
                  <th style={{ width: "40px" }}>#</th>
                  <th style={{ width: "262px" }}>Step Name</th>
                  <th style={{ width: "152px" }}>Station</th>
                  <th style={{ width: "122px" }}>Action</th>
                  <th style={{ minWidth: "160px" }}>Parameters</th>
                  <th style={{ width: "142px" }}>Row</th>
                </tr>
              </thead>
              <tbody>
                {draft?.steps.map((step, idx) => {
                  const isActiveRow =
                    selectedName === telemetry.machine.recipe && telemetry.machine.step_id === step.id;
                  const errText = stepErrors[idx];
                  const isEdName = editingCell?.idx === idx && editingCell.field === "name";
                  const isEdParams = editingCell?.idx === idx && editingCell.field === "params";

                  return (
                    <tr
                      key={`${step.id}-${idx}`}
                      draggable={isIdle}
                      onDragStart={() => setDragIdx(idx)}
                      onDragOver={(e) => {
                        if (isIdle) e.preventDefault();
                      }}
                      onDrop={() => {
                        if (dragIdx !== null) reorderStep(dragIdx, idx);
                        setDragIdx(null);
                      }}
                      style={{
                        background: isActiveRow
                          ? "var(--info-bg)"
                          : errText
                          ? "var(--alarm-bg)"
                          : "transparent",
                        boxShadow: isActiveRow ? "inset 4px 0 0 var(--info)" : undefined,
                      }}
                    >
                      {/* Drag handle */}
                      <td
                        style={{
                          cursor: isIdle ? "grab" : "default",
                          color: "var(--text-dim)",
                          fontFamily: "var(--font-mono)",
                          textAlign: "center",
                        }}
                        title="Drag to reorder"
                      >
                        ⋮⋮
                      </td>

                      <td className="mono" style={{ fontWeight: 700, color: isActiveRow ? "var(--info)" : "var(--text-1)" }}>
                        {step.id}
                      </td>

                      {/* Step Name: plain text until tapped */}
                      <td
                        onClick={() => isIdle && setEditingCell({ idx, field: "name" })}
                        style={{ cursor: isIdle ? "pointer" : "default" }}
                      >
                        {isEdName && isIdle ? (
                          <input
                            autoFocus
                            value={step.name}
                            onChange={(e) => updateStep(idx, { name: e.target.value })}
                            onBlur={() => setEditingCell(null)}
                            onKeyDown={(e) => {
                              if (e.key === "Enter") setEditingCell(null);
                            }}
                            style={{ width: "100%", minHeight: "36px" }}
                          />
                        ) : (
                          <div>
                            <div
                              style={{
                                fontWeight: 600,
                                maxWidth: "34ch",
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                                whiteSpace: "nowrap",
                              }}
                              title={step.name}
                            >
                              {step.name}
                            </div>
                            {errText && (
                              <div style={{ fontSize: "12px", color: "var(--alarm)" }}>{errText}</div>
                            )}
                          </div>
                        )}
                      </td>

                      <td>
                        {isIdle ? (
                          <select
                            value={step.subsystem}
                            onChange={(e) => updateStep(idx, { subsystem: e.target.value })}
                            style={{ width: "100%", minHeight: "36px", padding: "3px 2px", fontSize: "14px" }}
                          >
                            {SUBSYSTEMS.map((sub) => (
                              <option key={sub} value={sub}>
                                {sub.replace(/_/g, " ")}
                              </option>
                            ))}
                            {!SUBSYSTEMS.includes(step.subsystem) && (
                              <option value={step.subsystem}>{step.subsystem}</option>
                            )}
                          </select>
                        ) : (
                          <span style={{ color: "var(--text-1)", textTransform: "capitalize" }}>
                            {step.subsystem.replace(/_/g, " ")}
                          </span>
                        )}
                      </td>

                      <td>
                        {isIdle ? (
                          <select
                            value={step.action}
                            onChange={(e) => {
                              const nextAction = e.target.value;
                              const nextParams = defaultParamsForAction(
                                nextAction,
                                axesEntries.map(([k]) => k),
                                outputEntries.map(([k]) => k),
                                inputKeys
                              );
                              updateStep(idx, { action: nextAction, params: nextParams });
                            }}
                            style={{ width: "100%", minHeight: "36px", padding: "3px 2px", fontSize: "14px" }}
                          >
                            {ACTIONS.map((a) => (
                              <option key={a} value={a}>
                                {a}
                              </option>
                            ))}
                          </select>
                        ) : (
                          <span className="mono">{step.action}</span>
                        )}
                      </td>

                      {/* Structured Parameters Editor (plain summary until tapped; Engineer raw JSON optional) */}
                      <td
                        onClick={() => {
                          if (isIdle && !isEdParams) setEditingCell({ idx, field: "params" });
                        }}
                        style={{ cursor: isIdle ? "pointer" : "default" }}
                      >
                        {rawJsonMode && isEngineer ? (
                          <input
                            disabled={!isIdle}
                            value={paramDrafts[step.id] ?? JSON.stringify(step.params)}
                            onChange={(e) => setParamDrafts({ ...paramDrafts, [step.id]: e.target.value })}
                            className="mono"
                            style={{ width: "100%", minHeight: "36px", fontSize: "13px" }}
                          />
                        ) : isEdParams && isIdle ? (
                          <div
                            onClick={(e) => e.stopPropagation()}
                            style={{ display: "flex", flexWrap: "wrap", gap: "6px", alignItems: "center" }}
                          >
                            {step.action === "move" && Boolean(step.params.axes) && typeof step.params.axes === "object" && (
                              <>
                                {Object.entries(step.params.axes as Record<string, unknown>).map(([axName, axVal]) => {
                                  const axInfo = axesEntries.find(([k]) => k === axName)?.[1];
                                  return (
                                    <label
                                      key={axName}
                                      style={{ display: "flex", gap: "4px", alignItems: "center", fontSize: "13px" }}
                                    >
                                      {axInfo?.label ? String(axInfo.label) : axName}
                                      <input
                                        type="number"
                                        value={Number(axVal ?? 0)}
                                        onChange={(e) =>
                                          updateStep(idx, {
                                            params: {
                                              ...step.params,
                                              axes: {
                                                ...(step.params.axes as Record<string, unknown>),
                                                [axName]: Number(e.target.value),
                                              },
                                            },
                                          })
                                        }
                                        className="mono"
                                        style={{ width: "78px", minHeight: "36px" }}
                                      />
                                    </label>
                                  );
                                })}
                                <input
                                  type="number"
                                  value={Number(step.params.feed ?? 3000)}
                                  onChange={(e) =>
                                    updateStep(idx, { params: { ...step.params, feed: Number(e.target.value) } })
                                  }
                                  className="mono"
                                  style={{ width: "84px", minHeight: "36px" }}
                                />
                              </>
                            )}

                            {step.action === "move" && !step.params.axes && (
                              <>
                                <select
                                  value={String(step.params.axis ?? "")}
                                  onChange={(e) =>
                                    updateStep(idx, { params: { ...step.params, axis: e.target.value } })
                                  }
                                  style={{ minHeight: "36px", fontSize: "14px" }}
                                >
                                  {axesEntries.map(([k, info]) => (
                                    <option key={k} value={k}>
                                      {info.label} ({axisUnit(info.units)})
                                    </option>
                                  ))}
                                </select>
                                <div className="btn-segmented-group">
                                  <button
                                    className={`btn-seg ${step.params.delta === undefined ? "active" : ""}`}
                                    onClick={() => {
                                      const next: Record<string, unknown> = { ...step.params };
                                      delete next.delta;
                                      if (next.to === undefined) next.to = 0;
                                      updateStep(idx, { params: next });
                                    }}
                                    style={{ minHeight: "36px", padding: "2px 8px", fontSize: "13px" }}
                                  >
                                    Abs
                                  </button>
                                  <button
                                    className={`btn-seg ${step.params.delta !== undefined ? "active" : ""}`}
                                    onClick={() => {
                                      const next: Record<string, unknown> = { ...step.params };
                                      delete next.to;
                                      if (next.delta === undefined) next.delta = 0;
                                      updateStep(idx, { params: next });
                                    }}
                                    style={{ minHeight: "36px", padding: "2px 8px", fontSize: "13px" }}
                                  >
                                    Rel ±
                                  </button>
                                </div>
                                <input
                                  type="number"
                                  value={Number(step.params.delta !== undefined ? step.params.delta : (step.params.to ?? 0))}
                                  onChange={(e) => {
                                    const key = step.params.delta !== undefined ? "delta" : "to";
                                    updateStep(idx, { params: { ...step.params, [key]: Number(e.target.value) } });
                                  }}
                                  className="mono"
                                  style={{ width: "78px", minHeight: "36px" }}
                                />
                                <span style={{ fontSize: "13px", color: "var(--text-dim)" }}>
                                  {axisUnit(config?.axes[String(step.params.axis ?? "")]?.units)}
                                </span>
                                <input
                                  type="number"
                                  value={Number(step.params.feed ?? 3000)}
                                  onChange={(e) =>
                                    updateStep(idx, { params: { ...step.params, feed: Number(e.target.value) } })
                                  }
                                  className="mono"
                                  style={{ width: "84px", minHeight: "36px" }}
                                />
                              </>
                            )}

                            {(step.action === "valve" || step.action === "relay" || step.action === "pwm") && (
                              <>
                                <select
                                  value={String(step.params.output ?? "")}
                                  onChange={(e) => {
                                    const next: Record<string, unknown> = { ...step.params, output: e.target.value };
                                    const kind = outputEntries.find(([k]) => k === e.target.value)?.[1]?.kind;
                                    if (kind !== "pwm" && kind !== "mosfet") delete next.level;
                                    updateStep(idx, { params: next });
                                  }}
                                  style={{ minHeight: "36px", fontSize: "14px" }}
                                >
                                  {outputEntries
                                    .filter(([, o]) =>
                                      step.action === "relay"
                                        ? o.kind === "relay"
                                        : step.action === "pwm"
                                          ? o.kind === "pwm" || o.kind === "mosfet"
                                          : o.kind !== "servo"
                                    )
                                    .map(([k, info]) => (
                                      <option key={k} value={k}>
                                        {info.label}
                                      </option>
                                    ))}
                                </select>
                                {step.action === "pwm" ? (
                                  <>
                                    <input
                                      type="number"
                                      min={0}
                                      max={100}
                                      step="1"
                                      value={Number(step.params.level ?? 100)}
                                      onChange={(e) =>
                                        updateStep(idx, { params: { ...step.params, level: Number(e.target.value) } })
                                      }
                                      className="mono"
                                      style={{ width: "70px", minHeight: "36px" }}
                                    />
                                    <span style={{ fontSize: "13px", color: "var(--text-dim)" }}>%</span>
                                  </>
                                ) : (
                                  <>
                                    <select
                                      value={String(step.params.state ?? "pulse")}
                                      onChange={(e) => {
                                        const val = e.target.value === "true" ? true : e.target.value === "false" ? false : "pulse";
                                        updateStep(idx, { params: { ...step.params, state: val } });
                                      }}
                                      style={{ minHeight: "36px", fontSize: "14px" }}
                                    >
                                      <option value="true">On</option>
                                      <option value="false">Off</option>
                                      <option value="pulse">Pulse</option>
                                    </select>
                                    {step.params.state === "pulse" && (
                                      <input
                                        type="number"
                                        step="0.05"
                                        value={Number(step.params.duration_s ?? 0.3)}
                                        onChange={(e) =>
                                          updateStep(idx, {
                                            params: { ...step.params, duration_s: Number(e.target.value) },
                                          })
                                        }
                                        className="mono"
                                        style={{ width: "70px", minHeight: "36px" }}
                                      />
                                    )}
                                    {(() => {
                                      const kind = outputEntries.find(([k]) => k === step.params.output)?.[1]?.kind;
                                      return kind === "pwm" || kind === "mosfet" ? (
                                        <>
                                          <span style={{ fontSize: "13px", color: "var(--text-dim)" }}>level</span>
                                          <input
                                            type="number"
                                            min={0}
                                            max={100}
                                            step="1"
                                            value={Number(step.params.level ?? 100)}
                                            onChange={(e) =>
                                              updateStep(idx, { params: { ...step.params, level: Number(e.target.value) } })
                                            }
                                            className="mono"
                                            style={{ width: "64px", minHeight: "36px" }}
                                          />
                                          <span style={{ fontSize: "13px", color: "var(--text-dim)" }}>%</span>
                                        </>
                                      ) : null;
                                    })()}
                                  </>
                                )}
                              </>
                            )}

                            {step.action === "servo" && (
                              <>
                                <select
                                  value={String(step.params.output ?? "servo_ball_gate")}
                                  onChange={(e) =>
                                    updateStep(idx, { params: { ...step.params, output: e.target.value } })
                                  }
                                  style={{ minHeight: "36px", fontSize: "14px" }}
                                >
                                  {outputEntries
                                    .filter(([, o]) => o.kind === "servo")
                                    .map(([k, o]) => (
                                      <option key={k} value={k}>
                                        {o.label}
                                      </option>
                                    ))}
                                </select>
                                <input
                                  type="number"
                                  value={Number(step.params.angle ?? 95)}
                                  onChange={(e) =>
                                    updateStep(idx, { params: { ...step.params, angle: Number(e.target.value) } })
                                  }
                                  className="mono"
                                  style={{ width: "70px", minHeight: "36px" }}
                                />
                                <span style={{ fontSize: "13px", color: "var(--text-dim)" }}>deg</span>
                              </>
                            )}

                            {step.action === "wait_input" && (
                              <>
                                <select
                                  value={String(step.params.input ?? "")}
                                  onChange={(e) =>
                                    updateStep(idx, { params: { ...step.params, input: e.target.value } })
                                  }
                                  style={{ minHeight: "36px", fontSize: "14px" }}
                                >
                                  {inputKeys.map((k) => (
                                    <option key={k} value={k}>
                                      {config?.inputs[k]?.label ?? k}
                                    </option>
                                  ))}
                                </select>
                                <select
                                  value={step.params.state === false ? "false" : "true"}
                                  onChange={(e) =>
                                    updateStep(idx, {
                                      params: { ...step.params, state: e.target.value === "true" },
                                    })
                                  }
                                  style={{ minHeight: "36px", fontSize: "14px" }}
                                >
                                  <option value="true">Triggered</option>
                                  <option value="false">Clear</option>
                                </select>
                              </>
                            )}

                            {step.action === "delay" && (
                              <>
                                <input
                                  type="number"
                                  step="50"
                                  value={Math.round(Number(step.params.seconds ?? 0.25) * 1000)}
                                  onChange={(e) =>
                                    updateStep(idx, {
                                      params: { ...step.params, seconds: Math.max(0.01, Number(e.target.value) / 1000) },
                                    })
                                  }
                                  className="mono"
                                  style={{ width: "84px", minHeight: "36px" }}
                                />
                                <span style={{ fontSize: "13px", color: "var(--text-dim)" }}>ms</span>
                              </>
                            )}

                            {step.action === "vision_inspect" && (
                              <>
                                <input
                                  type="number"
                                  step="50"
                                  value={Math.round(Number(step.params.settle_s ?? 0.15) * 1000)}
                                  onChange={(e) =>
                                    updateStep(idx, {
                                      params: { ...step.params, settle_s: Number(e.target.value) / 1000 },
                                    })
                                  }
                                  className="mono"
                                  style={{ width: "80px", minHeight: "36px" }}
                                />
                                <span style={{ fontSize: "13px", color: "var(--text-dim)" }}>ms settle</span>
                              </>
                            )}

                            <button className="btn-sm" onClick={() => setEditingCell(null)}>
                              Done
                            </button>
                          </div>
                        ) : (
                          <span style={{ color: "var(--text-1)" }}>
                            {summarizeStepParams(step, config?.axes)}
                          </span>
                        )}
                      </td>

                      {/* Row actions: Duplicate, Insert below, Delete */}
                      <td>
                        <div style={{ display: "flex", gap: "4px" }}>
                          <button
                            className="btn-sm"
                            disabled={!isIdle}
                            onClick={() => insertStepBelow(idx, step)}
                            title="Duplicate step below"
                          >
                            Dup
                          </button>
                          <button
                            className="btn-sm"
                            disabled={!isIdle}
                            onClick={() => insertStepBelow(idx)}
                            title="Insert empty step below"
                          >
                            +
                          </button>
                          <button
                            className="btn-sm"
                            disabled={!isIdle || draft.steps.length <= 1}
                            onClick={() => removeStep(idx)}
                            title="Delete step"
                            style={{ color: isIdle ? "var(--alarm)" : undefined }}
                          >
                            Del
                          </button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
                {draft && draft.steps.length === 0 && (
                  <tr>
                    <td colSpan={9} style={{ padding: "28px 16px", textAlign: "center", color: "var(--text-1)" }}>
                      No steps in this program yet. Press <strong>+ Add step</strong> to start.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </Panel>
        </div>
      ) : (
        /* I/O & Diagnostics Sub-Tab (items 9, 22, Section 5.5) */
        <div style={{ display: "flex", flexDirection: "column", gap: "var(--gap)", flex: 1, minHeight: 0 }}>
          <div style={{ display: "flex", gap: "6px", flexShrink: 0 }}>
            <button
              className={`btn-sm ${ioGroup === "io" ? "btn-primary" : ""}`}
              onClick={() => setIoGroup("io")}
            >
              Inputs & Outputs
            </button>
            <button
              className={`btn-sm ${ioGroup === "serial" ? "btn-primary" : ""}`}
              onClick={() => setIoGroup("serial")}
            >
              Serial & Sim
            </button>
          </div>

          {ioGroup === "io" ? (
            <div style={{ display: "grid", gridTemplateColumns: "1.15fr 0.85fr", gap: "var(--gap)", flex: 1, minHeight: 0 }}>
              {/* Group 1: Inputs (human labels + abnormal-only red LEDs + split X/Y/Z homes) */}
              <Panel title="Discrete Inputs" bodyStyle={{ overflowY: "auto" }}>
                <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "8px" }}>
                  {Object.entries(telemetry.inputs).map(([key, val]) => {
                    const cfgIn = config?.inputs[key];
                    const stateWord = val
                      ? cfgIn?.active_label || (key === "estop" ? "OPEN (TRIPPED)" : "TRIGGERED")
                      : cfgIn?.clear_label || (key === "estop" ? "CLOSED (OK)" : "CLEAR");
                    const isAbnormal =
                      cfgIn?.abnormal_when !== null &&
                      cfgIn?.abnormal_when !== undefined &&
                      val === cfgIn.abnormal_when;

                    const ledColor = isAbnormal
                      ? "var(--alarm)"
                      : val
                      ? "var(--ok)"
                      : key === "estop"
                      ? "var(--ok)"
                      : "var(--idle)";

                    return (
                      <div
                        key={key}
                        style={{
                          padding: "8px 10px",
                          borderRadius: "var(--radius-panel)",
                          border: `1px solid ${isAbnormal ? "var(--alarm)" : "var(--border)"}`,
                          background: isAbnormal ? "var(--alarm-bg)" : "var(--bg-2)",
                          display: "flex",
                          alignItems: "center",
                          justifyContent: "space-between",
                          gap: "8px",
                        }}
                      >
                        <div style={{ minWidth: 0 }}>
                          <div style={{ fontSize: "15px", fontWeight: 600, color: "var(--text-0)" }}>
                            {cfgIn?.label ?? key}
                          </div>
                          <div style={{ fontSize: "12px", color: "var(--text-dim)" }}>
                            {(cfgIn?.controller || "marlin").toUpperCase()}
                            {isEngineer && cfgIn?.pin_tag && !cfgIn.pin_tag.includes("TBD_")
                              ? ` · ${cfgIn.pin_tag}`
                              : ""}
                          </div>
                        </div>

                        <div style={{ display: "inline-flex", alignItems: "center", gap: "7px", flexShrink: 0 }}>
                          <span
                            className="mono"
                            style={{
                              fontSize: "13px",
                              fontWeight: 700,
                              color: isAbnormal ? "var(--alarm)" : "var(--text-1)",
                            }}
                          >
                            {stateWord}
                          </span>
                          <span className="status-dot" style={{ background: ledColor }} />
                        </div>
                      </div>
                    );
                  })}
                </div>
              </Panel>

              {/* Group 2: Outputs (16px label, dim driver/pin address, dimmed with 1-line reason when locked) */}
              <Panel
                title="Outputs & Actuators"
                locked={!inManual}
                bodyStyle={{ display: "flex", flexDirection: "column", gap: "8px", overflowY: "auto" }}
              >
                {!inManual && (
                  <div style={{ fontSize: "14px", color: "var(--text-1)", paddingBottom: "4px", borderBottom: "1px solid var(--border)" }}>
                    Outputs are locked while Manual mode is off. Enable Manual Jog on the Jog tab to toggle outputs.
                  </div>
                )}

                <div
                  style={{
                    display: "flex",
                    flexDirection: "column",
                    gap: "8px",
                    opacity: inManual ? 1 : 0.55,
                  }}
                >
                  {Object.entries(telemetry.outputs).map(([key, val]) => {
                    const outCfg = config?.outputs[key];
                    const isBool = typeof val === "boolean";
                    const on = isBool ? val : Number(val) > 45;
                    const addr =
                      outCfg && outCfg.pin >= 0
                        ? `${outCfg.controller.toUpperCase()} · P${outCfg.pin}`
                        : `${(outCfg?.controller || "marlin").toUpperCase()} · ${outCfg?.kind ?? "out"}`;

                    return (
                      <button
                        key={key}
                        disabled={!inManual}
                        onClick={() => {
                          if (isBool) toggleOutput(key, !on);
                          else if (outCfg?.kind === "pwm")
                            apiCall("/manual/output", { method: "POST", body: { output: key, level: on ? 0 : 100 } });
                          else apiCall("/manual/output", { method: "POST", body: { output: key, angle: on ? 15 : 95 } });
                        }}
                        style={{
                          justifyContent: "space-between",
                          padding: "8px 12px",
                          minHeight: "56px",
                          textAlign: "left",
                        }}
                      >
                        <div>
                          <div style={{ fontSize: "16px", fontWeight: 600 }}>{outCfg?.label ?? key}</div>
                          <div className="mono" style={{ fontSize: "12px", color: "var(--text-dim)" }}>
                            {addr}
                          </div>
                        </div>

                        <div style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                          <span className="mono" style={{ fontSize: "15px", color: on ? "var(--info)" : "var(--text-1)" }}>
                            {isBool ? (on ? "ON" : "OFF") : outCfg?.kind === "pwm" ? `${val}%` : `${val}°`}
                          </span>
                          <span
                            className="status-dot"
                            style={{ background: on ? "var(--info)" : "var(--idle)" }}
                          />
                        </div>
                      </button>
                    );
                  })}
                </div>
              </Panel>
            </div>
          ) : (
            /* Group 3: Serial Console, Vision Raw Debug (moved from Vision item 22) & Sim Injectors */
            <Panel
              title="Serial & Simulation Diagnostics"
              locked={!isEngineer}
              bodyStyle={{ display: "flex", flexDirection: "column", gap: "10px", overflowY: "auto" }}
            >
              <div style={{ display: "flex", gap: "8px", alignItems: "center" }}>
                <div className="btn-segmented-group">
                  <button
                    className={`btn-seg ${serialCtrl === "marlin" ? "active" : ""}`}
                    onClick={() => setSerialCtrl("marlin")}
                  >
                    Marlin ({diag?.controllers.marlin.state ?? "-"})
                  </button>
                  <button
                    className={`btn-seg ${serialCtrl === "grbl" ? "active" : ""}`}
                    onClick={() => setSerialCtrl("grbl")}
                  >
                    GRBL ({diag?.controllers.grbl.state ?? "-"})
                  </button>
                </div>

                <div style={{ display: "flex", flexWrap: "wrap", gap: "6px" }}>
                  <button
                    className="btn-sm"
                    disabled={refreshing !== null}
                    onClick={() => refreshLink("marlin")}
                  >
                    {refreshing === "marlin" ? "Refreshing…" : "↻ Refresh Marlin"}
                  </button>
                  <button
                    className="btn-sm"
                    disabled={refreshing !== null}
                    onClick={() => refreshLink("grbl")}
                  >
                    {refreshing === "grbl" ? "Refreshing…" : "↻ Refresh GRBL"}
                  </button>
                  <button
                    className="btn-sm"
                    disabled={refreshing !== null}
                    onClick={() => refreshLink("camera")}
                  >
                    {refreshing === "camera" ? "Refreshing…" : "↻ Refresh Camera"}
                  </button>
                </div>

                {telemetry.machine.sim_mode && (
                  <div style={{ marginLeft: "auto", display: "flex", flexWrap: "wrap", gap: "6px" }}>
                    <button
                      className={`btn-sm ${telemetry.inputs.estop ? "btn-alarm" : ""}`}
                      onClick={() =>
                        apiCall("/sim/estop", { method: "POST", body: { active: !telemetry.inputs.estop } })
                      }
                    >
                      {telemetry.inputs.estop ? "Release E-Stop" : "Trip E-Stop"}
                    </button>
                    <button
                      className="btn-sm"
                      onClick={() =>
                        apiCall("/sim/disconnect", {
                          method: "POST",
                          body: { target: "marlin", disconnected: telemetry.controllers.marlin === "READY" },
                        })
                      }
                    >
                      {telemetry.controllers.marlin === "READY" ? "Unplug Marlin" : "Plug Marlin"}
                    </button>
                    <button
                      className="btn-sm"
                      onClick={() =>
                        apiCall("/sim/disconnect", {
                          method: "POST",
                          body: { target: "grbl", disconnected: telemetry.controllers.grbl === "READY" },
                        })
                      }
                    >
                      {telemetry.controllers.grbl === "READY" ? "Unplug GRBL" : "Plug GRBL"}
                    </button>
                  </div>
                )}
              </div>

              {/* Raw Vision Debug Summary Line (moved from Vision screen per item 22) */}
              <div
                style={{
                  padding: "6px 10px",
                  background: "var(--bg-0)",
                  border: "1px solid var(--border)",
                  borderRadius: "var(--radius-tag)",
                  fontSize: "13px",
                }}
              >
                <span style={{ color: "var(--text-1)", marginRight: "8px" }}>Vision Metrics Raw:</span>
                <span className="mono" style={{ color: "var(--text-0)" }}>
                  {telemetry.vision.debug_line || diag?.vision_debug_line || "No inspection metrics yet"}
                </span>
              </div>

              <div
                className="mono"
                style={{
                  flex: 1,
                  minHeight: "160px",
                  background: "var(--bg-0)",
                  borderRadius: "var(--radius-panel)",
                  border: "1px solid var(--border)",
                  padding: "8px 10px",
                  overflowY: "auto",
                  fontSize: "14px",
                }}
              >
                {(ctrlDiag?.serial_log ?? []).slice(-60).map((e, i) => (
                  <div
                    key={i}
                    style={{
                      color: e.dir.startsWith("TX") ? "var(--info)" : e.dir === "SYS" ? "var(--warn)" : "var(--text-0)",
                    }}
                  >
                    [{e.dir}] {e.line}
                  </div>
                ))}
              </div>

              <div style={{ display: "flex", gap: "8px", alignItems: "center" }}>
                <input
                  disabled={!isEngineer}
                  placeholder={isEngineer ? `Send ${serialCtrl.toUpperCase()} command...` : "Unlock Engineer in top bar to send commands"}
                  value={rawCmd}
                  onChange={(e) => setRawCmd(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && isEngineer) sendSerial();
                  }}
                  style={{ flex: 1 }}
                />
                <button className="btn-primary" disabled={!isEngineer || !rawCmd.trim()} onClick={sendSerial}>
                  Send
                </button>
              </div>
              {rawReply && <div className="mono" style={{ fontSize: "14px", color: "var(--ok)" }}>{rawReply}</div>}
            </Panel>
          )}
        </div>
      )}
    </div>
  );
};
