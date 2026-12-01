// Dry-run every .claude/workflows/*.js against a mock Workflow runtime (no real agents, no network).
//   node tasks/doctor/smoke-workflows.mjs
// agent() answers each schema with a minimal valid object (enums take their first value, arrays get one item or
// minItems), so each script runs end to end. Asserts: the script returns, its result carries a Research checked line
// naming all nine routes, a null route agent turns into a FAILED entry (never a skip), and no route:* agent() call is
// made with a prompt that lacks the route rules (checked for route:* calls only). This proves control flow and wiring, not research quality.
import { readFileSync, readdirSync } from "node:fs";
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
    links: ["https://example.com/a"],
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

const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const problems = [];
for (const f of readdirSync(dir)
  .filter((n) => n.endsWith(".js"))
  .sort()) {
  const name = f.replace(/\.js$/, "");
  for (const mode of ["all-ok", "route-agent-dies", "unarmed-zero", "control-miss", "flagged"]) {
    const src = readFileSync(join(dir, f), "utf8").replace(/^export const meta\b/m, "const meta");
    let calls = 0;
    let nulled = 0;
    const agent = async (prompt, opts = {}) => {
      calls++;
      if (typeof prompt !== "string" || !prompt.trim())
        throw new Error("agent() needs a non-empty prompt");
      if (
        String(opts.label).startsWith("route:") &&
        !prompt.includes("Read-only: never edit repo files")
      )
        problems.push(`${f} [${mode}]: route prompt ${opts.label} lacks the shared route rules`);
      if (mode === "route-agent-dies" && opts.label === "route:qmd") {
        nulled++;
        return null;
      }
      if (
        mode === "flagged" &&
        opts.schema &&
        opts.schema.properties &&
        opts.schema.properties.refuted
      )
        return { ...fill(opts.schema), refuted: true };
      if (mode === "unarmed-zero" && String(opts.label).startsWith("route:"))
        return { ...fill(opts.schema), status: "OK", hits: [], control: "none" };
      if (mode === "control-miss" && String(opts.label).startsWith("route:"))
        return {
          ...fill(opts.schema),
          status: "OK",
          hits: [],
          control: "a real control query that returned nothing",
          controlHit: false,
        };
      return opts.schema ? fill(opts.schema) : "text";
    };
    const parallel = async (thunks) =>
      Promise.all(
        thunks.map((t) =>
          Promise.resolve()
            .then(t)
            .catch(() => null),
        ),
      );
    const pipeline = async (items, ...stages) =>
      Promise.all(
        items.map((it, i) =>
          (async () => {
            try {
              let v = it;
              for (const st of stages) v = await st(v, it, i);
              return v;
            } catch {
              return null;
            }
          })(),
        ),
      );
    const hooks = {
      args: ARGS[name],
      agent,
      parallel,
      pipeline,
      phase() {},
      log() {},
      budget: { total: null, spent: () => 0, remaining: () => Infinity },
      workflow: async () => null,
    };
    const tag = `${f} [${mode}]`;
    let out;
    try {
      out = await new AsyncFunction(...Object.keys(hooks), src)(...Object.values(hooks));
    } catch (err) {
      problems.push(`${tag}: threw ${err && err.message}`);
      continue;
    }
    const line = out && out.researchChecked;
    if (typeof line !== "string" && out && typeof out.summary === "string") {
      /* deep-research summary also embeds the line */
    }
    const text = JSON.stringify(out || {});
    if (!/Research checked: /.test(text))
      problems.push(`${tag}: result has no Research checked line`);
    const checked = (text.match(/Research checked: [^"]*/) || [""])[0];
    for (const k of KEYS)
      if (!new RegExp(`\\b${k} (OK|FAILED)`).test(checked))
        problems.push(`${tag}: Research checked lacks route ${k}`);
    if (mode === "route-agent-dies" && !/qmd FAILED/.test(checked))
      problems.push(`${tag}: a dead route agent was not reported as FAILED`);
    if (mode === "flagged" && name === "research-sweep" && !/unreconciled/.test(text))
      problems.push(`${tag}: flagged claims were neither reconciled nor reported unreconciled`);
    if (mode === "unarmed-zero" || mode === "control-miss")
      for (const k of KEYS)
        if (!new RegExp(`\\b${k} FAILED`).test(checked))
          problems.push(`${tag}: unarmed zero on ${k} was not downgraded to FAILED`);
    if (mode === "all-ok" && /FAILED/.test(checked))
      problems.push(`${tag}: all-ok run reported FAILED: ${checked.slice(0, 200)}`);
    if (calls < 10) problems.push(`${tag}: only ${calls} agent calls (routes did not fan out)`);
    if (mode === "route-agent-dies" && !nulled)
      problems.push(`${tag}: harness never nulled route:qmd (label changed?)`);
  }
}
if (problems.length) {
  console.error(problems.map((p) => `FAIL ${p}`).join("\n"));
  process.exit(1);
}
console.log(`ok: ${Object.keys(ARGS).length} workflows ran end to end against the mock runtime`);
