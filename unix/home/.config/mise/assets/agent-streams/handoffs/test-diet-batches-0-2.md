# Handoff: test-diet batches 0-3 (slug kept as test-diet-batches-0-2) (shepherd, 2026-12-06)

unblocks: none

Self-contained stream specification (no scratch files required; consolidated from the 2026-12-04 test-reduction plan and 2026-12-06 test-diet research report). One PR and one fresh worktree per batch; serialise `hk.pkl` edits with other streams.

## Per-batch worktree & session lifecycle (mandatory)

`pr:finish` / `pr:land` removes the prior batch's worktree and `wt/*` branch after merge and refuses removal while any live agent session occupies that worktree. Therefore:

1. For batch `k`, the agent works in a fresh worktree created for that batch, runs gates/reviews, ships PR `k` to READY, reports the PR number and head SHA to the live shepherd, and **stops** to vacate the worktree.
2. Before the lead runs `pr:finish`, the shepherd closes the finished batch tab (or moves it out of the worktree **and** renames it so no live tab keeps the `test-diet-batches-0-2` name, which `agents:launch` rejects on reuse) so the worktree is unoccupied when `pr:land` removes it and its branch.
3. After batch `k` merges and lands on `origin/main`, the shepherd creates a **fresh worktree** from updated `origin/main` via `mise run worktree:new` and launches a new agent session in that fresh worktree for batch `k+1`. Because `agents:launch` (`unix/home/.config/mise/lib/agents_launch.py:248-251`) fails closed for any slug not committed in `queue.json` + `prompts/<slug>.md`, reuse `mise run worktree:new test-diet-batches-0-2` after `pr:land` removes the prior worktree and `wt/test-diet-batches-0-2` branch (or commit new `queue.json` + `prompts/` entries before launching under distinct batch slugs). Never try to resume a prior agent inside its original/removed worktree.

## Owner rulings (verbatim, AskUserQuestion 2026-12-06)

- D108 timing: "Unfreeze batches 0-2 only (Recommended)"
- Source-text greps: "Migrate all to hk" (this is batch 3)
- Batch 3 timing: "Unfreeze batch 3 too (Recommended)" (runs right after batches 0-2)
- Home when both fit: "hk for single-file static, doctor for cross-file or live (Recommended)"
- Coverage floor: "No global floor; require a per-check known-bad case (Recommended)"
- Owner rule of 2026-12-04: "i dont have a zero unit-test policy"

## Global invariants across every batch PR

- Land or extend the replacement check/step and its known-bad case (`tests {}` + `hk test` for hk steps; canary under `tests/fixtures/doctor-canaries/<check>/` for doctor checks), show it **red then green** first, and only then delete superseded tests.
- Record the removed test count and measured suite time in the PR body and update `docs/test-inventory.md`.
- Stage 1 report: `verification_altitude.result = reduction-step`, `note` names the stage and replacement.
- Preserve pre-push parity (`tests/test_hk_prepush_parity.py`) and **all Mac-only coverage**:
  - Bash 3.2: `tests/test_task_scripts_bash32.py`, `tests/test_env_doctor_missing_count.py`, `tests/test_env_doctor_reviewer_plugins_row.py`, `tests/test_wrappers_and_tasks.py:900`, `tests/test_env_stats_and_ui.py:149`.
  - `/usr/bin/python3` 3.9: `tests/test_agy_code_review_guard.py:420` (delete only once the `agy-code-review-guard` doctor check prefers `/usr/bin/python3` on Darwin).
  - Darwin paths: `tests/test_codex_trust.py:749` `test_repo_managed_hook_source_path_is_compared_resolved`, `tests/test_codex_trust.py:767` `test_repo_managed_hook_symlink_loop_is_a_non_match`, `tests/test_env_doctor_path_rows.py:130` `test_mac_host_is_skipped_visibly_in_the_all_fan_out_off_darwin`, `tests/test_env_doctor_path_rows.py:135` `test_explicit_mac_host_target_still_fails_off_darwin`.
- Out of scope: batches 4-8 and R1/R5 consolidation (stay frozen) and other repos.

---

## Batch 0 — Tooling, skill update, `docs/test-reduction-plan.md`, and `docs/test-inventory.md`

1. Wire native `tests {}` / `hk test` known-bad cases into `hk.pkl` `check` for existing hk steps.
2. Add one sentence to `unix/home/.agents/skills/verification-altitude/SKILL.md` §2 specifying that hk-only steps use native `tests {}` blocks run via `hk test` (`tasks/py/doctor_canaries.py` stays doctor-only).
3. Refresh `docs/test-inventory.md` to current tree counts.
4. Create `docs/test-reduction-plan.md` from this self-contained specification:
   - **Rule applied to every stage:**
     1. Facts about real repo files are verified by a doctor check or hk step on the real files; tests that only re-assert them go.
     2. Logic in our own code keeps unit tests, including a check's real branching logic (parsers, decision tables); per-rule test clusters collapse to one table-driven test, never to zero when branches exist.
     3. Before a test cluster is removed, the check it exercised has a compact known-bad canary (`tests/fixtures/doctor-canaries/<check>/` for doctor checks; `tests {}` + `hk test` for hk steps) shown red then green.
     4. Replacements run at push time (`fastSteps` and `prePushSteps`), not only in CI.
     5. One PR per stage/batch (`verification_altitude.result = reduction-step`).
   - **Per-stage PR checklist:** (a) land/extend replacement check/step + known-bad case red then green; (b) only then delete superseded tests (keep table-driven logic tests); (c) record removed count and suite time in PR body and update `docs/test-inventory.md`.
   - **Staged R1-R10 summary (for `docs/test-reduction-plan.md`):**
     - **R1** (`tests/test_gates.py` doctor-meta clusters across `mise-lock-integrity`, `mcp-policy`, `reviewer-plugins`, `config-hygiene`, `codex-daemon-guest`, `env-doctor`, `mise-lock-fresh`, split by check family; keep `pr_ship`/worktree/`post-task-learn` logic tests and one table-driven parser test per family).
     - **R2** (`test_ship_protocol_hk_eval.py`, `test_hk_prepush_parity.py`, `test_hk_config_triggers.py`; keep `test_hk_prepush_parity.py` or migrate its 9 mutations into `hk test`).
     - **R3** (`test_ci_changes.py` workflow assertions -> `ci-workflow-invariants` / `ci-workflow-contract`; keep all `ci_changes.py` logic tests).
     - **R4** (`test_pc_hub.py` / `test_pc_hub_lifecycle.py` config assertions -> extend `pc-hub-config`; keep stub-harness behavior tests).
     - **R5** (`test_packslip_mise_pin.py`, `test_plugin_load_health.py`, `test_foreign_hooks.py`, `test_codex_catalog_warmer.py` meta halves; keep CLI/exec-bit and parser table tests).
     - **R6** (wiring tests -> generic registration/run-target/timeout check with canary).
     - **R7** (file-level scans in pytest: `test_task_scripts_bash32.py`, `test_offload_task_syntax.py`, `test_py39_compat.py:49`, `test_gates.py:3197`, `test_fnox_research_allowlist.py` -> hk steps).
     - **R8** (`test_dockerfile_phase1b_inputs.py`, `test_codebase_memory_mise.py:58`, `test_py39_compat.py:63`, `test_mise_floor_guard.py:115` -> `dockerfile-phase1b-inputs` + `mise-version-parity`).
     - **R9** (text-order assertions in `test_cpp26_core.py`, `test_host_equivalent_guests.py`, `test_lockstep_sync.py:792`, `test_dev_sccache.py:218`, `test_project_checkout_ff.py:256`, `test_host_trust.py:173` -> `task-script-contracts` / `cpp26-core` / `lockstep-sync`; keep stub-harness behavior tests).
     - **R10** (remaining Class B rules in `tests/test_gates.py`: `claude-ship-env` deny-push/pdf rules `:2559` `test_real_claude_settings_deny_every_direct_push` and `test_managed_claude_settings_*`, `relock` coverage `:5782` `test_relock_covers_every_committed_env_lock`, `image-build-cache` `:6072` `test_image_build_cache_pins_the_eviction_race_settings`, `reviewer-plugins` manifest, and `codex-marketplaces` `:4281` `test_codex_marketplace_policy_is_consistent_and_rejects_claude`).
   - **Flaky tests (fixed, never deleted; independent of the series):**
     - **F1** `tests/test_agent_send.py:551 test_cancel_after_delivery_says_so` (replace polling with deterministic receipt wait / clock injection).
     - **F2** `tests/test_pr_land.py:135` (`dotfiles-drift`, `doctor-fails`: stub the doctor step instead of copying real `doctor_checks.py`).
   - **Order, exit, and Lead addition (2026-12-04):** R6 and R7 first, then R1 families, R2-R5, R8-R10; verify `check-canaries` and `hk check --all` after each stage until `uncovered.txt` only falls. Also include migrating `tests/test_env_stats_and_ui.py::test_herdr_env_stats_mod_passes_herdr_check` (serial hk step/doctor check with explicit timeout + starved message) and `PC_GUEST_FLAGS` / `MAC_GUEST_FLAGS` string asserts in `tests/test_container_up_preflight.py` (doctor check).

---

## Batch 1 — Covering-check parity + delete 10 Class C and 4 Class D tests (+ strip C-part lines)

### Parity proofs required BEFORE deleting each corresponding Class C test

| Covering check | Check home | Needed before deleting its Class C test |
|---|---|---|
| `claude-permission-drift` | doctor | Already has canary (nothing else needed) |
| `codegen-check` | hk | Add `tests {}` `hk test` step test |
| `py39-compat` | hk | Add `tests {}` `hk test` step test |
| `plugin-load-allowlist` | hk | Add `tests {}` `hk test` step test |
| `ruff` target-version (`test_ci_runner_counters.py:16`) | hk ruff builtin | Upstream tool (nothing else needed) |
| `cpp26-core` | doctor | Add doctor canary |
| `codex-catalog-warmer` | doctor + hk | Add doctor canary |
| `heredoc-script-hint` | doctor | Add doctor canary |
| `agy-pwf-guard` | doctor | Add doctor canary (and assert `--self-check` JSON output or preserve its unit assertions — `mise.toml:495` currently discards stdout to `/dev/null`) |
| `agy-code-review-guard` | doctor | Add doctor canary **and** make check prefer `/usr/bin/python3` on Darwin |
| `plugin-load-health` | doctor + hk | Add doctor canary |

### Exact 10 Class C + 4 Class D tests to delete (after parity above passes red -> green)

1. `tests/test_ci_changes.py:911` `test_classifier_modules_parse_as_python_39` (Class C, `py39-compat`)
2. `tests/test_ci_runner_counters.py:16` `test_collector_parses_on_the_hosted_ubuntu_python` (Class C, `ruff` target-version)
3. `tests/test_codex_catalog_warmer.py:111` `test_warmer_declared_on_real_tree` (Class C, `codex-catalog-warmer`)
4. `tests/test_cpp26_core.py:58` `test_check_cpp26_core_passes_on_repo` (Class C, `cpp26-core`)
5. `tests/test_dotfiles_py.py:130` `test_datamodel_codegen_check_passes` (Class C, `codegen-check`)
6. `tests/test_gates.py:2559` `test_real_claude_settings_deny_every_direct_push` (Class C, `claude-permission-drift`)
7. `tests/test_heredoc_script_hint.py:257` `test_self_check_and_agy_registration` (Class C, `heredoc-script-hint`)
8. `tests/test_plugin_load_health.py:266` `test_real_allowlist_is_valid_and_schema_conformant` (Class C, `plugin-load-allowlist` + `plugin-load-health`)
9. `tests/test_worktree_issue_pwf.py:118` `test_guard_self_check_and_nanosecond_receipt` (Class C, `agy-pwf-guard` — delete ONLY after preserving unit coverage for the emitted `--self-check` JSON `status`, `verified_at` nanosecond format, and named `checks[]` entries or asserting stdout directly in `agy-pwf-guard`, since `mise.toml:495` currently redirects stdout to `/dev/null`)
10. `tests/test_agy_code_review_guard.py:420` `test_agy_code_review_guard_macos_python3_9_compatible` (Class C, `agy-code-review-guard` — delete ONLY after doctor prefers `/usr/bin/python3` on Darwin)
11. `tests/test_pc_trash.py:496` `test_real_tmp_roots_are_the_documented_ones` (Class D, constant tuple pin)
12. `tests/test_env_board.py:668` `test_stop_group_grace_and_timeout_constants` (Class D, constant pin)
13. `tests/test_foreign_hooks.py:226` `test_env_home_used` (Class D, tests `Path.home()`)
14. `tests/test_deps_bulk_mise.py:376` `test_fake_mise_launcher_handles_interpreter_paths_with_spaces` (Class D, tests the suite's own `_fake_mise` helper)

### Real-tree C-part assertions to strip (keep the host test functions as Class A)

Inspect each location and strip only real-tree check re-assertions after parity is proven:

- `tests/test_gates.py` (read `:464`, `:4851`, `:6072`, `:6129` in full before stripping):
  - `:464` `test_tier1_tier2_offline_gates_catch_regressions`
  - `:2635` `test_claude_live_drift_reports_missing_managed_rules`
  - `:4281` `test_codex_marketplace_policy_is_consistent_and_rejects_claude`
  - `:4851` `test_native_status_coverage_flags_uncovered_kinds_and_passes_when_probed`
  - `:5999` `test_claude_where_line_single_owner_and_mod`
  - `:6072` `test_image_build_cache_pins_the_eviction_race_settings`
  - `:6129` `test_ci_health_contract_rejects_a_writable_health_job`
  - `:6516` `test_live_drift_rejects_a_leftover_retired_publish_allow`
- `tests/test_deps_apt_pin.py:408` `test_guard_check_container_apt_pins_rejects_bad_and_accepts_exact`
- `tests/test_deps_apt_pin.py:542` `test_guard_requires_p2996_host_tools_declared`
- `tests/test_pc_apply_system.py:78` `test_apply_system_usage_and_dry_run`
- `tests/test_pc_host.py:38` `test_usage_and_dry_run`
- `tests/test_pc_host.py:52` `test_qualify_once_is_limited_to_toolchains`
- `tests/test_pc_trash.py:560` `test_task_usage_and_dry_run`
- `tests/test_env_stats_and_ui.py:149` `test_dead_codex_otel_cleanup_and_doctor_guard` (keep Mac Bash 3.2 coverage intact)
- `tests/test_wrappers_and_tasks.py:900` `test_sync_gemini_and_6harness_parity_retire_legacy_mirrors` (keep Mac Bash 3.2 coverage intact)
- `tests/test_codex_hook_probe.py:784` `test_doctor_fails_for_explicit_invalid_codex_home`
- `tests/test_pc_hub_doctor_image_digest.py:55` `test_docker29_pinned_images_are_green_with_no_trunc`
- `tests/test_deps_audit.py:767` `test_deps_audit_cli_help_and_repo_offline_json`

---

## Batch 2 — `py39-compat` glob + `py_compile` hk step (4 tests)

1. Expand `hk.pkl` (`:583`) `py39-compat` glob to cover `unix/home/.local/bin/dotfiles-sanctioned`, `unix/home/.config/mise/lib/reviewer_plugins.py`, and `unix/home/.config/mise/lib/pc_hub/lifecycle.py`, **plus** matching `"py39"` entries in `pyproject.toml` `[tool.ruff].per-file-target-version` (lockstep enforced by `tests/test_py39_compat.py:49-58` and `hk.pkl:581`).
2. Add a `py_compile` hk step on minimum Python for offload Python tasks (proven red then green via `hk test`).
3. Delete the 3 py39 AST tests and 1 offload syntax test:
   - `tests/test_dotfiles_sanctioned.py:241` `test_launcher_parses_on_the_oldest_system_python`
   - `tests/test_gates.py:3197` `test_reviewer_plugins_lib_parses_on_python39`
   - `tests/test_pc_hub_lifecycle_switch.py:27` `test_remote_lifecycle_parses_with_system_python_39`
   - `tests/test_offload_task_syntax.py:7` `test_python_offload_tasks_compile`

---

## Batch 3 — `task-script-contracts` hk step (up to 33 source-text-grep tests)

Implement `task-script-contracts` hk step with a rule table and `diagnostic_format` (`prePushSteps` forbids `cache = true` per `hk.pkl:973,1001-1035` and `tests/test_hk_prepush_parity.py:159`, so omit `cache = true` or set `cache = false` in `prePushSteps`). Each rule gets a known-bad `hk test` case shown red then green before deleting its corresponding test from this exact 33-test list:

1. `tests/test_api_autofix.py:26` `test_adapter_is_a_shared_pipeline_file`
2. `tests/test_api_autofix.py:32` `test_paid_call_goes_through_the_openai_ledger_and_fnox`
3. `tests/test_api_ledger.py:478` `test_task_scripts_route_paid_runs_through_ledger`
4. `tests/test_api_runner.py:247` `test_task_wrapper_routes_through_scoped_fnox_profile`
5. `tests/test_api_triage.py:232` `test_task_reserves_in_the_openai_pilot_group`
6. `tests/test_dev_sccache.py:218` `test_guest_bootstrap_checks_the_cache_after_trust`
7. `tests/test_doctor_check_timeouts.py:37` `test_container_up_mirrors_runtime_supplementary_groups_before_tailscale`
8. `tests/test_env_board.py:728` `test_widget_chmods_settings_after_write`
9. `tests/test_env_doctor_missing_count.py:40` `test_no_bare_here_string_line_count_remains`
10. `tests/test_env_doctor_path_rows.py:97` `test_probe_starts_each_shell_from_a_clean_environment`
11. `tests/test_env_doctor_path_rows.py:104` `test_rows_run_beside_parity_before_the_gates`
12. `tests/test_env_doctor_path_rows.py:140` `test_all_fan_out_passes_skip_ok_to_the_mac_host_probe`
13. `tests/test_env_inventory.py:906` `test_parallel_container_up_and_env_doctor_and_buildx_flags`
14. `tests/test_gates.py:1787` `test_host_prune_uses_daemon_id_and_backend_mismatch_cleanup`
15. `tests/test_gates.py:2156` `test_vm_up_normalizes_usr_local_bin_ownership_for_packslip`
16. `tests/test_gates.py:4660` `test_env_doctor_parity_runs_before_the_failing_gate`
17. `tests/test_host_trust.py:264` `test_vm_up_and_pc_sync_apply_trust_after_bootstrap`
18. `tests/test_mise_floor_guard.py:115` `test_shipped_call_site`
19. `tests/test_offload_gce.py:421` `test_google_smoke_task_hardening`
20. `tests/test_pc_apply_system.py:58` `test_sync_never_applies_system_parts`
21. `tests/test_pc_apply_system.py:63` `test_up_only_installs_mise_and_delegates_to_sync`
22. `tests/test_pc_apply_system.py:70` `test_apply_system_applies_only_system_parts`
23. `tests/test_pc_host.py:1319` `test_doctor_registers_the_runner_orphans_check`
24. `tests/test_pc_host.py:1326` `test_doctor_lists_containers_with_a_format_docker_ps_supports`
25. `tests/test_pc_runner_stop.py:411` `test_job_and_warm_containers_carry_the_owner_labels`
26. `tests/test_pr_finish.py:1096` `test_script_no_longer_names_the_system_python`
27. `tests/test_project_checkout_ff.py:256` `test_sync_runs_the_step_after_bootstrap`
28. `tests/test_reflection_doctor.py:79` `test_target_hard_stops_precede_the_client_deadline`
29. `tests/test_sync_targets.py:313` `test_sync_bootstrap_is_scoped_away_from_services_and_firewall`
30. `tests/test_sync_targets.py:319` `test_pc_sync_bounds_ssh_connect`
31. `tests/test_sync_targets.py:323` `test_reviewer_plugins_task_propagates_failure`
32. `tests/test_sync_targets.py:330` `test_skills_task_does_not_poll_plugin_lists`
33. `tests/test_agent_send.py:726` `test_report_source_has_no_mutating_calls` (AST no-mutation)

---

## Process

Create each batch's fresh worktree via `mise run worktree:new` (reusing `test-diet-batches-0-2` after `pr:land` removes the prior worktree and branch, or committing queued slugs before launching under distinct batch slugs); follow `task-agent-brief` and `verification-altitude`; run pytest only via `mise run gate:slot -- mise run pr:ship-gates`; ship one PR per batch to READY via `~/.local/bin/dotfiles-sanctioned --slot pr:ship`; report the PR number and head SHA to the live shepherd, then stop to vacate the worktree for lead merge and next-batch relaunch. Resolve and verify the live shepherd coordinator before reporting (never hard-code a session name and do not require the session name to contain `shepherd`): inspect live tabs via `hc ls --json` / `hc get <id> --json` to identify the single live shepherd coordinator tab (main-checkout cwd, distinct from the lead and task worktrees, verified even when only one candidate matches). Choose the channel by both endpoints per `AGENTS.md`: for lead/shepherd coordination across harnesses (including an `agy` worker reporting to a Claude shepherd, or any non-matching harness pair), use `agent-send <tab-id> --file <path>`; when both sender and verified shepherd are Claude sessions, cross-check the coordinator tab's verified session name in `ListAgents` and use `SendMessage`; only when both sender and verified shepherd are Antigravity (`agy`) peers, use native `send_message` (matching `--conversation <uuid>` from `hc get <id> --json`, including sender `conversationId` and receipt request, plus a 1-line `hc send <tab-id> "Wake doorbell: ..."` only if `status.state` is `idle` or `done`, omitting `--if idle` when `done`). If no single verified shepherd tab/session matches, stop and report the ambiguity rather than guessing. Launch only via `~/.local/bin/dotfiles-sanctioned agents:launch`.
