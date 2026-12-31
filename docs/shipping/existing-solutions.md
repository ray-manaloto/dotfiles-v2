# Compare existing solutions before writing code

A change to tooling needs a section `## Existing solutions` in its `task_plan.md` before the first edit (#1292, D184).
Without it, the edit and the commit are refused. The refusal names the plan file, says what is missing and prints the
command that signs the plan again.

**The check judges form and minimum only.** It can't tell good research from bad. The lead reads the section before the
first edit; that is part of the rule, not a courtesy.

## What a change needs

| Change on the branch | Section |
|---|---|
| Docs, tests, fixtures, generated files, lock files, anything that isn't tooling | none |
| Up to 50 added lines of tooling (D641) | short form |
| More than 50 added lines of tooling | full form |
| A new script, task, hook, workflow job, hk step or service, whatever its size | full form |

All lines since the merge base count together, new and unstaged files included. A moved file isn't a new one,
unless its old place or name didn't count, such as `tests/`. Links and files that git ignores never count.
In a stack, a branch answers only for its own layer. Git must know the layer below as its upstream; it does if the
branch was made from `origin/wt/<parent>`, otherwise run `git branch --set-upstream-to=origin/wt/<parent>`.
A mise task counts as new when it has its own table, `[tasks.name]`, or its own file.
A job or hk step that replaces another in the same number can't be told from a rename; only its lines count then.
The full form is always accepted where the short one is enough.

**Short form:**

```markdown
## Existing solutions

- Small change: what changes, in one line
- Owner requests: #1292, D184
- Release notes: hk 2.19.0 read, nothing about this
- Earlier work: Searched: closed pull requests and branches for "x", none
```

**Full form:** five numbered points. Each covers a part of what the owner asked for in D184.

| Point | Minimum | D184 field |
|---|---|---|
| 1. Own tools | a version in use and the page or release note read | release notes read |
| 2. Ready-made solutions | two links, or `Searched:` and what was searched | adopt-or-build verdict |
| 3. Owner requests and earlier work | lines `Owner requests:` and `Earlier work:`, each with an id, a branch or `Searched:` | owner requests traced, prior work searched |
| 4. Verdict | "taken" or "not taken" for each one, and why | adopt-or-build verdict |
| 5. Left to build | not empty | adopt-or-build verdict |

For something new (last row of the first table), point 1 also needs a link and a word on what mise can do.
Keep each point short and put the details into `findings.md`: sessions see only the first 50 lines of a plan.
"Not applicable" needs a reason in each point where it stands. "It's our own script" is never one.

## Where it is checked

- **At the edit:** `agy-pwf-guard.py`, in Claude, Codex and Antigravity. It sees edit tools only.
- **At the commit:** the hk `pre-commit` step `existing-solutions`. It sees what is staged, so also what a shell command
  wrote. It runs in task worktrees only.
- **At the upload:** follows as the second part of #1292.

Both run `unix/home/.config/mise/lib/existing_solutions.py`, which uses no network and no model.

## Settings per repository

`existing-solutions.json` in the repository's root holds the line limit, the file patterns and `plans_since`
([schema](../../schemas/existing_solutions.schema.json)). It is read from the merge base, so a branch can't loosen its
own limits.

- **No such file on the main branch:** the project hasn't switched the check on. The edit guard refuses nothing there; Claude and Antigravity
  show one hint at the start of the work.
- **`plans_since`:** a plan whose id starts with an earlier date isn't checked, so running work isn't stopped.
- **A broken file:** refused at the commit, so it shouldn't reach main. If it does, edits and commits are refused until a
  branch repairs it. That branch is judged by the built-in limits, not by its own.

## When the check itself breaks

| | Edit | Commit |
|---|---|---|
| Section or point missing, plan or settings unreadable | refused | refused |
| The check crashes, takes too long or gives no valid answer | goes through; Claude and Antigravity show a warning | refused |

One bug would otherwise stop every edit on every machine, the repair included. The commit step runs the copy in the
worktree, so a branch that repairs the check can be committed.

Codex shows neither the hint nor the warning. Its hook launcher would have to change for that, Codex would have to trust
it again, and that restarts idle Codex tabs on the Mac ([restart rules](../codex-hook-trust.md)).
