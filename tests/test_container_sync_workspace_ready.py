"""The in-container script of `container:sync` survives a stale Docker Desktop bind-mount view.

On the mac leg the host runs `git checkout -B` in the bind-mounted checkout right before
`docker exec`. Git rewrites `.git/config` by lock+rename, and for a few seconds the container
sees the old dentry (`ls` lists the file, `cat` says ENOENT, `git` says "not a git repository").
`mise bootstrap --from-dir` then fails with "exists but is not a git checkout with an origin
remote" (it runs `git -C <dir> config --get remote.origin.url`), and `host:trust` never runs.

This test runs the real script text from tasks/container/sync with `/workspace` and `/home/dev`
redirected into a temp dir. A fake `git` reproduces the stale view (the origin lookup fails for
N calls), and a fake `mise` repeats mise's own origin check. The Docker Desktop race itself is
not reproducible here; it was reproduced against a scratch container (see the PLAN findings).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from proc_group import run_in_group

REPO = Path(__file__).resolve().parents[1]
SYNC = REPO / "tasks/container/sync"
LINK_PATTERNS = REPO / "tasks/lib/link-private-patterns.sh"
SCRIPT = re.compile(r"-c '\n(.*?)\n\t' bash ", re.S)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


@pytest.mark.parametrize(
    "failure",
    [
        "checkout-running",
        "checkout-stopped",
        "bootstrap",
        "bootstrap-0",
        "bootstrap-1",
        "bootstrap-2",
        "bootstrap-3",
    ],
)
def test_project_sync_releases_lock_only_after_writes_stop(
    tmp_path: Path, failure: str
):
    source = SYNC.read_text().split("finish_project_sync() {", 1)[1].split("\n}", 1)[0]
    source = source.replace("/tmp/.dotfiles-v2-sync-bootstrap.pid", "bootstrap.pid")
    pgrep = tmp_path / "pgrep"
    pgrep.write_text('#!/bin/sh\nexit "${FAILURE#bootstrap-}"\n')
    pgrep.chmod(0o755)
    if failure.startswith("bootstrap-"):
        (tmp_path / "bootstrap.pid").write_text("holder 99999999 123\n")
    script = (
        "set -eu\nfinish_project_sync() {"
        + source
        + "\n}\n"
        + """
        pc_docker=(docker_stub)
        project_workspace_helper=helper project_workspace_helper_name=
        project_workspace_helper_was_dead=false
        checkout_started=true fetch_done=true rollback_image=img name=proj-demo
        host=pc guest_id=guest
        project_lock_path=path project_lock_owner=holder
        touch calls
        pause_requested=true paused=true workspace_before=old
        workspace_branch=refs/heads/main workspace_target_before=old workspace_sha=new ref=main
        policy_copy_dir=$(mktemp -d) bootstrap_pending=false fetch_ref=
        if [[ $FAILURE == bootstrap* ]]; then
            project_workspace_helper= checkout_started=false pause_requested=false paused=false workspace_before=
            bootstrap_pending=true bootstrap_in_flight=true project_repo=owner/repo
        fi
        docker_stub() {
            case "$1" in
                exec) shift 2; "$@" ;;
                stop) : ;;
                rm) [[ $2 == helper && $FAILURE == checkout-stopped ]] ;;
                container) echo true ;;
                unpause) echo unpause >>calls ;;
            esac
        }
        start_project_workspace_helper() { project_workspace_helper=rollback-helper; }
        stop_project_workspace_helper() {
            local id=$project_workspace_helper
            [[ -n $id ]] || return 0
            if [[ $id == rollback-helper ]]; then
                project_workspace_helper=
                return 0
            fi
            docker_stub stop "$id" >/dev/null || true
            docker_stub rm "$id" >/dev/null || return 1
            project_workspace_helper=
        }
        restore_workspace() { echo restore >>calls; }
        release_project_lock() { echo release >>calls; }
        project_lock_quiesce() { :; }
        retain_project_lock() { echo retain >>calls; }
        trap finish_project_sync EXIT
        exit 1
    """
    )
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "FAILURE": failure,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    expected = {
        "checkout-stopped": ["restore", "unpause", "release"],
        "bootstrap-1": ["release"],
    }.get(failure, ["retain"])
    if expected == ["retain"]:
        assert "retained path on pc (owner holder)" in result.stderr
    if failure.startswith("bootstrap") and failure != "bootstrap-1":
        assert "verify the bootstrap processes have exited" in result.stderr
    assert (tmp_path / "calls").read_text().splitlines() == expected


FAKE_GIT = """#!/bin/bash
# Stale view: the origin lookup fails (silently, exit 1) for the first $STALE_CALLS calls.
case " $* " in
*" config --local --get remote.origin.url "*)
	n=$(cat "$FAKE_DIR/git-calls" 2>/dev/null || echo 0)
	echo $((n + 1)) > "$FAKE_DIR/git-calls"
	[ "$n" -lt "${STALE_CALLS:-0}" ] && exit 1
	;;
esac
exec "$REAL_GIT" "$@"
"""

FAKE_MISE = """#!/bin/bash
echo "$*" >> "$FAKE_DIR/mise-calls"
case " $* " in
*" --version "*) echo "2099.1.1 linux-arm64 (2099-01-01)"; exit 0 ;;
*" run -q container:sccache-cache "*)
	[ -e "$FAKE_DIR/sccache-fails" ] && { echo "container:sccache-cache: configured cache is not writable" >&2; exit 1; }
	;;
*" bootstrap "*" --dry-run "*)
	[ -e "$FAKE_DIR/bootstrap-fails" ] && { echo "mise ERROR no preview" >&2; exit 7; }
	echo "would create /etc/mise/miserc.toml"
	;;
*" bootstrap "*)
	if [ -d "$HOME/.config" ]; then
		ln -s "$FAKE_DIR" "$HOME/.config/mise" || exit 9
	fi
	[ -e "$FAKE_DIR/bootstrap-fails" ] && { echo "mise ERROR bootstrap failed" >&2; exit 7; }
	dir=""
	prev=""
	for a in "$@"; do [ "$prev" = --from-dir ] && dir="$a"; prev="$a"; done
	if ! git -C "$dir" config --get remote.origin.url >/dev/null 2>&1; then
		echo "mise ERROR $dir exists but is not a git checkout with an origin remote" >&2
		exit 1
	fi
	;;
esac
exit 0
"""

FAKE_SLEEP = "#!/bin/sh\nexit 0\n"


def _script() -> str:
    match = SCRIPT.search(SYNC.read_text(encoding="utf-8"))
    assert match, "container:sync lost its in-container script"
    body = match.group(1)
    # The Linux image provides tomllib in system Python. Use the test interpreter on macOS.
    return (
        body.replace("/usr/bin/python3", f'"{sys.executable}"')
        if sys.platform == "darwin"
        else body
    )


def _exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


@pytest.mark.parametrize(
    ("case", "rc", "expected"),
    [
        ("floor", 5, ""),
        ("revoked", 1, ""),
        ("clean", 0, "probe"),
        ("pin", 0, "probe sources update publish"),
        ("uri", 0, "probe sources update publish"),
        ("missing", 0, "probe sources update publish apply verify"),
        ("mismatch", 0, "probe sources update publish apply verify"),
        ("invalid", 1, "probe"),
        ("error", 1, "probe"),
        ("update", 1, "probe sources update"),
        ("apply", 1, "probe sources update publish apply"),
        ("verify", 1, "probe sources update publish apply verify"),
    ],
)
def test_candidate_preflight(tmp_path: Path, case: str, rc: int, expected: str) -> None:
    """Use the fetched commit, fail before checkout, reserve exit 5 for the mise floor."""
    assets = tmp_path / "candidate/assets/container"
    assets.mkdir(parents=True)
    snapshot = 'APT::Snapshot "20261225T052747Z";\n'
    (assets / "apt-snapshot.conf").write_text(snapshot)
    (tmp_path / "50-snapshot").write_text(
        "old" if case in ("pin", "update") else snapshot
    )
    (tmp_path / "ubuntu.sources").write_text(
        "old"
        if case == "uri"
        else "URIs: https://snapshot.ubuntu.com/ubuntu/20261225T052747Z/\n"
    )
    _exe(
        tmp_path / "git",
        """#!/bin/bash
[[ $1 == -C && $2 == /workspace && $3 == archive && $4 == "$SHA:unix/home/.config/mise" ]] || exit 90
tar -C candidate -cf - .
""",
    )
    _exe(
        tmp_path / "mise",
        """#!/bin/bash
if [[ $* == --version ]]; then echo "2026.2.0 linux"; exit; fi
[[ $* == "-E container,linux -C $HOME bootstrap packages "* &&
   -f "$MISE_CONFIG_DIR/assets/container/apt-snapshot.conf" ]] || exit 91
case "$*" in
*"status --json")
    echo probe >>calls
    case $CASE in
        error) exit 5 ;;
        invalid) echo '{}'; exit ;;
        missing) state=missing ;;
        mismatch|apply|verify) state=version_mismatch ;;
        *) state=installed ;;
    esac
    printf '{"apt":{"available":true,"packages":[{"state":"%s"}]}}\\n' "$state" ;;
*"apply --yes") echo apply >>calls; [[ $CASE != apply ]] || exit 5 ;;
*"status --missing") echo verify >>calls; [[ $CASE != verify ]] ;;
*) exit 92 ;;
esac
""",
    )
    _exe(
        tmp_path / "sudo",
        """#!/bin/bash
case "$*" in
"-n env "*) exit 1 ;;
"-n bash "*/apt-sources.sh" --final "*/apt-snapshot.conf) echo sources >>calls ;;
"-n apt-get -c "*/apt-snapshot.conf" -o APT::Update::Error-Mode=any update")
    echo update >>calls; [[ $CASE != update ]] || exit 100 ;;
"-n install -m 0644 "*/apt-snapshot.conf" "*/50-snapshot) echo publish >>calls ;;
*) exit 93 ;;
esac
""",
    )
    script = (
        _script()
        .replace("/tmp/.dotfiles-v2-sync-bootstrap.pid", str(tmp_path / "pid"))
        .replace("/etc/apt/apt.conf.d", str(tmp_path))
        .replace("/etc/apt/sources.list.d", str(tmp_path))
    )
    need = "2099.1.0" if case == "floor" else "2026.1.0"
    sha = "a" * 40
    (tmp_path / "calls").touch()
    permit = tmp_path / "permit"
    if case != "revoked":
        permit.touch(mode=0o600)
    result = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            script,
            "bash",
            "",
            sha,
            "",
            "",
            "true",
            "owner",
            str(permit),
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "CASE": case,
            "SHA": sha,
        },
        input=f"min_version = '{need}'\n",
        capture_output=True,
        text=True,
    )
    assert result.returncode == rc, result.stderr
    assert not permit.exists()
    assert (tmp_path / "calls").read_text().splitlines() == expected.split()
    if case == "revoked":
        assert "unlink" in result.stderr and str(permit) in result.stderr
        assert not (tmp_path / "pid").exists()
    elif rc == 5:
        assert f"guest mise 2026.2.0 < {need}" in result.stderr
        assert "container:up" not in result.stderr
    elif rc:
        assert f"package preflight for {sha} failed before checkout" in result.stderr
    else:
        assert not (tmp_path / "pid").exists()


def _run(
    tmp_path: Path,
    *,
    stale_calls: int,
    bootstrap_fails: bool = False,
    sccache_fails: bool = False,
    sha: str | None,
    not_a_repo: bool = False,
    has_sccache_task: bool = True,
    secrets: Path | None = None,
    prepare_home: Callable[[Path], None] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    ws = tmp_path / "workspace"
    home = tmp_path / "home"
    fake = tmp_path / "fake"
    bin_dir = tmp_path / "bin"
    for d in (ws, home, fake, bin_dir):
        d.mkdir()
    retry = Path("unix/home/.config/mise/lib/retry-on-download-mismatch.sh")
    (ws / retry).parent.mkdir(parents=True)
    shutil.copyfile(REPO / retry, ws / retry)
    (ws / retry.parent.parent / "config.toml").write_text('min_version = "2026.12.0"\n')
    if has_sccache_task:
        (ws / "tasks/container").mkdir(parents=True)
        (ws / "tasks/container/sccache-cache").write_text("present\n")
    config = home / ".config/mise"
    config.mkdir(parents=True)
    (config / "original").write_text("prior configuration")
    if prepare_home:
        prepare_home(home)
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
    }
    git = ["git", "-c", "core.hooksPath=/dev/null"]
    subprocess.run([*git, "init", "-q", "-b", "main", str(ws)], check=True, env=env)
    subprocess.run(
        [
            *git,
            "-C",
            str(ws),
            "remote",
            "add",
            "origin",
            "https://example.invalid/r.git",
        ],
        check=True,
        env=env,
    )
    subprocess.run(
        [
            *git,
            "-C",
            str(ws),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "i",
        ],
        check=True,
        env=env,
    )
    head = subprocess.run(
        [*git, "-C", str(ws), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()
    if not_a_repo:
        # An unmounted /workspace: no .git, but a global origin that would satisfy a bare lookup.
        shutil.rmtree(ws / ".git")
        gcfg = tmp_path / "global.gitconfig"
        gcfg.write_text('[remote "origin"]\n\turl = https://example.invalid/g.git\n')
        env["GIT_CONFIG_GLOBAL"] = str(gcfg)
        env["GIT_CEILING_DIRECTORIES"] = str(tmp_path.parent)
    _exe(bin_dir / "git", FAKE_GIT)
    _exe(bin_dir / "mise", FAKE_MISE)
    _exe(bin_dir / "sleep", FAKE_SLEEP)
    _exe(
        bin_dir / "timeout",
        f'#!/bin/sh\necho "timeout $*" >> "$FAKE_DIR/timeouts"\nexec {shutil.which("timeout")} "$@"\n',
    )
    if bootstrap_fails:
        (fake / "bootstrap-fails").write_text("")
    if sccache_fails:
        (fake / "sccache-fails").write_text("")
    link = ws / "tasks/lib/link-mise-fallback.sh"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.write_text('echo link-mise-fallback >> "$FAKE_DIR/mise-calls"\n')
    if LINK_PATTERNS.exists():
        helper = ws / LINK_PATTERNS.relative_to(REPO)
        helper.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(LINK_PATTERNS, helper)
    script = _script().replace("/workspace", str(ws)).replace("/home/dev", str(home))
    script = script.replace(
        "/run/agent-secrets", str(secrets or tmp_path / "no-secrets")
    )
    args = [
        "https://example.invalid/r.git",
        head if sha == "HEAD" else (sha or ""),
        (REPO / "tasks/lib/container-mise-rollback.sh").read_text(),
        "--target pc --host pc --project ray-manaloto/cpp-core",
        "false",
    ]
    # The fake git execs REAL_GIT; its own session keeps any loop or straggler from outliving the test.
    proc = run_in_group(
        ["/bin/bash", "-euo", "pipefail", "-c", script, "bash", *args],
        env={
            **env,
            "HOME": str(home),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_DIR": str(fake),
            "REAL_GIT": shutil.which("git") or "git",
            "STALE_CALLS": str(stale_calls),
        },
        timeout=60,
    )
    calls = (
        (fake / "mise-calls").read_text().splitlines()
        if (fake / "mise-calls").exists()
        else []
    )
    return proc, calls


def test_stale_workspace_view_is_waited_out(tmp_path: Path) -> None:
    """Origin lookup fails 3 times (stale dentry), then recovers: the sync must pass."""
    proc, calls = _run(tmp_path, stale_calls=3, sha="HEAD")
    assert proc.returncode == 0, proc.stderr
    config_dir = tmp_path / "home/.config"
    assert (config_dir / "mise").is_symlink()
    assert not list(config_dir.glob(".mise-rollback.*"))
    assert any(" bootstrap " in f" {c} " for c in calls)
    assert "not a git checkout" not in proc.stderr
    assert int((tmp_path / "fake" / "git-calls").read_text()) > 3, (
        "staleness not simulated"
    )


def test_never_coherent_workspace_names_the_real_cause(tmp_path: Path) -> None:
    """A view that never recovers fails fast with the bind-mount cause, before mise bootstrap."""
    proc, calls = _run(tmp_path, stale_calls=10**6, sha="HEAD")
    assert proc.returncode != 0
    assert "stale bind-mount view" in proc.stderr
    assert not any(" bootstrap " in f" {c} " for c in calls)


def test_wrong_head_in_container_is_not_ready(tmp_path: Path) -> None:
    """The container must see the sha the host just checked out, not an older HEAD."""
    proc, calls = _run(tmp_path, stale_calls=0, sha="0" * 40)
    assert proc.returncode != 0
    assert "stale bind-mount view" in proc.stderr
    assert not any(" bootstrap " in f" {c} " for c in calls)


def test_trust_still_runs_when_bootstrap_fails(tmp_path: Path) -> None:
    """Symptom 2: a failed bootstrap used to skip host:trust, so harness-trust failed later."""
    proc, calls = _run(tmp_path, stale_calls=0, bootstrap_fails=True, sha="HEAD")
    assert proc.returncode == 7, "the bootstrap rc must be preserved"
    config_dir = tmp_path / "home/.config"
    assert (config_dir / "mise/original").read_text() == "prior configuration"
    assert not list(config_dir.glob(".mise-rollback.*"))
    assert not any("prune-codex-otel" in c for c in calls)
    # The dotfiles part may have named the fixed python path before a later part failed.
    boot = max(i for i, c in enumerate(calls) if " bootstrap " in f" {c} ")
    assert "link-mise-fallback" in calls[boot:]
    assert "WARN could not list the system file changes" in proc.stderr
    assert "mise ERROR no preview" in proc.stderr
    assert any("run -q host:trust" in c for c in calls)


def test_sccache_path_failure_stops_the_sync_after_trust(tmp_path: Path) -> None:
    """A bad cache path fails the sync, but only after host:trust has run."""
    proc, calls = _run(tmp_path, stale_calls=0, sccache_fails=True, sha="HEAD")
    assert proc.returncode == 1
    trust = next(i for i, c in enumerate(calls) if "run -q host:trust" in c)
    cache = next(
        i for i, c in enumerate(calls) if "run -q container:sccache-cache" in c
    )
    assert trust < cache
    assert not any(" deps uv" in f" {c}" for c in calls[cache:])
    assert "not writable" in proc.stderr
    assert "fix the configured SCCACHE_DIR path" in proc.stderr


def test_sccache_check_runs_on_a_good_sync(tmp_path: Path) -> None:
    proc, calls = _run(tmp_path, stale_calls=0, sha="HEAD")
    assert proc.returncode == 0, proc.stderr
    assert any("run -q container:sccache-cache" in c for c in calls)
    assert calls.count("link-mise-fallback") == 1
    assert "would create /etc/mise/miserc.toml" in proc.stdout
    limits = (tmp_path / "fake/timeouts").read_text().splitlines()
    assert any("60 mise" in c and "--dry-run" in c for c in limits), limits
    # The fake guest has no lib folder: a pass over the cache owners that fails warns and never stops the sync (#1861).
    assert "WARN no pass over the owners in the mise cache" in proc.stderr


def test_older_ref_without_the_sccache_task_still_syncs(tmp_path: Path) -> None:
    proc, calls = _run(tmp_path, stale_calls=0, sha="HEAD", has_sccache_task=False)
    assert proc.returncode == 0, proc.stderr
    assert any(" bootstrap " in f" {c} " for c in calls)
    assert not any("container:sccache-cache" in c for c in calls)


def test_pc_leg_without_expected_sha_only_gates_on_origin(tmp_path: Path) -> None:
    """The pc leg passes no sha: the origin lookup alone gates, and the sync passes."""
    proc, calls = _run(tmp_path, stale_calls=2, sha=None)
    assert proc.returncode == 0, proc.stderr
    assert any(" bootstrap " in f" {c} " for c in calls)


def test_non_git_workspace_with_global_origin_is_not_ready(tmp_path: Path) -> None:
    """An unmounted or non-git /workspace must not pass on a global remote.origin.url."""
    proc, calls = _run(tmp_path, stale_calls=0, sha=None, not_a_repo=True)
    assert proc.returncode != 0
    assert "stale bind-mount view" in proc.stderr
    assert not any(" bootstrap " in f" {c} " for c in calls)


@pytest.mark.parametrize(
    "state", ["absent", "correct", "stale", "dangling", "file", "undelivered"]
)
def test_sync_links_private_patterns_without_a_login_shell(
    tmp_path: Path, state: str
) -> None:
    """Leak gates read ~/.config/agents/private-patterns.txt. Only a login shell (env.sh) created it,
    so guests synced without one failed doctor agent-private-patterns. The sync itself must link it."""
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    delivered = secrets / "private-patterns"
    if state != "undelivered":
        delivered.write_text("fixture-pattern\n")
        delivered.chmod(0o600)
    link = tmp_path / "home/.config/agents/private-patterns.txt"
    before: list[os.stat_result] = []

    def prepare(home: Path) -> None:
        if state in {"absent", "undelivered"}:
            return
        link.parent.mkdir(parents=True)
        if state == "correct":
            link.symlink_to(delivered)
        elif state == "stale":
            other = tmp_path / "other-patterns"
            other.write_text("other\n")
            link.symlink_to(other)
        elif state == "dangling":
            link.symlink_to(tmp_path / "gone")
        else:
            link.write_text("owner-file\n")
        before.append(os.lstat(link))

    proc, _ = _run(
        tmp_path, stale_calls=0, sha="HEAD", secrets=secrets, prepare_home=prepare
    )
    assert proc.returncode == 0, proc.stderr
    assert "fixture-pattern" not in proc.stdout + proc.stderr
    if state == "undelivered":
        assert not os.path.lexists(link)
    elif state == "file":
        assert not link.is_symlink() and link.read_text() == "owner-file\n"
    else:
        assert os.readlink(link) == str(delivered)
    if state == "correct":
        after = os.lstat(link)
        assert (after.st_ino, after.st_mtime_ns) == (
            before[0].st_ino,
            before[0].st_mtime_ns,
        )
