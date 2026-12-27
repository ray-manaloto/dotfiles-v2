---
type: Owner Ruling
title: Never pkill by pattern; options always before the pattern
description: macOS pkill stops reading options at the first pattern; a trailing -U 501 -n became patterns and SIGTERMed Docker, Claude Desktop and a coordinator on 2026-11-08.
generated:
  by: claude-opus-5-5/agent
  at: 2026-11-08T22:10:00+00:00
sources:
  - ~/dev/tmp/fix-herdr/recovery-review/crash-2026-11-08.md
---

To stop your own child, kill its recorded pid or the process group you created. Never use `pkill` or `killall` by pattern on a shared machine. If `pgrep` or `pkill` is unavoidable, put every option BEFORE the pattern, run `pgrep` first with the same arguments, and check the match count. `pkill -f pat -U uid -n` treats `-U`, `uid` and `-n` as more patterns and kills everything that matches them.
