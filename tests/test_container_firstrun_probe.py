"""container:firstrun-probe: project validation, a per-run guest archive, and a private per-run scratch dir."""

from __future__ import annotations

import os
import stat
import subprocess
import tarfile

from test_container_up_preflight import REPO_ROOT

TASK = REPO_ROOT / "tasks/container/firstrun-probe"
GUEST = REPO_ROOT / "unix/home/.config/mise/assets/container/firstrun-probe-guest.sh"
ARCHIVE = "/tmp/zt-probe.Ab12Cd34"

# Records each ssh argv (one line per call), drains stdin, and answers the archive upload with a mktemp path.
FAKE_SSH = f"""#!/bin/sh
printf '%s\\n' "$*" >>"$SSH_LOG"
cat >/dev/null
case "$*" in *mktemp*) printf '%s\\n' '{ARCHIVE}' ;; esac
"""


def _run_task(tmp_path, project: str) -> tuple[subprocess.CompletedProcess, list[str]]:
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
        "usage_ref": "HEAD",
    }
    proc = subprocess.run(
        ["bash", str(TASK)],
        cwd=REPO_ROOT,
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
    assert len(calls) == 3, calls
    upload, run, cleanup = calls
    assert "docker exec -i proj-cpp-core" in upload
    assert "mktemp" in upload
    assert "/tmp/zt-probe.tar" not in " ".join(calls)
    assert f"ZT_PROBE_TAR={ARCHIVE}" in run
    assert "rm -f" in cleanup and ARCHIVE in cleanup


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
# util-linux `script -q -c CMD FILE`: run CMD with $SHELL -c, as the real one does.
while [ $# -gt 0 ]; do
    case $1 in -c) shift; cmd=$1 ;; esac
    shift
done
exec "$SHELL" -c "$cmd"
"""
FAKE_TIMEOUT = '#!/bin/sh\nshift\nexec "$@"\n'
FAKE_CLAUDE = (
    '#!/bin/sh\nprintf \'%s\\n\' "$HOME" >"$HOME/seen.txt"\necho "Claude Code"\n'
)


def _tool(path, body: str) -> None:
    path.write_text(body)
    path.chmod(0o755)


def test_launch_survives_a_scratch_path_with_spaces(tmp_path) -> None:
    # The scratch and binary paths reach `script -c` as data, never as shell words.
    spaced = tmp_path / "tmp dir; x"
    spaced.mkdir()
    tools = tmp_path / "bin"
    tools.mkdir()
    _tool(tools / "script", FAKE_SCRIPT)
    _tool(tools / "timeout", FAKE_TIMEOUT)
    claude_dir = tmp_path / "claude bin"
    claude_dir.mkdir()
    _tool(claude_dir / "claude", FAKE_CLAUDE)
    project = tmp_path / "project dir"
    project.mkdir()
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
        "ZT_PROBE_PROJECT": str(project),
        "ZT_PROBE_MISE": "false",
        "ZT_PROBE_CLAUDE_BIN": str(claude_dir / "claude"),
        "ZT_PROBE_SCREEN_SECS": "0",
    }
    proc = subprocess.run(
        ["bash", str(GUEST)], env=env, capture_output=True, text=True, timeout=60
    )
    scratch = _scratch_dirs(spaced)
    assert len(scratch) == 1, proc.stdout + proc.stderr
    seen = scratch[0] / "seen.txt"
    assert seen.read_text().strip() == str(scratch[0]), proc.stdout
    for n in (1, 2):
        assert "Claude Code" in (scratch[0] / f"screen{n}.txt").read_text()


def test_guest_scratch_kept_on_request_is_owner_only(tmp_path) -> None:
    first = _run_guest(tmp_path, keep=True)
    second = _run_guest(tmp_path, keep=True)
    assert first.returncode == second.returncode == 3
    dirs = _scratch_dirs(tmp_path)
    assert len(dirs) == 2
    for path in dirs:
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
