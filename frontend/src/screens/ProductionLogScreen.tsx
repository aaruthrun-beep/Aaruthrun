import React, { useCallback, useEffect, useState } from "react";
import { Panel } from "../components/Panel";
import { useHmi, VisionCheck } from "../store/hmiStore";
import {
  checkDisplayName,
  formatDateTime,
  routingWord,
  yieldColorToken,
} from "../utils/format";

interface ProdRecord {
  id: number;
  ts: number;
  mode?: string;
  cycle: number;
  verdict: string;
  cycle_time_s: number;
  checks: VisionCheck[];
  image_path: string | null;
}

export const ProductionLogScreen: React.FC = () => {
  const { telemetry, role, pushFeedback, apiCall } = useHmi();
  const isEngineer = role === "ENGINEER";

  const [records, setRecords] = useState<ProdRecord[]>([]);
  const [verdictFilter, setVerdictFilter] = useState<"ALL" | "PASS" | "FAIL">("ALL");
  const [dateFrom, setDateFrom] = useState<string>("");
  const [dateTo, setDateTo] = useState<string>("");
  const [selectedRecord, setSelectedRecord] = useState<ProdRecord | null>(null);
  const [confirmClearSim, setConfirmClearSim] = useState(false);

  const buildQueryString = useCallback(() => {
    const params = new URLSearchParams();
    params.set("limit", "250");
    if (verdictFilter !== "ALL") params.set("verdict", verdictFilter);
    if (dateFrom) {
      const ts = new Date(`${dateFrom}T00:00:00`).getTime() / 1000;
      if (Number.isFinite(ts)) params.set("start_ts", String(ts));
    }
    if (dateTo) {
      const ts = new Date(`${dateTo}T23:59:59`).getTime() / 1000;
      if (Number.isFinite(ts)) params.set("end_ts", String(ts));
    }
    return params.toString();
  }, [verdictFilter, dateFrom, dateTo]);

  const load = useCallback(async () => {
    try {
      const res = await apiCall<{ records: ProdRecord[] }>(`/production?${buildQueryString()}`, {
        silent: true,
      });
      setRecords(res.records);
    } catch {
      // ignore
    }
  }, [apiCall, buildQueryString]);

  useEffect(() => {
    load();
  }, [load, telemetry.counts.total]);

  const loadHistoricalCounts = async () => {
    try {
      await apiCall("/production/load-history", { method: "POST" });
      await load();
      pushFeedback("ok", "Loaded historical production summary totals");
    } catch {
      // handled
    }
  };

  const clearSimData = async () => {
    try {
      const res = await apiCall<{ deleted: number }>("/production/clear-sim", {
        method: "POST",
      });
      setConfirmClearSim(false);
      await load();
      pushFeedback("ok", `Cleared ${res.deleted} simulation production records`);
    } catch {
      setConfirmClearSim(false);
    }
  };

  const { counts, machine } = telemetry;
  const yieldVal = counts.total > 0 ? (counts.accept / counts.total) * 100 : null;
  const yieldText = yieldVal !== null ? `${yieldVal.toFixed(1)}%` : "—";
  const yieldCol = yieldColorToken(
    yieldVal,
    counts.total,
    machine.yield_warn_pct ?? 90,
    machine.yield_alarm_pct ?? 75
  );

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "var(--gap)", height: "100%", minHeight: 0 }}>
      {/* Summary & Filters Strip */}
      <Panel
        title="Production History"
        right={
          <div style={{ display: "flex", gap: "8px", alignItems: "center" }}>
            <span className="mono" style={{ fontSize: "13px", color: "var(--text-1)" }}>
              Session Total: <strong style={{ color: "var(--text-0)" }}>{counts.total}</strong> · Accept:{" "}
              <strong style={{ color: counts.accept > 0 ? "var(--ok)" : "var(--text-0)" }}>{counts.accept}</strong> · Reject:{" "}
              <strong style={{ color: counts.reject > 0 ? "var(--alarm)" : "var(--text-0)" }}>{counts.reject}</strong> · Yield:{" "}
              <strong style={{ color: yieldCol }}>{yieldText}</strong>
            </span>
          </div>
        }
        bodyStyle={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          justifyContent: "space-between",
          gap: "10px",
          padding: "8px 10px",
          overflow: "visible",
        }}
      >
        <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "10px" }}>
          <div className="btn-segmented-group">
            {(["ALL", "PASS", "FAIL"] as const).map((v) => (
              <button
                key={v}
                className={`btn-seg ${verdictFilter === v ? "active" : ""}`}
                style={{ minHeight: "38px", padding: "3px 12px", fontSize: "14px" }}
                onClick={() => setVerdictFilter(v)}
              >
                {v === "ALL" ? "All" : v}
              </button>
            ))}
          </div>

          <label style={{ display: "flex", alignItems: "center", gap: "6px", fontSize: "14px" }}>
            <span style={{ color: "var(--text-1)" }}>From</span>
            <input
              type="date"
              value={dateFrom}
              onChange={(e) => setDateFrom(e.target.value)}
              style={{ minHeight: "38px", padding: "3px 8px", fontSize: "14px" }}
            />
          </label>

          <label style={{ display: "flex", alignItems: "center", gap: "6px", fontSize: "14px" }}>
            <span style={{ color: "var(--text-1)" }}>To</span>
            <input
              type="date"
              value={dateTo}
              onChange={(e) => setDateTo(e.target.value)}
              style={{ minHeight: "38px", padding: "3px 8px", fontSize: "14px" }}
            />
          </label>
        </div>

        <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "8px" }}>
          <button className="btn-sm" onClick={loadHistoricalCounts} style={{ minHeight: "40px" }}>
            Load history totals
          </button>

          {machine.sim_mode && isEngineer && (
            !confirmClearSim ? (
              <button
                className="btn-sm"
                onClick={() => setConfirmClearSim(true)}
                style={{ minHeight: "40px" }}
              >
                Clear sim data
              </button>
            ) : (
              <div style={{ display: "flex", gap: "4px" }}>
                <button className="btn-alarm btn-sm" onClick={clearSimData} style={{ minHeight: "40px" }}>
                  Confirm clear sim
                </button>
                <button className="btn-sm" onClick={() => setConfirmClearSim(false)} style={{ minHeight: "40px" }}>
                  Cancel
                </button>
              </div>
            )
          )}

          <a href={`/production/export.csv?${buildQueryString()}`} download="production_log.csv" style={{ textDecoration: "none" }}>
            <button className="btn-primary btn-sm" style={{ minHeight: "40px", padding: "4px 14px" }}>
              Export CSV
            </button>
          </a>
        </div>
      </Panel>

      {/* Scrollable Production Table */}
      <Panel
        title={`Inspected Parts (${records.length})`}
        bodyClassName="flush"
        bodyStyle={{ overflowY: "auto" }}
        style={{ flex: 1, minHeight: 0 }}
      >
        <table className="hmi-table">
          <thead>
            <tr>
              <th style={{ width: "90px" }}>Image</th>
              <th style={{ width: "80px" }}>Cycle</th>
              <th style={{ width: "195px" }}>Date / Time</th>
              <th style={{ width: "92px" }}>Inspect</th>
              <th style={{ width: "92px" }}>Routing</th>
              <th style={{ width: "92px" }}>Time</th>
              <th>Checks (tap row for details)</th>
            </tr>
          </thead>
          <tbody>
            {records.map((rec) => (
              <tr
                key={rec.id}
                onClick={() => setSelectedRecord(rec)}
                style={{ cursor: "pointer" }}
              >
                <td>
                  {rec.image_path ? (
                    <img
                      src={rec.image_path}
                      alt={`Cycle ${rec.cycle}`}
                      style={{
                        width: "72px",
                        height: "50px",
                        objectFit: "cover",
                        borderRadius: "2px",
                        border: "1px solid var(--border)",
                        background: "var(--bg-0)",
                        display: "block",
                      }}
                    />
                  ) : (
                    <span style={{ color: "var(--text-dim)" }}>—</span>
                  )}
                </td>
                <td className="mono" style={{ fontWeight: 700 }}>
                  #{rec.cycle}
                </td>
                <td className="mono" style={{ fontSize: "14px" }}>
                  {formatDateTime(rec.ts)}
                </td>
                <td>
                  <span className={`tag ${rec.verdict === "PASS" ? "tag-ok" : "tag-alarm"}`}>
                    {rec.verdict}
                  </span>
                </td>
                <td
                  className="mono"
                  style={{
                    fontWeight: 700,
                    color: rec.verdict === "PASS" ? "var(--ok)" : "var(--alarm)",
                  }}
                >
                  {routingWord(rec.verdict)}
                </td>
                <td className="mono">{rec.cycle_time_s.toFixed(1)} s</td>
                <td className="mono" style={{ fontSize: "14px" }}>
                  <div style={{ display: "flex", flexWrap: "wrap", gap: "10px" }}>
                    {rec.checks.map((c) => (
                      <span
                        key={c.name}
                        style={{
                          color: c.pass ? "var(--text-1)" : "var(--alarm)",
                          fontWeight: c.pass ? 500 : 700,
                        }}
                      >
                        {checkDisplayName(c.name)}: {c.value}/{c.threshold}
                      </span>
                    ))}
                  </div>
                </td>
              </tr>
            ))}

            {records.length === 0 && (
              <tr>
                <td colSpan={7} style={{ color: "var(--text-dim)", textAlign: "center", padding: "24px" }}>
                  No production records match the current filter.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </Panel>

      {/* Row Detail Drawer (section 5.6) */}
      {selectedRecord && (
        <div
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(10, 13, 17, 0.8)",
            display: "flex",
            justifyContent: "flex-end",
            zIndex: 900,
          }}
          onClick={() => setSelectedRecord(null)}
        >
          <Panel
            title={`Cycle #${selectedRecord.cycle} Inspection Record`}
            right={
              <button className="btn-sm" onClick={() => setSelectedRecord(null)}>
                Close
              </button>
            }
            style={{ width: "480px", maxWidth: "95vw", height: "100%" }}
            bodyStyle={{ display: "flex", flexDirection: "column", gap: "12px" }}
          >
            <div onClick={(e) => e.stopPropagation()} style={{ display: "flex", flexDirection: "column", gap: "12px" }}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: "8px" }}>
                <span className="mono" style={{ fontSize: "15px" }}>
                  {formatDateTime(selectedRecord.ts)}
                </span>
                <div style={{ display: "flex", gap: "8px", alignItems: "center" }}>
                  <span className={`tag ${selectedRecord.verdict === "PASS" ? "tag-ok" : "tag-alarm"}`}>
                    Inspection: {selectedRecord.verdict}
                  </span>
                  <span
                    className={`tag ${selectedRecord.verdict === "PASS" ? "tag-ok" : "tag-alarm"}`}
                  >
                    Routing: {routingWord(selectedRecord.verdict)}
                  </span>
                </div>
              </div>

              {selectedRecord.image_path && (
                <img
                  src={selectedRecord.image_path}
                  alt={`Part ${selectedRecord.cycle}`}
                  style={{
                    width: "100%",
                    border: "1px solid var(--border)",
                    background: "var(--bg-0)",
                    borderRadius: "var(--radius-panel)",
                  }}
                />
              )}

              <div className="mono" style={{ fontSize: "14px", color: "var(--text-1)" }}>
                Cycle Time: <strong style={{ color: "var(--text-0)" }}>{selectedRecord.cycle_time_s.toFixed(2)} s</strong>
              </div>

              <table className="hmi-table">
                <thead>
                  <tr>
                    <th>Check</th>
                    <th>Measured</th>
                    <th>Threshold</th>
                    <th>Result</th>
                  </tr>
                </thead>
                <tbody>
                  {selectedRecord.checks.map((c) => (
                    <tr key={c.name}>
                      <td style={{ fontWeight: 600 }}>{checkDisplayName(c.name)}</td>
                      <td className="mono" style={{ color: c.pass ? "var(--text-0)" : "var(--alarm)" }}>
                        {c.value}
                      </td>
                      <td className="mono">{c.threshold}</td>
                      <td>
                        <span className={`tag ${c.pass ? "tag-ok" : "tag-alarm"}`}>
                          {c.pass ? "PASS" : "FAIL"}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Panel>
        </div>
      )}
    </div>
  );
};
