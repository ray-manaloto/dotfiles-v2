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
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Annotated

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
SYSTEM_PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def invalid(message: str) -> RunnerError:
    return RunnerError(ApiRunnerErrorCode.ERR_INVALID_INPUT, message)


def git(worktree: Path, *args: str, git_dir: Path | None = None) -> str:
    """`git_dir` pins the git folder, so that a `.git` in the worktree is not looked at."""
    pin = [f"--git-dir={git_dir}", f"--work-tree={worktree}"] if git_dir else []
    proc = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-C", str(worktree), *pin, *args], capture_output=True, text=True, check=False
    )  # fmt: skip
    if proc.returncode != 0:
        raise invalid(f"git {args[0]} failed in the worktree")
    return proc.stdout.rstrip("\n")


def check_worktree(path: Path) -> tuple[Path, Path, Path]:
    """The root of a clean, linked worktree, its git folder and the common git folder; anything else is refused."""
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
    if git(root, "status", "--porcelain"):
        raise invalid("the worktree has uncommitted changes; commit them first")
    return root, own, common


def ignored_files(root: Path, git_dir: Path) -> dict[str, int]:
    """Git-ignored paths and their inodes; a folder that is ignored as a whole is one entry."""
    listed = git(root, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory", git_dir=git_dir)  # fmt: skip
    paths = (name.rstrip("/") for name in listed.split("\0") if name)
    return {name: (root / name).lstat().st_ino for name in paths}


def changes(root: Path, git_dir: Path, ignored_before: Mapping[str, int]) -> list[str]:
    """What the caller has to review: `git status` lines, then ignored paths that are new (`!!`)."""
    new = [f"!! {name}" for name, inode in ignored_files(root, git_dir).items() if ignored_before.get(name) != inode]  # fmt: skip
    return git(root, "status", "--porcelain", "--ignore-submodules=all", git_dir=git_dir).splitlines() + new  # fmt: skip


def sandbox_profile(
    home: Path, root: Path, write: Iterable[Path], frozen: Iterable[Path], read: Iterable[Path], port: int | None
) -> str:  # fmt: skip
    """Seatbelt rules; the last matching rule wins. `port` is the one local port the agent may serve and use."""
    write = [root, *write]

    def paths(items: Iterable[Path]) -> str:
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
    # Keychain, clipboard, other apps and the user's preferences.
    services = ("SecurityServer", "securityd.xpc", "pasteboard.1", "coreservices.appleevents", "cfprefsd.daemon", "cfprefsd.agent")  # fmt: skip
    rules = [
        "(version 1)",
        "(allow default)",
        f"(deny file-read* {closed})",
        f"(allow file-read-metadata {closed})",
        f"(allow file-read* {writable} {paths(read)})",
        "(deny file-write*)",
        f'(allow file-write* {writable} (subpath "/dev"))',
        f"(deny file-write* {paths(frozen)})",
        f"(deny file-write-unlink {fixed})",
        # The environment of the user's other processes can hold tokens.
        '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))',
        "(deny process-info*)",
        "(allow process-info* (target same-sandbox))",
        "(deny mach-priv-task-port)",
        "(deny signal)",
        "(allow signal (target same-sandbox))",
        f"(deny mach-lookup {' '.join(f'(global-name "com.apple.{name}")' for name in services)})",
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


def wrapper(profile: str, rules: str, child_env: Mapping[str, str]) -> list[str]:
    """fnox adds the proxy, CA and placeholder variables; the sandbox learns the proxy's port from them."""
    return [
        "fnox", "--non-interactive", "-c", str(FNOX / f"{profile}.toml"), "-P", profile, "--no-defaults", "proxy", "run", "--",
        "/bin/sh", "-c", 'port="${HTTPS_PROXY##*:}"; exec /usr/bin/sandbox-exec -D "PROXY=localhost:${port%/}" -p "$0" "$@"', rules,
        "/usr/bin/env", *(f"{k}={v}" for k, v in child_env.items()),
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
        self.budget = budget_usd
        self.cost = 0.0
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
            if not isinstance(cost, int | float) or not cost > 0:
                return ApiRunnerErrorEntry(
                    code=ApiRunnerErrorCode.ERR_MODEL_ERROR,
                    message="OpenCode reported no cost for a step, so the budget cannot be kept",
                )
            self.cost += cost
            # The next step costs about as much as this one: stop before it would pass the budget.
            if not self.finished and self.cost + cost > self.budget:
                return ApiRunnerErrorEntry(
                    code=ApiRunnerErrorCode.ERR_BUDGET_EXCEEDED,
                    message=f"stopped at ${self.cost:.4f} of ${self.budget:.2f}",
                )
        return None

    def usage(self, duration_ms: int) -> ApiRunnerUsage | None:
        if not self.steps:
            return None
        return ApiRunnerUsage(
            total_cost_usd=self.cost,
            num_turns=self.steps,
            duration_ms=duration_ms,
            input_tokens=self.input,
            output_tokens=self.output,
            cache_read_input_tokens=self.cached,
            cache_creation_input_tokens=self.written,
        )


def run_opencode(
    argv: Sequence[str], env: Mapping[str, str], cwd: Path, prompt: str, budget: float, timeout: int, log: Path
) -> ApiRunnerRunResult:  # fmt: skip
    meter, errors, started = Meter(budget), [], time.monotonic()
    timed_out, read_all = threading.Event(), False
    with log.open("wb") as err:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=dict(env), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err
        )  # fmt: skip

        def expire() -> None:
            timed_out.set()
            kill_tree(proc)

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
            watchdog.cancel()
            if not read_all:
                kill_tree(proc)
            code = proc.wait()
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
    try:
        if pool not in DEFAULT_MODEL:
            raise invalid(f"no agent for pool {pool.value}")
        root, git_dir, common = check_worktree(worktree)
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
            before = ignored_files(root, git_dir)
            tools = {Path(binary).parent, Path(binary).resolve().parent}
            box = run_dir.resolve()
            read = [
                *sorted(tools),
                Path.home() / ".local/share/mise/installs",
                common,
                box,
            ]
            frozen = [root / name for name in (".git", *before)]
            rules = sandbox_profile(
                Path.home(), root, [box / "home", box / "tmp"], frozen, read, port
            )
            env, inner = outer_env(os.environ, run_dir), private_env(run_dir)
            inner |= claude_env(run_dir) if claude else opencode_env(model, run_dir)
            wrap = wrapper(PROFILE[pool], rules, inner)
            # `api:stop`, Ctrl-C and a closed terminal leave through `finally`, so that nothing of the agent stays behind.
            # From then on they are ignored, because another one must not cut the clean-up short.
            before_run = {
                s: signal.getsignal(s)
                for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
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
            try:
                result = (
                    run(spec, prompt, env, tools=CLAUDE_TOOLS, wrap=wrap)
                    if claude
                    else run_opencode([*wrap, *argv], env, root, prompt, max_budget_usd, timeout_sec, run_dir / "opencode-stderr.log")
                )  # fmt: skip
            finally:
                ignore_signals()
                end_leftovers(box / "tmp", box, started)
                for number, handler in before_run.items():
                    signal.signal(number, handler)
            changed = changes(root, git_dir, before)
    except (RunnerError, OSError, ValueError) as exc:
        text = str(exc.errors()[0]["msg"]) if isinstance(exc, ValidationError) else str(exc)  # fmt: skip
        entry = exc.entry if isinstance(exc, RunnerError) else ApiRunnerErrorEntry(code=ApiRunnerErrorCode.ERR_INVALID_INPUT, message=text[:300])  # fmt: skip
        result = ApiRunnerRunResult(guard_errors=[entry])
        rejected = True
    else:
        rejected = False
    errors = list(result.guard_errors) if result else []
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
