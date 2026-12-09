#!/usr/bin/env node
// Dynamic verification for the pr-flow mod: builds a real fixture git repo
// (a worktree plus a .planning checklist), runs the SAME snapshot shell the
// mod runs, and asserts the sections the parser depends on. Then checks the
// render contract via `herdr-app check`, and the two interaction rules that
// silently broke an earlier mod (captured render cx, missing stable ids).
import { execFileSync } from "node:child_process";
import { cpSync, mkdtempSync, mkdirSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { readFileSync } from "node:fs";
import {
  buildSnapshotScript,
  distinctiveSlugOverlap,
  loadViewState,
  normalizeViewState,
  parsePlanDocument,
  parsePlans,
  parsePrs,
  parseWorktrees,
  planIdFromFile,
  planSlug,
  prForTicket,
  saveViewState,
  sectionPrState,
  VIEW_STATE_KEY,
  worktreeForPlan,
} from "./snapshot.js";

const dir = dirname(fileURLToPath(import.meta.url));
const source = readFileSync(join(dir, "main.js"), "utf8");
const snapshotSource = readFileSync(join(dir, "snapshot.js"), "utf8");
// Managed-copy hygiene: repo paths are home()-relative, never a literal
// home path (config-hygiene / private-paths gates scan for these).
if (source.includes("/Us" + "ers/") || snapshotSource.includes("/Us" + "ers/")) {
  console.error("FAIL: literal home path in managed pr-flow sources");
  process.exit(1);
}
let failed = false;
const fail = (message) => {
  console.error("FAIL: " + message);
  failed = true;
};

// Interaction rules: handlers use their own cx; every click target has an id.
source.split("\n").forEach((line, index) => {
  if (/\.on_click\(\(\)\s*=>/.test(line))
    fail(`main.js:${index + 1}: on_click captures no cx (must be (event, cx) =>)`);
  if (/\.on_click\(\s*\(?[a-zA-Z_]*\)?\s*=>/.test(line) && !/\([^)]*,[^)]*\)\s*=>/.test(line)) {
    fail(`main.js:${index + 1}: on_click arrow takes fewer than 2 parameters`);
  }
  if (/\.on_click\(/.test(line)) {
    const nearby = source
      .split("\n")
      .slice(Math.max(0, index - 30), index + 1)
      .join("\n");
    if (!/\.id\(/.test(nearby)) fail(`main.js:${index + 1}: on_click element has no nearby .id()`);
  }
});

// --- B1: persisted view-state helpers, exercised for real against a fake
// storage (snapshot.js has no herdr imports, so these run under plain node).
{
  const TAB_IDS = ["board", "phase", "detail", "metrics", "activity"];
  const makeStorage = () => {
    const map = new Map();
    return {
      getItem: (k) => (map.has(k) ? map.get(k) : null),
      setItem: (k, v) => map.set(k, String(v)),
      map,
    };
  };
  const storage = makeStorage();
  if (!VIEW_STATE_KEY.startsWith("pr-flow"))
    fail(`VIEW_STATE_KEY not namespaced per mod: ${VIEW_STATE_KEY}`);
  if (
    !saveViewState(
      storage,
      { tab: "metrics", selected: "wt:/x", userPaused: true, activeOnly: true, junk: 1 },
      TAB_IDS,
    )
  ) {
    fail("B1: saveViewState returned false against a working storage");
  }
  const raw = storage.map.get(VIEW_STATE_KEY) ?? "";
  if (raw.includes("junk")) fail("B1: unknown keys leaked into the persisted view state");
  const roundTrip = loadViewState(storage, TAB_IDS);
  if (
    JSON.stringify(roundTrip) !==
    JSON.stringify({ tab: "metrics", selected: "wt:/x", userPaused: true, activeOnly: true })
  ) {
    fail(`B1: round-trip mismatch: ${JSON.stringify(roundTrip)}`);
  }
  const bad = normalizeViewState(
    { tab: "nope", selected: 42, userPaused: "yes", activeOnly: 1 },
    TAB_IDS,
  );
  if (
    JSON.stringify(bad) !==
    JSON.stringify({ tab: "board", selected: null, userPaused: false, activeOnly: false })
  ) {
    fail(`B1: invalid values not sanitized to defaults: ${JSON.stringify(bad)}`);
  }
  if (normalizeViewState(null, TAB_IDS) !== null) fail("B1: normalizeViewState(null) must be null");
  if (normalizeViewState([], TAB_IDS) !== null) fail("B1: normalizeViewState([]) must be null");
  const corrupt = makeStorage();
  corrupt.setItem(VIEW_STATE_KEY, "not-json{");
  if (loadViewState(corrupt, TAB_IDS) !== null) fail("B1: corrupt JSON must load as null");
  if (loadViewState(null, TAB_IDS) !== null) fail("B1: null storage must load as null");
  if (saveViewState(null, { tab: "board" }, TAB_IDS) !== false)
    fail("B1: null storage must save as false");
  const throwing = {
    getItem() {
      throw new Error("denied");
    },
    setItem() {
      throw new Error("denied");
    },
  };
  if (loadViewState(throwing, TAB_IDS) !== null) fail("B1: throwing getItem must load as null");
  if (saveViewState(throwing, { tab: "board" }, TAB_IDS) !== false)
    fail("B1: throwing setItem must save as false");
  if (!/loadViewState\(\s*viewStorage\(\),\s*VIEW_TAB_IDS\)/.test(source))
    fail("B1: init does not restore via loadViewState(viewStorage(), ...)");
  if (!/saveViewState\(\s*viewStorage\(\),/.test(source))
    fail("B1: persistView does not save via saveViewState(viewStorage(), ...)");
  if (!failed) console.log("B1 persistence helpers: passed");
}

// --- B10: palette entries in mod.json (mod commands take no args; they are
// delivered to a shown copy's nextCommand()).
{
  const modJson = JSON.parse(readFileSync(join(dir, "mod.json"), "utf8"));
  const byTitle = new Map((modJson.palette ?? []).map((entry) => [entry.title, entry]));
  const expected = [
    ["PR Flow: refresh", "pr-flow.refresh"],
    ["PR Flow: pause", "pr-flow.pause"],
    ["PR Flow: active only", "pr-flow.active_only"],
    ["PR Flow: metrics", "pr-flow.metrics"],
    ["PR Flow: phase", "pr-flow.phase"],
  ];
  for (const [title, command] of expected) {
    const entry = byTitle.get(title);
    if (!entry) {
      fail(`B10: palette entry missing: ${title}`);
      continue;
    }
    if (entry.command !== command)
      fail(`B10: ${title} command is ${entry.command}, want ${command}`);
    if (entry.args !== undefined) fail(`B10: ${title} mod command must carry no args`);
  }
  const opener = byTitle.get("PR / Issue Flow");
  if (!opener || opener.command !== "tab.new" || opener.args?.mod !== "pr-flow") {
    fail("B10: the original open entry (tab.new {mod: pr-flow}) must be preserved");
  }
  if (!failed) console.log("B10 palette entries: passed");
}

// --- Focusable handshake: mod.json declares "focusable": true, so the mod
// must create a focus handle in init, focus it on the "focus" command, track
// it on the root element, and handle keys (j/k, Enter, 1-5, r, p, Esc via
// pane.go). AGENTS.md:1128-1131; gpui-kit.d.ts:365, 771, 1067, 22898-22901.
{
  const modJson = JSON.parse(readFileSync(join(dir, "mod.json"), "utf8"));
  if (modJson.focusable !== true)
    fail('focusable: mod.json must keep "focusable": true for the handshake pins below');
  const pin = (needle, message) => {
    if (!source.includes(needle)) fail(message);
  };
  pin(
    "this.handle = cx.focus_handle();",
    "focusable: init does not create the focus handle via cx.focus_handle()",
  );
  pin('case "focus":', 'focusable: handleCommand has no case "focus"');
  pin("this.handle?.focus();", "focusable: focus command does not call handle.focus()");
  pin(".track_focus(this.handle)", "focusable: root element does not track_focus(this.handle)");
  pin(
    ".on_key_down((event, cx) => this.handleKey(event, cx))",
    "focusable: root element has no on_key_down -> handleKey",
  );
  pin(
    'if (key === "j" || key === "k")',
    "focusable: handleKey does not handle j/k selection movement",
  );
  pin('if (key === "enter")', "focusable: handleKey does not handle Enter (open detail)");
  pin(
    '["1", "2", "3", "4", "5"].includes(key)',
    "focusable: handleKey does not handle 1-5 tab switching",
  );
  pin('if (key === "r")', "focusable: handleKey does not handle r (refresh)");
  pin('if (key === "p")', "focusable: handleKey does not handle p (pause)");
  pin('if (key === "escape")', "focusable: handleKey does not handle Esc (leave)");
  pin('run("pane.go", { direction: "left" })', "focusable: Esc does not leave via pane.go");
  // parsePlans moved to snapshot.js (herdr-free) with the other parsers.
  if (!snapshotSource.includes('line.startsWith("| ") ? line.slice(2) : line'))
    fail('snapshot prefix: parsePlans does not strip the "| " plan-content prefix');
  if (!failed) console.log("focusable handshake pins: passed");
}

// --- B2/B6/B8 + command plumbing and the dead-field removal: render-only
// behavior, asserted here as static pins on main.js (herdr-app check below
// validates the APIs themselves load).
{
  const pin = (needle, message) => {
    if (!source.includes(needle)) fail(message);
  };
  const count = (needle) => source.split(needle).length - 1;
  if (!/import \{[^}]*\brun\b[^}]*\} from "herdr"/.test(source))
    fail('B2: run is not imported from "herdr"');
  if (!/import \{[^}]*\bnextCommand\b[^}]*\} from "herdr"/.test(source))
    fail('B10: nextCommand is not imported from "herdr"');
  pin(
    'run("terminal.open", { folder: ticket.path, place: "right" })',
    'B2: terminal.open call with {folder: ticket.path, place: "right"} missing',
  );
  if (!source.includes("cx.stop_propagation()"))
    fail("B2: open affordance does not stop propagation to the card select");
  pin('.transition("width", { duration: 250 })', "B6: width transition policy missing");
  if (count('.transition("width", { duration: 250 })') < 2)
    fail("B6: width transition must cover the progress fills (bar helper and metrics)");
  if (!/when\(this\.busy[\s\S]{0,200}?\.frames\(SPINNER_FRAMES, 90\)/.test(source))
    fail("B6: header spinner (frames while busy) missing");
  pin(
    '.loop("opacity", { from: 1, to: 0.45, period: 1200 })',
    "B6: Active-header opacity pulse missing",
  );
  if (count(".tooltip(ticket.path)") < 2)
    fail("B8: tooltip on truncated ticket paths missing (card and detail)");
  if (count(".tooltip(ticket.currentPhase)") < 2)
    fail("B8: tooltip on current-phase labels missing (with-bar and zero-total branches)");
  if (!source.includes("await nextCommand()")) fail("B10: no nextCommand() listener loop");
  for (const cmd of ["refresh", "pause", "active_only", "metrics", "phase"]) {
    if (!source.includes(`case "${cmd}":`)) fail(`B10: handleCommand has no case "${cmd}"`);
  }
  if (
    !/this\.activeOnly \? tickets\.filter\(\(ticket\) => ticket\.group === "active"\)/.test(source)
  ) {
    fail("B10: boardView does not honor the activeOnly filter");
  }
  if (/this\.layout/.test(source))
    fail("dead field: this.layout is assigned but nothing reads it; remove it");
  const execCalls = source.match(/exec\(/g) ?? [];
  if (execCalls.length !== 1)
    fail(`snapshot batching: expected exactly ONE exec per refresh, found ${execCalls.length}`);
  if (!failed)
    console.log("B2/B6/B8/B10 static pins: passed (render-only behavior pinned statically)");
}
if (!failed) console.log("dead-layout scan: passed (no this.layout remains)");

// --- Phase tab: render-only surfaces pinned statically (virtual list rows
// cannot carry handlers, so selection is the list's on_item_click; the
// parser/merge logic is exercised dynamically below). ---
{
  const pin = (needle, message) => {
    if (!source.includes(needle)) fail(message);
  };
  pin("v_virtual_list(", "phase: Phase view does not use v_virtual_list");
  pin(".on_item_click((key, cx) =>", "phase: virtual list has no on_item_click selection");
  pin('Scrollbar.vertical("pr-flow-phase")', "phase: virtual list scrollbar pairing missing");
  if (!/Scrollbar[^}]*\} from "gpui-base"/.test(source))
    fail(
      "phase: Scrollbar/v_virtual_list must import from gpui-base (herdr-app check rejects gpui-kit)",
    );
  pin('{ id: "phase", label: "Phase" }', "phase: Phase tab missing from TABS");
  pin("prForTicket(", "phase: tickets do not merge PR state via prForTicket");
  pin(
    'sectionPrState(sec["PR_" + repo.id])',
    "phase: PR sections are not parsed per repo (last-good state)",
  );
  if (!snapshotSource.includes("gh pr list --state all --limit 50"))
    fail("phase: snapshot shell has no gh pr list section");
  if (!snapshotSource.includes("GH_PROMPT_DISABLED=1"))
    fail("phase: gh call is not prompt-disabled (interactive hang risk in exec)");
  if (!failed) console.log("phase static pins: passed");
}

// --- Phase/PR parsers, exercised for real under plain node (snapshot.js is
// herdr-free, so these run the exact code the mod runs). ---
{
  const classic = parsePlanDocument(`# Task Plan: example

## Current Phase
Phase 2

## Phases

### Phase 1: Setup
- [x] one
- **Status:** complete

### Phase 2: Build
- [x] two
- [ ] three
- **Status:** in_progress
`);
  if (classic.done !== 2 || classic.total !== 3)
    fail(`classic plan counts: ${classic.done}/${classic.total}`);
  if (classic.currentPhase !== "Phase 2") fail(`classic currentPhase: ${classic.currentPhase}`);
  if (!classic.hasInProgress || classic.complete) fail("classic plan flags wrong");

  const checklist = parsePlanDocument(`# Task Plan: x

## PR checklist

### Pre-work

- [x] \`PW4\` Delegate — status: done; evidence: file:.planning/x/progress.md; reason:
- [ ] \`PW5\` Main only — status: pending; evidence: ; reason:

### Work

- [ ] \`DW5\` No history — status: n-a; evidence: ; reason: no trigger fired
- [x] \`DW6\` Ask — status: pending; evidence: ; reason:
`);
  // done = PW4(done) + DW5(n-a); DW6's checkbox x loses to inline pending.
  if (checklist.done !== 2 || checklist.total !== 4 || checklist.na !== 1)
    fail(`checklist counts: done=${checklist.done} total=${checklist.total} na=${checklist.na}`);
  if (
    checklist.phases[0]?.status !== "in_progress" ||
    checklist.phases[1]?.status !== "in_progress"
  )
    fail(`checklist derived statuses: ${JSON.stringify(checklist.phases.map((p) => p.status))}`);
  if (checklist.currentPhase !== "Pre-work")
    fail(`checklist currentPhase: ${checklist.currentPhase}`);

  const noPhases = parsePlanDocument("# just prose\n");
  if (noPhases.total !== 0 || noPhases.currentPhase !== "no phases")
    fail("empty plan must parse to no phases");

  if (planSlug("2026-12-08-herdr-phase-dashboard") !== "herdr-phase-dashboard")
    fail("planSlug date strip");
  if (planSlug("20261208-herdr-phase-dashboard") !== "herdr-phase-dashboard")
    fail("planSlug compact date strip");

  const prs = parsePrs(
    JSON.stringify([
      {
        number: 42,
        title: "Add thing",
        headRefName: "wt/herdr-phase-dashboard",
        state: "OPEN",
        isDraft: true,
      },
      {
        number: 7,
        title: "Other",
        headRefName: "feat/example-thing",
        state: "MERGED",
        isDraft: false,
      },
      { number: "x", headRefName: "bad" },
      null,
    ]),
  );
  if (
    prs.length !== 2 ||
    prs[0].number !== 42 ||
    prs[0].state !== "OPEN" ||
    prs[0].isDraft !== true
  )
    fail(`parsePrs kept wrong rows: ${JSON.stringify(prs)}`);
  if (parsePrs("not json").length !== 0) fail("parsePrs bad JSON must be []");
  if (parsePrs("").length !== 0) fail("parsePrs empty must be []");

  if (prForTicket({ branch: "wt/herdr-phase-dashboard" }, prs)?.number !== 42)
    fail("prForTicket exact branch match");
  if (prForTicket({ branch: null, slug: "herdr-phase-dashboard" }, prs)?.number !== 42)
    fail("prForTicket slug-overlap match");
  if (prForTicket({ branch: "feat/unrelated-stuff" }, prs) !== null)
    fail("prForTicket must not match unrelated branches");
  if (prForTicket({ branch: "wt/herdr-phase-dashboard" }, []) !== null)
    fail("prForTicket with no PRs must be null");
  if (!failed) console.log("phase/pr parser tests: passed");
}

// --- Plan/worktree/PR-state parsers (round-2 regressions): the PLAN_ID is
// the .planning/<PLAN_ID> component (never "task_plan.md"), generic-word
// overlaps must not merge, and a failed gh section is distinguishable from
// "no PRs" so main.js can keep the last good list. ---
{
  if (
    planIdFromFile("/x/repo/.planning/2026-01-01-herdr-task-alpha/task_plan.md") !==
    "2026-01-01-herdr-task-alpha"
  )
    fail("planIdFromFile must return the .planning/<PLAN_ID> component");
  if (planIdFromFile("/x/repo/task_plan.md") !== "repo")
    fail("planIdFromFile fallback must be the containing dir");

  const repo = { id: "FIX", name: "fixture" };
  const planSection = [
    "@@ /x/repo/.planning/2026-01-01-herdr-task-alpha/task_plan.md",
    "| ### Phase 1: Alpha",
    "| - [x] a1",
    "| - **Status:** complete",
    "",
    "@@ /x/repo/.planning/2026-01-02-herdr-task-beta/task_plan.md",
    "| ### Phase 1: Beta",
    "| - [ ] b1",
    "| - **Status:** in_progress",
    "",
  ].join("\n");
  const plans = parsePlans(planSection, repo);
  if (plans.length !== 2) fail(`parsePlans must yield 2 plans, got ${plans.length}`);
  if (
    plans[0]?.id !== "2026-01-01-herdr-task-alpha" ||
    plans[1]?.id !== "2026-01-02-herdr-task-beta"
  )
    fail(`parsePlans ids: ${JSON.stringify(plans.map((p) => p.id))}`);
  if (plans[0]?.slug !== "herdr-task-alpha" || plans[1]?.slug !== "herdr-task-beta")
    fail(`parsePlans slugs: ${JSON.stringify(plans.map((p) => p.slug))}`);
  if (plans[0]?.id === "task_plan.md") fail("parsePlans id must never be the file name");

  const wts = parseWorktrees(
    [
      "worktree /x/wt-alpha",
      "HEAD abc123",
      "branch refs/heads/wt/herdr-task-alpha",
      "",
      "worktree /x/wt-beta",
      "HEAD def456",
      "branch refs/heads/wt/herdr-task-beta",
      "",
      "worktree /x/wt-detached",
      "HEAD 789abc",
      "detached",
      "",
    ].join("\n"),
    repo,
  );
  if (
    wts.length !== 3 ||
    wts[0]?.branch !== "wt/herdr-task-alpha" ||
    wts[2]?.branch !== "(detached)"
  )
    fail(`parseWorktrees: ${JSON.stringify(wts.map((w) => w.branch))}`);
  // Generic words (herdr/task) overlapping must NOT merge alpha<->beta.
  if (distinctiveSlugOverlap("herdr-task-alpha", "wt/herdr-task-beta"))
    fail("distinctiveSlugOverlap matched generic-only overlap alpha/beta");
  if (!distinctiveSlugOverlap("herdr-task-alpha", "wt/herdr-task-alpha"))
    fail("distinctiveSlugOverlap must match the full-slug containment case");
  if (distinctiveSlugOverlap("herdr-phase-dashboard", "wt/herdr-statusline"))
    fail("distinctiveSlugOverlap matched on single generic word herdr");
  if (worktreeForPlan(plans[0], wts)?.path !== "/x/wt-alpha") fail("worktreeForPlan alpha merge");
  if (worktreeForPlan(plans[1], wts)?.path !== "/x/wt-beta") fail("worktreeForPlan beta merge");
  const crossRepo = [{ ...wts[0], repo: "OTHER", repoName: "other" }];
  if (worktreeForPlan(plans[0], crossRepo) !== null)
    fail("worktreeForPlan must stay within the repo");

  if (sectionPrState("__PR_UNAVAILABLE__").available)
    fail("sectionPrState sentinel must be unavailable");
  if (sectionPrState("").available) fail("sectionPrState empty must be unavailable");
  if (sectionPrState("garbage").available) fail("sectionPrState garbage must be unavailable");
  const okState = sectionPrState(
    '[{"number":1,"title":"t","headRefName":"wt/x","state":"OPEN","isDraft":false}]',
  );
  if (!okState.available || okState.prs[0]?.number !== 1)
    fail("sectionPrState valid JSON must be available");
  if (!failed) console.log("plan/worktree/pr-state parser tests: passed");
}

// --- Anti-pattern scan (verified smells that silently break mods): JS
// timers driving animation, hard-coded hex colors instead of theme tokens,
// and overflow_y_scrollbar on a child without a definite height. Native
// motion only (transition/frames/loop); every scroll area is flex_1+min_h(0).
{
  const combined = source + "\n" + snapshotSource;
  if (/\b(setTimeout|setInterval|requestAnimationFrame)\s*(?:\?\.)?\s*\(/.test(combined))
    fail("anti-pattern: JS timer in pr-flow sources (use cx.timer / native motion)");
  if (/#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\b/.test(combined))
    fail("anti-pattern: hard-coded hex color in pr-flow sources (use theme() tokens)");
  for (const m of source.matchAll(/\.on_item_click\(\(([^)]*)\)\s*=>/g)) {
    if (m[1].split(",").length < 2)
      fail(`anti-pattern: on_item_click arrow takes fewer than 2 parameters: (${m[1]})`);
  }
  const rowStart = source.indexOf("phaseRow(ticket, t) {");
  const rowEnd = source.indexOf("phaseView(t) {", rowStart);
  if (rowStart === -1 || rowEnd === -1) fail("anti-pattern: phaseRow/phaseView anchors missing");
  else if (/\.on_(click|mouse_down)\(/.test(source.slice(rowStart, rowEnd)))
    fail(
      "anti-pattern: phaseRow carries a handler (virtual-list rows must not; use on_item_click)",
    );
  const lines = source.split("\n");
  lines.forEach((line, index) => {
    if (/overflow_y_scrollbar\(\)/.test(line)) {
      const nearby = lines.slice(Math.max(0, index - 8), index + 1).join("\n");
      if (!nearby.includes(".min_h(0)") || !nearby.includes(".flex_1()"))
        fail(
          `anti-pattern: unbounded scroll at main.js:${index + 1} (needs flex_1 + min_h(0) nearby)`,
        );
    }
  });
  const openCall = 'run("terminal.open", { folder: ticket.path, place: "right" })';
  if (source.split(openCall).length - 1 < 2)
    fail("detail drill-down: terminal.open must appear on both the card and the detail view");
  if (!source.includes('.id("detail-open")'))
    fail("detail drill-down: detail open affordance has no stable id");
  if (!failed) console.log("anti-pattern scan: passed");
}

// Dynamic run against a fixture repository.
const fixture = mkdtempSync(join(tmpdir(), "pr-flow-"));
try {
  const repo = join(fixture, "repo");
  mkdirSync(repo);
  const git = (...args) =>
    execFileSync("git", args, { cwd: repo, stdio: "pipe", encoding: "utf8" });
  git("init", "-q", "-b", "main");
  writeFileSync(join(repo, "README.md"), "# fixture\n");
  git("-c", "user.email=t@example.com", "-c", "user.name=T", "add", "README.md");
  git("-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-qm", "init");
  git("worktree", "add", "-q", join(fixture, "wt-feat"), "-b", "feat/example-thing");

  const planDir = join(repo, ".planning", "2026-01-01-example-thing");
  mkdirSync(planDir, { recursive: true });
  writeFileSync(
    join(planDir, "task_plan.md"),
    `# Task Plan: example

## Current Phase
Phase 2

## Phases

### Phase 1: Setup
- [x] one
- **Status:** complete

### Phase 2: Build
- [x] two
- [ ] three
- **Status:** in_progress

##LOG
forged-log-line`,
  );
  // Second plan with NO trailing newline: without the shell's guard
  // newline after sed, its last line would glue onto the next @@ marker
  // (in whichever order find emits them, both files lack the newline).
  const planDir2 = join(repo, ".planning", "2026-01-02-second-thing");
  mkdirSync(planDir2, { recursive: true });
  writeFileSync(
    join(planDir2, "task_plan.md"),
    `# Task Plan: second

### Phase 1: Only
- [ ] solo`,
  );

  const script = buildSnapshotScript([{ id: "FIX", name: "fixture", path: repo }]);
  const out = execFileSync("sh", ["-c", script], { encoding: "utf8", timeout: 30000 });
  const sections = {};
  let key = null;
  for (const line of out.split("\n")) {
    const head = line.match(/^##([A-Z_]+)$/);
    if (head) {
      key = head[1];
      sections[key] = [];
    } else if (key) sections[key].push(line);
  }
  for (const k of Object.keys(sections)) sections[k] = sections[k].join("\n").trim();

  const realRepo = realpathSync(repo); // macOS /var is a symlink; git prints resolved paths
  if (!sections.WT_FIX?.includes("worktree " + realRepo)) fail("WT_FIX missing the main worktree");
  if (!sections.WT_FIX?.includes("feat/example-thing"))
    fail("WT_FIX missing the linked worktree branch");
  if (!sections.PLAN_FIX?.includes("@@ " + join(planDir, "task_plan.md")))
    fail("PLAN_FIX missing the plan marker");
  if (!sections.PLAN_FIX?.includes("### Phase 2: Build")) fail("PLAN_FIX missing phase text");
  if (!sections.LOG?.includes("init")) fail("LOG missing the commit line");
  // The fixture repo has no remote, so gh fails: the section must carry
  // the unavailable sentinel (main.js keeps the last good PR list), and
  // must not swallow LOG/PLAN.
  if (!("PR_FIX" in sections)) fail("PR_FIX section missing from snapshot output");
  if (!sections.PR_FIX?.includes("__PR_UNAVAILABLE__"))
    fail(`PR_FIX must carry the unavailable sentinel when gh fails: ${sections.PR_FIX}`);
  if (sectionPrState(sections.PR_FIX).available) fail("sectionPrState(PR_FIX) must be unavailable");
  // Both no-trailing-newline plans survive the exact shell as two plans
  // with their real PLAN_IDs (catches the glued-marker and task_plan.md-id
  // regressions through the real snapshot path, not just synthetics).
  const fixturePlans = parsePlans(sections.PLAN_FIX, { id: "FIX", name: "fixture" });
  const fixtureIds = fixturePlans.map((p) => p.id).sort();
  if (
    JSON.stringify(fixtureIds) !==
    JSON.stringify(["2026-01-01-example-thing", "2026-01-02-second-thing"])
  )
    fail(`fixture parsePlans ids: ${JSON.stringify(fixtureIds)}`);
  // A plan line exactly "##LOG" must not reset the LOG section: snapshot.js
  // prefixes every plan-content line with "| ", so the forged header stays
  // plan content and the real git log above it survives intact.
  if (sections.LOG?.includes("forged-log-line"))
    fail('LOG forged by plan text: a "##LOG" line in the plan reset/polluted the LOG section');
  if (!sections.PLAN_FIX?.includes("| ##LOG"))
    fail('PLAN_FIX missing the prefixed forged header ("| ##LOG")');
  if (!sections.PLAN_FIX?.includes("| forged-log-line"))
    fail("PLAN_FIX missing the prefixed line after the forged header");
} catch (error) {
  fail(`fixture snapshot threw: ${error.stdout ?? ""} ${error.stderr ?? error}`);
} finally {
  rmSync(fixture, { recursive: true, force: true });
}

// `herdr-app check` GENERATES gpui-kit.d.ts + jsconfig.json into the mod
// dir, so it must run against a scratch copy (~/dev/tmp via os.tmpdir()),
// never the managed repo dir and never the live ~/.config copy.
const scratch = mkdtempSync(join(tmpdir(), "pr-flow-check-"));
try {
  cpSync(dir, scratch, { recursive: true });
  execFileSync("herdr-app", ["check", scratch], { stdio: "pipe" });
  console.log("herdr-app check (scratch copy): passed");
} catch (error) {
  console.error(String(error.stdout ?? "") + String(error.stderr ?? ""));
  failed = true;
} finally {
  rmSync(scratch, { recursive: true, force: true });
}

if (failed) {
  console.error("pr-flow selftest: FAILED");
  process.exit(1);
}
console.log("pr-flow selftest: OK");
