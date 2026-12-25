# Handoff: pytest latency (current spec, shepherd, rewritten 2026-12-06)

unblocks: none
The development scratch directory holds `egm-pytest-review-report.md` (agy EGM review) and `lead-2026-11-30/research-test-diet.md` (standalone Linux pytest on pc at 22872388, 160 s wall).
Owner answers: optimise BOTH pre-push latency and CI time; CI is the backstop; profile on pc first. EGM: the Mac matters too.

## Owner ruling (verbatim, typed 2026-12-06; recorded in owner-decisions-2026-12-06-guest-firstrun.md)

"unfreeze the pytest-latency-egm work (test_deps_bulk_cancel, test_gh_watch_run, test_apt_snapshot_guard) and have the shepherd queue it"

- D108's freeze is lifted for THIS item only (lead's reading; the scope beyond the three named modules is inferred, not owner-confirmed).
- Queue position 5: right after guest:probe, ahead of scheduled-jobs-mise-managed (lead placement). Every ship waits on the suite.

## Acceptance

- Measured BEFORE and AFTER per module (per-test JUnit times from `py:test`) and full-suite wall time on pc, same SHA lineage, idle machine.
- NO test is deleted to save time unless it sits in a test-diet batch (batches 0-3 are unfrozen; 4+ frozen). Speed comes from fixtures, spawns, sleeps, in-process calls.
- Each change is its own small PR, verification-altitude applies, pytest only via gate:slot.

## Phase 0: profile (no repo edits)

- In checkouts of the same SHA inside the pc container and on the Mac, run `report=$(mktemp) && mise run py:test -- --durations=50 --junitxml="$report"` on each idle machine. Keep each report. `py:test` takes a gate slot and uses xdist worksteal. The profiling arguments force a fresh run and leave the shipping receipt untouched.
- CI step timings from the last 5 main runs (betterleaks 38.8 s, isolated-import-lint 31.2 s per EGM; verify).
- Output: measured-seconds table per bucket (conftest startup, spawn-bound modules, top 50 tests, CI non-pytest steps) in the PR description. Tag [V]/[U].

## Phase 1: named targets (measured CPU at 22872388), one PR each

1. tests/test_deps_bulk_cancel.py: 32.8 s / 11 tests.
2. tests/test_gh_watch_run.py: 29.2 s / 32 tests.
3. tests/test_apt_snapshot_guard.py: 24.6 s / 25 tests.
4. tests/conftest.py:31-78 `_real_tool_dirs()` runs 7 `mise which` subprocesses per xdist worker: resolve once in the controller (pytest_configure / workerinput or env cache). Keep the `mise which` pin rule in its docstring (stale-binary shipkit case).
5. Compare the xdist options in the `hk.pkl` pre-push fallback and `local_gate_receipt.py suite`. Both should use `--dist worksteal`. Coordinate any hk.pkl edits with other streams.

## Phase 2 (only if phase 0 shows it pays)

In-process calls for high-spawn pure-Python linter tests (keep one `-I -B` subprocess smoke each); CI non-pytest bottlenecks; fix verification-altitude/SKILL.md:33-37 vs doctor_canaries.py contradiction.

## Not in this stream (still frozen or owned elsewhere)

- test_gates.py (40.5 s CPU / 262 cases) R1/R5 table-driven consolidation: removes tests, so it is test-diet R1/R5, frozen under D108.
- tests/test_task_scripts_bash32.py to a Darwin hk step: test-diet batch 8 (frozen); deleting the pytest file is a deletion.
- Dropping pre-push pytest, migrating 160-330 tests (EGM: refuted, 0 s saved, macOS blind spots).

## Added (lead 18:3x): flake evidence

- tests/test_deps_bulk_cancel.py::test_timeout_keeps_child_output failed in #567 CI rerun (run 47717784287, attempt 2, head 674fdf50): assert started in empty string. Add as a flake-under-load case next to its 32.8 s runtime finding.
- Three different tests flaked across two attempts on one PR (self-credential-url pr_land, test_pc_runner_stop cap = head lacked #614 not a flake, deps_bulk_cancel): the CI suite is load-sensitive. Measure flake rates under CI load (repeat runs under xdist on pc with background load), not only runtime. Never just retry; root cause or a documented bound.

## Scope split (lead 18:4x)

- Flake-rate measurement and flake root-causing moved to ci-flake-sweep. This stream keeps the runtime work only; keep the 32.8 s deps_bulk_cancel runtime finding.
