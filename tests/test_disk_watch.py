"""Mac host disk watch (monit:alert, disk:log, disk:snapshot, disk:check) and its monitrc declaration."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from disk_watch import check, cli, watch
from dotfiles_py.generated.disk_watch_schema import (
    DiskCheckLevel,
    DiskCheckName,
    DiskSample,
    MonitAlert,
)
from dotfiles_py.generated.fleet_registry_schema import FleetHost
from fleet import core
from mise_config_files import global_config

ROOT = Path(__file__).resolve().parents[1]
MISE = ROOT / "unix/home/.config/mise"
GIB = 1 << 30


@pytest.fixture
def macos_cfg() -> dict:
    return tomllib.loads((MISE / "config.macos.toml").read_text())


def monitrc(cfg: dict) -> str:
    return cfg["bootstrap"]["files"]["~/.config/monit/monitrc"]["content"]


# ------------------------------------------------------------------ declaration


def test_monitrc_thresholds_match_the_fleet_registry(macos_cfg) -> None:
    r = core.load_registry().retention
    rc = monitrc(macos_cfg)
    usage = {int(n) for n in re.findall(r"if space usage >= (\d+) %", rc)}
    assert usage == {r.disk_warn_percent, r.disk_fail_percent}
    # The absolute floors of the sunset monitrc stay.
    assert {int(n) for n in re.findall(r"if space free < (\d+) GB", rc)} == {150, 100}
    assert "check filesystem data with path /System/Volumes/Data" in rc
    assert (
        'check program disk-log with path "{{ env.HOME }}/.config/mise/tasks/disk/log"'
        in rc
    )
    # A timeout kill (status 9) is a probe-slow warning, never a disk alert.
    assert re.search(
        r"if status == 1 then exec \"[^\"]*monit:alert\"", rc
    ) and re.search(r"if status > 1 then exec \"[^\"]*monit:probe-slow\"", rc)
    assert "if status != 0" not in rc
    # Every exec runs a task that exists in the global task dir.
    # Every exec skips tool installs, so a missing tool never blocks an alert on a full disk.
    assert not re.search(r"mise run (?!--skip-tools )", rc)
    for task in set(re.findall(r"mise run --skip-tools ([a-z:-]+)", rc)):
        group, name = task.split(":")
        assert (MISE / "tasks" / group / name).is_file(), task
    # The sunset checks whose tasks were never ported must not come back (they would alert forever).
    assert "nightly" not in rc and "spotlight" not in rc


def test_monitrc_is_a_managed_0600_file_and_monit_is_declared(macos_cfg) -> None:
    files = macos_cfg["bootstrap"]["files"]["~/.config/monit/monitrc"]
    assert files["mode"] == "0600" and files["template"] is True
    assert macos_cfg["bootstrap"]["packages"]["brew:monit"]
    agent = macos_cfg["bootstrap"]["macos"]["launchd"]["agents"]["monit"]
    script = agent["args"][-1]
    assert "vm-env.sh" in script and "exit 0" in script
    assert 'monit -I -c "$HOME/.config/monit/monitrc"' in script
    assert agent["keep_alive_on_failure"] is True


def test_disk_tasks_are_executable() -> None:
    for task in (
        "disk/log",
        "disk/snapshot",
        "disk/check",
        "monit/alert",
        "monit/probe-slow",
    ):
        mode = (MISE / "tasks" / task).stat().st_mode
        assert mode & stat.S_IXUSR, task


def test_global_doctor_runs_disk_check() -> None:
    cfg = global_config(MISE)
    entry = cfg["doctor"]["checks"]["disk-host"]
    assert (
        entry["os"] == "macos"
        and "mise -C ~ run --skip-tools disk:check" in entry["run"]
    )


# ------------------------------------------------------------------ monit:alert


def fake_osascript(tmp_path: Path, rc: int = 0) -> Path:
    exe = tmp_path / "osascript"
    log = tmp_path / "osa.log"
    exe.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{log}"\nexit {rc}\n')
    exe.chmod(0o755)
    return exe


def test_alert_notifies_with_argv_and_records(tmp_path: Path) -> None:
    exe = fake_osascript(tmp_path)
    env = {
        "MONIT_SERVICE": "data",
        "MONIT_EVENT": "Resource limit matched",
        "MONIT_DESCRIPTION": "space usage 96% matches resource limit [space usage >= 95%]; $(rm -rf ~)",
    }
    record, failed = watch.alert(env, tmp_path / "state", str(exe))
    assert failed == [] and record.notified
    args = (tmp_path / "osa.log").read_text().splitlines()
    # The text is argv after the fixed script, never part of the AppleScript.
    assert args[-2:] == ["data", env["MONIT_DESCRIPTION"]]
    saved = MonitAlert.model_validate_json(
        (tmp_path / "state/monit-alert.json").read_text()
    )
    assert saved.description == env["MONIT_DESCRIPTION"] and saved.service == "data"


def test_swap_alert_shows_current_swap_and_free_disk(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        watch.psutil, "swap_memory", lambda: SimpleNamespace(used=40 * GIB)
    )
    monkeypatch.setattr(watch, "disk_usage", lambda path: (515 * GIB, 75))
    env = {
        "MONIT_SERVICE": "system",
        "MONIT_EVENT": "Swap usage matched limit",
        "MONIT_DESCRIPTION": "swap usage of 40 GB matches resource limit",
    }
    record, failed = watch.alert(env, tmp_path, str(fake_osascript(tmp_path)))
    assert not failed and record.description == env["MONIT_DESCRIPTION"]
    title, body = (tmp_path / "osa.log").read_text().splitlines()[-2:]
    assert title == "Mac swap usage"
    assert "40.0 GB of swap in use" in body and "515 GB free on disk" in body


def test_swap_alert_survives_unavailable_metrics(tmp_path, monkeypatch) -> None:
    def unavailable(*args):
        raise OSError("unavailable")

    monkeypatch.setattr(watch.psutil, "swap_memory", unavailable)
    monkeypatch.setattr(watch, "disk_usage", unavailable)
    env = {
        "MONIT_EVENT": "Swap usage matched limit",
        "MONIT_DESCRIPTION": "swap above limit",
    }
    record, failed = watch.alert(env, tmp_path, str(fake_osascript(tmp_path)))
    assert not failed and record.notified
    assert "swap above limit" in (tmp_path / "osa.log").read_text()


def test_probe_slow_warns_once_per_quiet_window_and_is_not_a_disk_alert(
    tmp_path: Path,
    monkeypatch,
) -> None:
    exe = fake_osascript(tmp_path)
    env = {
        "MONIT_SERVICE": "disk-log",
        "MONIT_DESCRIPTION": 'status failed (9) -- {"free_bytes":0}',
    }
    state = tmp_path / "state"
    watch.sample(
        state,
        "/data",
        usage=lambda _: (515 * GIB, 75),
        counters=lambda: ({}, 0),
        snap=lambda: None,
        clock=lambda: 1,
    )
    (state / "samples.jsonl").replace(state / "samples.jsonl.1")
    (state / "samples.jsonl").write_text('{"torn')
    first, failed = watch.probe_slow(env, state, str(exe), load=120.0, cores=12)
    assert failed == [] and first.notified and first.occurrences == 1
    now = first.timestamp_unix_ns + 12_600 * 1_000_000_000 - 1
    monkeypatch.setattr(watch, "now_ns_pair", lambda: (first.timestamp, now))
    second, _ = watch.probe_slow(env, state, str(exe), load=118.0, cores=12)
    third, _ = watch.probe_slow(env, state, str(exe), load=118.0, cores=12)
    assert not second.notified and second.occurrences == 2 and third.occurrences == 3
    shown = (tmp_path / "osa.log").read_text().splitlines()
    assert shown.count("Mac overloaded") == 1
    assert shown[-1].startswith("Load average 120 on 12 cores. Disk check cut off.")
    assert "515 GB free at the last sample" in shown[-1]
    assert "{" not in shown[-1] and "status failed" not in shown[-1]
    saved = json.loads((state / "probe-slow.json").read_text())
    assert saved["description"] == env["MONIT_DESCRIPTION"]
    assert not (state / "monit-alert.json").exists()
    now += 1
    fourth, _ = watch.probe_slow(env, state, str(exe), load=118.0, cores=12)
    assert fourth.notified and fourth.occurrences == 1


def test_probe_slow_no_sample_keeps_raw_description_off_stdout_and_screen(
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv(
        "MONIT_DESCRIPTION", 'status failed (9) -- {"raw":"private sample"}'
    )
    shown = []
    monkeypatch.setattr(watch, "notify", lambda title, body, script: shown.append(body))
    assert cli.probe_slow_cmd() == 0
    assert "disk status is unknown" in shown[0]
    assert "{" not in shown[0]
    captured = capsys.readouterr()
    assert "private sample" not in captured.out + captured.err
    assert watch.ProbeSlow.model_validate_json(captured.out).notified
    assert "private sample" in (watch.state_dir() / "probe-slow.json").read_text()


def test_alert_reports_a_failed_notification_but_still_records(tmp_path: Path) -> None:
    exe = fake_osascript(tmp_path, rc=1)
    record, failed = watch.alert({}, tmp_path / "state", str(exe))
    assert not record.notified and failed and failed[0].startswith("notification:")
    assert (tmp_path / "state/monit-alert.json").exists()


def test_failed_record_write_leaves_no_temporary(tmp_path: Path) -> None:
    folder = tmp_path / "ro"
    folder.mkdir()
    folder.chmod(0o500)
    try:
        why = watch.write_atomic(folder / "x.json", "{}")
    finally:
        folder.chmod(0o700)
    assert why and not list(folder.iterdir())


# ------------------------------------------------------------------ disk:log


def test_reboot_invalidates_writer_counters(tmp_path, monkeypatch):
    epochs = iter([10, 20])
    monkeypatch.setattr(watch.psutil, "boot_time", lambda: next(epochs))
    for _ in range(2):
        record, error = watch.sample(
            tmp_path,
            "/x",
            usage=lambda _: (100, 50),
            counters=lambda: ({"1:1": (1, 100, "writer")}, 0),
            clock=lambda: 10,
        )
        assert not error and not record.writers_measured


def test_log_reports_full_disk(monkeypatch, capsys):
    def full(*args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(watch, "sample", full)
    assert cli.log_cmd() == 1
    assert "disk:log: [Errno 28]" in capsys.readouterr().err


def test_sample_names_the_writers_and_triggers_a_snapshot_on_a_big_drop(
    tmp_path: Path,
) -> None:
    calls = {"snap": 0}
    frees = iter([300 * GIB, 270 * GIB, 265 * GIB])
    totals = iter(
        [
            ({"1:10": (1, 10 << 20, "/bin/a"), "2:20": (2, 0, "/bin/b")}, 5),
            (
                {
                    "1:10": (1, 50 << 20, "/bin/a"),
                    "2:20": (2, 3 << 30, "/bin/b"),
                    "3:150": (3, 512, "/bin/c"),
                },
                6,
            ),
            ({"2:20": (2, 3 << 30, "/bin/b")}, 6),
        ]
    )

    ticks = iter([100, 200, 300])

    def take() -> DiskSample:
        record, problem = watch.sample(
            tmp_path,
            "/x",
            usage=lambda p: (next(frees), 80),
            counters=lambda: next(totals),
            snap=lambda: calls.__setitem__("snap", calls["snap"] + 1),
            clock=lambda: next(ticks),
        )
        assert problem is None
        return record

    first = take()
    assert (
        first.drop_bytes is None and not first.snapshot and first.unreadable_pids == 5
    )
    # No baseline yet: lifetime totals are never credited to the first minute.
    assert first.writers == [] and not first.writers_measured
    second = take()
    assert second.drop_bytes == 30 * GIB and second.snapshot and calls["snap"] == 1
    # Most first, under 1 MiB left out, measured since the previous sample.
    assert second.writers_measured
    assert [(w.pid, w.written_mib) for w in second.writers] == [(2, 3072), (1, 40)]
    third = take()
    assert third.drop_bytes == 5 * GIB and not third.snapshot and third.writers == []
    lines = (tmp_path / "samples.jsonl").read_text().splitlines()
    assert len(lines) == 3 and all(DiskSample.model_validate_json(ln) for ln in lines)


def test_a_stale_baseline_is_not_used(tmp_path: Path) -> None:
    def take(free: int, totals: dict) -> DiskSample:
        record, _ = watch.sample(
            tmp_path,
            "/x",
            usage=lambda p: (free, 80),
            counters=lambda: (totals, 0),
            snap=lambda: None,
            clock=lambda: 1000,
        )
        return record

    take(300 * GIB, {"1:10": (1, 0, "/bin/a")})
    # The baseline write fails (as on a full disk): the next sample must not use the older one.
    kept = tmp_path / "written.json"
    saved = kept.read_text()
    second = take(299 * GIB, {"1:10": (1, 5 << 30, "/bin/a")})
    assert second.writers_measured
    kept.write_text(saved)  # an older baseline left behind
    third = take(298 * GIB, {"1:10": (1, 9 << 30, "/bin/a")})
    assert third.writers == [] and not third.writers_measured


def test_a_failed_baseline_write_is_reported(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(
        watch, "write_atomic", lambda path, text: f"{path}: No space left on device"
    )
    monkeypatch.setattr(watch, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(watch, "written", lambda: ({}, 0))
    monkeypatch.setattr(watch, "mach_now", lambda: 1)
    monkeypatch.setattr(watch, "disk_usage", lambda p: (100 * GIB, 50))
    assert cli.main(["log"]) == 1
    assert "No space left" in capsys.readouterr().err


@pytest.mark.macos_host
@pytest.mark.skipif(sys.platform != "darwin", reason="libproc is macOS only")
def test_real_counters_read_this_process() -> None:
    found, _refused = watch.written()
    assert any(pid == os.getpid() for pid, _, _ in found.values())


# ------------------------------------------------------------------ disk:snapshot


def test_ranked_du_and_big_open_parse() -> None:
    du = "1048576\t/a\n3145728\t/b\nbad line\n2048\t/c\nx\t/d\n"
    lines = watch.ranked_du(du)
    assert lines[0].endswith("/b") and "3.0 GiB" in lines[0] and len(lines) == 3
    lsof = "p10\ncdocker\nf5\ntREG\ns2147483648\nn/big.raw\nf6\ntREG\ns10\nn/small\nf7\ntIPv4\nnlocalhost\n"
    assert watch.big_open(lsof) == ["     2.0 GiB  pid 10 docker  /big.raw"]


def test_snapshot_writes_a_new_folder_and_respects_the_lock(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    (root / "a/f").write_bytes(b"x" * 4096)
    parent = tmp_path / "snaps"
    done = watch.snapshot(
        parent, [root, tmp_path / "missing"], seconds=30, data=str(tmp_path)
    )
    folder = Path(done.folder or "")
    assert folder.is_dir() and done.timed_out == []
    names = sorted(p.name for p in folder.iterdir())
    assert names == ["folders.txt", "free.txt", "lsof.txt", "ps.txt"]
    assert "not a folder" in (folder / "folders.txt").read_text()
    with watch.locked(parent) as mine:
        assert mine
        assert (
            watch.snapshot(parent, [root], seconds=5, data=str(tmp_path)).folder is None
        )


# ------------------------------------------------------------------ disk:check


def runner_for(table: dict[str, tuple[int, str, str]]):
    def run(argv, timeout):
        return table.get(argv[-1], (127, "", "unexpected"))

    return run


def test_content_cache_unlimited_warns_and_capped_passes(tmp_path: Path) -> None:
    util = tmp_path / "AssetCacheManagerUtil"
    util.write_text("")
    on = (0, '{"name":"isActivated","result":true}', "")
    unlimited = runner_for(
        {"isActivated": on, "settings": (0, "    CacheLimit: 0\n", "")}
    )
    f = check.content_cache_limit(unlimited, str(util))
    assert f.level is DiskCheckLevel.WARN and "no CacheLimit" in f.message
    capped = runner_for(
        {"isActivated": on, "settings": (0, "    CacheLimit: 30 GB\n", "")}
    )
    assert check.content_cache_limit(capped, str(util)).level is DiskCheckLevel.OK
    off = runner_for({"isActivated": (0, '{"name":"isActivated","result":false}', "")})
    assert check.content_cache_limit(off, str(util)).message == "Content Caching is off"
    # A failed or unreadable probe is never read as "off".
    for broken in (
        (77, '{"name":"isActivated","result":false}', "probe failed"),
        (127, "", "AssetCacheManagerUtil: TimeoutExpired"),
        (1, "garbage", ""),
    ):
        f = check.content_cache_limit(runner_for({"isActivated": broken}), str(util))
        assert f.level is DiskCheckLevel.WARN and "cannot tell" in f.message
    assert (
        check.content_cache_limit(capped, str(tmp_path / "none")).level
        is DiskCheckLevel.SKIP
    )


def test_docker_raw_reports_allocated_vs_logical(tmp_path: Path) -> None:
    raw = tmp_path / check.DOCKER_RAW
    raw.parent.mkdir(parents=True)
    with raw.open("wb") as out:
        out.truncate(8 * GIB)  # sparse: logical 8 GiB, nearly nothing allocated
    f = check.docker_raw(tmp_path)
    assert f.level is DiskCheckLevel.OK and "of 8 GiB logical" in f.message
    assert check.docker_raw(tmp_path / "nohome").level is DiskCheckLevel.SKIP


def test_monit_not_running_warns(tmp_path: Path) -> None:
    exe = tmp_path / "monit"
    exe.write_text("")
    down = runner_for({"summary": (1, "", "Monit: the monit daemon is not running")})
    f = check.monit(down, str(exe), tmp_path)
    assert f.level is DiskCheckLevel.WARN and "not answering" in f.message
    header = " Service Name                     Status                      Type\n"
    up = runner_for(
        {
            "summary": (
                0,
                header
                + " mac                              OK                          System\n"
                + " data                             OK                          Filesystem\n"
                + " disk-log                         Status ok                   Program\n",
                "",
            )
        }
    )
    assert check.monit(up, str(exe), tmp_path).level is DiskCheckLevel.OK
    system_only = runner_for({"summary": (0, header + " mac   OK   System\n", "")})
    f = check.monit(system_only, str(exe), tmp_path)
    assert f.level is DiskCheckLevel.WARN and "missing data, disk-log" in f.message
    idle = runner_for(
        {
            "summary": (
                0,
                header + " data  Not monitored  Filesystem\n disk-log  OK  Program\n",
                "",
            )
        }
    )
    f = check.monit(idle, str(exe), tmp_path)
    assert f.level is DiskCheckLevel.WARN and "not healthy: data" in f.message
    failed = runner_for(
        {
            "summary": (
                0,
                header
                + " data  Resource limit matched  Filesystem\n disk-log  Status failed  Program\n",
                "",
            )
        }
    )
    f = check.monit(failed, str(exe), tmp_path)
    assert f.level is DiskCheckLevel.WARN and "not healthy: disk-log" in f.message


def test_disk_pressure_fails_only_at_the_fail_threshold() -> None:
    reg = core.load_registry()

    def at(used: int):
        return lambda p: type(
            "U",
            (),
            {"total": 100 * GIB, "used": used * GIB, "free": (100 - used) * GIB},
        )()

    assert check.disk_pressure(reg, FleetHost.MAC, at(80)).level is DiskCheckLevel.OK
    warn = check.disk_pressure(reg, FleetHost.MAC, at(90))
    assert warn.level is DiskCheckLevel.WARN and "host:reclaim" in warn.message
    assert check.disk_pressure(reg, FleetHost.MAC, at(95)).level is DiskCheckLevel.FAIL


def test_findings_skip_mac_extras_in_the_vm(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / ".config/dotfiles-v2").mkdir(parents=True)
    (tmp_path / ".config/dotfiles-v2/vm-env.sh").write_text("")
    monkeypatch.setattr(
        check,
        "disk_pressure",
        lambda reg, host: check._finding(
            DiskCheckName.DISK_PRESSURE, DiskCheckLevel.OK, "ok"
        ),
    )
    names = [
        f.name
        for f in check.findings(core.load_registry(), FleetHost.MAC, home=tmp_path)
    ]
    assert names == [DiskCheckName.DISK_PRESSURE]


def test_check_cli_skips_off_the_fleet_and_fails_on_fail(monkeypatch, capsys) -> None:
    monkeypatch.setattr(core, "detect_local_host", lambda runner: None)
    assert cli.main(["check", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["findings"] == [] and out["returns"][0]["code"] == "RET_SKIPPED"
    monkeypatch.setattr(core, "detect_local_host", lambda runner: FleetHost.MAC)
    monkeypatch.setattr(
        check,
        "findings",
        lambda reg, host: [
            check._finding(DiskCheckName.DISK_PRESSURE, DiskCheckLevel.FAIL, "96% used")
        ],
    )
    assert cli.main(["check"]) == 1
    assert "FAIL  disk_pressure: 96% used" in capsys.readouterr().out


def test_snapshot_probes_report_failures_and_ps_has_no_arguments(
    tmp_path: Path, monkeypatch
) -> None:
    out, stopped, problem = watch.bounded(["no-such-command-here"], 5)
    assert out == "" and not stopped and problem and "no-such-command-here" in problem
    out, stopped, problem = watch.bounded(
        ["sh", "-c", "echo 1; echo denied >&2; exit 1"], 5
    )
    assert out == "1\n" and problem == "sh exited 1: denied"
    assert watch.quiet_lsof("lsof exited 1: ") is None
    assert (
        watch.section("x", "du exited 1: Operation not permitted")
        == "== x (partial: du exit" + "ed 1: Operation not permitted)\n"
    )
    seen: list[list[str]] = []
    real = watch.bounded

    def spy(argv, seconds):
        seen.append(list(argv))
        return real(argv, seconds)

    monkeypatch.setattr(watch, "bounded", spy)
    watch.snapshot(tmp_path / "s", [], seconds=10, data=str(tmp_path))
    ps = next(a for a in seen if a[0] == "ps")
    assert "comm" in ps[2] and "command" not in ps[2]


def test_alert_falls_back_to_osascript_when_the_venv_cannot_exec(
    tmp_path: Path,
) -> None:
    """A venv python that exists but cannot exec must still reach the fallback notification."""
    repo = tmp_path / "repo"
    tasks = repo / "unix/home/.config/mise/tasks/monit"
    lib = repo / "unix/home/.config/mise/lib/disk_watch"
    tasks.mkdir(parents=True)
    lib.mkdir(parents=True)
    (tasks / "alert").write_text((MISE / "tasks/monit/alert").read_text())
    (lib / "launch.sh").write_text((MISE / "lib/disk_watch/launch.sh").read_text())
    venv = repo / ".venv/bin"
    venv.mkdir(parents=True)
    (venv / "python").write_text("not a program\x00\x01")
    (venv / "python").chmod(0o755)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "osa.log"
    fake = bindir / "osascript"
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{log}"\n')
    fake.chmod(0o755)
    script = (tasks / "alert").read_text().replace("/usr/bin/osascript", str(fake))
    (tasks / "alert").write_text(script)
    res = subprocess.run(
        ["bash", str(tasks / "alert")],
        env={
            "PATH": "/usr/bin:/bin",
            "MONIT_SERVICE": "data",
            "MONIT_DESCRIPTION": "space usage 96%",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res.returncode == 1
    sent = log.read_text().splitlines()
    assert sent[-2] == "data" and sent[-1].startswith("space usage 96% (monit:alert:")


def test_an_unreadable_process_is_not_credited_with_lifetime_writes() -> None:
    # 5 was running (started at 50) but unreadable at the previous scan (clock 100); 6 started after it.
    now = {"5:50": (5, 40 << 30, "/bin/old"), "6:120": (6, 2 << 30, "/bin/new")}
    top = watch.writers({}, now, since=100)
    assert [(w.pid, w.written_mib) for w in top] == [(6, 2048)]
    assert watch.writers({}, now, since=None) == []


def test_a_torn_last_line_is_skipped_and_repaired(tmp_path: Path) -> None:
    def take(free: int) -> DiskSample:
        record, _ = watch.sample(
            tmp_path,
            "/x",
            usage=lambda p: (free, 80),
            counters=lambda: ({}, 0),
            snap=lambda: None,
            clock=lambda: 1,
        )
        return record

    first = take(300 * GIB)
    log = tmp_path / "samples.jsonl"
    with log.open("a") as out:
        out.write('{"timestamp": "torn')  # an append that hit ENOSPC
    assert watch.last_record(log) == first
    second = take(290 * GIB)
    assert second.drop_bytes == 10 * GIB and second.writers_measured
    lines = log.read_text().splitlines()
    assert len(lines) == 2 and all(DiskSample.model_validate_json(ln) for ln in lines)


def test_alert_falls_back_when_the_venv_cannot_import_disk_watch(
    tmp_path: Path,
) -> None:
    """A runnable interpreter without the disk_watch dependencies must still reach the fallback notification."""
    repo = tmp_path / "repo"
    tasks = repo / "unix/home/.config/mise/tasks/monit"
    lib = repo / "unix/home/.config/mise/lib/disk_watch"
    tasks.mkdir(parents=True)
    lib.mkdir(parents=True)
    (lib / "launch.sh").write_text((MISE / "lib/disk_watch/launch.sh").read_text())
    (lib / "__init__.py").write_text("")
    (lib / "cli.py").write_text("import no_such_dependency_here\n")
    venv = repo / ".venv/bin"
    venv.mkdir(parents=True)
    (venv / "python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (venv / "python").chmod(0o755)
    log = tmp_path / "osa.log"
    fake = tmp_path / "osascript"
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{log}"\n')
    fake.chmod(0o755)
    (tasks / "alert").write_text(
        (MISE / "tasks/monit/alert")
        .read_text()
        .replace("/usr/bin/osascript", str(fake))
    )
    res = subprocess.run(
        ["bash", str(tasks / "alert")],
        env={
            "PATH": "/usr/bin:/bin",
            "MONIT_SERVICE": "data",
            "MONIT_DESCRIPTION": "space usage 96%",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res.returncode == 1, res.stderr
    assert "cannot import disk_watch.cli" in log.read_text().splitlines()[-1]


def test_monit_initializing_or_unknown_status_warns(tmp_path: Path) -> None:
    exe = tmp_path / "monit"
    exe.write_text("")
    header = " Service Name    Status          Type\n"
    for rows in (
        " data    Initializing    Filesystem\n disk-log    Status ok    Program\n",
        " data    OK    Filesystem\n disk-log\n",
    ):
        f = check.monit(
            runner_for({"summary": (0, header + rows, "")}), str(exe), tmp_path
        )
        assert f.level is DiskCheckLevel.WARN, rows
    hot = " data    Resource limit matched    Filesystem\n disk-log    Status ok    Program\n"
    f = check.monit(runner_for({"summary": (0, header + hot, "")}), str(exe), tmp_path)
    assert f.level is DiskCheckLevel.OK


def test_a_failed_process_scan_is_reported_and_keeps_the_old_baseline(
    tmp_path: Path,
) -> None:
    def broken():
        raise OSError(0, "proc_listallpids returned no processes")

    _first, _ = watch.sample(
        tmp_path,
        "/x",
        usage=lambda p: (300 * GIB, 80),
        counters=lambda: ({}, 0),
        snap=lambda: None,
        clock=lambda: 1,
    )
    kept = (tmp_path / "written.json").read_text()
    second, problem = watch.sample(
        tmp_path,
        "/x",
        usage=lambda p: (299 * GIB, 80),
        counters=broken,
        snap=lambda: None,
        clock=lambda: 2,
    )
    assert problem and "process scan failed" in problem
    assert (
        not second.writers_measured and (tmp_path / "written.json").read_text() == kept
    )


def test_the_previous_sample_comes_from_the_rotated_log(tmp_path: Path) -> None:
    def take(free: int) -> DiskSample:
        record, _ = watch.sample(
            tmp_path,
            "/x",
            usage=lambda p: (free, 80),
            counters=lambda: ({}, 0),
            snap=lambda: None,
            clock=lambda: 1,
        )
        return record

    take(300 * GIB)
    # Rotated, then the first append failed and left only a torn line.
    (tmp_path / "samples.jsonl").replace(tmp_path / "samples.jsonl.1")
    (tmp_path / "samples.jsonl").write_text('{"torn')
    assert take(270 * GIB).drop_bytes == 30 * GIB


def test_concurrent_samples_never_interleave(tmp_path: Path) -> None:
    import threading

    def take(i: int) -> None:
        watch.sample(
            tmp_path,
            "/x",
            usage=lambda p: (300 * GIB - i, 80),
            counters=lambda: ({f"{i}:5": (i, 1, "/bin/x")}, 0),
            snap=lambda: None,
            clock=lambda: 10,
        )

    threads = [threading.Thread(target=take, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    lines = (tmp_path / "samples.jsonl").read_text().splitlines()
    assert len(lines) == 8 and all(DiskSample.model_validate_json(ln) for ln in lines)
    saved = json.loads((tmp_path / "written.json").read_text())
    assert saved["at_ns"] == DiskSample.model_validate_json(lines[-1]).timestamp_unix_ns


def test_monit_requires_the_service_type_and_an_exact_status(tmp_path: Path) -> None:
    exe = tmp_path / "monit"
    exe.write_text("")
    header = " Service Name    Status          Type\n"
    for rows in (
        " data    Unknown limit matched    Filesystem\n disk-log    Status ok    Program\n",
        " data    OK    Program\n disk-log    Status ok    Program\n",
        " data    OK    Filesystem\n disk-log    OK    Filesystem\n",
    ):
        f = check.monit(
            runner_for({"summary": (0, header + rows, "")}), str(exe), tmp_path
        )
        assert f.level is DiskCheckLevel.WARN, rows


def test_a_snapshot_log_that_cannot_open_is_reported(
    tmp_path: Path, monkeypatch
) -> None:
    started: list[object] = []
    monkeypatch.setattr(watch, "state_dir", lambda: tmp_path / "missing" / "dir")
    monkeypatch.setattr(
        watch, "_start_snapshot", lambda quiet, errors: started.append(errors)
    )
    problem = watch.spawn_snapshot()
    assert problem and "snapshot.err" in problem and started == [None]
    frees = iter([300 * GIB, 270 * GIB])
    for _ in range(2):
        record, problem = watch.sample(
            tmp_path / "s",
            "/x",
            usage=lambda p: (next(frees), 80),
            counters=lambda: ({}, 0),
            snap=lambda: "snapshot.err cannot be opened",
            clock=lambda: 1,
        )
    assert record.snapshot and problem and "snapshot.err" in problem


def test_monit_6_summary_with_ok_program_passes(tmp_path: Path) -> None:
    exe = tmp_path / "monit"
    exe.write_text("")
    rows = " Service Name    Status    Type\n data    OK    Filesystem\n disk-log    OK    Program\n"
    assert (
        check.monit(runner_for({"summary": (0, rows, "")}), str(exe), tmp_path).level
        is DiskCheckLevel.OK
    )


def test_a_snapshot_log_failure_still_saves_the_baseline(tmp_path: Path) -> None:
    frees = iter([300 * GIB, 270 * GIB, 269 * GIB])
    totals = iter(
        [
            ({"1:5": (1, 0, "/bin/a")}, 0),
            ({"1:5": (1, 2 << 30, "/bin/a")}, 0),
            ({"1:5": (1, 4 << 30, "/bin/a")}, 0),
        ]
    )
    results = []
    for _ in range(3):
        results.append(
            watch.sample(
                tmp_path,
                "/x",
                usage=lambda p: (next(frees), 80),
                counters=lambda: next(totals),
                snap=lambda: "snapshot.err cannot be opened",
                clock=lambda: 1,
            )
        )
    (_, p1), (second, p2), (third, p3) = results

    assert p1 is None and p3 is None and second.snapshot and p2 and "snapshot.err" in p2
    # The snapshot problem did not cost the next minute its writer attribution.
    assert third.writers_measured and [
        (w.pid, w.written_mib) for w in third.writers
    ] == [(1, 2048)]


def test_a_snapshot_that_cannot_start_is_reported_not_raised(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(watch, "state_dir", lambda: tmp_path / "missing" / "dir")

    def no_fork(quiet, errors):
        raise OSError(35, "Resource temporarily unavailable")

    monkeypatch.setattr(watch, "_start_snapshot", no_fork)
    problem = watch.spawn_snapshot()
    assert (
        problem
        and "snapshot.err cannot be opened" in problem
        and "could not start" in problem
    )


def test_log_prints_the_problem_and_exits_1(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(watch, "state_dir", lambda: tmp_path)
    record, _ = watch.sample(
        tmp_path / "real",
        "/x",
        usage=lambda p: (GIB, 99),
        counters=lambda: ({}, 0),
        snap=lambda: None,
        clock=lambda: 1,
    )
    monkeypatch.setattr(
        watch, "sample", lambda folder: (record, "disk:snapshot could not start (x)")
    )
    assert cli.main(["log"]) == 1
    err = capsys.readouterr().err
    assert "disk:snapshot could not start" in err and "baseline not saved" not in err


# ------------------------------------------------------------------ monitrc drift (2026-12-06)
HEALTHY_SUMMARY = (
    0,
    " Service Name  Status  Type\n data  OK  Filesystem\n disk-log  OK  Program\n",
    "",
)


def _live_monit(tmp_path: Path, rc_text: str | None, *, loaded: float | None):
    """A home with a live monitrc (written now) and a monit that last read its config at `loaded` (epoch)."""
    exe = tmp_path / "monit"
    exe.write_text("")
    state = tmp_path / ".local/state/monit"
    state.mkdir(parents=True)
    if rc_text is not None:
        rc_file = tmp_path / ".config/monit/monitrc"
        rc_file.parent.mkdir(parents=True)
        rc_file.write_text(rc_text)
    (state / "pid").write_text("4242\n")
    start = (
        ""
        if loaded is None
        else time.strftime("%a %b %e %H:%M:%S %Y", time.localtime(loaded))
    )

    def runner(argv, timeout):
        if argv[:2] == ["ps", "-o"]:
            return (0, start + "\n", "") if start else (1, "", "")
        return HEALTHY_SUMMARY

    return str(exe), runner


def test_monit_warns_when_the_live_monitrc_is_not_the_declared_one(
    tmp_path: Path,
) -> None:
    """The 2026-12-04 disk-log fix sat in the repo for two days: the live file still had the old rule."""
    stale = "check program disk-log with path x with timeout 50 seconds\n    if status != 0 then exec y\n"
    exe, runner = _live_monit(tmp_path, stale, loaded=time.time() + 60)
    f = check.monit(runner, exe, tmp_path)
    assert (
        f.level is DiskCheckLevel.WARN and "differs from the declaration" in f.message
    )


def test_monit_warns_when_it_has_not_read_a_changed_monitrc(tmp_path: Path) -> None:
    rendered = check.rendered_monitrc(tmp_path)
    assert rendered and "status > 1" in rendered
    exe, runner = _live_monit(tmp_path, rendered, loaded=time.time() - 3600)
    f = check.monit(runner, exe, tmp_path)
    assert (
        f.level is DiskCheckLevel.WARN
        and "has not read" in f.message
        and "reload" in f.message
    )
    # a reload after the write clears it (the log line monit prints on reload)
    log = tmp_path / ".local/state/monit/monit.log"
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() + 5))
    log.write_text(f"[{stamp}] info     : 'Mac' Monit reloaded\n")
    assert check.monit(runner, exe, tmp_path).level is DiskCheckLevel.OK


def test_monit_ok_when_the_live_monitrc_is_rendered_and_loaded(tmp_path: Path) -> None:
    exe, runner = _live_monit(
        tmp_path, check.rendered_monitrc(tmp_path), loaded=time.time() + 60
    )
    assert check.monit(runner, exe, tmp_path).level is DiskCheckLevel.OK
