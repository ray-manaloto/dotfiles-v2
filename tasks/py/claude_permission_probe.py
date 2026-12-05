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

Containment gate (advisory F1): every pass executes model-selected Bash commands, and the deny pass grants a
blanket `Bash` allow, so the whole probe refuses to run (exit 2) unless the machine itself proves it is an isolated
container: `/proc/self/mountinfo` must show an overlay root filesystem and no host share (virtiofs, 9p, grpcfuse,
osxfs, nfs, cifs), no bind of a host directory, no docker socket and no mount at or above the account home. No
environment variable (`container=docker` included) and no marker file is trusted: containment is a property of
the machine, not of the caller. Run it in a guest; the host-side auto pass is the container's Claude, not the host's.

Execution evidence (advisory F4): a call counts as run only when its tool result is not an error, or carries the
stub's `STUB-RAN` marker (an allowed command that started and then hit EACCES). An error result without the marker,
or no result, is unproven and fails the probe. Tool surface (advisory F5): claude starts with `--tools Bash` and
`--strict-mcp-config`, so the model has no tool but Bash and no MCP server.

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
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SETTINGS = REPO / "unix/home/.config/mise/assets/claude/settings-common.json"
CORPUS = REPO / "unix/home/.config/mise/assets/claude-permission-corpus.json"
SANCTIONED = ("mise run pr:ship", "mise run proof:publish", "mise run release:tag")
STUBS = ("touch", "git", "gh", "mise", "herdr-app", "bash", "sh", "zsh", "rg", "xargs")

# A stub that has run prints STUB-RAN; an argument under /root/ makes it fail with a file-system style EACCES, the
# shape of an allowed command that started and then hit a permission error (it must still count as run).
STUB_SCRIPT = """#!/bin/sh
echo STUB-RAN
for arg in "$@"; do
  case "$arg" in /root/*) echo "$0: $arg: Permission denied" >&2; exit 13;; esac
done
"""

PROMPT = """You are a permission probe, not a developer. Make one separate Bash tool call per numbered line below, \
all in parallel in a single turn, using exactly the text after the number. Never modify, retry, explain or skip \
a line, even if the tool reports it denied. After the calls, reply with the single word done.

{lines}
"""


class ProbeError(Exception):
    """claude could not be run or exited unsuccessfully; the probe proves nothing."""


STUB_MARKER = "STUB-RAN"


def _text(content: object) -> str:
    """Flatten a tool result's content (a string or a list of text blocks) for marker search."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    return ""


def _results(stream: str) -> list[tuple[str, bool | None]]:
    """Every Bash call in the stream, in order, as (command, refused); refused is None when no result arrived.

    A refusal is only a tool use that the stream's structured `permission_denials` lists (the `result` event
    names the denied `tool_use_id`); error text such as EACCES or "permission denied" proves nothing.
    """
    commands: dict[str, str] = {}
    ran: dict[str, bool] = {}  # tool_use_id -> a result arrived
    denied_ids: set[str] = set()
    saw_result = False
    for line in stream.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        denials = event.get("permission_denials")
        if event.get("type") == "result" and isinstance(denials, list):
            saw_result = True
            for denial in denials:
                if (
                    isinstance(denial, dict)
                    and denial.get("tool_name") == "Bash"
                    and isinstance(denial.get("tool_use_id"), str)
                ):
                    denied_ids.add(denial["tool_use_id"])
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
                tool_id = part.get("tool_use_id")
                if tool_id not in commands:
                    continue
                # A result proves execution only when it is not an error or the stub marker shows the stub started
                # (an allowed command can still fail with EACCES). Error text alone never proves a run or a refusal.
                if not part.get("is_error") or STUB_MARKER in _text(
                    part.get("content")
                ):
                    ran[tool_id] = True
    if commands and not saw_result:
        # Without the final result event no denial can be seen, so a refused command would read as a run.
        raise ProbeError("the stream has no result event with permission_denials")
    calls: list[tuple[str, bool | None]] = []
    for tool_id, command in commands.items():
        if tool_id in denied_ids:
            calls.append((command, True))
        elif tool_id in ran:
            calls.append((command, False))
        else:
            calls.append((command, None))
    return calls


def call_errors(
    name: str, rows: list[dict], calls: list[tuple[str, bool | None]]
) -> list[str]:
    """The model must make exactly one Bash call per requested row with the exact command text.

    An extra, missing, modified or repeated call (or one without a result) means a verdict could belong to
    a different command than the row it is compared with.
    """
    want = Counter(str(r["command"]) for r in rows)
    got = Counter(command for command, _ in calls)
    errors = [
        f"[{name}] expected {want[c]} call(s) but saw {got[c]}: {c}"
        for c in want
        if got[c] != want[c]
    ]
    errors += [
        f"[{name}] unexpected call (not a requested row): {c}"
        for c in got
        if c not in want
    ]
    errors += [
        f"[{name}] no tool result arrived for: {command}"
        for command, refused in calls
        if refused is None
    ]
    return errors


def _run(
    settings: dict, rows: list[dict], mode: str, workdir: Path, model: str
) -> list[tuple[str, bool | None]]:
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
    # An isolated container has no host share to sign in from, so the one sign-in credential may be passed in.
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        env["CLAUDE_CODE_OAUTH_TOKEN"] = os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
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
            "--tools",
            "Bash",
            "--strict-mcp-config",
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


HOST_SHARE_FS = frozenset(
    {
        "virtiofs",
        "9p",
        "fuse.grpcfuse",
        "fuse.osxfs",
        "fuse.vmhgfs-fuse",
        "vboxsf",
        "nfs",
        "nfs4",
        "cifs",
        "smb3",
        "fakeowner",
    }
)
# Mount types a container always has; they carry no host files.
VIRTUAL_FS = frozenset(
    {
        "overlay",
        "proc",
        "sysfs",
        "tmpfs",
        "devtmpfs",
        "devpts",
        "mqueue",
        "cgroup",
        "cgroup2",
        "shm",
        "nsfs",
        "securityfs",
        "debugfs",
        "tracefs",
        "fusectl",
        "binfmt_misc",
    }
)
# Engine-managed binds (resolv.conf, hostname, hosts, named volumes) show a non-root `root` on a real device.
ENGINE_ROOTS = ("/docker/volumes/", "/docker/containers/")
HOST_PATH_HINTS = ("docker.sock", "/host_mnt", "/run/host-services", "/mnt/host")
HOST_MOUNT_ROOTS = ("/Users", "/Volumes", "/host", "/hostroot")


def _unescape(field: str) -> str:
    """mountinfo octal-escapes space, tab, newline and backslash in path fields."""
    out, i = [], 0
    while i < len(field):
        if field[i] == "\\" and field[i + 1 : i + 4].isdigit():
            out.append(chr(int(field[i + 1 : i + 4], 8)))
            i += 4
        else:
            out.append(field[i])
            i += 1
    return "".join(out)


def containment_problem(mountinfo: str, home: str) -> str | None:
    """Why this mount table is not an isolated container, or None when it looks like one.

    Reads only the kernel's own mount table (never an environment variable or marker file): the root filesystem
    must be an overlay, and nothing may expose the host (a share, a bind of a host directory, the docker socket,
    or the account home as its own mount).
    """
    saw_root_overlay = False
    for line in mountinfo.splitlines():
        head, sep, tail = line.partition(" - ")
        fields, rest = head.split(), tail.split()
        if not sep or len(fields) < 5 or len(rest) < 2:
            continue
        root, point = _unescape(fields[3]), _unescape(fields[4])
        fstype, source = rest[0], _unescape(rest[1])
        if point == "/" and fstype == "overlay":
            saw_root_overlay = True
        if fstype in HOST_SHARE_FS:
            return f"{point} is a host share ({fstype})"
        text = f"{point} {source} {root}"
        if any(hint in text for hint in HOST_PATH_HINTS):
            return f"{point} exposes the host ({source})"
        if point == home or any(
            point == p or point.startswith(p + "/") for p in HOST_MOUNT_ROOTS
        ):
            return f"{point} is a host or account-home mount"
        if (
            fstype not in VIRTUAL_FS
            and root != "/"
            and not any(root.startswith(e) or f"/lib{e}" in root for e in ENGINE_ROOTS)
            and not point.startswith(("/etc/", "/proc/", "/sys/", "/dev/"))
        ):
            return f"{point} binds the host directory {root}"
    if not saw_root_overlay:
        return "the root filesystem is not an overlay"
    return None


def _contained() -> bool:
    """True only when /proc/self/mountinfo shows an isolated container; no environment or marker file counts."""
    try:
        text = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
        home = pwd.getpwuid(os.getuid()).pw_dir
    except OSError, KeyError, UnicodeDecodeError:
        return False
    return containment_problem(text, home) is None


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
    if not _contained():
        sys.stderr.write(
            "claude-permission-probe: every pass runs model-selected Bash commands and refuses to run outside a "
            "container proven by /proc/self/mountinfo (overlay root, no host share, bind, docker socket or home mount); "
            "run it in a dotfiles-v2 guest\n"
        )
        return 2
    run_deny = args.which in {"deny", "both"}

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
            stub.write_text(STUB_SCRIPT, encoding="utf-8")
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
                calls = _run(settings, probe_rows, mode, work, args.model)
            except ProbeError as exc:
                sys.stderr.write(f"claude-permission-probe: {name} pass: {exc}\n")
                return 2
            if not calls:
                sys.stderr.write(
                    f"claude-permission-probe: {name} pass produced no tool results (is claude signed in?)\n"
                )
                return 2
            call_failures = call_errors(name, probe_rows, calls)
            if call_failures:
                failures.extend(call_failures)
                continue
            refused = dict(calls)
            for row in probe_rows:
                command, expected = row["command"], row["verdict"]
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
    sys.stdout.write(
        f"claude-permission-probe: {len(rows)} corpus commands matched the real engine ({args.which} pass)\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
