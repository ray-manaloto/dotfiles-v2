"""Guest sync paths fail fast, with the remedy, when the guest mise is older than the checkout min_version."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# (script, remedy task named in the message)
SCRIPTS = [
    ("tasks/pc/sync", "pc:up"),
    ("tasks/vm/sync", "vm:up"),
    ("tasks/container/sync", "container:up"),
    ("tasks/hub/up", "pc:up"),
]
# The shipped invocation line per script: the config path read and the remedy named.
CALLS = {
    "tasks/pc/sync": 'mise_floor_guard /usr/local/bin/mise "$checkout/unix/home/.config/mise/config.toml" pc:up',
    "tasks/vm/sync": 'mise_floor_guard /usr/local/bin/mise "${co}/unix/home/.config/mise/config.toml" vm:up',
    "tasks/container/sync": 'mise_floor_guard mise /workspace/unix/home/.config/mise/config.toml "container:up $4"',
    "tasks/hub/up": 'mise_floor_guard mise "${REMOTE_HOME}/.config/mise/config.toml" pc:up',
}
# The first guest mise use that the guard must precede.
FIRST_MISE = {
    "tasks/pc/sync": 'target="$checkout/',
    "tasks/vm/sync": 'if [[ -e "${HOME}/.config/mise"',
    "tasks/container/sync": 'MISE_LOCKED=1 /bin/bash -c "$3"',
    "tasks/hub/up": 'MISE_YES=1 mise -C "${REMOTE_HOME}" install',
}
BLOCK = re.compile(r"# mise-floor-guard:begin\n(.*?)# mise-floor-guard:end", re.S)


def _function(rel: str) -> str:
    text = (ROOT / rel).read_text(encoding="utf-8")
    match = BLOCK.search(text)
    assert match, f"{rel} lacks the mise-floor-guard block"
    body = "\n".join(
        line
        for line in match.group(1).splitlines()
        if not line.lstrip().startswith("mise_floor_guard ")
    )
    # The Linux image provides tomllib in system Python. Use the test interpreter on macOS.
    return (
        body.replace("/usr/bin/python3", f'"{sys.executable}"')
        if sys.platform == "darwin"
        else body
    )


def _run(
    tmp_path: Path, rel: str, have: str, need: str, remedy: str
) -> subprocess.CompletedProcess[str]:
    fake = tmp_path / "mise"
    fake.write_text(
        f'#!/bin/sh\necho "{have} linux-x64 (2026-01-01)"\n', encoding="utf-8"
    )
    fake.chmod(0o755)
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'min_version = "{need}"\n', encoding="utf-8")
    script = (
        f'{_function(rel)}\nmise_floor_guard "{fake}" "{cfg}" {remedy}\necho passed\n'
    )
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize(("rel", "remedy"), SCRIPTS)
def test_old_guest_fails_fast_with_remedy(
    tmp_path: Path, rel: str, remedy: str
) -> None:
    res = _run(tmp_path, rel, "2026.11.16", "2026.12.0", remedy)
    assert res.returncode == 5
    assert "passed" not in res.stdout
    assert (
        f"guest mise 2026.11.16 < 2026.12.0: run mise run {remedy} first" in res.stderr
    )


@pytest.mark.parametrize(("rel", "remedy"), SCRIPTS)
@pytest.mark.parametrize("have", ["2026.12.0", "2026.12.1", "2027.1.0"])
def test_current_guest_passes(tmp_path: Path, rel: str, remedy: str, have: str) -> None:
    res = _run(tmp_path, rel, have, "2026.12.0", remedy)
    assert (res.returncode, res.stdout.strip()) == (0, "passed")


@pytest.mark.parametrize(("rel", "remedy"), SCRIPTS)
def test_missing_config_does_not_exit_silently(
    tmp_path: Path, rel: str, remedy: str
) -> None:
    fake = tmp_path / "mise"
    fake.write_text(
        '#!/bin/sh\necho "2026.11.16 linux-x64 (2026-01-01)"\n', encoding="utf-8"
    )
    fake.chmod(0o755)
    script = f'{_function(rel)}\nmise_floor_guard "{fake}" "{tmp_path}/absent.toml" {remedy}\necho passed\n'
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    if rel == "tasks/container/sync":
        assert res.returncode != 0
        assert "cannot read guest mise version floor" in res.stderr
    else:
        assert (res.returncode, res.stdout.strip()) == (0, "passed")


@pytest.mark.parametrize(("rel", "remedy"), SCRIPTS)
def test_shipped_call_site(rel: str, remedy: str) -> None:
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert CALLS[rel] in text
    assert text.index(CALLS[rel]) < text.index(FIRST_MISE[rel])
    assert text.count("mise-floor-guard:begin") == 1
    assert remedy in CALLS[rel]
