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
MAX_TIMEOUT_CAP_SEC = 100  # must stay well under the doctor's 150s subprocess budget
_PLAIN_TEXT_EVENTS = frozenset({"sessionstart", "userpromptsubmit"})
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


def build_payload(spec: _Spec, scratch: Path) -> dict[str, Any]:
    """Return a benign sample hook payload for the spec's event."""
    ev = _norm_event(spec.event)
    base: dict[str, Any] = {
        "session_id": "hook-probe",
        "transcript_path": str(scratch / "transcript.jsonl"),
        "cwd": str(scratch),
        "hook_event_name": spec.event,
    }
    if ev in ("pretooluse", "posttooluse", "posttoolusefailure", "permissionrequest"):
        tool = _sample_source(spec.matcher, "Bash")
        if spec.matcher and re.search("Bash", spec.matcher):
            tool = "Bash"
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
# (a missing trustStatus, as in injected test rows, counts as runnable; `hook-trust` reports the rest).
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
                command=(row.get("command") or None)
                if row.get("handlerType") in (None, "command")
                else None,
                timeout=int(timeout)
                if isinstance(timeout, (int, float)) and timeout > 0
                else 600,
                matcher=row.get("matcher"),
                root=_root_for_source(row.get("sourcePath"))
                if row.get("pluginId")
                else None,
                enabled=bool(row.get("enabled", True))
                and row.get("trustStatus") in _RUNNABLE_TRUST,
            )
        )
    return specs


def _specs_from_claude_settings(settings: Mapping[str, Any]) -> list[_Spec]:
    specs: list[_Spec] = []
    hooks = settings.get("hooks")
    if not isinstance(hooks, Mapping):
        return specs
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        for gi, group in enumerate(groups):
            if not isinstance(group, Mapping):
                continue
            for hi, hook in enumerate(group.get("hooks") or []):
                if not isinstance(hook, Mapping):
                    continue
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
                        enabled=is_cmd,
                    )
                )
    return specs


def _hook_env(spec: _Spec, scratch: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    if scratch is not None:
        env.setdefault("CLAUDE_PROJECT_DIR", str(scratch))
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
            f"stdout is not valid JSON ({text[:80]!r})",
            "make the hook print nothing or a single JSON object on stdout (diagnostics go to stderr)",
        )
    if not isinstance(obj, dict):
        return _err(
            spec,
            ProbeErrorCode.ERR_BAD_CONTRACT,
            "stdout JSON is not an object",
            'print a JSON object such as {} or {"hookSpecificOutput": {...}}',
        )
    hso = obj.get("hookSpecificOutput")
    if isinstance(hso, dict):
        name = hso.get("hookEventName")
        if name is not None and _norm_event(str(name)) != ev:
            return _err(
                spec,
                ProbeErrorCode.ERR_BAD_CONTRACT,
                f"hookSpecificOutput.hookEventName is {name!r}, expected {spec.event!r}",
                "emit the hookEventName of the event the hook is registered for",
            )
    return None


def _kill_group(proc: subprocess.Popen[str]) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(Exception):
        proc.kill()


def run_one(
    spec: _Spec, scratch: Path, *, timeout_cap: int = MAX_TIMEOUT_CAP_SEC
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
            command=spec.command,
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
    env = _hook_env(spec, scratch)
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
    scratch = Path(tempfile.mkdtemp(prefix="h-", dir=scratch))
    payload = json.dumps(build_payload(spec, scratch))
    limit = min(spec.timeout, timeout_cap)
    started = time.monotonic()
    proc = subprocess.Popen(
        ["/bin/sh", "-c", spec.command],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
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
                f"command failed to start (exit {rc}): {(stderr or '').strip()[:120]}",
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
                f"exited {rc} on a benign {spec.event} payload ({(stderr or '').strip()[:120]!r})",
                "make the hook exit 0 for benign input (exit 2 only to deliberately block)",
                exit_code=rc,
            ),
            rc=rc,
            ms=ms,
        )
    err = _check_stdout(spec, stdout)
    return result(ProbeVerdict.FAIL if err else ProbeVerdict.PASS, err, rc=rc, ms=ms)


def _default_codex_rows(codex_home: Path, cwd: Path) -> Sequence[HookRow]:
    client = CodexAppServerClient(codex_home=codex_home)
    res = client.hooks_list(cwd)
    return [h for entry in res.get("data", []) for h in entry.get("hooks", [])]


def probe_hooks(
    *,
    harnesses: Sequence[str] = ("codex", "claude"),
    codex_home: Path | None = None,
    claude_home: Path | None = None,
    codex_rows: CodexRowsProvider | None = None,
    timeout_cap: int = MAX_TIMEOUT_CAP_SEC,
    workers: int = 8,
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
    if "claude" in harnesses and settings_path.is_file():
        active.append(ProbeHarness.CLAUDE)
        try:
            specs.extend(
                _specs_from_claude_settings(
                    json.loads(settings_path.read_text("utf-8"))
                )
            )
        except (OSError, ValueError) as exc:
            errors.append(
                ProbeErrorEntry(
                    code=ProbeErrorCode.ERR_CONFIG_UNREADABLE,
                    message=f"claude settings.json unreadable: {exc}. Fix: repair the JSON in the claude settings file",
                )
            )

    if require_harnesses and "claude" in harnesses and not settings_path.is_file():
        errors.append(
            ProbeErrorEntry(
                code=ProbeErrorCode.ERR_CONFIG_UNREADABLE,
                message="claude requested but settings.json is missing. Fix: create it or pass --claude-home",
            )
        )

    results: list[HookProbeResult] = []
    with tempfile.TemporaryDirectory(prefix="hook-probe-") as tmp:
        scratch = Path(tmp)
        with ThreadPoolExecutor(max_workers=max(1, workers, len(specs))) as pool:
            results = list(
                pool.map(lambda s: run_one(s, scratch, timeout_cap=timeout_cap), specs)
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
