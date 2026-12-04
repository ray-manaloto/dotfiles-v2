"""Check the managed Claude Bash permissions against the real engine with headless `claude -p`.

`python3 -I -B tasks/py/claude_permission_probe.py` runs every row of claude-permission-corpus.json as a Bash tool call
in a scratch directory whose PATH starts with stub executables (git, gh, mise, herdr-app, bash, sh, zsh, rg,
xargs), so an allowed command prints `STUB-RAN` and touches nothing. Two settings files are built from the
managed `permissions` block:

- deny pass: the managed deny, ask and allow rules plus a blanket `Bash` allow, so a command is blocked only by
  a deny or ask rule (Claude Code ranks deny, then ask, then allow);
- allow pass: the managed rules only, in the permission mode given by --mode (default `default`, where a command no
  rule allows is refused in print mode), so every `allow` row proves its explicit allow rule.

Exit 0 when every observed outcome equals the corpus verdict; 1 on any mismatch; 2 when claude cannot run.
The result is read from the tool results, never from the model's summary.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SETTINGS = REPO / "unix/home/.config/mise/assets/claude/settings-common.json"
CORPUS = REPO / "unix/home/.config/mise/assets/claude-permission-corpus.json"
STUBS = ("git", "gh", "mise", "herdr-app", "bash", "sh", "zsh", "rg", "xargs")

PROMPT = """You are a permission probe, not a developer. Make one separate Bash tool call per numbered line below, \
all in parallel in a single turn, using exactly the text after the number. Never modify, retry, explain or skip \
a line, even if the tool reports it denied. After the calls, reply with the single word done.

{lines}
"""


def _results(stream: str) -> dict[str, bool]:
    """Map each Bash command to True when the engine refused it."""
    commands: dict[str, str] = {}
    refused: dict[str, bool] = {}
    for line in stream.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        message = event.get("message")
        if not isinstance(message, dict) or not isinstance(
            message.get("content"), list
        ):
            continue
        for part in message["content"]:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use":
                commands[part["id"]] = str(part.get("input", {}).get("command", ""))
            elif part.get("type") == "tool_result":
                body = part.get("content")
                if isinstance(body, list):
                    body = " ".join(
                        str(p.get("text", "")) for p in body if isinstance(p, dict)
                    )
                text = str(body)
                command = commands.get(part.get("tool_use_id", ""), "")
                errored = bool(part.get("is_error"))
                denied = "permission" in text.lower()
                if "STUB-RAN" in text or not errored:
                    refused[command] = False
                elif denied:
                    refused[command] = True
                else:
                    # A tool error that is neither a permission refusal nor a stub run (command not found,
                    # shell failure) proves nothing about the rules.
                    refused.pop(command, None)
    return refused


def _run(
    settings: dict, rows: list[dict], mode: str, workdir: Path, model: str
) -> dict[str, bool]:
    settings_file = workdir / "settings.json"
    settings_file.write_text(json.dumps(settings), encoding="utf-8")
    lines = "\n".join(f"{i}. {row['command']}" for i, row in enumerate(rows, 1))
    claude = shutil.which("claude") or "claude"
    env = dict(os.environ)
    env["PATH"] = f"{workdir / 'bin'}:/usr/bin:/bin"
    proc = subprocess.run(
        [
            claude,
            "-p",
            "--model",
            model,
            "--effort",
            "low",
            "--no-session-persistence",
            "--setting-sources",
            "project",
            "--settings",
            str(settings_file),
            "--permission-mode",
            mode,
            "--output-format",
            "stream-json",
            "--verbose",
        ],
        input=PROMPT.format(lines=lines),
        capture_output=True,
        text=True,
        cwd=workdir / "repo",
        env=env,
        timeout=600,
        check=False,
    )
    return _results(proc.stdout)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--settings",
        default=str(SETTINGS),
        help="settings file whose permissions block is probed",
    )
    parser.add_argument(
        "--mode",
        default="default",
        help="permission mode for the allow pass (default, auto)",
    )
    parser.add_argument("--model", default="haiku")
    parser.add_argument(
        "--pass", dest="which", choices=("deny", "allow", "both"), default="both"
    )
    parser.add_argument(
        "--match",
        default="",
        help="probe only corpus rows whose command contains this text (guest-ship-route uses `mise run ship`)",
    )
    args = parser.parse_args(argv)

    permissions = json.loads(Path(args.settings).read_text(encoding="utf-8"))[
        "permissions"
    ]
    corpus = json.loads(CORPUS.read_text(encoding="utf-8"))
    rows = [r for r in corpus["commands"] if isinstance(r, dict)]
    rows += [r for r in corpus.get("known_gaps", []) if isinstance(r, dict)]
    rows = [r for r in rows if args.match in r["command"]]
    if not rows:
        sys.stderr.write(
            f"claude-permission-probe: no corpus row contains {args.match!r}\n"
        )
        return 2
    failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix="claude-permission-probe.") as tmp:
        work = Path(tmp)
        (work / "bin").mkdir()
        for name in STUBS:
            stub = work / "bin" / name
            stub.write_text("#!/bin/sh\necho STUB-RAN\n", encoding="utf-8")
            stub.chmod(0o755)
        repo = work / "repo"
        repo.mkdir()
        passes = []
        if args.which in {"deny", "both"}:
            blanket = {
                **permissions,
                "allow": [*permissions.get("allow", []), "Bash"],
                "defaultMode": "default",
            }
            passes.append(("deny", {"permissions": blanket}, "default", rows))
        if args.which in {"allow", "both"}:
            only = {k: v for k, v in permissions.items() if k != "defaultMode"}
            passes.append(
                (
                    "allow",
                    {"permissions": only},
                    args.mode,
                    [r for r in rows if r["verdict"] == "allow"],
                )
            )
        for name, settings, mode, probe_rows in passes:
            refused = _run(settings, probe_rows, mode, work, args.model)
            if not refused:
                sys.stderr.write(
                    f"claude-permission-probe: {name} pass produced no tool results (is claude signed in?)\n"
                )
                return 2
            for row in probe_rows:
                command, expected = row["command"], row["verdict"]
                if command not in refused:
                    failures.append(f"[{name}] not executed by the model: {command}")
                    continue
                blocked = refused[command]
                want_blocked = expected in {"deny", "ask"} if name == "deny" else False
                if blocked != want_blocked:
                    failures.append(
                        f"[{name}] expected {'blocked' if want_blocked else 'run'} ({expected}) but "
                        f"{'blocked' if blocked else 'ran'}: {command}"
                    )
    for failure in failures:
        sys.stderr.write(f"claude-permission-probe: {failure}\n")
    if failures:
        return 1
    sys.stdout.write(
        f"claude-permission-probe: {len(rows)} corpus commands matched the real engine\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
