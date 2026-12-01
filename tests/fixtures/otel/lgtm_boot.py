"""Boot the committed pc-hub telemetry stack with real Compose and probe its trust boundaries (#285 wave 1b).

Copies docker/pc-hub to a temp directory (host ports randomised, the amd64 pin dropped so the images run
at the host's native platform), writes synthetic secrets as 0400 files, and runs
`docker compose --profile telemetry up` exactly as a direct operator would. One JSON report is printed;
exit 0 only when every check passes.

Credentials (D7):
- no secret value appears in `docker inspect` of any container;
- a missing, short, default or reused secret file makes a direct `compose up` fail closed;
- anonymous and admin/admin Grafana logins are refused, the admin and read-only viewer logins work, and
  the viewer cannot write;
- a rotated password reaches an existing Grafana database after a restart.

Private backends and perimeter:
- inside lgtm every non-loopback listener is Grafana (3000) or the one OTLP hop, bound to lgtm's internal
  network address; Loki, Tempo, Prometheus, Pyroscope and the collector health check are loopback only;
- lgtm and the front collector sit only on internal networks and cannot reach the internet;
- a sibling container on another network and a host-network container cannot reach any backend port, and
  a sibling cannot reach the hop.

Behaviour (wave 1a, kept): the stack reaches ready, the git-provisioned dashboard is present, retention is
Prometheus 30d/8GB, Loki 720h and Tempo 720h, and delta 2 + 3 pushed through the gate and the committed
front collector reads 5 in Prometheus, before and after a restart.

Needs PyYAML (through replay) and a Docker daemon with Compose v2. Synthetic secrets are generated per run.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import replay

STACK = Path(
    os.environ.get("PC_HUB_BOUNDARY_STACK") or replay.REPO_ROOT / "docker" / "pc-hub"
)
BACKEND_PORTS = (3100, 3200, 4040, 4317, 9090, 13133, 9096, 4418, 4417)
VIEWER = "pc-hub-viewer"
NAMES = ("otel_ingest_token", "grafana_admin_password", "grafana_viewer_password")


def http(
    url: str,
    *,
    auth: tuple[str, str] | None = None,
    method: str = "GET",
    data: bytes | None = None,
) -> tuple[int, str]:
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if auth:
        req.add_header(
            "Authorization",
            "Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode(),
        )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, ConnectionError, OSError) as exc:
        return 0, str(exc)


def wait_lgtm(name: str, timeout: float = 300) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if (
            replay.docker(
                "exec", name, "/otel-lgtm/docker/healthcheck.sh", check=False
            ).returncode
            == 0
        ):
            return True
        if (
            replay.docker(
                "inspect", "-f", "{{.State.Running}}", name, check=False
            ).stdout.strip()
            != "true"
        ):
            return False
        time.sleep(2)
    return False


def exec_curl(container: str, url: str) -> str:
    return replay.docker("exec", container, "curl", "-fsS", url, check=False).stdout


def prom_value(lgtm: str, metric_prefix: str) -> float | None:
    query = urllib.parse.quote(f'{{__name__=~"{metric_prefix}.*"}}')
    body = exec_curl(lgtm, f"http://127.0.0.1:9090/api/v1/query?query={query}")
    if not body.startswith("{"):
        return None
    result = json.loads(body)["data"]["result"]
    return max((float(r["value"][1]) for r in result), default=None)


def compose(project: str, stack: Path, env: dict[str, str], *args: str):
    return subprocess.run(
        [
            "docker",
            "compose",
            "-p",
            project,
            "-f",
            str(stack / "compose.yaml"),
            "--profile",
            "telemetry",
            *args,
        ],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
    )


def prepare_stack(work: Path) -> Path:
    stack = work / "stack"
    shutil.copytree(STACK, stack)
    text = (stack / "compose.yaml").read_text(encoding="utf-8")
    text = re.sub(r"127\.0\.0\.1:\d+:(\d+)", r"127.0.0.1::\1", text)
    text = re.sub(r"^\s*platform: .*\n", "", text, flags=re.MULTILINE)
    (stack / "compose.yaml").write_text(text, encoding="utf-8")
    return stack


def write_secrets(directory: Path, values: dict[str, str]) -> None:
    directory.mkdir(mode=0o700, exist_ok=True)
    for name, value in values.items():
        path = directory / name
        if path.exists():
            path.chmod(
                0o600
            )  # rewrite in place: a bind-mounted file keeps its inode, as hub:up does
        path.write_text(value, encoding="utf-8")
        path.chmod(0o400)


def clear_dir(directory: Path) -> None:
    for entry in directory.iterdir():
        entry.unlink() if entry.is_file() or entry.is_symlink() else shutil.rmtree(
            entry
        )


def running_services(project: str) -> list[str]:
    return replay.docker(
        "ps",
        "--filter",
        f"label=com.docker.compose.project={project}",
        "--filter",
        "status=running",
        "--format",
        '{{.Label "com.docker.compose.service"}}',
        check=False,
    ).stdout.split()


def container_of(project: str, service: str) -> str:
    return replay.docker(
        "ps",
        "-aq",
        "--filter",
        f"label=com.docker.compose.project={project}",
        "--filter",
        f"label=com.docker.compose.service={service}",
        check=False,
    ).stdout.strip()


def networks_of(container: str) -> dict[str, str]:
    raw = replay.docker(
        "inspect", "-f", "{{json .NetworkSettings.Networks}}", container, check=False
    ).stdout
    try:
        return {
            net: info.get("IPAddress", "")
            for net, info in json.loads(raw).items()
            if info.get("IPAddress")
        }
    except ValueError:
        return {}


def listeners(container: str) -> list[tuple[str, int]]:
    """LISTEN sockets from /proc/net/tcp{,6} as (address, port)."""
    out = replay.docker(
        "exec", container, "cat", "/proc/net/tcp", "/proc/net/tcp6", check=False
    ).stdout
    found = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[3] != "0A" or ":" not in parts[1]:
            continue
        addr_hex, port_hex = parts[1].split(":")
        port = int(port_hex, 16)
        if len(addr_hex) == 8:
            addr = ".".join(str(b) for b in bytes.fromhex(addr_hex)[::-1])
        elif set(addr_hex) == {"0"}:
            addr = "::"
        elif addr_hex == "0" * 31 + "1" or (
            addr_hex.endswith("0100007F")
            and addr_hex.startswith("0000000000000000FFFF0000")
        ):
            addr = "::1" if addr_hex == "0" * 31 + "1" else "127.0.0.1"
        else:
            addr = "ipv6:" + addr_hex
        found.add((addr, port))
    return sorted(found)


def is_loopback(addr: str) -> bool:
    return addr.startswith("127.") or addr == "::1"


def curl_from(network: str, image: str, url: str) -> int:
    result = replay.docker(
        "run",
        "--rm",
        "--network",
        network,
        "--entrypoint",
        "curl",
        image,
        "-s",
        "-m",
        "4",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        url,
        check=False,
    )
    code = result.stdout.strip()
    return int(code) if code.isdigit() else 0


def host_port(project: str, stack: Path, env: dict[str, str], port: int) -> int | None:
    res = compose(project, stack, env, "port", "telemetry-gate", str(port))
    match = re.search(r":(\d+)\s*$", res.stdout.strip())
    return int(match.group(1)) if res.returncode == 0 and match else None


def fresh_values() -> dict[str, str]:
    return {name: secrets.token_hex(32) for name in NAMES}


def run() -> dict:
    project = f"pchubb{os.getpid()}"
    work = Path(tempfile.mkdtemp(prefix="pchub-boundary-"))
    stack = prepare_stack(work)
    state = work / "state"
    (state / "lgtm_data").mkdir(parents=True)
    secret_dir = work / "secrets"
    values = fresh_values()
    env = {
        "PC_HUB_STATE_DIR": str(state),
        "PC_HUB_SECRETS_DIR": str(secret_dir),
        "PC_HUB_UID": str(os.getuid()),
        "PC_HUB_GID": str(os.getgid()),
    }
    checks: dict[str, bool] = {}
    report: dict = {"project": project, "checks": checks}
    image = ""
    try:
        cfg = compose(project, stack, env, "config", "--format", "json")
        services = json.loads(cfg.stdout)["services"]
        image = services["lgtm"]["image"]
        report["services"] = sorted(services)

        # Direct `compose up` must fail closed on each bad secret file; nothing may stay running.
        def fails_closed(label: str, mutated: dict[str, str] | None) -> None:
            clear_dir(secret_dir) if secret_dir.exists() else None
            if mutated is not None:
                write_secrets(secret_dir, mutated)
            res = compose(project, stack, env, "up", "-d")
            time.sleep(2)
            live = running_services(project)
            checks[label] = res.returncode != 0 and not (
                {"lgtm", "otelcol", "telemetry-gate"} & set(live)
            )
            compose(project, stack, env, "down", "-v", "--remove-orphans")

        fails_closed("missing_secrets_fail_closed", None)
        fails_closed(
            "short_admin_password_fails_closed",
            {**values, "grafana_admin_password": "sh" + "ort"},
        )
        fails_closed(
            "default_admin_password_fails_closed",
            {**values, "grafana_admin_password": "admin" + "x" * 40},
        )
        fails_closed(
            "empty_ingest_token_fails_closed", {**values, "otel_ingest_token": ""}
        )
        fails_closed(
            "reused_secret_fails_closed",
            {**values, "grafana_viewer_password": values["grafana_admin_password"]},
        )

        clear_dir(secret_dir)
        write_secrets(secret_dir, values)
        up = compose(project, stack, env, "up", "-d")
        report["up_rc"] = up.returncode
        lgtm = container_of(project, "lgtm")
        otelcol = container_of(project, "otelcol")
        checks["lgtm_ready"] = bool(lgtm) and wait_lgtm(lgtm)
        if not checks["lgtm_ready"]:
            report["ok"] = False
            report["up_stderr"] = up.stderr[-1500:]
            return report
        all_ids = replay.docker(
            "ps",
            "-aq",
            "--filter",
            f"label=com.docker.compose.project={project}",
            check=False,
        ).stdout.split()

        inspect_all = replay.docker("inspect", *all_ids, check=False).stdout
        checks["no_secret_in_docker_inspect"] = not any(
            v in inspect_all for v in values.values()
        )

        grafana = host_port(project, stack, env, 3000)
        otlp = host_port(project, stack, env, 4318)
        assert otlp is not None and grafana is not None, "gate ports were not published"
        report["gate_ports"] = {"grafana": grafana, "otlp": otlp}
        base = f"http://127.0.0.1:{grafana}/grafana"
        admin = ("admin", values["grafana_admin_password"])
        viewer = (VIEWER, values["grafana_viewer_password"])

        checks["grafana_anonymous_refused"] = http(f"{base}/api/search")[0] == 401
        checks["grafana_default_admin_refused"] = (
            http(f"{base}/api/search", auth=("admin", "admin"))[0] == 401
        )
        code, body = http(f"{base}/api/dashboards/uid/ai-harness-usage", auth=admin)
        checks["admin_login_and_dashboard"] = code == 200 and "AI harness usage" in body
        deadline = time.time() + 120
        viewer_code = 0
        while time.time() < deadline:
            viewer_code = http(f"{base}/api/search", auth=viewer)[0]
            if viewer_code == 200:
                break
            time.sleep(3)
        checks["viewer_login"] = viewer_code == 200
        write_code = http(
            f"{base}/api/folders", auth=viewer, method="POST", data=b'{"title":"probe"}'
        )[0]
        checks["viewer_cannot_write"] = write_code == 403

        flags = exec_curl(lgtm, "http://127.0.0.1:9090/api/v1/status/flags")
        flag_data = json.loads(flags).get("data", {}) if flags.startswith("{") else {}
        checks["prometheus_retention_30d_8gb"] = flag_data.get(
            "storage.tsdb.retention.time"
        ) == "30d" and flag_data.get("storage.tsdb.retention.size") in ("8GB", "8GiB")
        loki_cfg = exec_curl(lgtm, "http://127.0.0.1:3100/config")
        checks["loki_retention_720h"] = (
            "retention_period: 30d" in loki_cfg or "retention_period: 720h" in loki_cfg
        ) and "retention_enabled: true" in loki_cfg
        tempo_cfg = exec_curl(lgtm, "http://127.0.0.1:3200/status/config") + exec_curl(
            lgtm, "http://127.0.0.1:3200/status/overrides"
        )
        checks["tempo_block_retention_720h"] = bool(
            re.search(r"block_retention: (720h|30d|720h0m0s)", tempo_cfg)
        )

        nets = networks_of(lgtm)
        hop_ip = next(
            (ip for net, ip in nets.items() if net.endswith("_telemetry")), ""
        )
        report["lgtm_networks"] = sorted(nets)
        wide = [(a, p) for a, p in listeners(lgtm) if not is_loopback(a)]
        report["non_loopback_listeners"] = [f"{a}:{p}" for a, p in wide]
        checks["only_grafana_and_hop_leave_loopback"] = (
            bool(hop_ip)
            and any(a == hop_ip and p == 4318 for a, p in wide)
            and all(p == 3000 or (a == hop_ip and p == 4318) for a, p in wide)
        )
        checks["backends_listen_on_loopback"] = {
            (p) for a, p in listeners(lgtm) if is_loopback(a)
        } >= {3100, 3200, 4040, 9090, 13133}

        egress = replay.docker(
            "exec",
            lgtm,
            "curl",
            "-sS",
            "-m",
            "4",
            "-o",
            "/dev/null",
            "https://1.1.1.1",
            check=False,
        )
        checks["lgtm_has_no_egress"] = egress.returncode != 0
        col_nets = networks_of(otelcol) if otelcol else {}
        report["otelcol_networks"] = sorted(col_nets)
        internal = lambda n: (  # noqa: E731
            replay.docker(
                "network", "inspect", "-f", "{{.Internal}}", n, check=False
            ).stdout.strip()
            == "true"
        )
        checks["telemetry_services_only_on_internal_networks"] = (
            bool(col_nets)
            and all(internal(n) for n in col_nets)
            and all(internal(n) for n in nets)
        )

        other = f"{project}_other"
        replay.docker("network", "create", other, check=False)
        reached, hop_from_host = [], []
        for zone, network in (("sibling", other), ("host", "host")):
            for ip in nets.values():
                for p in (*BACKEND_PORTS, 4318):
                    code = curl_from(network, image, f"http://{ip}:{p}/")
                    if p == 4318 and zone == "host":
                        hop_from_host.append(f"{ip}:{p}={code}")
                    elif code != 0:
                        reached.append(f"{zone}:{ip}:{p}={code}")
        replay.docker("network", "rm", other, check=False)
        report["reachable_backends"] = reached
        report["hop_reachable_from_host"] = hop_from_host
        checks["backends_unreachable_from_siblings_and_host"] = not reached

        # Behaviour: delta 2 + 3 pushed through the gate and the committed collector reads 5.
        token = values["otel_ingest_token"]
        replay.wait_ready(otlp, token)
        sx = replay.surfaces("l")
        now = time.time_ns()
        for start, end, value in (
            (now - 2_000_000_000, now, 2),
            (now, now + 1_000_000_000, 3),
        ):
            payload = replay.metrics_payload(sx, "l", end, start, value, first=False)
            replay.post(otlp, "/v1/metrics", json.dumps(payload).encode(), token=token)
        value = None
        deadline = time.time() + 120
        while time.time() < deadline:
            value = prom_value(lgtm, "replay_delta_l")
            if value == 5:
                break
            time.sleep(3)
        report["prometheus_value"] = value
        checks["prometheus_delta_2_plus_3_is_5"] = value == 5
        checks["unauthenticated_push_refused"] = (
            replay.post(otlp, "/v1/metrics", b"{}", token=None) == 401
        )

        compose(project, stack, env, "restart", "lgtm")
        checks["lgtm_ready_after_restart"] = wait_lgtm(lgtm)
        value_after = None
        deadline = time.time() + 120
        while time.time() < deadline:
            value_after = prom_value(lgtm, "replay_delta_l")
            if value_after is not None:
                break
            time.sleep(3)
        report["prometheus_value_after_restart"] = value_after
        checks["prometheus_value_survives_restart"] = value_after == 5

        # An existing database takes the rotated passwords on the next start.
        rotated = fresh_values()
        write_secrets(secret_dir, {**values, **{k: rotated[k] for k in NAMES[1:]}})
        compose(project, stack, env, "restart", "lgtm")
        checks["lgtm_ready_after_rotation"] = wait_lgtm(lgtm)
        grafana = host_port(project, stack, env, 3000)
        base = f"http://127.0.0.1:{grafana}/grafana"
        checks["rotated_admin_password_works"] = (
            http(
                f"{base}/api/search", auth=("admin", rotated["grafana_admin_password"])
            )[0]
            == 200
        )
        checks["old_admin_password_refused"] = (
            http(f"{base}/api/search", auth=admin)[0] == 401
        )
        deadline = time.time() + 120
        code = 0
        while time.time() < deadline:
            code = http(
                f"{base}/api/search", auth=(VIEWER, rotated["grafana_viewer_password"])
            )[0]
            if code == 200:
                break
            time.sleep(3)
        checks["rotated_viewer_password_works"] = code == 200
        checks["old_viewer_password_refused"] = (
            http(f"{base}/api/search", auth=viewer)[0] == 401
        )
        report["ok"] = all(checks.values())
        return report
    finally:
        if not report.get("ok"):
            for service in ("lgtm", "otelcol", "telemetry-gate", "telemetry-guard"):
                cid = container_of(project, service)
                if cid:
                    logs = replay.docker("logs", "--tail", "25", cid, check=False)
                    report.setdefault("log_tails", {})[service] = (
                        logs.stdout + logs.stderr
                    )[-1200:]
        compose(project, stack, env, "down", "-v", "--remove-orphans")
        # lgtm writes as root inside the container; clean with a throwaway container, then the tree.
        replay.docker(
            "run",
            "--rm",
            "-v",
            f"{state}:/s",
            "--entrypoint",
            "/bin/sh",
            image or "caddy:2.11.9-alpine",
            "-c",
            "rm -rf /s/lgtm_data",
            check=False,
        )
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    report = run()
    sys.stdout.write(json.dumps(report, indent=1, sort_keys=True) + "\n")
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
