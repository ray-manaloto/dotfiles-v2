"""Exercise the shipping task without starting a reviewer, gate or push."""

import shutil
import subprocess
from pathlib import Path

SHIP = Path(__file__).resolve().parents[1] / "tasks/pr/ship"
ORIGIN = "https://github.com/ray-manaloto/dotfiles-v2.git"


def test_ship_checks_lock_trailer_and_reuse_before_review(tmp_path: Path) -> None:
    work = tmp_path / "caller"
    work.mkdir()
    mise = shutil.which("mise")
    assert mise
    env = {
        "HOME": str(tmp_path),
        "PATH": f"{tmp_path}:{Path(mise).parent}:/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "MISE_CEILING_PATHS": str(tmp_path),
        "MISE_AUTO_INSTALL": "0",
        "MISE_NOT_FOUND_AUTO_INSTALL": "0",
    }

    def run(*args: str, rc: int = 0, **extra: str) -> str:
        result = subprocess.run(
            args,
            cwd=work,
            env=env | extra,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert result.returncode == rc, result.stdout + result.stderr
        return result.stderr

    run("git", "init", "-qb", "main")
    run("git", "config", "user.name", "Test")
    run("git", "config", "user.email", "test@example.invalid")
    run("git", "remote", "add", "origin", ORIGIN)
    # Real mise freshness state, with an inert installer instead of a package download.
    (work / "mise.toml").write_text(
        '[settings]\nexperimental = true\n[env]\nUV_PYTHON = "caller-python"\n'
        '[deps.uv]\nrun = "mkdir -p .venv"\n'
        'env = { UV_PYTHON = "{{ env.UV_PYTHON }}" }\n'
    )
    (work / "pyproject.toml").touch()
    (work / "uv.lock").write_text("old\n")
    run("git", "add", "mise.toml", "pyproject.toml", "uv.lock")
    run("git", "commit", "-qm", "initial")
    (work / "uv.lock").write_text("new\n")
    run("git", "commit", "-qm", "update lock", "--", "uv.lock")
    run("git", "update-ref", "refs/remotes/origin/main", "HEAD")
    run("git", "switch", "-qc", "wt/demo", "HEAD^")
    run("mise", "trust")
    run("mise", "deps", "uv")
    run("git", "merge", "--ff-only", "origin/main")

    for name, body in {
        "shipkit": 'test "$*" = "pr ship --help" && echo --allow-docs-only-skips',
        "python3": (
            ': "${MISE_IGNORED_CONFIG_PATHS:?}" "${MISE_TRUSTED_CONFIG_PATHS:?}"\n'
            'case "$*" in *pr_ship_receipts.py*) echo "reached receipts" >&2;; esac\n'
            "exit 1"
        ),
        # Like hk with the step script-reuse: refuses while the branch holds a file named one-off.
        "hk": (
            'test "$*" = "-q run pre-push --step script-reuse" || exit 9\n'
            'test -z "${MISE_IGNORED_CONFIG_PATHS+x}" || exit 8\n'
            'test ! -e one-off || { echo "script-reuse: one-off" >&2; exit 1; }'
        ),
    }.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)

    def ship(rc: int, **flags: str) -> str:
        # The sanctioned launcher runs the pinned task with the caller config hidden.
        return run(
            "bash",
            str(SHIP),
            rc=rc,
            DOTFILES_SHIPKIT_BIN=str(tmp_path / "shipkit"),
            MISE_IGNORED_CONFIG_PATHS=str(work),
            MISE_TRUSTED_CONFIG_PATHS=str(SHIP.parents[2]),
            UV_PYTHON="launcher-python",
            **flags,
        )

    assert "mise deps uv" in ship(3, usage_skip_local_gates="1")
    run("mise", "deps", "uv")
    assert "reached receipts" in ship(1)
    (work / "tests").mkdir()
    (work / "tests/test_demo.py").write_text("def test_demo(): pass\n")
    run("git", "add", "tests/test_demo.py")
    run("git", "commit", "-qm", "missing justification")
    assert "Verification-Justification" in ship(3)
    run("git", "reset", "-q", "--hard", "HEAD^")
    (work / "one-off").touch()
    (work / "hk.pkl").write_text('// ["script-reuse"] = step\n')
    assert "reached receipts" in ship(1)  # hk.pkl has no such step yet
    (work / "hk.pkl").write_text('["script-reuse"] = step\n')
    refused = ship(3, usage_skip_local_gates="1")
    assert "script-reuse: one-off" in refused
    assert "reached receipts" not in refused
    (work / "one-off").unlink()
    assert "reached receipts" in ship(1)
    (work / "one-off").touch()
    run("git", "remote", "set-url", "origin", "https://github.com/example/other.git")
    assert "reached receipts" in ship(1)
