"""Logic tests for tasks/py/pc_update.py (relevance classifier, first-seen seeding, doctor verdict, timestamps)."""

from __future__ import annotations

import argparse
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
        if argv[:2] == ["docker", "ps"]:
            return 0, "alpha\nbeta\npc-x86-slot-20261206000000\n"
        if argv[:2] == ["docker", "stop"] and argv[-1] == self.stop_fails_on:
            return 1, "stop timed out"
        if argv[:2] == ["docker", "inspect"]:
            return 0, "false"
        if argv[:3] == ["docker", "container", "inspect"]:
            return 0, "[null,null,null]"  # no exec session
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
        self.fw_reboot = pu.FWUPD_EXIT_NOTHING_TO_DO
        for release in ("old", "new"):
            (tmp_path / "modules" / release).mkdir(parents=True)
        monkeypatch.setattr(pu, "MODULES_DIR", str(tmp_path / "modules"))
        monkeypatch.setattr(pu, "OMARCHY_STATE", str(tmp_path))
        monkeypatch.setattr(pu, "sh", self.sh)

    def sh(self, argv, timeout=60, **kw):
        if argv[0] == "fwupdmgr":
            return self.fw_reboot, ""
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
        lambda names: [{"container": "beta", "agents": ["claude"]}],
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

    def sh(self, argv, timeout=60, **kw):
        name = argv[-1]
        if argv[:3] == ["docker", "container", "inspect"]:
            if (name, "inspect") in self.broken:
                return 1, "Cannot connect to the Docker daemon"
            ids = [f"{name}-{n}" for n in range(len(self.execs.get(name, [])))]
            return 0, json.dumps([ids or None, self.health, None]) + "\n"
        if argv[0] == "curl":
            name, n = argv[-1].split("/")[-2].rsplit("-", 1)
            answer = self.execs[name][int(n)]
            return (0, json.dumps(answer)) if answer else (7, "curl: (7) refused")
        if argv[:2] == ["docker", "top"]:
            name = argv[2]
            if "pid" not in argv[-1].split(",") or (name, "top") in self.broken:
                return 1, "Couldn't find PID field in ps output"
            rows = ["tailscaled --tun=userspace-networking", *self.procs.get(name, [])]
            return 0, "PID ELAPSED COMMAND\n" + "".join(
                f" 12 {60 * 60 * n} {r}\n" for n, r in enumerate(rows)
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


def test_a_failed_docker_ps_is_not_an_empty_list(monkeypatch):
    monkeypatch.setattr(pu, "sh", lambda argv, **kw: (1, "Cannot connect"))
    assert pu.guest_names() is None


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
    assert "alpha (claude 1h)" in report["returns"][-1]["detail"]
    assert "alpha (claude 1h)" in pc.saved()["deferral"]["detail"]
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


# ---------------------------------------------------------------------------------------------- firmware (D400, #1604)

DBX_ID = "362301da643102b9f38477387e2193e500000001"
DB_ID = "362301da643102b9f38477387e2193e500000002"
KEK_ID = "362301da643102b9f38477387e2193e500000003"
RCV_ID = "362301da643102b9f38477387e2193e500000004"
BIOS_ID = "362301da643102b9f38477387e2193e500000005"
NVME_ID = "362301da643102b9f38477387e2193e500000006"
UNK_ID = "362301da643102b9f38477387e2193e500000007"
GUID_ID = "362301da643102b9f38477387e2193e500000008"
LOCKED_ID = "362301da643102b9f38477387e2193e500000009"
RECEIVER_GUID = "f70d9241-2656-546b-a8e4-211bac348667"


def _fw_dev(
    device_id,
    name,
    plugin,
    old,
    new,
    *,
    flags=None,
    guids=None,
    problems=None,
):
    dev = {
        "DeviceId": device_id,
        "Name": name,
        "Plugin": plugin,
        "Version": old,
        "Guid": guids or [],
        "Flags": flags if flags is not None else ["updatable", "supported"],
        "Releases": [{"Version": new, "Urgency": "high"}],
    }
    if problems:
        dev["Problems"] = problems
    return dev


SAVED_UPGRADES_JSON = {
    "Devices": [
        _fw_dev(
            DBX_ID,
            "UEFI dbx",
            "uefi_dbx",
            "20160809",
            "20260707",
            flags=["internal", "updatable", "needs-reboot", "affects-fde", "supported"],
            guids=["f8ba2887-9411-5c36-9cee-88995bb39731"],
        ),
        _fw_dev(
            DB_ID,
            "UEFI CA",
            "uefi_db",
            "2011",
            "2023",
            flags=["internal", "updatable", "needs-reboot", "affects-fde", "supported"],
        ),
        _fw_dev(
            KEK_ID,
            "UEFI Key Exchange Key",
            "uefi_kek",
            "2011",
            "2023",
            flags=["internal", "updatable", "needs-reboot", "supported"],
        ),
        _fw_dev(
            RCV_ID,
            "Bolt Receiver",
            "logitech_hidpp",
            "MPR05.00_B0009",
            "MPR05.01_B0010",
            flags=["updatable", "supported"],
            guids=[RECEIVER_GUID],
        ),
        # Spoofed display names on disallowed or unknown plugins must remain manual ("waits for your yes").
        _fw_dev(
            BIOS_ID,
            "UEFI dbx",
            "uefi_capsule",
            "3402",
            "3607",
            flags=["internal", "updatable", "needs-reboot", "supported"],
        ),
        _fw_dev(
            NVME_ID,
            "Unifying Receiver",
            "nvme",
            "RKT303.2",
            "RKT304.0",
            flags=["internal", "updatable", "needs-reboot", "supported"],
        ),
        _fw_dev(
            UNK_ID,
            "UEFI CA",
            "unknown_vendor_plugin",
            "1.0",
            "2.0",
            flags=["updatable", "supported"],
        ),
        _fw_dev(
            GUID_ID,
            "Generic DFU Receiver",
            "dfu",
            "1.0",
            "1.1",
            flags=["updatable", "supported"],
            guids=[RECEIVER_GUID.upper()],
        ),
        _fw_dev(
            LOCKED_ID,
            "Locked DBX",
            "uefi_dbx",
            "20160809",
            "20260707",
            flags=["internal", "updatable", "needs-reboot", "supported"],
            problems=["firmware-locked"],
        ),
    ]
}


def test_firmware_device_choice_uses_plugin_or_guid_never_display_name(monkeypatch):
    parsed = {
        d["device_id"]: d for d in pu.parse_firmware_upgrades(SAVED_UPGRADES_JSON)
    }
    assert parsed[DBX_ID]["policy"] == "auto" and parsed[DBX_ID]["needs_reboot"] is True
    assert parsed[DB_ID]["policy"] == "auto" and parsed[KEK_ID]["policy"] == "auto"
    assert (
        parsed[RCV_ID]["policy"] == "auto" and parsed[RCV_ID]["needs_reboot"] is False
    )
    # Spoofed display names on uefi_capsule, nvme and unknown plugin never trigger auto-install.
    assert parsed[BIOS_ID]["policy"] == "manual"
    assert parsed[NVME_ID]["policy"] == "manual"
    assert parsed[UNK_ID]["policy"] == "manual"
    assert parsed[GUID_ID]["policy"] == "manual"
    assert (
        parsed[LOCKED_ID]["policy"] == "auto"
        and parsed[LOCKED_ID]["updatable"] is False
    )
    # Allowing a specific GUID permits that device on a generic plugin (case-insensitive).
    monkeypatch.setattr(pu, "FIRMWARE_ALLOW_GUIDS", frozenset({RECEIVER_GUID}))
    with_guid = {
        d["device_id"]: d for d in pu.parse_firmware_upgrades(SAVED_UPGRADES_JSON)
    }
    assert with_guid[GUID_ID]["policy"] == "auto"
    assert with_guid[BIOS_ID]["policy"] == "manual"


@pytest.mark.parametrize(
    ("refresh_rc", "upgrades_rc", "upgrades_out", "expected_status", "expected_codes"),
    [
        (0, 0, json.dumps({"Devices": []}), "ok", set()),
        (2, 0, json.dumps({"Devices": []}), "ok", set()),
        (
            101,
            0,
            json.dumps({"Devices": [SAVED_UPGRADES_JSON["Devices"][0]]}),
            "ok",
            {"firmware-refresh-failed"},
        ),
        (2, 1, "Failed to connect to fwupd", "failed", {"firmware-detect-failed"}),
        (2, 0, "{not-json", "failed", {"firmware-detect-failed"}),
        (2, 0, json.dumps({"Devices": "bad"}), "failed", {"firmware-detect-failed"}),
    ],
)
def test_detect_firmware_treats_errors_as_errors_never_empty(
    monkeypatch,
    refresh_rc,
    upgrades_rc,
    upgrades_out,
    expected_status,
    expected_codes,
):
    def fake_sh(argv, **kw):
        if "refresh" in argv:
            return refresh_rc, "network unreachable" if refresh_rc not in (0, 2) else ""
        if "get-upgrades" in argv:
            return upgrades_rc, upgrades_out
        raise AssertionError(f"unexpected command: {argv}")

    monkeypatch.setattr(pu, "sh", fake_sh)
    state, errors = pu.detect_firmware()
    assert state["status"] == expected_status
    assert {e["code"] for e in errors} == expected_codes


def test_detect_carries_forward_firmware_when_fwupdmgr_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(pu, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(
        pu, "advisories", lambda: {"status": "ok", "items": [], "detail": "0"}
    )
    monkeypatch.setattr(
        pu,
        "omarchy_tags",
        lambda: {"status": "ok", "installed": "1.0", "latest": "1.0", "newer": False},
    )
    monkeypatch.setattr(
        pu,
        "runner_release",
        lambda: {"status": "ok", "pinned": "1.0", "latest": "1.0", "newer": False},
    )
    monkeypatch.setattr(
        pu,
        "reboot_state",
        lambda now, prev=None: {
            "marker": False,
            "kernel_mismatch": False,
            "mismatch_since_epoch_s": None,
            "firmware_reboot": False,
            "firmware_since_epoch_s": None,
            "pending_since_epoch_s": None,
            "required": False,
            "held": "",
        },
    )
    monkeypatch.setattr(
        pu.subprocess,
        "run",
        lambda *a, **k: argparse.Namespace(returncode=2, stdout="", stderr=""),
    )
    first_out = json.dumps({"Devices": [SAVED_UPGRADES_JSON["Devices"][0]]})
    fail_fw = [False]

    def fake_sh(argv, **kw):
        if "refresh" in argv:
            return 2, ""
        if "get-upgrades" in argv:
            return (1, "daemon down") if fail_fw[0] else (0, first_out)
        return 0, ""

    monkeypatch.setattr(pu, "sh", fake_sh)
    doc1 = pu.detect(NOW)
    assert doc1["firmware"]["status"] == "ok"
    assert [r["class"] for r in doc1["relevant"]] == ["firmware"]
    assert f"fw:{DBX_ID}=20260707" in doc1["first_seen"]
    from dotfiles_py.generated.pc_update_schema import DetectState

    DetectState.model_validate(doc1)

    fail_fw[0] = True
    doc2 = pu.detect(NOW + HOUR)
    assert doc2["firmware"]["status"] == "failed"
    assert any(e["code"] == "firmware-detect-failed" for e in doc2["errors"])
    # Failed reading carries forward prior pending firmware rather than looking empty.
    assert len(doc2["relevant"]) == 1 and doc2["relevant"][0]["device_id"] == DBX_ID
    assert doc2["relevant"][0]["first_seen_epoch_s"] == NOW
    DetectState.model_validate(doc2)


def test_firmware_nightly_install_order_flags_manual_and_one_attempt_limit(
    pc, monkeypatch
):
    devices = pu.parse_firmware_upgrades(
        {
            "Devices": [
                SAVED_UPGRADES_JSON["Devices"][0],  # uefi_dbx (auto, needs_reboot)
                SAVED_UPGRADES_JSON["Devices"][3],  # logitech_hidpp (auto, live)
                SAVED_UPGRADES_JSON["Devices"][4],  # uefi_capsule (manual)
                SAVED_UPGRADES_JSON["Devices"][5],  # nvme (manual)
            ]
        }
    )
    pc.found["firmware"] = {"status": "ok", "detail": "4", "devices": devices}
    pc.found["relevant"] = [
        {"name": "runc", "class": "container-runtime"},
        *[
            {
                "name": d["name"],
                "old": d["old"],
                "new": d["new"],
                "class": "firmware",
                "device_id": d["device_id"],
                "plugin": d["plugin"],
                "policy": d["policy"],
                "attempted": False,
            }
            for d in devices
        ],
    ]
    order = []
    fw_calls = []
    real_sh = pc.sh

    def sh(argv, **kw):
        if argv[0] == "omarchy-update":
            order.append("omarchy-update")
        if "fwupdmgr" in argv and "update" in argv:
            order.append(f"fwupd:{argv[-1]}")
            fw_calls.append(list(argv))
            return 0, ""
        if argv[:2] == ["fwupdmgr", "get-history"]:
            return 0, json.dumps(
                {
                    "Devices": [
                        {
                            "DeviceId": DBX_ID,
                            "Name": "UEFI dbx",
                            "Plugin": "uefi_dbx",
                            "Version": "20260707",
                            "UpdateState": 2,
                            "Modified": int(pu.time.time()),
                            "Releases": [{"Version": "20260707"}],
                        },
                        {
                            "DeviceId": RCV_ID,
                            "Name": "Bolt Receiver",
                            "Plugin": "logitech_hidpp",
                            "Version": "MPR05.01_B0010",
                            "UpdateState": 2,
                            "Modified": int(pu.time.time()),
                            "Releases": [{"Version": "MPR05.01_B0010"}],
                        },
                    ]
                }
            )
        if argv[-1] == "reboot":
            order.append("reboot")
        return real_sh(argv, **kw)

    monkeypatch.setattr(pu, "sh", sh)
    # Trigger reboot after firmware stages DBX.
    monkeypatch.setattr(
        pu,
        "reboot_state",
        lambda now, prev=None: {
            "marker": False,
            "kernel_mismatch": False,
            "firmware_reboot": bool(fw_calls) and pc.boot == "boot-1",
            "required": bool(fw_calls) and pc.boot == "boot-1",
            "held": "",
        },
    )
    assert pc.night() == 1
    assert order == [
        "omarchy-update",
        f"fwupd:{DBX_ID}",
        f"fwupd:{RCV_ID}",
        "reboot",
    ]
    for call in fw_calls:
        assert call[:8] == [
            "sudo",
            "-n",
            "fwupdmgr",
            "update",
            "--no-reboot-check",
            "--no-metadata-check",
            "--assume-yes",
            "--json",
        ]
        assert not ({"--force", "--allow-older", "--allow-reinstall"} & set(call))
    # Resume after reboot reads get-history --json and records both successes + manual devices.
    pc.boot = "boot-2"
    assert pu.cmd_resume(None) == pu.EXIT_OK
    report = pc.last()
    from dotfiles_py.generated.pc_update_schema import RunReport

    RunReport.model_validate(report)
    assert report["outcome"] == "ok"
    assert {
        h["device_id"]: h["update_state"] for h in report["firmware"]["history"]
    } == {
        DBX_ID: "success",
        RCV_ID: "success",
    }
    assert {m["device_id"] for m in report["firmware"]["manual"]} == {BIOS_ID, NVME_ID}
    assert "waits for your yes" in pc.notices[-1]

    # Second night: same versions still offered (e.g. fwupd#11587) -> zero fwupdmgr update retries!
    fw_calls.clear()
    pc.found["relevant"] = [{"name": "runc", "class": "container-runtime"}]
    assert pc.night() == 1
    assert fw_calls == []
    assert {s["device_id"] for s in pc.last()["firmware"]["skipped"]} == {
        DBX_ID,
        RCV_ID,
    }

    # Newer version for DBX gets its own single attempt.
    devices[0]["new"] = "20261101"
    pc.boot = "boot-2"
    assert pc.night() == 1
    assert [c[-1] for c in fw_calls] == [DBX_ID]


@pytest.mark.parametrize(
    ("history_rc", "history_state", "expected_error", "expected_state"),
    [
        (0, 3, "firmware-update-failed", "failed"),
        (2, None, "firmware-update-failed", "missing"),
        (1, None, "firmware-history-failed", None),
    ],
)
def test_failed_firmware_history_makes_report_red_without_pausing_packages(
    pc, monkeypatch, history_rc, history_state, expected_error, expected_state
):
    devices = pu.parse_firmware_upgrades(
        {"Devices": [SAVED_UPGRADES_JSON["Devices"][0]]}
    )
    pc.found["firmware"] = {"status": "ok", "detail": "1", "devices": devices}
    real_sh = pc.sh

    def sh(argv, **kw):
        if "fwupdmgr" in argv and "update" in argv:
            return 0, ""
        if argv[:2] == ["fwupdmgr", "get-history"]:
            if history_state is None:
                return history_rc, "error"
            return history_rc, json.dumps(
                {
                    "Devices": [
                        {
                            "DeviceId": DBX_ID,
                            "Name": "UEFI dbx",
                            "Plugin": "uefi_dbx",
                            "Version": "20160809",
                            "UpdateState": history_state,
                            "UpdateError": "failed to write efivarsfs: Permission denied",
                            "Modified": int(pu.time.time()),
                            "Releases": [{"Version": "20260707"}],
                        }
                    ]
                }
            )
        return real_sh(argv, **kw)

    monkeypatch.setattr(pu, "sh", sh)
    monkeypatch.setattr(
        pu,
        "reboot_state",
        lambda now, prev=None: {
            "marker": False,
            "kernel_mismatch": False,
            "firmware_reboot": pc.boot == "boot-1",
            "required": pc.boot == "boot-1",
            "held": "",
        },
    )
    assert pc.night() == 1
    pc.boot = "boot-2"
    assert pu.cmd_resume(None) == pu.EXIT_FAILED
    report = pc.last()
    assert report["outcome"] == "failed"
    assert any(e["code"] == expected_error for e in report["errors"])
    if expected_state is not None:
        hist = report["firmware"]["history"][0]
        assert hist["update_state"] == expected_state
        assert (hist["version_old"], hist["version_new"]) == ("20160809", "20260707")
    assert pu.pause_note(report) == ""
    assert "paused" not in pc.notices[-1]
    # Next night (21h later > 20h backoff): package updates still run without pause.
    pc.found["firmware"] = {"status": "ok", "detail": "0", "devices": []}
    assert pc.night() == 1


def test_failed_firmware_install_and_corrupt_attempts_fail_red_without_pausing_packages(
    pc, monkeypatch
):
    devices = pu.parse_firmware_upgrades(
        {"Devices": [SAVED_UPGRADES_JSON["Devices"][3]]}
    )
    pc.found["firmware"] = {"status": "ok", "detail": "1", "devices": devices}
    real_sh = pc.sh

    def sh(argv, **kw):
        if "fwupdmgr" in argv and "update" in argv:
            return 1, "failed to write device"
        return real_sh(argv, **kw)

    monkeypatch.setattr(pu, "sh", sh)
    assert pc.night() == 1
    assert pc.last()["outcome"] == "failed"
    assert pc.last()["errors"][-1]["code"] == "firmware-update-failed"
    assert pu.pause_note(pc.last()) == ""

    # Corrupt firmware-attempts.json fails closed without invoking fwupdmgr update.
    (pc.dir / "firmware-attempts.json").write_text("{corrupt")
    called = []
    monkeypatch.setattr(
        pu,
        "sh",
        lambda argv, **kw: (
            called.append(argv)
            if "fwupdmgr" in argv and "update" in argv
            else real_sh(argv, **kw)
        ),
    )
    assert pc.night() == 1
    assert called == []
    assert pc.last()["outcome"] == "failed"
    assert pc.last()["errors"][-1]["code"] == "firmware-attempts-unreadable"
    assert pu.pause_note(pc.last()) == ""


def test_scheduled_skips_manual_only_firmware_and_runs_firmware_only_without_omarchy(
    pc, monkeypatch, capsys
):
    manual = pu.parse_firmware_upgrades(
        {"Devices": [SAVED_UPGRADES_JSON["Devices"][4]]}
    )
    pc.found["relevant"] = [
        {
            "name": "UEFI dbx",
            "old": "3402",
            "new": "3607",
            "class": "firmware",
            "device_id": BIOS_ID,
            "plugin": "uefi_capsule",
            "policy": "manual",
            "attempted": False,
        }
    ]
    pc.found["firmware"] = {"status": "ok", "detail": "1", "devices": manual}
    assert pc.night() == 0
    assert _stops(pc) == []
    assert "waits for your yes" in capsys.readouterr().out

    # Auto firmware only (no package updates): skips omarchy-update, installs live receiver and checks history.
    live = pu.parse_firmware_upgrades({"Devices": [SAVED_UPGRADES_JSON["Devices"][3]]})
    pc.found["relevant"] = [
        {
            "name": "Bolt Receiver",
            "old": "MPR05.00_B0009",
            "new": "MPR05.01_B0010",
            "class": "firmware",
            "device_id": RCV_ID,
            "plugin": "logitech_hidpp",
            "policy": "auto",
            "attempted": False,
        }
    ]
    pc.found["firmware"] = {"status": "ok", "detail": "1", "devices": live}
    real_sh = pc.sh
    updated_ids = []

    def sh(argv, **kw):
        if "fwupdmgr" in argv and "update" in argv:
            updated_ids.append(argv[-1])
            return 0, ""
        if argv[:2] == ["fwupdmgr", "get-history"]:
            return 0, json.dumps(
                {
                    "Devices": [
                        {
                            "DeviceId": RCV_ID,
                            "Name": "Bolt Receiver",
                            "Plugin": "logitech_hidpp",
                            "Version": "MPR05.01_B0010",
                            "UpdateState": 2,
                            "Modified": int(pu.time.time()),
                            "Releases": [{"Version": "MPR05.01_B0010"}],
                        }
                    ]
                }
            )
        return real_sh(argv, **kw)

    monkeypatch.setattr(pu, "sh", sh)
    assert pc.night() == 0  # omarchy-update was skipped
    assert updated_ids == [RCV_ID]
    assert pc.last()["outcome"] == "ok"
    assert pc.last()["firmware"]["history"][0]["update_state"] == "success"

    # A failed omarchy-update skips firmware install (does not flash on a broken package state).
    pc.fail = {"update"}
    live[0]["new"] = "MPR05.02_B0011"
    pc.found["relevant"] = [{"name": "runc", "class": "container-runtime"}]
    updated_ids.clear()
    assert pu.cmd_run(_run_args()) == pu.EXIT_FAILED
    assert updated_ids == []
    assert any(
        s["name"] == "firmware" and s["status"] == "skipped" for s in pc.last()["steps"]
    )


def test_firmware_reboot_needed_integrates_with_restart_gate(boot, monkeypatch):
    monkeypatch.setattr(pu.os, "uname", lambda: argparse.Namespace(release="new"))
    boot.fw_reboot = 0
    state = pu.reboot_state(NOW)
    assert (state["firmware_reboot"], state["required"], state["held"]) == (
        True,
        True,
        "",
    )
    assert "firmware update" in pu.reboot_reason(state)
    boot.proof = (1, f"{HELD}\n")
    held = pu.reboot_state(NOW + HOUR, state)
    assert held["pending_since_epoch_s"] == NOW and HELD in held["held"]
    boot.fw_reboot = 1
    unknown = pu.reboot_state(NOW + 2 * HOUR, held)
    assert unknown["firmware_reboot"] is None and unknown["required"] is False


def test_doctor_pc_updates_current_covers_firmware_class():
    stale_auto = [
        {
            "name": "UEFI dbx",
            "class": "firmware",
            "policy": "auto",
            "attempted": False,
            "first_seen_epoch_s": NOW - 31 * HOUR,
        }
    ]
    stale_manual = [
        {
            "name": "System Firmware",
            "class": "firmware",
            "policy": "manual",
            "attempted": False,
            "first_seen_epoch_s": NOW - 35 * HOUR,
        }
    ]
    stale_attempted = [
        {
            "name": "UEFI dbx",
            "class": "firmware",
            "policy": "auto",
            "attempted": True,
            "updatable": True,
            "first_seen_epoch_s": NOW - 40 * HOUR,
        }
    ]
    stale_blocked = [
        {
            "name": "Locked DBX",
            "class": "firmware",
            "policy": "auto",
            "attempted": False,
            "updatable": False,
            "first_seen_epoch_s": NOW - 40 * HOUR,
        }
    ]
    assert "UEFI dbx" in pu.evaluate_state(_state(relevant=stale_auto), NOW)[0]
    assert (
        "waits for your yes" in pu.evaluate_state(_state(relevant=stale_manual), NOW)[0]
    )
    assert "UEFI dbx" in pu.evaluate_state(_state(relevant=stale_attempted), NOW)[0]
    assert "Locked DBX" in pu.evaluate_state(_state(relevant=stale_blocked), NOW)[0]
    # During a run's own self-verification, manual, attempted, and non-updatable firmware do not fail unrelated updates.
    assert pu.evaluate_state(_state(relevant=stale_manual), NOW, running=True) == []
    assert pu.evaluate_state(_state(relevant=stale_attempted), NOW, running=True) == []
    assert pu.evaluate_state(_state(relevant=stale_blocked), NOW, running=True) == []
    assert pu.evaluate_state(_state(relevant=stale_auto), NOW, running=True)
    # Broken firmware sources and unknown firmware reboot state fail the doctor row.
    for code in (
        "firmware-refresh-failed",
        "firmware-detect-failed",
        "firmware-attempts-unreadable",
    ):
        assert (
            code
            in pu.evaluate_state(_state(errors=[{"code": code, "detail": "x"}]), NOW)[0]
        )
    unknown_fw = _state(
        reboot={
            "required": False,
            "pending_since_epoch_s": None,
            "kernel_mismatch": False,
            "firmware_reboot": None,
        }
    )
    assert "fwupdmgr cannot tell" in pu.evaluate_state(unknown_fw, NOW)[0]


def test_failed_firmware_detect_does_not_act_on_carried_forward_devices(
    pc, monkeypatch
):
    """F1: firmware.status == 'failed' never drains on scheduled runs or burns the one-attempt ledger."""
    devices = pu.parse_firmware_upgrades(
        {"Devices": [SAVED_UPGRADES_JSON["Devices"][0]]}
    )
    pc.found["firmware"] = {
        "status": "failed",
        "detail": "daemon down",
        "devices": devices,
    }
    pc.found["relevant"] = []
    fw_calls = []
    real_sh = pc.sh
    monkeypatch.setattr(
        pu,
        "sh",
        lambda argv, **kw: (
            fw_calls.append(argv)
            if "fwupdmgr" in argv and "update" in argv
            else real_sh(argv, **kw)
        ),
    )
    # Scheduled with no packages: skips without draining or burning attempts.
    assert pc.night() == 0
    assert _stops(pc) == []
    assert fw_calls == []
    assert not (pc.dir / "firmware-attempts.json").exists()
    report = pc.last()
    assert report["outcome"] == "failed"
    assert [e["code"] for e in report["errors"]] == ["firmware-detect-failed"]
    assert pu.pause_note(report) == ""

    # Package run while firmware detect failed: updates packages, fails firmware-detect-failed without burning attempt.
    pc.found["relevant"] = [{"name": "runc", "class": "container-runtime"}]
    assert pc.night() == 1
    assert fw_calls == []
    assert not (pc.dir / "firmware-attempts.json").exists()
    assert pc.last()["outcome"] == "failed"
    assert pc.last()["errors"][-1]["code"] == "firmware-detect-failed"
    assert pu.pause_note(pc.last()) == ""


@pytest.mark.parametrize(
    "releases",
    [[], [{}], [{"Version": 123}], [None], [{"Version": ""}], [{}, {"Version": "2"}]],
)
def test_firmware_malformed_release_is_not_an_empty_upgrade_list(releases):
    device = {**SAVED_UPGRADES_JSON["Devices"][0], "Releases": releases}
    with pytest.raises(ValueError, match="release"):
        pu.parse_firmware_upgrades({"Devices": [device]})


def test_scheduled_refresh_failure_does_not_use_cached_upgrades(pc):
    pc.found["relevant"] = []
    pc.found["firmware"] = {
        "status": "ok",
        "detail": "cached",
        "devices": pu.parse_firmware_upgrades(SAVED_UPGRADES_JSON),
    }
    pc.found["errors"] = [{"code": "firmware-refresh-failed", "detail": "offline"}]
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_FAILED
    assert _stops(pc) == []
    assert not (pc.dir / "firmware-attempts.json").exists()
    assert pc.last()["errors"] == pc.found["errors"]
    assert pu.pause_note(pc.last()) == ""
    pc.found["relevant"] = [{"name": "runc", "class": "container-runtime"}]
    assert pc.night() == 1
    assert not (pc.dir / "firmware-attempts.json").exists()
    assert pc.last()["errors"] == pc.found["errors"]


def test_unstaged_needs_reboot_and_stale_history_are_rejected(pc, monkeypatch):
    """F2 & F5: a needs-reboot attempt with no reboot pending is verified now; stale history rows do not satisfy it."""
    devices = pu.parse_firmware_upgrades(
        {"Devices": [SAVED_UPGRADES_JSON["Devices"][0]]}
    )
    pc.found["firmware"] = {"status": "ok", "detail": "1", "devices": devices}
    real_sh = pc.sh

    def sh(argv, **kw):
        if "fwupdmgr" in argv and "update" in argv:
            return 0, ""  # e.g. fwupd skipped due to problem and exited 0 under --json
        if argv[:2] == ["fwupdmgr", "get-history"]:
            # Stale history row from a week earlier must NOT count as tonight's result.
            return 0, json.dumps(
                {
                    "Devices": [
                        {
                            "DeviceId": DBX_ID,
                            "Name": "UEFI dbx",
                            "Plugin": "uefi_dbx",
                            "Version": "20160809",
                            "UpdateState": 2,
                            "Modified": int(pu.time.time()) - 7 * 24 * HOUR,
                            "Releases": [{"Version": "20260707"}],
                        }
                    ]
                }
            )
        return real_sh(argv, **kw)

    monkeypatch.setattr(pu, "sh", sh)
    # reboot_state says required=False (held="") -> no reboot will run -> verify_firmware_history must check now.
    assert pc.night() == 1
    report = pc.last()
    assert report["outcome"] == "failed"
    assert report["errors"][-1]["code"] == "firmware-update-failed"
    assert report["firmware"]["history"][0]["update_state"] == "missing"
    assert pu.pause_note(report) == ""


def test_held_reboot_staged_firmware_is_verified_after_later_reboot_even_over_48h(
    pc, monkeypatch
):
    """F3: previously staged entries in firmware-attempts.json verify after a later reboot (even >48h & with live updates)."""
    staged_at = int(pu.time.time()) - 72 * HOUR
    pu.save_firmware_attempts(
        {
            pu.firmware_attempt_key(DBX_ID, "20260707"): {
                "device_id": DBX_ID,
                "old": "20160809",
                "version": "20260707",
                "plugin": "uefi_dbx",
                "name": "UEFI dbx",
                "run_id": "20261224T020001",
                "started_epoch_s": staged_at,
                "attempted_at": pu.ts_ns(),
                "outcome": "staged",
            }
        }
    )
    live = pu.parse_firmware_upgrades({"Devices": [SAVED_UPGRADES_JSON["Devices"][3]]})
    pc.found["firmware"] = {"status": "ok", "detail": "1", "devices": live}
    real_sh = pc.sh

    def sh(argv, **kw):
        if "fwupdmgr" in argv and "update" in argv:
            return 0, ""
        if argv[:2] == ["fwupdmgr", "get-history"]:
            return 0, json.dumps(
                {
                    "Devices": [
                        {
                            "DeviceId": DBX_ID,
                            "Name": "UEFI dbx",
                            "Plugin": "uefi_dbx",
                            "Version": "20260707",
                            "UpdateState": 2,
                            "Modified": staged_at + 10,
                            "Releases": [{"Version": "20260707"}],
                        },
                        {
                            "DeviceId": RCV_ID,
                            "Name": "Bolt Receiver",
                            "Plugin": "logitech_hidpp",
                            "Version": "MPR05.00_B0009",
                            "UpdateState": 2,
                            "Modified": int(pu.time.time()),
                            "Releases": [{"Version": "MPR05.01_B0010"}],
                        },
                        # Unrelated failed manual update in history must NOT pollute this run.
                        {
                            "DeviceId": BIOS_ID,
                            "Name": "System Firmware",
                            "Plugin": "uefi_capsule",
                            "Version": "3402",
                            "UpdateState": 3,
                            "Modified": int(pu.time.time()),
                            "Releases": [{"Version": "3607"}],
                        },
                    ]
                }
            )
        return real_sh(argv, **kw)

    monkeypatch.setattr(pu, "sh", sh)
    monkeypatch.setattr(
        pu,
        "reboot_state",
        lambda now, prev=None: {
            "marker": False,
            "kernel_mismatch": False,
            "firmware_reboot": pc.boot == "boot-1",
            "required": pc.boot == "boot-1",
            "held": "",
        },
    )
    assert pc.night() == 1
    pc.boot = "boot-2"
    assert pu.cmd_resume(None) == pu.EXIT_OK
    report = pc.last()
    assert report["outcome"] == "ok"
    assert {
        h["device_id"]: h["update_state"] for h in report["firmware"]["history"]
    } == {
        RCV_ID: "success",
        DBX_ID: "success",
    }
    assert (
        pu.load_firmware_attempts()[pu.firmware_attempt_key(DBX_ID, "20260707")][
            "outcome"
        ]
        == "ok"
    )


def test_corrupt_attempts_on_scheduled_firmware_only_fails_before_draining(pc):
    """F6: corrupt firmware-attempts.json fails fast without draining runners or stopping containers."""
    devices = pu.parse_firmware_upgrades(
        {"Devices": [SAVED_UPGRADES_JSON["Devices"][3]]}
    )
    pc.found["firmware"] = {"status": "ok", "detail": "1", "devices": devices}
    pc.found["relevant"] = []
    (pc.dir / "firmware-attempts.json").write_text("{corrupt")
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_FAILED
    assert _stops(pc) == []
    assert pc.last()["errors"][-1]["code"] == "firmware-attempts-unreadable"
    assert pu.pause_note(pc.last()) == ""


def test_draining_recovery_backfills_missing_firmware_for_pre_pr_run_json(pc):
    """F7: recovering a pre-PR run.json in phase=='draining' emits a schema-valid RunReport."""
    from dotfiles_py.generated.pc_update_schema import RunReport

    legacy = pu.new_report("run", "20261226T020000")
    legacy.pop("firmware")
    pu.write_json(str(pc.dir / "run.json"), {"phase": "draining", "report": legacy})
    assert pu.cmd_resume(None) == pu.EXIT_FAILED
    RunReport.model_validate(pc.last())


def test_corrupt_attempts_fails_closed_after_non_firmware_reboot(pc):
    """R2-F1: corrupt firmware-attempts.json fails closed in cmd_resume even after a kernel/marker reboot."""
    pc.reboot.update(required=True, marker=True)
    assert pc.night() == 1
    (pc.dir / "firmware-attempts.json").write_text("{corrupt")
    pc.reboot.update(required=False, marker=False)
    pc.boot = "boot-2"
    assert pu.cmd_resume(None) == pu.EXIT_FAILED
    report = pc.last()
    assert report["outcome"] == "failed"
    assert [e["code"] for e in report["errors"]] == ["firmware-attempts-unreadable"]
    assert pu.pause_note(report) == ""
