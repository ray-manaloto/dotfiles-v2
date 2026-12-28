"""pc:sync / vm:sync guards, the flock helper, and the scoped bootstrap contract."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from proc_group import run_in_group

ROOT = Path(__file__).resolve().parents[1]
MISE = ROOT / "unix/home/.config/mise"
FLOCK_EXEC = MISE / "lib/flock_exec.py"
PC_SYNC = ROOT / "tasks/pc/sync"
VM_SYNC = ROOT / "tasks/vm/sync"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


_REPO_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "DOTFILES_DOCTOR_SCOPE",
)
CLEAN_ENV = {k: v for k, v in os.environ.items() if k not in _REPO_VARS}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        text=True,
        capture_output=True,
        env={**CLEAN_ENV, **GIT_ENV},
    ).stdout.strip()


def commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name)
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", name)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """$HOME/dev/dotfiles-v2 cloned from a bare origin whose main has two commits."""
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    commit(seed, "one")
    bare = tmp_path / "origin.git"
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(seed), str(bare)],
        check=True,
        env={**CLEAN_ENV, **GIT_ENV},
    )
    git(seed, "remote", "add", "origin", str(bare))
    dest = tmp_path / "dev/dotfiles-v2"
    dest.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "clone", "-q", str(bare), str(dest)],
        check=True,
        env={**CLEAN_ENV, **GIT_ENV},
    )
    commit(seed, "two")
    git(seed, "push", "-q", "origin", "main")
    return dest


def stubs(tmp_path: Path, **bodies: str) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name, body in bodies.items():
        stub = bindir / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)
    return bindir


def run_payload(
    script: str, tmp_path: Path, bindir: Path, **env: str
) -> subprocess.CompletedProcess:
    # Payloads run fake tools (a fake git execs REAL_GIT): their own session keeps any loop or straggler from
    # outliving the test, and the timeout bounds a payload that never returns.
    return run_in_group(
        ["bash", "-euo", "pipefail"],
        input=script,
        env={
            **CLEAN_ENV,
            **GIT_ENV,
            "HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "PATH": f"{bindir}:{os.environ['PATH']}",
            **env,
        },
    )


def guard_payload(task: Path, tag: str) -> str:
    """The remote script up to its guards and the git move; exit 0 means every guard passed.

    Later lines call the machine's own mise and brew by absolute path, which no stub on PATH can catch (#1381).
    """
    body = task.read_text().split(f"<<'{tag}'\n", 1)[1]
    guards, marker, _ = body.partition("# mise-floor-guard:begin\n")
    assert marker, f"{task} lost the marker that ends its guards"
    return guards


def pc_payload() -> str:
    return guard_payload(PC_SYNC, "REMOTE")


def vm_payload() -> str:
    return guard_payload(VM_SYNC, "GUEST")


# --- flock_exec -------------------------------------------------------------------------------


def flock_run(tmp_path: Path, *args: str, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(FLOCK_EXEC), *args],
        text=True,
        capture_output=True,
        env={**CLEAN_ENV, "XDG_STATE_HOME": str(tmp_path / "state")},
        **kw,
    )


def test_flock_exec_runs_command_and_passes_status(tmp_path: Path) -> None:
    ok = flock_run(tmp_path, "t", "--", "sh", "-c", "echo ran; exit 7")
    assert ok.returncode == 7 and ok.stdout.strip() == "ran"


def test_flock_exec_busy_returns_75_while_holder_runs(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    # The holder signals readiness only after exec, i.e. once it runs under the held lock.
    holder = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            str(FLOCK_EXEC),
            "t",
            "--",
            "sh",
            "-c",
            'touch "$1"; exec sleep 30',
            "sh",
            str(ready),
        ],
        env={**CLEAN_ENV, "XDG_STATE_HOME": str(tmp_path / "state")},
    )
    try:
        for _ in range(200):
            if ready.exists():
                break
            subprocess.run(["sleep", "0.05"], check=True)
        assert ready.exists()
        busy = flock_run(tmp_path, "t", "--", "true")
        assert busy.returncode == 75 and "busy" in busy.stderr
    finally:
        holder.kill()
        holder.wait()
    # A killed holder frees the lock (SIGKILL included).
    assert flock_run(tmp_path, "t", "--", "true").returncode == 0


@pytest.mark.parametrize("wait", ["nan", "inf", "-1"])
def test_flock_exec_rejects_non_finite_or_negative_wait(
    tmp_path: Path, wait: str
) -> None:
    assert flock_run(tmp_path, "--wait", wait, "t", "--", "true").returncode == 2


def test_flock_exec_rejects_bad_invocation(tmp_path: Path) -> None:
    assert flock_run(tmp_path, "bad/name", "--", "true").returncode == 2
    assert flock_run(tmp_path, "t").returncode == 2


# --- pc:sync ----------------------------------------------------------------------------------


def test_pc_sync_offline_target_is_rc4(tmp_path: Path) -> None:
    bindir = stubs(tmp_path, ssh="exit 255")
    result = subprocess.run(
        ["bash", str(PC_SYNC)],
        text=True,
        capture_output=True,
        env={**CLEAN_ENV, "PATH": f"{bindir}:{os.environ['PATH']}"},
    )
    assert result.returncode == 4 and "offline" in result.stderr


def test_pc_sync_remote_command_failure_is_not_misread_as_offline(
    tmp_path: Path,
) -> None:
    # Probe (`ssh ... true`) succeeds; the real remote command exits 255 on its own.
    bindir = stubs(
        tmp_path,
        ssh='[ "$(printf %s "$*" | grep -c " true")" -ge 1 ] && exit 0; exit 255',
    )
    result = subprocess.run(
        ["bash", str(PC_SYNC)],
        text=True,
        capture_output=True,
        env={**CLEAN_ENV, "PATH": f"{bindir}:{os.environ['PATH']}"},
    )
    assert result.returncode == 255


def test_pc_sync_refuses_dirty_tree(tmp_path: Path, checkout: Path) -> None:
    (checkout / "one").write_text("dirty")
    bindir = stubs(tmp_path, flock="exit 0")
    result = run_payload(pc_payload(), tmp_path, bindir)
    assert result.returncode == 3 and "uncommitted" in result.stderr


def test_pc_sync_refuses_to_move_backwards_or_sideways(
    tmp_path: Path, checkout: Path
) -> None:
    head = commit(checkout, "local-only")
    bindir = stubs(tmp_path, flock="exit 0")
    result = run_payload(pc_payload(), tmp_path, bindir)
    assert result.returncode == 3 and "not an ancestor" in result.stderr
    assert git(checkout, "rev-parse", "HEAD") == head


def test_pc_sync_fast_forwards_when_behind(tmp_path: Path, checkout: Path) -> None:
    before = git(checkout, "rev-parse", "HEAD")
    bindir = stubs(tmp_path, flock="exit 0")
    result = run_payload(pc_payload(), tmp_path, bindir)
    assert result.returncode == 0, result.stderr
    assert git(checkout, "rev-parse", "HEAD") != before
    assert git(checkout, "rev-parse", "HEAD") == git(
        checkout, "rev-parse", "origin/main"
    )


def test_pc_sync_busy_lock_is_rc75(tmp_path: Path, checkout: Path) -> None:
    bindir = stubs(tmp_path, flock="exit 1")
    result = run_payload(pc_payload(), tmp_path, bindir)
    assert result.returncode == 75 and "another sync holds" in result.stderr


# --- vm:sync guest guard ----------------------------------------------------------------------


def vm_run(
    tmp_path: Path, checkout: Path, ref: str = "main", rewind: str = "false"
) -> subprocess.CompletedProcess:
    bindir = stubs(tmp_path)
    return run_payload(
        vm_payload(),
        tmp_path,
        bindir,
        REF=ref,
        REPO_URL="unused",
        ALLOW_REWIND=rewind,
    )


def test_vm_sync_refuses_dirty_tree(tmp_path: Path, checkout: Path) -> None:
    (checkout / "one").write_text("dirty")
    result = vm_run(tmp_path, checkout)
    assert result.returncode == 3 and "uncommitted" in result.stderr


def test_vm_sync_refuses_rewind_unless_allowed(tmp_path: Path, checkout: Path) -> None:
    git(checkout, "checkout", "-q", "-b", "feature")
    head = commit(checkout, "unlanded")
    refused = vm_run(tmp_path, checkout)
    assert refused.returncode == 3 and "not contained" in refused.stderr
    assert git(checkout, "rev-parse", "HEAD") == head
    allowed = vm_run(tmp_path, checkout, rewind="true")
    assert allowed.returncode == 0, allowed.stderr
    assert git(checkout, "rev-parse", "HEAD") == git(
        checkout, "rev-parse", "origin/main"
    )


def test_vm_sync_refuses_older_ref_even_when_head_is_landed(
    tmp_path: Path, checkout: Path
) -> None:
    # HEAD is landed (on origin/main), but ref `stale` is older and does not contain it.
    stale = git(checkout, "rev-parse", "HEAD~0")
    git(checkout, "fetch", "-q", "origin", "main")
    git(checkout, "merge", "-q", "--ff-only", "origin/main")
    head = git(checkout, "rev-parse", "HEAD")
    assert head != stale
    git(checkout, "push", "-q", "origin", f"{stale}:refs/heads/stale")
    result = vm_run(tmp_path, checkout, ref="stale")
    assert result.returncode == 3 and "not contained" in result.stderr
    assert git(checkout, "rev-parse", "HEAD") == head


def test_vm_sync_allows_forward_move(tmp_path: Path, checkout: Path) -> None:
    result = vm_run(tmp_path, checkout, ref="main")
    assert result.returncode == 0, result.stderr
    assert git(checkout, "rev-parse", "HEAD") == git(
        checkout, "rev-parse", "origin/main"
    )


@pytest.mark.parametrize("case", ["admin", "group", "secure", "check", "ineffective"])
def test_installer_protects_directory_before_running_mise(tmp_path: Path, case: str):
    # Model BSD stat and an already-current mise in a disposable tree. A uid 501
    # directory can be replaced by its owner even when its mode looks read-only.
    directory = tmp_path / "local/bin"
    directory.mkdir(parents=True)
    binary = directory / "mise"
    binary.write_text('#!/bin/sh\necho ran >> "$HOME/events"\necho 2026.11.14\n')
    for path in (binary, directory, directory.parent):
        path.chmod(0o555)
    installer = (MISE / "tasks/host/mise-install").read_text()
    stubs = """
stat() {
    [ "$1" = -f ] || return 1
    if [ "$3" = "$HOME/local/bin" ] && [ ! -e "$HOME/events" ]; then
        case "$CASE" in
            group) echo 0:775; return ;;
            secure) ;;
            *) echo 501:555; return ;;
        esac
    fi
    echo 0:755
}
sudo() {
    [ "$*" = "-H install -d -o 0 -g 0 -m 0755 $HOME/local/bin" ] || exit 2
    if [ "$CASE" != ineffective ]; then echo repaired >> "$HOME/events"; fi
}
curl() { exit 2; }
"""
    try:
        result = subprocess.run(
            ["bash", "-s", "--", "--check-path" if case == "check" else "2026.11.14"],
            input=stubs + installer.replace("/usr/local", str(directory.parent)),
            env={"HOME": str(tmp_path), "PATH": os.defpath, "CASE": case},
            text=True,
            capture_output=True,
        )
    finally:
        directory.parent.chmod(0o755)
        directory.chmod(0o755)
    events = tmp_path / "events"
    if case in {"check", "ineffective"}:
        assert result.returncode == 1 and not events.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert events.read_text().splitlines() == (
            ["ran"] if case == "secure" else ["repaired", "ran"]
        )


@pytest.mark.parametrize("name", ["", "dotfiles-v2-macos-27"])
def test_hub_clients_reach_only_the_selected_vm(tmp_path: Path, name: str) -> None:
    # Execute the real guest writes in a scratch home. No other VM may receive the input.
    bindir = stubs(
        tmp_path,
        uname="echo Darwin",
        ssh="""
case "$*" in
    *"tailscale status"*) echo hub.invalid ;;
    *"server-token"*) echo fixture"-av" ;;
    *"agent-token"*) echo fixture"-board" ;;
    *) exit 2 ;;
esac""",
        tart="""
test "$1" = exec || exit 2
shift
if [ "$1" = -i ]; then shift; fi
test "$1" = "$EXPECTED_VM" || exit 3
shift
exec "$@"
""",
    )
    result = subprocess.run(
        ["bash", ROOT / "tasks/hub/sync-clients"],
        env={
            "HOME": str(tmp_path),
            "PATH": f"{bindir}:{os.defpath}",
            "usage_target": "vm",
            "usage_vm_name": name,
            "EXPECTED_VM": name or "dotfiles-v2-macos",
        },
        text=True,
        capture_output=True,
        check=True,
    )
    config = tmp_path / ".config"
    assert "export AGENTSVIEW_NO_DAEMON=1" in (config / "agentsview/env.sh").read_text()
    assert (config / "board/env.sh").is_file()
    for path, value in [
        ("agentsview/server-token", "fixture" + "-av"),
        ("board/agent-token", "fixture" + "-board"),
    ]:
        assert (config / path).read_text().strip() == value
        assert (config / path).stat().st_mode & 0o077 == 0
        assert value not in result.stdout + result.stderr


# --- scoped bootstrap contract ----------------------------------------------------------------


@pytest.mark.parametrize("task", [PC_SYNC, VM_SYNC])
def test_sync_bootstrap_is_scoped_away_from_services_and_firewall(task: Path) -> None:
    text = task.read_text()
    assert "--only dotfiles,tools,task" in text
    assert "--force-dotfiles" in text


def test_pc_sync_bounds_ssh_connect() -> None:
    assert "ConnectTimeout=10" in PC_SYNC.read_text()


def test_reviewer_plugins_task_propagates_failure() -> None:
    text = (MISE / "tasks/bootstrap/reviewer-plugins").read_text()
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert "exec python3 -I -B" in code
    assert "|| echo" not in code


def test_skills_task_does_not_poll_plugin_lists() -> None:
    assert "plugin list" not in (MISE / "tasks/bootstrap/skills").read_text()


FAILING_STATUS_GIT = """
for a in "$@"; do
  [ "$a" = status ] && { echo "boom" >&2; exit 128; }
done
exec "$REAL_GIT" "$@"
"""


@pytest.mark.parametrize("which", ["pc", "vm"])
def test_failed_git_status_is_not_read_as_a_clean_tree(
    tmp_path: Path, checkout: Path, which: str
) -> None:
    import shutil

    real = shutil.which("git")
    assert real
    bindir = stubs(tmp_path, git=FAILING_STATUS_GIT, flock="exit 0")
    if which == "pc":
        result = run_payload(pc_payload(), tmp_path, bindir, REAL_GIT=real)
    else:
        result = run_payload(
            vm_payload().replace('export PATH="', f'export PATH="{bindir}:', 1),
            tmp_path,
            bindir,
            REAL_GIT=real,
            REF="main",
            REPO_URL="u",
            ALLOW_REWIND="false",
        )
    assert result.returncode not in (0, 3, 75)
    assert git(checkout, "rev-parse", "HEAD") != git(
        checkout, "rev-parse", "origin/main"
    )


def test_flock_exec_short_wait_does_not_overshoot_deadline(tmp_path: Path) -> None:
    import time

    ready = tmp_path / "ready"
    # The marker is created by the command that runs under the held lock, so the lock is held.
    holder = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            str(FLOCK_EXEC),
            "t",
            "--",
            "sh",
            "-c",
            'touch "$1"; exec sleep 30',
            "sh",
            str(ready),
        ],
        env={**CLEAN_ENV, "XDG_STATE_HOME": str(tmp_path / "state")},
    )
    try:
        for _ in range(200):
            if ready.exists():
                break
            time.sleep(0.05)
        assert ready.exists()
        start = time.monotonic()
        busy = flock_run(tmp_path, "--wait", "0.05", "t", "--", "true")
        assert busy.returncode == 75
        assert time.monotonic() - start < 0.19 + 1.0
    finally:
        holder.kill()
        holder.wait()


def test_pc_sync_never_overwrites_an_ignored_local_file(
    tmp_path: Path, checkout: Path
) -> None:
    # origin/main adds "two"; an ignored host-local file already occupies that path.
    (checkout / ".git/info/exclude").write_text("two\n")
    (checkout / "two").write_text("local")
    before = git(checkout, "rev-parse", "HEAD")
    bindir = stubs(tmp_path, flock="exit 0")
    result = run_payload(pc_payload(), tmp_path, bindir)
    assert result.returncode not in (0, 75)
    assert (checkout / "two").read_text() == "local"
    assert git(checkout, "rev-parse", "HEAD") == before


@pytest.mark.parametrize("which", ["pc", "vm"])
def test_untracked_file_is_drift_and_refused_before_bootstrap(
    tmp_path: Path, checkout: Path, which: str
) -> None:
    (checkout / "scratch.txt").write_text("not committed")
    if which == "pc":
        result = run_payload(pc_payload(), tmp_path, stubs(tmp_path, flock="exit 0"))
    else:
        result = vm_run(tmp_path, checkout)
    assert result.returncode == 3 and "uncommitted" in result.stderr, result.stderr


@pytest.mark.parametrize("which", ["pc", "vm"])
def test_git_ignored_file_is_not_drift(
    tmp_path: Path, checkout: Path, which: str
) -> None:
    (checkout / ".git/info/exclude").write_text("ignored.txt\n")
    (checkout / "ignored.txt").write_text("host-local")
    if which == "pc":
        result = run_payload(pc_payload(), tmp_path, stubs(tmp_path, flock="exit 0"))
    else:
        result = vm_run(tmp_path, checkout)
    assert result.returncode == 0, result.stderr


def test_flock_lock_ends_with_command_not_a_backgrounded_grandchild(
    tmp_path: Path,
) -> None:
    first = flock_run(
        tmp_path,
        "t",
        "--",
        "sh",
        "-c",
        "sleep 30 >/dev/null 2>&1 </dev/null & echo $!",
    )
    grandchild = int(first.stdout.strip())
    try:
        assert first.returncode == 0
        os.kill(grandchild, 0)  # the grandchild really outlives COMMAND
        second = flock_run(tmp_path, "t", "--", "true")
        assert second.returncode == 0, second.stderr
    finally:
        os.kill(grandchild, 9)


def test_flock_exec_reports_a_signal_death_like_a_shell(tmp_path: Path) -> None:
    result = flock_run(tmp_path, "t", "--", "sh", "-c", "kill -TERM $$")
    assert result.returncode == 128 + 15


def test_flock_exec_forwards_sigterm_to_command_and_keeps_the_lock_until_it_ends(
    tmp_path: Path,
) -> None:
    import signal
    import time

    ready = tmp_path / "ready"
    helper = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            str(FLOCK_EXEC),
            "t",
            "--",
            "sh",
            "-c",
            f"touch {ready}; exec sleep 30",
        ],
        env={**CLEAN_ENV, "XDG_STATE_HOME": str(tmp_path / "state")},
    )
    try:
        for _ in range(100):
            if ready.exists():
                break
            time.sleep(0.05)
        assert ready.exists()
        helper.send_signal(signal.SIGTERM)
        assert helper.wait(timeout=10) == 128 + 15
    finally:
        if helper.poll() is None:
            helper.kill()


def test_vm_sync_keeps_unchecked_out_local_branch_commits(
    tmp_path: Path, checkout: Path
) -> None:
    base = git(checkout, "rev-parse", "HEAD").strip()
    kept = commit(checkout, "local-only-on-main")
    git(
        checkout, "checkout", "-q", "-b", "feature", base
    )  # HEAD is an ancestor of origin/main
    refused = vm_run(tmp_path, checkout)
    assert refused.returncode == 3 and "local main" in refused.stderr, refused.stderr
    assert git(checkout, "rev-parse", "main").strip() == kept
    allowed = vm_run(tmp_path, checkout, rewind="true")
    assert allowed.returncode == 0, allowed.stderr


@pytest.mark.parametrize("mode", ["feature", "detached"])
def test_pc_sync_only_advances_main(tmp_path: Path, checkout: Path, mode: str) -> None:
    if mode == "feature":
        git(checkout, "checkout", "-q", "-b", "feature")
    else:
        git(checkout, "checkout", "-q", "--detach")
    result = run_payload(pc_payload(), tmp_path, stubs(tmp_path, flock="exit 0"))
    assert result.returncode == 3 and "not main" in result.stderr, result.stderr
