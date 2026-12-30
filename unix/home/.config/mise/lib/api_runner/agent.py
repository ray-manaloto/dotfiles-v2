"""`mise run api:agent`: one write-capable coding agent in one linked worktree, limited to plan-included API credit (D336).

anthropic runs `claude -p` through `runner.run` (the guards of `api:review`); openai runs OpenCode, because OpenAI does
not cover Codex on an API key. Either one runs behind the strict fnox proxy and inside one macOS sandbox: it writes only
the worktree and two folders of its own, reads nothing else in the home folder but the tools it needs, and reaches only
the proxy, which adds the key and lets nothing through but the provider's API. This module stays outside, so the agent
cannot touch the ledger or the cost report. The agent cannot commit or push either; the caller reviews and commits.

What runs outside the sandbox must not trust what the agent wrote. So the worktree's `.git` and every git-ignored file
that was there before (`.venv`, `mise.local.toml`) are read-only, new ignored files are listed with the changes, and the
answer and the logs go where the agent cannot write.

The commands that the agent runs get a clean environment without the proxy's password, so a script cannot make paid calls
that the budget does not see. This stops mistakes; it is no promise against an agent that attacks its own CLI.

fnox has a sandbox of its own (`proxy run --sandbox`), but on macOS it either refuses OpenCode's private server or opens
every local port, the relay of the owner's browser included. These rules open exactly one port.
"""

from __future__ import annotations

import contextlib
import ctypes
import fcntl
import logging
import os
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

import cyclopts
import orjson
import psutil
from pydantic import ValidationError

from api_runner.cli import report_cost, resolve_state_dir
from api_runner.runner import (
    FORCED_ENV,
    KEY_REJECTED_RE,
    SECRET_RE,
    RunnerError,
    RunSpec,
    build_argv,
    key_rejected,
    kill_tree,
    resolve_claude_bin,
    run,
    stderr_tail,
)
from dotfiles_py.generated.api_ledger_schema import ApiPool
from dotfiles_py.generated.api_runner_schema import (
    ApiAgentResponse,
    ApiRunnerEffort,
    ApiRunnerErrorCode,
    ApiRunnerErrorEntry,
    ApiRunnerRunResult,
    ApiRunnerUsage,
)
from dotfiles_py.generated.common.envelope_schema import CommonReturnCode, ReturnEntry
from dotfiles_py.logging import configure_logging, get_logger
from dotfiles_py.time_ns import now_ns_pair

FNOX = Path(__file__).resolve().parents[4] / ".config/fnox"
CLAUDE_TOOLS = ("Bash", "Edit", "Glob", "Grep", "Read", "Write")
DEFAULT_MODEL = {ApiPool.ANTHROPIC: "sonnet", ApiPool.OPENAI: "gpt-6.2-sol"}
PROFILE = {ApiPool.ANTHROPIC: "api-credit", ApiPool.OPENAI: "api-coding"}
OPENAI_KEY = "OPENAI_CODING_API_KEY"
# Only the interpreter, installed tools and packages need to be readable in a virtual environment.
VENV_RUNTIME = {"pyvenv.cfg", "bin", "lib", "lib64"}
SYSTEM_PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def invalid(message: str) -> RunnerError:
    return RunnerError(ApiRunnerErrorCode.ERR_INVALID_INPUT, message)


def git(
    worktree: Path, *args: str, git_dir: Path | None = None, wrap: Sequence[str] = (), extra: Sequence[str] = ()
) -> str:  # fmt: skip
    """Run git without hooks and without an index refresh.

    `git_dir` pins the git folder, so that a `.git` in the worktree is not looked at. For worktree inspection, `wrap`
    is the sandbox and `extra` its git settings.
    """
    pin = [f"--git-dir={git_dir}", f"--work-tree={worktree}"] if git_dir else []
    settings = ["core.fsmonitor=false", "core.hooksPath=/dev/null", *extra]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {"HK": "0"}  # fmt: skip
    if wrap:
        # The user's own git settings are closed there.
        env |= {"GIT_CONFIG_GLOBAL": "/dev/null", "XDG_CONFIG_HOME": "/nonexistent"}
    try:
        proc = subprocess.run(
            [*wrap, "git", "--no-optional-locks", *(x for c in settings for x in ("-c", c)), "-C", str(worktree), *pin, *args],
            capture_output=True, text=True, check=False, env=env, timeout=120,
        )  # fmt: skip
    except subprocess.TimeoutExpired as exc:
        raise invalid(f"git {args[0]} took too long in the worktree") from exc
    if proc.returncode != 0:
        raise invalid(f"git {args[0]} failed in the worktree")
    return proc.stdout.rstrip("\n")


def get_config(root: Path, *args: str) -> str:
    try:
        return git(root, "config", *args)
    except RunnerError:  # not set
        return ""


def without_filters(root: Path) -> list[str]:
    """Settings that switch off every filter of the repository.

    A filter can be a script in the worktree, which the agent may have changed. Without it, `git status` can only list
    too many files, never too few.
    """
    keys = get_config(root, "--name-only", "--get-regexp", r"^filter\..").splitlines()
    names = sorted({key.removeprefix("filter.").rpartition(".")[0] for key in keys})
    return [f"filter.{n}.{x}" for n in names for x in ("clean=", "process=", "required=false")]  # fmt: skip


def user_excludes(root: Path) -> Path:
    """The user's own list of ignored files."""
    name = get_config(root, "--path", "--get", "core.excludesFile")
    default = (
        Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        / "git/ignore"
    )
    return Path(name) if name else default


def check_worktree(
    path: Path, lock: contextlib.ExitStack
) -> tuple[Path, Path, Path, dict[str, Any]]:
    """Lock a linked worktree and check that it is clean; return the paths and settings to inspect it again."""
    if not path.is_dir():
        raise invalid("--worktree is not a directory")
    root = path.resolve()
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise invalid("--worktree is not the root of a git worktree")
    own, common = (
        Path(git(root, "rev-parse", "--path-format=absolute", flag)).resolve()
        for flag in ("--git-dir", "--git-common-dir")
    )
    if own == common:
        raise invalid("--worktree is a main checkout; use a linked worktree")
    # The worktree's own git directory gives the lock a stable identity, independent of --state-dir.
    fd = os.open(own, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    lock.callback(os.close, fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise invalid("an api:agent run is already running in this worktree") from exc
    excludes = user_excludes(root)
    inspect: dict[str, Any] = {
        "git_dir": own,
        "wrap": inspection(Path.home(), root, [own, common, excludes, excludes.resolve()]),
        "extra": [f"core.excludesFile={excludes}", *without_filters(root)],
    }  # fmt: skip
    entries = git(root, "ls-files", "-v", "--stage", "-z", **inspect).split("\0")
    if any(entry.startswith("S ") or entry[:1].islower() for entry in entries):
        raise invalid("the worktree has files marked skip-worktree or assume-unchanged")
    if any(entry[2:].startswith("160000 ") for entry in entries):
        raise invalid(
            "the repository has submodules; changes in them would not be reported"
        )
    if git(root, "status", "--porcelain", "--untracked-files=normal", **inspect):
        raise invalid("the worktree has uncommitted changes; commit them first")
    return root, own, common, inspect


def ignored_files(root: Path, **how: Any) -> dict[str, int]:
    """Git-ignored paths and their inodes; a folder that is ignored as a whole is one entry."""
    listed = git(root, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory", **how)  # fmt: skip
    paths = (name.rstrip("/") for name in listed.split("\0") if name)
    return {name: (root / name).lstat().st_ino for name in paths}


def private_files(root: Path, ignored: Iterable[str]) -> list[Path]:
    """Keep private files hidden whether Git lists a venv as a whole or lists its contents."""
    hidden = set()
    for name in ignored:
        path = root / name
        if path.name == ".venv" and not path.is_symlink() and path.is_dir():
            hidden.update(p for p in path.iterdir() if p.name not in VENV_RUNTIME)
        elif path.parent.name == ".venv" and path.name in VENV_RUNTIME:
            continue
        elif path.name != "node_modules" or path.is_symlink() or not path.is_dir():
            hidden.add(path)
    return sorted(hidden)


def nested_git(root: Path, skip: Iterable[str]) -> set[str]:
    """Every `.git` and unreadable folder below the root, which `git status` does not show. `skip`: ignored paths, read-only for the agent."""
    skipped, found = {str(root / name) for name in skip}, set()

    def unreadable(exc: OSError) -> None:
        # Git leaves such a folder out with a warning only, so name it here.
        found.add(os.path.relpath(exc.filename, root))

    for folder, dirs, files in os.walk(root, onerror=unreadable):
        found |= {os.path.relpath(os.path.join(folder, n), root) for n in (*dirs, *files) if n.lower() == ".git"}  # fmt: skip
        dirs[:] = [d for d in dirs if d.lower() != ".git" and os.path.join(folder, d) not in skipped]  # fmt: skip
    return found - {".git"}


def changes(
    root: Path, ignored_before: Mapping[str, int], git_before: Iterable[str], **how: Any
) -> list[str]:
    """What the caller has to review: `git status` lines, then ignored paths and git folders that are new (`!!`)."""
    new = {name for name, inode in ignored_files(root, **how).items() if ignored_before.get(name) != inode}  # fmt: skip
    new |= nested_git(root, ignored_before) - set(git_before)
    return git(root, "status", "--porcelain", "--untracked-files=normal", **how).splitlines() + [f"!! {name}" for name in sorted(new)]  # fmt: skip


def sandbox_profile(
    home: Path, root: Path, write: Iterable[Path], frozen: Iterable[Path], read: Iterable[Path], port: int | None,
    hidden: Sequence[Path] = (),
) -> str:  # fmt: skip
    """Seatbelt rules; the last matching rule wins. `port` is the one local port the agent may serve and use.

    `frozen` is read-only, `hidden` is not readable either.
    """
    write = [root, *write]

    def paths(items: Iterable[Path]) -> str:
        items = list(items)
        if any(ord(char) < 32 and char not in "\t\n" for item in items for char in str(item)):  # fmt: skip
            raise invalid("a git-ignored file has a control character in its name")
        return " ".join(f"(subpath {orjson.dumps(str(p)).decode()})" for p in items)

    writable = paths(write)
    frozen = list(frozen)
    # Renaming a folder above a read-only path would put that path out of the rules' reach, so those folders stay too.
    # So do the writable folders: the worktree, which must not be swapped, and the run's own, which `leftovers` asks for.
    above = {p for f in frozen for p in f.parents if p.is_relative_to(root)} | set(
        write
    )
    fixed = " ".join(
        f"(literal {orjson.dumps(str(p)).decode()})" for p in sorted(above)
    )
    closed = paths([home, *map(Path, ("/private/tmp", "/private/var/folders", "/Volumes"))])  # fmt: skip
    # No other system service: keychain, clipboard, other apps, preferences and launchd stay out of reach.
    services = ("system.opendirectoryd.libinfo", "system.notification_center", "system.logger", "logd", "trustd", "trustd.agent")  # fmt: skip
    devices = " ".join(f'(literal "/dev/{name}")' for name in ("null", "zero", "random", "urandom", "dtracehelper"))  # fmt: skip
    rules = [
        "(version 1)",
        "(allow default)",
        f"(deny file-read* {closed})",
        f"(allow file-read-metadata {closed})",
        f"(allow file-read* {writable} {paths(read)})",
        f"(deny file-read-data {paths(hidden)})" if hidden else "",
        # The user's other terminals, and the disks.
        '(deny file-read* (regex #"^/dev/(tty|pty|ptmx|cu|disk|rdisk)"))',
        "(deny file-write*)",
        f'(allow file-write* {writable} {devices} (subpath "/dev/fd"))',
        f"(deny file-write* {paths(frozen)})",
        f"(deny file-write-unlink {fixed})",
        # The environment of the user's other processes can hold tokens.
        '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))',
        "(deny process-info*)",
        "(allow process-info* (target same-sandbox))",
        "(deny mach-priv-task-port)",
        "(deny signal)",
        "(allow signal (target same-sandbox))",
        "(deny job-creation)",
        "(deny mach-lookup)",
        f"(allow mach-lookup {' '.join(f'(global-name "com.apple.{name}")' for name in services)})",
        # `open` would start a program outside the sandbox.
        "(deny lsopen)",
        "(deny appleevent-send)",
        "(deny user-preference*)",
        "(deny network*)",
        '(allow network-outbound (remote ip (param "PROXY")))',
    ]
    if port is not None:
        rules += [
            f'(allow network-bind network-inbound (local ip "localhost:{port}"))',
            f'(allow network-outbound (remote ip "localhost:{port}"))',
        ]
    return "\n".join(rules)


def inspection(home: Path, root: Path, read: Iterable[Path]) -> list[str]:
    """The sandbox for git inspection: it reads the worktree and `read`; it writes, sends and starts nothing."""
    if sys.platform != "darwin":
        return []
    rules = sandbox_profile(home, root, [], [], read, None)
    rules += '\n(deny file-write*)\n(allow file-write* (literal "/dev/null"))\n(deny network* process-fork)'
    return ["/usr/bin/sandbox-exec", "-D", "PROXY=localhost:1", "-p", rules]


def leftovers(own: Path, box: Path, since: float) -> list[psutil.Process]:
    """The live processes of this run's sandbox, whatever their parent, session or environment.

    Asks the kernel: this sandbox may write `own`, the run's private folder, but not `box`, the folder around it. A wider
    sandbox may write both, any other one neither. A run that ended can leave a server or watcher behind, which would go
    on writing the worktree while somebody reviews it.
    """
    if sys.platform != "darwin":
        return []
    check = ctypes.CDLL(None).sandbox_check
    check.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
    ]  # the path is variadic

    def denied(pid: int, path: Path) -> bool:
        return check(pid, b"file-write-create", 1, ctypes.c_char_p(os.fsencode(path))) == 1  # fmt: skip

    me = psutil.Process()
    ours = {me.pid, *(p.pid for p in me.parents())}
    found = []
    for proc in psutil.process_iter():
        with contextlib.suppress(psutil.Error):
            if proc.pid not in ours and proc.create_time() >= since - 1 and denied(proc.pid, box) and not denied(proc.pid, own):  # fmt: skip
                found.append(proc)
    return found


def end_leftovers(own: Path, box: Path, since: float) -> None:
    """Kill what is left of the run. Repeats, because a process can start another one meanwhile."""
    for _ in range(20):
        if not (left := leftovers(own, box, since)):
            return
        for proc in left:
            with contextlib.suppress(psutil.Error):
                proc.kill()
        psutil.wait_procs(left, timeout=0.5)
    raise RunnerError(
        ApiRunnerErrorCode.ERR_COMMAND_FAILED,
        "processes of the agent are still running",
    )


def write_env(path: Path, env: Mapping[str, str]) -> Path:
    """The agent's variables as a private file, because every user can read the arguments of a process."""
    path.touch(mode=0o600)
    path.write_text("".join(f"export {k}={shlex.quote(v)}\n" for k, v in env.items()))
    return path


def wrapper(profile: str, rules: str, env_file: Path) -> list[str]:
    """fnox adds the proxy, CA and placeholder variables; the sandbox learns the proxy's port from them.

    The file with the agent's variables is gone before the agent starts, so the shells of its tools cannot read it.
    """
    return [
        "fnox", "--non-interactive", "-c", str(FNOX / f"{profile}.toml"), "-P", profile, "--no-defaults", "proxy", "run", "--",
        "/bin/sh", "-c",
        'set -e; . "$1"; /bin/rm "$1"; shift; port="${HTTPS_PROXY##*:}"; '
        'exec /usr/bin/sandbox-exec -D "PROXY=localhost:${port%/}" -p "$0" "$@"',
        rules, str(env_file),
    ]  # fmt: skip


def outer_env(parent: Mapping[str, str], run_dir: Path) -> dict[str, str]:
    """What fnox itself needs. Everything else (logins, tokens, sockets) never reaches the agent."""
    keep = ("HOME", "USER", "LOGNAME", "PATH", "LANG", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME")  # fmt: skip
    env = {name: parent[name] for name in keep if name in parent}
    return env | {"TMPDIR": str(run_dir / "proxy")}


def private_env(run_dir: Path) -> dict[str, str]:
    """A private home, so no user config, login or history is used."""
    home = run_dir / "home"
    return {
        "HOME": str(home),
        "TMPDIR": str(run_dir / "tmp"),
        "PATH": SYSTEM_PATH,
        "SHELL": str(run_dir / "bin/bash"),
        **{f"XDG_{kind}_HOME": str(home / kind.lower()) for kind in ("CONFIG", "DATA", "STATE", "CACHE")},
    }  # fmt: skip


def tool_shell(worktree: Path, run_dir: Path) -> str:
    """The shell for the agent's commands: bash with nothing of the agent's own environment."""
    env = private_env(run_dir) | {
        "PATH": f"{worktree}/.venv/bin:{SYSTEM_PATH}",
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "en_US.UTF-8",
        "TERM": "dumb",
    }
    pairs = " ".join(shlex.quote(f"{k}={v}") for k, v in env.items())
    return f'#!/bin/sh\nexec /usr/bin/env -i {pairs} /bin/bash "$@"\n'


def claude_env(run_dir: Path) -> dict[str, str]:
    return FORCED_ENV | {
        "CLAUDE_CODE_SHELL": str(run_dir / "bin/bash"),
        "CLAUDE_CONFIG_DIR": str(run_dir / "home" / "claude"),
        "CLAUDE_CODE_TMPDIR": str(run_dir / "tmp"),
    }


def opencode_config(model: str, shell: Path) -> dict:
    deny = ("subagent", "webfetch", "websearch", "question")
    return {
        "$schema": "https://opencode.ai/config.json",
        "model": f"openai/{model}",
        "update": "disable",
        "share": "disabled",
        "shell": str(shell),
        # Compaction calls a model whose cost the event stream does not show.
        "compaction": {"auto": False},
        "policies": [
            {"action": "provider.use", "resource": "*", "effect": "deny"},
            {"action": "provider.use", "resource": "openai", "effect": "allow"},
        ],
        "permissions": [{"action": a, "resource": "*", "effect": "deny"} for a in deny],
        "providers": {"openai": {"settings": {"apiKey": f"{{env:{OPENAI_KEY}}}"}}},
    }


# `run --standalone` starts its server on a random port, which the sandbox cannot name, so start it on a known one.
OPENCODE_SCRIPT = """
"$0" serve --hostname 127.0.0.1 --port "$1" >/dev/null &
trap 'kill $!' EXIT
i=0
until /usr/bin/curl -s --noproxy '*' -o /dev/null "http://127.0.0.1:$1/"; do
	i=$((i + 1)); [ "$i" -lt 150 ] || { echo "the OpenCode server did not start" >&2; exit 1; }
	sleep 0.2
done
"$0" --server "http://127.0.0.1:$1" run --format json --auto --title api-agent
"""


def opencode_argv(binary: str, port: int) -> list[str]:
    # A fixed title stops OpenCode from calling a second model to make one up. The prompt goes over stdin.
    return ["/bin/sh", "-c", OPENCODE_SCRIPT, binary, str(port)]


def free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as server:
        return server.getsockname()[1]


def opencode_env(model: str, run_dir: Path) -> dict[str, str]:
    return {
        "OPENCODE_CONFIG_CONTENT": orjson.dumps(
            opencode_config(model, run_dir / "bin/bash")
        ).decode(),
        "OPENCODE_CONFIG_PROJECT_DISABLE": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_PASSWORD": secrets.token_hex(16),
    }


def _error_text(event: Mapping) -> str:
    """The provider's own error text, bounded and without anything that looks like a key."""
    error = event.get("error")
    data = error.get("data") if isinstance(error, Mapping) else None
    for place in (data, error):
        if isinstance(place, Mapping) and isinstance(place.get("message"), str):
            return SECRET_RE.sub("<redacted>", place["message"])[:240] or "no text"
    return "no text"


class Meter:
    """Adds up what OpenCode reports per model step and says when the run has to stop."""

    def __init__(self, budget_usd: float) -> None:
        self.budget = Decimal(str(budget_usd))
        self.cost = Decimal(0)
        self.steps = self.input = self.output = self.cached = self.written = 0
        self.text: str | None = None
        self.finished = False

    def feed(self, event: Mapping) -> ApiRunnerErrorEntry | None:
        kind, part = event.get("type"), event.get("part") or {}
        if kind == "text":
            self.text = str(part.get("text") or "")
        elif kind == "error":
            if KEY_REJECTED_RE.search(_error_text(event)):
                return key_rejected("OpenAI")
            return ApiRunnerErrorEntry(
                code=ApiRunnerErrorCode.ERR_MODEL_ERROR,
                message=f"OpenCode reported: {_error_text(event)}",
            )
        elif kind == "step_finish":
            cost, tokens = part.get("cost"), part.get("tokens") or {}
            self.steps += 1
            self.input += int(tokens.get("input") or 0)
            self.output += int(tokens.get("output") or 0)
            cache = tokens.get("cache") or {}
            self.cached += int(cache.get("read") or 0)
            self.written += int(cache.get("write") or 0)
            self.finished = part.get("reason") == "stop"
            if (
                isinstance(cost, bool)
                or not isinstance(cost, int | float)
                or not 0 < cost < float("inf")
            ):
                return ApiRunnerErrorEntry(
                    code=ApiRunnerErrorCode.ERR_MODEL_ERROR,
                    message="OpenCode reported no cost for a step, so the budget cannot be kept",
                )
            amount = Decimal(str(cost))
            self.cost += amount
            # The next step costs about as much as this one: stop before it would pass the budget.
            if self.cost + (0 if self.finished else amount) > self.budget:
                return ApiRunnerErrorEntry(
                    code=ApiRunnerErrorCode.ERR_BUDGET_EXCEEDED,
                    message=f"stopped at ${self.cost:.4f} of ${self.budget:.2f}",
                )
        return None

    def usage(self, duration_ms: int) -> ApiRunnerUsage | None:
        if not self.steps:
            return None
        return ApiRunnerUsage(
            total_cost_usd=float(self.cost),
            num_turns=self.steps,
            duration_ms=duration_ms,
            input_tokens=self.input,
            output_tokens=self.output,
            cache_read_input_tokens=self.cached,
            cache_creation_input_tokens=self.written,
        )


def run_opencode(
    argv: Sequence[str], env: Mapping[str, str], cwd: Path, prompt: str, budget: float, timeout: int, log: Path,
    reap: Callable[[], None] = lambda: None,
) -> ApiRunnerRunResult:  # fmt: skip
    """`reap` ends what `kill_tree` cannot find at the time limit: processes whose parent is gone."""
    meter, errors, started = Meter(budget), [], time.monotonic()
    timed_out, read_all = threading.Event(), False
    with log.open("wb") as err:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=dict(env), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err
        )  # fmt: skip

        def expire() -> None:
            timed_out.set()
            kill_tree(proc)
            with contextlib.suppress(RunnerError):
                reap()

        watchdog = threading.Timer(timeout, expire)
        watchdog.daemon = True
        watchdog.start()
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(prompt.encode())
            proc.stdin.close()
            for line in proc.stdout:
                try:
                    event = orjson.loads(line)
                except orjson.JSONDecodeError:
                    continue
                if isinstance(event, dict) and (problem := meter.feed(event)):
                    errors.append(problem)
                    break
            else:
                read_all = True
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            # An event in a shape we do not know cannot be metered, so the run ends.
            errors.append(_failed(f"{type(exc).__name__}: {exc}"))
        finally:
            try:
                if not read_all:
                    kill_tree(proc)
                code = proc.wait()
            finally:
                watchdog.cancel()
                watchdog.join()
    if timed_out.is_set():
        errors.append(
            ApiRunnerErrorEntry(
                code=ApiRunnerErrorCode.ERR_TIMEOUT, message=f"exceeded {timeout}s"
            )
        )
    elif not errors and (code != 0 or not meter.finished):
        errors.append(_failed(f"OpenCode exited {code} without a finished answer", stderr_tail(log)))  # fmt: skip
    return ApiRunnerRunResult(
        api_key_source=OPENAI_KEY,
        usage=meter.usage(int((time.monotonic() - started) * 1000)),
        result_text=meter.text,
        guard_errors=errors,
    )


def _failed(message: str, tail: str | None = None) -> ApiRunnerErrorEntry:
    return ApiRunnerErrorEntry(
        code=ApiRunnerErrorCode.ERR_COMMAND_FAILED,
        message=message[:300],
        detail={"stderr_tail": tail} if tail else None,
    )


app = cyclopts.App(name="api-agent", version_flags=())


@app.default
def agent(
    *,
    pool: ApiPool,
    worktree: Path,
    prompt_file: Path,
    model: str | None = None,
    effort: ApiRunnerEffort = ApiRunnerEffort.MEDIUM,
    max_budget_usd: float = 2.0,
    timeout_sec: int = 1800,
    state_dir: Path | None = None,
    dry_run: bool = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json", negative="")] = False,
) -> int:
    """Run one coding agent; --dry-run checks every input without a credential or a request."""
    state = resolve_state_dir(state_dir)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    configure_logging(jsonl_path=state / "usage.log.jsonl", level=logging.WARNING, file_level=logging.INFO)  # fmt: skip
    stamp, ns = now_ns_pair()
    run_dir = state / f"agent-{ns}"
    model = model or DEFAULT_MODEL.get(pool, "")
    argv: list[str] = []
    changed: list[str] = []
    late: list[ApiRunnerErrorEntry] = []
    with contextlib.ExitStack() as lock:
        try:
            if pool not in DEFAULT_MODEL:
                raise invalid(f"no agent for pool {pool.value}")
            root, git_dir, common, inspect = check_worktree(worktree, lock)
            prompt = prompt_file.read_text()
            if not prompt.strip():
                raise invalid("the prompt file is empty")
            claude = pool is ApiPool.ANTHROPIC
            binary = resolve_claude_bin() if claude else str(Path.home() / ".opencode/bin/opencode")  # fmt: skip
            if binary is None or not os.access(binary, os.X_OK):
                raise invalid("the agent CLI is not installed")
            # RunSpec checks the budget and time limits for both pools; only Claude's model has a closed list.
            spec = RunSpec(
                model=model if claude else "sonnet", effort=effort, cwd=str(root), max_turns=60, max_budget_usd=max_budget_usd,
                timeout_sec=timeout_sec, config_dir=str(run_dir / "claude"), claude_bin=binary,
            )  # fmt: skip
            port = None
            argv = (
                build_argv(spec, CLAUDE_TOOLS)
                if claude
                else opencode_argv(binary, port := free_port())
            )
            result = None
            if not dry_run:
                for sub in ("home", "tmp", "proxy", "bin"):
                    (run_dir / sub).mkdir(parents=True, mode=0o700)
                shell = run_dir / "bin/bash"
                shell.write_text(tool_shell(root, run_dir))
                shell.chmod(0o500)
                before = ignored_files(root, **inspect)
                git_before = nested_git(root, before)
                tools = {Path(binary).parent, Path(binary).resolve().parent}
                box = run_dir.resolve()
                read = [*sorted(tools), Path.home() / ".local/share/mise/installs", box]
                if claude:
                    read.append(common)
                frozen = [git_dir, *(root / name for name in (".git", *before))]
                hidden = private_files(root, before)
                if not claude:
                    # OpenAI may train on what it gets, and local branches of other work can be private. So no git there.
                    hidden.append(common)
                rules = sandbox_profile(
                    Path.home(), root, [box / "home", box / "tmp"], frozen, read, port, hidden
                )  # fmt: skip
                env, inner = outer_env(os.environ, run_dir), private_env(run_dir)
                inner |= claude_env(run_dir) if claude else opencode_env(model, run_dir)
                wrap = wrapper(
                    PROFILE[pool], rules, write_env(run_dir / "env.sh", inner)
                )
                # `api:stop`, Ctrl-C and a closed terminal leave through `finally`, so that nothing stays behind.
                # From then on they are ignored, because another one must not cut the clean-up short.
                before_run = {
                    s: handler
                    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
                    if (handler := signal.getsignal(s)) is not None
                }

                def ignore_signals() -> None:
                    for number in before_run:
                        signal.signal(number, signal.SIG_IGN)

                def stop(number: int, _frame: object) -> None:
                    ignore_signals()
                    sys.exit(128 + number)

                for number, handler in before_run.items():
                    if handler != signal.SIG_IGN:  # nohup
                        signal.signal(number, stop)
                started = time.time()

                def reap() -> None:
                    end_leftovers(box / "tmp", box, started)

                try:
                    result = (
                        run(spec, prompt, env, tools=CLAUDE_TOOLS, wrap=wrap, reap=reap)
                        if claude
                        else run_opencode([*wrap, *argv], env, root, prompt, max_budget_usd, timeout_sec, run_dir / "opencode-stderr.log", reap)
                    )  # fmt: skip
                except RunnerError as exc:
                    result = ApiRunnerRunResult(guard_errors=[exc.entry])
                except Exception as exc:
                    result = ApiRunnerRunResult(guard_errors=[_failed(f"agent run failed ({type(exc).__name__})")])  # fmt: skip
                finally:
                    ignore_signals()
                    try:
                        reap()
                    except RunnerError as exc:
                        late.append(exc.entry)
                    except Exception as exc:
                        late.append(
                            _failed(f"agent cleanup failed ({type(exc).__name__})")
                        )
                    finally:
                        for number, handler in before_run.items():
                            signal.signal(number, handler)
                # Report edits after a failed run too. A signal still exits straight after cleanup.
                try:
                    changed = changes(root, before, git_before, **inspect)
                except Exception as exc:
                    reason = str(exc) if isinstance(exc, RunnerError) else type(exc).__name__  # fmt: skip
                    late.append(_failed(f"the run is finished, but its changes could not be listed: {reason}"))  # fmt: skip
        except (RunnerError, OSError, ValueError) as exc:
            text = str(exc.errors()[0]["msg"]) if isinstance(exc, ValidationError) else str(exc)  # fmt: skip
            entry = exc.entry if isinstance(exc, RunnerError) else ApiRunnerErrorEntry(code=ApiRunnerErrorCode.ERR_INVALID_INPUT, message=text[:300])  # fmt: skip
            result = ApiRunnerRunResult(guard_errors=[entry])
            rejected = True
        else:
            rejected = False
        errors = [*(result.guard_errors if result else []), *late]
        answer = None
        if result is not None and result.result_text:
            answer = run_dir / "answer.md"
            answer.write_text(result.result_text)
        code = CommonReturnCode.RET_PARTIAL if errors else CommonReturnCode.RET_DRY_RUN if dry_run else CommonReturnCode.RET_OK  # fmt: skip
        response = ApiAgentResponse(
            pool=pool,
            model=model or "none",
            worktree=str(worktree),
            dry_run=dry_run,
            argv=argv,
            usage=result.usage if result else None,
            result_path=str(answer) if answer else None,
            changed_files=changed,
            timestamp=stamp,
            timestamp_unix_ns=ns,
            errors=errors,
            returns=[ReturnEntry(code=code)],
        )  # fmt: skip
        log = get_logger("api_runner")
        report_cost(response, log)
        log.info("api_agent_finished", response=response)
        _print(response, json_out)
        return 2 if rejected else 1 if errors else 0


def _print(response: ApiAgentResponse, json_out: bool) -> None:
    if json_out:
        sys.stdout.write(orjson.dumps(response.model_dump(mode="json")).decode() + "\n")
        return
    status = "FAILED" if response.errors else "DRY_RUN" if response.dry_run else "OK"
    cost = f"${response.usage.total_cost_usd:.4f} steps={response.usage.num_turns}" if response.usage else "no usage"  # fmt: skip
    sys.stdout.write(
        f"api:agent {status} pool={response.pool.value} model={response.model} {cost} "
        f"changed={len(response.changed_files)} answer={response.result_path}\n"
    )
    for err in response.errors:
        sys.stdout.write(f"  {err.code.value}: {err.message}\n")


def main(argv: Sequence[str] | None = None) -> int:
    return app(argv, result_action="return_value")
