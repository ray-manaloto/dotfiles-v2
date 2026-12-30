# Handoff: receipt-input-hash (v8 position 5; split out of reship-batch)

unblocks: [mac/cpp, vm/cpp, ctr-pc/cpp]
Goal: key cpp:smoke receipts to a hash of the toolchain inputs (mise lock entries, LLVM tarball sha, image digest), not the dotfiles-v2 checkout sha, so an unrelated merge no longer re-reds mac, vm and ctr-pc in ready:table (cpp stale x3). Source: retro-2026-12-06-cpp-ready-blockers.md section C.

## Added scope (lead, retro-2026-12-06-after-launcher.md, 17:5x)

- Trace which path writes the cpp:smoke receipt (tasks/env/doctor lines 64-85, ready_table.py lines 6-14) and make a green lock-step sync refresh the receipt for EVERY target it touched. seen: the 17:32 sync shows `ctr-pc ok rc=0` at 2bd2e1a3, yet ready:table still reports a ctr-pc cpp receipt from 8955bc99. Red first: today's ctr-pc row.
Rules: merge main, never rebase; gates via `gate:slot` and `pr:ship-gates` per task-agent-brief step 4; pr:ship to READY; the lead merges. Overlaps #595 (pc-timer-health) only in the receipts reader; keep separate PRs.

## Review amendments (queue PR review, 2026-12-06)

1. The smoke receipt key also covers the repository scripts `cpp:smoke` runs: a hash of `tasks/cpp/smoke` and `tasks/cpp/reflection` is part of the key. Do not remove the checkout-head and clean-script checks in `cpp_cell` (`tasks/py/ready_table.py`) unless both scripts are in the key.
2. A green lock-step sync does not prove `cpp:smoke` passed: a sync can exit 0 while a failed smoke shows only as a WARN row. Each touched mac, vm or ctr-pc target gets `mise run ready:table --refresh <target>`, which runs `cpp:smoke` and stores its result. A sync exit code alone never sets cpp readiness.
3. Only targets where the ready-table policy considers smoke applicable need a smoke receipt. `pc` is a runtime host without compilers and is excluded. Keep the separate project-guest acceptance path.
