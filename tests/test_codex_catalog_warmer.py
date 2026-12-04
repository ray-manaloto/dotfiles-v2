"""Codex remote plugin catalog warmer: the doctor cache-age check, the static declaration check and the warm task.

Every probe runs in a scratch HOME / CODEX_HOME (never the live ~/.codex) and the warm command is a stub.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MISE_DIR = REPO / "unix/home/.config/mise"
WARM_LIB = MISE_DIR / "lib" / "codex_catalog_warm.py"
NOW = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)


def _doctor():
    import importlib.util

    path = REPO / "tasks" / "py" / "doctor_checks.py"
    spec = importlib.util.spec_from_file_location("doctor_checks_warmer", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _cache(
    codex_home: Path, *, age: timedelta | None, name: str = "d372b85f895ae144.json"
) -> None:
    d = codex_home / "cache" / "remote_plugin_catalog"
    d.mkdir(parents=True, exist_ok=True)
    if age is None:
        return
    stamp = (NOW - age).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    # fetched_at precedes the (huge) plugins array, as in the real file.
    (d / name).write_text(
        json.dumps({"schema_version": 1, "fetched_at": stamp, "plugins": []}),
        encoding="utf-8",
    )


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    return home


def test_cache_fresh_passes(scratch) -> None:
    _cache(scratch / ".codex", age=timedelta(hours=1))
    warnings, msg = _doctor().check_codex_catalog_cache(REPO, home=scratch, now=NOW)
    assert warnings == [] and "1.0h" in msg


def test_cache_newest_file_wins_over_stale_siblings(scratch) -> None:
    _cache(scratch / ".codex", age=timedelta(days=14), name="70955de02a79bfc7.json")
    _cache(scratch / ".codex", age=timedelta(hours=2), name="d372b85f895ae144.json")
    warnings, _ = _doctor().check_codex_catalog_cache(REPO, home=scratch, now=NOW)
    assert warnings == []


def test_cache_older_than_ttl_plus_slack_warns(scratch) -> None:
    _cache(scratch / ".codex", age=timedelta(hours=5))
    warnings, _ = _doctor().check_codex_catalog_cache(REPO, home=scratch, now=NOW)
    assert len(warnings) == 1
    assert "5.0h" in warnings[0] and "codex-catalog-warmer" in warnings[0]


def test_cache_missing_warns(scratch) -> None:
    _cache(scratch / ".codex", age=None)
    warnings, _ = _doctor().check_codex_catalog_cache(REPO, home=scratch, now=NOW)
    assert len(warnings) == 1 and "no catalog cache" in warnings[0]


def test_cache_unparsable_warns(scratch) -> None:
    d = scratch / ".codex" / "cache" / "remote_plugin_catalog"
    d.mkdir(parents=True)
    (d / "x.json").write_text('{"plugins": []}', encoding="utf-8")
    warnings, _ = _doctor().check_codex_catalog_cache(REPO, home=scratch, now=NOW)
    assert len(warnings) == 1 and "fetched_at" in warnings[0]


def test_cache_check_not_applicable_off_macos(scratch, monkeypatch) -> None:
    monkeypatch.setattr("platform.system", lambda: "Linux")
    warnings, msg = _doctor().check_codex_catalog_cache(REPO, home=scratch, now=NOW)
    assert warnings == [] and "not applicable" in msg


def test_cache_check_registered_as_advisory_doctor_check() -> None:
    doc = _doctor()
    assert "codex-catalog-cache" in doc.ADVISORY_CHECKS
    spec = tomllib.loads((REPO / "mise.toml").read_text(encoding="utf-8"))
    checks = spec["doctor"]["checks"]
    assert "codex-catalog-cache" in checks and "codex-catalog-warmer" in checks


def test_warmer_declared_on_real_tree() -> None:
    assert _doctor().check_codex_catalog_warmer(REPO) == []


def _tree(tmp_path: Path, agent: str | None) -> Path:
    root = tmp_path / "repo"
    cfg = root / "unix/home/.config/mise"
    cfg.mkdir(parents=True)
    (cfg / "config.macos.toml").write_text(agent or "", encoding="utf-8")
    return root


GOOD = """
[bootstrap.macos.launchd.agents.codex-catalog-warmer]
program = "/usr/bin/env"
args = ["mise", "run", "--skip-tools", "codex:catalog-warm"]
run_at_load = true
start_interval = 600
environment = { HOME = "{{ env.HOME }}", PATH = "/usr/bin:/bin" }
stdout_path = "~/.local/state/dotfiles-v2/codex-catalog-warm/launchd.log"
stderr_path = "~/.local/state/dotfiles-v2/codex-catalog-warm/launchd.log"
"""


@pytest.mark.parametrize(
    "agent, needle",
    [
        (None, "not declared"),
        (GOOD.replace("600", "21600"), "start_interval"),
        (GOOD.replace('"codex:catalog-warm"', '"codex:other"'), "codex:catalog-warm"),
        (
            GOOD.replace('"/usr/bin/env"', '"/bin/bash"').replace(
                '"mise", ', '"-l", "-c", '
            ),
            "login shell",
        ),
        (GOOD.replace("run_at_load = true", "keep_alive = true"), "keep_alive"),
        (GOOD.replace("PATH =", 'OPENAI_API_KEY = "x", PATH ='), "credential"),
    ],
)
def test_warmer_check_rejects_bad_declarations(tmp_path, agent, needle) -> None:
    errors = _doctor().check_codex_catalog_warmer(_tree(tmp_path, agent))
    assert any(needle in e for e in errors), errors


def test_warmer_check_accepts_good_declaration(tmp_path) -> None:
    assert _doctor().check_codex_catalog_warmer(_tree(tmp_path, GOOD)) == []


# --- the warm command itself (stub codex, scratch state dir) ---------------------------------


def _stub_codex(bin_dir: Path, body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / "codex"
    stub.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)


def _run_warm(
    scratch: Path, bin_dir: Path, *args: str, extra_env: dict[str, str] | None = None
):
    env = {
        "HOME": str(scratch),
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "CODEX_CATALOG_WARM_NOW": NOW.isoformat(),
        **(extra_env or {}),
    }
    return subprocess.run(
        [sys.executable, "-I", "-B", str(WARM_LIB), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_warm_runs_the_exact_command_when_cache_is_stale(scratch, tmp_path) -> None:
    _cache(scratch / ".codex", age=timedelta(hours=4))
    argv_log = tmp_path / "argv"
    cache_file = scratch / ".codex/cache/remote_plugin_catalog/d372b85f895ae144.json"
    fresh = '{"schema_version":1,"fetched_at":"2026-12-04T11:59:00Z","plugins":[]}'
    _stub_codex(
        tmp_path / "bin",
        f"echo \"$@\" > {argv_log}\necho '{fresh}' > {cache_file}\n",
    )
    proc = _run_warm(scratch, tmp_path / "bin")
    assert proc.returncode == 0, proc.stderr
    assert argv_log.read_text().strip() == "plugin list -m openai-curated-remote"
    state = scratch / ".local/state/dotfiles-v2/codex-catalog-warm"
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert "warmed" in (state / "warm.log").read_text()


def test_warm_logs_noop_when_codex_writes_no_newer_cache(scratch, tmp_path) -> None:
    _cache(scratch / ".codex", age=timedelta(hours=4))
    _stub_codex(tmp_path / "bin", "exit 0\n")
    assert _run_warm(scratch, tmp_path / "bin").returncode == 0
    log = (scratch / ".local/state/dotfiles-v2/codex-catalog-warm/warm.log").read_text()
    assert "noop" in log and "warmed" not in log


def test_warm_refetches_when_fetched_at_is_in_the_future(scratch, tmp_path) -> None:
    _cache(scratch / ".codex", age=-timedelta(days=30))
    argv_log = tmp_path / "argv"
    _stub_codex(tmp_path / "bin", f"echo ran > {argv_log}\n")
    assert _run_warm(scratch, tmp_path / "bin").returncode == 0
    assert argv_log.exists()


def test_warm_skips_when_cache_is_fresh(scratch, tmp_path) -> None:
    _cache(scratch / ".codex", age=timedelta(minutes=175))
    argv_log = tmp_path / "argv"
    _stub_codex(tmp_path / "bin", f"echo ran > {argv_log}\n")
    proc = _run_warm(scratch, tmp_path / "bin")
    assert proc.returncode == 0 and not argv_log.exists()


def test_warm_does_not_overlap(scratch, tmp_path) -> None:
    import fcntl

    _cache(scratch / ".codex", age=timedelta(hours=4))
    argv_log = tmp_path / "argv"
    _stub_codex(tmp_path / "bin", f"echo ran > {argv_log}\n")
    state = scratch / ".local/state/dotfiles-v2/codex-catalog-warm"
    state.mkdir(parents=True, mode=0o700)
    with open(state / "lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = _run_warm(scratch, tmp_path / "bin")
    assert proc.returncode == 0 and not argv_log.exists()
    assert "already running" in (state / "warm.log").read_text()


def test_warm_failure_and_timeout_exit_nonzero_and_log(scratch, tmp_path) -> None:
    _cache(scratch / ".codex", age=timedelta(hours=4))
    _stub_codex(tmp_path / "bin", "sleep 30\n")
    proc = _run_warm(
        scratch, tmp_path / "bin", extra_env={"CODEX_CATALOG_WARM_TIMEOUT": "1"}
    )
    assert proc.returncode != 0
    assert (
        "timed out"
        in (
            scratch / ".local/state/dotfiles-v2/codex-catalog-warm/warm.log"
        ).read_text()
    )


def test_warm_never_reads_auth_files(scratch, tmp_path) -> None:
    src = WARM_LIB.read_text(encoding="utf-8")
    assert "auth.json" not in src and "login" not in src.replace("login shell", "")


def test_task_file_is_executable_wrapper() -> None:
    task = MISE_DIR / "tasks/codex/catalog-warm"
    assert os.access(task, os.X_OK)
    text = task.read_text(encoding="utf-8")
    assert "codex_catalog_warm.py" in text and "bash -l" not in text


def test_cache_future_fetched_at_warns(scratch) -> None:
    _cache(scratch / ".codex", age=-timedelta(hours=1))
    warnings, _ = _doctor().check_codex_catalog_cache(REPO, home=scratch, now=NOW)
    assert len(warnings) == 1 and "future" in warnings[0]


@pytest.mark.parametrize(
    "interval, ok",
    [("299", False), ("300", True), ("1200", True), ("1201", False)],
)
def test_warmer_interval_bounds(tmp_path, interval, ok) -> None:
    tree = _tree(
        tmp_path, GOOD.replace("start_interval = 600", f"start_interval = {interval}")
    )
    errors = _doctor().check_codex_catalog_warmer(tree)
    assert (errors == []) is ok, errors
