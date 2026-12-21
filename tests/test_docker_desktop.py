"""#1212 (D171): docker:desktop-converge reads the update check, compares the engine's GC rules with the declared
policy, and defers instead of restarting while a container session is live."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "unix/home/.config/mise/lib/docker_desktop.py"


# A declared daemon.json for the comparison logic (inline, so an edit to the real asset never breaks these tests;
# the mac-docker-gc-policy doctor row owns facts about that file).
def _rule(types: list[str], until: str | None, space: str, all_: bool = False) -> dict:
    rule: dict = {
        "filter": [f"type={t}" for t in types] + ([f"until={until}"] if until else [])
    }
    rule["maxUsedSpace" if space.startswith("max:") else "reservedSpace"] = space.split(
        ":"
    )[1]
    if all_:
        rule["all"] = True
    return rule


DECLARED = {
    "builder": {
        "gc": {
            "enabled": True,
            "defaultKeepStorage": "20GB",
            "policy": [
                _rule(["source.local"], "48h", "max:512MB"),
                _rule(["source.git.checkout"], "48h", "max:512MB"),
                _rule(["exec.cachemount"], "168h", "max:10GB"),
                _rule([], "1440h", "res:20GB"),
                _rule(["regular"], None, "res:20GB"),
                _rule(["regular"], None, "res:20GB", all_=True),
                _rule(["internal"], None, "res:20GB", all_=True),
                _rule(["frontend"], None, "res:20GB", all_=True),
            ],
        }
    },
    "experimental": False,
}

# `docker buildx inspect` of a docker:29.10.2-dind engine that loaded a daemon.json equal to DECLARED.
DECLARED_INSPECT = """Name:          default
GC Policy rule#0:
 All:            false
 Filters:        type==source.local
 Keep Duration:  48h0m0.000001083s
 Max Used Space: 512MiB
GC Policy rule#1:
 All:            false
 Filters:        type==source.git.checkout
 Keep Duration:  48h0m0.000000083s
 Max Used Space: 512MiB
GC Policy rule#2:
 All:            false
 Filters:        type==exec.cachemount
 Keep Duration:  168h0m0.000000083s
 Max Used Space: 10GiB
GC Policy rule#3:
 All:            false
 Filters:
 Keep Duration:  1440h0m0.000000042s
 Reserved Space: 20GiB
GC Policy rule#4:
 All:            false
 Filters:        type==regular
 Reserved Space: 20GiB
GC Policy rule#5:
 All:            true
 Filters:        type==regular
 Reserved Space: 20GiB
GC Policy rule#6:
 All:            true
 Filters:        type==internal
 Reserved Space: 20GiB
GC Policy rule#7:
 All:            true
 Filters:        type==frontend
 Reserved Space: 20GiB
"""

# Docker Desktop's default (`defaultKeepStorage` only), as the Mac engine reported it before the apply.
DEFAULT_INSPECT = """GC Policy rule#0:
 Filters:        type==source.local type==exec.cachemount type==source.git.checkout
 Keep Duration:  48h0m0s
 Max Used Space: 2.764GiB
GC Policy rule#1:
 Keep Duration:  1440h0m0s
 Reserved Space: 20GiB
GC Policy rule#2:
 Reserved Space: 20GiB
GC Policy rule#3:
 Reserved Space: 20GiB
"""


def _lib():
    spec = importlib.util.spec_from_file_location("docker_desktop_under_test", LIB)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_engine_drift_green_on_declared_engine_red_on_desktop_default() -> None:
    lib = _lib()
    declared = json.loads(json.dumps(DECLARED))
    assert lib.engine_drift(declared, DECLARED_INSPECT) == []
    assert lib.engine_drift(declared, DEFAULT_INSPECT) == [
        "the engine runs 4 GC rules, the declared policy has 8"
    ]
    # Same count, one keep duration changed: the rule is named.
    changed = DECLARED_INSPECT.replace("168h0m0.000000083s", "48h0m0s")
    [line] = lib.engine_drift(declared, changed)
    assert line.startswith("engine GC rule#2 is")
    assert lib.engine_drift(declared, "Name: default\n") == [
        "the engine reports no GC policy rules"
    ]


def test_file_drift_names_keys_the_live_file_lacks() -> None:
    lib = _lib()
    declared = json.loads(json.dumps(DECLARED))
    assert lib.file_drift(declared, json.loads(json.dumps(declared))) == []
    desktop = {
        "builder": {"gc": {"defaultKeepStorage": "20GB", "enabled": True}},
        "experimental": False,
    }
    assert lib.file_drift(declared, desktop) == ["builder.gc.policy"]
    assert lib.file_drift(declared, {"builder": "x"}) == [
        "builder.gc.defaultKeepStorage",
        "builder.gc.enabled",
        "builder.gc.policy",
        "experimental",
    ]


@pytest.mark.parametrize(
    ("rc", "out", "want"),
    [
        (
            0,
            "Docker Desktop 4.103.0 is already the latest version",
            ("latest", "4.103.0"),
        ),
        (
            0,
            "Docker Desktop 4.104.0 is available: https://example.invalid/notes",
            ("available", "4.104.0"),
        ),
        (0, "something new", ("error", "rc=0: something new")),
        (
            1,
            "Docker Desktop 4.103.0 is already the latest version",
            ("error", "rc=1: Docker Desktop 4.103.0 is already the latest version"),
        ),
    ],
)
def test_parse_update_fails_closed(rc: int, out: str, want: tuple[str, str]) -> None:
    assert _lib().parse_update(rc, out) == want


def _fake_docker(containers: dict[str, tuple[str, str, int, int]]):
    """containers: id -> (name, restart policy, exec count, ssh logins)."""

    def docker(*args: str, timeout: int = 120) -> tuple[int, str]:
        if args[:2] == ("ps", "-q"):
            return 0, "\n".join(containers)
        if args[0] == "container":
            name, policy, execs, _ = containers[args[-1]]
            return 0, f"/{name}|{policy}|{execs}"
        if args[0] == "top":
            ssh = containers[args[1]][3]
            return (
                0,
                "PID ARGS\n1 /sbin/init\n"
                + "2 tailscaled be-child ssh --login-shell\n" * ssh,
            )
        raise AssertionError(args)

    return docker


def test_session_blockers() -> None:
    lib = _lib()
    lib.docker = _fake_docker(
        {
            "a": ("dotfiles-v2", "unless-stopped", 0, 0),
            "b": ("proxy", "always", 0, 0),
        }
    )
    assert lib.session_blockers() == []
    lib.docker = _fake_docker(
        {
            "a": ("dotfiles-v2", "unless-stopped", 1, 0),
            "b": ("guest", "always", 0, 2),
            "c": ("probe", "no", 0, 0),
            "d": ("job", "on-failure", 0, 0),
        }
    )
    assert lib.session_blockers() == [
        "dotfiles-v2: 1 exec and 0 SSH sessions are live",
        "guest: 0 exec and 2 SSH sessions are live",
        "probe: restart policy 'no', so a restart would leave it stopped",
        "job: restart policy 'on-failure', so a restart would leave it stopped",
    ]


def _converge_world(
    lib,
    tmp_path: Path,
    monkeypatch,
    *,
    update: str,
    blockers: list[str],
    running: bool = True,
    envs: list[dict[str, str] | None] | None = None,
) -> list[list[str]]:
    """Wire converge() to fakes; returns the list that records every command it ran."""
    calls: list[list[str]] = []
    state = {"engine": DEFAULT_INSPECT}
    monkeypatch.setattr(
        lib, "desktop_status", lambda: "running" if running else "stopped"
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(lib, "mac_host", lambda: True)
    monkeypatch.setattr(lib, "load_declared", lambda: json.loads(json.dumps(DECLARED)))
    monkeypatch.setattr(lib, "session_blockers", lambda: list(blockers))
    monkeypatch.setattr(lib, "desktop_version", lambda: "Docker Desktop 4.103.0 (1)")
    monkeypatch.setattr(lib, "wait_running", lambda deadline_s=1: True)
    monkeypatch.setattr(lib, "DAEMON_JSON", tmp_path / "daemon.json")
    (tmp_path / "daemon.json").write_text('{"builder": {"gc": {"enabled": true}}}')

    def run(
        argv: list[str],
        timeout: int = 120,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        calls.append(argv)
        if envs is not None:
            envs.append(env)
        if argv[:3] == ["docker", "desktop", "update"]:
            return 0, f"Docker Desktop 4.103.0 is {update}"
        if argv[:3] == ["mise", "dot", "apply"] and "--yes" in argv:
            (tmp_path / "daemon.json").write_text(json.dumps(DECLARED))
        if argv[:3] == ["docker", "desktop", "restart"]:
            state["engine"] = DECLARED_INSPECT
        return (
            0,
            "edit ~/.docker/daemon.json (merge:buildkit-gc)"
            if "--dry-run" in argv
            else "",
        )

    monkeypatch.setattr(lib, "run", run)
    monkeypatch.setattr(lib, "docker", lambda *a, timeout=120: (0, state["engine"]))
    return calls


def test_converge_defers_without_touching_desktop_when_a_session_is_live(
    tmp_path, monkeypatch, capsys
) -> None:
    lib = _lib()
    calls = _converge_world(
        lib,
        tmp_path,
        monkeypatch,
        update="already the latest version",
        blockers=["x: live"],
    )
    assert lib.converge(check=False, strict=False) == 0
    assert lib.converge(check=False, strict=True) == lib.EX_TEMPFAIL
    ran = [" ".join(c[:4]) for c in calls]
    assert not any("restart" in c or "--yes" in c or "--quiet" in c for c in ran)
    assert "DEFERRED docker:desktop-converge" in capsys.readouterr().out


def test_converge_applies_then_restarts_once_and_verifies(
    tmp_path, monkeypatch, capsys
) -> None:
    lib = _lib()
    calls = _converge_world(
        lib, tmp_path, monkeypatch, update="already the latest version", blockers=[]
    )
    assert lib.converge(check=False, strict=True) == 0
    ran = [" ".join(c) for c in calls]
    apply_at = next(
        i for i, c in enumerate(ran) if c.startswith("mise dot apply --yes")
    )
    restarts = [i for i, c in enumerate(ran) if c.startswith("docker desktop restart")]
    assert len(restarts) == 1
    assert apply_at < restarts[0]
    assert "OK docker:desktop-converge" in capsys.readouterr().out
    # Converged: a second run changes nothing.
    calls.clear()
    assert lib.converge(check=False, strict=True) == 0
    assert not any("restart" in " ".join(c) or "--yes" in c for c in calls)


def test_converge_lock_step_runner_lock_defers(tmp_path, monkeypatch, capsys) -> None:
    import fcntl
    import os

    lib = _lib()
    _converge_world(
        lib, tmp_path, monkeypatch, update="already the latest version", blockers=[]
    )
    lock = tmp_path / "dotfiles-v2/lockstep/runner.lock"
    lock.parent.mkdir(parents=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert lib.converge(check=False, strict=True) == lib.EX_TEMPFAIL
    finally:
        os.close(fd)
    assert "a lock-step sync holds runner.lock" in capsys.readouterr().out


def test_converge_unreadable_update_check_still_converges(
    tmp_path, monkeypatch, capsys
) -> None:
    lib = _lib()
    calls = _converge_world(lib, tmp_path, monkeypatch, update="in a mood", blockers=[])
    assert lib.converge(check=False, strict=True) == 0
    out = capsys.readouterr().out
    assert "WARN docker:desktop-converge: cannot read the update check" in out
    assert not any("--quiet" in c for c in calls)
    assert any(c[:3] == ["docker", "desktop", "restart"] for c in calls)


def test_converge_rechecks_sessions_before_the_restart(
    tmp_path, monkeypatch, capsys
) -> None:
    lib = _lib()
    calls = _converge_world(
        lib, tmp_path, monkeypatch, update="already the latest version", blockers=[]
    )
    seen = iter([[], ["dotfiles-v2: 1 exec and 0 SSH sessions are live"]])
    monkeypatch.setattr(lib, "session_blockers", lambda: next(seen))
    assert lib.converge(check=False, strict=True) == lib.EX_TEMPFAIL
    assert not any(c[:3] == ["docker", "desktop", "restart"] for c in calls)
    assert "DEFERRED" in capsys.readouterr().out


def test_converge_holds_runner_lock_only_for_the_restart_and_hands_off_a_trigger(
    tmp_path, monkeypatch, capsys
) -> None:
    """No sync may start against a restarting engine, and a pr:land trigger that arrived meanwhile (dirty marker,
    no runner spawned) is re-issued through sync:all --trigger once the lock is released."""
    import fcntl
    import os

    lib = _lib()
    envs: list[dict[str, str] | None] = []
    calls = _converge_world(
        lib,
        tmp_path,
        monkeypatch,
        update="already the latest version",
        blockers=[],
        envs=envs,
    )
    lock = tmp_path / "dotfiles-v2/lockstep/runner.lock"
    lock.parent.mkdir(parents=True)
    lock.touch()
    held: list[bool] = []

    def probe_restart(*_a, **_k) -> bool:
        fd = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held.append(False)
        except BlockingIOError:
            held.append(True)
        finally:
            os.close(fd)
        return True

    monkeypatch.setattr(lib, "wait_running", probe_restart)
    (lock.parent / "dirty").write_text(
        json.dumps({"root": "/repo", "ref": "main", "sha": "abc", "require_ci": "0"})
    )
    assert lib.converge(check=False, strict=True) == 0
    assert held == [True]
    fd = os.open(lock, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released afterwards
    finally:
        os.close(fd)
    # `trigger --resume` starts a runner for the marker as it stands: no rewrite, so a newer pr:land trigger's
    # sha and CI setting survive (the runner reads them from the marker).
    assert [
        "python3",
        "-I",
        "-B",
        "/repo/tasks/py/lockstep_sync.py",
        "trigger",
        "--root",
        "/repo",
        "--ref",
        "main",
        "--resume",
    ] in calls
    assert envs[-1] is None
    assert "handed the lock-step trigger" in capsys.readouterr().out


def test_converge_rechecks_sessions_after_an_update_before_the_gc_restart(
    tmp_path, monkeypatch, capsys
) -> None:
    """The update restarts Desktop; a session opened after it must still stop the second restart."""
    lib = _lib()
    calls = _converge_world(lib, tmp_path, monkeypatch, update="available", blockers=[])
    monkeypatch.setattr(
        lib,
        "desktop_version",
        iter(["Docker Desktop 4.103.0 (1)", "Docker Desktop 4.104.0 (2)"]).__next__,
    )
    seen = iter([[], [], ["dotfiles-v2: 1 exec and 0 SSH sessions are live"]])
    monkeypatch.setattr(lib, "session_blockers", lambda: next(seen))
    assert lib.converge(check=False, strict=True) == lib.EX_TEMPFAIL
    assert any(c[:4] == ["docker", "desktop", "update", "--quiet"] for c in calls)
    assert not any(c[:3] == ["docker", "desktop", "restart"] for c in calls)
    assert "DEFERRED" in capsys.readouterr().out


def test_converge_with_desktop_stopped_applies_the_file_only(
    tmp_path, monkeypatch, capsys
) -> None:
    lib = _lib()
    calls = _converge_world(
        lib,
        tmp_path,
        monkeypatch,
        update="already the latest version",
        blockers=[],
        running=False,
    )
    assert lib.converge(check=False, strict=True) == 0
    assert json.loads((tmp_path / "daemon.json").read_text()) == DECLARED
    assert not any(c[2:3] in (["update"], ["restart"]) for c in calls)
    assert "Docker Desktop is not running" in capsys.readouterr().out


def test_check_update_skips_in_repo_doctor_scope(monkeypatch, capsys) -> None:
    lib = _lib()
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    monkeypatch.setattr(lib, "mac_host", lambda: True)
    monkeypatch.setattr(
        lib, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError(a))
    )
    assert lib.cmd_check_update() == 0


def test_converge_fails_without_changes_when_desktop_status_is_unreadable(
    tmp_path, monkeypatch, capsys
) -> None:
    lib = _lib()
    calls = _converge_world(
        lib, tmp_path, monkeypatch, update="already the latest version", blockers=[]
    )
    monkeypatch.setattr(lib, "desktop_status", lambda: None)
    assert lib.converge(check=False, strict=False) == 1
    assert not any("--yes" in c or c[2:3] in (["update"], ["restart"]) for c in calls)
    assert "cannot read `docker desktop status`" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("rc", "out", "want"),
    [
        (0, '{"Status": "running"}', "running"),
        (0, '{"Status": "stopped"}', "stopped"),
        (1, "error", None),
        (0, "not json", None),
        (0, "[]", None),
        (0, '{"Status": ""}', None),
    ],
)
def test_desktop_status_is_unknown_when_unreadable(monkeypatch, rc, out, want) -> None:
    lib = _lib()
    monkeypatch.setattr(lib, "run", lambda *a, **k: (rc, out))
    assert lib.desktop_status() == want


@pytest.mark.parametrize(
    ("value", "want"),
    [
        ("168h", 168.0),
        ("48h0m0s", 48.0),
        ("48h0m0.00000125s", 48.0),
        ("168h0m0.000000125s", 168.0),
        ("90m", 1.5),
        ("1h30m", 1.5),
        ("", None),
        ("7d", None),
    ],
)
def test_hours_reads_whole_go_durations(value, want) -> None:
    assert _lib()._hours(value) == want


def test_converge_fails_when_buildx_inspect_fails(
    tmp_path, monkeypatch, capsys
) -> None:
    lib = _lib()
    calls = _converge_world(
        lib, tmp_path, monkeypatch, update="already the latest version", blockers=[]
    )
    monkeypatch.setattr(lib, "docker", lambda *a, timeout=120: (1, "inspect boom"))
    assert lib.converge(check=False, strict=True) == 1
    assert not any("--quiet" in c or c[2:3] == ["restart"] for c in calls)
    assert "docker buildx inspect failed" in capsys.readouterr().out
