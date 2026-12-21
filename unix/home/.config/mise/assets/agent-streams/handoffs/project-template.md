# Handoff: project template: every project repo ships through dotfiles-sanctioned from day one

unblocks: none

Date: 2026-12-06. From: lead. To: shepherd. Priority: P1, sequenced right after trusted-base-all-repos (it needs `dotfiles-sanctioned --repo`).
Source: ~/dev/tmp/lead-2026-11-30/retro-2026-12-06-project-template.md (facts and causes).

## Owner request (verbatim)

"focus on why each project repo grew its own ship route (KB wrapper, cpp-core ship_merge.py, skills bot self-merge) and turn it into a project bootstrap template that ships through dotfiles-sanctioned from day one"

## Do

1. Research first, all 8 routes, latest versions. Pick the template tool, favouring one that re-applies later template versions to
   existing repos (copier `update` is a candidate; compare it with alternatives in the jdx/mise ecosystem and with plain mise tasks).
   Record the choice, and if a new tool is needed, add it to the user-global mise config (D102). Ask the owner only real preference questions;
   every option names the items it affects.
2. Template contents: `.shipkit.toml` (`[ship] launcher = "dotfiles-sanctioned"`, no worker-tree ship_gates), a pr:ship task delegating to
   `dotfiles-sanctioned --repo`, baseline hk.pkl, required CI checks, Renovate without self-merge, and an AGENTS.md pointer.
3. Tasks: `mise run project:new <owner/repo>` (render and commit to a new repo) and `mise run project:adopt <owner/repo>` (open a PR in an
   existing repo). Both are idempotent.
4. Checks: extend project-ship-trusted-base with a template-drift row (recorded template version no more than N releases behind). Red first: all 4 repos.
5. Docs: docs/project-containers.md "Starting a new project" gains the project:new step, and the readiness list gains "ship route PASS".
6. Adoption: one project:adopt PR per existing repo (knowledge-base-v2, cpp-core, skills, shipkit), each shipped by that repo's agent and
   merged through `pr:finish --repo`. skills waits for the owner's answer on bot self-merges (open question in trusted-base-all-repos).
Gates via `gate:slot` and `pr:ship-gates` per task-agent-brief step 4; pr:ship to READY; the lead merges.
