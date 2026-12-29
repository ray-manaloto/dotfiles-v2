"""Guest PATH order at startup and zsh deduplication after `mise activate` (G23)."""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ZSHRC_D = (
    Path(__file__).resolve().parents[1] / "unix/home/.config/zsh/.zshrc.d/10-zsh.zsh"
)
ENV_SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "unix/home/.config/mise/assets/container/dotfiles-v2-env.sh"
)

# `mise activate zsh` exports PATH as one scalar string with an `env._.path` entry up front, so the entry repeats
# the copy the inherited PATH already holds (`typeset -U path` does not dedupe scalar assignments). Like the real
# activation it also registers a precmd hook that rewrites PATH as a scalar again at every prompt.
FAKE_MISE = """#!/bin/sh
if [ "$1" = activate ]; then
  cat <<'EOS'
export PATH="/opt/llvm/bin:/opt/tools/bin:$PATH"
_fake_mise_hook() { export PATH="/opt/llvm/bin:$PATH"; typeset -gi FAKE_MISE_HOOK_RUNS=$(( ${FAKE_MISE_HOOK_RUNS:-0} + 1 )); }
autoload -Uz add-zsh-hook
add-zsh-hook precmd _fake_mise_hook
EOS
fi
"""


def _prompt_cycle(
    tmp_path: Path, *, dedupe_first: bool
) -> tuple[list[str], list[str], list[str], str]:
    """Source the zsh config under a fake mise, run one prompt cycle, return PATH after source and precmd."""
    home = tmp_path / "home"
    bindir = tmp_path / "bin"
    home.mkdir()
    bindir.mkdir()
    mise = bindir / "mise"
    mise.write_text(FAKE_MISE, encoding="utf-8")
    mise.chmod(mise.stat().st_mode | stat.S_IXUSR)
    # The real compinit reads every completion file when HOME has no dump: 87 s on a loaded host. PATH does not need it.
    stubs = tmp_path / "zsh-functions"
    stubs.mkdir()
    (stubs / "compinit").write_text(":\n", encoding="utf-8")
    env = {
        "HOME": str(home),
        "TERM": "dumb",
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_STATE_HOME": str(home / ".state"),
        "PATH": f"{bindir}:/opt/llvm/bin:/usr/bin:/bin",
    }
    # Negative control: put the dedupe hook ahead of mise's, the order the test must reject.
    reorder = (
        "precmd_functions=(_df_dedupe_path ${precmd_functions:#_df_dedupe_path}); "
        if dedupe_first
        else ""
    )
    out = subprocess.run(
        [
            "zsh",
            "-f",
            "-i",
            "-c",
            # /etc/zshenv (read even with -f) may rewrite PATH on a guest; pin the inherited PATH here.
            f"typeset -U path; export PATH={shlex.quote(env['PATH'])}; fpath=({shlex.quote(os.fspath(stubs))} $fpath); "
            f"source {shlex.quote(os.fspath(ZSHRC_D))}; "
            'print -r -- "HOOKS ${precmd_functions[*]}"; print -r -- $PATH; '
            f"{reorder}"
            'for _f in $precmd_functions; do $_f; done; print -r -- "RUNS $FAKE_MISE_HOOK_RUNS"; print -r -- "PRECMD $PATH"',
        ],
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    lines = out.stdout.strip().splitlines()
    hooks = lines[-4].removeprefix("HOOKS ")
    after_source = lines[-3].split(":")
    assert lines[-2] == "RUNS 1", lines  # mise's real precmd hook ran exactly once
    after_precmd = lines[-1].removeprefix("PRECMD ").split(":")
    return after_source, after_precmd, hooks.split(), os.fspath(bindir)


@pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh not installed")
def test_mise_activate_does_not_leave_duplicate_path_entries(tmp_path: Path) -> None:
    after_source, after_precmd, hooks, bindir = _prompt_cycle(
        tmp_path, dedupe_first=False
    )
    # The dedupe hook must run after mise's own, or mise's scalar PATH rewrite wins at the prompt.
    assert hooks.index("_fake_mise_hook") < hooks.index("_df_dedupe_path"), hooks
    for stage, entries in (
        ("after source", after_source),
        ("after precmd", after_precmd),
    ):
        dups = sorted({e for e in entries if entries.count(e) > 1})
        assert not dups, f"PATH repeats {dups} {stage}: {entries}"
    assert "/opt/tools/bin" in after_source, (
        after_source
    )  # the fake activation really ran
    assert bindir in after_source


@pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh not installed")
def test_dedupe_hook_ahead_of_mise_hook_leaves_duplicates(tmp_path: Path) -> None:
    """Negative control: the wrong hook order must be visible to the test above."""
    _, after_precmd, _, _ = _prompt_cycle(tmp_path, dedupe_first=True)
    assert after_precmd.count("/opt/llvm/bin") > 1, after_precmd


@pytest.mark.parametrize("shell", ["sh", "zsh", "zsh-as-sh"])
def test_container_profile_path_entries(tmp_path: Path, shell: str) -> None:
    """The guest profile runs in sh and from /etc/zsh/zshenv under sh emulation."""
    executable = shutil.which("sh" if shell == "sh" else "zsh")
    if shell != "sh" and not executable:
        pytest.skip("zsh not installed")
    assert executable
    llvm_dir = tmp_path / "llvm-bin"
    llvm_dir.mkdir()
    llvm = str(llvm_dir)
    profile = tmp_path / "env.sh"
    profile.write_text(ENV_SCRIPT.read_text().replace("/usr/lib/llvm-23/bin", llvm))
    managed = [
        llvm,
        "/usr/local/bin",
        "/home/dev/.local/bin",
        "/home/dev/.opencode/bin",
        "/opt/mise/shims",
        "/home/dev/.config/agent-secrets/bin",
    ]
    seed = ":".join(managed)
    prefix = ":".join(reversed(managed))
    # An empty remainder adds no colon. Other empty entries and unrelated duplicates survive.
    cases = {
        "": "",
        ":": "::",
        "::": ":::",
        llvm: "",
        seed: "",
        f"{llvm}:": "",
        f":{llvm}": "",
        f"{seed}:{seed}": "",
        "/an example/folder:/abc:/abc": ":/an example/folder:/abc:/abc",
        "/tmp/*?:/tmp/[abc]:/tmp/!^": ":/tmp/*?:/tmp/[abc]:/tmp/!^",
        "/tmp/café:/tmp/测试": ":/tmp/café:/tmp/测试",
        "/usr/local/bin/:/usr/local/bin-x": ":/usr/local/bin/:/usr/local/bin-x",
        " ": ": ",
        "/foo::/bar": ":/foo::/bar",
        f":{seed}::": ":::",
        ":/usr/bin::/opt/mise/shims:/tmp/foo bar:": "::/usr/bin::/tmp/foo bar:",
        "/bin:/bin:/opt/mise/shims:/opt/mise/shims:/usr/local/bin:/bin": ":/bin:/bin:/bin",
    }
    # Set PATH after the global startup files, even for zsh -f.
    command = (
        'for seed do PATH=$seed; . "$profile" || exit 1; printf "%s\\n" "$PATH"; done'
    )
    # Starting in sh emulation differs from entering it after zsh initializes.
    options = ["--emulate", "sh"] if shell == "zsh-as-sh" else []
    if shell == "zsh":
        command = "emulate sh -c " + shlex.quote(command)
    outputs = subprocess.check_output(
        [
            executable,
            *options,
            "-c" if shell == "sh" else "-fc",
            command,
            shell,
            *cases,
        ],
        env={"HOME": str(tmp_path), "PATH": os.defpath, "profile": str(profile)},
        text=True,
        timeout=30,
    )
    assert outputs.splitlines() == [prefix + suffix for suffix in cases.values()]
