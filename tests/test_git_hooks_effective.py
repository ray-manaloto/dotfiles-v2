"""Exercise doctor decisions with synthetic Git records and hk plans."""

from __future__ import annotations

import json
import os
import shutil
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
                --local-env-vars) printf '%s\n' GIT_DIR GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS ;;
                --show-toplevel)
                    if [[ -n ${INSIDE_GIT_DIR:-} ]]; then
                        echo 'fatal: this operation must be run in a work tree' >&2
                        return 128
                    fi
                    if [[ -n ${BROKEN:-} ]]; then
                        echo 'fatal: not a git repository (or any of the parent directories): .git' >&2
                        return 128
                    fi
                    if [[ -n ${WARN:-} ]]; then echo 'warning: deprecated setting' >&2; fi
                    echo "${GIT_DIR:-$PWD}" ;;
                --is-inside-git-dir) echo "${INSIDE_GIT_DIR:-true}" ;;
                --is-inside-work-tree) if [[ -n ${INSIDE_GIT_DIR:-} ]]; then echo false; else echo true; fi ;;
            esac ;;
        worktree)
            if [[ -n ${INSIDE_GIT_DIR:-} ]]; then printf 'worktree %s\0bare\0\0' "$PWD"; return; fi
            printf 'worktree %s\0\0worktree %s\0bare\0\0worktree %s\0detached\0\0' "$PWD" "$PWD/bare.git" "$PWD/linked checkout" ;;
        hook)
            # Let Git parse the two command-scope encodings in the fixture.
            if [[ -n ${GIT_CONFIG_COUNT:-}${GIT_CONFIG_PARAMETERS:-} ]] &&
                [[ $(command git config --get "hook.hk-$4.enabled") == false ]]; then
                return 0
            fi
            if [[ $4 == pre-push && -z ${NO_REVIEW_HOOK:-} ]]; then printf 'global\treview-pre-push\n'; fi
            printf 'global\thk-%s\n' "$4" ;;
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
        (
            [ACTIVE],
            {"NO_REVIEW_HOOK": "1"},
            1,
            "no enabled global review-pre-push",
        ),
    ],
)
def test_hook_decisions(
    tmp_path: Path, steps: list[dict], env: dict[str, str], rc: int, message: str
):
    result = doctor(tmp_path, steps, **env)
    assert result.returncode == rc, result
    assert message in result.stdout + result.stderr, result


@pytest.mark.parametrize(
    "config",
    [
        {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "hook.hk-pre-commit.enabled",
            "GIT_CONFIG_VALUE_0": "false",
        },
        {"GIT_CONFIG_PARAMETERS": "'hook.hk-pre-commit.enabled'='false'"},
    ],
)
def test_command_scope_survives_foreign_git_dir(tmp_path: Path, config: dict[str, str]):
    result = doctor(
        tmp_path,
        [ACTIVE],
        GIT_DIR="foreign",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        **config,
    )
    assert result.returncode == 1, result
    assert "no enabled global hk-pre-commit" in result.stderr


def test_missing_review_hook_file_fails(tmp_path: Path, monkeypatch):
    script = tmp_path / "mise/lib" / SCRIPT.name
    hook = tmp_path / "mise/assets/hooks/review-receipt.py"
    script.parent.mkdir(parents=True)
    hook.parent.mkdir(parents=True)
    shutil.copy(SCRIPT, script)
    monkeypatch.setitem(globals(), "SCRIPT", script)
    missing = doctor(tmp_path, [ACTIVE])
    assert missing.returncode == 1, missing
    assert "cannot read the managed review-pre-push hook" in missing.stderr
    hook.touch()
    present = doctor(tmp_path, [ACTIVE])
    assert present.returncode == 0, present


@pytest.mark.parametrize("expanded", [False, True])
def test_bare_checkout_is_not_a_bare_repository(tmp_path: Path, expanded: bool):
    args = ("--all-worktrees", tmp_path) if expanded else ()
    damaged = doctor(tmp_path, [ACTIVE], *args, INSIDE_GIT_DIR="false")
    assert damaged.returncode == 1, damaged
    assert "FAIL git-hooks-effective" in damaged.stderr and "SKIP" not in damaged.stdout
    bare = doctor(tmp_path, [ACTIVE], *args, INSIDE_GIT_DIR="true")
    assert bare.returncode == 0 and "SKIP:" in bare.stdout, bare


def test_rollout_warning_shortens_checkout_home(tmp_path: Path):
    home = tmp_path / "home with spaces"
    checkout = home / "repo"
    checkout.mkdir(parents=True)
    result = doctor(checkout, [ACTIVE], HOME=str(home), PUSH="missing")
    assert result.returncode == 0 and "1 warning(s)" in result.stdout, result
    assert "WARN: git-hooks-effective: ~/repo: hk defines no pre-push" in result.stdout
    assert str(home) not in result.stdout + result.stderr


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
