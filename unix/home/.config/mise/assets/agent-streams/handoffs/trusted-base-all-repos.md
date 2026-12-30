# Handoff: trusted-base gates for every project repo (D67 applies to all repos) (current spec, rewritten 2026-12-06)

unblocks: none
Date: 2026-12-06. From: lead. To: shepherd. Priority: P1, queue position 3 (right after g32; the two never run concurrently because both edit the launcher). Every project-repo ship waits on this or on g32.
Inputs: retro-2026-12-06-kb-untrusted-gates.md, retro-2026-12-06-project-ship-paths.md, research on dotfiles-sanctioned.

## Owner decision (verbatim label)

"Apply D67 to all repos (Recommended)". See owner-decisions-2026-12-06-guest-firstrun.md, last section.
D67 (dotfiles-v2 docs/decisions/decisions-log.md:75): "The worker can change its own gates. Run the gates from the trusted base".

## Facts: how each repo ships today (seen via gh api on each origin/main; verify again when the stream runs)

- knowledge-base-v2: a shipkit wrapper. tasks/pr/ship ends `exec shipkit pr ship ...` with no launcher; .shipkit.toml `ship_gates = "tasks/pr/ship-gates"` is a path in the worker's tree. KB #194's gates ran from the worker's tree (shipped before D67 applied to KB; no re-review decided; note it in the roster).
- cpp-core: a repo-local merge task, `python3 scripts/ship_merge.py` (worker tree).
- skills: no ship task; its PRs are self-merged by app/ray-manaloto-skills-sync and app/renovate.
- shipkit: no declaration; reportedly uses dotfiles-sanctioned (shipkit-claude's blocker is the guest PATH, g32, not the trust model).

## Do

1. Research first (all 8 routes): how dotfiles-sanctioned materializes and verifies the export; how to generalize it to `--repo <owner/repo>` (pinned export of that repo's origin/main; gates and hooks run from the export); prior art for trusted-base CI and local gates.
2. Design: one launcher for all repos; each project repo's ship route delegates to it and declares that route in one machine-readable place (e.g. `.shipkit.toml [ship] launcher = "dotfiles-sanctioned"`). Project-repo PRs that change their own ship task are shipped by their own agents.
3. Merge-time choke point: the lead's merges of project-repo PRs go through a sanctioned `pr:finish --repo <owner/repo>` that refuses without a gate receipt bound to a trusted export of that repo's origin/main.
4. Early warning: dotfiles-v2 online doctor row `project-ship-trusted-base`.
   - Input: the project repo list already declared for guests (agent-secrets registrations / fnox lease tables; the guest capability manifest once it lands), not a new hand list.
   - Per repo, read-only via gh api on origin/main: (a) a declared ship route (missing fails); (b) no `ship_gates` or merge task resolving into the worker's tree (KB's tasks/pr/ship-gates, cpp-core's scripts/ship_merge.py) unless invoked from the launcher's export; (c) merge identity: among the last N merged PRs, flag any merged by a non-owner identity (bot self-merge: skills-sync, renovate) unless a decisions-log row exempts that bot by D-id.
   - Output: one line per repo with its ship route, PASS or FAIL, and evidence (file:line or PR number); never secrets.
   - Red first today: KB (b), cpp-core (b), skills (a and c), shipkit (a), i.e. red on all 4.
   - Altitude: live cross-repo facts, so a doctor online row; its classification logic gets unit tests with fixture repos.
   - Add "ship route PASS in project-ship-trusted-base" to the guest readiness list in docs/project-containers.md (D45 style).
5. Wording: global AGENTS.md:30 "(or the repo's equivalent)" becomes the launcher rule.
6. Record D67's widened scope in dotfiles-v2's decisions log (new row or D67 amendment citing the owner's label).
7. Coordinate with g32: sequence them, never parallel launcher edits; this stream starts after g32 merges so it builds on the settled build_env.

## Open owner question (not asked yet)

Skills' App self-merges: exempt them by D-id (automated sync with no human-authored code), or route them through the lead? A policy choice. Ask once the check is red, citing D103 and naming the affected check (c) and repo (skills); every option names the items it affects (shepherd rule). Not decided.

Gates via `gate:slot` and `pr:ship-gates` per task-agent-brief step 4; pr:ship to READY; the lead merges.
