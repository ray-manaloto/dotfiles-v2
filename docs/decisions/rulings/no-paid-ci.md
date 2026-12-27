# No paid services; CI is not a merge gate (owner, 2026-11-15)

> **Replaced in dotfiles-v2:** point 2, by D3 (our own CI jobs are required checks); point 1 for API credits, by D10 (capped pools).

Owner, to chief-of-staff: "skip ci/cd if we need to get code checked in and pushed to master / i will not pay for services".

Context: GitHub Actions was not running on the owner's account at the time.

1. **No paid services.** Never ask the owner to pay for, or fix billing for, a service. Never propose a paid plan.
2. **CI is not a gate.** A pull request never waits for, or is blocked by, a GitHub Actions check.
   - Remove `ci` (or any Actions check) from required status checks in rulesets and branch protection.
   - The gate is local: the repo's hk hooks (pre-commit, commit-msg, pre-push) and `hk check --all` run before the push, plus the Codex reviewer's PANE-APPROVE.
   - Workflow files may stay in the repo for when Actions runs again; disable them (`gh workflow disable`) so they don't post red "not started" runs.
3. ~~Merges still need the owner's "merge #N"~~ Replaced 2026-11-15 by [leads-own-projects.md](leads-own-projects.md): leads self-merge after local hk + Codex approval of the exact head.
4. **Renovate:** with no CI, automerge would merge untested bumps. Set `automerge: false`; Renovate PRs wait for the owner's merge like any other. (chief-of-staff default; the owner may override.)
   - Free CI may run as an advisory, non-required check: cpp-core (public, Actions free) has ci.yml enabled again, kept out of the ruleset (owner, 2026-11-15).
   - Override, knowledge-base-v2: the owner chose "Keep preset automerge" (asked by free-models-lead after this ruling, 2026-11-15).

Supersedes "CI runs `hk check --all` as a required check" in [checks-as-gates-protocol-2026-11-13.md](checks-as-gates-protocol-2026-11-13.md) and the "Hosted CI, keep automerge" choice for cpp-core.
