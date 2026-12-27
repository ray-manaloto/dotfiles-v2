"""Behavioural tests for the forced command guarding the pc hub's Mac pull key (#218)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PULL_GATE = REPO_ROOT / "unix/home/.config/mise/assets/agentsview/pull-gate.sh"

# The pinned AgentsView internal/sshremote probeScript, serveScript and installScript are sent as `sh -c '<script>'`.
_AV_BIN = "$HOME/.cache/agentsview/bin"
_AV_MISSING = 'echo "agentsview is no longer installed on the remote" >&2; exit 69'
_AV_CASE = (
    "v0.2[3-9]*|0.2[3-9]*|v0.[3-9][0-9]*|0.[3-9][0-9]*|"
    "v0.[1-9][0-9][0-9]*|0.[1-9][0-9][0-9]*|v[1-9]*.*|[1-9]*.*"
)


def _av_probe(ids: list[str]) -> str:
    return "; ".join(
        [
            f'bin="{_AV_BIN}"',
            'echo "os=$(uname -s)"',
            'echo "arch=$(uname -m)"',
            f"for id in {' '.join(ids)}; do "
            'if [ -x "$bin/$id/agentsview" ] && '
            'out=$("$bin/$id/agentsview" remote-sync probe 2>/dev/null) && '
            'touch "$bin/$id/.last-used" 2>/dev/null; then '
            'printf "cached %s %s" "$id" "$out"; echo; fi; done',
            "if command -v agentsview >/dev/null 2>&1; then "
            'v=$(agentsview version </dev/null 2>/dev/null) || v=""; '
            f'case "${{v#agentsview }}" in {_AV_CASE}) '
            "if out=$(agentsview remote-sync probe </dev/null 2>/dev/null); then "
            'printf "path %s" "$out"; echo; fi;; esac; fi',
        ]
    )


def _av_serve(op: str, ident: str | None) -> str:
    if ident is None:
        present, binary = "command -v agentsview >/dev/null 2>&1", "agentsview"
    else:
        path = f'"{_AV_BIN}/{ident}/agentsview"'
        present, binary = f"[ -e {path} ]", path
    return f"if {present}; then exec {binary} remote-sync serve --op {op}; fi; {_AV_MISSING}"


def _av_install(ident: str) -> str:
    return "; ".join(
        [
            "set -eu",
            f'bin="{_AV_BIN}"',
            f'id="{ident}"',
            'mkdir -p "$bin"',
            'tmp=$(mktemp -d "$bin/.tmp-XXXXXX")',
            'tar -xzf - -C "$tmp"',
            '"$tmp/agentsview" remote-sync probe >/dev/null',
        ]
    )


def _gate(
    script: str | None, *, home: Path, raw: str | None = None
) -> subprocess.CompletedProcess[str]:
    env = {"PATH": f"{home}/bin:/usr/bin:/bin", "HOME": str(home)}
    if raw is not None:
        env["SSH_ORIGINAL_COMMAND"] = raw
    elif script is not None:
        env["SSH_ORIGINAL_COMMAND"] = f"sh -c '{script}'"
    return subprocess.run(
        ["/bin/bash", str(PULL_GATE)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )


@pytest.fixture
def gate_home(tmp_path: Path) -> Path:
    """A HOME whose PATH `agentsview` is a stub that echoes its argv."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "agentsview"
    stub.write_text(
        '#!/bin/sh\nif [ "$1" = version ]; then echo "agentsview v0.50.0"; exit 0; fi\n'
        'echo "STUB $*"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return tmp_path


def test_pull_gate_is_executable() -> None:
    assert PULL_GATE.stat().st_mode & 0o111


def test_pull_gate_allows_exactly_the_agentsview_sync_commands(gate_home: Path) -> None:
    probe = _gate(_av_probe(["v0.49.1", "v0.49.1-abcdef0123456789"]), home=gate_home)
    assert probe.returncode == 0, probe.stderr
    assert "os=" in probe.stdout
    assert "arch=" in probe.stdout
    assert "path STUB remote-sync probe" in probe.stdout
    for op in ("targets", "manifest", "archive", "origin-metadata"):
        served = _gate(_av_serve(op, None), home=gate_home)
        assert served.returncode == 0, served.stderr
        assert served.stdout.strip() == f"STUB remote-sync serve --op {op}"
    # Cached form is accepted (the binary is absent here, so the script's own exit 69 shows).
    cached = _gate(_av_serve("targets", "v0.49.1"), home=gate_home)
    assert cached.returncode == 69
    assert "no longer installed" in cached.stderr


@pytest.mark.parametrize(
    "script",
    [
        "echo PWNED",
        "id",
        "uname -s",
        _av_install("v0.49.1"),
        _av_serve("targets", None) + "; id",
        _av_serve("evil", None),
        _av_serve("targets", "../../../tmp/x"),
        _av_serve("targets", "v0.49.1/../x"),
        _av_serve("targets", ".hidden"),
        _av_probe(["v0.49.1; id"]),
        _av_probe(["a", "b", "c", "d", "e"]),
        _av_probe(["$(id)"]),
        _av_probe([]),
        _av_probe(["v0.49.1"]) + "; id",
        "exec agentsview remote-sync serve --op targets",
    ],
)
def test_pull_gate_refuses_everything_else(gate_home: Path, script: str) -> None:
    refused = _gate(script, home=gate_home)
    assert refused.returncode == 77
    assert refused.stdout == ""
    assert "agentsview-pull-gate: refused" in refused.stderr


@pytest.mark.parametrize(
    "raw",
    [None, "", "echo PWNED", "sh -c 'echo PWNED'; id", "bash -c 'id'", "sh -c 'a'b'"],
)
def test_pull_gate_refuses_non_sh_c_forms(gate_home: Path, raw: str | None) -> None:
    refused = _gate(None, raw=raw, home=gate_home)
    assert refused.returncode == 77
    assert refused.stdout == ""
