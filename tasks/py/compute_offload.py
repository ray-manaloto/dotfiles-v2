"""Route a secret-scanned job to the first available free compute target.

Ladder, in order: `pc` (owner workstation over SSH, no human gate), GitHub Actions
dispatch (evaluated only: allowlisted workflows take fixed inputs, never an arbitrary
payload), Colab (signed-in ADC), Kaggle (logged-in CLI). This module never starts paid
resources: the GCP burst VM, Modal, Oracle and AMD paths stay behind their existing
`offload:*` smoke tasks (docs/offload/offload-routing.md). The Colab and Kaggle
lifecycles below are parameterized ports of the shipped smokes in
`tools/offload/{colab,kaggle}_smoke.py` (same stop-confirmation and
private-kernel-plus-delete hardening), generalized from probe to arbitrary payload.

Dry-run by default: without `--yes` the ladder is evaluated (cheap, bounded probes)
and the chosen target and would-be output path are printed, but no job runs.
Payloads are refused before any probe when they match secret categories; a refusal
names the category only, never the matched text.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ALLOWLIST = REPO_ROOT / "unix/home/.config/mise/assets/gh-dispatch-allowlist.json"
TARGET_ORDER = ("pc", "gha", "colab", "kaggle")
KINDS = ("tests", "build", "batch")
DEFAULT_TIMEOUT_SECONDS = 600
MAX_TIMEOUT_SECONDS = 3600
PROBE_TIMEOUT_SECONDS = 6.0
COLAB_STOP_TIMEOUT_SECONDS = 300.0
COLAB_STOP_CONFIRMATION = "[colab] Session terminated."
KAGGLE_POLL_INTERVAL_SECONDS = 10.0
KAGGLE_CLI_TIMEOUT_SECONDS = 120.0
WORKFLOW_FILE = re.compile(r"[a-z0-9][a-z0-9-]*\.yml")

# Category names only ever reach the output; matched text is never echoed.
SECRET_PATTERNS = (
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    (
        "github-token",
        re.compile(r"gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,}"),
    ),
    ("api-key", re.compile(r"sk-[A-Za-z0-9_-]{12,}")),
    ("aws-access-key", re.compile(r"AKIA[0-9A-Z]{12,}")),
    ("slack-token", re.compile(r"xox[bpars]-[A-Za-z0-9-]{10,}")),
    (
        "jwt",
        re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    ),
    ("bearer-token", re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{12,}")),
    (
        "secret-assignment",
        re.compile(
            r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|passwd)"
            r"\s*[:=]\s*['\"]?[^\s'\"]{8,}",
        ),
    ),
    (
        "env-dump",
        re.compile(r"(?m)\bprintenv\b|(?:^|[;&|]\s*)env\s*(?:\||;|&&|\|\||$)"),
    ),
    (
        "credential-reference",
        re.compile(
            r"(?i)\bbearer\s*\$|\$\{?[A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|API[_-]?KEY)[A-Z0-9_]*\}?"
        ),
    ),
    ("base64-decode", re.compile(r"\bbase64\s+-[a-zA-Z]*d\b|\bbase64\s+--decode\b")),
    (
        "private-home-path",
        re.compile(
            r"/Users/(?!runner/|Shared/)[A-Za-z0-9._-]+/"
            r"|/home/(?!runner/)[A-Za-z0-9._-]+/"
        ),
    ),
)

Runner = Callable[..., object]


class Refused(Exception):
    """A request this tool will not perform; the message names the rule."""


def _out(line: str) -> None:
    sys.stdout.write(line + "\n")


def _err(line: str) -> None:
    sys.stderr.write(line + "\n")


def _real_runner(argv, *, input_text=None, timeout):
    return subprocess.run(
        list(argv),
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def scan_payload(text: str) -> list[str]:
    """Secret categories present in `text`, in pattern order, deduplicated."""
    found = []
    for name, pattern in SECRET_PATTERNS:
        if pattern.search(text) and name not in found:
            found.append(name)
    return found


def _result(run, key):
    value = getattr(run, key, "")
    return "" if value is None else value


def _probe_pc(runner, env, which):
    host = env.get("COMPUTE_OFFLOAD_PC_HOST", "pc")
    if not which("ssh"):
        return {"target": "pc", "available": False, "reason": "ssh CLI absent"}
    try:
        run = runner(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                "-o",
                "StrictHostKeyChecking=yes",
                "--",
                host,
                "true",
            ],
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "target": "pc",
            "available": False,
            "reason": f"ssh probe failed ({type(exc).__name__})",
        }
    if _result(run, "returncode") == 0:
        return {
            "target": "pc",
            "available": True,
            "reason": f"ssh probe succeeded (host {host})",
        }
    detail = (_result(run, "stderr") or _result(run, "stdout")).strip().splitlines()
    tail = detail[-1][:120] if detail else f"exit {_result(run, 'returncode')}"
    return {"target": "pc", "available": False, "reason": f"ssh probe failed: {tail}"}


def _allowlisted_workflows() -> set[str]:
    try:
        data = json.loads(ALLOWLIST.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return set()
    workflows = data.get("workflows") if isinstance(data, dict) else None
    return set(workflows) if isinstance(workflows, dict) else set()


def _probe_gha(env, which):
    workflow = env.get("COMPUTE_OFFLOAD_GHA_WORKFLOW", "")
    if not workflow:
        return {
            "target": "gha",
            "available": False,
            "reason": "not configured: COMPUTE_OFFLOAD_GHA_WORKFLOW unset",
        }
    if not WORKFLOW_FILE.fullmatch(workflow):
        return {
            "target": "gha",
            "available": False,
            "reason": f"malformed workflow name {workflow!r}",
        }
    if not which("gh"):
        return {"target": "gha", "available": False, "reason": "gh CLI absent"}
    if workflow not in _allowlisted_workflows():
        return {
            "target": "gha",
            "available": False,
            "reason": f"{workflow} is not in gh-dispatch-allowlist.json",
        }
    return {
        "target": "gha",
        "available": False,
        "reason": (
            f"{workflow} is allowlisted for fixed inputs via gh:dispatch only; "
            "no arbitrary-payload workflow slot [U]"
        ),
    }


def _adc_path(env, home: Path) -> Path:
    configured = env.get("GOOGLE_APPLICATION_CREDENTIALS", "")
    if configured:
        return Path(configured).expanduser()
    return home / ".config" / "gcloud" / "application_default_credentials.json"


def _probe_colab(runner, env, home, which):
    if not which("colab"):
        return {"target": "colab", "available": False, "reason": "colab CLI absent"}
    if not _adc_path(env, home).is_file():
        return {
            "target": "colab",
            "available": False,
            "reason": "no local ADC; sign in via `mise run offload:gcp:auth` (owner step)",
        }
    try:
        run = runner(
            ["colab", "--auth", "adc", "sessions"], timeout=PROBE_TIMEOUT_SECONDS
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "target": "colab",
            "available": False,
            "reason": f"colab sessions probe failed ({type(exc).__name__}) [U]",
        }
    if _result(run, "returncode") != 0:
        detail = (_result(run, "stderr") or _result(run, "stdout")).strip().splitlines()
        tail = detail[-1][:120] if detail else f"exit {_result(run, 'returncode')}"
        return {
            "target": "colab",
            "available": False,
            "reason": f"colab sessions probe failed (exit {_result(run, 'returncode')}): {tail} [U]",
        }
    balance_note = "usage unreadable [U]"
    try:
        usage = runner(
            ["colab", "--auth", "adc", "usage"], timeout=PROBE_TIMEOUT_SECONDS
        )
        match = re.search(
            r"Current balance:\s*([0-9]+(?:\.[0-9]+)?)\s*compute units",
            _result(usage, "stdout"),
        )
        if _result(usage, "returncode") == 0 and match:
            balance_note = f"balance {match.group(1)} CU"
    except OSError, subprocess.SubprocessError:
        pass
    return {
        "target": "colab",
        "available": True,
        "reason": f"colab CLI present, ADC found, sessions probe ok; {balance_note}",
    }


def _probe_kaggle(env, home, which):
    if not which("kaggle"):
        return {"target": "kaggle", "available": False, "reason": "kaggle CLI absent"}
    has_token = bool(env.get("KAGGLE_API_TOKEN", ""))
    has_file = (home / ".kaggle" / "kaggle.json").is_file()
    if not (has_token or has_file):
        return {
            "target": "kaggle",
            "available": False,
            "reason": "not logged in locally; use the fnox offload-kaggle profile (kaggle-cli skill); GPU/internet kernels need phone verification (owner step)",
        }
    if not env.get("KAGGLE_USERNAME", ""):
        return {
            "target": "kaggle",
            "available": False,
            "reason": "KAGGLE_USERNAME unset; set it alongside the offload-kaggle token (the fnox profile supplies only the token)",
        }
    return {
        "target": "kaggle",
        "available": True,
        "reason": "kaggle CLI present, credentials found, KAGGLE_USERNAME set (fnox offload-kaggle or ~/.kaggle/kaggle.json)",
    }


def evaluate_targets(runner, env=None, home=None, which=None) -> list[dict]:
    """Probe every rung in ladder order; probes are local or short-timeout only."""
    env = os.environ if env is None else env
    home = Path.home() if home is None else home
    which = shutil.which if which is None else which
    probes = {
        "pc": lambda: _probe_pc(runner, env, which),
        "gha": lambda: _probe_gha(env, which),
        "colab": lambda: _probe_colab(runner, env, home, which),
        "kaggle": lambda: _probe_kaggle(env, home, which),
    }
    rows = []
    for target in TARGET_ORDER:
        try:
            rows.append(probes[target]())
        except Exception as exc:  # a probe must degrade, never crash the ladder
            rows.append(
                {
                    "target": target,
                    "available": False,
                    "reason": f"probe errored ({type(exc).__name__}) [U]",
                }
            )
    return rows


def choose_target(rows: list[dict]) -> dict | None:
    for row in rows:
        if row["available"]:
            return row
    return None


def _wrap_payload(text: str, is_python: bool, *, capture_file: bool) -> str:
    """Python source that runs the payload and reports its exit code."""
    if is_python:
        run_block = (
            "namespace = {'__name__': '__main__'}\n"
            "try:\n"
            "    exec(compile(PAYLOAD, 'payload.py', 'exec'), namespace)\n"
            "    code = 0\n"
            "except SystemExit as exc:\n"
            "    code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)\n"
        )
    else:
        run_block = "code = subprocess.run(PAYLOAD, shell=True).returncode\n"
    if capture_file:
        body = (
            "import contextlib, io, json, subprocess, sys\n"
            f"PAYLOAD = {text!r}\n"
            "buffer = io.StringIO()\n"
            "with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):\n"
        )
        # Indent the run block under the redirect context.
        body += "".join(
            "    " + line + "\n" for line in run_block.rstrip("\n").splitlines()
        )
        body += (
            "with open('output.txt', 'w', encoding='utf-8') as fh:\n"
            "    fh.write(buffer.getvalue())\n"
            "with open('result.json', 'w', encoding='utf-8') as fh:\n"
            "    json.dump({'exit_code': code}, fh)\n"
        )
        return body
    return (
        "import subprocess, sys\n"
        f"PAYLOAD = {text!r}\n" + run_block + "print(f'__compute_exit__={code}')\n"
        "sys.exit(code)\n"
    )


def execute_pc(
    payload_text: str, is_python: bool, runner, timeout: float, env
) -> tuple[int, str]:
    """Run the payload on `pc` via stdin: Python payloads with the target's
    `python3` (on pc, the mise-managed Python), shell payloads with `bash`."""
    host = env.get("COMPUTE_OFFLOAD_PC_HOST", "pc")
    script = payload_text if payload_text.endswith("\n") else payload_text + "\n"
    command = ["python3", "-"] if is_python else ["bash", "-s"]
    run = runner(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "StrictHostKeyChecking=yes",
            "--",
            host,
            *command,
        ],
        input_text=script,
        timeout=timeout,
    )
    output = _result(run, "stdout") + _result(run, "stderr")
    return int(_result(run, "returncode") or 0), output


def _raise_on_sigterm(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def execute_colab(
    payload_text: str, is_python: bool, runner, timeout: float
) -> tuple[int, str]:
    # Mirror tools/offload/colab_smoke.py: the work directory survives (with the
    # session config) whenever teardown is unconfirmed, and SIGTERM becomes
    # SystemExit so the stop attempt in the finally below still runs.
    root = Path(tempfile.mkdtemp(prefix="compute-colab-"))
    script = root / "payload.py"
    script.write_text(
        _wrap_payload(payload_text, is_python, capture_file=False), encoding="utf-8"
    )
    session_config = root / "sessions.json"
    session = "compute-" + uuid.uuid4().hex[:8]
    base = ["colab", "--auth", "adc", "--config", str(session_config)]
    output = ""
    code = 1
    keep_root = False
    previous_handler = None
    try:
        previous_handler = signal.signal(signal.SIGTERM, _raise_on_sigterm)
    except ValueError, OSError:
        previous_handler = None
    try:
        try:
            try:
                run = runner(
                    [*base, "run", "-s", session, "--keep", str(script)],
                    timeout=timeout,
                )
                output = _result(run, "stdout") + _result(run, "stderr")
            finally:
                if session_config.is_file():
                    keep_root = True
                    stop = runner(
                        [*base, "stop", "-s", session],
                        timeout=min(COLAB_STOP_TIMEOUT_SECONDS, timeout),
                    )
                    if _result(
                        stop, "returncode"
                    ) != 0 or COLAB_STOP_CONFIRMATION not in _result(stop, "stdout"):
                        raise Refused(
                            f"colab stop -s {session} did not confirm teardown "
                            f"(exit {_result(stop, 'returncode')}); session config preserved at {session_config}"
                        )
                    keep_root = False
        except Refused:
            _err(f"compute:offload: preserved colab session config at {session_config}")
            _err(
                f"compute:offload: inspect with: colab --auth adc --config {session_config} sessions"
            )
            _err(
                f"compute:offload: stop with: colab --auth adc --config {session_config} stop -s {session}"
            )
            raise
        except BaseException:
            if keep_root:
                _err(
                    f"compute:offload: preserved colab session config at {session_config}"
                )
                _err(
                    f"compute:offload: inspect with: colab --auth adc --config {session_config} sessions"
                )
                _err(
                    f"compute:offload: stop with: colab --auth adc --config {session_config} stop -s {session}"
                )
            elif not session_config.is_file():
                _err(
                    f"compute:offload: teardown of {session} is unconfirmed "
                    "(no local session record); check for an orphaned server-side "
                    "assignment with: colab --auth adc sessions"
                )
            raise
    finally:
        if previous_handler is not None:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signal.SIGTERM, previous_handler)
        if not keep_root:
            shutil.rmtree(root, ignore_errors=True)
    for line in output.splitlines():
        match = re.fullmatch(r"__compute_exit__=(-?\d+)", line.strip())
        if match:
            code = int(match.group(1))
    return code, output


def execute_kaggle(
    payload_text: str, is_python: bool, runner, timeout: float, env
) -> tuple[int, str]:
    username = env.get("KAGGLE_USERNAME", "")
    if not username:
        raise Refused(
            "kaggle execution needs KAGGLE_USERNAME set alongside the offload-kaggle token "
            "(the fnox profile supplies only KAGGLE_API_TOKEN)"
        )
    slug = "compute-offload-" + uuid.uuid4().hex[:12]
    kernel = f"{username}/{slug}"
    with tempfile.TemporaryDirectory(prefix="compute-kaggle-") as directory:
        root = Path(directory)
        (root / "job.py").write_text(
            _wrap_payload(payload_text, is_python, capture_file=True), encoding="utf-8"
        )
        (root / "kernel-metadata.json").write_text(
            json.dumps(
                {
                    "id": kernel,
                    "title": slug,
                    "code_file": "job.py",
                    "language": "python",
                    "kernel_type": "script",
                    "is_private": True,
                    "enable_gpu": False,
                    "enable_internet": False,
                }
            ),
            encoding="utf-8",
        )
        try:
            push = runner(
                ["kaggle", "kernels", "push", "-p", directory],
                timeout=KAGGLE_CLI_TIMEOUT_SECONDS,
            )
            if _result(push, "returncode") != 0:
                raise Refused(
                    f"kaggle kernels push failed (exit {_result(push, 'returncode')})"
                )
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Refused(
                        f"kaggle kernel {kernel} did not finish within {timeout:g}s"
                    )
                status_run = runner(
                    ["kaggle", "kernels", "status", kernel],
                    timeout=min(KAGGLE_CLI_TIMEOUT_SECONDS, remaining),
                )
                status_text = (
                    _result(status_run, "stdout") + _result(status_run, "stderr")
                ).strip()
                match = re.search(r'has status "([^"]+)"', status_text)
                if not match:
                    raise Refused(
                        f"unreadable kaggle status for {kernel}: {status_text[:120]!r}"
                    )
                state = match.group(1).rsplit(".", 1)[-1].upper()
                if state == "COMPLETE":
                    break
                if state in {"ERROR", "CANCEL_REQUESTED", "CANCEL_ACKNOWLEDGED"}:
                    raise Refused(f"kaggle kernel {kernel} ended with {state}")
                if state not in {"QUEUED", "RUNNING", "NEW_SCRIPT"}:
                    raise Refused(f"unknown kaggle status for {kernel}: {state}")
                time.sleep(
                    min(
                        KAGGLE_POLL_INTERVAL_SECONDS,
                        max(0.0, deadline - time.monotonic()),
                    )
                )
            pull = runner(
                ["kaggle", "kernels", "output", kernel, "-p", directory],
                timeout=KAGGLE_CLI_TIMEOUT_SECONDS,
            )
            if _result(pull, "returncode") != 0:
                raise Refused(
                    f"kaggle kernels output failed (exit {_result(pull, 'returncode')})"
                )
            try:
                result = json.loads((root / "result.json").read_text(encoding="utf-8"))
                code = int(result["exit_code"])
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise Refused(
                    f"kaggle kernel {kernel} returned an unreadable result.json ({type(exc).__name__})"
                ) from exc
            try:
                output = (root / "output.txt").read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError as exc:
                raise Refused(
                    f"kaggle kernel {kernel} returned no readable output.txt ({type(exc).__name__})"
                ) from exc
        finally:
            try:
                delete = runner(
                    ["kaggle", "kernels", "delete", "-y", kernel],
                    timeout=KAGGLE_CLI_TIMEOUT_SECONDS,
                )
                if _result(delete, "returncode") != 0:
                    raise RuntimeError(f"exit {_result(delete, 'returncode')}")
            except Exception as exc:
                sys.stderr.write(
                    f"compute:offload: failed to delete remote kernel {kernel} ({exc}); "
                    f"delete manually with: kaggle kernels delete -y {kernel}\n"
                )
    return code, output


def execute(target: str, payload: dict, runner, timeout: float, env) -> tuple[int, str]:
    if target == "pc":
        return execute_pc(payload["text"], payload["is_python"], runner, timeout, env)
    if target == "colab":
        return execute_colab(payload["text"], payload["is_python"], runner, timeout)
    if target == "kaggle":
        return execute_kaggle(
            payload["text"], payload["is_python"], runner, timeout, env
        )
    raise Refused(f"target {target!r} cannot execute arbitrary payloads")


def doctor_lines(rows: list[dict]) -> list[str]:
    lines = []
    for row in rows:
        mark = "[OK]" if row["available"] else "[--]"
        lines.append(f"{mark} {row['target']}: {row['reason']}")
    return lines


def _default_out_path(kind: str, out: str, env) -> Path:
    if out:
        return Path(out).expanduser()
    base = Path(
        env.get(
            "COMPUTE_OFFLOAD_OUT_DIR",
            str(Path(tempfile.gettempdir()) / "dotfiles-compute-offload"),
        )
    )
    stamp = time.strftime("%Y%m%dT%H%M%S")
    return base / f"{kind}-{stamp}-{uuid.uuid4().hex[:8]}.log"


def main(argv=None, runner=None, env=None, home=None, which=None) -> int:
    env = os.environ if env is None else env
    runner = _real_runner if runner is None else runner
    parser = argparse.ArgumentParser(prog="compute:offload")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("doctor", help="print per-target access rows; always exits 0")
    run_parser = sub.add_parser(
        "run", help="evaluate the ladder and (with --yes) run the job"
    )
    run_parser.add_argument("--kind", required=True, choices=KINDS)
    run_parser.add_argument("--payload-cmd", default=None)
    run_parser.add_argument("--payload-file", default=None)
    run_parser.add_argument("--out", default="")
    run_parser.add_argument(
        "--timeout-seconds", type=float, default=float(DEFAULT_TIMEOUT_SECONDS)
    )
    run_parser.add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "doctor":
        if env.get("DOTFILES_DOCTOR_CANARY") == "1":
            # Canary runs read recorded rows from the fixture tree (cwd) instead of
            # live probes, and fail when a recorded target is unavailable, so the
            # warn-only check still has a known-bad fixture that proves it can fail.
            recorded = Path.cwd() / "offload-access.json"
            rows = []
            if recorded.is_file():
                try:
                    loaded = json.loads(recorded.read_text(encoding="utf-8"))
                    if isinstance(loaded, list):
                        rows = loaded
                except OSError, ValueError:
                    rows = []
            for line in doctor_lines(rows) or ["[U] offload-access: no recorded rows"]:
                _out(line)
            return 1
        try:
            rows = evaluate_targets(runner, env=env, home=home, which=which)
            lines = doctor_lines(rows)
        except (
            Exception
        ) as exc:  # warn-only: degrade to [U] rows, never fail the doctor
            lines = [f"[U] offload-access probe errored ({type(exc).__name__})"]
        for line in lines:
            _out(line)
        return 0

    if not args.command:
        parser.print_usage(sys.stderr)
        return 2

    if bool(args.payload_cmd) == bool(args.payload_file):
        _err(
            "compute:offload: exactly one of --payload-cmd / --payload-file is required"
        )
        return 2
    if not (0 < args.timeout_seconds <= MAX_TIMEOUT_SECONDS):
        _err(
            f"compute:offload: --timeout-seconds must be within 1..{MAX_TIMEOUT_SECONDS}"
        )
        return 2

    if args.payload_file:
        path = Path(args.payload_file).expanduser()
        if not path.is_file():
            _err(f"compute:offload: payload file not found: {path}")
            return 2
        payload_text = path.read_text(encoding="utf-8", errors="replace")
        is_python = path.suffix == ".py"
        source = path.name
    else:
        payload_text = args.payload_cmd or ""
        is_python = False
        source = "cmd"

    categories = scan_payload(payload_text)
    if categories:
        _err(
            "compute:offload: refused payload containing "
            + ", ".join(categories)
            + " (remove the secret or private path; never send credentials to a remote target)"
        )
        return 2

    rows = evaluate_targets(runner, env=env, home=home, which=which)
    chosen = choose_target(rows)
    out_path = _default_out_path(args.kind, args.out, env)

    if chosen is None:
        _err("compute:offload: no available target:")
        for line in doctor_lines(rows):
            _err(f"  {line}")
        return 2

    _out(f"target: {chosen['target']} ({chosen['reason']})")
    _out(f"kind: {args.kind}")
    _out(f"source: {source}")
    if not args.yes:
        _out(f"output: {out_path} (dry-run, not written; pass --yes to execute)")
        return 0

    payload = {"text": payload_text, "is_python": is_python}
    try:
        code, output = execute(
            chosen["target"], payload, runner, args.timeout_seconds, env
        )
    except Refused as exc:
        _err(f"compute:offload: {exc}")
        return 2
    except (OSError, subprocess.SubprocessError) as exc:
        _err(f"compute:offload: execution failed ({type(exc).__name__})")
        return 1

    out_path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        f"target: {chosen['target']}\n"
        f"reason: {chosen['reason']}\n"
        f"kind: {args.kind}\n"
        f"source: {source}\n"
        f"exit: {code}\n"
        "--- output ---\n"
    )
    out_path.write_text(header + output, encoding="utf-8")
    _out(f"exit: {code}")
    _out(f"output: {out_path}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
