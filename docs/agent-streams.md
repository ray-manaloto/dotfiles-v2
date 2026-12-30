# Launching agent streams

One stream is one task agent working in its own `wt/<slug>` worktree. The shepherd starts a queued stream with one
command and no owner step:

```sh
~/.local/bin/dotfiles-sanctioned agents:launch <slug>                           # launch
~/.local/bin/dotfiles-sanctioned agents:launch <slug> --harness agy --dry-run  # check preconditions, print tab.new argv
~/.local/bin/dotfiles-sanctioned agents:launch session-retro --arg WINDOW=latest --dry-run  # template stream
```

The managed Claude settings allow exactly that form (`Bash(~/.local/bin/dotfiles-sanctioned agents:launch *)`, owner
decision 2026-12-06 "Sanctioned form + drop tab.new allow"). `herdr-app do tab.new` itself has no allow rule, so a
hand-built launch goes through the auto-mode classifier like any other unlisted command. The one other tab the launcher opens
is a project lead's: `~/.local/bin/dotfiles-sanctioned container:project-lead-tab <repo> [--name N] [--space ID]`
(docs/project-containers.md); the launcher validates those arguments itself and the tab runs the pinned `container:rc`.

## Queueing a stream: a merged PR

The roster is committed in `unix/home/.config/mise/assets/agent-streams/`, and the launcher reads it only from the
pinned origin/main export that `dotfiles-sanctioned` runs it from. A queue entry or prompt written in a worktree, in
the main checkout or in any local file is never seen, so only a merged PR (reviewed, merged by the lead) queues a
stream (owner ruling 2026-12-06, "Close with a real fix"). The repository is public: prompts and handoffs must hold no
secrets, private paths or hostnames (the private-paths hooks enforce it).

| File | Written by | Content |
|---|---|---|
| `queue.json` | a PR the lead merges | `{"queued": [{"slug": "<slug>", "handoff": "<repository-relative path of a committed handoff>", "harness"?: "<agy, claude, or codex>", "template"?: true, "args"?: {...}}]}` |
| `prompts/<slug>.md` | the same PR | the stream's prompt; it must name its handoff path (and may use declared `{{KEY}}` placeholders when `"template": true`). The launcher passes its text to the harness |
| `~/.local/state/dotfiles-v2/agent-streams/launches.jsonl` | launcher | one record per launch: time, slug, harness, harness_reason, template, args, terminal, tab, space, session name, mode, worktree, PLAN_ID, prompt sha256, verified, settings unchanged, busy agent tabs, admission warnings (never trust input) |

The worktree comes from `mise run worktree:new <slug>` (branch `wt/<slug>`, PLAN_ID pinned in its `mise.local.toml`).
The doctor row below fails when a committed entry lacks its prompt or handoff.

## Queueing work on an existing branch

The slug must equal the existing worktree's branch name without `wt/` (for example `guest-firstrun-zero-touch` for
`wt/guest-firstrun-zero-touch`). The worktree cannot hold the new handoff yet, and the launcher refuses a handoff that
differs from the main checkout's HEAD. After the queue PR merges and the main checkout is fast-forwarded, commit the
handoff in that worktree before launching. First `git -C <worktree> status --porcelain -- <handoff path>` must print nothing; if it prints anything, stop and reconcile, because the checkout overwrites staged, unstaged and untracked changes at that path. Then `git -C <worktree> checkout "$(git -C <main checkout> rev-parse HEAD)" -- <handoff path>` (the launcher compares against the main checkout's HEAD) then `git -C <worktree> commit -m "chore: add stream handoff" -- <handoff path>` (the path limit keeps any other staged change out of the commit). The handoff file itself merges cleanly later because both sides hold identical content; any other conflict is resolved as usual. Only the handoff may differ; any protected path that differs is still refused.

## What the launcher refuses

`agents:launch` exits 2 and prints one `agents:launch: refused: <reason>` line per failing precondition:

- it is not run through `dotfiles-sanctioned` (no pinned `DOTFILES_TRUSTED_ROOT` equal to its own export);
- the slug is not `[a-z0-9][a-z0-9_-]*`, is not queued in the committed roster, has no prompt, its prompt does not
  name its handoff (or uses undeclared `{{KEY}}` placeholders), or the handoff is not a repository-relative committed file;
- `--harness` is not `auto`, `agy`, `claude` or `codex`, or `--arg KEY=VALUE` fails template allowlist validation
  (`^[A-Za-z0-9._:/-]+$` without path traversal, matching any per-arg `pattern`, on a `"template": true` stream);
- no `wt/<slug>` worktree of the caller's repository exists, or it pins no PLAN_ID;
- the repository's origin is not a `github.com/ray-manaloto/*` repository;
- the worktree's `.claude/`, `.mcp.json`, `CLAUDE.md`, `CLAUDE.local.md`, `.agents/` or `.gemini/` differ from the main checkout's HEAD
  (committed or not; fast-forward the main checkout if origin moved), and so must the stream's handoff file, which the
  new session reads from the worktree, or hide an edit behind assume-unchanged or
  skip-worktree; or the worktree root holds any untracked or git-ignored session or mise config file (such as
  `.claude/settings.local.json`, `.mise.local.toml`, `.config/mise/config.local.toml`, `.config/mise/conf.d/`,
  `mise.<env>.local.toml` or `.tool-versions`) other than `mise.local.toml`, or `mise.local.toml` holds more than
  the `[env]` `PLAN_ID` pin (and optional `GITHUB_ISSUE = "<digits>"`). Each would give the new session settings, hooks, MCP servers, tasks or env nobody
  reviewed, so launch a stream before it edits them;
- `hc ls --json` has a row without address or state, or a tab's `foreground.cwd` cannot be read (fail closed);
- a live tab is already named `<slug>`, or a live tab's `foreground.cwd` is already inside that worktree;
- resource-bound admission refuses one more tab (see [Admission](#admission-utilization-bound-with-a-safety-floor)):
  a `gate:slot` host signal crosses its threshold — memory PSI, macOS memory-pressure level, CPU PSI, macOS CPU
  idle+nice, disk use at the fleet fail threshold, or 1-minute load over 2x the core count — and the refusal
  names the metric. Gate admission closed for such pressure refuses the same way, with gate:slot's reason when
  no parsed metric names it;
- the gate slots have no free lane (`gate:slot --status`; an unrecognised or failed status fails closed);
- for `claude` launches, the managed `permissions.defaultMode` (settings-common.json) is not `auto`, `default`, `acceptEdits` or `plan`
  (`bypassPermissions` and `dontAsk` are always refused), or the live `~/.claude/settings.json` carries another mode;
- no herdr space: it uses the calling tab's space (`HC_TERMINAL_ID`) unless `--space <id>` is given;
- another `wt/*` worktree of the repository has been [`finished-unshipped`](#stream-state) for over an hour with no
  live session (or the open PR list cannot be read). The refusal lists each such worktree with its head, gate receipt
  and PR head. Finished work ships first: `~/.local/bin/dotfiles-sanctioned pr:reship <worktree>`, adding
  `--title` and `--body-file` when it has no open PR ([re-shipping](shipping/reship.md)). When the open PR list cannot
  be read (gh fails or returns a full page), the state is unknown and the launch is refused with that reason. `--reason "<text>"` overrides this one refusal; the reason and the waiting
  worktrees go into the launch record.

It accepts no arbitrary pass-through flags (`--reason` is only logged, `--harness` selects `auto`/`agy`/`claude`/`codex`, and `--arg KEY=VALUE` substitutes only allowlisted placeholders on `"template": true` entries). Launches are serialised by an flock on
`~/.local/state/dotfiles-v2/agent-streams/.launch.lock`, held from the checks through verification; a launcher waits at most 180 s for it.

## Admission: utilization-bound, with a safety floor

There is no fixed tab count. A new tab is admitted while host headroom allows, judged on the same signals
`gate:slot` publishes in `gate:slot --status` (`tasks/py/gate_slot.py`), and the refusal names the metric that
crossed its threshold:

| Signal | Refuses at |
|---|---|
| memory PSI (`mem-psi`) | 25% |
| macOS memory-pressure level | 4 (critical) |
| CPU PSI (`psi-cpu`) | 90% |
| macOS CPU idle+nice | below 8% |
| disk used (fleet `disk_fail_percent`, `fleet-registry.json`) | 95% |
| 1-minute load | over 2x the core count |

A signal a platform does not publish (PSI off Linux, memory level off macOS) never refuses, exactly as in
gate_slot. The thresholds are declared once in the fleet registry (`admission` block and
`retention.disk_fail_percent` in `unix/home/.config/mise/assets/fleet-registry.json`); `gate_slot.py` and the
launcher both read them from there, and `mise run gate:slot --status --json` prints the machine-readable verdict
for any other launcher or dispatcher (`admit`, `hold` naming the signal and its value; exit 0 admits, 1 holds).
A held task stays queued; it is not refused for good.

Busy tabs are the local `claude-code`, `codex`, `antigravity` and `opencode` tabs whose status is not `done`
(counted from `hc ls --json`). The count feeds one rule, and it is not a cap:

- **Safety floor (1):** with no busy agent tab, resource pressure warns instead of refusing, so one stream can
  always start. A full disk is the exception: it refuses at any count, because a launch onto a full disk fails
  every agent (the 2026-12-02 disk-full incident; gate:slot never waives its disk guard either).

The launcher records the busy tabs and any admission warnings in `launches.jsonl`.

The gate lanes are separate: no free lane (or an unrecognised/failed `gate:slot --status`) still refuses,
whatever the headroom, because the lanes hold the heavy local gates.

## What a launch does

A concrete `--harness` wins. With `--harness auto` (the default), the launcher honors a queue entry's
`"harness"` pin. Otherwise, after admission, it reads the live subscription allowances with `env:quota --json`.

- It uses the meter's `may_try` decision and compares the remaining allowance for Codex and Antigravity.
  More remaining wins, with Codex first on a tie. Only the group containing the interactive Antigravity
  model in the CLI settings counts. The meter takes the least remaining across its windows, including the five-hour limit.
- It checks Claude only if neither primary harness can start. A review minimum never disqualifies a small, usable balance.
- The launcher retries an old, missing or failed reading once, then explains any skipped harness.
  If no subscription is confirmed usable, it exits 2 with a reason for each harness. API credits never qualify.

The launcher prints its choice and reason even on a dry run. A real launch also records them as `harness`
and `harness_reason`, separately from the operator's `--reason`. The subprocess runs without changing the caller's working directory.

```sh
herdr-app do tab.new --space <space> --name <slug> --folder <worktree> --focus false \
  --argv '["claude","--name","<slug>","--permission-mode","<managed mode>","<prompt text> ... Your worktree is this folder (...)"]'
# or for agy (D18 interactive only):   --argv '["agy","-i","<prompt text> ..."]'
# or for codex:                        --argv '["codex","--no-daemon","<prompt text> ..."]'
```

It then waits up to 60 s until the new terminal's foreground process matches the launched harness (`claude --name <slug>`, `agy -i`, or `codex --no-daemon`), its `foreground.cwd`
is the worktree, and `hc read` shows the prompt
footer, and appends the record to `launches.jsonl`. An unverified launch exits 1 and is still logged. After a Claude launch
succeeds, confirm the session in `ListAgents` under `<slug>`.

## Reading herdr state: `foreground.cwd`, not `cwd`

In `hc get <t> --json`, the top-level `cwd` is the folder the tab was opened in. The directory the tab is in now is
`foreground.cwd`, and the running command is `foreground.argv` (a resumed Claude shows its real flags there).
The launcher and the doctor row read the `foreground` fields. A plain shell that was `cd`-ed into a worktree keeps
`pr:land` from removing it, so the launcher never types `cd` into any terminal.

## Doctor row `agent-tabs-launched-right`

Mixed severity (`mise run doctor:explain agent-tabs-launched-right`). It fails only on repo facts: the managed
`permissions.defaultMode` is not an allowed launch mode, or a committed queue entry lacks its prompt, committed
handoff, valid template `args`, or valid `harness`. On live tabs it prints WARN lines and
passes (CI and repo scope skip them): every live local agent tab whose `foreground.cwd` is not a `wt/` worktree or cannot be read (the coordinator tabs `agent-shepherd`, `lead-agy`, and `shepherd-agy` excepted), every Claude tab without `--name`
or with a refused mode (`--dangerously-skip-permissions`, `bypassPermissions`, `dontAsk` in `foreground.argv`),
every Antigravity tab running with `--dangerously-skip-permissions` or `--allow-dangerously-skip-permissions`,
and every non-agent pane whose `foreground.cwd` sits inside a `wt/` worktree, with the tab id, pid and path.
A mode switched inside a running session does not show in its argv, so the row cannot see it.

## Stream state

A stream's state is computed from facts, never typed by hand. One helper, `unix/home/.config/mise/lib/stream_state.py`,
derives it, and agents:launch, `pr:reship`, the doctor row below and ready:table's blocker owners all reuse it. In
precedence order:

| State | Derived from |
|---|---|
| `launched` | a live herdr tab is named `<slug>`, or its `foreground.cwd` is inside the `wt/<slug>` worktree |
| `finished-unshipped` | the worktree is clean; HEAD has the Stage 1 and Stage 2 receipts that `--check-push` accepts (report unchanged and naming HEAD, a passing `--run`); HEAD is not on origin/main and is not the head of a PR from this branch merged into main; no open same-repository PR (on any branch) has HEAD as its head. Any failed git, gh or receipt read makes the state unknown, and launches refuse |
| `staged` | queued in the committed `queue.json` and the worktree exists |
| `queued` | queued in the committed `queue.json` with no worktree |
| `none` | anything else |

The local-gate receipt is not part of `finished-unshipped`. It is a `pr:reship` precondition, and the refusal and the
doctor row report it.

### The published roster and doctor row `roster-state-drift`

The shepherd publishes its stream order to `~/.local/state/dotfiles-v2/agent-streams/roster.md` (`DOTFILES_ROSTER`
overrides the path). It is outside the repository because the order names private context. The file is Markdown. Any
table whose header has a `stream` column and a `state` column is read, and other columns and prose are ignored:

```markdown
| stream | state | note |
|---|---|---|
| vm-rc | finished-unshipped | #607; re-ship next |
| container-trash | hold | #608; needs gates |
| guest-tool-state | launched | cert B2 |
```

- `stream` is the slug. `wt/<slug>`, `vm:rc` and `**vm-rc**` all read as `vm-rc`.
- The first word of `state` is the claim, and the rest of the cell is a note. `launched` (or `running`, `working`)
  claims `launched`. `staged` claims `staged`. `queued` claims `queued` or `staged`. `hold`, `held` and `waiting` claim
  "not launched and not finished". `finished-unshipped` and `none` claim themselves.
- Any other first word, such as `pr:ship running`, claims nothing.

Doctor row `roster-state-drift` is mixed severity (`mise run doctor:explain roster-state-drift`). It fails on each row
whose claim contradicts the derived state. It also fails on a row whose text says `needs gates` while the local-gate
receipt is at HEAD. Example: "HOLD; new head 779cfb4b needs gates" after the gates passed on 779cfb4b.

It warns, and passes, in these cases:

- no roster is published;
- the roster has no stream/state table;
- herdr or `gh pr list` cannot be read.

CI and repo scope skip it.

## Known limits

- The `DOTFILES_TRUSTED_ROOT` check stops accidental direct runs; it is not the boundary. Running the module by
  hand with a forged variable is not covered by any allow rule, so it goes through the classifier like any other
  unlisted command. The boundary is the permission layer: only the sanctioned form runs prompt-free.
- Another tab started by hand, for example `claude --bg` or `herdr-app do tab.new` approved by the classifier, is
  not checked by the launcher; the doctor row reports it afterwards.
- The plain `mise run agents:launch` form (never use it; sanctioned-legacy-ok) runs the copy of the task in the
  caller's own checkout (`[task_config]` includes `unix/home/.config/mise/tasks`), so it is never allowed; only the sanctioned form, which runs the pinned
  export of `origin/main`, is (tests/test_dotfiles_sanctioned.py shows both).
