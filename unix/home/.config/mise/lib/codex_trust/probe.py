"""Live runtime probe for Codex and Claude hooks (`codex:hook-probe`).

Each configured hook command is executed with a representative sample payload
for its event, under its declared timeout, and the exit code and stdout are
checked against the harness hook contract. A hook that cannot start (missing
binary), exits non-zero on a benign payload, prints malformed JSON, or hangs is
reported with the hook label and the fix. Hooks are probed in an empty scratch
working directory so Stop/SessionStart hooks cannot find real plans or ledgers.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from codex_trust.rpc import CodexAppServerClient, CodexRpcError
from dotfiles_py.generated.codex_hook_probe_schema import (
    HookProbeResponse,
    HookProbeResult,
    ProbeErrorCode,
    ProbeErrorEntry,
    ProbeHarness,
    ProbeReturnCode,
    ProbeReturnEntry,
    ProbeVerdict,
)
from dotfiles_py.logging import get_logger
from dotfiles_py.time_ns import now_ns_pair

_LOG = get_logger(__name__)

DEFAULT_TIMEOUT_SEC = 60
DEFAULT_WORKERS = (
    32  # bounded pool; 35 hooks x 100s cap must fit the doctor's 150s budget
)
MAX_TIMEOUT_CAP_SEC = 100  # must stay well under the doctor's 150s subprocess budget
_PLAIN_TEXT_EVENTS = frozenset({"sessionstart", "userpromptsubmit", "subagentstart"})
_WIRE_EVENTS = {
    n.lower(): n
    for n in (
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "PermissionRequest",
        "SessionStart",
        "UserPromptSubmit",
        "Stop",
        "SubagentStop",
        "SubagentStart",
        "PreCompact",
        "SessionEnd",
    )
}
_TOOL_CANDIDATES = ("Bash", "Write", "Edit", "Read", "apply_patch", "mcp__probe__tool")
# Codex scrubs these from hook environments; the probe also drops credential-shaped names.
_CODEX_NON_INHERITABLE = frozenset(
    n.lower()
    for n in (
        "CODEX_EXEC_SERVER_NOISE_AUTH_TOKEN",
        "NODE_REPL_AUTH_TOKEN",
        "CODEX_GUARDIAN_DECISIONS_API_KEY",
        "OPENAI_FEDERATION_RULE_ID",
        "OPENAI_IDENTITY_TOKEN_FILE",
        "OPENAI_WORKLOAD_IDENTITY_CONTEXT",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "CODEX_TOOL_CALL_ID",
        "CLAUDE_PROJECT_DIR",
        "CLAUDE_ENV_FILE",
    )
)
_SENSITIVE_ENV_RE = re.compile(r"(KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL)", re.I)
_SENSITIVE_PREFIXES = ("FNOX_", "DOPPLER_")
_MISSING_RE = re.compile(
    r"(command not found|not found|no such file or directory)", re.I
)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

HookRow = Mapping[str, Any]
CodexRowsProvider = Callable[[Path, Path], Sequence[HookRow]]


class _Spec:
    """One hook to probe, normalised across harnesses."""

    __slots__ = (
        "command",
        "enabled",
        "event",
        "harness",
        "label",
        "matcher",
        "root",
        "timeout",
    )

    def __init__(
        self,
        *,
        harness: ProbeHarness,
        event: str,
        label: str,
        command: str | None,
        timeout: int,
        matcher: str | None,
        root: Path | None,
        enabled: bool = True,
    ) -> None:
        self.harness = harness
        self.event = event
        self.label = label
        self.command = command
        self.timeout = timeout
        self.matcher = matcher
        self.root = root
        self.enabled = enabled


def _norm_event(event: str) -> str:
    return event.replace("_", "").replace("-", "").lower()


def _sample_source(matcher: str | None, default: str) -> str:
    """Pick a literal alternative from a matcher regex such as `^(startup|resume)$`."""
    if not matcher or matcher == "*":
        return default
    first = re.sub(r"[\^$()]", "", matcher).split("|")[0].strip()
    return first if first and re.fullmatch(r"[A-Za-z0-9_.-]+", first) else default


def _pick_tool(matcher: str | None) -> str | None:
    """Return a concrete tool name the matcher selects, or None when none of the samples match."""
    if not matcher or matcher == "*":
        return "Bash"
    for tool in _TOOL_CANDIDATES:
        try:
            if re.fullmatch(matcher, tool):
                return tool
        except re.error:
            return "Bash" if matcher == "Bash" else None
    for tool in _TOOL_CANDIDATES:
        with contextlib.suppress(re.error):
            if re.search(matcher, tool):
                return tool
    return None


def build_payload(spec: _Spec, scratch: Path) -> dict[str, Any]:
    """Return a benign sample hook payload for the spec's event."""
    ev = _norm_event(spec.event)
    base: dict[str, Any] = {
        "session_id": "hook-probe",
        "transcript_path": str(scratch / "transcript.jsonl"),
        "cwd": str(scratch),
        "hook_event_name": _WIRE_EVENTS.get(ev, spec.event),
        "model": "hook-probe-model",
        "turn_id": "hook-probe-turn",
        "permission_mode": "default",
    }
    if ev in ("pretooluse", "posttooluse", "posttoolusefailure", "permissionrequest"):
        tool = _pick_tool(spec.matcher) or "Bash"
        tool_input: dict[str, Any] = (
            {"command": "true"}
            if tool in ("Bash", "shell_command")
            else {"file_path": str(scratch / "probe.txt"), "content": ""}
        )
        base.update(
            {"tool_name": tool, "tool_input": tool_input, "tool_use_id": "probe-1"}
        )
        if ev == "posttooluse":
            base["tool_response"] = {"stdout": "", "stderr": "", "exit_code": 0}
        if ev == "posttoolusefailure":
            base["error"] = "probe"
    elif ev == "sessionstart":
        base["source"] = _sample_source(spec.matcher, "startup")
    elif ev == "userpromptsubmit":
        base["prompt"] = "hook probe"
    elif ev in ("stop", "subagentstop"):
        base.update({"stop_hook_active": False, "last_assistant_message": ""})
    elif ev == "subagentstart":
        base.update({"agent_id": "probe", "agent_type": "general-purpose"})
    elif ev == "precompact":
        base["trigger"] = "manual"
    elif ev == "sessionend":
        base["reason"] = "other"
    return base


def _root_for_source(source_path: str | None) -> Path | None:
    if not source_path:
        return None
    p = Path(source_path)
    return p.parent.parent if p.parent.name == "hooks" else p.parent


# Codex refuses to run modified/untrusted hooks, so the probe must not execute them either
# (a missing trustStatus is not runnable either; `hook-trust` reports the rest).
_RUNNABLE_TRUST = frozenset({"trusted", "managed"})


def _specs_from_codex_rows(rows: Sequence[HookRow]) -> list[_Spec]:
    specs: list[_Spec] = []
    for row in rows:
        timeout = row.get("timeoutSec")
        specs.append(
            _Spec(
                harness=ProbeHarness.CODEX,
                event=str(row.get("eventName") or "unknown"),
                label=str(row.get("key") or "?"),
                command=(row.get("command") or None),
                timeout=int(timeout)
                if isinstance(timeout, (int, float)) and timeout > 0
                else 600,
                matcher=row.get("matcher"),
                root=_root_for_source(row.get("sourcePath"))
                if row.get("pluginId")
                else None,
                enabled=bool(row.get("enabled", True))
                and row.get("handlerType")
                in (None, "command")  # MCP/other handlers: unsupported, skipped
                and row.get("trustStatus") in _RUNNABLE_TRUST,
            )
        )
    return specs


def _specs_from_claude_settings(settings: Mapping[str, Any]) -> list[_Spec]:
    specs: list[_Spec] = []
    hooks = settings.get("hooks")
    if hooks is None:
        return specs
    if not isinstance(hooks, Mapping):
        raise ValueError("settings.json `hooks` is not an object")
    # Claude runs no hooks when the user disables them or policy allows managed hooks only.
    off = (
        settings.get("disableAllHooks") is True
        or settings.get("allowManagedHooksOnly") is True
    )
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            raise ValueError(f"settings.json hooks.{event} is not a list")
        for gi, group in enumerate(groups):
            if not isinstance(group, Mapping):
                raise ValueError(f"settings.json hooks.{event}[{gi}] is not an object")
            entries = group.get("hooks") or []
            if not isinstance(entries, list):
                raise ValueError(
                    f"settings.json hooks.{event}[{gi}].hooks is not a list"
                )
            for hi, hook in enumerate(entries):
                if not isinstance(hook, Mapping):
                    raise ValueError(
                        f"settings.json hooks.{event}[{gi}].hooks[{hi}] is not an object"
                    )
                timeout = hook.get("timeout")
                is_cmd = hook.get("type", "command") == "command"
                specs.append(
                    _Spec(
                        harness=ProbeHarness.CLAUDE,
                        event=str(event),
                        label=f"{event}[{gi}.{hi}]",
                        command=hook.get("command") if is_cmd else None,
                        timeout=int(timeout)
                        if isinstance(timeout, (int, float)) and timeout > 0
                        else DEFAULT_TIMEOUT_SEC,
                        matcher=group.get("matcher"),
                        root=None,
                        enabled=is_cmd and not off,
                    )
                )
    return specs


def _hook_env(
    spec: _Spec,
    scratch: Path | None = None,
    *,
    codex_home: Path | None = None,
    claude_home: Path | None = None,
) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in _CODEX_NON_INHERITABLE
        and not _SENSITIVE_ENV_RE.search(k)
        and not k.upper().startswith(_SENSITIVE_PREFIXES)
    }
    if scratch is not None:
        env["CLAUDE_PROJECT_DIR"] = str(scratch)
    if codex_home is not None:
        env["CODEX_HOME"] = str(codex_home)
    if claude_home is not None:
        env["CLAUDE_CONFIG_DIR"] = str(claude_home)
    env["MISE_AUTO_INSTALL"] = "0"
    env["MISE_NOT_FOUND_AUTO_INSTALL"] = "0"
    env["CODEX_HOOK_PROBE"] = "1"
    if spec.root is not None:
        env["PLUGIN_ROOT"] = str(spec.root)
        env["CLAUDE_PLUGIN_ROOT"] = str(spec.root)
    return env


_VAR_DEFAULT_RE = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*):-\$?\{?([A-Za-z_][A-Za-z0-9_]*)\}?\}"
)
_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")


def _expand(token: str, env: Mapping[str, str]) -> str:
    """Expand `${A:-$B}`, `${A}`, `$A` and a leading `~` from *env* without touching os.environ."""
    out = _VAR_DEFAULT_RE.sub(
        lambda m: env.get(m.group(1)) or env.get(m.group(2), ""), token
    )
    out = _VAR_RE.sub(lambda m: env.get(m.group(1) or m.group(2), m.group(0)), out)
    if out.startswith("~/"):
        out = os.path.join(env.get("HOME", "~"), out[2:])
    return out


_SHELL_WORDS = frozenset(
    {
        "cd",
        "exec",
        "command",
        "source",
        ".",
        "[",
        "[[",
        "if",
        "for",
        "while",
        "case",
        "set",
        "export",
        "eval",
        "test",
        "trap",
        "unset",
        "time",
        "env",
        "true",
        "false",
        ":",
        "echo",
        "printf",
        "cat",
        "exit",
        "read",
        "local",
        "umask",
        "ulimit",
        "wait",
        "shift",
        "return",
        "type",
        "hash",
        "pwd",
        "builtin",
    }
)


def _first_token_missing(command: str, env: Mapping[str, str]) -> str | None:
    """Return the unresolved first executable token, or None when it resolves or is dynamic."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    for tok in tokens:
        if _ENV_ASSIGN_RE.match(tok):
            continue
        if tok in _SHELL_WORDS or tok.startswith(tuple("({!<>")):
            return None
        expanded = _expand(tok, env)
        if "$" in expanded or not expanded:
            return None
        if "/" in expanded:
            ok = os.path.isfile(expanded) and os.access(expanded, os.X_OK)
        else:
            ok = shutil.which(expanded, path=env.get("PATH")) is not None
        return None if ok else tok
    return None


def _err(
    spec: _Spec, code: ProbeErrorCode, problem: str, fix: str, **detail: Any
) -> ProbeErrorEntry:
    return ProbeErrorEntry(
        code=code,
        message=f"{spec.harness.value} {spec.event} hook {spec.label}: {problem}. Fix: {fix}",
        detail=detail or None,
    )


def _check_stdout(spec: _Spec, stdout: str) -> ProbeErrorEntry | None:
    text = stdout.strip()
    if not text:
        return None
    ev = _norm_event(spec.event)
    looks_json = text[0] in "{["
    if not looks_json and ev in _PLAIN_TEXT_EVENTS:
        return None
    try:
        obj = json.loads(text)
    except ValueError:
        return _err(
            spec,
            ProbeErrorCode.ERR_NOT_JSON,
            "stdout is not valid JSON",
            "make the hook print nothing or a single JSON object on stdout (diagnostics go to stderr)",
        )
    if not isinstance(obj, dict):
        return _err(
            spec,
            ProbeErrorCode.ERR_BAD_CONTRACT,
            "stdout JSON is not an object",
            'print a JSON object such as {} or {"hookSpecificOutput": {...}}',
        )

    def bad(problem: str, fix: str) -> ProbeErrorEntry:
        return _err(spec, ProbeErrorCode.ERR_BAD_CONTRACT, problem, fix)

    for field in ("continue", "suppressOutput"):
        if field in obj and not isinstance(obj[field], bool):
            return bad(f"`{field}` is not a boolean", f"emit a boolean `{field}`")
    for field in ("stopReason", "systemMessage", "reason"):
        if field in obj and not isinstance(obj[field], str):
            return bad(f"`{field}` is not a string", f"emit a string `{field}`")
    if "decision" in obj and obj["decision"] not in ("approve", "block"):
        return bad("`decision` is not approve or block", 'emit "approve" or "block"')
    if "hookSpecificOutput" in obj:
        hso = obj["hookSpecificOutput"]
        if not isinstance(hso, dict):
            return bad("hookSpecificOutput is not an object", "emit an object")
        name = hso.get("hookEventName")
        if not isinstance(name, str) or _norm_event(name) != ev:
            return bad(
                f"hookSpecificOutput.hookEventName is {name!r}, expected {spec.event!r}",
                "emit the hookEventName of the event the hook is registered for",
            )
        pd = hso.get("permissionDecision")
        if pd is not None and pd not in ("allow", "deny", "ask"):
            return bad(
                "permissionDecision is not allow, deny or ask", "emit a valid value"
            )
        ctx = hso.get("additionalContext")
        if ctx is not None and not isinstance(ctx, str):
            return bad("additionalContext is not a string", "emit a string")
    return None


_TOOL_EVENTS = frozenset(
    {"pretooluse", "posttooluse", "posttoolusefailure", "permissionrequest"}
)


def _shell_argv(spec: _Spec, env: Mapping[str, str]) -> list[str]:
    """Mirror the harness launch: Codex runs `$SHELL -lc <cmd>` (fallback /bin/sh)."""
    if spec.harness == ProbeHarness.CODEX:
        shell = env.get("SHELL") or "/bin/sh"
        return [shell, "-lc", spec.command or ""]
    return ["/bin/sh", "-c", spec.command or ""]


def _run_guarded(spec: _Spec, scratch: Path, **kwargs: Any) -> HookProbeResult:
    """Run one hook, converting any unexpected exception into a failed result."""
    try:
        return run_one(spec, scratch, **kwargs)
    except Exception as exc:
        return HookProbeResult(
            harness=spec.harness,
            event=spec.event,
            label=spec.label,
            command=None,
            outcome=ProbeVerdict.FAIL,
            error=_err(
                spec,
                ProbeErrorCode.ERR_UNKNOWN,
                f"probe crashed ({type(exc).__name__})",
                "rerun `mise run codex:hook-probe --json` and report the hook",
            ),
        )


def _kill_group(proc: subprocess.Popen[str]) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(Exception):
        proc.kill()


def run_one(
    spec: _Spec,
    scratch: Path,
    *,
    timeout_cap: int = MAX_TIMEOUT_CAP_SEC,
    codex_home: Path | None = None,
    claude_home: Path | None = None,
) -> HookProbeResult:
    """Execute one hook with a sample payload and return its probe result."""

    def result(
        outcome: ProbeVerdict,
        error: ProbeErrorEntry | None = None,
        rc: int | None = None,
        ms: int | None = None,
    ) -> HookProbeResult:
        return HookProbeResult(
            harness=spec.harness,
            event=spec.event,
            label=spec.label,
            command=None,  # never echo command text (it may embed credentials)
            outcome=outcome,
            rc=rc,
            duration_ms=ms,
            error=error,
        )

    if not spec.enabled:
        return result(ProbeVerdict.SKIPPED)
    if not spec.command:
        return result(
            ProbeVerdict.FAIL,
            _err(
                spec,
                ProbeErrorCode.ERR_NO_COMMAND,
                "no runnable command is configured",
                "set a command on the hook or remove the empty entry",
            ),
        )
    if _norm_event(spec.event) in _TOOL_EVENTS and _pick_tool(spec.matcher) is None:
        return result(
            ProbeVerdict.SKIPPED
        )  # matcher selects no probeable tool: unprobed
    scratch = Path(tempfile.mkdtemp(prefix="h-", dir=scratch))
    env = _hook_env(spec, scratch, codex_home=codex_home, claude_home=claude_home)
    missing = _first_token_missing(spec.command, env)
    if missing is not None:
        return result(
            ProbeVerdict.FAIL,
            _err(
                spec,
                ProbeErrorCode.ERR_MISSING_BINARY,
                f"executable {missing!r} is not on PATH or does not exist",
                "install the tool, correct the path, or wrap the command in a guard that exits 0 when it is absent",
                binary=missing,
            ),
        )
    payload = json.dumps(build_payload(spec, scratch))
    limit = min(spec.timeout, timeout_cap)
    started = time.monotonic()
    proc = subprocess.Popen(
        _shell_argv(spec, env),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        cwd=scratch,
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(payload, timeout=limit)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        with contextlib.suppress(Exception):
            proc.communicate(timeout=2)
        return result(
            ProbeVerdict.FAIL,
            _err(
                spec,
                ProbeErrorCode.ERR_TIMEOUT,
                f"did not finish within {limit}s (declared timeout {spec.timeout}s)",
                "make the hook exit quickly or raise its timeout in the hook config",
                timeout_sec=limit,
            ),
            ms=int((time.monotonic() - started) * 1000),
        )
    _kill_group(proc)  # reap detached children so they cannot outlive the probe
    ms = int((time.monotonic() - started) * 1000)
    rc = proc.returncode
    if rc == 127 or (rc == 126 and _MISSING_RE.search(stderr or "")):
        return result(
            ProbeVerdict.FAIL,
            _err(
                spec,
                ProbeErrorCode.ERR_MISSING_BINARY,
                f"command failed to start (exit {rc})",
                "install the missing tool, correct the path, or guard the command so it exits 0 when absent",
            ),
            rc=rc,
            ms=ms,
        )
    if rc != 0:
        return result(
            ProbeVerdict.FAIL,
            _err(
                spec,
                ProbeErrorCode.ERR_NONZERO_EXIT,
                f"exited {rc} on a benign {spec.event} payload",
                "make the hook exit 0 for benign input (exit 2 only to deliberately block)",
                exit_code=rc,
            ),
            rc=rc,
            ms=ms,
        )
    err = _check_stdout(spec, stdout)
    return result(ProbeVerdict.FAIL if err else ProbeVerdict.PASS, err, rc=rc, ms=ms)


def _claude_installed() -> bool:
    return shutil.which("claude") is not None


def _default_codex_rows(codex_home: Path, cwd: Path) -> Sequence[HookRow]:
    client = CodexAppServerClient(codex_home=codex_home)
    res = client.hooks_list(cwd)
    entries = res.get("data") if isinstance(res, Mapping) else None
    # Same rule as trust.py's _hooks_list_discovery_error: no scope entry is incomplete
    # discovery, never "zero hooks" (a passing probe would hide a broken hooks/list).
    if not isinstance(entries, list) or not entries:
        raise ValueError("hooks/list returned no scope entries")
    for entry in entries:
        discovery = entry.get("errors") if isinstance(entry, Mapping) else None
        if discovery:
            raise ValueError(
                f"hook discovery reported {len(discovery)} error(s) for {entry.get('cwd')}"
            )
    return [h for entry in entries for h in entry.get("hooks", [])]


def probe_hooks(
    *,
    harnesses: Sequence[str] = ("codex", "claude"),
    codex_home: Path | None = None,
    claude_home: Path | None = None,
    codex_rows: CodexRowsProvider | None = None,
    timeout_cap: int = MAX_TIMEOUT_CAP_SEC,
    workers: int = DEFAULT_WORKERS,
    require_harnesses: bool = False,
) -> HookProbeResponse:
    """Probe every configured hook of the selected harnesses and return a typed response."""
    chome = codex_home or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    clhome = claude_home or Path(
        os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    )
    errors: list[ProbeErrorEntry] = []
    specs: list[_Spec] = []
    active: list[ProbeHarness] = []
    known = {h.value for h in ProbeHarness}
    for name in harnesses:
        if name not in known:
            errors.append(
                ProbeErrorEntry(
                    code=ProbeErrorCode.ERR_CONFIG_UNREADABLE,
                    message=f"unknown harness {name!r}. Fix: use one of {sorted(known)}",
                )
            )

    if (
        "codex" in harnesses
        and chome.is_dir()
        and (codex_rows or shutil.which("codex"))
    ):
        active.append(ProbeHarness.CODEX)
        try:
            provider = codex_rows or _default_codex_rows
            specs.extend(_specs_from_codex_rows(provider(chome, Path.cwd())))
        except (
            CodexRpcError,
            OSError,
            ValueError,
            KeyError,
            AttributeError,
            TypeError,
        ) as exc:
            errors.append(
                ProbeErrorEntry(
                    code=ProbeErrorCode.ERR_RPC_FAILED,
                    message=f"codex hooks/list failed: {exc}. Fix: run `codex --version` and `mise run codex:hook-trust --check` to see the underlying failure",
                )
            )
    if require_harnesses and "codex" in harnesses and ProbeHarness.CODEX not in active:
        errors.append(
            ProbeErrorEntry(
                code=ProbeErrorCode.ERR_CONFIG_UNREADABLE,
                message="codex requested but its home or binary is missing. Fix: install codex or set CODEX_HOME",
            )
        )
    settings_path = clhome / "settings.json"
    claude_ok = _claude_installed()
    if "claude" in harnesses and settings_path.is_file() and claude_ok:
        active.append(ProbeHarness.CLAUDE)
        try:
            settings = json.loads(settings_path.read_text("utf-8"))
            if not isinstance(settings, dict):
                raise ValueError("settings.json root is not an object")
            specs.extend(_specs_from_claude_settings(settings))
        except (OSError, ValueError) as exc:
            errors.append(
                ProbeErrorEntry(
                    code=ProbeErrorCode.ERR_CONFIG_UNREADABLE,
                    message=f"claude settings.json unreadable: {exc}. Fix: repair the JSON in the claude settings file",
                )
            )

    if require_harnesses and "claude" in harnesses and not claude_ok:
        errors.append(
            ProbeErrorEntry(
                code=ProbeErrorCode.ERR_CONFIG_UNREADABLE,
                message="claude requested but the claude executable is not installed. Fix: install claude",
            )
        )
    elif require_harnesses and "claude" in harnesses and not settings_path.is_file():
        errors.append(
            ProbeErrorEntry(
                code=ProbeErrorCode.ERR_CONFIG_UNREADABLE,
                message="claude requested but settings.json is missing. Fix: create it or pass --claude-home",
            )
        )

    results: list[HookProbeResult] = []
    with tempfile.TemporaryDirectory(prefix="hook-probe-") as tmp:
        scratch = Path(tmp)
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            results = list(
                pool.map(
                    lambda s: _run_guarded(
                        s,
                        scratch,
                        timeout_cap=timeout_cap,
                        codex_home=chome,
                        claude_home=clhome,
                    ),
                    specs,
                )
            )
    for res in results:
        if res.error is not None:
            errors.append(res.error)
    probed = sum(1 for r in results if r.outcome != ProbeVerdict.SKIPPED)
    returns: list[ProbeReturnEntry] = []
    if errors:
        returns.append(
            ProbeReturnEntry(
                code=ProbeReturnCode.RET_FAILED,
                message=f"{len(errors)} hook probe error(s)",
            )
        )
    elif probed == 0:
        returns.append(
            ProbeReturnEntry(
                code=ProbeReturnCode.RET_NO_HOOKS, message="no hooks to probe"
            )
        )
    else:
        returns.append(
            ProbeReturnEntry(
                code=ProbeReturnCode.RET_OK, message=f"{probed} hook(s) passed"
            )
        )
    ts, ns = now_ns_pair()
    return HookProbeResponse(
        rc=1 if errors else 0,
        harnesses=active,
        codex_home=str(chome),
        claude_home=str(clhome),
        hooks_probed=probed,
        timestamp=ts,
        timestamp_unix_ns=ns,
        results=results,
        errors=errors,
        returns=returns,
    )
