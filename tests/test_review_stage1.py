"""`mise run review:stage1` keeps the headless reviewer's report or fails loudly.

Regression for the learn proposals prop-52f05b2fa8d2 / prop-45396b445695 / prop-0d3d47833156 /
prop-6dfc7641ae4d: a hand-rolled `claude -p` Stage 1 review kept losing the report, because the
reviewer ended with a pointer ("I sent you the full report"), routed the report through
SendUserMessage, or had its prompt swallowed by the variadic tool flags. A fake `claude` on PATH
replays each failure shape as stream-json; the task must fail on every one and write the report
only when the output holds a stage1-findings block for the reviewed head.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "tasks/review/stage1"
GUARD = ROOT / "unix/home/.gemini/config/hooks/agy-code-review-guard.py"
PLAN_ID = "2026-11-29-fake-plan"

FAKE_CLAUDE = r"""#!/usr/bin/env python3
import json, os, re, sys
prompt = sys.stdin.read()
log = os.environ["FAKE_CLAUDE_LOG"]
with open(log, "w") as fh:
    json.dump({"argv": sys.argv[1:], "prompt": prompt, "api_key": "ANTHROPIC_API_KEY" in os.environ}, fh)
mode = os.environ["FAKE_MODE"]
head = re.search(r'"head": "([0-9a-f]{40})"', prompt).group(1)
rnd = int(re.search(r"This is review round (\d+)", prompt).group(1))
prior = re.search(r"```json stage1-findings\n(.*?)\n```", prompt.split("OUTPUT CONTRACT")[0], re.S)
rounds = json.loads(prior.group(1))["rounds"] if prior else []
if mode == "wronghead":
    head = "0" * 40
if mode == "dropround":
    rounds = []
routes = ["local", "history", "openwiki", "ctx7", "exa", "firecrawl", "last30days", "github"]
research = [{"route": r, "query": "q" if r == "local" else "", "result": "used" if r == "local" else "not-applicable", "note": "" if r == "local" else "n/a"} for r in routes]
extra = {"research": [{"route": "local", "query": "TODO", "result": "TODO", "note": "TODO"}]} if mode == "todo" else {"research": research}
rounds = rounds + [{"round": rnd, "findings": [{"id": "F1", "severity": "low", "title": "a TODO comment is stale" if mode == "todo-in-title" else "t", "disposition": "open", "file": "a.txt"}]}]
block = "```json stage1-findings\n" + json.dumps({"schema": "dotfiles-v2/stage1-findings/1", "head": head, "reviewer": "fake", **extra, "verification_altitude": {"result": "TODO", "note": "TODO"} if mode == "todo" else {"result": "no-verification-change", "note": "n/a"}, "reuse": {"result": "nothing-new"}, "rounds": rounds}, indent=2) + "\n```"
report = "# Stage 1 review\n\nOne low finding.\n\n" + block + "\n"
def emit(ev):
    print(json.dumps(ev), flush=True)
emit({"type": "system", "subtype": "init", "tools": ["Read", "Grep", "Glob"] + (["Artifact"] if mode == "extratools" else [])})
def say(text):
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})
if mode == "pointer":
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "I sent you the full report in my message above."})
elif mode == "sendmsg":
    emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "SendUserMessage", "input": {"message": report}}]}})
    say("Report sent.")
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "Report sent."})
elif mode == "early-then-pointer":
    say(report)
    say("Done - see the report above.")
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "Done - see the report above."})
elif mode == "hang":
    say("working")
    import time
    time.sleep(30)
elif mode == "crash":
    sys.exit(7)
else:
    say(report)
    emit({"type": "result", "subtype": "success", "is_error": False, "result": report})
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "config", "user.email", "t@example.invalid")
    _git(r, "config", "user.name", "t")
    (r / "a.txt").write_text("one\n")
    _git(r, "add", "a.txt")
    _git(r, "commit", "-qm", "base")
    _git(r, "update-ref", "refs/remotes/origin/main", "HEAD")
    (r / "a.txt").write_text("two\n")
    _git(r, "commit", "-qam", "change")
    return r


@pytest.fixture
def fake_bin(tmp_path: Path) -> Path:
    b = tmp_path / "bin"
    b.mkdir()
    claude = b / "claude"
    claude.write_text(FAKE_CLAUDE)
    claude.chmod(0o755)
    return b


def run_task(repo: Path, fake_bin: Path, mode: str, guard: Path = GUARD, **flags: str):
    log = repo.parent / "claude-log.json"
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("usage_") and k != "PLAN_ID"
    }
    env.update(
        PATH=f"{fake_bin}:{env['PATH']}",
        FAKE_MODE=mode,
        FAKE_CLAUDE_LOG=str(log),
        MISE_ORIGINAL_CWD=str(repo),
        PLAN_ID=PLAN_ID,
        STAGE1_REVIEW_GUARD=str(guard),
        ANTHROPIC_API_KEY="not" + "-a-real-key",
    )
    for key, value in flags.items():
        env[f"usage_{key}"] = value
    proc = subprocess.run(
        ["bash", str(TASK)],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    seen = json.loads(log.read_text()) if log.exists() else None
    return proc, seen


def report_file(repo: Path, name: str = "stage1.md") -> Path:
    return repo / ".planning" / PLAN_ID / "reviews" / name


@pytest.mark.parametrize(
    ("mode", "needle"),
    [
        ("pointer", "no ```json stage1-findings block"),
        ("sendmsg", "tools outside Read/Grep/Glob: SendUserMessage"),
        ("wronghead", "block head is"),
        ("crash", "claude -p failed"),
    ],
)
def test_lost_or_wrong_report_fails_and_keeps_the_stream(repo, fake_bin, mode, needle):
    proc, _ = run_task(repo, fake_bin, mode)
    assert proc.returncode in (3, 4), proc.stdout + proc.stderr
    assert needle in proc.stderr
    assert not report_file(repo).exists()
    if mode != "crash":
        assert report_file(repo, "stage1.md.round1.stream.jsonl").exists()


def test_report_printed_before_a_closing_pointer_is_kept(repo, fake_bin):
    proc, _ = run_task(repo, fake_bin, "early-then-pointer")
    assert proc.returncode == 0, proc.stderr
    assert "```json stage1-findings" in report_file(repo).read_text()


def test_good_run_writes_a_report_the_guard_reads(repo, fake_bin):
    proc, seen = run_task(repo, fake_bin, "good")
    assert proc.returncode == 0, proc.stderr
    text = report_file(repo).read_text()
    head = _git(repo, "rev-parse", "HEAD")
    assert text.count("```json stage1-findings") == 1
    assert f'"head": "{head}"' in text
    argv = seen["argv"]
    # The prompt travels on stdin: nothing after the variadic tool flags can be eaten.
    assert seen["prompt"] and seen["prompt"] not in argv
    disallowed = argv[argv.index("--disallowedTools") + 1].split(",")
    assert {"SendUserMessage", "Bash", "Edit", "Write"} <= set(disallowed)
    allowed = argv[argv.index("--allowedTools") + 1].split(",")
    assert allowed == [
        "Read",
        "Grep",
        "Glob",
    ]  # git diff/log/show --output could write files
    # The wrapper ran git itself: the diff and commits are in the prompt.
    assert "+two" in seen["prompt"] and "change" in seen["prompt"]
    assert "The working tree is at this commit" in seen["prompt"]
    assert (
        argv[argv.index("--output-format") + 1] == "stream-json" and "--verbose" in argv
    )
    assert "--bare" not in argv
    assert (
        seen["api_key"] is False
    )  # subscription only: the API key never reaches claude
    # The skeleton came from the guard's --print-template for this head.
    assert "Keep the same id in later rounds" in seen["prompt"]


def test_round_two_appends_and_protects_earlier_rounds(repo, fake_bin):
    assert run_task(repo, fake_bin, "good")[0].returncode == 0
    (repo / "a.txt").write_text("three\n")
    _git(repo, "commit", "-qam", "fix")
    proc, _ = run_task(repo, fake_bin, "good", round="2")
    assert proc.returncode == 0, proc.stderr
    block = (
        report_file(repo)
        .read_text()
        .split("```json stage1-findings\n")[1]
        .split("\n```")[0]
    )
    data = json.loads(block)
    assert [r["round"] for r in data["rounds"]] == [1, 2]
    assert data["head"] == _git(repo, "rev-parse", "HEAD")
    before = report_file(repo).read_text()
    proc, _ = run_task(repo, fake_bin, "dropround", round="3")
    assert proc.returncode == 3 and "earlier round" in proc.stderr
    assert report_file(repo).read_text() == before


@pytest.mark.parametrize(
    ("flags", "needle"),
    [
        ({"out": "../escape.md"}, "--out must be a file directly under"),
        ({"round": "2"}, "needs the earlier rounds"),
        ({"head": "no-such-ref"}, "failed"),
    ],
)
def test_bad_input_is_refused_before_claude_runs(repo, fake_bin, flags, needle):
    proc, seen = run_task(repo, fake_bin, "good", **flags)
    assert proc.returncode == 2 and needle in proc.stderr
    assert seen is None


def test_round_one_never_overwrites_an_existing_report(repo, fake_bin):
    assert run_task(repo, fake_bin, "good")[0].returncode == 0
    proc, _ = run_task(repo, fake_bin, "good")
    assert proc.returncode == 2 and "already exists" in proc.stderr


FAKE_GUARD = r"""import sys
head = sys.argv[sys.argv.index("--head") + 1]
print("# Stage 1 review\n\nFill every research route.\n\n```json stage1-findings")
print('{"schema": "dotfiles-v2/stage1-findings/1", "head": "%s", "reviewer": "x",' % head)
print(' "research": [{"route": "local", "query": "TODO", "result": "TODO", "note": "TODO"}],')
print(' "verification_altitude": {"result": "TODO", "note": "TODO"},')
print(' "rounds": [{"round": 1, "findings": []}]}')
print("```")
"""


def test_template_fields_reach_the_prompt_and_todo_is_refused(repo, fake_bin, tmp_path):
    """A guard format change (e.g. #262's required `research` array) flows in via --print-template."""
    guard = tmp_path / "guard.py"
    guard.write_text(FAKE_GUARD)
    proc, seen = run_task(repo, fake_bin, "good", guard=guard)
    assert proc.returncode == 0, proc.stderr
    assert '"research": [{"route": "local"' in seen["prompt"]
    proc, _ = run_task(repo, fake_bin, "todo", guard=guard, out="todo.md")
    assert proc.returncode == 3 and "TODO placeholders" in proc.stderr
    assert not report_file(repo, "todo.md").exists()


def test_a_finding_that_mentions_todo_is_not_a_placeholder(repo, fake_bin):
    proc, _ = run_task(repo, fake_bin, "todo-in-title")
    assert proc.returncode == 0, proc.stderr


def test_reviewing_an_older_head_says_the_tree_is_newer(repo, fake_bin):
    first = _git(repo, "rev-parse", "HEAD~1")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD~1")
    (repo / "a.txt").write_text("three\n")
    _git(repo, "commit", "-qam", "later")
    older = _git(repo, "rev-parse", "HEAD~1")
    assert older != first
    proc, seen = run_task(repo, fake_bin, "good", head=older, base="HEAD~2")
    assert proc.returncode == 0, proc.stderr
    assert "The working tree is NOT at this commit" in seen["prompt"]


def test_a_session_with_extra_tools_is_refused(repo, fake_bin):
    """--tools/--strict-mcp-config must leave only Read/Grep/Glob; the init event proves it."""
    proc, seen = run_task(repo, fake_bin, "extratools")
    assert proc.returncode == 4 and "tools beyond Read/Grep/Glob" in proc.stderr
    assert "init:Artifact" in proc.stderr
    argv = seen["argv"]
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"
    assert "--strict-mcp-config" in argv


def test_a_stale_round_is_refused_before_claude_runs(repo, fake_bin):
    assert run_task(repo, fake_bin, "good")[0].returncode == 0
    assert run_task(repo, fake_bin, "good", round="2")[0].returncode == 0
    log = repo.parent / "claude-log.json"
    log.unlink()
    proc, seen = run_task(repo, fake_bin, "good", round="2")
    assert proc.returncode == 2 and "must be greater than" in proc.stderr
    assert seen is None


def test_a_timeout_keeps_the_partial_stream(repo, fake_bin):
    proc, _ = run_task(repo, fake_bin, "hang", timeout_sec="3")
    assert proc.returncode == 4 and "timed out" in proc.stderr
    raw = report_file(repo, "stage1.md.round1.stream.jsonl")
    assert raw.exists() and '"subtype": "init"' in raw.read_text()


def test_an_unreadable_prompt_file_is_bad_input(repo, fake_bin):
    proc, seen = run_task(repo, fake_bin, "good", prompt_file=str(repo / "missing.md"))
    assert proc.returncode == 2 and "cannot read --prompt-file" in proc.stderr
    assert seen is None


def test_the_prompt_lists_each_commit_with_its_files(repo, fake_bin):
    proc, seen = run_task(repo, fake_bin, "good")
    assert proc.returncode == 0, proc.stderr
    assert "M\ta.txt" in seen["prompt"]


def test_a_symlinked_report_inside_reviews_is_refused(repo, fake_bin):
    reviews = repo / ".planning" / PLAN_ID / "reviews"
    reviews.mkdir(parents=True)
    (reviews / "real.md").write_text("x\n")
    (reviews / "link.md").symlink_to(reviews / "real.md")
    proc, seen = run_task(repo, fake_bin, "good", out="link.md")
    assert proc.returncode == 2 and "is a symlink" in proc.stderr
    assert seen is None


def test_a_symlinked_plan_directory_is_refused(repo, fake_bin, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / ".planning").mkdir()
    (repo / ".planning" / PLAN_ID).symlink_to(outside)
    proc, seen = run_task(repo, fake_bin, "good")
    assert proc.returncode == 2 and "is a symlink" in proc.stderr
    assert seen is None and not any(outside.iterdir())


def test_the_diff_is_committed_content_not_a_textconv_rendering(repo, fake_bin):
    """A textconv filter is a local command; the reviewer must see the committed blobs."""
    _git(repo, "config", "diff.upper.textconv", "sh -c 'tr a-z A-Z < \"$1\"' -")
    (repo / ".git" / "info" / "attributes").write_text("a.txt diff=upper\n")
    assert "+TWO" in _git(repo, "diff", "HEAD~1", "HEAD")  # the filter is live
    proc, seen = run_task(repo, fake_bin, "good")
    assert proc.returncode == 0, proc.stderr
    assert "+two" in seen["prompt"] and "+TWO" not in seen["prompt"]
