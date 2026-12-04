/** One line of `~/.local/bin/claude-where` output; every field may be empty. */
export type Where = {
  role: string;
  kind: string;
  node: string;
  ip: string;
  tailnet: string;
  worktree: string;
  /** The checkout's absolute top-level path (linked worktree or main checkout). */
  path: string;
  plan: string;
  load: string;
  mem_free: string;
  style: string;
};

declare module "claude-code" {
  interface PluginState {
    "where-line": { where: Where | null };
  }
}
