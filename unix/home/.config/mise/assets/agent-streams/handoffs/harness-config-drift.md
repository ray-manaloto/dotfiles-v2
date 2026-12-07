# Handoff: harness-config-drift (shepherd, 2026-12-06; lead request after #567 merged as f091c87f)

unblocks: none
Follow-up stream so the deferral replies on #567 point at a real stream. Needs a gate lane at its gates; launch after #609 (D127 env pin) merges. Not a no-slot stream.
Scope (all findings deferred from #567 review):

- OpenAI review findings F1, F3, F5 on #567: read each from the PR review thread, fix or rule on each.
- CodeRabbit review 4819558693 on #567: read every comment in it, fix or rule on each.
- graphify codegen `uniqueItems` finding: the generated models lose or mishandle `uniqueItems`; trace the datamodel-codegen step and fix at the schema or generator-config level, not in generated output.
Red first for each fix (a failing test or doctor case before the change). Research route first (repo, issues, PRs); ask no preference questions.
Output: one PR to READY (merge origin/main, never rebase); a Findings disposition table in the PR body listing every finding as fixed, ruled with reason, or dropped with reason. Reply to each #567 deferral thread with this stream's PR number once opened.
