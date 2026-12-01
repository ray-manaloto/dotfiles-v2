"""Live probe in tasks/hub/doctor judges running images by docker inspect Config.Image.

Docker 29 with the containerd snapshotter drops the sha256 digest from docker ps Image,
so the allowlist (tag@sha256:digest) can only be compared against Config.Image.
The probe is a python heredoc run over ssh; the test extracts the image-check segment
and runs it with stubbed docker calls.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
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
    monkeypatch: pytest.MonkeyPatch,
    ps_rows: list[tuple[str, str]],
    inspect: dict[str, str] | None = None,
    inspect_rc: int = 0,
) -> list[str]:
    """Run the errs segment of the live probe; inspect maps name -> Config.Image."""
    src = DOCTOR.read_text()
    body = src.split("python3 - <<'PY'", 1)[1]
    header, rest = body.split("\n\nerrs = []", 1)
    segment = "errs = []" + rest.split("\n\n\ndef status_of", 1)[0]
    monkeypatch.setenv("PC_HUB_TELEMETRY_ALLOWED", json.dumps(ALLOWED))
    ps_out = "".join(f"{n}\t{i}\n" for n, i in ps_rows)
    calls: list[list[str]] = []

    def check_output(cmd: list[str], **_: Any) -> str:
        assert cmd[:2] == ["docker", "ps"]
        return ps_out

    def run(cmd: list[str], **_: Any) -> Any:
        calls.append(cmd)
        assert cmd[:2] == ["docker", "inspect"], cmd
        out = "".join(f"/{n}\t{i}\n" for n, i in (inspect or {}).items())
        return SimpleNamespace(returncode=inspect_rc, stdout=out, stderr="")

    ns: dict[str, Any] = {}
    exec(header, ns)
    ns["subprocess"] = SimpleNamespace(check_output=check_output, run=run)
    exec(segment, ns)
    # One batched inspect call covers every running allowlisted container.
    assert len(calls) <= 1
    return ns["errs"]


def _ps_without_digest() -> list[tuple[str, str]]:
    return [(n, ref.partition("@")[0]) for n, ref in ALLOWED.items()]


def test_docker29_ps_drops_digest_but_config_image_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _probe(monkeypatch, _ps_without_digest(), dict(ALLOWED)) == []


def test_config_image_with_different_digest_is_red(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inspect = dict(ALLOWED)
    inspect["pc-hub-lgtm"] = f"grafana/otel-lgtm:0.41.2@{OTHER}"
    errs = _probe(monkeypatch, _ps_without_digest(), inspect)
    assert len(errs) == 1 and "pc-hub-lgtm runs unexpected image" in errs[0]


def test_config_image_without_digest_is_red(monkeypatch: pytest.MonkeyPatch) -> None:
    inspect = dict(ALLOWED)
    inspect["pc-hub-otelcol"] = ALLOWED["pc-hub-otelcol"].partition("@")[0]
    errs = _probe(monkeypatch, _ps_without_digest(), inspect)
    assert len(errs) == 1 and "pc-hub-otelcol runs unexpected image" in errs[0]


def test_inspect_failure_is_red(monkeypatch: pytest.MonkeyPatch) -> None:
    errs = _probe(monkeypatch, _ps_without_digest(), {}, inspect_rc=1)
    assert errs
    assert all("pc-hub" in e or "inspect" in e for e in errs)


def test_inspect_missing_a_container_is_red(monkeypatch: pytest.MonkeyPatch) -> None:
    inspect = dict(ALLOWED)
    del inspect["pc-hub-telemetry-gate"]
    errs = _probe(monkeypatch, _ps_without_digest(), inspect)
    assert any("pc-hub-telemetry-gate" in e for e in errs)


def test_inspect_error_with_partial_stdout_stays_red(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errs = _probe(monkeypatch, _ps_without_digest(), dict(ALLOWED), inspect_rc=1)
    assert errs


def test_forbidden_sweep_still_covers_ps_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [*_ps_without_digest(), ("rogue", "grafana/loki:3")]
    errs = _probe(monkeypatch, rows, dict(ALLOWED))
    assert any(e.startswith("forbidden running container: rogue") for e in errs)


def test_no_allowlisted_container_running_makes_no_inspect_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _probe(monkeypatch, [("beszel", "henrygd/beszel:0.1")], {}) == []
