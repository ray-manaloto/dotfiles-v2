"""Unit fixtures for lib/pc_hub/lifecycle.py: manifest staging, the B1 <-> B2 switch order and rollback.

The module takes an injectable runner, so the command order and the failure handling run here without
Docker or a pc host.
"""

from __future__ import annotations

import ast
import fcntl
import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from pc_hub import lifecycle as lc
from pc_hub.config import check_telemetry_mode

B2_CADDY = "# Telemetry B2 OTLP/HTTP ingest\nhandle /otel/* {}\n"
B1_CADDY = "# front door only\n"
IMAGES = {"caddy": "caddy:test", "otelcol": "otelcol:test"}


def test_remote_lifecycle_parses_with_system_python_39() -> None:
    ast.parse(Path(lc.__file__).read_text(), feature_version=(3, 9))


@pytest.fixture(autouse=True)
def _stub_lgtm_auth_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    producer = "fixture" + "-producer-" + "a1" * 20
    hop = "fixture" + "-hop-" + "b2" * 20
    monkeypatch.setattr(
        lc,
        "_http_otlp_status",
        lambda _url, token: (
            401 if token == producer.encode() else 200 if token == hop.encode() else 401
        ),
    )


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
    admin_password = "fixture" + "-grafana-admin-" + "2" * 24
    cfg = {
        "services": {
            "lgtm": {
                "image": "evil:latest",
                "platform": "linux/amd64",
                "ports": [{"host_ip": "0.0.0.0", "published": "3000", "target": 3000}],
                "networks": {"telemetry": {}},
                "environment": {"GF_SECURITY_ADMIN_PASSWORD": admin_password},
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
    assert admin_password not in joined and "evil" not in joined


def test_effective_compose_requires_exact_read_only_credential_file_bindings(
    tmp_path: Path,
) -> None:
    credential_dir = tmp_path / "telemetry-secrets"

    def mount_targets(root: str, filenames: tuple[str, ...]) -> dict[str, str]:
        return {f"{root}/{filename}": filename for filename in filenames}

    expected = {
        "otelcol": {
            "image": "otelcol:test",
            "platform": "linux/amd64",
            "ports": [],
            "networks": ["telemetry"],
            "credential_mounts": mount_targets(
                "/run/secrets", ("otel_ingest_token", "otel_hop_token")
            ),
        },
        "lgtm": {
            "image": "lgtm:test",
            "platform": "linux/amd64",
            "ports": [],
            "networks": ["telemetry"],
            "credential_mounts": mount_targets(
                "/run/pc-hub-secrets",
                (
                    "otel_hop_token",
                    "grafana_admin_password",
                    "grafana_viewer_password",
                ),
            ),
        },
    }

    def volume(filename: str, mount_root: str) -> dict[str, object]:
        return {
            "type": "bind",
            "source": str(credential_dir / filename),
            "target": f"{mount_root}/{filename}",
            "read_only": True,
        }

    good = {
        "services": {
            "otelcol": {
                "image": "otelcol:test",
                "platform": "linux/amd64",
                "ports": [],
                "networks": {"telemetry": {}},
                "volumes": [
                    volume("otel_ingest_token", "/run/secrets"),
                    volume("otel_hop_token", "/run/secrets"),
                ],
            },
            "lgtm": {
                "image": "lgtm:test",
                "platform": "linux/amd64",
                "ports": [],
                "networks": {"telemetry": {}},
                "volumes": [
                    volume("otel_hop_token", "/run/pc-hub-secrets"),
                    volume(
                        "grafana_admin_password",
                        "/run/pc-hub-secrets",
                    ),
                    volume(
                        "grafana_viewer_password",
                        "/run/pc-hub-secrets",
                    ),
                ],
            },
        }
    }
    assert (
        lc.check_effective_compose(good, expected, credential_dir=credential_dir) == []
    )

    drift = json.loads(json.dumps(good))
    drift["services"]["lgtm"]["volumes"].append(
        volume("otel_ingest_token", "/run/pc-hub-secrets")
    )
    drift["services"]["otelcol"]["volumes"][1]["source"] = str(
        tmp_path / "override" / "otel_hop_token"
    )
    errors = " ".join(
        lc.check_effective_compose(drift, expected, credential_dir=credential_dir)
    )
    assert "credential mounts differ" in errors
    assert str(tmp_path) not in errors


def test_locked_activation_requires_the_inherited_deploy_lock_descriptor(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    lock_path = state / "deploy.lock"
    lock_path.touch()
    lock_fd = os.open(lock_path, os.O_RDWR)
    wrong_path = tmp_path / "wrong.lock"
    wrong_path.touch()
    wrong_fd = os.open(wrong_path, os.O_RDWR)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert lc.validate_inherited_deploy_lock(state, str(lock_fd)) == lock_fd
        with pytest.raises(lc.LifecycleError, match="does not match state"):
            lc.validate_inherited_deploy_lock(state, str(wrong_fd))
    finally:
        os.close(lock_fd)
        os.close(wrong_fd)


class FakeHost:
    """Records every command; models which Caddyfile is live so route probes reflect the active mode."""

    def __init__(self, ctx_dir: Path, fail: set[str] | None = None) -> None:
        self.state = ctx_dir
        self.fail = fail or set()
        self.calls: list[str] = []
        self.removed: set[str] = set()
        self.collector_running = False
        self.collector_mounts: list[dict[str, Any]] = []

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
        if argv[:3] == ["docker", "rm", "-f"]:
            self.removed.add(argv[3])
        if "up -d" in line:
            self.removed.discard("pc-hub-" + argv[-1])
            if "up -d otelcol" in line:
                self.collector_running = True
        if argv[:2] == ["docker", "inspect"]:
            if any("NetworkSettings" in arg for arg in argv):
                return lc.Result(0, "172.29.77.10")
            if any('"mounts"' in arg for arg in argv):
                if not self.collector_running:
                    return lc.Result(1, "Error: No such object: pc-hub-otelcol")
                return lc.Result(
                    0,
                    json.dumps(
                        {
                            "running": True,
                            "restarting": False,
                            "mounts": self.collector_mounts,
                        }
                    ),
                )
            if argv[-1] in self.removed:
                return lc.Result(1, f"Error: No such object: {argv[-1]}")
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
    secrets = state / "telemetry-secrets"
    secrets.mkdir(parents=True)
    (secrets / "otel_ingest_token").write_text(
        "fixture" + "-producer-" + "a1" * 20, encoding="ascii"
    )
    (secrets / "otel_hop_token").write_text(
        "fixture" + "-hop-" + "b2" * 20, encoding="ascii"
    )
    release = state / "releases" / "r1"
    release.mkdir(parents=True)
    (release / "Caddyfile").write_text(B2_CADDY)
    (release / "Caddyfile.b1").write_text(B1_CADDY)
    os.symlink("releases/r1", state / "stack")
    host = FakeHost(state, fail)
    ctx = lc.Ctx(state_dir=state, runner=host, sleep=lambda _s: None)
    lc.ensure_active_caddyfile(ctx)
    return ctx, host


def test_activate_release_holds_lock_through_env_compose_and_caddy_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ctx_value, host = _ctx(tmp_path)
    state = host.state
    old_id, new_id = "1111111111111111", "2222222222222222"
    old_dir = state / "releases" / old_id
    os.replace(state / "releases" / "r1", old_dir)
    (state / "stack").unlink()
    os.symlink(f"releases/{old_id}", state / "stack")
    new_dir = state / "releases" / new_id
    new_dir.mkdir()
    (new_dir / "compose.yaml").write_text("name: pc-hub\n")
    (new_dir / "Caddyfile").write_text(B2_CADDY)
    (new_dir / "Caddyfile.b1").write_text(B1_CADDY + "# release update\n")
    (state / ".env").write_text(
        "PC_HUB_TS_HOST=old\nPC_HUB_SECRETS_DIR=/telemetry-current\n"
        "PC_HUB_UID=77\nPC_HUB_GID=99\nOBSOLETE_ENTRY=remove\n"
    )
    candidate = state / ".env.candidate.race"
    candidate.write_text(
        "PC_HUB_TS_HOST=new\nPC_HUB_SECRETS_DIR=/candidate\n"
        "PC_HUB_UID=11\nPC_HUB_GID=12\n"
    )

    compose_entered = threading.Event()
    allow_compose = threading.Event()
    caddy_entered = threading.Event()
    allow_caddy = threading.Event()
    updater_attempted = threading.Event()
    updater_done = threading.Event()
    activation_result: list[int] = []
    activation_errors: list[BaseException] = []

    def controlled_runner(argv: list[str], **kwargs: Any) -> lc.Result:
        if "up -d" in " ".join(argv):
            compose_entered.set()
            if not allow_compose.wait(5):
                raise AssertionError("compose activation was not released")
        if argv[:3] == ["docker", "restart", lc.CADDY_CONTAINER]:
            caddy_entered.set()
            if not allow_caddy.wait(5):
                raise AssertionError("Caddy refresh was not released")
        return host(argv, **kwargs)

    monkeypatch.setattr(lc, "subprocess_runner", controlled_runner)

    _ctx_value.runner = controlled_runner

    def activate() -> None:
        try:
            activation_result.append(
                lc.activate_release(_ctx_value, new_id, candidate, 8880)[0] is not None
            )
        except BaseException as exc:
            activation_errors.append(exc)

    def concurrent_update() -> None:
        compose_entered.wait(5)
        updater_attempted.set()
        with lc.deploy_lock(state):
            live = (state / ".env").read_text()
            live = live.replace(
                "PC_HUB_SECRETS_DIR=/telemetry-current",
                "PC_HUB_SECRETS_DIR=/telemetry-update",
            ).replace("PC_HUB_UID=77", "PC_HUB_UID=88")
            (state / ".env").write_text(live)
        updater_done.set()

    activation_thread = threading.Thread(target=activate)
    updater_thread = threading.Thread(target=concurrent_update)
    activation_thread.start()
    updater_thread.start()

    assert compose_entered.wait(5)
    assert updater_attempted.wait(5)
    assert not updater_done.wait(0.05)
    during_compose = (state / ".env").read_text()
    assert "PC_HUB_TS_HOST=new" in during_compose
    assert "PC_HUB_SECRETS_DIR=/telemetry-current" in during_compose
    assert "PC_HUB_UID=77" in during_compose
    assert "PC_HUB_GID=99" in during_compose
    assert "OBSOLETE_ENTRY" not in during_compose
    allow_compose.set()
    assert caddy_entered.wait(5)
    assert not updater_done.wait(0.05)
    allow_caddy.set()
    activation_thread.join(5)
    updater_thread.join(5)

    assert not activation_thread.is_alive() and not updater_thread.is_alive()
    assert not activation_errors
    assert activation_result == [True]
    assert updater_done.is_set()
    final_env = (state / ".env").read_text()
    assert "PC_HUB_SECRETS_DIR=/telemetry-update" in final_env
    assert "PC_HUB_UID=88" in final_env
    assert "PC_HUB_GID=99" in final_env
    assert "OBSOLETE_ENTRY" not in final_env
    assert not candidate.exists()
    assert lc.current_mode(state) == "b1"


def test_activate_release_cli_dispatches_locked_transaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _ctx_value, host = _ctx(tmp_path)
    state = host.state
    release_id = "3333333333333333"
    release = state / "releases" / release_id
    release.mkdir()
    (release / "compose.yaml").write_text("name: pc-hub\n")
    (release / "Caddyfile").write_text(B2_CADDY)
    (release / "Caddyfile.b1").write_text(B1_CADDY)
    candidate = state / ".env.candidate.cli"
    candidate.write_text(
        "PC_HUB_TS_HOST=cli\nPC_HUB_SECRETS_DIR=/default\n"
        "PC_HUB_UID=1000\nPC_HUB_GID=1000\n"
    )
    monkeypatch.setattr(lc, "subprocess_runner", host)

    rc = lc.main(["activate-release", str(state), release_id, str(candidate), "8880"])

    result = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert result == {"ok": True, "previous": "releases/r1", "mode": "b1"}
    assert os.readlink(state / "stack") == f"releases/{release_id}"
    assert any("up -d caddy beszel" in call for call in host.calls)
    env = (state / ".env").read_text()
    assert "PC_HUB_SECRETS_DIR=/default" in env
    assert "PC_HUB_UID=1000" in env
    assert "PC_HUB_GID=1000" in env


def test_activate_release_reads_mode_after_waiting_for_deploy_lock(
    tmp_path: Path,
) -> None:
    ctx, _host = _ctx(tmp_path)
    state = ctx.state_dir
    release_id = "5555555555555555"
    release = state / "releases" / release_id
    release.mkdir()
    (release / "compose.yaml").write_text("name: pc-hub\n")
    (release / "Caddyfile").write_text(B2_CADDY)
    (release / "Caddyfile.b1").write_text(B1_CADDY)
    candidate = state / ".env.candidate.mode"
    candidate.write_text(
        "PC_HUB_SECRETS_DIR=/default\nPC_HUB_UID=1000\nPC_HUB_GID=1000\n"
    )
    attempted = threading.Event()
    result: list[tuple[str | None, str]] = []

    def activate() -> None:
        attempted.set()
        result.append(lc.activate_release(ctx, release_id, candidate, 8880))

    with lc.deploy_lock(state):
        activation_thread = threading.Thread(target=activate)
        activation_thread.start()
        assert attempted.wait(5)
        # Model a B1/B2 switch that completed before this activation acquired the lock.
        ctx.active_caddyfile.write_text(B2_CADDY)
    activation_thread.join(5)

    assert not activation_thread.is_alive()
    assert result == [("releases/r1", "b2")]
    assert lc.current_mode(state) == "b2"


def test_first_install_activation_failure_restores_env_caddy_and_stack(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    release_id = "4444444444444444"
    release = state / "releases" / release_id
    release.mkdir(parents=True)
    (release / "compose.yaml").write_text("name: pc-hub\n")
    (release / "Caddyfile").write_text(B2_CADDY)
    (release / "Caddyfile.b1").write_text(B1_CADDY)
    (state / ".env").write_text("CUSTOM=old\n")
    candidate = state / ".env.candidate.first"
    candidate.write_text(
        "PC_HUB_TS_HOST=new\nPC_HUB_SECRETS_DIR=/default\n"
        "PC_HUB_UID=1000\nPC_HUB_GID=1000\n"
    )
    host = FakeHost(state, fail={"up -d"})
    ctx = lc.Ctx(state_dir=state, runner=host, sleep=lambda _s: None)

    with pytest.raises(lc.LifecycleError, match="docker compose up failed"):
        lc.activate_release(ctx, release_id, candidate, 8880)

    assert (state / ".env").read_text() == "CUSTOM=old\n"
    assert not (state / "stack").exists()
    assert not ctx.active_caddyfile.exists()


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
    assert [c for c in calls if "docker restart" in c] == [
        "docker restart pc-hub-caddy"
    ]


def test_legacy_running_collector_refusal_has_no_activation_or_rollback(
    tmp_path: Path,
) -> None:
    ctx, host = _ctx(tmp_path)
    lc.swap_caddyfile(ctx, "b2")
    previous_caddy = ctx.active_caddyfile.read_bytes()
    host.collector_running = True  # Old config has no dedicated hop bind.
    with pytest.raises(
        lc.ActivationRefused, match="lacks the expected read-only hop credential bind"
    ) as exc:
        lc.activate_b2(ctx)
    assert "Quiesce telemetry producers" in str(exc.value)
    assert "hub:telemetry --mode b1" in str(exc.value)
    assert "hub:doctor --expect b1" in str(exc.value)
    assert len(host.calls) == 1
    assert host.calls[0].startswith("docker inspect -f ")
    assert host.calls[0].endswith("pc-hub-otelcol")
    assert ctx.active_caddyfile.read_bytes() == previous_caddy


def test_running_collector_with_expected_hop_bind_allows_b2_rotation(
    tmp_path: Path,
) -> None:
    ctx, host = _ctx(tmp_path)
    host.collector_running = True
    host.collector_mounts = [
        {
            "Type": "bind",
            "Source": str(ctx.state_dir / "telemetry-secrets" / "otel_hop_token"),
            "Destination": "/run/secrets/otel_hop_token",
            "RW": False,
        }
    ]
    (ctx.state_dir / "telemetry-secrets" / ".rotated").touch()
    lc.activate_b2(ctx)
    assert any("restart lgtm otelcol" in call for call in host.calls)
    assert lc.current_mode(ctx.state_dir) == "b2"


def test_unreadable_collector_inspection_refuses_without_rollback(
    tmp_path: Path,
) -> None:
    ctx, host = _ctx(tmp_path, fail={"docker inspect"})
    with pytest.raises(lc.ActivationRefused, match="cannot establish"):
        lc.activate_b2(ctx)
    assert len(host.calls) == 1
    assert not any("compose" in call or "docker restart" in call for call in host.calls)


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


def test_activate_b2_requires_live_lgtm_to_reject_producer_and_accept_hop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def auth(_url: str, token: bytes) -> int:
        if token.endswith(bytes.fromhex("a1" * 20)):
            return 200  # Stale receiver still accepts the producer credential.
        return 401  # Dedicated hop credential rejected as well.

    monkeypatch.setattr(lc, "_http_otlp_status", auth)
    ctx, host = _ctx(tmp_path)
    with pytest.raises(lc.LifecycleError, match="B1 restored"):
        lc.activate_b2(ctx)
    assert lc.current_mode(ctx.state_dir) == "b1"
    assert any("up -d otelcol" in call for call in host.calls)
    assert not any(
        "docker restart pc-hub-caddy" in call
        for call in host.calls[
            : host.calls.index(
                next(call for call in host.calls if "NetworkSettings" in call)
            )
        ]
    )


def test_rotated_credentials_are_restarted_before_the_lgtm_auth_probe(
    tmp_path: Path,
) -> None:
    ctx, host = _ctx(tmp_path)
    (ctx.state_dir / "telemetry-secrets" / ".rotated").touch()
    lc.activate_b2(ctx)
    calls = host.calls
    restart = _index(calls, "restart lgtm otelcol")
    auth_probe = _index(calls, "NetworkSettings", restart)
    caddy = _index(calls, "docker restart pc-hub-caddy", auth_probe)
    assert restart < auth_probe < caddy
    assert not (ctx.state_dir / "telemetry-secrets" / ".rotated").exists()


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
    (state / "releases" / "0123456789abcdef").mkdir(parents=True)
    (state / "releases" / "0123456789abcdef" / "compose.yaml").write_text("x")
    previous = lc.switch_stack(state, "0123456789abcdef")
    assert previous is not None and previous.startswith("releases/legacy-")
    assert os.readlink(state / "stack") == "releases/0123456789abcdef"
    assert (state / previous / "compose.yaml").is_file()


SHA = "a" * 64


def test_doctor_judges_b1_clean_and_b1_with_leftover_telemetry() -> None:
    clean = {
        "containers": {},
        "listeners": ["127.0.0.1:8880"],
        "state_dir": "/s",
        "network_peers": {},
        "caddyfile_sha256": SHA,
        "caddy_running_sha256": SHA,
    }
    assert check_telemetry_mode("b1", clean, caddy_sha256=SHA) == []
    dirty = {
        "containers": {"pc-hub-lgtm": {"status": "running"}},
        "listeners": ["127.0.0.1:14318"],
        "state_dir": "/s",
    }
    errors = " ".join(check_telemetry_mode("b1", dirty, caddy_sha256=SHA))
    assert "pc-hub-lgtm absent" in errors and "no telemetry listeners" in errors
    assert check_telemetry_mode("b2", clean, caddy_sha256=SHA) != []
    # Mutations of the positive control must each fail.
    assert check_telemetry_mode("b1", clean) != []  # no expected fingerprint
    assert (
        check_telemetry_mode(
            "b1", {**clean, "caddy_running_sha256": "x"}, caddy_sha256=SHA
        )
        != []
    )
    assert (
        check_telemetry_mode(
            "b1", {**clean, "inspect_errors": ["pc-hub-lgtm"]}, caddy_sha256=SHA
        )
        != []
    )


def test_scrutiny_wildcard_bind_is_rejected_in_either_mode() -> None:
    facts = {"containers": {}, "listeners": ["0.0.0.0:8087"], "state_dir": "/s"}
    assert any("Scrutiny" in e for e in check_telemetry_mode("b1", facts))


def test_switch_stack_rejects_traversal_and_unstaged_release_names(
    tmp_path: Path,
) -> None:
    (tmp_path / "releases").mkdir()
    for bad in ("../../etc", "deadbeef", "0123456789abcdef"):
        with pytest.raises(lc.LifecycleError):
            lc.switch_stack(tmp_path, bad)
    assert not (tmp_path / "stack").exists()


def test_normalize_modes_never_chmods_a_symlink_target(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    outside.chmod(0o600)
    root = tmp_path / "tree"
    root.mkdir()
    os.symlink(outside, root / "compose.yaml")
    lc.normalize_modes(root, [{"path": "compose.yaml", "mode": "0644"}])
    assert outside.stat().st_mode & 0o777 == 0o600


def test_rollback_reports_a_telemetry_container_that_would_not_stop(
    tmp_path: Path,
) -> None:
    ctx, host = _ctx(tmp_path, fail={"rm -f pc-hub-lgtm"})
    host.removed.discard("pc-hub-lgtm")
    with pytest.raises(lc.LifecycleError, match="pc-hub-lgtm still present"):
        lc.rollback_b1(ctx)
    # Later steps still ran in order despite the earlier failure.
    assert any("rm -f pc-hub-otelcol" in c for c in host.calls)


def test_rollback_fails_closed_when_inspect_cannot_establish_absence(
    tmp_path: Path,
) -> None:
    ctx, _host = _ctx(tmp_path, fail={"docker inspect"})
    with pytest.raises(lc.LifecycleError, match="state is unknown after rollback"):
        lc.rollback_b1(ctx)


def test_b1_route_check_rejects_a_failed_grafana_probe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        lc,
        "probe_front_door",
        lambda _ctx, path, _port: ("200", "ok") if path == "/healthz" else ("000", ""),
    )
    ctx, _host = _ctx(tmp_path)
    assert not lc.routes_are(ctx, "b1", 8880)


def test_activate_failure_in_caddy_restart_still_stops_telemetry(
    tmp_path: Path,
) -> None:
    ctx, host = _ctx(tmp_path, fail={"docker restart"})
    with pytest.raises(lc.LifecycleError, match="B1 restore also failed"):
        lc.activate_b2(ctx)
    assert any("stop -t 120 pc-hub-lgtm" in c for c in host.calls)


def test_stage_replaces_a_tampered_existing_release(tmp_path: Path) -> None:
    state, incoming, manifest, host = _stage(tmp_path, set())
    final = state / "releases" / lc.release_id(manifest)
    final.mkdir(parents=True)
    (final / "compose.yaml").write_text("tampered\n")
    lc.stage_release(state, incoming, manifest, host, IMAGES)
    assert (final / "compose.yaml").read_text() == "name: pc-hub\n"


def test_refresh_caddy_failure_restores_the_previous_file(tmp_path: Path) -> None:
    ctx, _host = _ctx(tmp_path, fail={"docker restart"})
    (ctx.stack / "Caddyfile.b1").write_text(B1_CADDY + "# changed\n")
    with pytest.raises(lc.LifecycleError, match="previous Caddyfile restored"):
        lc.refresh_caddy(ctx, "b1", 8880)
    assert ctx.active_caddyfile.read_text() == B1_CADDY


def test_cli_reports_bad_input_as_json_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert lc.main(["refresh-caddy", str(tmp_path), "b1", "notaport"]) == 1
    assert '"ok": false' in capsys.readouterr().out


# --- healthy B2 judge (positive control) and mutations -------------------------------------------


def _healthy_b2_facts() -> dict[str, Any]:
    from pc_hub.config import (
        LIVE_TELEMETRY_CONTAINERS,
        TELEMETRY_ATTACHMENTS,
        TELEMETRY_COMPOSE_PROJECT,
        TELEMETRY_CREDENTIAL_MOUNTS,
        TELEMETRY_GATE_BINDINGS,
        TELEMETRY_NETWORK,
        TELEMETRY_SERVICES,
    )

    state = "/s"
    containers: dict[str, Any] = {}
    images: dict[str, Any] = {}
    for name, service in TELEMETRY_SERVICES.items():
        ref = LIVE_TELEMETRY_CONTAINERS[name]
        one_shot = service == "telemetry-guard"
        images[ref] = {
            "id": "sha256:" + ref[-8:],
            "repo_digests": ["x/y@" + ref.rpartition("@")[2]],
            "os": "linux",
            "arch": "amd64",
        }
        ports: dict[str, Any] = {}
        if service == "telemetry-gate":
            ports = {
                f"{i}/tcp": [{"HostIp": h, "HostPort": p}]
                for i, (h, p) in enumerate(sorted(TELEMETRY_GATE_BINDINGS))
            }
        containers[name] = {
            "status": "exited" if one_shot else "running",
            "exit_code": 0,
            "restarting": False,
            "labels": {
                "com.docker.compose.project": TELEMETRY_COMPOSE_PROJECT,
                "com.docker.compose.service": service,
            },
            "image": ref,
            "image_id": "sha256:" + ref[-8:],
            "privileged": False,
            "network_mode": "none" if one_shot else "default",
            "mounts": [
                {
                    "source": f"{state}/telemetry-secrets/{filename}",
                    "target": target,
                    "type": "bind",
                    "rw": False,
                }
                for target, filename in TELEMETRY_CREDENTIAL_MOUNTS[name].items()
            ],
            "networks": {
                n: {"ip": ip} for n, ip in TELEMETRY_ATTACHMENTS[name].items()
            },
            "ports": ports,
        }
    peers = sorted(
        n for n, a in TELEMETRY_ATTACHMENTS.items() if TELEMETRY_NETWORK in a
    )
    return {
        "containers": containers,
        "images": images,
        "network_peers": {TELEMETRY_NETWORK: peers},
        "listeners": ["127.0.0.1:14318", "127.0.0.1:13000", "127.0.0.1:8880"],
        "state_dir": state,
        "caddyfile_sha256": SHA,
        "caddy_running_sha256": SHA,
    }


def test_healthy_b2_facts_pass_and_each_mutation_fails() -> None:
    import copy

    good = _healthy_b2_facts()
    assert check_telemetry_mode("b2", good, caddy_sha256=SHA) == []

    def mutated(fn: Any) -> list[str]:
        facts = copy.deepcopy(good)
        fn(facts)
        return check_telemetry_mode("b2", facts, caddy_sha256=SHA)

    c = "pc-hub-lgtm"
    assert mutated(lambda f: f["containers"].pop(c))
    assert mutated(lambda f: f["containers"][c].update(status="exited"))
    assert mutated(lambda f: f["containers"][c].update(privileged=True))
    assert mutated(lambda f: f["containers"][c]["labels"].clear())
    assert mutated(lambda f: f["containers"][c].update(image="other:1"))
    assert mutated(lambda f: f["containers"][c]["networks"].clear())
    assert mutated(lambda f: f["listeners"].append("0.0.0.0:14318"))
    assert mutated(lambda f: f["listeners"].remove("127.0.0.1:13000"))
    assert mutated(lambda f: f.update(caddy_running_sha256="b" * 64))
    assert mutated(lambda f: f["network_peers"].clear())


def test_stage_uses_the_candidate_env_file_not_the_live_one(tmp_path: Path) -> None:
    state, incoming, manifest, host = _stage(tmp_path, set())
    candidate = state / ".env.new.1"
    candidate.write_text("X=1\n")
    seen: list[str] = []

    def runner(argv: list[str], **kw: Any) -> lc.Result:
        if "--env-file" in argv:
            seen.append(argv[argv.index("--env-file") + 1])
            if not Path(seen[-1]).is_file():
                return lc.Result(1, "env file missing")
        return host(argv, **kw)

    lc.stage_release(state, incoming, manifest, runner, IMAGES, env_file=candidate)
    assert seen and set(seen) == {str(candidate)}
    assert not (state / ".env").exists()


def test_compose_argv_uses_the_resolved_release_not_the_stack_symlink(
    tmp_path: Path,
) -> None:
    ctx, _host = _ctx(tmp_path)
    stack = ctx.state_dir / "stack"
    assert stack.is_symlink()
    rel = stack.resolve()
    argv = ctx.compose("up", "-d", "lgtm")
    assert str(rel.resolve() / "compose.yaml") in argv
    assert str(stack / "compose.yaml") not in argv
