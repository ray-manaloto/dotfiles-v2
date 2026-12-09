// Pure helpers: no herdr imports, so selftest.mjs can run the exact same
// snapshot shell against fixture repos under plain node, and can exercise the
// persisted view-state helpers against a fake storage object.
export function buildSnapshotScript(repos) {
  const repoLines = repos
    .map(
      (repo) => `
echo "##WT_${repo.id}"
git -C "${repo.path}" worktree list --porcelain 2>/dev/null
`,
    )
    .join("");
  // Every plan-content line is emitted prefixed with "| " so plan text can
  // never forge a "##<SECTION>" header or an "@@ <path>" plan marker when
  // main.js splits the output into sections; parsePlans strips the prefix.
  const planLines = repos
    .map(
      (repo) => `
echo "##PLAN_${repo.id}"
if [ -d "${repo.path}/.planning" ]; then
  find "${repo.path}/.planning" -maxdepth 2 -name task_plan.md -mtime -3 2>/dev/null | while IFS= read -r p; do
    echo "@@ $p"
    sed 's/^/| /' "$p" 2>/dev/null
  done
fi
`,
    )
    .join("");
  return `
echo "##AGENTS"
hc ls --json 2>/dev/null | jq -c '(.terminals // .) | map({address, agent, cwd, state, where})' 2>/dev/null
${repoLines}
echo "##LOG"
git -C "${repos[0].path}" log --oneline -12 2>/dev/null
${planLines}
`;
}

// Persisted view state (B1): tab, selected ticket id, userPaused (plus the
// activeOnly filter). The key is namespaced per mod, and every helper
// tolerates missing/throwing storage, bad JSON, and stale shapes: view
// persistence is a convenience and must never break the dashboard (the same
// posture as hft-repair-status's stored/store helpers).
export const VIEW_STATE_KEY = "pr-flow:view:v1";

export function normalizeViewState(value, validTabs) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const tabs = Array.isArray(validTabs) && validTabs.length ? validTabs : ["board"];
  return {
    tab: tabs.includes(value.tab) ? value.tab : tabs[0],
    selected: typeof value.selected === "string" && value.selected ? value.selected : null,
    userPaused: value.userPaused === true,
    activeOnly: value.activeOnly === true,
  };
}

export function loadViewState(storage, validTabs) {
  if (!storage || typeof storage.getItem !== "function") return null;
  let raw;
  try {
    raw = storage.getItem(VIEW_STATE_KEY);
  } catch {
    return null;
  }
  if (typeof raw !== "string" || !raw) return null;
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  return normalizeViewState(parsed, validTabs);
}

export function saveViewState(storage, state, validTabs) {
  if (!storage || typeof storage.setItem !== "function") return false;
  const normalized = normalizeViewState(state, validTabs);
  if (!normalized) return false;
  try {
    storage.setItem(VIEW_STATE_KEY, JSON.stringify(normalized));
    return true;
  } catch {
    return false;
  }
}
