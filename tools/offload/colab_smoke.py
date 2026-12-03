"""Keep ADC on the submitting machine and send only the probe script."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> int:
    probe_path = Path(__file__).with_name("probe.py")
    if not probe_path.is_file():
        raise FileNotFoundError(
            f"Missing shared probe script: {probe_path}; merge upstream offload PR first"
        )
    with tempfile.TemporaryDirectory() as work:
        output = subprocess.check_output(
            [
                "colab",
                "--auth",
                "adc",
                "--config",
                str(Path(work, "sessions.json")),
                "run",
                str(probe_path),
            ],
            text=True,
        )
    for line in output.splitlines():
        if line.strip().startswith("{"):
            result = json.loads(line)
            if result.get("job") == 55 and result.get("counters") in {
                "available",
                "unavailable",
                "perf_missing",
            }:
                sys.stdout.write(json.dumps(result) + "\n")
                return 0
    raise ValueError("Colab returned no remote probe result")


if __name__ == "__main__":
    raise SystemExit(main())
