# Handoff: ready-table-blocker-owners

Goal: every red ready:table cell names the stream that fixes it and that stream's state. A red cell with no owner fails the table. Source: retro-2026-12-06-cpp-blockers-2030.md candidate 3.
Scope:

1. Handoff front line: `unblocks: [<target>/<cell>, ...]`, where cell is cpp, doctor, ship or reach. A target glob is allowed (`proj-*/ship`). The roster assets under unix/home/.config/mise/assets/agent-streams/ carry it for committed streams.
2. ready:table (tasks/ready/table, ready_table.py) appends `-> <stream> (<state>)` to each "Why not green" line. state is one of: launched (a live session in claude agents or hc ls), staged, queued, finished-unshipped (Stage receipts at HEAD and no PR), or none.
3. A red, non-held cell whose owner is `none` sets exit code 1 and prints `unowned-blocker <target>/<cell>`.
4. A stale cpp reason prints the interim command `mise run ready:table --refresh <target>`.
Red first: a fixture table with one red cell and no declaring handoff. It is unowned-blocker today and must stay red.
Rules: merge main, never rebase; gates via `gate:slot` and `pr:ship-gates` per task-agent-brief step 4; pr:ship to READY; the lead merges. Touches ready_table.py: serialise with receipt-input-hash and ready-table-cached.

Reuse: compute the state with `unix/home/.config/mise/lib/stream_state.py` (`derive`, `collect`; docs/agent-streams.md "Stream state"), the same helper agents:launch, pr:reship and the `roster-state-drift` doctor row use. Do not write a second derivation.
