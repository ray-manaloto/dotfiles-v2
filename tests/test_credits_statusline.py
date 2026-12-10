"""The credits renderer reads only the cache: segments, staleness, width, JSON.

Cache fixtures are hand-written credits-cache/v1 documents; the renderer is
driven as a subprocess the way Claude/agy statuslines drive it (payload on
stdin must be ignored without blocking).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RENDER = ROOT / "tasks/py/credits_statusline.py"
NOW = 1_700_000_000  # fixed epoch for age math; stamps below derive from it


def _stamp(epoch: float) -> str:
    from datetime import datetime

    local = datetime.fromtimestamp(epoch).astimezone()
    return f"{local:%Y%m%dT%H%M%S}.{0:09d}{local:%z}"


def _cache(generated_at: str | None = None) -> dict:
    return {
        "schema": "credits-cache/v1",
        "generated_at": generated_at or _stamp(NOW),
        "sources": [
            {
                "id": "api-openai",
                "kind": "ledger",
                "label": "openai",
                "value": 37.0,
                "cap": 50.0,
                "unit": "USD",
                "stale": False,
                "read_at": "2026-12-08T00:00:00Z",
                "error": None,
            },
            {
                "id": "anthropic-balance",
                "kind": "browser-carried",
                "label": "anthropic-bal",
                "value": 122.36,
                "cap": None,
                "unit": "USD",
                "stale": True,
                "read_at": "2026-11-27T23:22:41.055Z",
                "error": None,
            },
            {
                "id": "colab",
                "kind": "cli",
                "label": "colab",
                "value": 1800.0,
                "cap": None,
                "unit": "CCU",
                "stale": False,
                "read_at": "2026-12-08T00:00:00Z",
                "error": None,
            },
            {
                "id": "modal",
                "kind": "cli",
                "label": "modal",
                "value": None,
                "cap": None,
                "unit": "USD",
                "stale": False,
                "read_at": "2026-12-08T00:00:00Z",
                "error": "modal: token missing",
            },
            {
                "id": "claude-seven_day",
                "kind": "cache",
                "label": "claude-wk",
                "value": 40.0,
                "cap": 100.0,
                "unit": "%",
                "stale": False,
                "read_at": "2026-12-08T00:00:00Z",
                "error": None,
            },
        ],
    }


def _write(tmp_path: Path, cache: dict) -> Path:
    path = tmp_path / "cache.json"
    path.write_text(json.dumps(cache), encoding="utf-8")
    return path


def _run(
    cache_file: Path, *extra: str, stdin: str | None = None, now: float = NOW
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "CREDITS_NOW_EPOCH": str(now)}
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(RENDER),
            "--cache-file",
            str(cache_file),
            *extra,
        ],
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_plain_segments_with_stale_prefix(tmp_path: Path) -> None:
    proc = _run(_write(tmp_path, _cache()))
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == (
        "openai $37/$50 · ~anthropic-bal $122.36 · colab 1,800CCU · modal ! · claude-wk 40%"
    )


def test_age_suffix_only_when_cache_is_old(tmp_path: Path) -> None:
    cache_file = _write(tmp_path, _cache())
    fresh = _run(cache_file, now=NOW + 600)
    assert "(~" not in fresh.stdout
    old = _run(cache_file, now=NOW + 3600)
    assert old.stdout.strip().endswith("(~60m)")


def test_width_reserves_room_for_age_suffix(tmp_path: Path) -> None:
    # Full segments join to 79 chars; the "(~60m)" suffix adds 8. Width 86
    # fits the segments alone but not the suffixed line, so the trailing
    # segment must drop instead of overflowing the requested width.
    proc = _run(_write(tmp_path, _cache()), "--width", "86", now=NOW + 3600)
    assert proc.returncode == 0, proc.stderr
    line = proc.stdout.strip()
    assert line == (
        "openai $37/$50 · ~anthropic-bal $122.36 · colab 1,800CCU · modal ! (~60m)"
    )
    assert len(line) <= 86


def test_json_output_matches_schema_and_generated_model(tmp_path: Path) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(
        (ROOT / "schemas/credits_statusline.schema.json").read_text(encoding="utf-8")
    )
    proc = _run(_write(tmp_path, _cache()), "--json", now=NOW + 3600)
    assert proc.returncode == 0, proc.stderr
    live = json.loads(proc.stdout)
    jsonschema.validate(live, schema)
    # The checked-in fixture is a captured --json snapshot; it must satisfy
    # both the schema and the datamodel-codegen model.
    fixture = json.loads(
        (ROOT / "tests/fixtures/credits_statusline_result.json").read_text(
            encoding="utf-8"
        )
    )
    jsonschema.validate(fixture, schema)
    from dotfiles_py.generated.credits_statusline_schema import (
        CreditsStatuslineResult,
    )

    CreditsStatuslineResult.model_validate(fixture)
    assert fixture["segments"] == live["segments"]


def test_width_drops_trailing_segments_then_ellipsizes(tmp_path: Path) -> None:
    cache_file = _write(tmp_path, _cache())
    proc = _run(cache_file, "--width", "20")
    assert proc.returncode == 0
    assert proc.stdout.strip() == "openai $37/$50"
    tiny = _run(cache_file, "--width", "5")
    assert tiny.stdout.strip() == "open…"


def test_json_mode_reports_segments_age_and_stale(tmp_path: Path) -> None:
    proc = _run(_write(tmp_path, _cache()), "--json", now=NOW + 3600)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["segments"][0] == "openai $37/$50"
    assert data["segments"][1].startswith("~anthropic-bal")
    assert data["age_seconds"] == 3600
    assert data["stale"] is True
    assert len(data["sources"]) == 5


def test_missing_and_corrupt_cache_render_empty_not_error(tmp_path: Path) -> None:
    missing = tmp_path / "nope.json"
    plain = _run(missing)
    assert plain.returncode == 0
    assert plain.stdout == ""
    as_json = _run(missing, "--json")
    data = json.loads(as_json.stdout)
    assert data["segments"] == []
    assert data["error"] == "cache-unavailable"

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    assert _run(corrupt).stdout == ""
    wrong = tmp_path / "wrong.json"
    wrong.write_text(
        json.dumps({"schema": "other/v9", "sources": []}), encoding="utf-8"
    )
    assert _run(wrong).stdout == ""


def test_harness_stdin_payload_is_ignored(tmp_path: Path) -> None:
    payload = json.dumps(
        {"model": {"display_name": "Opus"}, "cost": {"total_cost_usd": 1.5}}
    )
    started = time.monotonic()
    proc = _run(_write(tmp_path, _cache()), stdin=payload)
    assert time.monotonic() - started < 10
    assert proc.returncode == 0
    assert proc.stdout.startswith("openai $37/$50")


BASH = shutil.which("bash")
JQ = shutil.which("jq")


@pytest.mark.skipif(
    BASH is None or JQ is None, reason="claude statusline needs bash+jq"
)
def test_claude_statusline_appends_credits_line(tmp_path: Path) -> None:
    assert BASH is not None and JQ is not None  # narrowed for ty; skipif covers runtime
    home = tmp_path / "home"
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "credits-statusline").symlink_to(
        ROOT / "unix/home/.local/bin/credits-statusline"
    )
    # Fake checkout with its own .venv python: the wrapper refuses checkouts
    # without one, and this test must not depend on the real checkout's .venv.
    fake_root = tmp_path / "checkout"
    (fake_root / ".venv" / "bin").mkdir(parents=True)
    (fake_root / ".venv" / "bin" / "python").symlink_to(sys.executable)
    (fake_root / "tasks" / "py").mkdir(parents=True)
    (fake_root / "tasks" / "py" / "credits_statusline.py").symlink_to(RENDER)
    cache_file = _write(tmp_path, _cache())
    payload = {"model": {"display_name": "Opus"}, "session_id": "s-not-real"}
    env = {
        **os.environ,
        "HOME": str(home),
        "DOTFILES_V2_ROOT": str(fake_root),
        "CREDITS_CACHE_FILE": str(cache_file),
        "CREDITS_NOW_EPOCH": str(NOW),
    }
    env.pop("COLUMNS", None)
    proc = subprocess.run(
        [BASH, str(ROOT / "unix/home/.claude/statusline.sh")],
        input=json.dumps(payload),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert "Opus" in lines[0]  # ANSI-wrapped model segment
    assert lines[1] == (
        "openai $37/$50 · ~anthropic-bal $122.36 · colab 1,800CCU · modal ! · claude-wk 40%"
    )


@pytest.mark.skipif(BASH is None or JQ is None, reason="agy statusline needs bash+jq")
def test_agy_statusline_includes_credits_segment(tmp_path: Path) -> None:
    assert BASH is not None and JQ is not None  # narrowed for ty; skipif covers runtime
    home = tmp_path / "home"
    state = tmp_path / "state"
    credits_dir = state / "dotfiles-v2" / "credits"
    credits_dir.mkdir(parents=True)
    (credits_dir / "cache.json").write_text(json.dumps(_cache()), encoding="utf-8")
    payload = {
        "conversation_id": "test-conv-1",
        "model": {"display_name": "Gemini"},
        "quota": {"gemini-5h": {"remaining_fraction": 0.5}},
        "context_window": {"context_window_size": 1000000, "used_percentage": 10},
    }
    env = {
        **os.environ,
        "HOME": str(home),
        "XDG_STATE_HOME": str(state),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "PLAN_ID": "",
    }
    proc = subprocess.run(
        ["/bin/sh", str(ROOT / "unix/home/.local/bin/agy-statusline")],
        input=json.dumps(payload),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    line = proc.stdout.strip()
    assert "openai $37/$50" in line
    assert "~anthropic-bal $122.36" in line

    # Without a cache the segment disappears and the line still renders.
    (credits_dir / "cache.json").unlink()
    proc = subprocess.run(
        ["/bin/sh", str(ROOT / "unix/home/.local/bin/agy-statusline")],
        input=json.dumps(payload),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "anthropic-bal" not in proc.stdout


def test_non_utf8_cache_renders_degraded_segment(tmp_path: Path) -> None:
    corrupt = tmp_path / "bad.json"
    corrupt.write_bytes(b"\xff\xfe{not utf-8")
    plain = _run(corrupt)
    assert plain.returncode == 0, plain.stderr
    assert plain.stdout.strip() == "credits !"
    as_json = _run(corrupt, "--json")
    assert as_json.returncode == 0, as_json.stderr
    data = json.loads(as_json.stdout)
    assert data["segments"] == ["credits !"]
    assert data["error"] == "cache-unreadable"
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(
        (ROOT / "schemas/credits_statusline.schema.json").read_text(encoding="utf-8")
    )
    jsonschema.validate(data, schema)


def test_narrow_width_omits_age_suffix(tmp_path: Path) -> None:
    # Suffix " (~60m)" is 7 chars: at width 5 (and 7) it cannot fit
    # alongside any segment character, so it is omitted and the line
    # ellipsizes instead of overflowing the requested width.
    cache_file = _write(tmp_path, _cache())
    narrow = _run(cache_file, "--width", "5", now=NOW + 3600)
    assert narrow.returncode == 0, narrow.stderr
    assert narrow.stdout.strip() == "open…"
    assert len(narrow.stdout.strip()) <= 5
    just = _run(cache_file, "--width", "7", now=NOW + 3600)
    line = just.stdout.strip()
    assert "(~" not in line
    assert len(line) <= 7


@pytest.mark.skipif(BASH is None, reason="launcher test needs bash")
def test_windows_scripts_layout_launcher_and_wrapper(tmp_path: Path) -> None:
    # F2: a checkout whose venv uses the Windows layout
    # (.venv/Scripts/python.exe) must resolve in both the mise task
    # launcher and the deployed wrapper — no .venv/bin/python exists here.
    assert BASH is not None  # narrowed for ty; skipif covers runtime
    fake = tmp_path / "checkout"
    (fake / "tasks" / "credits").mkdir(parents=True)
    (fake / "tasks" / "py").mkdir(parents=True)
    (fake / ".venv" / "Scripts").mkdir(parents=True)
    (fake / ".venv" / "Scripts" / "python.exe").symlink_to(sys.executable)
    (fake / "tasks" / "py" / "credits_statusline.py").symlink_to(RENDER)
    launcher = fake / "tasks" / "credits" / "statusline"
    launcher.write_text(
        (ROOT / "tasks/credits/statusline").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    cache_file = _write(tmp_path, _cache())
    # Direct bash invocation bypasses mise #USAGE parsing, so pass the
    # usage_* variables the launcher reads.
    env = {
        **os.environ,
        "CREDITS_NOW_EPOCH": str(NOW),
        "usage_cache_file": str(cache_file),
    }
    proc = subprocess.run(
        [BASH, str(launcher)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("openai $37/$50")

    wrapper_env = {
        **env,
        "DOTFILES_V2_ROOT": str(fake),
        "CREDITS_CACHE_FILE": str(cache_file),
    }
    proc = subprocess.run(
        [BASH, str(ROOT / "unix/home/.local/bin/credits-statusline")],
        env=wrapper_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("openai $37/$50"), proc.stdout


def test_unknown_unit_and_cap_render_generically(tmp_path: Path) -> None:
    cache = _cache()
    cache["sources"] = [
        {
            "id": "gcloud-budgets",
            "kind": "cli",
            "label": "gcloud",
            "value": 3.0,
            "cap": 5.0,
            "unit": "budgets",
            "stale": False,
            "read_at": "2026-12-08T00:00:00Z",
            "error": None,
        },
        {
            "id": "api-google",
            "kind": "ledger",
            "label": "google",
            "value": 0.0,
            "cap": 0.0,
            "unit": "USD",
            "stale": False,
            "read_at": "2026-12-08T00:00:00Z",
            "error": None,
        },
    ]
    proc = _run(_write(tmp_path, cache))
    assert proc.stdout.strip() == "gcloud 3 budgets/5 · google $0"
