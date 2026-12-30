# AI review of pull requests on GitHub

GitHub Actions reviews each ready pull request with Claude, and with OpenAI as well when it touches risky
files. The plans' API credit pays for it (D343, [api-credits.md](api-credits.md)). It writes one comment,
updates it after each push, and never blocks a merge.

- **Who:** pull requests in public repositories, on a branch of the same repository, by an admin or one of our
  Apps. Drafts wait until they are ready. Update PRs (`mise/upgrade-*`) are reviewed once, when they open.
- **Risky files:** the list `RISKY_FILES` in `tasks/py/mise_upgrade_policy.py`, the same one that `pr:ship` uses.
- **No credit:** a provider that does not answer, for whatever reason, is skipped and the next one is asked. If none
  answers there is no comment. The same goes for a `REVIEW.md` that exists but cannot be read. The reason is in the
  summary of the workflow run.
- **Limits:** 200 KB of diff and 500 files per PR, risky files first. The comment names what was not read (up to 200
  files), and counts findings that it leaves out. The monthly
  limit is set at the provider: the spend limit of the Anthropic workspace `github-reviews`, and the hard limit
  of the OpenAI project.
- **Secrets:** betterleaks looks for them, with its own rules and those in `.github/ai-pr/betterleaks.toml`. A file
  with a hit is not sent, a CI log and the comment show `[secret]` in place of the rest of the line, and a log with a
  private key is not sent at all. A call such as `token = read(env)` looks like a password, so it counts too. If betterleaks
  is missing or fails, nothing is sent, posted or committed, and the summary of the run says so.
  No scan finds every way to write a secret: a value on the line after `password:` in a diff passes, for example. Known
  gaps are in [#1734](https://github.com/ray-manaloto/dotfiles-v2/issues/1734). The scan is a second net, not a reason to commit a secret.
- **Fixer:** after a failed `Lint and gates` or Python test job of a ready PR, or on `/ai-fix` or `/ai-fix F1`, it proposes a small change,
  checks it in a job without secrets, and commits it through the `ray-manaloto-autofix` App. That check is quick and
  static; whether a failed test passes now shows only in the CI run of the new commit. At most two commits per PR,
  only in the files that `fix_files` in `ai-pr.yml` names, never when auto-merge is on. No gate or check may lie there.

The parts: `ai-pr.yml` starts it, `ai-pr-agent.yml` is the reusable workflow, `.github/ai-pr/agent.py` does the work.

## Add it to another public project

1. Copy `.github/ai-pr/project-caller.yml` to `.github/workflows/ai-pr.yml` in that project. Keep `@main`.
2. If the project still has its own `openai-review.yml`, remove it in the same pull request.

Nothing else is needed for Claude: the sign-in rule and the four `AI_PR_ANTHROPIC_*` variables cover the organization.
The prefix keeps them apart from a project's own `ANTHROPIC_*` variables, which would win over the organization's.
Without an OpenAI key the project gets one review for risky files too, and the comment says so. For the second one, add
`OPENAI_REVIEW_API_KEY` to an environment `openai-pr-review` that is limited to `main`. The small file does not
start the fixer, because each project first has to name its files and its test command.

## When Claude does not answer

- `not set up`: one of the four variables is missing, or the job has no `id-token: write`.
- `HTTP 401`: the sign-in rule did not match. Anthropic shows the reason only on
  [its history page](https://platform.claude.com/keys/workload-identity?tab=history). The rule needs the subject
  `repo:ray-manaloto@227192835/*` with the number, because our repositories use GitHub's immutable subject.
- `HTTP 400` or `HTTP 429` with a word about credit or a limit: the credit or the monthly limit is used up.
