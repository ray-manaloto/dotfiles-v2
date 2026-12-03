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
        subprocess.run(["kaggle", "kernels", "push", "-p", directory], check=True)
        for _ in range(90):
            status = subprocess.check_output(
                ["kaggle", "kernels", "status", kernel], text=True
            ).lower()
            if "complete" in status:
                break
            if any(word in status for word in ("error", "cancel", "failed")):
                raise RuntimeError(status)
            time.sleep(10)
        else:
            raise TimeoutError(kernel)
        subprocess.run(
            ["kaggle", "kernels", "output", kernel, "-p", directory], check=True
        )
        result = json.loads((root / "result.json").read_text(encoding="utf-8"))
    if result["job"] != 55:
        raise ValueError("unexpected remote result")
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
