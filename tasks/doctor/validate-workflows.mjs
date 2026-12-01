// Validate .claude/workflows/*.js without running them (the Workflow runtime is not available to hooks).
//   node tasks/doctor/validate-workflows.mjs          check (exit 1 on any problem)
//   node tasks/doctor/validate-workflows.mjs --sync   splice the canonical ROUTES block into each workflow
// Checks per file: parses as an async function body (top-level await/return allowed, `export` stripped),
// `export const meta` is a pure literal with name, description, whenToUse and phases, every phase('X') title
// exists in meta.phases, the BEGIN/END ROUTES block is byte-identical to research-routes.block.js, and each
// of the nine canonical route keys is present. Only syntax is checked; behaviour needs a real Workflow run.
import { readFileSync, readdirSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, "../..");
const dir = join(root, ".claude/workflows");
const canonical = readFileSync(join(here, "research-routes.block.js"), "utf8").replace(/\n$/, "");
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
const BEGIN = "// BEGIN ROUTES";
const END = "// END ROUTES";
const sync = process.argv.includes("--sync");
const HOOKS = ["args", "agent", "parallel", "pipeline", "phase", "log", "budget", "workflow"];

const problems = [];
const files = readdirSync(dir)
  .filter((f) => f.endsWith(".js"))
  .sort();
if (!files.length) problems.push(`${dir}: no workflow files`);

for (const f of files) {
  const path = join(dir, f);
  let src = readFileSync(path, "utf8");
  const fail = (m) => problems.push(`${f}: ${m}`);

  if (sync) {
    const placeholder = "//@@ROUTES@@";
    const b = src.indexOf(BEGIN);
    const e = src.indexOf(END);
    if (src.includes(placeholder)) src = src.replace(placeholder, canonical);
    else if (b >= 0 && e > b)
      src =
        src.slice(0, b) +
        canonical +
        src.slice(src.indexOf("\n", e) === -1 ? src.length : src.indexOf("\n", e));
    writeFileSync(path, src);
  }

  // 1. parse
  const body = src.replace(/^export const meta\b/m, "const meta");
  try {
    new vm.Script(`(async function (${HOOKS.join(", ")}) {\n${body}\n})`, { filename: f });
  } catch (err) {
    fail(`does not parse: ${err.message}`);
    continue;
  }

  // 2. meta is a pure literal
  const m = src.match(/^export const meta = (\{[\s\S]*?\n\});?\n/m);
  let meta = null;
  if (!m) fail("no `export const meta = {...}` at top level");
  else {
    try {
      meta = vm.runInNewContext(`(${m[1]})`, Object.create(null), { timeout: 100 });
    } catch (err) {
      fail(`meta is not a pure literal: ${err.message}`);
    }
  }
  if (meta) {
    for (const k of ["name", "description", "whenToUse"])
      if (typeof meta[k] !== "string" || !meta[k].trim()) fail(`meta.${k} missing`);
    if (meta.name && `${meta.name}.js` !== f)
      fail(`meta.name "${meta.name}" does not match the file name`);
    const titles = new Set((meta.phases || []).map((p) => p.title));
    if (!titles.size) fail("meta.phases missing");
    for (const t of src.matchAll(/\bphase\(["']([^"']+)["']\)/g))
      if (!titles.has(t[1])) fail(`phase('${t[1]}') has no meta.phases entry`);
    for (const t of titles)
      if (
        !src.includes(`phase('${t}')`) &&
        !src.includes(`phase("${t}")`) &&
        !src.includes(`phase: '${t}'`) &&
        !src.includes(`phase: "${t}"`)
      )
        fail(`meta phase '${t}' is never entered`);
  }
  if (/Date\.now\(|Math\.random\(|new Date\(\)/.test(src.replace(/\/\/.*$/gm, "")))
    fail("uses Date.now/Math.random/argless new Date (they throw in the Workflow runtime)");
  if (/^\s*(import\s|require\()/m.test(src)) fail("imports are not available in workflow scripts");

  // 3. shared ROUTES block
  const b = src.indexOf(BEGIN);
  const e = src.indexOf(END);
  if (b < 0 || e < b) fail("missing BEGIN/END ROUTES block (run with --sync)");
  else {
    const eol = src.indexOf("\n", e);
    const block = src.slice(b, eol === -1 ? src.length : eol);
    if (block !== canonical)
      fail("ROUTES block differs from tasks/doctor/research-routes.block.js (run with --sync)");
  }
  for (const k of KEYS)
    if (!new RegExp(`key: ["']${k}["']`).test(src)) fail(`route key '${k}' missing`);
  if (!src.includes("Research checked")) fail('no "Research checked" line');
  if ((src.match(/criticPrompt\(/g) || []).length < 1) fail("no completeness critic call");
}

if (problems.length) {
  console.error(problems.map((p) => `FAIL ${p}`).join("\n"));
  process.exit(1);
}
console.log(`ok: ${files.length} workflows parse, meta literal, ROUTES block identical`);
