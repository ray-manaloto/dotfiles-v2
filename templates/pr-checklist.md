# PR checklist template

Copy the block between the `pr-checklist` markers into `.planning/<PLAN_ID>/task_plan.md`
(or keep it as the `## PR checklist` section), then maintain each item as you work:

- one item per line: `- [ ] \`ID\` description — status: pending|done|n-a; evidence: <ref>; reason: <why n-a>`
- `done` needs ref-style evidence (a command, a `.planning/...` artifact path, a PR number, or a receipt ref such as `file:.planning/<PLAN_ID>/reviews/stage1.md`)
- `n-a` needs a non-empty `reason`
- validate with `mise run checklist:pr --plan .planning/<PLAN_ID>/task_plan.md` (`--strict` also fails on `pending`)
- emit the PR-body block with `mise run checklist:pr --plan <path> --write-pr-block`

Seed sources: the OPEN owner requirements mined 2026-12-08/09 (PW/DW/PS/ML/PT/CT ids) plus the
convention-only protocol steps (PROTO ids). PROTO<n> numbering follows the ordered protocol-step
list extracted 2026-12-08 (step numbers 3, 4, 7, 9, 14, 17, 22, 25, 26, 35, 39, 40, 41 were the
convention-only ones); ids are stable and never renumbered — append new PROTO ids at the end with
a provenance note instead. PROTO42 (Work) and PROTO43 (Continuous) were appended 2026-12-09 by
owner directive after a live session rendered `subagent` calls that never executed (no returned
sessionID, no server log entry). Continuous-phase items apply per trigger, not per PR:
mark them `n-a` with the reason (no trigger fired) when they do not apply to this change.

<!-- pr-checklist:start -->
## PR checklist

### Pre-work

- [ ] `PW4` Delegate all execution work to a subagent or subagent team — status: pending; evidence: ; reason:
- [ ] `PW5` Main session only receives, delegates and tracks messages — status: pending; evidence: ; reason:
- [ ] `PW6` Dedicated subagent(s) keep PRs moving when needed — status: pending; evidence: ; reason:
- [ ] `PW7` Take over a depleted agent's remaining work without losing it — status: pending; evidence: ; reason:
- [ ] `PW8` Agent context must never compact, split work into smaller pieces instead — status: pending; evidence: ; reason:
- [ ] `PW13` Justify model choice and use a subagent team — status: pending; evidence: ; reason:
- [ ] `PW16` Marketplace plugins and skills are mise-managed on the agentskills standard — status: pending; evidence: ; reason:
- [ ] `PW19` Project harnesses run inside VMs or containers where applicable — status: pending; evidence: ; reason:
- [ ] `PROTO3` Link a GitHub issue for the worktree when the work is issue-driven — status: pending; evidence: ; reason:
- [ ] `PROTO4` Brief states worktree, PLAN_ID, attribution, probe env and live-write authority verbatim — status: pending; evidence: ; reason:

### Work

- [ ] `DW5` Never use prior session history as evidence for forward decisions (history is context and recovery only) — status: pending; evidence: ; reason:
- [ ] `DW6` Ask interactively with recommendations and pros/cons only for preference-vs-unknown questions — status: pending; evidence: ; reason:
- [ ] `DW9` EGM reviews account for Mac, GitHub-hosted and self-hosted runners — status: pending; evidence: ; reason:
- [ ] `DW11` Run graphify blast-radius checks in the PR workflow — status: pending; evidence: ; reason:
- [ ] `DW12` Graphify installed locally with all features and cross-repo graphs where available — status: pending; evidence: ; reason:
- [ ] `DW13` Replicate GHA bot review checks locally before push — status: pending; evidence: ; reason:
- [ ] `DW18` OpenAI review runs in parallel like bot reviews, not as a serial step — status: pending; evidence: ; reason:
- [ ] `DW20` OpenCode-to-OpenCode communication uses native OpenCode session messaging — status: pending; evidence: ; reason:
- [ ] `PROTO7` Stay in the worktree and keep scratch under the per-task tmp dir — status: pending; evidence: ; reason:
- [ ] `PROTO9` Evidence rules applied: probe by running, cite executed output, tag claims verified, single-source or still-needed — status: pending; evidence: ; reason:
- [ ] `PROTO42` Dispatch integrity: every subagent/tool dispatch is verified by a returned sessionID or background shell id; a dispatch without an id is NOT launched - retry once, then use the alternate route (hc run --bg or opencode --standalone run --archived), and never claim a launch without an id — status: pending; evidence: ; reason:

### Pre-ship

- [ ] `PS5` Self-improve reviews from bot findings (feed misses back into local review) — status: pending; evidence: ; reason:
- [ ] `PS9` Do not assume the spec is ideal, keep improving tools and plugins — status: pending; evidence: ; reason:
- [ ] `PROTO14` Run gate:pc on the committed HEAD for Python or task changes — status: pending; evidence: ; reason:
- [ ] `PROTO17` Run the EGM plan review plus plain-prompt pre-push review while Savant is free (fail-open recorded) — status: pending; evidence: ; reason:
- [ ] `PROTO22` Record known-limit dispositions instead of leaving them silent — status: pending; evidence: ; reason:

### Ship

- [ ] `PROTO25` Task agent stops at READY and files its report, the lead merges — status: pending; evidence: ; reason:
- [ ] `PROTO26` PR title is conventional, body comes from a file and ends with the lead-supplied footer — status: pending; evidence: ; reason:

### Merge-land

- [ ] `ML2` Auto-merge policy applied as decided for this repo (note any contradiction with shipping docs) — status: pending; evidence: ; reason:

### Post

- [ ] `PT2` Code reviews are self-improving and self-optimizing — status: pending; evidence: ; reason:
- [ ] `PT3` Owner corrections feed a calibration loop, not repeated owner fixes — status: pending; evidence: ; reason:
- [ ] `PT5` Skill lifecycle includes marketplace plugins — status: pending; evidence: ; reason:
- [ ] `PROTO35` Retro identifies what to learn from corrections, errors and findings — status: pending; evidence: ; reason:
- [ ] `PROTO39` One calibration row per bot or OpenAI finding dispositioned at merge — status: pending; evidence: ; reason:

### Continuous

- [ ] `CT1` Reprioritize continuously with EGM, VM and container work first — status: pending; evidence: ; reason:
- [ ] `CT2` Reprioritization triggers automatically when issues or new requirements arise — status: pending; evidence: ; reason:
- [ ] `CT3` Every incoming request is tracked as a GitHub issue and/or PWF PLAN_ID — status: pending; evidence: ; reason:
- [ ] `CT4` Issues backlog triaged during reprioritization to avoid lost or duplicate work — status: pending; evidence: ; reason:
- [ ] `CT5` knowledge-base-v2 agents and work keep running in parallel where queued — status: pending; evidence: ; reason:
- [ ] `CT6` Project-settings checklist and cookiecutter-style project template kept current — status: pending; evidence: ; reason:
- [ ] `CT7` Optimal subagent team model and effort per role researched and set — status: pending; evidence: ; reason:
- [ ] `CT8` Large analyses use a subagent team with SubQ Savant 1.4 Free max as main model — status: pending; evidence: ; reason:
- [ ] `CT9` WIP cap is by CPU and memory, not agent count — status: pending; evidence: ; reason:
- [ ] `CT10` Mac tab cap is by memory, CPU and disk, not a fixed tab count — status: pending; evidence: ; reason:
- [ ] `CT11` Available hardware and free compute kept working on issues and PRs — status: pending; evidence: ; reason:
- [ ] `CT12` Free cloud compute (Gemini, Qwen, Cloudflare) utilized where available — status: pending; evidence: ; reason:
- [ ] `CT14` Bulk toolchain update shipped first, synced everywhere, breakage fixed (vfox for gcloud) — status: pending; evidence: ; reason:
- [ ] `CT15` Statusline for every harness shows where a session runs as a zero-token mise task — status: pending; evidence: ; reason:
- [ ] `CT16` Firecrawl Local as mise-managed pc service, opencode-rune and Rex mise-managed, Docker Desktop updated — status: pending; evidence: ; reason:
- [ ] `CT17` Research captured in knowledge-base-v2 and qmd, sources kept current for offline use — status: pending; evidence: ; reason:
- [ ] `CT18` Cross-repo GHA triggers and semantic version updates for shared tooling — status: pending; evidence: ; reason:
- [ ] `PROTO40` Reprioritization critic run fired on its triggers before dispatching affected work — status: pending; evidence: ; reason:
- [ ] `PROTO41` Intake dispositions recorded per open issue (keep, close-superseded, needs-work) — status: pending; evidence: ; reason:
- [ ] `PROTO43` Dispatch integrity: every subagent/tool dispatch is verified by a returned sessionID or background shell id; a dispatch without an id is NOT launched - retry once, then use the alternate route (hc run --bg or opencode --standalone run --archived), and never claim a launch without an id — status: pending; evidence: ; reason:

<!-- pr-checklist:end -->
