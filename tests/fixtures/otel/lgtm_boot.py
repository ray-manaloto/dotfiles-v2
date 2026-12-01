"""Boot the pinned otel-lgtm with the committed compose settings on disposable storage (#285 wave 1a).

Starts `lgtm` exactly as docker/pc-hub/compose.yaml declares it (image, environment, mounts; the
state dir is a temp directory) behind the committed collector, then checks:

- the stack reaches ready (every bundled component up, so the Loki/Tempo overrides load);
- anonymous Grafana is refused, and the admin password from the environment works;
- the git-provisioned dashboard is present;
- the effective retention: Prometheus 30d/8GB, Loki 720h, Tempo 720h;
- delta 2 + 3 through the collector reads 5 in Prometheus, before and after a restart.

Test-only ports for Grafana and Prometheus are published on 127.0.0.1 for the probes. The image
runs at the host's native platform (arm64 on the Mac), not the linux/amd64 pin used on pc.
Prints one JSON report; exit 0 only when every check passes. Needs PyYAML and a Docker daemon.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import replay

STACK = replay.REPO_ROOT / "docker" / "pc-hub"


def lgtm_run_args(state_dir: Path, password: str) -> tuple[str, list[str], list[str]]:
    """Return (image, docker run options, entrypoint args after the image) for compose `lgtm`."""
    compose = yaml.safe_load((STACK / "compose.yaml").read_text(encoding="utf-8"))
    svc = compose["services"]["lgtm"]

    def expand(value: str) -> str:
        value = value.replace("${PC_HUB_STATE_DIR:-./state}", str(state_dir))
        value = re.sub(r"\$\{[A-Z_]+:-([^}]*)\}", r"\1", value).replace("$$", "$")
        return str(STACK / value[2:]) if value.startswith("./") else value

    args: list[str] = []
    for key, value in svc.get("environment", {}).items():
        if key == "GF_SECURITY_ADMIN_PASSWORD":
            continue
        args += ["-e", f"{key}={expand(str(value))}"]
    args += ["-e", f"GF_SECURITY_ADMIN_PASSWORD={password}"]
    for mount in svc.get("volumes", []):
        args += ["-v", expand(mount)]
    entrypoint = [expand(str(part)) for part in svc["entrypoint"]]
    args += ["--entrypoint", entrypoint[0]]
    return svc["image"], args, entrypoint[1:]


def http(url: str, *, auth: tuple[str, str] | None = None) -> tuple[int, str]:
    req = urllib.request.Request(url)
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


def prom_value(prom: int, metric_prefix: str) -> float | None:
    query = urllib.parse.quote(f'{{__name__=~"{metric_prefix}.*"}}')
    code, body = http(f"http://127.0.0.1:{prom}/api/v1/query?query={query}")
    if code != 200:
        return None
    result = json.loads(body)["data"]["result"]
    return max((float(r["value"][1]) for r in result), default=None)


def run() -> dict:
    tag = f"pchub-lgtm-{os.getpid()}"
    state = Path(tempfile.mkdtemp(prefix="pchub-lgtm-"))
    (state / "lgtm_data").mkdir()
    password = secrets.token_urlsafe(32)
    image, args, tail = lgtm_run_args(state, password)
    short_image, short_args, short_tail = lgtm_run_args(state, "short-" + "pw")
    lgtm = f"{tag}-lgtm"
    checks: dict[str, bool] = {}
    report: dict = {"image": image, "checks": checks}
    try:
        # The compose entrypoint guard refuses an unminted password before anything starts.
        refused = replay.docker(
            "run", "--rm", *short_args, short_image, *short_tail, check=False
        )
        checks["short_password_refused_exit_64"] = (
            refused.returncode == 64 and "refusing to start" in refused.stderr
        )
        replay.docker("network", "create", tag)
        replay.docker(
            "run",
            "-d",
            "--name",
            lgtm,
            "--network",
            tag,
            "--network-alias",
            "lgtm",
            "-p",
            "127.0.0.1::3000",
            "-p",
            "127.0.0.1::9090",
            *args,
            image,
            *tail,
        )
        replay.start_collector(
            tag,
            "front",
            replay.CONFIG,
            "-p",
            "127.0.0.1::4318",
            "-e",
            f"PC_HUB_OTEL_INGEST_TOKEN={replay.TOKEN}",
        )
        checks["lgtm_ready"] = wait_lgtm(lgtm)
        if not checks["lgtm_ready"]:
            report["ok"] = False
            return report
        grafana = replay.published_port(lgtm, 3000)
        prom = replay.published_port(lgtm, 9090)
        port = replay.published_port(f"{tag}-front", 4318)
        replay.wait_ready(port, replay.TOKEN)

        checks["grafana_anonymous_refused"] = (
            http(f"http://127.0.0.1:{grafana}/grafana/api/search")[0] == 401
        )
        # The image banner advertises admin/admin; the configured password must replace it.
        checks["grafana_default_admin_refused"] = (
            http(
                f"http://127.0.0.1:{grafana}/grafana/api/search",
                auth=("admin", "admin"),
            )[0]
            == 401
        )
        code, body = http(
            f"http://127.0.0.1:{grafana}/grafana/api/dashboards/uid/ai-harness-usage",
            auth=("admin", password),
        )
        checks["admin_password_file_and_dashboard"] = (
            code == 200 and "AI harness usage" in body
        )
        _, flags = http(f"http://127.0.0.1:{prom}/api/v1/status/flags")
        flag_data = json.loads(flags).get("data", {}) if flags.startswith("{") else {}
        checks["prometheus_retention_30d_8gb"] = flag_data.get(
            "storage.tsdb.retention.time"
        ) == "30d" and flag_data.get("storage.tsdb.retention.size") in ("8GB", "8GiB")
        loki_cfg = replay.docker(
            "exec", lgtm, "curl", "-fsS", "http://127.0.0.1:3100/config", check=False
        ).stdout
        checks["loki_retention_720h"] = (
            "retention_period: 30d" in loki_cfg or "retention_period: 720h" in loki_cfg
        )
        checks["loki_compactor_retention_enabled"] = (
            "retention_enabled: true" in loki_cfg
        )
        tempo_cfg = replay.docker(
            "exec",
            lgtm,
            "curl",
            "-fsS",
            "http://127.0.0.1:3200/status/config",
            check=False,
        ).stdout
        tempo_cfg += replay.docker(
            "exec",
            lgtm,
            "curl",
            "-fsS",
            "http://127.0.0.1:3200/status/overrides",
            check=False,
        ).stdout
        checks["tempo_block_retention_720h"] = bool(
            re.search(r"block_retention: (720h|30d|720h0m0s)", tempo_cfg)
        )

        sx = replay.surfaces("l")
        now = time.time_ns()
        for start, end, value in (
            (now - 2_000_000_000, now, 2),
            (now, now + 1_000_000_000, 3),
        ):
            payload = replay.metrics_payload(sx, "l", end, start, value, first=False)
            replay.post(port, "/v1/metrics", json.dumps(payload).encode())
        value = None
        deadline = time.time() + 120
        while time.time() < deadline:
            value = prom_value(prom, "replay_delta_l")
            if value == 5:
                break
            time.sleep(3)
        report["prometheus_value"] = value
        checks["prometheus_delta_2_plus_3_is_5"] = value == 5

        replay.docker("restart", lgtm)
        checks["lgtm_ready_after_restart"] = wait_lgtm(lgtm)
        prom = replay.published_port(lgtm, 9090)
        value_after = None
        deadline = time.time() + 120
        while time.time() < deadline:
            value_after = prom_value(prom, "replay_delta_l")
            if value_after is not None:
                break
            time.sleep(3)
        report["prometheus_value_after_restart"] = value_after
        checks["prometheus_value_survives_restart"] = value_after == 5
        report["ok"] = all(checks.values())
        return report
    finally:
        if not report.get("ok"):
            logs = replay.docker("logs", lgtm, check=False)
            report["lgtm_log_tail"] = (logs.stdout + logs.stderr)[-3000:]
        for name in (f"{tag}-front", lgtm):
            replay.docker("rm", "-f", name, check=False)
        replay.docker("network", "rm", tag, check=False)
        # lgtm writes as root inside the container; clean with a throwaway container, then the tree.
        replay.docker(
            "run",
            "--rm",
            "-v",
            f"{state}:/s",
            "--entrypoint",
            "/bin/sh",
            image,
            "-c",
            "rm -rf /s/lgtm_data",
            check=False,
        )
        shutil.rmtree(state, ignore_errors=True)


def main() -> int:
    report = run()
    sys.stdout.write(json.dumps(report, indent=1, sort_keys=True) + "\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
