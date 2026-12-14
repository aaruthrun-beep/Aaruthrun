import React, { useRef, useState } from "react";
import { useHmi } from "../store/hmiStore";
import { IconArrowLeft, IconArrowRight, IconHome, IconPause, IconPlay, IconReset, IconStop } from "./Icons";

interface HoldButtonProps {
  label: string;
  compact: boolean;
  className: string;
  disabled: boolean;
  holdMs?: number;
  icon: React.ReactNode;
  onConfirm: () => void;
}

const HoldConfirmButton: React.FC<HoldButtonProps> = ({
  label,
  compact,
  className,
  disabled,
  holdMs = 750,
  icon,
  onConfirm,
}) => {
  const [progress, setProgress] = useState(0);
  const timerRef = useRef<number | null>(null);
  const startRef = useRef<number>(0);

  const cancel = () => {
    if (timerRef.current) {
      window.clearInterval(timerRef.current);
      timerRef.current = null;
    }
    setProgress(0);
  };

  const begin = () => {
    if (disabled) return;
    cancel();
    startRef.current = performance.now();
    timerRef.current = window.setInterval(() => {
      const pct = Math.min(100, ((performance.now() - startRef.current) / holdMs) * 100);
      setProgress(pct);
      if (pct >= 100) {
        cancel();
        onConfirm();
      }
    }, 25);
  };

  return (
    <button
      className={`action-btn ${className}`}
      disabled={disabled}
      onPointerDown={begin}
      onPointerUp={cancel}
      onPointerLeave={cancel}
      onPointerCancel={cancel}
      title={compact ? `${label} (Hold)` : undefined}
    >
      {progress > 0 && <span className="hold-progress" style={{ width: `${progress}%` }} />}
      {icon}
      {!compact && <span>{label}</span>}
      {!compact && <span className="hold-hint">Hold</span>}
    </button>
  );
};

export const ActionStrip: React.FC = () => {
  const { telemetry, apiCall, screen, railCollapsed, setRailCollapsed } = useHmi();
  const st = telemetry.machine.state;
  const [busy, setBusy] = useState(false);

  const canCollapseHere = screen === "manual" || screen === "recipe_io";
  const compact = canCollapseHere && railCollapsed;

  const runCmd = async (path: string) => {
    setBusy(true);
    try {
      await apiCall(path, { method: "POST" });
    } catch {
      // feedback handled in apiCall
    } finally {
      setBusy(false);
    }
  };

  const setCurrentPos = async () => {
    setBusy(true);
    try {
      await apiCall("/manual/set-zero", { method: "POST", body: { axis: null } });
    } catch {
      // feedback handled in apiCall
    } finally {
      setBusy(false);
    }
  };

  const anyAxisMoving = Object.values(telemetry.axes || {}).some((a) => a.state === "moving");
  const estopActive = Boolean(telemetry.inputs.estop);
  const isRunning = st === "RUNNING";
  const isPaused = st === "PAUSED";
  const isCyclePause = st === "CYCLE_PAUSE";

  // Contextual Primary Slot (item 4.2)
  let primaryLabel = "Start";
  let primaryClass = "state-btn-ok";
  let primaryIcon: React.ReactNode = <IconPlay size={22} />;
  let primaryDisabled = true;
  let primaryAction = () => runCmd("/cmd/start");
  let blockReason = "";

  if (st === "HOMING_REQUIRED") {
    primaryLabel = "Home all";
    primaryClass = "state-btn-warn";
    primaryIcon = <IconHome size={22} />;
    primaryDisabled = busy || estopActive;
    primaryAction = () => runCmd("/cmd/home");
    if (estopActive) blockReason = "Release physical E-Stop";
  } else if (st === "IDLE") {
    primaryLabel = "Start";
    primaryClass = "state-btn-ok";
    primaryIcon = <IconPlay size={22} />;
    primaryDisabled = busy || !telemetry.machine.homed || estopActive;
    primaryAction = () => runCmd("/cmd/start");
    if (!telemetry.machine.homed) blockReason = "Home axes first";
  } else if (isRunning || isCyclePause) {
    primaryLabel = "Pause";
    primaryClass = "state-btn-warn";
    primaryIcon = <IconPause size={22} />;
    primaryDisabled = busy;
    primaryAction = () => runCmd("/cmd/pause");
  } else if (isPaused) {
    primaryLabel = "Resume";
    primaryClass = "state-btn-ok";
    primaryIcon = <IconPlay size={22} />;
    primaryDisabled = busy;
    primaryAction = () => runCmd("/cmd/resume");
  } else if (st === "ESTOP") {
    blockReason = estopActive ? "E-Stop active" : "Hold Reset to clear";
  } else if (st === "ALARM") {
    blockReason = "Clear alarms, then Reset";
  } else if (st === "MANUAL") {
    blockReason = "Manual mode active";
  } else {
    blockReason = "Starting controller";
  }

  const canPauseBtn = (isRunning || isCyclePause || isPaused) && !busy;
  const pauseBtnLabel = isPaused || isCyclePause ? "Resume" : "Pause";
  const pauseBtnClass = isPaused || isCyclePause ? "state-btn-ok" : "state-btn-warn";
  const pauseBtnCmd = isPaused || isCyclePause ? "/cmd/resume" : "/cmd/pause";

  const canStop = (isRunning || isPaused || isCyclePause || anyAxisMoving) && !busy;

  const hasUnackedHalting = (telemetry.alarms || []).some((a) => a.halts_sequence && !a.ack);
  const canReset =
    (st === "ESTOP" || (st === "ALARM" && !hasUnackedHalting) || Boolean(telemetry.machine.last_error)) &&
    !estopActive &&
    !isRunning &&
    !isPaused &&
    !isCyclePause &&
    !busy;

  const canHomeBtn =
    !busy && !estopActive && !isRunning && !isPaused && !isCyclePause && st !== "ALARM" && st !== "ESTOP" && st !== "BOOT";
  const canSetZero = canHomeBtn;

  return (
    <aside className={`hmi-actions ${compact ? "collapsed" : ""}`} aria-label="Machine Controls">
      {canCollapseHere && (
        <button
          className="btn-sm"
          style={{ width: "100%", minHeight: "30px", padding: "2px 4px", fontSize: "12px" }}
          onClick={() => setRailCollapsed(!railCollapsed)}
          title={compact ? "Expand control rail" : "Collapse to icon strip"}
        >
          {compact ? <IconArrowLeft size={14} /> : <IconArrowRight size={14} />}
          {!compact && <span>Compact</span>}
        </button>
      )}

      <div className="action-primary-wrap">
        <button
          className={`action-btn action-primary ${primaryDisabled ? "" : primaryClass}`}
          disabled={primaryDisabled}
          onClick={primaryAction}
          title={primaryLabel}
        >
          {primaryIcon}
          {!compact && <span>{primaryLabel}</span>}
        </button>
        {!compact && blockReason && <div className="action-block-reason">{blockReason}</div>}
      </div>

      <button
        className="action-btn"
        disabled={!canSetZero}
        onClick={setCurrentPos}
        title="Set all axes' current position as zero (move axes to their zero marks in Jog first)"
      >
        <span className="mono" style={{ fontSize: "18px", fontWeight: 700 }}>0</span>
        {!compact && <span>Set Current Pos</span>}
      </button>

      <button
        className="action-btn"
        disabled={!canHomeBtn}
        onClick={() => runCmd("/cmd/home")}
        title="Home all axes"
      >
        <IconHome size={20} />
        {!compact && <span>Home</span>}
      </button>

      <button
        className={`action-btn ${canPauseBtn ? pauseBtnClass : ""}`}
        disabled={!canPauseBtn}
        onClick={() => runCmd(pauseBtnCmd)}
        title={pauseBtnLabel}
      >
        {isPaused || isCyclePause ? <IconPlay size={20} /> : <IconPause size={20} />}
        {!compact && <span>{pauseBtnLabel}</span>}
      </button>

      <HoldConfirmButton
        label="Stop"
        compact={compact}
        className={canStop ? "state-btn-alarm" : ""}
        disabled={!canStop}
        icon={<IconStop size={20} />}
        onConfirm={() => runCmd("/cmd/stop")}
      />

      <HoldConfirmButton
        label="Reset"
        compact={compact}
        className={canReset ? "state-btn-info" : ""}
        disabled={!canReset}
        icon={<IconReset size={20} />}
        onConfirm={() => runCmd("/cmd/reset")}
      />
    </aside>
  );
};
