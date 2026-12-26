"""cpp:guest-accept runs every D45 readiness check on a project guest and fails closed."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
TASK = REPO / "tasks" / "cpp" / "guest-accept"
SHA = "a" * 40
# macOS ships Bash 3.2, where an empty array under `set -u` is an unbound variable; run the stock one.
SHELL = "/bin/bash" if Path("/bin/bash").exists() else "bash"
COMPILER_SHIMS = (
    "clang++",
    "gcc-15",
    "x86_64-linux-gnu-g++-14",
    "cc",
    "clang-23",
    "clang-cpp-18",
    "x86_64-linux-gnu-cc",
    "x86_64-linux-gnu-c++",
    "x86_64-apple-darwin23.5.0-clang++",
)
# Compiler-adjacent tools a project may pin: the driver exclusion must not catch them.
LOOKALIKE_SHIMS = (
    "clang-format",
    "clang-tidy",
    "ccache",
    "gcc-ar",
    "cpplint",
    "x86_64-linux-gnu-gcc-ar",
)


def _fake_mise(tmp_path: Path) -> Path:
    """A mise stand-in that logs each call and fails the calls named in FAKE_FAIL."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "mise"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >>"${FAKE_LOG:?}"\n'
        'if [[ "$*" == *"rev-parse HEAD"* ]]; then\n'
        '  n="$(cat "${FAKE_LOG}.n" 2>/dev/null || echo 0)"; echo $((n + 1)) | tee "${FAKE_LOG}.n" >/dev/null\n'
        '  read -r -a heads <<<"${FAKE_HEADS:-}"; echo "${heads[$((n % ${#heads[@]}))]}"; exit 0\n'
        "fi\n"
        "for word in ${FAKE_FAIL:-}; do\n"
        '  [[ "$*" == *"${word}"* ]] && exit 3\n'
        "done\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return bindir


def _run(
    tmp_path: Path,
    *,
    fail: str = "",
    heads: str = f"{SHA} {SHA}",
    **flags: str,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    log = tmp_path / "calls.log"
    shipkit = tmp_path / "shipkit"
    shipkit.mkdir(exist_ok=True)
    env = {
        "PATH": f"{_fake_mise(tmp_path)}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "FAKE_LOG": str(log),
        "FAKE_FAIL": fail,
        "FAKE_HEADS": heads,
        "usage_project": "ray-manaloto/Cpp-Core",
        "usage_preset": "gcc16-debug",
        "usage_shipkit": str(shipkit),
        "usage_host": "pc",
        "usage_ref": "main",
    }
    env.update({f"usage_{k}": v for k, v in flags.items()})
    res = subprocess.run(
        [SHELL, str(TASK)], env=env, capture_output=True, text=True, check=False
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    # the two /project HEAD reads around the checks are not steps
    return res, [c for c in calls if "rev-parse HEAD" not in c]


def test_all_steps_pass_reports_ready(tmp_path: Path) -> None:
    res, calls = _run(tmp_path, sha=SHA)
    assert res.returncode == 0, res.stderr
    assert "cpp:guest-accept: proj-cpp-core READY" in res.stdout
    assert [c.split(" run ")[1].split()[0] for c in calls] == [
        "container:sync",
        "cpp:cert",
        "container:shell",
        "container:shell",
        "container:shell",
        "container:shell",
    ]
    assert f"--project ray-manaloto/cpp-core --ref main --sha {SHA}" in calls[0]
    assert "--container proj-cpp-core --shipkit" in calls[1]
    assert calls[2].endswith("mise -C /workspace run cpp:reflection")
    assert calls[3].endswith("hk check --all")
    assert calls[4].endswith("mise doctor project")
    assert calls[5].endswith("mise -C /workspace run cpp:ready --preset gcc16-debug")


def test_ready_run_reports_the_sha_it_tested_only_when_head_held_still(
    tmp_path: Path,
) -> None:
    out = tmp_path / "tested-sha"
    _run(tmp_path, no_sync="true", result_file=str(out))
    got = json.loads(out.read_text())
    assert got["tested_sha"] == SHA and got["ready"] is True
    assert got["steps"][0] == {"id": "cert", "passed": True}
    moved = tmp_path / "moved"
    moved.mkdir()
    out2 = moved / "tested-sha"
    _run(moved, no_sync="true", heads=f"{SHA} {'b' * 40}", result_file=str(out2))
    assert json.loads(out2.read_text())["tested_sha"] is None


def test_result_file_records_a_failed_step(tmp_path: Path) -> None:
    out = tmp_path / "result.json"
    _run(tmp_path, fail="cpp:ready", no_sync="true", result_file=str(out))
    got = json.loads(out.read_text())
    assert got["ready"] is False
    assert {"id": "ready", "passed": False} in got["steps"]


def test_failed_check_still_runs_the_rest_and_fails(tmp_path: Path) -> None:
    res, calls = _run(tmp_path, fail="cpp:ready")
    assert res.returncode == 1
    assert len(calls) == 6
    for line in (
        "PASS sync",
        "PASS cert",
        "PASS reflection",
        "PASS project-hk",
        "PASS project-doctor",
    ):
        assert f"cpp:guest-accept: {line}\n" in res.stdout
    assert "cpp:guest-accept: FAIL ready (exit 3)" in res.stdout
    assert "proj-cpp-core NOT READY (failed: ready)" in res.stdout


def test_failed_sync_stops_before_the_checks(tmp_path: Path) -> None:
    res, calls = _run(tmp_path, fail="container:sync")
    assert res.returncode == 1
    assert len(calls) == 1
    assert "NOT READY (failed: sync)" in res.stdout


def test_no_sync_checks_the_guest_as_is(tmp_path: Path) -> None:
    res, calls = _run(tmp_path, no_sync="true")
    assert res.returncode == 0, res.stderr
    assert not any("container:sync" in c for c in calls)
    assert "PASS sync" not in res.stdout


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        ({"project": "ray-manaloto/dotfiles-v2"}, "--project takes"),
        ({"project": "someone-else/cpp-core"}, "--project takes"),
        ({"preset": "x; touch /tmp/pwned"}, "--preset must be"),
        ({"sha": "abc"}, "--sha needs"),
        ({"sha": SHA, "no_sync": "true"}, "--sha needs a sync"),
        ({"host": "-oProxyCommand=x"}, "--host and --ref"),
        ({"ref": "--upload-pack=x"}, "--host and --ref"),
        ({"shipkit": "/nonexistent/shipkit"}, "is not a directory"),
    ],
)
def test_bad_input_is_refused_before_any_call(
    tmp_path: Path, flags: dict[str, str], message: str
) -> None:
    res, calls = _run(tmp_path, **flags)
    assert res.returncode == 64
    assert message in res.stderr
    assert calls == []


def test_cert_b2_accepts_shims_active_in_the_project_checkout(tmp_path: Path) -> None:
    """In a project guest, shims for /project's own tools are active there, not stray (B2)."""
    probes_sh = REPO / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    shims = tmp_path / "mise" / "shims"
    shims.mkdir(parents=True)
    for name in (*COMPILER_SHIMS, *LOOKALIKE_SHIMS, "projtool", "orphan"):
        (shims / name).write_text("#!/bin/sh\n", encoding="utf-8")
        (shims / name).chmod(0o755)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("cut", "grep", "mktemp", "rm", "tr", "wc", "readlink", "cat"):
        resolved = shutil.which(tool)
        if resolved:
            (bindir / tool).symlink_to(resolved)
    # `mise which` finds every tool but orphan from the project checkout; nothing is active elsewhere.
    fake = bindir / "mise"
    fake.write_text(
        "#!/bin/bash\n"
        f'[[ "$1" == -C && "$2" == "{project}" && "$3" == which && "$4" != orphan ]] && exit 0\n'
        "exit 1\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    env = {
        "PATH": f"{bindir}:{shims}",
        "HOME": str(tmp_path),
        "CPP_CERT_PROJECT": str(project),
    }
    res = subprocess.run(
        ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "B2"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    line = next(ln for ln in res.stdout.splitlines() if ln.startswith("B2 "))
    stray = line.split("stray shims:", 1)[1].split(";", 1)[0].split()
    # Compiler drivers never qualify, even when the project pins them.
    assert sorted(stray) == sorted((*COMPILER_SHIMS, "orphan")), line

    # Without a project checkout the same shim is stray again.
    (project / ".git").rmdir()
    res = subprocess.run(
        ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "B2"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    line = next(ln for ln in res.stdout.splitlines() if ln.startswith("B2 "))
    assert sorted(line.split("stray shims:", 1)[1].split(";", 1)[0].split()) == sorted(
        (*COMPILER_SHIMS, *LOOKALIKE_SHIMS, "orphan", "projtool")
    )


def test_cert_b2_accepts_only_declared_lazy_shims(tmp_path: Path) -> None:
    """A lazy tool's shim exists before its install (#1427); an undeclared shim or a compiler driver stays stray."""
    shims = tmp_path / "mise" / "shims"
    shims.mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("lazytool", "orphan", "gcc"):
        (shims / name).write_text("#!/bin/sh\n", encoding="utf-8")
        (shims / name).chmod(0o755)
    for tool in ("cut", "grep", "mktemp", "rm", "tr", "wc", "readlink", "cat", "jq"):
        resolved = shutil.which(tool)
        assert resolved, tool
        (bindir / tool).symlink_to(resolved)
    fake = bindir / "mise"
    fake.write_text(
        "#!/bin/bash\n"
        'case "$*" in\n'
        """'ls --current --json') echo '{"npm:@a/lazy":[{"installed":false,"source":{"path":"/c.toml"}}],"""
        """"x":[{"installed":false,"source":null}]}' ;;\n"""
        """'config get -f /c.toml tools."npm:@a/lazy".lazy_bins') echo '["lazytool", "gcc"]' ;;\n"""
        "*) exit 1 ;;\nesac\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    probes = REPO / "docker/ubuntu/cpp-cert/ubuntu-probes.sh"
    res = subprocess.run(
        ["/bin/bash", str(probes), "--probes", str(tmp_path), "--only", "B2"],
        cwd=tmp_path,
        env={"PATH": f"{bindir}:{shims}", "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    line = next(ln for ln in res.stdout.splitlines() if ln.startswith("B2 "))
    stray = line.split("stray shims:", 1)[1].split(";", 1)[0].split()
    assert sorted(stray) == ["gcc", "orphan"], line


def test_cert_b2_rejects_a_stale_worktree_path_recreated_inside_the_checkout(
    tmp_path: Path,
) -> None:
    """Real git: a listed worktree path inside /project that is now a plain directory shares /project's
    common dir by discovery, but it is no longer a worktree root, so its mise config cannot exempt a shim."""
    git_bin = shutil.which("git")
    assert git_bin
    project = tmp_path / "project"
    project.mkdir()
    genv = {
        "PATH": os.defpath,
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }

    def git(*args: str) -> None:
        subprocess.run([git_bin, *args], env=genv, check=True, capture_output=True)

    git("init", "-q", str(project))
    git("-C", str(project), "commit", "-q", "--allow-empty", "-m", "init")
    live = tmp_path / "wt-live"
    git("-C", str(project), "worktree", "add", "-q", "--detach", str(live))
    stale = project / "wt-stale"
    git("-C", str(project), "worktree", "add", "-q", "--detach", str(stale))
    # The worktree's .git file is removed and the path is now a plain directory; git still lists it.
    (stale / ".git").unlink()

    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    shims = tmp_path / "mise" / "shims"
    shims.mkdir(parents=True)
    for name in ("livetool", "staletool"):
        (shims / name).write_text("#!/bin/sh\n", encoding="utf-8")
        (shims / name).chmod(0o755)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("cut", "grep", "mktemp", "rm", "tr", "wc", "readlink", "cat", "sed"):
        resolved = shutil.which(tool)
        if resolved:
            (bindir / tool).symlink_to(resolved)
    (bindir / "git").symlink_to(git_bin)
    fake = bindir / "mise"
    fake.write_text(
        "#!/bin/bash\n"
        f'[[ "$1" == -C && "$(cd "$2" && pwd -P)" == "$(cd "{live}" && pwd -P)" && "$4" == livetool ]] && exit 0\n'
        f'[[ "$1" == -C && "$(cd "$2" && pwd -P)" == "$(cd "{stale}" && pwd -P)" && "$4" == staletool ]] && exit 0\n'
        "exit 1\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    res = subprocess.run(
        [
            "/bin/bash",
            str(REPO / "docker/ubuntu/cpp-cert/ubuntu-probes.sh"),
            "--probes",
            str(probes_dir),
            "--only",
            "B2",
        ],
        cwd=tmp_path,
        env={**genv, "PATH": f"{bindir}:{shims}", "CPP_CERT_PROJECT": str(project)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    line = next(ln for ln in res.stdout.splitlines() if ln.startswith("B2 "))
    stray = line.split("stray shims:", 1)[1].split(";", 1)[0].split()
    assert stray == ["staletool"], line


def test_cert_b2_accepts_shims_pinned_by_a_linked_worktree_of_the_project(
    tmp_path: Path,
) -> None:
    """Agents work in linked worktrees at other revisions; a tool only they pin is not stray (B2)."""
    probes_sh = REPO / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    worktree = tmp_path / "wt-one"
    worktree.mkdir()
    foreign = tmp_path / "unrelated-checkout"
    foreign.mkdir()
    # A deleted worktree's path, still listed by git, now holding an unrelated checkout.
    reused = tmp_path / "wt-reused"
    reused.mkdir()
    # A linked worktree whose mise config is not trusted: B2 must not grant trust to read it.
    untrusted = tmp_path / "wt-untrusted"
    untrusted.mkdir()
    # A worktree path with a newline, which line porcelain splits across two lines: B2 must still find it.
    newline_tree = tmp_path / "wt\nnl"
    newline_tree.mkdir()
    trees = (project, worktree, reused, untrusted, newline_tree)
    # Real git (2.56) prints worktree paths raw in both forms: line porcelain ends each field with a
    # newline, so this path's record breaks apart; -z ends each field with NUL and each record with an
    # empty field.
    line_form = (tmp_path / "porcelain.txt").as_posix()
    (tmp_path / "porcelain.txt").write_text(
        "".join(f"worktree {t}\nHEAD 0123abc\nbranch refs/heads/x\n\n" for t in trees),
        encoding="utf-8",
    )
    raw = (tmp_path / "porcelain-z.bin").as_posix()
    # The other fields, including a lock reason that looks like a worktree line, must be skipped.
    (tmp_path / "porcelain-z.bin").write_bytes(
        b"".join(
            f"worktree {t}\0HEAD 0123abc\0branch refs/heads/x\0locked worktree {foreign}\0\0".encode()
            for t in trees
        )
    )
    shims = tmp_path / "mise" / "shims"
    shims.mkdir(parents=True)
    for name in (
        "wtool",
        "foreigntool",
        "reusedtool",
        "untrustedtool",
        "nltool",
        "gcc-15",
    ):
        (shims / name).write_text("#!/bin/sh\n", encoding="utf-8")
        (shims / name).chmod(0o755)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("cut", "grep", "mktemp", "rm", "tr", "wc", "readlink", "cat", "sed"):
        resolved = shutil.which(tool)
        if resolved:
            (bindir / tool).symlink_to(resolved)
    git = bindir / "git"
    git.write_text(
        "#!/bin/bash\n"
        # Every listed tree here is a worktree root: git's top level is the directory itself.
        'if [[ "$3" == rev-parse && "$4" == --show-toplevel ]]; then\n'
        '  cd -P -- "$2" && pwd -P\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$3" == rev-parse ]]; then\n'
        f'  [[ "$2" == "{reused}" ]] && echo "{reused}/.git" || echo "{project}/.git"\n'
        "  exit 0\n"
        "fi\n"
        f'[[ " $* " == *" -z "* ]] && exec cat "{raw}"\n'
        f'exec cat "{line_form}"\n',
        encoding="utf-8",
    )
    git.chmod(0o755)
    # Only the linked worktree resolves wtool, and only an unrelated checkout resolves foreigntool.
    fake = bindir / "mise"
    fake.write_text(
        "#!/bin/bash\n"
        f'[[ "$1" == -C && "$2" == "{worktree}" && "$3" == which && "$4" == wtool ]] && exit 0\n'
        f'[[ "$1" == -C && "$2" == "{foreign}" && "$3" == which && "$4" == foreigntool ]] && exit 0\n'
        f'[[ "$1" == -C && "$2" == "{reused}" && "$3" == which && "$4" == reusedtool ]] && exit 0\n'
        f'[[ "$1" == -C && "$2" == "{newline_tree}" && "$3" == which && "$4" == nltool ]] && exit 0\n'
        # mise reads an untrusted config only when the caller adds it to MISE_TRUSTED_CONFIG_PATHS.
        f'[[ "$1" == -C && "$2" == "{untrusted}" && "$4" == untrustedtool && "$MISE_TRUSTED_CONFIG_PATHS" == *"{untrusted}"* ]] && exit 0\n'
        "exit 1\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    res = subprocess.run(
        ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "B2"],
        cwd=tmp_path,
        env={
            "PATH": f"{bindir}:{shims}",
            "HOME": str(tmp_path),
            "CPP_CERT_PROJECT": str(project),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    line = next(ln for ln in res.stdout.splitlines() if ln.startswith("B2 "))
    stray = line.split("stray shims:", 1)[1].split(";", 1)[0].split()
    assert sorted(stray) == ["foreigntool", "gcc-15", "reusedtool", "untrustedtool"], (
        line
    )
