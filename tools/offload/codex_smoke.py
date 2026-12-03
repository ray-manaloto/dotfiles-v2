"""Verify a secret-free cloud job through its result diff, without applying it."""

import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

nonce = uuid.uuid4().hex
probe = Path(__file__).with_name("probe.py").read_text()
prompt = (
    "Run the following Python script verbatim in this cloud environment. "
    f"Write its single-line JSON stdout to offload-{nonce}.json at the repo root. "
    "Leave that file as the only change for the task diff.\n\n" + probe
)
environment = os.environ["OFFLOAD_CODEX_ENV_ID"]
response = subprocess.run(
    [
        "codex",
        "cloud",
        "exec",
        "--env",
        environment,
        "--branch",
        "main",
        "--attempts",
        "1",
        prompt,
    ],
    text=True,
    capture_output=True,
    check=False,
)
if response.returncode:
    missing = f"Error: environment '{environment}' not found; run `codex cloud` to list available environments"
    if "~asenvcfg_" in environment and missing in response.stderr.splitlines():
        version = subprocess.check_output(["codex", "--version"], text=True).strip()
        if re.fullmatch(r"codex-cli 0\.173\.\d+", version):
            sys.stdout.write("unsupported by CLI 0.173 (legacy catalog)\n")
            raise SystemExit(0)
    sys.stderr.write(response.stderr)
    raise SystemExit(response.returncode)
submission = response.stdout
sys.stdout.write(submission)
sys.stdout.flush()
match = re.search(r"\btask_[a-zA-Z0-9_-]+", submission)
if not match:
    raise ValueError("submission returned no cloud task ID")
task = match.group()
for _ in range(90):
    patch = subprocess.run(
        ["codex", "cloud", "diff", task],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if (
        patch.returncode == 0
        and f"+++ b/offload-{nonce}.json" in patch.stdout.splitlines()
    ):
        for line in patch.stdout.split(f"+++ b/offload-{nonce}.json\n", 1)[
            1
        ].splitlines():
            if line.startswith("diff --git "):
                break
            if line.startswith("+{"):
                result = json.loads(line[1:])
                if (
                    result.get("job") == 55
                    and result.get("architecture")
                    and result.get("counters")
                    in {"available", "unavailable", "perf_missing"}
                ):
                    sys.stdout.write(json.dumps(result) + "\n")
                    raise SystemExit(0)
        raise ValueError("cloud task returned an invalid probe result")
    time.sleep(10)
raise TimeoutError(f"no completed probe diff for {task}; inspect codex cloud status")
