import { errorReport, makeWindow, okReport, unavailableReport } from "./report.js";

// AI-credits cache -> usage-limits provider report (pure: no herdr imports,
// so selftest.mjs can assert the parse under plain node).
//
// Input is the collector cache written by `mise run credits:collect`
// (schemas/credits_cache.schema.json: {schema: "credits-cache/v1",
// generated_at, sources[]}) or the `tasks/credits/statusline --json` result
// echoing the same sources ({segments, sources, generated_at, ...}).
// Both shapes are accepted; anything else is an error report, never a guess.
//
// Only percent-computable sources become windows: unit "%" directly, or
// value/cap when a cap exists. Uncapped balances (USD remaining, CCU) and
// failed probes never become fake bars; they are carried on report.credits
// (errors/skipped labels) and surfaced as a one-line group notice in
// lib/view.js + ui/card.js. Burn-down comes from the shared samples
// mechanism in lib/format.js (freshness ceiling MAX_SAMPLE_AGE_S): credits
// windows have no resetsAt/durationSec, so samples are the only rate source.
export const CREDITS_SOURCE = "credits cache";
export const CREDITS_CACHE_SCHEMA = "credits-cache/v1";

const clampPercent = (value) => Math.min(100, Math.max(0, Math.round(value)));

// Epoch seconds for an ISO string or a YYYYmmddTHHMMSS.NNNNNNNNN±HHMM stamp
// (the cache's generated_at); null when neither parses. Mirrors the
// credits-stats mod's parseStampMs, in the samples' own unit (seconds).
export function parseStampS(value) {
  if (typeof value !== "string") return null;
  const direct = Date.parse(value);
  if (!Number.isNaN(direct)) return Math.floor(direct / 1000);
  const m = value.match(/^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})\.\d{9}(Z|[+-]\d{4})$/);
  if (!m) return null;
  const [, y, mo, d, h, mi, s, zone] = m;
  const base = Date.UTC(Number(y), Number(mo) - 1, Number(d), Number(h), Number(mi), Number(s));
  if (zone === "Z") return Math.floor(base / 1000);
  const sign = zone.startsWith("-") ? -1 : 1;
  const offsetMin = sign * (Number(zone.slice(1, 3)) * 60 + Number(zone.slice(3, 5)));
  return Math.floor((base - offsetMin * 60000) / 1000);
}

export function creditsPercent(source) {
  const value = Number(source?.value);
  if (source?.value == null || !Number.isFinite(value)) return null;
  if (source.unit === "%") return clampPercent(value);
  const cap = Number(source?.cap);
  if (source?.cap != null && Number.isFinite(cap) && cap > 0)
    return clampPercent((value / cap) * 100);
  return null;
}

const labelOf = (source) =>
  typeof source?.label === "string" && source.label
    ? source.label
    : typeof source?.id === "string" && source.id
      ? source.id
      : "?";

export function creditsWindows(sources) {
  const windows = [];
  const errors = [];
  const skipped = [];
  for (const source of Array.isArray(sources) ? sources : []) {
    if (!source || typeof source !== "object") continue;
    const label = labelOf(source);
    if (source.value == null || typeof source.error === "string") {
      errors.push(label);
      continue;
    }
    const percent = creditsPercent(source);
    if (percent == null) {
      skipped.push(label);
      continue;
    }
    windows.push(
      makeWindow({
        id: typeof source.id === "string" && source.id ? source.id : label,
        short: label,
        long: label,
        percent,
        resetsAt: null,
        durationSec: null,
      }),
    );
  }
  return { windows, errors, skipped };
}

export function parseCreditsCache(text, now) {
  let parsed;
  try {
    parsed = JSON.parse(String(text ?? ""));
  } catch {
    return errorReport(
      CREDITS_SOURCE,
      "Credits cache unreadable (run mise run credits:collect)",
      now,
    );
  }
  const isCache = parsed?.schema === CREDITS_CACHE_SCHEMA;
  const isStatusline = Array.isArray(parsed?.segments);
  if ((!isCache && !isStatusline) || !Array.isArray(parsed?.sources)) {
    return errorReport(
      CREDITS_SOURCE,
      "Credits cache has no sources (run mise run credits:collect)",
      now,
    );
  }
  const { windows, errors, skipped } = creditsWindows(parsed.sources);
  const credits = {
    generatedAt: typeof parsed.generated_at === "string" ? parsed.generated_at : null,
    generatedAtS: parseStampS(parsed.generated_at),
    errors,
    skipped,
  };
  if (windows.length === 0) {
    const message = errors.length
      ? `credits unreadable: ${errors.join(", ")}`
      : "no capped credit sources in cache";
    return { ...unavailableReport(CREDITS_SOURCE, message, now), credits };
  }
  // observedAt is the read time (now): samples are stamped from it, which is
  // what the burn-down freshness ceiling measures. The cache's own age rides
  // along in credits.generatedAtS for the stale-cache notice.
  return { ...okReport(CREDITS_SOURCE, now, windows), credits };
}
