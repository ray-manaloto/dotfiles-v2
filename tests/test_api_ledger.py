"""Offline tests for the per-pool API-credit ledger (issue #139). Stub children spend nothing."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from api_ledger import cli, ledger
from api_ledger.ledger import Ledger, LedgerError, load_caps
from dotfiles_py import time_ns
from dotfiles_py.generated.api_ledger_schema import (
    ApiCapsConfig,
    ApiCostSource,
    ApiLedgerErrorCode,
    ApiPool,
    ApiRunOutcome,
    ApiSpendResponse,
)

ROOT = Path(__file__).resolve().parents[1]
CAPS = ApiCapsConfig(anthropic=10.0, openai=5.0, google=0.0)


@pytest.fixture
def caps_file(tmp_path: Path) -> Path:
    path = tmp_path / "caps.toml"
    path.write_text("[caps]\nanthropic = 10.0\nopenai = 5.0\ngoogle = 0.0\n")
    return path


def write_reading(folder: Path, usd: float, age_sec: float = 0) -> None:
    """A free grant of `usd` for anthropic and one for openai, read `age_sec` ago."""
    at = datetime.now(UTC) - timedelta(seconds=age_sec)
    expires = (at + timedelta(days=9)).isoformat()
    promo = {"program": "subscription_api_credit", "expired": False, "remaining_usd": usd, "expires_at": expires}  # fmt: skip
    reading = {"read_at": at.isoformat(), "total_usd": usd, "auto_reload": False, "promo": [promo]}  # fmt: skip
    (folder / "console-balance.json").write_text(json.dumps({"reading": reading}))
    day, end = at.date(), at.date() + timedelta(days=9)
    grant = {"received_at": str(day), "expires_at": str(end), "available": True, "remaining_usd": usd}  # fmt: skip
    (folder / "openai-balance.json").write_text(
        json.dumps({"reading": reading | {"grants": [grant]}})
    )


@pytest.fixture(autouse=True)
def balance(tmp_path_factory, monkeypatch) -> Path:
    """Plenty of free credit by default, so a test meets only the limit it is about."""
    folder = tmp_path_factory.mktemp("balance")
    monkeypatch.setenv(
        "HERDR_USAGE_CONSOLE_CACHE", str(folder / "console-balance.json")
    )
    write_reading(folder, 1000.0)
    return folder


def test_free_credit_is_the_limit_below_the_cap(tmp_path, balance, caps_file, capsys):
    def go(budget: str, cost: str) -> tuple[int, dict]:
        flags = ["--pool", "anthropic", "--budget-usd", budget, "--caps", str(caps_file)]  # fmt: skip
        return run_cli(
            ["run", *flags, "--state-dir", str(tmp_path / "s"), "--", *child(tmp_path, cost)],
            capsys,
        )  # fmt: skip

    write_reading(balance, 3.0)
    rc, out = go("3.01", "0")
    assert (rc, out["errors"][0]["code"]) == (3, "ERR_CREDIT_EXCEEDED")
    assert go("2", "1.5")[0] == 0
    # The reading is older than that run, so its cost is taken off.
    rc, out = go("1.6", "0")
    assert (rc, out["errors"][0]["code"]) == (3, "ERR_CREDIT_EXCEEDED")
    assert go("1.5", "0.1")[0] == 0
    for bad in (lambda: write_reading(balance, 9, 49 * 3600), (balance / "console-balance.json").unlink):  # fmt: skip
        bad()
        rc, out = go("0.1", "0")
        assert (rc, out["errors"][0]["code"]) == (3, "ERR_CREDIT_UNKNOWN")


def test_what_a_reading_may_not_show(tmp_path, monkeypatch) -> None:
    hour = 3600 * 10**9
    clock = [100 * hour]
    monkeypatch.setattr(ledger, "now_ns_pair", lambda: (time_ns.format_ns_timestamp(clock[0]), clock[0]))  # fmt: skip
    led, pool = Ledger(tmp_path), ApiPool.ANTHROPIC
    settled, dead = (led.reserve(pool, usd, CAPS) for usd in (2.0, 3.0))
    clock[0] = 101 * hour
    led.settle(pool, settled, 1.25, ApiCostSource.PROVIDER, 0)
    # Before both; within the billing lag of the settlement; well after it; a day after the dead run's reservation.
    for read_at, want in ((99, 4.25), (102, 4.25), (103, 3.0), (125, 0.0)):
        assert led.spent_since(pool, read_at * hour) == want
    # A run of last month that is still alive holds its budget however new the reading is.
    monkeypatch.setattr(ledger, "current_month", lambda *_: "2001-01")
    alive = led.reserve(pool, 1.0, CAPS)
    led.record_start(pool, alive, os.getpid())
    assert led.spent_since(pool, 200 * hour) == 1.0
    assert dead != alive


@pytest.fixture
def spawned():
    """Processes a test starts; killed (with their groups) and reaped even when the test fails."""
    procs: list[subprocess.Popen] = []
    yield procs
    for proc in procs:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
        with contextlib.suppress(Exception):
            proc.communicate(timeout=10)


def wrapper_argv(lib: str, *args: str) -> list[str]:
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); from api_ledger.cli import main; "
        "raise SystemExit(main(sys.argv[2:]))"
    )
    return [sys.executable, "-I", "-B", "-c", code, lib, *args]


def child(tmp_path: Path, cost: str | None, sleep: float = 0.0) -> list[str]:
    script = tmp_path / "child.py"
    script.write_text(
        "import os, sys, time\n"
        "cost, nap = sys.argv[1], float(sys.argv[2])\n"
        "if cost != '-':\n"
        "    open(os.environ['API_LEDGER_SETTLE_FILE'], 'w').write('{\"usd\": %s}' % cost)\n"
        "time.sleep(nap)\n"
    )
    return [sys.executable, "-I", "-B", str(script), cost or "-", str(sleep)]


def run_cli(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict]:
    if "--" in args:  # flags must precede the child command
        cut = args.index("--")
        args = [*args[:cut], "--json", *args[cut:]]
    else:
        args = [*args, "--json"]
    rc = cli.main(args)
    out = capsys.readouterr().out.strip().splitlines()
    return rc, json.loads(out[-1])


def test_shipped_caps_file_is_valid_and_matches_d10() -> None:
    caps = load_caps(ROOT / "unix/home/.config/mise/assets/api/caps.toml")
    assert all(getattr(caps, p.value) > 0 for p in ApiPool)


@pytest.mark.parametrize(
    "body",
    [
        "",
        "[caps]\nanthropic = 1\n",
        "[caps]\nanthropic = -1\nopenai = 1\ngoogle = 1\n",
        "x=",
    ],
)
def test_bad_caps_refuse(tmp_path: Path, body: str) -> None:
    path = tmp_path / "caps.toml"
    path.write_text(body)
    with pytest.raises(LedgerError) as exc:
        load_caps(path)
    assert exc.value.entry.code == ApiLedgerErrorCode.ERR_CAP_UNSET


def test_missing_caps_file_refuses(tmp_path: Path) -> None:
    with pytest.raises(LedgerError):
        load_caps(tmp_path / "nope.toml")


def test_provider_cost_settles_below_budget(tmp_path, caps_file, capsys) -> None:
    rc, out = run_cli(
        [
            "run",
            "--pool",
            "anthropic",
            "--budget-usd",
            "4",
            "--caps",
            str(caps_file),
            "--state-dir",
            str(tmp_path / "s"),
            "--",
            *child(tmp_path, "1.5"),
        ],
        capsys,
    )
    resp = ApiRunOutcome.model_validate(out)
    assert (
        rc == 0
        and resp.actual_usd == 1.5
        and resp.cost_source == ApiCostSource.PROVIDER
    )
    spend = Ledger(tmp_path / "s").spend(CAPS)[0]
    assert (spend.settled_usd, spend.reserved_usd, spend.open_runs) == (1.5, 0.0, 0)


@pytest.mark.parametrize("report", [None, "not-json", "-3"])
def test_missing_or_bad_report_charges_full_budget(
    tmp_path, caps_file, capsys, report
) -> None:
    cmd = child(tmp_path, None)
    if report is not None:
        cmd = [
            sys.executable,
            "-I",
            "-B",
            "-c",
            f"import os; open(os.environ['API_LEDGER_SETTLE_FILE'],'w').write({report!r})",
        ]
    _rc, out = run_cli(
        [
            "run",
            "--pool",
            "openai",
            "--budget-usd",
            "2",
            "--caps",
            str(caps_file),
            "--state-dir",
            str(tmp_path / "s"),
            "--",
            *cmd,
        ],
        capsys,
    )
    assert out["actual_usd"] == 2.0 and out["cost_source"] == "budget"


def test_cap_refuses_before_launch(tmp_path, caps_file, capsys) -> None:
    marker = tmp_path / "ran"
    rc, out = run_cli(
        [
            "run",
            "--pool",
            "openai",
            "--budget-usd",
            "6",
            "--caps",
            str(caps_file),
            "--state-dir",
            str(tmp_path / "s"),
            "--",
            "touch",
            str(marker),
        ],
        capsys,
    )
    assert rc == 3 and out["errors"][0]["code"] == "ERR_CAP_EXCEEDED"
    assert not marker.exists()


def test_zero_cap_pool_is_off(tmp_path, caps_file, capsys) -> None:
    rc, out = run_cli(
        [
            "run",
            "--pool",
            "google",
            "--budget-usd",
            "0.5",
            "--caps",
            str(caps_file),
            "--state-dir",
            str(tmp_path / "s"),
            "--",
            "true",
        ],
        capsys,
    )
    assert rc == 3 and out["errors"][0]["code"] == "ERR_CAP_UNSET"


def test_concurrent_reservations_never_pass_the_cap(tmp_path) -> None:
    led = Ledger(tmp_path / "s")

    def attempt(_: int) -> bool:
        try:
            led.reserve(ApiPool.ANTHROPIC, 1.0, CAPS)
            return True
        except LedgerError as exc:
            assert exc.entry.code == ApiLedgerErrorCode.ERR_CAP_EXCEEDED
            return False

    with ThreadPoolExecutor(max_workers=16) as pool:
        admitted = sum(pool.map(attempt, range(40)))
    assert admitted == 10
    assert Ledger(tmp_path / "s").spend(CAPS)[0].reserved_usd == 10.0


def test_concurrent_processes_never_pass_the_cap(tmp_path, caps_file) -> None:
    """Separate processes share only the lock file, as real launches do."""
    state = tmp_path / "s"
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); from api_ledger.cli import main; "
        "raise SystemExit(main(sys.argv[2:]))"
    )
    lib = str(ROOT / "unix/home/.config/mise/lib")
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                code,
                lib,
                "run",
                "--pool",
                "openai",
                "--budget-usd",
                "1",
                "--caps",
                str(caps_file),
                "--state-dir",
                str(state),
                "--",
                "true",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(12)
    ]
    rcs = [p.wait(timeout=60) for p in procs]
    assert rcs.count(0) == 5 and rcs.count(3) == 7
    assert Ledger(state).spend(CAPS)[1].settled_usd == 5.0


def test_dead_run_keeps_full_reservation(tmp_path) -> None:
    led = Ledger(tmp_path / "s")
    led.reserve(
        ApiPool.OPENAI, 3.0, CAPS
    )  # never settles, as if its wrapper was killed
    with pytest.raises(LedgerError) as exc:
        led.reserve(ApiPool.OPENAI, 2.5, CAPS)
    assert exc.value.entry.code == ApiLedgerErrorCode.ERR_CAP_EXCEEDED


@pytest.mark.parametrize("garbage", ["{not json}\n", '{"kind": "reserve"}\n'])
def test_corrupt_ledger_refuses(tmp_path, garbage) -> None:
    led = Ledger(tmp_path / "s")
    led.reserve(ApiPool.OPENAI, 1.0, CAPS)
    with led.path(ApiPool.OPENAI).open("a") as f:
        f.write(garbage)
    with pytest.raises(LedgerError) as exc:
        led.reserve(ApiPool.OPENAI, 1.0, CAPS)
    assert exc.value.entry.code == ApiLedgerErrorCode.ERR_LEDGER_CORRUPT


def test_held_lock_refuses(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(ledger, "LOCK_TIMEOUT_SEC", 0.2)
    led = Ledger(tmp_path / "s")
    led._ensure_dir()
    script = f"import filelock,time; l=filelock.FileLock({str(led.dir / 'ledger.lock')!r}); l.acquire(); print('held', flush=True); time.sleep(5)"
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "held"
        with pytest.raises(LedgerError) as exc:
            led.reserve(ApiPool.OPENAI, 1.0, CAPS)
        assert exc.value.entry.code == ApiLedgerErrorCode.ERR_LEDGER_LOCKED
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_settle_counts_in_reservation_month(tmp_path, monkeypatch) -> None:
    led = Ledger(tmp_path / "s")
    monkeypatch.setattr(ledger, "current_month", lambda now=None: "2026-11")
    run_id = led.reserve(ApiPool.OPENAI, 2.0, CAPS)
    monkeypatch.setattr(ledger, "current_month", lambda now=None: "2026-12")
    led.settle(ApiPool.OPENAI, run_id, 1.0, ApiCostSource.PROVIDER, 0)
    assert led.state(ApiPool.OPENAI, "2026-11").settled_usd == 1.0
    assert led.state(ApiPool.OPENAI, "2026-12").settled_usd == 0.0


def test_stop_kills_live_run_refuses_new_and_clear_restores(
    tmp_path, caps_file, capsys, spawned
) -> None:
    state = tmp_path / "s"
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); from api_ledger.cli import main; "
        "raise SystemExit(main(sys.argv[2:]))"
    )
    lib = str(ROOT / "unix/home/.config/mise/lib")
    wrapper = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            code,
            lib,
            "run",
            "--pool",
            "anthropic",
            "--budget-usd",
            "3",
            "--caps",
            str(caps_file),
            "--state-dir",
            str(state),
            "--json",
            "--",
            *child(tmp_path, None, sleep=120),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    spawned.append(wrapper)
    led = Ledger(state)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not any(r.pid for r in led.open_runs()):
        time.sleep(0.1)
    runs = led.open_runs()
    assert len(runs) == 1 and runs[0].pid

    rc, out = run_cli(
        [
            "stop",
            "--caps",
            str(caps_file),
            "--state-dir",
            str(state),
            "--grace-sec",
            "3",
        ],
        capsys,
    )
    resp = ApiSpendResponse.model_validate(out)
    assert resp.stopped and [s.signal.value for s in resp.signalled] == ["SIGTERM"]
    outcome = json.loads(wrapper.communicate(timeout=20)[0].strip().splitlines()[-1])
    assert outcome["exit_code"] == -signal.SIGTERM and outcome["actual_usd"] == 3.0

    rc, out = run_cli(
        [
            "run",
            "--pool",
            "anthropic",
            "--budget-usd",
            "1",
            "--caps",
            str(caps_file),
            "--state-dir",
            str(state),
            "--",
            "true",
        ],
        capsys,
    )
    assert rc == 3 and out["errors"][0]["code"] == "ERR_STOPPED"
    rc, _ = run_cli(
        ["stop", "--clear", "--caps", str(caps_file), "--state-dir", str(state)], capsys
    )
    rc, out = run_cli(
        [
            "run",
            "--pool",
            "anthropic",
            "--budget-usd",
            "1",
            "--caps",
            str(caps_file),
            "--state-dir",
            str(state),
            "--",
            "true",
        ],
        capsys,
    )
    assert rc == 0 and out["cost_source"] == "budget"


def test_stop_never_signals_a_reused_pid(tmp_path) -> None:
    led = Ledger(tmp_path / "s")
    run_id = led.reserve(ApiPool.OPENAI, 1.0, CAPS)
    led.record_start(ApiPool.OPENAI, run_id, os.getpid())
    # Pretend the recorded process started at another time: the live pid now belongs to someone else.
    with led.path(ApiPool.OPENAI).open("a") as f:
        entry = json.loads(led.path(ApiPool.OPENAI).read_text().splitlines()[-1])
        entry["pid_create_time"] = entry["pid_create_time"] - 1000
        f.write(json.dumps(entry) + "\n")
    assert ledger.stop_runs(led, grace_sec=0.1) == []  # the test process is still alive


def test_doctor_mode_always_passes_and_warns(tmp_path, caps_file, capsys) -> None:
    led = Ledger(tmp_path / "s")
    led.reserve(ApiPool.ANTHROPIC, 9.0, CAPS)
    led.set_stop(True)
    rc = cli.main(
        [
            "spend",
            "--doctor",
            "--caps",
            str(caps_file),
            "--state-dir",
            str(tmp_path / "s"),
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert (
        "WARNING api-spend: api:stop is in effect" in out
        and "anthropic at $9.00 of $10.00" in out
    )


def test_api_review_reports_cost_to_settle_file(tmp_path, monkeypatch) -> None:
    from api_runner import cli as review_cli
    from dotfiles_py.generated.api_runner_schema import (
        ApiRunnerModel,
        ApiRunnerResponse,
        ApiRunnerUsage,
    )

    target = tmp_path / "settle.json"
    monkeypatch.setenv("API_LEDGER_SETTLE_FILE", str(target))
    resp = ApiRunnerResponse(
        mode="review",
        model=ApiRunnerModel.SONNET,
        cwd="/",
        dry_run=False,
        argv=[],
        usage=ApiRunnerUsage(total_cost_usd=0.42, num_turns=1, duration_ms=1),
        timestamp="20261129T000000.000000000+0000",
        timestamp_unix_ns=1,
        errors=[],
        returns=[],
    )
    review_cli.report_cost(resp, None)
    assert ledger.read_settle_report(target) == 0.42


def test_api_review_reports_the_cost_of_an_unfinished_reply(
    tmp_path, monkeypatch
) -> None:
    """A refused run is an error but was billed; the ledger must see a cost above the budget."""
    from api_runner import cli as review_cli
    from api_runner import runner
    from dotfiles_py.generated.api_runner_schema import (
        ApiRunnerModel,
        ApiRunnerResponse,
    )

    target = tmp_path / "settle.json"
    monkeypatch.setenv("API_LEDGER_SETTLE_FILE", str(target))
    usage, _, error = runner.parse_result(
        {"subtype": "success", "stop_reason": "refusal", "total_cost_usd": 2.4}
    )
    assert error is not None
    resp = ApiRunnerResponse(
        mode="review",
        model=ApiRunnerModel.SONNET,
        cwd="/",
        dry_run=False,
        argv=[],
        usage=usage,
        timestamp="20261129T000000.000000000+0000",
        timestamp_unix_ns=1,
        errors=[error],
        returns=[],
    )
    review_cli.report_cost(resp, None)
    assert ledger.read_settle_report(target) == 2.4


def test_task_scripts_route_paid_runs_through_ledger() -> None:
    review = (ROOT / "tasks/api/review").read_text()
    code = (ROOT / "tasks/api/code").read_text()
    assert 'run --pool anthropic --budget-usd "${usage_max_budget_usd' in review
    assert 'run --pool openai --budget-usd "${usage_budget_usd' in code
    for text in (review, code):
        ledger_at = text.index('"${ledger_cli[@]}" run')
        assert (
            text.index("proxy run --", ledger_at) > ledger_at
        )  # fnox runs inside the ledger wrapper


# -- Stage 1 review regressions (F1-F9, integration M1-M3) ---------------------------------------

LIB = str(ROOT / "unix/home/.config/mise/lib")


def _run(tmp_path, caps_file, capsys, pool, budget, cmd):
    return run_cli(
        [
            "run",
            "--pool",
            pool,
            "--budget-usd",
            str(budget),
            "--caps",
            str(caps_file),
            "--state-dir",
            str(tmp_path / "s"),
            "--",
            *cmd,
        ],
        capsys,
    )


@pytest.mark.parametrize(
    "body", ['{"usd": Infinity}', '{"usd": NaN}', '{"usd": 1e999}']
)
def test_non_finite_report_charges_full_budget(
    tmp_path, caps_file, capsys, body
) -> None:
    cmd = [
        sys.executable,
        "-I",
        "-B",
        "-c",
        f"import os; open(os.environ['API_LEDGER_SETTLE_FILE'],'w').write({body!r})",
    ]
    rc, out = _run(tmp_path, caps_file, capsys, "openai", 2, cmd)
    assert rc == 0 and out["actual_usd"] == 2.0 and out["cost_source"] == "budget"
    assert Ledger(tmp_path / "s").spend(CAPS)[1].settled_usd == 2.0


def test_settle_rejects_non_finite_and_null_settle_is_corrupt(tmp_path) -> None:
    led = Ledger(tmp_path / "s")
    run_id = led.reserve(ApiPool.OPENAI, 1.0, CAPS)
    with pytest.raises(LedgerError):
        led.settle(ApiPool.OPENAI, run_id, float("inf"), ApiCostSource.PROVIDER, 0)
    with led.path(ApiPool.OPENAI).open("a") as f:
        f.write(
            json.dumps(
                {
                    "kind": "settle",
                    "run_id": run_id,
                    "pool": "openai",
                    "month": "2026-11",
                    "timestamp": "20261129T000000.000000000+0000",
                    "timestamp_unix_ns": 1,
                }
            )
            + "\n"
        )
    with pytest.raises(LedgerError) as exc:
        led.spend(CAPS)
    assert exc.value.entry.code == ApiLedgerErrorCode.ERR_LEDGER_CORRUPT


def test_crashed_child_report_is_ignored(tmp_path, caps_file, capsys) -> None:
    cmd = [
        sys.executable,
        "-I",
        "-B",
        "-c",
        "import os, sys; open(os.environ['API_LEDGER_SETTLE_FILE'],'w').write('{\"usd\": 0.01}'); sys.exit(1)",
    ]
    rc, out = _run(tmp_path, caps_file, capsys, "openai", 2, cmd)
    assert rc == 1 and out["actual_usd"] == 2.0 and out["cost_source"] == "budget"


def test_symlinked_report_is_ignored(tmp_path, caps_file, capsys) -> None:
    decoy = tmp_path / "decoy.json"
    decoy.write_text('{"usd": 0.01}')
    cmd = [
        sys.executable,
        "-I",
        "-B",
        "-c",
        f"import os; os.symlink({str(decoy)!r}, os.environ['API_LEDGER_SETTLE_FILE'])",
    ]
    _rc, out = _run(tmp_path, caps_file, capsys, "openai", 2, cmd)
    assert out["actual_usd"] == 2.0 and out["cost_source"] == "budget"


@pytest.mark.parametrize("kind", ["reserve", "settle"])
def test_duplicate_reserve_or_settle_is_corrupt(tmp_path, kind) -> None:
    led = Ledger(tmp_path / "s")
    run_id = led.reserve(ApiPool.OPENAI, 1.0, CAPS)
    led.settle(ApiPool.OPENAI, run_id, 0.5, ApiCostSource.PROVIDER, 0)
    lines = led.path(ApiPool.OPENAI).read_text().splitlines()
    dup = lines[0] if kind == "reserve" else lines[-1]
    with led.path(ApiPool.OPENAI).open("a") as f:
        f.write(dup + "\n")
    with pytest.raises(LedgerError) as exc:
        led.reserve(ApiPool.OPENAI, 1.0, CAPS)
    assert exc.value.entry.code == ApiLedgerErrorCode.ERR_LEDGER_CORRUPT


def test_stop_set_before_start_kills_the_child(tmp_path, monkeypatch) -> None:
    """api:stop landing between Popen and START (the race window) still stops the child."""
    led = Ledger(tmp_path / "s")
    run_id = led.reserve(ApiPool.OPENAI, 1.0, CAPS)
    led.set_stop(True)
    assert led.record_start(ApiPool.OPENAI, run_id, os.getpid()) is True


def test_wrapper_kills_child_when_stop_lands_before_start(
    tmp_path, caps_file, capsys, monkeypatch
) -> None:
    real = Ledger.record_start

    def stop_then_record(self, pool, run_id, pid):
        self.set_stop(True)  # api:stop arrives after Popen, before START is durable
        return real(self, pool, run_id, pid)

    monkeypatch.setattr(Ledger, "record_start", stop_then_record)
    t0 = time.monotonic()
    _rc, out = _run(
        tmp_path, caps_file, capsys, "openai", 1, child(tmp_path, None, sleep=60)
    )
    assert time.monotonic() - t0 < 20
    assert out["exit_code"] == -signal.SIGTERM and out["actual_usd"] == 1.0


def test_leftover_group_members_are_killed(tmp_path, caps_file, capsys) -> None:
    pidfile = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n"
    )
    _rc, _out = _run(
        tmp_path,
        caps_file,
        capsys,
        "openai",
        1,
        [sys.executable, "-I", "-B", "-c", script],
    )
    gpid = int(pidfile.read_text())
    deadline = time.monotonic() + 10
    import psutil

    while time.monotonic() < deadline:
        try:
            if psutil.Process(gpid).status() == psutil.STATUS_ZOMBIE:
                break
        except psutil.NoSuchProcess:
            break
        time.sleep(0.1)
    else:
        os.kill(gpid, signal.SIGKILL)
        pytest.fail("grandchild survived the wrapper")


def test_stop_still_kills_with_a_corrupt_ledger_line(
    tmp_path, caps_file, capsys, spawned
) -> None:
    state = tmp_path / "s"
    wrapper = subprocess.Popen(
        wrapper_argv(
            LIB,
            "run",
            "--pool",
            "anthropic",
            "--budget-usd",
            "1",
            "--caps",
            str(caps_file),
            "--state-dir",
            str(state),
            "--json",
            "--",
            *child(tmp_path, None, sleep=60),
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    spawned.append(wrapper)
    led = Ledger(state)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not any(r.pid for r in led.open_runs()):
        time.sleep(0.1)
    with led.path(ApiPool.ANTHROPIC).open("a") as f:
        f.write("{torn line\n")
    signalled = ledger.stop_runs(led, grace_sec=3)
    assert [s.signal.value for s in signalled][:1] == ["SIGTERM"]
    wrapper.communicate(timeout=20)


@pytest.mark.parametrize(
    ("cost", "errors", "dry_run"),
    [(0.0, False, False), (0.42, True, False), (0.42, False, True)],
)
def test_api_review_skips_untrustworthy_cost_reports(
    tmp_path, monkeypatch, cost, errors, dry_run
) -> None:
    from api_runner import cli as review_cli
    from dotfiles_py.generated.api_runner_schema import (
        ApiRunnerErrorCode,
        ApiRunnerErrorEntry,
        ApiRunnerModel,
        ApiRunnerResponse,
        ApiRunnerUsage,
    )

    target = tmp_path / "settle.json"
    monkeypatch.setenv("API_LEDGER_SETTLE_FILE", str(target))
    resp = ApiRunnerResponse(
        mode="review",
        model=ApiRunnerModel.SONNET,
        cwd="/",
        dry_run=dry_run,
        argv=[],
        usage=ApiRunnerUsage(total_cost_usd=cost, num_turns=1, duration_ms=1),
        timestamp="20261129T000000.000000000+0000",
        timestamp_unix_ns=1,
        errors=[ApiRunnerErrorEntry(code=ApiRunnerErrorCode.ERR_MODEL_ERROR)]
        if errors
        else [],
        returns=[],
    )
    review_cli.report_cost(resp, None)
    assert not target.exists()


def test_api_review_cost_write_failure_does_not_crash(tmp_path, monkeypatch) -> None:
    from api_runner import cli as review_cli
    from dotfiles_py.generated.api_runner_schema import (
        ApiRunnerModel,
        ApiRunnerResponse,
        ApiRunnerUsage,
    )

    monkeypatch.setenv(
        "API_LEDGER_SETTLE_FILE", str(tmp_path / "missing-dir" / "settle.json")
    )
    resp = ApiRunnerResponse(
        mode="review",
        model=ApiRunnerModel.SONNET,
        cwd="/",
        dry_run=False,
        argv=[],
        usage=ApiRunnerUsage(total_cost_usd=0.42, num_turns=1, duration_ms=1),
        timestamp="20261129T000000.000000000+0000",
        timestamp_unix_ns=1,
        errors=[],
        returns=[],
    )
    review_cli.report_cost(resp, None)


def test_signal_exit_maps_to_shell_convention(tmp_path, caps_file, capsys) -> None:
    _rc, out = _run(
        tmp_path,
        caps_file,
        capsys,
        "openai",
        1,
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            "import os, signal; os.kill(os.getpid(), signal.SIGTERM)",
        ],
    )
    assert out["exit_code"] == -signal.SIGTERM
    assert (
        cli.main(
            [
                "run",
                "--pool",
                "openai",
                "--budget-usd",
                "1",
                "--caps",
                str(caps_file),
                "--state-dir",
                str(tmp_path / "s"),
                "--",
                sys.executable,
                "-I",
                "-c",
                "import os, signal; os.kill(os.getpid(), signal.SIGTERM)",
            ]
        )
        == 128 + signal.SIGTERM
    )


def test_self_stop_escalates_to_sigkill_when_child_ignores_sigterm(
    tmp_path, caps_file, capsys, monkeypatch
) -> None:
    """Recheck N1: after a stop race the wrapper must not wait forever on a child that ignores SIGTERM."""
    real = Ledger.record_start
    ready = tmp_path / "ignoring-sigterm"

    def stop_then_record(self, pool, run_id, pid):
        # Wait until the child really ignores SIGTERM, so the test exercises the escalation.
        deadline = time.monotonic() + 15
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.set_stop(True)
        return real(self, pool, run_id, pid)

    monkeypatch.setattr(Ledger, "record_start", stop_then_record)
    monkeypatch.setattr(cli, "SELF_STOP_GRACE_SEC", 0.5)
    stubborn = [
        sys.executable,
        "-I",
        "-B",
        "-c",
        "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "open(sys.argv[1], 'w').close(); time.sleep(60)",
        str(ready),
    ]
    t0 = time.monotonic()
    _rc, out = _run(tmp_path, caps_file, capsys, "openai", 1, stubborn)
    assert time.monotonic() - t0 < 20
    assert out["exit_code"] == -signal.SIGKILL and out["actual_usd"] == 1.0


# -- cap groups (D10 item 3 pilot sub-cap) ---------------------------------------------------------

from api_ledger.ledger import load_groups  # noqa: E402
from dotfiles_py.generated.api_ledger_schema import ApiGroupCap  # noqa: E402

GROUPS = {"pilot": ApiGroupCap(pool=ApiPool.OPENAI, cap_usd=2.0)}


def test_group_cap_refuses_before_the_pool_cap(tmp_path) -> None:
    led = Ledger(tmp_path / "s")
    led.reserve(ApiPool.OPENAI, 1.5, CAPS, group="pilot", groups=GROUPS)
    with pytest.raises(LedgerError) as exc:
        led.reserve(ApiPool.OPENAI, 1.0, CAPS, group="pilot", groups=GROUPS)
    assert exc.value.entry.code == ApiLedgerErrorCode.ERR_CAP_EXCEEDED
    assert "group cap" in str(exc.value)
    # Outside the group only the pool cap ($5) applies.
    led.reserve(ApiPool.OPENAI, 3.0, CAPS)


def test_pool_cap_still_binds_a_group_run(tmp_path) -> None:
    led = Ledger(tmp_path / "s")
    led.reserve(ApiPool.OPENAI, 4.5, CAPS)
    with pytest.raises(LedgerError) as exc:
        led.reserve(ApiPool.OPENAI, 1.0, CAPS, group="pilot", groups=GROUPS)
    assert "would pass the $5.00 cap" in str(exc.value)


@pytest.mark.parametrize(
    ("group", "groups"),
    [
        ("nope", GROUPS),
        ("pilot", {"pilot": ApiGroupCap(pool=ApiPool.ANTHROPIC, cap_usd=2.0)}),
        ("pilot", {"pilot": ApiGroupCap(pool=ApiPool.OPENAI, cap_usd=0.0)}),
        ("pilot", None),
    ],
)
def test_unknown_foreign_or_zero_group_refuses(tmp_path, group, groups) -> None:
    with pytest.raises(LedgerError) as exc:
        Ledger(tmp_path / "s").reserve(
            ApiPool.OPENAI, 0.5, CAPS, group=group, groups=groups
        )
    assert exc.value.entry.code == ApiLedgerErrorCode.ERR_CAP_UNSET


def test_group_settles_at_actual_and_spend_reports_it(tmp_path) -> None:
    led = Ledger(tmp_path / "s")
    run_id = led.reserve(ApiPool.OPENAI, 1.0, CAPS, group="pilot", groups=GROUPS)
    led.settle(ApiPool.OPENAI, run_id, 0.25, ApiCostSource.PROVIDER, 0)
    open_id = led.reserve(ApiPool.OPENAI, 1.0, CAPS, group="pilot", groups=GROUPS)
    (g,) = led.group_spend(GROUPS)
    assert (g.settled_usd, g.reserved_usd, g.open_runs, g.remaining_usd) == (
        0.25,
        1.0,
        1,
        0.75,
    )
    assert open_id in led.state(ApiPool.OPENAI).open_runs


def test_concurrent_group_reservations_never_pass_the_group_cap(tmp_path) -> None:
    led = Ledger(tmp_path / "s")

    def one(_: int) -> bool:
        try:
            led.reserve(ApiPool.OPENAI, 0.5, CAPS, group="pilot", groups=GROUPS)
            return True
        except LedgerError:
            return False

    with ThreadPoolExecutor(max_workers=16) as pool:
        admitted = sum(pool.map(one, range(16)))
    assert admitted == 4
    (g,) = led.group_spend(GROUPS)
    assert g.reserved_usd == 2.0


@pytest.mark.parametrize(
    "body",
    [
        '[groups.Bad]\npool = "openai"\ncap_usd = 1\n',
        '[groups.pilot]\npool = "openai"\n',
        '[groups.pilot]\npool = "nowhere"\ncap_usd = 1\n',
        "groups = 3\n",
    ],
)
def test_malformed_groups_refuse(tmp_path, body) -> None:
    path = tmp_path / "caps.toml"
    # Top-level keys must come before the first table, so the body leads.
    path.write_text(body + "[caps]\nanthropic = 1.0\nopenai = 1.0\ngoogle = 1.0\n")
    with pytest.raises(LedgerError) as exc:
        load_groups(path)
    assert exc.value.entry.code == ApiLedgerErrorCode.ERR_CAP_UNSET


def test_cli_run_group_refuses_at_the_group_cap_and_spend_reports_it(
    tmp_path, capsys
) -> None:
    caps = tmp_path / "caps.toml"
    caps.write_text(
        "[caps]\nanthropic = 1.0\nopenai = 5.0\ngoogle = 1.0\n"
        '[groups.pilot]\npool = "openai"\ncap_usd = 1.5\n'
    )
    state = str(tmp_path / "s")
    base = ["run", "--pool", "openai", "--budget-usd", "1", "--caps", str(caps)]
    base += ["--state-dir", state, "--group", "pilot"]
    rc, out = run_cli([*base, "--", "true"], capsys)
    assert rc == 0, out
    rc, out = run_cli([*base, "--", "true"], capsys)
    assert rc != 0 and out["errors"][0]["code"] == "ERR_CAP_EXCEEDED"
    rc, out = run_cli(["spend", "--caps", str(caps), "--state-dir", state], capsys)
    assert rc == 0
    assert out["groups"][0]["group"] == "pilot"
    assert out["groups"][0]["settled_usd"] == 1.0


def test_group_settle_counts_in_reservation_month(tmp_path, monkeypatch) -> None:
    led = Ledger(tmp_path / "s")
    monkeypatch.setattr(ledger, "current_month", lambda now=None: "2026-11")
    run_id = led.reserve(ApiPool.OPENAI, 1.0, CAPS, group="pilot", groups=GROUPS)
    monkeypatch.setattr(ledger, "current_month", lambda now=None: "2026-12")
    led.settle(ApiPool.OPENAI, run_id, 0.5, ApiCostSource.PROVIDER, 0)
    assert led.state(ApiPool.OPENAI, "2026-11").group_settled_usd == {"pilot": 0.5}
    assert led.state(ApiPool.OPENAI, "2026-12").group_settled_usd == {}


def test_ledger_lines_without_group_still_fold(tmp_path) -> None:
    led = Ledger(tmp_path / "s")
    run_id = led.reserve(ApiPool.OPENAI, 1.0, CAPS)
    path = led.path(ApiPool.OPENAI)
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    for line in lines:
        line.pop("group", None)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    st = led.state(ApiPool.OPENAI)
    assert st.open_runs[run_id].group is None
    assert led.group_spend(GROUPS)[0].reserved_usd == 0.0


def test_infinite_group_cap_is_refused(tmp_path) -> None:
    path = tmp_path / "caps.toml"
    path.write_text('[groups.pilot]\npool = "openai"\ncap_usd = inf\n')
    with pytest.raises(LedgerError):
        load_groups(path)


@pytest.mark.parametrize("group", ["", "   "])
def test_cli_run_refuses_an_empty_group_instead_of_running_ungrouped(
    tmp_path, caps_file, capsys, group
) -> None:
    state = tmp_path / "s"
    args = ["run", "--pool", "openai", "--budget-usd", "0.1", "--caps", str(caps_file)]
    rc, out = run_cli(
        [*args, "--state-dir", str(state), "--group", group, "--", "true"], capsys
    )
    assert rc == 2
    assert out["errors"][0]["code"] == "ERR_INVALID_INPUT"
    assert not (state / "openai.jsonl").exists()


@pytest.mark.parametrize(("group", "rc"), [(None, 0), ("", 2)])
def test_run_task_forwards_an_explicitly_empty_group(tmp_path, group, rc) -> None:
    # Through the real mise file task: an omitted --group runs ungrouped, an empty one is refused.
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "HERDR_USAGE_CONSOLE_CACHE": os.environ["HERDR_USAGE_CONSOLE_CACHE"],
        "usage_pool": "openai",
        "usage_budget_usd": "0.1",
        "usage_cmd": "true",
    }
    if group is not None:
        env["usage_group"] = group
    proc = subprocess.run(
        ["bash", str(ROOT / "tasks/api/run")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == rc, proc.stderr
    if rc:
        assert "--group is empty" in proc.stderr


def test_settle_above_reservation_is_recorded_and_flagged(
    tmp_path, caps_file, capsys
) -> None:
    """A provider cost above the reserved budget is recorded truthfully and warned about (never clamped)."""
    rc = cli.main(
        [
            "run",
            "--pool",
            "openai",
            "--budget-usd",
            "0.5",
            "--caps",
            str(caps_file),
            "--state-dir",
            str(tmp_path / "s"),
            "--",
            *child(tmp_path, "0.61"),
        ]
    )
    err = capsys.readouterr().err
    assert rc == 0
    assert "over its $0.5000 reservation by $0.1100" in err
    spend = Ledger(tmp_path / "s").spend(CAPS)
    openai = next(p for p in spend if p.pool == ApiPool.OPENAI)
    assert (openai.settled_usd, openai.reserved_usd) == (0.61, 0.0)


@pytest.mark.parametrize(
    ("budget", "cost"), [("0.5", "0.5"), ("0.3", "0.30000000000000004")]
)
def test_settle_within_reservation_has_no_overrun_warning(
    tmp_path, caps_file, capsys, budget, cost
) -> None:
    rc = cli.main(
        [
            "run",
            "--pool",
            "openai",
            "--budget-usd",
            budget,
            "--caps",
            str(caps_file),
            "--state-dir",
            str(tmp_path / "s"),
            "--",
            *child(tmp_path, cost),
        ]
    )
    assert rc == 0
    assert "reservation by" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("ending", "rc_want"),
    [("sys.exit(1)", 1), ("os.kill(os.getpid(), signal.SIGTERM)", 128 + 15)],
)
def test_failed_child_report_above_budget_raises_the_charge(
    tmp_path, caps_file, capsys, ending, rc_want
) -> None:
    """A failed or killed run's report may raise the charge above its budget (never lower it)."""
    rc = cli.main(
        [
            "run",
            "--pool",
            "openai",
            "--budget-usd",
            "2",
            "--caps",
            str(caps_file),
            "--state-dir",
            str(tmp_path / "s"),
            "--",
            sys.executable,
            "-I",
            "-B",
            "-c",
            "import os, signal, sys; "
            "open(os.environ['API_LEDGER_SETTLE_FILE'],'w').write('{\"usd\": 2.3}'); "
            + ending,
        ]
    )
    err = capsys.readouterr().err
    assert rc == rc_want
    assert "settled $2.3000 (provider)" in err
    assert "over its $2.0000 reservation by $0.3000" in err


@pytest.mark.parametrize("also_failed", [False, True])
def test_api_review_reports_cost_when_claude_stops_at_its_budget(
    tmp_path, monkeypatch, also_failed
) -> None:
    """claude bills the turn that crosses --max-budget-usd, so that cost must still reach the ledger."""
    from api_runner import cli as review_cli
    from dotfiles_py.generated.api_runner_schema import (
        ApiRunnerErrorCode,
        ApiRunnerErrorEntry,
        ApiRunnerModel,
        ApiRunnerResponse,
        ApiRunnerUsage,
    )

    target = tmp_path / "settle.json"
    monkeypatch.setenv("API_LEDGER_SETTLE_FILE", str(target))
    resp = ApiRunnerResponse(
        mode="review",
        model=ApiRunnerModel.SONNET,
        cwd="/",
        dry_run=False,
        argv=[],
        usage=ApiRunnerUsage(total_cost_usd=2.3, num_turns=3, duration_ms=1),
        timestamp="20261129T000000.000000000+0000",
        timestamp_unix_ns=1,
        errors=[
            ApiRunnerErrorEntry(
                code=ApiRunnerErrorCode.ERR_BUDGET_EXCEEDED,
                message="error_max_budget_usd",
            ),
            *(
                [ApiRunnerErrorEntry(code=ApiRunnerErrorCode.ERR_MODEL_ERROR)]
                if also_failed
                else []
            ),
        ],
        returns=[],
    )
    review_cli.report_cost(resp, None)
    assert ledger.read_settle_report(target) == 2.3
