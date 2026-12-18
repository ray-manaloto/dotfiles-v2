"""The mise host floor guard (#1004 B3): move the binary forward before a new min_version goes live, or stop."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "tasks/py/mise_host_floor.py"
LAND = REPO / "tasks/pr/land"
FLOOR = "2026.12.11"

FAKE_MISE = """#!/bin/sh
d="$FAKE_DIR"
case "$1" in
  --version) echo "$(cat "$d/version") macos-arm64 (2026-12-17)" ;;
  self-update)
    echo "$*" >> "$d/calls"
    [ -e "$d/fail" ] && { echo "self-update unavailable" >&2; exit 1; }
    printf '%s' "$2" > "$d/version" ;;
  *) echo "$*" >> "$d/other-calls"; echo "unexpected: $*" >&2; exit 9 ;;
esac
"""


def _git(cwd, *args, env):
    subprocess.run(
        ["git", "-c", "user.name=F", "-c", "user.email=f@example.com", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def host(tmp_path):
    """An isolated HOME with a fake standalone mise, and a clone whose origin/main declares the floor."""
    home = tmp_path / "home"
    (home / ".local/bin").mkdir(parents=True)
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    (fake_dir / "version").write_text("2026.12.10")
    mise = home / ".local/bin/mise"
    mise.write_text(FAKE_MISE)
    mise.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "MISE_"))}
    env.update(
        HOME=str(home),
        PATH=os.pathsep.join(
            [
                str(home / ".local/bin"),
                str(Path(sys.executable).parent),
                "/usr/bin",
                "/bin",
            ]
        ),
        FAKE_DIR=str(fake_dir),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        MISE_AUTO_INSTALL="0",
        MISE_NOT_FOUND_AUTO_INSTALL="0",
    )
    for var in ("CI", "DOTFILES_DOCTOR_SCOPE", "container"):
        env.pop(var, None)
    origin = tmp_path / "origin.git"
    clone = tmp_path / "clone"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin), env=env)
    _git(tmp_path, "clone", "-q", str(origin), str(clone), env=env)
    (clone / "unix/home/.config/mise").mkdir(parents=True)
    for rel in ("mise.toml", "unix/home/.config/mise/config.toml"):
        (clone / rel).write_text(f'min_version = "{FLOOR}"\n')
    (clone / "mise.local.toml").write_text('[env]\nPLAN_ID = "fixture-plan"\n')
    _git(clone, "add", "mise.toml", "unix", "mise.local.toml", env=env)
    _git(clone, "commit", "-q", "-m", "floor", env=env)
    _git(clone, "push", "-q", "origin", "main", env=env)
    return {"env": env, "clone": clone, "fake": fake_dir, "mise": mise, "home": home}


def _ensure(host, ref="origin/main", repo=None):
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(SCRIPT),
            "ensure",
            "--repo",
            str(repo or host["clone"]),
            "--ref",
            ref,
        ],
        env=host["env"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )


def _version(host):
    return (host["fake"] / "version").read_text()


def test_ensure_moves_an_older_binary_forward(host):
    done = _ensure(host)
    assert done.returncode == 0, done.stderr
    assert _version(host) == FLOOR
    assert (host["fake"] / "calls").read_text() == f"self-update {FLOOR} --yes\n"


def test_ensure_leaves_a_current_or_newer_binary_alone(host):
    for have in (FLOOR, "2026.12.14"):
        (host["fake"] / "version").write_text(have)
        done = _ensure(host)
        assert done.returncode == 0, done.stderr
        assert _version(host) == have
    assert not (host["fake"] / "calls").exists()


def test_ensure_stops_and_prints_the_command_when_the_update_fails(host):
    (host["fake"] / "fail").write_text("")
    done = _ensure(host)
    assert done.returncode == 1
    assert _version(host) == "2026.12.10"
    assert f"{host['mise']} self-update {FLOOR} --yes" in done.stderr


def test_ensure_stops_when_the_binary_is_not_a_supported_standalone_install(host):
    other = host["home"] / "pkg/bin"
    other.mkdir(parents=True)
    (other / "mise").write_bytes(host["mise"].read_bytes())
    (other / "mise").chmod(0o755)
    host["env"]["PATH"] = os.pathsep.join(
        [str(other), str(Path(sys.executable).parent), "/usr/bin", "/bin"]
    )
    done = _ensure(host)
    assert done.returncode == 1
    assert not (host["fake"] / "calls").exists()
    assert f"self-update {FLOOR} --yes" in done.stderr


def test_ensure_stops_when_the_fetch_fails(host):
    _git(
        host["clone"],
        "remote",
        "set-url",
        "origin",
        "/nonexistent/origin.git",
        env=host["env"],
    )
    done = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(SCRIPT),
            "ensure",
            "--repo",
            str(host["clone"]),
            "--ref",
            "origin/main",
            "--fetch",
        ],
        env=host["env"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert done.returncode == 1
    assert "could not fetch" in done.stderr
    assert not (host["fake"] / "calls").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can always write")
def test_ensure_does_not_try_to_update_a_system_install(host):
    real = host["home"] / "system/bin"
    real.mkdir(parents=True)
    (real / "mise").write_bytes(host["mise"].read_bytes())
    (real / "mise").chmod(0o755)
    host["mise"].unlink()
    host["mise"].symlink_to(real / "mise")
    real.chmod(0o555)
    try:
        done = _ensure(host)
    finally:
        real.chmod(0o755)
    assert done.returncode == 1
    assert "not writable" in done.stderr
    assert "pc:up" in done.stderr
    assert not (host["fake"] / "calls").exists()


def test_ensure_fails_closed_on_an_unreadable_ref_or_version(host):
    assert _ensure(host, ref="origin/nope").returncode == 1
    (host["fake"] / "version").write_text("not-a-version")
    assert _ensure(host).returncode == 1
    assert not (host["fake"] / "calls").exists()


def test_check_reports_below_equal_and_ahead_of_the_pin(host):
    for have, rc, word in (
        ("2026.12.10", 1, "below"),
        (FLOOR, 0, "equals"),
        ("2026.12.14", 1, "ahead"),
    ):
        (host["fake"] / "version").write_text(have)
        # the working tree of the clone carries the pin
        done = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(SCRIPT),
                "check",
                "--repo",
                str(host["clone"]),
            ],
            env=host["env"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        assert done.returncode == rc, done.stderr
        assert word in done.stdout + done.stderr


@pytest.mark.parametrize("var", [{"CI": "1"}, {"DOTFILES_DOCTOR_SCOPE": "repo"}])
def test_check_skips_off_the_live_host(host, var):
    done = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(SCRIPT),
            "check",
            "--repo",
            str(host["clone"]),
        ],
        env={**host["env"], **var},
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert done.returncode == 0
    assert done.stdout.startswith("SKIP")


def _land(host, fail_update):
    shipkit = host["home"] / "shipkit"
    shipkit.write_text(f'#!/bin/sh\necho "$*" > {host["home"] / "shipkit-ran"}\n')
    shipkit.chmod(0o755)
    if fail_update:
        (host["fake"] / "fail").write_text("")
    return subprocess.run(
        ["bash", str(LAND)],
        cwd=host["clone"],
        env={**host["env"], "DOTFILES_SHIPKIT_BIN": str(shipkit)},
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )


def test_pr_land_stops_before_shipkit_when_the_binary_cannot_move(host):
    done = _land(host, fail_update=True)
    assert done.returncode == 1
    assert not (host["home"] / "shipkit-ran").exists()
    assert f"self-update {FLOOR} --yes" in done.stderr
    assert "stopped before the fast-forward" in done.stderr


def test_pr_land_moves_the_binary_then_continues_to_shipkit(host):
    done = _land(
        host, fail_update=False
    )  # land-after is absent from the fixture, so only shipkit's run is asserted
    assert _version(host) == FLOOR, done.stderr
    assert (host["home"] / "shipkit-ran").exists(), done.stderr
    assert (host["home"] / "shipkit-ran").read_text().startswith("pr land"), done.stderr


def test_mac_lockstep_target_runs_the_floor_guard_before_anything_renders_the_new_floor():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "lockstep_sync_floor", REPO / "tasks/py/lockstep_sync.py"
    )
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    steps = mod.target_plan("mac", REPO, "main", "a" * 40)["sync"]
    names = [name for name, _ in steps]
    assert names[0] == "mise-floor"
    assert names.index("mise-floor") < names.index("dotfiles")
    cmd = steps[0][1]
    assert cmd[cmd.index("--ref") + 1] == "HEAD"


def test_ensure_stops_on_a_min_version_form_it_cannot_read(host):
    (host["clone"] / "mise.toml").write_text('min_version = { hard = "2026.12.11" }\n')
    _git(host["clone"], "commit", "-q", "-am", "table form", env=host["env"])
    done = _ensure(host, ref="HEAD")
    assert done.returncode == 1
    assert "cannot parse the min_version" in done.stderr
    assert not (host["fake"] / "calls").exists()


def _lockstep():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "lockstep_sync_repair", REPO / "tasks/py/lockstep_sync.py"
    )
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_lockstep_repair_respects_a_hold_on_the_mac_target(monkeypatch, tmp_path):
    ls = _lockstep()
    calls = []

    def fake(repo, script=None):
        calls.append(repo)
        return 0, ""

    monkeypatch.setattr(ls, "run_floor_repair", fake)
    assert (
        ls.repair_floor_before_targets(["mac", "pc"], {"mac": "held"}, tmp_path) == ""
    )
    assert ls.repair_floor_before_targets(["pc", "vm"], {}, tmp_path) == ""
    assert calls == []
    assert ls.repair_floor_before_targets(["mac", "pc"], {"pc": "held"}, tmp_path) == ""
    assert len(calls) == 1


def test_lockstep_repair_failure_is_reported_with_the_cause(monkeypatch, tmp_path):
    ls = _lockstep()
    monkeypatch.setattr(
        ls,
        "run_floor_repair",
        lambda repo, script=None: (1, "A human runs: mise self-update 9.9.9 --yes"),
    )
    error = ls.repair_floor_before_targets(["mac"], {}, tmp_path)
    assert "could not be moved" in error
    assert "A human runs: mise self-update 9.9.9 --yes" in error


def test_lockstep_repair_kills_the_update_process_tree_on_cancellation(
    monkeypatch, tmp_path
):
    import signal
    import time

    ls = _lockstep()
    pidfile = tmp_path / "grandchild.pid"
    script = tmp_path / "fake_floor.py"
    script.write_text(
        "import subprocess, time\n"
        "p = subprocess.Popen(['sleep', '60'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    real_wait = ls.subprocess.Popen.wait
    state = {"first": True}

    def cancelling_wait(self, timeout=None):
        if state["first"]:
            state["first"] = False
            deadline = time.monotonic() + 10
            while (
                not (pidfile.exists() and pidfile.read_text().strip())
                and time.monotonic() < deadline
            ):
                time.sleep(0.05)
            raise SystemExit(143)  # what the runner's SIGTERM handler raises
        return real_wait(self, timeout)

    monkeypatch.setattr(ls.subprocess.Popen, "wait", cancelling_wait)
    with pytest.raises(SystemExit):
        ls.run_floor_repair(tmp_path, script=script)
    grandchild = int(pidfile.read_text())

    def running(pid):
        # A zombie still answers signal 0; ps reports it as Z, which is dead for this purpose.
        out = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        return bool(out) and not out.startswith("Z")

    deadline = time.monotonic() + 5
    while running(grandchild) and time.monotonic() < deadline:
        time.sleep(0.05)
    alive = running(grandchild)
    if alive:
        os.kill(grandchild, signal.SIGKILL)
    assert not alive, "the grandchild of the update survived the cancellation"


def test_ensure_reads_both_files_from_the_commit_the_ref_resolved_to_first(monkeypatch):
    """The ref can move between the verify and the reads; every lookup must name the first commit."""
    sys.path.insert(0, str(REPO / "tasks/py"))
    import importlib

    floor = importlib.import_module("mise_host_floor")
    seen = []

    def fake_run(cmd, cwd, timeout):
        seen.append(cmd)
        if "rev-parse" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="a1" * 20 + "\n", stderr=""
            )
        if "ls-tree" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=cmd[-1] + "\n", stderr="")
        return subprocess.CompletedProcess(
            cmd, 0, stdout='min_version = "2026.12.11"\n', stderr=""
        )

    monkeypatch.setattr(floor, "_run", fake_run)
    commit, texts = floor.texts_from_git("/repo", "origin/main")
    assert commit == "a1" * 20
    assert set(texts) == set(floor.FLOOR_FILES)
    later = [c for c in seen if "rev-parse" not in c]
    assert later
    assert all("origin/main" not in " ".join(c) for c in later)
    assert all(commit in " ".join(c) for c in later)


def test_ensure_names_the_checked_commit_in_its_log_line(host):
    done = _ensure(host)
    head = subprocess.run(
        ["git", "-C", str(host["clone"]), "rev-parse", "origin/main"],
        env=host["env"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert head[:12] in done.stdout + done.stderr


def _land_after(host):
    main = host["clone"]
    (main / "tasks/py").mkdir(parents=True, exist_ok=True)
    for name in ("mise_host_floor.py", "deps_bulk_floor.py"):
        (main / "tasks/py" / name).write_bytes((REPO / "tasks/py" / name).read_bytes())
    return subprocess.run(
        ["bash", str(REPO / "tasks/pr/land-after"), str(main)],
        cwd=main,
        env=host["env"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )


def test_land_after_stops_before_any_mise_call_when_the_binary_cannot_move(host):
    (host["fake"] / "fail").write_text("")
    done = _land_after(host)
    assert done.returncode == 1
    assert not (host["fake"] / "other-calls").exists(), "a mise-dependent step ran"
    last = done.stderr.strip().splitlines()[-1]
    assert f"self-update {FLOOR} --yes" in last
    assert "below the landed min_version" in done.stderr


def test_the_standalone_install_must_be_the_path_mise_pins_the_binary_choice():
    """Pinned by test_ensure_stops_when_the_binary_is_not_a_supported_standalone_install (PATH mise is another file)."""
    assert (
        "test_ensure_stops_when_the_binary_is_not_a_supported_standalone_install"
        in Path(__file__).read_text()
    )
