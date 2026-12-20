"""compact-rulings PreCompact hook (Claude Code mod, refs #711).

Claude Code uses a PreCompact hook's plain stdout (exit 0, under 10,000 characters) as
instructions for the compaction summary; it discards `systemMessage`. This hook prints the
fixed instructions below, then, when the session's checkout pins an active plan, the plan path
and its open request lines verbatim, and the worktree path and branch.

Stdlib only, Python 3.9 syntax (the Mac host's /usr/bin/python3). It never blocks compaction:
every path exits 0, because exit 2 would block a proactive compaction or fail a request that
hit the context limit.
"""

import contextlib
import json
import os
import re
import sys

LIMIT = 9500  # Claude Code cuts each PreCompact hook's output at 10,000 characters.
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
    """PLAN_ID env, else the mise.local.toml pin, else .planning/.active_plan, else the sole plan."""
    candidates = [os.environ.get("PLAN_ID", "")]
    candidates.append(_env_pin(_read(os.path.join(top, "mise.local.toml"), 65536)))
    candidates.append(
        _read(os.path.join(top, ".planning", ".active_plan"), 4096).strip()
    )
    for cand in candidates:
        cand = cand.strip()
        if (
            cand
            and _PLAN_ID_RE.match(cand)
            and os.path.isfile(os.path.join(top, ".planning", cand, "task_plan.md"))
        ):
            return cand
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


def build(payload):
    parts = [INSTRUCTIONS]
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
                    LIMIT
                    - len("\n\n".join(parts))
                    - len("\n".join(block))
                    - len(note)
                    - 8
                )
                kept = 0
                for line in lines[:MAX_PLAN_LINES]:
                    if len(line) + 1 > budget:
                        continue  # a shorter later line may still fit
                    block.append(line)
                    budget -= len(line) + 1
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
    if len(text) > LIMIT:
        text = text[: LIMIT - 40].rstrip() + "\n[compact-rulings: output cut]"
    return text


def main():
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = {}
        sys.stdout.write(build(payload) + "\n")
    except Exception:  # never block or fail compaction
        with contextlib.suppress(Exception):
            sys.stdout.write(INSTRUCTIONS + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
