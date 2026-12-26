"""Exercise the installed launcher's shared runner memory budget check."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TypedDict

import pytest

LAUNCHER = (
    Path(__file__).resolve().parents[1] / "unix/home/.config/mise/assets/pc/gha-slot"
)


class BudgetFixture(TypedDict):
    script: str
    env: dict[str, str]
    config: str
    memory_max: str
    calls: str
    containers: str
    systemctl: str
    docker: str


def _budget_function() -> str:
    source = LAUNCHER.read_text()
    start = source.index("memory_bytes() {")
    end = source.index("\n}\n\nonce()", start) + 2
    return source[start:end]


@pytest.fixture
def budget_runner(tmp_path: Path) -> tuple[str, BudgetFixture]:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is required to exercise the runner budget policy")

    systemctl = tmp_path / "systemctl"
    systemctl.write_text(
        "#!/bin/bash\n"
        'printf "%s\\n" "$*" >>"$SYSTEMCTL_CALLS"\n'
        'if [[ "$1 $2" == "is-active --quiet" && "$3" == ghajobs.slice ]]; then\n'
        '  [[ "$SLICE_ACTIVE" == true ]] && exit 0 || exit 3\n'
        "fi\n"
        'if [[ "$1 $2 $3" == "show --property=MemoryMax --value" && "$4" == ghajobs.slice ]]; then printf "%s\\n" "$SYSTEMD_MEMORY_MAX"; exit 0; fi\n'
        "unit=${@: -1}\n"
        'if [[ "$1" == is-active ]]; then\n'
        '  [[ ",$ACTIVE_UNITS," == *",$unit,"* ]] && { printf active; exit 0; }\n'
        '  [[ ",$UNKNOWN_ACTIVE_UNITS," == *",$unit,"* ]] && { printf unknown; exit 5; }\n'
        "  printf inactive; exit 3\n"
        "fi\n"
        'if [[ "$1" == is-enabled ]]; then\n'
        '  [[ ",$ENABLED_UNITS," == *",$unit,"* ]] && { printf enabled; exit 0; }\n'
        '  [[ ",$UNKNOWN_ENABLED_UNITS," == *",$unit,"* ]] && { printf mysterious; exit 0; }\n'
        "  printf disabled; exit 1\n"
        "fi\n"
        "exit 9\n"
    )
    systemctl.chmod(0o755)

    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/bash\n"
        'if [[ "$1" == ps ]]; then awk -F "\\t" "NF { print \\$1 }" "$CONTAINER_DATA"; exit 0; fi\n'
        'if [[ "$1" == inspect && "$2" == --format ]]; then\n'
        '  awk -F "\\t" -v id="$4" \'$1 == id { printf "%s|%s|%s|%s|%s|%s\\n", $2, $3, $4, $5, $6, $7; found=1 } END { exit !found }\' "$CONTAINER_DATA"; exit $?\n'
        "fi\n"
        "exit 9\n"
    )
    docker.chmod(0o755)

    memory_max = tmp_path / "memory.max"
    config = tmp_path / "runner.json"
    calls = tmp_path / "systemctl.calls"
    containers = tmp_path / "containers.tsv"
    containers.touch()
    function = (
        _budget_function()
        .replace("/usr/bin/systemctl", str(systemctl))
        .replace("/sys/fs/cgroup/ghajobs.slice/memory.max", str(memory_max))
        .replace("docker ", f"{docker} ")
        # Linux uses Bash 4 associative arrays. Translate those few lookups to
        # indexed arrays in the extracted copy so policy runs on macOS Bash 3.2.
        .replace(
            "local -A reservations=() live_round_allocations=() live_manual_allocations=()",
            "local -a reservations=() live_round_allocations=() live_manual_allocations=()",
        )
        .replace(
            "local -a configured_slots=()\n",
            'local -a configured_slots=()\n  local index\n  slot_index() { local target=$1 i; for ((i=0; i<${#configured_slots[@]}; i++)); do [[ ${configured_slots[$i]} == "$target" ]] && { printf "%s" "$i"; return 0; }; done; return 1; }\n',
        )
        .replace(
            'live_round_allocations["$slot"]=0',
            "live_round_allocations[${#configured_slots[@]}-1]=0",
        )
        .replace(
            'live_manual_allocations["$slot"]=0',
            "live_manual_allocations[${#configured_slots[@]}-1]=0",
        )
        .replace(
            '[[ "$reserve" == 1 ]] && reservations["$slot"]=$bytes',
            'if [[ "$reserve" == 1 ]]; then index=$(slot_index "$slot"); reservations[$index]=$bytes; fi',
        )
        .replace(
            '(( allocation <= 9223372036854775807 - live_round_allocations["$matched_slot"] )) ||',
            'index=$(slot_index "$matched_slot") || die "cannot map live container to configured slot"\n        (( allocation <= 9223372036854775807 - live_round_allocations[$index] )) ||',
        )
        .replace(
            'live_round_allocations["$matched_slot"]=$((live_round_allocations["$matched_slot"] + allocation))',
            "live_round_allocations[$index]=$((live_round_allocations[$index] + allocation))",
        )
        .replace(
            '(( allocation <= 9223372036854775807 - live_manual_allocations["$matched_slot"] )) ||',
            'index=$(slot_index "$matched_slot") || die "cannot map manual container to configured slot"\n        (( allocation <= 9223372036854775807 - live_manual_allocations[$index] )) ||',
        )
        .replace(
            'live_manual_allocations["$matched_slot"]=$((live_manual_allocations["$matched_slot"] + allocation))',
            "live_manual_allocations[$index]=$((live_manual_allocations[$index] + allocation))",
        )
        .replace(
            'reserve=${reservations["$slot"]:-0}\n    bytes=${live_round_allocations["$slot"]:-0}',
            'index=$(slot_index "$slot")\n    reserve=${reservations[$index]:-0}\n    bytes=${live_round_allocations[$index]:-0}',
        )
        .replace(
            'bytes=${live_manual_allocations["$slot"]:-0}',
            "bytes=${live_manual_allocations[$index]:-0}",
        )
    )
    script = f"""\
set -euo pipefail
CONF={json.dumps(str(config))}
die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
{function}
check_toolchains_memory_budget "${{REQUIRE_CANDIDATE:-0}}" "${{PLANNED_MEMORY_CAP:-}}"
"""
    env = {
        key: os.environ[key] for key in ("PATH", "HOME", "USER") if key in os.environ
    }
    env.update(
        SYSTEMCTL_CALLS=str(calls),
        CONTAINER_DATA=str(containers),
        SYSTEMD_MEMORY_MAX=str(32 * 1024**3),
        SLICE_ACTIVE="true",
        ACTIVE_UNITS="",
        ENABLED_UNITS="",
        UNKNOWN_ACTIVE_UNITS="",
        UNKNOWN_ENABLED_UNITS="",
    )
    return bash, {
        "script": script,
        "env": env,
        "config": str(config),
        "memory_max": str(memory_max),
        "calls": str(calls),
        "containers": str(containers),
        "systemctl": str(systemctl),
        "docker": str(docker),
    }


def run_budget(
    budget_runner: tuple[str, BudgetFixture],
    *,
    slots: dict[str, dict[str, str]],
    active: tuple[str, ...] = (),
    enabled: tuple[str, ...] = (),
    unknown_active: tuple[str, ...] = (),
    unknown_enabled: tuple[str, ...] = (),
    limit_gib: int = 32,
    require_candidate: bool = False,
    slice_active: bool = True,
    containers: tuple[tuple[str, str, str, int, bool, str, str], ...] = (),
    memory_cap: str = "",
) -> subprocess.CompletedProcess[str]:
    bash, paths = budget_runner
    Path(paths["config"]).write_text(json.dumps({"defaults": {}, "slots": slots}))
    Path(paths["memory_max"]).write_text(str(limit_gib * 1024**3))
    Path(paths["containers"]).write_text(
        "".join(
            f"{cid}\t{name}\t{parent}\t{allocation}\t{str(running).lower()}\t{service_slot}\t{round_id}\n"
            for cid, name, parent, allocation, running, service_slot, round_id in containers
        )
    )
    env = {
        **paths["env"],
        "ACTIVE_UNITS": ",".join(f"gha-slot@{slot}.service" for slot in active),
        "ENABLED_UNITS": ",".join(f"gha-slot@{slot}.service" for slot in enabled),
        "UNKNOWN_ACTIVE_UNITS": ",".join(
            f"gha-slot@{slot}.service" for slot in unknown_active
        ),
        "UNKNOWN_ENABLED_UNITS": ",".join(
            f"gha-slot@{slot}.service" for slot in unknown_enabled
        ),
        "REQUIRE_CANDIDATE": str(int(require_candidate)),
        "PLANNED_MEMORY_CAP": memory_cap,
        "SLICE_ACTIVE": str(slice_active).lower(),
        "SYSTEMD_MEMORY_MAX": str(limit_gib * 1024**3),
    }
    if not slice_active:
        Path(paths["memory_max"]).unlink(missing_ok=True)
    return subprocess.run(
        [bash, "-c", paths["script"]],
        env=env,
        check=False,
        text=True,
        capture_output=True,
    )


@pytest.mark.parametrize(
    ("slots", "active", "enabled", "limit_gib", "fits"),
    [
        (
            {
                "active": {"memory": "24g"},
                "stopped": {"memory": "64g"},
                "toolchains": {"memory": "8g"},
            },
            ("active",),
            (),
            32,
            True,
        ),
        (
            {"active": {"memory": "25g"}, "toolchains": {"memory": "8g"}},
            ("active",),
            (),
            32,
            False,
        ),
        (
            {"enabled": {"memory": "24g"}, "toolchains": {"memory": "8g"}},
            (),
            ("enabled",),
            32,
            True,
        ),
        (
            {"enabled": {"memory": "25g"}, "toolchains": {"memory": "8g"}},
            (),
            ("enabled",),
            32,
            False,
        ),
        (
            {"stopped": {"memory": "64g"}, "toolchains": {"memory": "8g"}},
            (),
            (),
            32,
            True,
        ),
    ],
    ids=["active-fit", "active-over", "enabled-fit", "enabled-over", "stopped-skipped"],
)
def test_budget_counts_active_enabled_and_disabled_toolchains_candidate(
    budget_runner: tuple[str, BudgetFixture],
    slots: dict[str, dict[str, str]],
    active: tuple[str, ...],
    enabled: tuple[str, ...],
    limit_gib: int,
    fits: bool,
) -> None:
    result = run_budget(
        budget_runner,
        slots=slots,
        active=active,
        enabled=enabled,
        limit_gib=limit_gib,
    )
    assert (result.returncode == 0) is fits, result.stderr
    assert ("including the toolchains candidate fit" in result.stdout) is fits
    calls = Path(budget_runner[1]["calls"]).read_text().splitlines()
    assert "is-active --quiet ghajobs.slice" in calls
    assert not any("start " in call for call in calls)
    assert not any("toolchains" in call for call in calls)


def test_required_candidate_must_exist_and_is_always_counted(
    budget_runner: tuple[str, BudgetFixture],
) -> None:
    ordinary = run_budget(
        budget_runner, slots={"active": {"memory": "8g"}}, active=("active",)
    )
    assert ordinary.returncode == 0, ordinary.stderr
    assert "candidate not provisioned" in ordinary.stdout
    absent = run_budget(
        budget_runner,
        slots={"active": {"memory": "8g"}},
        active=("active",),
        require_candidate=True,
    )
    assert absent.returncode != 0
    assert "toolchains qualification slot is not provisioned" in absent.stderr

    included_when_disabled = run_budget(
        budget_runner,
        slots={"active": {"memory": "25g"}, "toolchains": {"memory": "8g"}},
        active=("active",),
        limit_gib=32,
        require_candidate=True,
    )
    assert included_when_disabled.returncode != 0
    assert "exceed ghajobs.slice memory.max" in included_when_disabled.stderr


@pytest.mark.parametrize(
    ("candidate_state", "base_gib", "fits"),
    [
        ("active", 24, True),
        ("active", 25, False),
        ("enabled", 24, True),
        ("enabled", 25, False),
        ("stopped", 24, True),
        ("stopped", 25, False),
    ],
    ids=[
        "active-fit",
        "active-over",
        "enabled-fit",
        "enabled-over",
        "stopped-fit",
        "stopped-over",
    ],
)
def test_toolchains_candidate_memory_is_projected_in_every_service_state(
    budget_runner: tuple[str, BudgetFixture],
    candidate_state: str,
    base_gib: int,
    fits: bool,
) -> None:
    result = run_budget(
        budget_runner,
        slots={"active": {"memory": f"{base_gib}g"}, "toolchains": {"memory": "8g"}},
        active=("active", "toolchains") if candidate_state == "active" else ("active",),
        enabled=("toolchains",) if candidate_state == "enabled" else (),
        limit_gib=32,
        require_candidate=True,
    )
    assert (result.returncode == 0) is fits, result.stderr
    calls = Path(budget_runner[1]["calls"]).read_text().splitlines()
    assert not any("toolchains" in call for call in calls)


@pytest.mark.parametrize(
    ("second_listing", "error"),
    [
        ("exit 0", ""),
        ("echo ghost", "cannot inspect a live container"),
        ("exit 1", "cannot list live containers"),
    ],
    ids=["vanished", "still-listed", "docker-silent"],
)
def test_budget_skips_only_a_container_that_vanished_after_the_listing(
    budget_runner: tuple[str, BudgetFixture], second_listing: str, error: str
) -> None:
    Path(budget_runner[1]["docker"]).write_text(
        "#!/bin/bash\n"
        '[[ "$1" == ps ]] || exit 1\n'
        f'[[ ! -e "$0.listed" ]] || {{ {second_listing}; exit 0; }}\n'
        ': >"$0.listed"; echo ghost\n'
    )
    result = run_budget(
        budget_runner, slots={"active": {"memory": "8g"}}, active=("active",)
    )
    assert (result.returncode == 0) is not bool(error), result.stderr
    assert error in result.stderr


def test_cold_slice_budget_check_is_read_only() -> None:
    source = _budget_function()
    assert "systemctl start" not in source
    assert "systemctl show --property=MemoryMax --value ghajobs.slice" in source


def test_cold_slice_doctor_projection_uses_configured_cap_without_starting_it(
    budget_runner: tuple[str, BudgetFixture],
) -> None:
    result = run_budget(
        budget_runner,
        slots={"toolchains": {"memory": "8g"}},
        slice_active=False,
        limit_gib=32,
    )
    assert result.returncode == 0, result.stderr
    calls = Path(budget_runner[1]["calls"]).read_text().splitlines()
    assert "show --property=MemoryMax --value ghajobs.slice" in calls
    assert not any("start " in call for call in calls)


@pytest.mark.skipif(
    sys.platform != "linux", reason="exercise the installed Linux launcher"
)
def test_planned_memory_cap_projects_current_fleet_before_slice_deployment(
    tmp_path: Path,
    budget_runner: tuple[str, BudgetFixture],
) -> None:
    bash, paths = budget_runner
    Path(paths["config"]).write_text(
        json.dumps({"defaults": {}, "slots": {"legacy": {"memory": "24g"}}})
    )
    launcher = tmp_path / "gha-slot"
    launcher.write_text(
        LAUNCHER.read_text().replace("/usr/bin/systemctl", paths["systemctl"])
    )
    result = subprocess.run(
        [bash, str(launcher), "budget-check", "--memory-cap", "32g"],
        env={
            **paths["env"],
            "GHA_RUNNER_CONFIG": paths["config"],
            "PATH": f"{Path(paths['docker']).parent}:{paths['env']['PATH']}",
            "ACTIVE_UNITS": "gha-slot@legacy.service",
            "SLICE_ACTIVE": "false",
            "SYSTEMD_MEMORY_MAX": str(64 * 1024**3),
        },
        check=False,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert "fit planned MemoryMax 32g" in result.stdout
    calls = Path(paths["calls"]).read_text().splitlines()
    assert not any("ghajobs.slice" in call for call in calls)
    assert not any("start " in call for call in calls)


def test_planned_memory_cap_includes_candidate_after_slot_provisioning(
    budget_runner: tuple[str, BudgetFixture],
) -> None:
    result = run_budget(
        budget_runner,
        slots={"legacy": {"memory": "25g"}, "toolchains": {"memory": "8g"}},
        active=("legacy",),
        slice_active=False,
        limit_gib=64,
        memory_cap="32g",
    )
    assert result.returncode != 0
    assert "exceed ghajobs.slice memory.max" in result.stderr
    calls = Path(budget_runner[1]["calls"]).read_text().splitlines()
    assert not any("ghajobs.slice" in call for call in calls)


@pytest.mark.parametrize("memory_cap", ["max", "0", "9223372036854775808"])
def test_planned_memory_cap_rejects_unlimited_zero_or_overflow(
    budget_runner: tuple[str, BudgetFixture], memory_cap: str
) -> None:
    result = run_budget(
        budget_runner,
        slots={"toolchains": {"memory": "8g"}},
        memory_cap=memory_cap,
    )
    assert result.returncode != 0
    assert "runner memory budget is not finite or representable" in result.stderr


@pytest.mark.parametrize(
    ("reservations", "containers", "fits"),
    [
        (
            {"active": {"memory": "16g"}, "toolchains": {"memory": "8g"}},
            (
                (
                    "managed",
                    "pc-x86-active-service",
                    "ghajobs.slice",
                    16 * 1024**3,
                    True,
                    "active",
                    "service-round",
                ),
                (
                    "manual",
                    "pc-x86-active-exec-1",
                    "ghajobs.slice",
                    8 * 1024**3,
                    True,
                    "",
                    "",
                ),
            ),
            True,
        ),
        (
            {"active": {"memory": "16g"}, "toolchains": {"memory": "8g"}},
            (
                (
                    "managed",
                    "pc-x86-active-service",
                    "ghajobs.slice",
                    16 * 1024**3,
                    True,
                    "active",
                    "service-round",
                ),
                (
                    "manual",
                    "pc-x86-active-exec-1",
                    "ghajobs.slice",
                    12 * 1024**3,
                    True,
                    "",
                    "",
                ),
            ),
            False,
        ),
        (
            {"active": {"memory": "16g"}, "toolchains": {"memory": "8g"}},
            (
                (
                    "manual",
                    "pc-x86-active-exec-1",
                    "ghajobs.slice",
                    16 * 1024**3,
                    True,
                    "",
                    "",
                ),
            ),
            False,
        ),
        (
            {"toolchains": {"memory": "8g"}},
            (
                (
                    "candidate",
                    "pc-x86-toolchains-qualification-1",
                    "ghajobs.slice",
                    8 * 1024**3,
                    True,
                    "",
                    "qualification-round",
                ),
            ),
            True,
        ),
        (
            {"active": {"memory": "16g"}, "toolchains": {"memory": "8g"}},
            (
                (
                    "legacy-service",
                    "pc-x86-active-20261203120000",
                    "ghajobs.slice",
                    16 * 1024**3,
                    True,
                    "",
                    "old-round-label",
                ),
            ),
            False,
        ),
        (
            {"manual": {"memory": "64g"}, "toolchains": {"memory": "8g"}},
            (
                (
                    "manual-a",
                    "pc-x86-manual-warm-1",
                    "ghajobs.slice",
                    8 * 1024**3,
                    True,
                    "",
                    "",
                ),
                (
                    "manual-b",
                    "pc-x86-manual-exec-1",
                    "ghajobs.slice",
                    8 * 1024**3,
                    True,
                    "",
                    "",
                ),
            ),
            True,
        ),
        (
            {"active": {"memory": "16g"}, "toolchains": {"memory": "8g"}},
            (
                (
                    "other",
                    "untracked-container",
                    "ghajobs.slice",
                    8 * 1024**3,
                    True,
                    "",
                    "",
                ),
            ),
            True,
        ),
        (
            {"active": {"memory": "24g"}, "toolchains": {"memory": "8g"}},
            (("other", "untracked-container", "ghajobs.slice", 1, True, "", ""),),
            False,
        ),
    ],
    ids=[
        "service-plus-manual-no-double-count",
        "service-plus-manual-over",
        "manual-container-adds-to-idle-service-reservation",
        "one-shot-candidate-uses-exclusive-reservation",
        "pre-upgrade-unmarked-service-round-is-conservative-extra",
        "disabled-manual-consumers",
        "unattributed-consumer-fit",
        "unattributed-consumer-over",
    ],
)
def test_budget_accounts_live_slice_containers_without_double_counting(
    budget_runner: tuple[str, BudgetFixture],
    reservations: dict[str, dict[str, str]],
    containers: tuple[tuple[str, str, str, int, bool, str, str], ...],
    fits: bool,
) -> None:
    result = run_budget(
        budget_runner,
        slots=reservations,
        active=tuple(slot for slot in reservations if slot == "active"),
        containers=containers,
    )
    assert (result.returncode == 0) is fits, result.stderr


def _production_slots() -> dict[str, dict[str, str]]:
    root = Path(__file__).resolve().parents[1] / "unix/home/.config/mise/assets/pc"
    config = json.loads((root / "runner.json").read_text())
    default = config["defaults"]["memory"]
    return {
        name: {"memory": slot.get("memory", default)}
        for name, slot in config["slots"].items()
    }


@pytest.mark.parametrize(
    ("service_slot", "fits"),
    [("glaze", True), ("", False)],
    ids=["service-warm-shares-round-allocation", "manual-warm-adds-on-top"],
)
def test_production_slots_fill_the_slice_and_warm_steps_do_not_overflow_it(
    budget_runner: tuple[str, BudgetFixture], service_slot: str, fits: bool
) -> None:
    """The production table reserves exactly the slice; the per-job warm step must not add to it."""
    slots = _production_slots()
    memory = {
        name: int(slot["memory"].removesuffix("g")) for name, slot in slots.items()
    }
    assert sum(memory.values()) == 32
    result = run_budget(
        budget_runner,
        slots=slots,
        active=tuple(slots),
        containers=(
            (
                "warm",
                "pc-x86-glaze-warm-123",
                "ghajobs.slice",
                memory["glaze"] * 1024**3,
                True,
                service_slot,
                "",
            ),
        ),
    )
    assert (result.returncode == 0) is fits, result.stderr


def test_service_round_warm_step_carries_the_service_slot_label() -> None:
    source = LAUNCHER.read_text()
    warm = source[
        source.index("warm() {") : source.index("\n}\n", source.index("warm() {"))
    ]
    assert '--label "gha-slot.service-slot=$SLOT"' in warm
    assert '"${warm_labels[@]}"' in warm
    once = source[source.index("once() {") : source.index("\n}\n\ntest_run()")]
    assert "WARM_SERVICE_ROUND=$managed_service_round warm" in once


def test_volume_ownership_helpers_have_finite_slice_limits() -> None:
    source = LAUNCHER.read_text()
    helper_start = source.index("volume_helper_limits() {")
    helper_end = source.index("\n}\n", helper_start) + 2
    helper = source[helper_start:helper_end]
    assert "--memory 512m --memory-swap 512m" in helper
    assert "--pids-limit 64" in helper

    start = source.index("ensure_volumes() {")
    end = source.index("\n}\n\nwipe()", start) + 2
    ensure_volumes = source[start:end]
    assert ensure_volumes.count('"${helper_limits[@]}"') == 2
    assert "--cgroup-parent ghajobs.slice" in ensure_volumes


def test_service_rounds_have_explicit_provenance_after_cgroup_guard() -> None:
    source = LAUNCHER.read_text()
    start = source.index("once() {")
    end = source.index("\n}\n\ntest_run()", start) + 2
    once = source[start:end]
    guard = once.index('[[ $(</proc/self/cgroup) == */"gha-slot@$SLOT.service" ]]')
    marker = once.index('args+=(--label "gha-slot.service-slot=$SLOT")')
    assert guard < marker
    assert 'if [[ "$managed_service_round" == 1 ]]; then' in once
    assert 'elif [[ "$REPO" == toolchains ]]; then' in once


@pytest.mark.parametrize(
    ("slots", "unknown_active", "unknown_enabled", "memory_limit"),
    [
        ([{"memory": "8g"}], (), (), "32"),
        ({"toolchains": {"memory": "broken"}}, (), (), "32"),
        ({"a": {"memory": "8g"}}, ("a",), (), "max"),
        ({"a": {"memory": "8g"}}, ("a",), (), "0"),
        ({"a": {"memory": "8g"}}, (), ("a",), "32"),
        ({"a": {"memory": "8g"}}, ("a",), (), "32"),
    ],
    ids=[
        "malformed-config",
        "malformed-memory",
        "unlimited-budget",
        "zero-budget",
        "unknown-enabled-state",
        "unknown-active-state",
    ],
)
def test_budget_check_fails_closed_on_malformed_or_unknown_state(
    budget_runner: tuple[str, BudgetFixture],
    slots: object,
    unknown_active: tuple[str, ...],
    unknown_enabled: tuple[str, ...],
    memory_limit: str,
) -> None:
    _, paths = budget_runner
    Path(paths["config"]).write_text(json.dumps({"defaults": {}, "slots": slots}))
    Path(paths["memory_max"]).write_text(memory_limit)
    env = {
        **paths["env"],
        "ACTIVE_UNITS": "",
        "ENABLED_UNITS": "",
        "UNKNOWN_ACTIVE_UNITS": ",".join(
            f"gha-slot@{slot}.service" for slot in unknown_active
        ),
        "UNKNOWN_ENABLED_UNITS": ",".join(
            f"gha-slot@{slot}.service" for slot in unknown_enabled
        ),
        "REQUIRE_CANDIDATE": "0",
    }
    result = subprocess.run(
        [budget_runner[0], "-c", paths["script"]],
        env=env,
        check=False,
        text=True,
        capture_output=True,
    )
    assert result.returncode != 0
