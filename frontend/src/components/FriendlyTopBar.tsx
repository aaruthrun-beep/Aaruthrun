import React from "react";
import { useHmi } from "../store/hmiStore";
import { IconBell } from "./Icons";

/**
 * Friendly header: brand, plain-word connection state, alerts and unlock.
 * The classic top bar is kept in App.tsx and shows in the ?ui=classic view.
 */
export const FriendlyTopBar: React.FC = () => {
  const { telemetry, wsConnected, setScreen } = useHmi();
  const { machine, alarms } = telemetry;

  const alarmCount = (alarms || []).length;
  const unacked = (alarms || []).filter((a) => !a.ack).length;

  const linkTone = !wsConnected ? "alarm" : machine.sim_mode ? "warn" : "ok";
  const linkText = !wsConnected ? "No link to the machine" : machine.sim_mode ? "Simulation mode" : "Connected";

  return (
    <header className="fri-header">
      <div className="fri-brand">
        <div className="fri-logo">J</div>
        <div className="fri-brand-text">
          <span className="fri-brand-name">{machine.name}</span>
          <span className="fri-brand-sub">
            Program: {machine.recipe} · {linkText}
          </span>
        </div>
      </div>

      <div className="fri-header-right">
        <span className="fri-chip" title="Connection state">
          <span
            className={`fri-dot ${
              linkTone === "ok" ? "" : linkTone === "warn" ? "fri-dot-warn" : "fri-dot-alarm"
            }`}
          />
          {linkText}
        </span>

        {alarmCount > 0 && (
          <button
            className="fri-chip fri-chip-alarm"
            onClick={() => setScreen("alarms")}
            title="Open the alarm list"
          >
            <IconBell size={16} />
            {unacked > 0 ? `${unacked} new` : `${alarmCount} open`}
          </button>
        )}

        <a className="fri-chip" href="?ui=classic" title="Open the classic screen">
          Classic view
        </a>
      </div>
    </header>
  );
};
