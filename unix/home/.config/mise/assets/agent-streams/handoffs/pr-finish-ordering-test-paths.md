# Handoff: pr_finish ordering test breaks on checkout paths with spaces (follow-up to #610)

unblocks: none

Date: 2026-12-06. From: lead (accepted under the stop rule), queued by shepherd. Priority: P3, tiny.
Finding (OpenAI advisory, low): tests/test_pr_finish.py:551. The ordering test splits the log on whitespace, so a checkout path containing spaces breaks it.
Fix: parse the log by its real field structure (or shlex / a delimiter) instead of str.split(); add a case with a spaced path (tmp_path / "dir with spaces"). Red first.
Gates: `mise run gate:slot -- mise run pr:ship-gates`, then `~/.local/bin/dotfiles-sanctioned --slot pr:ship` (#610 is already merged; runs as its own queued stream, separate from `land-post-doctor-plan-id` unless re-queued).

## Scope add 2026-12-06 (lead): CodeRabbit minors on #610 (merged under the 2-round stop rule)

tasks/py/sanctioned_pinned_mise_lint.py false negatives and false positives. Add one red case for each:

- 4819121505 :62: an executable variable starting with `mise` (`[mise_bin, "run", ...]`) is not detected
- 4819121509 :65: a payload `mise tasks run` inside gate:slot argv is not detected
- 4819121513 :67: combined shell options (`bash -lc 'mise run x'`) are not detected
- 4819121515 :69: a brace-group command position (`f() { mise run x; }`) is not detected
- 4819121519 :70: prefix options (`env -u ALL_PROXY mise run x`) are not detected
- 4819121525 :91: Python comments produce false positives; use tokenize/ast
- 4819121528 tests/test_pr_finish.py:26 (+ :551, :1017): checkout paths with spaces (same as the OpenAI low)
Prefer ast/tokenize for Python and a shell parser over more regex. Research the parser choice first; a JSON shell AST is one option.
Priority is now P2, because the lint guards the shim removal.
