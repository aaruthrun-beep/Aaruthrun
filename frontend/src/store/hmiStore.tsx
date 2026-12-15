import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { isSoftwareWebGL } from "../utils/format";

export type ScreenId =
  | "overview"
  | "auto"
  | "manual"
  | "vision"
  | "recipe_io"
  | "log"
  | "alarms"
  | "settings";

export type MachineStateName =
  | "BOOT"
  | "HOMING_REQUIRED"
  | "IDLE"
  | "RUNNING"
  | "PAUSED"
  | "CYCLE_PAUSE"
  | "ALARM"
  | "ESTOP"
  | "MANUAL";

export interface VisionCheck {
  name: string;
  pass: boolean;
  value: number;
  threshold: number;
  roi: { cx: number; cy: number; r_inner: number; r_outer: number };
  unit?: string;
  detail?: string;
}

export interface AlarmItem {
  id: string;
  code: string;
  level: "CRITICAL" | "ALARM" | "WARN";
  text: string;
  suggested_action: string;
  halts_sequence: boolean;
  ts: number;
  ack: boolean;
  ack_ts: number | null;
  active: boolean;
}

export interface AxisTelemetry {
  pos: number;
  state: string;
  homed: boolean;
}

export interface ControllerStatsDetail {
  name?: string;
  status: string;
  state?: string;
  latency_ms?: number;
  error_count?: number;
  tx_count?: number;
  rx_count?: number;
  last_error?: string | null;
  last_rx_age_s?: number | null;
  last_frame_age_s?: number | null;
  frame_count?: number;
  stream_url?: string;
}

export interface TelemetryState {
  t: number;
  machine: {
    name: string;
    state: MachineStateName;
    step_id: number | null;
    step_name: string;
    subsystem: string;
    completed_steps: number[];
    step_times: Record<number, number>;
    step_elapsed_s: number;
    cycle: number;
    cycle_total: number;
    pause_remaining: number;
    pause_total: number;
    mode: "AUTO" | "MANUAL";
    sim_mode: boolean;
    recipe: string;
    homed: boolean;
    last_error: string | null;
    yield_warn_pct?: number;
    yield_alarm_pct?: number;
  };
  axes: Record<string, AxisTelemetry>;
  outputs: Record<string, boolean | number>;
  inputs: Record<string, boolean>;
  controllers: {
    marlin: string;
    grbl: string;
    camera: string;
    details?: {
      marlin?: ControllerStatsDetail;
      grbl?: ControllerStatsDetail;
      camera?: ControllerStatsDetail;
    };
  };
  counts: {
    total: number;
    accept: number;
    reject: number;
    avg_cycle_time_s?: number;
    last_cycle_time_s?: number;
  };
  vision: {
    last_verdict: string | null;
    last_image: string | null;
    checks: VisionCheck[];
    last_ts?: number | null;
    debug_line?: string;
    metrics?: {
      roi_luma?: number;
      lighting?: string;
      consensus?: string;
      ball_count?: number;
      crown_area?: number;
    };
    sample_active?: boolean;
  };
  alarms: AlarmItem[];
}

export interface RecipeStep {
  id: number;
  name: string;
  subsystem: string;
  action: string;
  params: Record<string, unknown>;
  wait: string;
  timeout: number;
  on_timeout: string;
}

export interface Recipe {
  name: string;
  description: string;
  cycle_count: number;
  batch_pause_s: number;
  ball_count: number;
  steps: RecipeStep[];
}

export interface MachineConfigData {
  machine: {
    name: string;
    footprint_mm: number[];
    mode: "sim" | "real";
    active_recipe: string;
    engineer_pin: string;
    tablet_screen_size: string;
    yield_warn_pct?: number;
    yield_alarm_pct?: number;
  };
  network: Record<string, unknown>;
  controllers: Record<string, Record<string, unknown>>;
  axes: Record<
    string,
    {
      label: string;
      subsystem: string;
      controller: "marlin" | "grbl";
      physical_axis: string;
      hardware_tag: string;
      units: string;
      steps_per_mm: number;
      accel: number;
      min_travel: number;
      max_travel: number;
      home_dir: number;
      invert?: boolean;
      home_feed: number;
      speed_limits: { min_feed: number; max_feed: number };
    }
  >;
  outputs: Record<
    string,
    {
      label: string;
      subsystem: string;
      kind: "valve" | "mosfet" | "servo" | "relay" | "pwm";
      controller: string;
      pin: number;
      pin_tag: string;
      cylinder_spec: string;
      closed_angle: number;
      open_angle: number;
      travel_time_s: number;
    }
  >;
  inputs: Record<
    string,
    {
      label: string;
      kind: string;
      controller: string;
      pin_tag: string;
      active_label?: string;
      clear_label?: string;
      abnormal_when?: boolean | null;
    }
  >;
  vision: {
    camera_model: string;
    stream_url: string;
    led_output: string;
    led_settle_ms: number;
    sim_pass_probability: number;
    roi: { cx: number; cy: number; r_inner: number; r_outer: number };
    thresholds: Record<string, number>;
  };
  twin: {
    glb_url: string;
    glb_file_status: string;
    default_renderer: "3d" | "2d";
    nodes: Record<
      string,
      { glb_node: string; motion: "linear" | "rotary"; direction: number[]; scale: number; offset: number }
    >;
    actuators: Record<
      string,
      { glb_node: string; travel_distance: number; motion: "linear" | "rotary"; direction: number[] }
    >;
  };
}

export interface TbdItem {
  path: string;
  value: string;
}

const INITIAL_STATE: TelemetryState = {
  t: 0,
  machine: {
    name: "JANATICS Bearing Cell 01",
    state: "BOOT",
    step_id: null,
    step_name: "Connecting...",
    subsystem: "",
    completed_steps: [],
    step_times: {},
    step_elapsed_s: 0,
    cycle: 0,
    cycle_total: 5,
    pause_remaining: 0,
    pause_total: 0,
    mode: "AUTO",
    sim_mode: false,
    recipe: "default",
    homed: false,
    last_error: null,
    yield_warn_pct: 90,
    yield_alarm_pct: 75,
  },
  axes: {},
  outputs: {},
  inputs: {},
  controllers: { marlin: "DISCONNECTED", grbl: "DISCONNECTED", camera: "DISCONNECTED", details: {} },
  counts: { total: 0, accept: 0, reject: 0, avg_cycle_time_s: 0, last_cycle_time_s: 0 },
  vision: { last_verdict: null, last_image: null, checks: [], last_ts: null, debug_line: "", metrics: {}, sample_active: false },
  alarms: [],
};

interface HmiContextValue {
  telemetry: TelemetryState;
  wsConnected: boolean;
  screen: ScreenId;
  setScreen: (s: ScreenId) => void;
  /** One access level: the HMI has no Operator/Engineer switch and no PIN. */
  role: "ENGINEER";
  config: MachineConfigData | null;
  tbdItems: TbdItem[];
  recipe: Recipe | null;
  refreshConfig: () => Promise<void>;
  refreshRecipe: (name?: string) => Promise<void>;
  twinRenderer: "3d" | "2d";
  setTwinRenderer: (mode: "3d" | "2d") => void;
  simScrubEnabled: boolean;
  setSimScrubEnabled: (v: boolean) => void;
  simScrubProgress: number;
  setSimScrubProgress: (v: number) => void;
  railCollapsed: boolean;
  setRailCollapsed: (v: boolean) => void;
  bannerFeedback: { level: "ok" | "alarm" | "warn"; text: string } | null;
  clearFeedback: () => void;
  pushFeedback: (level: "ok" | "alarm" | "warn", text: string) => void;
  apiCall: <T = Record<string, unknown>>(
    path: string,
    opts?: { method?: string; body?: unknown; silent?: boolean }
  ) => Promise<T>;
}

const HmiContext = createContext<HmiContextValue | null>(null);

export const HmiProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [telemetry, setTelemetry] = useState<TelemetryState>(INITIAL_STATE);
  const [wsConnected, setWsConnected] = useState(false);
  const [screen, setScreen] = useState<ScreenId>("overview");
  const role = "ENGINEER" as const;
  const [config, setConfig] = useState<MachineConfigData | null>(null);
  const [tbdItems, setTbdItems] = useState<TbdItem[]>([]);
  const [recipe, setRecipe] = useState<Recipe | null>(null);
  const [twinRenderer, setTwinRendererState] = useState<"3d" | "2d">(() => {
    const saved = localStorage.getItem("hmi_twin_renderer");
    if (saved === "2d" || saved === "3d") return saved;
    return isSoftwareWebGL() ? "2d" : "3d";
  });
  const [simScrubEnabled, setSimScrubEnabled] = useState(false);
  const [simScrubProgress, setSimScrubProgress] = useState(0);
  const [railCollapsed, setRailCollapsed] = useState(false);
  const [bannerFeedback, setBannerFeedback] = useState<{
    level: "ok" | "alarm" | "warn";
    text: string;
  } | null>(null);

  const feedbackTimer = useRef<number | null>(null);

  const pushFeedback = useCallback((level: "ok" | "alarm" | "warn", text: string) => {
    setBannerFeedback({ level, text });
    if (feedbackTimer.current) window.clearTimeout(feedbackTimer.current);
    feedbackTimer.current = window.setTimeout(() => setBannerFeedback(null), 5000);
  }, []);

  const clearFeedback = useCallback(() => setBannerFeedback(null), []);

  const setTwinRenderer = useCallback((mode: "3d" | "2d") => {
    setTwinRendererState(mode);
    localStorage.setItem("hmi_twin_renderer", mode);
  }, []);

  const apiCall = useCallback(
    async <T = Record<string, unknown>>(
      path: string,
      opts?: { method?: string; body?: unknown; silent?: boolean }
    ): Promise<T> => {
      const method = (opts?.method ?? "GET").toUpperCase();
      const command = method !== "GET" && method !== "HEAD";
      const attempts = command ? 3 : 1;

      const headers: Record<string, string> = {};
      if (opts?.body !== undefined) headers["Content-Type"] = "application/json";
      if (command) {
        // One id for every try of one command. The server replays the first
        // answer, so a retry never runs the command twice.
        headers["X-Request-Id"] =
          typeof crypto !== "undefined" && "randomUUID" in crypto
            ? crypto.randomUUID()
            : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
      }

      for (let attempt = 1; ; attempt++) {
        let res: Response;
        try {
          const controller = new AbortController();
          const timer = window.setTimeout(() => controller.abort(), 6000);
          try {
            res = await fetch(path, {
              method,
              headers,
              body: opts?.body !== undefined ? JSON.stringify(opts.body) : undefined,
              signal: controller.signal,
            });
          } finally {
            window.clearTimeout(timer);
          }
        } catch (err) {
          const reason =
            (err as Error).name === "AbortError" ? "no answer (timeout)" : (err as Error).message;
          if (attempt < attempts) {
            if (!opts?.silent) {
              pushFeedback("warn", `Command not acknowledged — retry ${attempt} of ${attempts - 1} (${reason})`);
            }
            await new Promise((resolve) => window.setTimeout(resolve, 300 * attempt));
            continue;
          }
          if (!opts?.silent) pushFeedback("alarm", `Command not confirmed: ${reason}`);
          throw err instanceof Error ? err : new Error(reason);
        }

        const text = await res.text();
        let json: Record<string, unknown> = {};
        try {
          json = text ? JSON.parse(text) : {};
        } catch {
          json = { detail: text };
        }
        if (!res.ok) {
          const msg = String(json.detail ?? `Request failed (${res.status})`);
          if (!opts?.silent) pushFeedback("alarm", msg);
          throw new Error(msg);
        }
        if (attempt > 1 && !opts?.silent) {
          pushFeedback("ok", `Command acknowledged after retry ${attempt - 1}`);
        }
        return json as T;
      }
    },
    [pushFeedback]
  );

  const refreshConfig = useCallback(async () => {
    try {
      const data = await apiCall<{ config: MachineConfigData; tbd_items: TbdItem[] }>("/config", {
        silent: true,
      });
      setConfig(data.config);
      setTbdItems(data.tbd_items);
      if (!localStorage.getItem("hmi_twin_renderer") && !isSoftwareWebGL() && data.config.twin?.default_renderer) {
        setTwinRendererState(data.config.twin.default_renderer);
      }
    } catch {
      // Backend starting
    }
  }, [apiCall]);

  const refreshRecipe = useCallback(
    async (name?: string) => {
      const target = name || telemetry.machine.recipe || "default";
      try {
        const data = await apiCall<Recipe>(`/recipes/${encodeURIComponent(target)}`, { silent: true });
        setRecipe(data);
      } catch {
        // Backend starting
      }
    },
    [apiCall, telemetry.machine.recipe]
  );

  useEffect(() => {
    refreshConfig();
  }, [refreshConfig]);

  useEffect(() => {
    refreshRecipe(telemetry.machine.recipe);
  }, [telemetry.machine.recipe, refreshRecipe]);

  useEffect(() => {
    let closed = false;
    let ws: WebSocket | null = null;
    let retryTimer: number | null = null;
    let retryMs = 500;

    const connect = () => {
      if (closed) return;
      const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
      const url = `${proto}//${window.location.host}/ws`;
      ws = new WebSocket(url);
      ws.onopen = () => {
        setWsConnected(true);
        retryMs = 500;
        refreshConfig();
      };
      ws.onmessage = (ev) => {
        try {
          const msg = JSON.parse(ev.data);
          if (msg.kind === "event") return;
          setTelemetry(msg as TelemetryState);
        } catch {
          // ignore
        }
      };
      ws.onclose = () => {
        setWsConnected(false);
        if (!closed) {
          retryTimer = window.setTimeout(connect, retryMs);
          retryMs = Math.min(5000, retryMs * 1.5);
        }
      };
      ws.onerror = () => ws?.close();
    };

    connect();
    return () => {
      closed = true;
      if (retryTimer) window.clearTimeout(retryTimer);
      ws?.close();
    };
  }, [refreshConfig]);

  const contextValue = useMemo<HmiContextValue>(
    () => ({
      telemetry,
      wsConnected,
      screen,
      setScreen,
      role,
      config,
      tbdItems,
      recipe,
      refreshConfig,
      refreshRecipe,
      twinRenderer,
      setTwinRenderer,
      simScrubEnabled,
      setSimScrubEnabled,
      simScrubProgress,
      setSimScrubProgress,
      railCollapsed,
      setRailCollapsed,
      bannerFeedback,
      clearFeedback,
      pushFeedback,
      apiCall,
    }),
    [
      telemetry,
      wsConnected,
      screen,
      role,
      config,
      tbdItems,
      recipe,
      refreshConfig,
      refreshRecipe,
      twinRenderer,
      setTwinRenderer,
      simScrubEnabled,
      simScrubProgress,
      railCollapsed,
      bannerFeedback,
      clearFeedback,
      pushFeedback,
      apiCall,
    ]
  );

  return (
    <HmiContext.Provider value={contextValue}>
      {children}
    </HmiContext.Provider>
  );
};

export function useHmi(): HmiContextValue {
  const ctx = useContext(HmiContext);
  if (!ctx) throw new Error("useHmi must be used inside HmiProvider");
  return ctx;
}
