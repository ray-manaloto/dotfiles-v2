import { parseCreditsCache } from "../lib/credits.js";

export function parse(text, now) {
  return parseCreditsCache(text, now);
}

// The AI-credits cache provider: reads only the collector's cache file via
// helpers/credits-cache.sh (never probes CLIs or the network; the collector
// pitchfork job refreshes the cache every 10 minutes). fetchEveryS=60 keeps
// burn-down samples (lib/format.js) inside their 120 s freshness ceiling,
// where the default 300 s cadence would let them age out between fetches.
const credits = {
  id: "credits",
  name: "AI Credits",
  icon: "icons/gauge.svg",
  helper: "helpers/credits-cache.sh",
  fetchEveryS: 60,
  parse,
};

export default credits;
