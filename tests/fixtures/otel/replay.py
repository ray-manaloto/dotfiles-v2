"""Offline three-signal replay through the pinned pc Hub collector (dotfiles-v2 #285 wave 1a).

Runs the committed docker/pc-hub/otelcol/config.yaml unchanged in the pinned
otel/opentelemetry-collector-contrib image, on a private Docker network, with:

- a second pinned-collector container answering as `lgtm`, writing every export to a file;
- a third pinned-collector container acting as a client that re-sends OTLP as protobuf.

It then:

- seeds a unique synthetic secret on every surface of the plan's redaction-gap list, once over
  OTLP/HTTP JSON (`j`) and once over protobuf through the client (`p`);
- checks that benign values, a look-alike and an identity attribute survive;
- sends delta sums 2 then 3 and expects a cumulative 5 at the sink;
- expects spans with links and points with exemplars to be dropped, not stored;
- probes rejection cases: no token, wrong token, malformed body, oversized body, backend down.

Prints one JSON report on stdout and exits 0 only when nothing leaks and every check passes.
Standard library only; run with `python3 -I -B [config.yaml]`. Needs a reachable Docker daemon.
Secrets are assembled from pieces so secret scanners do not flag this file.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG = REPO_ROOT / "docker" / "pc-hub" / "otelcol" / "config.yaml"
FIXTURES = Path(__file__).resolve().parent
MARKER = "[REDACTED-SECRET]"
TOKEN = "replay" + "-ingest-" + "token-not-real"
VARIANTS = ("j", "p")


def otelcol_image() -> str:
    sys.path.insert(0, str(REPO_ROOT / "unix" / "home" / ".config" / "mise" / "lib"))
    from pc_hub.config import OTELCOL_IMAGE

    return OTELCOL_IMAGE


def secret(tag: str) -> str:
    """Unique GitHub-PAT-shaped synthetic secret: `ghp_` + 36 alphanumerics, tagged per surface."""
    body = (tag.replace("_", "").replace("-", "") + "Zq9Xw7Vb" * 6)[:36]
    return "gh" + "p_" + body


def aws_key(tag: str) -> str:
    """`\\b`-anchored AWS-key shape (`AKIA` + 16 of [A-Z2-7]), exercising regex escapes in OTTL."""
    letters = "".join(c for c in tag.upper() if "A" <= c <= "Z")
    return "AK" + "IA" + (letters + "QRSTUVWXYZ234567" * 2)[:16]


def pem(tag: str) -> str:
    head = "-----BEGIN " + "PRIVATE KEY-----"
    tail = "-----END " + "PRIVATE KEY-----"
    body = (tag + "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" * 4)[:128]
    return f"{head}\n{body[:64]}\n{body[64:]}\n{tail}"


GH_SURFACES = (
    "resattr",
    "scopeattr",
    "spanattr",
    "spannested",
    "spanlist",
    "spankey",
    "spanname",
    "statusmsg",
    "eventname",
    "eventattr",
    "reservedkey",
    "logbody",
    "logattr",
    "lognested",
    "logkey",
    "logbodymap",
    "logbodylist",
    "dpattr",
    "metricname",
    "metricdesc",
    "metricunit",
)
# Carried only by records the collector must drop (span links and exemplars are not maskable).
DROPPED_SURFACES = ("linkattr", "exemplarattr")


def surfaces(variant: str) -> dict[str, str]:
    out = {name: secret(variant + name) for name in GH_SURFACES + DROPPED_SURFACES}
    out["awsspanname"] = aws_key(variant + "spanname")
    out["awsnested"] = aws_key(variant + "nested")
    out["logpem"] = pem(variant + "logpem")
    # Token rules whose gitleaks end boundary excluded `,` and `)` (collector compat map, #288 review).
    out["npmcomma"] = (
        "np" + "m_" + (variant + "npmcommaa1b2c3d4e5f6g7h8i9j0k1l2m3n4o5")[:36]
    )
    out["jwtparen"] = (
        "ey"
        + "J"
        + variant
        + "hbGciOiJIUzI1NiJ9xyz"
        + ".ey"
        + "JzdWIiOiIxMjM0NTY3ODkw"
        + "."
        + "SflKxwRJSMeKKF2QT4fw"
    )
    return out


BENIGN = {
    "benign_lookalike": "gh" + "p_short",
    "benign_value": "ordinary-value-7731",
    "identity": "replay-user@example.invalid",
}


def s(v: str) -> dict:
    return {"stringValue": v}


def kv(k: str, v: dict) -> dict:
    return {"key": k, "value": v}


def resource(sx: dict[str, str]) -> dict:
    return {
        "attributes": [
            kv("service.name", s("replay-harness")),
            kv("user.email", s(BENIGN["identity"])),
            kv("token.res", s(sx["resattr"])),
        ]
    }


def scope(sx: dict[str, str]) -> dict:
    return {"name": "replay", "attributes": [kv("token.scope", s(sx["scopeattr"]))]}


def traces_payload(sx: dict[str, str], variant: str, now_ns: int) -> dict:
    span = {
        "traceId": "5b8efff798038103d269b633813fc60c",
        "spanId": "eee19b7ec3c1b174",
        "name": f"op {sx['spanname']} {sx['awsspanname']} end",
        "kind": 1,
        "startTimeUnixNano": str(now_ns - 1_000_000),
        "endTimeUnixNano": str(now_ns),
        "attributes": [
            kv("token.span", s(sx["spanattr"])),
            kv("plain", s(BENIGN["benign_value"])),
            kv("lookalike", s(BENIGN["benign_lookalike"])),
            kv(
                "nested",
                {
                    "kvlistValue": {
                        "values": [
                            kv("inner", s(sx["spannested"])),
                            kv("aws", s("key " + sx["awsnested"] + " end")),
                        ]
                    }
                },
            ),
            kv("listed", {"arrayValue": {"values": [s(sx["spanlist"])]}}),
            kv("k-" + sx["spankey"], s("v")),
            kv("redaction.masked.keys", s(sx["reservedkey"])),
        ],
        "events": [
            {
                "timeUnixNano": str(now_ns),
                "name": "ev " + sx["eventname"],
                "attributes": [kv("token.event", s(sx["eventattr"]))],
            }
        ],
        "status": {
            "code": 2,
            "message": f"failed {sx['statusmsg']} (npm {sx['npmcomma']}), retry",
        },
    }
    link_carrier = {
        "traceId": "5b8efff798038103d269b633813fc60c",
        "spanId": "aaa19b7ec3c1b174",
        "name": f"link-carrier-{variant}",
        "kind": 1,
        "startTimeUnixNano": str(now_ns - 1_000_000),
        "endTimeUnixNano": str(now_ns),
        "links": [
            {
                "traceId": "0af7651916cd43dd8448eb211c80319c",
                "spanId": "b7ad6b7169203331",
                "attributes": [kv("token.link", s(sx["linkattr"]))],
            }
        ],
    }
    return {
        "resourceSpans": [
            {
                "resource": resource(sx),
                "scopeSpans": [{"scope": scope(sx), "spans": [span, link_carrier]}],
            }
        ]
    }


def logs_payload(sx: dict[str, str], now_ns: int) -> dict:
    def rec(body: dict, attrs: list | None = None) -> dict:
        return {
            "timeUnixNano": str(now_ns),
            "severityNumber": 9,
            "body": body,
            "attributes": attrs or [],
        }

    records = [
        rec(
            s(
                f"tool output {sx['logbody']} {BENIGN['benign_value']} (auth {sx['jwtparen']})"
            ),
            [
                kv("token.log", s(sx["logattr"])),
                kv(
                    "nested",
                    {"kvlistValue": {"values": [kv("inner", s(sx["lognested"]))]}},
                ),
                kv("k-" + sx["logkey"], s("v")),
                kv("event.name", s("replay.log")),
            ],
        ),
        rec(s(sx["logpem"])),
        rec({"kvlistValue": {"values": [kv("tool.args", s(sx["logbodymap"]))]}}),
        rec({"arrayValue": {"values": [s("argv"), s(sx["logbodylist"])]}}),
    ]
    return {
        "resourceLogs": [
            {
                "resource": resource(sx),
                "scopeLogs": [{"scope": scope(sx), "logRecords": records}],
            }
        ]
    }


def metrics_payload(
    sx: dict[str, str],
    variant: str,
    now_ns: int,
    start_ns: int,
    value: int,
    *,
    first: bool,
) -> dict:
    point = {
        "startTimeUnixNano": str(start_ns),
        "timeUnixNano": str(now_ns),
        "asInt": str(value),
        "attributes": [kv("model", s("replay-model")), kv("token.dp", s(sx["dpattr"]))],
    }
    metrics: list[dict] = [
        {
            "name": f"replay.delta.{variant}",
            "unit": "1",
            "sum": {
                "aggregationTemporality": 1,
                "isMonotonic": True,
                "dataPoints": [point],
            },
        }
    ]
    if first:
        metrics.append(
            {
                "name": "replay.names." + sx["metricname"],
                "description": "desc " + sx["metricdesc"],
                "unit": "{" + sx["metricunit"] + "}",
                "gauge": {"dataPoints": [{"timeUnixNano": str(now_ns), "asInt": "1"}]},
            }
        )
        metrics.append(
            {
                "name": f"replay.exemplar.carrier.{variant}",
                "gauge": {
                    "dataPoints": [
                        {
                            "timeUnixNano": str(now_ns),
                            "asInt": "1",
                            "exemplars": [
                                {
                                    "timeUnixNano": str(now_ns),
                                    "asInt": "1",
                                    "filteredAttributes": [
                                        kv("token.ex", s(sx["exemplarattr"]))
                                    ],
                                }
                            ],
                        }
                    ]
                },
            }
        )
    return {
        "resourceMetrics": [
            {
                "resource": resource(sx),
                "scopeMetrics": [{"scope": scope(sx), "metrics": metrics}],
            }
        ]
    }


def post(port: int, path: str, body: bytes, *, token: str | None = TOKEN) -> int:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=body, method="POST"
    )
    req.add_header("Content-Type", "application/json")
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=check
    )


def published_port(container: str, port: int) -> int:
    out = docker("port", container, str(port)).stdout.strip().splitlines()[0]
    return int(out.rsplit(":", 1)[1])


def wait_ready(port: int, token: str | None) -> None:
    deadline = time.time() + 90
    while True:
        try:
            if post(port, "/v1/logs", b'{"resourceLogs":[]}', token=token) == 200:
                return
        except urllib.error.URLError, ConnectionError, OSError:
            pass
        if time.time() > deadline:
            raise RuntimeError(f"collector on port {port} never became ready")
        time.sleep(0.5)


def send_all(port: int, variant: str, token: str | None) -> dict[str, int]:
    sx = surfaces(variant)
    now = time.time_ns()

    def body(payload: dict) -> bytes:
        return json.dumps(payload).encode()

    return {
        f"{variant}_traces": post(
            port, "/v1/traces", body(traces_payload(sx, variant, now)), token=token
        ),
        f"{variant}_logs": post(
            port, "/v1/logs", body(logs_payload(sx, now)), token=token
        ),
        f"{variant}_metrics_delta_2": post(
            port,
            "/v1/metrics",
            body(metrics_payload(sx, variant, now, now - 2_000_000_000, 2, first=True)),
            token=token,
        ),
        f"{variant}_metrics_delta_3": post(
            port,
            "/v1/metrics",
            body(
                metrics_payload(sx, variant, now + 1_000_000_000, now, 3, first=False)
            ),
            token=token,
        ),
    }


def probe(raw: str) -> str:
    return raw.splitlines()[1] if "\n" in raw else raw


def cumulative_points(lines: list[dict], name: str) -> list[dict]:
    points = []
    for line in lines:
        for rm in line.get("resourceMetrics", []):
            for sm in rm.get("scopeMetrics", []):
                for m in sm.get("metrics", []):
                    if m.get("name") == name and "sum" in m:
                        for dp in m["sum"].get("dataPoints", []):
                            points.append(
                                {
                                    "temporality": m["sum"].get(
                                        "aggregationTemporality"
                                    ),
                                    "value": int(dp.get("asInt", 0)),
                                }
                            )
    return points


def token_file(directory: Path) -> Path:
    """Write the synthetic ingest token the way pc delivers it: a read-only file, no trailing newline."""
    path = directory / "otel_ingest_token"
    path.write_text(TOKEN, encoding="utf-8")
    path.chmod(0o444)
    return path


def start_collector(tag: str, role: str, config: Path, *extra: str) -> None:
    docker(
        "run",
        "-d",
        "--rm",
        "--name",
        f"{tag}-{role}",
        "--network",
        tag,
        *extra,
        "-v",
        f"{config}:/etc/otelcol/config.yaml:ro",
        otelcol_image(),
        "--config=/etc/otelcol/config.yaml",
    )


def run(config: Path = CONFIG) -> dict:
    tag = f"pchub-replay-{os.getpid()}"
    work = Path(tempfile.mkdtemp(prefix="pchub-replay-"))
    out_dir = work / "out"
    out_dir.mkdir()
    out_dir.chmod(0o777)
    front_cfg = work / "config.yaml"
    shutil.copyfile(config, front_cfg)
    front_cfg.chmod(0o644)
    report: dict = {"image": otelcol_image(), "config": config.name}
    try:
        docker("network", "create", tag)
        start_collector(
            tag,
            "sink",
            FIXTURES / "sink-config.yaml",
            "--network-alias",
            "lgtm",
            "-v",
            f"{out_dir}:/out",
        )
        start_collector(
            tag,
            "front",
            front_cfg,
            "--network-alias",
            "front",
            "-p",
            "127.0.0.1::4318",
            "-v",
            f"{token_file(work)}:/run/secrets/otel_ingest_token:ro",
        )
        start_collector(
            tag,
            "client",
            FIXTURES / "client-config.yaml",
            "-p",
            "127.0.0.1::4318",
            "-e",
            f"REPLAY_INGEST_TOKEN={TOKEN}",
        )
        port = published_port(f"{tag}-front", 4318)
        client_port = published_port(f"{tag}-client", 4318)
        wait_ready(port, TOKEN)
        wait_ready(client_port, None)

        statuses = send_all(port, "j", TOKEN)
        statuses.update(send_all(client_port, "p", None))
        empty = b'{"resourceLogs":[]}'
        rejections = {
            "no_token": post(port, "/v1/logs", empty, token=None),
            "wrong_token": post(port, "/v1/logs", empty, token="wrong" + "-token"),
            "malformed": post(port, "/v1/logs", b'{"resourceLogs": [ nope'),
            "oversized": post(
                port,
                "/v1/logs",
                b'{"resourceLogs":[],"pad":"' + b"x" * (6 * 1024 * 1024) + b'"}',
            ),
        }
        sink = out_dir / "sink.jsonl"
        text = ""
        deadline = time.time() + 60
        while time.time() < deadline:
            text = sink.read_text(encoding="utf-8") if sink.exists() else ""
            if (
                all(text.count(f"replay.delta.{v}") >= 2 for v in VARIANTS)
                and text.count("resourceLogs") >= 2
            ):
                break
            time.sleep(1)
        lines = [json.loads(line) for line in text.splitlines() if line.strip()]

        surface_report: dict[str, str] = {}
        for variant in VARIANTS:
            for name, raw in surfaces(variant).items():
                key = f"{variant}.{name}"
                if probe(raw) in text:
                    surface_report[key] = "leaked"
                elif name in DROPPED_SURFACES:
                    carrier = (
                        f"link-carrier-{variant}"
                        if name == "linkattr"
                        else f"replay.exemplar.carrier.{variant}"
                    )
                    surface_report[key] = (
                        "stored-without-secret" if carrier in text else "dropped"
                    )
                else:
                    surface_report[key] = "masked"
        cumulative = {
            v: cumulative_points(lines, f"replay.delta.{v}") for v in VARIANTS
        }
        checks = {
            "accepted_all_signals": all(v == 200 for v in statuses.values()),
            "marker_present": MARKER in text,
            "benign_value_survives": BENIGN["benign_value"] in text,
            "benign_lookalike_survives": BENIGN["benign_lookalike"] in text,
            "identity_survives": BENIGN["identity"] in text,
            "protobuf_ingress_delivered": "replay.delta.p" in text,
            "delta_2_plus_3_is_cumulative_5": all(
                any(c["temporality"] == 2 and c["value"] == 5 for c in pts)
                for pts in cumulative.values()
            ),
            "no_token_rejected": rejections["no_token"] == 401,
            "wrong_token_rejected": rejections["wrong_token"] == 401,
            "malformed_rejected": rejections["malformed"] == 400,
            "oversized_rejected": rejections["oversized"] in (400, 413),
            "unmaskable_carriers_dropped": all(
                surface_report[f"{v}.{n}"] == "dropped"
                for v in VARIANTS
                for n in DROPPED_SURFACES
            ),
        }

        # Backend rejection: with the sink gone the front still accepts (the sending queue retries). Retry
        # messages are info-level, below the configured `warn`, so they are not asserted here. Nothing the
        # front logs (including the transform/limiter errors above) may carry payload values.
        docker("rm", "-f", f"{tag}-sink", check=False)
        down_body = json.dumps(logs_payload(surfaces("b"), time.time_ns())).encode()
        rejections["backend_down"] = post(port, "/v1/logs", down_body)
        time.sleep(8)
        logs = docker("logs", f"{tag}-front", check=False)
        diagnostics = logs.stdout + logs.stderr
        checks["backend_down_accepted_and_queued"] = rejections["backend_down"] == 200
        checks["diagnostics_free_of_secrets"] = not any(
            probe(raw) in diagnostics
            for v in (*VARIANTS, "b")
            for raw in surfaces(v).values()
        )
        leaked = sorted(
            k
            for k, v in surface_report.items()
            if v in ("leaked", "stored-without-secret")
        )
        report.update(
            {
                "statuses": statuses,
                "rejections": rejections,
                "cumulative_points": cumulative,
                "surfaces": surface_report,
                "checks": checks,
                "leaked": leaked,
                "ok": all(checks.values()) and not leaked,
            }
        )
        return report
    finally:
        for role in ("client", "front", "sink"):
            docker("rm", "-f", f"{tag}-{role}", check=False)
        docker("network", "rm", tag, check=False)
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    config = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else CONFIG
    report = run(config)
    sys.stdout.write(json.dumps(report, indent=1, sort_keys=True) + "\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
