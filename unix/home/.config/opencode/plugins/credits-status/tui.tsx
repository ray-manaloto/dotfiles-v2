// OpenCode TUI plugin: AI-credits segment in the prompt footer status row.
//
// Reads ONLY the collector's 0600 cache file directly (no shell, no
// network, no subprocess): OpenCode has no shell statusline command, and
// the TUI plugin API (opencode.ai/docs/build/plugins/cli) documents no
// shell execution for slots, so the JSON is parsed here with the shared
// formatter in ./format.ts. Cache file: $CREDITS_CACHE_FILE or
// $XDG_STATE_HOME/dotfiles-v2/credits/cache.json (the collector refreshes
// it every 10 minutes via pitchfork; see docs/credits-statusline.md).
//
// Live slot wiring is [U] until verified in a running OpenCode TUI: the
// `prompt.footer.status` append slot and the `./plugins/credits-status`
// entry in cli.json follow the documented V2 API (a TUI-only package is
// registered in cli.json, not opencode.json), but the global config-dir
// plugin path has no local precedent in this repo. A failure here must
// never break the TUI: every read/parse error renders nothing. The slot
// registers unconditionally so a cache first written after startup still
// appears; render re-reads the cache (mtime-memoised) on every frame.
import { Plugin } from "@opencode/plugin/tui";
import { readFileSync, statSync } from "node:fs";
import { formatCredits, type CreditsCache } from "./format.ts";

function cachePath(): string {
  const env = (globalThis as { process?: { env?: Record<string, string | undefined> } }).process
    ?.env;
  const override = env?.CREDITS_CACHE_FILE;
  if (override) return override;
  const stateHome = env?.XDG_STATE_HOME || `${env?.HOME ?? ""}/.local/state`;
  return `${stateHome}/dotfiles-v2/credits/cache.json`;
}

let memo: { path: string; mtimeMs: number; text: string } | null = null;

function readCreditsText(): string {
  const path = cachePath();
  try {
    const { mtimeMs } = statSync(path);
    if (memo && memo.path === path && memo.mtimeMs === mtimeMs) return memo.text;
    const raw = readFileSync(path, "utf8");
    const cache = JSON.parse(raw) as CreditsCache;
    const text = formatCredits(cache, Date.now() / 1000);
    memo = { path, mtimeMs, text };
    return text;
  } catch {
    memo = null;
    return "";
  }
}

export default Plugin.define({
  id: "dotfiles.credits-status",
  setup(context) {
    return context.ui.slot({
      append: "prompt.footer.status",
      render: () => <text>{readCreditsText() || "credits unavailable"}</text>,
    });
  },
});
