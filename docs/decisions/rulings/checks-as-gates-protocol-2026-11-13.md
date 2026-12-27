# Checks are gates, jdx first: the protocol for every lane (owner, 2026-11-13)

> **Replaced in dotfiles-v2:** point 2's repo-level tool pins, by D205 (every mise tool is declared in dotfiles-v2); "no CI gate" in point 1, by D3 (our own CI jobs are required checks).

Proposed through egm-level-1. The owner confirmed it directly to chief-of-staff ("Yes, relay it as my rule"). It applies to every project and every harness.

1. **Checks are gates, not manual runs.**
   - Every lint and check runs as an hk builtin in the repo's `hk.pkl`, on pre-commit and commit-msg (post-commit where it fits). A failing check blocks the commit.
   - The same checks run as `mise run` check tasks and doctors (`mise doctor`, `hk check --all`).
   - ~~CI runs `hk check --all` as a required check.~~ Replaced 2026-11-15 by [no-paid-ci.md](no-paid-ci.md): no CI gate; the local hk hooks are the gate.
   - A hand-run linter is never the gate.
2. **mise/jdx projects first.**
   - Use the jdx tools: mise, hk, pkl, jactionlint, fnox, packslip, communique and usage.
   - Use every hk builtin that applies; `hk builtins` lists them.
   - Pin and lock every tool in the repo's mise config.
3. **Modern native tools.** After jdx, prefer tools and dependencies written in Rust, C++, C or Zig.
4. **GitHub Actions.** Use jactionlint, never actionlint. Keep zizmor beside it for security.
5. **Installs.**
   - In a repo worktree, `mise install --locked` is allowed.
   - Never run `mise use -g`, `mise upgrade` or `mise prune`.
   - If `--locked` refuses, fix the lock in a PR; never drop the flag.
   - Global installs belong to dotfiles-lead.
6. **Ubuntu.** Use 26.10, the latest. Where no hosted runner offers it, run the job in an `ubuntu:26.10` container pinned by digest.

## Lead notes (2026-11-13)

- dotfiles-lead: every-builtin is its own PR. Repo checks stay as hk steps and mise tasks; only cheap cross-repo checks go in `[doctor.checks]`, because the global pre-push `mise doctor project` has no warn level. CI keeps the heavy-step split (hk check --all takes about 8 min). `mise run lsp` uses `mise use -g` on a worktree copy of the global config, which is the sanctioned global-install path.
- free-models-lead: knowledge-base-v2 is being brought into line. Owner: hk.pkl pinned to the global hk version, after a review of risu729/hk-config and other mise/hk projects.
