# Handoff: guest-firstrun-zero-touch #609 merge-main and re-ship (shepherd, 2026-12-06; lead request)

No live session holds this worktree (clean, head 02e16029, no tab). #609 is CONFLICTING/DIRTY after #567 (f091c87f) and #615 (39d89bbc) merged.
Do: in the worktree, merge origin/main (never rebase), resolve conflicts keeping #567's merged content as the base and this branch's D127 env pin and guest first-run changes on top, then re-run gates and pr:ship to READY and stop. The lead merges. Needs a gate lane at its gates (gate:slot).
Red-first rule: no behavior change beyond conflict resolution; if resolution forces a behavior change, add a failing test first.
Report PR head SHA and checks to the shepherd (dotfiles-v2-4f) via SendMessage.
