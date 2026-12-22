"""Stand-in for `codex exec review --json`: replays a real Codex 0.179.0 session log (ids and paths replaced)
for the repo it runs in. `play` takes the damage to apply, so each test names only what is wrong."""

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

LOG = Path(__file__).with_name("fixtures") / "prepush_review_codex.jsonl"


def install(directory: Path) -> Path:
    """A clean review for tests that only need the step to pass."""
    script = directory / "codex"
    script.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I -B "{__file__}" "$@"\n')
    script.chmod(0o755)
    return script


def swap(text: str, changes) -> str:
    if isinstance(changes, str):
        return changes  # the whole text is replaced
    for old, new in changes:
        if old not in text:
            Path("BAD-FAKE").write_text(old)  # the runner hides our output
        text = text.replace(old, new)
    return text


def play(
    findings=(), verdict=None, log=(), out=(), diff=None, logs=1, code=0, stop=""
) -> int:
    """findings: (priority, title, line) in a.py. log/out: replacements in the log and on stdout."""
    cwd, thread = os.getcwd(), str(uuid.uuid4())
    items = [
        {
            "title": f"[P{level}] {title}",
            "body": "b",
            "priority": level,
            "code_location": {
                "absolute_file_path": f"{cwd}/a.py",
                "line_range": {"start": line, "end": line},
            },
        }
        for level, title, line in findings
    ]
    judged = "patch is incorrect" if items else "patch is correct"
    review = {
        "findings": items,
        "overall_correctness": judged if verdict is None else verdict,
    }
    base = sys.argv[-1] if len(sys.argv) > 1 else "HEAD"
    if diff is None:
        diff = ["git", "diff", "--merge-base", base]  # as Codex tells its reviewer to
    shown = subprocess.run(diff, capture_output=True, text=True, errors="replace")
    text = swap(LOG.read_text(), log).replace('"@VERDICT@"', json.dumps(review))
    text = text.replace("@THREAD@", thread).replace("@CWD@", cwd)
    text = text.replace('"@DIFF@"', json.dumps(shown.stdout)).replace("@BASE@", base)
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    for n in range(logs):
        day = home / f"sessions/2026/12/{20 + n}"
        day.mkdir(parents=True, exist_ok=True)
        (day / f"rollout-{thread}.jsonl").write_text(text)
    events = [
        {"type": "thread.started", "thread_id": "@THREAD@"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "command_execution"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "e"}},
        {"type": "turn.completed", "usage": {}},
    ]
    if stop:  # as the real CLI ends a review that failed before its first command
        events[2:] = [
            {"type": "error", "message": stop},
            events[3],
            {"type": "turn.failed", "error": {"message": stop}},
        ]
    printed = swap("".join(json.dumps(e) + "\n" for e in events), out)
    sys.stdout.write(printed.replace("@THREAD@", thread))
    sys.stdout.flush()
    if code == "sleep":
        time.sleep(30)
    elif code < 0:
        os.kill(os.getpid(), -code)
    return code


if __name__ == "__main__":
    sys.exit(play())
