#!/usr/bin/env node
// Pure-function selftest for the usage-limits mod, plus static pins for the
// render-only surfaces (native motion, tooltips, folder watch, palette,
// layout options) that a node test cannot execute. Run: node selftest.mjs
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { burnDown, burnDownText } from "./lib/format.js";
import {
  effectivePrefs,
  toggleProvider,
  toggleShowBars,
  toggleShowCredits,
  toggleShowResetTime,
} from "./lib/prefs.js";
import { parseCreditsCache, parseStampS } from "./lib/credits.js";
import { barModel, cardModel, resolveDensity, segmentView, wanted, DENSITY } from "./lib/view.js";

const dir = dirname(fileURLToPath(import.meta.url));
let checks = 0;
let failed = false;
const eq = (name, actual, expected) => {
  checks += 1;
  const a = JSON.stringify(actual);
  const e = JSON.stringify(expected);
  if (a !== e) {
    failed = true;
    console.error(`FAIL ${name}: expected ${e}, got ${a}`);
  }
};
const ok = (name, cond) => eq(name, Boolean(cond), true);
const read = (rel) => readFileSync(join(dir, rel), "utf8");

const now = 1700000000;
const win = (over) => ({
  id: "session",
  short: "5h",
  long: "5-hour",
  percent: 50,
  resetsAt: null,
  durationSec: null,
  ...over,
});

// --- A1 burn-down projection (pace-derived) ---
const before = burnDown(win({ percent: 80, durationSec: 18000, resetsAt: now + 14400 }), now);
eq("pace before-reset seconds", before?.seconds, 900);
eq("pace before-reset verdict", before?.verdict, "before-reset");
eq("pace before-reset source", before?.source, "pace");
eq(
  "pace before-reset text",
  burnDownText(before),
  "runs out in 15m at this pace — before the reset",
);

const after = burnDown(win({ percent: 60, durationSec: 18000, resetsAt: now + 3600 }), now);
eq("pace after-reset seconds", after?.seconds, 9600);
eq(
  "pace after-reset text",
  burnDownText(after),
  "runs out in 2h 40m at this pace — after the reset, so it should last",
);

const atReset = burnDown(win({ percent: 80, durationSec: 18000, resetsAt: now + 3600 }), now);
eq("pace at-reset seconds", atReset?.seconds, 3600);
eq("pace at-reset verdict", atReset?.verdict, "at-reset");

eq(
  "zero percent has no projection",
  burnDown(win({ percent: 0, durationSec: 18000, resetsAt: now + 3600 }), now),
  null,
);
eq("no duration/reset/samples", burnDown(win({ percent: 40 }), now), null);
eq(
  "window not yet burning",
  burnDown(win({ percent: 10, durationSec: 18000, resetsAt: now + 18000 }), now),
  null,
);
const full = burnDown(win({ percent: 100, durationSec: 18000, resetsAt: now + 3600 }), now);
eq("full seconds", full?.seconds, 0);
eq("full text", burnDownText(full), "already at 100%");
eq("null burn text", burnDownText(null), null);

// --- A1 burn-down from in-memory samples ---
const sampleWin = win({ percent: 25, durationSec: 21600, resetsAt: now + 21600 });
const fromSamples = burnDown(sampleWin, now, [
  { at: now - 3600, percent: 10, resetsAt: now + 21600 },
  { at: now, percent: 25, resetsAt: now + 21600 },
]);
eq("samples seconds", fromSamples?.seconds, 18000);
eq("samples source", fromSamples?.source, "samples");
eq("samples verdict", fromSamples?.verdict, "before-reset"); // 5h to empty vs 6h to reset

const samplesBeatPace = burnDown(
  win({ percent: 80, durationSec: 18000, resetsAt: now + 14400 }),
  now,
  [
    { at: now - 3600, percent: 70, resetsAt: now + 14400 },
    { at: now, percent: 80, resetsAt: now + 14400 },
  ],
);
eq("samples override pace seconds", samplesBeatPace?.seconds, 7200);
eq("samples override pace source", samplesBeatPace?.source, "samples");

const afterDrop = burnDown(win({ percent: 10 }), now, [
  { at: now - 1800, percent: 50, resetsAt: null },
  { at: now - 1200, percent: 55, resetsAt: null },
  { at: now - 600, percent: 5, resetsAt: null },
  { at: now, percent: 10, resetsAt: null },
]);
eq("samples reset-drop tail seconds", afterDrop?.seconds, 10800);
eq("samples reset-drop verdict", afterDrop?.verdict, "no-reset");

eq(
  "samples for another window rejected",
  burnDown(win({ percent: 25, resetsAt: now + 18000 }), now, [
    { at: now - 3600, percent: 10, resetsAt: now + 999 },
    { at: now, percent: 25, resetsAt: now + 999 },
  ]),
  null,
);

const shortSpan = burnDown(win({ percent: 80, durationSec: 18000, resetsAt: now + 14400 }), now, [
  { at: now - 10, percent: 70, resetsAt: now + 14400 },
  { at: now, percent: 80, resetsAt: now + 14400 },
]);
eq("too-short sample span falls back to pace", shortSpan?.source, "pace");
eq("too-short sample span seconds", shortSpan?.seconds, 900);

const staleSamples = burnDown(
  win({ percent: 80, durationSec: 18000, resetsAt: now + 14400 }),
  now,
  [
    { at: now - 7200, percent: 70, resetsAt: now + 14400 },
    { at: now - 3600, percent: 80, resetsAt: now + 14400 },
  ],
);
eq("stale samples fall back to pace", staleSamples?.source, "pace");
eq("stale samples pace seconds", staleSamples?.seconds, 900);

const burst = burnDown(win({ percent: 99.9, resetsAt: null }), now, [
  { at: now - 60, percent: 50, resetsAt: null },
  { at: now, percent: 99.9, resetsAt: null },
]);
eq("burst seconds clamped to 1", burst?.seconds, 1);
eq("burst source", burst?.source, "samples");
ok(
  "burst text is not already-at-100%",
  burnDownText(burst) !== "already at 100%" && burnDownText(burst)?.includes("<1m"),
);

// --- A1 views surface the projection ---
const hotWin = win({ percent: 80, durationSec: 18000, resetsAt: now + 14400 });
const seg = segmentView(hotWin, now, false);
eq("segment burnText", seg.burnText, "runs out in 15m at this pace — before the reset");
eq(
  "segment expired burn",
  segmentView(win({ percent: 80, resetsAt: now - 10 }), now, false).burn,
  null,
);

const providers = [{ id: "claude", name: "Claude", icon: "icons/claude.svg" }];
const states = {
  claude: {
    installed: true,
    lastGood: null,
    report: { status: "ok", observedAt: now, source: "test", plan: null, windows: [hotWin] },
  },
};
const prefs = effectivePrefs();
const bar = barModel(states, prefs, now, providers, null, null, { claude: true });
eq("bar group fetching", bar.groups[0]?.fetching, true);
eq(
  "bar segment burnText",
  bar.groups[0]?.segments[0]?.burnText,
  "runs out in 15m at this pace — before the reset",
);

const card = cardModel(states, now, providers, prefs, null, null, { claude: true });
const row = card.groups[0]?.rows[0];
eq("card group fetching", card.groups[0]?.fetching, true);
eq("card row detail warns", row?.detail, "Runs out in 15m at this pace — before the reset");
ok(
  "card row hint carries projection",
  row?.hint?.includes("At this pace: runs out in 15m at this pace — before the reset."),
);

const lastingWin = win({ percent: 60, durationSec: 18000, resetsAt: now + 3600 });
const lastingCard = cardModel(
  { claude: { ...states.claude, report: { ...states.claude.report, windows: [lastingWin] } } },
  now,
  providers,
  prefs,
);
eq("lasting window has no detail line", lastingCard.groups[0]?.rows[0]?.detail, "");
ok(
  "lasting window hint still projects",
  lastingCard.groups[0]?.rows[0]?.hint?.includes("runs out in 2h 40m"),
);

// --- A2 prefs / layout-options parsing ---
const fromOpts = effectivePrefs(null, null, {
  show_bars: false,
  show_reset_time: true,
  compact: true,
  density: "brief",
});
eq("opts showBars", fromOpts.showBars, false);
eq("opts showResetTime", fromOpts.showResetTime, true);
eq("opts compact", fromOpts.compact, true);
eq("opts density", fromOpts.density, "brief");

eq(
  "saved explicit wins over opts",
  effectivePrefs({ showBars: true }, null, { show_bars: false }).showBars,
  true,
);
const gapFilled = effectivePrefs({}, null, { show_bars: false, density: "full" });
eq("saved without key takes opts showBars", gapFilled.showBars, false);
eq("saved without key takes opts density", gapFilled.density, "full");

const fromProps = effectivePrefs(null, { showBars: false, showResetTime: true }, {});
eq("props fallback showBars", fromProps.showBars, false);
eq("props fallback showResetTime", fromProps.showResetTime, true);
eq("defaults density", fromProps.density, "auto");
eq("defaults compact", fromProps.compact, false);

const invalidOpts = effectivePrefs(null, null, {
  show_bars: "no",
  density: "huge",
  compact: 1,
  bogus: true,
});
eq("invalid show_bars ignored", invalidOpts.showBars, true);
eq("invalid density ignored", invalidOpts.density, "auto");
eq("invalid compact ignored", invalidOpts.compact, false);

// Sparse prefs: toggles return only the toggled key; actions.js merges the
// patch over the raw saved prefs, so layout options still apply to every
// untouched key after an in-mod toggle (documented precedence in prefs.js).
const layoutOptsAll = { show_bars: false, show_reset_time: true, compact: true, density: "brief" };
const effLayout = effectivePrefs(null, null, layoutOptsAll);
const barsPatch = toggleShowBars(effLayout);
eq("sparse bars patch keys", Object.keys(barsPatch), ["showBars"]);
eq("sparse bars patch flips layout value", barsPatch.showBars, true);
const savedAfterBars = { ...{}, ...barsPatch };
const effAfterBars = effectivePrefs(savedAfterBars, null, layoutOptsAll);
eq("after bars toggle saved wins", effAfterBars.showBars, true);
eq("after bars toggle density still layout", effAfterBars.density, "brief");
eq("after bars toggle compact still layout", effAfterBars.compact, true);
eq("after bars toggle reset-time still layout", effAfterBars.showResetTime, true);
const providerPatch = toggleProvider(effLayout, "claude");
eq("sparse provider patch keys", Object.keys(providerPatch), ["hidden"]);
eq("sparse provider patch value", providerPatch.hidden, ["claude"]);
const effAfterProvider = effectivePrefs(
  { ...savedAfterBars, ...providerPatch },
  null,
  layoutOptsAll,
);
eq("after provider toggle hidden saved", effAfterProvider.hidden, ["claude"]);
eq("after provider toggle bars choice preserved", effAfterProvider.showBars, true);
eq("after provider toggle density still layout", effAfterProvider.density, "brief");
const resetPatch = toggleShowResetTime(effLayout);
eq("sparse reset-time patch keys", Object.keys(resetPatch), ["showResetTime"]);
eq("sparse reset-time patch flips layout value", resetPatch.showResetTime, false);

eq(
  "density full forced",
  resolveDensity({ groups: [] }, 0, effectivePrefs(null, null, { density: "full" })),
  DENSITY.FULL,
);
eq(
  "density brief forced",
  resolveDensity({ groups: [] }, 99999, effectivePrefs(null, null, { density: "brief" })),
  DENSITY.BRIEF,
);
eq(
  "compact forces brief",
  resolveDensity({ groups: [] }, 99999, effectivePrefs(null, null, { compact: true })),
  DENSITY.BRIEF,
);
eq(
  "auto fits to full when room",
  resolveDensity({ groups: [] }, 99999, effectivePrefs()),
  DENSITY.FULL,
);

// --- Static pins: A3 motion, A6 palette, A8 watch (render-only surfaces) ---
const kit = read("ui/kit.js");
ok("A3 width transition pinned", kit.includes('.transition("width", { duration: 250 })'));
ok(
  "A3 hot opacity loop pinned",
  kit.includes('.loop("opacity", { from: 1, to: 0.45, period: 1200 })'),
);
ok("A3 frames spinner pinned", kit.includes(".frames(SPIN_FRAMES, 90)"));
ok("A3 hot fill wired in bar", read("ui/bar.js").includes('s.level === "hot"'));
ok("A3 hot fill wired in card", read("ui/card.js").includes('r.level === "hot"'));
ok("A3 bar spinner while fetching", read("ui/bar.js").includes("spinner(t)"));
ok("A3 card spinner while fetching", read("ui/card.js").includes("spinner(t)"));
ok(
  "A1 bar segment tooltip pinned",
  read("ui/bar.js").includes("s.burnText") && read("ui/bar.js").includes(".tooltip("),
);
ok(
  "A3 no timer animation in kit/bar/card",
  ![kit, read("ui/bar.js"), read("ui/card.js")].some(
    (s) => s.includes(".timer") || s.includes("timer.every"),
  ),
);

const main = read("main.js");
ok("A2 layoutOptions read in mod", main.includes("layoutOptions()"));
ok("A8 watchFolder re-arm pinned", main.includes("watchFolder(dir)"));
ok("A8 pending watch cancelled on close", main.includes("this.watch?.cancel()"));
ok(
  "A8 single pending watch handle only",
  main.includes("this.watch = w;") && !main.includes("this.watches.push(w)"),
);
ok("A8 closed flag checked at loop top", main.includes("if (this.closed) return;"));
ok(
  "checking() guard precedes first tick",
  main.indexOf("if (checking()) return;") !== -1 &&
    main.indexOf("if (checking()) return;") < main.indexOf("this.tick(cx, true)"),
);
ok("sparse prefs patch merged over saved", read("actions.js").includes("...base, ...patch"));
ok(
  "A6 nextCommand loop pinned",
  main.includes("nextCommand()") && main.includes("this.paletteCommand(c, cmdCx)"),
);
ok("A1 samples recorded on fetch", main.includes("recordSamples(p, next)"));

const modJson = JSON.parse(read("mod.json"));
eq(
  "A6 palette commands",
  (modJson.palette ?? []).map((e) => e.command),
  [
    "usage-limits.refresh",
    "usage-limits.settings",
    "usage-limits.toggle_bars",
    "usage-limits.credits",
  ],
);

// --- Credits provider: cache parse, showCredits precedence, burn-down ---
{
  const cacheText = JSON.stringify({
    schema: "credits-cache/v1",
    generated_at: "20261208T000000.000000000+0000",
    sources: [
      {
        id: "api-openai",
        kind: "ledger",
        label: "openai",
        value: 37,
        cap: 50,
        unit: "USD",
        stale: false,
        read_at: "2026-12-08T00:00:00Z",
        error: null,
      },
      {
        id: "anthropic-balance",
        kind: "browser-carried",
        label: "anthropic-bal",
        value: 122.36,
        cap: null,
        unit: "USD",
        stale: true,
        read_at: "2026-11-27T23:22:41.055Z",
        error: null,
      },
      {
        id: "colab",
        kind: "cli",
        label: "colab",
        value: 1800,
        cap: null,
        unit: "CCU",
        stale: false,
        read_at: "2026-12-08T00:00:00Z",
        error: null,
      },
      {
        id: "modal",
        kind: "cli",
        label: "modal",
        value: null,
        cap: null,
        unit: "USD",
        stale: false,
        read_at: "2026-12-08T00:00:00Z",
        error: "modal: token missing",
      },
      {
        id: "claude-seven_day",
        kind: "cache",
        label: "claude-wk",
        value: 40,
        cap: 100,
        unit: "%",
        stale: false,
        read_at: "2026-12-08T00:00:00Z",
        error: null,
      },
    ],
  });
  const report = parseCreditsCache(cacheText, now);
  eq("credits report status", report.status, "ok");
  eq(
    "credits window ids",
    report.windows.map((w) => w.id),
    ["api-openai", "claude-seven_day"],
  );
  eq(
    "credits percents",
    report.windows.map((w) => w.percent),
    [74, 40],
  );
  eq("credits errors surfaced", report.credits.errors, ["modal"]);
  eq("credits skipped uncapped", report.credits.skipped, ["anthropic-bal", "colab"]);
  eq("credits observedAt is read time", report.observedAt, now);
  eq("credits generatedAtS", report.credits.generatedAtS, Math.floor(Date.UTC(2026, 11, 8) / 1000));
  eq(
    "parseStampS ISO",
    parseStampS("2026-12-08T00:00:00Z"),
    Math.floor(Date.UTC(2026, 11, 8) / 1000),
  );
  eq("parseStampS garbage", parseStampS("nope"), null);

  // statusline --json shape (segments + sources) is accepted too.
  const statuslineText = JSON.stringify({
    segments: ["openai $37/$50"],
    sources: [
      {
        id: "api-openai",
        kind: "ledger",
        label: "openai",
        value: 37,
        cap: 50,
        unit: "USD",
        stale: false,
        read_at: "2026-12-08T00:00:00Z",
        error: null,
      },
    ],
    generated_at: "20261208T000000.000000000+0000",
    age_seconds: 0,
    stale: false,
  });
  eq("credits statusline shape accepted", parseCreditsCache(statuslineText, now).status, "ok");
  eq("credits bad json", parseCreditsCache("not json", now).status, "error");
  eq("credits empty text", parseCreditsCache("", now).status, "error");
  eq(
    "credits wrong schema",
    parseCreditsCache(JSON.stringify({ schema: "other/v9", sources: [] }), now).status,
    "error",
  );
  const uncappedOnly = parseCreditsCache(
    JSON.stringify({
      schema: "credits-cache/v1",
      generated_at: "20261208T000000.000000000+0000",
      sources: [
        {
          id: "colab",
          kind: "cli",
          label: "colab",
          value: 1800,
          cap: null,
          unit: "CCU",
          stale: false,
          read_at: "2026-12-08T00:00:00Z",
          error: null,
        },
      ],
    }),
    now,
  );
  eq("credits uncapped-only is unavailable", uncappedOnly.status, "unavailable");
  eq("credits uncapped-only skipped", uncappedOnly.credits.skipped, ["colab"]);

  // Burn-down for credits windows comes from samples only (no reset/duration
  // pace fallback), and the 120 s freshness ceiling refuses stale samples.
  const openaiWin = report.windows[0];
  const fresh = burnDown(openaiWin, now, [
    { at: now - 120, percent: 64, resetsAt: null },
    { at: now, percent: 74, resetsAt: null },
  ]);
  eq("credits burn source", fresh?.source, "samples");
  eq("credits burn seconds", fresh?.seconds, 312);
  eq(
    "credits stale samples hit freshness ceiling",
    burnDown(openaiWin, now, [
      { at: now - 3600, percent: 60, resetsAt: null },
      { at: now - 3000, percent: 74, resetsAt: null },
    ]),
    null,
  );

  // Group model: notice carries errors + uncapped, gated by showCredits.
  const creditsProvider = [{ id: "credits", name: "AI Credits", icon: "icons/gauge.svg" }];
  const creditsStates = { credits: { installed: true, lastGood: null, report } };
  const creditsCard = cardModel(creditsStates, now, creditsProvider, effectivePrefs());
  ok(
    "credits notice pinned",
    (creditsCard.groups[0]?.notice ?? "").includes("! credits unreadable: modal"),
  );
  ok(
    "credits notice lists uncapped",
    (creditsCard.groups[0]?.notice ?? "").includes("2 uncapped (no bar)"),
  );
  const hiddenCard = cardModel(
    creditsStates,
    now,
    creditsProvider,
    effectivePrefs({ showCredits: false }),
  );
  eq("credits hidden by showCredits pref", hiddenCard.groups.length, 0);
  // The status bar must hide too (round-2 finding: stale segments survived
  // showCredits=false because the bar gated only on isShown).
  const hiddenPrefs = effectivePrefs({ showCredits: false });
  eq(
    "credits bar hidden by showCredits pref",
    barModel(creditsStates, hiddenPrefs, now, creditsProvider).groups.length,
    0,
  );
  eq(
    "credits bar shown by default",
    barModel(creditsStates, effectivePrefs(), now, creditsProvider).groups[0]?.segments.length,
    2,
  );
  // Jitter pin: two samples 58 s apart (60 s cadence minus fetch jitter)
  // must still project; the span floor now sits below the cadence.
  const jittered = burnDown(openaiWin, now, [
    { at: now - 58, percent: 70, resetsAt: null },
    { at: now, percent: 74, resetsAt: null },
  ]);
  eq("credits burn survives cadence jitter", jittered?.source, "samples");

  // showCredits precedence: saved > layout option > props > default true.
  eq("credits default shown", effectivePrefs().showCredits, true);
  eq(
    "credits layout opt hides",
    effectivePrefs(null, null, { show_credits: false }).showCredits,
    false,
  );
  eq(
    "credits saved wins over layout",
    effectivePrefs({ showCredits: true }, null, { show_credits: false }).showCredits,
    true,
  );
  eq(
    "credits saved without key takes layout",
    effectivePrefs({}, null, { show_credits: false }).showCredits,
    false,
  );
  eq("credits props fallback", effectivePrefs(null, { showCredits: false }, {}).showCredits, false);
  eq(
    "credits invalid opt ignored",
    effectivePrefs(null, null, { show_credits: "no" }).showCredits,
    true,
  );
  const creditsPatch = toggleShowCredits(effectivePrefs(null, null, { show_credits: false }));
  eq("credits sparse patch keys", Object.keys(creditsPatch), ["showCredits"]);
  eq("credits sparse patch flips layout value", creditsPatch.showCredits, true);
  eq(
    "credits wanted when shown",
    wanted(effectivePrefs(), creditsProvider[0], {}, creditsProvider),
    true,
  );
  eq(
    "credits not wanted when hidden",
    wanted(effectivePrefs({ showCredits: false }), creditsProvider[0], {}, creditsProvider),
    false,
  );

  ok(
    "credits palette command wired",
    main.includes('c === "credits"') && main.includes("p.fetchEveryS"),
  );
  ok("credits provider registered", read("providers/index.js").includes("credits"));
  ok("credits helper ships", read("providers/credits.js").includes("helpers/credits-cache.sh"));
  ok("credits notice rendered in card", read("ui/card.js").includes("g.notice"));
  ok("credits settings toggle wired", read("ui/settings.js").includes("act.toggleCredits()"));
}

// The main-stats layout is live-machine state (not adopted into dotfiles-v2
// with this mod), so its option pins only run where the layout file exists
// next to the rendered copy; in the repo they are skipped, not failed.
const layoutPath = join(dir, "..", "..", "layouts", "main-stats.json");
if (existsSync(layoutPath)) {
  const layout = JSON.parse(readFileSync(layoutPath, "utf8"));
  const optionKeys = Object.keys(layout.options ?? {});
  ok(
    "A2 layout option keys are the known set",
    optionKeys.every((k) =>
      ["compact", "density", "show_bars", "show_reset_time", "show_credits"].includes(k),
    ),
  );
  eq(
    "A2 density choices",
    (layout.options.density.choices ?? []).map((c) => c.value),
    ["auto", "full", "brief"],
  );
  eq("A2 density default", layout.options.density.default, "auto");
  eq("A2 show_bars default", layout.options.show_bars.default, true);
  eq("A2 compact default", layout.options.compact.default, false);
  eq("A2 show_reset_time default", layout.options.show_reset_time.default, false);
  if (layout.options.show_credits)
    eq("A2 show_credits default", layout.options.show_credits.default, true);
  console.log("A2 layout option pins: passed (layout present)");
} else {
  console.log("A2 layout option pins: skipped (no layouts/main-stats.json beside this copy)");
}

// --- Anti-pattern scan over every JS source (timers, hex colors, unbounded
// scroll, single-param on_click arrows that lose their cx). ---
{
  const files = ["main.js", "actions.js"];
  for (const sub of ["lib", "ui", "io", "providers"]) {
    for (const name of readdirSync(join(dir, sub))) {
      if (name.endsWith(".js")) files.push(`${sub}/${name}`);
    }
  }
  const combined = files.map((f) => `${f}\n${read(join(...f.split("/")))}`).join("\n");
  ok(
    "anti-pattern: no JS timers",
    !/\b(setTimeout|setInterval|requestAnimationFrame)\s*(?:\?\.)?\s*\(/.test(combined),
  );
  ok(
    "anti-pattern: no hard-coded hex colors",
    !/#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\b/.test(combined),
  );
  for (const m of combined.matchAll(/\.on_item_click\(\(([^)]*)\)\s*=>/g)) {
    ok("anti-pattern: on_item_click arity (key, cx)", m[1].split(",").length >= 2);
  }
  for (const f of files) {
    const text = read(join(...f.split("/")));
    for (const m of text.matchAll(/\.on_click\(\(([^)]*)\)\s*=>/g)) {
      ok(`anti-pattern: on_click arity (event, cx) in ${f}`, m[1].split(",").length >= 2);
    }
    text.split("\n").forEach((line, index) => {
      if (/overflow_y_scrollbar\(\)/.test(line)) {
        const nearby = text
          .split("\n")
          .slice(Math.max(0, index - 8), index + 1)
          .join("\n");
        ok(`anti-pattern: bounded scroll in ${f}:${index + 1}`, nearby.includes(".min_h(0)"));
      }
    });
  }
  ok("anti-pattern: settings toggling uses own cx", read("ui/settings.js").includes("(_e, cx)"));
}

if (failed) {
  console.error(`selftest: ${checks} checks, FAILED`);
  process.exit(1);
}
console.log(`selftest: ${checks} checks, all passed`);
