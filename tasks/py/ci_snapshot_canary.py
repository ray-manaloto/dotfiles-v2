"""Snapshot canary: probe snapshot.ubuntu.com from a hosted runner and keep one rolling issue.

``probe`` runs the repo's apt pre-flight (apt-snapshot-preflight.sh, inside the Dockerfile's pinned
ubuntu base so apt's own snapshot support and transport are used) and then downloads one ~5 MB pool
.deb at the pinned snapshot with curl, one JSON line per probe (the canary_probe record,
schemas/ci_health/canary_probe.schema.json; the generated model is checked in the tests). ``alert`` turns a round of probes into one rolling tracking issue.

Stdlib only: it runs under the hosted runner's system python3 (3.12).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSET_DIR = REPO_ROOT / "unix/home/.config/mise/assets/container"
DOCKERFILE = REPO_ROOT / "docker/ubuntu/Dockerfile"

WARN_BPS = 1_000_000  # below 1 MB/s: warn (the shepherd's bar; the guard calls healthy about 5 MB/s)
FAIL_BPS = 250_000  # below 250 kB/s: fail (a 224 MB apt phase then misses the 1200 s G19 deadline)
ATTEMPTS = 3  # three incomplete or non-200 probe downloads in a row fail the probe
PICK_MIN, PICK_MAX = 4_500_000, 5_500_000
HEALTHY_ROUNDS = 3  # consecutive non-failing rounds before the tracking issue closes
ISSUE_LABEL = "ci-health-canary"
ISSUE_TITLE = "CI health: snapshot.ubuntu.com canary failing (rolling tracking issue)"
STREAK_RE = re.compile(r"<!-- ci-health-canary streak=(\d+)(?: run=(\S+))? -->")
ARCHES = ("amd64", "arm64")
VERDICTS = ("pass", "warn", "fail", "error")

# Runs inside the container: pre-flight, then pick one pool .deb of about 5 MB from the base
# suite's main Packages index (deterministic for a pin: the first by package name).
CONTAINER_SCRIPT = r"""
set -u
conf=/assets/apt-snapshot.conf
t0="$(date +%s.%N)"
bash /assets/apt-snapshot-preflight.sh "$conf"
rc=$?
t1="$(date +%s.%N)"
echo "CANARY_PREFLIGHT_DONE $rc $(awk -v a="$t0" -v b="$t1" 'BEGIN { printf "%.3f", (b > a) ? b - a : 0 }')"
[ "$rc" -eq 0 ] || exit "$rc"
pin="$(sed -n 's/^APT::Snapshot "\([^"]*\)";$/\1/p' "$conf")"
o=(-c "$conf" -o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30
   -o Acquire::https::CaInfo=/etc/ssl/certs/ca-certificates.crt)
uri="$(apt-get "${o[@]}" --print-uris update 2>/dev/null \
  | sed -n "s/^'\([^']*\/${pin}\/dists\/[^'\/-]*\/main\/binary-[^'\/]*\/Packages[^']*\)'.*/\1/p" \
  | grep -v -e binary-all -e Packages.diff | head -n 1)"
[ -n "$uri" ] || { echo "CANARY_PICK_ERROR no main Packages uri" >&2; exit 3; }
tmp="$(mktemp -d)"; chmod 1777 "$tmp"
/usr/lib/apt/apt-helper "${o[@]}" download-file "$uri" "$tmp/${uri##*/}" >/dev/null 2>&1 \
  || { echo "CANARY_PICK_ERROR cannot fetch Packages index" >&2; exit 4; }
pick="$(/usr/lib/apt/apt-helper cat-file "$tmp/${uri##*/}" 2>/dev/null | awk -v lo="$PICK_MIN" -v hi="$PICK_MAX" '
  BEGIN { RS=""; FS="\n" }
  { p=""; s=0; f=""
    for (i=1;i<=NF;i++) { if ($i ~ /^Package: /) p=substr($i,10); if ($i ~ /^Size: /) s=substr($i,7)+0; if ($i ~ /^Filename: /) f=substr($i,11) }
    if (p != "" && f != "" && s >= lo && s <= hi) print p, s, f }' | sort | head -n 1)"
[ -n "$pick" ] || { echo "CANARY_PICK_ERROR no package of the probe size" >&2; exit 3; }
set -- $pick
echo "CANARY_PICK $3 $2"
echo "CANARY_BASE ${uri%%/dists/*}"
"""


def say(message: str) -> None:
    sys.stdout.write(message + "\n")


def timestamp_fields(now_ns: int | None = None) -> tuple[str, int]:
    ns = time.time_ns() if now_ns is None else now_ns
    sec, frac = divmod(ns, 1_000_000_000)
    stamp = datetime.fromtimestamp(sec, UTC).strftime("%Y%m%dT%H%M%S")
    return f"{stamp}.{frac:09d}+0000", ns


def classify_preflight(rc: int, output: str) -> tuple[str, int | None]:
    """Map the pre-flight's exit code and text to (failure_class, http_status)."""
    if rc == 0:
        return "none", None
    match = re.search(
        r"unavailable \(HTTP (\d{3})\)|not found \(HTTP (\d{3})\)", output
    )
    if match:
        status = int(match.group(1) or match.group(2))
        return ("http_5xx" if status >= 500 else "http_4xx"), status
    if re.search(r"unavailable \(timeout", output):
        return "timeout", None
    return "other", None


def verdict_for(
    preflight: dict[str, Any],
    throughput: dict[str, Any] | None,
    warn_bps: int,
    fail_bps: int,
    canary_error: str | None,
    upstream_error: str | None = None,
) -> tuple[str, list[str]]:
    reasons: list[str] = []
    if canary_error:
        return "error", [f"canary error (not an upstream signal): {canary_error}"]
    if upstream_error:
        return "fail", [
            f"snapshot unavailable after a passing pre-flight: {upstream_error}"
        ]
    if not preflight["ok"]:
        status = preflight["http_status"]
        detail = f"HTTP {status}" if status else preflight["failure_class"]
        return "fail", [f"apt pre-flight failed ({detail})"]
    if throughput is None:
        return "error", ["no throughput probe ran"]
    if not throughput["ok"]:
        codes = ",".join(str(a["http_status"]) for a in throughput["attempts"])
        return "fail", [
            f"{len(throughput['attempts'])} probe downloads failed in a row (HTTP {codes})"
        ]
    rate = throughput["bytes_per_s"]
    if rate < fail_bps:
        return "fail", [
            f"throughput {rate / 1000:.0f} kB/s is below the fail line {fail_bps / 1000:.0f} kB/s"
        ]
    if rate < warn_bps:
        reasons.append(
            f"throughput {rate / 1000:.0f} kB/s is below the warn line {warn_bps / 1000:.0f} kB/s"
        )
    if len(throughput["attempts"]) > 1:
        reasons.append(f"probe download needed {len(throughput['attempts'])} attempts")
    return ("warn" if reasons else "pass"), reasons


# --- probe ----------------------------------------------------------------------------------------


def ubuntu_base_ref(dockerfile: Path = DOCKERFILE) -> str:
    """The Dockerfile's digest-pinned ubuntu base (its first `FROM ubuntu:...@sha256:...` line)."""
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        match = re.match(r"FROM (ubuntu:\S+@sha256:[0-9a-f]{64})\b", line)
        if match:
            return match.group(1)
    raise RuntimeError(f"no digest-pinned 'FROM ubuntu:' line in {dockerfile}")


def parse_pick(output: str) -> tuple[str, int, str] | None:
    pick = re.search(r"^CANARY_PICK (\S+) (\d+)$", output, re.MULTILINE)
    base = re.search(r"^CANARY_BASE (\S+)$", output, re.MULTILINE)
    if not (pick and base):
        return None
    return pick.group(1), int(pick.group(2)), base.group(1)


def curl_attempt(url: str) -> dict[str, Any]:
    cmd = [
        "curl", "-sS", "-o", "/dev/null", "--connect-timeout", "20", "--max-time", "120",
        "-w", "%{http_code} %{size_download} %{time_total} %{speed_download}", url,
    ]  # fmt: skip
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    fields = proc.stdout.split()
    if len(fields) != 4:
        return {
            "http_status": 0, "bytes": 0, "seconds": 0.0, "bytes_per_s": 0,
            "curl_exit": proc.returncode,
        }  # fmt: skip
    code, size, secs, speed = fields
    return {
        "http_status": int(code), "bytes": int(size),
        "seconds": round(float(secs), 3), "bytes_per_s": int(float(speed)),
        "curl_exit": proc.returncode,
    }  # fmt: skip


def run_throughput(url: str, path: str, expected: int, pause: float) -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []
    rate = 0
    for n in range(ATTEMPTS):
        attempt = curl_attempt(url)
        attempts.append(attempt)
        if (
            attempt["http_status"] == 200
            and attempt["curl_exit"] == 0
            and attempt["bytes"] >= expected
        ):
            rate = attempt["bytes_per_s"]
            break
        if n + 1 < ATTEMPTS:
            time.sleep(pause)
    return {
        "ok": rate > 0,
        "url_path": path,
        "expected_bytes": expected,
        "bytes_per_s": rate,
        "attempts": attempts,
    }


def docker(args: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
    )


def probe(args: argparse.Namespace) -> int:
    pin = args.pin or ""
    stamp, stamp_ns = timestamp_fields()
    preflight = {
        "ok": False,
        "exit_code": -1,
        "duration_s": 0.0,
        "failure_class": "other",
        "http_status": None,
    }
    throughput: dict[str, Any] | None = None
    canary_error: str | None = None
    tmp = Path(tempfile.mkdtemp(prefix="ci-health-canary-"))
    upstream_error: str | None = None
    try:
        conf_text = (ASSET_DIR / "apt-snapshot.conf").read_text(encoding="utf-8")
        pinned = re.search(r'APT::Snapshot "([^"]+)"', conf_text)
        pin = args.pin or (pinned.group(1) if pinned else "")
        shutil.copy(
            ASSET_DIR / "apt-snapshot-preflight.sh", tmp / "apt-snapshot-preflight.sh"
        )
        (tmp / "apt-snapshot.conf").write_text(
            re.sub(r'APT::Snapshot "[^"]+"', f'APT::Snapshot "{pin}"', conf_text),
            encoding="utf-8",
        )
        base_ref = ubuntu_base_ref()
        platform = f"linux/{args.arch}"
        for attempt in range(
            3
        ):  # a Docker Hub hiccup is a canary error, not an upstream signal
            pulled = docker(["pull", "-q", "--platform", platform, base_ref], 300)
            if pulled.returncode == 0:
                break
            time.sleep(5 * (attempt + 1))
        else:
            raise RuntimeError(
                f"docker pull {base_ref.split('@')[0]} failed: {pulled.stderr.strip()[-200:]}"
            )
        env = {
            "APT_SNAPSHOT_PREFLIGHT_RETRIES": "3",
            "APT_SNAPSHOT_PREFLIGHT_DELAY_MAX": "5",
            "APT_SNAPSHOT_PREFLIGHT_TIMEOUT": "30",
            "PICK_MIN": str(PICK_MIN),
            "PICK_MAX": str(PICK_MAX),
        }
        cmd = [
            "run",
            "--rm",
            "--platform",
            platform,
            "-v",
            f"{tmp}:/assets:ro",
            "-v",
            "/etc/ssl/certs/ca-certificates.crt:/etc/ssl/certs/ca-certificates.crt:ro",
        ]
        for key, val in env.items():
            cmd += ["-e", f"{key}={val}"]
        cmd += [base_ref, "bash", "-c", CONTAINER_SCRIPT]
        ran = docker(cmd, 600)
        text = ran.stdout + "\n" + ran.stderr
        sys.stderr.write(text[-4000:])
        marker = re.search(
            r"^CANARY_PREFLIGHT_DONE (\d+) ([0-9.]+)$", ran.stdout, re.MULTILINE
        )
        if marker is None or ran.returncode not in (0, 1, 2, 3, 4):
            # docker itself failed (daemon, mount, exec): a runner problem, not a pre-flight result
            canary_error = (
                f"container did not reach the pre-flight (docker exit {ran.returncode})"
            )
        else:
            pre_rc = int(marker.group(1))
            klass, status = classify_preflight(pre_rc, text)
            preflight = {
                "ok": pre_rc == 0, "exit_code": pre_rc, "duration_s": float(marker.group(2)),
                "failure_class": klass, "http_status": status,
            }  # fmt: skip
            if pre_rc in (2, 3):
                canary_error = f"pre-flight setup error (exit {pre_rc})"
            elif pre_rc == 0 and ran.returncode == 4:
                upstream_error = "the snapshot did not serve the Packages index"
            elif pre_rc == 0 and ran.returncode != 0:
                canary_error = f"package selection failed (exit {ran.returncode})"
            elif pre_rc == 0:
                picked = parse_pick(ran.stdout)
                if picked is None:
                    canary_error = "container printed no CANARY_PICK line"
                else:
                    path, size, base = picked
                    throughput = run_throughput(
                        f"{base}/{path}", path, size, args.retry_pause
                    )
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        canary_error = str(exc)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    warn_bps = args.warn_bps if args.warn_bps is not None else WARN_BPS
    fail_bps = args.fail_bps if args.fail_bps is not None else FAIL_BPS
    verdict, reasons = verdict_for(
        preflight, throughput, warn_bps, fail_bps, canary_error, upstream_error
    )
    run_id, attempt_no = (
        os.environ.get("GITHUB_RUN_ID"),
        os.environ.get("GITHUB_RUN_ATTEMPT"),
    )
    errors: list[dict[str, Any]] = []
    if verdict in ("fail", "error"):
        code = (
            "ERR_TIMEOUT"
            if preflight["failure_class"] == "timeout"
            else "ERR_PRECONDITION_FAILED"
        )
        errors.append(
            {
                "code": "ERR_SUBPROCESS_FAILED" if verdict == "error" else code,
                "message": reasons[0],
            }
        )
    record = {
        "kind": "canary_probe", "timestamp": stamp, "timestamp_unix_ns": stamp_ns,
        "source": args.source, "arch": args.arch, "runner": args.runner, "pin": pin,
        "verdict": verdict, "reasons": reasons, "preflight": preflight, "throughput": throughput,
        "thresholds": {"warn_bytes_per_s": warn_bps, "fail_bytes_per_s": fail_bps},
        "run": {"run_id": run_id, "run_attempt": attempt_no or "1"} if run_id else None,
        "errors": errors,
        "returns": [{"code": "RET_OK" if verdict in ("pass", "warn") else "RET_PARTIAL", "message": verdict}],
    }  # fmt: skip
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n")
    emit_report(record)
    return 1 if verdict in ("fail", "error") else 0


def emit_report(record: dict[str, Any]) -> None:
    rate = record["throughput"]["bytes_per_s"] if record["throughput"] else 0
    line = (
        f"snapshot canary {record['arch']} ({record['runner']}) pin {record['pin']}: "
        f"{record['verdict']}, {rate / 1000:.0f} kB/s, pre-flight {record['preflight']['duration_s']:.1f}s"
    )
    reason = "; ".join(record["reasons"])
    level = {"warn": "warning", "fail": "error", "error": "error"}.get(
        record["verdict"]
    )
    if level:
        say(f"::{level} title=snapshot canary {record['verdict']}::{line}: {reason}")
    else:
        say(line)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(f"- {line}" + (f" ({reason})" if reason else "") + "\n")


# --- alert ----------------------------------------------------------------------------------------


def unreadable_record() -> dict[str, Any]:
    return {
        "arch": "unknown",
        "verdict": "error",
        "reasons": ["unreadable probe record"],
        "throughput": None,
        "preflight": {"failure_class": "unknown"},
    }


def normalize_record(raw: Any) -> dict[str, Any]:
    """Fill the fields the issue body reads; anything malformed becomes a failing record."""
    if (
        not isinstance(raw, dict)
        or raw.get("arch") not in ARCHES
        or raw.get("verdict") not in VERDICTS
    ):
        return unreadable_record()
    reasons, throughput, preflight = (
        raw.get("reasons") or [],
        raw.get("throughput"),
        raw.get("preflight") or {},
    )
    rate = (
        (throughput or {}).get("bytes_per_s", 0) if isinstance(throughput, dict) else 0
    )
    if (
        not isinstance(reasons, list)
        or not all(isinstance(x, str) for x in reasons)
        or not (throughput is None or isinstance(throughput, dict))
        or isinstance(rate, bool)
        or not isinstance(rate, (int, float))
        or not isinstance(preflight, dict)
        or not isinstance(preflight.get("failure_class", "-"), str)
    ):
        return unreadable_record()
    return {**raw, "reasons": reasons, "throughput": throughput, "preflight": preflight}


def load_round(directory: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in sorted(directory.rglob("*.jsonl")):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                records.append(normalize_record(json.loads(line)))
            except ValueError:
                records.append(unreadable_record())
    return records


def round_failed(records: list[dict[str, Any]], expected: int) -> bool:
    """A round fails when any probe failed or errored, or when probes are missing (a lost job)."""
    arches = {r["arch"] for r in records}
    return (
        len(arches) < expected
        or len(records) != len(arches)
        or any(r["verdict"] in ("fail", "error") for r in records)
    )


def render_body(
    records: list[dict[str, Any]],
    streak: int,
    failed: bool,
    now: str,
    run_url: str,
    run_key: str = "",
) -> str:
    rows = ["| arch | verdict | kB/s | pre-flight | detail |", "|---|---|---|---|---|"]
    for r in sorted(records, key=lambda r: r["arch"]):
        rate = (r["throughput"] or {}).get("bytes_per_s", 0) / 1000
        rows.append(
            f"| {r['arch']} | {r['verdict']} | {rate:.0f} | {r['preflight'].get('failure_class', '-')} | {'; '.join(r['reasons']) or '-'} |"
        )
    state = (
        "FAILING"
        if failed
        else f"recovering ({streak} of {HEALTHY_ROUNDS} healthy rounds; closes at {HEALTHY_ROUNDS})"
    )
    return (
        f"<!-- ci-health-canary streak={streak}{f' run={run_key}' if run_key else ''} -->\n"
        "Rolling tracking issue for the hosted snapshot.ubuntu.com canary "
        "(`.github/workflows/snapshot-canary.yml`). It closes itself after "
        f"{HEALTHY_ROUNDS} consecutive rounds without a failure.\n\n"
        f"State: **{state}** (updated {now}, [run]({run_url}))\n\n"
        + "\n".join(rows)
        + "\n"
    )


def gh_api(args: list[str], dry_run: bool) -> Any:
    if dry_run:
        say("DRY-RUN gh api " + " ".join(args))
        return []
    proc = subprocess.run(
        ["gh", "api", *args], capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh api {args[0]} failed: {proc.stderr.strip()[-300:]}")
    return json.loads(proc.stdout) if proc.stdout.strip() else None


def alert(args: argparse.Namespace) -> int:
    """At most two REST calls: list the open tracking issue, then create or update it."""
    records = load_round(Path(args.records_dir))
    failed = round_failed(records, args.expected)
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    run_key = os.environ.get("GITHUB_RUN_ID", "")
    run_url = f"https://github.com/{args.repo}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"
    listing = gh_api(
        [f"repos/{args.repo}/issues?state=open&labels={ISSUE_LABEL}&per_page=10"],
        args.dry_run,
    )
    issue = next((i for i in listing or [] if "pull_request" not in i), None)
    if issue is None:
        if not failed:
            say("healthy round, no open tracking issue")
            return 0
        body = render_body(records, 0, True, now, run_url, run_key)
        gh_api(
            [
                "-X",
                "POST",
                f"repos/{args.repo}/issues",
                "-f",
                f"title={ISSUE_TITLE}",
                "-f",
                f"body={body}",
                "-f",
                f"labels[]={ISSUE_LABEL}",
            ],
            args.dry_run,
        )
        say("opened the tracking issue")
        return 0
    match = STREAK_RE.search(issue.get("body") or "")
    previous = int(match.group(1)) if match else 0
    if not failed and run_key and match and match.group(2) == run_key and previous >= 1:
        say(f"run {run_key} already counted (streak {previous}); nothing to update")
        return 0
    counted = match.group(2) if match else None
    if (
        run_key.isdigit()
        and counted
        and counted.isdigit()
        and int(run_key) < int(counted)
    ):
        say(
            f"run {run_key} is older than the counted run {counted}; stale rerun ignored"
        )
        return 0
    streak = 0 if failed else previous + 1
    body = render_body(records, streak, failed, now, run_url, run_key)
    patch = [
        "-X",
        "PATCH",
        f"repos/{args.repo}/issues/{issue['number']}",
        "-f",
        f"body={body}",
    ]
    closing = not failed and streak >= HEALTHY_ROUNDS
    if closing:
        patch += ["-f", "state=closed", "-f", "state_reason=completed"]
    gh_api(patch, args.dry_run)
    say(
        "closed the tracking issue"
        if closing
        else f"updated the tracking issue (streak {streak})"
    )
    return 0


def pin_arg(value: str) -> str:
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", value):
        raise argparse.ArgumentTypeError("pin must look like 20261201T192657Z")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("probe")
    p.add_argument("--arch", required=True, choices=["amd64", "arm64"])
    p.add_argument("--runner", required=True)
    p.add_argument("--source", default="gha-hosted", choices=["gha-hosted", "pc"])
    p.add_argument("--out", required=True)
    p.add_argument(
        "--pin",
        type=pin_arg,
        help="override the pinned snapshot id (red-case proofs)",
    )
    p.add_argument("--warn-bps", type=int)
    p.add_argument("--fail-bps", type=int)
    p.add_argument(
        "--retry-pause",
        type=float,
        default=5.0,
        help="seconds between probe download attempts",
    )
    a = sub.add_parser("alert")
    a.add_argument("--records-dir", required=True)
    a.add_argument("--repo", required=True)
    a.add_argument("--expected", type=int, default=2)
    a.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    return probe(args) if args.cmd == "probe" else alert(args)


if __name__ == "__main__":
    sys.exit(main())
