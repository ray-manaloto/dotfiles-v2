"""Pure validation, rendering, and agentsview offload helpers for the pc Hub stack."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from dotfiles_py.generated.pc_hub_schema import (
    AgentsViewOffloadOutcome,
    PcHubErrorCode,
    PcHubErrorEntry,
    PcHubPortMap,
    PcHubReturnCode,
    PcHubReturnEntry,
    PcHubValidationOutcome,
)
from dotfiles_py.logging import get_logger
from dotfiles_py.time_ns import now_ns_pair
from mise_config_files import global_config_paths, merged_config

LOGGER = get_logger("pc_hub")

BESZEL_VERSION = "0.21.2"
QMD_VERSION = "2.9.0"
OLLAMA_VERSION = "0.40.21"
CODEBASE_MEMORY_MCP_VERSION = "0.12.1"

# 8087: Scrutiny's tailnet-bound web UI (SCRUTINY_PORT in assets/pc/disk-health.conf); outside compose.
OCCUPIED_PC_PORTS = frozenset({3142, 8080, 8081, 8087, 44589})
SCRUTINY_PORT = 8087

DEFAULT_PORTS: dict[str, int] = {
    "caddy": 8880,
    "beszel": 8090,
    "beszel_agent": 45876,
    "docker_socket_proxy": 2375,
    "searxng": 8888,
    "vercel_board": 4100,
    "agentsview_hub": 8082,
    "qmd": 8181,
    "ollama": 11434,
    "otel_collector": 14318,
    "grafana": 13000,
}

# Telemetry B2 (dotfiles-v2 #285): the only OTel components allowed in docker/pc-hub/compose.yaml.
# Both run only under the `telemetry` Compose profile, so a default `up` stays B1 (zero OTel).
TELEMETRY_PROFILE = "telemetry"
# Allowlist tuple: platform. The index digest is pinned and Compose selects this platform's manifest.
TELEMETRY_PLATFORM = "linux/amd64"
# Mounted lgtm overrides that must keep retention and git-only dashboards (rel to docker/pc-hub).
LGTM_FILE_REQUIRED_TOKENS = {
    "lgtm/loki-config.yaml": (
        "http_listen_address: 127.0.0.1",
        "grpc_listen_address: 127.0.0.1",
        "retention_enabled: true",
        "retention_period: 720h",
        "delete_request_store: filesystem",
    ),
    "lgtm/tempo-config.yaml": (
        "http_listen_address: 127.0.0.1",
        "grpc_listen_address: 127.0.0.1",
        "block_retention: 720h",
    ),
    "lgtm/grafana-dashboards.yaml": (
        "path: /otel-lgtm/dashboards-ai-harness",
        "allowUiUpdates: false",
    ),
    # Every backend binds the container loopback (#285 blocker 2); only the OTLP hop crosses a network.
    "lgtm/pyroscope-config.yaml": (
        "http_listen_address: 127.0.0.1",
        "grpc_listen_address: 127.0.0.1",
        "retention_period: 720h",
    ),
    # #323 advisory F1: the hop authenticates, so a host that routes to the bridge cannot skip masking.
    "lgtm/otelcol-config.yaml": (
        "authenticator: bearertokenauth/hop",
        "extensions: [bearertokenauth/hop, health_check]",
        "filename: /run/pc-hub-secrets/otel_hop_token",
        "endpoint: ${env:PC_HUB_LGTM_HOP_ADDR}:4318",
        "endpoint: 127.0.0.1:13133",
    ),
    "lgtm/entrypoint.sh": (
        "--password-from-stdin",
        "read_secret grafana_admin_password",
        "read_secret grafana_viewer_password",
        "/otel-lgtm/entrypoint.sh &",
    ),
    "lgtm/guard.sh": (
        '"$#" -ne 4',
        "for name in otel_ingest_token otel_hop_token grafana_admin_password grafana_viewer_password; do",
        "reuses another secret's value",
        "exit $((fail * 64))",
    ),
    "telemetry-gate.Caddyfile": (
        "reverse_proxy otelcol:4318",
        "reverse_proxy lgtm:3000",
    ),
}
OTELCOL_IMAGE = "otel/opentelemetry-collector-contrib:0.166.0@sha256:3e18fe04181de50bdd72e23ad4a4d6214b54351e63d496f1c58127cc4541ad7f"
OTELCOL_LINUX_AMD64_DIGEST = (
    "sha256:3a457b435f530121ad979771bc23d11f7ddd2cc7be219d27db0e6c3751750118"
)
LGTM_IMAGE = "grafana/otel-lgtm:0.42.0@sha256:4985d774edb38c05314eb517b929af7464340d8e025e4aff789d395ca74281f1"
LGTM_LINUX_AMD64_DIGEST = (
    "sha256:017e2445d557820ab808c8e4f341968bf3bca0c4831e354f9f650d283b9b1c41"
)
CADDY_IMAGE = "caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0"
# Secret-file mounts (long syntax) are summarised as `bind:<source>-><target>` by `_volume_summary`.
_SECRETS = "${PC_HUB_SECRETS_DIR:-./secrets}"
TELEMETRY_ALLOWLIST: dict[str, dict[str, Any]] = {
    # One-shot that every telemetry service waits on: fails closed on a missing, short, default or reused secret.
    "telemetry-guard": {
        "image": CADDY_IMAGE,
        "ports": (),
        "networks": (),
        "network_mode": "none",
        "volumes": (
            "./lgtm/guard.sh:/usr/local/bin/guard.sh:ro",
            f"bind:{_SECRETS}/otel_ingest_token->/run/pc-hub-secrets/otel_ingest_token",
            f"bind:{_SECRETS}/otel_hop_token->/run/pc-hub-secrets/otel_hop_token",
            f"bind:{_SECRETS}/grafana_admin_password->/run/pc-hub-secrets/grafana_admin_password",
            f"bind:{_SECRETS}/grafana_viewer_password->/run/pc-hub-secrets/grafana_viewer_password",
        ),
        "entrypoint": ("/bin/sh", "/usr/local/bin/guard.sh"),
        "command": "[/run/pc-hub-secrets/otel_ingest_token, /run/pc-hub-secrets/otel_hop_token, /run/pc-hub-secrets/grafana_admin_password, /run/pc-hub-secrets/grafana_viewer_password]",
    },
    "otelcol": {
        "image": OTELCOL_IMAGE,
        "ports": (),
        "networks": ("telemetry",),
        "volumes": (
            "./otelcol/config.yaml:/etc/otelcol/config.yaml:ro",
            f"bind:{_SECRETS}/otel_ingest_token->/run/secrets/otel_ingest_token",
            f"bind:{_SECRETS}/otel_hop_token->/run/secrets/otel_hop_token",
        ),
        "entrypoint": None,
        "command": "[--config=/etc/otelcol/config.yaml]",
    },
    "lgtm": {
        "image": LGTM_IMAGE,
        "ports": (),
        "networks": ("telemetry",),
        "volumes": (
            "${PC_HUB_STATE_DIR:-./state}/lgtm_data:/data",
            "./lgtm/entrypoint.sh:/usr/local/bin/pc-hub-lgtm-entrypoint.sh:ro",
            "./lgtm/otelcol-config.yaml:/otel-lgtm/otelcol-config.yaml:ro",
            "./lgtm/pyroscope-config.yaml:/otel-lgtm/pyroscope-config.yaml:ro",
            "./lgtm/dashboards:/otel-lgtm/dashboards-ai-harness:ro",
            "./lgtm/grafana-dashboards.yaml:/otel-lgtm/grafana/conf/provisioning/dashboards/grafana-dashboards.yaml:ro",
            "./lgtm/loki-config.yaml:/otel-lgtm/loki-config.yaml:ro",
            "./lgtm/tempo-config.yaml:/otel-lgtm/tempo-config.yaml:ro",
            f"bind:{_SECRETS}/otel_hop_token->/run/pc-hub-secrets/otel_hop_token",
            f"bind:{_SECRETS}/grafana_admin_password->/run/pc-hub-secrets/grafana_admin_password",
            f"bind:{_SECRETS}/grafana_viewer_password->/run/pc-hub-secrets/grafana_viewer_password",
        ),
        "entrypoint": ("/bin/bash", "/usr/local/bin/pc-hub-lgtm-entrypoint.sh"),
        "command": None,
    },
    # The only routable telemetry service and the only publisher of host ports (loopback only).
    "telemetry-gate": {
        "image": CADDY_IMAGE,
        "ports": ("127.0.0.1:14318:4318", "127.0.0.1:13000:3000"),
        "networks": ("telemetry", "telemetry-edge"),
        "volumes": ("./telemetry-gate.Caddyfile:/etc/caddy/Caddyfile:ro",),
        "entrypoint": None,
        "command": "[caddy, run, --config, /etc/caddy/Caddyfile, --adapter, caddyfile]",
    },
}
# Settings that must hold for the lgtm service. Admin and viewer credentials come from files, never env.
LGTM_REQUIRED_ENV = (
    "GF_AUTH_ANONYMOUS_ENABLED: 'false'",
    "GF_PLUGINS_PREINSTALL_DISABLED: 'true'",
    "GF_ANALYTICS_REPORTING_ENABLED: 'false'",
    "PC_HUB_LGTM_HOP_ADDR: 172.29.77.10",
    "--web.listen-address=127.0.0.1:9090",
    "--storage.tsdb.retention.time=30d",
    # Disk cap (#285 wave 1b blocker 7): Prometheus is bounded by size as well as time.
    "--storage.tsdb.retention.size=8GB",
)
# Every telemetry service rotates its container log (json-file, bounded size and count): an unbounded
# json-file log is the one store no retention setting covers.
TELEMETRY_LOG_CAP_TOKENS = (
    "driver: json-file",
    "max-size: 10m",
    "max-file: '3'",
)
# Credential names that must never appear as compose environment or interpolation (D7: Doppler files only).
COMPOSE_FORBIDDEN_SECRET_TOKENS = (
    "GF_SECURITY_ADMIN_PASSWORD",
    "PC_HUB_GRAFANA_ADMIN_PASSWORD",
    "PC_HUB_GRAFANA_VIEWER_PASSWORD",
    "PC_HUB_OTEL_INGEST_TOKEN",
    "PC_HUB_OTEL_HOP_TOKEN",
)
# sha256 of the reviewed docker/pc-hub/otelcol/config.yaml (allowlist tuple: config fingerprint).
OTELCOL_CONFIG_SHA256 = (
    "10cc76faf4a18c61b37db38e98d7d058cf3464857a2eb9cd9636c4bf4f2e6ac6"
)
OTELCOL_ALLOWED_EXPORTERS = frozenset({"otlp_http/lgtm"})
OTELCOL_REQUIRED_TOKENS = (
    "authenticator: bearertokenauth/ingest",
    "filename: /run/secrets/otel_ingest_token",
    "filename: /run/secrets/otel_hop_token",
    "authenticator: bearertokenauth/hop",
    "extensions: [bearertokenauth/ingest, bearertokenauth/hop]",
    "summary: silent",
    "error_mode: propagate",
    "- 'Len(span.links) > 0'",
    "context: exemplar",
    "allow_all_keys: true",
    "endpoint: http://lgtm:4318\n    auth:\n      authenticator: bearertokenauth/hop",
    "max_request_body_size: 5242880",
)
OTELCOL_FORBIDDEN_TOKENS = ("grpc:", "debug", "fileexporter", "file/", "hmac_key")
# Reviewed pc-hub Compose service set: B1 services plus the two profile-gated B2 services. Any other
# service (OTel or not) fails, so the zero-OTel invariant is an allowlist, not a marker denylist.
PC_HUB_SERVICES = frozenset(
    {"caddy", "beszel", "docker-socket-proxy", "beszel-agent", "valkey", "searxng"}
) | frozenset({"telemetry-guard", "otelcol", "lgtm", "telemetry-gate"})
# sha256 of each reviewed telemetry service block and Caddy route block, normalised by
# `_normalized_block` (comments and blank lines dropped, trailing space stripped). Any change to
# keys, values, duplicates or hardening fails until reviewed and the constant is updated.
TELEMETRY_SERVICE_SHA256 = {
    "telemetry-guard": "8b8438060cb32b2166d4a976aa5081efe340f51372a3bd26d55aa378d986d4e7",
    "otelcol": "3a11b7743ccf8611a4619ba207027d893ee9e0424c68bebf47dc6294fd3fe1bf",
    "lgtm": "8d80ca8c0022f2093663f110f06bf2715181792c6978c161bb2103162e77d06f",
    "telemetry-gate": "3cd640a06f00f972acb39275fbf6a43f46f68f26eee6653dd19cfa5fba8b6861",
}
TELEMETRY_NETWORK_SHA256 = {
    "telemetry-edge": "4b240ec6ac12c04090f9e4304ead558dfbb02ea35dcc9edbc896c0f905de8053",
    "telemetry": "c8dd574897257664a84b84f74169a67479d2968deee14e4fc6dc7c99e60f489a",
}
CADDY_TELEMETRY_BLOCK_SHA256 = {
    "handle /otel/* {": "8ccb997cc450479249ed470f11b5ee4a17b7ce28b22830d9a28af25532c571d8",
    "handle @telemetry_denied {": "570af24c28dc53e6f7f8a810f5b190ec587047bf8163e72880cc36d081e83332",
    "handle @grafana {": "7fa355cfb2f0a52449f8363c9b6ddfbbcd02f0a765f58b833484476f5718753f",
}
# Matcher definitions that sit outside the fingerprinted handle blocks; each must be present verbatim
# as its own uncommented line (a superset matcher or a comment containing it does not count).
CADDY_EXACT_LINES = (
    "@grafana path /grafana /grafana/*",
    "@telemetry_denied path /otel* /v1/* /otlp /otlp/* /loki /loki/* /tempo /tempo/* /prometheus /prometheus/* /pyroscope /pyroscope/* /api/v1/otlp /api/v1/otlp/*",
    "@gf_need_ts_auth not header_regexp ts_login Tailscale-User-Login ^[^@\\s]+@[^@\\s]+$",
)
# sha256 (`_normalized_block`) of every reviewed boundary file under docker/pc-hub; any added listener,
# early exit or exec fails until reviewed. The token checks above stay as readable first-line messages.
LGTM_FILE_SHA256 = {
    "lgtm/guard.sh": "7e55b07c8e6b1851a4529e1dd08645fb239c626f6b5ac083686668844e9b5a20",
    "lgtm/entrypoint.sh": "b7066e1ea6093fa78c05f517b449ad72531a2022ba71f62bc65990db738fa446",
    "lgtm/grafana-dashboards.yaml": "8c784adfd8daff340f45488fc04ef204d95151d6ee515606588b507a9fd250d6",
    "lgtm/otelcol-config.yaml": "88cec1300813393bd45349a47b48470f9aa725976e0c17c5f601872d96b04650",
    "lgtm/loki-config.yaml": "30b2fd8804e1ba8cc89efed1265dddc13feac2eacea315ff65f2e5b4bb83a40a",
    "lgtm/tempo-config.yaml": "d08c6994d4048653db49ac15e5700feaf272d88583c6ef538688d7b7ebe87f68",
    "lgtm/pyroscope-config.yaml": "f5ac9befe233bdc828d1394e7fcedb03dede8afaeb49174064da77408012a9d9",
    "telemetry-gate.Caddyfile": "7492008c2fe7772ca4919ed16155b282ff5e544d7b96363e074236785ed0443b",
}
TELEMETRY_MARKERS = (
    "otelcol",
    "opentelemetry",
    "otel-lgtm",
    "grafana/",
    "victoriametrics",
    "alloy",
    "tempo",
    "loki",
)

FORBIDDEN_OTEL_IMAGES = (
    "grafana/alloy",
    "otel/opentelemetry-collector",
    "otelcol",
    "grafana/grafana",
    "victoriametrics",
    "grafana/tempo",
    "grafana/loki",
)

COMPOSE_SCHEMA_HEADER = "# yaml-language-server: $schema=https://raw.githubusercontent.com/compose-spec/compose-spec/master/schema/compose-spec.json"
PINNED_IMAGE_RE = re.compile(
    r"^\s*image:\s*([A-Za-z0-9._/-]+:[^\s@]+@sha256:[0-9a-f]{64})\s*$"
)
RAW_IMAGE_RE = re.compile(r"^\s*image:\s*(.+?)\s*$")
HOST_PORT_RE = re.compile(r'^\s*-\s*"?([^":\s]+):(\d+):(\d+)"?\s*$')


def default_port_map() -> PcHubPortMap:
    """Return the validated default loopback port map avoiding occupied pc ports."""
    return PcHubPortMap(**DEFAULT_PORTS)


def _service_names(lines: list[str]) -> list[str]:
    names: list[str] = []
    in_services = False
    for line in lines:
        if re.match(r"^services:\s*$", line):
            in_services = True
            continue
        if in_services and re.match(r"^[A-Za-z0-9_-]+:\s*$", line):
            break
        match = re.match(r"^  ([A-Za-z0-9_.-]+):\s*$", line)
        if in_services and match:
            names.append(match.group(1))
    return names


def _block_list(block: str, key: str) -> list[str]:
    """Return a service key's value as a list: block items or a flow list on one line."""
    lines = block.splitlines()
    for idx, line in enumerate(lines):
        match = re.match(rf"^    {re.escape(key)}:\s*(.*)$", line)
        if not match:
            continue
        inline = match.group(1).strip()
        if inline.startswith("["):
            return [
                item.strip() for item in inline.strip("[]").split(",") if item.strip()
            ]
        if inline:
            return [inline]
        items: list[str] = []
        for item in lines[idx + 1 :]:
            item_match = re.match(r"^      -\s*(.+?)\s*$", item)
            if not item_match:
                break
            items.append(item_match.group(1).strip("'\""))
        return items
    return []


def _network_names(block: str) -> list[str]:
    """Return a service's network names (list or mapping form)."""
    lines = block.splitlines()
    for idx, line in enumerate(lines):
        if not re.match(r"^    networks:\s*$", line):
            continue
        names: list[str] = []
        for raw in lines[idx + 1 :]:
            if re.match(r"^    \S", raw):
                break
            item = re.match(r"^      (?:-\s+)?([A-Za-z0-9_.-]+):?\s*$", raw)
            if item:
                names.append(item.group(1))
        return names
    return []


def _volume_summary(block: str) -> list[str]:
    """Return a service's volumes: short items verbatim, long-syntax binds as `bind:<source>-><target>`."""
    lines = block.splitlines()
    out: list[str] = []
    item: dict[str, str] = {}

    def flush() -> None:
        if item:
            out.append(
                f"{item.get('type', '?')}:{item.get('source', '')}->{item.get('target', '')}"
            )
            item.clear()

    for idx, line in enumerate(lines):
        if not re.match(r"^    volumes:\s*$", line):
            continue
        for raw in lines[idx + 1 :]:
            if re.match(r"^    \S", raw):
                break
            short = re.match(r"^      -\s+(?!type:)(.+?)\s*$", raw)
            if short:
                flush()
                out.append(short.group(1).strip("'\""))
                continue
            first = re.match(r"^      -\s+(type):\s*(.+?)\s*$", raw)
            if first:
                flush()
                item["type"] = first.group(2)
                continue
            field = re.match(r"^        (source|target):\s*(.+?)\s*$", raw)
            if field:
                item[field.group(1)] = field.group(2)
        flush()
        return out
    return []


def _block_scalar(block: str, key: str) -> str | None:
    match = re.search(rf"^    {re.escape(key)}:\s*(.+?)\s*$", block, re.MULTILINE)
    return match.group(1) if match else None


def _normalized_block(block: str) -> str:
    return "\n".join(
        ln.rstrip()
        for ln in block.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    )


def _block_sha256(block: str) -> str:
    return hashlib.sha256(_normalized_block(block).encode("utf-8")).hexdigest()


def _caddy_block(text: str, header: str) -> str | None:
    """Return the brace-balanced body of the first Caddy block whose line is `header`."""
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if line.strip() != header:
            continue
        depth = 0
        body: list[str] = []
        for inner in lines[idx:]:
            depth += inner.count("{") - inner.count("}")
            body.append(inner)
            if depth == 0:
                return "\n".join(body)
        return None
    return None


def _top_level_block(lines: list[str], key: str) -> list[str]:
    out: list[str] = []
    inside = False
    for ln in lines:
        if re.match(rf"^{key}:\s*$", ln):
            inside = True
            continue
        if inside and ln and not ln.startswith((" ", "#")):
            break
        if inside:
            out.append(ln)
    return out


def _network_block(top: list[str], name: str) -> str | None:
    out: list[str] = []
    inside = False
    for ln in top:
        if re.match(rf"^  {re.escape(name)}:\s*$", ln):
            inside = True
        elif inside and re.match(r"^  \S", ln):
            break
        if inside:
            out.append(ln)
    return "\n".join(out) if out else None


def _check_telemetry_services(rel: str, lines: list[str], text: str) -> list[str]:
    """Enforce the Telemetry B2 allowlist (#285); every other service must stay OTel-free."""
    violations: list[str] = []
    services = _service_names(lines)
    for name in services:
        if name not in PC_HUB_SERVICES:
            violations.append(
                f"{rel}: service `{name}` is not in the reviewed pc-hub service set {sorted(PC_HUB_SERVICES)}"
            )
    for lineno, line in enumerate(lines, 1):
        stripped = line.split("#", 1)[0]
        if re.search(r"^\s*ports:\s*\[", stripped) or re.search(
            r"(0\.0\.0\.0:|\[::\]:?|::)\d", stripped
        ):
            violations.append(
                f"{rel}:{lineno}: ports must be block items bound to 127.0.0.1 ({line.strip()})"
            )
    for name in services:
        block = _extract_yaml_service_block(lines, name)
        lowered_block = "\n".join(
            ln for ln in block.splitlines() if not ln.lstrip().startswith("#")
        ).lower()
        spec = TELEMETRY_ALLOWLIST.get(name)
        if spec is None:
            for marker in TELEMETRY_MARKERS:
                if marker in lowered_block:
                    violations.append(
                        f"{rel}: service `{name}` (image {_block_scalar(block, 'image')}) carries OTel/telemetry component `{marker}` outside the #285 allowlist"
                    )
            continue
        digest = _block_sha256(block)
        if digest != TELEMETRY_SERVICE_SHA256[name]:
            violations.append(
                f"{rel}: telemetry service `{name}` block fingerprint {digest} is not the reviewed "
                "TELEMETRY_SERVICE_SHA256; review every key, then update the constant"
            )
        image = _block_scalar(block, "image")
        if image != spec["image"]:
            violations.append(
                f"{rel}: telemetry service `{name}` image must be exactly {spec['image']} (got {image!r})"
            )
        if _block_list(block, "profiles") != [TELEMETRY_PROFILE]:
            violations.append(
                f"{rel}: telemetry service `{name}` must be gated by `profiles: [{TELEMETRY_PROFILE}]` so default up stays B1"
            )
        for key in ("ports", "networks", "volumes"):
            if key == "networks" and not spec[key]:
                got = sorted(re.findall(r"^    networks:", block, re.MULTILINE))
            elif key == "networks":
                got = sorted(_network_names(block))
            elif key == "volumes":
                got = sorted(_volume_summary(block))
            else:
                got = sorted(_block_list(block, key))
            want = sorted(spec[key])
            if got != want:
                violations.append(
                    f"{rel}: telemetry service `{name}` {key} must be exactly {want} (got {got})"
                )
        command = _block_scalar(block, "command")
        if command != spec["command"]:
            violations.append(
                f"{rel}: telemetry service `{name}` command must be {spec['command']!r} (got {command!r})"
            )
        want_entry = spec["entrypoint"]
        if (_block_list(block, "entrypoint") or None) != (
            list(want_entry) if want_entry else None
        ):
            violations.append(
                f"{rel}: telemetry service `{name}` entrypoint must be {want_entry!r}"
            )
        if _block_scalar(block, "network_mode") != spec.get("network_mode"):
            violations.append(
                f"{rel}: telemetry service `{name}` network_mode must be {spec.get('network_mode')!r}"
            )
        for forbidden_key in ("privileged", "env_file"):
            if re.search(rf"^    {forbidden_key}:", block, re.MULTILINE):
                violations.append(
                    f"{rel}: telemetry service `{name}` must not set `{forbidden_key}`"
                )
        if _block_scalar(block, "platform") != TELEMETRY_PLATFORM:
            violations.append(
                f"{rel}: telemetry service `{name}` must pin `platform: {TELEMETRY_PLATFORM}`"
            )
        active_service = "\n".join(
            ln for ln in block.splitlines() if not ln.lstrip().startswith("#")
        )
        if (
            not all(
                f"\n        {t}" in active_service or f"\n      {t}" in active_service
                for t in TELEMETRY_LOG_CAP_TOKENS
            )
            or "\n    logging:\n" not in active_service
        ):
            violations.append(
                f"{rel}: telemetry service `{name}` must rotate container logs "
                f"({', '.join(TELEMETRY_LOG_CAP_TOKENS)} under `logging:`)"
            )
        if name == "lgtm":
            active_block = "\n".join(
                ln for ln in block.splitlines() if not ln.lstrip().startswith("#")
            )
            for required in LGTM_REQUIRED_ENV:
                if required not in active_block:
                    violations.append(
                        f"{rel}: telemetry service `lgtm` missing required setting `{required}`"
                    )
    digests = re.findall(r"@(sha256:[0-9a-f]{64})", text)
    shared = CADDY_IMAGE.split("@", 1)[1]
    reused = sorted({d for d in digests if digests.count(d) > 1 and d != shared})
    caddy_uses = [
        n
        for n in services
        if _block_scalar(_extract_yaml_service_block(lines, n), "image") == CADDY_IMAGE
    ]
    if sorted(caddy_uses) != sorted(["caddy", "telemetry-guard", "telemetry-gate"]):
        violations.append(
            f"{rel}: the caddy image may be used only by caddy, telemetry-guard and telemetry-gate (got {sorted(caddy_uses)})"
        )
    active_compose = "\n".join(ln for ln in lines if not ln.lstrip().startswith("#"))
    for token in COMPOSE_FORBIDDEN_SECRET_TOKENS:
        if token in active_compose:
            violations.append(
                f"{rel}: `{token}` must not appear in compose: credentials come from Doppler-sourced files (D7)"
            )
    if reused:
        violations.append(f"{rel}: image digest reused across services: {reused}")
    for name in TELEMETRY_ALLOWLIST:
        if name not in services:
            violations.append(
                f"{rel}: telemetry service `{name}` missing (B2 needs both allowlisted services)"
            )
    top = _top_level_block(lines, "networks")
    for net, want in TELEMETRY_NETWORK_SHA256.items():
        net_block = _network_block(top, net)
        if net_block is None or _block_sha256(net_block) != want:
            violations.append(
                f"{rel}: network `{net}` (driver, internal flag and ipam) is not the reviewed "
                "TELEMETRY_NETWORK_SHA256 shape; `telemetry` must be an internal bridge"
            )
    for key in ("secrets", "configs"):
        if re.search(rf"^{key}:", active_compose, re.MULTILINE):
            violations.append(
                f"{rel}: top-level `{key}:` is not allowed; credentials are bind-mounted 0400 files (D7)"
            )
    for lineno, line in enumerate(lines, 1):
        code = line.split("#", 1)[0]
        if re.match(
            r"^\s+[A-Za-z0-9_]*(PASSWORD|TOKEN|SECRET)[A-Za-z0-9_]*\s*[:=]", code
        ):
            if "BESZEL" in code or "SEARXNG" in code:
                continue
            violations.append(
                f"{rel}:{lineno}: credential-looking environment entry `{code.strip().split(':')[0]}` "
                "is not allowed (D7: secrets are files)"
            )
    return violations


def _check_otelcol_config(config_path: Path, repo_root: Path) -> list[str]:
    """Check the collector config keeps auth, masking and a single in-hub exporter."""
    rel = config_path.relative_to(repo_root).as_posix()
    if not config_path.is_file():
        return [f"{rel}: missing collector config"]
    text = config_path.read_text(encoding="utf-8")
    active = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )
    violations: list[str] = []
    fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if fingerprint != OTELCOL_CONFIG_SHA256:
        violations.append(
            f"{rel}: config fingerprint {fingerprint} is not the reviewed OTELCOL_CONFIG_SHA256; "
            "review the change, then update the constant in lib/pc_hub/config.py"
        )
    for token in OTELCOL_REQUIRED_TOKENS:
        if token not in active:
            violations.append(f"{rel}: missing required collector setting `{token}`")
    for token in OTELCOL_FORBIDDEN_TOKENS:
        if token in active:
            violations.append(f"{rel}: forbidden collector setting `{token}`")
    exporters_block = re.search(
        r"^exporters:\s*\n((?:  .*\n|\s*\n)*)", active + "\n", re.MULTILINE
    )
    exporter_names = (
        set(
            re.findall(
                r"^  ([A-Za-z0-9_/-]+):\s*$", exporters_block.group(1), re.MULTILINE
            )
        )
        if exporters_block
        else set()
    )
    if exporter_names != OTELCOL_ALLOWED_EXPORTERS:
        violations.append(
            f"{rel}: exporters must be exactly {sorted(OTELCOL_ALLOWED_EXPORTERS)} (got {sorted(exporter_names)})"
        )
    for pipeline in ("traces", "metrics", "logs"):
        match = re.search(
            rf"^    {pipeline}:\s*\n      receivers: \[otlp\]\s*\n      processors: \[([^\]]*)\]\s*\n      exporters: \[([^\]]*)\]",
            active,
            re.MULTILINE,
        )
        if not match:
            violations.append(f"{rel}: pipeline `{pipeline}` missing or malformed")
            continue
        processors = [p.strip() for p in match.group(1).split(",")]
        if processors[:4] != [
            "memory_limiter",
            "redaction/secrets",
            "transform/secrets",
            "filter/unmaskable",
        ]:
            violations.append(
                f"{rel}: pipeline `{pipeline}` must start with memory_limiter, redaction/secrets, transform/secrets, filter/unmaskable"
            )
        if [e.strip() for e in match.group(2).split(",")] != ["otlp_http/lgtm"]:
            violations.append(
                f"{rel}: pipeline `{pipeline}` must export only to otlp_http/lgtm"
            )
    return violations


OTELCOL_MASK = "[REDACTED-SECRET]"
OTELCOL_COLLISION_KEY = "pc_hub.mask_collision"
OTELCOL_SUBSET_REL = "docker/pc-hub/otelcol/gitleaks-subset.json"

_OTELCOL_HEADER = """\
# GENERATED by pc_hub.config.render_otelcol_config() from docker/pc-hub/otelcol/gitleaks-subset.json.
# pc Hub telemetry front door (dotfiles-v2 #285, Telemetry B2 wave 1a).
# Pinned image: otel/opentelemetry-collector-contrib:0.166.0 (digest in docker/pc-hub/compose.yaml).
# Pipeline: memory_limiter -> redaction/secrets -> transform/secrets -> [deltatocumulative] -> batch
#   -> otlp_http/lgtm. Identity is kept (owner decision D2); secret-shaped strings are masked (D3).
# redaction/secrets masks top-level attribute and string-body values; transform/secrets (one explicit
# OTTL context per OTLP level) masks every other free-text field: attribute keys and nested maps,
# scope and schema URL text, span and event names, trace state, status text, log body/severity/event
# name, metric text and metadata, exemplar attributes. filter/unmaskable drops what cannot be masked
# (spans with links) and items whose masked keys merged (pc_hub.mask_collision); see RULES.md.
# Masking regexes: gitleaks {version} ({commit}); provenance in RULES.md, license in NOTICE.
"""


def _ottl_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _yaml_single(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


# Compatibility map from gitleaks scanner regexes to collector masking regexes. gitleaks ends several
# token rules with a delimiter set (backtick, quote, whitespace, `;`, escaped newline or end) tuned for
# source files; in free-form telemetry a token followed by `,` or `)` would then escape masking. The
# collector accepts any character outside the token alphabet as the end boundary instead.
GITLEAKS_TOKEN_SUFFIX = "(?:[\\x60'\"\\s;]|\\\\[nr]|$)"
COLLECTOR_TOKEN_SUFFIX = "(?:[^A-Za-z0-9_\\-]|$)"


def _collector_regex(regex: str) -> str:
    return regex.replace(GITLEAKS_TOKEN_SUFFIX, COLLECTOR_TOKEN_SUFFIX)


def render_otelcol_config(repo_root: Path) -> str:
    """Render docker/pc-hub/otelcol/config.yaml from the reviewed gitleaks subset."""
    subset = json.loads((repo_root / OTELCOL_SUBSET_REL).read_text(encoding="utf-8"))
    rules = subset["rules"]
    blocked = "".join(
        f"      # gitleaks:{rule['id']}\n      - {_yaml_single(_collector_regex(rule['regex']))}\n"
        for rule in rules
    )
    combined = "|".join(f"(?:{_collector_regex(rule['regex'])})" for rule in rules)
    rx = _ottl_string(combined)
    mask = _ottl_string(OTELCOL_MASK)

    marker = _ottl_string(OTELCOL_COLLISION_KEY)

    def maps(path: str) -> list[str]:
        """Flatten (conflicts kept under a numeric suffix), mask values and keys, flag key merges.

        Masking a key can make two keys equal; the later write would silently replace the earlier
        value. The map length is remembered before key masking and compared after it: a shorter map
        means a merge, and the map then carries `pc_hub.mask_collision` so a filter rejects the item.
        """
        ctx = path.split(".", 1)[0]
        cache = f'{ctx}.cache["n_{path.replace(".", "_")}"]'
        return [
            f"flatten({path}, resolveConflicts=true)",
            f"set({cache}, Len({path}))",
            f'replace_all_patterns({path}, "key", {rx}, {mask})',
            f'replace_all_patterns({path}, "value", {rx}, {mask})',
            f"set({path}[{marker}], true) where Len({path}) < {cache}",
        ]

    def texts(*paths: str) -> list[str]:
        return [f"replace_pattern({path}, {rx}, {mask})" for path in paths]

    # One explicit context per OTLP level. Statements without a context are all run in the lowest
    # context any of them names, so a span without events would skip every span statement.
    resource = [
        ("resource", maps("resource.attributes") + texts("resource.schema_url"))
    ]
    scope = [
        (
            "scope",
            maps("scope.attributes")
            + texts("scope.name", "scope.version", "scope.schema_url"),
        )
    ]
    trace = (
        resource
        + scope
        + [
            (
                "span",
                maps("span.attributes")
                + texts("span.name", "span.status.message", "span.trace_state"),
            ),
            ("spanevent", maps("spanevent.attributes") + texts("spanevent.name")),
        ]
    )
    is_bytes = (
        "log.body != nil and not IsString(log.body) and not IsInt(log.body) and "
        "not IsDouble(log.body) and not IsBool(log.body) and not IsMap(log.body) and "
        "not IsList(log.body)"
    )
    body = [
        "flatten(log.body, resolveConflicts=true) where IsMap(log.body)",
        'set(log.cache["n_body"], Len(log.body)) where IsMap(log.body)',
        f'replace_all_patterns(log.body, "key", {rx}, {mask}) where IsMap(log.body)',
        f'replace_all_patterns(log.body, "value", {rx}, {mask}) where IsMap(log.body)',
        f"set(log.body[{marker}], true) where IsMap(log.body) and Len(log.body) < log.cache["
        '"n_body"]',
    ]
    log = (
        resource
        + scope
        + [
            (
                "log",
                [
                    # A bytes body is decoded to text (invalid UTF-8 becomes U+FFFD) and then masked
                    # like a string; OTTL has no IsBytes, so bytes is every other body type ruled out.
                    # redaction/secrets has already run and skips bytes, so the mask is applied here.
                    f'set(log.body, Decode(log.body, "utf-8")) where {is_bytes}',
                    f"replace_pattern(log.body, {rx}, {mask}) where IsString(log.body)",
                    # A list body is wrapped into a map (via the record cache; OTTL map literals
                    # cannot hold a slice) so the map handling below reaches it. Keep this before
                    # the map statements: the cache is copied into the body at this point.
                    'set(log.cache["items"], log.body) where IsList(log.body)',
                    "set(log.body, log.cache) where IsList(log.body)",
                    *maps("log.attributes"),
                    *texts("log.severity_text", "log.event_name"),
                    *body,
                ],
            )
        ]
    )
    exemplar = [
        "flatten(exemplar.filtered_attributes, resolveConflicts=true)",
        'set(exemplar.cache["n"], Len(exemplar.filtered_attributes))',
        f'replace_all_patterns(exemplar.filtered_attributes, "key", {rx}, {mask})',
        f'replace_all_patterns(exemplar.filtered_attributes, "value", {rx}, {mask})',
        # Exemplars cannot be filtered out singly; a merged-key exemplar keeps only the flag.
        f"set(exemplar.filtered_attributes, {{{marker}: true}}) where "
        'Len(exemplar.filtered_attributes) < exemplar.cache["n"]',
    ]
    metric = (
        resource
        + scope
        + [
            (
                "metric",
                maps("metric.metadata")
                + texts("metric.name", "metric.description", "metric.unit"),
            ),
            ("datapoint", maps("datapoint.attributes")),
            ("exemplar", exemplar),
        ]
    )

    def block(name: str, contexts: list[tuple[str, list[str]]]) -> str:
        out = f"    {name}:\n"
        for context, statements in contexts:
            out += f"      - context: {context}\n        statements:\n"
            out += "".join(f"          - {_yaml_single(st)}\n" for st in statements)
        return out

    transform = (
        "  transform/secrets:\n"
        "    error_mode: propagate\n"
        + block("trace_statements", trace)
        + block("log_statements", log)
        + block("metric_statements", metric)
    )

    def flagged(*paths: str) -> list[str]:
        return [f"{path}[{marker}] != nil" for path in paths]

    # Spans with links cannot be rewritten (the OTTL span context exposes no link content and the
    # slice cannot be reset), so they are rejected before persistence. Items whose keys merged under
    # masking are rejected too; both are counted by the filter processor.
    shared = ("resource.attributes", "scope.attributes")
    unmaskable = (
        "  filter/unmaskable:\n"
        "    error_mode: propagate\n"
        "    traces:\n"
        "      span:\n"
        + "".join(
            f"        - {_yaml_single(c)}\n"
            for c in ["Len(span.links) > 0", *flagged("span.attributes", *shared)]
        )
        + "      spanevent:\n"
        + "".join(
            f"        - {_yaml_single(c)}\n" for c in flagged("spanevent.attributes")
        )
        + "    metrics:\n"
        "      metric:\n"
        + "".join(
            f"        - {_yaml_single(c)}\n"
            for c in flagged("metric.metadata", *shared)
        )
        + "      datapoint:\n"
        + "".join(
            f"        - {_yaml_single(c)}\n" for c in flagged("datapoint.attributes")
        )
        + "    logs:\n"
        "      log_record:\n"
        + "".join(
            f"        - {_yaml_single(c)}\n"
            for c in [
                *flagged("log.attributes", *shared),
                f"IsMap(log.body) and log.body[{marker}] != nil",
            ]
        )
    )
    transform += unmaskable
    return _OTELCOL_HEADER.format(
        version=subset["version"], commit=subset["commit"]
    ) + _OTELCOL_BODY.format(blocked=blocked, transform=transform, mask=OTELCOL_MASK)


_OTELCOL_BODY = """
extensions:
  bearertokenauth/ingest:
    scheme: Bearer
    filename: /run/secrets/otel_ingest_token
  bearertokenauth/hop:
    scheme: Bearer
    filename: /run/secrets/otel_hop_token

receivers:
  otlp:
    protocols:
      http:
        endpoint: 0.0.0.0:4318
        max_request_body_size: 5242880
        include_metadata: false
        auth:
          authenticator: bearertokenauth/ingest

processors:
  memory_limiter:
    check_interval: 1s
    limit_mib: 400
    spike_limit_mib: 100
  redaction/secrets:
    allow_all_keys: true
    summary: silent
    masking_string: "{mask}"
    blocked_values:
{blocked}{transform}  deltatocumulative:
    max_stale: 15m
    max_streams: 20000
  batch:
    send_batch_size: 1024
    send_batch_max_size: 2048
    timeout: 5s

exporters:
  otlp_http/lgtm:
    endpoint: http://lgtm:4318
    auth:
      authenticator: bearertokenauth/hop
    compression: gzip
    timeout: 10s
    retry_on_failure:
      enabled: true
      initial_interval: 1s
      max_interval: 30s
      max_elapsed_time: 300s
    sending_queue:
      enabled: true
      num_consumers: 4
      queue_size: 1000

service:
  extensions: [bearertokenauth/ingest, bearertokenauth/hop]
  telemetry:
    logs:
      level: warn
  pipelines:
    traces:
      receivers: [otlp]
      processors: [memory_limiter, redaction/secrets, transform/secrets, filter/unmaskable, batch]
      exporters: [otlp_http/lgtm]
    metrics:
      receivers: [otlp]
      processors: [memory_limiter, redaction/secrets, transform/secrets, filter/unmaskable, deltatocumulative, batch]
      exporters: [otlp_http/lgtm]
    logs:
      receivers: [otlp]
      processors: [memory_limiter, redaction/secrets, transform/secrets, filter/unmaskable, batch]
      exporters: [otlp_http/lgtm]
"""


def _check_compose_file(
    compose_path: Path,
    repo_root: Path,
    *,
    require_beszel_hub: bool,
    allow_telemetry: bool = False,
) -> list[str]:
    rel = compose_path.relative_to(repo_root).as_posix()
    if not compose_path.is_file():
        return [f"{rel}: missing compose file"]
    text = compose_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    violations: list[str] = []

    if not lines or lines[0].strip() != COMPOSE_SCHEMA_HEADER:
        violations.append(f"{rel}: missing compose-spec $schema header on line 1")

    lowered = text.lower()
    if allow_telemetry:
        violations.extend(_check_telemetry_services(rel, lines, text))
        if not re.search(r"^name: pc-hub\s*$", text, re.MULTILINE):
            violations.append(f"{rel}: Compose project must be `name: pc-hub`")
    else:
        for forbidden in FORBIDDEN_OTEL_IMAGES:
            if forbidden in lowered:
                violations.append(
                    f"{rel}: forbidden Tier-0 B1 OTel/Grafana component `{forbidden}` found"
                )
    for lineno, line in enumerate(lines, 1):
        if re.match(r"^\s*-\s*['\"]?(\d+)(:\d+)?['\"]?\s*$", line) and re.match(
            r"^      -", line
        ):
            violations.append(
                f"{rel}:{lineno}: port mapping without a bind address publishes on all interfaces ({line.strip()})"
            )
        if re.match(r"^\s*(published|host_ip):", line):
            violations.append(
                f"{rel}:{lineno}: long-syntax port publishing is not allowed; use 127.0.0.1:HOST:CONTAINER"
            )
    if "codebase-memory-mcp" in lowered:
        violations.append(
            f"{rel}: codebase-memory-mcp must never run in Compose/HTTP exposure"
        )

    for lineno, line in enumerate(lines, 1):
        if RAW_IMAGE_RE.match(line) and not PINNED_IMAGE_RE.match(line):
            violations.append(
                f"{rel}:{lineno}: image must be tag+sha256 digest pinned ({line.strip()})"
            )
        port_match = HOST_PORT_RE.match(line)
        if port_match:
            bind_ip, host_port_str, _ = port_match.groups()
            host_port = int(host_port_str)
            if bind_ip != "127.0.0.1":
                violations.append(
                    f"{rel}:{lineno}: host port binding must stay on 127.0.0.1 (got {bind_ip!r})"
                )
            if host_port in OCCUPIED_PC_PORTS:
                violations.append(
                    f"{rel}:{lineno}: port {host_port} collides with occupied pc port"
                )

    if not re.search(r"^\s*POST:\s*['\"]?0['\"]?\s*$", text, re.MULTILINE):
        violations.append(f"{rel}: docker-socket-proxy must enforce POST=0")
    if not re.search(r"^\s*CONTAINERS:\s*['\"]?1['\"]?\s*$", text, re.MULTILINE):
        violations.append(f"{rel}: docker-socket-proxy must enable CONTAINERS=1")

    if require_beszel_hub:
        for required_snippet in (
            "henrygd/beszel:0.21.2@sha256:",
            "henrygd/beszel-agent:0.21.2@sha256:",
            "127.0.0.1:8090",
            "TRUSTED_AUTH_HEADER: Tailscale-User-Login",
            "TRUSTED_PROXY_IPS: 127.0.0.1",
            "DOCKER_HOST:",
            "tcp://127.0.0.1:2375",
            "searxng/searxng:",
            "caddy:2.11.9-alpine@sha256:",
        ):
            if required_snippet not in text:
                violations.append(
                    f"{rel}: missing required pc-hub stanza `{required_snippet}`"
                )
        # Ensure beszel-agent never mounts /var/run/docker.sock directly.
        agent_block = _extract_yaml_service_block(lines, "beszel-agent")
        if "/var/run/docker.sock" in agent_block:
            violations.append(
                f"{rel}: beszel-agent must use docker-socket-proxy instead of /var/run/docker.sock"
            )

    return violations


def _extract_yaml_service_block(lines: list[str], service_name: str) -> str:
    in_services = False
    in_target = False
    collected: list[str] = []
    for line in lines:
        if re.match(r"^services:\s*$", line):
            in_services = True
            continue
        if in_services and re.match(r"^[A-Za-z0-9_-]+:\s*$", line):
            break
        if in_services and re.match(rf"^  {re.escape(service_name)}:\s*$", line):
            in_target = True
            continue
        if in_target:
            if re.match(r"^  [A-Za-z0-9_-]+:\s*$", line):
                break
            collected.append(line)
    return "\n".join(collected)


def _check_caddyfile(caddyfile_path: Path, repo_root: Path) -> list[str]:
    rel = caddyfile_path.relative_to(repo_root).as_posix()
    if not caddyfile_path.is_file():
        return [f"{rel}: missing Caddyfile"]
    text = caddyfile_path.read_text(encoding="utf-8")
    active_lines = [
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    ]
    active_text = "\n".join(active_lines)
    violations: list[str] = []
    lowered = active_text.lower()
    if "codebase-memory-mcp" in lowered or "codebase-memory" in lowered:
        violations.append(
            f"{rel}: codebase-memory-mcp must have ZERO Caddy / HTTP exposure"
        )
    for required_token in (
        "bind 127.0.0.1",
        "handle_path /beszel*",
        "/api/beszel/agent-connect*",
        "not path /api/beszel/agent-connect*",
        "not header Tailscale-User-Login *@*",
        "header_up -Tailscale-User-Login",
        "read_timeout 360s",
        "127.0.0.1:8090",
        "127.0.0.1:8082",
        "127.0.0.1:8888",
        "127.0.0.1:8181",
        "127.0.0.1:4100",
        "handle /otel/* {",
        "path /otel/v1/logs /otel/v1/metrics /otel/v1/traces",
        "method POST",
        "max_size 5MB",
        "uri strip_prefix /otel",
        "reverse_proxy 127.0.0.1:14318",
        "@gf_need_ts_auth",
        "@grafana path /grafana /grafana/*",
        "header_regexp ts_login Tailscale-User-Login",
        "header_up -X-WEBAUTH-USER",
        "@telemetry_denied path /otel* /v1/* /otlp /otlp/* /loki /loki/* /tempo /tempo/* /prometheus /prometheus/* /pyroscope /pyroscope/* /api/v1/otlp /api/v1/otlp/*",
        "reverse_proxy 127.0.0.1:13000",
    ):
        if required_token not in active_text:
            violations.append(
                f"{rel}: missing required Caddy directive `{required_token}`"
            )
    active_stripped = {ln.strip() for ln in active_lines}
    for matcher in CADDY_EXACT_LINES:
        # A matcher must be exactly the reviewed line: a superset (`/grafana*`) or a commented copy fails.
        if matcher not in active_stripped:
            violations.append(f"{rel}: missing exact Caddy line `{matcher}`")
    order = [active_text.find(h) for h in CADDY_TELEMETRY_BLOCK_SHA256]
    if -1 in order or order != sorted(order):
        violations.append(
            f"{rel}: telemetry handle blocks must appear in the reviewed order {list(CADDY_TELEMETRY_BLOCK_SHA256)}"
        )
    for upstream in ("127.0.0.1:14318", "127.0.0.1:13000"):
        # Only the pinned blocks may route to the collector or Grafana.
        if active_text.count(upstream) != 1:
            violations.append(
                f"{rel}: telemetry upstream `{upstream}` must appear exactly once (in its pinned block)"
            )
    if "handle /grafana*" in active_text or "handle_path /grafana" in active_text:
        violations.append(
            f"{rel}: Grafana must be routed by the exact `@grafana path /grafana /grafana/*` matcher"
        )
    for header, want in CADDY_TELEMETRY_BLOCK_SHA256.items():
        block = _caddy_block(text, header)
        if block is None:
            violations.append(f"{rel}: missing Caddy block `{header}`")
            continue
        digest = _block_sha256(block)
        if digest != want:
            violations.append(
                f"{rel}: Caddy block `{header}` fingerprint {digest} is not the reviewed "
                "CADDY_TELEMETRY_BLOCK_SHA256; review the route, then update the constant"
            )
    return violations


B2_CADDY_REGION_START = "# Telemetry B2 OTLP/HTTP ingest"
B2_CADDY_REGION_END = "# @vercel/board Web Inspector"
DASHBOARD_FILES = frozenset({"ai-harness-usage.json"})


def derive_b1_caddyfile(b2_text: str) -> str | None:
    """B1 front door = the B2 Caddyfile minus the telemetry region (no /otel*, no /grafana*, no :14318/:13000)."""
    lines = b2_text.splitlines(keepends=True)
    start = next((i for i, ln in enumerate(lines) if B2_CADDY_REGION_START in ln), None)
    end = next((i for i, ln in enumerate(lines) if B2_CADDY_REGION_END in ln), None)
    if start is None or end is None or end <= start:
        return None
    return "".join(lines[:start] + lines[end:])


def _check_caddyfile_b1(b2_path: Path, b1_path: Path, repo_root: Path) -> list[str]:
    """Caddyfile.b1 must be exactly the B2 file without its reviewed telemetry region."""
    rel = b1_path.relative_to(repo_root).as_posix()
    if not b1_path.is_file():
        return [f"{rel}: missing B1 Caddyfile (hub:telemetry needs it to roll back)"]
    if not b2_path.is_file():
        return []
    derived = derive_b1_caddyfile(b2_path.read_text(encoding="utf-8"))
    if derived is None:
        return [
            f"{rel}: cannot derive B1 (the B2 telemetry region markers are missing)"
        ]
    text = b1_path.read_text(encoding="utf-8")
    violations: list[str] = []
    if text != derived:
        violations.append(
            f"{rel}: differs from the B2 Caddyfile minus its telemetry region; regenerate it"
        )
    active = "\n".join(
        ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
    )
    for bad in ("14318", "13000", "/otel", "/grafana", "grafana", "otelcol"):
        if bad in active:
            violations.append(f"{rel}: B1 Caddyfile must not mention `{bad}`")
    return violations


def _check_dashboards_dir(path: Path, repo_root: Path) -> list[str]:
    """Grafana provisioning input: exactly the reviewed dashboard JSON files, each a valid JSON object."""
    rel = path.relative_to(repo_root).as_posix()
    if not path.is_dir():
        return [f"{rel}: missing dashboards directory"]
    violations: list[str] = []
    found = {p.name for p in path.rglob("*") if p.is_file()}
    nested = [p for p in path.rglob("*") if p.is_dir()]
    if nested:
        violations.append(
            f"{rel}: nested directories are not provisioned (foldersFromFilesStructure is off)"
        )
    for extra in sorted(found - DASHBOARD_FILES):
        violations.append(
            f"{rel}: unexpected file {extra} (only {sorted(DASHBOARD_FILES)} is reviewed; dashboards must not carry provider YAML)"
        )
    for missing in sorted(DASHBOARD_FILES - found):
        violations.append(f"{rel}: missing dashboard {missing}")
    for name in sorted(found & DASHBOARD_FILES):
        try:
            doc = json.loads((path / name).read_text(encoding="utf-8"))
        except ValueError:
            violations.append(f"{rel}/{name}: dashboards must be valid JSON")
            continue
        if not isinstance(doc, dict) or not doc.get("uid") or not doc.get("title"):
            violations.append(
                f"{rel}/{name}: dashboard JSON needs an object with `uid` and `title`"
            )
    return violations


def _check_searxng_settings(settings_path: Path, repo_root: Path) -> list[str]:
    rel = settings_path.relative_to(repo_root).as_posix()
    if not settings_path.is_file():
        return [f"{rel}: missing SearXNG settings.yml"]
    text = settings_path.read_text(encoding="utf-8")
    violations: list[str] = []
    for required_token in (
        "use_default_settings: true",
        "- json",
        "valkey://valkey:6379/0",
    ):
        if required_token not in text:
            violations.append(f"{rel}: missing `{required_token}`")
    return violations


def validate_pc_hub_repo(repo_root: Path) -> PcHubValidationOutcome:
    """Validate committed pc-hub and mac-agent Compose/Caddy/SearXNG files offline."""
    pc_compose = repo_root / "docker" / "pc-hub" / "compose.yaml"
    caddyfile = repo_root / "docker" / "pc-hub" / "Caddyfile"
    searxng_cfg = repo_root / "docker" / "pc-hub" / "searxng" / "settings.yml"
    mac_compose = repo_root / "docker" / "mac-agent" / "compose.yaml"
    otelcol_cfg = repo_root / "docker" / "pc-hub" / "otelcol" / "config.yaml"
    caddyfile_b1 = repo_root / "docker" / "pc-hub" / "Caddyfile.b1"
    checked = [
        p.relative_to(repo_root).as_posix()
        for p in (
            pc_compose,
            caddyfile,
            caddyfile_b1,
            searxng_cfg,
            mac_compose,
            otelcol_cfg,
        )
    ]

    violations: list[str] = []
    # pc compose: B1 by default, B2 telemetry only via the exact #285 allowlist.
    violations.extend(
        _check_compose_file(
            pc_compose, repo_root, require_beszel_hub=True, allow_telemetry=True
        )
    )
    violations.extend(_check_otelcol_config(otelcol_cfg, repo_root))
    for rel_file, tokens in LGTM_FILE_REQUIRED_TOKENS.items():
        path = repo_root / "docker" / "pc-hub" / rel_file
        checked.append(path.relative_to(repo_root).as_posix())
        if not path.is_file():
            violations.append(f"docker/pc-hub/{rel_file}: missing lgtm override")
            continue
        active = "\n".join(
            ln
            for ln in path.read_text(encoding="utf-8").splitlines()
            if not ln.lstrip().startswith("#")
        )
        for token in tokens:
            if token not in active:
                violations.append(
                    f"docker/pc-hub/{rel_file}: missing required `{token}`"
                )
        want_sha = LGTM_FILE_SHA256.get(rel_file)
        if want_sha is not None:
            got_sha = _block_sha256(path.read_text(encoding="utf-8"))
            if got_sha != want_sha:
                violations.append(
                    f"docker/pc-hub/{rel_file}: fingerprint {got_sha} is not the reviewed "
                    "LGTM_FILE_SHA256; review the file, then update the constant"
                )
    violations.extend(_check_caddyfile(caddyfile, repo_root))
    violations.extend(_check_caddyfile_b1(caddyfile, caddyfile_b1, repo_root))
    violations.extend(
        _check_dashboards_dir(
            repo_root / "docker" / "pc-hub" / "lgtm" / "dashboards", repo_root
        )
    )
    violations.extend(_check_searxng_settings(searxng_cfg, repo_root))
    violations.extend(
        _check_compose_file(mac_compose, repo_root, require_beszel_hub=False)
    )

    # Ensure global [tools] never adds non-registry beszel, macmon, or OTel collectors.
    global_mise_dir = repo_root / "unix" / "home" / ".config" / "mise"
    if not (global_mise_dir / "config.toml").is_file():
        violations.append("missing required unix/home/.config/mise/config.toml")
    forbidden_tools = {
        "beszel",
        "beszel-agent",
        "macmon",
        "alloy",
        "otelcol",
        "grafana",
    }
    try:
        for config_path in global_config_paths(global_mise_dir, environments=True):
            tools_tbl = merged_config([config_path]).get("tools", {})
            found = sorted(forbidden_tools.intersection(tools_tbl))
            if found:
                violations.append(
                    f"{config_path.relative_to(repo_root)}: forbidden tools in [tools]: {', '.join(found)}"
                )
    except (OSError, ValueError) as exc:
        violations.append(f"cannot read managed mise configuration: {exc}")

    ts, ns = now_ns_pair()
    ok = not violations
    errors = (
        [
            PcHubErrorEntry(
                code=PcHubErrorCode.ERR_VALIDATION_FAILED,
                message=f"{len(violations)} pc-hub invariant violation(s)",
                detail={"violations": violations},
            )
        ]
        if violations
        else []
    )
    returns = [
        PcHubReturnEntry(
            code=PcHubReturnCode.RET_OK if ok else PcHubReturnCode.RET_PARTIAL,
            message="pc-hub offline config invariants validated"
            if ok
            else "pc-hub offline validation found violations",
        )
    ]
    return PcHubValidationOutcome(
        ok=ok,
        checked_files=checked,
        violations=violations,
        timestamp=ts,
        timestamp_unix_ns=ns,
        errors=errors,
        returns=returns,
    )


# Files hub:up stages from docker/pc-hub to ~/.local/state/pc-hub/releases/<id> (the stack symlink) on pc (relative paths).
PC_HUB_STACK_FILES = (
    "compose.yaml",
    "Caddyfile",
    "searxng/settings.yml",
    "otelcol/config.yaml",
    "telemetry-gate.Caddyfile",
    "lgtm/loki-config.yaml",
    "lgtm/tempo-config.yaml",
    "lgtm/pyroscope-config.yaml",
    "lgtm/otelcol-config.yaml",
    "lgtm/entrypoint.sh",
    "lgtm/guard.sh",
    "lgtm/grafana-dashboards.yaml",
    "lgtm/dashboards",
    "Caddyfile.b1",
)
# Running containers hub:doctor accepts despite OTel markers: exact name -> exact pinned image reference.
LIVE_TELEMETRY_CONTAINERS = {
    "pc-hub-otelcol": OTELCOL_IMAGE,
    "pc-hub-lgtm": LGTM_IMAGE,
    "pc-hub-telemetry-gate": CADDY_IMAGE,
    "pc-hub-telemetry-guard": CADDY_IMAGE,
}


def missing_stack_files(repo_root: Path) -> list[str]:
    """Return PC_HUB_STACK_FILES entries absent under docker/pc-hub (packaging must resolve all)."""
    base = repo_root / "docker" / "pc-hub"
    return [rel for rel in PC_HUB_STACK_FILES if not (base / rel).exists()]


def check_tailscale_exposure(
    serve: Mapping[str, Any] | None, *, front_door_port: int = DEFAULT_PORTS["caddy"]
) -> list[str]:
    """Parse `tailscale serve status --json` / `tailscale funnel status --json` output (pc probe).

    Fails closed: Funnel on (any host) is an error, and so is any shape this parser does not
    understand (unparsable output, a non-boolean `AllowFunnel` entry, no web handler proxying the
    Caddy front door). `serve` carries the raw probe output: `serve_rc`/`serve_json` and
    `funnel_rc`/`funnel_json`.
    """
    if not isinstance(serve, Mapping):
        return [
            "tailscale probe missing from the live report (unknown Serve/Funnel state)"
        ]
    errors: list[str] = []
    parsed: dict[str, dict[str, Any]] = {}
    for kind in ("serve", "funnel"):
        rc = serve.get(f"{kind}_rc")
        raw = serve.get(f"{kind}_json")
        if type(rc) is not int or rc != 0 or not isinstance(raw, str):
            errors.append(
                f"tailscale {kind} status failed (exit {rc!r}): unknown {kind} state"
            )
            continue
        try:
            doc = json.loads(raw)
        except ValueError:
            errors.append(f"tailscale {kind} status is not JSON: unknown {kind} state")
            continue
        if not isinstance(doc, dict):
            errors.append(
                f"tailscale {kind} status JSON is not an object: unknown {kind} state"
            )
            continue
        parsed[kind] = doc
        allow = doc.get("AllowFunnel", {})
        if allow is None:
            allow = {}
        if not isinstance(allow, dict):
            errors.append(
                f"tailscale {kind} AllowFunnel is not an object: unknown Funnel state"
            )
            continue
        for host, value in allow.items():
            if value is True:
                errors.append(
                    f"tailscale Funnel is ON for {host}: the hub must be tailnet-only"
                )
            elif value is not False:
                errors.append(
                    f"tailscale AllowFunnel[{host!r}] is {value!r}: unknown Funnel state"
                )
    funnel_doc = parsed.get("funnel")
    if funnel_doc is not None:
        _collect_serve(funnel_doc, [], errors)
    doc = parsed.get("serve")
    if doc is not None:
        proxies: list[str] = []
        _collect_serve(doc, proxies, errors)
        front = [
            x
            for x in proxies
            if re.fullmatch(
                rf"https?://(127\.0\.0\.1|localhost):{front_door_port}/?", x
            )
        ]
        if not front:
            errors.append(
                f"tailscale serve has no handler proxying 127.0.0.1:{front_door_port} (front door missing)"
            )
        for x in proxies:
            if x not in front:
                errors.append(f"tailscale serve proxies {x!r}, not the front door")
    return errors


SERVE_KNOWN_KEYS = frozenset({"TCP", "Web", "AllowFunnel", "Foreground"})


def _as_dict(value: Any, what: str, errors: list[str]) -> dict[str, Any]:
    """Return `value` as a dict; absent/empty is {}, any other type is an unknown-state error."""
    if value is None or value == {}:
        return {}
    if isinstance(value, dict):
        return value
    errors.append(
        f"tailscale serve {what} is {type(value).__name__}: unknown Serve state"
    )
    return {}


def _collect_serve(
    doc: Mapping[str, Any], proxies: list[str], errors: list[str]
) -> None:
    """Allowlist the Serve config shape: only Proxy handlers; flag TCP forwards, Services and unknown keys."""
    for key, value in doc.items():
        if key not in SERVE_KNOWN_KEYS and value not in (None, {}, [], ""):
            errors.append(
                f"tailscale serve config has unexpected key {key!r}: unknown Serve state"
            )
    web = _as_dict(doc.get("Web"), "Web", errors)
    for site in web.values():
        handlers = _as_dict(
            _as_dict(site, "Web site", errors).get("Handlers"), "Handlers", errors
        )
        for mount, h in handlers.items():
            if not isinstance(h, dict):
                errors.append(
                    f"tailscale serve handler {mount!r} is not an object: unknown Serve state"
                )
                continue
            extra = sorted(set(h) - {"Proxy"})
            if extra or not h.get("Proxy"):
                errors.append(
                    f"tailscale serve handler {mount!r} exposes {extra or ['no Proxy']}: only a Proxy to the front door is allowed"
                )
            if h.get("Proxy"):
                proxies.append(str(h["Proxy"]))
    tcp = _as_dict(doc.get("TCP"), "TCP", errors)
    for port, cfg in tcp.items():
        if not isinstance(cfg, dict) or cfg.get("TCPForward"):
            errors.append(
                f"tailscale serve TCP {port} forwards raw TCP or is malformed ({cfg!r}): unexpected exposure"
            )
    fg = _as_dict(doc.get("Foreground"), "Foreground", errors)
    for sub in fg.values():
        if not isinstance(sub, dict):
            errors.append(
                "tailscale serve Foreground session is not an object: unknown Serve state"
            )
            continue
        _collect_serve(sub, proxies, errors)
        allow = sub.get("AllowFunnel")
        if allow is not None and not isinstance(allow, dict):
            errors.append(
                "tailscale serve Foreground AllowFunnel is not an object: unknown Funnel state"
            )
            continue
        for host, value in (allow or {}).items():
            if value is not False:
                errors.append(
                    f"tailscale Funnel is {value!r} for {host} (foreground session): the hub must be tailnet-only"
                )


TELEMETRY_COMPOSE_PROJECT = "pc-hub"
TELEMETRY_SERVICES = {
    "pc-hub-otelcol": "otelcol",
    "pc-hub-lgtm": "lgtm",
    "pc-hub-telemetry-gate": "telemetry-gate",
    "pc-hub-telemetry-guard": "telemetry-guard",
}
TELEMETRY_NETWORK = "pc-hub_telemetry"
TELEMETRY_EDGE_NETWORK = "pc-hub_telemetry-edge"
# Expected network attachments: container -> {network: static ipv4 or None}; the guard has no network at all.
TELEMETRY_ATTACHMENTS: dict[str, dict[str, str | None]] = {
    "pc-hub-otelcol": {TELEMETRY_NETWORK: "172.29.77.11"},
    "pc-hub-lgtm": {TELEMETRY_NETWORK: "172.29.77.10"},
    "pc-hub-telemetry-gate": {TELEMETRY_NETWORK: None, TELEMETRY_EDGE_NETWORK: None},
    "pc-hub-telemetry-guard": {},
}
# Exact file-to-target bindings for credential-bearing telemetry services. In particular, LGTM may
# receive the hop credential only; a stale producer-token bind would preserve the bypass under old config.
_GRAFANA_CREDENTIAL_FILES = ("grafana_admin_password", "grafana_viewer_password")
_OTEL_CREDENTIAL_FILES = ("otel_ingest_token", "otel_hop_token")


def _credential_mounts(directory: str, filenames: Sequence[str]) -> dict[str, str]:
    return {f"{directory}/{name}": name for name in filenames}


TELEMETRY_CREDENTIAL_MOUNTS = {
    "pc-hub-telemetry-guard": _credential_mounts(
        "/run/pc-hub-secrets", (*_OTEL_CREDENTIAL_FILES, *_GRAFANA_CREDENTIAL_FILES)
    ),
    "pc-hub-otelcol": _credential_mounts("/run/secrets", _OTEL_CREDENTIAL_FILES),
    "pc-hub-lgtm": _credential_mounts(
        "/run/pc-hub-secrets", ("otel_hop_token", *_GRAFANA_CREDENTIAL_FILES)
    ),
    "pc-hub-telemetry-gate": {},
}
# Exact loopback publishing of the gate; a binding on any other address (either family) fails.
TELEMETRY_GATE_BINDINGS = frozenset({("127.0.0.1", "14318"), ("127.0.0.1", "13000")})
TELEMETRY_LOOPBACK_PORTS = ("14318", "13000")
_WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::", "[::]", "*"})


def stage_payload(repo_root: Path, stack_files: Sequence[str]) -> dict[str, Any]:
    """What `hub:up` ships to pc beside the tarball: the exact release manifest, the pinned image references
    and the effective-config expectations that `lifecycle.stage_release` checks on the candidate."""
    from pc_hub.lifecycle import build_manifest

    base = repo_root / "docker" / "pc-hub"
    ports = {f"127.0.0.1:{p}:{t}" for p, t in (("14318", "4318"), ("13000", "3000"))}
    expected = {
        "telemetry-guard": {
            "image": CADDY_IMAGE,
            "platform": "linux/amd64",
            "ports": [],
            "networks": [],
            "network_mode": "none",
            "credential_mounts": TELEMETRY_CREDENTIAL_MOUNTS["pc-hub-telemetry-guard"],
        },
        "otelcol": {
            "image": OTELCOL_IMAGE,
            "platform": "linux/amd64",
            "ports": [],
            "networks": ["telemetry"],
            "read_only_mounts": ["/etc/otelcol/config.yaml"],
            "credential_mounts": TELEMETRY_CREDENTIAL_MOUNTS["pc-hub-otelcol"],
        },
        "lgtm": {
            "image": LGTM_IMAGE,
            "platform": "linux/amd64",
            "ports": [],
            "networks": ["telemetry"],
            "read_only_mounts": [
                "/otel-lgtm/otelcol-config.yaml",
                "/otel-lgtm/loki-config.yaml",
                "/otel-lgtm/tempo-config.yaml",
                "/otel-lgtm/pyroscope-config.yaml",
            ],
            "credential_mounts": TELEMETRY_CREDENTIAL_MOUNTS["pc-hub-lgtm"],
        },
        "telemetry-gate": {
            "image": CADDY_IMAGE,
            "platform": "linux/amd64",
            "ports": sorted(ports),
            "networks": ["telemetry", "telemetry-edge"],
            "read_only_mounts": ["/etc/caddy/Caddyfile"],
        },
    }
    return {
        "files": build_manifest(base, list(stack_files)),
        "effective": expected,
        "images": {"caddy": CADDY_IMAGE, "otelcol": OTELCOL_IMAGE},
    }


def expected_caddyfile_sha256(repo_root: Path, mode: str) -> str:
    """sha256 of the committed B1 or B2 Caddyfile (raw bytes); the staged copy is byte-identical."""
    name = "Caddyfile" if mode == "b2" else "Caddyfile.b1"
    return hashlib.sha256(
        (repo_root / "docker" / "pc-hub" / name).read_bytes()
    ).hexdigest()


def _is_tailnet_addr(host: str) -> bool:
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        import ipaddress

        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.version == 4:
        return ip in ipaddress.ip_network("100.64.0.0/10")
    return ip in ipaddress.ip_network("fd7a:115c:a1e0::/48")


def _split_listener(entry: str) -> tuple[str, str]:
    host, _, port = entry.rpartition(":")
    return host, port


def _credential_mount_errors(name: str, mounts: Any, state_dir: str) -> list[str]:
    """Require exact read-only bind identities for the known telemetry credentials."""
    wanted = TELEMETRY_CREDENTIAL_MOUNTS.get(name)
    if wanted is None:
        return []
    all_targets = {
        target
        for service_mounts in TELEMETRY_CREDENTIAL_MOUNTS.values()
        for target in service_mounts
    }
    known_files = {
        filename
        for service_mounts in TELEMETRY_CREDENTIAL_MOUNTS.values()
        for filename in service_mounts.values()
    }
    expected = {
        (
            os.path.normpath(os.path.join(state_dir, "telemetry-secrets", filename)),
            target,
        )
        for target, filename in wanted.items()
    }
    actual: list[tuple[str, str]] = []
    errors: list[str] = []
    if not isinstance(mounts, list):
        errors.append(f"{name}: credential mounts are missing or malformed")
        mounts = []
    for mount in mounts:
        if not isinstance(mount, Mapping):
            continue
        source = str(mount.get("source") or "")
        target = str(mount.get("target") or "")
        if target not in all_targets and Path(source).name not in known_files:
            continue
        actual.append((os.path.normpath(source), target))
        if mount.get("type") != "bind" or mount.get("rw") is not False:
            errors.append(
                f"{name}: credential mount {target or '<unknown>'} is not a read-only bind"
            )
    if sorted(actual) != sorted(expected):
        errors.append(
            f"{name}: credential mount identities differ from the reviewed bindings"
        )
    return errors


def check_telemetry_mode(
    expect: str, facts: Mapping[str, Any] | None, *, caddy_sha256: str | None = None
) -> list[str]:
    """Judge the pc probe's `telemetry` facts against the B1 or B2 profile; fails closed on missing facts.

    B2 needs exactly the healthy set: `otelcol`, `lgtm` and `telemetry-gate` running and the one-shot
    `telemetry-guard` exited 0, each carrying the compose project/service labels, the pinned image (reference,
    image id, repo digest, linux/amd64), no privilege, bind mounts only under the hub state dir (config
    mounts read-only, never the Docker socket), its reviewed network attachments, and the exact loopback
    port bindings on both address families. B1 needs the four containers absent and nothing listening on
    the telemetry loopback ports. Either profile needs the active Caddyfile to be byte-identical to the
    committed one. Scrutiny's tailnet :8087 must stay tailnet-bound and unpublished by compose.
    """
    if expect not in {"b1", "b2"}:
        return [f"--expect must be b1 or b2, got {expect!r}"]
    if not isinstance(facts, Mapping):
        return [
            "telemetry facts missing from the live probe (cannot judge the expected profile)"
        ]
    errors: list[str] = []
    containers = facts.get("containers")
    listeners = facts.get("listeners")
    if not isinstance(containers, Mapping) or not isinstance(listeners, list):
        return ["telemetry facts are malformed (containers/listeners missing)"]
    state_dir = str(facts.get("state_dir") or "")
    listen = [_split_listener(str(x)) for x in listeners]
    loop_ports = [(h, p) for h, p in listen if p in TELEMETRY_LOOPBACK_PORTS]
    if not caddy_sha256:
        errors.append("no expected Caddyfile fingerprint was supplied (cannot judge)")
    else:
        # Caddy has `admin off`: the file on disk and the file the running container serves can differ until a
        # restart, so both must match the committed variant.
        for label, key in (
            ("active Caddyfile", "caddyfile_sha256"),
            ("Caddyfile served by the running pc-hub-caddy", "caddy_running_sha256"),
        ):
            if facts.get(key) != caddy_sha256:
                errors.append(
                    f"{label} is not the committed {expect.upper()} file (fingerprint mismatch or unreadable)"
                )
    if facts.get("inspect_errors"):
        errors.append(
            f"docker inspect failed for {sorted(facts['inspect_errors'])} (not the same as absent)"
        )
    if expect == "b1":
        for name in TELEMETRY_SERVICES:
            if name in containers:
                errors.append(f"B1 expects {name} absent, but the container exists")
        if loop_ports:
            errors.append(
                f"B1 expects no telemetry listeners, found {sorted(set(loop_ports))}"
            )
    else:
        for name, service in TELEMETRY_SERVICES.items():
            errors.extend(
                _judge_b2_container(
                    name, service, containers.get(name), facts, state_dir
                )
            )
        want = {("127.0.0.1", p) for p in TELEMETRY_LOOPBACK_PORTS}
        if set(loop_ports) != want:
            errors.append(
                f"B2 expects listeners exactly on {sorted(want)}, found {sorted(set(loop_ports))}"
            )
        peers = (facts.get("network_peers") or {}).get(TELEMETRY_NETWORK)
        want_peers = sorted(
            n for n, a in TELEMETRY_ATTACHMENTS.items() if TELEMETRY_NETWORK in a
        )
        if not isinstance(peers, list) or sorted(peers) != want_peers:
            errors.append(
                f"network {TELEMETRY_NETWORK} peers {peers!r} differ from {want_peers}"
            )
    for host, port in listen:
        if port != str(SCRUTINY_PORT):
            continue
        if host in _WILDCARD_HOSTS or not _is_tailnet_addr(host):
            errors.append(
                f"Scrutiny :{SCRUTINY_PORT} listens on {host or '*'}, not a tailnet address"
            )
    if _compose_publishes_scrutiny_port(facts):
        errors.append(
            f"a compose container publishes :{SCRUTINY_PORT}, which belongs to Scrutiny"
        )
    return errors


def _compose_publishes_scrutiny_port(facts: Mapping[str, Any]) -> bool:
    for c in (facts.get("containers") or {}).values():
        for binds in ((c or {}).get("ports") or {}).values():
            for b in binds or []:
                if str((b or {}).get("HostPort")) == str(SCRUTINY_PORT):
                    return True
    return False


def _judge_b2_container(
    name: str, service: str, c: Any, facts: Mapping[str, Any], state_dir: str
) -> list[str]:
    if not isinstance(c, Mapping):
        return [f"B2 expects {name}, but the container is absent"]
    errs: list[str] = []
    one_shot = service == "telemetry-guard"
    if one_shot:
        if c.get("status") != "exited" or c.get("exit_code") != 0:
            errs.append(
                f"{name} must have exited 0 (status {c.get('status')!r}, exit {c.get('exit_code')!r})"
            )
    elif c.get("status") != "running" or c.get("restarting"):
        errs.append(
            f"{name} must be running and not restarting (status {c.get('status')!r})"
        )
    labels = c.get("labels") or {}
    if labels.get("com.docker.compose.project") != TELEMETRY_COMPOSE_PROJECT:
        errs.append(f"{name}: compose project label is not {TELEMETRY_COMPOSE_PROJECT}")
    if labels.get("com.docker.compose.service") != service:
        errs.append(f"{name}: compose service label is not {service}")
    ref = LIVE_TELEMETRY_CONTAINERS[name]
    if c.get("image") != ref:
        errs.append(f"{name}: runs image {c.get('image')!r}, not the pinned reference")
    img = (facts.get("images") or {}).get(ref) or {}
    if not img or c.get("image_id") != img.get("id"):
        errs.append(
            f"{name}: container image id differs from the pinned reference's image"
        )
    digest = ref.rpartition("@")[2]
    if digest not in {str(d).rpartition("@")[2] for d in img.get("repo_digests") or []}:
        errs.append(f"{name}: pinned image has no repo digest {digest[:19]}...")
    if (img.get("os"), img.get("arch")) != ("linux", "amd64"):
        errs.append(
            f"{name}: image platform is {img.get('os')}/{img.get('arch')}, not linux/amd64"
        )
    if c.get("privileged"):
        errs.append(f"{name}: runs privileged")
    for m in c.get("mounts") or []:
        src, tgt = str(m.get("source") or ""), str(m.get("target") or "")
        if "docker.sock" in src or "docker.sock" in tgt:
            errs.append(f"{name}: mounts the Docker socket")
        if m.get("type") == "bind":
            if not state_dir or not (
                src == state_dir or src.startswith(state_dir.rstrip("/") + "/")
            ):
                errs.append(
                    f"{name}: bind mount source outside the hub state dir ({tgt})"
                )
            elif m.get("rw") and not (service == "lgtm" and tgt == "/data"):
                errs.append(
                    f"{name}: mount {tgt} is writable (only lgtm's /data may be)"
                )
    errs.extend(_credential_mount_errors(name, c.get("mounts"), state_dir))
    want_nets = TELEMETRY_ATTACHMENTS[name]
    nets = c.get("networks") or {}
    if one_shot:
        if c.get("network_mode") != "none" or (nets and set(nets) != {"none"}):
            errs.append(f"{name}: must run with network_mode none")
    else:
        if set(nets) != set(want_nets):
            errs.append(
                f"{name}: attached to {sorted(nets)}, expected {sorted(want_nets)}"
            )
        for net, ip in want_nets.items():
            if ip is not None and (nets.get(net) or {}).get("ip") != ip:
                errs.append(f"{name}: address on {net} is not {ip}")
    bindings: set[tuple[str, str]] = set()
    for binds in (c.get("ports") or {}).values():
        for b in binds or []:
            bindings.add(
                (
                    str((b or {}).get("HostIp") or ""),
                    str((b or {}).get("HostPort") or ""),
                )
            )
    want_bindings = (
        TELEMETRY_GATE_BINDINGS if service == "telemetry-gate" else frozenset()
    )
    if bindings != set(want_bindings):
        errs.append(
            f"{name}: published ports {sorted(bindings)} differ from {sorted(want_bindings)}"
        )
    return errs


def combine_hub_verdict(
    offline: PcHubValidationOutcome,
    live: Mapping[str, Any],
    *,
    expect: str | None = None,
    caddy_sha256: str | None = None,
) -> dict[str, Any]:
    """Combine offline invariants, the live pc probe and the Serve/Funnel parse; ok only when all pass."""
    errors = list(live.get("errors") or []) + check_tailscale_exposure(
        live.get("tailscale")
    )
    if expect is not None:
        errors += check_telemetry_mode(
            expect, live.get("telemetry"), caddy_sha256=caddy_sha256
        )
    live_ok = live.get("ok") is True and not errors
    return {
        "ok": bool(offline.ok and live_ok),
        "offline": {"ok": offline.ok, "violations": list(offline.violations)},
        "live": {"ok": live_ok, "errors": errors},
    }


def render_pc_hub_env_file(
    *,
    ts_host: str,
    state_dir: str,
    beszel_public_key: str,
    beszel_token: str,
    searxng_secret: str,
    beszel_user_email: str = "",
    caddy_port: int = 8880,
) -> str:
    """Render `.env` content for `docker/pc-hub/compose.yaml` on `pc`."""
    lines = [
        f"PC_HUB_TS_HOST={ts_host}",
        f"PC_HUB_CADDY_PORT={caddy_port}",
        f"PC_HUB_STATE_DIR={state_dir}",
        f"BESZEL_AGENT_HUB_URL=http://127.0.0.1:{DEFAULT_PORTS['beszel']}",
        f"BESZEL_PUBLIC_KEY={beszel_public_key}",
        f"BESZEL_TOKEN={beszel_token}",
        "BESZEL_DISABLE_PASSWORD_AUTH=true",
        f"BESZEL_USER_EMAIL={beszel_user_email}",
        f"SEARXNG_SECRET={searxng_secret}",
    ]
    return "\n".join(lines) + "\n"


def render_systemd_units(
    *,
    home_dir: str,
    ts_host: str,
    node_bin: str = "/usr/bin/node",
    agentsview_bin: str = "",
    qmd_bin: str = "",
    board_server_mjs: str = "",
    ollama_bin: str = "",
) -> dict[str, str]:
    """Render user-level systemd unit definitions for pc Hub services."""
    av_exec = agentsview_bin or f"{home_dir}/.local/bin/agentsview"
    ollama_exec = ollama_bin or f"{home_dir}/.local/share/mise/shims/ollama"
    ollama_port = DEFAULT_PORTS["ollama"]
    qmd_exec = qmd_bin or f"{home_dir}/.local/bin/qmd"
    board_mjs = board_server_mjs or f"{home_dir}/.local/state/pc-hub/board/server.mjs"
    board_port = DEFAULT_PORTS["vercel_board"]
    av_port = DEFAULT_PORTS["agentsview_hub"]
    qmd_port = DEFAULT_PORTS["qmd"]
    service_path = f"{home_dir}/.local/share/mise/shims:{home_dir}/.local/bin:/usr/local/bin:/usr/bin:/bin"

    board_unit = "\n".join(
        [
            "[Unit]",
            "Description=dotfiles-v2 @vercel/board hub server",
            "After=network-online.target",
            "",
            "[Service]",
            "Type=simple",
            f"Environment=PATH={service_path}",
            f"Environment=BOARD_PORT={board_port}",
            f"Environment=BOARD_DIR={home_dir}/.local/state/vercel-board",
            f"Environment=BOARD_TOKEN_FILE={home_dir}/.config/board/agent-token",
            f"Environment=BOARD_TAILSCALE_HOST={ts_host}",
            f"Environment=MISE_DATA_DIR={home_dir}/.local/share/mise",
            f"Environment=BOARD_VB_BIN={home_dir}/.local/share/pc-hub/board/node_modules/.bin/vb",
            f"ExecStart={node_bin} {board_mjs}",
            "Restart=on-failure",
            "RestartSec=5",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )

    agentsview_unit = "\n".join(
        [
            "[Unit]",
            "Description=dotfiles-v2 AgentsView central session server",
            "After=network-online.target",
            "",
            "[Service]",
            "Type=simple",
            f"Environment=PATH={service_path}",
            f"Environment=AGENTSVIEW_DATA_DIR={home_dir}/.agentsview",
            "Environment=AGENTSVIEW_DISABLE_UPDATE_CHECK=1",
            "Environment=AGENTSVIEW_TELEMETRY_ENABLED=0",
            f"ExecStart={av_exec} serve --host 127.0.0.1 --port {av_port} --base-path /agentsview --public-url https://{ts_host} --require-auth --no-browser --no-update-check",
            "Restart=on-failure",
            "RestartSec=5",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )

    qmd_unit = "\n".join(
        [
            "[Unit]",
            f"Description=dotfiles-v2 @tobilu/qmd v{QMD_VERSION} HTTP server",
            "After=network-online.target",
            "",
            "[Service]",
            "Type=simple",
            f"Environment=PATH={service_path}",
            f"Environment=QMD_ALLOWED_ORIGINS=https://{ts_host}",
            f"Environment=QMD_ALLOWED_HOSTS=127.0.0.1:{qmd_port},localhost:{qmd_port},{ts_host}",
            f"ExecStart={qmd_exec} mcp --http --host 127.0.0.1 --port {qmd_port}",
            "Restart=on-failure",
            "RestartSec=5",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )

    # Loopback-only embeddings server for AgentsView semantic search; cloud features off.
    ollama_unit = "\n".join(
        [
            "[Unit]",
            f"Description=dotfiles-v2 Ollama v{OLLAMA_VERSION} local embeddings server",
            "After=network-online.target",
            "",
            "[Service]",
            "Type=simple",
            f"Environment=PATH={service_path}",
            f"Environment=OLLAMA_HOST=127.0.0.1:{ollama_port}",
            f"Environment=OLLAMA_MODELS={home_dir}/.local/share/pc-hub/ollama/models",
            "Environment=OLLAMA_NO_CLOUD=1",
            f"ExecStart={ollama_exec} serve",
            "Restart=on-failure",
            "RestartSec=5",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )

    return {
        "dev.mise.vercel-board.service": board_unit,
        "dev.mise.agentsview-hub.service": agentsview_unit,
        "dev.mise.qmd-hub.service": qmd_unit,
        "dev.mise.ollama-hub.service": ollama_unit,
    }


def render_beszel_agent_env(
    *,
    hub_url: str,
    public_key: str,
    token_file: str,
    listen: str = "127.0.0.1:45876",
    mac_host_mode: bool = True,
    vm_socks_proxy: str = "",
) -> str:
    """Render the 0600 env file the declared `dev.mise.beszel-agent` LaunchAgent sources.

    The agent itself is declared in config.macos.toml; this file carries the per-machine values
    (the hub URL names pc's tailnet host, so it must stay out of tracked config).
    """
    env: dict[str, str] = {
        "LISTEN": listen,
        "HUB_URL": hub_url,
        "KEY": public_key,
        "TOKEN_FILE": token_file,
    }
    if mac_host_mode:
        env["GPU_COLLECTOR"] = "macmon"
        env["DOCKER_HOST"] = f"tcp://127.0.0.1:{DEFAULT_PORTS['docker_socket_proxy']}"
    if vm_socks_proxy:
        env["ALL_PROXY"] = vm_socks_proxy
        env["all_proxy"] = vm_socks_proxy
    return "".join(f"{key}={shlex.quote(value)}\n" for key, value in env.items())


def render_agentsview_env_sh(*, server_url: str, token_file: str) -> str:
    """Render shell exports routing `agentsview` CLI and skills to the pc Hub."""
    q_url = shlex.quote(server_url)
    q_tok = shlex.quote(token_file)
    return "\n".join(
        [
            "# shellcheck shell=sh",
            f"export AGENTSVIEW_SERVER={q_url}",
            f"export AGENTSVIEW_SERVER_TOKEN_FILE={q_tok}",
            f"export AGENTSVIEW_SKILLS_SERVER={q_url}",
            f"export AGENTSVIEW_SKILLS_SERVER_TOKEN_FILE={q_tok}",
            "export AGENTSVIEW_NO_DAEMON=1",
            "",
        ]
    )


def offload_agentsview_local(
    *,
    home_dir: Path,
    server_url: str,
    token_value: str | None = None,
    apply: bool = False,
    refresh_skills: bool = True,
    bootstrap_skills_task: Path | None = None,
) -> AgentsViewOffloadOutcome:
    """Configure remote `pc` agentsview routing and disable heavy Mac native LaunchAgent."""
    cfg_dir = home_dir / ".config" / "agentsview"
    token_path = cfg_dir / "server-token"
    env_path = cfg_dir / "env.sh"
    plist_path = (
        home_dir
        / "Library"
        / "LaunchAgents"
        / "dev.mise.com.raymanaloto.agentsview-native.plist"
    )
    backup_dir = home_dir / ".local" / "state" / "dotfiles-v2" / "backups"

    errors: list[PcHubErrorEntry] = []
    returns: list[PcHubReturnEntry] = []
    launchagent_disabled = not plist_path.exists()
    skills_refreshed = False

    if apply:
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_dir.chmod(0o700)
        if token_value is not None:
            tmp_tok = cfg_dir / f".server-token.tmp.{os.getpid()}"
            tmp_tok.write_text(token_value.strip() + "\n", encoding="utf-8")
            tmp_tok.chmod(0o600)
            tmp_tok.replace(token_path)

        env_tmp = cfg_dir / f".env.sh.tmp.{os.getpid()}"
        env_tmp.write_text(
            render_agentsview_env_sh(server_url=server_url, token_file=str(token_path)),
            encoding="utf-8",
        )
        env_tmp.chmod(0o600)
        env_tmp.replace(env_path)

        if plist_path.exists() or plist_path.is_symlink():
            if shutil.which("launchctl"):
                uid = os.getuid()
                subprocess.run(
                    [
                        "launchctl",
                        "bootout",
                        f"gui/{uid}/dev.mise.com.raymanaloto.agentsview-native",
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    check=False,
                )
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_path = backup_dir / f"{plist_path.name}.bak"
            shutil.move(str(plist_path), str(backup_path))
            launchagent_disabled = True
            LOGGER.info(
                "agentsview_launchagent_offloaded",
                plist=str(plist_path),
                backup=str(backup_path),
            )

        if shutil.which("agentsview"):
            subprocess.run(
                ["agentsview", "daemon", "stop"],
                env={**os.environ, "HOME": str(home_dir), "AGENTSVIEW_NO_DAEMON": "1"},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
            )

        if (
            refresh_skills
            and bootstrap_skills_task is not None
            and bootstrap_skills_task.is_file()
        ):
            skill_env = {
                **os.environ,
                "HOME": str(home_dir),
                "AGENTSVIEW_SKILLS_SERVER": server_url,
                "AGENTSVIEW_SKILLS_SERVER_TOKEN_FILE": str(token_path),
            }
            proc = subprocess.run(
                ["bash", str(bootstrap_skills_task)],
                env=skill_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0:
                skills_refreshed = True
            else:
                errors.append(
                    PcHubErrorEntry(
                        code=PcHubErrorCode.ERR_VALIDATION_FAILED,
                        message="bootstrap:skills failed after agentsview offload",
                        detail={"rc": proc.returncode, "stderr": proc.stderr[-400:]},
                    )
                )
        returns.append(
            PcHubReturnEntry(
                code=PcHubReturnCode.RET_OK
                if not errors
                else PcHubReturnCode.RET_PARTIAL,
                message="agentsview client routing updated and native Mac daemon disabled",
            )
        )
    else:
        returns.append(
            PcHubReturnEntry(
                code=PcHubReturnCode.RET_DRY_RUN,
                message="dry-run preview; pass --apply to write env.sh and disable Mac LaunchAgent",
                detail={"plist_exists": plist_path.exists(), "env_path": str(env_path)},
            )
        )

    ts, ns = now_ns_pair()
    return AgentsViewOffloadOutcome(
        ok=not errors,
        dry_run=not apply,
        server_url=server_url,
        launchagent_disabled=launchagent_disabled,
        skills_refreshed=skills_refreshed,
        timestamp=ts,
        timestamp_unix_ns=ns,
        errors=errors,
        returns=returns,
    )
