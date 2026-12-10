# agents-close

`<scratch>` below means the lead scratch directory `~/dev/tmp` on the Mac host.

Owner answer (2026-12-06, verbatim, to "Which retro candidates should I hand to the shepherd as handoffs for queue PR 3?"): "1 + 2, with 4 folded into 1 (Recommended)", "Also 3"
Retro: <scratch>/lead-2026-11-30/retro-2026-12-06-tab-close-and-error-refs.md

## Why

Every report and the agents:launch cap (unix/home/.config/mise/lib/agents_launch.py, `busy_agent_tabs`) name tabs by hc terminal address (t4d3). herdr-app's `tab.close` takes the herdr tab id (tb…), which only `hc get <address> --json` shows, under `labels."herdr.tab"`. There is no sanctioned close, so the lead passed t4d3 to `tab.close`. It got `{"error": "no tab \"t4d3\""}`, reported the tab closed without checking, and the shepherd's next launch was refused by the cap.

## Do

1. Red first: tests in tests/test_agents_launch.py, or a sibling test file, for each of the following:
   - It maps an address to `labels."herdr.tab"`.
   - It refuses when the status is neither idle nor done.
   - It treats any `error` field in herdr-app's output as a failure.
   - It fails when `hc ls` still lists the address after the close.
2. Add `agents:close <address>` next to agents:launch, sharing its hc helpers. The close is `herdr-app do tab.close --id <tab id> --confirmed true`. Exit 0 only once the address is gone from `hc ls`.
3. Fold in retro candidate 4. unix/home/.config/mise/lib/codex_trust/restart.py:211 calls `tab.close --id <tab>` without `--confirmed true`, while `herdr-mods` `src/herdr_roll/engine.py` passes it. Find out from herdr-app's source or docs, or a scratch tab, whether the missing flag prompts or refuses. If it is a bug, fix it by calling the new close function. Either way, record the answer in Stage 1.
4. Add one line in docs/agent-streams.md saying to close agent tabs with agents:close. This touches docs/agent-streams.md, so serialise it before agents-launch-pin-handoff.

Ship to READY with pr:ship and stop. The lead merges.
