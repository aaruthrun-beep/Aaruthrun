import React, { useEffect, useState } from "react";
import { useHmi } from "../store/hmiStore";
import { formatDateTime } from "../utils/format";
import { IconBell } from "./Icons";

const STATE_LABELS: Record<string, string> = {
  BOOT: "Starting",
  HOMING_REQUIRED: "Homing Required",
  IDLE: "Ready",
  RUNNING: "Running",
  PAUSED: "Paused",
  CYCLE_PAUSE: "Cycle Pause",
  ALARM: "Alarm",
  ESTOP: "E-Stop Active",
  MANUAL: "Manual Jog",
};

type CtrlKey = "marlin" | "grbl" | "camera";

export const TopBar: React.FC = () => {
  const { telemetry, wsConnected, setScreen } = useHmi();
  const [clockText, setClockText] = useState(() => formatDateTime(new Date()));
  const [openCtrl, setOpenCtrl] = useState<CtrlKey | null>(null);

  useEffect(() => {
    const id = window.setInterval(() => {
      setClockText(formatDateTime(new Date()));
    }, 1000);
    return () => window.clearInterval(id);
  }, []);

  const { machine, controllers, inputs, alarms } = telemetry;
  const estopActive = Boolean(inputs.estop) || machine.state === "ESTOP";
  const activeAlarms = alarms || [];
  const unackedCount = activeAlarms.filter((a) => !a.ack).length;

  const pauseTotal = machine.pause_total || 10;
  const pauseRem = Math.max(0, machine.pause_remaining || 0);
  const pausePct = Math.min(1, Math.max(0, pauseRem / Math.max(0.1, pauseTotal)));
  const ringR = 11;
  const ringC = 2 * Math.PI * ringR;

  const ctrlItems: { key: CtrlKey; label: string; status: string }[] = [
    { key: "marlin", label: "MARLIN", status: controllers.marlin },
    { key: "grbl", label: "GRBL", status: controllers.grbl },
    { key: "camera", label: "CAM", status: controllers.camera },
  ];

  const activeCtrlDetail = openCtrl ? controllers.details?.[openCtrl] : undefined;

  return (
    <header className="hmi-header-wrap">
      {machine.sim_mode && <div className="sim-edge-line" aria-label="Simulation mode active" />}

      <div className="hmi-topbar">
        {/* 1. Machine Name + Program */}
        <div className="header-group header-group-id">
          <div className="hdr-identity">
            <span className="hdr-machine" title={machine.name}>
              {machine.name}
            </span>
            <span className="hdr-program">
              Prog: <strong style={{ color: "var(--text-1)" }}>{machine.recipe}</strong>
              {!wsConnected && " · Offline"}
            </span>
          </div>
        </div>

        {/* 2. State Pill + Batch Cycle / Pause Ring + Mode + SIM */}
        <div className="header-group">
          <div className={`state-pill state-${machine.state}`} style={{ padding: "3px 10px", fontSize: "14px" }}>
            <span className="status-dot" />
            <span>{STATE_LABELS[machine.state] ?? machine.state}</span>
          </div>

          <span className="tag mono">
            CYCLE {machine.cycle}/{machine.cycle_total || 5}
          </span>

          {machine.state === "CYCLE_PAUSE" && (
            <span className="tag tag-warn mono" style={{ padding: "1px 6px", gap: "5px" }}>
              <svg width="22" height="22" viewBox="0 0 28 28" aria-label="Pause countdown">
                <circle cx="14" cy="14" r={ringR} stroke="var(--bg-0)" strokeWidth="3" fill="none" />
                <circle
                  cx="14"
                  cy="14"
                  r={ringR}
                  stroke="var(--warn)"
                  strokeWidth="3"
                  fill="none"
                  strokeDasharray={ringC}
                  strokeDashoffset={ringC * (1 - pausePct)}
                  transform="rotate(-90 14 14)"
                />
              </svg>
              <span>{Math.ceil(pauseRem)}s</span>
            </span>
          )}

          <span className="tag">
            MODE: <strong className="mono">{machine.mode}</strong>
          </span>

          {machine.sim_mode && <span className="tag tag-sim-loud">SIM</span>}
        </div>

        {/* 3. Three Labelled Controller LEDs + E-Stop + Bell + Lock + Clock */}
        <div className="header-group">
          <div className="ctrl-leds" style={{ gap: "4px" }}>
            {ctrlItems.map((c) => {
              const ok = c.status === "READY";
              return (
                <button
                  key={c.key}
                  className={`ctrl-led-btn ${ok ? "" : "ctrl-bad"}`}
                  style={{ minHeight: "30px", padding: "2px 6px", fontSize: "12px" }}
                  onClick={() => setOpenCtrl((prev) => (prev === c.key ? null : c.key))}
                  aria-expanded={openCtrl === c.key}
                >
                  <span
                    className="status-dot"
                    style={{
                      width: "7px",
                      height: "7px",
                      background: ok ? "var(--ok)" : "var(--alarm)",
                    }}
                  />
                  <span>{c.label}</span>
                </button>
              );
            })}
          </div>

          <span className={`tag ${estopActive ? "tag-estop-loud" : ""}`}>
            {estopActive ? "E-STOP TRIP" : "E-STOP OK"}
          </span>

          <button
            className={`bell-btn ${
              unackedCount > 0 ? "bell-alarm" : activeAlarms.length > 0 ? "bell-warn" : ""
            }`}
            style={{ minHeight: "30px", minWidth: "38px", padding: "2px 7px", fontSize: "13px" }}
            onClick={() => setScreen("alarms")}
            aria-label="Alarms"
          >
            <IconBell size={15} />
            <span className="mono">{activeAlarms.length}</span>
          </button>

          <span
            className="mono"
            style={{
              fontSize: "12px",
              lineHeight: 1.15,
              color: "var(--text-1)",
              textAlign: "right",
              whiteSpace: "nowrap",
            }}
          >
            {clockText.split(", ").map((part, i) => (
              <div key={i}>{part}</div>
            ))}
          </span>
        </div>
      </div>

      {/* Tooltip-free tap diagnostic strip for MARLIN / GRBL / CAM */}
      {openCtrl && (
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: "12px",
            padding: "5px 12px",
            background: "var(--bg-2)",
            borderTop: "1px solid var(--border)",
            fontSize: "14px",
          }}
        >
          <div style={{ display: "flex", alignItems: "center", gap: "16px", flexWrap: "wrap" }}>
            <strong className="mono">{openCtrl.toUpperCase()}</strong>
            <span>
              Link: <strong className="mono">{controllers[openCtrl]}</strong>
            </span>
            {openCtrl === "camera" ? (
              <>
                <span>
                  Frames: <strong className="mono">{activeCtrlDetail?.frame_count ?? 0}</strong>
                </span>
                <span>
                  Frame age:{" "}
                  <strong className="mono">
                    {activeCtrlDetail?.last_frame_age_s !== null &&
                    activeCtrlDetail?.last_frame_age_s !== undefined
                      ? `${activeCtrlDetail.last_frame_age_s} s`
                      : "—"}
                  </strong>
                </span>
              </>
            ) : (
              <>
                <span>
                  Latency:{" "}
                  <strong className="mono">
                    {activeCtrlDetail?.latency_ms !== undefined ? `${activeCtrlDetail.latency_ms} ms` : "—"}
                  </strong>
                </span>
                <span>
                  Errors: <strong className="mono">{activeCtrlDetail?.error_count ?? 0}</strong>
                </span>
                <span>
                  TX/RX:{" "}
                  <strong className="mono">
                    {activeCtrlDetail?.tx_count ?? 0}/{activeCtrlDetail?.rx_count ?? 0}
                  </strong>
                </span>
              </>
            )}
            {activeCtrlDetail?.last_error && (
              <span style={{ color: "var(--alarm)" }}>Last error: {activeCtrlDetail.last_error}</span>
            )}
          </div>
          <button className="btn-sm" onClick={() => setOpenCtrl(null)}>
            Close
          </button>
        </div>
      )}
    </header>
  );
};
