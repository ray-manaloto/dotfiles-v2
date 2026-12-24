// Exercise the published workflows with deterministic agent replies inside isolated QuickJS guests.
import assert from "node:assert/strict";
const { run } = await import(
  new URL("./.deps/node_modules/run/dist/index.js", import.meta.url).href
);
import { RESEARCH_WORKFLOWS } from "./workflow-names.mjs";
import { readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const dir = join(root, ".claude/workflows");
const SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678";
const KEYS = [
  "local",
  "qmd",
  "openwiki",
  "history",
  "github",
  "ctx7",
  "exa",
  "firecrawl",
  "last30days",
];
const ARGS = {
  "research-sweep": {
    question: "does tool X already do Y?",
    repo: "owner/repo",
    context: "PRIVATE_CONTEXT",
    links: ["https://example.com/a#first", "https://example.com/a#second"],
    longUrl: "https://example.com/doc?" + "a=1&".repeat(100) + "id=distinguishing-tail",
  },
  "adopt-or-build": {
    question: "is there a tool for Y?",
    repo: "private-org/private-repo",
    requirements: [
      { id: "R1", text: "does Y" },
      { id: "R2", text: "runs offline" },
    ],
    groups: [{ key: "g", title: "G", items: ["tool-x"] }],
  },
  "prior-art-harvest": {
    target: "/tmp/target",
    sources: [{ key: "srcgrp", paths: ["/tmp/s"], note: "n" }],
    docScopes: [{ key: "d", prompt: "audit docs" }],
  },
  "deep-research-plus": { question: "what is Y?", maxAngles: 3 },
};

const fill = (schema) => {
  if (!schema || typeof schema !== "object") return "x";
  if (schema.enum) return schema.enum[0];
  switch (schema.type) {
    case "object":
      return Object.fromEntries(
        Object.keys(schema.properties || {})
          .filter((k) => (schema.required || []).includes(k))
          .map((k) => [k, fill(schema.properties[k])]),
      );
    case "array":
      return Array.from(
        {
          length: Math.max(
            schema.minItems || 0,
            schema.items && schema.items.type === "object" ? 1 : 0,
          ),
        },
        () => fill(schema.items),
      );
    case "boolean":
      return false;
    case "integer":
    case "number":
      return 1;
    default:
      return "x";
  }
};

// These hooks are compiled inside QuickJS. No host functions or module loader cross the boundary.
function mockRuntime(args, mode) {
  const trace = {
    calls: 0,
    rules: true,
    critic: "",
    verifier: "",
    synth: "",
    triage: "",
    discover: "",
    reader: "",
    refute: "",
    routePrompts: {},
    webPrompts: [],
    voters: [],
  };
  const checked = "Research checked: ";
  const SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678";
  async function agent(prompt, opts = {}) {
    trace.calls++;
    const label = opts.label;
    const value = opts.schema ? fill(opts.schema) : "study";
    if (label.startsWith("route:")) {
      const key = label.slice(6);
      trace.rules &&=
        prompt.includes("Read-only: never edit repo files") &&
        prompt.includes("Every zero or empty answer needs a CONTROL ARM") &&
        prompt.includes("Never print secrets");
      trace.routePrompts[key] = prompt;
      if (mode === "missing-route" && key === "qmd") return null;
      return {
        ...value,
        route: key,
        status: "OK",
        ...(mode === "cuts" ? { summary: "d".repeat(150) } : {}),
        hits:
          mode === "unarmed"
            ? [{ url: " ", title: "x", quote: "x" }]
            : Array.from({ length: mode === "cuts" ? 30 : 8 }, (_, i) => ({
                url:
                  mode === "long-address" && key === "local" && i === 0
                    ? args.longUrl
                    : `https://example.org/${key}/${i}`,
                title: key + i,
                claim: key + i,
                quote: mode === "cuts" ? "q".repeat(310) : 'An option is "false".',
              })),
        controlIndex: 0,
        queryOperation: 0,
        queryWordIndices: [0],
        controlHit: false,
      };
    }
    if (label === "critic") {
      trace.critic = prompt;
      return value;
    }
    if (label === "scope" || label.startsWith("search:") || label.startsWith("fetch:"))
      trace.webPrompts.push(prompt);
    if (label === "scope") {
      // The scope model may echo a private detail into an angle: those angles must never be searched.
      const leak = "/Us" + "ers/" + "fakeuser" + "/x";
      if (mode === "all-private-angles")
        return { angles: ["a", "b", "c"].map((label) => ({ label, query: "grep " + leak })) };
      return {
        angles: ["first", "middle", "last", ...(mode === "cuts" ? ["extra"] : [])].map((label) => ({
          label,
          query: mode === "private-angle" && label === "middle" ? "grep " + leak : label,
        })),
      };
    }
    if (label.startsWith("search:"))
      return mode === "empty-angle" && label === "search:middle"
        ? { results: [] }
        : mode === "coverage" && label === "search:middle"
          ? null
          : mode === "url-dedup" && label === "search:first"
            ? {
                results: [
                  { url: "https://example.com/SDK", title: "upper", relevance: "high" },
                  { url: "https://example.com/sdk", title: "lower", relevance: "high" },
                  { url: "http://example.com:443/x", title: "http443", relevance: "high" },
                  { url: "https://example.com/x", title: "https", relevance: "high" },
                  {
                    url: "https://Example.COM:443/x/?utm_source=test",
                    title: "dup",
                    relevance: "high",
                  },
                ],
              }
            : {
                results: [
                  { url: "https://example.com/" + label.slice(7), title: label, relevance: "high" },
                  ...(mode === "cuts"
                    ? [
                        {
                          // One angle's cut source is read by a later angle; two angles cut the same one.
                          url:
                            label === "search:first"
                              ? "https://example.com/last"
                              : "https://example.net/shared",
                          title: "2",
                          relevance: "low",
                        },
                      ]
                    : []),
                ],
              };
    if (label.startsWith("fetch:"))
      return mode === "coverage" && label.endsWith("/last") ? null : { ...value, fetched: true };
    if (/^v[0-9]+:/.test(label)) {
      if (prompt.includes("An option is ")) trace.verifier = prompt;
      trace.voters.push(prompt);
      return mode === "undecided"
        ? label.startsWith("v2:")
          ? null
          : { ...value, refuted: label.startsWith("v0:") }
        : { ...value, refuted: false };
    }
    if (label === "triage") {
      trace.triage = prompt;
      if (mode === "triage-throw") throw new Error("token budget exhausted");
      if (mode === "triage-injected")
        return {
          read: [
            { url: "/etc/passwd", why: "injected local path" },
            { url: "https://example.org/local/0", why: "route hit" },
          ],
          unverifiedEmpty: [],
        };
      return { read: [], unverifiedEmpty: [] };
    }
    if (label.startsWith("read:")) {
      trace.reader = prompt;
      return mode === "coverage"
        ? null
        : {
            claims: [],
            readUrls:
              mode === "triage-injected"
                ? [...args.links, "https://example.org/local/0"]
                : args.links,
          };
    }
    if (label.startsWith("refute:")) {
      trace.refute = prompt;
      return {
        ...value,
        refuted: ["corrected", "unreconciled", "adjudicate-throw", "reconcile-throw"].includes(
          mode,
        ),
        misleading: false,
      };
    }
    if (label === "adjudicate" && mode === "adjudicate-throw")
      throw new Error("token budget exhausted");
    if (label === "reconcile" && mode === "reconcile-throw")
      throw new Error("token budget exhausted");
    if (label === "reconcile")
      return mode === "unreconciled"
        ? null
        : { report: "corrected\n" + prompt.match(/Research checked: [^\n]+/)[0] + "\nnote" };
    if (label.startsWith("eval:")) {
      if (label === "eval:sweep-discovered") trace.discover = prompt;
      if (mode === "evaluation" && label === "eval:g") return null;
      return label === "eval:g"
        ? {
            candidates: [
              {
                ...value.candidates[0],
                id: mode.startsWith("trial-") ? "owner-tool-x" : "tool-x",
                listedName: "tool-x",
                repo: mode.startsWith("trial-") ? " owner/tool-x " : "owner/tool-x",
                commit: mode.startsWith("trial-") ? SHA.toUpperCase() : SHA,
              },
              ...(mode === "unpinned"
                ? [
                    {
                      ...value.candidates[0],
                      listedName: "tool-x",
                      repo: "owner/u1",
                      commit: "unread",
                    },
                    {
                      ...value.candidates[0],
                      listedName: "tool-x",
                      repo: "not a repo",
                      commit: SHA,
                    },
                  ]
                : []),
            ],
            notFound: [],
          }
        : { candidates: [], notFound: [] };
    }
    if (label === "verify:owner/tool-x@" + SHA)
      return { ...value, id: label.slice(7), reuse: "adopt" };
    if (label.startsWith("harvest:"))
      return {
        ...value,
        features: Array.from({ length: mode === "cuts" ? 100 : 1 }, () => ({
          ...value.features[0],
          target_status: "missing",
        })),
      };
    if (label === "verify:srcgrp")
      return {
        items: mode === "missing-verdict" ? [] : [{ ...value.items[0], id: "gap-1", name: "x" }],
      };
    if (label === "synthesize") {
      trace.synth = prompt;
      if (mode === "synth-throw") throw new Error("token budget exhausted");
      const footer = prompt.split("\n").find((line) => line.startsWith(checked));
      if (typeof value !== "object") return "draft\n" + footer + "\nnotes\n" + footer;
      if ("report" in value)
        return {
          ...value,
          report: "draft\n" + footer + "\nnotes",
          ...(mode === "empty-claims" ? { loadBearing: [] } : {}),
          ...(mode === "long-address"
            ? { loadBearing: [{ claim: "c", source: args.longUrl }] }
            : {}),
        };
      if ("summary" in value && "caveats" in value)
        return {
          ...value,
          status: "spoofed",
          researchChecked: "Research checked: spoofed",
          ledger: [],
        };
    }
    return value;
  }
  const parallel = (thunks) =>
    Promise.all(
      thunks.map((fn) =>
        Promise.resolve()
          .then(fn)
          .catch(() => null),
      ),
    );
  const pipeline = (items, ...stages) =>
    parallel(
      items.map((item, i) => async () => {
        let result = item;
        for (const stage of stages) {
          if (result == null) return null;
          result = await stage(result, item, i);
        }
        return result;
      }),
    );
  return {
    hooks: {
      args,
      agent,
      parallel,
      pipeline,
      phase() {},
      log() {},
      budget: { total: null, spent: () => 0, remaining: () => Infinity },
      workflow: async () => null,
    },
    trace,
  };
}
const modes = {
  "research-sweep": [
    "cuts",
    "coverage",
    "corrected",
    "unreconciled",
    "long-address",
    "empty-claims",
    "triage-injected",
    "triage-throw",
    "synth-throw",
    "adjudicate-throw",
    "reconcile-throw",
  ],
  "adopt-or-build": [
    "cuts",
    "evaluation",
    "trial-missing",
    "trial-failed",
    "trial-contradiction",
    "trial-spec-mismatch",
    "trial-passed",
    "publish",
    "run-dir-only",
    "unpinned",
    "synth-throw",
  ],
  "prior-art-harvest": ["cuts", "missing-verdict", "synth-throw"],
  "deep-research-plus": [
    "cuts",
    "coverage",
    "undecided",
    "empty-angle",
    "url-dedup",
    "synth-throw",
    "private-angle",
    "all-private-angles",
  ],
};
const isolation = await run({
  source: "return [typeof process,typeof require,typeof fetch,typeof Bun]",
});
assert.deepEqual(isolation.value, Array(4).fill("undefined"));
let cases = 0;
for (const name of RESEARCH_WORKFLOWS) {
  const src = readFileSync(join(dir, name + ".js"), "utf8").replace(
    /^export const meta\b/m,
    "const meta",
  );
  for (const mode of ["all-ok", "missing-route", "unarmed", ...modes[name]]) {
    const args = { ...ARGS[name] };
    if (mode.startsWith("trial-")) {
      args.liveRun = true;
      args.trialSpecs = {
        ["owner/tool-x@" + SHA]: {
          image: "sha256:" + "a".repeat(64),
          argv: mode === "trial-spec-mismatch" ? ["other-cmd"] : ["example"],
        },
      };
      if (mode !== "trial-missing")
        args.trialReceipts = [
          {
            format: "research-trial-v1",
            id: "owner/tool-x@" + SHA,
            repo: "owner/tool-x",
            commit: SHA,
            image: "sha256:" + "a".repeat(64),
            argv: ["example"],
            exitCode: mode === "trial-failed" ? 1 : 0,
            timedOut: mode === "trial-contradiction",
            cleaned: true,
          },
        ];
    }
    if (mode === "cuts") Object.assign(args, { fetchPerAngle: 1, verifyPerAngle: 1 });
    if (mode === "corrected") args.reportPath = "/example/report.md";
    if (mode === "publish") args.reportPath = "/example/run/report.md";
    if (mode === "run-dir-only") args.runDir = "/example/run";
    const result = await run({
      source: `const fill=${fill.toString()}; const {hooks,trace}=(${mockRuntime.toString()})(${JSON.stringify(args)},${JSON.stringify(mode)}); const {args, agent, parallel, pipeline, phase, log, budget, workflow}=hooks; const out=await(async()=>{${src}\n})(); return {out,trace};`,
      limits: { timeoutMs: 10000, memoryLimitBytes: 64 * 1024 * 1024 },
    });
    const tag = name + " [" + mode + "]";
    assert.equal(result.status, "completed", tag);
    const { out, trace } = result.value;
    const checked = out.researchChecked;
    for (const key of KEYS)
      assert.ok(
        checked.includes(
          key +
            " " +
            (mode === "unarmed" || (mode === "missing-route" && key === "qmd") ? "failed" : "used"),
        ),
        tag + " " + key,
      );
    assert.ok(trace.calls >= 10 && trace.rules, tag + " route fanout");
    const report = out.report ?? out.synthesis ?? out.caveats;
    if (report == null) assert.equal(mode, "synth-throw", tag + " null report only on synth throw");
    else {
      assert.equal(report.split("\n").at(-1), checked, tag + " last line");
      assert.equal(
        report.split("\n").filter((line) => line.startsWith("Research checked:")).length,
        1,
        tag + " unique footer",
      );
    }
    if (trace.critic)
      assert.ok(
        trace.critic.includes("AgentsView search for mise") &&
          trace.critic.includes("queryWordIndices"),
        tag + " critic audit",
      );
    if (name === "research-sweep") {
      for (const url of args.links) assert.ok(trace.reader.includes(url), tag + " caller fragment");
      if (mode === "coverage") assert.deepEqual(out.unread, args.links);
      if (mode === "corrected")
        assert.ok(
          out.reconciled &&
            out.publication === "pending-caller" &&
            report.startsWith("corrected") &&
            trace.critic.includes(report),
        );
      if (mode === "unreconciled")
        assert.ok(!out.reconciled && out.statuses.includes("unreconciled"));
      if (mode === "triage-injected")
        assert.ok(
          !trace.reader.includes("/etc/passwd") &&
            trace.reader.includes("https://example.org/local/0") &&
            out.status === "complete",
          tag + " filters triage URLs not present in route hits",
        );
      for (const [key, p] of Object.entries(trace.routePrompts)) {
        const external = ["github", "ctx7", "exa", "firecrawl", "last30days"].includes(key);
        assert.equal(
          p.includes("owner/repo") || p.includes("PRIVATE_CONTEXT"),
          !external,
          tag + " scope " + key,
        );
      }
    }
    // Whatever a limit cuts, the prompt that uses the rest must say so.
    if (mode === "cuts") {
      assert.ok(trace.synth.includes("d".repeat(140) + " [cut: 10 more chars]"), tag + " detail");
      if (name === "research-sweep")
        assert.ok(
          trace.triage.includes("Only the first 200 of 270 hits are listed") &&
            trace.synth.includes('"hitsFound":30') &&
            trace.synth.includes("q".repeat(300) + " [cut: 10 more chars]"),
          tag + " hit list and quotes",
        );
      if (name === "adopt-or-build")
        assert.ok(trace.discover.includes("(60 of 270 hits listed.)"), tag + " hit list");
      if (name === "prior-art-harvest") {
        const kept = 100 - Number(trace.synth.match(/"featuresCut":(\d+)/)?.[1]);
        assert.ok(
          trace.synth.includes("state every featuresCut above 0") &&
            kept > 0 &&
            kept < 100 &&
            trace.synth.includes('"hitsFound":30') &&
            trace.synth.includes("q".repeat(240) + " [cut: 70 more chars]"),
          tag + " features, hits and quotes",
        );
      }
      if (name === "deep-research-plus") {
        const told = JSON.parse(trace.synth.match(/\{"anglesNotSearched":[^}]+\}/)?.[0] ?? "null");
        assert.deepEqual(
          told,
          // 1 of 4 angles, 1 source no angle read, 30 route claims over 9 routes at 1 each, 30 of 270 hits used.
          {
            anglesNotSearched: 1,
            sourcesNotFetched: 1,
            claimsNotVerified: 21,
            routeHitsNotUsed: 240,
          },
          tag + " counts",
        );
      }
    }
    if (mode === "evaluation") assert.deepEqual(out.missingGroups, ["g"]);
    if (mode === "synth-throw" && name !== "deep-research-plus") {
      assert.ok(
        out.status === "synth-null" &&
          out.failures.some((x) => x.stage === "synthesize" && x.reason.includes("budget")) &&
          out.ledger.length === KEYS.length &&
          out.researchChecked.includes("Research checked:") &&
          out.gaps.some((g) => g.gap.includes("budget")),
        tag + " synthesis throw degrades with the ledger and a gap",
      );
      if (name === "research-sweep") assert.ok(Array.isArray(out.claims), tag + " keeps claims");
    }
    if (name === "research-sweep" && mode === "triage-throw")
      assert.ok(
        out.statuses.includes("triage-null") && out.failures[0].stage === "triage" && out.report,
        tag + " triage throw degrades",
      );
    if (name === "research-sweep" && mode === "adjudicate-throw")
      assert.ok(
        out.statuses.includes("adjudicate-null") &&
          out.statuses.includes("unreconciled") &&
          out.failures.some((x) => x.stage === "adjudicate") &&
          out.report,
        tag + " adjudicate throw degrades",
      );
    if (name === "research-sweep" && mode === "reconcile-throw")
      assert.ok(
        out.statuses.includes("unreconciled") &&
          out.failures.some((x) => x.stage === "reconcile") &&
          out.report,
        tag + " reconcile throw degrades",
      );
    if (name === "adopt-or-build" && mode === "unpinned") {
      assert.deepEqual(out.unpinned, ["unpinned-1", "unpinned-2"], tag + " flagged");
      assert.deepEqual(out.shortlist, ["owner/tool-x@" + SHA], tag + " never shortlisted");
      assert.equal(new Set(out.scored.map((x) => x.id)).size, 3, tag + " no id collapse");
      assert.ok(
        out.trials.every((t) => t.commit === SHA),
        tag + " never trialed",
      );
    }
    if (name === "research-sweep" && mode === "long-address") {
      assert.ok(trace.synth.includes(args.longUrl), tag + " synthesis keeps the exact address");
      assert.ok(trace.refute.includes(args.longUrl), tag + " verifier reopens the exact address");
    }
    if (name === "research-sweep" && mode === "empty-claims")
      assert.ok(out.statuses.includes("no-load-bearing-claims"), tag + " claimless is unverified");
    if (name === "prior-art-harvest")
      for (const [key, p] of Object.entries(trace.routePrompts)) {
        const external = ["github", "ctx7", "exa", "firecrawl", "last30days"].includes(key);
        assert.equal(
          p.includes("/tmp/target") || p.includes("srcgrp"),
          !external,
          tag + " scope " + key,
        );
      }
    if (name === "adopt-or-build") {
      assert.equal(out.publication, mode === "publish" ? "pending-caller" : "not-requested", tag);
      if (mode === "publish") assert.equal(out.reportPath, "/example/run/report.md", tag);
      else assert.equal(out.reportPath, null, tag);
      for (const [key, p] of Object.entries(trace.routePrompts)) {
        const external = ["github", "ctx7", "exa", "firecrawl", "last30days"].includes(key);
        assert.equal(
          p.includes("private-org/private-repo") ||
            p.includes("Requirements:") ||
            p.includes("runs offline"),
          !external,
          tag + " scope " + key,
        );
        if (!external) {
          assert.ok(
            p.includes("private-org/private-repo") && p.includes("runs offline"),
            tag + " internal scope and requirements " + key,
          );
        }
      }
    }
    if (mode === "missing-verdict")
      assert.ok(out.status === "degraded-sources" && out.unverified[0]?.id === "gap-1");
    if (mode.startsWith("trial-"))
      assert.equal(
        out.trials[0].status,
        {
          "trial-passed": "passed",
          "trial-failed": "failed",
          "trial-contradiction": "needs-isolated-trial",
          "trial-spec-mismatch": "needs-isolated-trial",
          "trial-missing": "needs-isolated-trial",
        }[mode],
      );
    if (name === "deep-research-plus") {
      if (mode === "private-angle" || mode === "all-private-angles") {
        const searched = trace.webPrompts.filter((p) => p.startsWith("## Web Searcher"));
        assert.ok(
          searched.every((p) => !p.includes("fakeuser")),
          tag + " blocked angle not searched",
        );
        assert.equal(searched.length, mode === "private-angle" ? 2 : 0, tag + " searched angles");
        assert.ok(
          out.searchGaps.some((g) => g.stage === "private-detail") &&
            !JSON.stringify(out.searchGaps).includes("fakeuser"),
          tag + " redacted blocked-angle gap",
        );
        if (mode === "all-private-angles") {
          assert.equal(out.status, "web-not-run", tag);
          assert.ok(
            out.routeHits.some((h) => h.route === "local"),
            tag + " route evidence kept",
          );
        }
      }
      if (mode === "coverage")
        assert.deepEqual(
          out.searchGaps.map((g) => g.stage),
          ["search", "fetch"],
        );
      if (mode === "empty-angle")
        assert.ok(
          out.searchGaps.some((g) => g.stage === "search-empty" && g.angle === "middle") &&
            trace.synth.includes("search-empty"),
          tag + " empty angle is a gap passed to synthesis",
        );
      if (mode === "synth-throw")
        assert.ok(
          out.status === "synth-null" &&
            out.synthFailure.includes("budget") &&
            out.confirmed.length > 0 &&
            out.ledger.length === KEYS.length,
          tag + " synthesis throw keeps verified claims",
        );
      if (mode === "undecided")
        assert.ok(!out.stats.confirmed && out.stats.unverified > 0 && !trace.synth);
      if (mode === "url-dedup")
        assert.ok(
          out.stats.urlDupes === 1 &&
            out.sources.some((s) => s.url === "https://example.com/SDK") &&
            out.sources.some((s) => s.url === "https://example.com/sdk") &&
            out.sources.some((s) => s.url === "http://example.com:443/x") &&
            out.sources.some((s) => s.url === "https://example.com/x"),
          tag + " normURL keeps case-sensitive paths and scheme/default-port distinct",
        );
      if (mode === "all-ok") {
        assert.ok(
          trace.verifier.includes(JSON.stringify('An option is "false".')) &&
            trace.synth.includes(JSON.stringify('An option is "false".')),
          tag + " exact quote",
        );
        assert.ok(trace.synth.includes("last30days0"), tag + " route quotas admit final route");
      }
    }
    if (
      [
        "coverage",
        "evaluation",
        "missing-verdict",
        "trial-missing",
        "trial-failed",
        "trial-spec-mismatch",
        "undecided",
        "empty-angle",
        "synth-throw",
        "empty-claims",
        "triage-throw",
        "synth-throw",
        "adjudicate-throw",
        "reconcile-throw",
        "unpinned",
      ].includes(mode)
    )
      assert.notEqual(out.status, "complete", tag);
    cases++;
  }
}

// Duplicate source keys would hide a failed miner behind a successful one: reject them up front.
{
  const src = readFileSync(join(dir, "prior-art-harvest.js"), "utf8").replace(
    /^export const meta\b/m,
    "const meta",
  );
  const dup = {
    ...ARGS["prior-art-harvest"],
    sources: [0, 1].map(() => ARGS["prior-art-harvest"].sources[0]),
  };
  const rejected = await run({
    source: `const fill=${fill.toString()}; const {hooks}=(${mockRuntime.toString()})(${JSON.stringify(dup)},"all-ok"); const {args, agent, parallel, pipeline, phase, log, budget, workflow}=hooks; return await(async()=>{${src}\n})();`,
    limits: { timeoutMs: 10000, memoryLimitBytes: 64 * 1024 * 1024 },
  }).then(
    () => "",
    (e) => String(e && e.message),
  );
  assert.match(rejected, /keys must be unique/, "duplicate source keys are rejected");
  cases++;
}

// Excess vote counts are rejected before starting any agents (OpenAI advisory F5).
{
  const src = readFileSync(join(dir, "deep-research-plus.js"), "utf8").replace(
    /^export const meta\b/m,
    "const meta",
  );
  const badVotes = { ...ARGS["deep-research-plus"], votes: 100 };
  const rejected = await run({
    source: `const fill=${fill.toString()}; const {hooks}=(${mockRuntime.toString()})(${JSON.stringify(badVotes)},"all-ok"); const {args, agent, parallel, pipeline, phase, log, budget, workflow}=hooks; return await(async()=>{${src}\n})();`,
    limits: { timeoutMs: 10000, memoryLimitBytes: 64 * 1024 * 1024 },
  }).then(
    () => "",
    (e) => String(e && e.message),
  );
  assert.match(rejected, /1 <= refutes <= votes <= 9/, "excess votes are rejected");
  cases++;
}

// F1 (OpenAI 7397099345): a private detail in the external query never reaches an external route.
// Fixtures are assembled from pieces so the repo's own privacy and leak scans stay quiet.
{
  const PRIV_PATH = "/Us" + "ers/" + "fakeuser" + "/src/secret-proj";
  const PRIV_HOST = "box." + "tail0000" + ".ts" + ".net";
  const PUBLIC = "public-safe-marker query";
  const EXTERNAL = ["github", "ctx7", "exa", "firecrawl", "last30days"];
  const INTERNAL = KEYS.filter((k) => !EXTERNAL.includes(k));
  const privateArgs = (name, secret) =>
    name === "prior-art-harvest"
      ? { ...ARGS[name], focus: "why does " + secret + " break" }
      : { ...ARGS[name], question: "why does " + secret + " break" };
  for (const name of RESEARCH_WORKFLOWS) {
    const src = readFileSync(join(dir, name + ".js"), "utf8").replace(
      /^export const meta\b/m,
      "const meta",
    );
    for (const [variant, secret, publicQuery] of [
      ["home-path", PRIV_PATH, undefined],
      ["tailnet-host", PRIV_HOST, undefined],
      ["public-query", PRIV_PATH, PUBLIC],
      ["private-public-query", PRIV_PATH, "see " + PRIV_HOST],
      ["credential-url", "https://example.com/x?api" + "_key=" + "abcd1234efgh", undefined],
    ]) {
      const args = privateArgs(name, secret);
      if (publicQuery !== undefined) args.publicQuery = publicQuery;
      const result = await run({
        source: `const fill=${fill.toString()}; const {hooks,trace}=(${mockRuntime.toString()})(${JSON.stringify(args)},"all-ok"); const {args, agent, parallel, pipeline, phase, log, budget, workflow}=hooks; const out=await(async()=>{${src}\n})(); return {out,trace};`,
        limits: { timeoutMs: 10000, memoryLimitBytes: 64 * 1024 * 1024 },
      });
      const tag = name + " [private:" + variant + "]";
      assert.equal(result.status, "completed", tag);
      const { out, trace } = result.value;
      const blocked = variant !== "public-query";
      for (const key of INTERNAL)
        assert.ok(trace.routePrompts[key], tag + " internal " + key + " ran");
      for (const key of EXTERNAL) {
        if (blocked) {
          assert.equal(trace.routePrompts[key], undefined, tag + " external " + key + " not run");
          assert.ok(
            out.researchChecked.includes(
              key + " failed (not run: question contains private detail",
            ),
            tag + " " + key + " recorded failed",
          );
        } else {
          assert.ok(
            trace.routePrompts[key].includes(PUBLIC),
            tag + " " + key + " gets publicQuery",
          );
          assert.ok(!trace.routePrompts[key].includes("fakeuser"), tag + " " + key + " no private");
          assert.ok(out.researchChecked.includes(key + " used"), tag + " " + key + " used");
        }
      }
      assert.ok(!out.researchChecked.includes("fakeuser"), tag + " footer never echoes the path");
      assert.ok(!out.researchChecked.includes("tail0000"), tag + " footer never echoes the host");
      assert.ok(
        !out.researchChecked.includes("abcd1234efgh"),
        tag + " footer never echoes the key",
      );
      for (const prompt of trace.webPrompts)
        assert.ok(
          !prompt.includes("fakeuser") &&
            !prompt.includes("tail0000") &&
            !prompt.includes("abcd1234efgh"),
          tag + " web angle prompt carries no private detail",
        );
      if (name === "deep-research-plus") {
        if (blocked) {
          assert.equal(trace.webPrompts.length, 0, tag + " web angles not run");
          assert.equal(out.status, "web-not-run", tag);
          assert.ok(
            out.routeHits.some((h) => h.route === "local") &&
              out.routeHits.every((h) => !EXTERNAL.includes(h.route)),
            tag + " internal route evidence kept",
          );
        } else
          assert.ok(
            trace.webPrompts.some((p) => p.includes(PUBLIC)),
            tag + " web angles use publicQuery",
          );
        // Codex P1: internal-route evidence is verified with internal tools only.
        const voterFor = (route) =>
          trace.voters.filter((p) => p.includes("example.org/" + route + "/"));
        if (!blocked) {
          assert.ok(voterFor("local").length, tag + " internal route claim reached voters");
          assert.ok(
            voterFor("local").every((p) => p.includes("INTERNAL EVIDENCE: no external services")),
            tag + " internal claim voters stay internal",
          );
          assert.ok(
            voterFor("github").every((p) => !p.includes("INTERNAL EVIDENCE")),
            tag + " external claim voters unchanged",
          );
        }
      }
      cases++;
    }
  }
  // A clean question runs every route: the all-ok mode above asserts each one is used.
  const src = readFileSync(join(dir, "research-sweep.js"), "utf8").replace(
    /^export const meta\b/m,
    "const meta",
  );
  const badArgs = { ...ARGS["research-sweep"], publicQuery: 7 };
  const rejected = await run({
    source: `const fill=${fill.toString()}; const {hooks}=(${mockRuntime.toString()})(${JSON.stringify(badArgs)},"all-ok"); const {args, agent, parallel, pipeline, phase, log, budget, workflow}=hooks; return await(async()=>{${src}\n})();`,
    limits: { timeoutMs: 10000, memoryLimitBytes: 64 * 1024 * 1024 },
  }).then(
    () => "",
    (e) => String(e && e.message),
  );
  assert.match(
    rejected,
    /publicQuery must be a non-empty string/,
    "non-string publicQuery rejected",
  );
  cases++;
}

// Direct cases for the shared route ledger (the ROUTES block, run in a plain function scope).
{
  const block = readFileSync(join(root, "tasks/doctor/research-routes.block.js"), "utf8");
  const load = new Function(
    "agent",
    "parallel",
    `${block}\nreturn { ROUTES, routeLedger, routeHitsByRank, runRoutes, researchChecked, ledgerProof, privateDetail };`,
  );
  const lib = load(
    async () => null,
    (thunks) => Promise.all(thunks.map((f) => f())),
  );
  // a: each private-detail kind is recognized; plain research wording is not.
  assert.deepEqual(lib.privateDetail("/ho" + "me/someone/x"), ["home path"]);
  assert.deepEqual(lib.privateDetail("/home/runner/work/x and /home/linuxbrew/.linuxbrew"), []);
  assert.deepEqual(
    lib.privateDetail(
      "https://docs.example.com/home/getting-started and https://example.org/Users/guide",
    ),
    [],
  );
  assert.deepEqual(lib.privateDetail("open file:///Us" + "ers/someone/x"), ["home path"]);
  assert.deepEqual(lib.privateDetail("(/ho" + "me/someone)"), ["home path"]);
  // R8 F15: relative, nested and file://host paths are still private.
  for (const p of [
    "../../Us" + "ers/someone/proj",
    "file://localhost/Us" + "ers/someone/x",
    "/System/Volumes/Data/Us" + "ers/someone/x",
  ])
    assert.deepEqual(lib.privateDetail("see " + p), ["home path"], p);
  assert.deepEqual(lib.privateDetail("ssh " + "100.101.2.3"), ["tailnet address"]);
  assert.deepEqual(lib.privateDetail("token " + "gh" + "p_" + "abcdEFGH1234abcdEFGH12"), ["token"]);
  assert.deepEqual(lib.privateDetail("Bear" + "er " + "a1B2c3D4e5F6g7H8i9J0k"), ["token"]);
  assert.deepEqual(lib.privateDetail("How does Bearer authentication work?"), []);
  assert.deepEqual(lib.privateDetail("GET /x?" + "tok" + "en=" + "abcd1234efgh"), [
    "credential parameter",
  ]);
  assert.deepEqual(lib.privateDetail("GET /x?token=${TOKEN}"), []);
  assert.deepEqual(
    lib.privateDetail("does mise support task-level env with risk-free sk-learn?"),
    [],
  );
  assert.deepEqual(lib.privateDetail("100.1.2.3 and 10.0.0.1"), []);
  cases++;
  await lib.runRoutes("alpha beta gamma", "", "Test");
  const hit = { url: "https://example.org/x", title: "t", quote: "q" };
  const base = (key, over = {}) => ({
    route: key,
    status: "OK",
    summary: "s",
    hits: [hit],
    controlIndex: -1,
    controlHit: false,
    queryWordIndices: [0, 2],
    queryOperation: 0,
    remediation: "",
    ...over,
  });
  const ledgerFor = (overrides) =>
    lib.routeLedger(lib.ROUTES.map((r) => overrides[r.key] || base(r.key)));
  const row = (ledger, key) => ledger.find((l) => l.key === key);

  // b: used, no-hit and failed stay distinct in the receipt, with hit count and safe query terms.
  const mixed = ledgerFor({
    local: base("local", { hits: [], controlIndex: 0, controlHit: true }),
    qmd: base("qmd", { status: "FAILED", hits: [], remediation: "fix it" }),
  });
  assert.deepEqual(
    ["local", "qmd", "openwiki"].map((k) => row(mixed, k).outcome),
    ["no-hit", "failed", "used"],
  );
  const proof = lib.ledgerProof(row(mixed, "openwiki"));
  assert.equal(proof.hitCount, 1);
  assert.deepEqual(proof.queryTerms, ["alpha", "gamma"]);
  const footer = lib.researchChecked(mixed);
  assert.ok(
    footer.includes("local no-hit; qmd failed (") && footer.includes("openwiki used;"),
    "footer keeps used/no-hit/failed apart",
  );
  cases++;

  // c: a zero needs a control bound to the same operation.
  const zero = (key, over) => base(key, { hits: [], controlHit: true, ...over });
  const bound = ledgerFor({
    local: zero("local", { queryOperation: 0, controlIndex: 1 }),
    firecrawl: zero("firecrawl", { queryOperation: 0, controlIndex: 1 }),
    github: zero("github", { queryOperation: 1, controlIndex: 0 }),
    exa: zero("exa", { queryOperation: 0, controlIndex: 0 }),
  });
  for (const key of ["local", "firecrawl", "github"])
    assert.equal(row(bound, key).outcome, "failed", key + " control is a different operation");
  assert.match(row(bound, "local").detail, /same operation/);
  assert.equal(row(bound, "exa").outcome, "no-hit", "same-operation control accepted");
  assert.equal(row(bound, "exa").controlBound, true);
  cases++;

  // d: a reply for another route is never credited.
  const wrong = ledgerFor({ history: base("github") });
  assert.equal(row(wrong, "history").outcome, "failed");
  assert.equal(row(wrong, "history").hitCount, 0);
  assert.match(row(wrong, "history").detail, /identity mismatch/);
  cases++;

  // e: FAILED routes never supply hits to the ledger or routeHitsByRank.
  const failedWithHits = ledgerFor({
    exa: base("exa", { status: "FAILED", hits: [hit], remediation: "api error" }),
  });
  assert.equal(row(failedWithHits, "exa").outcome, "failed");
  assert.equal(row(failedWithHits, "exa").hitCount, 0);
  assert.equal(row(failedWithHits, "exa").hits.length, 0);
  assert.ok(
    lib.routeHitsByRank(failedWithHits, 20).every((h) => h.route !== "exa"),
    "FAILED route hits excluded from routeHitsByRank",
  );
  assert.deepEqual(
    lib.routeHitsByRank([{ key: "exa", status: "FAILED", hits: [hit] }], 20),
    [],
    "routeHitsByRank filters non-OK rows defensively",
  );
  cases++;
}
console.log(`ok: ${cases} isolated cases across ${RESEARCH_WORKFLOWS.length} research workflows`);
