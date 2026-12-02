// Exercise the published workflows with deterministic agent replies inside isolated QuickJS guests.
import assert from "node:assert/strict";
import { run } from "run";
import { RESEARCH_WORKFLOWS } from "./workflow-names.mjs";
import { readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const dir = join(root, ".claude/workflows");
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
    links: ["https://example.com/a#first", "https://example.com/a#second"],
  },
  "adopt-or-build": {
    question: "is there a tool for Y?",
    requirements: [
      { id: "R1", text: "does Y" },
      { id: "R2", text: "runs offline" },
    ],
    groups: [{ key: "g", title: "G", items: ["tool-x"] }],
  },
  "prior-art-harvest": {
    target: "/tmp/target",
    sources: [{ key: "s", paths: ["/tmp/s"], note: "n" }],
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
  const trace = { calls: 0, rules: true, critic: "", verifier: "", synth: "", reader: "" };
  const checked = "Research checked: ";
  async function agent(prompt, opts = {}) {
    trace.calls++;
    const label = opts.label;
    const value = opts.schema ? fill(opts.schema) : "study";
    if (label.startsWith("route:")) {
      const key = label.slice(6);
      trace.rules &&= prompt.includes("Read-only: never edit repo files");
      if (mode === "missing-route" && key === "qmd") return null;
      return {
        ...value,
        route: key,
        status: "OK",
        hits:
          mode === "unarmed"
            ? [{ url: " ", title: "x", quote: "x" }]
            : Array.from({ length: 8 }, (_, i) => ({
                url: `https://example.org/${key}/${i}`,
                title: key + i,
                claim: key + i,
                quote: 'An option is "false".',
              })),
        controlIndex: 0,
        queryWordIndices: [0],
        controlHit: false,
      };
    }
    if (label === "critic") {
      trace.critic = prompt;
      return value;
    }
    if (label === "scope")
      return { angles: ["first", "middle", "last"].map((label) => ({ label, query: label })) };
    if (label.startsWith("search:"))
      return mode === "coverage" && label === "search:middle"
        ? null
        : {
            results: [
              { url: "https://example.com/" + label.slice(7), title: label, relevance: "high" },
            ],
          };
    if (label.startsWith("fetch:"))
      return mode === "coverage" && label.endsWith("/last") ? null : { ...value, fetched: true };
    if (/^v[0-9]+:/.test(label)) {
      if (prompt.includes("An option is ")) trace.verifier = prompt;
      return mode === "undecided"
        ? label.startsWith("v2:")
          ? null
          : { ...value, refuted: label.startsWith("v0:") }
        : { ...value, refuted: false };
    }
    if (label === "triage") return { read: [], unverifiedEmpty: [] };
    if (label.startsWith("read:")) {
      trace.reader = prompt;
      return mode === "coverage" ? null : { claims: [], readUrls: args.links };
    }
    if (label.startsWith("refute:"))
      return {
        ...value,
        refuted: mode === "corrected" || mode === "unreconciled",
        misleading: false,
      };
    if (label === "reconcile")
      return mode === "unreconciled"
        ? null
        : { report: "corrected\n" + prompt.match(/Research checked: [^\n]+/)[0] + "\nnote" };
    if (label.startsWith("eval:")) {
      if (mode === "evaluation" && label === "eval:g") return null;
      return label === "eval:g"
        ? {
            candidates: [
              {
                ...value.candidates[0],
                id: "tool-x",
                listedName: "tool-x",
                repo: "owner/tool-x",
                commit: "fixed-revision",
              },
            ],
            notFound: [],
          }
        : { candidates: [], notFound: [] };
    }
    if (label === "verify:tool-x") return { ...value, id: "tool-x", reuse: "adopt" };
    if (label.startsWith("harvest:"))
      return { ...value, features: [{ ...value.features[0], target_status: "missing" }] };
    if (label === "verify:s")
      return {
        items: mode === "missing-verdict" ? [] : [{ ...value.items[0], id: "gap-1", name: "x" }],
      };
    if (label === "synthesize") {
      trace.synth = prompt;
      const footer = prompt.split("\n").find((line) => line.startsWith(checked));
      if (typeof value !== "object") return "draft\n" + footer + "\nnotes\n" + footer;
      if ("report" in value) return { ...value, report: "draft\n" + footer + "\nnotes" };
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
  "research-sweep": ["coverage", "corrected", "unreconciled"],
  "adopt-or-build": [
    "evaluation",
    "trial-missing",
    "trial-failed",
    "trial-contradiction",
    "trial-passed",
  ],
  "prior-art-harvest": ["missing-verdict"],
  "deep-research-plus": ["coverage", "undecided"],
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
      if (mode !== "trial-missing")
        args.trialReceipts = [
          {
            format: "research-trial-v1",
            id: "tool-x",
            repo: "owner/tool-x",
            commit: "fixed-revision",
            image: "sha256:" + "a".repeat(64),
            argv: ["example"],
            exitCode: mode === "trial-failed" ? 1 : 0,
            timedOut: mode === "trial-contradiction",
            cleaned: true,
          },
        ];
    }
    if (mode === "corrected") args.reportPath = "/example/report.md";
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
            (mode === "unarmed" || (mode === "missing-route" && key === "qmd") ? "FAILED" : "OK"),
        ),
        tag + " " + key,
      );
    assert.ok(trace.calls >= 10 && trace.rules, tag + " route fanout");
    const report = out.report ?? out.synthesis ?? out.caveats;
    assert.equal(report.split("\n").at(-1), checked, tag + " last line");
    assert.equal(
      report.split("\n").filter((line) => line.startsWith("Research checked:")).length,
      1,
      tag + " unique footer",
    );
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
    }
    if (mode === "evaluation") assert.deepEqual(out.missingGroups, ["g"]);
    if (mode === "missing-verdict")
      assert.ok(out.status === "degraded-sources" && out.unverified[0]?.id === "gap-1");
    if (mode.startsWith("trial-"))
      assert.equal(
        out.trials[0].status,
        {
          "trial-passed": "passed",
          "trial-failed": "failed",
          "trial-contradiction": "needs-isolated-trial",
          "trial-missing": "needs-isolated-trial",
        }[mode],
      );
    if (name === "deep-research-plus") {
      if (mode === "coverage")
        assert.deepEqual(
          out.searchGaps.map((g) => g.stage),
          ["search", "fetch"],
        );
      if (mode === "undecided")
        assert.ok(!out.stats.confirmed && out.stats.unverified > 0 && !trace.synth);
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
        "undecided",
      ].includes(mode)
    )
      assert.notEqual(out.status, "complete", tag);
    cases++;
  }
}
console.log(`ok: ${cases} isolated cases across ${RESEARCH_WORKFLOWS.length} research workflows`);
