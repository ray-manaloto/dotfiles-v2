"""Mac host disk watch (monit:alert, disk:log, disk:snapshot, disk:check) and its monitrc declaration."""

from __future__ import annotations

import json
import os
import re
import stat
import tomllib
from pathlib import Path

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
        'check program disk-log with path "{{ env.HOME }}/.local/bin/mise run disk:log"'
        in rc
    )
    # Every exec runs a task that exists in the global task dir.
    for task in set(re.findall(r"mise run ([a-z:-]+)", rc)):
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
    for task in ("disk/log", "disk/snapshot", "disk/check", "monit/alert"):
        mode = (MISE / "tasks" / task).stat().st_mode
        assert mode & stat.S_IXUSR, task


def test_global_doctor_runs_disk_check() -> None:
    cfg = tomllib.loads((MISE / "config.toml").read_text())
    entry = cfg["doctor"]["checks"]["disk-host"]
    assert entry["os"] == "macos" and "mise -C ~ run disk:check" in entry["run"]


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


def test_sample_names_the_writers_and_triggers_a_snapshot_on_a_big_drop(
    tmp_path: Path,
) -> None:
    calls = {"snap": 0}
    frees = iter([300 * GIB, 270 * GIB, 265 * GIB])
    totals = iter(
        [
            ({"1:a": (1, 10 << 20, "/bin/a"), "2:b": (2, 0, "/bin/b")}, 5),
            (
                {
                    "1:a": (1, 50 << 20, "/bin/a"),
                    "2:b": (2, 3 << 30, "/bin/b"),
                    "3:c": (3, 512, "/bin/c"),
                },
                6,
            ),
            ({"2:b": (2, 3 << 30, "/bin/b")}, 6),
        ]
    )

    def take() -> DiskSample:
        return watch.sample(
            tmp_path,
            "/x",
            usage=lambda p: (next(frees), 80),
            counters=lambda: next(totals),
            snap=lambda: calls.__setitem__("snap", calls["snap"] + 1),
        )

    first = take()
    assert (
        first.drop_bytes is None and not first.snapshot and first.unreadable_pids == 5
    )
    second = take()
    assert second.drop_bytes == 30 * GIB and second.snapshot and calls["snap"] == 1
    # Most first, under 1 MiB left out, measured since the previous sample.
    assert [(w.pid, w.written_mib) for w in second.writers] == [(2, 3072), (1, 40)]
    third = take()
    assert third.drop_bytes == 5 * GIB and not third.snapshot and third.writers == []
    lines = (tmp_path / "samples.jsonl").read_text().splitlines()
    assert len(lines) == 3 and all(DiskSample.model_validate_json(ln) for ln in lines)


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
    unlimited = runner_for(
        {"isActivated": (0, "", ""), "settings": (0, "    CacheLimit: 0\n", "")}
    )
    f = check.content_cache_limit(unlimited, str(util))
    assert f.level is DiskCheckLevel.WARN and "no CacheLimit" in f.message
    capped = runner_for(
        {"isActivated": (0, "", ""), "settings": (0, "    CacheLimit: 30 GB\n", "")}
    )
    assert check.content_cache_limit(capped, str(util)).level is DiskCheckLevel.OK
    off = runner_for({"isActivated": (1, "", "not activated")})
    assert check.content_cache_limit(off, str(util)).message == "Content Caching is off"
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
    up = runner_for({"summary": (0, "System 'mac' OK\n", "")})
    assert check.monit(up, str(exe), tmp_path).level is DiskCheckLevel.OK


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
