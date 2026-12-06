// Validate the published research entry points (parse, meta literal, shared ROUTES block) and every other
// .claude/workflows/*.js script (parse, meta literal, phases, runtime-forbidden APIs). With --sync, splice the route block.
import { existsSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
const { parse } = await import(
  new URL("./.deps/node_modules/acorn/dist/acorn.mjs", import.meta.url).href
);
import { RESEARCH_WORKFLOWS } from "./workflow-names.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, "../..");
const dirFlag = process.argv.indexOf("--dir");
// --dir <path> checks another workflows directory (a known-bad fixture for red/green proof); never with --sync.
const dir = dirFlag > 0 ? resolve(process.argv[dirFlag + 1]) : join(root, ".claude/workflows");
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
if (sync && dirFlag > 0) throw Error("--dir cannot be combined with --sync");
function callsIdentifier(node, id) {
  if (!node || typeof node.type !== "string") return false;
  if (
    node.type === "CallExpression" &&
    node.callee.type === "Identifier" &&
    node.callee.name === id
  )
    return true;
  for (const v of Object.values(node))
    for (const c of Array.isArray(v) ? v : [v]) if (c && callsIdentifier(c, id)) return true;
  return false;
}
function literal(node) {
  if (node.type === "Literal" && ["string", "number", "boolean"].includes(typeof node.value))
    return node.value;
  if (node.type === "ArrayExpression") return node.elements.map(literal);
  if (node.type === "ObjectExpression") {
    const value = Object.create(null);
    for (const p of node.properties) {
      if (p.type !== "Property" || p.computed || p.method || p.shorthand || p.kind !== "init")
        throw Error("expected a literal property");
      const key = p.key.type === "Identifier" ? p.key.name : literal(p.key);
      if (Object.hasOwn(value, key)) throw Error("duplicate property");
      value[key] = literal(p.value);
    }
    return value;
  }
  throw Error("expected an object, array or scalar literal");
}
const problems = [];
const others = readdirSync(dir)
  .filter((f) => f.endsWith(".js"))
  .map((f) => f.slice(0, -3))
  .filter((n) => !RESEARCH_WORKFLOWS.includes(n))
  .sort();
for (const name of [...RESEARCH_WORKFLOWS, ...others]) {
  const research = RESEARCH_WORKFLOWS.includes(name);
  const f = name + ".js";
  const path = join(dir, f);
  if (!existsSync(path)) {
    problems.push(`${f}: missing published research workflow`);
    continue;
  }
  let src = readFileSync(path, "utf8");
  const fail = (m) => problems.push(`${f}: ${m}`);

  if (sync && research) {
    const placeholder = "//@@ROUTES@@";
    const b = src.indexOf(BEGIN);
    const e = src.indexOf(END);
    if (src.includes(placeholder)) src = src.replace(placeholder, () => canonical);
    else if (b >= 0 && e > b)
      src =
        src.slice(0, b) +
        canonical +
        src.slice(src.indexOf("\n", e) === -1 ? src.length : src.indexOf("\n", e));
    writeFileSync(path, src);
  }

  let meta;
  let ast;
  try {
    ast = parse(src, {
      ecmaVersion: "latest",
      sourceType: "module",
      allowReturnOutsideFunction: true,
    });
    const exports = ast.body.filter((s) => s.type === "ExportNamedDeclaration");
    if (exports.length !== 1) throw Error("expected one named export");
    const decl = exports[0].declaration;
    if (
      decl?.type !== "VariableDeclaration" ||
      decl.kind !== "const" ||
      decl.declarations.length !== 1 ||
      decl.declarations[0].id.name !== "meta"
    )
      throw Error("expected export const meta");
    meta = literal(decl.declarations[0].init);
    if (!Array.isArray(meta?.phases)) throw Error("expected literal metadata object with phases");
  } catch (err) {
    fail(`invalid workflow syntax or metadata: ${err.message}`);
    continue;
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
  // A dcg block must never be retried through a script file (owner rule); only a different command is allowed.
  // Match the instruction (a sentence naming dcg and `bash <file>`), not an explicit prohibition of it.
  // dcg is matched per line, `bash <file>` and the prohibition per clause (split on . ; ,).
  for (const line of src.split("\n"))
    for (const clause of /dcg/i.test(line) ? line.split(/[.;,]\s/) : [])
      if (/bash <file>/i.test(clause) && !/\b(never|do not|don't|must not)\b/i.test(clause))
        fail("tells agents to retry a dcg-blocked command through a script file (bash <file>)");

  // research-sweep is the nested child of other workflows; a child may not call workflow().
  // Walk the AST: a regex misses `workflow ()` and `workflow /* c */ (`, and trips on strings and comments.
  if (name === "research-sweep" && ast && callsIdentifier(ast, "workflow"))
    fail("research-sweep is run nested and must not call workflow()");
  if (!research) continue;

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
  if (!src.slice(e + END.length).includes("criticPrompt(")) fail("no completeness critic call");
}

if (problems.length) {
  console.error(problems.map((p) => `FAIL ${p}`).join("\n"));
  process.exit(1);
}
console.log(
  `ok: ${RESEARCH_WORKFLOWS.length} research workflows (ROUTES block identical) and ${others.length} other workflows parse with literal meta`,
);
