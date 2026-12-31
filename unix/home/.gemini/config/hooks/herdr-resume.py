#!/usr/bin/python3 -IB
"""Kept Herdr terminals. Adapted from mikhailsal/herdr-agent-resume (LICENSE.herdr-resume)."""

import base64
import hashlib
import json
import os
import re
import subprocess as sp
import sys
import time
from collections import deque
from pathlib import Path

HOME = Path.home()
STATE = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state")
HC = HOME / ".local/bin/hc"
BIN = "herdr-resume"
RECOVERY_SECONDS = 120
PAID = ["mise", "run", "--global", "--raw", "--quiet", "opencode:paid"]
GUEST_MISE = ["/usr/local/bin/mise", "exec", "--no-deps", "--"]
RESUME = {
    "claude": "--resume",
    "codex": "resume",
    "agy": "--conversation",
    "opencode": "--session",
}
NAMES = {"claude-code": "claude", "antigravity": "agy"}
VALUE = {
    "claude": "--name -n --permission-mode --model --effort --agent --add-dir",
    "codex": "-m --model -p --profile -s --sandbox -a --ask-for-approval --add-dir -c --config",
    "agy": "--model --effort --mode --agent --project --add-dir",
    "opencode": "--server",
}
SWITCHES = {
    "claude": "--chrome --no-chrome",
    "codex": "--no-alt-screen --search",
    "agy": "--no-server --auto",
    "opencode": "--standalone",
}
# Picker IDs and opening prompts are positional. Never consume the next flag.
OMIT = {
    "claude": "--resume -r --session-id --continue --fork-session",
    "codex": "--no-daemon --last",
    "agy": "--conversation -i",
    "opencode": "--session -s --continue",
}


def keep_profile(name):
    # A resumed Codex thread restores its own model and effort (codex_trust.sessions).
    # Python 3.9 has no TOML parser: refuse any profile that is not clearly one kind.
    home = Path(os.environ.get("CODEX_HOME") or HOME / ".codex")
    if Path(name).name != name or not home.is_absolute():
        raise ValueError("unknown Codex profile")
    text = (home / f"{name}.config.toml").read_text(encoding="utf-8")
    rows = [r for r in map(str.strip, text.splitlines()) if r and r[0] != "#"]
    choices = [
        bool(re.match(r"""["']?model(_reasoning_effort)?["']?\s*=""", r)) for r in rows
    ]
    escaped = any(re.match(r'"[^"]*\\', r) for r in rows)  # "mo\u0064el" is model, too
    if escaped or (any(choices) and not all(choices)):
        raise ValueError("cannot separate the model from the profile's other settings")
    return not any(choices)


def options(tool, args):
    # Validate the entire launch before reporting. An unknown option can restrict access.
    if tool == "codex":
        yield "--no-daemon"
    rest = deque(args)
    while rest:
        arg = rest.popleft()
        if arg == "--":
            break  # the rest is the opening prompt
        flag, sep, inline = arg.partition("=")
        if (
            tool == "agy"
            and arg in ("-i", "--conversation")
            and list(rest)[:1] == ["--"]
        ):
            # agy takes "--" as their value, so what follows may still restrict it
            raise ValueError("unsupported launch option --")
        if not arg.startswith("-") or flag in OMIT[tool].split():
            continue
        if arg in SWITCHES[tool].split():
            yield arg
        elif tool == "claude" and flag == "--remote-control":
            yield arg
            if not sep and rest and not rest[0].startswith("-"):
                yield rest.popleft()
        elif flag in VALUE[tool].split():
            value = inline if sep else rest.popleft() if rest else ""
            if not value or value.startswith("-"):
                raise ValueError("missing launch option value")
            if flag == "--server" and value != "http://127.0.0.1:49375":
                raise ValueError("not the supervised OpenCode server")
            if flag in ("-c", "--config") and not re.fullmatch(
                r"""model_reasoning_effort=["']?[\w-]+["']?""", value
            ):
                raise ValueError("unsupported config override")
            if tool == "codex" and (
                flag in ("-m", "--model", "-c", "--config")
                or (flag in ("-p", "--profile") and not keep_profile(value))
            ):
                continue  # the thread's current choice wins over the launch
            yield from (flag, value)
            # claude's --add-dir takes a list; every word up to the next option is one of them
            while tool == "claude" and flag == "--add-dir" and not sep:
                if not rest or rest[0].startswith("-"):
                    break
                yield rest.popleft()
        else:
            # the flag's name only: its value may be private
            name = flag if re.fullmatch(r"--[\w-]{1,40}|-\w", flag) else "?"
            raise ValueError(f"unsupported launch option {name}")


def can_activate(cwd=None):
    # Check the same checkout before handing the terminal to mise. A client
    # exit after exec must never trigger a second launch.
    try:
        sp.run(
            [GUEST_MISE[0], "config", "ls", "--json"],
            cwd=cwd,
            stdin=sp.DEVNULL,
            stdout=sp.DEVNULL,
            stderr=sp.DEVNULL,
            timeout=10,
            check=True,
        )
    except (OSError, sp.SubprocessError):
        return False
    return True


def guest_command(args, cid=None, cwd=None, deadline=None):
    if args[0] == "opencode":
        return args
    if cid is None:
        ready = can_activate()
    else:
        # An older guest hook only recognizes a bare client after a title
        # change. Ask the guest itself before adding the prefix to hc's argv.
        try:
            ready = (
                capture(
                    *docker(cid, BIN, "can-activate", cwd),
                    timeout=remaining(deadline, 15),
                )
                == "ready"
            )
        except (OSError, sp.SubprocessError):
            ready = False
    if ready:
        return [*GUEST_MISE, *args]
    sys.stderr.write(
        "Herdr: guest or mise config not ready, keeping the original launch\n"
    )
    return args


def client_argv(argv):
    # The original hc command survives exec and a later rewrite of the process title.
    n = len(GUEST_MISE)
    return argv[n:] if len(argv) > n and argv[:n] == GUEST_MISE else argv


def launch(args):
    # The paid launcher supplies authentication only when it reconnects.
    if args[0] == "opencode" and "--server" in args:
        return [*PAID, "--session", args[-1]]
    if os.environ.get("container") == "docker":  # noqa: SIM112 - systemd uses lowercase
        return guest_command(args)
    return args


def capture(*argv, timeout=4):
    return sp.check_output(argv, text=True, stderr=sp.DEVNULL, timeout=timeout).strip()


def registry():
    path = STATE / "herdr-core" / (os.environ.get("HC_SESSION") or "default")
    info = path.stat()
    if info.st_mode & 0o077 or info.st_uid != os.getuid():
        raise ValueError("unsafe state directory")
    rows = json.loads((path / "terminals.json").read_bytes())["terminals"]
    return {r["address"]: r for r in rows.values()}


def report(pid, tty, args, token, cwd=None):
    def encode(value):
        return base64.b64encode(os.fsencode(value)).decode("ascii")

    words = ",".join(map(encode, [BIN, *args]))
    body = f"pid={pid}:time={int(time.time())}:argv={words}"
    if cwd:
        body += ":cwd=" + encode(cwd)
    mac = hashlib.sha256(f"{body}:{token}".encode()).hexdigest()
    with open(tty, "ab", buffering=0) as device:
        if not device.isatty():
            raise ValueError("no terminal")
        device.write(f"\033]7577;{body}:mac={mac}\033\\".encode())


def owner_tty(owner, root):
    # Only hook and login shells may sit between us, the client and the tab root.
    pid, device = os.getppid(), None
    while pid > 1:
        parent, tty, name = capture(
            "ps", "-o", "ppid=,tty=,comm=", "-p", str(pid)
        ).split(None, 2)
        if pid == owner and re.fullmatch(r"(tty\w+|pts/\d+)", tty):
            device = "/dev/" + tty
        elif Path(name).name not in ("sh", "bash", "dash", "zsh"):
            break
        if pid == root:
            if device:
                return device
            break
        pid = int(parent)
    raise ValueError("not the owning terminal")


def hook(tool, event):
    if "CODEX_HOOK_PROBE" in os.environ:
        return
    sid = event.get("session_id") or event.get("conversationId")
    if not sid or event.get("agent_id") or event.get("invocationNum", 0):
        return
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{5,127}", sid):
        return
    address = os.environ["HC_TERMINAL_ID"]
    row = registry()[address]
    current = json.loads(capture(HC, "get", address, "--json"))
    resume = row.get("resume")
    if not row["keep"] or not resume or current["pid"] != row["pid"]:
        return
    fg = current.get("foreground") or current
    program, *args = client_argv(fg["argv"])
    if Path(program).name != tool:
        return
    # A direct client may rewrite its process title. Trust its original launch.
    original = client_argv(row["argv"])
    if Path(original[0]).name == tool:
        if fg["pid"] != row["pid"]:
            return
        args = original[1:]
    else:
        # Herdr records the shell's argv on recovery, too. Keep the launch
        # options saved by rearm() or the first hook across client title changes.
        word = resume.get("words", {}).get(str(fg["pid"]), {})
        record = word.get("record")
        if record and record["argv"][:2] == [BIN, "exec"]:
            saved = record["argv"]
            if (
                record.get("gone_since") is not None
                or record["owner"]["pid"] != fg["pid"]
                or len(saved) < 5
                or saved[2] != tool
                or saved[-2] != RESUME[tool]
            ):
                return
            args = saved[3:-2]
        elif resume.get("rearmed"):
            # Do not overwrite a pending or unrelated recovery record.
            return
    tty = owner_tty(fg["pid"], row["pid"])
    # Codex and OpenCode remove the inherited token. Use only this terminal's record.
    argv = ["exec", tool, *options(tool, args), RESUME[tool], sid]
    project = os.environ.get("CLAUDE_PROJECT_DIR") if tool == "claude" else None
    report(fg["pid"], tty, argv, resume["token"], project or row["cwd"])
    return True


def rearm(*args):
    # A resumed client may not run another hook before the next restart.
    report(
        os.getpid(), os.ttyname(1), args, os.environ.pop("OSC7577_TOKEN"), os.getcwd()
    )


def docker(container, *cmd, tty=False):
    prefix = ["docker", "exec", "-u", "dev"]
    if tty:
        prefix.append("-it")
    return [*prefix, container, "bash", "-lc", 'exec "$@"', "bash", *cmd]


def remaining(deadline, limit):
    left = deadline - time.monotonic()
    if left <= 0:
        sys.exit("Herdr: timed out waiting for the original container or guest tab")
    return min(left, limit)


def inspect(container, deadline, field):
    cmd = ["docker", "inspect", "--type=container", "--format={{." + field + "}}"]
    try:
        result = sp.run(
            [*cmd, "--", container], capture_output=True, timeout=remaining(deadline, 5)
        )
    except sp.TimeoutExpired:
        return None
    if result.returncode:
        if b"no such container" in result.stderr.lower():
            sys.exit("Herdr: the original container was removed. Start a new tab.")
        return None
    return result.stdout.strip().decode()


def running(container, deadline):
    return inspect(container, deadline, "State.Running") == "true"


def guest(container, cwd, tool, *args):
    # A disconnected docker exec does not end its program. Keep the actual
    # agent in the guest's Herdr so a host-only restart just reattaches.
    if tool not in RESUME or not os.environ.get("OSC7577_TOKEN"):
        sys.exit("Start a supported agent in a kept Herdr terminal")
    deadline = time.monotonic() + RECOVERY_SECONDS

    while not (cid := inspect(container, deadline, "Id")):
        time.sleep(remaining(deadline, 2))
    name = "resume-" + os.urandom(10).hex()
    cmd = [
        "hc",
        "run",
        "--name",
        name,
        "--keep",
        "--no-parent",
        "--bg",
        "--json",
        "--cwd",
        cwd,
        "--",
        *guest_command([tool, *args], cid, cwd, deadline),
    ]
    while True:
        if running(cid, deadline):
            try:
                reply = capture(*docker(cid, *cmd), timeout=remaining(deadline, 15))
            except (sp.TimeoutExpired, sp.CalledProcessError):
                # A lost reply can mean the agent is already live. Never run it twice.
                cmd = ["hc", "get", name, "--json"]
            else:
                return attach(cid, json.loads(reply)["address"], tool, deadline)
        time.sleep(remaining(deadline, 2))


def attach(container, tab, tool, deadline=None):
    rearm("attach", container, tab, tool)
    if deadline is None:
        deadline = time.monotonic() + RECOVERY_SECONDS
    while True:
        if running(container, deadline):
            # Only waiting for recovery uses the budget. An attached TUI can run for days.
            started = time.monotonic()
            rc = sp.call(
                docker(container, "hc", "attach", tab, tty=True), stderr=sp.DEVNULL
            )
            now = time.monotonic()
            # Only a sustained viewer followed by detach or signal earns a fresh budget.
            if now - started >= 10 and rc in (0, 130, 137, 143):
                deadline = now + RECOVERY_SECONDS
            # A closed, missing, finished or cancelled tab ends the wrapper.
            # Docker can fail while inspect still reports a running container.
            if rc in (0, 3, 11, 130) and running(container, deadline):
                return rc
        time.sleep(remaining(deadline, 2))


def covered(row, tool):
    if not row.get("keep"):
        return False
    for word in (row.get("resume") or {}).get("words", {}).values():
        record = word.get("record")
        if not record or record.get("gone_since") is not None:
            continue
        cmd = record["argv"]
        if cmd[:2] == [BIN, "attach"]:
            _, _, container, tab, guest_tool = cmd
            if guest_tool != tool or not re.fullmatch("[0-9a-f]{64}", container):
                return False
            probe = docker(container, BIN, "check", tab, tool)
            try:
                return sp.run(probe, capture_output=True, timeout=5).returncode == 0
            except (OSError, sp.TimeoutExpired):
                return False
        if cmd[:3] == [BIN, "exec", tool] or (cmd and Path(cmd[0]).name == tool):
            return True
    return False


def refusal(tool, address, argv):
    """Why this launch cannot be kept, to end the check's line; empty when that is not why."""
    try:
        if Path(argv[0]).name != tool:  # a tab that starts a shell: ask what runs in it
            current = json.loads(capture(HC, "get", address, "--json"))
            argv = (current.get("foreground") or current)["argv"]
        if Path(argv[0]).name != tool:
            return ""
    except (
        OSError,
        sp.SubprocessError,
        ValueError,
        TypeError,
        LookupError,
        AttributeError,
    ):
        return ""  # an odd answer about one tab must not end the whole check
    try:
        list(options(tool, argv[1:]))
    except OSError:
        return ": cannot read the launch profile"
    except (AttributeError, TypeError):
        return ""  # an argument that is not text
    except ValueError as exc:
        return f": {exc}"
    return ""


def check(target=None, expected=None):
    live = json.loads(capture(HC, "ls", "--json"))["terminals"]
    rows = registry() if live else {}
    stamp = STATE / "herdr-resume-installed"
    installed = stamp.stat().st_mtime_ns // 1_000_000 if stamp.exists() else 0
    missing = False
    for item in live:
        address = item["address"]
        if item["state"] != "live" or not re.fullmatch(r"t[0-9a-z]+", address):
            continue
        row = rows[address]
        agent = item.get("agent")
        tool = NAMES.get(agent, agent)
        argv = client_argv(row.get("argv") or [""])
        if tool not in RESUME:
            tool = Path(argv[0]).name
            if tool == BIN and len(argv) > 2:
                if argv[1] == "exec":
                    tool = argv[2]
                elif argv[1] in ("docker", "attach") and len(argv) > 4:
                    tool = argv[4]
        if target == address:
            return int(tool != expected or not covered(row, tool))
        if not target and tool in RESUME and not covered(row, tool):
            started = row.get("program_started_ms") or row.get("created_ms", 0)
            legacy = 0 < started < installed
            prefix = "NOTE (before installation): " if legacy else ""
            why = refusal(tool, address, argv)
            sys.stderr.write(
                f"{prefix}{address} {tool} has no kept resume command{why}\n"
            )
            missing |= not legacy
    return int(missing or bool(target))


if __name__ == "__main__":
    mode, *args = sys.argv[1:] or [""]
    try:
        if mode == "can-activate":
            if can_activate(args[0]):
                sys.stdout.write("ready\n")
            sys.exit(0)
        if mode == "check":
            sys.exit(check(*args))
        if mode == "exec" and args[0] in RESUME:
            rearm(mode, *args)
            cmd = launch(args)
            os.execvp(cmd[0], cmd)
        if mode == "docker":
            sys.exit(guest(*args))
        if mode == "attach":
            sys.exit(attach(*args))
        if mode not in RESUME:
            sys.exit("Usage: herdr-resume docker CONTAINER CWD TOOL [ARGS...] | check")
        sent = os.environ.get("HC_TERMINAL_ID") and hook(mode, json.load(sys.stdin))
        if mode == "opencode" and not sent:
            raise ValueError("no report")
    except (
        OSError,
        ValueError,
        TypeError,
        LookupError,
        RuntimeError,
        sp.SubprocessError,
    ):
        if mode not in RESUME or mode == "opencode":
            sys.exit("Herdr: cannot inspect or resume this session")
    if mode == "agy":
        sys.stdout.write("{}\n")
