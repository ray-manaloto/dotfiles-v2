"""Run inside the selected provider and emit one machine-readable result."""

import json
import platform
import re
import subprocess
import sys


def probe():
    result = {"job": sum(range(11)), "architecture": platform.machine()}
    try:
        run = subprocess.run(
            ["perf", "stat", "-e", "cycles,instructions", "true"],
            env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LC_ALL": "C"},
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except FileNotFoundError:
        result["counters"] = "perf_missing"
    except subprocess.TimeoutExpired:
        result["counters"] = "unavailable"
        result["perf_stderr"] = "perf timed out after 15 seconds"
    else:
        measured = all(
            re.search(r"^\s*[\d,]+\s+" + event + r"\b", run.stderr, re.M)
            for event in ("cycles", "instructions")
        )
        result["counters"] = (
            "available" if run.returncode == 0 and measured else "unavailable"
        )
        result["perf_stderr"] = run.stderr.strip()
    return result


if __name__ == "__main__":
    sys.stdout.write(json.dumps(probe()) + "\n")
