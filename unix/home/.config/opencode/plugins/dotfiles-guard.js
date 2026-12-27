// Fail-closed dotfiles-v2 OpenCode v2 plugin enforcing fixed repo bans and dcg
// (paired with canonical dcg-guard.js so `dcg doctor` stays green while missing
// `dcg` or narrowed PATHs fail closed instead of failing open).
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

function resolveGuardScript() {
  const candidates = [];
  if (process.env.DOTFILES_PRETOOL_GUARD) {
    candidates.push(process.env.DOTFILES_PRETOOL_GUARD);
  }
  if (process.env.MISE_CONFIG_DIR) {
    candidates.push(path.join(process.env.MISE_CONFIG_DIR, "lib", "harness_pretool_guard.py"));
  }
  const home = process.env.HOME || os.homedir();
  if (home) {
    candidates.push(path.join(home, ".config", "mise", "lib", "harness_pretool_guard.py"));
  }
  try {
    const realSelf = fs.realpathSync(fileURLToPath(import.meta.url));
    candidates.push(
      path.resolve(path.dirname(realSelf), "../../mise/lib/harness_pretool_guard.py"),
    );
  } catch {
    // Ignore resolution errors and fall through to fail-closed denial below.
  }
  for (const candidate of candidates) {
    try {
      if (candidate && fs.statSync(candidate).isFile()) return candidate;
    } catch {
      // Try next candidate.
    }
  }
  return null;
}

function resolvePythonBin() {
  const probe = spawnSync("python3", ["--version"], { encoding: "utf8", timeout: 2000 });
  if (probe && !probe.error && probe.status === 0) return "python3";
  if (fs.existsSync("/usr/bin/python3")) return "/usr/bin/python3";
  return null;
}

function runGuard(event) {
  const tool = typeof event?.tool === "string" ? event.tool : "";
  const input =
    event && typeof event.input === "object" && event.input !== null && !Array.isArray(event.input)
      ? event.input
      : null;
  if (!tool) {
    throw new Error("Blocked by opencode pretool-guard: tool hook event missing tool name.");
  }
  if (input === null) {
    throw new Error(
      `Blocked by opencode pretool-guard: tool hook input for ${JSON.stringify(tool)} must be an object.`,
    );
  }

  const guardPath = resolveGuardScript();
  if (!guardPath) {
    throw new Error(
      "Blocked by opencode pretool-guard: harness_pretool_guard.py not found; run `mise dot apply`.",
    );
  }
  const py = resolvePythonBin();
  if (!py) {
    throw new Error(
      "Blocked by opencode pretool-guard: python3 not found; cannot verify tool call.",
    );
  }

  const cwd =
    typeof input.workdir === "string" && input.workdir.trim().length > 0
      ? input.workdir
      : process.cwd();
  const payload = JSON.stringify({ tool_name: tool, tool_input: input, cwd });

  const result = spawnSync(py, ["-I", "-B", guardPath, "--harness", "opencode"], {
    input: payload,
    encoding: "utf8",
    timeout: 10000,
  });

  if (!result || result.error || result.signal || result.status !== 0) {
    const detail = result?.error
      ? String(result.error)
      : result?.signal
        ? `killed by ${result.signal}`
        : `exit ${result?.status ?? "unknown"}`;
    throw new Error(`Blocked by opencode pretool-guard: guard execution failed (${detail}).`);
  }

  const stdout = (result.stdout || "").trim();
  if (!stdout) {
    throw new Error("Blocked by opencode pretool-guard: guard produced empty output.");
  }
  let parsed;
  try {
    parsed = JSON.parse(stdout);
  } catch (err) {
    throw new Error(`Blocked by opencode pretool-guard: invalid guard JSON (${err}).`);
  }
  if (!parsed || typeof parsed !== "object") {
    throw new Error("Blocked by opencode pretool-guard: guard JSON must be an object.");
  }
  const hso = parsed.hookSpecificOutput;
  if (
    hso &&
    typeof hso === "object" &&
    hso.permissionDecision &&
    hso.permissionDecision !== "allow"
  ) {
    throw new Error(hso.permissionDecisionReason || "Blocked by opencode pretool-guard.");
  }
}

export default {
  id: "dotfiles-guard",
  async setup(ctx) {
    if (typeof ctx?.tool?.hook !== "function") {
      throw new Error(
        "[dotfiles-guard] Incompatible OpenCode v2 tool hook API; command protection could not be activated.",
      );
    }
    await ctx.tool.hook("execute.before", async (event) => {
      runGuard(event);
    });
  },
};
