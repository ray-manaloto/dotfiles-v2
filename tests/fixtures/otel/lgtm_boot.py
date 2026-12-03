"""Boot the committed pc-hub telemetry stack with real Compose and probe its trust boundaries (#285 wave 1b).

Copies docker/pc-hub to a temp directory (host ports randomised, the amd64 pin dropped so the images run
at the host's native platform), writes synthetic secrets as 0400 files, and runs
`docker compose --profile telemetry up -d telemetry-gate` with the committed dependency graph. One JSON report is printed;
exit 0 only when every check passes.

Credentials (D7):
- no secret value appears in `docker inspect` of any container;
- a missing, short, default or reused secret file makes a direct `compose up` fail closed;
- the producer token is rejected (401) by the LGTM hop and the separate hop token is accepted;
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
import importlib.util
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
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import replay

# backup.py is stdlib-only and shipped alone; load it by path so the package (pydantic) stays out of this fixture.
_spec = importlib.util.spec_from_file_location(
    "pc_hub_backup",
    replay.REPO_ROOT / "unix/home/.config/mise/lib/pc_hub/backup.py",
)
assert _spec and _spec.loader
backup = importlib.util.module_from_spec(_spec)
sys.modules["pc_hub_backup"] = backup
_spec.loader.exec_module(backup)

STACK = Path(
    os.environ.get("PC_HUB_BOUNDARY_STACK") or replay.REPO_ROOT / "docker" / "pc-hub"
)
BACKEND_PORTS = (3100, 3200, 4040, 4317, 9090, 13133, 9096, 4418, 4417)
VIEWER = "pc-hub-viewer"
NAMES = (
    "otel_ingest_token",
    "otel_hop_token",
    "grafana_admin_password",
    "grafana_viewer_password",
)
EXPECTED_GUARD_REFUSALS = {
    "short_admin_password_fails_closed": "grafana_admin_password is shorter than 32 characters",
    "default_admin_password_fails_closed": "grafana_admin_password is a default or an unresolved reference",
    "empty_ingest_token_fails_closed": "otel_ingest_token is shorter than 32 characters",
    "shared_producer_and_hop_tokens_fail_closed": "otel_hop_token reuses another secret's value",
    "reused_secret_fails_closed": "grafana_viewer_password reuses another secret's value",
}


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


def prom_query(lgtm: str, metric_prefix: str) -> tuple[bool, float | None]:
    """(answered, value): `answered` is True only for a successful query, so an empty result is told apart
    from a Prometheus that did not respond."""
    query = urllib.parse.quote(f'{{__name__=~"{metric_prefix}.*"}}')
    body = exec_curl(lgtm, f"http://127.0.0.1:9090/api/v1/query?query={query}")
    if not body.startswith("{"):
        return False, None
    payload = json.loads(body)
    if payload.get("status") != "success":
        return False, None
    result = payload["data"]["result"]
    return True, max((float(r["value"][1]) for r in result), default=None)


def prom_value(lgtm: str, metric_prefix: str) -> float | None:
    return prom_query(lgtm, metric_prefix)[1]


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
    # Keep the fixed listener IP and both service IPs in this project's private subnet.
    prefix = f"10.{secrets.randbelow(256)}.{secrets.randbelow(256)}."
    text = text.replace("172.29.77.", prefix)
    text = re.sub(r"^\s*platform: .*\n", "", text, flags=re.MULTILINE)
    # Let Compose scope container names to the qualification case, including failed creates.
    text = re.sub(r"^    container_name: .*\n", "", text, flags=re.MULTILINE)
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


def _command_failure(result: subprocess.CompletedProcess[str]) -> str:
    output = (result.stdout + result.stderr).strip()
    return f"rc={result.returncode}: {output[-500:]}"


def require_observation(
    label: str,
    result: subprocess.CompletedProcess[str],
) -> str:
    """Fail closed when Docker did not provide the evidence a check consumes."""
    if result.returncode != 0:
        raise RuntimeError(f"{label} failed (rc={result.returncode})")
    return result.stdout


def _project_resources(kind: str, project: str) -> subprocess.CompletedProcess[str]:
    filters = ["--filter", f"label=com.docker.compose.project={project}"]
    if kind == "containers":
        return replay.docker("ps", "-aq", *filters, check=False)
    if kind == "networks":
        return replay.docker("network", "ls", "-q", *filters, check=False)
    if kind == "volumes":
        return replay.docker("volume", "ls", "-q", *filters, check=False)
    raise ValueError(f"unsupported Docker resource kind: {kind}")


def teardown(project: str, stack: Path, env: dict[str, str]) -> None:
    """Remove and verify every Compose resource owned by a project, failing closed on uncertainty."""
    errors: list[str] = []
    first_down = compose(project, stack, env, "down", "-v", "--remove-orphans")
    if first_down.returncode != 0:
        errors.append(f"compose down: {_command_failure(first_down)}")

    removal = {
        "containers": ("rm", "-f"),
        "networks": ("network", "rm"),
        "volumes": ("volume", "rm", "-f"),
    }
    for _ in range(5):
        found_any = False
        for kind, command in removal.items():
            listing = _project_resources(kind, project)
            if listing.returncode != 0:
                errors.append(f"{kind} listing: {_command_failure(listing)}")
                continue
            ids = listing.stdout.split()
            if not ids:
                continue
            found_any = True
            removed = replay.docker(*command, *ids, check=False)
            if removed.returncode != 0:
                errors.append(f"{kind} removal: {_command_failure(removed)}")
        if not found_any:
            break
        time.sleep(1)

    final_down = compose(project, stack, env, "down", "-v", "--remove-orphans")
    if final_down.returncode != 0:
        errors.append(f"final compose down: {_command_failure(final_down)}")
    for kind in removal:
        listing = _project_resources(kind, project)
        if listing.returncode != 0:
            errors.append(f"final {kind} listing: {_command_failure(listing)}")
        elif listing.stdout.split():
            errors.append(
                f"project still has {kind}: {', '.join(listing.stdout.split())[:300]}"
            )
    if errors:
        raise RuntimeError("Compose cleanup failed: " + "; ".join(errors)[:1200])


@contextmanager
def project_scope(
    project: str,
    stack: Path,
    env: dict[str, str],
    projects_to_clean: list[str],
) -> Generator[None]:
    """Register a project before `up` and always clean it before leaving its case."""
    projects_to_clean.append(project)
    try:
        yield
    finally:
        teardown(project, stack, env)
        projects_to_clean.remove(project)


def running_services(project: str) -> subprocess.CompletedProcess[str]:
    return replay.docker(
        "ps",
        "--filter",
        f"label=com.docker.compose.project={project}",
        "--filter",
        "status=running",
        "--format",
        '{{.Label "com.docker.compose.service"}}',
        check=False,
    )


def guard_refusal(project: str, expected_reason: str) -> tuple[bool, str]:
    guard = container_of(project, "telemetry-guard")
    if not guard:
        return False, "telemetry-guard container was not created"
    exit_code = replay.docker(
        "inspect", "-f", "{{.State.ExitCode}}", guard, check=False
    )
    logs = replay.docker("logs", "--tail", "10", guard, check=False)
    output = logs.stdout + logs.stderr
    return (
        exit_code.returncode == 0
        and exit_code.stdout.strip() == "64"
        and expected_reason in output,
        f"inspect={_command_failure(exit_code)} logs={output[-500:]}",
    )


def missing_bind_refusal(output: str) -> bool:
    lowered = output.lower()
    bind_error = any(
        marker in lowered
        for marker in (
            "bind source path does not exist",
            "source path does not exist",
            "no such file or directory",
        )
    )
    return bind_error and any(name in output for name in NAMES)


def negative_case_passed(
    up_returncode: int,
    refusal_proven: bool,
    services: subprocess.CompletedProcess[str],
) -> bool:
    """A negative case passes only when its refusal is proven and service state is observable."""
    live = set(services.stdout.split())
    return (
        up_returncode != 0
        and refusal_proven
        and services.returncode == 0
        and not ({"lgtm", "otelcol", "telemetry-gate"} & live)
    )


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


LAUNCH_FAILURES = {125, 126, 127}
# Every boundary claim the report must make; a silently skipped check fails the run.
EXPECTED_CHECKS = frozenset(
    {
        "missing_secrets_fail_closed",
        "short_admin_password_fails_closed",
        "default_admin_password_fails_closed",
        "empty_ingest_token_fails_closed",
        "reused_secret_fails_closed",
        "shared_producer_and_hop_tokens_fail_closed",
        "lgtm_ready",
        "no_secret_in_docker_inspect",
        "no_secret_in_cmdline_environ_logs_or_config",
        "gate_published_on_loopback_only",
        "only_grafana_and_hop_leave_loopback",
        "backends_listen_on_loopback",
        "lgtm_has_no_egress",
        "telemetry_services_only_on_internal_networks",
        "probe_positive_control_sibling",
        "probe_positive_control_host",
        "backends_unreachable_from_siblings_and_host",
        "hop_rejects_producer_token",
        "hop_accepts_dedicated_hop_token",
        "hop_refuses_unauthenticated_host_and_sibling",
        "unauthenticated_push_refused",
        "prometheus_delta_2_plus_3_is_5",
        "prometheus_value_survives_restart",
        "backup_archive_verified",
        "wipe_deleted_the_data",
        "wipe_loses_the_value",
        "restore_brings_the_value_back",
        "old_admin_password_refused",
        "rotated_admin_password_works",
    }
)


def curl_from(network: str, image: str, url: str) -> int:
    """HTTP status (0 = no answer). A docker or curl launch failure raises instead of reading as closed."""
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
    if result.returncode in LAUNCH_FAILURES:
        raise RuntimeError(f"probe container did not launch: {result.stderr[-300:]}")
    code = result.stdout.strip()
    return int(code) if code.isdigit() else 0


def post_from(network: str, image: str, url: str, token: str | None) -> int:
    """HTTP status of an empty OTLP/JSON POST from a probe on `network` (0 = no answer)."""
    args = ["-X", "POST", "-H", "Content-Type: application/json", "-d", "{}"]
    if token:
        # The token travels on a curl config line read from stdin, never argv.
        args += ["-K", "-"]
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-e",
            "container=docker",
            "-i",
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
            *args,
            url,
        ],
        input=f'header = "Authorization: Bearer {token}"\n' if token else "",
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode in LAUNCH_FAILURES:
        raise RuntimeError(f"probe container did not launch: {result.stderr[-300:]}")
    code = result.stdout.strip()
    return int(code) if code.isdigit() else 0


def positive_control(network: str, caddy_image: str, project: str) -> bool:
    """The same probe helper must reach a listener that is known to be open on that network."""
    name = f"{project}_ctl_{network}"[:60]
    port = 49152 + secrets.randbelow(16384)
    listen = f"127.0.0.1:{port}" if network == "host" else f":{port}"
    started = replay.docker(
        "run",
        "-d",
        "--rm",
        "--name",
        name,
        "--network",
        network,
        caddy_image,
        "caddy",
        "file-server",
        "--listen",
        listen,
        check=False,
    )
    try:
        if started.returncode != 0:
            return False
        if network == "host":
            target = "127.0.0.1"
        else:
            target = replay.docker(
                "inspect",
                "-f",
                "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                name,
                check=False,
            ).stdout.strip()
        deadline = time.time() + 20
        while time.time() < deadline:
            if curl_from(network, caddy_image, f"http://{target}:{port}/") in (
                200,
                404,
            ):
                return True
            time.sleep(1)
        return False
    finally:
        replay.docker("rm", "-f", name, check=False)


def host_binding(
    project: str, stack: Path, env: dict[str, str], port: int
) -> tuple[str, int] | None:
    res = compose(project, stack, env, "port", "telemetry-gate", str(port))
    match = re.fullmatch(r"(.+):(\d+)", res.stdout.strip())
    return (
        (match.group(1), int(match.group(2))) if res.returncode == 0 and match else None
    )


def host_port(project: str, stack: Path, env: dict[str, str], port: int) -> int | None:
    binding = host_binding(project, stack, env, port)
    return binding[1] if binding else None


def fresh_values() -> dict[str, str]:
    return {name: secrets.token_hex(32) for name in NAMES}


def run() -> dict:
    project = f"pchubb{secrets.token_hex(6)}"
    projects_to_clean = [project]
    work = Path(tempfile.mkdtemp(prefix="pchub-boundary-"))
    stack = prepare_stack(work)
    state = work / "state"
    (state / "lgtm_data").mkdir(parents=True)
    caddy_state = state / "caddy"
    caddy_state.mkdir()
    shutil.copy2(stack / "Caddyfile.b1", caddy_state / "Caddyfile")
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
            case_project = f"{project}-{label.replace('_', '-')}"
            with project_scope(case_project, stack, env, projects_to_clean):
                res = compose(case_project, stack, env, "up", "-d", "telemetry-gate")
                time.sleep(2)
                live_result = running_services(case_project)
                live = live_result.stdout.split()
                output = res.stdout + res.stderr
                if label == "missing_secrets_fail_closed":
                    guarded = missing_bind_refusal(output)
                    guard_diagnostic = "missing-file bind diagnostic was not present"
                    if not guarded:
                        guarded, guard_diagnostic = guard_refusal(
                            case_project, "otel_ingest_token is missing or unreadable"
                        )
                else:
                    expected_reason = EXPECTED_GUARD_REFUSALS[label]
                    guarded, guard_diagnostic = guard_refusal(
                        case_project, expected_reason
                    )
                checks[label] = negative_case_passed(
                    res.returncode, guarded, live_result
                )
                if not checks[label]:
                    # Bounded diagnostics only; never print secret file contents.
                    report.setdefault("fails_closed_debug", {})[label] = {
                        "rc": res.returncode,
                        "service_list_rc": live_result.returncode,
                        "live": sorted(live),
                        "refusal": guard_diagnostic,
                        "output_tail": output[-1500:],
                    }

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
        fails_closed(
            "shared_producer_and_hop_tokens_fail_closed",
            {**values, "otel_hop_token": values["otel_ingest_token"]},
        )

        clear_dir(secret_dir)
        write_secrets(secret_dir, values)
        up = compose(project, stack, env, "up", "-d", "telemetry-gate")
        report["up_rc"] = up.returncode
        if up.returncode != 0:
            report["up_output_tail"] = (up.stdout + up.stderr)[-1500:]
        lgtm = container_of(project, "lgtm")
        otelcol = container_of(project, "otelcol")
        checks["lgtm_ready"] = bool(lgtm) and wait_lgtm(lgtm)
        if not checks["lgtm_ready"]:
            report["ok"] = False
            report["up_stderr"] = up.stderr[-1500:]
            return report
        all_ids = require_observation(
            "list Compose containers",
            replay.docker(
                "ps",
                "-aq",
                "--filter",
                f"label=com.docker.compose.project={project}",
                check=False,
            ),
        ).split()

        if not all_ids:
            raise RuntimeError("Docker returned no containers for the Compose project")
        inspect_result = replay.docker("inspect", *all_ids, check=False)
        inspect_all = (
            require_observation("inspect Compose containers", inspect_result)
            + inspect_result.stderr
        )
        checks["no_secret_in_docker_inspect"] = not any(
            v in inspect_all for v in values.values()
        )
        config_result = compose(project, stack, env, "config")
        rendered = (
            require_observation("render Compose config", config_result)
            + config_result.stderr
        )
        logs_all = ""
        for cid in all_ids:
            log_result = replay.docker("logs", cid, check=False)
            logs_all += (
                require_observation(f"read logs for {cid}", log_result)
                + log_result.stderr
            )

        def proc_blob(kind: str) -> subprocess.CompletedProcess[str]:
            return replay.docker(
                "exec",
                lgtm,
                "sh",
                "-c",
                f"cat /proc/[0-9]*/{kind} 2>/dev/null | tr '\\0' '\\n'",
                check=False,
            )

        cmdlines, environs = proc_blob("cmdline"), proc_blob("environ")
        if not otelcol:
            raise RuntimeError("otelcol container is missing during disclosure scan")
        # The pinned collector image is distroless. Read its process namespace from the already-pinned
        # Alpine Caddy helper, without placing any credential in Docker arguments.
        proc_helper = services["telemetry-gate"]["image"]

        def otelcol_proc_blob(kind: str) -> subprocess.CompletedProcess[str]:
            return replay.docker(
                "run",
                "--rm",
                "--pid",
                f"container:{otelcol}",
                "--user",
                f"{env['PC_HUB_UID']}:{env['PC_HUB_GID']}",
                "--entrypoint",
                "cat",
                proc_helper,
                f"/proc/1/{kind}",
                check=False,
            )

        otelcol_cmdlines = otelcol_proc_blob("cmdline")
        otelcol_environs = otelcol_proc_blob("environ")
        otelcol_cmdline_text = (
            otelcol_cmdlines.stdout.replace("\0", "\n")
            if otelcol_cmdlines.returncode == 0
            else ""
        )
        otelcol_environ_text = (
            otelcol_environs.stdout.replace("\0", "\n")
            if otelcol_environs.returncode == 0
            else ""
        )
        # Documented residual: the image ignores *__FILE, so the admin password sits in the lgtm process
        # environment; every other credential must be absent from both service environments.
        admin_pw = values["grafana_admin_password"]
        env_secrets = [v for k, v in values.items() if k != "grafana_admin_password"]
        disclosure_observations = {
            "lgtm_cmdline_read": cmdlines.returncode == 0,
            "lgtm_cmdline_nonempty": len(cmdlines.stdout) > 100,
            "lgtm_environ_read": environs.returncode == 0,
            "lgtm_environ_nonempty": len(environs.stdout) > 100,
            "otelcol_cmdline_read": otelcol_cmdlines.returncode == 0,
            "otelcol_cmdline_nonempty": bool(otelcol_cmdline_text.strip()),
            "otelcol_environ_read": otelcol_environs.returncode == 0,
            "otelcol_environ_nonempty": bool(otelcol_environ_text.strip()),
            "no_secret_in_cmdlines_logs_or_config": not any(
                v in blob
                for v in values.values()
                for blob in (
                    cmdlines.stdout,
                    otelcol_cmdline_text,
                    logs_all,
                    rendered,
                )
            ),
            "no_non_admin_secret_in_lgtm_environ": not any(
                v in environs.stdout for v in env_secrets
            ),
            # Grafana's admin password is exempt only in LGTM, never in the collector.
            "no_secret_in_otelcol_environ": not any(
                v in otelcol_environ_text for v in values.values()
            ),
        }
        report["disclosure_observations"] = disclosure_observations
        checks["no_secret_in_cmdline_environ_logs_or_config"] = all(
            disclosure_observations.values()
        )
        report["admin_password_in_lgtm_environ"] = admin_pw in environs.stdout

        bound = {p: host_binding(project, stack, env, p) for p in (3000, 4318)}
        assert all(bound.values()), "gate ports were not published"
        checks["gate_published_on_loopback_only"] = all(
            b is not None and b[0] == "127.0.0.1" for b in bound.values()
        )
        grafana = bound[3000][1] if bound[3000] else 0
        otlp = bound[4318][1] if bound[4318] else 0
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

        other = f"{project}_other_{secrets.token_hex(6)}"
        require_observation(
            "create sibling probe network",
            replay.docker(
                "network",
                "create",
                "--label",
                f"com.docker.compose.project={project}",
                other,
                check=False,
            ),
        )
        caddy_image = services["telemetry-gate"]["image"]
        checks["probe_positive_control_sibling"] = positive_control(
            other, caddy_image, project
        )
        checks["probe_positive_control_host"] = positive_control(
            "host", caddy_image, project
        )
        reached = []
        for zone, network in (("sibling", other), ("host", "host")):
            for ip in nets.values():
                for p in BACKEND_PORTS:
                    code = curl_from(network, image, f"http://{ip}:{p}/")
                    if code != 0:
                        reached.append(f"{zone}:{ip}:{p}={code}")
        report["reachable_backends"] = reached
        checks["backends_unreachable_from_siblings_and_host"] = not reached

        # On native Linux the host routes straight to a bridge address, so the OTLP hop must authenticate.
        # The producer credential must fail at this protected hop, while the dedicated hop credential must
        # pass. This proves the producer cannot bypass the masking collector.
        hop_url = f"http://{hop_ip}:4318/v1/logs"
        hop = {
            "host_with_producer_token": post_from(
                "host", image, hop_url, values["otel_ingest_token"]
            ),
            "host_with_hop_token": post_from(
                "host", image, hop_url, values["otel_hop_token"]
            ),
            "host_no_token": post_from("host", image, hop_url, None),
            "host_wrong_token": post_from("host", image, hop_url, "x" * 64),
            "sibling_no_token": post_from(other, image, hop_url, None),
        }
        report["hop_probe_status"] = hop
        checks["hop_rejects_producer_token"] = hop["host_with_producer_token"] == 401
        checks["hop_accepts_dedicated_hop_token"] = hop["host_with_hop_token"] == 200
        checks["hop_refuses_unauthenticated_host_and_sibling"] = (
            hop["host_no_token"] in (401, 403)
            and hop["host_wrong_token"] in (401, 403)
            and hop["sibling_no_token"] in (0, 401, 403)
        )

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

        # Backup and restore rehearsal (wave 1b blocker 7): the real DockerEngine against this scratch project.
        # Cold-copy the state, wipe it so the loss is proven real, restore, and read the same 5 back.
        engine = backup.DockerEngine(
            lgtm=lgtm, helper=container_of(project, "telemetry-gate")
        )
        bk_out = backup.backup(state, engine)
        archive = state / backup.BACKUP_DIRNAME / str(bk_out["archive"])
        checks["backup_archive_verified"] = (
            bool(bk_out["stopped_lgtm"])
            and backup.verify_archive(archive) == bk_out["sha256"]
        )
        checks["lgtm_ready_after_backup"] = wait_lgtm(lgtm)
        if not checks["lgtm_ready_after_backup"]:
            hc = replay.docker(
                "exec", lgtm, "/otel-lgtm/docker/healthcheck.sh", check=False
            )
            report["after_backup_debug"] = {
                "healthcheck_rc": hc.returncode,
                "healthcheck_tail": (hc.stdout + hc.stderr)[-800:],
                "state": replay.docker(
                    "inspect",
                    "-f",
                    "{{.State.Status}} {{.State.ExitCode}} {{.State.StartedAt}}",
                    lgtm,
                    check=False,
                ).stdout.strip(),
                "logs_tail": (lambda r: (r.stdout + r.stderr)[-2500:])(
                    replay.docker("logs", "--tail", "40", lgtm, check=False)
                ),
            }
        replay.docker("stop", "-t", "60", lgtm)
        wipe = replay.docker(
            "run",
            "--rm",
            "-v",
            f"{state}:/s",
            "--entrypoint",
            "/bin/sh",
            caddy_image,
            "-c",
            "rm -rf /s/lgtm_data/* /s/lgtm_data/.[!.]*",
            check=False,
        )
        checks["wipe_deleted_the_data"] = wipe.returncode == 0
        replay.docker("start", lgtm)
        checks["lgtm_ready_after_wipe"] = wait_lgtm(lgtm)
        answered, wiped = prom_query(lgtm, "replay_delta_l")
        report["prometheus_value_after_wipe"] = wiped
        # Lost for the right reason: Prometheus answered the query and the series is gone.
        checks["wipe_loses_the_value"] = answered and wiped is None
        restored = backup.restore(state, archive, engine)
        checks["lgtm_ready_after_restore"] = wait_lgtm(lgtm)
        value_restored = None
        deadline = time.time() + 120
        while time.time() < deadline:
            value_restored = prom_value(lgtm, "replay_delta_l")
            if value_restored is not None:
                break
            time.sleep(3)
        report["prometheus_value_after_restore"] = value_restored
        report["backup"] = {"backup": bk_out, "restore": restored}
        checks["restore_brings_the_value_back"] = value_restored == 5
        # The pre-restore directory is root-owned; clear it with the throwaway container, as cleanup does.
        replay.docker(
            "run",
            "--rm",
            "-v",
            f"{state}:/s",
            "--entrypoint",
            "/bin/sh",
            caddy_image,
            "-c",
            "rm -rf /s/lgtm_data.pre-restore-*",
            check=False,
        )

        # An existing database takes the rotated passwords on the next start.
        rotated = fresh_values()
        write_secrets(secret_dir, {**values, **{k: rotated[k] for k in NAMES[2:]}})
        compose(project, stack, env, "restart", "lgtm")
        checks["lgtm_ready_after_rotation"] = wait_lgtm(lgtm)
        grafana = host_port(project, stack, env, 3000)
        base = f"http://127.0.0.1:{grafana}/grafana"
        # Grafana can lag the "ready" log line on a cold native runner; poll instead of one shot.
        admin_code = 0
        admin_deadline = time.time() + 120
        while time.time() < admin_deadline:
            admin_code = http(
                f"{base}/api/search", auth=("admin", rotated["grafana_admin_password"])
            )[0]
            if admin_code == 200:
                break
            time.sleep(3)
        checks["rotated_admin_password_works"] = admin_code == 200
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
        report["missing_checks"] = sorted(EXPECTED_CHECKS - set(checks))
        report["ok"] = all(checks.values()) and not report["missing_checks"]
        return report
    finally:
        if not report.get("ok"):
            log_read_codes = report.setdefault("log_read_rc", {})
            for service in ("lgtm", "otelcol", "telemetry-gate", "telemetry-guard"):
                cid = container_of(project, service)
                if cid:
                    logs = replay.docker("logs", "--tail", "25", cid, check=False)
                    log_read_codes[service] = logs.returncode
        cleanup_errors = []
        for cleanup_project in reversed(projects_to_clean):
            try:
                teardown(cleanup_project, stack, env)
            except Exception as exc:
                cleanup_errors.append(
                    f"{cleanup_project}: {type(exc).__name__}: {str(exc)[:500]}"
                )
        if cleanup_errors:
            report["ok"] = False
            report["cleanup_errors"] = cleanup_errors[:10]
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
    try:
        report = run()
    except Exception as exc:  # a crash must still leave a report for the CI log
        report = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:500]}"}
    sys.stdout.write(json.dumps(report, indent=1, sort_keys=True) + "\n")
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
