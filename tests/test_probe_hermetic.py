"""probe:hermetic keeps a probe off live state, and its canary fails for every broken state variable (#1192)."""

import os
import re
import subprocess
import time
from pathlib import Path

import pytest

TASK = (
    Path(__file__).resolve().parents[1] / "unix/home/.config/mise/tasks/probe/hermetic"
)
STATE_VARS = [
    "HOME",
    "TMPDIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "MISE_CONFIG_DIR",
    "MISE_DATA_DIR",
    "MISE_STATE_DIR",
    "MISE_CACHE_DIR",
    "MISE_SYSTEM_CONFIG_DIR",
    "MISE_SYSTEM_DATA_DIR",
    "NPM_CONFIG_PREFIX",
]


@pytest.mark.parametrize("broken", ["moved", "dropped"])
def test_self_test_names_every_broken_state_variable(
    tmp_path: Path, broken: str
) -> None:
    live = tmp_path / "live"
    live.mkdir()
    text = TASK.read_text()
    for name in STATE_VARS:
        line = f'\t"{name}={live}"' if broken == "moved" else ""
        text, count = re.subn(rf'(?m)^\t"{name}=.*"$', lambda _, new=line: new, text)
        assert count == 1, name
    copy = tmp_path / "hermetic"
    copy.write_text(text)
    done = subprocess.run(
        ["/bin/bash", str(copy), "--self-test"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode != 0
    said = f"={live} is outside" if broken == "moved" else " is unset"
    missing = [n for n in STATE_VARS if f" {n}{said}" not in done.stderr]
    assert not missing, done.stderr
    assert not list(live.iterdir()), "the canary wrote to a live dir"


def probe(live: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    """Run the task with `live` as the caller's home."""
    keep = {k: os.environ[k] for k in ("PATH", "TMPDIR") if k in os.environ}
    return subprocess.run(
        ["/bin/bash", str(TASK), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=live,
        env={**keep, "HOME": str(live), **env},
        stdin=subprocess.DEVNULL,
    )


@pytest.mark.parametrize(
    "args",
    [
        ("--", "HOME=/live", "/usr/bin/true"),
        ("--pass", "GIT_CONFIG_GLOBAL", "--", "/usr/bin/true"),
        ("--pass", "BASH_ENV", "--", "/usr/bin/true"),
        ("--timeout", "0", "--", "/usr/bin/true"),
        ("--", "/opt/bin/gh", "release", "list"),
    ],
)
def test_refuses_what_could_reach_live_state(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    assert probe(tmp_path, *args).returncode == 2


def test_passes_a_proxy_and_a_token_through(tmp_path: Path) -> None:
    shown = 'echo "$HTTPS_PROXY $SOME_TOKEN"'
    names = ("--pass", "HTTPS_PROXY", "--pass=SOME_TOKEN")
    done = probe(
        tmp_path, *names, "--", "/bin/sh", "-c", shown, HTTPS_PROXY="p", SOME_TOKEN="t"
    )
    assert done.stdout == "p t\n", done.stderr


def test_relative_cwd_is_the_callers(tmp_path: Path) -> None:
    for name in ("caller", "other"):
        (tmp_path / name / "project").mkdir(parents=True)
    done = probe(
        tmp_path,
        "--cwd",
        "project",
        "--",
        "/bin/pwd",
        MISE_ORIGINAL_CWD=str(tmp_path / "caller"),
        CDPATH=str(tmp_path / "other"),
    )
    assert done.stdout.strip().endswith("caller/project"), done.stderr


def test_stops_a_probe_that_does_not_end(tmp_path: Path) -> None:
    done = probe(tmp_path, "--timeout", "1", "--", "/bin/sleep", "30")
    assert done.returncode == 124
    assert "stopped after 1 s" in done.stderr


@pytest.mark.parametrize(
    "change", ["mkdir -p {0}/.agents/skills/x", "echo new >{0}/.local/bin/mise"]
)
def test_names_changed_live_state_without_the_home_path(
    tmp_path: Path, change: str
) -> None:
    (tmp_path / ".local/bin").mkdir(parents=True)
    (tmp_path / ".local/bin/mise").write_text("old")
    done = probe(tmp_path, "--", "/bin/sh", "-c", change.format(tmp_path))
    assert done.returncode == 70
    assert ":~/." in done.stderr
    assert str(tmp_path) not in done.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")
def test_an_unreadable_folder_is_not_unchanged(tmp_path: Path) -> None:
    locked = tmp_path / ".codex"
    locked.mkdir()
    locked.chmod(0)
    try:
        assert probe(tmp_path, "--", "/usr/bin/true").returncode == 70
    finally:
        locked.chmod(0o755)


def test_cleanup_keeps_the_mode_of_a_hard_linked_live_file(tmp_path: Path) -> None:
    live = tmp_path / "read-only"
    live.write_text("x")
    live.chmod(0o444)
    # No assertion on the link itself: /tmp can be another file system.
    probe(tmp_path, "--", "/bin/sh", "-c", f'ln "{live}" "$TMPDIR/l" || true')
    assert live.stat().st_mode & 0o777 == 0o444


def test_a_login_shell_has_the_same_variables(tmp_path: Path) -> None:
    # Both macOS and Debian set PATH again in /etc/profile.
    show = (
        "-c",
        "env | grep -vE '^(_|PWD|OLDPWD|SHLVL)=' | sed 's/hermetic[.][^/:]*//g' | sort",
    )
    plain = probe(tmp_path, "--", "/bin/sh", *show)
    login = probe(tmp_path, "--", "/bin/bash", "-l", *show)
    assert plain.stdout
    assert login.stdout == plain.stdout


@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_a_line_appended_to_the_profile_brings_no_live_value_back(
    tmp_path: Path, shell: str
) -> None:
    script = """
echo 'export CODEX_HOME=/live PATH="/live/agent-secrets/bin:/live/shims:/bin:$HOME/bin:$PATH:/new"' >>"$HOME/.profile"
echo 'export CLAUDE_CONFIG_DIR=$HOME/other OWN=kept' >>"$HOME/.profile"
"$0" -l -c 'echo "$CODEX_HOME:$PATH"; echo "$CLAUDE_CONFIG_DIR $OWN"'
echo "$HOME/.codex:$HOME/bin:$PATH:/new"; echo "$HOME/other kept"
"""
    done = probe(tmp_path, "--", "/bin/sh", "-c", script, shell)
    seen = done.stdout.splitlines()
    assert len(seen) == 4, done.stderr
    assert seen[:2] == seen[2:]


def test_a_passed_token_is_not_in_the_process_list(tmp_path: Path) -> None:
    value = "seen-in" + "-the-list"
    args = ("--pass", "SOME_TOKEN", "--", "/bin/sh", "-c")
    done = probe(tmp_path, *args, "ps -A -ww -o args=; echo end", SOME_TOKEN=value)
    assert done.stdout.endswith("end\n"), done.stderr
    assert value not in done.stdout


def test_git_refuses_a_push(tmp_path: Path) -> None:
    script = """
git init -q --bare "$TMPDIR/remote" && git init -q "$TMPDIR/repo" && cd "$TMPDIR/repo" || exit 9
git -c user.name=t -c user.email=t@example.invalid commit -q --allow-empty -m t || exit 9
git push -q "$TMPDIR/remote" HEAD:refs/heads/main && exit 8
git push -q --no-verify ssh://git@localhost/x HEAD:refs/heads/main && exit 7
git ls-remote "$TMPDIR/remote"
"""
    done = probe(tmp_path, "--", "/bin/sh", "-c", script)
    assert (done.returncode, done.stdout) == (0, ""), done.stderr
    assert "no push from a probe" in done.stderr
    assert "no git over ssh from a probe" in done.stderr


def test_a_relative_state_path_is_refused(tmp_path: Path) -> None:
    done = probe(tmp_path, "--", "/usr/bin/true", CODEX_HOME="codex")
    assert done.returncode == 2
    assert "CODEX_HOME" in done.stderr


def test_a_stopped_task_stops_its_probe(tmp_path: Path) -> None:
    seen = tmp_path / "seen"
    script = f'trap "echo stopped >>{seen}; exit" TERM; echo up >>{seen}; while :; do sleep 0.1; done'
    with subprocess.Popen(
        ["/bin/bash", str(TASK), "--", "/bin/sh", "-c", script],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        stderr=subprocess.DEVNULL,
    ) as task:
        for _ in range(300):
            if seen.exists():
                break
            time.sleep(0.1)
        task.terminate()
        task.wait(timeout=30)
    assert seen.read_text() == "up\nstopped\n"


def test_an_oddly_named_variable_of_the_caller_does_not_pass(tmp_path: Path) -> None:
    done = probe(
        tmp_path, "--", "/usr/bin/env", **{"registry.example/:_auth": "not-passed"}
    )
    assert done.returncode == 0, done.stderr
    assert "not-passed" not in done.stdout


def test_a_shell_that_cannot_be_measured_stops_the_probe(tmp_path: Path) -> None:
    broken = tmp_path / "bin" / "bash"
    broken.parent.mkdir()
    broken.write_text("#!/bin/sh\nexit 1\n")
    broken.chmod(0o755)
    path = f"{broken.parent}:{os.environ['PATH']}"
    done = probe(tmp_path, "--", "/bin/echo", "ran", PATH=path)
    assert (done.returncode, done.stdout) == (2, "")


def test_the_probe_can_be_interrupted(tmp_path: Path) -> None:
    script = "trap 'echo interrupted' INT; kill -INT $$; echo end"
    done = probe(tmp_path, "--", "/bin/sh", "-c", script)
    assert done.stdout == "interrupted\nend\n", done.stderr


def test_a_background_process_ends_with_the_probe(tmp_path: Path) -> None:
    seen = tmp_path / "seen"
    script = f'(trap "" TERM; while :; do echo x >>"{seen}"; sleep 0.1; done) & sleep 0.5; exit 3'
    done = probe(tmp_path, "--", "/bin/sh", "-c", script)
    assert done.returncode == 3, done.stderr
    size = seen.stat().st_size
    assert size
    time.sleep(0.5)
    assert seen.stat().st_size == size


def test_a_new_ssh_host_key_is_noticed(tmp_path: Path) -> None:
    (tmp_path / ".ssh").mkdir()
    done = probe(
        tmp_path, "--", "/bin/sh", "-c", f"echo k >{tmp_path}/.ssh/known_hosts"
    )
    assert done.returncode == 70


def test_the_token_wrappers_of_a_guest_are_not_in_the_path(tmp_path: Path) -> None:
    wrapper = tmp_path / ".config/agent-secrets/bin/some-agent"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("#!/bin/sh\necho live token\n")
    wrapper.chmod(0o755)
    path = f"{wrapper.parent}:{os.environ['PATH']}"
    done = probe(tmp_path, "--", "/bin/sh", "-c", "some-agent; echo end", PATH=path)
    assert done.stdout == "end\n", done.stderr
