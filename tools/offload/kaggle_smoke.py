"""Submit a private, isolated Kaggle CPU kernel and retrieve its result."""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from pathlib import Path

POLL_TIMEOUT_SECONDS = 900.0
POLL_INTERVAL_SECONDS = 10.0
CLI_TIMEOUT_SECONDS = 120.0
STATUS_RE = re.compile(
    r'^(?P<kernel>\S+) has status "(?P<status>[^"]+)"$', re.MULTILINE
)
PENDING_STATES = frozenset({"QUEUED", "RUNNING", "NEW_SCRIPT"})
FAILED_STATES = frozenset({"ERROR", "CANCEL_REQUESTED", "CANCEL_ACKNOWLEDGED"})


def _kernel_state(output: str, kernel: str) -> str:
    """Return the exact KernelWorkerStatus name from `kaggle kernels status` output."""
    for match in STATUS_RE.finditer(output):
        if match["kernel"] == kernel:
            return match["status"].rsplit(".", 1)[-1].strip().upper()
    raise RuntimeError(f"unreadable Kaggle status for {kernel}: {output.strip()!r}")


def _build_job_script(source: str) -> str:
    return (
        "import json\n"
        f"PROBE_SOURCE = {source!r}\n"
        'namespace = {"__name__": "offload_probe"}\n'
        'exec(compile(PROBE_SOURCE, "probe.py", "exec"), namespace)\n'
        'with open("result.json", "w", encoding="utf-8") as output:\n'
        '    json.dump(namespace["probe"](), output)\n'
    )


def _cleanup_remote_kernel(kernel: str) -> None:
    try:
        proc = subprocess.run(
            ["kaggle", "kernels", "delete", "-y", kernel],
            check=False,
            capture_output=True,
            text=True,
            timeout=CLI_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = str(exc)
    else:
        if proc.returncode == 0:
            return
        detail = (
            proc.stderr or proc.stdout
        ).strip() or f"exit status {proc.returncode}"
    quoted = shlex.quote(kernel)
    url_path = urllib.parse.quote(kernel, safe="/")
    sys.stderr.write(
        f"kaggle_smoke: failed to delete remote kernel {kernel} ({detail})\n"
        f"kaggle_smoke: delete manually with: kaggle kernels delete -y {quoted}\n"
        f"kaggle_smoke: or inspect in browser: https://www.kaggle.com/code/{url_path}\n"
    )


def _raise_on_sigterm(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def main() -> int:
    # Turn SIGTERM into SystemExit so the remote kernel cleanup below still runs.
    signal.signal(signal.SIGTERM, _raise_on_sigterm)
    probe_path = Path(__file__).with_name("probe.py")
    if not probe_path.is_file():
        raise FileNotFoundError(
            f"Missing shared probe script: {probe_path}; merge upstream offload PR first"
        )
    slug = "offload-smoke-" + uuid.uuid4().hex[:12]
    kernel = f"{os.environ['KAGGLE_USERNAME']}/{slug}"
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        source = probe_path.read_text(encoding="utf-8")
        (root / "job.py").write_text(_build_job_script(source), encoding="utf-8")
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
        pushed = False
        try:
            try:
                subprocess.run(
                    ["kaggle", "kernels", "push", "-p", directory],
                    check=True,
                    timeout=CLI_TIMEOUT_SECONDS,
                )
                pushed = True
            except subprocess.CalledProcessError:
                raise
            except BaseException:
                # Timeout, Ctrl-C or SIGTERM mid-push: the kernel may exist remotely.
                pushed = True
                raise
            deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(kernel)
                try:
                    output = subprocess.check_output(
                        ["kaggle", "kernels", "status", kernel],
                        text=True,
                        timeout=remaining,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise TimeoutError(kernel) from exc
                state = _kernel_state(output, kernel)
                if state == "COMPLETE":
                    break
                if state in FAILED_STATES:
                    raise RuntimeError(f"{kernel} ended with {state}: {output.strip()}")
                if state not in PENDING_STATES:
                    raise RuntimeError(f"unknown Kaggle status for {kernel}: {state}")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(kernel)
                time.sleep(min(POLL_INTERVAL_SECONDS, remaining))
            subprocess.run(
                ["kaggle", "kernels", "output", kernel, "-p", directory],
                check=True,
                timeout=CLI_TIMEOUT_SECONDS,
            )
            result = json.loads((root / "result.json").read_text(encoding="utf-8"))
        finally:
            if pushed:
                _cleanup_remote_kernel(kernel)
    if result["job"] != 55:
        raise ValueError("unexpected remote result")
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
