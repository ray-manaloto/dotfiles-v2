# CodeRabbit shared config (issue #883)

The org is on CodeRabbit's Free plan. Files here are templates for repos this repo cannot push to; the
`coderabbit-free-tier` doctor check keeps them in step with the repo's own `.coderabbit.yaml`.

| File | Goes to | Applies to |
| - | - | - |
| `central.coderabbit.yaml` | `.coderabbit.yaml` in `ray-manaloto/coderabbit` | every public repo with no file of its own |
| `private.coderabbit.yaml` | `.coderabbit.yaml` in each private repo | herdr-mods, opencode-utils, pc-hub, knowledge-base-v2 |

## Owner selections (2026-12-13, issue #883)

- "Stay on Free, cut the wasted reviews": the repo config skips draft PRs and dependency bumps (renovate, dependabot,
  actions authors; `(deps)` and `bump` in the title) and pauses incremental review after one reviewed commit
  (`@coderabbitai review` resumes). `pr:finish` no longer counts CodeRabbit's "Review limit reached" comment as
  unaddressed. Bot reviews stay advisory (D3).
- "Disable CodeRabbit on the private repos": `private.coderabbit.yaml` sets `reviews.auto_review.enabled: false`.

## Lead steps (not done by this change; dashboard and other repos)

- Create `ray-manaloto/coderabbit` with `central.coderabbit.yaml` as its `.coderabbit.yaml` and CodeRabbit installed on it.
- Open a PR in each private repo adding `private.coderabbit.yaml` as its `.coderabbit.yaml`.
- If a private repo still posts the "subscription is cancelled" notice afterwards, remove it from the CodeRabbit GitHub
  App's repository selection.
- Verify the effective configuration in each active repo once rolled out; the doctor check reads only these templates.
