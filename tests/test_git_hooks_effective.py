"""Exercise doctor decisions with synthetic Git records and hk plans."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "unix/home/.config/mise/lib/git-hooks-effective.sh"
)

# Supply the tools' output to the real check without consulting an installed hook.
TOOLS = r"""
git() {
    if [[ $1 == -C ]]; then shift 2; fi
    case "$1" in
        --version) echo 'git version 2.55.0' ;;
        rev-parse)
            case "$2" in
                --local-env-vars) echo GIT_DIR ;;
                --show-toplevel)
                    if [[ -n ${BROKEN:-} ]]; then
                        echo 'fatal: not a git repository (or any of the parent directories): .git' >&2
                        return 128
                    fi
                    if [[ -n ${WARN:-} ]]; then echo 'warning: deprecated setting' >&2; fi
                    echo "${GIT_DIR:-$PWD}" ;;
                --is-inside-work-tree) echo true ;;
            esac ;;
        worktree)
            printf 'worktree %s\0\0worktree %s\0bare\0\0worktree %s\0detached\0\0' "$PWD" "$PWD/bare.git" "$PWD/linked checkout" ;;
        hook) printf 'global\thk-%s\n' "$4" ;;
        config) if [[ $2 != --show-scope ]]; then echo managed; fi ;;
        *) return 1 ;;
    esac
}
mise() { echo managed; }
date() { echo "$TODAY"; }
hk() {
    if [[ $PWD != "${EXPECTED_CHECKOUT:-$PWD}" ]]; then
        echo 'hk shim started in the wrong checkout' >&2
        return 1
    fi
    if [[ $1 == --cd ]]; then shift 2; fi
    case "$1" in
        config)
            if [[ $PWD == "${BROKEN_CHECKOUT:-}" ]]; then echo 'invalid hk.pkl' >&2; return 1; fi
            if [[ -n ${SETTINGS_ERROR:-} ]]; then
                printf 'Error: Failed to load configuration\n\nCaused by:\n  %s\n  trace omitted\n' "$SETTINGS_ERROR" >&2
                return 1
            fi
            echo '{"skip_hooks":[]}' ;;
        run)
            case "$2:${PUSH:-}" in
                pre-push:missing) echo "Hook 'pre-push' not found" >&2; return 1 ;;
                pre-push:disabled) return 0 ;;
            esac
            printf '{"hook":"%s","steps":%s}\n' "$2" "$STEPS" ;;
        *) return 1 ;;
    esac
}
source "$0"
"""
ACTIVE = {"status": "included", "reasons": []}
SKIPPED = {"status": "skipped", "reasons": [{"kind": "config_exclude"}]}
UNMATCHED = {"status": "skipped", "reasons": [{"kind": "filter_no_match"}]}


def doctor(
    tmp_path: Path, steps: list[dict], *args: Path | str, **env: str
) -> subprocess.CompletedProcess[str]:
    (tmp_path / ".git").mkdir(exist_ok=True)
    (tmp_path / "hk.pkl").touch()
    return subprocess.run(
        ["bash", "-c", TOOLS, str(SCRIPT), *args],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(Path.home()),
            "MISE_AUTO_INSTALL": "0",
            "MISE_NOT_FOUND_AUTO_INSTALL": "0",
            "DOTFILES_DOCTOR_SCOPE": "repo",
            "STEPS": json.dumps(steps),
            "TODAY": "20270114",
            **env,
        },
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )


@pytest.mark.parametrize(
    ("steps", "env", "rc", "message"),
    [
        ([ACTIVE], {"HK": "0"}, 1, "HK=0"),
        ([SKIPPED], {}, 1, "no enabled steps"),
        ([SKIPPED, ACTIVE], {}, 0, "0 warning(s)"),
        ([UNMATCHED], {}, 0, "0 warning(s)"),
        ([ACTIVE], {"PUSH": "missing"}, 0, "1 warning(s)"),
        ([ACTIVE], {"PUSH": "disabled"}, 1, "pre-push is disabled"),
        ([], {}, 0, "2 warning(s)"),
        ([], {"TODAY": "20270115"}, 1, "has no steps"),
        ([ACTIVE], {"BROKEN": "1"}, 1, "cannot resolve"),
    ],
)
def test_hook_decisions(
    tmp_path: Path, steps: list[dict], env: dict[str, str], rc: int, message: str
):
    result = doctor(tmp_path, steps, **env)
    assert result.returncode == rc, result
    assert message in result.stdout + result.stderr, result


@pytest.mark.parametrize("env", [{"GIT_DIR": "foreign"}, {"WARN": "1"}])
def test_linked_checkout_discovery(tmp_path: Path, env: dict[str, str]):
    (tmp_path / "bare.git").mkdir()
    linked = tmp_path / "linked checkout"
    linked.mkdir()
    (linked / "hk.pkl").touch()
    result = doctor(tmp_path, [ACTIVE], "--all-worktrees", **env)
    assert result.returncode == 0, result
    assert "checked 2 checkout(s)" in result.stdout
    assert "0 warning(s)" in result.stdout


def test_broken_linked_checkout_only_fails_an_explicit_scan(tmp_path: Path):
    linked = tmp_path / "linked checkout"
    linked.mkdir()
    (linked / "hk.pkl").touch()
    env = {"DOTFILES_DOCTOR_SCOPE": "full", "BROKEN_CHECKOUT": str(linked)}
    default = doctor(tmp_path, [ACTIVE], **env)
    assert default.returncode == 0, default
    expanded = doctor(tmp_path, [ACTIVE], "--all-worktrees", **env)
    assert expanded.returncode == 1, expanded
    assert "linked checkout: cannot load hk settings: invalid hk.pkl" in expanded.stderr


def test_hk_shim_starts_in_the_checkout_it_checks(tmp_path: Path):
    other = tmp_path / "other checkout"
    other.mkdir()
    (other / "hk.pkl").touch()
    result = doctor(tmp_path, [ACTIVE], other, EXPECTED_CHECKOUT=str(other))
    assert result.returncode == 0, result
    assert "checked 1 checkout(s)" in result.stdout
    assert "0 warning(s)" in result.stdout


def test_settings_diagnostic_shows_one_cause_without_home_paths(tmp_path: Path):
    error = f"Import not found: {tmp_path}/missing.pkl"
    result = doctor(tmp_path, [ACTIVE], HOME=str(tmp_path), SETTINGS_ERROR=error)
    assert result.returncode == 1, result
    assert "cannot load hk settings: Import not found: ~/missing.pkl" in result.stderr
    assert str(tmp_path) not in result.stderr
    assert "trace omitted" not in result.stderr


@pytest.mark.parametrize(
    ("home", "prefix", "shown"),
    [
        ("/home/group/member", "/home/group/member", "~"),
        ("/home/member name", "/home/member name", "~"),
        ("", "/opt/tools", "/opt/tools"),
        ("/", "/opt/tools", "/opt/tools"),
    ],
)
def test_settings_diagnostic_shortens_the_exact_home_first(
    tmp_path: Path, home: str, prefix: str, shown: str
):
    error = f"Import not found: {prefix}/missing.pkl from /home/other/hk.pkl"
    result = doctor(tmp_path, [ACTIVE], HOME=home, SETTINGS_ERROR=error)
    assert result.returncode == 1, result
    assert (
        f"{tmp_path}: cannot load hk settings: Import not found: "
        f"{shown}/missing.pkl from ~/hk.pkl"
    ) in result.stderr
