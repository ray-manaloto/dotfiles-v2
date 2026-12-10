// Pure formatter for the AI-credits cache (docs/credits-statusline.md).
// Mirrors tasks/py/credits_statusline.py segment rules so every harness
// shows identical text: `label $value/$cap`, `~` prefix on stale rows, `!`
// on failed probes, and a `(~Nm)` age suffix once the cache is >15m old.
// No imports, no I/O: the TUI part feeds it parsed cache JSON.

export interface CreditsSource {
  id?: string;
  label?: string;
  value?: number | null;
  cap?: number | null;
  unit?: string;
  stale?: boolean;
}

export interface CreditsCache {
  schema?: string;
  generated_at?: string;
  sources?: CreditsSource[];
}

const STALE_AGE_SUFFIX_S = 15 * 60;

function fmtUsd(value: number): string {
  const text = value.toFixed(2).replace(/\.?0+$/, "");
  const grouped = Number(text).toLocaleString("en-US", {
    maximumFractionDigits: 2,
  });
  return `$${grouped}`;
}

function fmtNumber(value: number): string {
  return Number.isInteger(value) ? value.toLocaleString("en-US") : String(value);
}

function formatValue(source: CreditsSource): string {
  if (typeof source.value !== "number") return "!";
  const cap = typeof source.cap === "number" && source.cap > 0 ? source.cap : null;
  switch (source.unit) {
    case "USD":
      return cap === null ? fmtUsd(source.value) : `${fmtUsd(source.value)}/${fmtUsd(cap)}`;
    case "%":
      return `${fmtNumber(source.value)}%`;
    case "CCU":
      return `${fmtNumber(source.value)}CCU`;
    default: {
      const unit = source.unit ? ` ${source.unit}` : "";
      const text = `${fmtNumber(source.value)}${unit}`;
      return cap === null ? text : `${text}/${fmtNumber(cap)}`;
    }
  }
}

export function segmentFor(source: CreditsSource): string {
  const label = source.label ?? source.id ?? "?";
  const prefix = source.stale ? "~" : "";
  return `${prefix}${label} ${formatValue(source)}`;
}

// Epoch seconds for a YYYYmmddTHHMMSS.NNNNNNNNN±HHMM stamp, or null.
export function parseGeneratedAt(value: unknown): number | null {
  if (typeof value !== "string") return null;
  const match = value.match(/^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})\.\d{9}(Z|[+-]\d{4})$/);
  if (!match) return null;
  const [, y, mo, d, h, mi, s, zone] = match;
  const base = Date.UTC(Number(y), Number(mo) - 1, Number(d), Number(h), Number(mi), Number(s));
  if (zone === "Z") return base / 1000;
  const sign = zone.startsWith("-") ? -1 : 1;
  const offsetMin = sign * (Number(zone.slice(1, 3)) * 60 + Number(zone.slice(3, 5)));
  return (base - offsetMin * 60000) / 1000;
}

export function formatCredits(cache: CreditsCache | null | undefined, nowEpochS: number): string {
  if (!cache || cache.schema !== "credits-cache/v1" || !Array.isArray(cache.sources)) {
    return "";
  }
  const segments = cache.sources.filter((s) => s !== null && typeof s === "object").map(segmentFor);
  if (segments.length === 0) return "";
  let line = segments.join(" · ");
  const generated = parseGeneratedAt(cache.generated_at);
  if (generated !== null) {
    const ageS = Math.floor(nowEpochS - generated);
    if (ageS > STALE_AGE_SUFFIX_S) {
      line = `${line} (~${Math.floor(ageS / 60)}m)`;
    }
  }
  return line;
}
