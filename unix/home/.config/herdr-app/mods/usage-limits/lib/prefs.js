const listOf = (p, key) => [...(p?.[key] ?? [])];

export const LAYOUT_DENSITIES = ["auto", "full", "brief"];
const densityOf = (v) => (LAYOUT_DENSITIES.includes(v) ? v : "auto");

const normalize = (p) => ({
  hidden: listOf(p, "hidden"),
  hiddenWindows: listOf(p, "hiddenWindows"),
  shownWindows: listOf(p, "shownWindows"),
  showResetTime: p?.showResetTime === true,
  showBars: p?.showBars !== false,
  showCredits: p?.showCredits !== false,
  compact: p?.compact === true,
  density: densityOf(p?.density),
  sessionOnBar: listOf(p, "sessionOnBar"),
  panelHidden: listOf(p, "panelHidden"),
  folded: listOf(p, "folded"),
  spendOnBar: { ...(p?.spendOnBar ?? {}) },
});

// Precedence, per field: an explicitly saved mod preference wins, then the
// active layout's options (snake_case keys from `layoutOptions()`), then the
// mod's layout props (camelCase), then the built-in defaults. Layout options
// are therefore defaults a fresh profile picks up; once the person toggles a
// setting inside the mod, that saved choice is not fought by the layout.
export function effectivePrefs(saved, layoutPresets, layoutOptions = {}) {
  const base = normalize(layoutPresets);
  const o = layoutOptions ?? {};
  const merged = {
    ...base,
    ...(typeof o.show_bars === "boolean" ? { showBars: o.show_bars } : {}),
    ...(typeof o.show_credits === "boolean" ? { showCredits: o.show_credits } : {}),
    ...(typeof o.show_reset_time === "boolean" ? { showResetTime: o.show_reset_time } : {}),
    ...(typeof o.compact === "boolean" ? { compact: o.compact } : {}),
    ...(LAYOUT_DENSITIES.includes(o.density) ? { density: o.density } : {}),
  };
  if (saved == null) return normalize(merged);
  const savedNorm = normalize(saved);
  const has = (key) => Object.prototype.hasOwnProperty.call(saved, key);
  return {
    ...savedNorm,
    showBars: has("showBars") ? savedNorm.showBars : merged.showBars,
    showCredits: has("showCredits") ? savedNorm.showCredits : merged.showCredits,
    showResetTime: has("showResetTime") ? savedNorm.showResetTime : merged.showResetTime,
    compact: has("compact") ? savedNorm.compact : merged.compact,
    density: has("density") ? savedNorm.density : merged.density,
  };
}

const windowKey = (providerId, windowId) => `${providerId}:${windowId}`;

export function isShown(prefs, providerId, windowId, offBarByDefault = false) {
  if (prefs.hidden.includes(providerId)) return false;
  if (windowId == null) return true;
  const key = windowKey(providerId, windowId);
  return offBarByDefault
    ? (prefs.shownWindows ?? []).includes(key)
    : !prefs.hiddenWindows.includes(key);
}

const flip = (list, item) =>
  list.includes(item) ? list.filter((x) => x !== item) : [...list, item];

// Toggles return a sparse patch holding ONLY the toggled key, computed from
// the current (effective) prefs. actions.js merges the patch over the raw
// saved prefs, so untouched keys stay absent from what is persisted and
// layout options keep applying to them (see effectivePrefs precedence:
// explicitly saved > layout options > props > defaults). Returning a fully
// normalized object here would persist every key and freeze every layout
// option after the first in-mod toggle.
export function toggleProvider(prefs, providerId) {
  return { hidden: flip(normalize(prefs).hidden, providerId) };
}

export function toggleWindow(prefs, providerId, windowId, offBarByDefault = false) {
  const n = normalize(prefs);
  const key = windowKey(providerId, windowId);
  return offBarByDefault
    ? { shownWindows: flip(n.shownWindows, key) }
    : { hiddenWindows: flip(n.hiddenWindows, key) };
}

export function toggleShowResetTime(prefs) {
  return { showResetTime: !normalize(prefs).showResetTime };
}

export function toggleShowBars(prefs) {
  return { showBars: !normalize(prefs).showBars };
}

// Sparse patch like the other toggles: only showCredits is persisted, so a
// layout `show_credits` option keeps applying until the user toggles here.
export function toggleShowCredits(prefs) {
  return { showCredits: !normalize(prefs).showCredits };
}

export const isOnBar = (prefs, row) => prefs.sessionOnBar.includes(row);

export function toggleOnBar(prefs, row) {
  return { sessionOnBar: flip(normalize(prefs).sessionOnBar, row) };
}

export const inPanel = (prefs, id) => !(prefs.panelHidden ?? []).includes(id);

export function togglePanel(prefs, id) {
  return { panelHidden: flip(normalize(prefs).panelHidden, id) };
}

export const isFolded = (prefs, providerId) => (prefs.folded ?? []).includes(providerId);

export function toggleFolded(prefs, providerId) {
  return { folded: flip(normalize(prefs).folded, providerId) };
}

export function spendOnBar(prefs, providerId, byDefault) {
  const v = prefs.spendOnBar?.[providerId];
  return typeof v === "boolean" ? v : byDefault;
}

export function toggleSpendOnBar(prefs, providerId, current) {
  return { spendOnBar: { ...normalize(prefs).spendOnBar, [providerId]: !current } };
}
