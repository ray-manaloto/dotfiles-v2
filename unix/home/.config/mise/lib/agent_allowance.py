"""Read subscription allowances for reviews and interactive launches. Stdlib, Python 3.9."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path

Runner = Callable[[list[str]], tuple[int, str]]
PRIMARY = ("codex", "agy")  # stable tie order
RESERVE = ("claude",)


def readings(tasks: Path, harnesses: Sequence[str], run: Runner) -> list[dict]:
    """Run the pinned env:quota task once. Keep model groups separate and ignore API credits."""
    code, out = run(
        [
            "/usr/bin/env",
            "usage_json=true",
            "usage_harness=" + ",".join(harnesses),
            str(tasks / "env/quota"),
        ]
    )
    if code:
        raise ValueError("env:quota failed")
    rows = json.loads(out)["readings"]
    if not isinstance(rows, list):
        raise ValueError("malformed quota readings")
    return rows


def _agy_model() -> str:
    """agy -i uses the model in the local CLI settings, not the quota smoke test's model."""
    path = Path.home() / ".gemini/antigravity-cli/settings.json"
    try:
        model = json.loads(path.read_text(encoding="utf-8"))["model"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    return model if isinstance(model, str) else ""


def _candidate(ai: str, rows: list[dict]) -> tuple[float | None, str]:
    """Return the balance, None for a refusal, or raise ValueError for an uncertain reading."""
    matches = [
        row["quota"]
        for row in rows
        if isinstance(row, dict)
        and row.get("harness") == ai
        and isinstance(row.get("quota"), dict)
    ]
    if not matches:
        raise ValueError("missing reading")
    if ai == "agy" and any(q.get("probe_ok") is True for q in matches):
        model = _agy_model()
        matches = [
            q
            for q in matches
            if model
            and q.get("group")
            and isinstance(q.get("group_models"), list)
            and model in q["group_models"]
        ]
        if len(matches) != 1:
            raise ValueError("cannot identify the configured model's group")
    if len(matches) != 1:
        raise ValueError("ambiguous reading")
    quota = matches[0]
    if quota.get("probe_ok") is not True:
        raise ValueError("quota probe failed")
    reason = quota.get("reason") or "no reason reported"
    if ai == "agy":
        reason = f"{quota['group']}: {reason}"
    if quota.get("fresh") is not True:
        raise ValueError(f"no fresh reading ({reason})")
    if not isinstance(quota.get("may_try"), bool) or quota.get("can_review") not in (
        "yes",
        "no",
        "unknown",
    ):
        raise ValueError("missing quota decision")
    # Claude can report a different limit for its smoke model and the interactive model.
    if quota["can_review"] == "no":
        return None, reason
    if not quota["may_try"]:
        return None, "env:quota reports may_try=false"
    left = quota.get("percent_left")
    if type(left) not in (int, float) or not 0 <= left <= 100:
        raise ValueError("missing or invalid balance")
    return left, f"{reason} ({left:g}%)"


def _measure(
    tasks: Path, run: Runner, tier: tuple[str, ...], notes: dict[str, str]
) -> dict[str, float]:
    """Retry just the uncertain readings once, keeping confirmed answers."""
    pending = tier
    balances: dict[str, float] = {}
    for attempt in range(2):
        try:
            rows = readings(tasks, pending, run)
        except (OSError, ValueError, KeyError, TypeError):
            rows = None
        retry = []
        for ai in pending:
            try:
                if rows is None:
                    raise ValueError("env:quota failed")
                left, reason = _candidate(ai, rows)
                if left is not None:
                    balances[ai] = left
            except ValueError as exc:
                reason = str(exc)
                retry.append(ai)
                if attempt:
                    reason = f"skipped ({reason})"
            notes[ai] = f"{notes[ai]}, retry: {reason}" if attempt else reason
        if not retry:
            break
        pending = tuple(retry)
    return balances


def choose(tasks: Path, run: Runner) -> tuple[str, str]:
    """Read Claude only as a last resort. A refusal names every harness and its reason."""
    notes: dict[str, str] = {}
    for tier in (PRIMARY, RESERVE):
        balances = _measure(tasks, run, tier, notes)
        detail = "; ".join(f"{ai}: {why}" for ai, why in notes.items())
        eligible = [ai for ai in tier if ai in balances]
        if eligible:
            chosen = max(eligible, key=balances.__getitem__)
            why = "most left" if tier == PRIMARY else "last choice"
            if len(eligible) > 1 and len(set(balances.values())) == 1:
                why = "equal allowance, Codex first"
            return chosen, f"{why} ({detail})"
    return "", f"no confirmed subscription allowance ({detail})"
