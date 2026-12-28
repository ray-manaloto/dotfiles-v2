"""pc:sync and the pc-host doctor must fail while a declared dotfile or global tool is not deployed.

Red before tasks/pc/host-verify existed: pc:sync ended at `mise deps` and printed OK even when the
host still lacked declared dotfiles or a locked global tool. A fake `mise` and `ssh` run the real
scripts against a scratch directory; nothing touches a live host.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
VERIFY = REPO / "tasks/pc/host-verify"
SYNC = REPO / "tasks/pc/sync"

FAKE_MISE = """#!/bin/bash
# fake mise: `-C DIR dot status --json` and `-C DIR ls --missing` read canned files.
echo "$MISE_ENV $MISE_SYSTEM_CONFIG_DIR $*" >> "$FAKE_DIR/calls"
case "$3 $4" in
  "dot status") echo "mise WARN missing: x@1" >&2; cat "$FAKE_DIR/dot.json"; exit 0 ;;
  "ls --missing") cat "$FAKE_DIR/missing" 2>/dev/null; exit 0 ;;
esac
exit 0
"""

# Sync leg (carries SYNC_SHA) is pretended successful; every other command runs its stdin script locally.
FAKE_SSH = """#!/bin/bash
for a in "$@"; do
  case "$a" in SYNC_SHA=*) cat >/dev/null; exit 0 ;; esac
done
case "$*" in *" true"*) exit 0 ;; esac
exec /bin/bash -s
"""


def _entry(target: str, state: str) -> dict[str, str]:
    return {"target": target, "state": state}


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    bindir, fake, home = tmp_path / "bin", tmp_path / "fake", tmp_path / "home"
    for d in (bindir, fake, home):
        d.mkdir()
    for name, body in (("mise", FAKE_MISE), ("ssh", FAKE_SSH)):
        exe = bindir / name
        exe.write_text(body, encoding="utf-8")
        exe.chmod(0o755)
    (fake / "dot.json").write_text(
        json.dumps({"files": [_entry("~/.local/bin/x", "applied")], "edits": []}),
        encoding="utf-8",
    )
    return {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(home),
        "FAKE_DIR": str(fake),
    }


def _set_dot(env: dict[str, str], *entries: dict[str, str]) -> None:
    Path(env["FAKE_DIR"], "dot.json").write_text(
        json.dumps({"files": list(entries), "edits": []}), encoding="utf-8"
    )


def _run(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )


def test_verify_passes_when_everything_is_deployed(env: dict[str, str]) -> None:
    res = _run(["bash", str(VERIFY)], env)
    assert res.returncode == 0, res.stderr
    assert "every declared dotfile is applied" in res.stdout


@pytest.mark.parametrize(
    "status",
    [
        {},
        {"files": None, "edits": None},
        {"files": [], "edits": []},
        {"files": False, "edits": [{"path": "~/.a", "state": "applied"}]},
        {"edits": [{}]},
        {"files": [_entry("~/.a", "")]},
    ],
)
def test_verify_requires_dotfile_inventory(env: dict[str, str], status: dict) -> None:
    Path(env["FAKE_DIR"], "dot.json").write_text(json.dumps(status), encoding="utf-8")
    res = _run(["bash", str(VERIFY)], env)
    assert res.returncode == 1
    assert "inventory" in res.stderr and "dot status --json" in res.stderr


def test_verify_accepts_edits_alone(env: dict[str, str]) -> None:
    status = {"edits": [{"path": "~/.a", "state": "applied"}]}
    Path(env["FAKE_DIR"], "dot.json").write_text(json.dumps(status), encoding="utf-8")
    res = _run(["bash", str(VERIFY)], env)
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize("state", ["missing", "differs", "source_missing"])
def test_verify_fails_on_an_undeployed_dotfile(env: dict[str, str], state: str) -> None:
    _set_dot(env, _entry("~/.local/bin/shipkit-land-gh", state))
    res = _run(["bash", str(VERIFY)], env)
    assert res.returncode == 1
    assert f"~/.local/bin/shipkit-land-gh={state}" in res.stderr


def test_verify_fails_on_a_missing_global_tool(env: dict[str, str]) -> None:
    Path(env["FAKE_DIR"], "missing").write_text(
        "github:ray-manaloto/shipkit  0.1.4 (missing)\n", encoding="utf-8"
    )
    res = _run(["bash", str(VERIFY)], env)
    assert res.returncode == 1
    assert "tool missing: github:ray-manaloto/shipkit" in res.stderr


def test_verify_ignores_a_lazy_tool(env: dict[str, str]) -> None:
    Path(env["FAKE_DIR"], "missing").write_text(
        "npm:@tobilu/qmd  2.9.0 (lazy)  ~/.config/mise/config.container.toml  2.9.0\n",
        encoding="utf-8",
    )
    res = _run(["bash", str(VERIFY)], env)
    assert res.returncode == 0, res.stderr


def test_pc_sync_reports_ok_only_when_the_host_is_fully_deployed(
    env: dict[str, str],
) -> None:
    res = _run(["bash", str(SYNC)], env)
    assert res.returncode == 0, res.stderr


def test_pc_sync_fails_while_a_declared_dotfile_is_missing(env: dict[str, str]) -> None:
    _set_dot(env, _entry("~/.config/fnox/land/host-shipkit.toml", "missing"))
    res = _run(["bash", str(SYNC)], env)
    assert res.returncode == 1, res.stdout
    assert "host-shipkit.toml=missing" in res.stderr


def test_pc_sync_fails_while_a_global_tool_is_missing(env: dict[str, str]) -> None:
    Path(env["FAKE_DIR"], "missing").write_text(
        "github:ray-manaloto/shipkit  0.1.4 (missing)\n", encoding="utf-8"
    )
    assert _run(["bash", str(SYNC)], env).returncode == 1


def test_verify_ignores_the_tool_table_header_and_stderr_warnings(
    env: dict[str, str],
) -> None:
    Path(env["FAKE_DIR"], "missing").write_text(
        "Tool  Version  Source\n\n", encoding="utf-8"
    )
    res = _run(["bash", str(VERIFY)], env)
    assert res.returncode == 0, res.stderr


def test_verify_reads_the_linux_pc_environments(env: dict[str, str]) -> None:
    assert _run(["bash", str(VERIFY)], env).returncode == 0
    calls = Path(env["FAKE_DIR"], "calls").read_text(encoding="utf-8").splitlines()
    assert calls and all(c.startswith("linux,pc /nonexistent ") for c in calls)
