# Repository-settings checklist (ray-manaloto fleet)

Source audit: `~/dev/tmp/gh-repos-docs/audit.md` (127 pages of
github/docs, recommendations ranked in its §6 top-10, audit.md:214-227).
Desired end state: `unix/home/.config/mise/assets/repo-settings.json`
(`schemas/repo_settings.schema.json`). Convergence script: `mise run
repo:converge` (`tasks/repo/converge` → `tasks/py/repo_converge.py`, output
schema `schemas/repo_converge.schema.json`). Live evidence for this pass:
§9 below (before/after per repo) and the dry-run/apply JSON transcripts it
references.

Status legend: **[APPLIED NOW]** owner-authorized live `gh api` change in this
pass · **[OWNER ACTION]** owner/admin decision or command, script never
writes · **[FOLLOW-UP PR]** needs a file-commit PR in the target repo ·
**[N-A]** not applicable, reason given. `{o}` = `ray-manaloto`, `{r}` = repo.

Chain note: this checklist is step 1, `repo:converge` is the script (step 2),
and the future project template (step 3) is a new-project section that copies
`repo-settings.json` entries with `apply_class: safe` into the new repo's
asset, runs `mise run repo:converge --repo <key>` from its first PR, and adds
the owner-held ruleset/Actions items to its §7 owner list — template text
lands with the project-template work, not here.

## 1. Safe settings — applied live in this pass

| # | Setting (repos) | Status | Exact command | Evidence |
|---|---|---|---|---|
| 1.1 | Secret scanning = enabled (6 public) | APPLIED NOW | `gh api -X PATCH repos/{o}/{r} -f 'security_and_analysis[secret_scanning][status]=enabled'` | audit.md:135,216; §9 before/after |
| 1.2 | Secret-scanning push protection = enabled (6 public) | APPLIED NOW | `gh api -X PATCH repos/{o}/{r} -f 'security_and_analysis[secret_scanning_push_protection][status]=enabled'` | audit.md:136,216; §9 |
| 1.3 | Secret-scanning validity checks = enabled (6 public) | OWNER ACTION [U] | `gh api -X PATCH repos/{o}/{r} -f 'security_and_analysis[secret_scanning_validity_checks][status]=enabled'` returns 200 but status stays `disabled` (live-verified 2026-12-08, §9) — not API-settable as documented; owner/UI check | audit.md:137; §9 |
| 1.4 | Non-provider patterns = enabled (6 public) | OWNER ACTION [U] | same PATCH shape as 1.3; also a verified no-op live (§9) | audit.md:137; §9 |
| 1.5 | Dependabot security updates = enabled (6 public) | APPLIED NOW | `gh api -X PUT repos/{o}/{r}/automated-security-fixes` | audit.md:133,220; §9 |
| 1.6 | Dependabot security updates (knowledge-base-v2, private) | APPLIED NOW | `gh api -X PUT repos/ray-manaloto/knowledge-base-v2/automated-security-fixes` — first attempt HTTP 422 (alerts must be enabled first, §9); after §1.7 enable on K, converge re-apply succeeded and verified live | audit.md:39,132-133; §9 |
| 1.7 | Dependabot alerts = enabled (all 7) | APPLIED NOW (public already on/in-sync; knowledge-base-v2 enabled via manual probe PUT 204 — GET was 404 before, 204 after; in script runs #before/#1 its row was `skipped-visibility`, asset v2 makes it `any`, and converge now reads a 404 as `enabled:false` so a fresh repo enables via PUT while 403 stays an error row) | `gh api -X PUT repos/{o}/{r}/vulnerability-alerts` | audit.md:132; §9 |
| 1.8 | Private vulnerability reporting = enabled (6 public) | APPLIED NOW | `gh api -X PUT repos/{o}/{r}/private-vulnerability-reporting` | audit.md:138,219; §9 |
| 1.9 | Delete head branches on merge (shipkit, toolchains were off; verified on elsewhere) | APPLIED NOW | `gh api -X PATCH repos/{o}/{r} -F delete_branch_on_merge=true` | audit.md:89,223; §9 |
| 1.10 | Always suggest updating PR branches (all 7) | APPLIED NOW | `gh api -X PATCH repos/{o}/{r} -F allow_update_branch=true` | audit.md:90; §9 |
| 1.11 | Topics per repo (6 public; audit.md:64 lists) | APPLIED NOW | `gh api -X PUT repos/{o}/{r}/topics --input -` with `{"names":[…]}` | audit.md:64; §9 |

## 2. Merge policy — owner-held (script reports drift, never writes)

| # | Setting | Status | Exact command (owner) | Evidence |
|---|---|---|---|---|
| 2.1 | Auto-merge policy exception: desired OFF everywhere until strict checks + PR ruleset (dotfiles-v2 + knowledge-base-v2 already off; shipkit/hk-config/renovate-config/toolchains/skills on) | OWNER ACTION | `gh api -X PATCH repos/{o}/{r} -F allow_auto_merge=false` — or keep on for profile-B repos AND do §3 strict checks instead; owner picks one | audit.md:88,206,222 |
| 2.2 | Merge methods profile A (dotfiles-v2: merge+squash, no rebase) | OWNER ACTION | `gh api -X PATCH repos/ray-manaloto/dotfiles-v2 -F allow_merge_commit=true -F allow_squash_merge=true -F allow_rebase_merge=false` | audit.md:85 |
| 2.3 | Merge methods profile B (squash only; H/R/X already, shipkit/toolchains drift) | OWNER ACTION | `gh api -X PATCH repos/{o}/{r} -F allow_merge_commit=false -F allow_squash_merge=true -F allow_rebase_merge=false` | audit.md:85 |
| 2.4 | Merge methods profile C (knowledge-base-v2: squash only; live = merge only) | OWNER ACTION | same PATCH as 2.3 on knowledge-base-v2 | audit.md:85 |
| 2.5 | Squash title/message standardization (B: `PR_TITLE` + `COMMIT_MESSAGES`) | OWNER ACTION | `gh api -X PATCH repos/{o}/{r} -f squash_merge_commit_title=PR_TITLE -f squash_merge_commit_message=COMMIT_MESSAGES` | audit.md:86 |
| 2.6 | Merge-queue: keep OFF (single land slot) | OWNER ACTION (keep-off decision) | enable only via ruleset `merge_queue` rule + `merge_group` workflows when 2+ agents merge concurrently | audit.md:91,208 |

## 3. Rulesets — owner-held, plan-only in converge (`--rulesets` prints, never writes)

| # | Setting | Status | Exact command (owner) | Evidence |
|---|---|---|---|---|
| 3.1 | Baseline ruleset for shipkit + toolchains (none today): deletion + non-fast-forward + required PR (0 approvals) + required status checks; create in `evaluate`, then `active` | OWNER ACTION | `gh api -X POST repos/{o}/{r}/rulesets -f name='main' -f target=branch -f enforcement=evaluate …` per ruleset API, then PUT enforcement=active | audit.md:99-100,217 |
| 3.2 | Tighten dotfiles-v2 ruleset: add PR rule, conversation resolution, admin bypass `always` → `pull_request` | OWNER ACTION | `gh api -X PUT repos/ray-manaloto/dotfiles-v2/rulesets/{id}` with updated `bypass_actors` + rules | audit.md:102-107,217 |
| 3.3 | knowledge-base-v2 protection (none; rulesets API 403 on private Free) | OWNER ACTION | decide visibility (public) or plan (Pro/Team) first, then §3.1 command | audit.md:32,99-100,218 |
| 3.4 | Strict required status checks (`strict_required_status_checks_policy`) on auto-merge repos, **or** §2.1 auto-merge off | OWNER ACTION | ruleset PUT (never in this pass) | audit.md:93,222 |
| 3.5 | Conversation resolution on in hk-config/renovate-config/skills rulesets | OWNER ACTION | ruleset PUT `required_review_thread_resolution=true` | audit.md:103 |
| 3.6 | Keep rulesets (not classic branch protection) as the single mechanism; layer small rulesets | N-A (already the mechanism; no action) | `gh api repos/{o}/{r}/branches/main/protection` → 404 expected | audit.md:99,112 |
| 3.7 | Tag protection ruleset for `v*` on releasing repos | OWNER ACTION | `gh api -X POST repos/{o}/{r}/rulesets` with target `tag` | audit.md:121 |

## 4. Actions — owner-held policy (explicitly not applied in this pass)

| # | Setting | Status | Exact command (owner) | Evidence |
|---|---|---|---|---|
| 4.1 | Allowed actions = `selected` (GitHub-owned + verified + explicit allowlist) in every repo (all = all except toolchains selected on GitHub-owned + `jdx/packslip`); per-repo explicit lists for the other six are unknown [U], so the desired-state entry stays OWNER and must not move to safe until enumerated | OWNER ACTION | `gh api -X PUT repos/{o}/{r}/actions/permissions/selected-actions …` | audit.md:34,148,225 |
| 4.2 | Require full-length SHA pinning | OWNER ACTION | `gh api -X PUT repos/{o}/{r}/actions/permissions -F sha_pinning_required=true` | audit.md:149,225 |
| 4.3 | Org-level Actions default (selected + SHA pinning at org) | OWNER ACTION | `gh api -X PUT orgs/{o}/actions/permissions …` | audit.md:231 |
| 4.4 | `GITHUB_TOKEN` default `read`, approve-PRs off (already everywhere) | N-A (already desired; no action) | `gh api repos/{o}/{r}/actions/permissions/workflow` (verify) | audit.md:150 |
| 4.5 | Fork-PR approval stricter on public repos (already `all_external_contributors` except shipkit first-time) | OWNER ACTION (shipkit only) | `gh api -X PUT repos/ray-manaloto/shipkit/actions/permissions/fork-pr-contributor-approval …` | audit.md:151 |
| 4.6 | OIDC over long-lived cloud secrets | OWNER ACTION [U] which workflows use cloud creds | audit workflows, then `gh api repos/{o}/{r}/actions/oidc/customization/sub` | audit.md:154,246 |
| 4.7 | Actions cache / artifact-log retention | N-A now [U] endpoints 404 on Free | `gh api repos/{o}/{r}/actions/cache/retention` (revisit on plan change) | audit.md:156-157,240 |

## 5. Org / owner decisions

| # | Setting | Status | Exact command (owner) | Evidence |
|---|---|---|---|---|
| 5.1 | Org plan Free → Pro/Team decision (gates org rulesets, K protection, GHAS on private, private merge queue) | OWNER ACTION | billing/UI; verify `gh api orgs/ray-manaloto --jq .plan.name` | audit.md:47,231-233 |
| 5.2 | Org default repository permission `read` (already) | N-A (already desired) | `gh api orgs/{o} --jq .default_repository_permission` | audit.md:47 |
| 5.3 | Members cannot fork private repos (already false) | N-A (already desired) | `gh api orgs/{o} --jq .members_can_fork_private_repositories` | audit.md:47 |
| 5.4 | Custom-properties schema (`kind`, `lifecycle`) + per-repo values | OWNER ACTION | `gh api -X PUT orgs/{o}/properties/schema …`; `gh api -X PATCH repos/{o}/{r}/properties/values …` | audit.md:173-175,248 |
| 5.5 | Review 22 GitHub App installations, remove unused | OWNER ACTION [U] usage unknown | `gh api orgs/{o}/installations` | audit.md:167,242 |
| 5.6 | Create `ray-manaloto/.github` community-health repo | OWNER ACTION | `gh repo create ray-manaloto/.github --public` then commit defaults | audit.md:185,231 |
| 5.7 | knowledge-base-v2 visibility/lifecycle decision | OWNER ACTION [U] | `gh api repos/ray-manaloto/knowledge-base-v2 --jq .visibility` | audit.md:233,247 |

## 6. Repo features — owner-held or deliberately unchanged

| # | Setting | Status | Exact command (owner) | Evidence |
|---|---|---|---|---|
| 6.1 | Disable wiki where unused (dotfiles-v2/hk-config/renovate-config/skills on; confirm no wiki content first) | OWNER ACTION | `gh repo edit {o}/{r} --disable-wiki` | audit.md:67,212 |
| 6.2 | Disable Projects per repo (on everywhere, unused) | OWNER ACTION | `gh repo edit {o}/{r} --disable-projects` | audit.md:68 |
| 6.3 | Discussions stay off; Issues stay on; PR creation stays `all` | N-A (already desired) | `gh api repos/{o}/{r} --jq '{has_discussions,has_issues,pull_request_creation_policy}'` | audit.md:69-71 |
| 6.4 | Forking public repos on, knowledge-base-v2 un-forkable | N-A (already desired) | `gh api repos/{o}/{r} --jq .allow_forking` | audit.md:72 |
| 6.5 | Web-commit signoff (DCO) stays off | N-A (already desired) | `gh api repos/{o}/{r} --jq .web_commit_signoff_required` | audit.md:73 |
| 6.6 | Push policy max 5 refs/push | OWNER ACTION [U] no REST field found | Settings → General → Pushes (UI) | audit.md:74,237 |
| 6.7 | Code-review limits on public repos | OWNER ACTION [U] UI-only endpoint | Settings → Moderation options → Code review limits | audit.md:75,238 |
| 6.8 | Auto-close linked issues stays on | N-A [U] not exposed in REST | Settings → General → Issues (UI verify) | audit.md:76,239 |
| 6.9 | Template-repo flag for hk-config/renovate-config/skills if they scaffold projects | OWNER ACTION [U] intent decision | `gh repo edit {o}/{r} --template` | audit.md:77 |
| 6.10 | Archive legacy repos (keep archived) | N-A (already desired) | `gh api repos/{o}/{r} --jq .archived` | audit.md:78 |
| 6.11 | Pages stay off; social preview / `CITATION.cff` optional | N-A (no site/citation need stated) | `gh api repos/{o}/{r}/pages` (404 = off) | audit.md:79,187 |
| 6.12 | Default branch `main` everywhere | N-A (already desired) | `gh api repos/{o}/{r} --jq .default_branch` | audit.md:66 |

## 7. Security follow-ups beyond the safe API set

| # | Setting | Status | Exact command (owner) | Evidence |
|---|---|---|---|---|
| 7.1 | Code-scanning default setup (CodeQL) where supported | OWNER ACTION | `gh api -X PATCH repos/{o}/{r}/code-scanning/default-setup …` (check no advanced-setup conflict) | audit.md:140,221 |
| 7.2 | Immutable releases (toolchains first, then shipkit/hk-config/renovate-config) | OWNER ACTION [U] endpoint + `release:tag` compat unverified | `gh api -X PUT repos/{o}/{r}/immutable-releases` | audit.md:118,244-245 |
| 7.3 | Dependency graph on everywhere | OWNER ACTION [U] state implied-on via public alerts | settings UI / security advisories surface | audit.md:131,243 |
| 7.4 | Publish repo security advisories when a release fixes a vuln | FOLLOW-UP PR (per-event, not a setting) | `gh api -X POST repos/{o}/{r}/security-advisories …` | audit.md:141 |
| 7.5 | Dependabot *version* updates | N-A (Renovate is the chosen tool) | — | audit.md:134 |

## 8. File-commit follow-ups (per-repo PRs, not API settings)

| # | Item | Status | Exact command (owner of each repo) | Evidence |
|---|---|---|---|---|
| 8.1 | `.github/SECURITY.md` in all 7 (or org default via §5.6) | FOLLOW-UP PR | commit file; `gh api repos/{o}/{r}/contents/.github/SECURITY.md` (verify) | audit.md:139,219 |
| 8.2 | `.github/CODEOWNERS` per repo + ruleset `require_code_owner_review` (ruleset half is §3 owner work) | FOLLOW-UP PR | commit file (own CODEOWNERS itself too) | audit.md:105,184,224 |
| 8.3 | README for dotfiles-v2 + knowledge-base-v2 | FOLLOW-UP PR | commit `README.md` | audit.md:62 |
| 8.4 | LICENSE for toolchains (+ knowledge-base-v2 if public) | FOLLOW-UP PR | commit `LICENSE` | audit.md:63 |
| 8.5 | Issue templates + `config.yml` (`blank_issues_enabled: false`) | FOLLOW-UP PR | commit `.github/ISSUE_TEMPLATE/*.yml` | audit.md:182 |
| 8.6 | PR template with Stage-1/Stage-2 receipt checklist | FOLLOW-UP PR | commit `.github/PULL_REQUEST_TEMPLATE.md` | audit.md:183 |
| 8.7 | `.github/release.yml` release-notes categories (shipkit/hk-config/renovate-config/toolchains) | FOLLOW-UP PR | commit file | audit.md:120 |
| 8.8 | Webhooks: none today, keep none; if added use secret+HTTPS+min events | N-A (already desired) | `gh api repos/{o}/{r}/hooks` (empty expected) | audit.md:163-166 |
| 8.9 | Repo limits (size, branches, PR size, file size, LFS avoid) | N-A (within limits; delete-on-merge §1.9 helps branches) | `gh api repos/{o}/{r}` size fields | audit.md:191-200 |

## 9. Applied-settings evidence (this pass, 2026-12-08)

Filled by the apply run: `mise run repo:converge --apply --json` before/after
transcripts (dry-run before SHA recorded in the apply commit message) and the
per-repo before→after table for §1 items. Owner/ruleset/follow-up items above
were reported by the same run as `skipped-*` and were not written.

<!-- APPLIED-EVIDENCE:START -->
Live apply run 2026-12-08 via `mise run repo:converge --apply --json`
(owner-authorized safe subset only). Run counts (169 results per run):

| Run | applied | in-sync | drift | apply-failed/errors | returns |
|---|---|---|---|---|---|
| before (dry-run) | 0 | 11 | 52 | 0 | RET_DRY_RUN |
| apply #1 | 51\* | 11 | 0 | 1 (knowledge-base-v2 dependabot_security_updates HTTP 422: "Vulnerability alerts must be enabled to configure automated security fixes") | RET_PARTIAL |
| probe + fix | — | — | — | direct `PUT …/knowledge-base-v2/vulnerability-alerts` → HTTP 204; asset reordered alerts before security-updates; validity/non-provider demoted to OWNER after live no-op verification (PATCH 200, status stays `disabled` on all 6 public repos); converge gained verify-after-write | — |
| apply #2 | 1 (knowledge-base-v2 dependabot_security_updates, verified live) | 51 | 0 | 0 | RET_OK |
| final dry-run | 0 | 52 | 0 | 0 | RET_DRY_RUN |

\* Reconciliation (SubQ LOW-6): asset v1 had 63 applicable safe rows
(6 public × 10 safe settings + knowledge-base-v2 × 3; its alerts row was
`skipped-visibility`, not an error — the 404/204 probe was a manual `gh`
call outside the script). Before: 52 drift + 11 in-sync = 63. Apply #1:
51 applied + 1 apply-failed (knowledge-base-v2 above) + 11 in-sync = 63.
Of the 51 "applied", 12 were secret-scanning validity/non-provider writes
later verified as no-ops (PATCH 200, status stayed `disabled`), so the
effective applied count in #1 was 39; with round-2 verify-after-write
those 12 would report `apply-failed`. Final asset v2: 63 − 12 demoted
validity/non-provider rows + 1 knowledge-base-v2 alerts row (now `any`)
= 52 safe rows, all in-sync in the final dry-run. Categories also
reconcile: skipped-owner 59 + 12 demoted = 71; skipped-visibility
7 − 1 (knowledge-base-v2 alerts) = 6; 52 + 71 + 29 + 7 + 6 + 4 = 169
results in every run.

Final live state per repo (safe entries; `—` = skipped-visibility):

| Repo | secret_scanning | push_protection | dep. security updates | dep. alerts | PVR | delete_branch | update_branch | topics |
|---|---|---|---|---|---|---|---|---|
| dotfiles-v2 | enabled (was disabled) | enabled (was disabled) | on (was off) | on (was on) | on (was off) | on (was on) | on (was off) | cpp26,dotfiles,mise,ubuntu (was []) |
| knowledge-base-v2 | — (private) | — | on (was off; 422 then applied) | on (was 404) | — (private) | on (was on) | on (was off) | — (private) |
| shipkit | enabled (was disabled) | enabled (was disabled) | on (was off) | on (was on) | on (was off) | on (was **off**) | on (was off) | agent-skill,cpp26,pr-workflow (was []) |
| hk-config | enabled (was disabled) | enabled (was disabled) | on (was off) | on (was on) | on (was off) | on (was on) | on (was off) | git-hooks,hk,pkl (was []) |
| renovate-config | enabled (was disabled) | enabled (was disabled) | on (was off) | on (was on) | on (was off) | on (was on) | on (was off) | preset,renovate (was []) |
| toolchains | enabled (was disabled) | enabled (was disabled) | on (was off) | on (was on) | on (was off) | on (was **off**) | on (was off) | clang,cpp26,toolchain (was []) |
| skills | enabled (was disabled) | enabled (was disabled) | on (was off) | on (was on) | on (was off) | on (was on) | on (was off) | agent-skills,plugin-marketplace (was []) |

Skipped in both apply runs (never written): skipped-owner 59→71 (71 after
§1.3/§1.4 demotion), skipped-ruleset 4, skipped-follow-up 29, skipped-org 7,
skipped-visibility 7→6. Rulesets read for knowledge-base-v2 still 403
(private Free) — §3.3 stays OWNER ACTION.
<!-- APPLIED-EVIDENCE:END -->
