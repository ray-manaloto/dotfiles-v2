"""secret:list prints names only, for any Doppler project/config, and never with the owner's login.

Drives the real task script in a subprocess with a fake `doppler` first on PATH and a scratch HOME. The shim
records its argv and whether DOPPLER_TOKEN matched the expected token (never the token itself); nothing here
can reach real Doppler.
"""

from __future__ import annotations

import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "unix/home/.config/mise/tasks/secret/list"

# Built from pieces so secret scanners see no token shape.
FAKE_TOKEN = "dp" + ".st." + "prd" + ".not-a-real-one"

SHIM = """#!/bin/sh
printf '%s\\n' "$*" >> "$SHIM_LOG"
if [ -n "${DOPPLER_TOKEN-}" ]; then
	if [ "${DOPPLER_TOKEN}" = "${SHIM_WANT_TOKEN-}" ]; then echo token=match >> "$SHIM_LOG"; else echo token=other >> "$SHIM_LOG"; fi
else
	echo token=none >> "$SHIM_LOG"
fi
case "$*" in
*"--only-names --json"*)
	printf '%s' "${SHIM_JSON_OUT-}"
	[ "${SHIM_RC:-0}" = 0 ] || echo 'Doppler Error: shim access denied' >&2
	exit "${SHIM_RC:-0}"
	;;
*"--only-names"*)
	printf 'NAME\\nFOO_BAR\\n'
	exit "${SHIM_RC:-0}"
	;;
esac
exit 99
"""


def run_task(
    tmp_path: Path,
    *,
    project: str | None = None,
    config: str | None = None,
    has: str | None = None,
    token_line: str | None = None,
    json_out: str = '{"FOO_BAR":{}}',
    rc: int = 0,
    ambient_token: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    shim = bindir / "doppler"
    shim.write_text(SHIM)
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    jq = shutil.which("jq")
    assert jq, "jq is required"
    if not (bindir / "jq").exists():
        (bindir / "jq").symlink_to(jq)
    home = tmp_path / "home"
    (home / ".config/fnox").mkdir(parents=True, exist_ok=True)
    if token_line is not None:
        token_file = home / ".config/fnox/doppler-agents.env"
        token_file.write_text(token_line + "\n")
        token_file.chmod(0o600)
    log = tmp_path / "doppler.log"
    log.write_text("")
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "HOME": str(home),
        "SHIM_LOG": str(log),
        "SHIM_WANT_TOKEN": FAKE_TOKEN,
        "SHIM_JSON_OUT": json_out,
        "SHIM_RC": str(rc),
    }
    for key, value in (
        ("usage_project", project),
        ("usage_config", config),
        ("usage_has", has),
        ("DOPPLER_TOKEN", ambient_token),
    ):
        if value is not None:
            env[key] = value
    result = subprocess.run(
        ["bash", str(TASK)],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    return result, log.read_text().splitlines()


def test_default_lists_dotfiles_dev_personal_with_the_cli_login(tmp_path: Path) -> None:
    result, calls = run_task(tmp_path)
    assert result.returncode == 0, result.stderr
    assert calls == [
        "secrets --only-names -p dotfiles -c dev_personal --no-check-version",
        "token=none",
    ]
    assert result.stdout == "NAME\nFOO_BAR\n"


@pytest.mark.parametrize(
    "token_line",
    [
        f"DOPPLER_TOKEN={FAKE_TOKEN}",
        f'export DOPPLER_TOKEN="{FAKE_TOKEN}"',
        f"  DOPPLER_TOKEN='{FAKE_TOKEN}'",
        f"DOPPLER_TOKEN={FAKE_TOKEN}\r",
        f'export DOPPLER_TOKEN="{FAKE_TOKEN}"\r',
        f"# DOPPLER_TOKEN=commented-out\nDOPPLER_TOKEN={FAKE_TOKEN}",
        f"DOPPLER_TOKEN={FAKE_TOKEN}\nDOPPLER_TOKEN=second-line-ignored",
    ],
    ids=[
        "plain",
        "export-quoted",
        "indented-single",
        "crlf",
        "export-crlf",
        "comment-first",
        "first-wins",
    ],
)
def test_agent_containers_prd_uses_the_host_read_only_token_in_env_only(
    tmp_path: Path, token_line: str
) -> None:
    result, calls = run_task(
        tmp_path, project="agent-containers", config="prd", token_line=token_line
    )
    assert result.returncode == 0, result.stderr
    assert calls == [
        "secrets --only-names -p agent-containers -c prd --no-check-version",
        "token=match",
    ]
    assert FAKE_TOKEN not in result.stdout + result.stderr


def test_agent_containers_prd_without_the_token_file_fails_before_doppler(
    tmp_path: Path,
) -> None:
    result, calls = run_task(tmp_path, project="agent-containers", config="prd")
    assert result.returncode == 2
    assert "doppler-agents.env" in result.stderr
    assert calls == []


def test_agent_containers_prd_with_no_token_line_fails_before_doppler(
    tmp_path: Path,
) -> None:
    result, calls = run_task(
        tmp_path, project="agent-containers", config="prd", token_line="OTHER=1"
    )
    assert result.returncode == 2
    assert "no DOPPLER_TOKEN line" in result.stderr
    assert calls == []


def test_other_configs_use_the_cli_login_not_the_agents_token(tmp_path: Path) -> None:
    result, calls = run_task(
        tmp_path,
        project="agent-containers",
        config="dev",
        token_line=f"DOPPLER_TOKEN={FAKE_TOKEN}",
    )
    assert result.returncode == 0, result.stderr
    assert calls == [
        "secrets --only-names -p agent-containers -c dev --no-check-version",
        "token=none",
    ]


@pytest.mark.parametrize(
    ("project", "config", "has"),
    [
        ("-x", None, None),
        ("--scope=/tmp", None, None),
        ("dotfiles", "dev personal", None),
        ("Dotfiles", None, None),
        (None, "-c", None),
        (None, None, "lower_case"),
        (None, None, "--json"),
        ("dotfiles", "prd\n--scope=/x", None),
        ("agent-containers\n-x", None, None),
        (None, None, "FOO_BAR\n--json"),
    ],
)
def test_non_slug_values_never_reach_doppler(
    tmp_path: Path, project: str | None, config: str | None, has: str | None
) -> None:
    result, calls = run_task(tmp_path, project=project, config=config, has=has)
    assert result.returncode == 2
    assert result.stderr.startswith("secret:list: ")
    assert calls == []


@pytest.mark.parametrize(
    ("json_out", "rc", "has", "want"),
    [
        ('{"FOO_BAR":{}}', 0, "FOO_BAR", 0),
        ('{"FOO_BAR":{}}', 0, "MISSING_NAME", 1),
        ("", 1, "FOO_BAR", 2),
        ("not json", 0, "FOO_BAR", 2),
        ('["FOO_BAR"]', 0, "FOO_BAR", 2),
    ],
)
def test_has_prints_nothing_and_exits_by_presence(
    tmp_path: Path, json_out: str, rc: int, has: str, want: int
) -> None:
    result, calls = run_task(tmp_path, has=has, json_out=json_out, rc=rc)
    assert result.returncode == want, result.stderr
    assert result.stdout == ""
    assert (
        calls[0]
        == "secrets --only-names --json -p dotfiles -c dev_personal --no-check-version"
    )


def test_has_passes_doppler_errors_through_on_stderr(tmp_path: Path) -> None:
    result, _ = run_task(tmp_path, has="FOO_BAR", json_out="", rc=1)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "Doppler Error: shim access denied" in result.stderr
    assert "cannot list the Doppler names in dotfiles/dev_personal" in result.stderr


def test_agents_token_file_overrides_an_ambient_token_for_agent_containers_prd(
    tmp_path: Path,
) -> None:
    _, calls = run_task(
        tmp_path,
        project="agent-containers",
        config="prd",
        token_line=f"DOPPLER_TOKEN={FAKE_TOKEN}",
        ambient_token="ambient" + "-not-real",
    )
    assert calls[1] == "token=match"


def test_ambient_token_still_applies_to_other_configs(tmp_path: Path) -> None:
    _, calls = run_task(tmp_path, ambient_token="ambient" + "-not-real")
    assert calls[1] == "token=other"


def test_no_path_uses_the_owner_scope(tmp_path: Path) -> None:
    runs = (
        run_task(tmp_path),
        run_task(
            tmp_path,
            project="agent-containers",
            config="prd",
            token_line=f"DOPPLER_TOKEN={FAKE_TOKEN}",
        ),
        run_task(tmp_path, has="FOO_BAR"),
    )
    for _, calls in runs:
        assert calls and not any("--scope" in call for call in calls)
