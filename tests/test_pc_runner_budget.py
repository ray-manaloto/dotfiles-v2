"""Exercise the installed launcher's shared runner memory budget check."""

import json
import os
import shutil
import subprocess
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


def _budget_function() -> str:
    source = LAUNCHER.read_text()
    start = source.index("check_toolchains_memory_budget() {")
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
        '  awk -F "\\t" -v id="$4" \'$1 == id { printf "%s|%s|%s|%s\\n", $2, $3, $4, $5; found=1 } END { exit !found }\' "$CONTAINER_DATA"; exit $?\n'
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
            "local -A reservations=() live_allocations=()",
            "local -a reservations=() live_allocations=()",
        )
        .replace(
            "local -a configured_slots=()\n",
            'local -a configured_slots=()\n  local index\n  slot_index() { local target=$1 i; for ((i=0; i<${#configured_slots[@]}; i++)); do [[ ${configured_slots[$i]} == "$target" ]] && { printf "%s" "$i"; return 0; }; done; return 1; }\n',
        )
        .replace(
            'live_allocations["$slot"]=0',
            "live_allocations[${#configured_slots[@]}-1]=0",
        )
        .replace(
            '[[ "$reserve" == 1 ]] && reservations["$slot"]=$bytes',
            'if [[ "$reserve" == 1 ]]; then index=$(slot_index "$slot"); reservations[$index]=$bytes; fi',
        )
        .replace(
            '(( allocation <= 9223372036854775807 - live_allocations["$matched_slot"] )) ||',
            'index=$(slot_index "$matched_slot") || die "cannot map live container to configured slot"\n      (( allocation <= 9223372036854775807 - live_allocations[$index] )) ||',
        )
        .replace(
            'live_allocations["$matched_slot"]=$((live_allocations["$matched_slot"] + allocation))',
            "live_allocations[$index]=$((live_allocations[$index] + allocation))",
        )
        .replace(
            'reserve=${reservations["$slot"]:-0}\n    bytes=${live_allocations["$slot"]:-0}',
            'index=$(slot_index "$slot")\n    reserve=${reservations[$index]:-0}\n    bytes=${live_allocations[$index]:-0}',
        )
    )
    script = f"""\
set -euo pipefail
CONF={json.dumps(str(config))}
die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
{function}
check_toolchains_memory_budget "${{REQUIRE_CANDIDATE:-0}}"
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
    containers: tuple[tuple[str, str, str, int, bool], ...] = (),
) -> subprocess.CompletedProcess[str]:
    bash, paths = budget_runner
    Path(paths["config"]).write_text(json.dumps({"defaults": {}, "slots": slots}))
    Path(paths["memory_max"]).write_text(str(limit_gib * 1024**3))
    Path(paths["containers"]).write_text(
        "".join(
            f"{cid}\t{name}\t{parent}\t{allocation}\t{str(running).lower()}\n"
            for cid, name, parent, allocation, running in containers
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


@pytest.mark.parametrize(
    ("reservations", "containers", "fits"),
    [
        (
            {"active": {"memory": "24g"}, "toolchains": {"memory": "8g"}},
            (
                (
                    "managed",
                    "pc-x86-active-service",
                    "ghajobs.slice",
                    16 * 1024**3,
                    True,
                ),
                ("manual", "pc-x86-active-exec-1", "ghajobs.slice", 8 * 1024**3, True),
            ),
            True,
        ),
        (
            {"active": {"memory": "24g"}, "toolchains": {"memory": "8g"}},
            (
                (
                    "managed",
                    "pc-x86-active-service",
                    "ghajobs.slice",
                    16 * 1024**3,
                    True,
                ),
                ("manual", "pc-x86-active-exec-1", "ghajobs.slice", 12 * 1024**3, True),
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
                ),
                (
                    "manual-b",
                    "pc-x86-manual-exec-1",
                    "ghajobs.slice",
                    8 * 1024**3,
                    True,
                ),
            ),
            True,
        ),
        (
            {"active": {"memory": "16g"}, "toolchains": {"memory": "8g"}},
            (("other", "untracked-container", "ghajobs.slice", 8 * 1024**3, True),),
            True,
        ),
        (
            {"active": {"memory": "24g"}, "toolchains": {"memory": "8g"}},
            (("other", "untracked-container", "ghajobs.slice", 1, True),),
            False,
        ),
    ],
    ids=[
        "service-plus-manual-no-double-count",
        "service-plus-manual-over",
        "disabled-manual-consumers",
        "unattributed-consumer-fit",
        "unattributed-consumer-over",
    ],
)
def test_budget_accounts_live_slice_containers_without_double_counting(
    budget_runner: tuple[str, BudgetFixture],
    reservations: dict[str, dict[str, str]],
    containers: tuple[tuple[str, str, str, int, bool], ...],
    fits: bool,
) -> None:
    result = run_budget(
        budget_runner,
        slots=reservations,
        active=tuple(slot for slot in reservations if slot == "active"),
        containers=containers,
    )
    assert (result.returncode == 0) is fits, result.stderr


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
