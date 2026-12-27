# Git and GitHub settings: one inventory, one owner (owner, 2026-11-15)

> **Replaced in dotfiles-v2:** who merges, by D103 and D167; "CI is advisory", by D3. D140 allows auto-merge in dotfiles-v2 only.

Owner: "aggregate all the git/github settings and let's do them all instead of having them split amongst the different leads". Inventory taken by chief-of-staff 2026-11-15; personal values masked.

## Account (the owner's)

| Setting | Now | Target | Who |
|---|---|---|---|
| Keep email private + block pushes exposing it | on (owner, 2026-11-15) | on | done |
| Renovate GitHub App covers cpp-core | not acting (checked 2026-11-15: renovate.json present, but no Renovate PR, Dependency Dashboard or check run ever, on cpp-core or knowledge-base-v2; the gh token can't list app installations) | covered | owner: github.com/apps/renovate → Install/Configure → Only select repositories → add cpp-core (and knowledge-base-v2) → Save |

## Global git config on the Mac

| Setting | Now | Target |
|---|---|---|
| `user.email` (~/.gitconfig) | the account noreply address (set 2026-11-15 10:16, backup ~/.gitconfig.bak-20261115T101653) | same; #711 also tracks it in `~/.config/git/config` |
| dotfiles repo-local identity (.git/config) | unset 2026-11-15 (was `Tools Tester`, leaked by a python/repo test under hook GIT_DIR; fixed by dotfiles #715) | done |
| cpp-core repo-local identity | the account name / noreply (cpp-core-lead, owner's choice) | done |
| `user.name` | real name | unchanged |
| Tracked `~/.config/git/config` | linked (dotfiles #711 merged 1fe75a8, applied 2026-11-15 12:29): gh for github.com and gist, empty global helper, noreply email | done |
| `credential.*` in ~/.gitconfig | only per-host entries; github/gist duplicates and the global reset removed 2026-11-15 12:30 (backup ~/.gitconfig.bak-20261115T122945) | done |
| System `osxkeychain` helper | set (Homebrew system gitconfig) | stays masked by the empty global helper |
| 127.0.0.1 junk sections | removed (backup ~/.gitconfig.bak-20261115T093028) | done |
| hk hook entries, `init.defaultBranch=main`, `safe.directory` list | present | unchanged |

## Repositories

| Repo | Vis | Ruleset on main | Merge methods | Delete branch on merge | Auto-merge | Workflows | Renovate |
|---|---|---|---|---|---|---|---|
| cpp-core | public | PR (0 approvals, merge method: merge only since 2026-11-15), no force-push, no deletion | merge only (2026-11-15) | on (2026-11-15) | off | ci (advisory, active) | risu729 preset, automerge off |
| dotfiles | public | PR (0 approvals), no force-push, no deletion | merge only | on | off | pc smoke (self-hosted, active) | none |
| knowledge-base-v2 | private | [left out of this public copy] | merge only (2026-11-15) | on (2026-11-15) | off | hk (disabled) | risu729 preset, automerge kept (owner); on hk-gate until #36 |
| cpp-standard | public | PR, no force-push, no deletion, merge queue, 6 required checks | (queue) | on | on | builder, ci, 2 spikes | — |

cpp-standard runs under its own rules; listed for completeness, changed only on the owner's word.

## Rules that stay in force

- Merges: owner's "merge #N" in the lead's transcript (cpp-standard self-merges). Merge author: noreply ([merge-author-noreply.md](merge-author-noreply.md)).
- No paid CI; CI is advisory ([no-paid-ci.md](no-paid-ci.md)).
- Removing a protection is the owner's command (the classifier blocks agents); adding one is fine.

## Owner decisions (2026-11-15)

- **dotfiles-lead owns every git and GitHub settings change**, global and per repo (cpp-standard only on the owner's word). Other leads report needs to dotfiles-lead; they don't change settings themselves.
- **Merge standard for cpp-core, dotfiles, knowledge-base-v2:** merge commits only (squash and rebase off), delete branch on merge on.
