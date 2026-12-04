"""Keep ADC on the submitting machine and send only the probe script."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

STOP_TIMEOUT_SECONDS = 300.0


def main() -> int:
    probe_path = Path(__file__).with_name("probe.py")
    if not probe_path.is_file():
        raise FileNotFoundError(
            f"Missing shared probe script: {probe_path}; merge upstream offload PR first"
        )
    work = Path(tempfile.mkdtemp(prefix="colab-smoke-"))
    session_config = work / "sessions.json"
    session = f"smoke-{uuid.uuid4().hex[:8]}"
    base = ["colab", "--auth", "adc", "--config", str(session_config)]
    keep_config = False
    try:
        # `colab run` swallows unassign errors during its own teardown, so keep the
        # session and stop it explicitly: `colab stop` raises when unassign fails.
        try:
            output = subprocess.check_output(
                [*base, "run", "-s", session, "--keep", str(probe_path)],
                text=True,
            )
        finally:
            if session_config.is_file():
                keep_config = True
                stop = subprocess.run(
                    [*base, "stop", "-s", session],
                    check=False,
                    timeout=STOP_TIMEOUT_SECONDS,
                )
                if stop.returncode != 0:
                    raise RuntimeError(f"colab stop -s {session} failed")
                keep_config = False
    except BaseException:
        if keep_config:
            quoted = shlex.quote(str(session_config))
            sys.stderr.write(
                f"colab_smoke: preserved session config at {session_config}\n"
                f"colab_smoke: inspect with: colab --auth adc --config {quoted} sessions\n"
                f"colab_smoke: stop with: colab --auth adc --config {quoted} stop -s {session}\n"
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
