import React, { useEffect, useRef, useState } from "react";
import { Panel } from "../components/Panel";
import { useHmi, VisionCheck } from "../store/hmiStore";
import { checkDisplayName, formatDateTime } from "../utils/format";

interface ProdRecord {
  id: number;
  ts: number;
  cycle: number;
  verdict: string;
  cycle_time_s?: number;
  image_path: string | null;
  checks?: VisionCheck[];
}

export const VisionScreen: React.FC = () => {
  const { telemetry, config, role, refreshConfig, pushFeedback, apiCall } = useHmi();
  const isEngineer = role === "ENGINEER";

  const [liveMode, setLiveMode] = useState(true);
  const [showMask, setShowMask] = useState(false);
  const [history, setHistory] = useState<ProdRecord[]>([]);
  const [selectedPart, setSelectedPart] = useState<ProdRecord | null>(null);
  const [simCollapsed, setSimCollapsed] = useState(true);
  const [previewSummary, setPreviewSummary] = useState<{
    verdict: string;
    checks: VisionCheck[];
    metrics?: Record<string, unknown>;
  } | null>(null);
  const [cal, setCal] = useState({
    cx: 320,
    cy: 240,
    r_inner: 84,
    r_outer: 119,
    ball_mode: 1,
    expected_ball_count: 7,
    ball_r_min: 3,
    ball_r_max: 26,
    hough_p2: 22,
    ball_v_min: 115,
    ball_v_max: 70,
    ball_s_max: 140,
    h_min: 0,
    h_max: 179,
    s_min: 0,
    s_max: 120,
    v_min: 0,
    v_max: 75,
    min_crown_area: 3500,
    min_presence_edges: 500,
    min_angular_uniformity: 0.72,
    consensus_frames: 3,
    min_luma: 25,
    max_luma: 235,
  });
  const [busy, setBusy] = useState(false);
  const [snapTick, setSnapTick] = useState(0);
  const [streamRetry, setStreamRetry] = useState(0);
  // Size of the real camera picture in pixels. The ROI numbers are pixels of
  // that picture, so the frame and the ROI drawing must use the same size.
  const [frameSize, setFrameSize] = useState({ w: 1280, h: 720 });

  const svgRef = useRef<SVGSVGElement | null>(null);
  const areaRef = useRef<HTMLDivElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  // Size in CSS pixels of the picture box. It always keeps the camera aspect
  // ratio, so the picture fills it exactly and nothing is stretched.
  const [viewSize, setViewSize] = useState({ w: 0, h: 0 });

  useEffect(() => {
    const el = areaRef.current;
    if (!el) return;
    const fit = () => {
      const rect = el.getBoundingClientRect();
      const availW = rect.width - 12;
      const availH = rect.height - 12;
      if (availW <= 0 || availH <= 0) return;
      const scale = Math.min(availW / frameSize.w, availH / frameSize.h);
      setViewSize({ w: Math.round(frameSize.w * scale), h: Math.round(frameSize.h * scale) });
    };
    fit();
    const ro = new ResizeObserver(fit);
    ro.observe(el);
    return () => ro.disconnect();
  }, [frameSize]);
  const [dragHandle, setDragHandle] = useState<"center" | "inner" | "outer" | null>(null);

  useEffect(() => {
    if (config?.vision) {
      setCal({
        cx: config.vision.roi.cx,
        cy: config.vision.roi.cy,
        r_inner: config.vision.roi.r_inner,
        r_outer: config.vision.roi.r_outer,
        ball_mode: config.vision.thresholds.ball_mode ?? 1,
        expected_ball_count: config.vision.thresholds.expected_ball_count ?? 7,
        ball_r_min: config.vision.thresholds.ball_r_min ?? 3,
        ball_r_max: config.vision.thresholds.ball_r_max ?? 26,
        hough_p2: config.vision.thresholds.hough_p2 ?? 22,
        ball_v_min: config.vision.thresholds.ball_v_min ?? 115,
        ball_v_max: config.vision.thresholds.ball_v_max ?? 70,
        ball_s_max: config.vision.thresholds.ball_s_max ?? 140,
        h_min: config.vision.thresholds.h_min ?? 0,
        h_max: config.vision.thresholds.h_max ?? 179,
        s_min: config.vision.thresholds.s_min ?? 0,
        s_max: config.vision.thresholds.s_max ?? 120,
        v_min: config.vision.thresholds.v_min ?? 0,
        v_max: config.vision.thresholds.v_max ?? 75,
        min_crown_area: config.vision.thresholds.min_crown_area ?? 3500,
        min_presence_edges: config.vision.thresholds.min_presence_edges ?? 500,
        min_angular_uniformity: config.vision.thresholds.min_angular_uniformity ?? 0.72,
        consensus_frames: config.vision.thresholds.consensus_frames ?? 3,
        min_luma: config.vision.thresholds.min_luma ?? 25,
        max_luma: config.vision.thresholds.max_luma ?? 235,
      });
    }
  }, [config]);

  const loadHistory = async () => {
    try {
      const res = await apiCall<{ records: ProdRecord[] }>("/production?limit=20", { silent: true });
      setHistory(res.records);
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    loadHistory();
  }, [telemetry.counts.total]);

  // Live view no longer asks for one picture at a time: it holds one MJPEG
  // response open, so the picture changes as fast as the camera sends frames.
  // The stream is raw by default. Annotating every frame costs ~40 ms on the
  // UNO Q, so the overlay is only requested for the Mask/calibration view.

  const triggerInspect = async () => {
    setBusy(true);
    try {
      setPreviewSummary(null);
      await apiCall("/vision/trigger", { method: "POST" });
      await loadHistory();
    } finally {
      setBusy(false);
    }
  };

  const applyCalibration = async (save: boolean) => {
    setBusy(true);
    try {
      const res = await apiCall<{ preview?: { verdict: string; checks: VisionCheck[]; metrics?: Record<string, unknown> } }>(
        "/vision/calibrate",
        { method: "POST", body: { ...cal, save } }
      );
      if (res.preview) setPreviewSummary(res.preview);
      if (save) await refreshConfig();
      setSnapTick((t) => t + 1);
    } finally {
      setBusy(false);
    }
  };

  const autoCenterRoi = async () => {
    setBusy(true);
    try {
      const res = await apiCall<{
        ok: boolean;
        detail?: string;
        cx: number;
        cy: number;
        detected_radius?: number;
        preview?: { verdict: string; checks: VisionCheck[]; metrics?: Record<string, unknown> };
      }>("/vision/auto-center?save=false", { method: "POST" });
      if (!res.ok) {
        pushFeedback("warn", res.detail || "No circular bearing ring detected");
        return;
      }
      setCal((c) => ({ ...c, cx: res.cx, cy: res.cy }));
      if (res.preview) setPreviewSummary(res.preview);
      setSnapTick((t) => t + 1);
      pushFeedback("ok", `ROI centered at (${res.cx}, ${res.cy})`);
    } finally {
      setBusy(false);
    }
  };

  const loadSample = async (payload: { image_name?: string; image_b64?: string; clear?: boolean }) => {
    setBusy(true);
    try {
      const res = await apiCall<{
        sample_active: boolean;
        source?: string;
        preview?: { verdict: string; checks: VisionCheck[]; metrics?: Record<string, unknown> };
      }>("/vision/sample", { method: "POST", body: payload });
      setLiveMode(true);
      setPreviewSummary(res.sample_active && res.preview ? res.preview : null);
      setSnapTick((t) => t + 1);
      if (res.sample_active) pushFeedback("ok", `Loaded sample "${res.source}" into calibrator`);
    } finally {
      setBusy(false);
    }
  };

  const handleFileUpload = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === "string") {
        loadSample({ image_b64: reader.result }).catch(() => {});
      }
    };
    reader.readAsDataURL(file);
  };

  // Drag ROI circle handles (center, inner, outer) in camera pixels for Engineer
  const handleSvgPointerMove = (e: React.PointerEvent<SVGSVGElement>) => {
    if (!dragHandle || !isEngineer || !svgRef.current) return;
    const rect = svgRef.current.getBoundingClientRect();
    const px = Math.round(Math.max(0, Math.min(frameSize.w, ((e.clientX - rect.left) / rect.width) * frameSize.w)));
    const py = Math.round(Math.max(0, Math.min(frameSize.h, ((e.clientY - rect.top) / rect.height) * frameSize.h)));
    const maxRadius = Math.round(Math.min(frameSize.w, frameSize.h) / 2);
    if (dragHandle === "center") {
      setCal((c) => ({ ...c, cx: px, cy: py }));
    } else if (dragHandle === "inner") {
      setCal((c) => ({ ...c, r_inner: Math.max(20, Math.min(c.r_outer - 8, Math.round(Math.hypot(px - c.cx, py - c.cy)))) }));
    } else if (dragHandle === "outer") {
      setCal((c) => ({ ...c, r_outer: Math.max(c.r_inner + 8, Math.min(maxRadius, Math.round(Math.hypot(px - c.cx, py - c.cy)))) }));
    }
  };

  const sampleActive = Boolean(telemetry.vision.sample_active);
  const activeMetrics = (previewSummary?.metrics ?? telemetry.vision.metrics ?? {}) as {
    roi_luma?: number;
    lighting?: string;
    consensus?: string;
  };
  const lightingBad = activeMetrics.lighting && activeMetrics.lighting !== "OK";
  const latestVerdict = previewSummary?.verdict ?? telemetry.vision.last_verdict;
  const latestChecks = previewSummary?.checks ?? telemetry.vision.checks ?? [];
  const maskParam = showMask ? "&mask=1" : "";
  // A loaded sample is a still picture: show it once, do not stream it.
  const liveStream = liveMode && !sampleActive;
  const imgSrc = liveStream
    ? showMask
      ? `/vision/mjpeg?annotated=1&mask=1&r=${streamRetry}`
      : `/vision/mjpeg?r=${streamRetry}`
    : liveMode
      ? `/vision/latest.jpg?annotated=1${maskParam}&t=${snapTick}`
      : telemetry.vision.last_image || `/vision/latest.jpg?annotated=1${maskParam}&t=${snapTick}`;

  return (
    <div style={{ display: "grid", gridTemplateColumns: "56% minmax(0, 1fr)", gap: "var(--gap)", height: "100%", minHeight: 0 }}>
      {/* Left 56%: Camera View + PASS/FAIL Banner + ROI Handles + Recent 20 */}
      <div style={{ display: "grid", gridTemplateRows: "minmax(0, 1fr) 136px", gap: "var(--gap)", minHeight: 0 }}>
        <Panel
          title={sampleActive ? "Sample Image Calibrator" : liveMode ? "Live Camera View" : "Last Inspected Frame"}
          right={
            <>
              <div className="btn-segmented-group">
                <button
                  className={`btn-seg ${liveMode && !sampleActive ? "active" : ""}`}
                  style={{ minHeight: "26px", padding: "1px 10px", fontSize: "13px" }}
                  onClick={() => {
                    if (sampleActive) loadSample({ clear: true }).catch(() => {});
                    setLiveMode(true);
                    setPreviewSummary(null);
                  }}
                >
                  Live
                </button>
                <button
                  className={`btn-seg ${!liveMode && !sampleActive ? "active" : ""}`}
                  style={{ minHeight: "26px", padding: "1px 10px", fontSize: "13px" }}
                  onClick={() => setLiveMode(false)}
                >
                  Last
                </button>
              </div>
              <button
                className={`btn-sm ${showMask ? "btn-primary" : ""}`}
                style={{ minHeight: "26px", padding: "1px 10px", fontSize: "13px" }}
                onClick={() => {
                  setShowMask((m) => !m);
                  setSnapTick((t) => t + 1);
                }}
              >
                Mask
              </button>
              <input
                ref={fileInputRef}
                type="file"
                accept="image/*"
                style={{ display: "none" }}
                onChange={handleFileUpload}
              />
              <button
                className="btn-sm"
                style={{ minHeight: "26px", padding: "1px 10px", fontSize: "13px" }}
                disabled={busy}
                onClick={() => fileInputRef.current?.click()}
              >
                Load img
              </button>
              <button className="btn-primary btn-sm" disabled={busy} onClick={triggerInspect}>
                {busy ? "Inspecting..." : "Inspect now"}
              </button>
            </>
          }
          bodyClassName="flush no-scroll"
          bodyStyle={{ display: "flex", flexDirection: "column" }}
        >
          {/* 40px Large PASS/FAIL Banner synced to latest result object */}
          <div
            style={{
              height: "40px",
              minHeight: "40px",
              padding: "0 14px",
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: "8px",
              background:
                latestVerdict === "PASS"
                  ? "var(--ok-solid)"
                  : latestVerdict === "FAIL"
                  ? "var(--alarm-solid)"
                  : "var(--bg-2)",
              color: latestVerdict ? "#ffffff" : "var(--text-1)",
              borderBottom: "1px solid var(--border)",
              fontWeight: 800,
              fontSize: "18px",
            }}
          >
            <span>
              {latestVerdict ? `RESULT: ${latestVerdict}` : "NO INSPECTION RUN YET"}
              {activeMetrics.consensus ? ` (${activeMetrics.consensus})` : ""}
            </span>
            <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
              {lightingBad && (
                <span className="tag tag-warn mono" style={{ fontSize: "12px" }}>
                  {activeMetrics.lighting} (luma {activeMetrics.roi_luma ?? "?"})
                </span>
              )}
              <span className="mono" style={{ fontSize: "14px", fontWeight: 600 }}>
                {telemetry.vision.last_ts ? formatDateTime(telemetry.vision.last_ts) : "Press Inspect now"}
              </span>
            </div>
          </div>

          <div
            ref={areaRef}
            style={{
              flex: 1,
              minHeight: 0,
              background: "var(--bg-0)",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              padding: "6px",
              overflow: "hidden",
            }}
          >
            <div
              style={{
                position: "relative",
                width: viewSize.w || undefined,
                height: viewSize.h || undefined,
                background: "var(--bg-1)",
              }}
            >
              <img
                src={imgSrc}
                alt="Inspection Camera"
                onLoad={(e) => {
                  // Use the real picture size, so the frame and the ROI drawing
                  // never stretch or shrink the picture.
                  const t = e.currentTarget;
                  if (t.naturalWidth && (t.naturalWidth !== frameSize.w || t.naturalHeight !== frameSize.h)) {
                    setFrameSize({ w: t.naturalWidth, h: t.naturalHeight });
                  }
                }}
                onError={() => {
                  // The stream can drop when the cable or the phone app stops.
                  // Ask for a fresh stream one second later instead of a dead picture.
                  if (liveStream) window.setTimeout(() => setStreamRetry((r) => r + 1), 1000);
                }}
                style={{ width: "100%", height: "100%", objectFit: "contain", display: "block" }}
              />

              {/* Engineer Interactive ROI Handle Overlay */}
              {isEngineer && (
                <svg
                  ref={svgRef}
                  viewBox={`0 0 ${frameSize.w} ${frameSize.h}`}
                  onPointerMove={handleSvgPointerMove}
                  onPointerUp={() => setDragHandle(null)}
                  onPointerLeave={() => setDragHandle(null)}
                  style={{
                    position: "absolute",
                    inset: 0,
                    width: "100%",
                    height: "100%",
                    touchAction: "none",
                  }}
                >
                  <circle cx={cal.cx} cy={cal.cy} r={cal.r_inner} fill="none" stroke="#4294F0" strokeDasharray="4 4" strokeWidth="1.5" />
                  <circle cx={cal.cx} cy={cal.cy} r={cal.r_outer} fill="none" stroke="#4294F0" strokeDasharray="4 4" strokeWidth="1.5" />
                  {/* Center drag knob */}
                  <circle
                    cx={cal.cx}
                    cy={cal.cy}
                    r="8"
                    fill="#4294F0"
                    stroke="#ffffff"
                    strokeWidth="2"
                    style={{ cursor: "move" }}
                    onPointerDown={(e) => {
                      e.currentTarget.setPointerCapture(e.pointerId);
                      setDragHandle("center");
                    }}
                  />
                  {/* Inner radius handle */}
                  <circle
                    cx={cal.cx + cal.r_inner}
                    cy={cal.cy}
                    r="7"
                    fill="#F0A818"
                    stroke="#101419"
                    strokeWidth="2"
                    style={{ cursor: "ew-resize" }}
                    onPointerDown={(e) => {
                      e.currentTarget.setPointerCapture(e.pointerId);
                      setDragHandle("inner");
                    }}
                  />
                  {/* Outer radius handle */}
                  <circle
                    cx={cal.cx}
                    cy={cal.cy - cal.r_outer}
                    r="7"
                    fill="#2EB86C"
                    stroke="#101419"
                    strokeWidth="2"
                    style={{ cursor: "ns-resize" }}
                    onPointerDown={(e) => {
                      e.currentTarget.setPointerCapture(e.pointerId);
                      setDragHandle("outer");
                    }}
                  />
                </svg>
              )}
            </div>
          </div>
        </Panel>

        {/* Recent 20 Parts Strip (96px thumbnails, dark scrollbar, no white strip) */}
        <Panel
          title="Recent 20 Parts"
          bodyStyle={{
            display: "flex",
            gap: "8px",
            overflowX: "auto",
            overflowY: "hidden",
            alignItems: "center",
            padding: "6px 10px",
            background: "var(--bg-1)",
          }}
        >
          {history.length === 0 && (
            <span style={{ color: "var(--text-dim)", fontSize: "15px" }}>No inspections recorded in this session.</span>
          )}
          {history.map((item) => (
            <button
              key={item.id}
              onClick={() => setSelectedPart(item)}
              style={{
                flexShrink: 0,
                width: "96px",
                minWidth: "96px",
                minHeight: "82px",
                padding: "3px",
                flexDirection: "column",
                gap: "3px",
                borderColor: item.verdict === "PASS" ? "var(--ok)" : "var(--alarm)",
                borderBottomWidth: "3px",
                background: "var(--bg-2)",
              }}
            >
              {item.image_path ? (
                <img
                  src={item.image_path}
                  alt={`Cycle ${item.cycle}`}
                  style={{ width: "86px", height: "54px", objectFit: "cover", display: "block" }}
                />
              ) : (
                <div style={{ width: "86px", height: "54px", background: "var(--bg-0)" }} />
              )}
              <span
                className="mono"
                style={{
                  fontSize: "12px",
                  color: item.verdict === "PASS" ? "var(--ok)" : "var(--alarm)",
                }}
              >
                #{item.cycle} {item.verdict}
              </span>
            </button>
          ))}
        </Panel>
      </div>

      {/* Right Column: Synced Checks + Calibration (locked cleanly) + Collapsed Sim Test Part */}
      <div style={{ display: "flex", flexDirection: "column", gap: "var(--gap)", minHeight: 0, overflowY: "auto" }}>
        <Panel
          title="Inspection Checks"
          right={
            latestVerdict ? (
              <span className={`tag ${latestVerdict === "PASS" ? "tag-ok" : "tag-alarm"}`}>
                {latestVerdict}
              </span>
            ) : undefined
          }
          bodyClassName="flush"
          bodyStyle={{ overflow: "visible" }}
        >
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
              {latestChecks.map((chk) => (
                <tr key={chk.name}>
                  <td style={{ fontWeight: 600 }}>{checkDisplayName(chk.name)}</td>
                  <td className="mono">{chk.value}</td>
                  <td className="mono">{chk.threshold}</td>
                  <td>
                    <span className={`tag ${chk.pass ? "tag-ok" : "tag-alarm"}`}>
                      {chk.pass ? "PASS" : "FAIL"}
                    </span>
                  </td>
                </tr>
              ))}
              {latestChecks.length === 0 && (
                <tr>
                  <td colSpan={4} style={{ color: "var(--text-dim)" }}>
                    Tap Inspect now to evaluate current frame.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </Panel>

        <Panel
          title="ROI & Threshold Calibration"
          locked={!isEngineer}
          right={
            isEngineer ? (
              <button
                className="btn-sm"
                style={{ minHeight: "26px", padding: "1px 10px", fontSize: "13px" }}
                disabled={busy}
                onClick={autoCenterRoi}
              >
                Auto-Center
              </button>
            ) : undefined
          }
          style={{ flex: "1 1 auto", minHeight: "220px" }}
          bodyStyle={{ display: "flex", flexDirection: "column", gap: "8px", overflowY: "auto" }}
        >
          {!isEngineer && (
            <div style={{ fontSize: "13px", color: "var(--text-dim)" }}>
              Read-only. Unlock Engineer access in the top bar to adjust ROI or thresholds.
            </div>
          )}

          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "6px 8px" }}>
            {(
              [
                ["min_presence_edges", "Presence min edges"],
                ["expected_ball_count", "Expected ball count"],
                ["min_crown_area", "Crown engagement min px"],
                ["min_angular_uniformity", "Angular uniformity min"],
                ["cx", "ROI center X (px)"],
                ["cy", "ROI center Y (px)"],
                ["r_inner", "ROI inner radius (px)"],
                ["r_outer", "ROI outer radius (px)"],
                ["ball_r_min", "Ball radius min (px)"],
                ["ball_r_max", "Ball radius max (px)"],
                ...(cal.ball_mode === 1
                  ? ([["ball_v_min", "Ball brightness min"], ["ball_s_max", "Ball saturation max"]] as const)
                  : []),
                ...(cal.ball_mode === 2 ? ([["ball_v_max", "Ball brightness max"]] as const) : []),
                ["h_min", "Crown hue min"],
                ["h_max", "Crown hue max (red: 168→12)"],
                ["s_min", "Crown saturation min"],
                ["s_max", "Crown saturation max"],
                ["v_min", "Crown brightness min"],
                ["v_max", "Crown brightness max"],
                ["consensus_frames", "Consensus frames"],
                ["min_luma", "ROI lighting min"],
                ["max_luma", "ROI lighting max"],
                ...(cal.ball_mode === 0 ? ([["hough_p2", "Hough sensitivity (p2)"]] as const) : []),
              ] as const
            ).map(([key, label]) => (
              <label key={key} style={{ display: "flex", flexDirection: "column", gap: "2px", fontSize: "13px" }}>
                <span style={{ color: "var(--text-1)" }}>{label}</span>
                <input
                  type="number"
                  step={key === "min_angular_uniformity" ? "0.02" : "1"}
                  disabled={!isEngineer}
                  className={`mono ${!isEngineer ? "field-locked" : ""}`}
                  value={cal[key]}
                  onChange={(e) => setCal({ ...cal, [key]: Number(e.target.value) })}
                  style={{ minHeight: "30px", padding: "2px 6px", fontSize: "14px" }}
                />
              </label>
            ))}

            <label style={{ display: "flex", flexDirection: "column", gap: "2px", fontSize: "13px", gridColumn: "span 2" }}>
              <span style={{ color: "var(--text-1)" }}>Ball detection method</span>
              <select
                disabled={!isEngineer}
                className={!isEngineer ? "field-locked" : undefined}
                value={cal.ball_mode}
                onChange={(e) => setCal({ ...cal, ball_mode: Number(e.target.value) })}
                style={{ minHeight: "32px", padding: "2px 6px", fontSize: "14px" }}
              >
                <option value={1}>Metallic crescent reflection</option>
                <option value={2}>Dark ball blobs</option>
                <option value={0}>Hough circular edges</option>
              </select>
            </label>
          </div>

          <div style={{ display: "flex", gap: "8px", paddingTop: "2px" }}>
            <button
              className="btn-sm"
              disabled={!isEngineer || busy}
              onClick={() => applyCalibration(false)}
              style={{ flex: 1, minHeight: "40px" }}
            >
              Preview
            </button>
            <button
              className="btn-sm"
              disabled={!isEngineer || busy}
              onClick={() => applyCalibration(true)}
              style={{ flex: 1, minHeight: "40px" }}
            >
              Save calibration
            </button>
          </div>
        </Panel>

        {/* Sim-only control tucked into a collapsed panel (hidden completely in MODE=real) */}
        {telemetry.machine.sim_mode && (
          <Panel
            title="Simulation Test Part"
            right={
              <button className="btn-sm" onClick={() => setSimCollapsed(!simCollapsed)}>
                {simCollapsed ? "Show" : "Hide"}
              </button>
            }
            bodyStyle={{
              display: simCollapsed ? "none" : "flex",
              flexWrap: "wrap",
              gap: "6px",
              overflow: "visible",
            }}
          >
            {(["auto", "pass", "missing_ball", "missing_spacer", "skewed_balls", "empty_bed"] as const).map(
              (m) => (
                <button
                  key={m}
                  className="btn-sm"
                  onClick={() => apiCall("/sim/vision-defect", { method: "POST", body: { mode: m } })}
                  style={{ textTransform: "capitalize" }}
                >
                  {m.replace("_", " ")}
                </button>
              )
            )}
          </Panel>
        )}
      </div>

      {/* Thumbnail Detail Drawer */}
      {selectedPart && (
        <div
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(10, 13, 17, 0.8)",
            display: "flex",
            justifyContent: "flex-end",
            zIndex: 900,
          }}
          onClick={() => setSelectedPart(null)}
        >
          <Panel
            title={`Inspection #${selectedPart.cycle} Detail`}
            right={
              <button className="btn-sm" onClick={() => setSelectedPart(null)}>
                Close
              </button>
            }
            style={{ width: "440px", maxWidth: "94vw", height: "100%" }}
            bodyStyle={{ display: "flex", flexDirection: "column", gap: "12px" }}
          >
            <div onClick={(e) => e.stopPropagation()} style={{ display: "flex", flexDirection: "column", gap: "12px" }}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                <span className="mono" style={{ fontSize: "14px", color: "var(--text-1)" }}>
                  {formatDateTime(selectedPart.ts)}
                </span>
                <span className={`tag ${selectedPart.verdict === "PASS" ? "tag-ok" : "tag-alarm"}`}>
                  {selectedPart.verdict}
                </span>
              </div>
              {selectedPart.image_path && (
                <>
                  <img
                    src={selectedPart.image_path}
                    alt={`Part ${selectedPart.cycle}`}
                    style={{ width: "100%", border: "1px solid var(--border)", background: "var(--bg-0)" }}
                  />
                  <button
                    className="btn-sm"
                    disabled={busy}
                    onClick={() => {
                      const fname = selectedPart.image_path?.split("/").pop();
                      if (fname) {
                        loadSample({ image_name: fname }).catch(() => {});
                        setSelectedPart(null);
                      }
                    }}
                  >
                    Load in Calibrator
                  </button>
                </>
              )}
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
                  {(selectedPart.checks ?? []).map((c) => (
                    <tr key={c.name}>
                      <td>{checkDisplayName(c.name)}</td>
                      <td className="mono">{c.value}</td>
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
