const WARN = 70;
const HOT = 90;
const PACE_MARGIN_POINTS = 10;

export function timeLeft(sec) {
  const s = Math.max(0, Math.floor(sec));
  if (s < 60) return "<1m";
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m`;
}

export function tokens(n) {
  if (n < 1000) return String(n);
  if (n < 999500) return `${Math.round(n / 1000)}k`;
  return `${(n / 1e6).toFixed(1).replace(/\.0$/, "")}M`;
}

export function level(percent) {
  if (percent >= HOT) return "hot";
  if (percent >= WARN) return "warn";
  return "ok";
}

function verdict(percent, clock) {
  if (percent > clock + PACE_MARGIN_POINTS) return "ahead";
  if (percent < clock - PACE_MARGIN_POINTS) return "under";
  return "on pace";
}

export function pace(w, now) {
  if (w.resetsAt == null || !w.durationSec) return null;
  const elapsed = Math.min(1, Math.max(0, 1 - (w.resetsAt - now) / w.durationSec));
  return { elapsed, verdict: verdict(w.percent, elapsed * 100) };
}

// Minimum span for a samples-derived rate: shorter spans overstate bursty
// usage the moment a fetch lands. Kept well below the shortest fetch
// cadence (credits provider: fetchEveryS=60 on a 60 s tick) so sub-second
// jitter between the first two fetches cannot dip dt under the span and
// silently drop the projection for that refresh; the freshness ceiling
// below plus the reset-drop tail guard the burst case instead.
const MIN_SAMPLE_SPAN_S = 30;
// Freshness ceiling for the newest sample: stale samples describe old burn,
// so past this age the whole-window pace takes over again. Samples are
// stamped in seconds (nowS / observedAt), so 120 s here is the 120000 ms
// figure expressed in the samples' own unit.
const MAX_SAMPLE_AGE_S = 120;

function rateFromSamples(samples, w, now) {
  const usable = (samples ?? []).filter(
    (s) => s && Number.isFinite(s.at) && Number.isFinite(s.percent),
  );
  if (usable.length < 2) return null;
  const last = usable[usable.length - 1];
  if (Number.isFinite(now) && now - last.at > MAX_SAMPLE_AGE_S) return null;
  if (last.resetsAt != null && w.resetsAt != null && last.resetsAt !== w.resetsAt) return null;
  // A percent drop means the window reset between samples: only the tail
  // after the last drop describes the current window.
  let start = 0;
  for (let i = 1; i < usable.length; i += 1) {
    if (usable[i].percent < usable[i - 1].percent) start = i;
  }
  const first = usable[start];
  const dt = last.at - first.at;
  const dp = last.percent - first.percent;
  if (dt < MIN_SAMPLE_SPAN_S || dp <= 0) return null;
  return dp / dt;
}

function rateFromPace(w, now) {
  if (w.resetsAt == null || !w.durationSec) return null;
  const elapsedSec = w.durationSec - (w.resetsAt - now);
  if (elapsedSec <= 0) return null;
  return w.percent / elapsedSec;
}

// Projects when a window reaches 100% at its current burn rate. The rate
// comes from in-memory samples when they describe this window (recent burn),
// else from the whole-window pace (percent used over elapsed window time).
// Returns null when there is nothing to project from (0% used, an unknown
// reset with no samples, or a window that has not started burning yet).
export function burnDown(w, now, samples = null) {
  if (!w || !Number.isFinite(w.percent)) return null;
  const percent = Math.min(100, Math.max(0, w.percent));
  if (percent <= 0) return null;
  const resetsIn = w.resetsAt != null ? Math.max(0, w.resetsAt - now) : null;
  if (percent >= 100) {
    return {
      seconds: 0,
      text: timeLeft(0),
      ratePerHour: null,
      verdict: resetsIn == null ? "no-reset" : resetsIn === 0 ? "at-reset" : "before-reset",
      resetsIn,
      source: "full",
    };
  }
  let rate = rateFromSamples(samples, w, now);
  let source = "samples";
  if (rate == null) {
    rate = rateFromPace(w, now);
    source = "pace";
  }
  if (rate == null || rate <= 0) return null;
  // Clamp to at least a second: a burst can round to 0 below 100%, and
  // burnDownText renders seconds === 0 as "already at 100%".
  const seconds = Math.max(1, Math.round((100 - percent) / rate));
  const verdict =
    resetsIn == null
      ? "no-reset"
      : seconds < resetsIn
        ? "before-reset"
        : seconds > resetsIn
          ? "after-reset"
          : "at-reset";
  return { seconds, text: timeLeft(seconds), ratePerHour: rate * 3600, verdict, resetsIn, source };
}

export function burnDownText(burn) {
  if (!burn) return null;
  if (burn.seconds === 0) return "already at 100%";
  const base = `runs out in ${burn.text} at this pace`;
  if (burn.verdict === "before-reset") return `${base} — before the reset`;
  if (burn.verdict === "after-reset") return `${base} — after the reset, so it should last`;
  if (burn.verdict === "at-reset") return `${base} — right at the reset`;
  return base;
}

export function ago(epoch, now) {
  const s = Math.max(0, now - epoch);
  if (s < 90) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} d ago`;
}
