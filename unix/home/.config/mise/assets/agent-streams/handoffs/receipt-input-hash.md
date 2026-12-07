# Handoff: receipt-input-hash (v8 position 5; split out of reship-batch)

unblocks: [mac/cpp, vm/cpp, ctr-pc/cpp]
Goal: key cpp:smoke receipts to a hash of the toolchain inputs (mise lock entries, LLVM tarball sha, image digest), not the dotfiles-v2 checkout sha, so an unrelated merge no longer re-reds mac, vm and ctr-pc in ready:table (cpp stale x3). Source: retro-2026-12-06-cpp-ready-blockers.md section C.

## Added scope (lead, retro-2026-12-06-after-launcher.md, 17:5x)

- Trace which path writes the cpp:smoke receipt (tasks/env/doctor lines 64-85, ready_table.py lines 6-14) and make a green lock-step sync refresh the receipt for EVERY target it touched. seen: the 17:32 sync shows `ctr-pc ok rc=0` at 2bd2e1a3, yet ready:table still reports a ctr-pc cpp receipt from 8955bc99. Red first: today's ctr-pc row.
Rules: merge main, never rebase; gates via gate:slot / gate:pc; pr:ship to READY; the lead merges. Overlaps #595 (pc-timer-health) only in the receipts reader; keep separate PRs.
