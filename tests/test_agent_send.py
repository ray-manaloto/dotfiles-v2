"""Drive the agent-send executable against a scripted fake `hc` under a scratch HOME."""

import contextlib
import json
import os
import signal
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
import os, time
for _ in range(50):
    try:
        plan = json.loads(plan_path.read_text())
        break
    except ValueError:
        time.sleep(0.01)
argv = sys.argv[1:]
with open(root / "calls.jsonl", "a") as log:
    log.write(json.dumps(argv) + "\\n")


def save():
    tmp = plan_path.with_name(f"plan.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(plan))
    os.replace(tmp, plan_path)


def status():
    states = plan["states"]
    state = states[0]
    if len(states) > 1:
        states.pop(0)
    save()
    return state


if argv[0] == "get" and plan.get("get_fail", 0) > 0:
    plan["get_fail"] -= 1
    save()
    sys.exit(1)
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
    spawned = []

    def set_plan(states, send_rc=(0,), app="codex", get_fail=0):
        tmp = bindir / "plan.next"
        tmp.write_text(
            json.dumps(
                {
                    "states": list(states),
                    "send_rc": list(send_rc),
                    "app": app,
                    "get_fail": get_fail,
                }
            )
        )
        os.replace(tmp, bindir / "plan.json")

    def run(
        *args,
        states=("idle",),
        send_rc=(0,),
        app="codex",
        get_fail=0,
        extra_env=None,
        background=False,
        ignore_hup=False,
    ):
        # --report and --cancel never call hc, so they leave a running waiter's plan alone.
        if not {"--report", "--cancel"} & set(args):
            set_plan(states, send_rc, app, get_fail)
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
            proc = subprocess.Popen(
                argv,
                env=environment,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                preexec_fn=(
                    (lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
                    if ignore_hup
                    else None
                ),
            )
            spawned.append(proc)
            return proc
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

    def wait_pending():
        pending = state / "agent-send/pending"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            found = list(pending.glob("*.json")) if pending.is_dir() else []
            if found:
                return json.loads(found[0].read_text())["id"]
            time.sleep(0.05)
        raise AssertionError("waiter never wrote its pending record")

    yield SimpleEnv(
        run=run,
        set_plan=set_plan,
        wait_pending=wait_pending,
        lines=lines,
        receipts=receipts,
        message=message,
        state=state,
        plan=bindir / "plan.json",
    )
    # A test that fails before its wait or cancel must not leave a waiter polling.
    for proc in spawned:
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)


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


@pytest.mark.parametrize("when_idle", [False, True])
def test_done_antigravity_takes_doorbell(env, when_idle):
    """Antigravity takes a Wake doorbell at idle or done (lead ruling, #512)."""
    flags = ["--when-idle", "--ttl", "30s"] if when_idle else []
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        *flags,
        states=["working", "done"] if when_idle else ["done"],
        app="antigravity",
    )
    assert result.returncode == 0, result.stderr
    (typed,) = env.lines("typed.jsonl")
    assert "--if" not in typed
    assert typed[-1].startswith("Wake doorbell: read ")
    assert [c for c in env.lines("calls.jsonl") if c[0] == "interrupt"] == []


def test_interrupt_working_antigravity_then_doorbell(env):
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        "--interrupt",
        states=["working", "done"],
        app="antigravity",
    )
    assert result.returncode == 0, result.stderr
    assert [c for c in env.lines("calls.jsonl") if c[0] == "interrupt"] == [
        ["interrupt", "t1"]
    ]
    (typed,) = env.lines("typed.jsonl")
    assert "--if" not in typed and typed[-1].startswith("Wake doorbell: read ")


@pytest.mark.parametrize(
    ("state", "plan"),
    [("done", "would send now"), ("working", "would wait until idle or done")],
)
def test_when_idle_dry_run_names_the_plan(env, state, plan):
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--dry-run",
        states=[state],
        app="antigravity",
    )
    assert result.returncode == 0, result.stderr
    assert plan in result.stdout


def test_working_antigravity_stays_queued(env):
    result = env.run(
        "t1", "--file", str(env.message), states=["working"], app="antigravity"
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
    env.wait_pending()
    env.message.write_text("A newer brief.\n")
    env.set_plan(["idle"])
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
    env.wait_pending()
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
    env.wait_pending()
    # Kill the waiter and its in-flight fake hc together, like a closed tab.
    os.killpg(proc.pid, signal.SIGKILL)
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


def test_report_keeps_failure_after_earlier_delivery(env):
    """Only a LATER delivery of the same file resolves a failed send."""
    assert env.run("t1", "--file", str(env.message), states=["idle"]).returncode == 0
    busy = env.run(
        "t1", "--file", str(env.message), states=["working"], app="antigravity"
    )
    assert busy.returncode == 75
    report = json.loads(env.run("--report", "--json").stdout)
    assert [(e["target"], e["status"]) for e in report["entries"]] == [("t1", "busy")]


def test_two_live_waiters_for_same_file_both_listed(env):
    first = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        states=["working"],
        background=True,
    )
    one = env.wait_pending()
    second = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        states=["working"],
        background=True,
    )
    deadline = time.monotonic() + 15
    ids = set()
    while len(ids) < 2 and time.monotonic() < deadline:
        ids = {
            e["id"] for e in json.loads(env.run("--report", "--json").stdout)["entries"]
        }
        time.sleep(0.05)
    assert one in ids and len(ids) == 2
    for send_id in ids:
        assert env.run("--cancel", send_id).returncode == 0
    assert first.wait(timeout=30) == 125 and second.wait(timeout=30) == 125


def test_cancel_after_delivery_says_so(env):
    proc = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        states=["working"],
        background=True,
    )
    send_id = env.wait_pending()
    env.set_plan(["idle"])
    assert proc.wait(timeout=30) == 0
    late = env.run("--cancel", send_id)
    assert late.returncode != 0 and "already" in late.stderr
    assert [r["outcome"] for r in env.receipts()] == ["delivered"]
    assert not list((env.state / "agent-send/pending").glob("*"))


def test_sigterm_records_cancelled_receipt(env):
    proc = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        states=["working"],
        background=True,
    )
    env.wait_pending()
    proc.terminate()
    assert proc.wait(timeout=30) == 125
    (receipt,) = env.receipts()
    assert receipt["outcome"] == "cancelled" and receipt["reason"] == "SIGTERM"
    assert json.loads(env.run("--report", "--json").stdout)["entries"] == []


def test_when_idle_rides_out_transient_hc_failures(env):
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "30s",
        states=["working", "idle"],
        get_fail=0,
    )
    assert result.returncode == 0
    proc = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        states=["working"],
        background=True,
    )
    env.wait_pending()
    env.set_plan(["idle"], get_fail=3)
    assert proc.wait(timeout=30) == 0
    assert len(env.lines("typed.jsonl")) == 2


def test_dry_run_names_unconditional_done_send(env):
    fixture = env.message.parent / "fixture.json"
    fixture.write_text(
        json.dumps(
            {
                "address": "t1",
                "state": "live",
                "status": {"app": "codex", "state": "done"},
            }
        )
    )
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        "--dry-run",
        extra_env={"AGENT_SEND_DRY_RUN_FIXTURE": str(fixture)},
    )
    assert result.returncode == 0
    assert (
        "unconditional" in result.stdout
        and "--if done" not in result.stdout.replace("no --if done", "")
    )


def test_report_and_cancel_reject_send_options(env):
    assert env.run("--report", "--ttl", "1h").returncode == 2
    assert env.run("--report", "--reason", "x").returncode == 2
    assert env.run("t1", "--file", str(env.message), "--json").returncode == 2


def test_inherited_sighup_ignore_is_kept(env):
    """A nohup'd waiter survives its launcher's hangup and still delivers."""
    proc = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        states=["working"],
        background=True,
        ignore_hup=True,
    )
    env.wait_pending()
    os.kill(proc.pid, signal.SIGHUP)
    time.sleep(0.3)
    assert proc.poll() is None
    env.set_plan(["idle"])
    assert proc.wait(timeout=30) == 0
    assert [r["outcome"] for r in env.receipts()] == ["delivered"]
