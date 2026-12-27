---
type: Owner Ruling
title: "Nested claude -p runs with HC_* and CLAUDE session env unset"
description: "A claude -p started from inside an agent session unsets HC_* and CLAUDE session env, so it cannot report as or be mistaken for its parent (proposed, not yet owner-approved)"
tags: [ruling, proposed]
status: draft
sources:
  - resource: recovery-review/crash-2026-11-08.md
generated:
  by: claude-sonnet-5-5/agent
  at: "2026-11-08T22:00:00+00:00"
---

Proposed on 2026-11-08, pending the owner's OK: a headless `claude -p` (or other agent CLI) launched from inside an agent
session runs with the parent's identity env removed.

**Why:** A nested claude inherits HC_TERMINAL_ID, HC_SCOPE, HC_TERMINAL_SOCKET and the CLAUDE_* session variables, so
its hooks can report as the parent (herdr#672 overwrites a pane's session id). The 2026-11-08 coordinator exit was
first blamed on this, and an A/B loop showed it does not end the parent; the rule is hygiene, not the fix for that exit.

**How to apply:** `env -u HC_TERMINAL_ID -u HC_SCOPE -u HC_TERMINAL_SOCKET -u CLAUDE_CODE_SESSION_ID -u CLAUDE_CODE_MESSAGING_SOCKET -u CLAUDE_CODE_MESSAGING_TOKEN -u CLAUDE_CODE_BRIDGE_SESSION_ID -u CLAUDE_PID -u CLAUDE_CODE_CHILD_SESSION -u CLAUDECODE claude -p ...`; add `--bare` when hooks are not needed. See recovery-review/crash-2026-11-08.md.
