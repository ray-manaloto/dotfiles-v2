"""Zero-token quota pre-flight readers for the 6 smoke-tested AI harnesses.

Adapted (read-only logic, not imported) from the herdr-app session-tree meters.
Reset estimates are for display. Decisions use the measured balance and its age.
An actual plan or credit expiry still limits which units can be spent.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import selectors
import signal
import subprocess
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any

from dotfiles_py.generated.env_smoke_schema import (
    EnvSmokeCanReview,
    EnvSmokeQuotaReading,
    EnvSmokeQuotaWindow,
)
from dotfiles_py.logging import get_logger
from env_inventory.collector import build_privacy_context, sanitize_text

logger = get_logger("env_smoke")

PROBE_TIMEOUT_S = 15.0
# A login renewal cut off halfway can log the account out (anthropics/claude-code#95822).
EXIT_GRACE_S = 5.0
FRESH = timedelta(minutes=5)
CLOCK_SLACK = timedelta(minutes=1)
MIN_PERCENT_LEFT = 5
MAX_PROBE_BYTES = 4 * 1024 * 1024
RPC_MAX_LINE = 262_144
ZCODE_BALANCE_EVENT = "[coding-plan-availability] billing/balance "
ZCODE_BALANCE_URL = "https://zcode.z.ai/api/v1/zcode-plan/billing/balance"
ZCODE_TAIL_BYTES = 1024 * 1024
ZCODE_LOG_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\.log$")

CLAUDE_SMOKE_MODEL = "haiku"
CLAUDE_REVIEW_MODEL = "opus"
CODEX_SMOKE_MODEL = "gpt-6-luna"
AGY_SMOKE_MODEL = "gemini-4-neon-low"
OPENCODE_SMOKE_MODEL = "opencode/deepseek-v4.1-flash-free"
ZCODE_SMOKE_MODEL = "account:zai-start-plan/GLM-5.3-Flash"
HERMES_FALLBACK_MODEL = "upstage/solar-mini4:free"

type Json = dict[str, Any]
type RpcFn = Callable[[Sequence[str], Sequence[Json], Callable[[Json], bool]], Json]
type RunFn = Callable[[Sequence[str], Mapping[str, str], float], bytes]


# --------------------------------------------------------------------------- utils


def now_utc() -> datetime:
    return datetime.now(UTC)


def _label(value: object) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= 240 and value.isprintable():
        return value
    return None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def iso_time(value: object) -> str | None:
    """Parse an epoch-seconds number or ISO string into an aware ISO-8601 string."""
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            parsed = datetime.fromtimestamp(value, UTC)
        elif isinstance(value, str) and value.strip():
            text = value.strip()
            if text.isdecimal():
                parsed = datetime.fromtimestamp(int(text), UTC)
            else:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        else:
            return None
    except (AttributeError, OSError, OverflowError, TypeError, ValueError):
        return None
    return parsed.isoformat() if parsed.tzinfo is not None else None


def _window(
    label: str, remaining: float, reset: str | None, group: str | None = None
) -> EnvSmokeQuotaWindow:
    if not 0 <= remaining <= 100:
        remaining = min(100.0, max(0.0, remaining))
    return EnvSmokeQuotaWindow(
        label=label, remaining_percent=float(remaining), reset=reset, group=group
    )


def sanitize_diagnostic(text: str) -> str:
    """Scrub private paths, usernames, hostnames, and tokens from diagnostics."""
    ctx = build_privacy_context(runner=lambda *_a, **_kw: (1, "", ""))
    return sanitize_text(text, ctx)


def clean_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("__MISE_")}
    if extra:
        env.update(extra)
    return env


def finish(process: subprocess.Popen[bytes]) -> None:
    """Close the input and let the program end by itself before killing its group."""
    if process.stdin is not None:
        with contextlib.suppress(OSError):
            process.stdin.close()
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=EXIT_GRACE_S)
    killpg(process)


def killpg(process: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


# ----------------------------------------------------------------------- transports


def rpc(
    args: Sequence[str],
    messages: Sequence[Json],
    accept: Callable[[Json], bool],
    *,
    timeout: float = PROBE_TIMEOUT_S,
    env: Mapping[str, str] | None = None,
) -> Json:
    """Write NDJSON requests to a long-lived CLI and return the first accepted reply."""
    with (
        tempfile.TemporaryDirectory(prefix="env-smoke-rpc-") as scratch,
        subprocess.Popen(
            list(args),
            cwd=scratch,
            env=dict(env) if env is not None else clean_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as process,
    ):
        assert process.stdin is not None
        assert process.stdout is not None
        stdout = process.stdout
        try:
            process.stdin.write(
                b"".join(json.dumps(item).encode() + b"\n" for item in messages)
            )
            process.stdin.flush()
            pending = b""
            deadline = monotonic() + timeout
            with selectors.DefaultSelector() as selector:
                selector.register(stdout, selectors.EVENT_READ)
                while (remaining := deadline - monotonic()) > 0:
                    if not selector.select(remaining):
                        break
                    chunk = (
                        stdout.read1(65536)
                        if isinstance(stdout, io.BufferedReader)
                        else os.read(stdout.fileno(), 65536)
                    )
                    if not chunk:
                        break
                    lines = (pending + chunk).split(b"\n")
                    pending = lines.pop()
                    if len(pending) > RPC_MAX_LINE:
                        raise ValueError("meter response too large")
                    for line in lines:
                        try:
                            message = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(message, dict) and accept(message):
                            return message
            raise ValueError("meter sent no supported result")
        finally:
            finish(process)


def run_capture(args: Sequence[str], env: Mapping[str, str], timeout: float) -> bytes:
    """Run a quota-only command with bounded incremental stdout capture."""
    with (
        tempfile.TemporaryDirectory(prefix="env-smoke-probe-") as scratch,
        subprocess.Popen(
            list(args),
            cwd=scratch,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as process,
    ):
        assert process.stdout is not None
        stdout_fd = process.stdout
        chunks: list[bytes] = []
        total = 0
        deadline = monotonic() + timeout
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(stdout_fd, selectors.EVENT_READ)
                while (remaining := deadline - monotonic()) > 0:
                    if not selector.select(remaining):
                        raise subprocess.TimeoutExpired(list(args), timeout)
                    chunk = os.read(stdout_fd.fileno(), 65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_PROBE_BYTES:
                        raise ValueError(
                            f"{args[0]} quota output exceeded {MAX_PROBE_BYTES} bytes"
                        )
                    chunks.append(chunk)
                else:
                    raise subprocess.TimeoutExpired(list(args), timeout)
            rc = process.wait(timeout=max(0.1, deadline - monotonic()))
        finally:
            finish(process)
        if rc != 0:
            raise ValueError(f"{args[0]} quota command failed rc={rc}")
        return b"".join(chunks)


def failed(reason: str) -> EnvSmokeQuotaReading:
    return EnvSmokeQuotaReading(
        can_review=EnvSmokeCanReview.UNKNOWN,
        may_try=True,
        probe_ok=False,
        saved_resets="unknown",
        reason=sanitize_diagnostic(reason),
    )


def _unmetered(model: str, reason: str, **fields: Any) -> EnvSmokeQuotaReading:
    """A harness without any allowance reading: worth a try, never a yes."""
    return EnvSmokeQuotaReading(
        can_review=EnvSmokeCanReview.UNKNOWN,
        may_try=True,
        probe_ok=True,
        model=model,
        reason=reason,
        **fields,
    )


def _decide(
    windows: list[EnvSmokeQuotaWindow],
    relevant: list[EnvSmokeQuotaWindow],
    *,
    model: str | None,
    source: str,
    now: datetime,
    read_at: datetime | None,
    blocked: str | None = None,
    unread: bool = False,
    **fields: Any,
) -> EnvSmokeQuotaReading:
    """Answer yes, no or unknown for the ``relevant`` windows read at ``read_at``.

    ``unread`` says that a window which applies was reported without a readable number.
    """
    left = min((w.remaining_percent for w in relevant), default=None)
    # Show the latest estimate for tied windows. Only a new reading proves a refill.
    resets_at = max(
        (w.reset for w in relevant if w.remaining_percent == left and w.reset),
        key=datetime.fromisoformat,
        default=None,
    )
    age = None if read_at is None else max(timedelta(0), now - read_at)
    fresh = False
    verdict = EnvSmokeCanReview.UNKNOWN
    if read_at is None or age is None:
        reason = "the age of the numbers is unknown"
    elif read_at - now > CLOCK_SLACK:
        reason = "the numbers are dated in the future"
    elif age > FRESH:
        reason = "the numbers are over 5 minutes old"
    elif blocked or left == 0:
        fresh = True
        verdict = EnvSmokeCanReview.NO
        reason = blocked or "nothing left"
    elif unread:
        reason = "a window could not be read"
    elif left is None:
        reason = "no numbers for this login"
    else:
        # A small balance is a real measurement even if a review might not finish.
        fresh = True
        if left < MIN_PERCENT_LEFT:
            reason = f"under {MIN_PERCENT_LEFT}% left"
        else:
            verdict = EnvSmokeCanReview.YES
            reason = "allowance left"
    return EnvSmokeQuotaReading.model_validate(
        {
            "can_review": verdict,
            "may_try": verdict != EnvSmokeCanReview.NO,
            "probe_ok": True,
            "fresh": fresh,
            "percent_left": left,
            "resets_at": resets_at,
            "read_at": None if read_at is None else read_at.isoformat(),
            "age_seconds": None if age is None else int(age.total_seconds()),
            "source": source,
            "windows": windows,
            "model": model,
            "reason": reason,
            **fields,
        }
    )


# ------------------------------------------------------------------------- claude

CLAUDE_USAGE_ARGS = (
    "-p",
    "--safe-mode",
    "--no-session-persistence",
    "--input-format",
    "stream-json",
    "--output-format",
    "stream-json",
    "--verbose",
)
CLAUDE_REQUEST_ID = "env-smoke-quota"
CLAUDE_TOKEN_VARS = (
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
)


def _matches_claude_target(
    scoped_model: str | None, surface: str | None, model: str
) -> bool:
    model_ok = (
        not scoped_model
        or model.lower() in scoped_model.lower()
        or "all" in scoped_model.lower()
    )
    surface_ok = not surface or any(
        tok in surface.lower() for tok in ("claude code", "cli", "all")
    )
    return model_ok and surface_ok


def parse_claude_usage(usage: Json, *, now: datetime) -> EnvSmokeQuotaReading:
    """Read the rate limits of `get_usage`, as old as the reply itself says.

    Offline, it repeats saved numbers as a success; only `as_of` shows their age. `/usage` is no
    fallback: it can list saved numbers too, and carries no time.
    """
    limits = usage.get("rate_limits") or {}
    as_of = iso_time((limits.get("seven_day_breakdown") or {}).get("as_of"))
    meters: list[tuple[str, str | None, str | None, float | None, Any]] = []
    for meter in limits.get("limits") or []:
        group = str(meter.get("group"))
        period = {"session": "5-hour", "five_hour": "5-hour", "weekly": "Weekly"}.get(
            group, group
        )
        scope = meter.get("scope") or {}
        scoped_model = _label((scope.get("model") or {}).get("display_name"))
        surface = _label((scope.get("surface") or {}).get("display_name"))
        name = " · ".join(filter(None, (period, scoped_model or surface)))
        used = _number(meter.get("percent"))
        meters.append((name, scoped_model, surface, used, meter.get("resets_at")))
    listed = {name for name, *_ in meters}
    for key, name, scoped_model in (
        ("five_hour", "5-hour", None),
        ("seven_day", "Weekly", None),
        ("seven_day_opus", "Weekly · Opus", "Opus"),
        ("seven_day_sonnet", "Weekly · Sonnet", "Sonnet"),
    ):
        if (meter := limits.get(key)) is not None and name not in listed:
            used = _number(meter.get("utilization"))
            meters.append((name, scoped_model, None, used, meter.get("resets_at")))

    windows: list[EnvSmokeQuotaWindow] = []
    applies: dict[str, list[EnvSmokeQuotaWindow]] = {
        CLAUDE_REVIEW_MODEL: [],
        CLAUDE_SMOKE_MODEL: [],
    }
    # Filled limits without this flag contradict each other: never a yes.
    unread = usage.get("rate_limits_available") is not True
    for name, scoped_model, surface, used, resets_at in meters:
        row = None
        if used is not None:
            row = _window(
                name, 100 - used, iso_time(resets_at), scoped_model or surface
            )
            windows.append(row)
        for model, rows in applies.items():
            if _matches_claude_target(scoped_model, surface, model):
                if row:
                    rows.append(row)
                elif model == CLAUDE_REVIEW_MODEL:
                    unread = True
    if not meters:
        return _unmetered(
            CLAUDE_SMOKE_MODEL, "no numbers for this login", saved_resets="unknown"
        )

    def decide(model: str, **fields: Any) -> EnvSmokeQuotaReading:
        return _decide(
            windows,
            applies[model],
            model=CLAUDE_SMOKE_MODEL,
            source="get_usage",
            now=now,
            read_at=datetime.fromisoformat(as_of) if as_of else None,
            # `get_usage` leaves them out, and no other prompt-free command lists them (anthropics/claude-code#108851).
            saved_resets="unknown",
            **fields,
        )

    smoke = decide(CLAUDE_SMOKE_MODEL)
    return decide(CLAUDE_REVIEW_MODEL, unread=unread, may_try=smoke.may_try)


def claude_login(binary: str) -> tuple[str, dict[str, str]]:
    """The real program and an env without tokens, so that a stored full login answers.

    A guest's `claude` wrapper injects a setup token, and that login has no numbers.
    """
    real = Path.home() / ".local" / "bin" / "claude"
    env = {k: v for k, v in clean_env().items() if k not in CLAUDE_TOKEN_VARS}
    return (str(real) if os.access(real, os.X_OK) else binary), env


def _claude_reachable() -> bool:
    """Whether Claude's server answers at all; any HTTP status counts. Sends no login."""
    try:
        with urllib.request.urlopen("https://api.anthropic.com/", timeout=5):
            return True
    except urllib.error.HTTPError:
        return True
    except (OSError, ValueError):
        return False


def probe_claude(
    binary: str,
    *,
    now: datetime | None = None,
    rpc_fn: RpcFn | None = None,
    reachable: Callable[[], bool] = _claude_reachable,
) -> EnvSmokeQuotaReading:
    now = now or now_utc()
    binary, env = claude_login(binary)
    call = rpc_fn or (lambda a, m, acc: rpc(a, m, acc, env=env))
    try:
        reply = call(
            [binary, *CLAUDE_USAGE_ARGS],
            [
                {
                    "type": "control_request",
                    "request_id": CLAUDE_REQUEST_ID,
                    "request": {"subtype": "get_usage", "skip_behaviors": True},
                }
            ],
            lambda item: (
                item.get("type") == "control_response"
                and (item.get("response") or {}).get("request_id") == CLAUDE_REQUEST_ID
            ),
        )
        usage = reply["response"]["response"]
        if not isinstance(usage, dict):
            raise TypeError("usage payload is not an object")
        reading = parse_claude_usage(usage, now=now)
        # Claude repeats a reading for about a minute, online or not, so an older one needs its own proof.
        if (
            reading.fresh
            and reading.can_review != EnvSmokeCanReview.NO
            and reading.age_seconds
            and not reachable()
        ):
            return reading.model_copy(
                update={
                    "can_review": EnvSmokeCanReview.UNKNOWN,
                    "fresh": False,
                    "reason": "saved numbers; Claude's server does not answer",
                }
            )
        return reading
    except (
        AttributeError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        err = sanitize_diagnostic(str(exc))
        logger.warning("claude_quota_probe_failed", error=err)
        return failed(f"claude usage failed: {err}")


# -------------------------------------------------------------------------- codex


def _collect_codex_bucket(
    key: str,
    bucket: Mapping[str, Any],
    windows: list[EnvSmokeQuotaWindow],
    target: list[EnvSmokeQuotaWindow],
    *,
    is_relevant: bool,
) -> bool:
    """Collect a bucket's windows; False when one that applies has no readable number."""
    complete = True
    slug = _label(bucket.get("normalModelSlug"))
    name = _label(bucket.get("limitName")) or slug or str(key)
    for field in ("primary", "secondary"):
        meter = bucket.get(field)
        if meter is None:  # an empty window ({}) is unreadable, not missing
            continue
        used = _number(meter.get("usedPercent"))
        if used is None:
            complete = complete and not is_relevant
            continue
        mins = meter.get("windowDurationMins")
        period = {300: "5-hour", 10080: "Weekly"}.get(
            mins, f"{mins} min" if isinstance(mins, int) else field.title()
        )
        row = _window(
            f"{name} · {period}", 100 - used, iso_time(meter.get("resetsAt")), name
        )
        windows.append(row)
        if is_relevant:
            target.append(row)
    return complete


def parse_codex_rate_limits(
    result: Json, *, now: datetime, model: str | None = CODEX_SMOKE_MODEL
) -> EnvSmokeQuotaReading:
    """Read `account/rateLimits/read`: its windows, its own verdict and the saved free resets."""
    by_id = result.get("rateLimitsByLimitId")
    buckets = by_id if isinstance(by_id, dict) and by_id else None
    windows: list[EnvSmokeQuotaWindow] = []
    relevant: list[EnvSmokeQuotaWindow] = []
    complete = True
    if buckets is not None:
        for key, bucket in buckets.items():
            if model is None and key != "codex":
                # A shared balance alone cannot clear an unidentified model's limit.
                complete = False
            if not isinstance(bucket, dict) or not re.fullmatch(
                r"[A-Za-z0-9_. -]{1,64}", str(key)
            ):
                continue
            slug = _label(bucket.get("normalModelSlug"))
            is_rel = key == "codex" or (slug is not None and slug == model)
            complete &= _collect_codex_bucket(
                str(key), bucket, windows, relevant, is_relevant=is_rel
            )
    if not relevant and isinstance(result.get("rateLimits"), dict):
        complete &= _collect_codex_bucket(
            "codex",
            result["rateLimits"],
            windows,
            relevant,
            is_relevant=True,
        )
    blocked = (
        "ordinaryUsageAllowed=false"
        if result.get("ordinaryUsageAllowed") is False
        else None
    )
    saved = result.get("rateLimitResetCredits") or {}
    expiries = [
        expiry
        for credit in saved.get("credits") or []
        if credit.get("status") == "available"
        and (expiry := iso_time(credit.get("expiresAt")))
    ]
    return _decide(
        windows,
        relevant,
        model=model,
        source="account/rateLimits/read",
        now=now,
        read_at=now,
        blocked=blocked,
        unread=not complete,
        saved_resets=_amount(saved.get("availableCount")),
        saved_reset_expires_at=min(expiries, default=None),
    )


def _format_codex_rpc_error(err: Any) -> str:
    if isinstance(err, dict):
        code = err.get("code")
        msg = _label(err.get("message")) or ""
        parts = [
            f"code={code}" if code is not None else "",
            sanitize_diagnostic(msg)[:120],
        ]
        detail = " ".join(p for p in parts if p)
        return detail or "rpc error"
    return sanitize_diagnostic(str(err))[:160]


def _codex_configured_model(reply: Json) -> str | None:
    """Keep only the model. Never include config contents or errors in a reading."""
    result = reply.get("result")
    config = result.get("config") if isinstance(result, dict) else None
    value = _label(config.get("model")) if isinstance(config, dict) else None
    return value if value and value == value.strip() else None


def probe_codex(
    binary: str,
    *,
    now: datetime | None = None,
    rpc_fn: RpcFn | None = None,
    configured_model: bool = False,
) -> EnvSmokeQuotaReading:
    """Read the session's configured model for env:quota. Smoke prompts pin their own."""
    now = now or now_utc()
    call = rpc_fn or (lambda a, m, acc: rpc(a, m, acc))
    try:
        messages: list[Json] = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "dotfiles-v2-env-smoke", "version": "1"}
                },
            },
            {"jsonrpc": "2.0", "method": "initialized"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "account/rateLimits/read",
                "params": {},
            },
        ]
        model: str | None = CODEX_SMOKE_MODEL
        if configured_model:
            messages.append(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "config/read",
                    "params": {"includeLayers": False},
                }
            )
            # Both replies use the same client and can arrive in either order.
            # Keep only the model from the settings response.
            limits: Json | None = None
            config_seen = False

            def received(item: Json) -> bool:
                nonlocal limits, config_seen, model
                if item.get("id") == 2:
                    limits = item
                elif item.get("id") == 3:
                    model = _codex_configured_model(item)
                    config_seen = True
                return limits is not None and config_seen

            try:
                call([binary, "app-server"], messages, received)
            except (OSError, ValueError):
                # The settings reply may be what failed. Ask for the limits alone if none came.
                if limits is None:
                    limits = call(
                        [binary, "app-server"],
                        messages[:-1],
                        lambda item: item.get("id") == 2,
                    )
            if limits is None:
                raise ValueError("incomplete Codex session reading")
            model = model if config_seen else None
            reply = limits
        else:
            reply = call(
                [binary, "app-server"], messages, lambda item: item.get("id") == 2
            )
        if "error" in reply:
            raise ValueError(
                f"rateLimits/read error: {_format_codex_rpc_error(reply['error'])}"
            )
        result = reply["result"]
        if not isinstance(result, dict):
            raise TypeError("rateLimits result is not an object")
        return parse_codex_rate_limits(result, now=now, model=model)
    except (
        AttributeError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        err = sanitize_diagnostic(str(exc))
        logger.warning("codex_quota_probe_failed", error=err)
        return failed(f"codex rateLimits/read failed: {err}")


# ---------------------------------------------------------------------------- agy

AGY_USAGE_ARGS = ("usage", "--json")


def agy_env(scratch: Path) -> dict[str, str]:
    """Env with no-op `open`/`xdg-open` stubs first on PATH so no browser ever opens."""
    for command in ("open", "xdg-open"):
        stub = scratch / command
        if not stub.exists():
            stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            stub.chmod(0o700)
    base = clean_env()
    return clean_env(
        {
            "PATH": os.pathsep.join([str(scratch), base.get("PATH", os.defpath)]),
            "BROWSER": str(scratch / "open"),
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        }
    )


def _agy_model(group: str, names: list[str]) -> str | None:
    """The smoke model of a group: ours for Gemini, else the last model its description lists."""
    if "gemini" in group.lower():
        return AGY_SMOKE_MODEL
    slug = re.sub(r"[^a-z0-9]+", "-", names[-1].lower()) if names else ""
    return f"{slug}-low" if slug else None


def parse_agy_usage(reply: Json, *, now: datetime) -> list[EnvSmokeQuotaReading]:
    """One reading per model group of `agy usage --json`, the Gemini group first."""
    report = reply.get("command") or {}
    usage = reply.get("usage") or {}
    if (
        reply.get("status") != "SUCCESS"
        or report.get("name") != "usage"
        or reply.get("num_turns") not in (0, None)
        or usage.get("total_tokens") not in (0, None)
    ):
        raise ValueError("agy did not return a zero-token usage report")
    readings: list[EnvSmokeQuotaReading] = []
    for group in (report.get("data") or {}).get("groups") or []:
        name = _label(group.get("name")) if isinstance(group, dict) else None
        if not name:
            continue
        windows: list[EnvSmokeQuotaWindow] = []
        unread = False
        for bucket in group.get("buckets") or []:
            if bucket.get("disabled") is True:
                continue
            period = {"weekly": "Weekly", "5h": "5-hour"}.get(
                str(bucket.get("window"))
            ) or _label(bucket.get("name"))
            fraction = _number(bucket.get("remaining_fraction"))
            if not period or fraction is None:
                unread = True
                continue
            windows.append(
                _window(
                    f"{name} · {period}",
                    100 * fraction,
                    iso_time(bucket.get("reset_time")),
                    name,
                )
            )
        description = group.get("description")
        models = description.rpartition(":")[2] if isinstance(description, str) else ""
        names = [s.strip() for s in models.split(",") if _label(s.strip())]
        readings.append(
            _decide(
                windows,
                windows,
                model=_agy_model(name, names),
                group_models=names,
                source="agy usage --json",
                now=now,
                read_at=now,
                unread=unread,
                group=name,
            )
        )
    if not readings:
        raise ValueError("agy usage lists no model group")
    return sorted(readings, key=lambda r: r.model != AGY_SMOKE_MODEL)


def probe_agy(
    binary: str, *, now: datetime | None = None, run_fn: RunFn | None = None
) -> list[EnvSmokeQuotaReading]:
    now = now or now_utc()
    run = run_fn or run_capture
    try:
        with tempfile.TemporaryDirectory(prefix="env-smoke-agy-") as scratch:
            out = run(
                [binary, *AGY_USAGE_ARGS], agy_env(Path(scratch)), PROBE_TIMEOUT_S
            )
        reply = json.loads(out)
        if not isinstance(reply, dict):
            raise TypeError("agy usage reply is not an object")
        return parse_agy_usage(reply, now=now)
    except (
        AttributeError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        err = sanitize_diagnostic(str(exc))
        logger.warning("agy_quota_probe_failed", error=err)
        return [failed(f"agy usage failed: {err}")]


# ----------------------------------------------------------------------- opencode


def probe_opencode() -> EnvSmokeQuotaReading:
    return _unmetered(OPENCODE_SMOKE_MODEL, "$0 free tier; no reading of what is left")


# -------------------------------------------------------------------------- zcode


def _amount(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str) and len(value) <= 20 and value.isdecimal():
        return int(value)
    return None


def _epoch(value: object) -> int | None:
    seconds = _amount(value)
    return seconds if seconds else None


def zcode_balance_event(log_dir: Path) -> Json | None:
    """Return the newest `billing/balance` log event from the 2 newest daily logs."""
    if not log_dir.is_dir():
        return None
    logs = sorted(
        (p for p in log_dir.iterdir() if ZCODE_LOG_RE.match(p.name)), reverse=True
    )
    for path in logs[:2]:
        try:
            with path.open("rb") as handle:
                offset = max(0, handle.seek(0, os.SEEK_END) - ZCODE_TAIL_BYTES)
                handle.seek(offset)
                lines = (
                    handle.read(ZCODE_TAIL_BYTES)
                    .decode("utf-8", errors="replace")
                    .splitlines()
                )
        except OSError:
            continue
        for line in reversed(lines[bool(offset) :]):
            if ZCODE_BALANCE_EVENT not in line:
                continue
            _, _, payload = line.partition(ZCODE_BALANCE_EVENT)[2].partition("{")
            if not payload:
                continue
            try:
                event = json.loads("{" + payload)
            except ValueError:
                continue
            url = event.get("url") if isinstance(event, dict) else None
            if isinstance(url, str) and url.split("?", 1)[0] == ZCODE_BALANCE_URL:
                return event
    return None


def parse_zcode_balance(log_dir: Path, *, now: datetime) -> EnvSmokeQuotaReading:
    """Read the newest balance snapshot the desktop app logged; it is as old as its server time."""
    event = zcode_balance_event(log_dir)
    if event is None:
        return failed(f"no billing/balance rows in {log_dir}").model_copy(
            update={"may_try": False, "model": ZCODE_SMOKE_MODEL}
        )
    payload = event.get("payload")
    data = payload.get("data") if isinstance(payload, dict) else None
    if event.get("success") is not True or not isinstance(data, dict):
        return failed("newest billing/balance response was unsuccessful").model_copy(
            update={"may_try": False, "model": ZCODE_SMOKE_MODEL}
        )
    plans = [p for p in data.get("plans") or [] if isinstance(p, dict)]
    now_s = now.timestamp()
    windows: list[EnvSmokeQuotaWindow] = []
    active: list[EnvSmokeQuotaWindow] = []
    current: list[EnvSmokeQuotaWindow] = []
    usable = False
    for balance in data.get("balances") or []:
        if not isinstance(balance, dict):
            continue
        plan = next(
            (
                p
                for p in plans
                if balance.get("user_plan_id")
                and p.get("user_plan_id") == balance.get("user_plan_id")
            ),
            {},
        )
        name = (
            _label(balance.get("show_name")) or _label(plan.get("name")) or "Allowance"
        )
        status = str(plan.get("status") or "active").lower()
        total = _amount(balance.get("total_units"))
        left = _amount(balance.get("available_units"))
        if left is None:
            left = _amount(balance.get("remaining_units"))
        bal_expires = _epoch(balance.get("expires_at"))
        plan_ends = _epoch(plan.get("ends_at"))
        period_end = _epoch(balance.get("period_end"))
        effective_expiry = (
            min(t for t in (bal_expires, plan_ends) if t is not None)
            if (bal_expires is not None or plan_ends is not None)
            else None
        )
        reset = iso_time(period_end) if period_end else iso_time(effective_expiry)
        valid = effective_expiry is None or effective_expiry > now_s
        spendable = valid and status == "active" and (left or 0) > 0
        usable = usable or spendable
        if left and not total:
            continue  # units left, but no readable total: no percentage to show
        remaining_pct = 100.0 * left / total if total and left else 0.0
        row = _window(name, remaining_pct, reset, _label(plan.get("name")))
        windows.append(row)
        if valid:
            current.append(row)
        if spendable:
            active.append(row)
    # Allowances add up, so the fullest one decides.
    best = max(active, key=lambda w: w.remaining_percent, default=None)
    server_time = iso_time(_epoch(data.get("server_time")))
    return _decide(
        windows,
        [best] if best else ([] if usable else current),
        model=ZCODE_SMOKE_MODEL,
        source="ZCode log",
        now=now,
        read_at=datetime.fromisoformat(server_time) if server_time else None,
        blocked=None if usable else "no active allowance with remaining units",
        unread=usable and best is None,
        may_try=usable,
    )


def probe_zcode(
    *, home: Path | None = None, now: datetime | None = None
) -> EnvSmokeQuotaReading:
    now = now or now_utc()
    base = (home or Path.home()) / ".zcode" / "v2" / "logs"
    return parse_zcode_balance(base, now=now)


# ------------------------------------------------------------------------- hermes


def hermes_free_model(home: Path | None = None) -> tuple[str, str]:
    """Return `(model, source)` from the Nous recommended-models cache, else fallback."""
    cache = (home or Path.home()) / ".hermes" / "cache" / "nous_recommended_cache.json"
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return HERMES_FALLBACK_MODEL, "fallback (cache unreadable)"
    candidates: list[Any] = [data]
    if isinstance(data, dict):
        for value in data.values():
            if isinstance(value, dict):
                candidates.extend([value, value.get("data")])
    for node in candidates:
        if not isinstance(node, dict):
            continue
        models = node.get("freeRecommendedModels")
        if isinstance(models, list) and models:
            first = models[0]
            name = first.get("modelName") if isinstance(first, dict) else first
            if _label(name):
                return str(name), "nous_recommended_cache freeRecommendedModels[0]"
    return HERMES_FALLBACK_MODEL, "fallback (no freeRecommendedModels)"


def probe_hermes(*, home: Path | None = None) -> EnvSmokeQuotaReading:
    model, source = hermes_free_model(home)
    return _unmetered(
        model, f"free Nous model from {source}; no reading of what is left"
    )
