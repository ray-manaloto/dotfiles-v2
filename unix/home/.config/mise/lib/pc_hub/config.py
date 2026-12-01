"""Pure validation, rendering, and agentsview offload helpers for the pc Hub stack."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tomllib
from collections.abc import Mapping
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

LOGGER = get_logger("pc_hub")

BESZEL_VERSION = "0.21.2"
QMD_VERSION = "2.9.0"
OLLAMA_VERSION = "0.40.18"
CODEBASE_MEMORY_MCP_VERSION = "0.12.1"
CODEBASE_MEMORY_MCP_LINUX_AMD64_SHA256 = (
    "8c3d0341064301e78ecc84cf7348d4e2c6562a0f57448243ea560aaa34de36c1"
)

OCCUPIED_PC_PORTS = frozenset({3142, 8080, 8081, 44589})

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
        "retention_enabled: true",
        "retention_period: 720h",
        "delete_request_store: filesystem",
    ),
    "lgtm/tempo-config.yaml": ("block_retention: 720h",),
    "lgtm/grafana-dashboards.yaml": (
        "path: /otel-lgtm/dashboards-ai-harness",
        "allowUiUpdates: false",
    ),
}
OTELCOL_IMAGE = "otel/opentelemetry-collector-contrib:0.166.0@sha256:3e18fe04181de50bdd72e23ad4a4d6214b54351e63d496f1c58127cc4541ad7f"
OTELCOL_LINUX_AMD64_DIGEST = (
    "sha256:3a457b435f530121ad979771bc23d11f7ddd2cc7be219d27db0e6c3751750118"
)
LGTM_IMAGE = "grafana/otel-lgtm:0.41.2@sha256:79dbbe04d810bfe93fd0310610a1643ba4ed420e7432143a810e71e9cba2541e"
LGTM_LINUX_AMD64_DIGEST = (
    "sha256:017e2445d557820ab808c8e4f341968bf3bca0c4831e354f9f650d283b9b1c41"
)
TELEMETRY_ALLOWLIST: dict[str, dict[str, Any]] = {
    "otelcol": {
        "image": OTELCOL_IMAGE,
        "ports": ("127.0.0.1:14318:4318",),
        "networks": ("telemetry", "telemetry-ingress"),
        "volumes": ("./otelcol/config.yaml:/etc/otelcol/config.yaml:ro",),
        "command": "[--config=/etc/otelcol/config.yaml]",
    },
    "lgtm": {
        "image": LGTM_IMAGE,
        "ports": ("127.0.0.1:13000:3000",),
        "networks": ("telemetry", "telemetry-ui"),
        "volumes": (
            "${PC_HUB_STATE_DIR:-./state}/lgtm_data:/data",
            "./lgtm/dashboards:/otel-lgtm/dashboards-ai-harness:ro",
            "./lgtm/grafana-dashboards.yaml:/otel-lgtm/grafana/conf/provisioning/dashboards/grafana-dashboards.yaml:ro",
            "./lgtm/loki-config.yaml:/otel-lgtm/loki-config.yaml:ro",
            "./lgtm/tempo-config.yaml:/otel-lgtm/tempo-config.yaml:ro",
        ),
        "command": None,
    },
}
# Grafana settings that must hold for the lgtm service (anonymous Admin is the image default).
LGTM_REQUIRED_ENV = (
    "GF_AUTH_ANONYMOUS_ENABLED: 'false'",
    "GF_SECURITY_ADMIN_PASSWORD: ${PC_HUB_GRAFANA_ADMIN_PASSWORD:-}",
    "GF_PLUGINS_PREINSTALL_DISABLED: 'true'",
    "GF_ANALYTICS_REPORTING_ENABLED: 'false'",
    "--storage.tsdb.retention.time=30d",
)
# sha256 of the reviewed docker/pc-hub/otelcol/config.yaml (allowlist tuple: config fingerprint).
OTELCOL_CONFIG_SHA256 = (
    "508eb812944caf20403d6b4b45830df4547fe1ecf9fea7776fb7c981c89550a0"
)
# lgtm refuses to start (exit 64) without a >= 32 character Grafana admin password, then runs the
# image entrypoint unchanged.
LGTM_ENTRYPOINT = (
    "/bin/bash",
    "-c",
    'if (( $${#GF_SECURITY_ADMIN_PASSWORD} < 32 )); then echo "lgtm refusing to start without a '
    'minted Grafana admin password" >&2; exit 64; fi; exec /otel-lgtm/entrypoint.sh',
)
OTELCOL_ALLOWED_EXPORTERS = frozenset({"otlp_http/lgtm"})
OTELCOL_REQUIRED_TOKENS = (
    "authenticator: bearertokenauth/ingest",
    "token: ${env:PC_HUB_OTEL_INGEST_TOKEN}",
    "summary: silent",
    "error_mode: propagate",
    "- 'Len(span.links) > 0'",
    "context: exemplar",
    "allow_all_keys: true",
    "endpoint: http://lgtm:4318",
    "max_request_body_size: 5242880",
)
OTELCOL_FORBIDDEN_TOKENS = ("grpc:", "debug", "fileexporter", "file/", "hmac_key")
# Reviewed pc-hub Compose service set: B1 services plus the two profile-gated B2 services. Any other
# service (OTel or not) fails, so the zero-OTel invariant is an allowlist, not a marker denylist.
PC_HUB_SERVICES = frozenset(
    {"caddy", "beszel", "docker-socket-proxy", "beszel-agent", "valkey", "searxng"}
) | frozenset({"otelcol", "lgtm"})
# sha256 of each reviewed telemetry service block and Caddy route block, normalised by
# `_normalized_block` (comments and blank lines dropped, trailing space stripped). Any change to
# keys, values, duplicates or hardening fails until reviewed and the constant is updated.
TELEMETRY_SERVICE_SHA256 = {
    "otelcol": "845f3134012a1a57808a089a806e31f815ba89b0c2d169989a415d2a601aaaff",
    "lgtm": "50202f3234a59401609f6852ee5f65f8c7255a4d289e9af6e21d8689e194bf86",
}
CADDY_TELEMETRY_BLOCK_SHA256 = {
    "handle /otel/* {": "8ccb997cc450479249ed470f11b5ee4a17b7ce28b22830d9a28af25532c571d8",
    "handle /grafana* {": "9b2dfee5769b5ab94ff2b5254ef2cb0e8a5c5539bbcde4750f61cfa345cf8d75",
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
        for forbidden_key in ("network_mode", "privileged", "entrypoint", "env_file"):
            if forbidden_key == "entrypoint" and name == "lgtm":
                if _block_list(block, "entrypoint") != list(LGTM_ENTRYPOINT):
                    violations.append(
                        f"{rel}: telemetry service `lgtm` entrypoint must be the reviewed password guard"
                    )
                continue
            if re.search(rf"^    {forbidden_key}:", block, re.MULTILINE):
                violations.append(
                    f"{rel}: telemetry service `{name}` must not set `{forbidden_key}`"
                )
        if _block_scalar(block, "platform") != TELEMETRY_PLATFORM:
            violations.append(
                f"{rel}: telemetry service `{name}` must pin `platform: {TELEMETRY_PLATFORM}`"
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
    reused = sorted({d for d in digests if digests.count(d) > 1})
    if reused:
        violations.append(f"{rel}: image digest reused across services: {reused}")
    for name in TELEMETRY_ALLOWLIST:
        if name not in services:
            violations.append(
                f"{rel}: telemetry service `{name}` missing (B2 needs both allowlisted services)"
            )
    if not re.search(
        r"^  telemetry:\s*\n    driver: bridge\s*\n    internal: true\s*$",
        text,
        re.MULTILINE,
    ):
        violations.append(
            f"{rel}: network `telemetry` must be an internal bridge (no egress for the backend)"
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
    token: ${{env:PC_HUB_OTEL_INGEST_TOKEN}}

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
  extensions: [bearertokenauth/ingest]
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
        "reverse_proxy 127.0.0.1:13000",
    ):
        if required_token not in text:
            violations.append(
                f"{rel}: missing required Caddy directive `{required_token}`"
            )
    for upstream in ("127.0.0.1:14318", "127.0.0.1:13000"):
        # Only the pinned blocks may route to the collector or Grafana.
        if active_text.count(upstream) != 1:
            violations.append(
                f"{rel}: telemetry upstream `{upstream}` must appear exactly once (in its pinned block)"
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
    checked = [
        p.relative_to(repo_root).as_posix()
        for p in (pc_compose, caddyfile, searxng_cfg, mac_compose, otelcol_cfg)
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
    violations.extend(_check_caddyfile(caddyfile, repo_root))
    violations.extend(_check_searxng_settings(searxng_cfg, repo_root))
    violations.extend(
        _check_compose_file(mac_compose, repo_root, require_beszel_hub=False)
    )

    # Ensure global [tools] never adds non-registry beszel, macmon, or OTel collectors.
    global_cfg = repo_root / "unix" / "home" / ".config" / "mise" / "config.toml"
    if global_cfg.is_file():
        cfg_data = tomllib.loads(global_cfg.read_text(encoding="utf-8"))
        tools_tbl = cfg_data.get("tools") if isinstance(cfg_data, dict) else None
        if isinstance(tools_tbl, dict):
            forbidden_tools = {
                "beszel",
                "beszel-agent",
                "macmon",
                "alloy",
                "otelcol",
                "grafana",
            }
            found = sorted(set(str(k) for k in tools_tbl) & forbidden_tools)
            if found:
                violations.append(
                    f"unix/home/.config/mise/config.toml: forbidden tools in [tools]: {', '.join(found)}"
                )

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


# Files hub:up stages from docker/pc-hub to ~/.local/state/pc-hub/stack on pc (relative paths).
PC_HUB_STACK_FILES = (
    "compose.yaml",
    "Caddyfile",
    "searxng/settings.yml",
    "otelcol/config.yaml",
    "lgtm/loki-config.yaml",
    "lgtm/tempo-config.yaml",
    "lgtm/grafana-dashboards.yaml",
    "lgtm/dashboards",
)
# Running containers hub:doctor accepts despite OTel markers: exact name -> exact pinned image reference.
LIVE_TELEMETRY_CONTAINERS = {
    "pc-hub-otelcol": OTELCOL_IMAGE,
    "pc-hub-lgtm": LGTM_IMAGE,
}


def missing_stack_files(repo_root: Path) -> list[str]:
    """Return PC_HUB_STACK_FILES entries absent under docker/pc-hub (packaging must resolve all)."""
    base = repo_root / "docker" / "pc-hub"
    return [rel for rel in PC_HUB_STACK_FILES if not (base / rel).exists()]


def combine_hub_verdict(
    offline: PcHubValidationOutcome, live: Mapping[str, Any]
) -> dict[str, Any]:
    """Combine offline invariants and the live pc probe; ok only when both pass."""
    live_ok = live.get("ok") is True
    return {
        "ok": bool(offline.ok and live_ok),
        "offline": {"ok": offline.ok, "violations": list(offline.violations)},
        "live": {"ok": live_ok, "errors": list(live.get("errors") or [])},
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
    ollama_exec = ollama_bin or f"{home_dir}/.local/bin/ollama"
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
