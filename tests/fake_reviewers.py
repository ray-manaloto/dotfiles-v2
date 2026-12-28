"""Stand-ins for `codex exec review --json` and `claude -p "/review ..."`, installed as `codex` and `claude` by `install`.

Call N of an AI plays step N of its plan (the last step repeats). A step is `{"findings": [[priority, title, line], ...]}` plus
an optional `"damage"`: what is wrong with this review. The Codex log is a real 0.179.0 session log (ids and paths replaced); the
limit replies are real ones of 0.180.0 and Claude's answer and
session log have the shape of 2.1.358 with `--output-format json`.
"""

import json
import os
import subprocess
import sys
import time
import tomllib
import uuid
from pathlib import Path

LOG = Path(__file__).with_name("fixtures") / "prepush_review_codex.jsonl"
LIMIT = (
    "You\u2019ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits "
    "or try again at Dec 26th, 2026 4:01 PM."
)
# How `--output-format stream-json` ends the same review: no list, so it cannot count.
PROSE = "Followed REVIEW.md from the default branch at 1.\n\n1 finding:\n\n1. REVIEW.md `a.py:1`: BLOCKER: x"
SEVERITY = {0: "important", 1: "important", 2: "pre_existing", 3: "nit"}


def install(directory: Path, codex=({},), claude=({},)) -> list[str]:
    """Write both stand-ins; returns the arguments that make prepush_review.py use them."""
    args = []
    for ai, plan in (("codex", codex), ("claude", claude)):
        home = directory / ai
        home.mkdir(parents=True, exist_ok=True)
        (home / "plan.json").write_text(json.dumps(plan))
        (home / "calls").write_text("")
        script = home / ai
        script.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" -I -B "{__file__}" "{home}" "$@"\n'
        )
        script.chmod(0o755)
        args += [f"--{ai}-bin", str(script)]
    return args


def calls(directory: Path, ai: str) -> list[str]:
    return (directory / ai / "calls").read_text().splitlines()


def codex_settings(damage: str, profile: bool) -> int:
    """`codex debug prompt-input`: what the model would be told, cut down to what the review step looks at."""
    if damage == "settings crash":
        return 1
    home = Path(os.environ["CODEX_HOME"])
    text = "general text"
    if profile and damage != "profile ignored":
        ours = tomllib.loads((home / "prepush.config.toml").read_text())
        text = ours["developer_instructions"]
    if not profile or damage in ("profile ignored", "skills listed"):
        where = "" if damage == "new list form" else "(file: r1/code-review/SKILL.md)"
        text += f"\n- code-review: {where}\n"
    show([{"role": "developer", "content": [{"text": text}]}])
    return 0


def codex(step: dict, damage: str, patch: str, base: str) -> int:
    cwd, thread = os.getcwd(), str(uuid.uuid4())
    findings = [
        {
            "title": f"[P{level}] {title}",
            "body": "b",
            "priority": 7 if damage == "bad level" else level,
            "code_location": {
                "absolute_file_path": f"{cwd}/a.py",
                "line_range": {"start": line, "end": line},
            },
        }
        for level, title, line in step.get("findings", ())
    ]
    verdict = "patch is incorrect" if findings else "patch is correct"
    review = {
        "findings": findings,
        "overall_correctness": "" if damage == "no verdict" else verdict,
    }
    text = LOG.read_text().replace('"@VERDICT@"', json.dumps(review))
    text = text.replace("@THREAD@", thread).replace("@CWD@", cwd)
    # The patch goes in last: a changed file may hold one of these marks itself.
    text = text.replace("@BASE@", base).replace('"@DIFF@"', json.dumps(patch))
    if damage == "declined":
        text = text.replace('"status": "failed"', '"status": "declined"')
    if damage == "two verdicts":
        text += next(x for x in text.splitlines() if "ExitedReviewMode" in x) + "\n"
    if damage == "other session":
        text = text.replace('"source": "exec"', '"source": "cli"')
    home = Path(os.environ["CODEX_HOME"])
    for day in range(0 if damage == "no log" else 1):
        folder = home / f"sessions/2026/12/{20 + day}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"rollout-{thread}.jsonl").write_text(text)
    events: list[dict] = [
        {"type": "thread.started", "thread_id": thread},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "command_execution"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "e"}},
        {"type": "turn.completed", "usage": {}},
    ]
    if damage in ("limit", "limit in the middle"):
        events[4:] = [{"type": "turn.failed", "error": {"message": LIMIT}}]
        if damage == "limit":
            del events[2]
    if damage == "cut off":
        del events[4]
    show(events)
    return int(damage in ("limit", "limit in the middle", "crash"))


def claude(step: dict, damage: str, patch: str, args: list[str]) -> int:
    findings = [
        {
            "file": "a.py",
            "line": line,
            "summary": title,
            "failure_scenario": "x",
            "severity": SEVERITY[level],
        }
        for level, title, line in step.get("findings", ())
    ]
    text = f"Found.\n\n```json\n{json.dumps(findings)}\n```\n" if findings else "(none)"
    result = {
        "type": "result",
        "is_error": False,
        "local_command": "review",
        "result": PROSE if damage == "prose" else text,
        "total_cost_usd": 0.65,
    }
    if damage == "a skill ran":
        del result["local_command"]
    if damage in ("limit", "limit in the middle"):
        result |= {"is_error": True, "result": "You've hit your usage limit"}
    if damage == "read by the Read tool":
        patch = "".join(f"{n:6}\t{x}\n" for n, x in enumerate(patch.split("\n"), 1))
    read = {"type": "tool_result", "tool_use_id": "t", "content": patch}
    log: list[dict] = [
        {"type": "user", "message": {"role": "user", "content": "the prompt"}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use"}]}},
        {"type": "user", "message": {"role": "user", "content": [read]}},
    ]
    settings = json.loads(args[args.index("--settings") + 1])["env"]
    if settings.get("CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD") == "1":
        added = Path(args[args.index("--add-dir") + 1], "CLAUDE.md").read_text()
        if damage == "no rules":  # a command printed them; requests repeat its output
            row = {"message": {"content": [{"type": "tool_result", "content": added}]}}
            log += [{"type": "user"} | row, {"type": "api-request-blob"} | row]
        else:
            given = {"type": "instructions", "files": [{"content": added}]}
            log.insert(1, {"type": "attachment", "attachment": given})
    elif damage != "no rules":
        which = "HEAD" if damage == "own rules" else "main"
        rules = subprocess.run(
            ["git", "show", f"{which}:REVIEW.md"], capture_output=True
        )
        shown = {"type": "tool_result", "content": f"abc123\n{rules.stdout.decode()}"}
        log.insert(2, {"type": "user", "message": {"content": [shown]}})
    session = args[args.index("--session-id") + 1]
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects/p" / session
    if damage not in ("limit", "no log"):
        (folder / "subagents").mkdir(parents=True)
        text = "".join(json.dumps(e) + "\n" for e in log)
        (folder / "subagents/agent-1.jsonl").write_text(text)
    if damage != "cut off":
        show([result])
    return int(damage == "crash")


def show(events: list[dict]) -> None:
    sys.stdout.write("".join(json.dumps(e) + "\n" for e in events))


def main() -> int:
    home, args = Path(sys.argv[1]), sys.argv[2:]
    if args[-1] == "prompt-input":  # not a review, so not a call
        plan = json.loads((home / "plan.json").read_text())
        step = plan[min(len(calls(home.parent, "codex")), len(plan) - 1)]
        return codex_settings(step.get("damage", ""), "-p" in args)
    with (home / "calls").open("a") as log:
        log.write(" ".join(args) + "\n")
    plan = json.loads((home / "plan.json").read_text())
    step = plan[min(len((home / "calls").read_text().splitlines()), len(plan)) - 1]
    damage = step.get("damage", "")
    if damage == "time limit":
        # A child that keeps the pipes open, as a reviewer's own tools can.
        child = subprocess.Popen(["sleep", "30"])
        (home / "child").write_text(str(child.pid))
        time.sleep(30)
    if damage == "nonsense":
        sys.stdout.write("hello\n")
        return 0
    base = "main" if home.name == "claude" else args[-1]
    shown = subprocess.run(
        ["git", "diff", "--merge-base", base],
        capture_output=True,
        text=True,
        check=True,
    )
    patch = " 1 file changed" if damage == "never read the diff" else shown.stdout
    if home.name == "codex":
        return codex(step, damage, patch, args[-1])
    return claude(step, damage, patch, args)


if __name__ == "__main__":
    sys.exit(main())
