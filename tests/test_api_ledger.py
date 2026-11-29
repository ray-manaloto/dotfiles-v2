"""Offline tests for the per-pool API-credit ledger (issue #139). Stub children spend nothing."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from api_ledger import cli, ledger
from api_ledger.ledger import Ledger, LedgerError, load_caps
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
    import filelock

    monkeypatch.setattr(ledger, "LOCK_TIMEOUT_SEC", 0.2)
    led = Ledger(tmp_path / "s")
    led._ensure_dir()
    holder = filelock.FileLock(str(led.dir / "ledger.lock"))
    script = f"import filelock,time; l=filelock.FileLock({str(led.dir / 'ledger.lock')!r}); l.acquire(); print('held', flush=True); time.sleep(5)"
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", script],
        stdout=subprocess.PIPE,
        text=True,
        env={"PYTHONPATH": os.pathsep.join(sys.path)},
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "held"
        with pytest.raises(LedgerError) as exc:
            led.reserve(ApiPool.OPENAI, 1.0, CAPS)
        assert exc.value.entry.code == ApiLedgerErrorCode.ERR_LEDGER_LOCKED
    finally:
        proc.kill()
        del holder


def test_settle_counts_in_reservation_month(tmp_path, monkeypatch) -> None:
    led = Ledger(tmp_path / "s")
    monkeypatch.setattr(ledger, "current_month", lambda now=None: "2026-11")
    run_id = led.reserve(ApiPool.OPENAI, 2.0, CAPS)
    monkeypatch.setattr(ledger, "current_month", lambda now=None: "2026-12")
    led.settle(ApiPool.OPENAI, run_id, 1.0, ApiCostSource.PROVIDER, 0)
    assert led.state(ApiPool.OPENAI, "2026-11").settled_usd == 1.0
    assert led.state(ApiPool.OPENAI, "2026-12").settled_usd == 0.0


def test_stop_kills_live_run_refuses_new_and_clear_restores(
    tmp_path, caps_file, capsys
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
    review_cli._report_cost(resp, None)
    assert ledger.read_settle_report(target) == 0.42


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
