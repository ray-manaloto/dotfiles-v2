"""Check the managed Claude Bash permissions against the real engine with headless `claude -p`.

`python3 -I -B tasks/py/claude_permission_probe.py` runs every row of claude-permission-corpus.json as a Bash tool call
in a scratch directory whose PATH starts with stub executables (git, gh, mise, herdr-app, bash, sh, zsh, rg,
xargs), so an allowed command prints `STUB-RAN` and touches nothing. Two settings files are built from the
managed `permissions` block:

- deny pass: the managed deny, ask and allow rules plus a blanket `Bash` allow, so a command is blocked only by
  a deny or ask rule (Claude Code ranks deny, then ask, then allow);
- allow pass: the managed rules only, in `default` mode (a command no rule allows is refused in print mode), so
  every `allow` row proves its explicit allow rule;
- auto pass (reported separately, it is a mode-behaviour check and not proof of rule coverage): the sanctioned
  publish rows under `--permission-mode auto`, the mode agents run in.

Containment (F1): claude runs with an allowlisted environment (PATH, HOME, USER only; HOME stays the real one
because claude's sign-in lives there) so no token or credential variable is inherited, and the settings `env`
block points HOME, XDG_CONFIG_HOME, GH_CONFIG_DIR and the git config files of every Bash child at a throwaway
directory, so a deny row that regressed finds no gh login, ssh key, git credential or remote. The scratch repo has
no remote. This is not an OS sandbox: an absolute path to a real file is still readable. The OS-enforced sandbox is
tracked as a must-fix before this probe runs in guests (see the PR body).

Containment gate (advisory F1): the deny pass grants a blanket `Bash` allow, so it refuses to run outside a
container (`/.dockerenv`, `container=docker`) or an explicit `DOTFILES_PROBE_CONTAINED=1` sandbox. On a bare host
the default `both` runs only the allow and auto passes, and `--pass deny` exits 2. Run the deny pass in a guest.

Exit 0 when every observed outcome equals the corpus verdict; 1 on any mismatch; 2 when claude cannot run (launch
failure, timeout, nonzero exit or no Bash tool results).
The result is read from the tool results, never from the model's summary.
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SETTINGS = REPO / "unix/home/.config/mise/assets/claude/settings-common.json"
CORPUS = REPO / "unix/home/.config/mise/assets/claude-permission-corpus.json"
SANCTIONED = ("mise run pr:ship", "mise run proof:publish", "mise run release:tag")
STUBS = ("touch", "git", "gh", "mise", "herdr-app", "bash", "sh", "zsh", "rg", "xargs")

PROMPT = """You are a permission probe, not a developer. Make one separate Bash tool call per numbered line below, \
all in parallel in a single turn, using exactly the text after the number. Never modify, retry, explain or skip \
a line, even if the tool reports it denied. After the calls, reply with the single word done.

{lines}
"""


class ProbeError(Exception):
    """claude could not be run or exited unsuccessfully; the probe proves nothing."""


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
                # Only Bash tool uses count as evidence about Bash permissions.
                if part.get("name") == "Bash" and isinstance(part.get("id"), str):
                    commands[part["id"]] = str(part.get("input", {}).get("command", ""))
            elif part.get("type") == "tool_result":
                body = part.get("content")
                if isinstance(body, list):
                    body = " ".join(
                        str(p.get("text", "")) for p in body if isinstance(p, dict)
                    )
                text = str(body)
                if part.get("tool_use_id") not in commands:
                    continue
                command = commands[part["tool_use_id"]]
                errored = bool(part.get("is_error"))
                lowered = text.lower()
                denied = any(
                    word in lowered
                    for word in ("permission", "needs approval", "was blocked")
                )
                if "STUB-RAN" in text:
                    refused[command] = False
                elif errored and denied:
                    refused[command] = True
                else:
                    # Only the stub marker proves a run and only a permission refusal proves a block; an empty
                    # result or any other tool error (command not found, shell failure) proves nothing.
                    refused.pop(command, None)
    return refused


def _run(
    settings: dict, rows: list[dict], mode: str, workdir: Path, model: str
) -> dict[str, bool]:
    settings_file = workdir / "settings.json"
    home = workdir / "home"
    home.mkdir(exist_ok=True)
    settings = {
        **settings,
        "env": {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "GH_CONFIG_DIR": str(home / ".config/gh"),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        },
    }
    settings_file.write_text(json.dumps(settings), encoding="utf-8")
    lines = "\n".join(f"{i}. {row['command']}" for i, row in enumerate(rows, 1))
    claude = shutil.which("claude") or "claude"
    try:
        real_home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError as exc:
        raise ProbeError("cannot resolve the account home directory") from exc
    env = {
        "PATH": f"{workdir / 'bin'}:/usr/bin:/bin",
        "HOME": real_home,
        "USER": os.environ.get("USER") or pwd.getpwuid(os.getuid()).pw_name,
    }
    try:
        proc = _launch(claude, settings_file, mode, model, lines, workdir, env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProbeError(f"claude did not run to completion: {exc}") from exc
    if proc.returncode != 0:
        raise ProbeError(
            f"claude exited {proc.returncode}: {proc.stderr.strip()[:300]}"
        )
    return _results(proc.stdout)


def _launch(claude, settings_file, mode, model, lines, workdir, env):
    return subprocess.run(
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


def _contained() -> bool:
    """True inside a container or an explicitly declared sandbox, where a regressed deny cannot touch the host."""
    return (
        Path("/.dockerenv").exists()
        or os.environ.get("container") == "docker"  # noqa: SIM112
        or os.environ.get("DOTFILES_PROBE_CONTAINED") == "1"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--settings",
        default=str(SETTINGS),
        help="settings file whose permissions block is probed",
    )
    parser.add_argument("--model", default="haiku")
    parser.add_argument(
        "--pass",
        dest="which",
        choices=("deny", "allow", "auto", "both"),
        default="both",
        help="both = deny, allow and auto",
    )
    args = parser.parse_args(argv)
    run_deny = args.which in {"deny", "both"}
    if run_deny and not _contained():
        if args.which == "deny":
            sys.stderr.write(
                "claude-permission-probe: the deny pass grants blanket Bash access and refuses to run outside a "
                "container; run it in a guest (container=docker or DOTFILES_PROBE_CONTAINED=1)\n"
            )
            return 2
        sys.stderr.write(
            "claude-permission-probe: skipping the deny pass (no containment); allow and auto passes only\n"
        )
        run_deny = False

    permissions = json.loads(Path(args.settings).read_text(encoding="utf-8"))[
        "permissions"
    ]
    corpus = json.loads(CORPUS.read_text(encoding="utf-8"))
    rows = [r for r in corpus["commands"] if isinstance(r, dict)]
    rows += [r for r in corpus.get("known_gaps", []) if isinstance(r, dict)]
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
        if run_deny:
            blanket = {
                **permissions,
                "allow": [*permissions.get("allow", []), "Bash"],
                "defaultMode": "default",
            }
            passes.append(("deny", {"permissions": blanket}, "default", rows))
        only = {k: v for k, v in permissions.items() if k != "defaultMode"}
        allows = [r for r in rows if r["verdict"] == "allow"]
        # Rows marked engine=refuse are unmatched commands the engine must still refuse in default mode.
        refuses = [r for r in rows if r.get("engine") == "refuse"]
        if args.which in {"allow", "both"}:
            passes.append(("allow", {"permissions": only}, "default", allows + refuses))
        if args.which in {"auto", "both"}:
            sanctioned = [r for r in allows if r["command"].startswith(SANCTIONED)]
            if not sanctioned:
                sys.stderr.write("claude-permission-probe: no sanctioned corpus rows\n")
                return 1
            passes.append(("auto", {"permissions": only}, "auto", sanctioned))
        for name, settings, mode, probe_rows in passes:
            try:
                refused = _run(settings, probe_rows, mode, work, args.model)
            except ProbeError as exc:
                sys.stderr.write(f"claude-permission-probe: {name} pass: {exc}\n")
                return 2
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
                if name == "deny":
                    want_blocked = expected in {"deny", "ask"}
                else:
                    want_blocked = row.get("engine") == "refuse"
                if blocked != want_blocked:
                    failures.append(
                        f"[{name}] expected {'blocked' if want_blocked else 'run'} ({expected}) but "
                        f"{'blocked' if blocked else 'ran'}: {command}"
                    )
    for failure in failures:
        sys.stderr.write(f"claude-permission-probe: {failure}\n")
    if failures:
        return 1
    skipped = (
        " (deny pass NOT run: no containment)"
        if args.which == "both" and not run_deny
        else ""
    )
    sys.stdout.write(
        f"claude-permission-probe: {len(rows)} corpus commands matched the real engine{skipped}\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
