"""Drive the agent-send executable against a scripted fake `hc` under a scratch HOME."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "unix/home/.local/bin/agent-send"

FAKE_HC = """\
import json, sys
from pathlib import Path

root = Path(__file__).resolve().parent
plan_path = root / "plan.json"
plan = json.loads(plan_path.read_text())
argv = sys.argv[1:]
with open(root / "calls.jsonl", "a") as log:
    log.write(json.dumps(argv) + "\\n")


def save():
    plan_path.write_text(json.dumps(plan))


def status():
    states = plan["states"]
    state = states[0]
    if len(states) > 1:
        states.pop(0)
    save()
    return state


if argv[0] == "get":
    state = status()
    body = {"address": argv[1], "state": "live", "status": {"app": plan.get("app", "codex"), "state": state}}
    if state == "blocked":
        body["status"]["kind"] = "permission"
    print(json.dumps(body))
elif argv[0] == "send":
    rcs = plan.get("send_rc", [0])
    rc = rcs.pop(0) if len(rcs) > 1 else rcs[0]
    save()
    if rc == 10:
        sys.stderr.write(json.dumps({"error": {"kind": "status_mismatch", "message": "changed", "hint": "nothing was typed"}}) + "\\n")
    elif rc == 9:
        sys.stderr.write(json.dumps({"error": {"kind": "blocked", "message": "blocked"}}) + "\\n")
    else:
        with open(root / "typed.jsonl", "a") as typed:
            typed.write(json.dumps(argv) + "\\n")
    sys.exit(rc)
elif argv[0] == "wait":
    print(json.dumps({"reason": "status", "status": status()}))
elif argv[0] == "interrupt":
    print("{}")
"""


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    bindir = home / ".local/bin"
    bindir.mkdir(parents=True)
    hc = bindir / "hc"
    hc.write_text(f"#!{sys.executable} -I\n" + FAKE_HC)
    hc.chmod(0o755)
    message = tmp_path / "brief.md"
    message.write_text("Do the thing.\n")

    def run(
        *args,
        states=("idle",),
        send_rc=(0,),
        app="codex",
        extra_env=None,
        background=False,
    ):
        # --report and --cancel never call hc, so they leave a running waiter's plan alone.
        if not {"--report", "--cancel"} & set(args):
            (bindir / "plan.json").write_text(
                json.dumps(
                    {"states": list(states), "send_rc": list(send_rc), "app": app}
                )
            )
        environment = dict(
            os.environ,
            HOME=str(home),
            AGENT_SEND_POLL_SECONDS="0.05",
            HC_TERMINAL_ID="t9",
        )
        environment.pop("AGENT_SEND_DRY_RUN_FIXTURE", None)
        environment.pop("AGENT_SEND_STATE_DIR", None)
        environment.update(extra_env or {})
        argv = [sys.executable, "-I", str(SCRIPT), *args]
        if background:
            return subprocess.Popen(
                argv,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        return subprocess.run(
            argv, env=environment, capture_output=True, text=True, timeout=60
        )

    def lines(name):
        path = bindir / name
        return (
            [json.loads(x) for x in path.read_text().splitlines()]
            if path.exists()
            else []
        )

    state = home / ".local/state/dotfiles-v2"

    def receipts():
        path = state / "agent-send/receipts.jsonl"
        return (
            [json.loads(x) for x in path.read_text().splitlines()]
            if path.exists()
            else []
        )

    return SimpleEnv(
        run=run,
        lines=lines,
        receipts=receipts,
        message=message,
        state=state,
        plan=bindir / "plan.json",
    )


class SimpleEnv:
    def __init__(self, **kw):
        self.__dict__.update(kw)


# Item 2: a late status change (hc exit 10, status_mismatch) is retryable, not a crash.
def test_status_mismatch_exits_75_without_typing_or_retry(env):
    result = env.run("t1", "--file", str(env.message), states=["idle"], send_rc=[10])
    assert result.returncode == 75, result.stderr
    assert "pending" in result.stderr
    assert env.lines("typed.jsonl") == []
    sends = [c for c in env.lines("calls.jsonl") if c[0] == "send"]
    assert len(sends) == 1
    audit = env.state / "agent-send.jsonl"
    assert not audit.exists() or audit.read_text() == ""
    assert [r["outcome"] for r in env.receipts()] == ["mismatch"]


# Item 3: a finished (done) Codex or Claude turn takes a plain send without --interrupt.
@pytest.mark.parametrize("app", ["codex", "claude-code"])
def test_done_is_deliverable(env, app):
    result = env.run("t1", "--file", str(env.message), states=["done"], app=app)
    assert result.returncode == 0, result.stderr
    typed = env.lines("typed.jsonl")
    assert len(typed) == 1 and "--if" not in typed[0]
    assert [r["outcome"] for r in env.receipts()] == ["delivered"]


def test_done_antigravity_stays_queued(env):
    result = env.run(
        "t1", "--file", str(env.message), states=["done"], app="antigravity"
    )
    assert result.returncode == 75
    assert env.lines("typed.jsonl") == []


# Item 4: blocked targets are never typed into; error targets are refused.
def test_blocked_refuses_and_defers(env):
    result = env.run("t1", "--file", str(env.message), states=["blocked"])
    assert result.returncode == 9
    assert "blocked" in result.stderr
    assert [c for c in env.lines("calls.jsonl") if c[0] == "send"] == []
    inbox = list((env.state / "agent-inbox/t1").glob("*.md"))
    assert [p.read_text() for p in inbox] == ["Do the thing.\n"]
    assert [r["outcome"] for r in env.receipts()] == ["blocked"]


def test_error_refuses(env):
    result = env.run("t1", "--file", str(env.message), states=["error"])
    assert result.returncode == 69
    assert "error" in result.stderr
    assert [c for c in env.lines("calls.jsonl") if c[0] == "send"] == []
    assert [r["outcome"] for r in env.receipts()] == ["error"]


def test_interrupt_never_touches_blocked(env):
    result = env.run(
        "t1", "--file", str(env.message), "--interrupt", states=["blocked"]
    )
    assert result.returncode == 9
    assert [c for c in env.lines("calls.jsonl") if c[0] in ("send", "interrupt")] == []


# Item 1: --when-idle waits through busy states, then delivers once, with a receipt.
def test_when_idle_delivers_after_busy(env):
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "30s",
        states=["working", "blocked", "error", "working", "idle"],
    )
    assert result.returncode == 0, result.stderr
    typed = env.lines("typed.jsonl")
    assert len(typed) == 1 and typed[0][1:3] == ["--if", "idle"]
    (receipt,) = env.receipts()
    assert receipt["outcome"] == "delivered"
    assert receipt["target"] == "t1"
    assert len(receipt["sha256"]) == 64
    assert not list((env.state / "agent-send/pending").glob("*.json"))


def test_when_idle_retries_after_mismatch(env):
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "30s",
        states=["idle"],
        send_rc=[10, 0],
    )
    assert result.returncode == 0, result.stderr
    assert len(env.lines("typed.jsonl")) == 1
    assert [r["outcome"] for r in env.receipts()] == ["delivered"]


def test_when_idle_expires(env):
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "1s",
        states=["working"],
    )
    assert result.returncode == 124
    assert env.lines("typed.jsonl") == []
    assert [r["outcome"] for r in env.receipts()] == ["expired"]


def test_when_idle_refuses_changed_file(env):
    proc = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "30s",
        states=["working"],
        background=True,
    )
    time.sleep(0.5)
    env.message.write_text("A newer brief.\n")
    env.plan.write_text(json.dumps({"states": ["idle"], "send_rc": [0]}))
    assert proc.wait(timeout=30) == 65
    assert env.lines("typed.jsonl") == []
    assert [r["outcome"] for r in env.receipts()] == ["changed"]


def test_cancel_superseded_and_report(env):
    proc = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "30s",
        states=["working"],
        background=True,
    )
    pending = env.state / "agent-send/pending"
    deadline = time.monotonic() + 10
    while not list(pending.glob("*.json")) and time.monotonic() < deadline:
        time.sleep(0.05)
    report = json.loads(env.run("--report", "--json").stdout)
    (entry,) = report["entries"]
    assert entry["status"] == "pending" and entry["target"] == "t1"
    cancel = env.run("--cancel", entry["id"], "--reason", "superseded")
    assert cancel.returncode == 0, cancel.stderr
    assert proc.wait(timeout=30) == 125
    assert env.lines("typed.jsonl") == []
    (receipt,) = env.receipts()
    assert receipt["outcome"] == "cancelled" and receipt["reason"] == "superseded"
    assert json.loads(env.run("--report", "--json").stdout)["entries"] == []


def test_report_lists_stranded_and_undelivered(env):
    proc = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "30s",
        states=["working"],
        background=True,
    )
    pending = env.state / "agent-send/pending"
    deadline = time.monotonic() + 10
    while not list(pending.glob("*.json")) and time.monotonic() < deadline:
        time.sleep(0.05)
    proc.kill()
    proc.wait()
    assert (
        env.run(
            "t2", "--file", str(env.message), states=["working"], app="antigravity"
        ).returncode
        == 75
    )
    report = json.loads(env.run("--report", "--json").stdout)
    assert sorted((e["target"], e["status"]) for e in report["entries"]) == [
        ("t1", "stranded"),
        ("t2", "busy"),
    ]
    assert all(e["age_seconds"] >= 0 for e in report["entries"])
    text = env.run("--report").stdout
    assert "stranded" in text and "t2" in text
    # A later delivery of the same file to t2 resolves the busy entry.
    assert (
        env.run(
            "t2", "--file", str(env.message), states=["idle"], app="antigravity"
        ).returncode
        == 0
    )
    report = json.loads(env.run("--report", "--json").stdout)
    assert [(e["target"], e["status"]) for e in report["entries"]] == [
        ("t1", "stranded")
    ]
    # Cancelling a stranded entry (waiter gone) closes it with a receipt.
    stranded = report["entries"][0]["id"]
    assert env.run("--cancel", stranded, "--reason", "superseded").returncode == 0
    assert json.loads(env.run("--report", "--json").stdout)["entries"] == []


def test_ttl_bounds(env):
    assert (
        env.run(
            "t1", "--file", str(env.message), "--when-idle", "--ttl", "25h"
        ).returncode
        != 0
    )
    assert env.run("t1", "--file", str(env.message), "--ttl", "1h").returncode != 0
