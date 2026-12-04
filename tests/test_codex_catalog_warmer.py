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


# --- fetched_at anywhere at the top level, and failure backoff --------------------------------


def _late_cache(
    codex_home: Path, *, age: timedelta, name: str = "d372b85f895ae144.json"
) -> Path:
    """A cache whose top-level fetched_at follows a 40 KB payload that itself holds decoy fetched_at keys."""
    d = codex_home / "cache" / "remote_plugin_catalog"
    d.mkdir(parents=True, exist_ok=True)
    stamp = (NOW - age).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    plugins = [
        {"id": i, "fetched_at": "1999-01-01T00:00:00Z", "note": 'x "fetched_at": "1"'}
        for i in range(500)
    ]
    path = d / name
    path.write_text(
        json.dumps({"schema_version": 1, "plugins": plugins, "fetched_at": stamp}),
        encoding="utf-8",
    )
    assert path.stat().st_size > 9 * 1024
    return path


def _warm_lib():
    import importlib.util

    spec = importlib.util.spec_from_file_location("codex_catalog_warm_lib", WARM_LIB)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_fetched_at_after_a_large_payload_is_found(scratch) -> None:
    path = _late_cache(scratch / ".codex", age=timedelta(hours=1))
    lib = _warm_lib()
    assert lib.read_fetched_at(path) is not None
    newest = lib.newest_fetch(scratch / ".codex")
    assert newest is not None and NOW - newest == timedelta(hours=1)


def test_nested_fetched_at_is_not_mistaken_for_the_top_level_key(tmp_path) -> None:
    path = tmp_path / "c.json"
    path.write_text(
        json.dumps({"plugins": [{"fetched_at": "2000-01-01T00:00:00Z"}]}),
        encoding="utf-8",
    )
    assert _warm_lib().read_fetched_at(path) is None


@pytest.mark.parametrize("body", ["", "{", '{"fetched_at"', '{"fetched_at": 5}', "[1]"])
def test_fetched_at_tolerates_empty_and_malformed_files(tmp_path, body) -> None:
    path = tmp_path / "c.json"
    path.write_text(body, encoding="utf-8")
    assert _warm_lib().read_fetched_at(path) is None


def test_warm_skips_when_fetched_at_follows_a_large_payload(scratch, tmp_path) -> None:
    _late_cache(scratch / ".codex", age=timedelta(hours=1))
    argv_log = tmp_path / "argv"
    _stub_codex(tmp_path / "bin", f"echo ran > {argv_log}\n")
    proc = _run_warm(scratch, tmp_path / "bin")
    assert proc.returncode == 0 and not argv_log.exists()
    state = scratch / ".local/state/dotfiles-v2/codex-catalog-warm"
    assert "skip: cache fresh" in (state / "warm.log").read_text()


def test_backoff_delay_doubles_and_caps_at_three_hours() -> None:
    delays = [_warm_lib().backoff_delay(n) for n in (1, 2, 3, 4, 5, 6, 7, 50)]
    assert [int(d.total_seconds() // 60) for d in delays] == [
        10,
        20,
        40,
        80,
        160,
        180,
        180,
        180,
    ]


def test_failing_fetch_backs_off_and_a_success_resets(scratch, tmp_path) -> None:
    _cache(scratch / ".codex", age=timedelta(hours=4))
    counter = tmp_path / "attempts"
    flag = tmp_path / "succeed"
    cache_file = scratch / ".codex/cache/remote_plugin_catalog/d372b85f895ae144.json"
    fresh = '{"schema_version":1,"fetched_at":"2026-12-04T14:29:00Z","plugins":[]}'
    _stub_codex(
        tmp_path / "bin",
        f"echo x >> {counter}\n"
        f"if [ -e {flag} ]; then echo '{fresh}' > {cache_file}; exit 0; fi\n"
        "echo 'network down' >&2\nexit 7\n",
    )
    state = scratch / ".local/state/dotfiles-v2/codex-catalog-warm"

    def run(minutes: int) -> int:
        stamp = (NOW + timedelta(minutes=minutes)).isoformat()
        proc = _run_warm(
            scratch, tmp_path / "bin", extra_env={"CODEX_CATALOG_WARM_NOW": stamp}
        )
        return proc.returncode

    def attempts() -> int:
        return len(counter.read_text().split()) if counter.exists() else 0

    # Every 10 minutes for 70 minutes: attempts at 0 (fail 1 -> +10), 10 (fail 2 -> +20),
    # 30 (fail 3 -> +40), 70 (fail 4 -> +80); the other ticks are skipped by the backoff.
    seen = {}
    for minute in range(0, 71, 10):
        seen[minute] = run(minute)
    assert attempts() == 4
    assert [m for m, rc in seen.items() if rc != 0] == [0, 10, 30, 70]
    record = json.loads((state / "backoff.json").read_text())
    assert record["failures"] == 4
    assert stat.S_IMODE((state / "backoff.json").stat().st_mode) == 0o600
    log = (state / "warm.log").read_text()
    assert "backoff: 3 consecutive failures" in log and "failures=4" in log
    # Inside the 80-minute window nothing runs; once it passes a success clears the record.
    assert run(100) == 0 and attempts() == 4
    flag.write_text("")
    assert run(150) == 0 and attempts() == 5
    assert not (state / "backoff.json").exists()
    assert "warmed" in (state / "warm.log").read_text()


def test_doctor_names_the_warmer_backoff_and_failure_count(scratch) -> None:
    _cache(scratch / ".codex", age=timedelta(hours=5))
    state = scratch / ".local/state/dotfiles-v2/codex-catalog-warm"
    state.mkdir(parents=True, mode=0o700)
    (state / "backoff.json").write_text(
        json.dumps({"failures": 3, "next_attempt": "2026-12-04T12:40:00Z"})
    )
    warnings, _ = _doctor().check_codex_catalog_cache(REPO, home=scratch, now=NOW)
    assert len(warnings) == 1
    assert "in backoff after 3 consecutive fetch failures" in warnings[0]
    assert "12:40Z" in warnings[0]


def test_doctor_reads_a_late_fetched_at(scratch) -> None:
    _late_cache(scratch / ".codex", age=timedelta(hours=1))
    warnings, msg = _doctor().check_codex_catalog_cache(REPO, home=scratch, now=NOW)
    assert warnings == [] and "1.0h" in msg


def test_noop_backs_off_instead_of_clearing(scratch, tmp_path) -> None:
    _cache(scratch / ".codex", age=timedelta(hours=4))
    _stub_codex(tmp_path / "bin", "exit 0\n")
    for _ in range(2):
        assert _run_warm(scratch, tmp_path / "bin").returncode == 0
    state = scratch / ".local/state/dotfiles-v2/codex-catalog-warm"
    assert json.loads((state / "backoff.json").read_text())["failures"] == 1
    assert "backoff:" in (state / "warm.log").read_text()


def test_far_future_or_corrupt_backoff_never_blocks_forever(tmp_path) -> None:
    lib = _warm_lib()
    path = tmp_path / "backoff.json"
    path.write_text(json.dumps({"failures": 2, "next_attempt": "2999-01-01T00:00:00Z"}))
    failures, nxt = lib.read_backoff(tmp_path)
    assert failures == 2 and nxt - datetime.now(UTC) <= timedelta(hours=3, minutes=1)
    for bad in (
        '{"failures": Infinity, "next_attempt": "2026-12-04T12:00:00Z"}',
        "{",
        "[]",
    ):
        path.write_text(bad)
        assert lib.read_backoff(tmp_path) == (0, None)


def test_backoff_clamp_follows_the_injected_clock(tmp_path) -> None:
    lib = _warm_lib()
    (tmp_path / "backoff.json").write_text(
        json.dumps({"failures": 2, "next_attempt": "2999-01-01T00:00:00Z"})
    )
    _, nxt = lib.read_backoff(tmp_path, now=NOW)
    assert nxt == NOW + timedelta(hours=3)


@pytest.mark.parametrize("chunk", [1, 2, 3, 5, 7, 16, 64])
def test_fetched_at_found_whatever_the_chunk_boundaries(tmp_path, chunk) -> None:
    """Strings, escapes and keys split across chunk edges still tokenize identically."""
    path = tmp_path / "c.json"
    stamp = "2026-12-04T10:35:22.072072Z"
    plugins = [{"fetched_at": "x", "n": 'q\\"\\\\"{[,:' + "é" * 3}] * 20
    path.write_text(
        json.dumps({"schema_version": 1, "plugins": plugins, "fetched_at": stamp}),
        encoding="utf-8",
    )
    lib = _warm_lib()
    lib.CHUNK_BYTES = chunk
    assert lib.read_fetched_at(path) == stamp


def test_oversized_unterminated_string_gives_up(tmp_path) -> None:
    path = tmp_path / "c.json"
    path.write_bytes(b'{"a": "' + b"x" * 4096)
    lib = _warm_lib()
    lib.CHUNK_BYTES = 256
    lib.MAX_TOKEN_BYTES = 1024
    assert lib.read_fetched_at(path) is None


_TRUNCATE_SCRIPT = """
import importlib.util, sys, threading, time
spec = importlib.util.spec_from_file_location("w", sys.argv[1])
lib = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lib)
path = sys.argv[2]
def truncate():
    time.sleep(0.3)
    open(path, "r+b").truncate(0)
threading.Thread(target=truncate, daemon=True).start()
print(lib.read_fetched_at(__import__("pathlib").Path(path)))
"""


def test_file_truncated_mid_scan_reads_as_no_cache_not_a_crash(tmp_path) -> None:
    """A rewrite or truncation while the scan runs must end as 'no cache' (a memory map would SIGBUS)."""
    path = tmp_path / "c.json"
    plugins = (
        b'{"id": 1, "name": "plugin"},' * 2_000_000
    )  # ~56 MB, no top-level fetched_at after it
    path.write_bytes(b'{"schema_version": 1, "plugins": [' + plugins + b"{}]}")
    script = tmp_path / "trunc.py"
    script.write_text(_TRUNCATE_SCRIPT, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(script), str(WARM_LIB), str(path)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    assert proc.stdout.strip() == "None"
