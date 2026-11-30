"""Offline three-signal replay through the pinned pc Hub collector (dotfiles-v2 #285 wave 1a).

Runs the committed docker/pc-hub/otelcol/config.yaml unchanged in the pinned
otel/opentelemetry-collector-contrib image, with a second pinned-collector container answering
as `lgtm` on a private Docker network and writing every export to a file. It then:

- seeds a unique synthetic secret on every surface of the plan's redaction-gap list, plus
  benign values and an identity attribute that must survive;
- sends OTLP/HTTP JSON for traces, metrics and logs with the test ingest token;
- sends delta sums 2 then 3 and expects a cumulative 5 at the sink;
- probes rejection cases (no token, wrong token, malformed body, oversized body).

Prints one JSON report on stdout and exits 0 only when every surface is masked and every
check passes. Standard library only; run with `python3 -I -B`. Needs a reachable Docker daemon.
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
SINK_CONFIG = Path(__file__).resolve().parent / "sink-config.yaml"
MARKER = "[REDACTED-SECRET]"
TOKEN = "replay" + "-ingest-" + "token-not-real"


def _image() -> str:
    sys.path.insert(0, str(REPO_ROOT / "unix" / "home" / ".config" / "mise" / "lib"))
    from pc_hub.config import OTELCOL_IMAGE

    return OTELCOL_IMAGE


def secret(tag: str) -> str:
    """Unique GitHub-PAT-shaped synthetic secret: `ghp_` + 36 alphanumerics, tagged per surface."""
    body = (tag.replace("_", "").replace("-", "") + "Zq9Xw7Vb" * 6)[:36]
    return "gh" + "p_" + body


def pem(tag: str) -> str:
    head = "-----BEGIN " + "PRIVATE KEY-----"
    tail = "-----END " + "PRIVATE KEY-----"
    body = (tag + "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" * 4)[:128]
    return f"{head}\n{body[:64]}\n{body[64:]}\n{tail}"


SURFACES: dict[str, str] = {
    name: secret(name)
    for name in (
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
        "linkattr",
        "logbody",
        "logattr",
        "lognested",
        "logkey",
        "dpattr",
        "exemplarattr",
        "metricname",
        "metricdesc",
    )
}
SURFACES["logpem"] = pem("logpem")
# Surfaces OTTL in otelcol-contrib v0.166.0 cannot address (no span-link or exemplar context),
# so neither redaction nor transform can mask them. `ok` stays false while they leak; the
# B2 producer gate (#285 wave 2) must prove producers never emit them or block them first.
KNOWN_GAPS = {
    "linkattr": "span link attributes: no OTTL span-link context in v0.166.0",
    "exemplarattr": "exemplar filtered attributes: datapoint.exemplars is not maskable in OTTL",
}
BENIGN = {
    "benign_lookalike": "gh" + "p_short",
    "benign_value": "ordinary-value-7731",
    "identity": "replay-user@example.invalid",
}


def s(v: str) -> dict:
    return {"stringValue": v}


def kv(k: str, v: dict) -> dict:
    return {"key": k, "value": v}


def resource() -> dict:
    return {
        "attributes": [
            kv("service.name", s("replay-harness")),
            kv("user.email", s(BENIGN["identity"])),
            kv("token.res", s(SURFACES["resattr"])),
        ]
    }


def scope() -> dict:
    return {
        "name": "replay",
        "attributes": [kv("token.scope", s(SURFACES["scopeattr"]))],
    }


def traces_payload(now_ns: int) -> dict:
    span = {
        "traceId": "5b8efff798038103d269b633813fc60c",
        "spanId": "eee19b7ec3c1b174",
        "name": "op " + SURFACES["spanname"],
        "kind": 1,
        "startTimeUnixNano": str(now_ns - 1_000_000),
        "endTimeUnixNano": str(now_ns),
        "attributes": [
            kv("token.span", s(SURFACES["spanattr"])),
            kv("plain", s(BENIGN["benign_value"])),
            kv("lookalike", s(BENIGN["benign_lookalike"])),
            kv(
                "nested",
                {"kvlistValue": {"values": [kv("inner", s(SURFACES["spannested"]))]}},
            ),
            kv("listed", {"arrayValue": {"values": [s(SURFACES["spanlist"])]}}),
            kv("k-" + SURFACES["spankey"], s("v")),
        ],
        "events": [
            {
                "timeUnixNano": str(now_ns),
                "name": "ev " + SURFACES["eventname"],
                "attributes": [kv("token.event", s(SURFACES["eventattr"]))],
            }
        ],
        "links": [
            {
                "traceId": "0af7651916cd43dd8448eb211c80319c",
                "spanId": "b7ad6b7169203331",
                "attributes": [kv("token.link", s(SURFACES["linkattr"]))],
            }
        ],
        "status": {"code": 2, "message": "failed " + SURFACES["statusmsg"]},
    }
    return {
        "resourceSpans": [
            {
                "resource": resource(),
                "scopeSpans": [{"scope": scope(), "spans": [span]}],
            }
        ]
    }


def logs_payload(now_ns: int) -> dict:
    records = [
        {
            "timeUnixNano": str(now_ns),
            "severityNumber": 9,
            "body": s(
                "tool output " + SURFACES["logbody"] + " " + BENIGN["benign_value"]
            ),
            "attributes": [
                kv("token.log", s(SURFACES["logattr"])),
                kv(
                    "nested",
                    {
                        "kvlistValue": {
                            "values": [kv("inner", s(SURFACES["lognested"]))]
                        }
                    },
                ),
                kv("k-" + SURFACES["logkey"], s("v")),
                kv("event.name", s("replay.log")),
            ],
        },
        {
            "timeUnixNano": str(now_ns),
            "severityNumber": 9,
            "body": s(SURFACES["logpem"]),
        },
    ]
    return {
        "resourceLogs": [
            {
                "resource": resource(),
                "scopeLogs": [{"scope": scope(), "logRecords": records}],
            }
        ]
    }


def metrics_payload(
    now_ns: int, start_ns: int, value: int, *, with_exemplar: bool
) -> dict:
    point: dict = {
        "startTimeUnixNano": str(start_ns),
        "timeUnixNano": str(now_ns),
        "asInt": str(value),
        "attributes": [
            kv("model", s("replay-model")),
            kv("token.dp", s(SURFACES["dpattr"])),
        ],
    }
    if with_exemplar:
        point["exemplars"] = [
            {
                "timeUnixNano": str(now_ns),
                "asInt": str(value),
                "filteredAttributes": [kv("token.ex", s(SURFACES["exemplarattr"]))],
            }
        ]
    metrics = [
        {
            "name": "replay.delta.count",
            "unit": "1",
            "sum": {
                "aggregationTemporality": 1,
                "isMonotonic": True,
                "dataPoints": [point],
            },
        },
        {
            "name": "replay.names." + SURFACES["metricname"],
            "description": "desc " + SURFACES["metricdesc"],
            "gauge": {"dataPoints": [{"timeUnixNano": str(now_ns), "asInt": "1"}]},
        },
    ]
    return {
        "resourceMetrics": [
            {
                "resource": resource(),
                "scopeMetrics": [{"scope": scope(), "metrics": metrics}],
            }
        ]
    }


def post(
    port: int,
    path: str,
    body: bytes,
    *,
    token: str | None = TOKEN,
    ctype: str = "application/json",
) -> int:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=body, method="POST"
    )
    req.add_header("Content-Type", ctype)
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


def run(config: Path = CONFIG) -> dict:
    image = _image()
    tag = f"pchub-replay-{os.getpid()}"
    work = Path(tempfile.mkdtemp(prefix="pchub-replay-"))
    out_dir = work / "out"
    out_dir.mkdir()
    out_dir.chmod(0o777)
    front_cfg = work / "config.yaml"
    shutil.copyfile(config, front_cfg)
    front_cfg.chmod(0o644)
    report: dict = {
        "image": image,
        "config": str(config.relative_to(REPO_ROOT))
        if config.is_relative_to(REPO_ROOT)
        else str(config),
    }
    try:
        docker("network", "create", tag)
        docker(
            "run",
            "-d",
            "--rm",
            "--name",
            f"{tag}-sink",
            "--network",
            tag,
            "--network-alias",
            "lgtm",
            "-v",
            f"{SINK_CONFIG}:/etc/otelcol/config.yaml:ro",
            "-v",
            f"{out_dir}:/out",
            image,
            "--config=/etc/otelcol/config.yaml",
        )
        docker(
            "run",
            "-d",
            "--rm",
            "--name",
            f"{tag}-front",
            "--network",
            tag,
            "-p",
            "127.0.0.1::4318",
            "-e",
            f"PC_HUB_OTEL_INGEST_TOKEN={TOKEN}",
            "-v",
            f"{front_cfg}:/etc/otelcol/config.yaml:ro",
            image,
            "--config=/etc/otelcol/config.yaml",
        )
        port = int(
            docker("port", f"{tag}-front", "4318")
            .stdout.strip()
            .splitlines()[0]
            .rsplit(":", 1)[1]
        )
        deadline = time.time() + 60
        while True:
            try:
                if post(port, "/v1/logs", b'{"resourceLogs":[]}') == 200:
                    break
            except urllib.error.URLError, ConnectionError, OSError:
                pass
            if time.time() > deadline:
                raise RuntimeError("front collector never became ready")
            time.sleep(0.5)

        now = time.time_ns()
        statuses = {
            "traces": post(
                port, "/v1/traces", json.dumps(traces_payload(now)).encode()
            ),
            "logs": post(port, "/v1/logs", json.dumps(logs_payload(now)).encode()),
            "metrics_delta_2": post(
                port,
                "/v1/metrics",
                json.dumps(
                    metrics_payload(now, now - 2_000_000_000, 2, with_exemplar=True)
                ).encode(),
            ),
            "metrics_delta_3": post(
                port,
                "/v1/metrics",
                json.dumps(
                    metrics_payload(now + 1_000_000_000, now, 3, with_exemplar=False)
                ).encode(),
            ),
        }
        rejections = {
            "no_token": post(port, "/v1/logs", b'{"resourceLogs":[]}', token=None),
            "wrong_token": post(
                port, "/v1/logs", b'{"resourceLogs":[]}', token="wrong" + "-token"
            ),
            "malformed": post(port, "/v1/logs", b'{"resourceLogs": [ nope'),
            "oversized": post(
                port,
                "/v1/logs",
                b'{"resourceLogs":[],"pad":"' + b"x" * (6 * 1024 * 1024) + b'"}',
            ),
        }
        sink = out_dir / "sink.jsonl"
        text = ""
        deadline = time.time() + 45
        while time.time() < deadline:
            text = sink.read_text(encoding="utf-8") if sink.exists() else ""
            if (
                all(
                    m in text
                    for m in ("resourceSpans", "resourceLogs", "replay.delta.count")
                )
                and text.count("replay.delta.count") >= 2
            ):
                break
            time.sleep(1)
        lines = [json.loads(line) for line in text.splitlines() if line.strip()]

        surfaces = {}
        for name, raw in SURFACES.items():
            probe = raw.splitlines()[1] if "\n" in raw else raw
            surfaces[name] = "leaked" if probe in text else "masked"
        cumulative = []
        for line in lines:
            for rm in line.get("resourceMetrics", []):
                for sm in rm.get("scopeMetrics", []):
                    for m in sm.get("metrics", []):
                        if m.get("name") == "replay.delta.count" and "sum" in m:
                            for dp in m["sum"].get("dataPoints", []):
                                cumulative.append(
                                    {
                                        "temporality": m["sum"].get(
                                            "aggregationTemporality"
                                        ),
                                        "value": int(dp.get("asInt", 0)),
                                    }
                                )
        checks = {
            "accepted_all_signals": all(v == 200 for v in statuses.values()),
            "marker_present": MARKER in text,
            "benign_value_survives": BENIGN["benign_value"] in text,
            "benign_lookalike_survives": BENIGN["benign_lookalike"] in text,
            "identity_survives": BENIGN["identity"] in text,
            "delta_2_plus_3_is_cumulative_5": any(
                c["temporality"] == 2 and c["value"] == 5 for c in cumulative
            ),
            "no_token_rejected": rejections["no_token"] == 401,
            "wrong_token_rejected": rejections["wrong_token"] == 401,
            "malformed_rejected": rejections["malformed"] == 400,
            "oversized_rejected": rejections["oversized"] in (400, 413),
        }
        logs = docker("logs", f"{tag}-front", check=False)
        diagnostics = logs.stdout + logs.stderr
        checks["diagnostics_free_of_secrets"] = not any(
            (raw.splitlines()[1] if "\n" in raw else raw) in diagnostics
            for raw in SURFACES.values()
        )
        report.update(
            {
                "statuses": statuses,
                "rejections": rejections,
                "cumulative_points": cumulative,
                "surfaces": surfaces,
                "checks": checks,
                "leaked": sorted(k for k, v in surfaces.items() if v == "leaked"),
                "known_gaps": KNOWN_GAPS,
                "ok": all(checks.values())
                and all(v == "masked" for v in surfaces.values()),
                "ok_except_known_gaps": all(checks.values())
                and sorted(k for k, v in surfaces.items() if v == "leaked")
                == sorted(KNOWN_GAPS),
            }
        )
        return report
    finally:
        for suffix in ("front", "sink"):
            docker("rm", "-f", f"{tag}-{suffix}", check=False)
        docker("network", "rm", tag, check=False)
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    config = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else CONFIG
    report = run(config)
    sys.stdout.write(json.dumps(report, indent=1, sort_keys=True) + "\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
