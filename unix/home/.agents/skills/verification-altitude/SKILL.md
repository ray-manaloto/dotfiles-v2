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
| A fact in a real repo file (pin, version, workflow text, setting, `hk.pkl`, "A matches B") | doctor check or hk step on the real files | `[doctor.checks.<name>]` in `mise.toml`, `tasks/py/doctor_checks.py`, `hk.pkl` |
| Logic in our own code (parsing, branching, retries, decisions, CLI behaviour) | unit test | `tests/test_<area>.py` |
| Logic inside a doctor check with real branching | unit test of that logic, plus the check's canary | both |
| A flaky test of real logic | fix the test | the same test |

Done when each new claim has exactly one home from the table.

## 2. Give every check a known-bad case

A check proves itself by failing. Keep one compact known-bad fixture per doctor check
or hk step under `tests/fixtures/doctor-canaries/<check-name>/`: `tree/` is a minimal
repo that violates the check, `expect.txt` names the substring the failure must
print. The hk step `check-canaries` runs the registered check against each fixture and
requires a non-zero exit with that substring. Any registered check missing a canary is
listed in `uncovered.txt`; a new check enters with its canary, and the step refuses a name
added to the list since `origin/main`. A check already on `origin/main` without a canary only warns, so a concurrent merge never fails your branch. The runner takes a simple argv `run` command.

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

`note` names the check or test that verifies the change. The guard refuses a `TODO` placeholder and any other `result`, and warns on a missing
line (it becomes required after the merge queue drains; follow-up 2026-12-11).

## 5. Read the warning

The hk step `test-altitude` prints `WARN` for a test function added in the diff that
reads a real repo config file with no `tmp_path` fixture. Move that claim to a doctor
check or hk step. When the test exercises logic and merely reads a real file for
input, add `# altitude-ok: <reason>` on the function or the two lines above it.

Done when no `WARN` remains unresolved or each carries an `altitude-ok` reason.
