"""Drive the restart command against child-process Herdr and mise fixtures."""

import json
import os
import sys

import pytest

from codex_trust import restart

SESSION = "b77a2e25-0e84-4ee7-bbad-0330fd85f90d"

FAKE = r"""
import json, os, sys
from pathlib import Path
case = os.environ["RESTART_CASE"]
root = Path(os.environ["RESTART_FIXTURE"])
args = sys.argv[1:]
cmd = Path(sys.argv[0]).name
with (root / "calls").open("a") as f:
    f.write(json.dumps([cmd, *args]) + "\n")
def touch(name): (root / name).touch()
def has(name): return (root / name).exists()
def write(value): print(json.dumps(value))
if cmd == "mise":
    if case.startswith("repair-") and "--repair" in args:
        code = "ERR_UNTRUSTED_OR_MODIFIED" if case == "repair-left-findings" else "ERR_RESTART_FAILED"
        write({"errors": [{"code": code}]})
        sys.exit(1)
    if case == "check-fails" and "--check" in args: sys.exit(1)
    write({"codex_home": str(root), "stale_sessions": [] if case == "no-stale" else [{"pid": 100, "kind": "tui"}]})
elif cmd == "lsof":
    if case != "no-id":
        folder = root / ("other-home" if case == "wrong-home" else "") / "sessions"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / ("rollout-" + os.environ["RESTART_UUID"] + ".jsonl")
        path.write_text(json.dumps({"type":"session_meta", "payload":{"cwd":str(root), "id":os.environ["RESTART_UUID"]}}))
        print("n" + str(path))
elif args[0] == "ls" and cmd == "herdr-app":
    write({"spaces": [{"id":"space","tabs":[{"id":"old","name":"task","terminals":[{"terminal":"t1"}]},
                                             {"id":"lead","name":"dotfiles-v2-lead-claude","terminals":[{"terminal":"t45n"}]}]}]})
elif args[0] == "ls":
    write({"terminals":[{"address":"t1","agent":"claude" if case == "other" else "codex"}]})
elif args[0] == "get":
    if args[1] == "t45n":
        if case == "no-lead": sys.exit(3)
        write({"status":{"app":"claude-code"}, "labels":{"herdr.space":"space","herdr.tab":"lead"}})
    else:
        busy = case.startswith("working") and not has("waited")
        state = "working" if busy or case=="working-timeout" else "idle"
        argv = ["codex", "--no-daemon"] if case=="no-id" else ["codex","resume",os.environ["RESTART_UUID"],"--no-daemon","-m","model","-c","a=b","-C",str(root)]
        write({"state":"finished" if has("quit") else "live", "status":{"state":state,"app":"codex"},
               "cwd":str(root),"foreground":{"pid":101 if case=="fresh" else 100,"argv":argv,"cwd":str(root)}})
elif args[0] == "wait":
    touch("waited")
elif args[0] == "send":
    if args[1] == "t1":
        assert args[2:] == ["--if","idle","/quit"]
        if case=="working-race": sys.exit(10)
        if case!="exit-timeout": touch("quit")
elif args[:2] == ["do", "tab.close"]:
    assert has("quit")
    touch("closed")
elif args[:2] == ["do","tab.new"]:
    assert has("closed")
    resume=json.loads(args[args.index("--argv")+1])
    assert resume[:2] == ["/usr/bin/env","CODEX_HOME="+str(root)]
    resume=resume[2:]
    assert resume[:-1]==["codex","resume",os.environ["RESTART_UUID"],"--no-daemon","-m","model","-c","a=b","-C",str(root)]
    (root / "prompt").write_text(resume[-1])
    write({"terminal":"t2"})
elif args[0] == "read":
    write({"text":(root / "prompt").read_text()})
else: raise AssertionError((cmd,args))
"""


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("idle", "restarted"),
        ("working-idle", "restarted"),
        ("working-timeout", "pending"),
        ("working-race", "pending"),
        ("exit-timeout", "pending"),
        ("no-id", "skipped"),
        ("wrong-home", "skipped"),
        ("other", "skipped"),
        ("fresh", "skipped"),
        ("dry", "skipped"),
    ],
)
def test_restart(case, status, tmp_path, monkeypatch, capsys):
    _fixture(case, tmp_path, monkeypatch)
    wait = "0.5s" if case == "exit-timeout" else "5s"
    monkeypatch.setattr(
        sys,
        "argv",
        ["restart-stale", "--json", "--wait", wait]
        + (["--dry-run"] if case == "dry" else []),
    )
    assert restart.main() == 0
    assert json.loads(capsys.readouterr().out)[0]["status"] == status
    assert (tmp_path / "closed").exists() == (status == "restarted")
    if case == "working-race":
        assert (tmp_path / "waited").exists()
        assert '"/quit"' in (tmp_path / "calls").read_text()
    if case == "dry":
        assert '"send"' not in (tmp_path / "calls").read_text()


def _fixture(case, tmp_path, monkeypatch):
    for cmd in ("mise", "hc", "herdr-app", "lsof"):
        executable = tmp_path / cmd
        executable.write_text(f"#!{sys.executable}\n" + FAKE)
        executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("RESTART_CASE", case)
    monkeypatch.setenv("RESTART_FIXTURE", str(tmp_path))
    monkeypatch.setenv("RESTART_UUID", SESSION)
    for key in ("CI", "DOTFILES_DOCTOR_SCOPE", "HC_TERMINAL_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(restart, "detect_local_host", lambda _: restart.FleetHost.MAC)


@pytest.mark.parametrize(
    ("case", "rc"),
    [
        ("idle", 0),
        ("no-lead", 0),
        ("no-stale", 0),
        ("repair-left-findings", 0),
        ("repair-fails", 1),
        ("check-fails", 1),
    ],
)
def test_plugin_changed_repairs_before_the_check(
    case, rc, tmp_path, monkeypatch, capsys
):
    """A plugin bump runs the managed repair before the check; a failed repair or check fails the task."""
    _fixture(case, tmp_path, monkeypatch)
    recorded = []
    monkeypatch.setattr(
        restart, "record_trust_change", lambda *a, **k: recorded.append(a)
    )
    monkeypatch.setattr(restart, "default_codex_home", lambda: tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["restart-stale", "--json", "--wait", "5s", "--plugin-changed"]
    )
    assert restart.main() == rc
    out, err = capsys.readouterr()
    mise = [
        call[4:]
        for call in map(json.loads, (tmp_path / "calls").read_text().splitlines())
        if call[0] == "mise"
    ]
    assert mise == [
        ["--repair", "--managed-plugins-only", "--json"],
        ["--stale-sessions", "--json"],
        *([] if case == "no-stale" else [["--check", "--json"]]),
    ]
    assert len(recorded) == 1
    restarted = case not in {"check-fails", "no-stale"}
    assert (tmp_path / "closed").exists() == restarted
    assert [tab["status"] for tab in json.loads(out)] == ["restarted"] * restarted
    assert ("blocking findings" in err) == (case == "check-fails")
    assert ("--managed-plugins-only` failed: ERR_RESTART_FAILED" in err) == (
        case == "repair-fails"
    )
