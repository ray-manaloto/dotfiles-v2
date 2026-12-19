"""Logic tests for tasks/py/pc_update.py (relevance classifier, first-seen seeding, doctor verdict, timestamps)."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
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
    import argparse

    return argparse.Namespace(
        **{
            "dry_run": False,
            "scheduled": False,
            "drain_cap_minutes": 1,
            "checkout": "",
            **kw,
        }
    )


def _system(status="nothing", changes=(), held=(), detail=""):
    return {
        "status": status,
        "changes": list(changes),
        "held": list(held),
        "detail": detail,
    }


_CURRENT_IMAGE = {
    "status": "current",
    "image": "local/gha-runner:latest",
    "image_id": "sha256:old",
    "sha256": "aa",
    "detail": "local/gha-runner:latest is current",
}
_STALE_IMAGE = {
    **_CURRENT_IMAGE,
    "status": "stale",
    "detail": "no build is recorded for the Dockerfile on pc",
}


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
    # A clean host by default: nothing to apply and a current runner image.
    monkeypatch.setattr(pu, "apply_system", lambda checkout, apply: _system())
    monkeypatch.setattr(pu, "image_state", lambda: dict(_CURRENT_IMAGE))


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
    import signal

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


# --- system files and the runner image in the window (D156) -------------------------------------

PREVIEW_TAIL = (
    "pc:apply-system: preview only; rerun with --apply to apply the changes above"
)


@pytest.mark.parametrize(
    ("rc", "out", "status"),
    [
        (0, "pc:apply-system: nothing to apply\n", "nothing"),
        (0, f"CHANGE update file:/etc/x\n{PREVIEW_TAIL}\n", "changes"),
        (
            0,
            "CHANGE update file:/etc/x\npc:apply-system: applied; plan is clean\n",
            "applied",
        ),
        (
            6,
            "CHANGE update file:/etc/ufw/after.rules\n"
            "FIREWALL file:/etc/ufw/after.rules (update)\nREFUSE firewall content\n",
            "held",
        ),
        # A refusal without a FIREWALL line is a broken plan, not a hold.
        (
            6,
            "CHANGE unknown service:x\nREFUSE service:x has an unknown state\n",
            "failed",
        ),
        (
            3,
            "pc:apply-system: refusing, checkout has uncommitted changes\n",
            "deferred",
        ),
        (5, "pc:apply-system: refusing, a runner slot is busy\n", "deferred"),
        (75, "pc:apply-system: another sync holds the lock\n", "deferred"),
        # Fail closed: silence, a line that only contains the phrase, an older task that does not know
        # the flag, and every other exit are failures, never a clean host.
        (0, "", "failed"),
        (0, "pc:apply-system dry-run (pc, preview): nothing to apply\n", "failed"),
        (2, "error: unexpected argument '--unattended'\n", "failed"),
        (124, "timed out after 1800s: mise -C /x\n", "failed"),
        (125, "timed out after 1800s: mise -C /x; it has not ended\n", "failed"),
        (4, "pc:apply-system: pc is offline\n", "failed"),
        (
            7,
            "pc:apply-system: a gha-slot unit changed ActiveEnterTimestamp\n",
            "failed",
        ),
        (8, "pc:apply-system: drift remains after apply:\n", "failed"),
        (9, "pc:apply-system: a bootstrap stage failed\n", "failed"),
        (1, "pc:apply-system: nothing to apply\n", "failed"),
    ],
)
def test_apply_system_answer_is_read_fail_closed(rc, out, status):
    assert pu.read_apply_result(rc, out)["status"] == status


def test_apply_system_answer_lists_changes_and_held_resources_once():
    result = pu.read_apply_result(
        6,
        "CHANGE update file:/etc/ufw/after.rules\nCHANGE update file:/etc/x\n"
        "FIREWALL file:/etc/ufw/after.rules (update)\nCHANGE update file:/etc/x\n"
        "HELD service:gha-slot@toolchains (the slot is not declared running)\nHELD \n",
    )
    assert result["changes"] == [
        "update file:/etc/ufw/after.rules",
        "update file:/etc/x",
    ]
    assert result["status"] == "held"
    # A held slot never gets the by-hand apply as its remedy: run as is, it restarts or removes the slot.
    assert "do not run pc:apply-system --apply before" in result["remedy"]
    firewall_only = pu.read_apply_result(6, "FIREWALL service:ufw (update)\n")
    assert "pc:apply-system --apply --allow-runner-change`" in firewall_only["remedy"]
    assert result["held"] == [
        "file:/etc/ufw/after.rules",
        "service:gha-slot@toolchains",
    ]


def _first_wait_ends_with(monkeypatch, ready, error):
    """The step's first wait ends with `error` (its timeout, or an interrupt) only once the script has
    written `ready`, so its trap is installed whatever the machine's load; later waits are the real ones."""
    real = pu.subprocess.Popen.communicate
    state = {"first": True}

    def communicate(self, *args, **kwargs):
        if state.pop("first", False):
            for _ in range(600):
                if ready.exists():
                    break
                pu.time.sleep(0.05)
            assert ready.exists(), "the step never started"
            raise error
        return real(self, *args, **kwargs)

    monkeypatch.setattr(pu.subprocess.Popen, "communicate", communicate)


def test_a_timed_out_step_is_ended_by_group_and_waited_for(monkeypatch, tmp_path):
    """The child of the timed-out step outlives its parent shell: the helper waits for it, too."""
    marker, ready = tmp_path / "child-ended", tmp_path / "ready"
    script = (
        f"(trap 'sleep 0.3; touch {marker}; exit 0' TERM; touch {ready}; sleep 30 & wait)"
        " & wait"
    )
    monkeypatch.setattr(pu, "SETTLE_SECONDS", 30)
    _first_wait_ends_with(monkeypatch, ready, pu.subprocess.TimeoutExpired("step", 1))
    rc, out = pu.sh_settled(["bash", "-c", script], timeout=1)
    assert (rc, marker.exists()) == (124, True), out


def test_an_exited_member_not_yet_reaped_does_not_count_as_still_running(monkeypatch):
    """CI showed it: the pipes close, and the orphaned shell is a zombie until init reaps it."""
    answers = iter([True, True, False])
    monkeypatch.setattr(pu, "group_alive", lambda pgid: next(answers))
    monkeypatch.setattr(pu.time, "sleep", lambda seconds: None)
    proc = pu.subprocess.Popen(["true"], stdout=pu.subprocess.PIPE, text=True)
    assert pu.end_group(proc) is True


def test_a_member_that_closed_its_pipes_and_stays_is_reported_as_still_running(
    monkeypatch,
):
    monkeypatch.setattr(pu, "group_alive", lambda pgid: True)
    monkeypatch.setattr(pu, "SETTLE_SECONDS", 0.2)
    monkeypatch.setattr(pu, "REAP_SECONDS", 0.2)
    proc = pu.subprocess.Popen(["true"], stdout=pu.subprocess.PIPE, text=True)
    assert pu.end_group(proc) is False


def test_a_timed_out_step_that_does_not_end_is_reported_as_still_running(
    monkeypatch, tmp_path
):
    ready = tmp_path / "ready"
    monkeypatch.setattr(pu, "SETTLE_SECONDS", 0.5)
    script = f"trap '' TERM; touch {ready}; sleep 5 & wait"
    _first_wait_ends_with(monkeypatch, ready, pu.subprocess.TimeoutExpired("step", 1))
    rc, out = pu.sh_settled(["bash", "-c", script], timeout=1)
    assert rc == 125 and "has not ended" in out


def test_an_interrupt_while_waiting_ends_the_detached_step_before_it_propagates(
    monkeypatch, tmp_path
):
    marker, ready = tmp_path / "ended", tmp_path / "ready"
    script = f"trap 'touch {marker}; exit 0' TERM; touch {ready}; sleep 30 & wait"
    monkeypatch.setattr(pu, "SETTLE_SECONDS", 30)
    _first_wait_ends_with(monkeypatch, ready, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        pu.sh_settled(["bash", "-c", script], timeout=30)
    assert marker.exists()


def test_an_apply_that_has_not_ended_stops_the_run_before_anything_else(
    monkeypatch, tmp_path
):
    host = _Host()
    _patch_run(monkeypatch, tmp_path, host)
    stuck = {**_system("failed", ["update file:/etc/x"], detail="rc=125 timed out")}
    stuck["unsettled"] = True
    monkeypatch.setattr(pu, "apply_system", _Drift(CHANGED, stuck))
    touched = []
    monkeypatch.setattr(
        pu, "drain", lambda report, cap, stop: touched.append("drain") or True
    )
    monkeypatch.setattr(
        pu, "run_update", lambda report: touched.append("update") or True
    )
    assert pu.cmd_run(_run_args()) == pu.EXIT_FAILED
    assert touched == []
    assert not [c for c in host.calls if c[:2] == ["docker", "stop"]]
    assert "has not ended; nothing else was run" in _notices(host)[0]


class _Drift:
    """Stands in for pc:apply-system: one answer for the preview, one for the apply."""

    def __init__(self, preview, applied=None):
        self.preview, self.applied, self.applies = preview, applied, []

    def __call__(self, checkout, apply):
        self.applies.append(apply)
        return self.applied if apply else self.preview


def _quiet_host(monkeypatch, tmp_path, drift, image=None):
    """A scheduled night with no relevant update and no reboot owed."""
    host = _Host()
    _patch_run(monkeypatch, tmp_path, host)
    state = {
        "relevant": [],
        "reboot": {"required": False, "marker": False, "kernel_mismatch": False},
        "total_pending": 0,
    }
    monkeypatch.setattr(pu, "detect", lambda *a, **k: state)
    monkeypatch.setattr(pu, "apply_system", drift)
    monkeypatch.setattr(pu, "image_state", lambda: dict(image or _CURRENT_IMAGE))
    monkeypatch.setattr(pu, "slot_units", lambda: [])

    def no_update(report):
        raise AssertionError("a system-only night must not run omarchy update")

    monkeypatch.setattr(pu, "run_update", no_update)
    return host


def _notices(host):
    return [c[4] for c in host.calls if c[:3] == ["sudo", "-n", pu.NOTIFY]]


CHANGED = _system("changes", ["update file:/etc/gha-runner/README.md"])
APPLIED = _system("applied", ["update file:/etc/gha-runner/README.md"])


def test_a_scheduled_tick_on_a_clean_host_changes_nothing_and_stays_silent(
    monkeypatch, tmp_path
):
    drift = _Drift(_system())
    host = _quiet_host(monkeypatch, tmp_path, drift)
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
    assert drift.applies == [False]
    assert _notices(host) == []
    assert not (tmp_path / "last-report.json").exists()


def test_a_drift_only_night_applies_and_reports_without_stopping_containers(
    monkeypatch, tmp_path
):
    drift = _Drift(CHANGED, APPLIED)
    host = _quiet_host(monkeypatch, tmp_path, drift)
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
    assert drift.applies == [False, True]
    assert _calls(host, "docker", "stop") == []
    assert _calls(host, "sudo", "-n", "systemctl", "stop") == []
    (notice,) = _notices(host)
    assert (
        "system files: applied 1 change(s): update file:/etc/gha-runner/README.md"
        in notice
    )
    assert "runner image: local/gha-runner:latest is current" in notice
    assert json.loads((tmp_path / "last-report.json").read_text())["outcome"] == "ok"


def _build_host(monkeypatch, tmp_path, build_rc, inspect_rc=0, dockerfile="aa"):
    host = _quiet_host(monkeypatch, tmp_path, _Drift(_system()), image=_STALE_IMAGE)
    real = host.sh
    # The Dockerfile's hash after the build ("aa" is the hash the stale image state was read with).
    monkeypatch.setattr(pu, "dockerfile_sha256", lambda: dockerfile)

    def sh(argv, **kw):
        if argv[:3] == ["sudo", "-n", pu.GHA_SLOT]:
            host.calls.append(list(argv))
            return build_rc, "" if build_rc == 0 else "step 4/9 failed"
        if argv[:3] == ["docker", "image", "inspect"]:
            return inspect_rc, "sha256:new\n" if inspect_rc == 0 else "daemon gone"
        return real(argv, **kw)

    def drain(report, cap, stop):
        host.calls.append(["drain"])
        return True

    monkeypatch.setattr(pu, "sh", sh)
    monkeypatch.setattr(pu, "drain", drain)
    return host


def test_a_stale_image_is_built_before_any_slot_is_stopped_and_recorded_after(
    monkeypatch, tmp_path
):
    host = _build_host(monkeypatch, tmp_path, build_rc=0)
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
    order = [c for c in host.calls if c == ["drain"] or c[2:] == [pu.GHA_SLOT, "build"]]
    assert order == [["sudo", "-n", pu.GHA_SLOT, "build"], ["drain"]]
    record = json.loads((tmp_path / "runner-image.json").read_text())
    assert (record["dockerfile_sha256"], record["image_id"]) == ("aa", "sha256:new")
    assert _calls(host, "docker", "stop") == []
    (notice,) = _notices(host)
    assert "runner image: rebuilt local/gha-runner:latest" in notice
    assert not (tmp_path / "run.json").exists()


def test_a_failed_build_keeps_the_old_image_records_nothing_and_stops_no_slot(
    monkeypatch, tmp_path
):
    host = _build_host(monkeypatch, tmp_path, build_rc=1)
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_FAILED
    assert ["drain"] not in host.calls
    assert not (tmp_path / "runner-image.json").exists()
    last = json.loads((tmp_path / "last-report.json").read_text())
    assert last["outcome"] == "failed"
    assert last["errors"][-1]["code"] == "image-build-failed"
    assert "the old image stays" in _notices(host)[0]


@pytest.mark.parametrize(
    ("kwargs", "said"),
    [
        ({"inspect_rc": 1}, "finished but its image id could not be read"),
        ({"dockerfile": "bb"}, "finished but the Dockerfile changed while it ran"),
    ],
)
def test_a_build_that_cannot_be_proven_is_not_recorded_or_swapped_and_is_not_called_failed(
    monkeypatch, tmp_path, kwargs, said
):
    host = _build_host(monkeypatch, tmp_path, build_rc=0, **kwargs)
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_FAILED
    assert ["drain"] not in host.calls
    assert not (tmp_path / "runner-image.json").exists()
    notice = _notices(host)[0]
    assert said in notice and "the old image stays" not in notice


def test_a_clean_run_that_applied_ends_a_blocker_streak(monkeypatch, tmp_path):
    drift = _Drift(CHANGED, _system("applied", ["update file:/etc/x"]))
    _quiet_host(monkeypatch, tmp_path, drift)
    (tmp_path / "system-stuck.json").write_text('{"key": "blocked", "count": 2}')
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
    assert not (tmp_path / "system-stuck.json").exists()


def test_a_slot_is_not_stopped_when_docker_does_not_answer_the_last_check(monkeypatch):
    calls = []
    monkeypatch.setattr(pu, "runner_containers", lambda: None)
    monkeypatch.setattr(pu, "sh", lambda argv, **kw: calls.append(argv) or (0, ""))
    report = {"drained_units": [], "errors": [], "steps": []}
    assert pu.stop_unit(report, "gha-slot@glaze.service") is False
    assert calls == [] and report["drained_units"] == []


def test_a_dry_run_names_the_slot_drain_the_apply_itself_owns(monkeypatch, tmp_path):
    preview = pu.read_apply_result(
        0,
        "CHANGE update file:/usr/local/sbin/gha-slot\n"
        "RUNNER file:/usr/local/sbin/gha-slot (update)\n"
        "pc:apply-system: preview only; rerun with --apply to apply the changes above\n",
    )
    safe = pu.read_apply_result(
        0,
        "CHANGE update file:/etc/smartd.conf\n"
        "pc:apply-system: preview only; rerun with --apply to apply the changes above\n",
    )
    for system, drains in ((preview, True), (safe, False)):
        report = {"steps": [], "errors": []}
        pu.describe_system(report, system, dict(_CURRENT_IMAGE))
        said = report["steps"][0]["detail"]
        assert ("stops the idle runner slots" in said) is drains


def test_a_held_sync_lock_defers_a_pending_os_update_instead_of_running_under_it(
    monkeypatch, tmp_path
):
    host = _Host()
    _patch_run(monkeypatch, tmp_path, host)  # one relevant OS update is pending
    locked = {**_system("deferred", detail=pu.APPLY_DEFER_EXITS[75]), "rc": 75}
    monkeypatch.setattr(pu, "apply_system", _Drift(locked))
    touched = []
    monkeypatch.setattr(
        pu, "drain", lambda report, cap, stop: touched.append("drain") or True
    )
    monkeypatch.setattr(
        pu, "run_update", lambda report: touched.append("update") or True
    )
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
    assert touched == [] and _calls(host, "docker", "stop") == []
    # No failed report, so the next 30-minute slot tries again.
    assert not (tmp_path / "last-report.json").exists()


def test_held_user_units_are_reported_with_the_by_hand_apply_as_their_remedy():
    result = pu.read_apply_result(
        6,
        "CHANGE update linux-systemd-unit:host-reclaim\n"
        "SELF linux-systemd-unit:host-reclaim (update)\n",
    )
    assert result["status"] == "held"
    assert result["held"] == ["linux-systemd-unit:host-reclaim"]
    assert "pc:apply-system --apply --allow-runner-change`" in result["remedy"]


def test_held_names_keep_their_spaces_so_two_firewall_rules_are_two_resources():
    result = pu.read_apply_result(
        6,
        "FIREWALL firewall:allow 22/tcp (update)\nFIREWALL firewall:allow 443/tcp (update)\n"
        "FIREWALL firewall:allow 22/tcp (update)\n",
    )
    assert result["held"] == ["firewall:allow 22/tcp", "firewall:allow 443/tcp"]


def test_an_applied_firewall_change_is_named_in_the_report_with_its_restarts():
    """D157: the owner is told afterwards that firewall content was applied and what was restarted."""
    out = (
        "CHANGE update file:/etc/ufw/after.rules\nFWAPPLY file:/etc/ufw/after.rules (update)\n"
        "RUNNER file:/etc/ufw/after.rules (update)\nCHECK iptables-restore ufw-after.rules\n"
        "RESTART ufw.service\nrestart: ufw.service (active before, its file changed)\n"
        "pc:apply-system: applied; plan is clean\n"
    )
    result = pu.read_apply_result(0, out)
    assert (result["status"], result["held"]) == ("applied", [])
    assert result["firewall"] is True and result["restarted"] == ["ufw.service"]
    report = pu.new_report("run", "20261219T000000")
    preview = {**result, "status": "changes"}
    pu.describe_system(report, preview, _CURRENT_IMAGE)
    assert "ip[6]tables-restore --test" in report["steps"][-2]["detail"]
    # A declared rule file the tool rejects is a failed apply, never a hold or a clean host.
    rejected = pu.read_apply_result(
        6,
        "FWAPPLY file:/etc/ufw/after.rules (update)\n"
        "pc:apply-system: firewall check failed: iptables-restore --test rejects the declared"
        " ufw-after.rules; nothing applied\n",
    )
    assert (
        rejected["status"] == "failed" and "firewall check failed" in rejected["detail"]
    )
    # A restart that fails: the notice the owner gets says firewall and names the unit. The task's stderr
    # comes after its stdout in what the run reads, so its two closing lines are the stderr ones.
    broken = pu.read_apply_result(
        9,
        "FWAPPLY file:/etc/ufw/after.rules (update)\nRESTART ufw.service\n"
        "restart: ufw.service (active before, its file changed)\n"
        "drain: started gha-slot@glaze.service\n"
        "pc:apply-system: restart of ufw.service failed; kept queued in /state/q\n"
        "pc:apply-system: a bootstrap stage failed or a restart is pending (rc 1); queued restarts are"
        " retried by the next --apply\n",
    )
    assert broken["status"] == "failed"
    assert broken["detail"].startswith("firewall content was in this apply; ")
    assert "restart of ufw.service failed" in broken["detail"]


_FW_CHANGED = {**CHANGED, "firewall": True}
_FW_QUEUED = {"firewall": True, "firewall_queued": True}


@pytest.mark.parametrize(
    ("preview", "applied"),
    [
        # The apply failed and said so (a rejected rule file, a failed restart).
        (CHANGED, {**_system("failed", detail="rc=9"), "rc": 9, "firewall": True}),
        # The apply timed out: its answer has no lines, the preview knew firewall content was in it.
        (_FW_CHANGED, {**_system("failed", detail="rc=124 timed out"), "rc": 124}),
        # A firewall restart is queued from an earlier night and tonight's preview cannot be read.
        ({**_system("failed", detail="rc=6"), "rc": 6, **_FW_QUEUED}, None),
    ],
)
def test_a_firewall_in_doubt_stops_the_run_before_the_os_update_and_reboot(
    monkeypatch, tmp_path, preview, applied
):
    """ufw may be half loaded: an update that ends in a reboot would start it from the same file."""
    host = _Host()
    _patch_run(monkeypatch, tmp_path, host)
    failed = applied
    monkeypatch.setattr(pu, "apply_system", _Drift(preview, failed))
    touched = []
    monkeypatch.setattr(
        pu, "drain", lambda report, cap, stop: touched.append("drain") or True
    )
    monkeypatch.setattr(
        pu, "run_update", lambda report: touched.append("update") or True
    )
    assert pu.cmd_run(_run_args()) == pu.EXIT_FAILED
    assert touched == [] and _calls(host, "docker", "stop") == []
    # The only command that names a reboot is the notice that says none was run.
    assert not [c for c in host.calls if "reboot" in c and "hw-notify" not in str(c)]
    assert "firewall content failed" in _notices(host)[0]


def test_a_queued_firewall_restart_behind_a_busy_slot_waits_without_an_os_update(
    monkeypatch, tmp_path
):
    host = _Host()
    _patch_run(monkeypatch, tmp_path, host)
    busy = {
        **_system("deferred", detail=pu.APPLY_DEFER_EXITS[5]),
        "rc": 5,
        **_FW_QUEUED,
    }
    monkeypatch.setattr(pu, "apply_system", _Drift(busy))
    updates = []
    monkeypatch.setattr(pu, "run_update", lambda report: updates.append(1) or True)
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
    assert updates == [] and _calls(host, "docker", "stop") == []
    assert not (
        tmp_path / "last-report.json"
    ).exists()  # no failure backoff: the next slot retries


def test_a_failed_image_build_after_a_good_firewall_apply_is_not_a_firewall_stop(
    monkeypatch, tmp_path
):
    host = _Host()
    _patch_run(monkeypatch, tmp_path, host)
    monkeypatch.setattr(pu, "live_agent_containers", lambda names: [])
    applied = {**APPLIED, "firewall": True, "restarted": ["ufw.service"]}
    monkeypatch.setattr(pu, "apply_system", _Drift(_FW_CHANGED, applied))
    monkeypatch.setattr(pu, "image_state", lambda: dict(_STALE_IMAGE))
    monkeypatch.setattr(pu, "build_image", lambda report, image: False)
    updates = []
    monkeypatch.setattr(pu, "run_update", lambda report: updates.append(1) or True)
    monkeypatch.setattr(
        pu,
        "reboot_state",
        lambda now, prev=None: {
            "required": False,
            "marker": False,
            "kernel_mismatch": False,
        },
    )
    pu.cmd_run(_run_args())
    assert updates == [1]
    assert not [n for n in _notices(host) if "firewall content failed" in n]


def test_run_system_reports_the_restarted_firewall_unit(monkeypatch):
    applied = {
        **_system("applied", ["update file:/etc/ufw/after.rules"]),
        "firewall": True,
        "restarted": ["ufw.service"],
    }
    monkeypatch.setattr(pu, "apply_system", lambda checkout, apply: applied)
    monkeypatch.setattr(pu, "image_state", lambda: _CURRENT_IMAGE)
    report = pu.new_report("run", "20261219T000000")
    done = pu.run_system(report, _system("changes", applied["changes"]), "/checkout")
    assert done["applied"]
    detail = report["steps"][0]["detail"]
    assert (
        "restarted ufw.service" in detail
        and "firewall content was among them" in detail
    )


def test_held_firewall_drift_applies_nothing_and_is_reported_once_per_set(
    monkeypatch, tmp_path
):
    held = _system(
        "held",
        ["update file:/etc/ufw/after.rules"],
        ["file:/etc/ufw/after.rules"],
        "firewall content would change (file:/etc/ufw/after.rules); held for the owner",
    )
    drift = _Drift(held)
    host = _quiet_host(monkeypatch, tmp_path, drift)
    for _ in range(3):
        assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
    assert True not in drift.applies
    assert len(_notices(host)) == 1 and "file:/etc/ufw/after.rules" in _notices(host)[0]
    assert not (tmp_path / "last-report.json").exists()
    drift.preview = {**held, "held": ["service:ufw"]}
    pu.cmd_run(_run_args(scheduled=True))
    assert len(_notices(host)) == 2


def test_a_busy_slot_at_apply_time_defers_without_a_failure_backoff(
    monkeypatch, tmp_path
):
    deferred = _system("deferred", detail=pu.APPLY_DEFER_EXITS[5])
    drift = _Drift(CHANGED, deferred)
    host = _quiet_host(monkeypatch, tmp_path, drift)
    assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
    assert drift.applies == [False, True]
    assert _notices(host) == []
    assert not (tmp_path / "last-report.json").exists()
    assert pu.recent_failure(pu.time.time()) is False


@pytest.mark.parametrize(
    "blocked",
    [
        {**_system("failed", detail="pc:apply-system rc=128 fetch failed"), "rc": 128},
        {**_system("deferred", detail=pu.APPLY_DEFER_EXITS[3]), "rc": 3},
    ],
)
def test_a_blocker_on_an_idle_night_never_backs_off_and_is_told_once_when_it_stays(
    monkeypatch, tmp_path, blocked
):
    drift = _Drift(blocked)
    host = _quiet_host(monkeypatch, tmp_path, drift, image=_STALE_IMAGE)
    for tick in range(1, 6):
        # An error tail that differs from tick to tick is still the same blocker.
        drift.preview = {**blocked, "detail": f"{blocked['detail']} (try {tick})"}
        assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
        assert len(_notices(host)) == (0 if tick < pu.STUCK_TICKS else 1)
    # No failed report: a real update found at the next slot is not held back for 20 hours.
    assert not (tmp_path / "last-report.json").exists()
    assert pu.recent_failure(pu.time.time()) is False
    assert not any(c[2:3] == [pu.GHA_SLOT] for c in host.calls)
    # A clean tick ends the streak, so the same blocker is told again if it returns.
    drift.preview = _system()
    monkeypatch.setattr(pu, "image_state", lambda: dict(_CURRENT_IMAGE))
    pu.cmd_run(_run_args(scheduled=True))
    assert not (tmp_path / "system-stuck.json").exists()
    assert len(_notices(host)) == 1
    for tick in range(1, pu.STUCK_TICKS + 1):
        drift.preview = {**blocked, "detail": f"{blocked['detail']} (again {tick})"}
        assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
        assert len(_notices(host)) == (1 if tick < pu.STUCK_TICKS else 2)


def test_a_busy_slot_is_never_told_and_a_lock_that_stays_is_told_once(
    monkeypatch, tmp_path
):
    drift = _Drift({**_system("deferred", detail=pu.APPLY_DEFER_EXITS[5]), "rc": 5})
    host = _quiet_host(monkeypatch, tmp_path, drift)
    for _ in range(5):
        assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
    assert _notices(host) == []
    drift.preview = {**_system("deferred", detail=pu.APPLY_DEFER_EXITS[75]), "rc": 75}
    for tick in range(1, 6):
        assert pu.cmd_run(_run_args(scheduled=True)) == pu.EXIT_OK
        assert len(_notices(host)) == (0 if tick < pu.STUCK_TICKS else 1)
    assert "for a lock" in _notices(host)[0]
    assert not (tmp_path / "last-report.json").exists()


def test_a_run_by_hand_under_a_held_lock_exits_with_the_lock_code(
    monkeypatch, tmp_path
):
    host = _Host()
    _patch_run(monkeypatch, tmp_path, host)
    locked = {**_system("deferred", detail=pu.APPLY_DEFER_EXITS[75]), "rc": 75}
    monkeypatch.setattr(pu, "apply_system", _Drift(locked))
    for _ in range(pu.STUCK_TICKS + 1):
        assert pu.cmd_run(_run_args()) == pu.EXIT_LOCKED
    assert _calls(host, "docker", "stop") == []
    # A run by hand is not a window slot: it neither counts towards the lock streak nor sends its notice.
    assert _notices(host) == [] and not (tmp_path / "system-stuck.json").exists()


def test_an_apply_that_left_a_slot_stopped_stops_the_run_before_the_os_update(
    monkeypatch, tmp_path
):
    host = _Host()
    _patch_run(monkeypatch, tmp_path, host)
    left = _system("failed", ["update file:/etc/x"], detail="pc:apply-system rc=7")
    monkeypatch.setattr(
        pu, "apply_system", _Drift(CHANGED, {**left, "rc": 7, "unrestored": True})
    )
    touched = []
    monkeypatch.setattr(
        pu, "drain", lambda report, cap, stop: touched.append("drain") or True
    )
    monkeypatch.setattr(
        pu, "run_update", lambda report: touched.append("update") or True
    )
    assert pu.cmd_run(_run_args()) == pu.EXIT_FAILED
    assert touched == [] and _calls(host, "docker", "stop") == []
    assert "left a runner slot stopped or restarted" in _notices(host)[0]


def test_a_scheduled_dry_run_sends_no_notice_and_writes_no_state(monkeypatch, tmp_path):
    held = _system("held", held=["file:/etc/ufw/after.rules"], detail="held")
    for preview in (held, {**_system("failed", detail="rc=1"), "rc": 1}):
        host = _quiet_host(monkeypatch, tmp_path, _Drift(preview))
        for _ in range(4):
            args = _run_args(scheduled=True, dry_run=True)
            assert pu.cmd_run(args) == pu.EXIT_OK
        assert _notices(host) == []
    assert sorted(p.name for p in tmp_path.iterdir()) == []


def test_dry_run_reports_the_system_and_image_steps_and_applies_nothing(
    monkeypatch, tmp_path, capsys
):
    preview = _system("changes", [f"update file:{pu.RUNNER_DOCKERFILE}"])
    drift = _Drift(preview)
    host = _quiet_host(monkeypatch, tmp_path, drift)
    assert pu.cmd_run(_run_args(scheduled=True, dry_run=True)) == pu.EXIT_OK
    steps = {s["name"]: s for s in json.loads(capsys.readouterr().out)["steps"]}
    assert steps["system-files"]["status"] == "would"
    assert pu.RUNNER_DOCKERFILE in steps["system-files"]["detail"]
    assert steps["runner-image"]["status"] == "would"
    assert "its Dockerfile is among the changes" in steps["runner-image"]["detail"]
    assert "containers" not in steps and "omarchy-update" not in steps
    assert drift.applies == [False]
    assert not any(c[2:3] == [pu.GHA_SLOT] for c in host.calls)


def test_a_failed_apply_still_runs_the_pending_os_update_and_fails_the_report(
    monkeypatch, tmp_path
):
    host = _Host()
    _patch_run(monkeypatch, tmp_path, host)
    monkeypatch.setattr(pu, "live_agent_containers", lambda names: [])
    failed = _system("failed", ["update file:/etc/x"], detail="pc:apply-system rc=9")
    monkeypatch.setattr(pu, "apply_system", _Drift(CHANGED, failed))
    updates = []
    monkeypatch.setattr(pu, "run_update", lambda report: updates.append(1) or True)
    monkeypatch.setattr(
        pu,
        "reboot_state",
        lambda now, prev=None: {
            "required": False,
            "marker": False,
            "kernel_mismatch": False,
        },
    )
    assert pu.cmd_run(_run_args()) == pu.EXIT_FAILED
    assert updates == [1]
    last = json.loads((tmp_path / "last-report.json").read_text())
    assert [e["code"] for e in last["errors"]] == ["system-apply-failed"]
    assert "system files: pc:apply-system rc=9" in _notices(host)[0]


@pytest.mark.parametrize(
    ("record", "inspect", "status", "reason"),
    [
        (
            {"dockerfile_sha256": "SHA", "image": "img:1", "image_id": "sha256:a"},
            (0, "sha256:a\n"),
            "current",
            "img:1 is current",
        ),
        (None, (0, "sha256:a\n"), "stale", "no build is recorded"),
        (
            {"dockerfile_sha256": "old", "image": "img:1", "image_id": "sha256:a"},
            (0, "sha256:a\n"),
            "stale",
            "the Dockerfile changed",
        ),
        (
            {"dockerfile_sha256": "SHA", "image": "img:1", "image_id": "sha256:b"},
            (0, "sha256:a\n"),
            "stale",
            "not the recorded build",
        ),
        (None, (1, "Error: No such image: img:1"), "stale", "does not exist"),
        (None, (1, "Cannot connect to the Docker daemon"), "unknown", "inspect failed"),
    ],
)
def test_image_state_reads_the_build_record(
    monkeypatch, tmp_path, record, inspect, status, reason
):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM scratch\n")
    monkeypatch.setattr(pu, "RUNNER_DOCKERFILE", str(dockerfile))
    monkeypatch.setattr(pu, "STATE_DIR", str(tmp_path))
    if record:
        if record["dockerfile_sha256"] == "SHA":
            record = {**record, "dockerfile_sha256": pu.dockerfile_sha256()}
        (tmp_path / "runner-image.json").write_text(json.dumps(record))

    def sh(argv, **kw):
        return (0, "img:1\n") if argv[:3] == ["sudo", "-n", "jq"] else inspect

    monkeypatch.setattr(pu, "sh", sh)
    state = pu.image_state()
    assert state["status"] == status and reason in state["detail"]
