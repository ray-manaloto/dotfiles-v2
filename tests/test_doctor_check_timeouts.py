"""Regression: every `mise doctor project` check declares an explicit timeout.

mise's default per-check timeout is 10s. Under the parallel lock-step sync load, cheap checks such as
`mise task validate` exceeded it inside the ctr-mac container, failed `env:doctor`, and kept
`sync:all` from ever recording a last-success.
"""

from __future__ import annotations

import re
from pathlib import Path

from mise_config_files import merged_config, project_config_paths

ROOT = Path(__file__).resolve().parents[1]
MIN_SECONDS = 30


def _seconds(value: str) -> int:
    match = re.fullmatch(r"(\d+)(s|m)", value)
    assert match, f"unparsable timeout {value!r}"
    return int(match[1]) * (60 if match[2] == "m" else 1)


def test_every_project_doctor_check_declares_a_timeout_of_at_least_30s() -> None:
    data = merged_config(project_config_paths(ROOT))
    checks = data["doctor"]["checks"]
    assert checks, "no [doctor.checks.*] tables found"
    bad = {
        name: check.get("timeout")
        for name, check in checks.items()
        if "timeout" not in check or _seconds(check["timeout"]) < MIN_SECONDS
    }
    assert not bad, f"doctor checks without a timeout >= {MIN_SECONDS}s: {bad}"


def test_container_up_mirrors_runtime_supplementary_groups_before_tailscale() -> None:
    text = (ROOT / "tasks" / "container" / "up").read_text(encoding="utf-8")
    body = text.split("ensure_tailscale_container() {", 1)[1]
    assert "ensure_runtime_supplementary_groups" in body.split("ready=0", 1)[1][:200]
    # Under --pid host the guest main process is not PID 1; read its own status.
    assert "/proc/${GUEST_MAIN_PID}/status" in text and "usermod -aG" in text
    assert "/proc/1/status" not in text
