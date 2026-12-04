"""zsh PATH stays unique after `mise activate` (G23: /usr/lib/llvm-23/bin repeated in the pc guest's `zsh -i`)."""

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

# `mise activate zsh` exports PATH as one scalar string with an `env._.path` entry up front, so the entry repeats
# the copy the inherited PATH already holds (`typeset -U path` does not dedupe scalar assignments).
FAKE_MISE = """#!/bin/sh
if [ "$1" = activate ]; then
  printf '%s\\n' 'export PATH="/opt/llvm/bin:/opt/tools/bin:$PATH"'
fi
"""


@pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh not installed")
def test_mise_activate_does_not_leave_duplicate_path_entries(tmp_path: Path) -> None:
    home = tmp_path / "home"
    bindir = tmp_path / "bin"
    home.mkdir()
    bindir.mkdir()
    mise = bindir / "mise"
    mise.write_text(FAKE_MISE, encoding="utf-8")
    mise.chmod(mise.stat().st_mode | stat.S_IXUSR)
    env = {
        "HOME": str(home),
        "TERM": "dumb",
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_STATE_HOME": str(home / ".state"),
        "PATH": f"{bindir}:/opt/llvm/bin:/usr/bin:/bin",
    }
    out = subprocess.run(
        [
            "zsh",
            "-f",
            "-i",
            "-c",
            # /etc/zshenv (read even with -f) may rewrite PATH on a guest; pin the inherited PATH here.
            # The precmd line plays mise's hook rewriting PATH as a scalar at a prompt, then runs the precmd hooks.
            f"typeset -U path; export PATH={shlex.quote(env['PATH'])}; source {shlex.quote(os.fspath(ZSHRC_D))}; "
            "print -r -- $PATH; export PATH=/opt/llvm/bin:$PATH:/opt/llvm/bin; "
            'for _f in $precmd_functions; do $_f; done; print -r -- "PRECMD $PATH"',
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
    after_source = lines[-2].split(":")
    after_precmd = lines[-1].removeprefix("PRECMD ").split(":")
    for stage, entries in (
        ("after source", after_source),
        ("after precmd", after_precmd),
    ):
        dups = sorted({e for e in entries if entries.count(e) > 1})
        assert not dups, f"PATH repeats {dups} {stage}: {entries}"
    assert "/opt/tools/bin" in after_source, (
        after_source
    )  # the fake activation really ran
    assert os.fspath(bindir) in after_source
    assert lines[-1].startswith("PRECMD "), lines
