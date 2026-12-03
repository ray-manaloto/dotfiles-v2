"""Offline three-signal replay through the pinned pc Hub collector (dotfiles-v2 #285 wave 1a, blocker 6).

Runs the committed docker/pc-hub/otelcol/config.yaml unchanged in the pinned
otel/opentelemetry-collector-contrib image, on a private Docker network, with:

- a second pinned-collector container answering as `lgtm`, writing every export to a file;
- a third pinned-collector container acting as a client that re-sends OTLP as protobuf.

It then, once over OTLP/HTTP JSON (`j`) and once over protobuf through the client (`p`):

- sends one request per case from `mask_cases.py` (one field or one key shape per record, one
  unique scope name per case) and compares the stored record with the expected record, field by
  field: the masked value is present, every retained control is present, nothing else changed;
- counts policy drops (span links; attribute-key collisions) and requires a sibling record in
  the same request to arrive, so a drop is never confused with a failed OTLP request or a lost one;
- sends delta sums 2 then 3 and expects a cumulative 5 at the sink;
- probes rejection cases: no token, wrong token, malformed body, oversized body, backend down.

Prints one JSON report on stdout and exits 0 only when nothing leaks and every check passes.
Standard library only; run with `python3 -I -B [config.yaml]`. Needs a reachable Docker daemon.
Secrets are assembled from pieces so secret scanners do not flag this file.
"""

from __future__ import annotations

import json
import secrets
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
sys.path.insert(0, str(FIXTURES))

import mask_cases  # noqa: E402

MARKER = mask_cases.MARKER
TOKEN = "replay" + "-ingest-" + "token-not-real"
HOP_TOKEN = "replay" + "-hop-" + "token-not-real"
VARIANTS = ("j", "p")
probe = mask_cases.probe


def otelcol_image() -> str:
    sys.path.insert(0, str(REPO_ROOT / "unix" / "home" / ".config" / "mise" / "lib"))
    from pc_hub.config import OTELCOL_IMAGE

    return OTELCOL_IMAGE


def kv(k: str, v: dict) -> dict:
    return {"key": k, "value": v}


def surfaces(variant: str) -> dict[str, str]:
    """A few synthetic secrets for the rejection, diagnostics and boot fixtures."""
    sec = mask_cases.Secrets(variant)
    return {
        name: sec.make("gh", name)
        for name in ("resattr", "logbody", "logbodymap", "logbodylist")
    }


def logs_payload(sx: dict[str, str], now_ns: int) -> dict:
    """One logs request carrying a string, a map and a list body (the list body needs the cache path)."""

    def rec(body: dict) -> dict:
        return {"timeUnixNano": str(now_ns), "severityNumber": 9, "body": body}

    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [
                        kv("service.name", {"stringValue": "replay-harness"}),
                        kv("token.res", {"stringValue": sx["resattr"]}),
                    ]
                },
                "scopeLogs": [
                    {
                        "scope": {"name": "replay"},
                        "logRecords": [
                            rec({"stringValue": f"tool output {sx['logbody']}"}),
                            rec(
                                {
                                    "kvlistValue": {
                                        "values": [
                                            kv(
                                                "tool.args",
                                                {"stringValue": sx["logbodymap"]},
                                            )
                                        ]
                                    }
                                }
                            ),
                            rec(
                                {
                                    "arrayValue": {
                                        "values": [
                                            {"stringValue": "argv"},
                                            {"stringValue": sx["logbodylist"]},
                                        ]
                                    }
                                }
                            ),
                        ],
                    }
                ],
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
    first: bool = False,
) -> dict:
    """A delta-sum request (`first` and `sx` are accepted for the boot fixture and unused)."""
    del sx, first
    point = {
        "startTimeUnixNano": str(start_ns),
        "timeUnixNano": str(now_ns),
        "asInt": str(value),
        "attributes": [kv("model", {"stringValue": "replay-model"})],
    }
    metric = {
        "name": f"replay.delta.{variant}",
        "unit": "1",
        "sum": {
            "aggregationTemporality": 1,
            "isMonotonic": True,
            "dataPoints": [point],
        },
    }
    return {
        "resourceMetrics": [
            {
                "resource": {
                    "attributes": [
                        kv("service.name", {"stringValue": "replay-harness"})
                    ]
                },
                "scopeMetrics": [{"scope": {"name": "replay"}, "metrics": [metric]}],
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
    if args and args[0] == "run":
        args = ("run", "-e", "container=docker", *args[1:])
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


def send_cases(
    port: int, variant: str, token: str | None, now: int
) -> tuple[dict[str, int], list[mask_cases.Case], mask_cases.Secrets]:
    """One request per case. Returns the HTTP status per case id."""
    cases, sec = mask_cases.build_cases(variant)
    statuses: dict[str, int] = {}
    for case in cases:
        body = json.dumps(
            mask_cases.encode(case.signal, [r.spec for r in case.records], now)
        ).encode()
        path = {"traces": "/v1/traces", "logs": "/v1/logs", "metrics": "/v1/metrics"}[
            case.signal
        ]
        statuses[case.cid] = post(port, path, body, token=token)
    return statuses, cases, sec


def send_delta(port: int, variant: str, token: str | None, now: int) -> dict[str, int]:
    out = {}
    for label, (start, end, value) in {
        "delta_2": (now - 2_000_000_000, now, 2),
        "delta_3": (now, now + 1_000_000_000, 3),
    }.items():
        payload = metrics_payload({}, variant, end, start, value)
        out[f"{variant}_metrics_{label}"] = post(
            port, "/v1/metrics", json.dumps(payload).encode(), token=token
        )
    return out


def diff(path: str, got: object, want: object, out: list[str]) -> None:
    """Collect the leaf paths where `got` differs from `want` (values are synthetic, safe to print)."""
    if isinstance(want, dict) and isinstance(got, dict):
        for key in sorted(set(want) | set(got)):
            if key not in got:
                out.append(f"{path}.{key}: missing (want {want[key]!r})")
            elif key not in want:
                out.append(f"{path}.{key}: unexpected {got[key]!r}")
            else:
                diff(f"{path}.{key}", got[key], want[key], out)
    elif got != want:
        out.append(f"{path}: got {got!r} want {want!r}")


def evaluate(
    variant: str,
    cases: list[mask_cases.Case],
    sec: mask_cases.Secrets,
    statuses: dict[str, int],
    lines: dict[str, list[dict]],
    text: str,
) -> dict:
    """Per-field verdicts, policy-drop counts and unexpected records for one variant."""
    stored: dict[str, dict[str, list[dict]]] = {}
    for signal, signal_lines in lines.items():
        for rec in mask_cases.sink_records(signal, signal_lines):
            tag = mask_cases.tag_of(signal, rec)
            if tag is not None:
                stored.setdefault(signal, {}).setdefault(tag, []).append(rec)
    verdicts: dict[str, str] = {}
    details: dict[str, list[str]] = {}
    policy_drops: list[str] = []
    expected_tags: set[tuple[str, str]] = set()
    for case in cases:
        status_ok = statuses[case.cid] == 200
        for exp in case.records:
            key = f"{variant}.{case.cid}" + (
                ""
                if exp.tag == f"{variant}-{case.cid}"
                else "#" + exp.tag.rsplit("-", 1)[-1]
            )
            found = stored.get(exp.signal, {}).get(exp.tag, [])
            leaked = any(probe(raw) in text for raw in [])  # filled below per record
            del leaked
            if not status_ok:
                verdicts[key] = "request_failed"
                details[key] = [f"HTTP {statuses[case.cid]}"]
                continue
            if exp.policy == "drop":
                if found:
                    verdicts[key] = "not_dropped"
                else:
                    verdicts[key] = "dropped"
                    policy_drops.append(f"{variant}.{case.cid}:{case.reason}")
                continue
            expected_tags.add((exp.signal, exp.tag))
            if not found:
                verdicts[key] = "missing"
                continue
            if len(found) != 1:
                verdicts[key] = "duplicated"
                continue
            want = mask_cases.expected(exp.signal, exp.spec, sec)
            if exp.override is not None:
                exp.override(want)
            problems: list[str] = []
            diff("record", found[0], want, problems)
            if problems:
                verdicts[key] = "mismatch"
                details[key] = problems
            else:
                verdicts[key] = (
                    "masked" if exp.tag.endswith("sibling") is False else "retained"
                )
    # Drops must be counted exactly: every non-expected tag at the sink is a defect.
    unexpected = sorted(
        f"{signal}:{tag}"
        for signal, by_tag in stored.items()
        for tag in by_tag
        if tag.split("-", 1)[0] == variant
        and (signal, tag) not in expected_tags
        and not any(
            exp.tag == tag and exp.policy == "drop" and signal == exp.signal
            for case in cases
            for exp in case.records
        )
    )
    dropped_but_stored = sorted(
        f"{signal}:{tag}"
        for case in cases
        for exp in case.records
        if exp.policy == "drop"
        for signal in (exp.signal,)
        for tag in (exp.tag,)
        if tag in stored.get(signal, {})
    )
    secret_leaks = sorted(
        {
            name
            for name, raw in zip(
                (f"s{i}" for i in range(len(sec.raws()))), sec.raws(), strict=True
            )
            if probe(raw) in text
        }
    )
    return {
        "verdicts": verdicts,
        "details": details,
        "policy_drops": sorted(policy_drops),
        "unexpected": unexpected,
        "dropped_but_stored": dropped_but_stored,
        "secret_leaks": secret_leaks,
    }


def read_sink(sink: Path, wanted: dict[str, set[str]], deadline_s: float = 60) -> str:
    """Poll the sink file until every non-dropped tag of each signal arrived (or time is up)."""
    text = ""
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        text = sink.read_text(encoding="utf-8") if sink.exists() else ""
        if all(all(tag in text for tag in tags) for tags in wanted.values()) and all(
            text.count(f"replay.delta.{v}") >= 2 for v in VARIANTS
        ):
            break
        time.sleep(1)
    return text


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


def hop_token_file(directory: Path) -> Path:
    """Write the distinct synthetic downstream credential as a read-only secret file."""
    path = directory / "otel_hop_token"
    path.unlink(missing_ok=True)
    path.write_text(HOP_TOKEN, encoding="utf-8")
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
    tag = f"pchub-replay-{secrets.token_hex(8)}"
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
            "-p",
            "127.0.0.1::4318",
            "-v",
            f"{out_dir}:/out",
            "-v",
            f"{hop_token_file(work)}:/run/secrets/otel_hop_token:ro",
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
            "-v",
            f"{work / 'otel_hop_token'}:/run/secrets/otel_hop_token:ro",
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
        sink_port = published_port(f"{tag}-sink", 4318)
        if not sink_port:
            raise RuntimeError("downstream auth fixture did not publish its probe port")
        wait_ready(sink_port, HOP_TOKEN)
        producer_at_hop = post(sink_port, "/v1/logs", b'{"resourceLogs":[]}')
        hop_at_hop = post(
            sink_port, "/v1/logs", b'{"resourceLogs":[]}', token=HOP_TOKEN
        )
        report["hop_auth_status"] = {
            "producer_token": producer_at_hop,
            "hop_token": hop_at_hop,
        }
        wait_ready(port, TOKEN)
        wait_ready(client_port, None)

        now = time.time_ns()
        per_variant: dict[str, tuple] = {}
        delta_statuses: dict[str, int] = {}
        for variant, target, token in (("j", port, TOKEN), ("p", client_port, None)):
            per_variant[variant] = send_cases(target, variant, token, now)
            delta_statuses.update(send_delta(target, variant, token, now))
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
        wanted: dict[str, set[str]] = {"traces": set(), "logs": set(), "metrics": set()}
        for variant in VARIANTS:
            for case in per_variant[variant][1]:
                for exp in case.records:
                    if exp.policy != "drop":
                        wanted[exp.signal].add(exp.tag)
        sink = out_dir / "sink.jsonl"
        text = read_sink(sink, {k: v for k, v in wanted.items()})
        all_lines = [json.loads(line) for line in text.splitlines() if line.strip()]
        by_signal = {
            "traces": [ln for ln in all_lines if "resourceSpans" in ln],
            "logs": [ln for ln in all_lines if "resourceLogs" in ln],
            "metrics": [ln for ln in all_lines if "resourceMetrics" in ln],
        }

        variants_report = {
            variant: evaluate(
                variant,
                per_variant[variant][1],
                per_variant[variant][2],
                per_variant[variant][0],
                by_signal,
                text,
            )
            for variant in VARIANTS
        }
        cumulative = {
            v: cumulative_points(by_signal["metrics"], f"replay.delta.{v}")
            for v in VARIANTS
        }
        verdicts = {
            k: v for r in variants_report.values() for k, v in r["verdicts"].items()
        }
        expected_drops = {
            f"{variant}.{case.cid}:{case.reason}"
            for variant in VARIANTS
            for case in per_variant[variant][1]
            if any(e.policy == "drop" for e in case.records)
        }
        actual_drops = {d for r in variants_report.values() for d in r["policy_drops"]}
        statuses = {
            f"{v}.{cid}": st for v in VARIANTS for cid, st in per_variant[v][0].items()
        }
        statuses.update(delta_statuses)
        good = {"masked", "retained", "dropped"}
        checks = {
            "every_case_request_accepted": all(st == 200 for st in statuses.values()),
            "every_field_masked_or_dropped_as_expected": all(
                v in good for v in verdicts.values()
            ),
            "policy_drop_count_exact": expected_drops == actual_drops,
            "no_dropped_record_stored": all(
                not r["dropped_but_stored"] for r in variants_report.values()
            ),
            "no_unexpected_records": all(
                not r["unexpected"] for r in variants_report.values()
            ),
            "no_secret_anywhere_in_sink": all(
                not r["secret_leaks"] for r in variants_report.values()
            ),
            "marker_present": MARKER in text,
            "protobuf_ingress_delivered": "replay.delta.p" in text,
            "delta_2_plus_3_is_cumulative_5": all(
                any(c["temporality"] == 2 and c["value"] == 5 for c in pts)
                for pts in cumulative.values()
            ),
            "no_token_rejected": rejections["no_token"] == 401,
            "wrong_token_rejected": rejections["wrong_token"] == 401,
            "producer_token_rejected_by_hop": producer_at_hop == 401,
            "hop_token_accepted_by_hop": hop_at_hop == 200,
            "malformed_rejected": rejections["malformed"] == 400,
            "oversized_rejected": rejections["oversized"] in (400, 413),
        }

        # Backend rejection: with the sink gone the front still accepts (the sending queue retries).
        # Nothing the front logs (including transform/limiter errors) may carry payload values.
        removed = docker("rm", "-f", f"{tag}-sink", check=False)
        if removed.returncode != 0:
            raise RuntimeError(f"remove backend sink failed: {removed.stderr[-500:]}")
        backend_sx = surfaces("b")
        down_body = json.dumps(logs_payload(backend_sx, time.time_ns())).encode()
        rejections["backend_down"] = post(port, "/v1/logs", down_body)
        time.sleep(8)
        logs = docker("logs", f"{tag}-front", check=False)
        if logs.returncode != 0:
            raise RuntimeError(
                f"read front collector logs failed: {logs.stderr[-500:]}"
            )
        diagnostics = logs.stdout + logs.stderr
        checks["backend_down_accepted_and_queued"] = rejections["backend_down"] == 200
        all_raws = [raw for v in VARIANTS for raw in per_variant[v][2].raws()] + list(
            backend_sx.values()
        )
        checks["diagnostics_free_of_secrets"] = not any(
            probe(raw) in diagnostics for raw in all_raws
        )
        counts = {
            "cases": sum(len(per_variant[v][1]) for v in VARIANTS),
            "records_expected_stored": sum(
                1 for v in verdicts.values() if v in ("masked", "retained")
            ),
            "policy_drops": len(actual_drops),
        }
        report.update(
            {
                "statuses": statuses,
                "rejections": rejections,
                "cumulative_points": cumulative,
                "counts": counts,
                "policy_drops": sorted(actual_drops),
                "fields": dict(sorted(verdicts.items())),
                "details": {
                    k: v
                    for r in variants_report.values()
                    for k, v in r["details"].items()
                },
                "unexpected": [
                    x for r in variants_report.values() for x in r["unexpected"]
                ],
                "checks": checks,
                "ok": all(checks.values()),
            }
        )
        return report
    finally:
        try:
            cleanup_project(tag)
        finally:
            shutil.rmtree(work, ignore_errors=True)


def cleanup_project(tag: str) -> None:
    resources = [
        (["ps", "-aq", "--filter", f"name=^/{tag}-{role}$"], ["rm", "-f"])
        for role in ("client", "front", "sink")
    ]
    resources.append(
        (["network", "ls", "-q", "--filter", f"name=^{tag}$"], ["network", "rm"])
    )
    errors = []
    for lookup, remove in resources:
        try:
            ids = docker(*lookup).stdout.split()
            if ids:
                docker(*remove, *ids)
                if docker(*lookup).stdout.split():
                    raise RuntimeError("resource still present")
        except (subprocess.CalledProcessError, RuntimeError) as exc:
            errors.append(str(exc))
    if errors:
        raise RuntimeError("replay cleanup failed: " + "; ".join(errors))


def main() -> int:
    config = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else CONFIG
    report = run(config)
    sys.stdout.write(json.dumps(report, indent=1, sort_keys=True) + "\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
