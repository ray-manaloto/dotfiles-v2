"""pc:apply-system routing (pc:up / pc:sync / pc:apply-system) and its guards and classifier."""

import base64
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
APPLY = ROOT / "tasks/pc/apply-system"
HELPER = ROOT / "tasks/py/pc_system_apply.py"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}
_REPO_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "DOTFILES_DOCTOR_SCOPE",
)
CLEAN_ENV = {k: v for k, v in os.environ.items() if k not in _REPO_VARS}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        text=True,
        capture_output=True,
        env={**CLEAN_ENV, **GIT_ENV},
    ).stdout.strip()


# --- routing ------------------------------------------------------------------------------------


def test_apply_system_usage_and_dry_run() -> None:
    subprocess.run(["usage", "lint", "-W", "-q", str(APPLY)], check=True)
    out = subprocess.run(
        [str(APPLY), "--dry-run", "--host", "fixture"],
        text=True,
        capture_output=True,
        check=True,
        env=CLEAN_ENV,
    ).stdout
    assert "pc:apply-system dry-run (fixture, preview)" in out
    out = subprocess.run(
        [str(APPLY), "--dry-run", "--apply"],
        text=True,
        capture_output=True,
        check=True,
        env=CLEAN_ENV,
    ).stdout
    assert "(pc, apply)" in out


# --- classifier ---------------------------------------------------------------------------------


@pytest.fixture
def helper() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pc_system_apply", HELPER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def res(kind: str, name: str, action: str) -> dict:
    return {"id": {"kind": kind, "name": name}, "action": action}


def test_classify_clean_plan_is_exit_0(helper: ModuleType) -> None:
    assert helper.decide(
        {"resources": [res("file", "/etc/smartd.conf", "noop")]}, False
    ) == (0, [])


def test_classify_disk_health_apply_needs_no_runner_flag(helper: ModuleType) -> None:
    plan = {
        "resources": [
            res("file", "/etc/smartd.conf", "update"),
            res("file", "/usr/local/sbin/smartd-notify", "create"),
            res("file", "/etc/disk-health.conf", "create"),
            res("file", "/etc/snapper/configs/root", "update"),
            res("file", "/etc/systemd/system/scrutiny.service", "create"),
            res("file", "/usr/local/sbin/hw-watch", "update"),
            res("file", "/usr/local/sbin/pc-silent", "create"),
            res("file", "/etc/systemd/system/pc-silent.service", "update"),
            res("file", "/etc/systemd/system/pc-silent-cancel.service", "update"),
            res("service", "smartd.service", "update"),
            res("service", "scrutiny.service", "unknown"),
            res("package", "pacman:zsh", "update"),
            res("hook", "pre-dotfiles:1", "run"),
        ]
    }
    code, lines = helper.decide(plan, False)
    assert code == 10
    assert not [ln for ln in lines if ln.startswith(("RUNNER", "REFUSE"))]


@pytest.mark.parametrize(
    ("kind", "name"),
    [
        ("file", "/usr/local/sbin/gha-slot"),
        ("file", "/etc/systemd/system/gha-slot@.service"),
        ("file", "/etc/systemd/system/gha-fence.service"),
        ("file", "/etc/gha-runner/fence.rules"),
        ("file", "/etc/ufw/before.rules"),
        ("file", "/etc/systemd/system/acu-trial.service"),
        ("service", "gha-slot@glaze"),
        ("service", "ufw"),
        ("firewall", "default"),
    ],
)
def test_classify_runner_content_needs_the_flag(
    helper: ModuleType, kind: str, name: str
) -> None:
    plan = {"resources": [res(kind, name, "update")]}
    code, lines = helper.decide(plan, False)
    assert code == 11 and any(ln.startswith("REFUSE") for ln in lines)
    code, lines = helper.decide(plan, True)
    assert code == 10 and any(ln.startswith("RUNNER") for ln in lines)


def test_classify_unknown_needs_a_created_unit_file(helper: ModuleType) -> None:
    assert (
        helper.decide(
            {"resources": [res("service", "scrutiny.service", "unknown")]}, True
        )[0]
        == 11
    )
    assert (
        helper.decide({"resources": [res("service", "gha-slot@x", "unknown")]}, True)[0]
        == 11
    )
    created = {
        "resources": [
            res("file", "/etc/systemd/system/scrutiny.service", "create"),
            res("service", "scrutiny.service", "unknown"),
        ]
    }
    assert helper.decide(created, False)[0] == 10


def test_classify_cooling_is_reported_not_restarted(helper: ModuleType) -> None:
    plan = {
        "resources": [res("file", "/etc/systemd/system/h1-pump-full.service", "update")]
    }
    code, lines = helper.decide(plan, False)
    assert code == 10
    assert any(ln.startswith("MANUAL") for ln in lines)


def test_classify_unreadable_plan_is_exit_12(tmp_path: Path) -> None:
    bad = tmp_path / "plan.json"
    bad.write_text("not json")
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(HELPER), "classify", str(bad)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 12


# --- guarded payload ----------------------------------------------------------------------------

DIRTY_PLAN = {
    "resources": [
        res("file", "/etc/smartd.conf", "update"),
        res("file", "/etc/systemd/system/scrutiny.service", "create"),
        res("service", "smartd.service", "update"),
        res("service", "scrutiny.service", "unknown"),
    ]
}
RUNNER_PLAN = {"resources": [res("file", "/usr/local/sbin/gha-slot", "update")]}
FIRST_ENABLE_PLAN = {
    "resources": [
        res("file", "/usr/local/sbin/gha-slot", "update"),
        res("service", "gha-slot@toolchains", "update"),
    ]
}
CLEAN_PLAN: dict = {"resources": []}


def payload() -> str:
    return APPLY.read_text().split("<<'REMOTE'\n", 1)[1].removesuffix("REMOTE\n")


@pytest.fixture
def host(tmp_path: Path) -> Path:
    """$HOME/dev/dotfiles-v2 (clone of a bare origin) with the mise config linked like pc:sync does."""
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    cfg = seed / "unix/home/.config/mise"
    cfg.mkdir(parents=True)
    (cfg / "config.pc.toml").write_text("")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "one")
    bare = tmp_path / "origin.git"
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(seed), str(bare)],
        check=True,
        env={**CLEAN_ENV, **GIT_ENV},
    )
    dest = tmp_path / "dev/dotfiles-v2"
    dest.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "clone", "-q", str(bare), str(dest)],
        check=True,
        env={**CLEAN_ENV, **GIT_ENV},
    )
    (tmp_path / ".config").mkdir()
    (tmp_path / ".config/mise").symlink_to(dest / "unix/home/.config/mise")
    return dest


def stub(bindir: Path, name: str, body: str) -> None:
    path = bindir / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def run_apply(
    tmp_path: Path,
    *,
    mode: str = "apply",
    allow: str = "false",
    plans: tuple[dict, ...] = (DIRTY_PLAN, CLEAN_PLAN),
    unit_drift: bool = False,
    active: str = "smartd.service",
    busy_rc: str = "1",
    move_slots: bool = False,
    flock_rc: int = 0,
    job: str = "inactive",
    job_starts: bool = False,
    unit_failures: int = 0,
    job_after_failure: str = "inactive",
    checked: str = "any",
    bad_rules: str = "none",
    docker_ps: str = (
        "echo pc-x86-glaze-20261130150017; echo pc-x86-dotfiles-20261130150018;"
        " echo pc-hub-caddy"
    ),
    python: str = sys.executable,
    fail_services: bool = False,
    fail_files: bool = False,
    list_units_rc: int = 0,
    first_enable: bool = False,
    unexpected_slot_start: bool = False,
    move_restarted_slots: bool = False,
    listed: str = "glaze dotfiles unused toolchains unexpected",
    enabled: str = "",
    conf_unknown: bool = False,
) -> tuple[subprocess.CompletedProcess, list[str]]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    calls = tmp_path / "calls"
    calls.write_text("")
    for i, plan in enumerate(plans):
        (tmp_path / f"plan{i}.json").write_text(json.dumps(plan))
    for desired in (False, True):
        report = {
            "systemd": {
                "available": True,
                "units": [
                    {
                        "name": "agents-secrets-timer",
                        "desired": desired or not unit_drift,
                    }
                ],
            }
        }
        (tmp_path / f"units{int(desired)}.json").write_text(json.dumps(report))
    (tmp_path / "stamp").write_text("100")
    (tmp_path / "n").unlink(missing_ok=True)
    (tmp_path / "job").write_text(job)
    (tmp_path / "unit-failures").write_text(str(unit_failures))
    stub(bindir, "flock", f"exit {flock_rc}")
    unknown = "test) exit 1;;" if conf_unknown else ""
    stub(bindir, "sudo", f'shift; case "$1" in {unknown} *) exec "$@";; esac')
    stub(bindir, "jq", f"[ -n '{listed}' ] || exit 5; printf '%s\\n' {listed}")
    stub(bindir, "sysctl", f'echo "sysctl $*" >> "{calls}"')
    for tool in ("iptables-restore", "ip6tables-restore"):
        stub(
            bindir,
            tool,
            f'case "$*" in "--test --noflush "*/{bad_rules}.rules) exit 1;; "--test "*) ;; *) exit 2;; esac',
        )
    # The first `plan -J` returns plan0, later ones the next fixture (the last repeats).
    stub(
        bindir,
        "mise",
        f"""case "$*" in
"bootstrap linux systemd-units status --json") echo "$*" >> "{tmp_path}/status-argv"; if [ -f "{tmp_path}/units-applied" ]; then cat "{tmp_path}/units1.json"; else cat "{tmp_path}/units0.json"; fi;;
"bootstrap plan -J") n=$(cat "{tmp_path}/n" 2>/dev/null || echo 0); f="{tmp_path}/plan$n.json"
  [ -f "$f" ] || f="{tmp_path}/plan$((n-1)).json"; echo $((n+1)) > "{tmp_path}/n"; cat "$f";;
"bootstrap --only linux-systemd-units --yes") n=$(cat "{tmp_path}/unit-failures"); if [ "$n" -gt 0 ]; then echo $((n-1)) > "{tmp_path}/unit-failures"; echo "units failed" >> "{calls}"; echo {job_after_failure} > "{tmp_path}/job"; exit 1; fi; touch "{tmp_path}/units-applied"; echo "mise $*" >> "{calls}";;
*--dry-run*) echo "would write file /etc/smartd.conf";;
*"--only files,services"*) {"echo activating > '" + str(tmp_path) + "/job'" if job_starts else ":"}; {"echo failing >&2; exit 1" if fail_files else ":"}; {"touch '" + str(tmp_path) + "/slot-changed'" if move_slots else ":"}; {"touch '" + str(tmp_path) + "/toolchains-active'; echo 200 > '" + str(tmp_path) + "/toolchains-stamp'" if first_enable else ":"}; {"touch '" + str(tmp_path) + "/unexpected-active'; echo 200 > '" + str(tmp_path) + "/unexpected-stamp'" if unexpected_slot_start else ":"}; {"echo failing >&2; exit 1" if fail_services else ":"}; echo "mise $*" >> "{calls}";;
*) echo "mise $*" >> "{calls}";;
esac""",
    )
    stub(
        bindir,
        "systemctl",
        f"""case "$1" in
is-active) case "$3" in gha-slot@toolchains.service) [ -f "{tmp_path}/toolchains-active" ]; exit $?;; gha-slot@unexpected.service) [ -f "{tmp_path}/unexpected-active" ]; exit $?;; esac; case " {active} " in *" $3 "*) exit 0;; *) exit 3;; esac;;
is-enabled) case " {enabled} " in *" $3 "*) exit 0;; esac; [ "$3" = gha-slot@toolchains.service ] && [ -f "{tmp_path}/toolchains-active" ]; exit $?;;
list-units) [ {list_units_rc} -eq 0 ] || exit {list_units_rc}; echo "gha-slot@glaze.service loaded active running x"; echo "gha-slot@dotfiles.service loaded active running x"; echo "gha-slot@unused.service loaded inactive dead x"; if [ -f "{tmp_path}/toolchains-active" ]; then echo "gha-slot@toolchains.service loaded active running x"; elif [ {1 if first_enable else 0} -eq 1 ]; then echo "gha-slot@toolchains.service loaded inactive dead x"; fi; if [ -f "{tmp_path}/unexpected-active" ]; then echo "gha-slot@unexpected.service loaded active running x"; else echo "gha-slot@unexpected.service loaded inactive dead x"; fi;;
start) if [ {1 if move_restarted_slots else 0} -eq 1 ]; then case "$2" in gha-slot@glaze.service) echo 200 > "{tmp_path}/glaze-stamp";; esac; fi; echo "systemctl $*" >> "{calls}"; [ ! -f "{tmp_path}/stuck" ];;
stop) echo "systemctl $*" >> "{calls}"; [ ! -f "{tmp_path}/stuck" ];;
show) case "$2" in dev.mise.*) cat "{tmp_path}/job";; gha-slot@glaze.service) cat "{tmp_path}/glaze-stamp" 2>/dev/null || echo 100;; gha-slot@dotfiles.service) cat "{tmp_path}/dotfiles-stamp" 2>/dev/null || echo 100;; gha-slot@toolchains.service) cat "{tmp_path}/toolchains-stamp" 2>/dev/null || echo 100;; gha-slot@unexpected.service) cat "{tmp_path}/unexpected-stamp" 2>/dev/null || echo 100;; gha-slot@unused.service) if [ -f "{tmp_path}/slot-changed" ]; then echo 200; else echo 100; fi;; *) cat "{tmp_path}/stamp";; esac;;
*) echo "systemctl $*" >> "{calls}";;
esac""",
    )
    stub(
        bindir,
        "docker",
        f"""case "$1" in
ps) {docker_ps};;
exec) exit {busy_rc};;
esac""",
    )
    b64 = base64.b64encode(HELPER.read_bytes()).decode()
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-s", "--", mode, allow, b64, checked],
        input=payload(),
        text=True,
        capture_output=True,
        env={
            **CLEAN_ENV,
            **GIT_ENV,
            "HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "PC_APPLY_PYTHON": python,
            "PC_APPLY_SLOT_RETRY_SLEEP": "0",
        },
    )
    return result, calls.read_text().splitlines()


def test_preview_changes_nothing(tmp_path: Path, host: Path) -> None:
    result, calls = run_apply(tmp_path, mode="preview")
    assert result.returncode == 0, result.stderr
    assert "CHANGE update file:/etc/smartd.conf" in result.stdout
    assert "preview only" in result.stdout
    assert calls == []


def test_probe_runs_the_systemd_units_status_call(tmp_path: Path, host: Path) -> None:
    """native-status-coverage probe for `systemd-unit`: the task really invokes its native status argv."""
    result, _ = run_apply(tmp_path, mode="preview")
    assert result.returncode == 0, result.stderr
    argv = (tmp_path / "status-argv").read_text().splitlines()
    assert argv and set(argv) == {"bootstrap linux systemd-units status --json"}


def test_apply_leaves_files_services_and_reloads_to_one_mise_run(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(tmp_path)
    assert result.returncode == 0, result.stderr
    assert calls == [
        "mise bootstrap --only files,services,firewall --yes",
        "systemctl daemon-reload",
    ]
    assert "applied; plan is clean" in result.stdout


REPEAT = ["mise bootstrap --only files --yes", "systemctl daemon-reload"]


def test_a_clean_plan_only_repeats_a_missed_command(tmp_path: Path, host: Path) -> None:
    result, calls = run_apply(tmp_path, plans=(CLEAN_PLAN,))
    assert result.returncode == 0 and "nothing to apply" in result.stdout
    assert calls == REPEAT
    assert run_apply(tmp_path, mode="preview", plans=(CLEAN_PLAN,))[1] == []


def test_runner_change_is_refused_without_the_flag(tmp_path: Path, host: Path) -> None:
    result, calls = run_apply(tmp_path, plans=(RUNNER_PLAN, CLEAN_PLAN))
    assert result.returncode == 6 and "--allow-runner-change" in result.stdout
    assert calls == []


def test_runner_change_is_refused_while_a_slot_is_busy(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path, allow="true", plans=(RUNNER_PLAN, CLEAN_PLAN), busy_rc="0"
    )
    assert result.returncode == 5 and "BUSY" in result.stdout
    assert calls == []


def test_unknown_slot_state_counts_as_busy(tmp_path: Path, host: Path) -> None:
    result, calls = run_apply(
        tmp_path, allow="true", plans=(RUNNER_PLAN, CLEAN_PLAN), busy_rc="125"
    )
    assert result.returncode == 5 and calls == []


def test_runner_change_with_flag_and_idle_slots_applies_without_restarting_runners(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path, allow="true", plans=(RUNNER_PLAN, CLEAN_PLAN), unit_drift=True
    )
    assert result.returncode == 0, result.stderr
    assert "idle" in result.stdout
    assert not [c for c in calls if "restart" in c]
    # Admission is closed by draining the slot units around the apply, and reopened afterwards.
    assert calls[0] == "systemctl stop gha-slot@glaze.service gha-slot@dotfiles.service"
    assert calls.index("mise bootstrap --only files,services,firewall --yes") == 1
    assert calls[-3] == "mise bootstrap --only linux-systemd-units --yes"
    assert calls[-2:] == [
        "systemctl start gha-slot@glaze.service",
        "systemctl start gha-slot@dotfiles.service",
    ]


def test_a_reload_owed_after_a_failed_runner_change_waits_for_idle_slots(
    tmp_path: Path, host: Path
) -> None:
    clean = (CLEAN_PLAN,)
    failed = run_apply(
        tmp_path, allow="true", plans=(RUNNER_PLAN, CLEAN_PLAN), fail_services=True
    )
    assert failed[0].returncode == 9
    result, calls = run_apply(tmp_path, plans=clean)
    assert (result.returncode, calls) == (6, []), result.stderr
    result, calls = run_apply(tmp_path, allow="true", plans=clean, busy_rc="0")
    assert (result.returncode, calls) == (5, []), result.stderr
    result, calls = run_apply(tmp_path, allow="true", plans=clean)
    assert result.returncode == 0, result.stderr
    assert calls == [
        "systemctl stop gha-slot@glaze.service gha-slot@dotfiles.service",
        *REPEAT,
        "systemctl start gha-slot@glaze.service",
        "systemctl start gha-slot@dotfiles.service",
    ]
    assert run_apply(tmp_path, plans=clean)[1] == REPEAT


@pytest.mark.parametrize("name", ["ufw-after", "fence6"])
def test_a_firewall_file_that_does_not_load_changes_nothing(
    tmp_path: Path, host: Path, name: str
) -> None:
    plan = {"resources": [res("file", "/etc/gha-runner/fence.rules", "update")]}
    result, calls = run_apply(
        tmp_path, allow="true", plans=(plan, CLEAN_PLAN), bad_rules=name
    )
    assert result.returncode == 6 and f"{name}.rules is not valid" in result.stderr
    assert calls == []
    result, calls = run_apply(tmp_path, allow="true", plans=(plan, CLEAN_PLAN))
    assert result.returncode == 0 and calls, result.stderr


def test_a_slot_that_stays_down_is_a_failure_not_a_busy_runner(
    tmp_path: Path, host: Path
) -> None:
    (tmp_path / "stuck").touch()
    result, calls = run_apply(tmp_path, allow="true", plans=(RUNNER_PLAN, CLEAN_PLAN))
    assert result.returncode == 7 and "start it by hand" in result.stderr
    assert not [c for c in calls if c.startswith("mise")]
    assert "\nCHANGE " in result.stdout and "\nWRITING " not in result.stdout


UNITS = "mise bootstrap --only linux-systemd-units --yes"


def test_a_job_that_starts_during_the_apply_is_not_stopped_either(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(tmp_path, unit_drift=True, job_starts=True)
    assert result.returncode == 5 and "only the user units wait" in result.stderr
    assert "mise bootstrap --only files,services,firewall --yes" in calls
    assert UNITS not in calls


@pytest.mark.parametrize(("failures", "code"), [(1, 0), (2, 9)])
def test_user_units_are_tried_twice(
    tmp_path: Path, host: Path, failures: int, code: int
) -> None:
    result, calls = run_apply(tmp_path, unit_drift=True, unit_failures=failures)
    assert result.returncode == code, result.stderr
    assert calls.count(UNITS) == (code == 0)


def test_the_second_try_spares_the_job_that_cancelled_the_first(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path, unit_drift=True, unit_failures=1, job_after_failure="activating"
    )
    assert result.returncode == 5 and "only the user units wait" in result.stderr
    assert "units failed" in calls and UNITS not in calls


def test_nothing_is_applied_when_the_checked_state_has_moved(
    tmp_path: Path, host: Path
) -> None:
    head = git(host, "rev-parse", "HEAD").strip()
    for plans in ((DIRTY_PLAN, CLEAN_PLAN), (CLEAN_PLAN,)):
        for checked in ("0" * 40 + ":none", f"{head}:{'0' * 64}"):
            result, calls = run_apply(tmp_path, checked=checked, plans=plans)
            assert (result.returncode, calls) == (75, []), result.stderr
    result, calls = run_apply(tmp_path, checked=f"{head}:none")
    assert result.returncode == 0 and calls, result.stderr


@pytest.mark.parametrize("job", ["activating", "deactivating", ""])
def test_a_running_job_whose_unit_changed_is_not_stopped(
    tmp_path: Path, host: Path, job: str
) -> None:
    result, calls = run_apply(tmp_path, unit_drift=True, job=job)
    assert result.returncode == 5 and "agents-secrets-timer is running" in result.stderr
    assert calls == []


def test_a_slot_declared_stopped_is_not_started_again(
    tmp_path: Path, host: Path
) -> None:
    stop = res("service", "gha-slot@glaze", "update") | {"desired": "stopped; disabled"}
    result, calls = run_apply(
        tmp_path, allow="true", plans=({"resources": [stop]}, CLEAN_PLAN)
    )
    assert result.returncode == 0, result.stderr
    assert [c for c in calls if " start " in c] == [
        "systemctl start gha-slot@dotfiles.service"
    ]


def test_a_moved_slot_timestamp_fails_the_apply(tmp_path: Path, host: Path) -> None:
    result, _ = run_apply(tmp_path, move_slots=True)
    assert result.returncode == 7 and "ActiveEnterTimestamp" in result.stderr


def test_first_enable_of_planned_runner_allows_its_activation_timestamp(
    tmp_path: Path, host: Path
) -> None:
    result, _ = run_apply(
        tmp_path,
        allow="true",
        plans=(FIRST_ENABLE_PLAN, CLEAN_PLAN),
        first_enable=True,
        move_restarted_slots=True,
    )
    assert result.returncode == 0, result.stderr


def test_first_enable_does_not_mask_an_unplanned_slot_start(
    tmp_path: Path, host: Path
) -> None:
    result, _ = run_apply(
        tmp_path,
        allow="true",
        plans=(FIRST_ENABLE_PLAN, CLEAN_PLAN),
        first_enable=True,
        unexpected_slot_start=True,
    )
    assert result.returncode == 7 and "ActiveEnterTimestamp" in result.stderr


def test_remaining_drift_after_apply_fails(tmp_path: Path, host: Path) -> None:
    result, _ = run_apply(tmp_path, plans=(DIRTY_PLAN,))
    assert result.returncode == 8 and "drift remains" in result.stderr


def test_unreadable_plan_is_refused(tmp_path: Path, host: Path) -> None:
    result, _calls = run_apply(
        tmp_path
    )  # then corrupt: rerun with a stub plan that is not JSON
    assert result.returncode == 0
    (tmp_path / "plan0.json").write_text("nope")
    (tmp_path / "n").write_text("0")
    bindir = tmp_path / "bin"
    run = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-s",
            "--",
            "apply",
            "false",
            base64.b64encode(HELPER.read_bytes()).decode(),
        ],
        input=payload(),
        text=True,
        capture_output=True,
        env={
            **CLEAN_ENV,
            **GIT_ENV,
            "HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "PC_APPLY_PYTHON": sys.executable,
        },
    )
    assert run.returncode == 6 and "could not be read" in run.stderr


def test_busy_lock_is_rc75(tmp_path: Path, host: Path) -> None:
    result, _ = run_apply(tmp_path, flock_rc=1)
    assert result.returncode == 75


def test_dirty_checkout_is_rc3(tmp_path: Path, host: Path) -> None:
    (host / "stray").write_text("x")
    result, calls = run_apply(tmp_path)
    assert result.returncode == 3 and "uncommitted" in result.stderr and calls == []


def test_checkout_must_be_main_and_in_origin_main(tmp_path: Path, host: Path) -> None:
    git(host, "switch", "-q", "-c", "feature")
    result, _ = run_apply(tmp_path)
    assert result.returncode == 3 and "not main" in result.stderr
    git(host, "switch", "-q", "main")
    (host / "local").write_text("x")
    git(host, "add", "local")
    git(host, "commit", "-q", "-m", "local")
    result, calls = run_apply(tmp_path)
    assert result.returncode == 3 and "not an ancestor" in result.stderr and calls == []


def test_an_unreachable_github_is_rc4(tmp_path: Path, host: Path) -> None:
    git(host, "remote", "set-url", "origin", str(tmp_path / "gone"))
    result, calls = run_apply(tmp_path)
    assert result.returncode == 4 and "could not fetch" in result.stderr and calls == []


def test_unlinked_config_is_rc3(tmp_path: Path, host: Path) -> None:
    (tmp_path / ".config/mise").unlink()
    result, _ = run_apply(tmp_path)
    assert result.returncode == 3 and "not linked" in result.stderr


def test_offline_target_is_rc4(tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub(bindir, "ssh", "exit 255")
    result = subprocess.run(
        ["bash", str(APPLY)],
        text=True,
        capture_output=True,
        env={**CLEAN_ENV, "PATH": f"{bindir}:{os.environ['PATH']}"},
    )
    assert result.returncode == 4 and "offline" in result.stderr


def test_doctor_drift_names_the_remedy(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = importlib.util.spec_from_file_location(
        "pc_stack_doctor", ROOT / "tasks/py/pc_stack_doctor.py"
    )
    assert spec is not None and spec.loader is not None
    doctor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(doctor)

    def fake_run(*args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        entry = {
            "id": {"kind": "file", "name": "/etc/smartd.conf"},
            "origin": {"environment": ["pc"]},
            "action": "update",
        }
        required = [
            {
                "id": {"kind": k, "name": n},
                "origin": {"environment": ["pc"]},
                "action": "noop",
            }
            for k, n in (
                tuple(r.split(":", 1))
                for r in sorted(
                    doctor.PC_BOOTSTRAP_REQUIRED - {"file:/etc/smartd.conf"}
                )
            )
        ]
        report = {"files": [*required, entry], "services": []}
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(report))

    monkeypatch.setattr(doctor, "run", fake_run)
    with pytest.raises(ValueError) as error:
        doctor.bootstrap("status")
    assert "mise run pc:apply-system" in str(error.value)


@pytest.mark.parametrize("python", ["/bin/false", "/nonexistent/python3"])
def test_classifier_failure_applies_nothing(
    tmp_path: Path, host: Path, python: str
) -> None:
    result, calls = run_apply(tmp_path, python=python)
    assert result.returncode == 6 and calls == []
    assert "classifier failed" in result.stderr


def test_docker_ps_failure_counts_as_busy(tmp_path: Path, host: Path) -> None:
    result, calls = run_apply(
        tmp_path,
        allow="true",
        plans=(RUNNER_PLAN, CLEAN_PLAN),
        docker_ps="exit 1",
    )
    assert result.returncode == 5 and calls == []


def test_active_slots_without_matching_containers_count_as_busy(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path,
        allow="true",
        plans=(RUNNER_PLAN, CLEAN_PLAN),
        docker_ps="echo pc-hub-caddy",
    )
    assert result.returncode == 5 and calls == []
    assert "no runner container matched" in result.stdout


@pytest.mark.parametrize(
    ("kind", "name"),
    [
        ("file", "/etc/docker/daemon.json"),
        ("file", "/etc/sysctl.d/99-x.conf"),
        ("file", "/usr/local/sbin/gha-newhelper"),
        ("directory", "/etc/ufw"),
        ("directory", "/etc/gha-runner"),
        ("service", "docker.service"),
        ("service", "gha-newtimer.timer"),
    ],
)
def test_unlisted_resources_need_the_flag(
    helper: ModuleType, kind: str, name: str
) -> None:
    code, lines = helper.decide({"resources": [res(kind, name, "update")]}, False)
    assert code == 11, lines
    code, _ = helper.decide({"resources": [res(kind, name, "update")]}, True)
    assert code == 10


def test_first_install_of_a_protected_unit_needs_only_the_flag(
    helper: ModuleType,
) -> None:
    plan = {
        "resources": [
            res("file", "/etc/systemd/system/gha-fence.service", "create"),
            res("service", "gha-fence.service", "unknown"),
            res("file", "/etc/systemd/system/gha-slot@.service", "create"),
            res("service", "gha-slot@glaze", "unknown"),
        ]
    }
    assert helper.decide(plan, False)[0] == 11
    assert helper.decide(plan, True)[0] == 10


def test_a_failed_stage_still_reports_a_moved_slot(tmp_path: Path, host: Path) -> None:
    result, _ = run_apply(tmp_path, fail_services=True, move_slots=True)
    assert result.returncode == 7, result.stderr


# --- review round fixes: F1 per-slot matching, F2 admission drain, F3 durable restarts ----------------


def test_one_idle_container_does_not_hide_an_unmatched_active_slot(
    tmp_path: Path, host: Path
) -> None:
    """F1: glaze has an idle container, dotfiles is active with none: refuse, apply nothing."""
    result, calls = run_apply(
        tmp_path,
        allow="true",
        plans=(RUNNER_PLAN, CLEAN_PLAN),
        docker_ps="echo pc-x86-glaze-20261130150017",
    )
    assert result.returncode == 5 and calls == []
    assert "gha-slot@dotfiles.service: active but no runner container" in result.stdout


def test_slot_inventory_failure_counts_as_busy(tmp_path: Path, host: Path) -> None:
    result, calls = run_apply(
        tmp_path, allow="true", plans=(RUNNER_PLAN, CLEAN_PLAN), list_units_rc=1
    )
    assert result.returncode == 5 and calls == []
    assert "inventory failed" in result.stdout


def test_runner_apply_drains_slots_and_restores_them_when_a_stage_fails(
    tmp_path: Path, host: Path
) -> None:
    """F2: slots stay stopped across the whole apply and come back even when a stage fails."""
    result, calls = run_apply(
        tmp_path, allow="true", plans=(RUNNER_PLAN, CLEAN_PLAN), fail_services=True
    )
    assert result.returncode == 9, result.stderr
    stops = [i for i, c in enumerate(calls) if c.startswith("systemctl stop ")]
    starts = [i for i, c in enumerate(calls) if c.startswith("systemctl start ")]
    last_change = max(i for i, c in enumerate(calls) if "daemon-reload" in c)
    assert len(stops) == 1 and len(starts) == 2
    assert max(stops) < last_change < min(starts)


def test_slots_are_restored_when_the_files_stage_fails(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path, allow="true", plans=(RUNNER_PLAN, CLEAN_PLAN), fail_files=True
    )
    assert result.returncode == 9
    assert sum(c.startswith("systemctl start ") for c in calls) == 2
    assert "\nWRITING " in result.stdout


def test_non_runner_apply_never_stops_slots(tmp_path: Path, host: Path) -> None:
    _, calls = run_apply(tmp_path)
    assert not [c for c in calls if "gha-slot" in c]


@pytest.mark.parametrize(
    ("created", "service", "units", "expected"),
    [
        ("slot@a.service", "slot@a", [], 10),
        ("slot@.timer", "slot@a.timer", [], 10),
        ("slot@b.service", "slot@a", [], 11),
        ("", "", [("agents-secrets", True)], 0),
        ("", "", [("agents-secrets", False), ("agents-secrets-timer", True)], 10),
        ("", "", [("agents-secrets-timer", False), ("other", True)], 11),
        ("", "", [("host-reclaim", False), ("host-reclaim-timer", False)], 10),
        ("", "", [("drive-offload", False), ("drive-offload-timer", False)], 10),
        ("", "", [("fleet-watch", False), ("fleet-watch-timer", False)], 10),
        (
            "",
            "",
            [
                ("fleet-watch", True),
                ("fleet-watch-timer", True),
                ("agents-secrets", False),
            ],
            10,
        ),
        ("", "", [("other", False)], 11),
    ],
)
def test_unit_plan(helper, created, service, units, expected):
    resources = helper.unit_resources(
        {
            "systemd": {
                "available": True,
                "units": [{"name": n, "desired": d} for n, d in units],
            }
        }
    )
    if service:
        resources.extend(
            [
                res("file", "/etc/systemd/system/" + created, "create"),
                res("service", service, "unknown"),
            ]
        )
    assert helper.decide({"resources": resources}, bool(service))[0] == expected


GLAZE_ONLY = "echo pc-x86-glaze-20261130150017"
BOTH = "gha-slot@glaze.service gha-slot@dotfiles.service"


def test_a_removed_slot_is_switched_off_and_not_started_again(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path,
        allow="true",
        plans=(RUNNER_PLAN, CLEAN_PLAN),
        listed="glaze",
        enabled=BOTH,
    )
    assert result.returncode == 0, result.stderr
    assert "RETIRED gha-slot@dotfiles.service" in result.stdout
    assert calls[-2:] == [
        "systemctl disable gha-slot@dotfiles.service",
        "systemctl start gha-slot@glaze.service",
    ]


def test_a_stopped_run_still_switches_the_removed_slot_off(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path, plans=(CLEAN_PLAN,), listed="glaze", enabled=BOTH
    )
    assert result.returncode == 0, result.stderr
    assert calls == [*REPEAT, "systemctl disable gha-slot@dotfiles.service"]


def test_a_slot_without_an_entry_does_not_hold_later_changes(
    tmp_path: Path, host: Path
) -> None:
    def change(listed: str) -> int:
        return run_apply(
            tmp_path,
            allow="true",
            plans=(RUNNER_PLAN, CLEAN_PLAN),
            docker_ps=GLAZE_ONLY,
            listed=listed,
        )[0].returncode

    assert change("glaze") == 0
    assert change("glaze dotfiles") == 5  # between two rounds: unknown
    assert change("") == 5  # an unreadable list proves nothing


def test_no_slot_is_started_or_switched_off_without_a_readable_list(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path,
        allow="true",
        plans=(RUNNER_PLAN, CLEAN_PLAN),
        listed="",
        enabled=BOTH,
    )
    assert result.returncode == 7 and "by hand" in result.stderr
    assert not [c for c in calls if c.startswith(("systemctl st", "systemctl dis"))][1:]


def test_a_slot_declared_stopped_runs_on_when_nothing_was_applied(
    tmp_path: Path, host: Path
) -> None:
    stop = res("service", "gha-slot@dotfiles", "update") | {"desired": "stopped"}
    head = git(host, "rev-parse", "HEAD")
    plans = ({"resources": [stop]}, CLEAN_PLAN)
    start = "systemctl start gha-slot@dotfiles.service"
    result, calls = run_apply(
        tmp_path, allow="true", plans=plans, checked=f"{head}:{'0' * 64}"
    )
    assert result.returncode == 75 and start in calls
    result, calls = run_apply(tmp_path, allow="true", plans=plans)
    assert result.returncode == 0 and start not in calls


def test_an_unreadable_runner_config_is_not_a_missing_one(
    tmp_path: Path, host: Path
) -> None:
    checked = git(host, "rev-parse", "HEAD") + ":none"
    result, calls = run_apply(tmp_path, checked=checked, conf_unknown=True)
    assert (result.returncode, calls) == (6, []), result.stderr
    assert "could not be read" in result.stderr
