"""Keep ADC on the submitting machine and send only the probe script."""

from __future__ import annotations

import json
import shlex
import shutil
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
    work = Path(tempfile.mkdtemp(prefix="colab-smoke-"))
    session_config = work / "sessions.json"
    keep_config = False
    try:
        output = subprocess.check_output(
            [
                "colab",
                "--auth",
                "adc",
                "--config",
                str(session_config),
                "run",
                str(probe_path),
            ],
            text=True,
        )
    except BaseException:
        keep_config = session_config.is_file()
        if keep_config:
            quoted = shlex.quote(str(session_config))
            sys.stderr.write(
                f"colab_smoke: preserved session config at {session_config}\n"
                f"colab_smoke: inspect with: colab --auth adc --config {quoted} sessions\n"
                "colab_smoke: stop with (replace SESSION_NAME with the name from sessions): "
                f"colab --auth adc --config {quoted} stop -s SESSION_NAME\n"
            )
        raise
    finally:
        if not keep_config:
            shutil.rmtree(work, ignore_errors=True)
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
