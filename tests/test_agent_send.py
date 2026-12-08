"""Drive the agent-send executable against a scripted fake `hc` under a scratch HOME."""

import contextlib
import fcntl
import hashlib
import importlib.machinery
import json
import os
import signal
import stat
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "unix/home/.local/bin/agent-send"

FAKE_HC = """\
import json, sys
from pathlib import Path

root = Path(__file__).resolve().parent
plan_path = root / "plan.json"
import fcntl, os, time
# Every read-modify-write of the plan holds this lock, and the test's set_plan takes it too: without it an hc that
# read the plan just before set_plan replaced it wrote its decremented copy back afterwards and undid the new plan.
lock = open(root / "plan.lock", "a")
fcntl.flock(lock, fcntl.LOCK_EX)


def load():
    for _ in range(50):
        try:
            return json.loads(plan_path.read_text())
        except ValueError:
            time.sleep(0.01)
    raise SystemExit("fake hc: plan.json never became readable")


# Release the lock (fcntl.LOCK_UN) before any sleep added below, or concurrent hc calls serialize behind it.
plan = load()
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
        save()  # never rewrite an unchanged plan: it would clobber a concurrent set_plan
    return state


hang = plan.get("hang_after", {})
if argv[0] in hang:
    seen = plan.setdefault("calls", {})
    seen[argv[0]] = seen.get(argv[0], 0) + 1
    save()
    if seen[argv[0]] > hang[argv[0]]:
        fcntl.flock(lock, fcntl.LOCK_UN)
        time.sleep(3600)  # a hung hc: only the caller's own timeout can end this
for key, verb in (("notfound", "get"), ("send_notfound", "send")):
    if argv[0] == verb and plan.get(key, 0) > 0:
        plan[key] -= 1
        save()
        sys.stderr.write(json.dumps({"error": {"kind": "not_found", "message": "no terminal", "hint": "see hc ls"}}) + "\\n")
        sys.exit(3)
if argv[0] == "get" and plan.get("get_fail", 0) > 0:
    plan["get_fail"] -= 1
    save()
    sys.exit(1)
if argv[0] == "get":
    delay = plan.get("get_delay", 0)
    if delay:
        fcntl.flock(lock, fcntl.LOCK_UN)
        time.sleep(delay)
        fcntl.flock(lock, fcntl.LOCK_EX)
        plan = load()
    state = status()
    body = {"address": argv[1], "state": "live", "status": {"app": plan.get("app", "codex"), "state": state}}
    if state == "blocked":
        body["status"]["kind"] = "permission"
    print(json.dumps(body))
elif argv[0] == "send":
    rcs = plan.get("send_rc", [0])
    if len(rcs) > 1:
        rc = rcs.pop(0)
        save()
    else:
        rc = rcs[0]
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

    def set_plan(
        states,
        send_rc=(0,),
        app="codex",
        get_fail=0,
        hang_after=None,
        get_delay=0,
        notfound=0,
        send_notfound=0,
    ):
        tmp = bindir / "plan.next"
        tmp.write_text(
            json.dumps(
                {
                    "states": list(states),
                    "send_rc": list(send_rc),
                    "app": app,
                    "get_fail": get_fail,
                    "hang_after": hang_after or {},
                    "get_delay": get_delay,
                    "notfound": notfound,
                    "send_notfound": send_notfound,
                }
            )
        )
        with (bindir / "plan.lock").open("a") as guard:
            fcntl.flock(
                guard, fcntl.LOCK_EX
            )  # never replace the plan between an hc's read and its write-back
            os.replace(tmp, bindir / "plan.json")

    def run(
        *args,
        states=("idle",),
        send_rc=(0,),
        app="codex",
        get_fail=0,
        hang_after=None,
        get_delay=0,
        notfound=0,
        send_notfound=0,
        extra_env=None,
        background=False,
        ignore_hup=False,
    ):
        # --report and --cancel never call hc, so they leave a running waiter's plan alone.
        if not {"--report", "--cancel"} & set(args):
            set_plan(
                states,
                send_rc,
                app,
                get_fail,
                hang_after,
                get_delay,
                notfound,
                send_notfound,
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
                try:
                    return json.loads(found[0].read_text())["id"]
                except FileNotFoundError:
                    pass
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
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        "--allow-claude-typing",
        states=["done"],
        app=app,
    )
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


def _tree_hash(root):
    """Names, modes, mtimes and bytes of everything under root."""
    import hashlib

    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        digest.update(
            f"{path.relative_to(root)}|{info.st_mode}|{info.st_mtime_ns}".encode()
        )
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


def _stale_scratch(tmp_path):
    scratch = tmp_path / "scratch-state"
    pending = scratch / "agent-send/pending"
    pending.mkdir(parents=True)
    stale = pending / ".cancel-tmp-x"
    stale.write_text("old\n")
    old = time.time() - 3600
    os.utime(stale, (old, old))
    return scratch, stale


# G4b F1: --report is READ-ONLY, even against a caller-selected state dir.
def test_report_leaves_state_dir_untouched(env, tmp_path):
    scratch, stale = _stale_scratch(tmp_path)
    before = _tree_hash(scratch)
    result = env.run(
        "--report", "--json", extra_env={"AGENT_SEND_STATE_DIR": str(scratch)}
    )
    assert result.returncode == 0, result.stderr
    assert stale.exists(), "--report deleted a stale .cancel-tmp-* file"
    assert _tree_hash(scratch) == before


def test_report_source_has_no_mutating_calls():
    """Static guard: nothing reachable from report() writes, deletes or creates."""
    import ast

    tree = ast.parse(SCRIPT.read_text())
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    forbidden = {
        "unlink",
        "rmdir",
        "mkdir",
        "touch",
        "write_text",
        "write_bytes",
        "replace",
        "rename",
        "remove",
        "truncate",
        "utime",
        "chmod",
        "receipt",
        "append_line",
        "private_dir",
        "defer",
        "reap_cancel_tmp",
        "NamedTemporaryFile",
    }
    seen, todo = set(), ["report"]
    while todo:
        name = todo.pop()
        if name in seen or name not in funcs:
            continue
        seen.add(name)
        for node in ast.walk(funcs[name]):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            called = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            if called == "write" and "stdout" in ast.dump(fn):
                continue  # the report's own output
            assert called != "write", f"{name}() writes"
            assert called not in forbidden, f"{name}() calls {called}"
            todo.append(called)
    assert {"report", "read_receipts", "lock_is_free"} <= seen


def test_cancel_reaps_stale_cancel_temp_files(env, tmp_path):
    scratch, stale = _stale_scratch(tmp_path)
    env.run(
        "--cancel",
        "20260101T000000.000000000-t1",
        extra_env={"AGENT_SEND_STATE_DIR": str(scratch)},
    )
    assert not stale.exists()


def test_state_dir_must_be_absolute(env):
    result = env.run("--report", extra_env={"AGENT_SEND_STATE_DIR": "relative/dir"})
    assert result.returncode != 0 and "absolute" in result.stderr


# G4b F2: --when-idle is bounded by its TTL even when hc itself hangs.
@pytest.mark.parametrize(
    "hang_after",
    [{"wait": 0}, {"get": 1}, {"get": 0}],
    ids=["hc-wait-hangs", "hc-get-hangs-in-loop", "hc-get-hangs-first"],
)
def test_when_idle_ttl_bounds_a_hung_hc(env, hang_after):
    started = time.monotonic()
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "3s",
        states=["working"],
        hang_after=hang_after,
    )
    elapsed = time.monotonic() - started
    assert result.returncode == 124, result.stderr
    assert elapsed < 8, f"returned after {elapsed:.1f}s for a 3s TTL"
    assert env.lines("typed.jsonl") == []
    assert [r["outcome"] for r in env.receipts()] == ["expired"]
    assert not list((env.state / "agent-send/pending").glob("*"))


HC_FAST = {"AGENT_SEND_HC_TIMEOUT": "1"}


def test_immediate_send_hung_get_is_a_clean_refusal(env):
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        states=["working"],
        hang_after={"get": 1},
        extra_env=HC_FAST,
    )
    assert result.returncode != 0 and "Traceback" not in result.stderr
    assert "did not answer" in result.stderr
    assert env.lines("typed.jsonl") == []


@pytest.mark.parametrize("extra", [[], ["--when-idle", "--ttl", "30s"]])
def test_hung_send_records_error_receipt(env, extra):
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        *extra,
        states=["idle"],
        hang_after={"send": 0},
        extra_env=HC_FAST,
    )
    assert result.returncode == 69, result.stderr
    assert "Traceback" not in result.stderr
    assert [r["outcome"] for r in env.receipts()] == ["error"]
    assert not list((env.state / "agent-send/pending").glob("*"))


# G4d F1: the deferred send is capped by what is left of the TTL.
def test_when_idle_send_is_capped_by_the_ttl(env):
    started = time.monotonic()
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "3s",
        states=["idle"],
        hang_after={"send": 0},
    )  # default 15 s hc timeout: only the TTL cap ends the hung send in time
    elapsed = time.monotonic() - started
    assert result.returncode == 69, result.stderr
    assert elapsed < 6, f"returned after {elapsed:.1f}s for a 3s TTL"
    assert "Traceback" not in result.stderr
    assert "resend" not in result.stderr.lower()
    assert [r["outcome"] for r in env.receipts()] == ["error"]
    assert not list((env.state / "agent-send/pending").glob("*"))


# G4d F3: one TTL budget covers the first lookup and the wait (the #525 fix).
def test_first_lookup_spends_the_same_ttl_budget(env):
    started = time.monotonic()
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "5s",
        states=["working"],
        get_delay=2,
    )
    elapsed = time.monotonic() - started
    assert result.returncode == 124, result.stderr
    assert elapsed < 6.3, f"{elapsed:.1f}s: the first lookup was not charged to the TTL"
    assert env.lines("typed.jsonl") == []
    assert [r["outcome"] for r in env.receipts()] == ["expired"]


# G4d F2: a bad AGENT_SEND_HC_TIMEOUT is a clean usage error, and only on hc paths.
BAD_TIMEOUTS = ["abc", "0", "-1", "nan", "inf", "1e999"]


@pytest.mark.parametrize("value", BAD_TIMEOUTS)
def test_bad_hc_timeout_is_a_usage_error_for_a_send(env, value):
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        extra_env={"AGENT_SEND_HC_TIMEOUT": value},
    )
    assert result.returncode == 64, result.stderr
    assert "Traceback" not in result.stderr
    assert "AGENT_SEND_HC_TIMEOUT" in result.stderr
    assert len(result.stderr.strip().splitlines()) == 1
    assert env.lines("typed.jsonl") == []


@pytest.mark.parametrize("value", BAD_TIMEOUTS)
def test_bad_hc_timeout_leaves_report_working(env, value):
    result = env.run("--report", extra_env={"AGENT_SEND_HC_TIMEOUT": value})
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr


# G4d F3: a hung `hc interrupt` still leaves a receipt.
def test_hung_interrupt_records_error_receipt(env):
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        "--interrupt",
        states=["working"],
        hang_after={"interrupt": 0},
        extra_env=HC_FAST,
    )
    assert result.returncode == 69, result.stderr
    assert "Traceback" not in result.stderr
    assert [r["outcome"] for r in env.receipts()] == ["error"]
    assert env.lines("typed.jsonl") == []


@pytest.mark.parametrize("value", ["abc", "0"])
def test_bad_hc_timeout_does_not_break_cancel(env, value):
    result = env.run(
        "--cancel",
        "20260101T000000.000000000-t1",
        extra_env={"AGENT_SEND_HC_TIMEOUT": value},
    )
    assert "Traceback" not in result.stderr
    assert "AGENT_SEND_HC_TIMEOUT" not in result.stderr


# G4c Bug A: a Claude Code tab is never typed into (a focused subagent view swallows it).
def test_claude_tab_refused_with_pointer_alternative(env):
    result = env.run("t1", "--file", str(env.message), app="claude-code")
    assert result.returncode == 66
    assert "SendMessage" in result.stderr and "--allow-claude-typing" in result.stderr
    assert env.lines("typed.jsonl") == []
    assert [c for c in env.lines("calls.jsonl") if c[0] == "send"] == []
    assert [r["outcome"] for r in env.receipts()] == ["claude_native"]
    assert list((env.state / "agent-inbox/t1").glob("*.md"))


def test_claude_tab_refused_under_when_idle_and_dry_run(env):
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "30s",
        app="claude-code",
    )
    assert result.returncode == 66 and env.lines("typed.jsonl") == []
    dry = env.run("t1", "--file", str(env.message), "--dry-run", app="claude-code")
    assert dry.returncode == 66 and len(env.receipts()) == 1


def test_non_claude_tab_still_typed(env):
    result = env.run("t1", "--file", str(env.message), app="codex")
    assert result.returncode == 0 and len(env.lines("typed.jsonl")) == 1


# G4c Bug B: a recreate gap (hc get not_found) is retried until the TTL, not counted as gone.
def test_when_idle_rides_out_recreate_gap(env):
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "60s",
        notfound=6,
    )
    assert result.returncode == 0, result.stderr
    assert len(env.lines("typed.jsonl")) == 1
    outcomes = [r["outcome"] for r in env.receipts()]
    assert (
        outcomes[0] == "gap" and "resumed" in outcomes and outcomes[-1] == "delivered"
    )


def test_gap_mid_wait_not_counted_as_gone(env):
    proc = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "60s",
        states=["working"],
        background=True,
    )
    env.wait_pending()
    env.set_plan(["idle"], notfound=4)
    assert proc.wait(timeout=60) == 0
    assert len(env.lines("typed.jsonl")) == 1


def test_send_time_not_found_is_retried_and_delivered_once(env):
    # get answers idle; only the first hc send says not_found (own counter).
    result = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "60s",
        send_notfound=1,
    )
    assert result.returncode == 0, result.stderr
    assert len(env.lines("typed.jsonl")) == 1
    outcomes = [r["outcome"] for r in env.receipts()]
    assert outcomes.count("delivered") == 1 and "gap" in outcomes
    assert "gone" not in outcomes


def test_gap_past_ttl_expires(env):
    result = env.run(
        "t1", "--file", str(env.message), "--when-idle", "--ttl", "2s", notfound=10**6
    )
    assert result.returncode == 124
    outcomes = [r["outcome"] for r in env.receipts()]
    assert outcomes[0] == "gap" and outcomes[-1] == "expired"
    assert env.lines("typed.jsonl") == []


def test_gap_receipts_do_not_close_a_pending_send_in_report(env):
    env.run(
        "t1", "--file", str(env.message), "--when-idle", "--ttl", "2s", notfound=10**6
    )
    entries = json.loads(env.run("--report", "--json").stdout)["entries"]
    assert [e["status"] for e in entries] == ["expired"]


def test_plain_send_to_missing_tab_fails_without_retry(env):
    result = env.run("t1", "--file", str(env.message), notfound=1)
    assert result.returncode != 0 and "not found" in result.stderr
    assert env.lines("typed.jsonl") == []


def test_report_names_the_relay_for_a_deferred_claude_send(env):
    env.run("t1", "--file", str(env.message), app="claude-code")
    (entry,) = json.loads(env.run("--report", "--json").stdout)["entries"]
    assert entry["status"] == "claude_native"
    assert "SendMessage" in entry["resend"] and "--when-idle" not in entry["resend"]


def test_gap_backoff_never_overflows(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_SEND_STATE_DIR", str(tmp_path))
    loader = importlib.machinery.SourceFileLoader("agent_send_under_test", str(SCRIPT))
    module = types.ModuleType(loader.name)
    loader.exec_module(module)
    monkeypatch.setattr(module, "receipt", lambda *a, **k: None)
    gap = module.Gap("id", {"target": "t1"})
    gap.misses = 5000
    assert gap.hit(3600) == module.GAP_CAP


def test_gap_in_first_lookup_is_pending_and_delivered_carries_gap_seconds(env):
    proc = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "60s",
        notfound=10**6,
        background=True,
    )
    env.wait_pending()  # visible to --cancel/--report while the tab is missing
    env.set_plan(["idle"], notfound=0)
    assert proc.wait(timeout=60) == 0
    delivered = [r for r in env.receipts() if r["outcome"] == "delivered"]
    assert delivered and delivered[-1].get("gap_seconds") is not None


def test_claude_tab_returning_after_a_gap_is_refused_not_typed(env):
    proc = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "60s",
        app="claude-code",
        notfound=10**6,
        background=True,
    )
    env.wait_pending()
    env.set_plan(["idle"], app="claude-code", notfound=0)
    assert proc.wait(timeout=60) == 66
    assert env.lines("typed.jsonl") == []
    assert env.receipts()[-1]["outcome"] == "claude_native"


def test_immediate_send_to_missing_tab_leaves_a_gone_receipt(env):
    result = env.run("t1", "--file", str(env.message), notfound=1)
    assert result.returncode == 1 and "not found" in result.stderr
    assert env.lines("typed.jsonl") == []
    assert [r["outcome"] for r in env.receipts()] == ["gone"]
    (entry,) = json.loads(env.run("--report", "--json").stdout)["entries"]
    assert entry["status"] == "gone"


def test_dry_run_to_missing_tab_leaves_no_receipt(env):
    result = env.run("t1", "--file", str(env.message), "--dry-run", notfound=1)
    assert result.returncode != 0 and env.receipts() == []


def test_send_time_not_found_on_an_immediate_send_leaves_a_gone_receipt(env):
    result = env.run("t1", "--file", str(env.message), send_notfound=1)
    assert result.returncode == 1 and "not found" in result.stderr
    assert env.lines("typed.jsonl") == []
    assert [r["outcome"] for r in env.receipts()] == ["gone"]


def test_claude_tab_returning_after_a_gap_checks_the_queued_file_first(env):
    proc = env.run(
        "t1",
        "--file",
        str(env.message),
        "--when-idle",
        "--ttl",
        "60s",
        app="claude-code",
        notfound=10**6,
        background=True,
    )
    env.wait_pending()
    env.message.write_text("edited during the gap\n")
    env.set_plan(["idle"], app="claude-code", notfound=0)
    assert proc.wait(timeout=60) == 65
    assert env.lines("typed.jsonl") == []
    assert env.receipts()[-1]["outcome"] == "changed"


def test_pending_record_is_published_atomically(monkeypatch, tmp_path):
    """Pending JSON files must be written to a temp file and published via os.replace, never truncated in place."""
    monkeypatch.setenv("AGENT_SEND_STATE_DIR", str(tmp_path))
    loader = importlib.machinery.SourceFileLoader("agent_send_under_test", str(SCRIPT))
    module = types.ModuleType(loader.name)
    loader.exec_module(module)
    monkeypatch.setattr(module, "receipt", lambda *a, **k: None)

    msg = tmp_path / "brief.md"
    msg.write_text("Do the thing.\n")
    digest = hashlib.sha256(msg.read_bytes()).hexdigest()
    send_id = "20261207T000000.000000001-t1"
    base = {"target": "t1", "file": str(msg), "sha256": digest, "sender": "local"}
    replaced = []
    real_replace = os.replace

    def tracking_replace(src, dst):
        dst_path = Path(dst)
        if dst_path.parent == module.PENDING and dst_path.name == f"{send_id}.json":
            src_path = Path(src)
            assert not dst_path.exists()
            assert src_path.parent == module.PENDING
            assert not src_path.name.endswith(".json")
            assert stat.S_IMODE(src_path.stat().st_mode) == 0o600
            assert json.loads(src_path.read_text())["id"] == send_id
            replaced.append((src_path, dst_path))
        return real_replace(src, dst)

    monkeypatch.setattr(module.os, "replace", tracking_replace)
    saved = {
        sig: signal.getsignal(sig)
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
    }
    try:
        rc = module.wait_and_send(
            "t1",
            "codex",
            msg,
            digest,
            send_id,
            1_000_000_000,
            10,
            base,
            lambda _limit=0: ("codex", "idle"),
            lambda _s: "idle",
            lambda _s, _c, _u=0.0: 0,
            module.Gap(send_id, base),
            lambda _a: None,
            None,
        )
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)
    assert rc == 0
    assert len(replaced) == 1


def test_sigterm_during_pending_publish_records_cancelled_receipt(tmp_path):
    """SIGTERM arriving as soon as the pending record is published must cancel cleanly (125), never die unregistered."""
    msg = tmp_path / "brief.md"
    msg.write_text("Do the thing.\n")
    digest = hashlib.sha256(msg.read_bytes()).hexdigest()
    script = (
        "import importlib.machinery, os, pathlib, signal, sys, types\n"
        f"os.environ['AGENT_SEND_STATE_DIR'] = {str(tmp_path)!r}\n"
        f"loader = importlib.machinery.SourceFileLoader('agent_send_under_test', {str(SCRIPT)!r})\n"
        "module = types.ModuleType(loader.name)\n"
        "loader.exec_module(module)\n"
        "real_write = module.write_atomic\n"
        "def write_then_sigterm(path, text, *, prefix):\n"
        "    real_write(path, text, prefix=prefix)\n"
        "    if path.name.endswith('.json'):\n"
        "        os.kill(os.getpid(), signal.SIGTERM)\n"
        "module.write_atomic = write_then_sigterm\n"
        f"msg = pathlib.Path({str(msg)!r})\n"
        f"send_id = '20261207T000000.000000002-t1'\n"
        f"base = {{'target': 't1', 'file': str(msg), 'sha256': {digest!r}, 'sender': 'local'}}\n"
        "rc = module.wait_and_send('t1', 'codex', msg, base['sha256'], send_id, 1_000_000_000, 10, base, "
        "lambda _limit=0: ('codex', 'working'), lambda _s: None, lambda _s, _c, _u=0.0: 0, "
        "module.Gap(send_id, base), lambda _a: None, None)\n"
        "sys.exit(rc)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 125, proc.stderr
    receipts_path = tmp_path / "agent-send/receipts.jsonl"
    (row,) = [json.loads(x) for x in receipts_path.read_text().splitlines()]
    assert row["outcome"] == "cancelled" and row["reason"] == "SIGTERM"
    assert not list((tmp_path / "agent-send/pending").glob("*"))
