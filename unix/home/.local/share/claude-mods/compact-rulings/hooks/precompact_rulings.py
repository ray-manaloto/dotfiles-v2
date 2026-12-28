"""compact-rulings PreCompact hook (Claude Code mod, refs #711).

Claude Code uses a PreCompact hook's plain stdout (exit 0, under 10,000 characters) as
instructions for the compaction summary; it discards `systemMessage`. This hook prints the
fixed instructions below, then, when the session's checkout pins an active plan, the plan path
and its open request lines verbatim, and the worktree path and branch.

With `--codex-session-start` it is the Codex SessionStart hook instead (the `compact` group in
assets/codex/learn-hooks.json): when the event's `source` is `compact` it re-injects the same checkout and
plan block under a re-injection header as `hookSpecificOutput.additionalContext` JSON, and prints
`{}` for every other source. Codex 0.179.0 compacts OpenAI sessions remotely and never reads
`compact_prompt` there, so this is how the plan state reaches the model after a Codex compaction.

Stdlib only, Python 3.9 syntax (the Mac host's /usr/bin/python3). It never blocks compaction:
every path exits 0, because exit 2 would block a proactive compaction or fail a request that
hit the context limit.
"""

import contextlib
import json
import os
import re
import runpy
import sys

LIMIT = 9500  # Claude Code cuts each PreCompact hook's output at 10,000 characters.
# Codex spills hook context over 2,500 approximate tokens (4 UTF-8 bytes each) to a file.
CODEX_LIMIT_BYTES = 8000
MAX_PLAN_LINES = 120

# Keep in step with compact_prompt in assets/codex/config-common.toml (doctor check
# `compaction-d149` compares every line).
INSTRUCTIONS = """\
Compaction instructions (dotfiles-v2 compact-rulings):
- Copy every owner ruling and every owner answer to a question verbatim, in quotes, with its date, the option label chosen, and its D-id or issue number; never paraphrase, merge or drop one.
- Mark recommendations, option text the owner did not pick, and your own inferences as inferred; never upgrade them to rulings.
- Keep the active PLAN_ID, its plan file path and every open request line of the plan verbatim.
- Keep every pull request in flight with its number, state and head sha, every commit sha a receipt or merge names, and every worktree path and wt/* branch.
- Keep each pending owner question and each "verify later" item as an open item.
- Drop raw tool output, search results and superseded hypotheses."""

CODEX_HEADER = """\
Context re-injected after compaction (dotfiles-v2 compact-rulings):
- The conversation above was compacted. An owner ruling survives only if the summary quotes it verbatim; treat any other ruling as unverified and re-read docs/decisions/decisions-log.md and the plan below before acting on it.
- Mark recommendations, option text the owner did not pick, and your own inferences as inferred; never upgrade them to rulings.
- Keep the active PLAN_ID, its plan file path and every open request line of the plan verbatim.
- Keep every pull request in flight with its number, state and head sha, and every worktree path and wt/* branch."""

_PLAN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_PIN_RE = re.compile(r"""^\s*PLAN_ID\s*=\s*["']([^"']+)["']""", re.M)
_OPEN_RE = re.compile(r"^\s*[-*]\s+\[ \]\s+")
_HEADING_RE = re.compile(
    r"^#{1,6}\s"
)  # a Markdown heading, not a "#711 ..." request line
_TABLE_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$", re.M)
PLAN_READ_LIMIT = 200000


def _read(path, limit=200000):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except OSError:
        return ""


def _toplevel(cwd):
    """The nearest directory at or above cwd holding a .git file or directory."""
    path = os.path.abspath(cwd)
    while True:
        if os.path.exists(os.path.join(path, ".git")):
            return path
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent


def _branch(top):
    git = os.path.join(top, ".git")
    gitdir = git
    if os.path.isfile(git):
        m = re.match(r"gitdir:\s*(.+)", _read(git, 4096).strip())
        if not m:
            return ""
        gitdir = m.group(1).strip()
        if not os.path.isabs(gitdir):
            gitdir = os.path.normpath(os.path.join(top, gitdir))
    head = _read(os.path.join(gitdir, "HEAD"), 4096).strip()
    if head.startswith("ref: refs/heads/"):
        return head[len("ref: refs/heads/") :]
    return head[:12]


def _env_pin(toml_text):
    """PLAN_ID assigned inside the [env] table of mise.local.toml (no tomllib on 3.9)."""
    tables = list(_TABLE_RE.finditer(toml_text))
    for i, table in enumerate(tables):
        if table.group(1).strip() != "env":
            continue
        end = tables[i + 1].start() if i + 1 < len(tables) else len(toml_text)
        m = _PIN_RE.search(toml_text, table.end(), end)
        if m:
            return m.group(1)
    return ""


def _plan_id(top):
    """The mise.local.toml [env] pin, else PLAN_ID env, else .planning/.active_plan, else the sole plan.

    Same order as agy-pwf-guard: a worktree's own pin beats a PLAN_ID inherited from the parent
    shell, and a pin that names no plan resolves to none rather than falling through.
    """
    pin = _env_pin(_read(os.path.join(top, "mise.local.toml"), 65536)).strip()
    if pin:
        candidates = [pin]
    else:
        candidates = [
            os.environ.get("PLAN_ID", ""),
            _read(os.path.join(top, ".planning", ".active_plan"), 4096).strip(),
        ]
    for cand in candidates:
        cand = cand.strip()
        if (
            cand
            and _PLAN_ID_RE.match(cand)
            and os.path.isfile(os.path.join(top, ".planning", cand, "task_plan.md"))
        ):
            return cand
    if pin:
        return ""
    try:
        plans = [
            d
            for d in os.listdir(os.path.join(top, ".planning"))
            if _PLAN_ID_RE.match(d)
            and os.path.isfile(os.path.join(top, ".planning", d, "task_plan.md"))
        ]
    except OSError:
        return ""
    return plans[0] if len(plans) == 1 else ""


def _open_lines(plan_text):
    """Every line under an `## Open requests` heading first, then unchecked `- [ ]` lines elsewhere."""
    requests, others = [], []
    in_requests = False
    for line in plan_text.splitlines():
        if _HEADING_RE.match(line):
            in_requests = line.lstrip("#").strip().lower() == "open requests"
            continue
        if in_requests and line.strip():
            requests.append(line.rstrip())
        elif _OPEN_RE.match(line):
            others.append(line.rstrip())
    return requests + others


def _utf8_len(text):
    return len(text.encode("utf-8"))


def build(payload, header=INSTRUCTIONS, limit=LIMIT, size=len):
    """The hook text; `size` measures it (characters for Claude, UTF-8 bytes for Codex)."""
    parts = [header]
    agent_id = payload.get("agent_id") if isinstance(payload, dict) else None
    if agent_id:
        parts.append(
            "This transcript is a subagent's (agent_type {}, agent_id {}): keep its brief, "
            "its worktree and its unfinished items.".format(
                payload.get("agent_type") or "unknown", agent_id
            )
        )
    cwd = (payload.get("cwd") if isinstance(payload, dict) else None) or os.getcwd()
    top = _toplevel(cwd) if isinstance(cwd, str) else None
    if top:
        branch = _branch(top)
        parts.append(
            "Checkout in this session: {}{}".format(
                top, f" (branch {branch})" if branch else ""
            )
        )
        plan_id = _plan_id(top)
        if plan_id:
            try:
                hook = "~/.config/mise/assets/hooks/portable-learn-hook.py"
                check = runpy.run_path(os.path.expanduser(hook))["plan_note"]
                if note := check(payload, "compact", "PreCompact"):
                    parts.append(note)
            except Exception as exc:
                sys.stderr.write(
                    f"Plan check skipped ({type(exc).__name__}), continuing\n"
                )
            plan_path = os.path.join(top, ".planning", plan_id, "task_plan.md")
            plan_text = _read(plan_path, PLAN_READ_LIMIT + 1)
            truncated = len(plan_text) > PLAN_READ_LIMIT
            if truncated:  # drop the partial last line rather than emit it as verbatim
                plan_text = plan_text[:PLAN_READ_LIMIT].rsplit("\n", 1)[0]
            lines = _open_lines(plan_text)
            block = [f"Active plan: PLAN_ID={plan_id} ({plan_path})"]
            if lines:
                block.append("Open request lines (keep every line verbatim):")
                note = (
                    f"[compact-rulings: {len(lines)} more open lines omitted; "
                    f"read them from {plan_path}]"
                )
                budget = (
                    limit
                    - size("\n\n".join(parts))
                    - size("\n".join(block))
                    - size(note)
                    - 8
                )
                kept = 0
                for line in lines[:MAX_PLAN_LINES]:
                    if size(line) + 1 > budget:
                        continue  # a shorter later line may still fit
                    block.append(line)
                    budget -= size(line) + 1
                    kept += 1
                if kept < len(lines):
                    block.append(
                        f"[compact-rulings: {len(lines) - kept} more open lines omitted; "
                        f"read them from {plan_path}]"
                    )
            else:
                block.append("The plan has no open request lines.")
            if truncated:
                block.append(
                    f"[compact-rulings: the plan is over {PLAN_READ_LIMIT} characters; "
                    f"read {plan_path} for open requests past that point]"
                )
            parts.append("\n".join(block))
    text = "\n\n".join(parts)
    if size(text) > limit:
        cut = text.encode("utf-8")[: limit - 40].decode("utf-8", "ignore")
        text = (cut if size is _utf8_len else text[: limit - 40]).rstrip()
        text += "\n[compact-rulings: output cut]"
    return text


def codex_session_start(payload):
    """The Codex SessionStart hook output: re-injected context after a compaction, else `{}`."""
    if not isinstance(payload, dict) or payload.get("source") != "compact":
        return "{}"
    text = build(payload, CODEX_HEADER, CODEX_LIMIT_BYTES, _utf8_len)
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": text,
            }
        },
        ensure_ascii=False,
    )


def main(argv=None):
    codex = "--codex-session-start" in (sys.argv[1:] if argv is None else argv)
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = {}
        out = codex_session_start(payload) if codex else build(payload)
        sys.stdout.write(out + "\n")
    except Exception:  # never block or fail compaction or session start
        with contextlib.suppress(Exception):
            sys.stdout.write(("{}" if codex else INSTRUCTIONS) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
