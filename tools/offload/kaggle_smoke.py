"""Submit a private, isolated Kaggle CPU kernel and retrieve its result."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

POLL_TIMEOUT_SECONDS = 900.0
POLL_INTERVAL_SECONDS = 10.0
CLI_TIMEOUT_SECONDS = 120.0


def main() -> int:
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
        (root / "job.py").write_text(
            "__name__ = 'offload_probe'\n"
            + source
            + '\nwith open("result.json", "w", encoding="utf-8") as output: json.dump(probe(), output)\n',
            encoding="utf-8",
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
        subprocess.run(
            ["kaggle", "kernels", "push", "-p", directory],
            check=True,
            timeout=CLI_TIMEOUT_SECONDS,
        )
        deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(kernel)
            try:
                status = subprocess.check_output(
                    ["kaggle", "kernels", "status", kernel],
                    text=True,
                    timeout=remaining,
                ).lower()
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError(kernel) from exc
            if "complete" in status:
                break
            if any(word in status for word in ("error", "cancel", "failed")):
                raise RuntimeError(status)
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
    if result["job"] != 55:
        raise ValueError("unexpected remote result")
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
