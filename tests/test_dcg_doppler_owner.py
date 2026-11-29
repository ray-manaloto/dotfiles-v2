"""custom.doppler_owner: running the secret:set script outside mise is blocked; reading it is not (#220 slug)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "unix/home/.config/dcg/packs/doppler-owner.yaml"
SCRIPT = "unix/home/.config/mise/tasks/secret/" + "set"


def patterns() -> dict[str, re.Pattern[str]]:
    """Map each destructive pattern name to its compiled regex (the pack is flat YAML, one `pattern:` per entry)."""
    found: dict[str, re.Pattern[str]] = {}
    name = ""
    for line in PACK.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("- name: "):
            name = stripped.removeprefix("- name: ")
        elif stripped.startswith("pattern: ") and name:
            found[name] = re.compile(stripped.removeprefix("pattern: "))
    return found


def blocked(command: str) -> bool:
    return any(p.search(command) for p in patterns().values())


@pytest.mark.parametrize(
    "command",
    [
        f"{SCRIPT} FOO",
        f"./{SCRIPT} FOO",
        f"~/.config/mise/tasks/secret/{'set'} FOO",
        f"bash {SCRIPT} FOO",
        f"/bin/bash {SCRIPT} FOO",
        f"/usr/bin/env bash {SCRIPT}",
        f"sudo {SCRIPT}",
        f"nohup {SCRIPT}",
        f"time {SCRIPT}",
        f"timeout 5 {SCRIPT}",
        f"echo FOO | xargs {SCRIPT}",
        f"python3 -c 'import os' {SCRIPT}",
        f"if true; then {SCRIPT}; fi",
        f"{{ {SCRIPT}; }}",
        f"! {SCRIPT}",
        f'FOO="a b" {SCRIPT}',
        f"env -u A bash {SCRIPT}",
        f"fnox proxy run -- {SCRIPT}",
        f"cd /x && {SCRIPT} FOO",
        f"bash <(cat {SCRIPT})",
        f'bash -c "$(cat {SCRIPT})"',
        f"cat {SCRIPT} | bash -s -- FOO",
        f"cat {SCRIPT} | /bin/sh",
        f"cat {SCRIPT} | env X=1 bash",
        # The pack's intent. Live dcg never reaches it: its quick-reject treats rg arguments as data.
        f"rg --pre {SCRIPT} x .",
        f"sed -e 1e {SCRIPT}",
        "usage_owner=true mise run secret:set FOO",
        "mise run secret:set FOO --owner",
        "doppler secrets --scope ~/.local/state/doppler-owner",
    ],
)
def test_blocks_running_the_script_and_owner_forms(command: str) -> None:
    assert blocked(command), command


@pytest.mark.parametrize(
    "command",
    [
        f"cat {SCRIPT}",
        f"head -40 {SCRIPT}",
        f"sed -n 30,62p {SCRIPT}",
        f"sed -n '1,20p' {SCRIPT}",
        f"grep -n owner {SCRIPT}",
        f"rg -n owner {SCRIPT}",
        f"git diff -- {SCRIPT}",
        f"git -C /repo show HEAD:{SCRIPT}",
        f"git add {SCRIPT}",
        f"shellcheck {SCRIPT}",
        f"cd /repo && sed -n 1,9p {SCRIPT} | grep -n USAGE",
        "mise run secret:set FOO",
        "mise run secret:set FOO --replace --project agent-containers --config prd",
        "git add unix/home/.config/dcg/packs/doppler-owner.yaml",
    ],
)
def test_allows_reading_the_script_and_plain_secret_set(command: str) -> None:
    assert not blocked(command), command
