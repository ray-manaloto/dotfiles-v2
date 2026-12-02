"""Live probe in tasks/hub/doctor must ask docker ps for untruncated images.

Docker 29 drops the sha256 digest from the docker ps Image column unless --no-trunc is
passed, while the allowlist holds tag@sha256:digest. The probe is a python heredoc run
over ssh, so the test extracts the errs segment and runs it with a stubbed docker whose
docker ps honours --no-trunc the way Docker 29 does.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

DOCTOR = Path(__file__).resolve().parents[1] / "tasks" / "hub" / "doctor"

DIGEST = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
ALLOWED = {
    "pc-hub-otelcol": f"otel/opentelemetry-collector-contrib:0.166.0@{DIGEST}",
    "pc-hub-lgtm": f"grafana/otel-lgtm:0.41.2@{DIGEST}",
    "pc-hub-telemetry-gate": f"caddy:2.11.9-alpine@{DIGEST}",
}


def _probe(
    monkeypatch: pytest.MonkeyPatch, actual: dict[str, str]
) -> tuple[list[str], list[list[str]]]:
    """Run the errs segment; actual maps name -> full image (Config.Image)."""
    src = DOCTOR.read_text()
    body = src.split("python3 - <<'PY'", 1)[1]
    header, rest = body.split("\n\nerrs = []", 1)
    segment = "errs = []" + rest.split("\n\n\ndef status_of", 1)[0]
    monkeypatch.setenv("PC_HUB_TELEMETRY_ALLOWED", json.dumps(ALLOWED))
    calls: list[list[str]] = []

    def check_output(cmd: list[str], **_: Any) -> str:
        calls.append(cmd)
        assert cmd[:2] == ["docker", "ps"]
        keep_digest = "--no-trunc" in cmd
        return "".join(
            f"{n}\t{i if keep_digest else i.partition('@')[0]}\n"
            for n, i in actual.items()
        )

    ns: dict[str, Any] = {}
    exec(header, ns)
    ns["subprocess"] = type("S", (), {"check_output": staticmethod(check_output)})
    exec(segment, ns)
    return ns["errs"], calls


def test_docker29_pinned_images_are_green_with_no_trunc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errs, calls = _probe(monkeypatch, dict(ALLOWED))
    assert errs == []
    assert "--no-trunc" in calls[0]


def test_wrong_digest_stays_red(monkeypatch: pytest.MonkeyPatch) -> None:
    actual = dict(ALLOWED)
    actual["pc-hub-lgtm"] = f"grafana/otel-lgtm:0.41.2@{OTHER}"
    errs, _ = _probe(monkeypatch, actual)
    assert len(errs) == 1 and "pc-hub-lgtm runs unexpected image" in errs[0]


def test_missing_digest_stays_red(monkeypatch: pytest.MonkeyPatch) -> None:
    actual = dict(ALLOWED)
    actual["pc-hub-otelcol"] = ALLOWED["pc-hub-otelcol"].partition("@")[0]
    errs, _ = _probe(monkeypatch, actual)
    assert len(errs) == 1 and "pc-hub-otelcol runs unexpected image" in errs[0]


def test_forbidden_sweep_still_covers_ps_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actual = {**ALLOWED, "rogue": "grafana/loki:3"}
    errs, _ = _probe(monkeypatch, actual)
    assert any(e.startswith("forbidden running container: rogue") for e in errs)
