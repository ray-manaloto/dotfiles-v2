"""Unit fixtures for lib/pc_hub/lifecycle.py: manifest staging, the B1 <-> B2 switch order and rollback.

The module takes an injectable runner, so the command order and the failure handling run here without
Docker or a pc host.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from pc_hub import lifecycle as lc
from pc_hub.config import check_telemetry_mode

B2_CADDY = "# Telemetry B2 OTLP/HTTP ingest\nhandle /otel/* {}\n"
B1_CADDY = "# front door only\n"
IMAGES = {"caddy": "caddy:test", "otelcol": "otelcol:test"}


def _release_tree(root: Path) -> list[dict[str, Any]]:
    (root / "lgtm" / "dashboards").mkdir(parents=True)
    (root / "compose.yaml").write_text("name: pc-hub\n")
    (root / "Caddyfile").write_text(B2_CADDY)
    (root / "Caddyfile.b1").write_text(B1_CADDY)
    (root / "lgtm" / "dashboards" / "d.json").write_text("{}")
    return lc.build_manifest(
        root, ["compose.yaml", "Caddyfile", "Caddyfile.b1", "lgtm"]
    )


def test_manifest_lists_every_file_with_bytes_mode_and_digest(tmp_path: Path) -> None:
    manifest = _release_tree(tmp_path)
    assert [m["path"] for m in manifest] == [
        "Caddyfile",
        "Caddyfile.b1",
        "compose.yaml",
        "lgtm/dashboards/d.json",
    ]
    assert all(
        m["mode"] == "0644" and m["bytes"] > 0 and len(m["sha256"]) == 64
        for m in manifest
    )


def test_verify_tree_rejects_extra_override_changed_and_linked_files(
    tmp_path: Path,
) -> None:
    src, staged = tmp_path / "src", tmp_path / "staged"
    manifest = _release_tree(src)
    _release_tree(staged)
    lc.normalize_modes(staged, manifest)
    assert lc.verify_tree(staged, manifest) == []
    (staged / "extra.txt").write_text("x")
    (staged / "compose.override.yaml").write_text("services: {}\n")
    (staged / "Caddyfile").write_text("tampered\n")
    os.symlink("/etc/passwd", staged / "link")
    errors = " | ".join(lc.verify_tree(staged, manifest))
    assert "extra.txt: not in the manifest" in errors
    assert "compose.override.yaml: override or stray file" in errors
    assert "Caddyfile:" in errors and "link: symlink" in errors


def test_effective_compose_check_reports_field_names_never_values() -> None:
    cfg = {
        "services": {
            "lgtm": {
                "image": "evil:latest",
                "platform": "linux/amd64",
                "ports": [{"host_ip": "0.0.0.0", "published": "3000", "target": 3000}],
                "networks": {"telemetry": {}},
                "environment": {"GF_SECURITY_ADMIN_PASSWORD": "hunter" + "2" * 24},
                "privileged": True,
            }
        }
    }
    want = {
        "lgtm": {
            "image": "ok",
            "platform": "linux/amd64",
            "ports": [],
            "networks": ["telemetry"],
        }
    }
    errors = lc.check_effective_compose(cfg, want)
    joined = " ".join(errors)
    assert (
        "image differs" in joined
        and "published ports differ" in joined
        and "privileged" in joined
    )
    assert "hunter2" not in joined and "evil" not in joined


class FakeHost:
    """Records every command; models which Caddyfile is live so route probes reflect the active mode."""

    def __init__(self, ctx_dir: Path, fail: set[str] | None = None) -> None:
        self.state = ctx_dir
        self.fail = fail or set()
        self.calls: list[str] = []

    def mode(self) -> str:
        active = self.state / "caddy" / "Caddyfile"
        return (
            "b2"
            if active.is_file() and lc.B2_ROUTE_MARKER in active.read_text()
            else "b1"
        )

    def __call__(self, argv: list[str], **_kw: Any) -> lc.Result:
        line = " ".join(argv)
        self.calls.append(line)
        for token in self.fail:
            if token in line:
                return lc.Result(1, "")
        if argv[:2] == ["docker", "inspect"]:
            return lc.Result(0, "true false")
        if "api/health" in line:
            return lc.Result(0, "ok")
        if argv[0] == "curl" and "/v1/logs" in line:
            return lc.Result(0, "401")
        if argv[0] == "curl" and line.endswith("/grafana"):
            if self.mode() == "b2":
                return lc.Result(0, "Tailscale-User-Login header required\n401")
            return lc.Result(0, "not found\n404")
        if argv[0] == "curl" and line.endswith("/healthz"):
            return lc.Result(0, "ok\n200")
        return lc.Result(0, "")


def _ctx(tmp_path: Path, fail: set[str] | None = None) -> tuple[lc.Ctx, FakeHost]:
    state = tmp_path / "state"
    release = state / "releases" / "r1"
    release.mkdir(parents=True)
    (release / "Caddyfile").write_text(B2_CADDY)
    (release / "Caddyfile.b1").write_text(B1_CADDY)
    os.symlink("releases/r1", state / "stack")
    host = FakeHost(state, fail)
    ctx = lc.Ctx(state_dir=state, runner=host, sleep=lambda _s: None)
    lc.ensure_active_caddyfile(ctx)
    return ctx, host


def _index(calls: list[str], needle: str, start: int = 0) -> int:
    for i in range(start, len(calls)):
        if needle in calls[i]:
            return i
    raise AssertionError(f"{needle!r} not found after {start}: {calls}")


def test_fresh_host_is_seeded_with_b1_and_mode_follows_the_active_caddyfile(
    tmp_path: Path,
) -> None:
    ctx, _host = _ctx(tmp_path)
    assert lc.current_mode(ctx.state_dir) == "b1"
    assert ctx.active_caddyfile.read_text() == B1_CADDY
    lc.swap_caddyfile(ctx, "b2")
    assert lc.current_mode(ctx.state_dir) == "b2"


def test_activate_b2_orders_lgtm_then_otelcol_then_caddy_and_touches_only_telemetry(
    tmp_path: Path,
) -> None:
    ctx, host = _ctx(tmp_path)
    lc.activate_b2(ctx)
    calls = host.calls
    lgtm = _index(calls, "compose -f")
    assert "up -d lgtm" in calls[lgtm]
    health = _index(calls, "api/health", lgtm)
    otel = _index(calls, "up -d otelcol", health)
    gate = _index(calls, "up -d telemetry-gate", otel)
    restart = _index(calls, "docker restart pc-hub-caddy", gate)
    assert lgtm < health < otel < gate < restart
    assert lc.current_mode(ctx.state_dir) == "b2"
    joined = "\n".join(calls)
    # Shared services are never named, and no full `up --remove-orphans` ever runs for a mode switch.
    assert "--remove-orphans" not in joined and "docker compose down" not in joined
    for shared in ("beszel", "searxng", "valkey", "scrutiny"):
        assert shared not in joined
    assert [c for c in calls if "restart" in c] == ["docker restart pc-hub-caddy"]


def test_activate_b2_failure_restores_b1_automatically(tmp_path: Path) -> None:
    ctx, host = _ctx(tmp_path, fail={"up -d otelcol"})
    with pytest.raises(lc.LifecycleError, match="B1 restored"):
        lc.activate_b2(ctx)
    assert lc.current_mode(ctx.state_dir) == "b1"
    assert ctx.active_caddyfile.read_text() == B1_CADDY
    joined = "\n".join(host.calls)
    assert (
        "docker stop -t 120 pc-hub-lgtm" in joined
        and "docker rm -f pc-hub-otelcol" in joined
    )


def test_rollback_orders_caddy_then_gate_then_collector_drain_then_lgtm(
    tmp_path: Path,
) -> None:
    ctx, host = _ctx(tmp_path)
    lc.swap_caddyfile(ctx, "b2")
    lc.rollback_b1(ctx)
    calls = host.calls
    caddy = _index(calls, "docker restart pc-hub-caddy")
    gate = _index(calls, "docker stop -t 10 pc-hub-telemetry-gate", caddy)
    otel = _index(calls, "docker stop -t 90 pc-hub-otelcol", gate)
    lgtm = _index(calls, "docker stop -t 120 pc-hub-lgtm", otel)
    assert caddy < gate < otel < lgtm
    assert lc.current_mode(ctx.state_dir) == "b1"
    # Containers are removed (B1 means absent) but no volume or data path is ever deleted.
    joined = "\n".join(calls)
    assert (
        "rm -f pc-hub-lgtm" in joined
        and "volume" not in joined
        and "lgtm_data" not in joined
    )


def test_refresh_caddy_restarts_only_when_the_active_bytes_changed(
    tmp_path: Path,
) -> None:
    ctx, host = _ctx(tmp_path)
    assert lc.refresh_caddy(ctx, "b1", 8880) is False
    assert not any("restart" in c for c in host.calls)
    (ctx.stack / "Caddyfile.b1").write_text(B1_CADDY + "# changed\n")
    assert lc.refresh_caddy(ctx, "b1", 8880) is True
    assert host.calls.count("docker restart pc-hub-caddy") == 1


def _stage(
    tmp_path: Path, fail: set[str]
) -> tuple[Path, Path, list[dict[str, Any]], FakeHost]:
    state = tmp_path / "state"
    src = tmp_path / "src"
    manifest = _release_tree(src)
    incoming = state / "releases" / ".incoming"
    incoming.mkdir(parents=True)
    for m in manifest:
        dst = incoming / m["path"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes((src / m["path"]).read_bytes())
    return state, incoming, manifest, FakeHost(state, fail)


def test_stage_release_publishes_a_validated_release_without_switching(
    tmp_path: Path,
) -> None:
    state, incoming, manifest, host = _stage(tmp_path, set())
    rid = lc.stage_release(state, incoming, manifest, host, IMAGES)
    assert (
        state / "releases" / rid / "compose.yaml"
    ).is_file() and not incoming.exists()
    assert not (state / "stack").exists()
    joined = "\n".join(host.calls)
    assert "config --quiet" in joined and "caddy validate" in joined


@pytest.mark.parametrize("failing", ["config --quiet", "caddy validate"])
def test_failed_validation_keeps_the_old_stack_active(
    tmp_path: Path, failing: str
) -> None:
    state, incoming, manifest, host = _stage(tmp_path, {failing})
    old = state / "releases" / "old"
    old.mkdir(parents=True)
    os.symlink("releases/old", state / "stack")
    with pytest.raises(lc.LifecycleError, match="candidate release rejected"):
        lc.stage_release(state, incoming, manifest, host, IMAGES)
    assert os.readlink(state / "stack") == "releases/old"
    assert not incoming.exists()
    assert [p.name for p in (state / "releases").iterdir()] == ["old"]


def test_extra_file_in_the_candidate_is_rejected_before_any_validation_runs(
    tmp_path: Path,
) -> None:
    state, incoming, manifest, host = _stage(tmp_path, set())
    (incoming / "compose.override.yaml").write_text("services: {}\n")
    with pytest.raises(lc.LifecycleError, match="override or stray file"):
        lc.stage_release(state, incoming, manifest, host, IMAGES)
    assert not (state / "releases" / lc.release_id(manifest)).exists()


def test_switch_stack_migrates_a_legacy_directory_and_returns_the_previous_target(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    (state / "stack").mkdir(parents=True)
    (state / "stack" / "compose.yaml").write_text("name: pc-hub\n")
    (state / "releases" / "new").mkdir(parents=True)
    previous = lc.switch_stack(state, "new")
    assert previous is not None and previous.startswith("releases/legacy-")
    assert os.readlink(state / "stack") == "releases/new"
    assert (state / previous / "compose.yaml").is_file()


def test_doctor_judges_b1_clean_and_b1_with_leftover_telemetry() -> None:
    clean = {
        "containers": {},
        "listeners": ["127.0.0.1:8880"],
        "state_dir": "/s",
        "network_peers": {},
    }
    assert check_telemetry_mode("b1", clean) == []
    dirty = {
        "containers": {"pc-hub-lgtm": {"status": "running"}},
        "listeners": ["127.0.0.1:14318"],
        "state_dir": "/s",
    }
    errors = " ".join(check_telemetry_mode("b1", dirty))
    assert "pc-hub-lgtm absent" in errors and "no telemetry listeners" in errors
    assert check_telemetry_mode("b2", clean) != []


def test_scrutiny_wildcard_bind_is_rejected_in_either_mode() -> None:
    facts = {"containers": {}, "listeners": ["0.0.0.0:8087"], "state_dir": "/s"}
    assert any("Scrutiny" in e for e in check_telemetry_mode("b1", facts))
