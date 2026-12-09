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
  // PR state per repo: one `gh pr list` JSON line per repo. The JSON is a
  // single line (embedded newlines are escaped), so it can never forge a
  // "##<SECTION>" header. A missing gh, no remote, or no auth degrades to an
  // empty section. The trailing printf guarantees the NEXT header starts on
  // its own line even if gh's output lacks a trailing newline: a section
  // label glued to the previous output line would silently merge sections.
  const prLines = repos
    .map(
      (repo) => `
echo "##PR_${repo.id}"
(cd "${repo.path}" && GH_PROMPT_DISABLED=1 gh pr list --state all --limit 50 --json number,title,headRefName,state,isDraft 2>/dev/null)
printf '\n'
`,
    )
    .join("");
  return `
echo "##AGENTS"
hc ls --json 2>/dev/null | jq -c '(.terminals // .) | map({address, agent, cwd, state, where})' 2>/dev/null
${repoLines}
${prLines}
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

// --- Snapshot section parsers (pure: no herdr imports, so selftest.mjs can
// assert them under plain node against the exact fixture shell output). ---

export function parseSections(text, known) {
  const out = {};
  let key = null;
  for (const line of (text ?? "").split("\n")) {
    const head = line.match(/^##([A-Z_]+)$/);
    if (head && known.includes(head[1])) {
      key = head[1];
      out[key] = [];
    } else if (key) {
      out[key].push(line);
    }
  }
  for (const k of Object.keys(out)) out[k] = out[k].join("\n");
  return out;
}

export function parseWorktrees(text, repo) {
  const entries = [];
  let current = null;
  for (const line of (text ?? "").split("\n")) {
    if (line.startsWith("worktree ")) {
      current = {
        repo: repo.id,
        repoName: repo.name,
        path: line.slice(9).trim(),
        head: "",
        branch: null,
        detached: false,
      };
      entries.push(current);
    } else if (current && line.startsWith("HEAD ")) {
      current.head = line.slice(5).trim();
    } else if (current && line.startsWith("branch ")) {
      current.branch = line
        .slice(7)
        .trim()
        .replace(/^refs\/heads\//, "");
    } else if (current && line === "detached") {
      current.detached = true;
    }
  }
  return entries.map((entry) => ({
    ...entry,
    branch: entry.detached ? "(detached)" : (entry.branch ?? "(bare)"),
  }));
}

export function slugWords(value) {
  return String(value ?? "")
    .toLowerCase()
    .split(/[^a-z0-9]+/)
    .filter((word) => word.length > 2 && !/^\d+$/.test(word));
}

// PLAN_ID slug: "2026-12-08-herdr-phase-dashboard" -> "herdr-phase-dashboard".
export function planSlug(planId) {
  return String(planId ?? "")
    .replace(/^\d{4}-\d{2}-\d{2}-/, "")
    .replace(/^\d{8}-/, "");
}

const phaseLabel = (phase) =>
  phase.number != null ? `Phase ${phase.number}: ${phase.name}` : phase.name;

// Parses one task_plan.md. Two checklist dialects share this parser:
//  - classic PWF: "### Phase N: Name", "- [x] item", "**Status:** complete"
//  - PR checklist (tasks/checklist/pr template): "## PR checklist" then
//    "### Pre-work|Work|..." with items "- [ ] `ID` text — status: pending|done|n-a"
// Inline status is authoritative when present (the template's rule: the
// checkbox is display sugar, emitted as x for done/n-a); the checkbox only
// decides classic items with no inline status. Phase status comes
// from an explicit **Status:** line when present, else it is derived from
// the items (all done -> complete, some done -> in_progress, else pending).
export function parsePlanDocument(text) {
  const phases = [];
  let current = null;
  let currentPhaseLine = null;
  let awaitingCurrent = false;
  for (const line of (text ?? "").split("\n")) {
    if (/^## Current Phase\s*$/.test(line)) {
      awaitingCurrent = true;
      continue;
    }
    if (awaitingCurrent) {
      if (line.trim()) {
        currentPhaseLine = line.trim();
        awaitingCurrent = false;
      }
      continue;
    }
    const numbered = line.match(/^### Phase (\d+): (.+)$/);
    const named = numbered ? null : line.match(/^### (.+)$/);
    if (numbered || named) {
      current = {
        number: numbered ? Number(numbered[1]) : null,
        name: (numbered ? numbered[2] : named[1]).trim(),
        status: "pending",
        explicitStatus: false,
        items: [],
      };
      phases.push(current);
      continue;
    }
    if (!current) continue;
    const status = line.match(/^\*\*Status:\*\* (\w+)/);
    if (status) {
      current.status = status[1];
      current.explicitStatus = true;
      continue;
    }
    const item = line.match(/^- \[( |x|X)\] (.+)$/);
    if (item) {
      const inline = item[2].match(/\bstatus:\s*(pending|done|n-a)\b/i);
      const inlineStatus = inline ? inline[1].toLowerCase() : null;
      const checked = item[1].toLowerCase() === "x";
      current.items.push({
        done: inlineStatus ? inlineStatus === "done" || inlineStatus === "n-a" : checked,
        status: inlineStatus ?? (checked ? "done" : "pending"),
        text: item[2].trim(),
      });
    }
  }
  // A bare "###" heading with no items and no explicit status is section
  // noise, not a phase; dropping it keeps progress counts honest.
  const kept = phases.filter((phase) => phase.items.length > 0 || phase.explicitStatus);
  for (const phase of kept) {
    if (phase.explicitStatus) continue;
    const doneCount = phase.items.filter((item) => item.done).length;
    phase.status =
      phase.items.length > 0 && doneCount === phase.items.length
        ? "complete"
        : doneCount > 0
          ? "in_progress"
          : "pending";
  }
  const done = kept.reduce((sum, phase) => sum + phase.items.filter((item) => item.done).length, 0);
  const total = kept.reduce((sum, phase) => sum + phase.items.length, 0);
  const na = kept.reduce(
    (sum, phase) => sum + phase.items.filter((item) => item.status === "n-a").length,
    0,
  );
  const inProgress = kept.find((phase) => phase.status === "in_progress");
  const complete = kept.length > 0 && kept.every((phase) => phase.status === "complete");
  const firstIncomplete = kept.find((phase) => phase.status !== "complete");
  return {
    phases: kept,
    done,
    total,
    na,
    currentPhase:
      currentPhaseLine ??
      (inProgress
        ? phaseLabel(inProgress)
        : complete
          ? "complete"
          : firstIncomplete
            ? phaseLabel(firstIncomplete)
            : kept.length
              ? phaseLabel(kept[0])
              : "no phases"),
    complete,
    hasInProgress: !!inProgress,
  };
}

export function parsePlans(text, repo) {
  const plans = [];
  let current = null;
  for (const line of (text ?? "").split("\n")) {
    if (line.startsWith("@@ ")) {
      if (current) plans.push(current);
      current = { repo: repo.id, repoName: repo.name, dir: line.slice(3).trim(), lines: [] };
    } else if (current) {
      // Plan-content lines arrive prefixed "| " (snapshot.js); strip it so
      // the parsed plan text is the original again. Prefixed lines could
      // never have matched the "@@ " marker or a "##<SECTION>" header above.
      current.lines.push(line.startsWith("| ") ? line.slice(2) : line);
    }
  }
  if (current) plans.push(current);
  return plans
    .map((plan) => {
      const parsed = parsePlanDocument(plan.lines.join("\n"));
      const id = plan.dir.split("/").filter(Boolean).pop() ?? plan.dir;
      return { ...plan, id, slug: planSlug(id), ...parsed };
    })
    .filter((plan) => plan.phases.length > 0);
}

// `gh pr list --json` output for one repo. Defensive: any malformed row is
// dropped, any parse failure is an empty list (no gh / no remote / no auth
// all degrade to "no PRs known", never to a guessed PR).
export function parsePrs(text) {
  let rows;
  try {
    rows = JSON.parse(String(text ?? "").trim());
  } catch {
    return [];
  }
  if (!Array.isArray(rows)) return [];
  return rows.flatMap((row) => {
    if (!row || !Number.isInteger(row.number) || typeof row.headRefName !== "string") return [];
    return [
      {
        number: row.number,
        title: typeof row.title === "string" ? row.title : "",
        branch: row.headRefName,
        state: typeof row.state === "string" ? row.state.toUpperCase() : "UNKNOWN",
        isDraft: row.isDraft === true,
      },
    ];
  });
}

// Merge rule (same slug-overlap merge pr-flow uses for worktree<->plan):
// exact head-branch match first, then slug-word overlap between the
// ticket's plan slug/branch and the PR head branch.
export function prForTicket(ticket, prs) {
  if (!prs?.length) return null;
  if (ticket.branch) {
    const exact = prs.find((pr) => pr.branch === ticket.branch);
    if (exact) return exact;
  }
  const words = slugWords(ticket.slug ?? ticket.planId ?? ticket.branch ?? "");
  if (!words.length) return null;
  // Require a distinctive overlap (a long word, or two shared words): a
  // single generic shared word like "feat" must not claim an unrelated PR.
  return (
    prs.find((pr) => {
      const overlap = slugWords(pr.branch).filter((word) => words.includes(word));
      return overlap.length >= 2 || overlap.some((word) => word.length >= 5);
    }) ?? null
  );
}

export function phaseGroupFor(plan) {
  if (plan.complete) return "done";
  if (plan.hasInProgress) return "active";
  return "open";
}

export function phaseGroupForWorktree(worktree, agent) {
  if (worktree.branch === "main" || worktree.branch === "master")
    return agent?.state === "working" ? "active" : "idle";
  if (agent?.state === "working") return "active";
  if (agent) return "idle";
  return "open";
}

export function agentStateWord(agent) {
  if (!agent) return null;
  return agent.state ?? "live";
}
