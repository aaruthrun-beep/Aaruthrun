import React, { useCallback, useEffect, useState } from "react";
import { Panel } from "../components/Panel";
import { useHmi } from "../store/hmiStore";
import { formatDateTime } from "../utils/format";

interface AlarmHistoryEntry {
  id: number;
  alarm_id: string;
  code: string;
  level: string;
  text: string;
  suggested_action: string;
  ts: number;
  ack: number;
  ack_ts: number | null;
  cleared_ts: number | null;
}

export const AlarmsScreen: React.FC = () => {
  const { telemetry, apiCall } = useHmi();
  const activeAlarms = telemetry.alarms || [];

  const [history, setHistory] = useState<AlarmHistoryEntry[]>([]);
  const [levelFilter, setLevelFilter] = useState<string>("ALL");
  const [codeQuery, setCodeQuery] = useState<string>("");

  const loadHistory = useCallback(async () => {
    const params = new URLSearchParams();
    params.set("limit", "200");
    if (levelFilter !== "ALL") params.set("level", levelFilter);
    if (codeQuery.trim()) params.set("code", codeQuery.trim());
    try {
      const res = await apiCall<{ history: AlarmHistoryEntry[] }>(
        `/alarms/history?${params.toString()}`,
        { silent: true }
      );
      setHistory(res.history);
    } catch {
      // ignore
    }
  }, [apiCall, levelFilter, codeQuery]);

  useEffect(() => {
    loadHistory();
  }, [loadHistory, activeAlarms.length]);

  return (
    <div style={{ display: "grid", gridTemplateRows: "minmax(180px, auto) minmax(0, 1fr)", gap: "var(--gap)", height: "100%", minHeight: 0 }}>
      {/* Active Alarms Panel */}
      <Panel
        title={`Active Alarms (${activeAlarms.length})`}
        bodyStyle={{ display: "flex", flexDirection: "column", gap: "8px", overflowY: "auto" }}
      >
        {activeAlarms.length === 0 ? (
          <div style={{ padding: "18px 12px", color: "var(--text-dim)", fontSize: "16px", textAlign: "center" }}>
            No active alarms
          </div>
        ) : (
          activeAlarms.map((alarm) => {
            const isWarn = alarm.level === "WARN";
            return (
              <div
                key={alarm.id}
                style={{
                  display: "grid",
                  gridTemplateColumns: "minmax(0, 1fr) auto",
                  alignItems: "center",
                  gap: "12px",
                  padding: "10px 12px",
                  background: "var(--bg-2)",
                  border: "1px solid var(--border)",
                  borderLeft: `4px solid ${isWarn ? "var(--warn)" : "var(--alarm)"}`,
                  borderRadius: "var(--radius-panel)",
                }}
              >
                <div style={{ minWidth: 0 }}>
                  <div style={{ display: "flex", alignItems: "center", gap: "10px", marginBottom: "4px" }}>
                    <span className={`tag ${isWarn ? "tag-warn" : "tag-alarm"}`}>
                      {alarm.level}
                    </span>
                    <strong className="mono" style={{ fontSize: "15px" }}>
                      {alarm.code}
                    </strong>
                    <span className="mono" style={{ fontSize: "13px", color: "var(--text-dim)" }}>
                      {formatDateTime(alarm.ts)}
                    </span>
                    {alarm.ack && <span className="tag">ACKNOWLEDGED</span>}
                  </div>
                  <div style={{ fontSize: "15px", fontWeight: 600 }}>{alarm.text}</div>
                  <div style={{ fontSize: "14px", color: "var(--text-1)", marginTop: "2px" }}>
                    Action: {alarm.suggested_action}
                  </div>
                </div>
              </div>
            );
          })
        )}
      </Panel>

      {/* Alarm History Panel */}
      <Panel
        title="Alarm History"
        right={
          <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
            <div className="btn-segmented-group">
              {["ALL", "CRITICAL", "ALARM", "WARN"].map((lv) => (
                <button
                  key={lv}
                  className={`btn-seg ${levelFilter === lv ? "active" : ""}`}
                  style={{ minHeight: "24px", padding: "1px 8px", fontSize: "12px" }}
                  onClick={() => setLevelFilter(lv)}
                >
                  {lv}
                </button>
              ))}
            </div>
            <input
              placeholder="Filter code..."
              value={codeQuery}
              onChange={(e) => setCodeQuery(e.target.value)}
              style={{ minHeight: "26px", padding: "2px 8px", fontSize: "13px", width: "140px" }}
            />
          </div>
        }
        bodyClassName="flush"
        bodyStyle={{ overflowY: "auto" }}
      >
        <table className="hmi-table">
          <thead>
            <tr>
              <th style={{ width: "185px" }}>Time</th>
              <th style={{ width: "100px" }}>Level</th>
              <th style={{ width: "180px" }}>Code</th>
              <th>Message</th>
              <th style={{ width: "185px" }}>Ack Time</th>
            </tr>
          </thead>
          <tbody>
            {history.map((row) => (
              <tr key={row.id}>
                <td className="mono" style={{ fontSize: "14px" }}>
                  {formatDateTime(row.ts)}
                </td>
                <td>
                  <span className={`tag ${row.level === "WARN" ? "tag-warn" : "tag-alarm"}`}>
                    {row.level}
                  </span>
                </td>
                <td className="mono" style={{ fontWeight: 600 }}>
                  {row.code}
                </td>
                <td>{row.text}</td>
                <td className="mono" style={{ fontSize: "14px", color: "var(--text-1)" }}>
                  {row.ack_ts ? formatDateTime(row.ack_ts) : "—"}
                </td>
              </tr>
            ))}
            {history.length === 0 && (
              <tr>
                <td colSpan={5} style={{ color: "var(--text-dim)", textAlign: "center", padding: "20px" }}>
                  No historical alarms recorded.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </Panel>
    </div>
  );
};
