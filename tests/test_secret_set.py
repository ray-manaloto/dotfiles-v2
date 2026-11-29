"""secret:set fails closed (#219): --replace never writes after a failed or ambiguous lookup.

Drives the real task script in a subprocess with a fake `doppler` first on PATH and a scratch HOME. The shim
records its argv and replays scripted exit codes and stdout; nothing here can reach real Doppler.
"""

from __future__ import annotations

import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "unix/home/.config/mise/tasks/secret/set"

SHIM = """#!/bin/sh
printf '%s\\n' "$*" >> "$SHIM_LOG"
case "$*" in
*" set "* | "secrets set "*)
	exit 0
	;;
*"--only-names"*)
	printf '%s' "${SHIM_NAMES_OUT-}"
	exit "${SHIM_NAMES_RC:-0}"
	;;
*"secrets get"*)
	printf '%s' "${SHIM_GET_OUT-}"
	exit "${SHIM_GET_RC:-0}"
	;;
esac
exit 99
"""


def run_task(
    tmp_path: Path,
    *,
    replace: bool,
    names_out: str = '{"FOO_BAR":{}}',
    names_rc: int = 0,
    get_out: str = "plain",
    get_rc: int = 0,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    shim = bindir / "doppler"
    shim.write_text(SHIM)
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    log = tmp_path / "doppler.log"
    log.write_text("")
    jq = shutil.which("jq")
    assert jq, "jq is required"
    if not (bindir / "jq").exists():
        (bindir / "jq").symlink_to(jq)
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "SHIM_LOG": str(log),
        "SHIM_NAMES_OUT": names_out,
        "SHIM_NAMES_RC": str(names_rc),
        "SHIM_GET_OUT": get_out,
        "SHIM_GET_RC": str(get_rc),
        "usage_name": "FOO_BAR",
        "usage_replace": "true" if replace else "false",
    }
    result = subprocess.run(
        ["bash", str(TASK)],
        env=env,
        input="x",
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    return result, log.read_text().splitlines()


def sets(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith("secrets set ") or " set " in c]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"names_rc": 1, "names_out": ""}, "cannot list"),
        ({"names_out": ""}, "not valid JSON"),
        ({"names_out": "{not json"}, "not valid JSON"),
        ({"names_out": "[]"}, "not valid JSON"),
        ({"get_rc": 1, "get_out": ""}, "cannot read the current"),
        ({"names_out": "{}"}, "is not in"),
        ({"get_out": "${other.FOO_BAR}"}, "reference"),
        ({"get_out": "${OTHER}"}, "reference"),
        ({"get_out": "https://${HOST}/x"}, "reference"),
        ({"get_out": "${A}\n"}, "reference"),
    ],
    ids=[
        "list-fails",
        "list-empty",
        "list-malformed",
        "list-not-object",
        "get-fails",
        "absent",
        "ref-dotted",
        "ref",
        "ref-embedded",
        "ref-padded",
    ],
)
def test_replace_refuses_without_a_set(
    tmp_path: Path, kwargs: dict, message: str
) -> None:
    result, calls = run_task(tmp_path, replace=True, **kwargs)
    assert result.returncode != 0
    assert message in result.stderr
    assert not sets(calls), calls


def test_replace_writes_when_lookup_proves_a_plain_value(tmp_path: Path) -> None:
    result, calls = run_task(tmp_path, replace=True)
    assert result.returncode == 0, result.stderr
    assert sets(calls) == [
        "secrets set FOO_BAR -p dotfiles -c dev_personal --no-check-version --no-interactive --silent"
    ]


def test_replace_writes_over_an_empty_value(tmp_path: Path) -> None:
    result, calls = run_task(tmp_path, replace=True, get_out="")
    assert result.returncode == 0, result.stderr
    assert len(sets(calls)) == 1


def test_add_refuses_an_existing_name(tmp_path: Path) -> None:
    result, calls = run_task(tmp_path, replace=False)
    assert result.returncode != 0
    assert "pass --replace" in result.stderr
    assert not sets(calls)


def test_add_writes_a_new_name(tmp_path: Path) -> None:
    result, calls = run_task(tmp_path, replace=False, names_out="{}")
    assert result.returncode == 0, result.stderr
    assert len(sets(calls)) == 1


def test_add_aborts_when_the_listing_fails(tmp_path: Path) -> None:
    result, calls = run_task(tmp_path, replace=False, names_rc=1, names_out="")
    assert result.returncode != 0
    assert not sets(calls)
