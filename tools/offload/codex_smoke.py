"""Dispatch the read-only smoke in a watched Codex Cloud tab on stable clients."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

version = subprocess.check_output(["codex", "--version"], text=True).strip()
match = re.fullmatch(r"codex-cli (\d+)\.(\d+)\.(\d+)(-[\w.-]+)?(?:\+[\w.-]+)?", version)
if not match:
    raise SystemExit(f"Unrecognized Codex version: {version}")
if match[4] or tuple(map(int, match.groups()[:3])) < (0, 175, 0):
    sys.stdout.write(
        f"{version}: use Work in > Cloud on web, desktop or mobile. Watched CLI dispatch requires stable 0.175 or later.\n"
    )
    raise SystemExit(0)

environment = os.environ.get("OFFLOAD_CODEX_ENV_ID")
if not environment:
    raise SystemExit("Set OFFLOAD_CODEX_ENV_ID to the full published environment ID")
spaces = json.loads(subprocess.check_output(["herdr-app", "ls"], text=True))["spaces"]
active = [space["id"] for space in spaces if space.get("active")]
if len(active) != 1:
    raise SystemExit("Select one active Herdr space for the watched Codex Cloud tab")
prompt = (
    "Run the following Python probe once in this cloud environment. "
    "Return the JSON in this chat. Leave the repo unchanged.\n\n"
    + Path(__file__).with_name("probe.py").read_text()
)
argv = ["codex", "--no-daemon", "--cloud", "--env", environment, prompt]
subprocess.run(
    [
        "herdr-app",
        "do",
        "tab.new",
        "--space",
        active[0],
        "--name",
        "codex-cloud-smoke",
        "--folder",
        os.environ["MISE_PROJECT_ROOT"],
        "--argv",
        json.dumps(argv),
    ],
    check=True,
)
sys.stdout.write("Dispatched to watched tab; verify the cloud probe result there.\n")
