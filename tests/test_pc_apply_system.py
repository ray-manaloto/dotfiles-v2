"""pc:apply-system routing (pc:up / pc:sync / pc:apply-system) and its guards, classifier and restarts."""

import base64
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
PC_UP = ROOT / "tasks/pc/up"
PC_SYNC = ROOT / "tasks/pc/sync"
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


def only_parts(path: Path) -> list[set[str]]:
    return [
        set(m.split(",")) for m in re.findall(r"--only ([a-z,-]+)", path.read_text())
    ]


# --- routing ------------------------------------------------------------------------------------


def test_sync_never_applies_system_parts() -> None:
    parts = only_parts(PC_SYNC)
    assert parts and all(p == {"dotfiles", "tools", "task"} for p in parts)


def test_up_only_installs_mise_and_delegates_to_sync() -> None:
    text = PC_UP.read_text()
    assert "--only" not in text
    assert text.rstrip().endswith('exec mise run pc:sync --host "$host"')
    assert "apply-system" not in text.split("<<'REMOTE'")[1]


def test_apply_system_applies_only_system_parts() -> None:
    parts = only_parts(APPLY)
    assert {"files"} in parts and {"services", "firewall"} in parts
    for part in parts:
        assert part <= {"files", "services", "firewall", "linux-systemd-units"}
    assert "--force-dotfiles" not in APPLY.read_text()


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


def test_classify_disk_health_apply_restarts_only_its_units(helper: ModuleType) -> None:
    plan = {
        "resources": [
            res("file", "/etc/smartd.conf", "update"),
            res("file", "/usr/local/sbin/smartd-notify", "create"),
            res("file", "/etc/disk-health.conf", "create"),
            res("file", "/etc/systemd/system/scrutiny.service", "create"),
            res("file", "/usr/local/sbin/hw-watch", "update"),
            res("service", "smartd.service", "update"),
            res("service", "scrutiny.service", "unknown"),
            res("package", "pacman:zsh", "update"),
            res("hook", "pre-dotfiles:1", "run"),
        ]
    }
    code, lines = helper.decide(plan, False)
    assert code == 10
    assert [ln for ln in lines if ln.startswith("RESTART")] == [
        "RESTART smartd.service",
        "RESTART scrutiny.service",
    ]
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
    # Runner units are never in the restart set, flag or not.
    assert not [ln for ln in lines if ln.startswith("RESTART")]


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
    assert not [ln for ln in lines if ln.startswith("RESTART")]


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
    (cfg / "assets/pc").mkdir(parents=True)
    (cfg / "assets/pc/runner.json").write_text('{"slots": {"glaze": {}}}\n')
    for asset in ("fence.rules", "fence6.rules", "ufw-before.rules", "ufw-after.rules"):
        (cfg / "assets/pc" / asset).write_text(f"# {asset}\n")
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
    docker_ps: str = (
        "echo pc-x86-glaze-20261130150017; echo pc-x86-dotfiles-20261130150018;"
        " echo pc-hub-caddy"
    ),
    python: str = sys.executable,
    fail_services: bool = False,
    fail_files: bool = False,
    fail_restart: bool = False,
    list_units_rc: int = 0,
    first_enable: bool = False,
    unexpected_slot_start: bool = False,
    move_restarted_slots: bool = False,
    unattended: str = "false",
    live_slots: str = '["glaze"]',
    config_lock_rc: int = 0,
    runner_config: str = "",
    rejected_rules: str = "",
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
    # fd 9 is the pc-sync lock; fd 8 is the runner config directory lock `gha-slot slot add` takes.
    stub(
        bindir,
        "flock",
        f'[ "$2" = 8 ] && {{ echo config-lock >> "{calls}.locks"; exit {config_lock_rc}; }}; exit {flock_rc}',
    )
    stub(bindir, "sudo", 'shift; exec "$@"')
    # `sudo -n ip[6]tables-restore --test --noflush <declared file>`: the stub reads the file's first line
    # (`# <asset>`) and rejects the one named in `rejected_rules`.
    for tool in ("iptables-restore", "ip6tables-restore"):
        stub(
            bindir,
            tool,
            f'read -r _ asset; echo "{tool} $* $asset" >> "{calls}";'
            f' [ "$asset" != "{rejected_rules}" ]',
        )
    # The slot names of the runner config on pc (`sudo -n jq -c '.slots | ... keys ...' ...`).
    stub(bindir, "jq", f"echo '{live_slots}'" if live_slots else "exit 2")
    # The first `plan -J` returns plan0, later ones the next fixture (the last repeats).
    stub(
        bindir,
        "mise",
        f"""case "$*" in
"bootstrap linux systemd-units status --json") echo "$*" >> "{tmp_path}/status-argv"; if [ -f "{tmp_path}/units-applied" ]; then cat "{tmp_path}/units1.json"; else cat "{tmp_path}/units0.json"; fi;;
"bootstrap plan -J") n=$(cat "{tmp_path}/n" 2>/dev/null || echo 0); f="{tmp_path}/plan$n.json"
  [ -f "$f" ] || f="{tmp_path}/plan$((n-1)).json"; echo $((n+1)) > "{tmp_path}/n"; cat "$f";;
"bootstrap --only linux-systemd-units --yes") touch "{tmp_path}/units-applied"; echo "mise $*" >> "{calls}";;
*--dry-run*) echo "would write file /etc/smartd.conf";;
*"--only files"*) {"echo failing >&2; exit 1" if fail_files else ":"}; echo "mise $*" >> "{calls}";;
*"--only services"*) {"touch '" + str(tmp_path) + "/slot-changed'" if move_slots else ":"}; {"touch '" + str(tmp_path) + "/toolchains-active'; echo 200 > '" + str(tmp_path) + "/toolchains-stamp'" if first_enable else ":"}; {"touch '" + str(tmp_path) + "/unexpected-active'; echo 200 > '" + str(tmp_path) + "/unexpected-stamp'" if unexpected_slot_start else ":"}; {"echo failing >&2; exit 1" if fail_services else ":"}; echo "mise $*" >> "{calls}";;
*) echo "mise $*" >> "{calls}";;
esac""",
    )
    stub(
        bindir,
        "systemctl",
        f"""case "$1" in
is-active) case "$3" in gha-slot@toolchains.service) [ -f "{tmp_path}/toolchains-active" ]; exit $?;; gha-slot@unexpected.service) [ -f "{tmp_path}/unexpected-active" ]; exit $?;; esac; case " {active} " in *" $3 "*) exit 0;; *) exit 3;; esac;;
is-enabled) [ "$3" = gha-slot@toolchains.service ] && [ -f "{tmp_path}/toolchains-active" ]; exit $?;;
list-units) [ {list_units_rc} -eq 0 ] || exit {list_units_rc}; echo "gha-slot@glaze.service loaded active running x"; echo "gha-slot@dotfiles.service loaded active running x"; echo "gha-slot@unused.service loaded inactive dead x"; if [ -f "{tmp_path}/toolchains-active" ]; then echo "gha-slot@toolchains.service loaded active running x"; elif [ {1 if first_enable else 0} -eq 1 ]; then echo "gha-slot@toolchains.service loaded inactive dead x"; fi; if [ -f "{tmp_path}/unexpected-active" ]; then echo "gha-slot@unexpected.service loaded active running x"; else echo "gha-slot@unexpected.service loaded inactive dead x"; fi;;
start) if [ {1 if move_restarted_slots else 0} -eq 1 ]; then case "$2" in gha-slot@glaze.service) echo 200 > "{tmp_path}/glaze-stamp";; esac; fi; echo "systemctl $*" >> "{calls}";;
show) case "$2" in gha-slot@glaze.service) cat "{tmp_path}/glaze-stamp" 2>/dev/null || echo 100;; gha-slot@dotfiles.service) cat "{tmp_path}/dotfiles-stamp" 2>/dev/null || echo 100;; gha-slot@toolchains.service) cat "{tmp_path}/toolchains-stamp" 2>/dev/null || echo 100;; gha-slot@unexpected.service) cat "{tmp_path}/unexpected-stamp" 2>/dev/null || echo 100;; gha-slot@unused.service) if [ -f "{tmp_path}/slot-changed" ]; then echo 200; else echo 100; fi;; *) cat "{tmp_path}/stamp";; esac;;
reload-or-restart) echo "systemctl $*" >> "{calls}"; exit {1 if fail_restart else 0};;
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
        ["bash", "-euo", "pipefail", "-s", "--", mode, allow, b64, unattended],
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
            "PC_APPLY_RUNNER_CONFIG": runner_config or str(tmp_path / "runner.json"),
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


def test_apply_restarts_only_changed_units_that_were_active(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(tmp_path)
    assert result.returncode == 0, result.stderr
    assert calls == [
        "mise bootstrap --only files --yes",
        "systemctl daemon-reload",
        "mise bootstrap --only services,firewall --yes",
        "systemctl reload-or-restart -- smartd.service",
    ]
    assert "applied; plan is clean" in result.stdout


def test_nothing_to_apply_is_a_noop(tmp_path: Path, host: Path) -> None:
    result, calls = run_apply(tmp_path, plans=(CLEAN_PLAN,))
    assert result.returncode == 0 and "nothing to apply" in result.stdout
    assert calls == []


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
    assert calls.index("mise bootstrap --only files --yes") == 1
    assert calls[-3] == "mise bootstrap --only linux-systemd-units --yes"
    assert calls[-2:] == [
        "systemctl start gha-slot@glaze.service",
        "systemctl start gha-slot@dotfiles.service",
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


def test_restarts_still_run_when_the_services_stage_fails(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(tmp_path, fail_services=True)
    assert result.returncode == 9, result.stderr
    assert "systemctl reload-or-restart -- smartd.service" in calls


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
    last_mise = max(i for i, c in enumerate(calls) if c.startswith("mise "))
    assert len(stops) == 1 and len(starts) == 2
    assert max(stops) < calls.index("mise bootstrap --only files --yes")
    assert min(starts) > last_mise


def test_slots_are_restored_when_the_files_stage_fails(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path, allow="true", plans=(RUNNER_PLAN, CLEAN_PLAN), fail_files=True
    )
    assert result.returncode == 9
    assert sum(c.startswith("systemctl start ") for c in calls) == 2


def test_non_runner_apply_never_stops_slots(tmp_path: Path, host: Path) -> None:
    _, calls = run_apply(tmp_path)
    assert not [c for c in calls if "gha-slot" in c]


def test_failed_files_stage_keeps_restarts_queued_for_the_next_apply(
    tmp_path: Path, host: Path
) -> None:
    """F3: the files stage dies after writing; the retry sees a clean plan but still restarts."""
    result, calls = run_apply(tmp_path, fail_files=True)
    assert result.returncode == 9
    assert not [c for c in calls if "reload-or-restart" in c]
    queue = tmp_path / "state/dotfiles-v2/apply-system.pending-restarts"
    assert queue.read_text().split() == ["smartd.service"]
    result, calls = run_apply(tmp_path, plans=(CLEAN_PLAN,))
    assert result.returncode == 0, result.stderr
    assert "systemctl reload-or-restart -- smartd.service" in calls
    assert queue.read_text().strip() == ""


def test_a_failed_restart_stays_queued_until_it_succeeds(
    tmp_path: Path, host: Path
) -> None:
    result, _ = run_apply(tmp_path, fail_restart=True)
    assert result.returncode == 9
    queue = tmp_path / "state/dotfiles-v2/apply-system.pending-restarts"
    assert queue.read_text().split() == ["smartd.service"]
    result, calls = run_apply(tmp_path, plans=(CLEAN_PLAN,))
    assert result.returncode == 0, result.stderr
    assert "systemctl reload-or-restart -- smartd.service" in calls
    assert queue.read_text().strip() == ""


def test_a_dead_queued_unit_is_dropped_instead_of_wedging_every_apply(
    tmp_path: Path, host: Path
) -> None:
    state = tmp_path / "state/dotfiles-v2"
    state.mkdir(parents=True)
    queue = state / "apply-system.pending-restarts"
    queue.write_text("--evil.service\nsmartd.service\n")
    result, calls = run_apply(tmp_path, plans=(CLEAN_PLAN,))
    assert result.returncode == 0, result.stderr
    assert "systemctl reload-or-restart -- smartd.service" in calls
    assert not [c for c in calls if "evil" in c]
    assert queue.read_text().strip() == ""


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


# --- --unattended (the nightly pc:update) and the on-host path ------------------------------------

FIREWALL_PLAN = {
    "resources": [
        res("file", "/usr/local/sbin/gha-slot", "update"),
        res("file", "/etc/ufw/after.rules", "update"),
    ]
}


UNCHECKED_FIREWALL_PLAN = {
    "resources": [
        res("file", "/usr/local/sbin/gha-slot", "update"),
        res("firewall", "allow 22/tcp", "update"),
    ]
}
ALL_CHECKS = [
    "CHECK iptables-restore fence.rules",
    "CHECK ip6tables-restore fence6.rules",
    "CHECK iptables-restore ufw-before.rules",
    "CHECK iptables-restore ufw-after.rules",
]


@pytest.mark.parametrize(
    ("kind", "name", "restart"),
    [
        ("file", "/etc/ufw/before.rules", "ufw.service"),
        ("file", "/etc/ufw/after.rules", "ufw.service"),
        ("file", "/etc/gha-runner/fence.rules", "gha-fence.service"),
        ("file", "/etc/gha-runner/fence6.rules", "gha-fence.service"),
        ("file", "/etc/systemd/system/gha-fence.service", "gha-fence.service"),
        ("service", "ufw", None),
        ("service", "gha-fence.service", None),
    ],
)
def test_unattended_applies_the_declared_firewall_content_with_checks_and_restarts(
    helper: ModuleType, kind: str, name: str, restart: str | None
) -> None:
    """D157 (owner, 2026-12-19): the nightly run applies firewall files and restarts ufw and the fence."""
    plan = {"resources": [res(kind, name, "update")]}
    code, lines = helper.decide(plan, True, True)
    assert code == 10 and f"FWAPPLY {kind}:{name} (update)" in lines
    assert not [ln for ln in lines if ln.startswith(("FIREWALL ", "REFUSE"))]
    # Every declared rule file is parsed before anything is written, whichever resource changed.
    assert [ln for ln in lines if ln.startswith("CHECK ")] == ALL_CHECKS
    assert [ln for ln in lines if ln.startswith("RESTART ")] == (
        [f"RESTART {restart}"] if restart else []
    )
    # Still runner content: never without the runner flag.
    assert helper.decide(plan, False, True)[0] == 11
    # The manual path is unchanged: applied with the runner flag, no check and no restart of its own.
    code, lines = helper.decide(plan, True)
    assert code == 10
    assert not [ln for ln in lines if ln.startswith(("FWAPPLY", "CHECK", "RESTART"))]


@pytest.mark.parametrize(
    ("kind", "name"),
    [
        ("firewall", "allow 22/tcp"),
        ("file", "/etc/ufw/before6.rules"),
        ("file", "/etc/nftables.conf"),
        ("service", "netguard.service"),
    ],
)
def test_unattended_holds_firewall_content_it_has_no_check_for(
    helper: ModuleType, kind: str, name: str
) -> None:
    plan = {"resources": [res(kind, name, "update")]}
    code, lines = helper.decide(plan, True, True)
    assert code == 11 and f"FIREWALL {kind}:{name} (update)" in lines
    assert not [ln for ln in lines if ln.startswith(("CHECK", "RESTART"))]
    # The manual path is unchanged: no FIREWALL line, applied with the runner flag.
    code, lines = helper.decide(plan, True)
    assert code == 10 and not [ln for ln in lines if ln.startswith("FIREWALL")]


def test_one_unchecked_firewall_resource_holds_the_checked_ones_too(
    helper: ModuleType,
) -> None:
    plan = {
        "resources": [
            res("file", "/etc/ufw/after.rules", "update"),
            res("firewall", "allow 22/tcp", "update"),
        ]
    }
    code, lines = helper.decide(plan, True, True)
    assert code == 11
    assert not [ln for ln in lines if ln.startswith(("CHECK", "RESTART"))]


def test_unattended_lets_runner_and_file_content_through(helper: ModuleType) -> None:
    code, lines = helper.decide(RUNNER_PLAN, True, True)
    assert code == 10 and not [ln for ln in lines if ln.startswith("FIREWALL")]


def slot_service(desired: str | None) -> dict:
    resource = res("service", "gha-slot@toolchains", "update")
    if desired is not None:
        resource |= {"current": "active; enabled", "desired": desired}
    return {"resources": [resource]}


@pytest.mark.parametrize(
    ("desired", "held"),
    [
        ("running; enabled; unmasked", False),
        # The task starts every slot it drained again, so a slot declared stopped needs the operator's
        # explicit stop first (the rollback procedure). A plan that does not say is held, too.
        ("stopped; disabled; unmasked", True),
        (None, True),
    ],
)
def test_unattended_holds_a_slot_service_that_is_not_declared_running(
    helper: ModuleType, desired: str | None, held: bool
) -> None:
    plan = slot_service(desired)
    code, lines = helper.decide(plan, True, True)
    assert (code == 11) is held
    assert bool([ln for ln in lines if ln.startswith("HELD service:gha-slot@")]) is held
    # The manual path is unchanged.
    code, lines = helper.decide(plan, True)
    assert code == 10 and not [ln for ln in lines if ln.startswith("HELD")]


RUNNER_CONFIG_PLAN = {
    "resources": [res("file", "/etc/gha-runner/runner.json", "update")]
}


@pytest.mark.parametrize(
    ("live", "declared", "held"),
    [
        ({"glaze"}, {"glaze", "new-declared"}, False),
        # A candidate added on pc with `gha-slot slot add` is not in the declaration.
        ({"glaze", "toolchains"}, {"glaze"}, True),
        (None, {"glaze"}, True),
        ({"glaze"}, None, True),
    ],
)
def test_unattended_holds_a_runner_config_that_would_lose_a_live_slot(
    helper: ModuleType, live: set | None, declared: set | None, held: bool
) -> None:
    code, lines = helper.decide(RUNNER_CONFIG_PLAN, True, True, live, declared)
    assert (code == 11) is held
    assert bool([ln for ln in lines if ln.startswith("HELD file:")]) is held
    assert helper.decide(RUNNER_CONFIG_PLAN, True)[0] == 10


def test_slot_names_reads_a_config_or_a_list_and_nothing_else(
    helper: ModuleType, tmp_path: Path
) -> None:
    path = tmp_path / "slots.json"
    path.write_text('{"slots": {"a": {}, "b": {}}}')
    assert helper.slot_names(str(path)) == {"a", "b"}
    path.write_text('["a"]')
    assert helper.slot_names(str(path)) == {"a"}
    for unreadable in ("", "null", '{"slots": 3}', "[1]"):
        path.write_text(unreadable)
        assert helper.slot_names(str(path)) is None
    assert helper.slot_names(None) is None


def test_a_live_qualification_slot_holds_the_whole_unattended_apply(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path,
        allow="true",
        unattended="true",
        plans=(RUNNER_CONFIG_PLAN, CLEAN_PLAN),
        live_slots='["glaze","toolchains"]',
    )
    assert result.returncode == 6, result.stdout + result.stderr
    assert "HELD file:/etc/gha-runner/runner.json (pc has a slot" in result.stdout
    assert calls == []


def test_an_unreadable_live_runner_config_holds_the_unattended_apply(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path,
        allow="true",
        unattended="true",
        plans=(RUNNER_CONFIG_PLAN, CLEAN_PLAN),
        live_slots="",
    )
    assert result.returncode == 6, result.stdout + result.stderr
    assert "could not be compared" in result.stdout and calls == []


def test_a_declared_runner_config_change_applies_unattended(
    tmp_path: Path, host: Path
) -> None:
    result, _ = run_apply(
        tmp_path,
        allow="true",
        unattended="true",
        plans=(RUNNER_CONFIG_PLAN, CLEAN_PLAN),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "pc:apply-system: applied; plan is clean" in result.stdout


def test_the_unattended_apply_takes_the_runner_config_lock_and_defers_when_it_is_held(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path,
        allow="true",
        unattended="true",
        plans=(RUNNER_CONFIG_PLAN, CLEAN_PLAN),
        config_lock_rc=1,
    )
    assert result.returncode == 75, result.stdout + result.stderr
    assert "gha-slot is editing the runner config" in result.stderr and calls == []
    # Taken on every unattended run, never by the manual task.
    locks = tmp_path / "calls.locks"
    run_apply(tmp_path, allow="true", unattended="true", plans=(CLEAN_PLAN,))
    assert locks.read_text().count("config-lock") == 2
    run_apply(tmp_path, allow="true", plans=(CLEAN_PLAN,))
    assert locks.read_text().count("config-lock") == 2


def test_unattended_never_applies_user_systemd_units_from_inside_the_nightly_unit(
    helper: ModuleType,
) -> None:
    plan = {"resources": [res("linux-systemd-unit", "host-reclaim", "update")]}
    code, lines = helper.decide(plan, True, True)
    assert code == 11 and "SELF linux-systemd-unit:host-reclaim (update)" in lines
    assert [ln for ln in lines if "apply by hand: pc:apply-system --apply" in ln]
    # The manual path is unchanged: an allowlisted user unit applies.
    code, lines = helper.decide(plan, True)
    assert code == 10 and not [ln for ln in lines if ln.startswith("SELF")]


def test_a_runner_config_directory_that_cannot_be_locked_refuses_the_unattended_run(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path,
        allow="true",
        unattended="true",
        plans=(RUNNER_PLAN, CLEAN_PLAN),
        runner_config=str(tmp_path / "missing-dir" / "runner.json"),
    )
    assert result.returncode == 6, result.stdout + result.stderr
    assert "cannot open the runner config directory" in result.stderr and calls == []


def test_an_unknown_held_resource_still_gets_its_hold_marker(
    helper: ModuleType,
) -> None:
    plan = {"resources": [res("file", "/etc/ufw/user.rules", "unknown")]}
    code, lines = helper.decide(plan, True, True)
    assert code == 11 and "FIREWALL file:/etc/ufw/user.rules (unknown)" in lines
    # A declared firewall file in an unknown state is refused like any unreadable resource.
    plan = {"resources": [res("file", "/etc/ufw/after.rules", "unknown")]}
    code, lines = helper.decide(plan, True, True)
    assert code == 11 and not [
        ln for ln in lines if ln.startswith(("CHECK", "RESTART"))
    ]


def test_a_plan_that_also_holds_a_slot_never_offers_the_by_hand_apply(
    helper: ModuleType,
) -> None:
    plan = {
        "resources": [
            res("firewall", "allow 22/tcp", "update"),
            res("file", "/etc/gha-runner/runner.json", "update"),
        ]
    }
    code, lines = helper.decide(plan, True, True, {"glaze", "candidate"}, {"glaze"})
    assert code == 11
    assert not [ln for ln in lines if "apply by hand" in ln]
    assert [ln for ln in lines if ln.startswith("REFUSE firewall content")]
    # A firewall-only hold keeps the command.
    code, lines = helper.decide(UNCHECKED_FIREWALL_PLAN, True, True)
    assert [ln for ln in lines if "apply by hand: pc:apply-system --apply" in ln]


def test_held_firewall_content_holds_the_whole_apply(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path,
        allow="true",
        unattended="true",
        plans=(UNCHECKED_FIREWALL_PLAN, CLEAN_PLAN),
    )
    assert result.returncode == 6, result.stdout + result.stderr
    assert "FIREWALL firewall:allow 22/tcp (update)" in result.stdout
    assert calls == []  # no stage ran and no slot was stopped


def test_unattended_checks_the_declared_rules_then_applies_and_restarts_the_firewall(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path,
        allow="true",
        unattended="true",
        plans=(FIREWALL_PLAN, CLEAN_PLAN),
        active="ufw.service gha-fence.service",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "pc:apply-system: applied; plan is clean" in result.stdout
    # All four checks come first: before a slot is stopped and before the files stage.
    assert calls[:4] == [
        "iptables-restore --test --noflush fence.rules",
        "ip6tables-restore --test --noflush fence6.rules",
        "iptables-restore --test --noflush ufw-before.rules",
        "iptables-restore --test --noflush ufw-after.rules",
    ]
    assert calls[4].startswith("systemctl stop gha-slot@")
    order = [calls.index(c) for c in calls if "--only files" in c or "ufw.service" in c]
    assert len(order) == 2 and order == sorted(order)
    # Only the unit whose file changed is restarted, and before the drained slots start again.
    assert "systemctl reload-or-restart -- ufw.service" in calls
    assert not [c for c in calls if "gha-fence" in c]
    restart = calls.index("systemctl reload-or-restart -- ufw.service")
    assert all(
        calls.index(c) > restart for c in calls if c.startswith("systemctl start")
    )


def test_a_declared_rule_file_that_does_not_parse_applies_nothing(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path,
        allow="true",
        unattended="true",
        plans=(FIREWALL_PLAN, CLEAN_PLAN),
        active="ufw.service",
        rejected_rules="ufw-before.rules",
    )
    assert result.returncode == 6, result.stdout + result.stderr
    assert (
        "firewall check failed" in result.stderr and "ufw-before.rules" in result.stderr
    )
    # Nothing but checks ran: no slot stopped, no file written, no unit restarted.
    assert calls and all("--test --noflush" in c for c in calls)


def test_a_failed_firewall_restart_fails_the_apply_and_stays_queued(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path,
        allow="true",
        unattended="true",
        plans=(FIREWALL_PLAN, CLEAN_PLAN),
        active="ufw.service",
        fail_restart=True,
    )
    assert result.returncode == 9, result.stdout + result.stderr
    assert "restart of ufw.service failed" in result.stderr
    queue = tmp_path / "state/dotfiles-v2/apply-system.pending-restarts"
    assert queue.read_text().split() == ["ufw.service"]
    # The drained slots are started again whatever the restart did.
    assert [c for c in calls if c.startswith("systemctl start gha-slot@")]


def _queue_a_failed_ufw_restart(tmp_path: Path) -> Path:
    result, _ = run_apply(
        tmp_path,
        allow="true",
        unattended="true",
        plans=(FIREWALL_PLAN, CLEAN_PLAN),
        active="ufw.service",
        fail_restart=True,
    )
    assert result.returncode == 9, result.stdout + result.stderr
    return tmp_path / "state/dotfiles-v2/apply-system.pending-restarts"


def test_a_queued_firewall_restart_is_retried_with_the_checks_and_the_drain(
    tmp_path: Path, host: Path
) -> None:
    """The plan is clean on the retry, so nothing but the queue says that firewall content is in play."""
    queue = _queue_a_failed_ufw_restart(tmp_path)
    result, calls = run_apply(
        tmp_path,
        allow="true",
        unattended="true",
        plans=(CLEAN_PLAN,),
        active="ufw.service",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert [c for c in calls[:4] if "--test --noflush" in c] == calls[:4]
    stop = next(
        i for i, c in enumerate(calls) if c.startswith("systemctl stop gha-slot@")
    )
    restart = calls.index("systemctl reload-or-restart -- ufw.service")
    start = next(
        i for i, c in enumerate(calls) if c.startswith("systemctl start gha-slot@")
    )
    assert 3 < stop < restart < start
    assert queue.read_text().strip() == ""


def test_a_queued_fence_restart_is_retried_the_same_way_and_says_firewall(
    tmp_path: Path, host: Path
) -> None:
    fence = {"resources": [res("file", "/etc/gha-runner/fence.rules", "update")]}
    result, _ = run_apply(
        tmp_path,
        allow="true",
        unattended="true",
        plans=(fence, CLEAN_PLAN),
        active="gha-fence.service",
        fail_restart=True,
    )
    assert result.returncode == 9, result.stdout + result.stderr
    # The preview of the next run already says that firewall content is in play. (Each later run starts
    # the stub's plan counter again, so it reads its own clean plan.)
    (tmp_path / "n").unlink()
    preview, _ = run_apply(
        tmp_path, mode="preview", allow="true", unattended="true", plans=(CLEAN_PLAN,)
    )
    assert "FWAPPLY queue:firewall-restart" in preview.stdout
    (tmp_path / "n").unlink()
    result, calls = run_apply(
        tmp_path,
        allow="true",
        unattended="true",
        plans=(CLEAN_PLAN,),
        active="gha-fence.service",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "FWAPPLY queue:firewall-restart" in result.stdout
    assert [c for c in calls[:4] if "--test --noflush" in c] == calls[:4]
    assert "systemctl reload-or-restart -- gha-fence.service" in calls
    assert [c for c in calls if c.startswith("systemctl stop gha-slot@")]


def test_a_queued_firewall_restart_waits_while_a_slot_is_busy(
    tmp_path: Path, host: Path
) -> None:
    queue = _queue_a_failed_ufw_restart(tmp_path)
    result, calls = run_apply(
        tmp_path,
        allow="true",
        unattended="true",
        plans=(CLEAN_PLAN,),
        active="ufw.service",
        busy_rc="0",
    )
    assert result.returncode == 5, result.stdout + result.stderr
    assert not [c for c in calls if c.startswith("systemctl")]
    assert queue.read_text().split() == ["ufw.service"]


def test_a_queued_firewall_restart_is_not_retried_on_rules_that_no_longer_parse(
    tmp_path: Path, host: Path
) -> None:
    queue = _queue_a_failed_ufw_restart(tmp_path)
    result, calls = run_apply(
        tmp_path,
        allow="true",
        unattended="true",
        plans=(CLEAN_PLAN,),
        active="ufw.service",
        rejected_rules="ufw-after.rules",
    )
    assert result.returncode == 6, result.stdout + result.stderr
    assert not [c for c in calls if c.startswith("systemctl")]
    assert queue.read_text().split() == ["ufw.service"]


def test_a_queued_firewall_restart_is_never_retried_without_the_runner_flag(
    tmp_path: Path, host: Path
) -> None:
    queue = _queue_a_failed_ufw_restart(tmp_path)
    result, calls = run_apply(tmp_path, plans=(CLEAN_PLAN,), active="ufw.service")
    assert result.returncode == 6, result.stdout + result.stderr
    assert "a firewall restart is queued" in result.stderr and calls == []
    assert queue.read_text().split() == ["ufw.service"]


def test_the_manual_apply_neither_checks_nor_restarts_the_firewall(
    tmp_path: Path, host: Path
) -> None:
    result, calls = run_apply(
        tmp_path, allow="true", plans=(FIREWALL_PLAN, CLEAN_PLAN), active="ufw.service"
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not [c for c in calls if "--test" in c or "ufw.service" in c]


def test_unattended_still_applies_a_runner_change(tmp_path: Path, host: Path) -> None:
    result, calls = run_apply(
        tmp_path, allow="true", unattended="true", plans=(RUNNER_PLAN, CLEAN_PLAN)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "pc:apply-system: applied; plan is clean" in result.stdout
    assert any("--only files" in c for c in calls)


def test_on_the_pc_host_the_payload_runs_directly_not_over_ssh(tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub(bindir, "ssh", f'echo "$*" >> "{tmp_path}/ssh-calls"; exit 255')
    stub(bindir, "flock", "exit 0")
    result = subprocess.run(
        ["bash", str(APPLY)],
        text=True,
        capture_output=True,
        env={
            **CLEAN_ENV,
            "HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "MISE_ENV": "linux,pc",
            "PATH": f"{bindir}:{os.environ['PATH']}",
        },
    )
    # The payload ran here and stopped at its first guard (this HOME has no checkout): not exit 4, no ssh.
    assert result.returncode == 3 and "no checkout at" in result.stderr
    assert not (tmp_path / "ssh-calls").exists()
