import React, { useEffect, useMemo, useState } from "react";
import { Panel } from "../components/Panel";
import { MachineConfigData, useHmi } from "../store/hmiStore";
import {
  accelUnitLabel,
  axisUnit,
  displayToFeed,
  feedToDisplay,
  formatBackupLabel,
  speedUnitLabel,
  stepsPerUnitLabel,
} from "../utils/format";

interface BackupInfo {
  name: string;
  size_bytes: number;
  modified_ts: number;
}

type SettingsTab = "calibration" | "display" | "backups" | "setup";

interface ChecklistEntry {
  area: "Network" | "Controllers" | "Axes" | "Actuators & Safety" | "Camera" | "Vision";
  label: string;
  value: string | number;
  isPending: boolean;
  onChange: (cfg: MachineConfigData, val: string) => void;
}

export const SettingsScreen: React.FC = () => {
  const {
    config,
    role,
    twinRenderer,
    setTwinRenderer,
    refreshConfig,
    pushFeedback,
    apiCall,
  } = useHmi();

  const isEngineer = role === "ENGINEER";
  const [tab, setTab] = useState<SettingsTab>("calibration");
  const [draft, setDraft] = useState<MachineConfigData | null>(null);
  const [backups, setBackups] = useState<BackupInfo[]>([]);
  const [showAllBackups, setShowAllBackups] = useState(false);
  const [confirmRestore, setConfirmRestore] = useState<BackupInfo | null>(null);
  const [openArea, setOpenArea] = useState<Record<string, boolean>>({});

  useEffect(() => {
    if (config) setDraft(structuredClone(config));
  }, [config]);

  useEffect(() => {
    if (!isEngineer && tab === "setup") {
      setTab("calibration");
    }
  }, [isEngineer, tab]);

  const loadBackups = async () => {
    try {
      const res = await apiCall<{ backups: BackupInfo[] }>("/config/backups", { silent: true });
      setBackups(res.backups);
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    loadBackups();
  }, []);

  const isDirty = useMemo(() => {
    if (!config || !draft) return false;
    return JSON.stringify(config) !== JSON.stringify(draft);
  }, [config, draft]);

  const patchDraft = (mutate: (next: MachineConfigData) => void) => {
    if (!draft) return;
    const next = structuredClone(draft);
    mutate(next);
    setDraft(next);
  };

  const saveConfig = async () => {
    if (!draft) return;
    try {
      const res = await apiCall<{ backup: string }>("/config", { method: "PUT", body: draft });
      await refreshConfig();
      await loadBackups();
      pushFeedback("ok", `Configuration saved (${formatBackupLabel(res.backup)})`);
    } catch {
      // handled
    }
  };

  const restoreBackup = async (name: string) => {
    try {
      await apiCall("/config/restore", { method: "POST", body: { backup_name: name } });
      await refreshConfig();
      await loadBackups();
      setConfirmRestore(null);
      pushFeedback("ok", `Restored backup (${formatBackupLabel(name)})`);
    } catch {
      setConfirmRestore(null);
    }
  };

  // Engineer-only Setup Checklist grouped by area
  const checklistEntries = useMemo<ChecklistEntry[]>(() => {
    if (!draft) return [];
    const list: ChecklistEntry[] = [];
    const isTbd = (v: unknown) => typeof v === "string" && v.includes("TBD_");

    list.push({
      area: "Network",
      label: "Tablet screen size",
      value: draft.machine.tablet_screen_size ?? "",
      isPending: isTbd(draft.machine.tablet_screen_size),
      onChange: (c, v) => {
        c.machine.tablet_screen_size = v;
      },
    });
    Object.entries(draft.network || {}).forEach(([k, val]) => {
      if (typeof val === "string" || typeof val === "number") {
        list.push({
          area: "Network",
          label: `network.${k}`,
          value: val,
          isPending: isTbd(val),
          onChange: (c, v) => {
            c.network[k] = typeof val === "number" ? Number(v) : v;
          },
        });
      }
    });

    Object.entries(draft.controllers || {}).forEach(([ctrlName, ctrlObj]) => {
      Object.entries(ctrlObj || {}).forEach(([k, val]) => {
        if (typeof val === "string" || typeof val === "number") {
          list.push({
            area: "Controllers",
            label: `${ctrlName}.${k}`,
            value: val,
            isPending: isTbd(val),
            onChange: (c, v) => {
              c.controllers[ctrlName][k] = typeof val === "number" ? Number(v) : v;
            },
          });
        }
      });
    });

    Object.entries(draft.axes).forEach(([axKey, ax]) => {
      list.push({
        area: "Axes",
        label: `${ax.label} hardware_tag`,
        value: ax.hardware_tag,
        isPending: isTbd(ax.hardware_tag),
        onChange: (c, v) => {
          c.axes[axKey].hardware_tag = v;
        },
      });
    });

    Object.entries(draft.outputs).forEach(([outKey, out]) => {
      list.push({
        area: "Actuators & Safety",
        label: `${out.label} pin_tag`,
        value: out.pin_tag,
        isPending: isTbd(out.pin_tag) || out.pin < 0,
        onChange: (c, v) => {
          c.outputs[outKey].pin_tag = v;
        },
      });
      list.push({
        area: "Actuators & Safety",
        label: `${out.label} cylinder_spec`,
        value: out.cylinder_spec,
        isPending: isTbd(out.cylinder_spec),
        onChange: (c, v) => {
          c.outputs[outKey].cylinder_spec = v;
        },
      });
    });

    Object.entries(draft.inputs).forEach(([inKey, inp]) => {
      list.push({
        area: "Actuators & Safety",
        label: `${inp.label} pin_tag`,
        value: inp.pin_tag,
        isPending: isTbd(inp.pin_tag),
        onChange: (c, v) => {
          c.inputs[inKey].pin_tag = v;
        },
      });
    });

    list.push({
      area: "Camera",
      label: "camera_model",
      value: draft.vision.camera_model,
      isPending: isTbd(draft.vision.camera_model),
      onChange: (c, v) => {
        c.vision.camera_model = v;
      },
    });
    list.push({
      area: "Camera",
      label: "stream_url",
      value: draft.vision.stream_url,
      isPending: isTbd(draft.vision.stream_url),
      onChange: (c, v) => {
        c.vision.stream_url = v;
      },
    });

    list.push({
      area: "Vision",
      label: "CAD Twin glb_file_status",
      value: draft.twin.glb_file_status,
      isPending: isTbd(draft.twin.glb_file_status),
      onChange: (c, v) => {
        c.twin.glb_file_status = v;
      },
    });

    return list;
  }, [draft]);

  const totalChecklist = checklistEntries.length;
  const filledChecklist = checklistEntries.filter((e) => !e.isPending).length;
  const pendingChecklist = totalChecklist - filledChecklist;

  const visibleBackups = showAllBackups ? backups : backups.slice(0, 5);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "var(--gap)", height: "100%", minHeight: 0 }}>
      {/* Settings Sub-Tabs (Setup checklist tab strictly hidden for Operator!) */}
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "10px", flexShrink: 0 }}>
        <div className="btn-segmented-group">
          <button
            className={`btn-seg ${tab === "calibration" ? "active" : ""}`}
            onClick={() => setTab("calibration")}
          >
            Calibration
          </button>
          <button
            className={`btn-seg ${tab === "display" ? "active" : ""}`}
            onClick={() => setTab("display")}
          >
            Display & Access
          </button>
          <button
            className={`btn-seg ${tab === "backups" ? "active" : ""}`}
            onClick={() => setTab("backups")}
          >
            Backups
          </button>
          {isEngineer && (
            <button
              className={`btn-seg ${tab === "setup" ? "active" : ""}`}
              onClick={() => setTab("setup")}
              style={{ gap: "8px" }}
            >
              <span>Setup checklist</span>
              <span className="tag tag-warn mono" style={{ fontSize: "12px", padding: "1px 6px" }}>
                {pendingChecklist}
              </span>
            </button>
          )}
        </div>

        {isEngineer && (
          <button
            className="btn-primary btn-sm"
            disabled={!isDirty}
            onClick={saveConfig}
            style={{ minHeight: "42px", padding: "4px 16px" }}
          >
            Save changes
          </button>
        )}
      </div>

      {/* TAB 1: CALIBRATION */}
      {tab === "calibration" && (
        <Panel
          title="Motor Calibration & Travel Limits"
          locked={!isEngineer}
          right={
            !isEngineer ? (
              <span style={{ fontSize: "13px", color: "var(--text-dim)" }}>
                Read-only (unlock Engineer in top bar to edit)
              </span>
            ) : undefined
          }
          bodyClassName="flush"
          bodyStyle={{ overflowY: "auto" }}
          style={{ flex: 1, minHeight: 0 }}
        >
          <table className="hmi-table">
            <thead>
              <tr>
                <th>Motor</th>
                <th>Controller</th>
                <th>Units</th>
                <th>Resolution</th>
                <th>Max Travel</th>
                <th>Max Speed</th>
                <th>Acceleration</th>
                <th>Direction</th>
              </tr>
            </thead>
            <tbody>
              {draft &&
                Object.entries(draft.axes).map(([name, ax]) => {
                  const unit = axisUnit(ax.units);
                  const stepLabel = stepsPerUnitLabel(ax.units);
                  const speedLabel = speedUnitLabel(ax.units);
                  const dispMaxSpeed = feedToDisplay(ax.speed_limits.max_feed, ax.units);

                  return (
                    <tr key={name}>
                      <td style={{ fontWeight: 600 }}>{ax.label}</td>
                      <td className="mono" style={{ color: "var(--text-1)" }}>
                        {ax.controller.toUpperCase()} : {ax.physical_axis}
                      </td>
                      <td className="mono" style={{ color: "var(--text-1)" }}>
                        {unit}
                      </td>
                      <td>
                        <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                          <input
                            type="number"
                            disabled={!isEngineer}
                            className={`mono ${!isEngineer ? "field-locked" : ""}`}
                            value={ax.steps_per_mm}
                            onChange={(e) =>
                              patchDraft((next) => {
                                next.axes[name].steps_per_mm = Number(e.target.value);
                              })
                            }
                            style={{ width: "86px", minHeight: "38px" }}
                          />
                          <span className="mono" style={{ fontSize: "13px", color: "var(--text-dim)" }}>
                            {stepLabel}
                          </span>
                        </div>
                      </td>
                      <td>
                        <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                          <input
                            type="number"
                            disabled={!isEngineer}
                            className={`mono ${!isEngineer ? "field-locked" : ""}`}
                            value={ax.max_travel}
                            onChange={(e) =>
                              patchDraft((next) => {
                                next.axes[name].max_travel = Number(e.target.value);
                              })
                            }
                            style={{ width: "86px", minHeight: "38px" }}
                          />
                          <span className="mono" style={{ fontSize: "13px", color: "var(--text-dim)" }}>
                            {unit}
                          </span>
                        </div>
                      </td>
                      <td>
                        <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                          <input
                            type="number"
                            step={unit === "deg" ? "1" : "100"}
                            disabled={!isEngineer}
                            className={`mono ${!isEngineer ? "field-locked" : ""}`}
                            value={dispMaxSpeed}
                            onChange={(e) =>
                              patchDraft((next) => {
                                next.axes[name].speed_limits.max_feed = displayToFeed(
                                  Number(e.target.value),
                                  ax.units
                                );
                              })
                            }
                            style={{ width: "92px", minHeight: "38px" }}
                          />
                          <span className="mono" style={{ fontSize: "13px", color: "var(--text-dim)" }}>
                            {speedLabel}
                          </span>
                        </div>
                      </td>
                      <td>
                        <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                          <input
                            type="number"
                            step="any"
                            min={0}
                            disabled={!isEngineer}
                            className={`mono ${!isEngineer ? "field-locked" : ""}`}
                            value={ax.accel ?? 1000}
                            onChange={(e) =>
                              patchDraft((next) => {
                                next.axes[name].accel = Number(e.target.value);
                              })
                            }
                            title="Acceleration = deceleration in Marlin M201 / GRBL $120-$126 (units/s²). Saved values are written to the controller."
                            style={{ width: "92px", minHeight: "38px" }}
                          />
                          <span className="mono" style={{ fontSize: "13px", color: "var(--text-dim)" }}>
                            {accelUnitLabel(ax.units)}
                          </span>
                        </div>
                      </td>
                      <td
                        className="mono"
                        title="Software reference: home direction and inversion from machine.yaml. The physical G28 direction is set in the controller firmware."
                        style={{ color: "var(--text-1)", whiteSpace: "nowrap" }}
                      >
                        {ax.home_dir > 0 ? "Max (+)" : "Min (−)"}
                        {ax.invert ? <span className="tag" style={{ marginLeft: "6px" }}>INV</span> : null}
                      </td>
                    </tr>
                  );
                })}
            </tbody>
          </table>
        </Panel>
      )}

      {/* TAB 2: DISPLAY & ACCESS */}
      {tab === "display" && (
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "var(--gap)" }}>
          <Panel title="Operator Display Preferences" bodyStyle={{ display: "flex", flexDirection: "column", gap: "14px" }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "12px" }}>
              <div>
                <div style={{ fontWeight: 600 }}>Default Overview View Preference</div>
                <div style={{ fontSize: "14px", color: "var(--text-dim)" }}>
                  Live switching is on the Overview screen
                </div>
              </div>
              <div className="btn-segmented-group">
                <button
                  className={`btn-seg ${twinRenderer === "3d" ? "active" : ""}`}
                  onClick={() => setTwinRenderer("3d")}
                >
                  3D Default
                </button>
                <button
                  className={`btn-seg ${twinRenderer === "2d" ? "active" : ""}`}
                  onClick={() => setTwinRenderer("2d")}
                >
                  2D Default
                </button>
              </div>
            </div>

            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", paddingTop: "8px", borderTop: "1px solid var(--border)" }}>
              <div>
                <div style={{ fontWeight: 600 }}>Active Access Level</div>
                <div style={{ fontSize: "14px", color: "var(--text-dim)" }}>
                  Use the lock button in the top bar to switch between Operator and Engineer
                </div>
              </div>
              <span className={`tag ${isEngineer ? "tag-info" : ""}`}>
                {isEngineer ? "ENGINEER" : "OPERATOR"}
              </span>
            </div>
          </Panel>

          <Panel
            title="Production Yield Thresholds"
            locked={!isEngineer}
            bodyStyle={{ display: "flex", flexDirection: "column", gap: "12px" }}
          >
            {draft && (
              <>
                <label style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                  <span>Warning yield threshold (%)</span>
                  <input
                    type="number"
                    min={0}
                    max={100}
                    disabled={!isEngineer}
                    className={`mono ${!isEngineer ? "field-locked" : ""}`}
                    value={draft.machine.yield_warn_pct ?? 90}
                    onChange={(e) =>
                      patchDraft((next) => {
                        next.machine.yield_warn_pct = Number(e.target.value);
                      })
                    }
                    style={{ width: "90px", minHeight: "38px" }}
                  />
                </label>
                <label style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                  <span>Alarm yield threshold (%)</span>
                  <input
                    type="number"
                    min={0}
                    max={100}
                    disabled={!isEngineer}
                    className={`mono ${!isEngineer ? "field-locked" : ""}`}
                    value={draft.machine.yield_alarm_pct ?? 75}
                    onChange={(e) =>
                      patchDraft((next) => {
                        next.machine.yield_alarm_pct = Number(e.target.value);
                      })
                    }
                    style={{ width: "90px", minHeight: "38px" }}
                  />
                </label>
              </>
            )}
          </Panel>
        </div>
      )}

      {/* TAB 3: BACKUPS */}
      {tab === "backups" && (
        <Panel
          title={`Configuration Backups (${backups.length})`}
          locked={!isEngineer}
          right={
            backups.length > 5 ? (
              <button className="btn-sm" onClick={() => setShowAllBackups(!showAllBackups)}>
                {showAllBackups ? "Show latest 5" : `Show all (${backups.length})`}
              </button>
            ) : undefined
          }
          bodyClassName="flush"
          bodyStyle={{ overflowY: "auto" }}
          style={{ flex: 1, minHeight: 0 }}
        >
          <table className="hmi-table">
            <thead>
              <tr>
                <th>Backup Snapshot</th>
                <th style={{ width: "110px" }}>Size</th>
                <th style={{ width: "130px" }}>Action</th>
              </tr>
            </thead>
            <tbody>
              {visibleBackups.map((b) => (
                <tr key={b.name}>
                  <td style={{ fontWeight: 600 }}>{formatBackupLabel(b.name)}</td>
                  <td className="mono" style={{ color: "var(--text-1)" }}>
                    {(b.size_bytes / 1024).toFixed(1)} KB
                  </td>
                  <td>
                    <button
                      className="btn-sm"
                      disabled={!isEngineer}
                      onClick={() => setConfirmRestore(b)}
                      style={{ minHeight: "38px" }}
                    >
                      Restore
                    </button>
                  </td>
                </tr>
              ))}
              {visibleBackups.length === 0 && (
                <tr>
                  <td colSpan={3} style={{ color: "var(--text-dim)" }}>
                    No configuration backups recorded yet.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </Panel>
      )}

      {/* TAB 4: ENGINEER-ONLY SETUP CHECKLIST (collapsed groups by default) */}
      {tab === "setup" && isEngineer && draft && (
        <Panel
          title="Hardware Setup Checklist (Engineer Only)"
          right={
            <span className="mono" style={{ fontSize: "13px" }}>
              {filledChecklist} of {totalChecklist} filled
            </span>
          }
          bodyStyle={{ display: "flex", flexDirection: "column", gap: "10px", overflowY: "auto" }}
          style={{ flex: 1, minHeight: 0 }}
        >
          <div className="bar-track" style={{ height: "10px", flexShrink: 0 }}>
            <div
              className="bar-fill active"
              style={{ width: `${totalChecklist > 0 ? (filledChecklist / totalChecklist) * 100 : 100}%` }}
            />
          </div>

          {(["Network", "Controllers", "Axes", "Actuators & Safety", "Camera", "Vision"] as const).map((area) => {
            const items = checklistEntries.filter((e) => e.area === area);
            if (items.length === 0) return null;
            const areaFilled = items.filter((i) => !i.isPending).length;
            const isOpen = Boolean(openArea[area]);

            return (
              <div key={area} style={{ border: "1px solid var(--border)", borderRadius: "var(--radius-panel)" }}>
                <button
                  onClick={() => setOpenArea((p) => ({ ...p, [area]: !isOpen }))}
                  style={{
                    width: "100%",
                    justifyContent: "space-between",
                    minHeight: "48px",
                    background: "var(--bg-2)",
                    border: "none",
                    borderRadius: 0,
                  }}
                >
                  <span>{area}</span>
                  <span className="mono" style={{ fontSize: "14px", color: areaFilled < items.length ? "var(--warn)" : "var(--ok)" }}>
                    {areaFilled} / {items.length} filled {isOpen ? "[-]" : "[+]"}
                  </span>
                </button>

                {isOpen && (
                  <div style={{ padding: "10px", display: "grid", gridTemplateColumns: "1fr 1fr", gap: "8px", background: "var(--bg-1)" }}>
                    {items.map((item) => (
                      <label
                        key={`${item.area}-${item.label}`}
                        style={{ display: "flex", flexDirection: "column", gap: "3px", fontSize: "14px" }}
                      >
                        <span style={{ color: item.isPending ? "var(--warn)" : "var(--text-1)" }}>
                          {item.label}
                        </span>
                        <input
                          value={String(item.value)}
                          onChange={(e) => patchDraft((next) => item.onChange(next, e.target.value))}
                          className="mono"
                          style={{ minHeight: "38px", fontSize: "14px" }}
                        />
                      </label>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </Panel>
      )}

      {/* Restore Confirmation Modal */}
      {confirmRestore && (
        <div
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(10, 13, 17, 0.85)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            zIndex: 950,
          }}
        >
          <Panel
            title="Confirm Configuration Restore"
            style={{ width: "430px", maxWidth: "92vw" }}
            bodyStyle={{ display: "flex", flexDirection: "column", gap: "14px" }}
          >
            <div style={{ fontSize: "16px" }}>
              Restore machine configuration from snapshot{" "}
              <strong>{formatBackupLabel(confirmRestore.name)}</strong>? Current unsaved changes will be overwritten.
            </div>
            <div style={{ display: "flex", gap: "8px", justifyContent: "flex-end" }}>
              <button onClick={() => setConfirmRestore(null)}>Cancel</button>
              <button className="btn-primary" onClick={() => restoreBackup(confirmRestore.name)}>
                Confirm restore
              </button>
            </div>
          </Panel>
        </div>
      )}
    </div>
  );
};
