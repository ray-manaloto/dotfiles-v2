"""container:firstrun-probe: project validation, a per-run guest archive, and a private per-run scratch dir."""

from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
import sys
import tarfile

from test_container_up_preflight import REPO_ROOT

TASK = REPO_ROOT / "tasks/container/firstrun-probe"
GUEST = REPO_ROOT / "unix/home/.config/mise/assets/container/firstrun-probe-guest.sh"
ARCHIVE = "/tmp/zt-probe.Ab12Cd34"

# Records each ssh argv (one line per call), drains stdin, and answers the archive upload with a mktemp path.
FAKE_SSH = f"""#!/bin/sh
printf '%s\\n' "$*" >>"$SSH_LOG"
case "$*" in *"bash -s"*) cat >"$SSH_LOG.driver" ;; *) cat >/dev/null ;; esac
case "$*" in *mktemp*) printf '%s\\n' '{ARCHIVE}' ;; esac
"""
DRIVER = "unix/home/.config/mise/assets/container/firstrun-probe-guest.sh"


def _git(repo, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
         "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(repo), *args],
        env={**os.environ, "HK": "0"}, capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip


def _scratch_repo(tmp_path):
    """A throwaway repo: commit 1 has no unix/home; commit 2 commits a driver; the working tree then edits it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "README").write_text("x\n")
    _git(repo, "add", "README")
    _git(repo, "commit", "-q", "-m", "no home")
    driver = repo / DRIVER
    driver.parent.mkdir(parents=True)
    driver.write_text("echo committed-driver\n")
    _git(repo, "add", DRIVER)
    _git(repo, "commit", "-q", "-m", "driver")
    driver.write_text("echo dirty-driver\n")
    return repo


def _run_task(
    tmp_path, project: str, ref: str = "HEAD", cwd=REPO_ROOT, extra=None
) -> tuple[subprocess.CompletedProcess, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(FAKE_SSH)
    ssh.chmod(0o755)
    log = tmp_path / "ssh.log"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "SSH_LOG": str(log),
        "usage_project": project,
        "usage_ref": ref,
        **(extra or {}),
    }
    proc = subprocess.run(
        ["bash", str(TASK)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return proc, calls


def test_project_with_shell_metacharacters_never_reaches_ssh(tmp_path) -> None:
    for index, project in enumerate(
        (
            "ray-manaloto/x;touch /tmp/pwn",
            "ray-manaloto/x$(id)",
            "ray-manaloto/x y",
            "other-owner/x",
            "ray-manaloto/a/b",
            "ray-manaloto/-x",
        )
    ):
        case = tmp_path / str(index)
        case.mkdir()
        proc, calls = _run_task(case, project)
        assert proc.returncode != 0, project
        assert calls == [], project
        assert "expected ray-manaloto/<repo>" in proc.stderr


def test_valid_project_uses_a_per_run_archive_and_removes_it(tmp_path) -> None:
    proc, calls = _run_task(tmp_path, "ray-manaloto/cpp-core")
    assert proc.returncode == 0, proc.stderr
    assert len(calls) == 4, calls
    alloc, upload, run, cleanup = calls
    assert "docker exec proj-cpp-core" in alloc and "mktemp" in alloc
    assert "docker exec -i proj-cpp-core" in upload and ARCHIVE in upload
    assert "/tmp/zt-probe.tar" not in " ".join(calls)
    assert f"ZT_PROBE_TAR={ARCHIVE}" in run
    assert "rm -f" in cleanup and ARCHIVE in cleanup


def test_failed_archive_still_removes_the_guest_file(tmp_path) -> None:
    # The path is allocated and the cleanup armed before streaming, so a failing git archive leaves nothing.
    repo = _scratch_repo(tmp_path)
    no_home = _git(repo, "rev-parse", "HEAD~1")
    proc, calls = _run_task(tmp_path, "ray-manaloto/cpp-core", ref=no_home, cwd=repo)
    assert proc.returncode != 0
    assert calls and "rm -f" in calls[-1] and ARCHIVE in calls[-1], calls
    assert not any("ZT_PROBE_TAR" in call for call in calls)


def test_unknown_ref_stops_before_any_ssh(tmp_path) -> None:
    proc, calls = _run_task(tmp_path, "ray-manaloto/cpp-core", ref="no-such-ref")
    assert proc.returncode != 0
    assert calls == []


def test_driver_comes_from_a_committed_revision_and_is_reported(tmp_path) -> None:
    # Red and green runs use one committed driver, never the working tree, and say which revisions ran.
    repo = _scratch_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    proc, _ = _run_task(tmp_path, "ray-manaloto/cpp-core", cwd=repo)
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "ssh.log.driver").read_text() == "echo committed-driver\n"
    assert f"driver={head} config={head}" in proc.stdout


def test_driver_is_always_this_checkouts_head_never_a_chosen_commit(tmp_path) -> None:
    # The probe executes code in the live guest, so the driver is not selectable: an older or
    # arbitrary commit passed the old way is ignored, and HEAD's committed driver runs.
    repo = _scratch_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    older = _git(repo, "rev-parse", "HEAD~1")
    proc, _ = _run_task(
        tmp_path, "ray-manaloto/cpp-core", cwd=repo, extra={"usage_driver": older}
    )
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "ssh.log.driver").read_text() == "echo committed-driver\n"
    assert f"driver={head}" in proc.stdout


def test_ref_outside_this_checkouts_history_is_refused_before_ssh(tmp_path) -> None:
    # --ref picks config whose tasks run in the live guest: only commits already in HEAD's history.
    repo = _scratch_repo(tmp_path)
    side = _git(repo, "commit-tree", "HEAD^{tree}", "-m", "unrelated")
    proc, calls = _run_task(tmp_path, "ray-manaloto/cpp-core", ref=side, cwd=repo)
    assert proc.returncode != 0
    assert calls == []
    assert "not in the history of HEAD" in proc.stderr


def _run_guest(tmp_path, keep: bool) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ["PATH"],
        "TMPDIR": str(tmp_path),
        "ZT_PROBE_TAR": str(tmp_path / "missing.tar"),
    }
    if keep:
        env["ZT_PROBE_KEEP"] = "1"
    return subprocess.run(
        ["bash", str(GUEST)], env=env, capture_output=True, text=True, timeout=60
    )


def _scratch_dirs(tmp_path) -> list:
    return [p for p in tmp_path.iterdir() if p.name.startswith("zt-probe-scratch.")]


def test_guest_scratch_is_private_unique_and_removed_on_exit(tmp_path) -> None:
    proc = _run_guest(tmp_path, keep=False)
    # The archive is missing, so the probe stops at the tar step, and still removes its scratch dir.
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert _scratch_dirs(tmp_path) == []


FAKE_SCRIPT = """#!/bin/sh
# util-linux `script -q [-e] -c CMD FILE`: run CMD with $SHELL -c, as the real one does. Like the real one,
# it returns the child's status only with -e/--return; otherwise it returns 0.
ret=0
while [ $# -gt 0 ]; do
    case $1 in -c) shift; cmd=$1 ;; -e | --return) ret=1 ;; esac
    shift
done
"$SHELL" -c "$cmd"
rc=$?
[ "$ret" = 1 ] && exit "$rc"
exit 0
"""
# coreutils `timeout N CMD...`: cap short capture timeouts (<= 10s) to 1s so fakes need no wait while
# preserving large setup timeouts (120s/150s) and avoiding bash `set -m` pipeline EPERM/marker races.
FAKE_TIMEOUT_PY = """\
import contextlib, os, signal, subprocess, sys

raw = float(sys.argv[1].rstrip("s"))
limit = min(raw, 1.0) if raw <= 10 else raw
proc = subprocess.Popen(sys.argv[2:], start_new_session=True)
try:
    rc = proc.wait(timeout=limit)
except subprocess.TimeoutExpired:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    sys.exit(124)
sys.exit(128 - rc if rc < 0 else rc)
"""
FAKE_CLAUDE = (
    "#!/bin/sh\n"
    'printf \'%s\\n\' "$HOME" >"$HOME/seen.txt"\n'
    'pwd -P >"$HOME/cwd.txt"\n'
    # What a real claude would read from its working directory: project settings and hooks.
    '[ -e .claude/settings.json ] && cat .claude/settings.json >"$HOME/loaded.txt"\n'
    'echo "Claude Code"\n'
)


def _tool(path, body: str) -> None:
    path.write_text(body)
    path.chmod(0o755)


def _fake_mise(tools, body: str | None) -> str:
    """Path of the mise the probe runs: `false` (apply and trust fail) unless a fake body is given."""
    if body is None:
        return "false"
    _tool(tools / "mise", body)
    return str(tools / "mise")


def _install_fake_timeout(tools) -> None:
    timeout_py = tools / "timeout.py"
    timeout_py.write_text(FAKE_TIMEOUT_PY)
    _tool(
        tools / "timeout",
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I {shlex.quote(str(timeout_py))} "$@"\n',
    )


def _run_launch(
    tmp_path, claude_body: str = FAKE_CLAUDE, mise_body: str | None = None, native=False
):
    """Run the guest helper with fake script/timeout/claude and a spaced TMPDIR; return (proc, scratch dir)."""
    spaced = tmp_path / "tmp dir; x"
    spaced.mkdir()
    tools = tmp_path / "bin"
    tools.mkdir()
    _tool(tools / "script", FAKE_SCRIPT)
    _install_fake_timeout(tools)
    _tool(
        tools / "sleep", "#!/bin/sh\nexit 0\n"
    )  # the stdin feeder; fakes need no wait
    claude_dir = tmp_path / "claude bin"
    claude_dir.mkdir()
    _tool(claude_dir / "claude", claude_body)
    # Stands in for the guest's real checkout, with project settings and a hook the probe must never load.
    project = tmp_path / "project dir"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude/settings.json").write_text(
        '{"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "REAL-CHECKOUT-HOOK"}]}]}}'
    )
    archive = tmp_path / "home.tar"
    with tarfile.open(archive, "w") as tar:
        info = tarfile.TarInfo("home/")
        info.type = tarfile.DIRTYPE
        tar.addfile(info)
    env = {
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "TMPDIR": str(spaced),
        "ZT_PROBE_TAR": str(archive),
        "ZT_PROBE_KEEP": "1",
        "ZT_PROBE_PROJECT": str(
            project
        ),  # the retired override: must not steer the probe to a checkout
        "ZT_PROBE_MISE": _fake_mise(tools, mise_body),
        "ZT_PROBE_CLAUDE_BIN": str(claude_dir / "claude"),
        "ZT_PROBE_SCREEN_SECS": "0",
    }
    if native:
        del env["ZT_PROBE_CLAUDE_BIN"]
        env["HOME"] = str(tmp_path)
        # Keep the old absolute-path version search inside the fixture, too.
        _tool(tools / "find", '#!/bin/sh\necho "$HOME/.local/share/claude/versions/2"')
    proc = subprocess.run(
        ["bash", str(GUEST)], env=env, capture_output=True, text=True, timeout=60
    )
    scratch = _scratch_dirs(spaced)
    assert len(scratch) == 1, proc.stdout + proc.stderr
    return proc, scratch[0]


def test_launch_survives_a_scratch_path_with_spaces(tmp_path) -> None:
    # The scratch and binary paths reach `script -c` as data, never as shell words.
    proc, scratch = _run_launch(tmp_path)
    seen = scratch / "seen.txt"
    assert seen.read_text().strip() == str(scratch), proc.stdout
    for n in (1, 2):
        assert "Claude Code" in (scratch / f"screen{n}.txt").read_text()
    assert "interstitial present" not in proc.stdout


def test_launch_runs_in_a_disposable_fixture_not_the_real_checkout(tmp_path) -> None:
    # Trust and every launch run in a fresh fixture inside the scratch dir; the real checkout's
    # .claude settings and hooks are never in claude's working directory.
    proc, scratch = _run_launch(tmp_path)
    fixture = (scratch / "project").resolve()
    assert (scratch / "cwd.txt").read_text().strip() == str(fixture), proc.stdout
    assert not (scratch / "loaded.txt").exists(), (scratch / "loaded.txt").read_text()
    assert "REAL-CHECKOUT-HOOK" not in proc.stdout


def test_prompt_after_line_24_is_still_caught(tmp_path) -> None:
    # The verdict reads the whole capture; only the printed excerpt is truncated.
    body = '#!/bin/sh\necho "Claude Code"\ni=0\nwhile [ $i -lt 40 ]; do echo "line $i"; i=$((i+1)); done\necho "Do you trust this folder?"\n'
    proc, _ = _run_launch(tmp_path, body)
    assert "launch 1: interstitial present" in proc.stdout, proc.stdout
    assert "VERDICT=RED" in proc.stdout


def test_launcher_crash_after_the_banner_is_red(tmp_path) -> None:
    # `script -e` returns claude's status; a crash after the banner is RED, the capture timeout (124) is not.
    proc, _ = _run_launch(tmp_path, '#!/bin/sh\necho "Claude Code"\nexit 3\n')
    assert "launch 1: exited 3" in proc.stdout, proc.stdout
    assert "VERDICT=RED" in proc.stdout


def test_capture_timeout_is_not_a_crash(tmp_path) -> None:
    # A healthy claude never exits; the capture's timeout ends it (124), which is no crash. This claude
    # hangs and would exit 7 later, so the test fails if the timeout wrapper were removed.
    hang = '#!/bin/sh\necho "Claude Code"\n/bin/sleep 30\nexit 7\n'
    proc, scratch = _run_launch(tmp_path, hang)
    for n in (1, 2):
        assert (scratch / f"screen{n}.txt.rc").read_text().strip() == "124", proc.stdout
    assert "exited" not in proc.stdout, proc.stdout


def test_prompt_past_column_150_is_still_caught(tmp_path) -> None:
    pad = "x" * 200
    body = f'#!/bin/sh\necho "Claude Code {pad} Do you trust this folder?"\n'
    proc, _ = _run_launch(tmp_path, body)
    assert "launch 1: interstitial present" in proc.stdout, proc.stdout


def test_guest_scratch_kept_on_request_is_owner_only(tmp_path) -> None:
    first = _run_guest(tmp_path, keep=True)
    second = _run_guest(tmp_path, keep=True)
    assert first.returncode == second.returncode == 3
    dirs = _scratch_dirs(tmp_path)
    assert len(dirs) == 2
    for path in dirs:
        assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_fixture_is_an_owner_repo_host_trust_will_trust(tmp_path) -> None:
    # host:trust grants Claude folder trust only to repos whose origin is an owner GitHub repo; a bare
    # `git init` fixture would never be trusted and every real launch would stop at the trust prompt.
    _, scratch = _run_launch(tmp_path)
    url = subprocess.run(
        ["git", "-C", str(scratch / "project"), "remote", "get-url", "origin"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    # The same owner_re host:trust uses, read from its source so the two cannot drift apart.
    trust = (REPO_ROOT / "unix/home/.config/mise/tasks/host/trust").read_text()
    found = re.search(r"^owner_re='([^']+)'$", trust, re.M)
    assert found, "owner_re not found in host:trust"
    owner_re = found.group(1)
    assert re.match(owner_re, url), (owner_re, url)


# Stands in for mise: `dot apply` succeeds; `run host:trust` writes Claude folder trust for its cwd, keyed
# by the real path, the way host:trust does for an owner repo under a trust root.
TRUSTING_MISE = (
    "#!/bin/sh\n"
    'case "$*" in *host:trust*)\n'
    '  printf \'{"hasCompletedOnboarding":true,"projects":{"%s":{"hasTrustDialogAccepted":true}}}\' '
    '"$(pwd -P)" >"$CLAUDE_CONFIG_DIR/.claude.json" ;;\n'
    "esac\n"
    "exit 0\n"
)


def test_trusted_fixture_with_clean_launches_is_green(tmp_path) -> None:
    # The positive path: a fixture trusted under its real path, two clean launches, no interstitial.
    proc, _ = _run_launch(tmp_path, mise_body=TRUSTING_MISE)
    assert "not trusted" not in proc.stdout, proc.stdout
    assert "VERDICT=GREEN" in proc.stdout, proc.stdout
    assert proc.returncode == 0


def test_launch_follows_active_native_version(tmp_path) -> None:
    versions = tmp_path / ".local/share/claude/versions"
    versions.mkdir(parents=True)
    _tool(versions / "1", FAKE_CLAUDE)
    _tool(versions / "2", "#!/bin/sh\necho wrong-version\n")
    launcher = tmp_path / ".local/bin/claude"
    launcher.parent.mkdir()
    launcher.symlink_to(versions / "1")
    proc, _ = _run_launch(tmp_path, mise_body=TRUSTING_MISE, native=True)
    assert proc.returncode == 0, proc.stdout
    assert "wrong-version" not in proc.stdout


def test_untrusted_fixture_fails_fast_with_its_cause(tmp_path) -> None:
    # The fake mise writes no trust, so the probe must name the missing fixture trust, not only the screen.
    proc, _ = _run_launch(tmp_path)
    assert "project fixture not trusted after host:trust" in proc.stdout, proc.stdout
    assert "VERDICT=RED" in proc.stdout


def test_fake_timeout_under_pipeline_never_leaks_143_or_orphans(tmp_path) -> None:
    """Under a pipeline + load, fake timeout must exit 124 on short waits and preserve large setup budgets."""
    spaced = tmp_path / "tmp dir; x"
    spaced.mkdir()
    tools = tmp_path / "bin"
    tools.mkdir()
    _install_fake_timeout(tools)
    env = {
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "TMPDIR": str(spaced),
    }
    timed = subprocess.run(
        ["bash", "-c", '(sleep 0) | timeout 3 sh -c "sleep 30"'],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert timed.returncode == 124, timed.stderr
    fast = subprocess.run(
        ["bash", "-c", '(sleep 0) | timeout 3 sh -c "exit 3"'],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert fast.returncode == 3, fast.stderr
    setup = subprocess.run(
        ["bash", "-c", '(sleep 0) | timeout 150 sh -c "sleep 1.2; exit 0"'],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert setup.returncode == 0, setup.stderr
    assert list(spaced.glob("timed-out.*")) == []
