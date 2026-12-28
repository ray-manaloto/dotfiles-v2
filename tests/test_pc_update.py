"""Logic tests for tasks/py/pc_update.py (relevance classifier, first-seen seeding, doctor verdict, timestamps)."""

from __future__ import annotations

import argparse
import datetime
import importlib.util
import io
import json
import os
import re
import signal
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOUR = 3600
NOW = 1_800_000_000


def _load():
    spec = importlib.util.spec_from_file_location(
        "pc_update", ROOT / "tasks/py/pc_update.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pu = _load()


@pytest.mark.parametrize(
    ("status", "covered", "missed", "clock", "timed_out", "expected"),
    [
        ("idle", True, (), "02:00", False, "ready"),
        ("done", True, (), "02:00", False, "ready"),
        ("blocked", True, (), "02:00", False, "blocked"),
        ("error", True, (), "02:00", False, "error"),
        (None, True, (), "02:00", False, "unreadable"),
        (None, False, (), "02:00", False, "unreadable"),
        ("idle", False, (), "02:00", False, "ready"),
        ("done", False, (), "02:00", False, "ready"),
        ("blocked", False, (), "02:00", False, "blocked"),
        ("error", False, (), "02:00", False, "error"),
        ("working", False, ("2026-12-31",), "05:30", True, "cannot come back"),
        ("working", True, (), "02:00", False, "warn"),
        ("working", True, (), "05:30", True, "working"),
        ("working", True, ("2027-01-01",), "03:00", False, "working"),
        ("working", True, ("2026-12-30",), "05:30", True, "working"),
        ("working", True, ("2026-12-31",), "05:00", True, "working"),
        ("working", True, ("2026-12-31",), "06:00", True, "working"),
        ("working", True, ("2026-12-31", "2027-01-01"), "05:30", False, "warn"),
        ("working", True, ("2026-12-31",), "05:30", True, "force"),
    ],
)
def test_nightly_agent_decision(status, covered, missed, clock, timed_out, expected):
    slot = datetime.datetime.fromisoformat(f"2027-01-01T{clock}")
    assert pu.agent_action(status, covered, missed, slot, timed_out) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("linux-omarchy", "kernel-firmware-driver"),
        ("linux-omarchy-headers", "kernel-firmware-driver"),
        ("linux-firmware-amdgpu", "kernel-firmware-driver"),
        ("amd-ucode", "kernel-firmware-driver"),
        ("nvidia-open-dkms", "kernel-firmware-driver"),
        ("mesa", "kernel-firmware-driver"),
        ("docker", "container-runtime"),
        ("runc", "container-runtime"),
        ("nvidia-container-toolkit", "container-runtime"),
        ("tailscale", "container-runtime"),
        ("mise-bin", "tooling"),
        ("pitchfork", "tooling"),
        ("omarchy", "omarchy"),
        ("omarchy-nvim", "omarchy"),
        ("firefox", None),
        ("linux-tools-extra", None),
        ("miseplus", None),
    ],
)
def test_classify(name, expected):
    assert pu.classify(name) == expected


def test_parse_updates_reads_checkupdates_lines_only():
    text = (
        "runc 1.5.0-1 -> 1.6.0-1\nnoise line\nlinux-omarchy 1:7.3.5-1 -> 1:7.3.6-11\n"
    )
    assert [(u["name"], u["new"]) for u in pu.parse_updates(text)] == [
        ("runc", "1.6.0-1"),
        ("linux-omarchy", "1:7.3.6-11"),
    ]


def test_parse_build_dates_reads_si_blocks():
    text = "Name            : runc\nBuild Date      : Sat Nov 28 10:00:00 2026\n\nName : docker\nBuild Date : Mon Nov 30 08:30:05 2026\n"
    dates = pu.parse_build_dates(text)
    assert set(dates) == {"runc", "docker"}
    assert dates["docker"] > dates["runc"]


def test_first_seen_is_kept_and_unseen_versions_start_at_the_build_date():
    items = [
        {"name": "runc", "new": "1.6.0-1"},
        {"name": "docker", "new": "29.1-1"},
        {"name": "mesa", "new": "26.0-1"},
    ]
    previous = {"runc=1.6.0-1": NOW - 5 * HOUR}
    seeded = pu.seed_first_seen(items, previous, {"docker": NOW - 300 * HOUR}, NOW)
    assert seeded["runc=1.6.0-1"] == NOW - 5 * HOUR
    assert seeded["docker=29.1-1"] == NOW - 300 * HOUR
    assert (
        seeded["mesa=26.0-1"] == NOW
    )  # no build date: first seen now, never in the future


def _state(**overrides):
    state = {
        "kind": "detect",
        "generated_epoch_s": NOW - HOUR,
        "relevant": [],
        "reboot": {
            "required": False,
            "pending_since_epoch_s": None,
            "kernel_mismatch": False,
        },
    }
    state.update(overrides)
    return state


def test_doctor_verdict_green_when_nothing_is_stale():
    fresh = [
        {
            "name": "runc",
            "class": "container-runtime",
            "first_seen_epoch_s": NOW - 20 * HOUR,
        }
    ]
    assert pu.evaluate_state(_state(relevant=fresh), NOW) == []


def test_doctor_verdict_red_past_one_window_plus_grace():
    stale = [
        {
            "name": "runc",
            "class": "container-runtime",
            "first_seen_epoch_s": NOW - 31 * HOUR,
        }
    ]
    [problem] = pu.evaluate_state(_state(relevant=stale), NOW)
    assert "runc" in problem and "31h" in problem


def test_doctor_verdict_boundary_is_thirty_hours():
    edge = [
        {
            "name": "runc",
            "class": "container-runtime",
            "first_seen_epoch_s": NOW - 30 * HOUR,
        }
    ]
    assert pu.evaluate_state(_state(relevant=edge), NOW) == []


def test_doctor_verdict_red_without_or_with_a_stale_detector():
    assert "never run" in pu.evaluate_state(None, NOW)[0]
    old = _state(generated_epoch_s=NOW - 4 * HOUR)
    assert "detector state is 4h old" in pu.evaluate_state(old, NOW)[0]


def test_doctor_verdict_reboot_owed_over_a_day():
    owed = {
        "required": True,
        "pending_since_epoch_s": NOW - 25 * HOUR,
        "kernel_mismatch": False,
    }
    [problem] = pu.evaluate_state(_state(reboot=owed), NOW)
    assert "reboot required for 25h" in problem
    recent = dict(owed, pending_since_epoch_s=NOW - 23 * HOUR)
    assert pu.evaluate_state(_state(reboot=recent), NOW) == []


def test_ts_ns_has_nine_digit_nanoseconds_and_an_offset():
    stamp = pu.ts_ns(1_800_000_000_000_000_007)
    assert re.fullmatch(r"\d{8}T\d{6}\.\d{9}[+-]\d{4}", stamp)
    assert ".000000007" in stamp


def test_version_order_puts_a_release_candidate_before_its_release():
    order = sorted(["v4.6.0", "v4.6.0rc2", "v4.5.9", "v4.6.0rc1"], key=pu.version_tuple)
    assert order == ["v4.5.9", "v4.6.0rc1", "v4.6.0rc2", "v4.6.0"]


def test_schema_has_the_two_documents_and_closed_error_codes():
    schema = json.loads(
        (ROOT / "schemas/pc_update.schema.json").read_text(encoding="utf-8")
    )
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    defs = schema["$defs"]
    assert {
        defs[r["$ref"].rsplit("/", 1)[1]]["properties"]["kind"]["const"]
        for r in schema["oneOf"]
    } == {
        "detect",
        "report",
    }
    emitted = set(
        re.findall(
            r'(?:fail\(\s*report,\s*|"code": )"([a-z-]+)"',
            (ROOT / "tasks/py/pc_update.py").read_text(),
        )
    )
    emitted = {c for c in emitted if not c.endswith("-")}
    emitted |= {"advisories-unavailable", "advisories-failed"}
    assert emitted <= set(defs["ErrorCode"]["enum"]), emitted - set(
        defs["ErrorCode"]["enum"]
    )


def test_doctor_verdict_red_when_a_detector_source_failed():
    broken = _state(errors=[{"code": "checkupdates-failed", "detail": "db locked"}])
    [problem] = pu.evaluate_state(broken, NOW)
    assert "checkupdates-failed" in problem
    # a missing advisory tool (arch-audit) is a reported gap, not a red row
    quiet = _state(errors=[{"code": "advisories-unavailable", "detail": "none"}])
    assert pu.evaluate_state(quiet, NOW) == []


def test_doctor_verdict_fails_closed_on_a_missing_first_seen_stamp():
    undated = [{"name": "runc", "class": "container-runtime"}]
    assert pu.evaluate_state(_state(relevant=undated), NOW)


class _Host:
    """Stands in for pc: records the commands the helper runs and answers from a script."""

    def __init__(self, stop_fails_on=None):
        self.calls = []
        self.stop_fails_on = stop_fails_on

    def sh(self, argv, timeout=60, env=None, pass_fds=(), stdin_null=True):
        self.calls.append(list(argv))
        if "/proc/net/unix" in argv[-1]:
            return 0, ""
        if argv[-2:] == ["ls", "--json"]:
            return 0, '{"terminals":[]}'
        if argv[:2] == ["docker", "top"]:
            return 0, "PID ELAPSED SID TPGID COMMAND\n 12 60 12 -1 init\n"
        if argv[:2] == ["docker", "ps"]:
            return 0, "alpha\nbeta\npc-x86-slot-20261206000000\n"
        if argv[:2] == ["docker", "stop"] and argv[-1] == self.stop_fails_on:
            return 1, "stop timed out"
        if argv[:2] == ["docker", "inspect"]:
            return 0, "false"
        if argv[:3] == ["docker", "container", "inspect"]:
            return 0, json.dumps([None, None, None, "a" * 64])  # no exec session
        return 0, ""


def test_a_failed_container_stop_still_leaves_every_name_for_restore(monkeypatch):
    host = _Host(stop_fails_on="beta")
    monkeypatch.setattr(pu, "sh", host.sh)
    monkeypatch.setattr(pu, "live_agent_containers", lambda names: [])
    report = pu.new_report("run", "20261206T000000")
    assert pu.stop_containers(report, False) is False
    assert report["stopped_containers"] == ["alpha", "beta"]
    assert report["errors"][-1]["code"] == "container-stop-failed"
    pu.restore(report)
    started = [c[2] for c in host.calls if c[:2] == ["docker", "start"]]
    assert started == ["alpha", "beta"]
    assert not any("pc-x86" in " ".join(c) for c in host.calls if "stop" in c)


def test_a_drain_cap_miss_reports_drain_cap_and_stops_nothing_busy(monkeypatch):
    host = _Host()
    monkeypatch.setattr(pu, "sh", host.sh)
    monkeypatch.setattr(pu, "slot_units", lambda: ["gha-slot@a.service"])
    monkeypatch.setattr(pu, "runner_containers", lambda: [])
    monkeypatch.setattr(pu, "slot_busy", lambda unit, containers: True)
    monkeypatch.setattr(pu.time, "sleep", lambda s: None)
    report = pu.new_report("run", "20261206T000000")
    assert pu.drain(report, 0, stop=True) is False
    assert report["errors"][-1]["code"] == "drain-cap"
    assert report["drained_units"] == []
    assert not any(c[:3] == ["sudo", "-n", "systemctl"] for c in host.calls)


def _run_args(**kw):
    return argparse.Namespace(
        **{"dry_run": False, "scheduled": False, "drain_cap_minutes": 1, **kw}
    )


def _patch_run(monkeypatch, tmp_path, host):
    monkeypatch.setattr(pu, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(pu, "sh", host.sh)
    monkeypatch.setattr(pu, "preflight", lambda report, mode: True)
    state = {
        "relevant": [{"name": "runc"}],
        "reboot": {"required": False, "marker": False, "kernel_mismatch": False},
        "total_pending": 1,
    }
    monkeypatch.setattr(pu, "detect", lambda *a, **k: state)
    monkeypatch.setattr(pu, "drain", lambda report, cap, stop: True)
    monkeypatch.setattr(pu, "verification", lambda report, checkout: None)
    monkeypatch.setattr(pu, "refresh_detect", lambda report: None)


def test_an_exception_mid_update_restores_what_was_stopped(monkeypatch, tmp_path):
    host = _Host()
    _patch_run(monkeypatch, tmp_path, host)
    monkeypatch.setattr(pu, "live_agent_containers", lambda names: [])

    def boom(report):
        raise RuntimeError("pacman exploded")

    monkeypatch.setattr(pu, "run_update", boom)
    assert pu.cmd_run(_run_args()) == pu.EXIT_FAILED
    started = [c[2] for c in host.calls if c[:2] == ["docker", "start"]]
    assert started == ["alpha", "beta"]
    last = json.loads((tmp_path / "last-report.json").read_text())
    assert last["outcome"] == "failed"
    assert not (tmp_path / "run.json").exists()


def test_a_failed_run_backs_off_the_scheduled_window(monkeypatch, tmp_path):
    host = _Host()
    _patch_run(monkeypatch, tmp_path, host)
    (tmp_path / "last-report.json").write_text(json.dumps({"outcome": "failed"}))
    assert pu.recent_failure(pu.time.time()) is True
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
    assert not any(c[:2] == ["docker", "stop"] for c in host.calls)


def test_a_just_issued_reboot_refuses_a_new_run(monkeypatch, tmp_path):
    host = _Host()
    _patch_run(monkeypatch, tmp_path, host)
    monkeypatch.setattr(pu, "read_boot_id", lambda: "boot-1")
    (tmp_path / "run.json").write_text(
        json.dumps(
            {
                "phase": "rebooting",
                "boot_id": "boot-1",
                "since": pu.time.time(),
                "report": {},
            }
        )
    )
    assert pu.cmd_run(_run_args()) == pu.EXIT_REFUSED


def test_a_dead_draining_run_is_recovered_at_once_not_after_hours(
    monkeypatch, tmp_path
):
    host = _Host()
    _patch_run(monkeypatch, tmp_path, host)
    dead = pu.new_report("run", "20261206T010000")
    dead["stopped_containers"] = ["alpha"]
    (tmp_path / "run.json").write_text(
        json.dumps({"phase": "draining", "since": pu.time.time(), "report": dead})
    )
    pu.cmd_run(_run_args())
    started = [c[2] for c in host.calls if c[:2] == ["docker", "start"]]
    assert started == ["alpha"]
    assert not (tmp_path / "run.json").exists()


def test_a_termination_signal_waits_for_omarchy_update_to_finish(monkeypatch):
    monkeypatch.setenv("OMARCHY_UPDATE_LOCK_FD", "3")
    seen = {}

    def fake_sh(argv, **kw):
        # the signal arrives while the child runs: the handler must record it, not raise
        signal.raise_signal(signal.SIGTERM)
        seen["child_finished"] = True
        return 0, "done"

    monkeypatch.setattr(pu, "sh", fake_sh)
    report = pu.new_report("run", "20261206T000000")
    with pytest.raises(SystemExit):
        pu.run_update(report)
    assert seen["child_finished"] is True
    assert signal.getsignal(signal.SIGTERM) is not signal.SIG_IGN


def test_a_slot_whose_stop_times_out_is_still_restored(monkeypatch):
    host = _Host()

    def sh(argv, **kw):
        host.calls.append(list(argv))
        if argv[:4] == ["sudo", "-n", "systemctl", "stop"]:
            return 124, "timed out"
        return 0, ""

    monkeypatch.setattr(pu, "sh", sh)
    monkeypatch.setattr(pu, "runner_containers", lambda: [])
    monkeypatch.setattr(pu, "slot_busy", lambda unit, containers: False)
    report = pu.new_report("run", "20261206T000000")
    assert pu.stop_unit(report, "gha-slot@a.service") is False
    assert report["drained_units"] == ["gha-slot@a.service"]


def test_a_restore_that_cannot_start_something_fails_the_report(monkeypatch):
    def sh(argv, **kw):
        if argv[:2] == ["docker", "start"]:
            return 1, "no such container"
        if argv[:2] == ["docker", "inspect"]:
            return 0, "false"
        return 0, ""

    monkeypatch.setattr(pu, "sh", sh)
    report = pu.new_report("run", "20261206T000000")
    report["stopped_containers"] = ["alpha"]
    assert pu.restore(report) is False
    assert report["errors"][-1]["code"] == "restore-failed"


def test_a_crash_before_the_reboot_command_still_restores(monkeypatch, tmp_path):
    host = _Host()
    _patch_run(monkeypatch, tmp_path, host)
    monkeypatch.setattr(pu, "live_agent_containers", lambda names: [])
    monkeypatch.setattr(pu, "run_update", lambda report: True)
    monkeypatch.setattr(
        pu,
        "reboot_state",
        lambda now, base: {"required": True, "marker": True, "kernel_mismatch": False},
    )
    monkeypatch.setattr(pu, "read_boot_id", lambda: "b1")
    real = pu.sh

    def sh(argv, **kw):
        if argv[-1] == "reboot":
            raise RuntimeError("killed before systemctl answered")
        return host.sh(argv, **kw)

    monkeypatch.setattr(pu, "sh", sh)
    assert pu.cmd_run(_run_args()) == pu.EXIT_FAILED
    assert [c for c in host.calls if c[:2] == ["docker", "start"]]
    assert real is not None


def test_a_refusal_keeps_the_last_real_report_for_the_backoff(monkeypatch, tmp_path):
    monkeypatch.setattr(pu, "STATE_DIR", str(tmp_path))
    (tmp_path / "last-report.json").write_text(json.dumps({"outcome": "failed"}))
    report = pu.new_report("run", "20261206T000001")
    pu.finish(report, "refused", "refused", str(tmp_path / "run.json"), False)
    assert (
        json.loads((tmp_path / "last-report.json").read_text())["outcome"] == "failed"
    )
    assert pu.recent_failure(pu.time.time()) is True


def test_finish_keeps_the_recovery_record_when_a_restore_failed(monkeypatch, tmp_path):
    monkeypatch.setattr(pu, "STATE_DIR", str(tmp_path))
    state_path = str(tmp_path / "run.json")
    report = pu.new_report("run", "20261206T000001")
    pu.write_json(
        state_path, {"phase": "rebooting", "report": json.loads(json.dumps(report))}
    )
    report["stopped_containers"].append("alpha")  # stopped after the record was written
    pu.fail(report, "restore-failed", "alpha: no such container")
    pu.finish(report, "failed", "restore failed", state_path, False)
    kept = pu.read_json(state_path)
    assert kept["phase"] == "draining"
    assert kept["report"]["stopped_containers"] == ["alpha"]
    assert kept["report"]["errors"] == []  # resume must not inherit the old failure


def test_finish_removes_the_recovery_record_after_a_clean_run(monkeypatch, tmp_path):
    monkeypatch.setattr(pu, "STATE_DIR", str(tmp_path))
    state_path = str(tmp_path / "run.json")
    report = pu.new_report("run", "20261206T000002")
    pu.write_json(state_path, {"phase": "draining", "report": report})
    pu.finish(report, "ok", "done", state_path, False)
    assert not Path(state_path).exists()


def test_busy_verification_marker_times_out_but_both_checks_run(monkeypatch, tmp_path):
    monkeypatch.setattr(pu, "STATE_DIR", str(tmp_path))
    waits = []
    clock = SimpleNamespace(
        monotonic=iter([0, 0, 5]).__next__, sleep=waits.append, time_ns=pu.time.time_ns
    )
    monkeypatch.setattr(pu, "time", clock)
    monkeypatch.setattr(pu, "sh", lambda argv, **kw: (int("pc:doctor" in argv), ""))
    flock = pu.fcntl.flock

    def nonblocking(lock, mode):
        # Never let a regression block the test behind our own shared lock.
        assert mode == pu.fcntl.LOCK_EX | pu.fcntl.LOCK_NB
        flock(lock, mode)

    report = pu.new_report("run", "fixture")
    with (tmp_path / "verifying.lock").open("a") as reader:
        flock(reader, pu.fcntl.LOCK_SH | pu.fcntl.LOCK_NB)
        monkeypatch.setattr(pu.fcntl, "flock", nonblocking)
        pu.verification(report, str(tmp_path))

    assert len(waits) == 1 and 0 < waits[0] < 5
    assert [(s["name"], s["status"]) for s in report["steps"]] == [
        ("verification-lock", "failed"),
        ("pc-doctor", "failed"),
        ("ready-table", "ok"),
    ]
    assert "verifying.lock" in report["steps"][0]["detail"]
    assert pu.failed_verification_note(report) == " (verification failed: pc-doctor)"


def test_notice_names_the_verification_that_failed():
    report = pu.new_report("run", "20261214T000001")
    report["verification"] = {
        "pc-doctor": {"exit": 1, "tail": ""},
        "ready-table": {"exit": 0, "tail": ""},
    }
    assert pu.failed_verification_note(report) == " (verification failed: pc-doctor)"
    report["verification"]["pc-doctor"]["exit"] = 0
    assert pu.failed_verification_note(report) == ""


class _UnitHost:
    """pc with acu-trial owned by a `docker start -a` unit, scrutiny by a `docker run --name` unit, `docker`
    a unit that is not a container's, and alpha owned by none. Units and containers keep their own state."""

    SHOW: ClassVar[dict[str, str]] = {
        "acu-trial": "LoadState=loaded\nExecStart={ path=/usr/bin/docker ; argv[]=/usr/bin/docker start -a acu-trial ; ignore_errors=no }",
        "scrutiny": "LoadState=loaded\nExecStart={ path=/bin/sh ; argv[]=/bin/sh -c exec /usr/bin/docker run --rm --name scrutiny img ; ignore_errors=no }",
        "docker": "LoadState=loaded\nExecStart={ path=/usr/bin/dockerd ; argv[]=/usr/bin/dockerd -H fd:// ; ignore_errors=no }",
    }

    def __init__(self, active, *, unit_stop_leaves_container=False):
        self.calls = []
        self.active = set(active)
        self.running = {"alpha", "acu-trial", "scrutiny", "docker"}
        self.leave = unit_stop_leaves_container

    def sh(self, argv, timeout=60, env=None, pass_fds=(), stdin_null=True):
        self.calls.append(list(argv))
        if argv[:2] == ["docker", "ps"]:
            return 0, "\n".join(sorted(self.running)) + "\n"
        if argv[:2] == ["systemctl", "show"]:
            name = argv[-1].removesuffix(".service")
            return 0, self.SHOW.get(name, "LoadState=not-found\nExecStart=")
        if argv[:2] == ["systemctl", "is-active"]:
            return (0 if argv[-1] in self.active else 3), ""
        if argv[:3] == ["sudo", "-n", "systemctl"]:
            unit = argv[4]
            name = unit.removesuffix(".service")
            if argv[3] == "stop":
                self.active.discard(unit)
                if not self.leave:
                    self.running.discard(name)
            else:
                self.active.add(unit)
                self.running.add(name)
            return 0, ""
        if argv[:2] == ["docker", "inspect"]:
            return 0, "true" if argv[-1] in self.running else "false"
        if argv[:2] == ["docker", "stop"]:
            self.running.discard(argv[-1])
        if argv[:2] == ["docker", "start"]:
            self.running.add(argv[-1])
        return 0, ""


def _calls(host, *prefix):
    return [c[len(prefix) :] for c in host.calls if c[: len(prefix)] == list(prefix)]


def test_unit_managed_containers_stop_and_return_through_their_units(monkeypatch):
    host = _UnitHost(active={"acu-trial.service", "scrutiny.service"})
    monkeypatch.setattr(pu, "sh", host.sh)
    monkeypatch.setattr(pu, "live_agent_containers", lambda names: [])
    report = pu.new_report("run", "20261214T000000")
    assert pu.stop_containers(report, False) is True
    assert host.running == set()
    assert pu.restore(report) is True
    assert _calls(host, "sudo", "-n", "systemctl", "stop") == [
        ["acu-trial.service"],
        ["scrutiny.service"],
    ]
    assert _calls(host, "sudo", "-n", "systemctl", "start") == [
        ["acu-trial.service"],
        ["scrutiny.service"],
    ]
    assert host.active == {"acu-trial.service", "scrutiny.service"}
    # alpha has no unit and `docker` is a unit whose ExecStart is not that container: docker directly
    assert _calls(host, "docker", "stop") == [
        ["-t", "30", "alpha"],
        ["-t", "30", "docker"],
    ]
    assert _calls(host, "docker", "start") == [["alpha"], ["docker"]]


def test_restore_starts_an_inactive_unit_even_when_its_container_runs(monkeypatch):
    # The drift left by the old restore: container up, declared unit inactive.
    host = _UnitHost(active=set())
    monkeypatch.setattr(pu, "sh", host.sh)
    report = pu.new_report("run", "20261214T000001")
    report["stopped_containers"] = ["acu-trial"]
    assert pu.restore(report) is True
    assert ["acu-trial.service"] in _calls(host, "sudo", "-n", "systemctl", "start")
    assert _calls(host, "docker", "start") == []


def test_a_unit_stop_that_leaves_the_container_running_falls_back_to_docker_stop(
    monkeypatch,
):
    host = _UnitHost(active={"acu-trial.service"}, unit_stop_leaves_container=True)
    monkeypatch.setattr(pu, "sh", host.sh)
    monkeypatch.setattr(pu, "live_agent_containers", lambda names: [])
    report = pu.new_report("run", "20261214T000002")
    assert pu.stop_containers(report, False) is True
    assert "acu-trial" not in host.running


def test_a_unit_that_never_brings_its_container_up_fails_the_restore(monkeypatch):
    host = _UnitHost(active=set())
    host.running.discard("acu-trial")
    monkeypatch.setattr(pu, "sh", host.sh)
    monkeypatch.setattr(pu, "wait_running", lambda name, seconds=60: False)
    report = pu.new_report("run", "20261214T000003")
    report["stopped_containers"] = ["acu-trial"]
    assert pu.restore(report) is False
    assert report["errors"][-1]["code"] == "restore-failed"


def test_a_failed_unit_lookup_fails_the_stop_and_the_restore_closed(monkeypatch):
    host = _UnitHost(active={"acu-trial.service"})
    real = host.sh

    def broken_show(argv, **kw):
        if argv[:2] == ["systemctl", "show"]:
            return 1, "Failed to connect to bus"
        return real(argv, **kw)

    monkeypatch.setattr(pu, "sh", broken_show)
    monkeypatch.setattr(pu, "live_agent_containers", lambda names: [])
    report = pu.new_report("run", "20261214T000004")
    assert pu.stop_containers(report, False) is False
    assert report["errors"][-1]["code"] == "container-stop-failed"
    assert _calls(host, "docker", "stop") == []
    report["stopped_containers"] = ["acu-trial"]
    assert pu.restore(report) is False
    assert report["errors"][-1]["code"] == "restore-failed"


def test_an_unreadable_container_state_after_a_unit_stop_is_not_taken_as_stopped(
    monkeypatch,
):
    host = _UnitHost(active={"acu-trial.service"})
    real = host.sh

    def unreadable(argv, **kw):
        if argv[:2] == ["docker", "inspect"]:
            return 1, "Cannot connect to the Docker daemon"
        return real(argv, **kw)

    monkeypatch.setattr(pu, "sh", unreadable)
    monkeypatch.setattr(pu, "live_agent_containers", lambda names: [])
    report = pu.new_report("run", "20261214T000005")
    pu.stop_containers(report, False)
    assert ["-t", "30", "acu-trial"] in _calls(host, "docker", "stop")


class _Nights(_Host):
    """pc over several nights: run_update, finish, restore, the recovery and the pause are the real code."""

    def __init__(self, monkeypatch, tmp_path):
        super().__init__()
        _patch_run(monkeypatch, tmp_path, self)
        self.dir, self.updates, self.fail, self.during = tmp_path, 0, set(), None
        self.notices, self.boot = [], "boot-1"
        self.reboot = {"required": False, "marker": False, "kernel_mismatch": False}
        self.found = {
            "relevant": [{"name": "runc"}],
            "reboot": self.reboot,
            "total_pending": 1,
        }
        monkeypatch.setenv("OMARCHY_UPDATE_LOCK_FD", "3")
        monkeypatch.setattr(pu, "OMARCHY_STATE", str(tmp_path / "omarchy"))
        monkeypatch.setattr(pu, "detect", lambda *a, **k: self.found)
        monkeypatch.setattr(pu, "reboot_state", lambda *a: self.reboot)
        monkeypatch.setattr(pu, "slot_units", lambda: [])
        monkeypatch.setattr(pu, "read_boot_id", lambda: self.boot)
        monkeypatch.setattr(pu, "verification", self.verify)
        real = open
        monkeypatch.setattr(
            pu,
            "open",
            lambda p, *a, **k: (
                io.StringIO(self.boot) if "boot_id" in str(p) else real(p, *a, **k)
            ),
            raising=False,
        )

    def verify(self, report, checkout):
        report["verification"] = {
            "pc-doctor": {"exit": int("doctor" in self.fail), "tail": ""}
        }

    def sh(self, argv, timeout=60, env=None, pass_fds=(), stdin_null=True):
        if argv[0] == "omarchy-update":
            self.updates += 1
            if self.during:
                self.during()
            return int("update" in self.fail), ""
        if argv[-1] == "reboot" and self.fail & {"reboot", "systemctl"}:
            signal.raise_signal(signal.SIGTERM)  # while systemctl returns
            return (143, "") if "systemctl" in self.fail else (0, "")
        if argv[-1] == "is-system-running":
            return (1, "stopping\n") if "reboot" in self.fail else (0, "running\n")
        if argv[:2] == ["docker", "start"] and "restore" in self.fail:
            return 1, "docker is stopping"
        if pu.NOTIFY in argv:
            self.notices.append(argv[-1])
            return int("notify" in self.fail), ""
        return super().sh(argv, timeout)

    def night(self):
        """A scheduled run 21 hours after the last report. Returns how many updates (snapshots) it started."""
        last, before = self.dir / "last-report.json", self.updates
        if last.exists():
            pu.os.utime(last, (pu.time.time() - 21 * 3600,) * 2)
        pu.cmd_run(_run_args(scheduled=True))
        return self.updates - before

    def saved(self):
        return json.loads((self.dir / "detect.json").read_text())

    def last(self):
        return pu.last_report()

    def hard_stop(self):
        """A night whose update is cut by SIGKILL or a power cut: run.json is left behind, and no report."""
        disk = []

        def killed():
            disk.append((self.dir / "run.json").read_text())
            raise KeyboardInterrupt

        self.during = killed
        self.night()
        self.during = None
        (self.dir / "last-report.json").unlink()
        (self.dir / "run.json").write_text(disk[0])


@pytest.fixture
def pc(monkeypatch, tmp_path):
    return _Nights(monkeypatch, tmp_path)


def test_a_failed_update_pauses_until_a_run_by_hand_updates(pc):
    pc.fail = {"update"}
    assert pc.night() == 1
    assert "paused" in pc.notices[-1]
    assert [pc.night(), pc.night()] == [0, 0]
    pc.fail = {"update", "notify"}
    pu.cmd_run(_run_args())  # by hand, fails again
    assert pc.night() == 0
    pc.fail = set()
    assert pu.cmd_run(_run_args()) == pu.EXIT_OK
    assert "paused" not in pc.notices[-1]
    assert pc.night() == 1


@pytest.mark.parametrize(
    "fail", [{"doctor"}, {"restore"}, {"notify"}, {"doctor", "notify"}]
)
def test_a_good_update_never_pauses(pc, fail):
    pc.fail = fail
    assert pc.night() == 1
    assert "paused" not in pc.notices[-1]
    pc.fail = set()
    pc.night()  # after a failed restore this one only retries the restore
    assert pu.pause_note(pc.last()) == ""
    assert pc.night() == 1


def test_a_hard_stop_during_the_update_is_recovered_without_an_update_and_pauses(pc):
    pc.hard_stop()
    assert pc.night() == 0  # only recovers
    assert pc.last()["errors"][0]["code"] == "update-failed"
    assert pu.update_status(pc.last()) is None
    assert not (pc.dir / "run.json").exists()
    assert "paused" in pc.notices[-1]
    assert [pc.night(), pc.night()] == [0, 0]


@pytest.mark.parametrize("refused", [{"scheduled": True}, {}, {"dry_run": True}])
def test_a_refused_run_after_a_hard_stop_does_not_lose_the_pause(
    pc, monkeypatch, refused
):
    """run.json is the only evidence that the update was cut off."""
    pc.hard_stop()
    with monkeypatch.context() as patch:
        patch.setattr(pu, "preflight", lambda report, mode: False)
        assert pu.cmd_run(_run_args(**refused)) == pu.EXIT_REFUSED
    assert [pc.night(), pc.night(), pc.night()] == [0, 0, 0]
    assert "paused" in pc.notices[-1]


@pytest.mark.parametrize("fail", [{"reboot"}, {"reboot", "systemctl"}])
def test_a_signal_while_the_reboot_starts_is_not_a_failed_run(pc, fail):
    """#1354, the shape of pc's report 20261209T214051: the restart itself sends SIGTERM to the run."""
    pc.reboot.update(required=True, marker=True)
    pc.fail = fail
    assert pc.night() == 1
    assert [
        "docker",
        "start",
        "alpha",
    ] not in pc.calls  # resume does that after the boot
    assert pc.notices == []
    pc.reboot.update(required=False, marker=False)
    pc.fail, pc.boot = set(), "boot-2"
    pu.cmd_resume(None)
    assert ["docker", "start", "alpha"] in pc.calls
    assert (pc.last()["outcome"], pc.last()["errors"]) == ("ok", [])
    assert pc.night() == 1


def test_a_signal_that_stops_the_reboot_command_restores(pc):
    pc.reboot.update(required=True, marker=True)
    pc.fail = {"systemctl"}
    pc.night()
    assert ["docker", "start", "alpha"] in pc.calls
    assert pc.last()["errors"][0]["code"] == "reboot-failed"


def test_a_restart_that_changes_nothing_is_not_repeated_every_30_minutes(pc):
    pc.reboot.update(required=True, kernel_mismatch=True)
    pc.night()
    pc.boot = "boot-2"
    pu.cmd_resume(None)
    assert pc.last()["errors"][0]["code"] == "reboot-ineffective"
    pu.cmd_run(_run_args(scheduled=True))
    assert len([c for c in pc.calls if c[-1] == "reboot"]) == 1


HELD = "the boot image has no disk key"


def test_a_held_restart_alone_stops_nothing(pc, capsys):
    pc.found["relevant"] = []
    pc.reboot.update(required=True, kernel_mismatch=True, held=HELD)
    assert pc.night() == 0
    assert not [c for c in pc.calls if "stop" in c or "reboot" in c]
    assert f"restart needed, held: {HELD}" in capsys.readouterr().out


@pytest.mark.parametrize("held_at_start", [HELD, ""])
def test_a_no_right_before_the_restart_updates_but_does_not_restart(
    pc, monkeypatch, held_at_start
):
    pc.reboot.update(required=True, kernel_mismatch=True, held=held_at_start)
    monkeypatch.setattr(pu, "reboot_state", lambda *a: {**pc.reboot, "held": HELD})
    assert pc.night() == 1
    assert not [c for c in pc.calls if "reboot" in c]
    assert ["docker", "start", "alpha"] in pc.calls
    assert f"restart needed, held: {HELD}" in pc.notices[-1]


class _Boot:
    """pc's answers to the kernel test and the gate. `proof` is the exit code and output of RESTART_PROOF."""

    def __init__(self, monkeypatch, tmp_path):
        self.owned, self.pacman_error = {"new"}, ""
        self.disks, self.proof = "/dev/x2 crypto_LUKS\n/dev/x \n", (0, "")
        for release in ("old", "new"):
            (tmp_path / "modules" / release).mkdir(parents=True)
        monkeypatch.setattr(pu, "MODULES_DIR", str(tmp_path / "modules"))
        monkeypatch.setattr(pu, "OMARCHY_STATE", str(tmp_path))
        monkeypatch.setattr(pu, "sh", self.sh)

    def sh(self, argv, timeout=60, **kw):
        if "pacman" in argv:
            if self.pacman_error:
                return 1, self.pacman_error
            owned = Path(argv[-1]).parent.name in self.owned
            return (0, "owned") if owned else (1, f"error: No package owns {argv[-1]}")
        if argv[0] == "lsblk":
            return 0, self.disks
        if "unshare" in argv:
            assert argv[-2:] == ["new", "/dev/x2"]
            return self.proof
        return 0, "/dev/mapper/root\n"


@pytest.fixture
def boot(monkeypatch, tmp_path):
    return _Boot(monkeypatch, tmp_path)


@pytest.mark.parametrize(
    ("running", "marker", "error", "mismatch", "required"),
    [
        ("new", False, "", False, False),
        ("old", False, "", True, True),
        ("new", True, "", False, True),
        ("old", False, "error: could not open database", None, False),
        ("old", True, "error: could not open database", None, True),
    ],
)
def test_when_a_restart_is_needed(
    boot, monkeypatch, tmp_path, running, marker, error, mismatch, required
):
    monkeypatch.setattr(pu.os, "uname", lambda: argparse.Namespace(release=running))
    if marker:
        (tmp_path / "reboot-required").touch()
    boot.pacman_error = error
    state = pu.reboot_state(NOW)
    assert (state["kernel_mismatch"], state["required"]) == (mismatch, required)
    assert bool(state["held"]) is (required and bool(error))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({}, ""),
        ({"owned": {"old", "new"}}, "which kernel"),
        ({"owned": set()}, "which kernel"),
        ({"pacman_error": "locked"}, "which kernel"),
        ({"disks": ""}, "which disk"),
        ({"disks": "/dev/x crypto_LUKS\n/dev/y crypto_LUKS\n"}, "which disk"),
        ({"proof": (1, f"{HELD}\n")}, HELD),
        ({"proof": (1, "")}, "exit 1"),
        ({"proof": (124, "")}, "exit 124"),
    ],
)
def test_pc_may_restart_alone_only_with_every_proof(boot, change, reason):
    vars(boot).update(change)
    held = pu.restart_held()
    assert reason in held and bool(held) is bool(reason)


OPTIONS = "cryptdevice=PARTUUID=pc:root:allow-discards root=/dev/mapper/root rw"
SNAPSHOT = f"cmdline: {OPTIONS} rootflags=subvol=/29"
# The shape of pc's own file on 25 December 2026, with the key in its boot image.
LIMINE = f"""### Read more
timeout: 1
default_entry: 2
hash_mismatch_panic: no

/+Omarchy
comment: machine-id=1 order-priority=50
  //linux-omarchy
  comment: Kernel version: new
  protocol: efi
  path: boot():/EFI/Linux/omarchy.efi#5b87
  cmdline: {OPTIONS} rd.luks.key=1=/crypto_keyfile.bin quiet

     //Snapshots
     ///29 │ 2026-12-25 02:01:19
     ////linux-omarchy
     protocol: efi
     path: boot():/1/limine_history/omarchy.efi_sha256_1#0273
     {SNAPSHOT}

/EFI fallback
protocol: efi
path: boot():/EFI/BOOT/BOOTX64.EFI
"""
STUBS = {
    "bootctl": f'printf "  Version: new\\n  Cmdline: {OPTIONS}\\n"',
    "findfs": '[ "$1" = PARTUUID=pc ] && echo "$DISK"',
    "b2sum": 'cat >/dev/null; echo "5b87  -"',
    "mount": "",
    "lsinitcpio": "mkdir -p hooks; touch hooks/encrypt crypto_keyfile.bin",
    "cryptsetup": "",
}


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ("", "", ""),
        ("#5b87", "", ""),
        ("  cmdline:", "\tKERNEL_CMDLINE:", ""),
        ("default_entry: 2", "default_entry: 4", "does not start this boot image"),
        ("default_entry: 2", "default_entry: 1", "folder"),
        ("default_entry: 2", "default_entry: 9", "exactly one path"),
        ("default_entry: 2", "default_entry: Omarchy", "fixed number"),
        ("default_entry: 2\n", "", "fixed number"),
        ("timeout: 1", "timeout: 1\ndefault_entry: 4", "two lines"),
        ("timeout: 1", "timeout: 1\n\tRemember_Last_Entry: yes", "fixed number"),
        ("timeout: 1", "timeout: no", "timeout"),
        ("timeout: 1\n", "", "timeout"),
        ("/+Omarchy", "/Omarchy", "does not start this boot image"),
        ("/+Omarchy", "/+Omarchy\n//Other\nprotocol: efi\npath: x", "does not start"),
        ("  //linux-omarchy\n", "  ///linux-omarchy\n", "without a parent"),
        ("omarchy.efi#5b87", "old.efi#5b87", "does not start this boot image"),
        ("#5b87", "#0273", "checksum is old"),
        ("path: boot():/EFI/Linux", "path: x\npath: boot():/EFI/Linux", "one path"),
        ("  protocol: efi\n", "", "a protocol"),
        ("/EFI fallback\nprotocol: efi", "/x\nprotocol: bios", "may hide"),
        ("/EFI fallback", "/x\nif_arch: aarch64", "may hide"),
        ("timeout: 1", "${A}=1\ntimeout: 1", "macros"),
        (SNAPSHOT, f"{SNAPSHOT}\n\tkernel_cmdline: quiet", "exactly one disk"),
        (SNAPSHOT, f"{SNAPSHOT}\n\tCmdline: quiet", "exactly one disk"),
        (SNAPSHOT, f"{SNAPSHOT} cryptkey=rootfs:/x", "somewhere else"),
        (SNAPSHOT, SNAPSHOT.replace("=pc:", "=other:"), "another disk"),
        (SNAPSHOT, SNAPSHOT.replace(": ", ": quiet # "), "quotes or a comment"),
        (SNAPSHOT, f'{SNAPSHOT} x="a b"', "quotes or a comment"),
        (SNAPSHOT, SNAPSHOT + " x" * 2000, "too long"),
        ("timeout: 1", "timeout: 1\n\0", "damaged"),
        ("b2sum", "exit 1", "cannot be computed"),
        ("ls", "exit 1", "boot variables"),
        ("ls", "", "boot variables"),
        (SNAPSHOT, SNAPSHOT.replace(":root:", ":cryptroot:"), "another name"),
        (SNAPSHOT, SNAPSHOT.replace("root=/dev/mapper/root", ""), "another name"),
        (SNAPSHOT, f"{SNAPSHOT} root=/dev/sda2", "another name"),
        ("file", "boot/EFI/limine/limine.conf", "one limine.conf"),
        ("file", "boot/limine/Limine.conf", "one limine.conf"),
        ("file", "efivars/LoaderEntryOneShot-4a67", "its own entry"),
        ("file", "efivars/BootNext-8be4", "its own entry"),
        ("file", "efivars/LoaderConfigTimeoutOneShot-4a67", "its own entry"),
    ],
)
def test_the_restart_proof_reads_limine_conf_as_limine_does(tmp_path, old, new, reason):
    """Runs the real shell text; only the paths and the programs that need pc are replaced."""
    text = LIMINE
    if old == "file":
        (tmp_path / new).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / new).touch()
    elif old not in ("b2sum", "ls"):
        assert old in LIMINE
        text = LIMINE.replace(old, new, 1)
    for folder in ("bin", "mnt", "efivars", "boot/EFI/Linux"):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
    stubs = STUBS | ({old: new} if old in ("b2sum", "ls") else {})
    for name, body in stubs.items():
        (tmp_path / "bin" / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / "bin" / name).chmod(0o755)
    disk = tmp_path / "disk"
    for file in ("disk", "boot/EFI/Linux/omarchy.efi", "efivars/LoaderInfo-4a67"):
        (tmp_path / file).touch()
    (tmp_path / "boot/limine.conf").write_text(text, encoding="utf-8")
    proof = pu.RESTART_PROOF
    for path in ("/sys/firmware/efi/efivars", "/boot", "/mnt"):
        proof = proof.replace(path, str(tmp_path / Path(path).name))
    env = {"PATH": f"{tmp_path}/bin:{os.environ['PATH']}", "DISK": str(disk)}
    done = subprocess.run(
        ["sh", "-c", proof, "sh", "new", str(disk)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert reason in done.stdout, done
    assert (done.returncode, done.stderr) == (1 if reason else 0, "")
    assert bool(done.stdout) is bool(reason)


def test_an_unknown_kernel_keeps_the_age_of_an_owed_restart(boot, monkeypatch):
    monkeypatch.setattr(pu.os, "uname", lambda: argparse.Namespace(release="old"))
    owed = pu.reboot_state(NOW)
    boot.pacman_error = "timed out"
    unknown = pu.reboot_state(NOW + HOUR, owed)
    assert unknown["pending_since_epoch_s"] is None
    boot.pacman_error = ""
    assert pu.reboot_state(NOW + 2 * HOUR, unknown)["pending_since_epoch_s"] == NOW
    boot.owned = {"old"}
    assert pu.reboot_state(NOW, owed)["mismatch_since_epoch_s"] is None


def test_doctor_names_the_held_restart_and_the_last_deferral():
    reboot = {"required": True, "pending_since_epoch_s": NOW - 25 * HOUR, "held": HELD}
    deferral = {"epoch_s": NOW - 3 * HOUR, "detail": "busy guests: beta (claude 3h)"}
    problems = pu.evaluate_state(_state(reboot=reboot, deferral=deferral), NOW)
    assert problems[0] == f"restart needed, held: {HELD} (for 25h)"
    assert "3h ago: busy guests: beta (claude 3h)" in problems[1]
    assert pu.evaluate_state(_state(deferral=deferral), NOW) == []
    assert pu.evaluate_state(_state(reboot=reboot), NOW, running=True) == []
    owed = _state(reboot={**reboot, "held": ""})
    assert pu.evaluate_state(owed, NOW, running=True)  # only a hold is excused


@pytest.mark.parametrize("kind", ["refused", "busy", "reboot-only"])
def test_a_run_by_hand_without_an_update_keeps_the_pause(pc, monkeypatch, kind):
    pc.fail = {"update"}
    pc.night()
    pc.fail, updates = set(), pc.updates
    with monkeypatch.context() as patch:
        if kind == "refused":
            patch.setattr(pu, "preflight", lambda report, mode: False)
        elif kind == "busy":
            patch.setattr(
                pu, "drain", lambda r, cap, stop: pu.fail(r, "drain-cap", "") or False
            )
        else:
            patch.setitem(pc.found, "relevant", [])
            pc.reboot.update(required=True, marker=True)
        pu.cmd_run(_run_args())
        if kind == "reboot-only":
            pc.reboot.update(required=False, marker=False)
            pc.boot = "boot-2"
            pu.cmd_resume(None)
    assert pc.updates == updates
    assert "paused" in pc.notices[-1]
    assert pc.night() == 0


@pytest.mark.parametrize("text", ["", "{", "null", "[]"])
def test_an_unreadable_last_report_pauses(pc, text):
    """Intended: it may be the report of a failed update. A run by hand replaces it."""
    (pc.dir / "last-report.json").write_text(text)
    assert pc.night() == 0
    pu.cmd_run(_run_args())
    assert pc.night() == 1


def test_a_missing_last_report_does_not_pause(pc):
    """Intended: no run has finished on this machine yet."""
    assert pc.night() == 1


REPORTS = json.loads(
    (ROOT / "tests/fixtures/pc_update_reports.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("stored", REPORTS, ids=lambda r: r["run_id"])
def test_the_reports_stored_on_pc(pc, stored):
    """All 14 reports of 6 to 21 December 2026. Only 8 December pauses: cut off before its update step was recorded."""
    report = {
        "outcome": stored["outcome"],
        "steps": [
            dict(zip(("name", "status"), s.split("="), strict=True))
            for s in stored["steps"]
        ],
        "errors": [{"code": c, "detail": ""} for c in stored["errors"]],
    }
    pu.write_json(str(pc.dir / "last-report.json"), report)
    assert (pc.night() == 0) is (stored["run_id"] == "20261208T020002")


def test_the_command_in_the_notice_starts_an_unscheduled_run(tmp_path):
    """Runs the real task with a fake ssh, so the text cannot go stale."""
    assert "replaces the only snapshot" in pu.pause_note(None)
    command = pu.pause_note(None).split("`")[1].split()
    assert command[:2] == ["mise", "run"]
    assert len(command) == 3  # no flags: the task would read them through mise only
    ssh = tmp_path / "ssh"
    ssh.write_text(f'#!/bin/sh\necho "$@" >>{tmp_path}/calls\n')
    ssh.chmod(0o755)
    task = ROOT / "tasks" / command[2].replace(":", "/")
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)}
    subprocess.run(["bash", str(task)], env=env, check=True, stdin=subprocess.DEVNULL)
    call = (tmp_path / "calls").read_text().splitlines()[-1]
    assert "omarchy-update-lock run" in call
    assert call.endswith(" - run --drain-cap-minutes 30")


def test_a_restart_whose_effect_is_unknown_also_waits(pc):
    pc.reboot.update(required=True, marker=True)
    pc.night()
    pc.reboot.update(required=False, marker=False, kernel_mismatch=None)
    pc.boot = "boot-2"
    pu.cmd_resume(None)
    assert pc.last()["errors"][0]["code"] == "reboot-ineffective"


def test_a_dry_run_does_not_replace_the_last_deferral(pc, monkeypatch):
    monkeypatch.setattr(
        pu,
        "live_agent_containers",
        lambda names, tabs, **kw: [{"container": "beta", "agents": ["claude"]}],
    )
    monkeypatch.setattr(pu, "record_deferral", lambda *a: pytest.fail("recorded"))
    pu.cmd_run(_run_args(scheduled=True, dry_run=True))


@pytest.mark.parametrize(
    ("last", "running", "red"),
    [
        (
            {
                "outcome": "failed",
                "steps": [{"name": "omarchy-update", "status": "failed"}],
            },
            False,
            True,
        ),
        (
            {
                "outcome": "failed",
                "steps": [{"name": "omarchy-update", "status": "failed"}],
            },
            True,
            False,
        ),
        (
            {
                "outcome": "failed",
                "steps": [{"name": "omarchy-update", "status": "ok"}],
            },
            False,
            False,
        ),
        ("", False, True),
        ("verifying", False, True),
        (None, False, False),
    ],
)
def test_the_doctor_row_shows_the_pause(monkeypatch, tmp_path, last, running, red):
    """Read on pc itself. Not while a run works: its own verification runs this row."""
    spec = importlib.util.spec_from_file_location(
        "dc", ROOT / "tasks/py/doctor_checks.py"
    )
    assert spec is not None and spec.loader is not None
    dc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dc)
    state = tmp_path / ".local/state/dotfiles-v2/pc-update"
    state.mkdir(parents=True)
    held = {"required": True, "pending_since_epoch_s": 0, "held": HELD}
    (state / "detect.json").write_text(json.dumps(_state(reboot=held)))
    if last is not None:
        (state / "last-report.json").write_text(
            last if isinstance(last, str) else json.dumps(last)
        )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MISE_ENV", "linux,pc")
    monkeypatch.setattr(dc, "_live_host_skipped", lambda: False)
    if running:
        (state / "run.json").write_text("{}")
        monkeypatch.setattr(pu, "STATE_DIR", str(state))

        def verify(*args, **kwargs):
            assert not dc.check_pc_updates_current(ROOT)
            return 0, ""

        monkeypatch.setattr(pu, "sh", verify)
        pu.verification(pu.new_report("run", "fixture"), str(tmp_path))
        # The same PID is alive after verification. A stale marker must not hide the reboot.
        (state / "verifying.json").write_text(str(os.getpid()))
    found = dc.check_pc_updates_current(ROOT)
    assert any(pu.pause_note(None) in line for line in found) is red
    assert any(HELD in line for line in found)


def test_report_transport_failure_after_a_good_detector(monkeypatch, tmp_path):
    from tasks_py_loader import load_module

    dc = load_module("doctor_checks")
    monkeypatch.setattr(dc, "_live_host_skipped", lambda: False)
    monkeypatch.delenv("MISE_ENV", raising=False)
    ssh = tmp_path / "ssh"
    ssh.write_text(
        '#!/bin/sh\ncase "$*" in *detect.json*) echo \''
        + json.dumps(_state(generated_epoch_s=int(dc.time.time())))
        + "' ;; *) echo '{}'; exit 255 ;; esac\n"
    )
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert (
        "cannot read the latest update report" in dc.check_pc_updates_current(ROOT)[0]
    )


# Read on pc with `docker inspect` and `/exec/<id>/json`: pc-hub-caddy's health check, and an agent's `docker exec`.
HEALTH_TEST = "wget -qO- http://127.0.0.1:8880/healthz >/dev/null || exit 1"
HEALTHCHECK = {"Test": ["CMD-SHELL", HEALTH_TEST], "Interval": 30000000000}


def _exec(entrypoint, *arguments, exit_code=None):
    return {
        "Running": exit_code is None,
        "ExitCode": exit_code,
        "ProcessConfig": {
            "tty": False,
            "entrypoint": entrypoint,
            "arguments": list(arguments),
            "privileged": False,
        },
    }


HEALTH_EXEC = _exec("/bin/sh", "-c", HEALTH_TEST)
SESSION_EXEC = _exec("mise", "doctor", "project", "--json")


class _Guests:
    """Docker's answers about the guests `alpha` and `beta`; `top` fails without a pid column, as the real one does."""

    def __init__(self, inner):
        self.inner, self.execs, self.procs, self.broken = inner, {}, {}, set()
        self.health = HEALTHCHECK
        self.foreground = {}

    def sh(self, argv, timeout=60, **kw):
        name = argv[-1]
        if argv[:3] == ["docker", "container", "inspect"]:
            if (name, "inspect") in self.broken:
                return 1, "Cannot connect to the Docker daemon"
            # On pc, .Id falls back to the raw map, which omits the default Shell.
            if "{{json .Id}}" in argv[4] and "{{json .Config.Shell}}" in argv[4]:
                return 1, 'map has no entry for key "Shell"'
            ids = [f"{name[0]}{n:063x}" for n in range(len(self.execs.get(name, [])))]
            return 0, json.dumps([ids or None, self.health, None, name[0] * 64]) + "\n"
        if argv[0] == "curl":
            eid = argv[-1].split("/")[-2]
            name = {"a": "alpha", "b": "beta"}[eid[0]]
            answer = self.execs[name][int(eid[1:], 16)]
            return (0, json.dumps(answer)) if answer else (7, "curl: (7) refused")
        if argv[:2] == ["docker", "top"]:
            name = argv[2]
            if "pid" not in argv[-1].split(",") or (name, "top") in self.broken:
                return 1, "Couldn't find PID field in ps output"
            rows = ["tailscaled --tun=userspace-networking", *self.procs.get(name, [])]
            return 0, "PID ELAPSED SID TPGID COMMAND\n" + "".join(
                f" {12 + n} {60 * 60 * n} {12 + n} {self.foreground.get(12 + n, -1)} {r}\n"
                for n, r in enumerate(rows)
            )
        return self.inner(argv, timeout=timeout, **kw)


@pytest.fixture
def guests(pc, monkeypatch):
    fake = _Guests(pc.sh)
    monkeypatch.setattr(pu, "sh", fake.sh)
    return fake


SSH = "/x/tailscaled be-child ssh --login-shell=/bin/bash --uid=1000"


@pytest.mark.parametrize(
    ("execs", "procs", "broken", "why"),
    [
        ([], [], set(), None),
        ([], ["/usr/bin/vim /home/dev/.claude/notes"], set(), None),
        ([], ["claude --resume"], set(), ["claude 1h"]),
        ([], ["claude", "claude"], set(), ["claude 2h"]),
        ([], ["codex app-server --listen x"], set(), ["codex app-server 1h"]),
        ([], ["node /opt/bin/codex", "agy -i x"], set(), ["agy 2h", "codex 1h"]),
        ([], ["node /x/zcode-app-cli/bin/zcode.js"], set(), ["zcode 1h"]),
        ([], ["node /x/vendor/zcode.cjs"], set(), ["zcode 1h"]),
        ([], ["node /x/vendor/zcode.mjs"], set(), ["zcode 1h"]),
        ([], ["zcode-cli"], set(), ["zcode 1h"]),
        ([], ["/x/bin/opencode serve --service"], set(), None),
        ([], ["opencode run x", "opencode serve --service"], set(), ["opencode 1h"]),
        ([SESSION_EXEC, SESSION_EXEC], [], set(), ["exec session"]),
        ([HEALTH_EXEC], [], set(), None),
        ([HEALTH_EXEC, SESSION_EXEC], [], set(), ["exec session"]),
        ([_exec("bash", exit_code=0)], [], set(), None),
        ([{"message": "No such exec instance: 40"}], [], set(), None),
        ([None], [], set(), ["exec session"]),
        ([], [SSH], set(), ["ssh session 1h"]),
        ([], [], {("beta", "top")}, ["unreadable"]),
        ([], [], {("beta", "inspect")}, ["unreadable"]),
    ],
)
def test_what_makes_a_guest_busy(guests, execs, procs, broken, why):
    guests.execs, guests.procs, guests.broken = {"beta": execs}, {"beta": procs}, broken
    expected = [{"container": "beta", "agents": why}] if why else []
    assert pu.live_agent_containers(["alpha", "beta"]) == expected


@pytest.mark.parametrize(
    "next_state", ["unchanged", "started", "unreadable", "missing-exit"]
)
def test_created_exec_must_still_have_no_process_on_a_second_read(
    guests, monkeypatch, next_state
):
    created = {**SESSION_EXEC, "Running": False, "Pid": 0}
    guests.execs["beta"] = [created]
    waits = []

    def between_reads(seconds):
        waits.append(seconds)
        if next_state == "started":
            guests.execs["beta"] = [{**SESSION_EXEC, "Pid": 12}]
        elif next_state == "unreadable":
            guests.execs["beta"] = [None]
        elif next_state == "missing-exit":
            created.pop("ExitCode")

    monkeypatch.setattr(pu.time, "sleep", between_reads)
    busy = pu.live_agent_containers(["beta"])
    assert waits == [2]
    assert bool(busy) == (next_state != "unchanged")


def test_a_failed_docker_ps_is_not_an_empty_list(monkeypatch):
    monkeypatch.setattr(pu, "sh", lambda argv, **kw: (1, "Cannot connect"))
    assert pu.guest_names() is None


@pytest.mark.parametrize("extra", ["none", "exited", "server-gone"])
def test_unknown_connections_do_not_hide_a_readable_docker_exec(monkeypatch, extra):
    # The mix on pc includes an unnamed peer, a missing peer and remote dial-stdio.
    rows = [
        "u_str ESTAB 0 0 /run/docker.sock 1 * 2",
        "u_str ESTAB 0 0 * 2 /run/docker.sock 1",
        "u_str ESTAB 0 0 /run/docker.sock 3 * 4",
        "u_str ESTAB 0 0 /run/docker.sock 5 * 6",
        'u_str ESTAB 0 0 * 6 /run/docker.sock 5 users:(("docker",pid=91,fd=9))',
        "u_str ESTAB 0 0 /var/run/docker.sock 7 * 8",
        'u_str ESTAB 0 0 * 8 /var/run/docker.sock 7 users:(("docker",pid=92,fd=3))',
    ]
    if extra == "exited":
        rows.extend(
            [
                "u_str ESTAB 0 0 /run/docker.sock 9 * 10",
                'u_str ESTAB 0 0 * 10 /run/docker.sock 9 users:(("docker",pid=93,fd=5))',
            ]
        )
    elif extra == "server-gone":
        rows.append("u_str ESTAB 0 0 * 10 /run/docker.sock 9")

    def arguments(path, mode):
        assert mode == "rb"
        if path == "/proc/91/cmdline":
            return io.BytesIO(b"docker\0system\0dial-stdio\0")
        if path == "/proc/93/cmdline":
            raise FileNotFoundError
        assert path == "/proc/92/cmdline"
        return io.BytesIO(b"docker\0exec\0-it\0beta\0bash\0-s\0")

    monkeypatch.setattr(pu, "open", arguments, raising=False)
    monkeypatch.setattr(pu, "sh", lambda *a, **kw: (0, "\n".join(rows)))
    assert pu.docker_clients() == (
        [["beta", "bash", "-s"]],
        3 if extra == "none" else 4,
    )


def _tab(status="idle", **changes):
    identity = {"tool": "codex", "pid": 13, "turn": 2, "created_ms": 8000}
    return {**identity, "status": status, "covered": True, "command": [], **changes}


def test_absent_core_does_not_get_started_by_a_read(monkeypatch):
    def no_listener(argv, **kwargs):
        assert "/proc/net/unix" in argv[-1]
        return 1, ""

    monkeypatch.setattr(pu, "sh", no_listener)
    assert pu.herdr_agents("a" * 64) == {}
    busy, targets = pu.nightly_guests(pu.new_report("plan", "20261228T020000"), {}, [])
    assert not targets and "unreadable" in pu.busy_text(busy)


@pytest.mark.parametrize(
    "case", ["covered", "old", "stale", "attached", "no-status", "shell"]
)
def test_only_private_live_resume_records_cover_local_tabs(pc, monkeypatch, case):
    # Exercise the installed doctor's logic against a private registry and fake hc.
    monkeypatch.setenv("XDG_STATE_HOME", str(pc.dir))
    monkeypatch.delenv("HC_SESSION", raising=False)
    root = pc.dir / "herdr-core/default"
    root.mkdir(parents=True, mode=0o700)
    cid = "b" * 64
    viewer = case == "attached"
    command = (
        ["herdr-resume", "attach", cid, "t5", "claude"]
        if viewer
        else ["herdr-resume", "exec", "claude", "--resume", "private-session"]
    )
    row = {"address": "t1", "pid": 3, "keep": True}
    if case != "old":
        row["resume"] = {"words": {"3": {"record": {"argv": command}}}}
    (root / "terminals.json").write_text(json.dumps({"terminals": {"1": row}}))
    monkeypatch.setattr(pu, "HC_BIN", str(pc.dir))
    (pc.dir / "herdr-resume").symlink_to(
        ROOT / "unix/home/.gemini/config/hooks/herdr-resume.py"
    )

    def hc(scope, *args, **kw):
        name = "herdr-resume" if viewer else "claude-code"
        if case == "shell":
            name = None
        tab = {"address": "t1", "state": "live", "agent": name}
        if args == ("ls",):
            return {"terminals": [{"address": "other/t3"}, tab]}
        assert not scope and args == ("get", "t1")
        return {
            **tab,
            "pid": 4 if case == "stale" else 3,
            "created_ms": 7,
            "turn": 0,
            "status": None
            if viewer or case == "no-status"
            else {"state": "idle", "app": "claude-code"},
            "argv": command
            if viewer
            else ["docker", "exec", "-it", "-u", "dev", "beta", "claude"],
        }

    monkeypatch.setattr(pu, "hc", hc)
    agent = pu.herdr_agents()["t1"]
    if viewer:
        assert agent["viewer"] == cid + "/t5"
        assert agent["command"][-3:] == ["hc", "attach", "t5"]
        return
    assert agent["command"] == ["beta", "claude"]
    report = pu.new_report("plan", "20270101T053000")
    held, _ = pu.nightly_guests(report, {}, [])
    assert bool(held) == (case in {"stale", "no-status"})
    assert agent["covered"] == (case in {"covered", "no-status"})
    assert "private-session" not in json.dumps([report, held])


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ("", []),
        ("exec", ["exec session"]),
        ("same-command", ["codex pid 13 1h", "exec session"]),
        ("daemon", ["codex app-server pid 14 2h"]),
        ("ssh", ["ssh session pid 14 2h"]),
        ("other-pid", ["codex pid 13 1h", "exec session"]),
    ],
)
def test_docker_tab_exempts_only_its_own_exec_and_pid(guests, extra, expected):
    cmd = ["bash", "-lc", "exec codex --no-daemon"]
    entry = {**_exec(*cmd), "Pid": 13 if extra != "other-pid" else 87}
    guests.execs["beta"] = [HEALTH_EXEC, entry]
    guests.procs["beta"] = ["codex --no-daemon"]
    if extra == "same-command":
        guests.execs["beta"].append({**entry, "Pid": 19})
    if extra == "exec":
        guests.execs["beta"].append(SESSION_EXEC)
    if extra in ("daemon", "ssh"):
        guests.procs["beta"].append(SSH if extra == "ssh" else "codex app-server")
    tabs = {"t4": _tab(command=["beta", *cmd])}
    found = pu.live_agent_containers(["beta"], tabs)
    assert found == ([{"container": "beta", "agents": expected}] if expected else [])


def test_guest_uses_its_own_pid_namespace_and_skips_the_attached_viewer(
    guests, monkeypatch
):
    cid = "b" * 64
    command = ["bash", "-lc", 'exec "$@"', "bash", "hc", "attach", "t1"]
    guests.execs["beta"] = [{**_exec(*command), "Pid": 15}]
    guests.procs["beta"] = [
        "codex",
        "/home/dev/.local/bin/herdr-core serve",
        "hc attach t1",
        "codex",
    ]
    viewer = _tab(command=[cid, *command], viewer=cid + "/t1")
    target = _tab("working", pid=27)

    def inventory(scope=""):
        return {cid + "/t1": target} if scope else {"t4": viewer}

    monkeypatch.setattr(pu, "guest_pid", lambda pid: {13: 27, 16: 44}[pid])
    monkeypatch.setattr(pu, "herdr_agents", inventory)
    report = pu.new_report("plan", "20270101T053000")
    held, _ = pu.nightly_guests(report, {}, ["beta"])
    assert held == [{"container": "beta", "agents": ["codex pid 16 4h"]}]
    guests.procs["beta"].pop()  # The unrelated Codex process has exited.
    held, warn = pu.nightly_guests(report, {}, ["beta"])
    assert not held and list(warn) == [cid + "/t1"]
    assert report["herdr_guests"] == [cid]
    target["covered"] = False
    held, warn = pu.nightly_guests(report, {}, ["beta"])
    assert not warn and "cannot come back: " + cid + "/t1" in pu.busy_text(held)


@pytest.fixture
def agents(pc, monkeypatch):
    """Virtual local nights. A send can exit successfully without ending the turn."""
    fake = SimpleNamespace(
        tabs={"t1": _tab("working")}, now=0, slot="20261228T020003", sent=[], fail=set()
    )

    def hc(scope, *args, **kwargs):
        if args[0] == "ls":
            rows = [{"address": key, **tab} for key, tab in fake.tabs.items()]
            return {"terminals": rows}
        op, key, *rest = args
        t = fake.tabs[key]
        if op == "get":
            status = {"app": t["tool"], "state": t["status"]}
            return {**t, "address": key, "state": "live", "status": status}
        assert op == "send"
        if key in fake.fail:
            raise OSError("unavailable")
        fake.sent.append((key, rest[0]))
        wait = {"reason": "timeout", "status": "working", "ended": False}
        return {"status": t["status"], "turn": t["turn"], "wait": wait}

    monkeypatch.setattr(pu, "hc", hc)
    monkeypatch.setattr(
        pu, "herdr_agents", lambda scope="": {k: dict(v) for k, v in fake.tabs.items()}
    )
    monkeypatch.setattr(
        pu,
        "time",
        SimpleNamespace(
            time=pu.time.time,
            time_ns=pu.time.time_ns,
            strftime=lambda fmt: fake.slot,
            monotonic=lambda: fake.now,
            sleep=lambda seconds: setattr(fake, "now", fake.now + seconds),
        ),
    )
    return fake


def test_timeout_cancels_and_only_the_second_nights_last_slot_can_force(pc, agents):
    agents.tabs.update(t2=_tab(), t3=_tab("done"), t4=_tab("blocked"), t5=_tab("error"))
    assert pc.night() == 0
    assert agents.now == 1500 and not _stops(pc)
    assert [key for key, _ in agents.sent] == ["t1", "t1"]
    assert "start nothing new" in agents.sent[0][1] and "go on" in agents.sent[-1][1]
    assert "t1" in pc.saved()["deferral"]["detail"]
    pc.found = pc.saved()  # reload as the next invocation would
    agents.slot = "20261228T053001"
    assert pc.night() == 0
    assert len(agents.sent) == 2  # watch the late agent without repeating the warning
    agents.slot = "20261229T020002"
    assert pc.night() == 0
    assert len(agents.sent) == 4
    agents.slot = "20261229T053002"
    assert pc.night() == 1
    assert len(agents.sent) == 6
    assert agents.now == 3 * 1500
    assert list(pc.last()["notified_agents"]) == ["t1"]
    assert pc.saved()["deferral"] is None
    for word in ("blocked", "error", "t4", "t5"):
        assert word in json.dumps(pc.last()["steps"])


def test_an_old_tab_still_holds_the_second_night_and_is_named(pc, agents):
    assert pc.night() == 0
    agents.slot = "20261229T053002"
    agents.tabs["t1"]["covered"] = False
    assert pc.night() == 0
    assert "cannot come back: t1" in pc.saved()["deferral"]["detail"]
    assert not _stops(pc) and len(agents.sent) == 2


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "client",
        "ss-failed",
        "unrelated",
        "pid",
        "exec",
        "tab",
        "shell",
        "ssh",
        "gap",
        "late-client",
        "terminal",
        "bad-argv",
    ],
)
def test_only_repeated_unowned_execs_can_pass_the_second_night(
    pc, agents, guests, monkeypatch, change
):
    real_clients = pu.docker_clients
    agents.tabs.clear()
    cmd = ["bash", "-s"]
    guests.execs["beta"] = [{**_exec(*cmd), "Pid": 13}, {**_exec("agy"), "Pid": 14}]
    guests.execs["beta"][1]["ProcessConfig"]["tty"] = True
    guests.foreground[14] = 14  # only the exec's own Docker pty
    guests.procs["beta"] = ["bash -s", "agy private-prompt"]
    monkeypatch.setattr(pu, "docker_clients", lambda: ([], 3))
    plan = pu.new_report("plan", agents.slot)
    pu.nightly_guests(plan, {}, ["beta"])
    assert [s["status"] for s in plan["steps"] if s["name"] == "unowned"] == [
        "skipped",
        "skipped",
    ]
    assert [s["detail"] for s in plan["steps"] if s["name"] == "docker-clients"] == [
        "unidentified: 3"
    ]
    assert pc.night() == 0
    note = pc.saved()["deferral"]["detail"]
    assert (
        "beta (" in note
        and "exec session pid 13 1h" in note
        and "agy pid 14 2h" in note
    )
    assert "private-prompt" not in note
    pc.found = pc.saved()
    agents.slot = "20261228T053002"
    assert pc.night() == 0
    agents.slot = "20261229T050002"
    assert pc.night() == 0
    agents.slot = "20261229T053002"
    if change == "client":
        monkeypatch.setattr(pu, "docker_clients", lambda: ([["beta", *cmd]], 3))
    elif change == "unrelated":
        monkeypatch.setattr(
            pu, "docker_clients", lambda: ([["alpha", *cmd], ["beta", "sh"]], 3)
        )
    elif change == "ss-failed":
        original = pu.sh
        monkeypatch.setattr(pu, "docker_clients", real_clients)
        monkeypatch.setattr(
            pu,
            "sh",
            lambda argv, **kw: (127, "") if argv[0] == "ss" else original(argv, **kw),
        )
    elif change == "pid":
        guests.execs["beta"][0]["Pid"] = 15
        guests.procs["beta"].append("bash -s")
    elif change == "exec":
        guests.execs["beta"].insert(0, HEALTH_EXEC)
    elif change == "tab":
        agents.tabs["t8"] = _tab("working", command=["beta", *cmd], covered=False)
    elif change == "shell":
        agents.tabs["t8"] = _tab(None, tool=None, command=["beta", *cmd], covered=False)
    elif change == "ssh":
        guests.procs["beta"].append(SSH)
    elif change == "terminal":
        guests.foreground[14] = 22
    elif change == "bad-argv":
        guests.execs["beta"][0]["ProcessConfig"]["entrypoint"] = None
    elif change == "gap":
        agents.slot = "20261231T053002"
    elif change == "late-client":
        scans = iter([([], 3), ([["beta", *cmd]], 3)])
        monkeypatch.setattr(pu, "docker_clients", lambda: next(scans))
    clear = change in ("none", "ss-failed", "unrelated")
    assert pc.night() == int(clear)
    assert not agents.sent
    if clear:
        if change == "ss-failed":
            assert "ss unavailable" in json.dumps(pc.last()["steps"])
        assert "exec session pid 13 1h" in json.dumps(pc.last()["steps"])
    else:
        assert not _stops(pc)
        if change == "shell":
            assert "beta (exec session pid 13 1h)" in pc.saved()["deferral"]["detail"]


@pytest.mark.parametrize(
    "change", ["working", "turn", "pid", "coverage", "failed", "late"]
)
def test_last_look_never_forces_an_unwarned_or_unrecoverable_turn(
    pc, agents, monkeypatch, change
):
    assert pc.night() == 0
    agents.slot = "20261229T053002"

    def drain(report, cap, stop):
        assert agents.sent[-1][0] == "t1" and "start nothing new" in agents.sent[-1][1]
        agents.now += 1500
        if change == "working":
            agents.tabs["t8"] = _tab("working")
        elif change == "coverage":
            agents.tabs["t1"]["covered"] = False
        elif change in ("turn", "pid"):
            agents.tabs["t1"][change] += 1
        elif change == "late":
            agents.tabs["t1"]["status"] = "idle"
        return change != "failed"

    monkeypatch.setattr(pu, "drain", drain)
    assert pc.night() == (change == "late")
    assert bool(_stops(pc)) == (change == "late")
    assert "go on" in agents.sent[-1][1]


def test_only_notified_tabs_get_one_wake_after_reboot(pc, agents, monkeypatch):
    pc.reboot.update(required=True, marker=True)
    agents.tabs["t2"] = _tab()
    states = ("idle", "done", "blocked", "error")
    legacy = {f"t{i}": _tab(s, covered=False) for i, s in enumerate(states, 3)}
    agents.tabs.update(legacy)

    def drain(report, cap, stop):
        saved = json.loads((pc.dir / "run.json").read_text())
        assert list(saved["report"]["notified_agents"]) == ["t1"]
        agents.tabs["t1"]["status"] = "done"
        return True

    monkeypatch.setattr(pu, "drain", drain)
    assert pc.night() == 1
    assert len(agents.sent) == 1 and agents.now == 0
    pc.boot = "boot-2"
    pc.reboot.update(required=False, marker=False)
    agents.tabs["t1"].update(status="idle", turn=0)
    assert pu.cmd_resume(None) == 0
    assert pu.cmd_resume(None) == 0
    assert agents.sent[1:] == [("t1", "pc has restarted, go on")]
    details = [s["detail"] for s in pc.last()["steps"] if s["name"] == "manual-reopen"]
    assert details == [f"does not reopen by itself: {key} (codex)" for key in legacy]
    notice = pc.notices[-1]
    assert "4 agent tabs" in notice and "codex" not in notice
    assert not any(key in notice for key in legacy)


@pytest.mark.parametrize(
    "case", ["shell", "different", "blocked", "error", "send-failed"]
)
def test_restore_never_replays_input_into_an_unavailable_or_changed_tab(
    pc, agents, case
):
    report = pu.new_report("run", agents.slot)
    report["notified_agents"] = {"t1": {"tool": "codex", "created_ms": 8000, "turn": 2}}
    path = pc.dir / "run.json"
    pu.write_json(path, {"report": report, "run_id": agents.slot})
    if case == "different":
        agents.tabs["t1"]["created_ms"] += 1
    elif case == "send-failed":
        agents.fail.add("t1")
    else:
        agents.tabs["t1"]["status"] = None if case == "shell" else case
    assert pu.wake_agents(report, True) == (case in {"blocked", "error"})
    assert agents.now <= (120 if case in {"shell", "different"} else 0)
    if case == "send-failed":
        agents.fail.clear()
        pu.wake_agents(report, True)
    assert not agents.sent


def test_read_only_and_manual_runs_never_send_notices(pc, agents, monkeypatch):
    monkeypatch.setattr(pu, "restart_held", lambda: "")
    pc.found["deferral"] = {"epoch_s": 100, "detail": "old deferral"}
    prior = pc.dir / "run.json"
    prior.write_text('{"phase":"draining","report":{}}')
    assert pu.cmd_plan(None) == pu.EXIT_OK
    assert pu.cmd_run(_run_args(dry_run=True)) == pu.EXIT_OK
    assert pu.cmd_run(_run_args(scheduled=True, dry_run=True)) == pu.EXIT_OK
    assert prior.read_text() == '{"phase":"draining","report":{}}' and not _stops(pc)
    prior.unlink()
    assert pu.cmd_run(_run_args()) == pu.EXIT_OK
    assert pc.updates == 1 and not agents.sent


def test_failed_inventory_during_drain_is_a_hold_without_private_data(
    pc, agents, monkeypatch
):
    def drain(report, cap, stop):
        def unreadable():
            raise ValueError("private-session")

        monkeypatch.setattr(pu, "herdr_agents", unreadable)
        agents.now += 1500
        return True

    monkeypatch.setattr(pu, "drain", drain)
    assert pc.night() == 0 and not _stops(pc)
    assert "Herdr (unreadable)" in pc.saved()["deferral"]["detail"]
    assert "private-session" not in json.dumps(pc.saved())
    assert "go on" in agents.sent[-1][1]


def test_replaced_terminal_cannot_receive_the_planned_notice(pc, agents):
    report = pu.new_report("run", agents.slot)
    busy, targets = pu.nightly_guests(report, {}, [])
    assert not busy and targets
    agents.tabs["t1"]["created_ms"] += 1
    assert pu.warn_agents({"report": report}, pc.dir / "run.json", targets, 10) == "t1"
    assert not agents.sent


def test_send_failure_releases_only_the_agents_already_told(pc, agents):
    agents.tabs["t2"] = _tab("working")
    agents.fail.add("t2")
    assert pc.night() == 0
    assert [key for key, _ in agents.sent] == ["t1", "t1"]
    assert "go on" in agents.sent[-1][1] and not _stops(pc)


def _stops(pc):
    return [c for c in pc.calls if "stop" in c]


def test_a_busy_guest_defers_the_night_and_the_next_try_updates(
    pc, guests, monkeypatch, capsys
):
    drained = []
    monkeypatch.setattr(pu, "drain", lambda *a, **k: drained.append(a) or True)
    guests.execs = {"beta": [SESSION_EXEC]}
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
    report = json.loads(capsys.readouterr().out)
    assert report["outcome"] == "deferred"
    assert "beta (exec session)" in report["steps"][-1]["detail"]
    assert "beta (exec session)" in pc.saved()["deferral"]["detail"]
    assert (pc.updates, _stops(pc), drained) == (0, [], [])
    guests.execs = {}
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
    assert pc.updates == 1
    assert pc.saved()["deferral"] is None


@pytest.mark.parametrize("restore_fails", [False, True])
def test_a_session_that_starts_while_the_runners_drain_stops_nothing(
    pc, guests, monkeypatch, capsys, restore_fails
):
    slot = "gha-slot@a.service"
    old = pc.dir / "last-report.json"
    old.write_text(json.dumps({"outcome": "ok", "run_id": "earlier"}))

    def drain(report, cap, stop):
        report["drained_units"].append(slot)
        guests.procs = {"alpha": ["claude"]}
        return True

    def sh(argv, **kw):
        if argv[-2:] == ["start", slot]:
            pc.calls.append(argv)
            return int(restore_fails), ""
        return guests.sh(argv, **kw)

    monkeypatch.setattr(pu, "drain", drain)
    monkeypatch.setattr(pu, "sh", sh)
    code = pu.cmd_run(_run_args(scheduled=True))
    report = json.loads(capsys.readouterr().out)
    assert (pc.updates, _stops(pc), report["stopped_containers"]) == (0, [], [])
    assert ["sudo", "-n", "systemctl", "start", slot] in pc.calls
    if restore_fails:  # the runners are still down: that is a failure, and the record stays for the next try
        assert (code, report["outcome"]) == (pu.EXIT_FAILED, "failed")
        assert (pc.dir / "run.json").exists()
        assert "runners did not all start again" in pc.notices[-1]
        return
    assert (code, report["outcome"], report["errors"]) == (pu.EXIT_OK, "deferred", [])
    assert "alpha (claude pid 13 1h)" in report["returns"][-1]["detail"]
    assert "alpha (claude pid 13 1h)" in pc.saved()["deferral"]["detail"]
    assert not (pc.dir / "run.json").exists()
    assert pc.last()["run_id"] == "earlier"  # a deferral replaces no report
    assert pc.notices == []
    monkeypatch.setattr(pu, "drain", lambda report, cap, stop: True)
    guests.procs = {}
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
    assert pc.updates == 1


def test_a_run_by_hand_names_the_busy_guest_and_updates(pc, guests, capsys):
    guests.procs = {"alpha": ["codex"]}
    assert pu.cmd_run(_run_args()) == pu.EXIT_OK
    report = json.loads(capsys.readouterr().out)
    named = [s["detail"] for s in report["steps"] if s["name"] == "busy-guests"]
    assert named == ["stopping them anyway: alpha (codex 1h)"]
    assert pc.updates == 1


@pytest.mark.parametrize("command", ["plan", "dry-run"])
def test_plan_and_dry_run_name_the_busy_guest(pc, guests, capsys, command):
    guests.broken = {("beta", "top")}
    if command == "plan":
        pu.cmd_plan(None)
    else:
        pu.cmd_run(_run_args(dry_run=True))
    report = json.loads(capsys.readouterr().out)
    details = {s["name"]: s["detail"] for s in report["steps"]}
    assert "busy guests: beta (unreadable)" in details["containers"]
    assert (pc.updates, _stops(pc)) == (0, [])


@pytest.mark.parametrize("fails_from", [1, 2])
def test_a_scheduled_run_that_cannot_list_the_guests_defers(
    pc, guests, monkeypatch, capsys, fails_from
):
    """Not a failure: that would block the next tries for 20 hours. Listing 1 is the first check, 2 the second."""
    listings = []

    def guest_names():
        listings.append(1)
        return None if len(listings) >= fails_from else ["alpha"]

    monkeypatch.setattr(pu, "guest_names", guest_names)
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
    report = json.loads(capsys.readouterr().out)
    assert (report["outcome"], report["errors"]) == ("deferred", [])
    assert "every guest (unreadable)" in json.dumps(report["steps"])
    assert (len(listings), pc.updates, _stops(pc)) == (fails_from, 0, [])
