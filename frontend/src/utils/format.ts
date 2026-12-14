/**
 * Shared formatting, unit conversion, and semantic display helpers.
 * All timestamps follow the local Indian 24-hour standard: "02 Dec 2026, 13:45:40".
 */

const MONTHS_SHORT = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

export function formatDateTime(input: number | string | Date | null | undefined, withSeconds = true): string {
  if (input === null || input === undefined || input === "") return "—";
  let d: Date;
  if (input instanceof Date) {
    d = input;
  } else if (typeof input === "number") {
    d = new Date(input > 1e11 ? input : input * 1000);
  } else {
    d = new Date(input);
  }
  if (Number.isNaN(d.getTime())) return String(input);

  const dd = String(d.getDate()).padStart(2, "0");
  const mon = MONTHS_SHORT[d.getMonth()];
  const yyyy = d.getFullYear();
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const ss = String(d.getSeconds()).padStart(2, "0");
  return withSeconds ? `${dd} ${mon} ${yyyy}, ${hh}:${mm}:${ss}` : `${dd} ${mon} ${yyyy}, ${hh}:${mm}`;
}

export function formatBackupLabel(filename: string): string {
  const m = filename.match(/^machine_(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z(?:_(.+))?\.yaml$/);
  if (!m) return filename;
  const [, yr, mo, dy, hr, mn, sc, rawReason] = m;
  const utcMs = Date.UTC(Number(yr), Number(mo) - 1, Number(dy), Number(hr), Number(mn), Number(sc));
  const datePart = formatDateTime(new Date(utcMs), false);
  const reasonMap: Record<string, string> = {
    pre_save: "before save",
    pre_restore: "before restore",
    manual: "manual snapshot",
  };
  const reason = rawReason ? reasonMap[rawReason] || rawReason.replace(/_/g, " ") : "snapshot";
  return `${datePart}, ${reason}`;
}

export function isRotaryAxis(units?: string): boolean {
  return (units || "mm").toLowerCase().startsWith("deg");
}

export function axisUnit(units?: string): "deg" | "mm" {
  return isRotaryAxis(units) ? "deg" : "mm";
}

export function stepsPerUnitLabel(units?: string): string {
  return isRotaryAxis(units) ? "Steps/deg" : "Steps/mm";
}

export function speedUnitLabel(units?: string): string {
  return isRotaryAxis(units) ? "deg/s" : "mm/min";
}

export function accelUnitLabel(units?: string): string {
  return isRotaryAxis(units) ? "deg/s²" : "mm/s²";
}

/**
 * Firmware/config stores feeds in units/min (mm/min or deg/min).
 * Convert rotary feeds to deg/s for operator & calibration clarity.
 */
export function feedToDisplay(rawFeed: number, units?: string): number {
  if (!Number.isFinite(rawFeed)) return 0;
  return isRotaryAxis(units) ? Math.round((rawFeed / 60) * 10) / 10 : Math.round(rawFeed);
}

export function displayToFeed(displayVal: number, units?: string): number {
  if (!Number.isFinite(displayVal)) return 0;
  return isRotaryAxis(units) ? Math.round(displayVal * 60) : Math.round(displayVal);
}

export function formatSpeedWithUnit(rawFeed: number, units?: string): string {
  const val = feedToDisplay(rawFeed, units);
  return `${val} ${speedUnitLabel(units)}`;
}

export function yieldColorToken(
  yieldPct: number | null,
  total: number,
  warnPct = 90,
  alarmPct = 75
): string {
  if (total <= 0 || yieldPct === null || !Number.isFinite(yieldPct)) return "var(--text-0)";
  if (yieldPct >= warnPct) return "var(--ok)";
  if (yieldPct >= alarmPct) return "var(--warn)";
  return "var(--alarm)";
}

const CHECK_NAME_MAP: Record<string, string> = {
  presence: "Presence",
  engagement: "Crown engagement",
  orientation: "Angular uniformity",
};

export function checkDisplayName(rawName: string): string {
  return CHECK_NAME_MAP[rawName] || rawName.replace(/_/g, " ");
}

let _softWebglCached: boolean | null = null;

/** Detect CPU/software WebGL (e.g. SwiftShader/llvmpipe on embedded ARM boards). */
export function isSoftwareWebGL(): boolean {
  if (_softWebglCached !== null) return _softWebglCached;
  try {
    const c = document.createElement("canvas");
    const gl =
      (c.getContext("webgl2", { failIfMajorPerformanceCaveat: true }) as WebGL2RenderingContext | null) ||
      (c.getContext("webgl", { failIfMajorPerformanceCaveat: true }) as WebGLRenderingContext | null);
    if (!gl) {
      _softWebglCached = true;
      return true;
    }
    const dbg = gl.getExtension("WEBGL_debug_renderer_info");
    const renderer = dbg ? String(gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) || "") : "";
    gl.getExtension("WEBGL_lose_context")?.loseContext();
    _softWebglCached = /swiftshader|llvmpipe|software|microsoft basic/i.test(renderer);
  } catch {
    _softWebglCached = true;
  }
  return _softWebglCached;
}

export function routingWord(verdict: string | null | undefined): "ACCEPT" | "REJECT" | "—" {
  if (verdict === "PASS") return "ACCEPT";
  if (verdict === "FAIL") return "REJECT";
  return "—";
}
