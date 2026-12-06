"""Offline unit tests for pc Hub Compose/Caddy/SearXNG, schema-first pc_hub, agentsview offload, and tasks/hub/*."""

from __future__ import annotations

import importlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from dotfiles_py.generated.pc_hub_schema import (
    AgentsViewOffloadOutcome,
    PcHubStatusResponse,
    PcHubValidationOutcome,
)
from pc_hub.cli import main as pc_hub_main
from pc_hub.config import (
    BESZEL_VERSION,
    CADDY_IMAGE,
    CODEBASE_MEMORY_MCP_VERSION,
    LGTM_IMAGE,
    LIVE_TELEMETRY_CONTAINERS,
    OLLAMA_VERSION,
    OTELCOL_CONFIG_SHA256,
    OTELCOL_IMAGE,
    PC_HUB_STACK_FILES,
    QMD_VERSION,
    combine_hub_verdict,
    default_port_map,
    missing_stack_files,
    offload_agentsview_local,
    render_beszel_agent_env,
    render_otelcol_config,
    render_pc_hub_env_file,
    render_systemd_units,
    validate_pc_hub_repo,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HUB_TASKS_DIR = REPO_ROOT / "tasks" / "hub"
AV_WRAPPER = (
    REPO_ROOT
    / "unix"
    / "home"
    / ".config"
    / "mise"
    / "assets"
    / "agentsview"
    / "agentsview-wrapper.sh"
)
VB_WRAPPER = (
    REPO_ROOT
    / "unix"
    / "home"
    / ".config"
    / "mise"
    / "assets"
    / "board"
    / "vb-proxy-wrapper.sh"
)


def _seed_minimal_hub_repo(root: Path) -> None:
    (root / "docker" / "pc-hub" / "searxng").mkdir(parents=True)
    (root / "docker" / "pc-hub" / "otelcol").mkdir(parents=True)
    (root / "docker" / "pc-hub" / "lgtm").mkdir(parents=True)
    (root / "docker" / "mac-agent").mkdir(parents=True)
    (root / "unix" / "home" / ".config" / "mise").mkdir(parents=True)
    for rel in (
        "docker/pc-hub/compose.yaml",
        "docker/pc-hub/Caddyfile",
        "docker/pc-hub/Caddyfile.b1",
        "docker/pc-hub/searxng/settings.yml",
        "docker/pc-hub/otelcol/config.yaml",
        "docker/pc-hub/lgtm/loki-config.yaml",
        "docker/pc-hub/lgtm/tempo-config.yaml",
        "docker/pc-hub/lgtm/grafana-dashboards.yaml",
        "docker/pc-hub/lgtm/pyroscope-config.yaml",
        "docker/pc-hub/lgtm/otelcol-config.yaml",
        "docker/pc-hub/lgtm/entrypoint.sh",
        "docker/pc-hub/lgtm/guard.sh",
        "docker/pc-hub/telemetry-gate.Caddyfile",
        "docker/mac-agent/compose.yaml",
        "unix/home/.config/mise/config.toml",
    ):
        shutil.copy2(REPO_ROOT / rel, root / rel)
    shutil.copytree(
        REPO_ROOT / "docker/pc-hub/lgtm/dashboards",
        root / "docker/pc-hub/lgtm/dashboards",
    )


def test_validate_pc_hub_repo_passes_on_real_repo() -> None:
    outcome = validate_pc_hub_repo(REPO_ROOT)
    assert outcome.ok is True, outcome.violations
    assert outcome.violations == []
    assert len(outcome.checked_files) == 14
    ports = default_port_map()
    assert ports.beszel == 8090
    assert ports.caddy == 8880
    assert ports.agentsview_hub == 8082
    assert ports.vercel_board == 4100


def test_validate_pc_hub_repo_rejects_security_and_b1_violations(
    tmp_path: Path,
) -> None:
    # 1. Direct docker.sock mount on beszel-agent + missing POST=0 + OTel image + occupied port
    r1 = tmp_path / "r1"
    _seed_minimal_hub_repo(r1)
    compose = r1 / "docker" / "pc-hub" / "compose.yaml"
    compose.write_text(
        compose.read_text(encoding="utf-8")
        .replace("POST: '0'", "POST: '1'")
        .replace(
            "      - ${PC_HUB_STATE_DIR:-./state}/beszel_agent_data:/var/lib/beszel-agent",
            "      - ${PC_HUB_STATE_DIR:-./state}/beszel_agent_data:/var/lib/beszel-agent\n"
            "      - /var/run/docker.sock:/var/run/docker.sock:ro",
        )
        + "\n  alloy:\n    image: grafana/alloy:latest\n",
        encoding="utf-8",
    )
    out1 = validate_pc_hub_repo(r1)
    assert out1.ok is False
    joined1 = "\n".join(out1.violations)
    assert "POST=0" in joined1
    assert "docker-socket-proxy instead of /var/run/docker.sock" in joined1
    assert "grafana/alloy" in joined1
    assert "digest pinned" in joined1

    # 2. codebase-memory-mcp exposed in Caddyfile + missing agent-connect exclusion
    r2 = tmp_path / "r2"
    _seed_minimal_hub_repo(r2)
    caddy = r2 / "docker" / "pc-hub" / "Caddyfile"
    caddy.write_text(
        caddy.read_text(encoding="utf-8").replace(
            "not path /api/beszel/agent-connect*", "not path /api/beszel/other*"
        )
        + "\nhandle /codebase-memory* {\n  reverse_proxy 127.0.0.1:9999\n}\n",
        encoding="utf-8",
    )
    out2 = validate_pc_hub_repo(r2)
    assert out2.ok is False
    joined2 = "\n".join(out2.violations)
    assert "codebase-memory-mcp must have ZERO Caddy" in joined2
    assert "not path /api/beszel/agent-connect*" in joined2

    # 3. Occupied port 8080 or 0.0.0.0 bind + non-registry beszel/macmon in [tools]
    r3 = tmp_path / "r3"
    _seed_minimal_hub_repo(r3)
    mac_cmp = r3 / "docker" / "mac-agent" / "compose.yaml"
    mac_cmp.write_text(
        mac_cmp.read_text(encoding="utf-8").replace(
            "127.0.0.1:2375:2375", "0.0.0.0:8080:2375"
        ),
        encoding="utf-8",
    )
    cfg = r3 / "unix" / "home" / ".config" / "mise" / "config.toml"
    cfg.write_text('[tools]\nbeszel = "0.21.2"\nmacmon = "0.12.0"\n', encoding="utf-8")
    out3 = validate_pc_hub_repo(r3)
    assert out3.ok is False
    joined3 = "\n".join(out3.violations)
    assert "127.0.0.1" in joined3
    assert "8080" in joined3
    assert "beszel, macmon" in joined3


@pytest.mark.parametrize(
    ("relative", "payload", "message"),
    [
        ("conf.d/check.toml", b'[tools]\njq = "1.8.1"\n', None),
        ("conf.d/check/mise.toml", b'[tools]\njq = "1.8.1"\n', None),
        (
            "conf.d/check.toml",
            b'[tools]\nalloy = "1"\n',
            "forbidden tools in [tools]: alloy",
        ),
        (
            "conf.d/check/mise.toml",
            b'[tools]\ngrafana = "1"\n',
            "forbidden tools in [tools]: grafana",
        ),
        (
            "config.pc.toml",
            b'[tools]\notelcol = "1"\n',
            "forbidden tools in [tools]: otelcol",
        ),
        ("conf.d/check.toml", b"[tools\n", "cannot read managed mise configuration"),
        ("conf.d/check.toml", b"\xff", "cannot read managed mise configuration"),
        ("config.toml", None, "missing required unix/home/.config/mise/config.toml"),
    ],
)
def test_validate_pc_hub_reports_managed_config_source(
    tmp_path: Path, relative: str, payload: bytes | None, message: str | None
) -> None:
    _seed_minimal_hub_repo(tmp_path)
    path = tmp_path / "unix/home/.config/mise" / relative
    if payload is None:
        path.unlink()
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    outcome = validate_pc_hub_repo(tmp_path)
    if message is None:
        assert outcome.ok, outcome.violations
        return
    assert not outcome.ok
    assert any(message in issue and relative in issue for issue in outcome.violations)


def test_render_env_systemd_and_launchd_plists() -> None:
    env_txt = render_pc_hub_env_file(
        ts_host="hub-node.tailnet.ts.net",
        state_dir="/home/dev/.local/state/pc-hub",
        beszel_public_key="ssh-ed25519 AAAA",
        beszel_token="tok" + "-123",
        searxng_secret="sec" + "-456",
        beszel_user_email="owner@example.com",
    )
    assert "PC_HUB_TS_HOST=hub-node.tailnet.ts.net" in env_txt
    assert "BESZEL_AGENT_HUB_URL=http://127.0.0.1:8090" in env_txt
    assert "BESZEL_DISABLE_PASSWORD_AUTH=true" in env_txt

    units = render_systemd_units(
        home_dir="/home/dev",
        ts_host="hub-node.tailnet.ts.net",
    )
    assert set(units) == {
        "dev.mise.vercel-board.service",
        "dev.mise.agentsview-hub.service",
        "dev.mise.qmd-hub.service",
        "dev.mise.ollama-hub.service",
    }
    ollama_unit = units["dev.mise.ollama-hub.service"]
    assert "Environment=OLLAMA_HOST=127.0.0.1:11434" in ollama_unit
    assert "Environment=OLLAMA_NO_CLOUD=1" in ollama_unit
    assert "ExecStart=/home/dev/.local/share/mise/shims/ollama serve" in ollama_unit
    assert (
        f"Description=dotfiles-v2 Ollama v{OLLAMA_VERSION} local embeddings server"
        in ollama_unit
    )
    board_unit = units["dev.mise.vercel-board.service"]
    assert "BOARD_PORT=4100" in board_unit
    # The hub board runs the vb that hub:up installs, not whatever pc's mise config pins.
    assert (
        "Environment=BOARD_VB_BIN=/home/dev/.local/share/pc-hub/board/node_modules/.bin/vb"
        in board_unit
    )
    assert "/home/dev/.local/state/pc-hub/board/server.mjs" in board_unit
    for unit_name, unit_text in units.items():
        assert "Environment=PATH=/home/dev/.local/share/mise/shims:" in unit_text, (
            unit_name
        )
    assert (
        "--port 8082 --base-path /agentsview --public-url https://hub-node.tailnet.ts.net --require-auth"
        in units["dev.mise.agentsview-hub.service"]
    )
    assert (
        "--public-url https://hub-node.tailnet.ts.net/agentsview"
        not in units["dev.mise.agentsview-hub.service"]
    )
    assert f"v{QMD_VERSION}" in units["dev.mise.qmd-hub.service"]
    assert (
        "mcp --http --host 127.0.0.1 --port 8181" in units["dev.mise.qmd-hub.service"]
    )

    mac_env = render_beszel_agent_env(
        hub_url="https://hub-node.tailnet.ts.net/beszel",
        public_key="ssh-ed25519 AAAA",
        token_file="/home/alice/.config/beszel/agent-token",
        mac_host_mode=True,
    )
    assert "GPU_COLLECTOR=macmon\n" in mac_env
    assert "DOCKER_HOST=tcp://127.0.0.1:2375\n" in mac_env
    assert "KEY='ssh-ed25519 AAAA'\n" in mac_env
    assert "ALL_PROXY" not in mac_env

    vm_env = render_beszel_agent_env(
        hub_url="https://hub-node.tailnet.ts.net/beszel",
        public_key="ssh-ed25519 AAAA",
        token_file="/home/admin/.config/beszel/agent-token",
        mac_host_mode=False,
        vm_socks_proxy="socks5://127.0.0.1:1055",
    )
    assert "GPU_COLLECTOR" not in vm_env
    assert "ALL_PROXY=socks5://127.0.0.1:1055\n" in vm_env


def test_agentsview_vector_recipe_is_complete() -> None:
    recipe = tomllib.loads(
        (
            REPO_ROOT / "unix/home/.config/mise/assets/agentsview/semantic-search.toml"
        ).read_text(encoding="utf-8")
    )
    assert set(recipe) == {"vector"}
    emb = recipe["vector"]["embeddings"]
    server = emb["servers"][emb["default_server"]]
    assert server["endpoint"] == "http://127.0.0.1:11434/v1"
    assert emb["model"] and emb["dimension"] > 0
    assert "document_prefix" not in emb


def test_offload_agentsview_local_dry_run_and_apply(
    tmp_path: Path, monkeypatch
) -> None:
    fake_home = tmp_path / "home"
    la_dir = fake_home / "Library" / "LaunchAgents"
    la_dir.mkdir(parents=True)
    plist = la_dir / "dev.mise.com.raymanaloto.agentsview-native.plist"
    plist.write_text("<plist><dict/></plist>\n", encoding="utf-8")

    skills_task = tmp_path / "bootstrap-skills"
    skills_log = tmp_path / "skills.log"
    skills_task.write_text(
        f'#!/usr/bin/env bash\nprintf "%s|%s\\n" "$AGENTSVIEW_SKILLS_SERVER" "$AGENTSVIEW_SKILLS_SERVER_TOKEN_FILE" > "{skills_log}"\n',
        encoding="utf-8",
    )
    skills_task.chmod(0o755)

    dry = offload_agentsview_local(
        home_dir=fake_home,
        server_url="https://hub-node.tailnet.ts.net/agentsview",
        token_value="av" + "-secret-" + "tok",
        apply=False,
        bootstrap_skills_task=skills_task,
    )
    assert dry.ok is True
    assert dry.dry_run is True
    assert dry.launchagent_disabled is False
    assert plist.is_file()

    monkeypatch.setattr("pc_hub.config.shutil.which", lambda _cmd: None)
    app = offload_agentsview_local(
        home_dir=fake_home,
        server_url="https://hub-node.tailnet.ts.net/agentsview",
        token_value="av" + "-secret-" + "tok",
        apply=True,
        bootstrap_skills_task=skills_task,
    )
    assert app.ok is True
    assert app.dry_run is False
    assert app.launchagent_disabled is True
    assert app.skills_refreshed is True
    assert not plist.exists()
    assert (
        fake_home
        / ".local"
        / "state"
        / "dotfiles-v2"
        / "backups"
        / "dev.mise.com.raymanaloto.agentsview-native.plist.bak"
    ).is_file()
    tok_file = fake_home / ".config" / "agentsview" / "server-token"
    env_file = fake_home / ".config" / "agentsview" / "env.sh"
    assert tok_file.read_text(encoding="utf-8").strip() == "av" + "-secret-" + "tok"
    assert (tok_file.stat().st_mode & 0o777) == 0o600
    assert "AGENTSVIEW_NO_DAEMON=1" in env_file.read_text(encoding="utf-8")
    assert (
        skills_log.read_text(encoding="utf-8").strip()
        == f"https://hub-node.tailnet.ts.net/agentsview|{tok_file}"
    )


def test_pc_hub_cli_validate_and_build_status(capsys) -> None:
    rc = pc_hub_main(["validate", "--repo", str(REPO_ROOT), "--json"])
    assert rc == 0
    val_out = PcHubValidationOutcome.model_validate_json(capsys.readouterr().out)
    assert val_out.ok is True

    rows = json.dumps(
        [
            {
                "service": "beszel",
                "state": "OK",
                "bind_target": "127.0.0.1:8090",
                "exposed_http": True,
                "detail": f"v{BESZEL_VERSION}",
            },
            {
                "service": "codebase-memory-mcp",
                "state": "OK",
                "bind_target": "cli-only",
                "exposed_http": False,
                "detail": "cli-only",
            },
        ]
    )
    rc2 = pc_hub_main(
        [
            "build-status",
            "--command",
            "hub:status",
            "--ssh-host",
            "pc",
            "--tailscale-host",
            "hub-node.tailnet.ts.net",
            "--repo",
            str(REPO_ROOT),
            "--rows-json",
            rows,
        ]
    )
    assert rc2 == 0
    status_out = PcHubStatusResponse.model_validate_json(capsys.readouterr().out)
    assert status_out.rc == 0
    assert status_out.ports.beszel == 8090
    assert len(status_out.services) == 2

    rc3 = pc_hub_main(
        [
            "agentsview-offload",
            "--server-url",
            "https://hub-node.tailnet.ts.net/agentsview",
            "--json",
        ]
    )
    assert rc3 == 0
    off_out = AgentsViewOffloadOutcome.model_validate_json(capsys.readouterr().out)
    assert off_out.dry_run is True


def test_agentsview_wrapper_routes_when_configured_and_passes_through_otherwise(
    tmp_path: Path,
) -> None:
    fake_home = tmp_path / "home"
    data_dir = fake_home / ".local" / "share" / "mise"
    install_dir = data_dir / "installs" / "github-kenn-io-agentsview" / "0.49.1"
    install_dir.mkdir(parents=True)
    bin_stub = tmp_path / "bin"
    bin_stub.mkdir()

    fake_av = install_dir / "agentsview"
    fake_av.write_text(
        '#!/usr/bin/env bash\nprintf "NO_DAEMON=%s|%s\\n" "${AGENTSVIEW_NO_DAEMON:-}" "$*"\n',
        encoding="utf-8",
    )
    fake_av.chmod(0o755)
    (bin_stub / "mise").write_text(
        f'#!/usr/bin/env bash\nif [ "$1" = "which" ]; then echo "{fake_av}"; exit 0; fi\nexit 1\n',
        encoding="utf-8",
    )
    (bin_stub / "mise").chmod(0o755)

    base_env = {
        "HOME": str(fake_home),
        "MISE_DATA_DIR": str(data_dir),
        "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
    }

    # Without ~/.config/agentsview/env.sh -> passes arguments through untouched.
    plain = subprocess.run(
        ["bash", str(AV_WRAPPER), "session", "list", "--limit", "1"],
        env=base_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert plain.stdout.strip() == "NO_DAEMON=|session list --limit 1"

    # With ~/.config/agentsview/env.sh + server-token -> injects --server & --server-token-file.
    cfg_dir = fake_home / ".config" / "agentsview"
    cfg_dir.mkdir(parents=True)
    tok_file = cfg_dir / "server-token"
    tok_file.write_text("to" + "k\n", encoding="utf-8")
    (cfg_dir / "env.sh").write_text(
        f'export AGENTSVIEW_SERVER="https://hub.example.ts.net/agentsview"\n'
        f'export AGENTSVIEW_SERVER_TOKEN_FILE="{tok_file}"\n'
        f"export AGENTSVIEW_NO_DAEMON=1\n",
        encoding="utf-8",
    )

    routed = subprocess.run(
        ["bash", str(AV_WRAPPER), "session", "list", "--limit", "1", "--json"],
        env=base_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert routed.stdout.strip() == (
        f"NO_DAEMON=1|session --server https://hub.example.ts.net/agentsview "
        f"--server-token-file {tok_file} list --limit 1 --json"
    )

    # Explicit --server or --help is never duplicated/overridden.
    explicit = subprocess.run(
        [
            "bash",
            str(AV_WRAPPER),
            "session",
            "list",
            "--server",
            "http://127.0.0.1:9999",
        ],
        env=base_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert (
        explicit.stdout.strip()
        == "NO_DAEMON=1|session list --server http://127.0.0.1:9999"
    )


def _is_tailscale_proxy_active() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 1055), timeout=0.2):
            return True
    except OSError:
        return False


def test_proxy_wrappers_clear_fnox_proxy_on_native_tailscale(
    tmp_path: Path,
) -> None:
    fake_home = tmp_path / "home"
    data_dir = fake_home / ".local" / "share" / "mise"
    av_install_dir = data_dir / "installs" / "github-kenn-io-agentsview" / "0.49.1"
    av_install_dir.mkdir(parents=True)
    vb_bin_dir = (
        data_dir / "installs" / "npm-vercel-board" / "latest" / "node_modules" / ".bin"
    )
    vb_bin_dir.mkdir(parents=True)

    dump_script = (
        "#!/usr/bin/env bash\n"
        'printf "HTTPS_PROXY=%s|HTTP_PROXY=%s|https_proxy=%s|http_proxy=%s|ALL_PROXY=%s|all_proxy=%s\\n" '
        '"${HTTPS_PROXY:-}" "${HTTP_PROXY:-}" "${https_proxy:-}" "${http_proxy:-}" '
        '"${ALL_PROXY:-}" "${all_proxy:-}"\n'
    )
    fake_av = av_install_dir / "agentsview"
    fake_av.write_text(dump_script, encoding="utf-8")
    fake_av.chmod(0o755)
    fake_vb = vb_bin_dir / "vb"
    fake_vb.write_text(dump_script, encoding="utf-8")
    fake_vb.chmod(0o755)

    vb_entry = tmp_path / "vb"
    vb_entry.symlink_to(VB_WRAPPER)

    expected_http = "http://127.0.0.1:1055" if _is_tailscale_proxy_active() else ""
    expected_dump = (
        f"HTTPS_PROXY={expected_http}|HTTP_PROXY={expected_http}|"
        f"https_proxy={expected_http}|http_proxy={expected_http}|"
        "ALL_PROXY=|all_proxy="
    )

    fnox_http_proxy = f"http://{'fnox'}:{'to' + 'k'}@127.0.0.1:64729"
    fnox_socks_proxy = f"socks5://{'fnox'}:{'to' + 'k'}@127.0.0.1:64729"
    fnox_proxy_vars = {
        "HTTPS_PROXY": fnox_http_proxy,
        "HTTP_PROXY": fnox_http_proxy,
        "https_proxy": fnox_http_proxy,
        "http_proxy": fnox_http_proxy,
        "ALL_PROXY": fnox_socks_proxy,
        "all_proxy": fnox_socks_proxy,
    }
    # A failing stub curl keeps the wrapper's direct-route probe offline (no DNS for the fake host).
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    stub_curl = stub_bin / "curl"
    stub_curl.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
    stub_curl.chmod(0o755)
    base_env = {
        "HOME": str(fake_home),
        "MISE_DATA_DIR": str(data_dir),
        "PATH": f"{stub_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
        **fnox_proxy_vars,
    }

    av_env_res = subprocess.run(
        ["bash", str(AV_WRAPPER), "session", "list"],
        env={**base_env, "AGENTSVIEW_SERVER": "https://hub.tailnet.ts.net/agentsview"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert av_env_res.stdout.strip() == expected_dump

    av_arg_res = subprocess.run(
        [
            "bash",
            str(AV_WRAPPER),
            "session",
            "list",
            "--server",
            "https://hub.tailnet.ts.net/agentsview",
        ],
        env=base_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert av_arg_res.stdout.strip() == expected_dump

    vb_env_res = subprocess.run(
        [str(vb_entry), "board", "read"],
        env={**base_env, "BOARD_URL": "https://hub.tailnet.ts.net/board"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert vb_env_res.stdout.strip() == expected_dump

    vb_arg_res = subprocess.run(
        [str(vb_entry), "--url=https://hub.tailnet.ts.net/board"],
        env=base_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert vb_arg_res.stdout.strip() == expected_dump


def test_hub_tasks_dry_run_and_container_refusal() -> None:
    env_clean = {
        k: v
        for k, v in os.environ.items()
        if k not in {"container", "usage_dry_run", "usage_offline", "usage_json"}
    }
    env_clean["PATH"] = f"{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin"

    for task_name in ("up", "down", "agent-up", "sync-clients"):
        res = subprocess.run(
            ["bash", str(HUB_TASKS_DIR / task_name)],
            env={**env_clean, "usage_dry_run": "true"},
            capture_output=True,
            text=True,
            check=True,
        )
        assert "DRY-RUN" in res.stdout

    doc = subprocess.run(
        ["bash", str(HUB_TASKS_DIR / "doctor")],
        env={**env_clean, "usage_offline": "true", "usage_json": "true"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert PcHubValidationOutcome.model_validate_json(doc.stdout).ok is True

    # beszel-agent MUST refuse inside dev containers (0 MB policy).
    refused = subprocess.run(
        ["bash", str(HUB_TASKS_DIR / "agent-up")],
        env={**env_clean, "container": "docker"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert refused.returncode == 1
    assert "0 MB in dev containers" in refused.stderr


def test_hub_up_script_invariants() -> None:
    up_text = (HUB_TASKS_DIR / "up").read_text(encoding="utf-8")

    # All three macOS -> pc tar streams must disable AppleDouble metadata and clean stale ._*.
    assert up_text.count("COPYFILE_DISABLE=1 tar ") == 3
    # pc's login shell is zsh, where an unmatched ._* glob is an error; find never is.
    assert "find '${incoming}' -name '._*' -type f -delete" in up_text
    assert (
        "find '${remote_home}/.config/systemd/user' -maxdepth 1 -name '._dev.mise.*.service' -type f -delete"
        in up_text
    )
    assert "/._*" not in up_text
    # Mac sessions reach the hub only through its pull; hub:up must wire it from the mac-pull-key alias,
    # using exactly the marker mac-pull-key writes for its default alias, and only when no Mac entry exists.
    pull_key_text = (HUB_TASKS_DIR / "mac-pull-key").read_text(encoding="utf-8")
    assert 'alias_name="${usage_alias:-agentsview-mac}"' in pull_key_text
    assert 'begin="# >>> ${ALIAS} (dotfiles-v2 hub:mac-pull-key)"' in pull_key_text
    marker = "# >>> agentsview-mac (dotfiles-v2 hub:mac-pull-key)"
    assert marker in up_text
    # The key is forced to the AgentsView sync gate (#218); a bare `restrict` key can run any command.
    assert "assets/agentsview/pull-gate.sh" in pull_key_text
    assert 'line = f\'command="{gate}",from="{ip}",restrict {pub}\'' in pull_key_text
    assert "echo PWNED" in pull_key_text
    assert up_text.index('^host = \\"mac\\"') < up_text.index(marker)
    assert 'mac_ssh="agentsview-mac"' in up_text
    assert "could not probe ${host} for the Mac pull" in up_text

    # ssh-keygen writes ${key_priv}.pub, so migrate legacy .key.pub and rename after keygen.
    assert 'if [[ ! -s ${key_pub} && -s "${key_priv}.pub" ]]; then' in up_text
    assert 'mv -f "${key_priv}.pub" "${key_pub}"' in up_text
    assert 'rm -f "${key_priv}" "${key_priv}.pub" "${key_pub}"' in up_text

    # pc host lacks ~/.config/mise/config.toml, so hub:up owns the AgentsView pin/link.
    # It identifies a stale AgentsView executable by its version, rejects an unrelated executable,
    # and verifies the service path resolves to the pinned mise install before service restart.
    assert 'av_ver="0.49.1"' in up_text
    assert "if [[ -e ${av_bin} ]]; then" in up_text
    assert "refusing to replace non-executable entry at ${av_bin}" in up_text
    assert '"${av_bin}" version </dev/null' in up_text
    assert "refusing to replace unrecognized executable at ${av_bin}" in up_text
    assert (
        "if [[ ${av_current_ver} != ${av_ver} || ${av_current} != ${av_expected} ]]; then"
        in up_text
    )
    assert 'ln -sfn "${av_dir}/agentsview" "${av_bin}"' in up_text
    assert "if [[ ${av_actual} != ${av_expected} ]] ||" in up_text
    assert up_text.index("if [[ ${av_actual} != ${av_expected} ]] ||") < up_text.index(
        "systemctl --user restart dev.mise.vercel-board.service dev.mise.agentsview-hub.service"
    )
    assert (
        'mise -C "${REMOTE_HOME}" where "github:kenn-io/agentsview@${av_ver}"'
        in up_text
    )
    assert (
        'mise -C "${REMOTE_HOME}" install "github:DeusData/codebase-memory-mcp[asset_pattern=codebase-memory-mcp-linux-amd64-portable.tar.gz]@${cbm_ver}"'
        in up_text
    )
    # Nothing hub-owned lands in ~/.local/bin for tools the global mise config also declares: a copy or
    # link there shadows the mise shim and fails mise-doctor-clean.
    assert 'install -m 0755 "${cbm_dir}/codebase-memory-mcp"' not in up_text
    assert 'ln -sfn "${cbm_dir}/codebase-memory-mcp"' not in up_text
    assert 'ln -sfn "${ollama_dir}/bin/ollama"' not in up_text
    assert '--ollama-bin "${ollama_bin}"' in up_text
    assert (
        'cbm_out="$( ("${cbm_dir}/codebase-memory-mcp" --version) 2>/dev/null || true)"'
        in up_text
    )
    assert 'grep -Fq "${cbm_ver}" <<<"${cbm_out}"' in up_text
    assert (
        'mise -C "${REMOTE_HOME}" where "github:DeusData/codebase-memory-mcp@${cbm_ver}"'
        in up_text
    )
    assert up_text.index("# mise-floor-guard:end") < up_text.index('cbm_ver="')
    assert 'cbm_ver="' + CODEBASE_MEMORY_MCP_VERSION + '"' in up_text
    config = REPO_ROOT / "unix/home/.config/mise/config.toml"
    board_version = tomllib.loads(config.read_text())["tools"]["npm:@vercel/board"][
        "version"
    ]
    assert f"""grep -Fq '"version": "{board_version}"' "${{board_pkg}}" """ in up_text
    assert (
        'npm install --no-audit --no-fund --prefix "${board_prefix}" '
        f'"@vercel/board@{board_version}"' in up_text
    )
    assert 'ln -sfn "${vb_bin}" "${REMOTE_HOME}/.local/bin/vb"' in up_text
    assert 'mise -C "${REMOTE_HOME}" where "npm:@vercel/board@' not in up_text
    assert (
        'if [[ -x "$HOME/.local/bin/agentsview" ]]; then printf "%s/.local/bin/agentsview" "$HOME";'
        in up_text
    )


def test_hub_status_and_agent_up_invariants() -> None:
    status_text = (HUB_TASKS_DIR / "status").read_text(encoding="utf-8")
    assert 'check_http("http://127.0.0.1:8888/healthz", ok_codes=(200,))' in status_text
    assert 'check_http("http://127.0.0.1:8888/"' not in status_text

    agent_up_text = (HUB_TASKS_DIR / "agent-up").read_text(encoding="utf-8")
    assert "trap 'rm -rf \"${tmp_dir:-}\"; trap - RETURN' RETURN" in agent_up_text
    assert "trap 'rm -f \"${env_tmp:-}\"; trap - RETURN' RETURN" in agent_up_text
    assert 'rm -rf "${tmp_dir}"' in agent_up_text
    assert 'rm -f "${env_tmp}"' in agent_up_text
    assert agent_up_text.count("trap - RETURN") >= 4


REMOTE_PY = (
    REPO_ROOT / "unix" / "home" / ".config" / "mise" / "lib" / "pc_hub" / "remote.py"
)


def _hub_config(
    tmp_path: Path, cfg: Path, token: str, mac: str, interval: str
) -> list[str]:
    """argv for remote.py hub-config, run the way hub:up runs it (stdlib only, isolated)."""
    tok = tmp_path / "server-token"
    tok.write_text(token + "\n", encoding="utf-8")
    return [
        sys.executable,
        "-I",
        "-B",
        str(REMOTE_PY),
        "hub-config",
        str(cfg),
        str(tok),
        mac,
        interval,
    ]


def test_hub_up_agentsview_config_rewrite_is_idempotent(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    old_token = "ol" + "d"
    quoted_token = "to" + 'k"1'
    # Simulates a config corrupted by the pre-fix rewrite: the Mac [[remote_hosts]]
    # entry lost its `host` key, and a top-level `host` bind must still be dropped.
    cfg.write_text(
        f'host = "0.0.0.0"\nport = 8080\nauth_token = "{old_token}"\n\n'
        '[[remote_hosts]]\ntransport = "ssh"\ndestination = "me@mac"\ninterval = "5m"\n\n'
        '[[remote_hosts]]\nhost = "other"\ndestination = "x@y"\n',
        encoding="utf-8",
    )
    outputs = []
    for _ in range(3):
        subprocess.run(
            _hub_config(tmp_path, cfg, quoted_token, "me@mac", "15m"), check=True
        )
        outputs.append(cfg.read_text(encoding="utf-8"))
    assert outputs[0] == outputs[1] == outputs[2]
    data = tomllib.loads(outputs[-1])
    assert data["auth_token"] == quoted_token
    assert data["require_auth"] is True
    assert "host" not in data
    assert data["port"] == 8080
    hosts = data["remote_hosts"]
    # The Mac entry is repaired in place (keeping its position); --mac-interval owns its interval.
    assert [h.get("host") for h in hosts] == ["mac", "other"]
    assert hosts[0]["destination"] == "me@mac"
    assert hosts[0]["interval"] == "15m"
    assert all("host" in h for h in hosts)
    assert cfg.stat().st_mode & 0o777 == 0o600

    # Headers with trailing comments and single-quoted keys are still recognised.
    cfg.write_text(
        "port = 8080\n\n[[remote_hosts]] # mac\nhost = 'mac'\ndestination = 'old@mac'\n",
        encoding="utf-8",
    )
    subprocess.run(_hub_config(tmp_path, cfg, "to" + "k", "me@mac", "15m"), check=True)
    hosts = tomllib.loads(cfg.read_text(encoding="utf-8"))["remote_hosts"]
    assert [(h["host"], h["destination"]) for h in hosts] == [("mac", "me@mac")]


def test_hub_up_agentsview_config_rewrite_preserves_owner_content(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "config.toml"

    def run(text: str) -> subprocess.CompletedProcess[str]:
        cfg.write_text(text, encoding="utf-8")
        return subprocess.run(
            _hub_config(tmp_path, cfg, "to" + "k", "me@mac", "2h"),
            capture_output=True,
            text=True,
            check=False,
        )

    # A bracketed line inside a multi-line string or array is not a table header.
    assert run('motd = """\n[fake]\nx\n"""\ngrid = [\n [1],\n [2]\n]\n').returncode == 0
    data = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert data["motd"] == "[fake]\nx\n"
    assert data["grid"] == [[1], [2]]

    # A customised Mac entry keeps its own host name and extra keys; --mac-interval replaces its interval.
    assert (
        run(
            '[[remote_hosts]]\nhost = "box"\ndestination = "me@mac"\n'
            'interval = "1m"\nuser_note = "keep"\n'
        ).returncode
        == 0
    )
    (host,) = tomllib.loads(cfg.read_text(encoding="utf-8"))["remote_hosts"]
    assert host == {
        "host": "box",
        "destination": "me@mac",
        "interval": "2h",
        "user_note": "keep",
        "transport": "ssh",
    }

    # A `destination =` line inside a multi-line string is data, not the key.
    note = 'see\ndestination = "decoy"\n'
    assert (
        run(
            '[[remote_hosts]]\nhost = "mac"\nuser_note = """\nsee\ndestination = "decoy"\n"""\n'
            'destination = "old@mac"\n'
        ).returncode
        == 0
    )
    (host,) = tomllib.loads(cfg.read_text(encoding="utf-8"))["remote_hosts"]
    assert host["user_note"] == note
    assert host["destination"] == "me@mac"

    # Shapes the rewrite cannot handle fail closed and leave the file untouched.
    for bad in ('remote_hosts = [{host = "x"}]\n', "auth_token = \n"):
        result = run(bad)
        assert result.returncode != 0
        assert "left unchanged" in result.stderr
        assert cfg.read_text(encoding="utf-8") == bad


def test_hub_status_mac_pull_freshness(tmp_path: Path) -> None:
    import time
    from datetime import datetime

    from pc_hub.remote import mac_pull_state as check

    def stamp(ago: int) -> str:
        return datetime.fromtimestamp(time.time() - ago).strftime("%Y/%m/%d %H:%M:%S")

    assert check(tmp_path)[0] == "SKIPPED"
    (tmp_path / "config.toml").write_text("port = 8082\n", encoding="utf-8")
    assert check(tmp_path)[0] == "SKIPPED"
    (tmp_path / "config.toml").write_text(
        '[[remote_hosts]]\nhost = "mac"\ninterval = "15m"\n', encoding="utf-8"
    )
    assert check(tmp_path) == ("WARN", "no completed pull logged yet (interval 15m)")

    log = tmp_path / "debug.log"
    log.write_text(
        f"{stamp(600)} remote sync: host=mac phase=targets duration=1s\n"
        f"{stamp(500)} remote sync delta import: host=mac pending_paths=0\n"
        f"{stamp(499)} remote sync mac failed: boom\n",
        encoding="utf-8",
    )
    state, detail = check(tmp_path)
    assert state == "WARN" and detail.endswith(": boom")

    with log.open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp(120)} remote sync: host=mac phase=targets duration=1s\n")
        fh.write(f"{stamp(60)} remote sync delta import: host=mac pending_paths=0\n")
    assert check(tmp_path) == ("OK", "last good pull 1m ago (interval 15m)")

    # Other hosts, aborted imports and invalid dates are ignored; the daemon's failure form counts.
    with log.open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp(50)} remote sync delta import: host=mac2 pending_paths=0\n")
        fh.write(f"{stamp(49)} remote sync mac2 failed: other host\n")
        fh.write("2026/00/99 10:00:00 remote sync mac failed: bad date\n")
    assert check(tmp_path)[0] == "OK"
    with log.open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp(40)} remote sync: host=mac phase=targets duration=1s\n")
        fh.write(
            f"{stamp(39)} remote sync delta import: host=mac full_reason= "
            "journal_outcome=retained(aborted-before-processing)\n"
        )
        fh.write(f"{stamp(38)} scheduled remote sync mac: ssh exploded\n")
    state, detail = check(tmp_path)
    assert state == "WARN" and detail.endswith(": ssh exploded")
    assert "last good 1m ago" in detail
    log.write_text(
        f"{stamp(120)} remote sync: host=mac phase=targets duration=1s\n"
        f"{stamp(60)} remote sync delta import: host=mac pending_paths=0\n",
        encoding="utf-8",
    )

    log.rename(tmp_path / "debug.log.1")
    log.write_text(f"{stamp(30)} unrelated\n", encoding="utf-8")
    assert check(tmp_path)[0] == "OK"

    (tmp_path / "debug.log.1").write_text(
        f"{stamp(10800)} remote sync delta import: host=mac pending_paths=0\n",
        encoding="utf-8",
    )
    assert check(tmp_path) == ("WARN", "stale: last good pull 3h ago (interval 15m)")


RECIPE = (
    REPO_ROOT
    / "unix"
    / "home"
    / ".config"
    / "mise"
    / "assets"
    / "agentsview"
    / "semantic-search.toml"
).read_text(encoding="utf-8")


def test_rewrite_vector_enable_disable_is_idempotent() -> None:
    from pc_hub.remote import rewrite_vector

    base = 'auth_token = "t"\n\n[[remote_hosts]]\nhost = "a"\n'
    on = rewrite_vector(base, RECIPE, enable=True)
    assert rewrite_vector(on, RECIPE, enable=True) == on
    data = tomllib.loads(on)
    assert data["vector"] == tomllib.loads(RECIPE)["vector"]
    assert data["remote_hosts"] == [{"host": "a"}]
    off = rewrite_vector(on, RECIPE, enable=False)
    assert "vector" not in tomllib.loads(off)
    assert rewrite_vector(off, RECIPE, enable=False) == off
    # Disabling or re-enabling also replaces a hand-edited [vector] (including "quoted" headers).
    hand = base + '\n["vector"]\nenabled = false\n[vector.embeddings]\nmodel = "x"\n'
    assert (
        tomllib.loads(rewrite_vector(hand, RECIPE, enable=True))["vector"]
        == data["vector"]
    )


def test_rewrite_vector_ignores_headers_inside_strings() -> None:
    from pc_hub.remote import rewrite_vector

    text = 'motd = """\n[vector]\nnot a table\n"""\n'
    out = rewrite_vector(text, RECIPE, enable=True)
    assert tomllib.loads(out)["motd"] == "[vector]\nnot a table\n"


@pytest.mark.parametrize(
    "original",
    [
        "vector = {}\n",
        "vector.enabled = true\n",
        "vector = {enabled = true}\nport = 1\n",
    ],
)
def test_rewrite_vector_fails_closed_on_top_level_vector_keys(original: str) -> None:
    from pc_hub.remote import RewriteError, rewrite_vector

    for enable in (True, False):
        with pytest.raises(RewriteError, match=r"top-level vector keys|outside"):
            rewrite_vector(original, RECIPE, enable=enable)


def test_rewrite_vector_rejects_bad_recipe() -> None:
    from pc_hub.remote import RewriteError, rewrite_vector

    with pytest.raises(RewriteError, match=r"only hold"):
        rewrite_vector("", "port = 1\n[vector]\nenabled = true\n", enable=True)


def test_remote_py_cli_vector_dry_run_and_mac_pull(tmp_path: Path) -> None:
    import base64

    cfg = tmp_path / "config.toml"
    cfg.write_text('auth_token = "t"\n', encoding="utf-8")
    env = {**os.environ, "RECIPE_B64": base64.b64encode(RECIPE.encode()).decode()}
    src = REMOTE_PY.read_text(encoding="utf-8")
    # Run it exactly as the tasks do on pc: source via -c, isolated mode.
    p = subprocess.run(
        [sys.executable, "-I", "-B", "-c", src, "vector", str(cfg), "enable", "true"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert p.returncode == 0, p.stderr
    assert "enable: config changes" in p.stdout
    assert (
        cfg.read_text(encoding="utf-8") == 'auth_token = "t"\n'
    )  # dry run writes nothing
    p = subprocess.run(
        [sys.executable, "-I", "-B", "-c", src, "mac-pull", str(tmp_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(p.stdout) == [
        "SKIPPED",
        "no Mac [[remote_hosts]] entry (run hub:mac-pull-key, then hub:up)",
    ]
    p = subprocess.run(
        [sys.executable, "-I", "-B", "-c", src, "bogus"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert p.returncode == 2 and "usage:" in p.stderr


def test_remote_py_is_stdlib_only() -> None:
    import ast

    tree = ast.parse(REMOTE_PY.read_text(encoding="utf-8"))
    mods = {
        a.name.split(".")[0]
        for n in ast.walk(tree)
        if isinstance(n, ast.Import)
        for a in n.names
    }
    mods |= {
        n.module.split(".")[0]
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom) and n.module
    }
    assert mods <= set(sys.stdlib_module_names) | {"__future__"}, mods


def test_hub_config_writes_through_symlink_and_tightens_stale_tmp(
    tmp_path: Path,
) -> None:
    real = tmp_path / "real.toml"
    real.write_text("port = 8080\n", encoding="utf-8")
    link = tmp_path / "config.toml"
    link.symlink_to(real)
    stale = tmp_path / "real.toml.new"
    stale.write_text("junk", encoding="utf-8")
    stale.chmod(0o644)
    subprocess.run(_hub_config(tmp_path, link, "to" + "k", "", "15m"), check=True)
    assert link.is_symlink()
    assert tomllib.loads(real.read_text(encoding="utf-8"))["auth_token"] == "to" + "k"
    assert real.stat().st_mode & 0o777 == 0o600
    assert not stale.exists()


def test_rewrite_vector_disable_keeps_bracket_text_in_strings() -> None:
    from pc_hub.remote import rewrite_vector

    text = 'motd = """\n[vector]\nnot a table\n"""\n\n[vector]\nenabled = true\n'
    out = rewrite_vector(text, RECIPE, enable=False)
    data = tomllib.loads(out)
    assert data == {"motd": "[vector]\nnot a table\n"}


def test_hub_tasks_ship_remote_py_isolated() -> None:
    for name, sub in (("up", "hub-config"), ("vector", "vector")):
        text = (HUB_TASKS_DIR / name).read_text(encoding="utf-8")
        assert "HUB_REMOTE_B64=%q" in text
        assert f'python3 -I -B -c "${{hub_remote_src}}" {sub}' in text
        assert "[[ -n ${hub_remote_src} ]] ||" in text
    status = (HUB_TASKS_DIR / "status").read_text(encoding="utf-8")
    assert "HUB_REMOTE_B64=%q" in status and '"mac-pull"' in status


def _vb_route_fixture(
    tmp_path: Path, curl_rc: int
) -> tuple[Path, dict[str, str], Path]:
    """A fake vb install that dumps its proxy vars, plus a stub curl that logs its args and
    the proxy it saw, then exits curl_rc. Route cache and HOME live under tmp_path."""
    fake_home = tmp_path / "home"
    data_dir = fake_home / ".local" / "share" / "mise"
    bin_dir = (
        data_dir / "installs" / "npm-vercel-board" / "latest" / "node_modules" / ".bin"
    )
    bin_dir.mkdir(parents=True)
    fake_vb = bin_dir / "vb"
    fake_vb.write_text(
        '#!/usr/bin/env bash\nprintf "HTTPS_PROXY=%s|NODE_OPTIONS=%s\\n" "${HTTPS_PROXY:-}" "${NODE_OPTIONS:-}"\n',
        encoding="utf-8",
    )
    fake_vb.chmod(0o755)
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    curl_log = tmp_path / "curl.log"
    (stub_bin / "curl").write_text(
        "#!/bin/sh\n"
        f'printf "%s|proxy=%s\\n" "$*" "${{HTTPS_PROXY:-}}" >> "{curl_log}"\n'
        f"exit {curl_rc}\n",
        encoding="utf-8",
    )
    (stub_bin / "curl").chmod(0o755)
    entry = tmp_path / "vb"
    entry.symlink_to(VB_WRAPPER)
    env = {
        "HOME": str(fake_home),
        "MISE_DATA_DIR": str(data_dir),
        "XDG_RUNTIME_DIR": str(tmp_path / "run"),
        "PATH": f"{stub_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
        "BOARD_URL": "https://hub.tailnet.ts.net/board",
        "HTTPS_PROXY": "http://fnox:x@127.0.0.1:64729",
    }
    return entry, env, curl_log


def _ephemeral_listener() -> socket.socket:
    """A private listening port, so the tests never touch the shared 127.0.0.1:1055."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    return srv


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run_vb(
    entry: Path, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(entry), *(args or ("whoami",))],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


_DIRECT = "HTTPS_PROXY=|NODE_OPTIONS="


def _proxied(port: int) -> str:
    return f"HTTPS_PROXY=http://127.0.0.1:{port}|NODE_OPTIONS=--use-env-proxy"


def test_vb_wrapper_prefers_direct_and_falls_back_to_proxy(tmp_path: Path) -> None:
    with _ephemeral_listener() as srv:
        port = srv.getsockname()[1]
        ok_entry, ok_env, ok_log = _vb_route_fixture(tmp_path / "ok", curl_rc=0)
        ok_env["VB_TAILSCALED_PROXY_PORT"] = str(port)
        # Board answers directly -> no proxy although the tailscaled proxy is open (Tart VM).
        assert _run_vb(ok_entry, ok_env).stdout.strip() == _DIRECT
        # The probe hit the board host, without the fnox proxy in its environment.
        assert ok_log.read_text(encoding="utf-8").splitlines() == [
            "-s -o /dev/null --connect-timeout 1 --max-time 2 https://hub.tailnet.ts.net/|proxy="
        ]
        # Second call uses the cached route: no new probe.
        assert _run_vb(ok_entry, ok_env).stdout.strip() == _DIRECT
        assert len(ok_log.read_text(encoding="utf-8").splitlines()) == 1

        bad_entry, bad_env, _ = _vb_route_fixture(tmp_path / "bad", curl_rc=28)
        bad_env["VB_TAILSCALED_PROXY_PORT"] = str(port)
        # Direct times out -> the tailscaled proxy (pc container).
        assert _run_vb(bad_entry, bad_env).stdout.strip() == _proxied(port)
        # VB_ROUTE forces either route regardless of the probe or the cache.
        assert (
            _run_vb(bad_entry, {**bad_env, "VB_ROUTE": "direct"}).stdout.strip()
            == _DIRECT
        )
        assert _run_vb(
            ok_entry, {**ok_env, "VB_ROUTE": "proxy"}
        ).stdout.strip() == _proxied(port)


def test_vb_wrapper_probe_uses_url_arg_host_and_strips_userinfo_port(
    tmp_path: Path,
) -> None:
    with _ephemeral_listener() as srv:
        entry, env, log = _vb_route_fixture(tmp_path, curl_rc=0)
        env["VB_TAILSCALED_PROXY_PORT"] = str(srv.getsockname()[1])
        del env["BOARD_URL"]
        _run_vb(entry, env, "--url=https://me@board.tailnet.ts.net/x")
        assert "https://board.tailnet.ts.net/|" in log.read_text(encoding="utf-8")


def test_vb_wrapper_goes_direct_without_proxy_listener(tmp_path: Path) -> None:
    entry, env, log = _vb_route_fixture(tmp_path, curl_rc=28)
    env["VB_TAILSCALED_PROXY_PORT"] = str(_closed_port())
    # Native-Tailscale macOS host: no listener -> direct, fnox proxy cleared, no probe.
    assert _run_vb(entry, env).stdout.strip() == _DIRECT
    assert not log.exists()


def test_vb_wrapper_warns_on_unknown_route_and_assumes_direct_without_curl(
    tmp_path: Path,
) -> None:
    with _ephemeral_listener() as srv:
        entry, env, _ = _vb_route_fixture(tmp_path, curl_rc=28)
        env["VB_TAILSCALED_PROXY_PORT"] = str(srv.getsockname()[1])
        res = _run_vb(entry, {**env, "VB_ROUTE": "Direct"})
        assert "ignoring VB_ROUTE=Direct" in res.stderr
        assert res.stdout.strip() == _proxied(srv.getsockname()[1])
        # No curl on PATH: the probe cannot run, so take the direct route. PATH holds only
        # the tools the wrapper needs, so a system curl cannot stand in for the stub.
        no_curl = tmp_path / "no-curl-bin"
        no_curl.mkdir()
        for tool in ("bash", "env", "basename", "cat", "find", "mkdir", "sort", "tail"):
            found = shutil.which(tool, path="/usr/bin:/bin")
            assert found is not None
            (no_curl / tool).symlink_to(found)
        shutil.rmtree(tmp_path / "run")
        assert _run_vb(entry, {**env, "PATH": str(no_curl)}).stdout.strip() == _DIRECT


def _capture_fixture(
    tmp_path: Path, vb_body: str, *, vm: bool, ping_via: str = "[2001:db8::1]:41641"
) -> tuple[Path, dict[str, str], Path]:
    """Fake vb with the given shell body, a stub tailscale (netcheck / status / ping), and an
    optional Tart VM marker. Returns (entry, env, failures.log path)."""
    entry, env, _ = _vb_route_fixture(tmp_path, curl_rc=0)
    fake_vb = (
        Path(env["MISE_DATA_DIR"])
        / "installs"
        / "npm-vercel-board"
        / "latest"
        / "node_modules"
        / ".bin"
        / "vb"
    )
    fake_vb.write_text("#!/usr/bin/env bash\n" + vb_body + "\n", encoding="utf-8")
    stub_ts = tmp_path / "stub-tailscale"
    stub_ts.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do case $a in\n'
        "netcheck) printf '\\nReport:\\n\\t* UDP: true\\n\\t* IPv4: yes, x\\n"
        "\\t* IPv6: no, but OS has support\\n'; exit 0;;\n"
        'status) printf \'{"Peer":{"k":{"DNSName":"pc.example.ts.net.",'
        '"Tags":["tag:pc-x86"]}}}\'; exit 0;;\n'
        f"ping) echo 'pong from pc (100.64.0.1) via {ping_via} in 4ms'; exit 0;;\n"
        "esac; done\n",
        encoding="utf-8",
    )
    stub_ts.chmod(0o755)
    home = Path(env["HOME"])
    if vm:
        (home / ".config" / "dotfiles-v2").mkdir(parents=True)
        (home / ".config" / "dotfiles-v2" / "vm-env.sh").write_text(
            "", encoding="utf-8"
        )
    env["VB_TAILSCALE_BIN"] = str(stub_ts)
    env["VB_ROUTE"] = "direct"
    env["XDG_STATE_HOME"] = str(tmp_path / "state")
    # No rate limit unless a test asks for one.
    env["VB_CAPTURE_MIN_INTERVAL"] = "0"
    return entry, env, tmp_path / "state" / "vb-route" / "failures.log"


def _wait_for(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _log_lines(path: Path, n: int = 1) -> list[str]:
    _wait_for(
        lambda: (
            path.exists() and len(path.read_text(encoding="utf-8").splitlines()) >= n
        )
    )
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _run(entry: Path, env: dict[str, str], **kw) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(entry), "whoami"], env=env, capture_output=True, text=True, **kw
    )


def test_vb_wrapper_captures_path_state_on_failure_in_vm(tmp_path: Path) -> None:
    entry, env, log = _capture_fixture(tmp_path, "exit 3", vm=True)
    # A child that fails at once is the case where a kill -0 loop would lose the status.
    assert _run(entry, env).returncode == 3
    lines = _log_lines(log)
    assert len(lines) == 1
    stamp, rest = lines[0].split(" ", 1)
    assert len(stamp) == 16 and stamp.endswith("Z")
    assert rest == "event=vb-exit-3 route=direct ipv6=no udp=true pc_path=v6-direct"
    # Addresses never reach the log.
    assert "2001:db8" not in lines[0] and "100.64" not in lines[0]


def test_vb_wrapper_capture_parses_v4_derp_and_unknown_paths(tmp_path: Path) -> None:
    for via, want in (
        ("100.64.0.9:41641", "v4-direct"),
        ("DERP(ord)", "derp:ord"),
        ("peer-relay(x)", "?"),
    ):
        entry, env, log = _capture_fixture(
            tmp_path / want.replace("?", "unknown"), "exit 1", vm=True, ping_via=via
        )
        _run(entry, env)
        assert _log_lines(log)[0].endswith(f"pc_path={want}")


def test_vb_wrapper_logs_probe_failure_on_auto_route(tmp_path: Path) -> None:
    with _ephemeral_listener() as srv:
        entry, env, log = _capture_fixture(tmp_path, "echo ok", vm=True)
        # Auto route with the tailscaled proxy listening and a failing direct probe.
        del env["VB_ROUTE"]
        env["VB_TAILSCALED_PROXY_PORT"] = str(srv.getsockname()[1])
        (tmp_path / "stub-bin" / "curl").write_text(
            "#!/bin/sh\nexit 28\n", encoding="utf-8"
        )
        res = _run(entry, env)
        assert (res.returncode, res.stdout.strip()) == (0, "ok")
        assert _log_lines(log)[0].split(" ", 2)[1:] == [
            "event=probe-failed",
            "route=proxy ipv6=no udp=true pc_path=v6-direct",
        ]


def test_vb_wrapper_no_capture_on_success_outside_vm_or_user_interrupt(
    tmp_path: Path,
) -> None:
    cases = (
        ("ok", "echo fine", True, 0),
        ("novm", "exit 4", False, 4),
        ("int", "exit 130", True, 130),
    )
    logs = []
    for name, body, vm, rc in cases:
        entry, env, log = _capture_fixture(tmp_path / name, body, vm=vm)
        assert _run(entry, env).returncode == rc
        logs.append(log)
    # A capture always lands well inside this window when one is started.
    time.sleep(1.5)
    assert not any(log.exists() for log in logs)


def test_vb_wrapper_rate_limits_captures(tmp_path: Path) -> None:
    entry, env, log = _capture_fixture(tmp_path, "exit 1", vm=True)
    env["VB_CAPTURE_MIN_INTERVAL"] = "30"
    for _ in range(3):
        assert _run(entry, env).returncode == 1
    time.sleep(1.5)
    assert len(_log_lines(log)) == 1


def test_vb_wrapper_capture_never_delays_the_caller(tmp_path: Path) -> None:
    entry, env, log = _capture_fixture(tmp_path, "exit 1", vm=True)
    slow = Path(env["VB_TAILSCALE_BIN"])
    # Only netcheck is slow (6s), so the background capture still lands well inside the wait.
    stub = slow.read_text(encoding="utf-8")
    assert "netcheck) printf" in stub
    slow.write_text(stub.replace("netcheck) printf", "netcheck) sleep 6; printf"))
    t0 = time.monotonic()
    # Inside $(...): the substitution must not wait for the background netcheck.
    res = subprocess.run(
        ["bash", "-c", f'out="$({entry} whoami)"; echo "rc=$?"'],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.stdout.strip() == "rc=1"
    # Well under the stub sleep (no waiting) yet 4s above a normal run; the log lands inside the 10s _log_lines wait.
    assert time.monotonic() - t0 < 4.0
    assert len(_log_lines(log)) == 1


def test_vb_wrapper_passes_stdin_through_in_vm(tmp_path: Path) -> None:
    entry, env, _ = _capture_fixture(tmp_path, "cat", vm=True)
    res = _run(entry, env, input="hello from stdin\n")
    assert (res.returncode, res.stdout) == (0, "hello from stdin\n")


def _signal_fixture(
    tmp_path: Path, on_term_exit: int
) -> tuple[Path, dict[str, str], Path, Path]:
    ready = tmp_path / "ready"
    got = tmp_path / "got-signal"
    body = (
        f"trap 'touch {got}; exit {on_term_exit}' TERM HUP\n"
        f"touch {ready}\n"
        # Short sleeps, so no long-lived orphan survives the test.
        "while :; do sleep 0.05; done"
    )
    entry, env, _ = _capture_fixture(tmp_path, body, vm=True)
    return entry, env, ready, got


def test_vb_wrapper_forwards_term_and_returns_child_status(tmp_path: Path) -> None:
    entry, env, ready, got = _signal_fixture(tmp_path, on_term_exit=143)
    proc = subprocess.Popen([str(entry), "whoami"], env=env)
    assert _wait_for(ready.exists)
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=10) == 143
    assert got.exists()


def test_vb_wrapper_returns_handled_signal_status_not_128_plus_n(
    tmp_path: Path,
) -> None:
    # The child handles TERM and exits 0: the wrapper must report 0, not 143.
    for sig in (signal.SIGTERM, signal.SIGHUP):
        sub = tmp_path / sig.name
        sub.mkdir()
        entry, env, ready, got = _signal_fixture(sub, on_term_exit=0)
        proc = subprocess.Popen([str(entry), "whoami"], env=env)
        assert _wait_for(ready.exists)
        proc.send_signal(sig)
        assert proc.wait(timeout=10) == 0, sig.name
        assert got.exists(), sig.name


def test_vb_wrapper_tags_canary_captures_and_keeps_term_for_them(
    tmp_path: Path,
) -> None:
    # A tagged run's plain failure is labelled, never a bare vb-exit.
    entry, env, log = _capture_fixture(tmp_path / "fail", "exit 1", vm=True)
    env["VB_CAPTURE_TAG"] = "canary"
    assert _run(entry, env).returncode == 1
    assert _log_lines(log)[0].split(" ", 2)[1] == "event=canary-vb-exit-1"
    # A tagged run killed by TERM (the canary's own timeout on a stall) is still recorded,
    # while an untagged TERM is a user interrupt and is skipped (see the forwarding test).
    entry, env, ready, _ = _signal_fixture(tmp_path / "hang", on_term_exit=143)
    env["VB_CAPTURE_TAG"] = "canary"
    proc = subprocess.Popen([str(entry), "whoami"], env=env)
    assert _wait_for(ready.exists)
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=10) == 143
    hang_log = tmp_path / "hang" / "state" / "vb-route" / "failures.log"
    assert _log_lines(hang_log)[0].split(" ", 2)[1] == "event=canary-vb-exit-143"


def test_vb_wrapper_canary_and_real_captures_have_separate_rate_limits(
    tmp_path: Path,
) -> None:
    entry, env, log = _capture_fixture(tmp_path, "exit 1", vm=True)
    env["VB_CAPTURE_MIN_INTERVAL"] = "30"
    tagged = {**env, "VB_CAPTURE_TAG": "canary"}
    # A canary capture first, then a real failure inside the same window: both are logged,
    # and a second real failure is still rate-limited.
    for run_env in (tagged, env, env):
        assert _run(entry, run_env).returncode == 1
    time.sleep(1.5)
    events = sorted(line.split(" ", 2)[1] for line in _log_lines(log, 2))
    assert events == ["event=canary-vb-exit-1", "event=vb-exit-1"]
    stamps = sorted(p.name for p in log.parent.iterdir() if p.name.startswith(".last"))
    assert stamps == [".last-capture", ".last-capture-canary"]


def test_vb_wrapper_rejects_unsafe_capture_tags(tmp_path: Path) -> None:
    for i, bad in enumerate(("can ary", "x\nevent=forged", "a/../b", "t" * 33)):
        entry, env, log = _capture_fixture(tmp_path / str(i), "exit 1", vm=True)
        env["VB_CAPTURE_TAG"] = bad
        assert _run(entry, env).returncode == 1
        lines = _log_lines(log)
        # Still one record, with the tag replaced; the stamp name never carries the raw value.
        assert len(lines) == 1, bad
        assert lines[0].split(" ", 2)[1] == "event=invalid-tag-vb-exit-1", bad
        assert sorted(
            p.name for p in log.parent.iterdir() if p.name.startswith(".last")
        ) == [".last-capture-invalid-tag"], bad


# --- Telemetry B2 (#285 wave 1a): B1/B2 allowlist, drift, packaging, pinned validation, replay ---

PC_COMPOSE_REL = "docker/pc-hub/compose.yaml"
OTELCOL_CFG_REL = "docker/pc-hub/otelcol/config.yaml"
CADDYFILE_REL = "docker/pc-hub/Caddyfile"
MAC_COMPOSE_REL = "docker/mac-agent/compose.yaml"
DOCKER_FIXTURES = os.environ.get("PC_HUB_DOCKER_FIXTURES") == "1"
needs_docker = pytest.mark.skipif(
    not (DOCKER_FIXTURES and shutil.which("docker")),
    reason="set PC_HUB_DOCKER_FIXTURES=1 with a reachable Docker daemon to run pinned-image fixtures",
)


def _mutate(root: Path, rel: str, old: str, new: str) -> None:
    path = root / rel
    text = path.read_text(encoding="utf-8")
    assert old in text, f"fixture anchor missing in {rel}: {old!r}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def _remove_service(root: Path, name: str) -> None:
    path = root / PC_COMPOSE_REL
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    out: list[str] = []
    skipping = False
    for line in lines:
        if line.rstrip("\n") == f"  {name}:":
            skipping = True
            continue
        # A sibling service ("  name:") or a top-level key ends the removed block.
        if skipping and line.strip() and not line.startswith("   "):
            skipping = False
        if not skipping:
            out.append(line)
    path.write_text("".join(out), encoding="utf-8")


CADDY_OTEL_PATHS = "path /otel/v1/logs /otel/v1/metrics /otel/v1/traces"
B2_DRIFT_CASES = {
    "duplicate_anonymous_env": (
        (
            PC_COMPOSE_REL,
            "      GF_AUTH_ANONYMOUS_ENABLED: 'false'\n",
            "      GF_AUTH_ANONYMOUS_ENABLED: 'false'\n      GF_AUTH_ANONYMOUS_ENABLED: 'true'\n",
        ),
        "lgtm` block fingerprint",
    ),
    "grafana_auth_proxy": (
        (
            PC_COMPOSE_REL,
            "      GF_AUTH_ANONYMOUS_ENABLED: 'false'\n",
            "      GF_AUTH_ANONYMOUS_ENABLED: 'false'\n      GF_AUTH_PROXY_ENABLED: 'true'\n",
        ),
        "lgtm` block fingerprint",
    ),
    "cap_add": (
        (
            PC_COMPOSE_REL,
            "    mem_limit: 3g\n",
            "    mem_limit: 3g\n    cap_add: [SYS_ADMIN]\n",
        ),
        "lgtm` block fingerprint",
    ),
    "read_only_removed": (
        (PC_COMPOSE_REL, "    read_only: true\n", ""),
        "telemetry-guard` block fingerprint",
    ),
    "ingest_token_hardcoded": (
        (
            PC_COMPOSE_REL,
            "    mem_limit: 512m\n",
            "    mem_limit: 512m\n    environment:\n      PC_HUB_OTEL_INGEST_TOKEN: fixed"
            + "-default\n",
        ),
        "`PC_HUB_OTEL_INGEST_TOKEN` must not appear in compose",
    ),
    "unreviewed_service": (
        (
            PC_COMPOSE_REL,
            "\nnetworks:\n",
            "\n  metrics:\n    image: prom/prometheus:v3.0.0@sha256:"
            + "b" * 64
            + "\n\nnetworks:\n",
        ),
        "service `metrics` is not in the reviewed pc-hub service set",
    ),
    "flow_list_wildcard_port": (
        (
            PC_COMPOSE_REL,
            "    ports:\n      - 127.0.0.1:8888:8080\n",
            "    ports: ['0.0.0.0:8888:8080']\n",
        ),
        "ports must be block items bound to 127.0.0.1",
    ),
    "grafana_gate_removed": (
        (
            CADDYFILE_REL,
            '\t\trespond @gf_need_ts_auth "Tailscale-User-Login header required" 401\n',
            "",
        ),
        "Caddy block `handle @grafana {` fingerprint",
    ),
    "ingest_allows_get": (
        (CADDYFILE_REL, "method POST\n", "method POST GET\n"),
        "Caddy block `handle /otel/* {` fingerprint",
    ),
    "identity_strip_removed": (
        (CADDYFILE_REL, "\t\t\t\theader_up -Tailscale-User-Name\n", ""),
        "Caddy block `handle /otel/* {` fingerprint",
    ),
    "extra_collector_route": (
        (
            CADDYFILE_REL,
            "\t# Telemetry B2",
            "\thandle /otel2/* {\n\t\treverse_proxy 127.0.0.1:14318\n\t}\n\n\t# Telemetry B2",
        ),
        "upstream `127.0.0.1:14318` must appear exactly once",
    ),
    "ingest_path_appended": (
        (CADDYFILE_REL, CADDY_OTEL_PATHS + "\n", CADDY_OTEL_PATHS + " /otel/*\n"),
        "Caddy block `handle /otel/* {` fingerprint",
    ),
    "platform_unpinned": (
        (PC_COMPOSE_REL, "    platform: linux/amd64\n", ""),
        "must pin `platform: linux/amd64`",
    ),
    "anonymous_commented_out": (
        (
            PC_COMPOSE_REL,
            "      GF_AUTH_ANONYMOUS_ENABLED: 'false'",
            "      # GF_AUTH_ANONYMOUS_ENABLED: 'false'",
        ),
        "GF_AUTH_ANONYMOUS_ENABLED: 'false'",
    ),
    "loki_retention_removed": (
        (
            "docker/pc-hub/lgtm/loki-config.yaml",
            "  retention_period: 720h",
            "  retention_period: 0s",
        ),
        "retention_period: 720h",
    ),
    "tempo_retention_removed": (
        (
            "docker/pc-hub/lgtm/tempo-config.yaml",
            "block_retention: 720h",
            "block_retention: 0s",
        ),
        "block_retention: 720h",
    ),
    # Disk caps (#285 wave 1b blocker 7): each store is bounded in time and size, and container logs rotate.
    "lgtm_log_cap_removed": (
        (
            PC_COMPOSE_REL,
            "    container_name: pc-hub-lgtm\n    logging:\n      driver: json-file\n"
            "      options:\n        max-size: 10m\n        max-file: '3'\n",
            "    container_name: pc-hub-lgtm\n",
        ),
        "telemetry service `lgtm` must rotate container logs",
    ),
    "otelcol_log_cap_unbounded": (
        (
            PC_COMPOSE_REL,
            "    container_name: pc-hub-otelcol\n    logging:\n      driver: json-file\n"
            "      options:\n        max-size: 10m\n",
            "    container_name: pc-hub-otelcol\n    logging:\n      driver: json-file\n"
            "      options:\n",
        ),
        "telemetry service `otelcol` must rotate container logs",
    ),
    "prometheus_size_cap_removed": (
        (
            PC_COMPOSE_REL,
            " --storage.tsdb.retention.size=8GB",
            "",
        ),
        "--storage.tsdb.retention.size=8GB",
    ),
    "pyroscope_retention_removed": (
        (
            "docker/pc-hub/lgtm/pyroscope-config.yaml",
            "  retention_period: 720h",
            "  retention_period: 0",
        ),
        "retention_period: 720h",
    ),
    "dashboards_editable_in_ui": (
        (
            "docker/pc-hub/lgtm/grafana-dashboards.yaml",
            "allowUiUpdates: false",
            "allowUiUpdates: true",
        ),
        "allowUiUpdates: false",
    ),
    "missing_service": (None, "telemetry service `lgtm` missing"),
    "admin_password_env_returns": (
        (
            PC_COMPOSE_REL,
            "      GF_AUTH_ANONYMOUS_ENABLED: 'false'\n",
            "      GF_AUTH_ANONYMOUS_ENABLED: 'false'\n      GF_SECURITY_ADMIN_PASSWORD: ${PC_HUB_GRAFANA_ADMIN_PASSWORD:-}\n",
        ),
        "`GF_SECURITY_ADMIN_PASSWORD` must not appear in compose",
    ),
    "backend_published_on_host": (
        (
            PC_COMPOSE_REL,
            "    mem_limit: 3g\n",
            "    mem_limit: 3g\n    ports:\n      - 127.0.0.1:19090:9090\n",
        ),
        "lgtm` ports must be exactly",
    ),
    "telemetry_network_not_internal": (
        (PC_COMPOSE_REL, "    internal: true\n", ""),
        "network `telemetry` (driver, internal flag and ipam)",
    ),
    "prometheus_listens_wide": (
        (
            PC_COMPOSE_REL,
            "--web.listen-address=127.0.0.1:9090",
            "--web.listen-address=0.0.0.0:9090",
        ),
        "--web.listen-address=127.0.0.1:9090",
    ),
    "loki_binds_all": (
        (
            "docker/pc-hub/lgtm/loki-config.yaml",
            "http_listen_address: 127.0.0.1",
            "http_listen_address: 0.0.0.0",
        ),
        "http_listen_address: 127.0.0.1",
    ),
    "tempo_binds_all": (
        (
            "docker/pc-hub/lgtm/tempo-config.yaml",
            "grpc_listen_address: 127.0.0.1",
            "grpc_listen_address: 0.0.0.0",
        ),
        "grpc_listen_address: 127.0.0.1",
    ),
    "lgtm_collector_health_wide": (
        (
            "docker/pc-hub/lgtm/otelcol-config.yaml",
            "endpoint: 127.0.0.1:13133",
            "endpoint: 0.0.0.0:13133",
        ),
        "docker/pc-hub/lgtm/otelcol-config.yaml",
    ),
    "lgtm_collector_extra_receiver": (
        (
            "docker/pc-hub/lgtm/otelcol-config.yaml",
            "  prometheus/collector:\n",
            "  jaeger:\n    protocols:\n      grpc:\n        endpoint: 0.0.0.0:14250\n  prometheus/collector:\n",
        ),
        "fingerprint",
    ),
    "guard_exits_early": (
        ("docker/pc-hub/lgtm/guard.sh", "exit $((fail * 64))", "exit 0"),
        "docker/pc-hub/lgtm/guard.sh",
    ),
    "entrypoint_early_exec": (
        (
            "docker/pc-hub/lgtm/entrypoint.sh",
            "/otel-lgtm/entrypoint.sh &",
            "exec /otel-lgtm/entrypoint.sh\n/otel-lgtm/entrypoint.sh &",
        ),
        "docker/pc-hub/lgtm/entrypoint.sh",
    ),
    "gate_extra_site": (
        (
            "docker/pc-hub/telemetry-gate.Caddyfile",
            "http://:3000 {",
            "http://:9090 {\n\treverse_proxy lgtm:9090\n}\n\nhttp://:3000 {",
        ),
        "telemetry-gate.Caddyfile",
    ),
    "gate_admin_open": (
        (
            "docker/pc-hub/telemetry-gate.Caddyfile",
            "admin off",
            "admin 0.0.0.0:2019",
        ),
        "telemetry-gate.Caddyfile",
    ),
    "telemetry_network_ipam_changed": (
        (PC_COMPOSE_REL, "- subnet: 172.29.77.0/24", "- subnet: 172.29.78.0/24"),
        "network `telemetry`",
    ),
    "telemetry_edge_internal": (
        (
            PC_COMPOSE_REL,
            "  telemetry-edge:\n    driver: bridge\n",
            "  telemetry-edge:\n    driver: bridge\n    internal: true\n",
        ),
        "network `telemetry-edge`",
    ),
    "top_level_secrets": (
        (
            PC_COMPOSE_REL,
            "\nvolumes:\n",
            "\nsecrets:\n  x:\n    file: ./x\n\nvolumes:\n",
        ),
        "top-level `secrets:`",
    ),
    "grafana_matcher_only_in_comment": (
        (
            CADDYFILE_REL,
            "\t@grafana path /grafana /grafana/*\n",
            "\t@grafana path /grafana*\n\t# @grafana path /grafana /grafana/*\n",
        ),
        "missing exact Caddy line",
    ),
    "caddy_token_only_in_comment": (
        (CADDYFILE_REL, "\t\tmethod POST\n", "\t\t# method POST\n"),
        "method POST",
    ),
    "grafana_prefix_glob": (
        (CADDYFILE_REL, "@grafana path /grafana /grafana/*", "@grafana path /grafana*"),
        "@grafana path /grafana /grafana/*",
    ),
    "bare_otel_denial_removed": (
        (CADDYFILE_REL, "@telemetry_denied path /otel* ", "@telemetry_denied path "),
        "@telemetry_denied path /otel*",
    ),
    "wrong_digest": (
        (
            PC_COMPOSE_REL,
            "otel/opentelemetry-collector-contrib:0.166.0@sha256:3e18",
            "otel/opentelemetry-collector-contrib:0.166.0@sha256:3e19",
        ),
        "image must be exactly",
    ),
    "tag_only_image": (
        (
            PC_COMPOSE_REL,
            "image: grafana/otel-lgtm:0.42.0@sha256:4985d774edb38c05314eb517b929af7464340d8e025e4aff789d395ca74281f1",
            "image: grafana/otel-lgtm:0.42.0",
        ),
        "image must be exactly",
    ),
    "wrong_project": (
        (PC_COMPOSE_REL, "name: pc-hub\n", "name: other-hub\n"),
        "Compose project must be `name: pc-hub`",
    ),
    "untrusted_config": (
        (OTELCOL_CFG_REL, "limit_mib: 400", "limit_mib: 401"),
        "config fingerprint",
    ),
    "new_open_port": (
        (
            PC_COMPOSE_REL,
            "      - 127.0.0.1:14318:4318\n",
            "      - 127.0.0.1:14318:4318\n      - 127.0.0.1:14317:4317\n",
        ),
        "telemetry-gate` ports must be exactly",
    ),
    "wildcard_bind": (
        (PC_COMPOSE_REL, "      - 127.0.0.1:13000:3000", "      - 0.0.0.0:13000:3000"),
        "must stay on 127.0.0.1",
    ),
    "changed_network": (
        (
            PC_COMPOSE_REL,
            "      telemetry:\n        ipv4_address: 172.29.77.11\n",
            "      telemetry:\n        ipv4_address: 172.29.77.11\n      searxng-net:\n",
        ),
        "otelcol` networks must be exactly",
    ),
    "host_network": (
        (
            PC_COMPOSE_REL,
            "    container_name: pc-hub-otelcol\n",
            "    container_name: pc-hub-otelcol\n    network_mode: host\n",
        ),
        "network_mode must be",
    ),
    "profile_removed": (
        (PC_COMPOSE_REL, "    profiles: [telemetry]\n", ""),
        "must be gated by `profiles: [telemetry]`",
    ),
    "command_override": (
        (
            PC_COMPOSE_REL,
            "command: [--config=/etc/otelcol/config.yaml]",
            "command: [--config=/tmp/other.yaml]",
        ),
        "command must be",
    ),
    "anonymous_grafana": (
        (
            PC_COMPOSE_REL,
            "GF_AUTH_ANONYMOUS_ENABLED: 'false'",
            "GF_AUTH_ANONYMOUS_ENABLED: 'true'",
        ),
        "GF_AUTH_ANONYMOUS_ENABLED: 'false'",
    ),
    "backend_egress": (
        (
            PC_COMPOSE_REL,
            "    driver: bridge\n    internal: true\n",
            "    driver: bridge\n",
        ),
        "internal bridge",
    ),
    "extra_unmasked_sink": (
        (
            OTELCOL_CFG_REL,
            "exporters:\n  otlp_http/lgtm:\n",
            "exporters:\n  debug/raw:\n    verbosity: detailed\n  otlp_http/lgtm:\n",
        ),
        "exporters must be exactly",
    ),
    "masking_skipped": (
        (
            OTELCOL_CFG_REL,
            "processors: [memory_limiter, redaction/secrets, transform/secrets, filter/unmaskable, batch]",
            "processors: [memory_limiter, batch]",
        ),
        "must start with memory_limiter, redaction/secrets, transform/secrets, filter/unmaskable",
    ),
    "otel_in_other_service": (
        (
            PC_COMPOSE_REL,
            # Anchor on the container name, not the image tag, so a Renovate valkey bump keeps the fixture.
            "    container_name: pc-hub-valkey\n",
            "    labels: [grafana/alloy]\n    container_name: pc-hub-valkey\n",
        ),
        "service `valkey`",
    ),
    "mac_compose_otel": (
        (
            MAC_COMPOSE_REL,
            "services:\n",
            "services:\n  otelcol:\n    image: otel/opentelemetry-collector-contrib:0.166.0@sha256:3e18fe04181de50bdd72e23ad4a4d6214b54351e63d496f1c58127cc4541ad7f\n",
        ),
        "docker/mac-agent/compose.yaml: forbidden Tier-0 B1",
    ),
    "beszel_auth_regression": (
        (
            PC_COMPOSE_REL,
            "TRUSTED_AUTH_HEADER: Tailscale-User-Login",
            "TRUSTED_AUTH_HEADER: X-Other",
        ),
        "TRUSTED_AUTH_HEADER",
    ),
    "otel_route_widened": (
        (
            CADDYFILE_REL,
            "path /otel/v1/logs /otel/v1/metrics /otel/v1/traces",
            "path /otel/*",
        ),
        "path /otel/v1/logs",
    ),
    # #323 advisory F1: the lgtm hop must stay authenticated on both sides and the token must stay mounted.
    "hop_receiver_auth_removed": (
        (
            "docker/pc-hub/lgtm/otelcol-config.yaml",
            "        auth:\n          authenticator: bearertokenauth/hop\n",
            "",
        ),
        "missing required `authenticator: bearertokenauth/hop`",
    ),
    "hop_extension_not_enabled": (
        (
            "docker/pc-hub/lgtm/otelcol-config.yaml",
            "extensions: [bearertokenauth/hop, health_check]",
            "extensions: [health_check]",
        ),
        "missing required `extensions: [bearertokenauth/hop, health_check]`",
    ),
    "front_exporter_auth_removed": (
        (
            "docker/pc-hub/otelcol/config.yaml",
            "    endpoint: http://lgtm:4318\n    auth:\n      authenticator: bearertokenauth/hop\n",
            "    endpoint: http://lgtm:4318\n",
        ),
        "missing required collector setting `endpoint: http://lgtm:4318",
    ),
    "lgtm_token_mount_removed": (
        (
            PC_COMPOSE_REL,
            "      - ./lgtm/dashboards:/otel-lgtm/dashboards-ai-harness:ro\n      - type: bind\n"
            "        source: ${PC_HUB_SECRETS_DIR:-./secrets}/otel_hop_token\n"
            "        target: /run/pc-hub-secrets/otel_hop_token\n        read_only: true\n"
            "        bind:\n          create_host_path: false\n",
            "      - ./lgtm/dashboards:/otel-lgtm/dashboards-ai-harness:ro\n",
        ),
        "telemetry service `lgtm` volumes must be exactly",
    ),
}


@pytest.mark.parametrize("case", sorted(B2_DRIFT_CASES))
def test_b2_allowlist_drift_fixtures_fail(tmp_path: Path, case: str) -> None:
    root = tmp_path / case
    _seed_minimal_hub_repo(root)
    assert validate_pc_hub_repo(root).ok is True
    mutation, expected = B2_DRIFT_CASES[case]
    if mutation is None:
        _remove_service(root, "lgtm")
    else:
        _mutate(root, *mutation)
    out = validate_pc_hub_repo(root)
    assert out.ok is False, case
    joined = "\n".join(out.violations)
    assert expected in joined, joined


def test_b1_default_profile_has_zero_otel_and_scrutiny_stays_outside_compose(
    tmp_path: Path,
) -> None:
    compose_text = (REPO_ROOT / PC_COMPOSE_REL).read_text(encoding="utf-8")
    # All four telemetry services are profile-gated, so a plain `docker compose up` stays B1.
    assert compose_text.count("    profiles: [telemetry]\n") == 4
    # #282 runs Scrutiny as a systemd-managed `docker run` (assets/pc/scrutiny.service), outside this
    # Compose file, so the validator never sees it. Inside Compose it would be an unreviewed service.
    assert "scrutiny" not in compose_text
    root = tmp_path / "scrutiny"
    _seed_minimal_hub_repo(root)
    _mutate(
        root,
        PC_COMPOSE_REL,
        "\nnetworks:\n",
        "\n  scrutiny:\n    image: ghcr.io/analogj/scrutiny:v0.8.1-omnibus@sha256:"
        + "a" * 64
        + "\n\nnetworks:\n",
    )
    out = validate_pc_hub_repo(root)
    assert [
        v for v in out.violations if "service `scrutiny` is not in the reviewed" in v
    ]
    assert not [v for v in out.violations if "OTel" in v], out.violations


def test_otelcol_config_is_rendered_from_reviewed_subset() -> None:
    import yaml

    rendered = render_otelcol_config(REPO_ROOT)
    committed = (REPO_ROOT / OTELCOL_CFG_REL).read_text(encoding="utf-8")
    # The committed file is the render after `hk fix -S ryl-format`, so compare the YAML documents.
    assert yaml.safe_load(rendered) == yaml.safe_load(committed), (
        "regenerate docker/pc-hub/otelcol/config.yaml with render_otelcol_config(), then hk fix -S ryl-format"
    )
    import hashlib

    assert hashlib.sha256(committed.encode()).hexdigest() == OTELCOL_CONFIG_SHA256
    subset = json.loads(
        (REPO_ROOT / "docker/pc-hub/otelcol/gitleaks-subset.json").read_text(
            encoding="utf-8"
        )
    )
    assert subset["commit"] == "83d9cd684c87d95d656c1458ef04895a7f1cbd8e"
    assert subset["version"] == "v8.30.1"
    notice = (REPO_ROOT / "docker/pc-hub/otelcol/NOTICE").read_text(encoding="utf-8")
    assert "MIT License" in notice and subset["commit"] in notice
    rules_md = (REPO_ROOT / "docker/pc-hub/otelcol/RULES.md").read_text(
        encoding="utf-8"
    )
    for rule in subset["rules"]:
        assert f"`{rule['id']}`" in rules_md


def _ts_probe(
    *, funnel: dict | None = None, serve: dict | None = None, **overrides: object
) -> dict:
    """A healthy `tailscale serve/funnel status --json` pair, with per-test overrides."""
    serve_doc = serve or {
        "TCP": {"443": {"HTTPS": True}},
        "Web": {
            "pc.example.ts.net:443": {
                "Handlers": {"/": {"Proxy": "http://127.0.0.1:8880"}}
            }
        },
    }
    funnel_doc = funnel if funnel is not None else {}
    probe: dict = {
        "serve_rc": 0,
        "serve_json": json.dumps(serve_doc),
        "funnel_rc": 0,
        "funnel_json": json.dumps(funnel_doc),
    }
    probe.update(overrides)
    return probe


def test_check_tailscale_exposure_fails_closed_on_funnel_and_unknown_state() -> None:
    from pc_hub.config import check_tailscale_exposure

    assert check_tailscale_exposure(_ts_probe()) == []
    assert (
        check_tailscale_exposure(
            _ts_probe(funnel={"AllowFunnel": {"pc.example.ts.net:443": False}})
        )
        == []
    )
    on = check_tailscale_exposure(
        _ts_probe(funnel={"AllowFunnel": {"pc.example.ts.net:443": True}})
    )
    assert on and "Funnel is ON" in on[0]
    # The serve JSON carries AllowFunnel too; either document turning it on fails.
    assert check_tailscale_exposure(
        _ts_probe(
            serve={
                "AllowFunnel": {"pc.example.ts.net:443": True},
                "Web": {
                    "pc.example.ts.net:443": {
                        "Handlers": {"/": {"Proxy": "http://127.0.0.1:8880"}}
                    }
                },
            }
        )
    )
    for bad in (
        _ts_probe(funnel_rc=1),
        _ts_probe(serve_rc=1),
        _ts_probe(funnel_json="not json"),
        _ts_probe(serve_json="[]"),
        _ts_probe(funnel={"AllowFunnel": {"h:443": "maybe"}}),
        _ts_probe(funnel={"AllowFunnel": ["h:443"]}),
        _ts_probe(funnel_json=""),
        _ts_probe(serve_rc=False),
        _ts_probe(serve_rc="0"),
        _ts_probe(serve={"Web": {}}),
        _ts_probe(
            serve={
                "Web": {
                    "h:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8880"}}}
                },
                "TCP": {"22": {"TCPForward": "127.0.0.1:22"}},
            }
        ),
        _ts_probe(
            serve={
                "Web": {
                    "h:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8880"}}}
                },
                "Foreground": {
                    "sess": {
                        "AllowFunnel": {"h:443": True},
                        "Web": {
                            "h:443": {
                                "Handlers": {"/": {"Proxy": "http://127.0.0.1:8880"}}
                            }
                        },
                    }
                },
            }
        ),
        _ts_probe(
            serve={
                "Web": {
                    "h:443": {
                        "Handlers": {
                            "/": {"Proxy": "http://127.0.0.1:8880"},
                            "/x": {"Proxy": "http://127.0.0.1:3000"},
                        }
                    }
                }
            }
        ),
        _ts_probe(
            serve={
                "Web": {
                    "h:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:9999"}}}
                }
            }
        ),
        _ts_probe(
            serve={
                "Web": {
                    "h:443": {
                        "Handlers": {
                            "/": {"Proxy": "http://127.0.0.1:8880"},
                            "/f": {"Path": "/etc"},
                        }
                    }
                }
            }
        ),
        _ts_probe(
            serve={
                "Web": {
                    "h:443": {
                        "Handlers": {
                            "/": {"Proxy": "http://127.0.0.1:8880"},
                            "/t": {"Text": "hello"},
                        }
                    }
                }
            }
        ),
        _ts_probe(
            serve={
                "Web": {
                    "h:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8880"}}}
                },
                "Foreground": {"sess": {"AllowFunnel": {"h:443": "yes"}}},
            }
        ),
        _ts_probe(
            funnel={
                "Foreground": {"sess": {"TCP": {"22": {"TCPForward": "127.0.0.1:22"}}}}
            }
        ),
        _ts_probe(funnel={"Services": {"svc:x": {"TCP": {"443": {"HTTPS": True}}}}}),
        _ts_probe(serve={"Web": ["not", "a", "dict"]}),
        _ts_probe(funnel={"Web": {"h:443": {"Handlers": "x"}}}),
        _ts_probe(funnel={"TCP": {"22": "forward"}}),
        _ts_probe(funnel={"Foreground": {"sess": {"AllowFunnel": ["h:443"]}}}),
        _ts_probe(funnel={"Foreground": {"sess": "x"}}),
        _ts_probe(
            funnel={"Web": {"h:443": {"Handlers": {"/r": {"Redirect": "http://x"}}}}}
        ),
    ):
        assert check_tailscale_exposure(bad), bad
    assert check_tailscale_exposure(None)
    assert check_tailscale_exposure(cast("Any", "nope"))


def test_otelcol_coverage_matrix_names_every_replay_field_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RULES.md lists a replay case for each masked field, and the config uses explicit contexts."""
    monkeypatch.syspath_prepend(str(REPO_ROOT / "tests" / "fixtures" / "otel"))

    mask_cases = importlib.import_module("mask_cases")
    rules_md = (REPO_ROOT / "docker/pc-hub/otelcol/RULES.md").read_text(
        encoding="utf-8"
    )
    cases, _ = mask_cases.build_cases("j")
    field_ids = [c.cid for c in cases if "collide" not in c.cid and c.cid != "t-links"]
    assert len(field_ids) >= 40
    # A case id appears in the matrix as `<suffix>` (shared fields: signal letter dropped) or in full.
    missing = [
        cid
        for cid in field_ids
        if f"`{cid}`" not in rules_md and f"`{cid[2:]}`" not in rules_md
    ]
    assert missing == [], missing
    committed = (REPO_ROOT / OTELCOL_CFG_REL).read_text(encoding="utf-8")
    import yaml

    doc = yaml.safe_load(committed)
    for key, contexts in (
        ("trace_statements", {"resource", "scope", "span", "spanevent"}),
        ("log_statements", {"resource", "scope", "log"}),
        ("metric_statements", {"resource", "scope", "metric", "datapoint", "exemplar"}),
    ):
        blocks = doc["processors"]["transform/secrets"][key]
        assert {b["context"] for b in blocks} == contexts, key


def test_combined_doctor_verdict_fails_when_offline_fails_but_live_passes(
    tmp_path: Path,
) -> None:
    good = validate_pc_hub_repo(REPO_ROOT)
    root = tmp_path / "bad"
    _seed_minimal_hub_repo(root)
    _mutate(root, PC_COMPOSE_REL, "    profiles: [telemetry]\n", "")
    bad = validate_pc_hub_repo(root)
    live_ok = {"ok": True, "errors": [], "tailscale": _ts_probe()}
    live_bad = {"ok": False, "errors": ["forbidden running container: x"]}
    assert combine_hub_verdict(good, live_ok)["ok"] is True
    verdict = combine_hub_verdict(bad, live_ok)
    assert (
        verdict["ok"] is False
        and verdict["live"]["ok"] is True
        and verdict["offline"]["violations"]
    )
    assert combine_hub_verdict(good, live_bad)["ok"] is False
    assert combine_hub_verdict(good, {})["ok"] is False
    # A live report with no Serve/Funnel probe is an unknown state, which fails closed.
    assert combine_hub_verdict(good, {"ok": True, "errors": []})["ok"] is False
    doctor_text = (HUB_TASKS_DIR / "doctor").read_text(encoding="utf-8")
    assert "combine_hub_verdict" in doctor_text
    assert "LIVE_TELEMETRY_CONTAINERS" in doctor_text
    assert LIVE_TELEMETRY_CONTAINERS == {
        "pc-hub-otelcol": OTELCOL_IMAGE,
        "pc-hub-lgtm": LGTM_IMAGE,
        "pc-hub-telemetry-gate": CADDY_IMAGE,
        "pc-hub-telemetry-guard": CADDY_IMAGE,
    }
    # Exact match, not a prefix: a suffixed reference must not pass the live allowlist.
    assert "image != allowed[name]" in doctor_text
    assert "startswith(allowed" not in doctor_text
    # The live probe runs on pc; compile it here and pin the B2 runtime checks it must make.
    remote_src = doctor_text.split("python3 - <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    compile(remote_src, "hub-doctor-live", "exec")
    for probe in (
        "publishes beyond loopback",
        "ingest with {label} expected 401",
        "must refuse GET",
        "/grafana/ without Tailscale-User-Login expected 401",
        "default admin/admin credential expected 401",
    ):
        assert probe in remote_src


def test_hub_up_packaging_resolves_every_staged_file(tmp_path: Path) -> None:
    assert missing_stack_files(REPO_ROOT) == []
    compose_text = (REPO_ROOT / PC_COMPOSE_REL).read_text(encoding="utf-8")
    for rel in PC_HUB_STACK_FILES:
        if rel not in ("compose.yaml", "Caddyfile", "Caddyfile.b1"):
            assert f"./{rel}:" in compose_text, rel
    root = tmp_path / "pkg"
    _seed_minimal_hub_repo(root)
    shutil.rmtree(root / "docker/pc-hub/lgtm/dashboards")
    assert "lgtm/dashboards" in missing_stack_files(root)
    up_text = (HUB_TASKS_DIR / "up").read_text(encoding="utf-8")
    assert 'tar -C "${repo_root}/docker/pc-hub" -cf - "${stack_files[@]}"' in up_text
    # #285 D7: secrets come from Doppler through fnox on pc (hub:telemetry), never minted or written to .env.
    assert 'ensure_hex_secret "PC_HUB_OTEL' not in up_text
    assert 'ensure_hex_secret "PC_HUB_GRAFANA' not in up_text
    assert "fnox" not in up_text
    telemetry_text = (HUB_TASKS_DIR / "telemetry").read_text(encoding="utf-8")
    assert " exec --" in telemetry_text and "config.pc.toml" in telemetry_text
    assert "PC_HUB_OTEL_INGEST_TOKEN" in telemetry_text
    assert "COMPOSE_PROFILES='${" not in up_text  # no profile variable drives hub:up
    # A plain hub:up never flips the mode: no explicit telemetry stop, mode read from the active Caddyfile.
    assert "stop telemetry-gate" not in up_text
    assert 'remote_lifecycle activate-release "${state_dir}"' in up_text
    assert 'remote_lifecycle mode "${state_dir}"' not in up_text
    env_clean = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("usage_") and k != "container"
    }
    env_clean["PATH"] = f"{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin"
    res = subprocess.run(
        ["bash", str(HUB_TASKS_DIR / "up")],
        env={**env_clean, "usage_dry_run": "true"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Mode is preserved" in res.stdout
    assert "otelcol/config.yaml" in res.stdout
    assert "releases/<id>" in res.stdout
    refused = subprocess.run(
        ["bash", str(HUB_TASKS_DIR / "up")],
        env={**env_clean, "usage_telemetry": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert refused.returncode == 1
    assert "hub:telemetry --mode b2" in refused.stderr
    for mode, marker in (
        ("b2", "restores B1 automatically"),
        ("b1", "lgtm_data and the secrets stay"),
    ):
        dry = subprocess.run(
            ["bash", str(HUB_TASKS_DIR / "telemetry")],
            env={**env_clean, "usage_dry_run": "true", "usage_mode": mode},
            capture_output=True,
            text=True,
            check=True,
        )
        assert "DRY-RUN hub:telemetry" in dry.stdout
        assert marker in dry.stdout
        assert "no compose up --remove-orphans" in dry.stdout


def test_hub_up_secret_fetch_is_fail_closed_and_leaves_no_env_values(
    tmp_path: Path,
) -> None:
    up_text = (HUB_TASKS_DIR / "telemetry").read_text(encoding="utf-8")
    fetch = up_text.split("\t'for v in", 1)[1].split("\n\t\tfi'", 1)[0] + "\n\t\tfi"
    script = "for v in" + fetch
    # The fetch runs before the activation, and no compose `up --remove-orphans` runs for a mode switch.
    assert "--remove-orphans" not in up_text.replace(
        "no compose up --remove-orphans", ""
    )
    assert up_text.index("flock -w 600 -x 9") < up_text.index("fnox --non-interactive")
    assert up_text.index("preflight-activate-b2-locked") < up_text.index(
        "fnox --non-interactive"
    )
    assert up_text.index("fnox --non-interactive") < up_text.index(
        "activate-b2-locked", up_text.index("fnox --non-interactive")
    )
    # The values only exist in the fnox child environment; the task writes paths and ids to .env, never values.
    assert "PC_HUB_SECRETS_DIR=%s" in up_text
    # (env key, file name, fill, length): values are built, never literal, so no leak scanner trips.
    spec = (
        ("PC_HUB_OTEL_INGEST_TOKEN", "otel_ingest_token", "a1", 32),
        ("PC_HUB_GRAFANA_ADMIN_PASSWORD", "grafana_admin_password", "b2", 24),
        ("PC_HUB_GRAFANA_VIEWER_PASSWORD", "grafana_viewer_password", "c3", 24),
        ("PC_HUB_OTEL_HOP_TOKEN", "otel_hop_token", "ef", 32),
    )
    names = {key: fill * n for key, _f, fill, n in spec}
    files = {key: file for key, file, _fill, _n in spec}
    admin, viewer = spec[1][0], spec[2][0]
    cases = {
        "good": (names, 0),
        "missing_hop": ({k: v for k, v in names.items() if "HOP" not in k}, 1),
        "equal_tokens": (dict(names, **{spec[3][0]: names[spec[0][0]]}), 1),
        "missing_token": ({k: v for k, v in names.items() if "INGEST" not in k}, 1),
        "empty_viewer": (dict(names, **{viewer: ""}), 1),
        "short_admin": (dict(names, **{admin: "x" * 31}), 1),
        "placeholder": (dict(names, **{admin: "fnox-placeholder-" + "z" * 20}), 1),
        "unsafe_character": (dict(names, **{admin: "bad value" + "x" * 23}), 1),
        "default": (dict(names, **{admin: "Grafana" + "x" * 25}), 1),
        "cross_role_reuse": (dict(names, **{admin: names[spec[0][0]]}), 1),
    }
    reason = {
        "missing_token": "is unset",
        "missing_hop": "is unset",
        "equal_tokens": "duplicates another secret",
        "empty_viewer": "is unset",
        "short_admin": "is 31 characters",
        "placeholder": "is a proxy placeholder",
        "unsafe_character": "characters outside",
        "default": "is a default",
        "cross_role_reuse": "duplicates another secret",
    }
    for name, (env_values, want) in cases.items():
        case_dir = tmp_path / name
        secrets = case_dir / "secrets"
        transaction = case_dir / "transaction"
        transaction.mkdir(parents=True)
        res = subprocess.run(
            ["/bin/bash", "-euo", "pipefail", "-c", script],
            env={
                "SECRETS_DIR": str(secrets),
                "FETCH_TRANSACTION_DIR": str(transaction),
                "PATH": "/usr/bin:/bin",
                **env_values,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == want, (name, res.stderr)
        # Refusals name the key, never the value.
        assert not any(v and v in res.stderr + res.stdout for v in names.values())
        if want:
            assert "refusing B2" in res.stderr
            assert reason[name] in res.stderr, (name, res.stderr)
            assert not secrets.exists() or not list(secrets.iterdir())
        else:
            assert oct(secrets.stat().st_mode & 0o777) == "0o700"
            for key, file in files.items():
                path = secrets / file
                assert path.read_text(encoding="utf-8") == names[key]
                assert oct(path.stat().st_mode & 0o777) == "0o400"
    # Matching contents still get their restrictive mode repaired without marking a rotation.
    secrets = tmp_path / "good" / "secrets"
    transaction = tmp_path / "good" / "transaction"
    transaction.mkdir(exist_ok=True)
    mode_only = secrets / "otel_ingest_token"
    mode_only_inode = mode_only.stat().st_ino
    (secrets / ".rotated").unlink()
    mode_only.chmod(0o440)
    res = subprocess.run(
        ["/bin/bash", "-euo", "pipefail", "-c", script],
        env={
            "SECRETS_DIR": str(secrets),
            "FETCH_TRANSACTION_DIR": str(transaction),
            "PATH": "/usr/bin:/bin",
            **names,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert mode_only.read_text(encoding="utf-8") == names[spec[0][0]]
    assert mode_only.stat().st_ino == mode_only_inode
    assert oct(mode_only.stat().st_mode & 0o777) == "0o400"
    assert not (secrets / ".rotated").exists()
    # A rotated value rewrites the same inode (bind mounts follow it) and flags a restart.
    shutil.rmtree(transaction)
    transaction.mkdir()
    inode = (secrets / "otel_ingest_token").stat().st_ino
    rotated = dict(names, **{spec[0][0]: "d4" * 32})
    res = subprocess.run(
        ["/bin/bash", "-euo", "pipefail", "-c", script],
        env={
            "SECRETS_DIR": str(secrets),
            "FETCH_TRANSACTION_DIR": str(transaction),
            "PATH": "/usr/bin:/bin",
            **rotated,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert (secrets / "otel_ingest_token").read_text(encoding="utf-8") == "d4" * 32
    assert (secrets / "otel_ingest_token").stat().st_ino == inode
    assert (secrets / ".rotated").exists()

    # Existing files are prevalidated as a set before any update; a bad destination leaves prior values intact.
    existing = tmp_path / "existing" / "secrets"
    existing.mkdir(parents=True)
    existing_transaction = tmp_path / "existing" / "transaction"
    existing_transaction.mkdir()
    for _key, file, _fill, _n in spec:
        (existing / file).write_text("o" * 32, encoding="utf-8")
        (existing / file).chmod(0o400)
    (existing / "grafana_viewer_password").unlink()
    (existing / "grafana_viewer_password").mkdir()
    res = subprocess.run(
        ["/bin/bash", "-euo", "pipefail", "-c", script],
        env={
            "SECRETS_DIR": str(existing),
            "FETCH_TRANSACTION_DIR": str(existing_transaction),
            "PATH": "/usr/bin:/bin",
            **names,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    assert "not a regular file" in res.stderr
    assert (existing / "otel_ingest_token").read_text(encoding="utf-8") == "o" * 32
    assert oct((existing / "otel_ingest_token").stat().st_mode & 0o777) == "0o400"

    # Symlink destinations are refused before writes, so a path outside the private directory is untouched.
    linked = tmp_path / "linked" / "secrets"
    linked.mkdir(parents=True)
    linked_transaction = tmp_path / "linked" / "transaction"
    linked_transaction.mkdir()
    target = tmp_path / "outside"
    target.write_text("preserve", encoding="utf-8")
    (linked / "otel_ingest_token").symlink_to(target)
    res = subprocess.run(
        ["/bin/bash", "-euo", "pipefail", "-c", script],
        env={
            "SECRETS_DIR": str(linked),
            "FETCH_TRANSACTION_DIR": str(linked_transaction),
            "PATH": "/usr/bin:/bin",
            **names,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    assert "not a regular file" in res.stderr
    assert target.read_text(encoding="utf-8") == "preserve"

    assert "exec 9>" in up_text and "flock -w 600 -x 9" in up_text
    assert up_text.index("flock -w 600 -x 9") < up_text.index("fnox --non-interactive")
    assert up_text.index("preflight-activate-b2-locked") < up_text.index(
        "fnox --non-interactive"
    )
    assert "activate-b2-locked" in up_text
    lifecycle_text = (
        REPO_ROOT / "unix/home/.config/mise/lib/pc_hub/lifecycle.py"
    ).read_text(encoding="utf-8")
    assert 'ctx.compose("restart", "lgtm", "otelcol")' in lifecycle_text


def test_hub_telemetry_runs_fetch_and_activation_under_one_remote_lock(
    tmp_path: Path,
) -> None:
    """Exercise the generated remote shell through stubs without contacting pc or Doppler."""
    home = tmp_path / "remote-home"
    state = home / ".local/state/pc-hub"
    stack = state / "stack"
    stack.mkdir(parents=True)
    (stack / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (state / ".env").write_text("EXISTING=value\n", encoding="utf-8")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "ssh").write_text(
        "#!/bin/bash\n"
        "while [[ $1 == -o ]]; do shift 2; done\n"
        "shift\n"
        'if [[ $1 == /bin/bash ]]; then exec "$@"; fi\n'
        'exec /bin/bash -c "$*"\n',
        encoding="utf-8",
    )
    (bindir / "fnox").write_text(
        "#!/bin/bash\n"
        'printf "fetch\\n" >>"$FNOX_RECEIPT"\n'
        "while [[ $# -gt 0 && $1 != -- ]]; do shift; done\n"
        "[[ $# -gt 0 ]] && shift\n"
        'export PC_HUB_OTEL_INGEST_TOKEN="aa"$(printf 1%.0s {1..30})\n'
        'export PC_HUB_OTEL_HOP_TOKEN="bb"$(printf 2%.0s {1..30})\n'
        'export PC_HUB_GRAFANA_ADMIN_PASSWORD="cc"$(printf 3%.0s {1..30})\n'
        'export PC_HUB_GRAFANA_VIEWER_PASSWORD="dd"$(printf 4%.0s {1..30})\n'
        'exec "$@"\n',
        encoding="utf-8",
    )
    (bindir / "flock").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (bindir / "python3").write_text(
        "#!/bin/bash\n"
        "[[ -f $3 && -f ${EXPECTED_LIFECYCLE} ]] || exit 98\n"
        'cmp -s "$3" "${EXPECTED_LIFECYCLE}" || exit 97\n'
        # Model another checkout replacing the shared helper between the two calls.
        'if [[ $4 == preflight-activate-b2-locked ]]; then printf "other checkout" >"$5/lifecycle.py"; fi\n'
        'case "$*" in *preflight-activate-b2-locked*) printf "preflight\\n" >>"$LIFECYCLE_RECEIPT"; [[ ${FAIL_PREFLIGHT:-0} != 1 ]] || exit 17 ;; esac\n'
        'case " $* " in *" activate-b2-locked "*) printf "activate\\n" >>"$LIFECYCLE_RECEIPT" ;; esac\n'
        'printf "%s\\n" "$*" >>"$LIFECYCLE_ARGS"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    for name in ("ssh", "fnox", "flock", "python3"):
        (bindir / name).chmod(0o755)
    receipt = tmp_path / "lifecycle-args"
    lifecycle_args_receipt = tmp_path / "lifecycle-call"
    fnox_receipt = tmp_path / "fnox-calls"
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{bindir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "EXPECTED_LIFECYCLE": str(
            REPO_ROOT / "unix/home/.config/mise/lib/pc_hub/lifecycle.py"
        ),
        "LIFECYCLE_RECEIPT": str(receipt),
        "LIFECYCLE_ARGS": str(lifecycle_args_receipt),
        "FNOX_RECEIPT": str(fnox_receipt),
        "usage_host": "pc",
        "usage_mode": "b2",
    }
    result = subprocess.run(
        ["bash", str(HUB_TASKS_DIR / "telemetry")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "B2 active on pc" in result.stdout
    lifecycle_calls = receipt.read_text(encoding="utf-8").splitlines()
    assert lifecycle_calls == ["preflight", "activate"]
    assert fnox_receipt.read_text(encoding="utf-8").splitlines() == ["fetch"]
    lifecycle_args = lifecycle_args_receipt.read_text(encoding="utf-8").splitlines()
    assert len(lifecycle_args) == 2
    helper_paths = [line.split()[2] for line in lifecycle_args]
    assert helper_paths[0] == helper_paths[1]
    assert helper_paths[0].startswith(str(state / ".lifecycle."))
    assert not Path(helper_paths[0]).exists()
    activation_args = lifecycle_args[1]
    assert "activate-b2-locked" in activation_args
    assert str(state) in activation_args
    assert " 9 8880" in activation_args
    assert (
        state / "telemetry-secrets/otel_ingest_token"
    ).stat().st_mode & 0o777 == 0o400
    assert (state / "telemetry-secrets/otel_hop_token").stat().st_mode & 0o777 == 0o400
    assert not list(state.glob("lifecycle.py.new.*"))
    assert not list(state.glob(".lifecycle.*"))
    assert not list(state.glob(".env.new.*"))
    env_text = (state / ".env").read_text(encoding="utf-8")
    assert "PC_HUB_SECRETS_DIR=" in env_text
    assert "PC_HUB_OTEL_INGEST_TOKEN" not in env_text
    assert "aa" + "1" * 30 not in env_text

    # A refusal in the preflight stops the locked shell before fnox can publish credentials.
    receipt.unlink()
    fnox_receipt.unlink()
    shutil.rmtree(state / "telemetry-secrets")
    refused = subprocess.run(
        ["bash", str(HUB_TASKS_DIR / "telemetry")],
        env={**env, "FAIL_PREFLIGHT": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert refused.returncode != 0
    assert receipt.read_text(encoding="utf-8").splitlines() == ["preflight"]
    assert not fnox_receipt.exists()
    assert not (state / "telemetry-secrets").exists()
    assert not list(state.glob(".lifecycle.*"))

    # B1 also runs from a private invocation copy and removes it after rollback.
    receipt.unlink()
    lifecycle_args_receipt.unlink()
    rollback = subprocess.run(
        ["bash", str(HUB_TASKS_DIR / "telemetry")],
        env={**env, "usage_mode": "b1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert rollback.returncode == 0, rollback.stderr
    assert "B1 active on pc" in rollback.stdout
    rollback_args = lifecycle_args_receipt.read_text(encoding="utf-8").strip()
    rollback_helper = rollback_args.split()[2]
    assert rollback_args.endswith("rollback-b1 " + str(state) + " 8880")
    assert rollback_helper.startswith(str(state / ".lifecycle."))
    assert rollback_helper != helper_paths[0]
    assert not list(state.glob(".lifecycle.*"))


@pytest.mark.parametrize(
    ("failure", "marker_was_present", "absent_file"),
    (
        pytest.param("env", False, None, id="env-failure-marker-absent"),
        pytest.param("env", True, None, id="env-failure-marker-present"),
        pytest.param(
            "activation", False, "otel_hop_token", id="activation-failure-marker-absent"
        ),
        pytest.param("activation", True, None, id="activation-failure-marker-present"),
        pytest.param("backup", False, None, id="partial-backup-before-publication"),
        pytest.param(
            "partial-write", True, None, id="partial-live-write-marker-present"
        ),
    ),
)
def test_hub_telemetry_rolls_back_credentials_after_late_activation_failures(
    tmp_path: Path, failure: str, marker_was_present: bool, absent_file: str | None
) -> None:
    """A failed env publication or activation restores the entire prior credential state."""
    names = (
        ("PC_HUB_OTEL_INGEST_TOKEN", "otel_ingest_token"),
        ("PC_HUB_OTEL_HOP_TOKEN", "otel_hop_token"),
        ("PC_HUB_GRAFANA_ADMIN_PASSWORD", "grafana_admin_password"),
        ("PC_HUB_GRAFANA_VIEWER_PASSWORD", "grafana_viewer_password"),
    )
    old_values = {
        key: ("old" + "-") + fill * 32
        for (key, _file), fill in zip(names, ("a", "b", "c", "d"), strict=True)
    }
    new_values = {
        key: ("new" + "-") + fill * 32
        for (key, _file), fill in zip(names, ("e", "f", "g", "h"), strict=True)
    }
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "ssh").write_text(
        "#!/bin/bash\n"
        "while [[ $1 == -o ]]; do shift 2; done\n"
        "shift\n"
        'if [[ $1 == /bin/bash ]]; then exec "$@"; fi\n'
        'exec /bin/bash -c "$*"\n',
        encoding="utf-8",
    )
    (bindir / "fnox").write_text(
        "#!/bin/bash\n"
        "while [[ $# -gt 0 && $1 != -- ]]; do shift; done\n"
        "[[ $# -gt 0 ]] && shift\n"
        'export PC_HUB_OTEL_INGEST_TOKEN="${FAKE_INGEST}"\n'
        'export PC_HUB_OTEL_HOP_TOKEN="${FAKE_HOP}"\n'
        'export PC_HUB_GRAFANA_ADMIN_PASSWORD="${FAKE_ADMIN}"\n'
        'export PC_HUB_GRAFANA_VIEWER_PASSWORD="${FAKE_VIEWER}"\n'
        'exec "$@"\n',
        encoding="utf-8",
    )
    (bindir / "flock").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (bindir / "python3").write_text(
        "#!/bin/bash\n"
        'case "$*" in *preflight-activate-b2-locked*) exit 0 ;; esac\n'
        'case "$*" in *" activate-b2-locked "*)\n'
        '  rm -f -- "$5/telemetry-secrets/.rotated"\n'
        "  [[ ${FAIL_AT:-} != activation ]] || exit 23\n"
        ";; esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    (bindir / "mv").write_text(
        "#!/bin/bash\n"
        "if [[ ${FAIL_AT:-} == env && ${*: -1} == */.env ]]; then exit 24; fi\n"
        'exec /bin/mv "$@"\n',
        encoding="utf-8",
    )
    (bindir / "cp").write_text(
        "#!/bin/bash\n"
        'destination="${@: -1}"\n'
        'if [[ -e "$(dirname "$0")/fail_backup" && ${destination} == */old.otel_ingest_token ]]; then\n'
        '  rm -f "$(dirname "$0")/fail_backup"\n'
        '  printf partial >"${destination}"\n'
        "  exit 25\n"
        "fi\n"
        'exec /bin/cp "$@"\n',
        encoding="utf-8",
    )
    (bindir / "cat").write_text(
        "#!/bin/bash\n"
        'if [[ -e "$(dirname "$0")/fail_partial_write" && $1 == */new.grafana_admin_password ]]; then\n'
        '  rm -f "$(dirname "$0")/fail_partial_write"\n'
        "  printf partial\n"
        "  exit 26\n"
        "fi\n"
        'exec /bin/cat "$@"\n',
        encoding="utf-8",
    )
    for name in ("ssh", "fnox", "flock", "python3", "mv", "cp", "cat"):
        (bindir / name).chmod(0o755)
    if failure == "backup":
        (bindir / "fail_backup").touch()
    elif failure == "partial-write":
        (bindir / "fail_partial_write").touch()

    home = tmp_path / "remote-home"
    state = home / ".local/state/pc-hub"
    stack = state / "stack"
    secrets = state / "telemetry-secrets"
    stack.mkdir(parents=True)
    secrets.mkdir()
    (stack / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    original_env = "EXISTING=value\nPC_HUB_SECRETS_DIR=old\n"
    (state / ".env").write_text(original_env, encoding="utf-8")
    original_files: dict[str, tuple[str, int, int, int]] = {}
    for (_key, file), value in zip(names, old_values.values(), strict=True):
        if file == absent_file:
            continue
        path = secrets / file
        original_value = (
            new_values[names[0][0]]
            if failure == "partial-write" and file == "otel_ingest_token"
            else value
        )
        original_mode = (
            0o440
            if failure == "partial-write" and file == "otel_ingest_token"
            else 0o400
        )
        path.write_text(original_value, encoding="utf-8")
        path.chmod(original_mode)
        original_files[file] = (
            original_value,
            path.stat().st_ino,
            original_mode,
            path.stat().st_mtime_ns,
        )
    if marker_was_present:
        (secrets / ".rotated").write_text("previous rotation\n", encoding="utf-8")
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{bindir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "usage_host": "pc",
        "usage_mode": "b2",
        "FAIL_AT": failure,
        "FAKE_INGEST": new_values[names[0][0]],
        "FAKE_HOP": new_values[names[1][0]],
        "FAKE_ADMIN": new_values[names[2][0]],
        "FAKE_VIEWER": new_values[names[3][0]],
    }
    result = subprocess.run(
        ["bash", str(HUB_TASKS_DIR / "telemetry")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    expected_status = {"env": 24, "activation": 23, "backup": 25, "partial-write": 26}[
        failure
    ]
    assert result.returncode == expected_status, (failure, result.stdout, result.stderr)
    for value in (*old_values.values(), *new_values.values()):
        assert value not in result.stdout + result.stderr
    assert (state / ".env").read_text(encoding="utf-8") == original_env
    for _key, file in names:
        path = secrets / file
        if file == absent_file:
            assert not path.exists()
            continue
        old_value, old_inode, old_mode, old_mtime_ns = original_files[file]
        assert path.read_text(encoding="utf-8") == old_value
        assert path.stat().st_ino == old_inode
        assert path.stat().st_mode & 0o777 == old_mode
        assert path.stat().st_mtime_ns == old_mtime_ns
    marker = secrets / ".rotated"
    assert marker.exists() is marker_was_present
    if marker_was_present:
        assert marker.read_text(encoding="utf-8") == "previous rotation\n"
    assert not list(secrets.glob(".fetch.*"))
    assert not list(state.glob(".env.new.*"))
    assert not list(state.glob(".telemetry-transaction.*"))


def test_hub_telemetry_fetch_uses_strict_fnox_profile() -> None:
    """fnox batches every secret of a Doppler provider in one request; one absent shared key fails them all."""
    text = (HUB_TASKS_DIR / "telemetry").read_text(encoding="utf-8")
    assert "-P hub-telemetry --no-defaults exec --" in text
    cfg = tomllib.loads(
        (REPO_ROOT / "unix/home/.config/fnox/config.pc.toml").read_text(
            encoding="utf-8"
        )
    )
    profile = cfg["profiles"]["hub-telemetry"]
    assert profile["inherits"] == ["doppler-auth"]
    # --no-defaults drops the imported age-encrypted token, so the pc token file must back doppler-auth.
    auth = cfg["profiles"]["doppler-auth"]["secrets"]["DOPPLER_TOKEN"]
    assert auth["provider"] == "pc_doppler_token_file"
    assert "pc_doppler_token_file" in cfg["providers"]
    # Only the hub activation child receives the internal hop credential.
    assert "PC_HUB_OTEL_HOP_TOKEN" not in cfg["secrets"]
    for name in (
        "PC_HUB_OTEL_INGEST_TOKEN",
        "PC_HUB_GRAFANA_ADMIN_PASSWORD",
        "PC_HUB_GRAFANA_VIEWER_PASSWORD",
    ):
        assert cfg["secrets"][name] == profile["secrets"][name]
    assert set(profile["secrets"]) == {
        "PC_HUB_OTEL_HOP_TOKEN",
        "PC_HUB_OTEL_INGEST_TOKEN",
        "PC_HUB_GRAFANA_ADMIN_PASSWORD",
        "PC_HUB_GRAFANA_VIEWER_PASSWORD",
    }
    for name, secret in profile["secrets"].items():
        assert secret["value"] == name and secret["env"] == "exec"
        assert "if_missing" not in secret


def _docker_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """conftest isolates HOME; point the Docker CLI back at the real config (contexts, plugins)."""
    import pwd

    env = {**os.environ, **(extra or {})}
    real_cfg = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".docker"
    if "DOCKER_CONFIG" not in env and real_cfg.is_dir():
        env["DOCKER_CONFIG"] = str(real_cfg)
    return env


def _docker(
    *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    if args and args[0] == "run":
        args = ("run", "-e", "container=docker", *args[1:])
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        check=False,
        env=_docker_env(env),
        timeout=600,
    )


def _otelcol_validate(
    cfg: Path, token: str | None, tmp_dir: Path
) -> subprocess.CompletedProcess[str]:
    """Validate a collector config with synthetic ingest and downstream credential files."""
    mounts: list[str] = []
    if token is not None:
        token_file = tmp_dir / "otel_ingest_token"
        token_file.unlink(missing_ok=True)
        token_file.write_text(token, encoding="utf-8")
        token_file.chmod(0o444)
        hop_file = tmp_dir / "otel_hop_token"
        hop_file.unlink(missing_ok=True)
        hop_file.write_text("fixture" + "-hop-" + "token", encoding="utf-8")
        hop_file.chmod(0o444)
        mounts = [
            "-v",
            f"{token_file}:/run/secrets/otel_ingest_token:ro",
            "-v",
            f"{hop_file}:/run/secrets/otel_hop_token:ro",
        ]
    return _docker(
        "run",
        "--rm",
        *mounts,
        "-v",
        f"{cfg}:/etc/otelcol/config.yaml:ro",
        OTELCOL_IMAGE,
        "validate",
        "--config=/etc/otelcol/config.yaml",
    )


@needs_docker
def test_pinned_images_validate_packaged_inputs(tmp_path: Path) -> None:
    token = "fixture" + "-ingest-" + "token"
    stack = REPO_ROOT / "docker" / "pc-hub"
    for profile, expected in (("", {"otelcol", "lgtm"}), ("telemetry", set())):
        res = _docker(
            "compose",
            "-f",
            str(stack / "compose.yaml"),
            "config",
            "--services",
            env={
                "COMPOSE_PROFILES": profile,
                "PC_HUB_GRAFANA_ADMIN_PASSWORD": "fixture" + "-pw",
                "PC_HUB_OTEL_INGEST_TOKEN": "fixture" + "-token",
            },
        )
        assert res.returncode == 0, res.stderr
        services = set(res.stdout.split())
        assert (services & {"otelcol", "lgtm"}) == ({"otelcol", "lgtm"} - expected)
    # CI parity: repo-wide `docker compose config --quiet` runs with no pc secrets set.
    no_env = _docker("compose", "-f", str(stack / "compose.yaml"), "config", "--quiet")
    assert no_env.returncode == 0, no_env.stderr
    caddy_img = next(
        line.split("image:", 1)[1].strip()
        for line in (stack / "compose.yaml").read_text(encoding="utf-8").splitlines()
        if "image: caddy:" in line
    )
    caddy = _docker(
        "run",
        "--rm",
        "-v",
        f"{stack / 'Caddyfile'}:/etc/caddy/Caddyfile:ro",
        caddy_img,
        "caddy",
        "validate",
        "--config",
        "/etc/caddy/Caddyfile",
        "--adapter",
        "caddyfile",
    )
    assert caddy.returncode == 0, caddy.stderr[-500:]
    good = _otelcol_validate(stack / "otelcol" / "config.yaml", token, tmp_path)
    assert good.returncode == 0, good.stderr[-500:]
    # `validate` does not read the token file: a missing or empty file fails closed at start
    # (telemetry-guard + the lgtm_boot fixture), not at config validation.
    base = (stack / "otelcol" / "config.yaml").read_text(encoding="utf-8")
    bad_regex = tmp_path / "bad-regex.yaml"
    regex_line = "      - ghp_[0-9a-zA-Z]{36}\n"
    assert regex_line in base
    bad_regex.write_text(
        base.replace(regex_line, "      - ghp_[0-9a-zA-Z{36}\n", 1),
        encoding="utf-8",
    )
    res = _otelcol_validate(bad_regex, token, tmp_path)
    assert res.returncode != 0 and "error parsing regexp" in res.stderr
    bad_endpoint = tmp_path / "bad-endpoint.yaml"
    bad_endpoint.write_text(
        base.replace(
            "endpoint: http://lgtm:4318", 'endpoint: "http://lgtm:4318:bad"', 1
        ),
        encoding="utf-8",
    )
    res = _otelcol_validate(bad_endpoint, token, tmp_path)
    assert res.returncode != 0 and "endpoint must be a valid URL" in res.stderr


@needs_docker
def test_three_signal_replay_masks_every_addressable_surface() -> None:
    res = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO_ROOT / "tests" / "fixtures" / "otel" / "replay.py"),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
        env=_docker_env(),
    )
    report = json.loads(res.stdout)
    assert all(report["checks"].values()), report["checks"]
    assert report["ok"] is True and res.returncode == 0
    assert report["hop_auth_status"] == {"producer_token": 401, "hop_token": 200}
    assert report["unexpected"] == [], report["unexpected"]
    # Every case, per field and per ingress variant (json `j`, protobuf `p`), has an explicit verdict:
    # the masked value and the retained controls are present, or the record was dropped on purpose.
    verdicts = report["fields"]
    bad = {
        k: v for k, v in verdicts.items() if v not in ("masked", "retained", "dropped")
    }
    assert bad == {}, {k: report["details"].get(k) for k in bad}
    sys.path.insert(0, str(REPO_ROOT / "tests" / "fixtures" / "otel"))
    mask_cases = importlib.import_module("mask_cases")

    for variant in ("j", "p"):
        cases, _ = mask_cases.build_cases(variant)
        for case in cases:
            for exp in case.records:
                key = f"{variant}.{case.cid}" + (
                    ""
                    if exp.tag == f"{variant}-{case.cid}"
                    else "#" + exp.tag.rsplit("-", 1)[-1]
                )
                want = "dropped" if exp.policy == "drop" else None
                assert key in verdicts, key
                if want:
                    assert verdicts[key] == want, key
                elif exp.tag.endswith("sibling"):
                    assert verdicts[key] == "retained", key
                else:
                    assert verdicts[key] == "masked", key
    # Policy drops are counted exactly, and every request answered 200 (a drop is not a failed request).
    reasons = sorted(d.rsplit(":", 1)[1] for d in report["policy_drops"])
    assert reasons.count("span-links") == 2 and reasons.count("key-collision") == 28, (
        reasons
    )
    assert report["counts"]["policy_drops"] == len(reasons) == 30
    assert set(report["statuses"].values()) == {200}
    assert report["counts"]["cases"] == 2 * len(mask_cases.build_cases("j")[0])
    # No vacuous pass: every masking case (except the secret-free dotted/nested collision shape)
    # expects the mask marker somewhere in its stored record.
    for variant in ("j", "p"):
        cases, sec = mask_cases.build_cases(variant)
        for case in cases:
            for exp in case.records:
                if exp.policy != "mask" or "dotted-nested" in case.cid:
                    continue
                if exp.tag.endswith("sibling"):
                    continue
                stored = json.dumps(mask_cases.expected(exp.signal, exp.spec, sec))
                assert mask_cases.MARKER in stored or case.cid.endswith(
                    "collide-exemplar-keys"
                ), case.cid


@needs_docker
def test_transform_error_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "tests" / "fixtures" / "otel"))

    replay = importlib.import_module("replay")

    broken = tmp_path / "broken.yaml"
    base = (REPO_ROOT / OTELCOL_CFG_REL).read_text(encoding="utf-8")
    anchor = "      - context: log\n        statements:\n"
    assert anchor in base
    # An OTTL map literal cannot hold a slice: this statement errors at runtime on list bodies.
    broken.write_text(
        base.replace(
            anchor,
            anchor
            + "          - 'set(log.body, {\"items\": log.body}) where IsList(log.body)'\n",
            1,
        ),
        encoding="utf-8",
    )
    tag = f"pchub-terr-{secrets.token_hex(8)}"
    env = _docker_env()
    hop_file = replay.hop_token_file(tmp_path)
    if env.get("DOCKER_CONFIG"):
        monkeypatch.setenv("DOCKER_CONFIG", env["DOCKER_CONFIG"])
    try:
        replay.docker("network", "create", tag)
        replay.start_collector(
            tag,
            "sink",
            replay.FIXTURES / "sink-config.yaml",
            "--network-alias",
            "lgtm",
            "--tmpfs",
            "/out",
            "-v",
            f"{hop_file}:/run/secrets/otel_hop_token:ro",
        )
        replay.start_collector(
            tag,
            "front",
            broken,
            "-p",
            "127.0.0.1::4318",
            "-v",
            f"{replay.token_file(tmp_path)}:/run/secrets/otel_ingest_token:ro",
            "-v",
            f"{hop_file}:/run/secrets/otel_hop_token:ro",
        )
        port = replay.published_port(f"{tag}-front", 4318)
        replay.wait_ready(port, replay.TOKEN)
        payload = replay.logs_payload(replay.surfaces("t"), time.time_ns())
        status = replay.post(port, "/v1/logs", json.dumps(payload).encode())
        logs = replay.docker("logs", f"{tag}-front", check=False)
        diagnostics = logs.stdout + logs.stderr
    finally:
        replay.cleanup_project(tag)
    # error_mode: propagate refuses the whole request (distinct from 400/401/413) ...
    assert status == 503
    assert "failed processing logs" in diagnostics
    # ... and the diagnostic names the statement, never the payload values.
    assert not any(
        replay.probe(raw) in diagnostics for raw in replay.surfaces("t").values()
    )


@needs_docker
def test_lgtm_boots_with_committed_settings() -> None:
    res = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO_ROOT / "tests" / "fixtures" / "otel" / "lgtm_boot.py"),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=900,
        env=_docker_env(),
    )
    report = json.loads(res.stdout)
    assert report["ok"] is True, report
    assert (
        report["prometheus_value"] == 5
        and report["prometheus_value_after_restart"] == 5
    )
    assert report["prometheus_value_after_restore"] == 5
    assert report["hop_probe_status"]["host_with_producer_token"] == 401
    assert report["hop_probe_status"]["host_with_hop_token"] == 200
    assert report["hop_probe_status"]["host_no_token"] == 401


def test_qualify_workflow_is_separate_pinned_and_runs_the_boot_fixture() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "pc-hub-qualify.yml").read_text(
        encoding="utf-8"
    )
    uses = re.findall(r"^\s+uses:\s*(\S+)", workflow, re.MULTILINE)
    assert uses, "the workflow must use actions"
    assert all(re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u) for u in uses), uses
    assert "tests/fixtures/otel/lgtm_boot.py" in workflow
    assert "runs-on: ubuntu-26.04" in workflow  # GitHub-hosted, native amd64
    parsed = yaml.safe_load(workflow)
    assert parsed["permissions"] == {}  # the top level denies everything
    assert [job.get("permissions") for job in parsed["jobs"].values()] == [
        {"contents": "read"}
    ]  # and the one job grants contents: read only
    paths = parsed[True]["pull_request"]["paths"]  # YAML 1.1 reads the key `on` as True
    for needed in (
        "docker/pc-hub/**",
        "tests/fixtures/otel/**",
        "tasks/hub/backup",
        "unix/home/.config/mise/lib/pc_hub/**",
        "unix/home/.config/mise/lib/retry-on-download-mismatch.sh",
    ):
        assert needed in paths, needed
    assert "unix/home/.config/mise/config.toml" not in paths
    assert "unix/home/.config/mise/mise.lock" not in paths
    assert "workflow_dispatch" in parsed[True]
