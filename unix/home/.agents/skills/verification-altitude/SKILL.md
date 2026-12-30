---
name: verification-altitude
description: >-
  Choose the altitude of a verification before writing it: a doctor check or hk
  step for facts about real repo files (pins, versions, workflow text,
  settings, "A matches B"), a unit test for logic in our own code (parsing,
  branching, retries, decisions, CLI behaviour). Use whenever you add, change,
  fix, delete or review a test, a doctor check or an hk step, whenever a task
  says "add a test", "test this config", "meta-test", "reduce tests" or
  "test diet", and when filling the Stage 1 `verification_altitude` line before
  pr:ship.
metadata:
  upstream-kind: original
---

# Verification altitude

Verify each claim at the lowest layer that sees the real thing. A doctor check or hk
step reads the real file at push time; a unit test of the same fact re-asserts a copy
that can drift from it.

## 1. Place the claim

| Claim is about | Altitude | Home |
|---|---|---|
| A fact in a real repo file (pin, version, workflow text, setting, `hk.pkl`, "A matches B") | doctor check or hk step on the real files | `[doctor.checks.<name>]` in the topic file under `mise/conf.d/doctor-<topic>.toml` (user-global: the `conf.d/doctor-<topic>.toml` beside the global mise `config.toml`), `tasks/py/doctor_checks.py`, `hk.pkl` |
| Logic in our own code (parsing, branching, retries, decisions, CLI behaviour) | unit test | `tests/test_<area>.py` |
| Logic inside a doctor check with real branching | unit test of that logic, plus the check's canary | both |
| A flaky test of real logic | fix the test | the same test |
| Live end-state behaviour that needs a real environment (a harness answers, a login is stored) | live gate task or deep/advisory doctor row, never pre-commit | e.g. `container:guest-smoke`, `doctor:guest-mcp-auth` |

Done when each new claim has exactly one home from the table.

Verification budget (#844): a check of live or repo state is a `run =` shell line in `[doctor.checks.*]`, an hk builtin or a short shell task. New lines under `tests/`, `tasks/py/doctor_checks.py` or `tests/fixtures/doctor-canaries/` need a written justification that the change tests logic in our own code (a `Verification-Justification: <reason>` commit trailer; the `verification-budget` pre-push step fails on net growth without one). Proof for a state check is one red and one green run pasted in the PR body.

## 2. Give every check a known-bad case

A check proves itself by failing. Keep one compact known-bad fixture per doctor check
or hk step under `tests/fixtures/doctor-canaries/<check-name>/`: `tree/` is a minimal
repo that violates the check, `expect.txt` names the substring the failure must
print. The hk step `check-canaries` runs the registered check against each fixture and
requires a non-zero exit with that substring. Any registered check missing a canary is
listed in `uncovered.txt`; a new check enters with its canary, and the step refuses a name
added to the list since `origin/main`. A check already on `origin/main` without a canary only warns, so a concurrent merge never fails your branch. The runner takes a simple argv `run` command. A check whose `run` calls nothing under `tasks/py/` (a one-line shell command) needs no fixture: its proof is one red and one green run in the PR body.

For a replacement, take the failing input from history or the old assertion. When a message repeats a
command, mutate only the command. When a check requires a file to exist, try a deletion-only change. An hk step can skip a
deleted path. Put the existence check where it still runs without the file and prove the deletion fails.

For cancellation, signal the same process the runner targets. Check that descendants stop writing,
including one that ignores TERM. Test an internal deadline separately.

Done when `mise exec -- hk check --all --step check-canaries` is green and your check has a canary (or an entry in
`uncovered.txt` that an existing reduction step already owns).

## 3. Reduce tests through the plan only

Reduction runs as the staged series in the test-reduction plan: each step lands the
replacement check, shows it red on a known-bad case and green on the real tree, and
only then removes the tests it replaces. A feature PR carries its own new verification
and leaves existing tests alone.

Done when the PR names its reduction stage, or states that it is not one.

## 4. Fill the Stage 1 line

Stage 1 reports carry `verification_altitude: {result, note}`:

- `checks-only`: facts verified by a doctor check or hk step; no test added.
- `project-code-tests`: tests exercise logic in our own code.
- `both`: each, for its own claims.
- `reduction-step`: a stage of the reduction series, replacement proven first.
- `no-verification-change`: nothing at this layer moved.

`note` names the check or test that verifies the change. The guard refuses a `TODO` placeholder and any other `result`, and refuses a missing
line.

## 5. Read the warning

The hk step `test-altitude` prints `WARN` for a test function added in the diff that
reads a real repo config file with no `tmp_path` fixture. Move that claim to a doctor
check or hk step. When the test exercises logic and merely reads a real file for
input, add `# altitude-ok: <reason>` on the function or the two lines above it.

Done when no `WARN` remains unresolved or each carries an `altitude-ok` reason.

## 6. Never drop Tier A

A small never-drop set holds the tests whose subject is our own logic or a security
invariant, not repo state. Per project, Tier A is declared in its reduction plan; in
knowledge-base-v2 it is `test_source_refresh.py`, `test_triage.py`,
`HooklessGitEnvTest` and `test_review.py::ReviewTests`. Reduction stages may trim,
split or parametrize them, never delete their assertions.

## 7. The uniform policy (every project)

This skill is the one policy for every repo in the fleet, not a dotfiles-v2 local
habit. A project adopts it by consuming the dotfiles-v2 environment; its own docs
point here instead of restating the rules.

- Severity is a ledger fact, never description prose: a new check starts `warn`
  with an expiry, then flips to `fail` (D138 `doctor-severity.json` where the
  project has a ledger). Gates block only `fail` at ledger `fail`; `error`
  retries once then goes advisory; `blocked` reports the root cause once.
- Suppress nothing silently. A suppression carries a reason, a D-id and an
  expiry, and the gate prints it every run.
- Consumers read `mise doctor project --json`, never the human text.

## 8. Enforcement: checks and the reviewer agent

Two enforcers back this policy in every harness:

- Machine: `check-canaries` and `test-altitude` hk steps (pre-commit / check),
  plus every project doctor row.
- Agent: the `verification-altitude-reviewer` reviewer at Stage 1 review. It
  flags a diff that adds a unit test for a static repo fact, that deletes
  outside a staged reduction series, or that touches Tier A; the Stage 1
  checklist item "verification altitude line filled" is its gate.

Done when a review's findings either cite a check/test home per §1 or an
`altitude-ok` reason, and no guarded violation is left unaddressed.
