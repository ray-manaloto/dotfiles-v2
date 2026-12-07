# Handoff: test-diet batches 0-3 (slug kept as test-diet-batches-0-2) (shepherd, 2026-12-06)

unblocks: none
Source: `~/dev/tmp/lead-2026-11-30/research-test-diet.md` section 8 (batches 0, 1, 2, 3). Research agent test-diet-altitude is idle; this is a fresh stream. One PR per batch (stop at READY after each PR until lead merges and shepherd resumes you for the next batch); serialise `hk.pkl` edits with other streams.

## Owner rulings (verbatim, AskUserQuestion 2026-12-06)

- D108 timing: "Unfreeze batches 0-2 only (Recommended)"
- Source-text greps: "Migrate all to hk" (this is batch 3)
- Batch 3 timing: "Unfreeze batch 3 too (Recommended)" (recorded in owner-decisions-2026-12-06-guest-firstrun.md, section "test-diet batch 3")
- Home when both fit: "hk for single-file static, doctor for cross-file or live (Recommended)"
- Coverage floor: "No global floor; require a per-check known-bad case (Recommended)"
Owner rule of 2026-12-04 quoted in the report: "i dont have a zero unit-test policy".

## Scope

- Batch 0: `hk test` known-bad cases for hk steps wired into `check`; skill sentence; refresh `docs/test-inventory.md`; move `~/dev/tmp/lead-2026-11-30/test-reduction-plan.md` into `docs/`.
- Batch 1: delete the 10 C and 4 D tests (incl. test_deps_bulk_mise.py:376) and ~20 C-part lines, each only after its covering check gains a known-bad case (report section 7 table).
- Batch 2: `py39-compat` glob gains `dotfiles-sanctioned`, `lib/reviewer_plugins.py`, `pc_hub/lifecycle.py` **plus** matching `"py39"` lockstep entries in `pyproject.toml` `[tool.ruff].per-file-target-version` (enforced by `tests/test_py39_compat.py:49-58` and `hk.pkl:581`); delete the 3 AST tests; `test_offload_task_syntax.py` becomes a `py_compile` step.
- Per PR: replacement lands red then green first, only then delete; record count and suite time; Stage 1 `verification_altitude: reduction-step`; keep pre-push parity and Mac-only coverage; keep test_hk_prepush_parity.py (report correction 1).
- Batch 3 (runs right after 0-2, same P3 stream, position 7): `task-script-contracts` hk step with a rule table and `diagnostic_format` covering up to 33 source-text-grep tests (`prePushSteps` forbids `cache = true` per `hk.pkl:973,1001-1035` / `tests/test_hk_prepush_parity.py:159`, so omit `cache = true` or set `cache = false` in `prePushSteps`). Each grep becomes an hk step with a known-bad case (`hk step test`), red first, then delete the test. Report Appendix B "hk task-script-contracts" lists them.
- Out of scope: batches 4-8 and R1/R5 (frozen), other repos (Q5 open).

## Process

Own worktree via worktree:new; task-agent-brief + verification-altitude skills; pytest only via gate:slot; pr:ship to READY and stop. Launch only after the lead places it in the queue and the shepherd launches it with agents:launch.
