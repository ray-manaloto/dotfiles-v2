"""The credits collector folds local sources into one schema-valid 0600 cache.

Fake CLIs on PATH prove each probe parses without network; a sleeping fake
proves the per-probe timeout. The seeded fake secret is built from
concatenated pieces (betterleaks-safe) and must never reach the cache.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COLLECT = ROOT / "tasks/py/credits_collect.py"
SCHEMA = ROOT / "schemas/credits_cache.schema.json"
FAKE_SECRET = "not" + "-a-real-one"


def _fake_cli(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _month() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


def _ledger_fixture(ledger_dir: Path) -> None:
    ledger_dir.mkdir(parents=True)
    month = _month()
    lines = [
        # settled this month: counts actual_usd
        {
            "kind": "reserve",
            "run_id": "r1",
            "pool": "openai",
            "month": month,
            "budget_usd": 1.0,
            "label": "x",
            "timestamp": "20261201T000000.000000000+0000",
            "timestamp_unix_ns": 1,
        },
        {
            "kind": "settle",
            "run_id": "r1",
            "pool": "openai",
            "month": month,
            "actual_usd": 0.5,
            "cost_source": "provider",
            "exit_code": 0,
            "timestamp": "20261201T000100.000000000+0000",
            "timestamp_unix_ns": 2,
        },
        # open reservation this month: counts its full budget
        {
            "kind": "reserve",
            "run_id": "r2",
            "pool": "openai",
            "month": month,
            "budget_usd": 2.0,
            "label": "y",
            "timestamp": "20261201T000200.000000000+0000",
            "timestamp_unix_ns": 3,
        },
        # previous month: ignored
        {
            "kind": "reserve",
            "run_id": "r3",
            "pool": "openai",
            "month": "2026-11",
            "budget_usd": 9.0,
            "label": "old",
            "timestamp": "20261101T000000.000000000+0000",
            "timestamp_unix_ns": 4,
        },
        "not json at all",
    ]
    (ledger_dir / "openai.jsonl").write_text(
        "\n".join(json.dumps(x) if isinstance(x, dict) else x for x in lines) + "\n",
        encoding="utf-8",
    )


@pytest.fixture()
def workspace(tmp_path: Path) -> dict[str, Path]:
    state = tmp_path / "state"
    cache_home = tmp_path / "cache"
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    _ledger_fixture(state / "dotfiles-v2" / "api-ledger")
    caps = tmp_path / "caps.toml"
    caps.write_text("[caps]\nopenai = 30.0\nanthropic = 50.0\n", encoding="utf-8")
    # Legacy browser-only balance read (the paused env:board lane).
    legacy = state / "env-board" / "balance-cache.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(
        json.dumps(
            {
                "read": {
                    "total_usd": 122.36,
                    "promo_left_usd": 100.0,
                    "read_at": "2026-11-27T23:22:41.055Z",
                }
            }
        ),
        encoding="utf-8",
    )
    # Harness usage caches.
    (cache_home / "herdr-usage-limits").mkdir(parents=True)
    (cache_home / "claude-usage.json").write_text(
        json.dumps(
            {
                "five_hour": {"used_percentage": 12, "resets_at": 1},
                "seven_day": {"used_percentage": 40, "resets_at": 2},
            }
        ),
        encoding="utf-8",
    )
    (cache_home / "herdr-usage-limits" / "antigravity.json").write_text(
        json.dumps({"at": 1, "quota": {"gemini-5h": {"remaining_fraction": 0.75}}}),
        encoding="utf-8",
    )
    _fake_cli(fakebin, "colab", "echo 'compute units remaining: 1,800 CCU'")
    _fake_cli(fakebin, "modal", "echo 'Total spend: $12.34'")
    _fake_cli(
        fakebin,
        "gcloud",
        'case "$*" in\n'
        "  *accounts*) echo 'billingAccounts/ABC' ;;\n"
        "  *budgets*) printf 'billingAccounts/ABC/budgets/1\\nbillingAccounts/ABC/budgets/2\\n' ;;\n"
        "esac",
    )
    _fake_cli(
        fakebin,
        "gh",
        'case "$*" in\n'
        "  *billing*) echo '3.25' ;;\n"
        '  *"api user"*) echo fakeuser-not-real ;;\n'
        "esac",
    )
    return {
        "state": state,
        "cache_home": cache_home,
        "fakebin": fakebin,
        "caps": caps,
        "cache_file": state / "dotfiles-v2" / "credits" / "cache.json",
    }


def _env(workspace: dict[str, Path]) -> dict[str, str]:
    return {
        **os.environ,
        "PATH": f"{workspace['fakebin']}:{os.environ['PATH']}",
        "XDG_STATE_HOME": str(workspace["state"]),
        "XDG_CACHE_HOME": str(workspace["cache_home"]),
        "CREDITS_FAKE_SECRET": FAKE_SECRET,
    }


def _run(workspace: dict[str, Path], *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(COLLECT),
            "--caps-file",
            str(workspace["caps"]),
            "--cache-file",
            str(workspace["cache_file"]),
            *extra,
        ],
        env=_env(workspace),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _by_id(cache: dict) -> dict[str, dict]:
    return {s["id"]: s for s in cache["sources"]}


def test_collects_every_source_and_validates(workspace: dict[str, Path]) -> None:
    proc = _run(workspace)
    assert proc.returncode == 0, proc.stderr
    cache_file = workspace["cache_file"]
    assert stat.S_IMODE(cache_file.stat().st_mode) == 0o600
    assert not list(cache_file.parent.glob(".cache.tmp.*"))
    cache = json.loads(cache_file.read_text(encoding="utf-8"))
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(cache, json.loads(SCHEMA.read_text(encoding="utf-8")))

    rows = _by_id(cache)
    # Ledger: settled 0.5 + open reservation 2.0; previous month and junk ignored.
    assert rows["api-openai"]["value"] == 2.5
    assert rows["api-openai"]["cap"] == 30.0
    assert rows["api-anthropic"]["value"] == 0.0
    # Browser-only balance carried forward stale from the legacy read: the
    # total ($122.36), not the promo subset ($100).
    carried = rows["anthropic-balance"]
    assert carried["value"] == 122.36
    assert carried["stale"] is True
    assert carried["read_at"] == "2026-11-27T23:22:41.055Z"
    assert rows["colab"]["value"] == 1800.0
    assert rows["modal"]["value"] == 12.34
    assert rows["gcloud-budgets"]["value"] == 2.0
    assert rows["gh-billing"]["value"] == 3.25
    assert rows["claude-seven_day"]["value"] == 40.0
    assert rows["agy-gemini-5h"]["value"] == 25.0
    assert all(s["error"] is None for s in cache["sources"])
    # Privacy: the seeded secret in the environment never reaches the cache.
    assert FAKE_SECRET not in cache_file.read_text(encoding="utf-8")


def test_carry_forward_prefers_previous_cache(workspace: dict[str, Path]) -> None:
    assert _run(workspace).returncode == 0
    # Remove the legacy seed; the previous credits cache is now the source.
    legacy = workspace["state"] / "env-board" / "balance-cache.json"
    legacy.unlink()
    assert _run(workspace).returncode == 0
    rows = _by_id(json.loads(workspace["cache_file"].read_text(encoding="utf-8")))
    assert rows["anthropic-balance"]["value"] == 122.36
    assert rows["anthropic-balance"]["read_at"] == "2026-11-27T23:22:41.055Z"


def test_probe_failure_is_a_row_not_fatal(workspace: dict[str, Path]) -> None:
    _fake_cli(
        workspace["fakebin"],
        "colab",
        "echo 'To authorize colab-cli, visit this URL' >&2; exit 1",
    )
    proc = _run(workspace)
    assert proc.returncode == 0, proc.stderr
    rows = _by_id(json.loads(workspace["cache_file"].read_text(encoding="utf-8")))
    assert rows["colab"]["value"] is None
    assert "unauthenticated" in (rows["colab"]["error"] or "")
    assert rows["api-openai"]["value"] == 2.5  # other sources unaffected


def test_slow_probe_times_out_bounded(workspace: dict[str, Path]) -> None:
    _fake_cli(workspace["fakebin"], "modal", "sleep 30")
    started = time.monotonic()
    proc = _run(workspace, "--timeout", "1")
    elapsed = time.monotonic() - started
    assert proc.returncode == 0, proc.stderr
    assert elapsed < 20
    rows = _by_id(json.loads(workspace["cache_file"].read_text(encoding="utf-8")))
    assert rows["modal"]["value"] is None
    assert "timeout" in (rows["modal"]["error"] or "")


def test_corrupt_previous_cache_is_empty_not_a_crash(
    workspace: dict[str, Path],
) -> None:
    # Previous cache with a non-list `sources` (the review repro): treated
    # as empty, legacy seed removed, so the row notes it instead of dying.
    legacy = workspace["state"] / "env-board" / "balance-cache.json"
    legacy.unlink()
    workspace["cache_file"].parent.mkdir(parents=True, exist_ok=True)
    workspace["cache_file"].write_text(json.dumps({"sources": 5}), encoding="utf-8")
    proc = _run(workspace)
    assert proc.returncode == 0, proc.stderr
    rows = _by_id(json.loads(workspace["cache_file"].read_text(encoding="utf-8")))
    assert rows["anthropic-balance"]["value"] is None
    assert "unreadable" in (rows["anthropic-balance"]["error"] or "")
    assert rows["api-openai"]["value"] == 2.5  # other sources unaffected


def test_unreadable_caps_is_an_error_row_not_silent(
    workspace: dict[str, Path],
) -> None:
    workspace["caps"].write_text("[caps\nbroken = =", encoding="utf-8")
    proc = _run(workspace)
    assert proc.returncode == 0, proc.stderr
    rows = _by_id(json.loads(workspace["cache_file"].read_text(encoding="utf-8")))
    assert rows["api-ledger"]["value"] is None
    assert rows["api-ledger"]["error"]
    assert "api-openai" not in rows  # explained by the row above, not absent


def test_probe_error_redacts_credential_shaped_text(
    workspace: dict[str, Path],
) -> None:
    user = "not" + "-a-real-user"
    secret = "not" + "-a-real-pass"
    _fake_cli(
        workspace["fakebin"],
        "colab",
        f"echo 'connect https://{user}:{secret}@example.invalid failed' >&2; exit 1",
    )
    proc = _run(workspace)
    assert proc.returncode == 0, proc.stderr
    rows = _by_id(json.loads(workspace["cache_file"].read_text(encoding="utf-8")))
    assert "***@" in (rows["colab"]["error"] or "")
    assert secret not in workspace["cache_file"].read_text(encoding="utf-8")


def test_junk_timeout_env_falls_back_to_default(workspace: dict[str, Path]) -> None:
    env = _env(workspace)
    env["CREDITS_CLI_TIMEOUT"] = "banana"
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(COLLECT),
            "--caps-file",
            str(workspace["caps"]),
            "--cache-file",
            str(workspace["cache_file"]),
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_no_unparenthesized_multi_except_clauses() -> None:
    # F1 (OpenAI advisory): `except A, B:` is Python 3.14-only (PEP 758);
    # every multi-exception clause must be parenthesized so the scripts
    # parse on older interpreters too.
    import re

    pattern = re.compile(r"except\s+(?!\()[\w.]+(?:\s*,\s*[\w.]+)+:")
    for source in (COLLECT, ROOT / "tasks/py/credits_statusline.py"):
        text = source.read_text(encoding="utf-8")
        assert pattern.findall(text) == [], source


def test_non_utf8_harness_caches_are_error_rows(workspace: dict[str, Path]) -> None:
    (workspace["cache_home"] / "claude-usage.json").write_bytes(b"\xff\xfe{bad")
    agy = workspace["cache_home"] / "herdr-usage-limits" / "antigravity.json"
    agy.write_bytes(b"\xff\xfe{bad")
    proc = _run(workspace)
    assert proc.returncode == 0, proc.stderr
    rows = _by_id(json.loads(workspace["cache_file"].read_text(encoding="utf-8")))
    assert rows["claude-usage"]["value"] is None
    assert "unreadable" in (rows["claude-usage"]["error"] or "")
    assert rows["agy-usage"]["value"] is None
    assert "unreadable" in (rows["agy-usage"]["error"] or "")
    assert rows["api-openai"]["value"] == 2.5  # other sources unaffected


def test_non_utf8_previous_cache_is_error_row_not_crash(
    workspace: dict[str, Path],
) -> None:
    legacy = workspace["state"] / "env-board" / "balance-cache.json"
    legacy.unlink()
    workspace["cache_file"].parent.mkdir(parents=True, exist_ok=True)
    workspace["cache_file"].write_bytes(b"\xff\xfe{bad")
    proc = _run(workspace)
    assert proc.returncode == 0, proc.stderr
    rows = _by_id(json.loads(workspace["cache_file"].read_text(encoding="utf-8")))
    assert rows["anthropic-balance"]["value"] is None
    assert "unreadable" in (rows["anthropic-balance"]["error"] or "")


def test_unreadable_ledger_is_error_row_not_zero(workspace: dict[str, Path]) -> None:
    ledger = workspace["state"] / "dotfiles-v2" / "api-ledger" / "openai.jsonl"
    ledger.unlink()
    ledger.mkdir()  # a directory where the ledger file should be: unreadable
    proc = _run(workspace)
    assert proc.returncode == 0, proc.stderr
    rows = _by_id(json.loads(workspace["cache_file"].read_text(encoding="utf-8")))
    assert rows["api-openai"]["value"] is None
    assert "unreadable" in (rows["api-openai"]["error"] or "")
    # A genuinely absent ledger (anthropic pool) is still an honest zero.
    assert rows["api-anthropic"]["value"] == 0.0


def test_missing_clis_are_error_rows(workspace: dict[str, Path]) -> None:
    empty_bin = workspace["state"] / "empty-bin"
    empty_bin.mkdir()
    env = _env(workspace)
    env["PATH"] = str(empty_bin)
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(COLLECT),
            "--caps-file",
            str(workspace["caps"]),
            "--cache-file",
            str(workspace["cache_file"]),
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    rows = _by_id(json.loads(workspace["cache_file"].read_text(encoding="utf-8")))
    for source_id in ("colab", "modal", "gcloud-budgets", "gh-billing"):
        assert rows[source_id]["value"] is None
        assert rows[source_id]["error"]
