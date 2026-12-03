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
        'if [[ "$1 $2" == "is-active --quiet" && "$3" == ghajobs.slice ]]; then exit 0; fi\n'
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

    memory_max = tmp_path / "memory.max"
    config = tmp_path / "runner.json"
    calls = tmp_path / "systemctl.calls"
    function = (
        _budget_function()
        .replace("/usr/bin/systemctl", str(systemctl))
        .replace("/sys/fs/cgroup/ghajobs.slice/memory.max", str(memory_max))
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
) -> subprocess.CompletedProcess[str]:
    bash, paths = budget_runner
    Path(paths["config"]).write_text(json.dumps({"defaults": {}, "slots": slots}))
    Path(paths["memory_max"]).write_text(str(limit_gib * 1024**3))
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
    }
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
