# Handoff: ci-flake-sweep (lead 2026-12-06 18:4x; merges pr-land-pid-race-flake and the flake-rate measurement; v8 position 9)

unblocks: none
Why: three different tests flaked across two attempts on one PR (#567, run 47717784287 at 674fdf50): tests/test_pr_land.py::test_pr_land_requires_main_to_match_origin[self-credential-url] ("pr:land: cannot inspect cwd for PID 47240", exit 3, where the test expects the herdr-handoff refusal; passed on attempt 2), tests/test_deps_bulk_cancel.py::test_timeout_keeps_child_output (`assert 'started' in ''`), and test_pc_runner_stop (a head lacking #614; NOT a flake). Every flake reddens an unrelated PR's required CI and costs a rerun. See the pr-land-pid-race-flake notes folded into this handoff for the pr_land evidence (likely a herdr occupancy scan racing a PID that exits mid-scan on Linux).
Steps:

1. Measure flake rates for the full suite under CI-like load on pc. Use xdist plus background load and record the repeat count chosen from the measured run time. In the pc container, run `report=$(mktemp) && mise run py:test -- --junitxml="$report"` for each repeat. The argument forces a fresh run under a gate slot. Keep each report.
2. Rank the flakes by rate and by blast radius (how many PRs they redden).
3. Root-cause the top ones, starting with pr_land (product code if pr:land refuses because a PID vanished mid-scan, otherwise the fixture) and deps_bulk_cancel::test_timeout_keeps_child_output. Red loop first, record the reproduction rate before and after.
Never retry. Never quarantine or skip a test; a documented bound or a fixture/product fix only. Coordinate with shipkit#23 item D if the change belongs in shipkit herdr_tidy.
Out of scope: runtime reduction (pytest-latency-egm keeps it). Merge main, never rebase. Gates via `gate:slot` and `pr:ship-gates` per task-agent-brief step 4; pr:ship to READY; the lead merges. May ship as more than one small PR if the root causes differ.
