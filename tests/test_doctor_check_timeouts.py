"""container:up mirrors the groups of the guest before it starts Tailscale."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_container_up_mirrors_runtime_supplementary_groups_before_tailscale() -> None:
    text = (ROOT / "tasks" / "container" / "up").read_text(encoding="utf-8")
    body = text.split("ensure_tailscale_container() {", 1)[1]
    assert "ensure_runtime_supplementary_groups" in body.split("ready=0", 1)[1][:200]
    # Under --pid host the guest main process is not PID 1; read its own status.
    assert "/proc/${GUEST_MAIN_PID}/status" in text and "usermod -aG" in text
    assert "/proc/1/status" not in text
