"""Exercise the dedicated toolchains runner's GitHub policy and dry-run wiring."""

import json
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "unix/home/.config/mise/assets/pc/gha-slot"
TOOLCHAINS_REPOSITORY_ID = 1479802645
TOOLCHAINS_WORKFLOW = (
    "ray-manaloto/toolchains/.github/workflows/build.yml@refs/heads/main"
)
GROUP_FUNCTION_START = "check_toolchains_group() {"
GROUP_FUNCTION_END = "\n}\n\n# Trusted step:"


def _jq_environment() -> dict[str, str]:
    env = {
        key: os.environ[key] for key in ("PATH", "HOME", "USER") if key in os.environ
    }
    try:
        subprocess.run(
            ["jq", "-ne", "true"], env=env, check=True, stdout=subprocess.DEVNULL
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        pytest.fail(
            f"Toolchains policy tests require a working jq: {exc}", pytrace=False
        )
    return env


def _bash_candidates() -> list[str]:
    candidates = [os.environ.get("TOOLCHAINS_TEST_BASH"), shutil.which("bash")]
    candidates.extend(
        [
            "/opt/homebrew/bin/bash",
            "/usr/local/bin/bash",
            "/opt/local/bin/bash",
            "/bin/bash",
            "/usr/bin/bash",
        ]
    )
    return list(dict.fromkeys(path for path in candidates if path))


def _bash(minimum_major: int) -> str | None:
    for candidate in _bash_candidates():
        try:
            version = subprocess.run(
                [candidate, "--version"], check=True, text=True, capture_output=True
            ).stdout.splitlines()[0]
        except (OSError, subprocess.CalledProcessError, IndexError):
            continue
        major = version.split("version ", 1)[-1].split(".", 1)[0]
        if major.isdigit() and int(major) >= minimum_major:
            return candidate
    return None


@pytest.fixture
def jq_environment() -> dict[str, str]:
    return _jq_environment()


@pytest.fixture
def bash_executable() -> str:
    bash = _bash(3)
    if bash is None:
        pytest.skip("Bash is required for shell policy checks")
    return bash


@pytest.fixture
def bash4_executable() -> str:
    bash = _bash(4)
    if bash is None:
        pytest.skip("the Linux launcher requires Bash 4 or newer")
    return bash


def _group_payload(group_id: int = 42) -> dict:
    return {
        "id": group_id,
        "name": "toolchains-ci",
        "default": False,
        "visibility": "selected",
        "allows_public_repositories": True,
        "restricted_to_workflows": True,
        "selected_workflows": [TOOLCHAINS_WORKFLOW],
    }


def _group_check_function() -> str:
    source = LAUNCHER.read_text()
    start = source.index(GROUP_FUNCTION_START)
    end = source.index(GROUP_FUNCTION_END, start) + 2
    return source[start:end]


def _launcher_function(start_marker: str, end_marker: str) -> str:
    source = LAUNCHER.read_text()
    start = source.index(start_marker)
    end = source.index(end_marker, start) + 2
    return source[start:end]


def _api_function() -> str:
    return _launcher_function(
        "api() { # method path [json]", "\n}\n\n# Check immediately"
    )


def _once_function() -> str:
    return _launcher_function("once() {", "\n}\n\ntest_run()")


def _dispatch_arm(start_marker: str, end_marker: str) -> str:
    source = LAUNCHER.read_text()
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return source[start:end]


def _check_group(
    tmp_path: Path,
    jq_environment: dict[str, str],
    bash_executable: str,
    group: object,
    repositories: object,
    runners: object | None = None,
) -> subprocess.CompletedProcess[str]:
    group_file = tmp_path / "group.json"
    repositories_file = tmp_path / "repositories.json"
    runners_file = tmp_path / "runners.json"
    group_file.write_text(json.dumps(group))
    repositories_file.write_text(json.dumps(repositories))
    runners_file.write_text(
        json.dumps(
            runners if runners is not None else {"total_count": 0, "runners": []}
        )
    )
    script = f"""\
set -euo pipefail
OWNER=ray-manaloto
GROUP_ID=42
TOOLCHAINS_WORKFLOW={json.dumps(TOOLCHAINS_WORKFLOW)}
GROUP_FILE={json.dumps(str(group_file))}
REPOSITORIES_FILE={json.dumps(str(repositories_file))}
RUNNERS_FILE={json.dumps(str(runners_file))}
die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
api() {{
  case "$2" in
    /orgs/ray-manaloto/actions/runner-groups/42) cat "$GROUP_FILE" ;;
    /orgs/ray-manaloto/actions/runner-groups/42/repositories) cat "$REPOSITORIES_FILE" ;;
    /orgs/ray-manaloto/actions/runner-groups/42/runners?per_page=100) cat "$RUNNERS_FILE" ;;
    *) return 1 ;;
  esac
}}
{_group_check_function()}
check_toolchains_group
"""
    return subprocess.run(
        [bash_executable, "-c", script],
        env=jq_environment,
        text=True,
        capture_output=True,
    )


def _repository_payload(repository_id: int = TOOLCHAINS_REPOSITORY_ID) -> dict:
    return {"total_count": 1, "repositories": [{"id": repository_id}]}


def test_toolchains_group_accepts_only_the_dedicated_group_and_repository(
    tmp_path: Path, jq_environment: dict[str, str], bash_executable: str
) -> None:
    result = _check_group(
        tmp_path,
        jq_environment,
        bash_executable,
        _group_payload(),
        _repository_payload(),
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "change",
    [
        {"name": "Default"},
        {"default": True},
        {"visibility": "all"},
        {"allows_public_repositories": False},
        {"restricted_to_workflows": False},
        {
            "selected_workflows": [
                "ray-manaloto/toolchains/.github/workflows/other.yml@refs/heads/main"
            ]
        },
        {
            "selected_workflows": [
                TOOLCHAINS_WORKFLOW,
                "ray-manaloto/other/.github/workflows/build.yml@refs/heads/main",
            ]
        },
    ],
)
def test_toolchains_group_rejects_policy_drift(
    tmp_path: Path,
    jq_environment: dict[str, str],
    bash_executable: str,
    change: dict,
) -> None:
    group = _group_payload()
    group.update(change)
    result = _check_group(
        tmp_path, jq_environment, bash_executable, group, _repository_payload()
    )

    assert result.returncode != 0


@pytest.mark.parametrize(
    "repositories",
    [
        {"total_count": 1, "repositories": [{"id": 1467938345}]},
        {
            "total_count": 2,
            "repositories": [
                {"id": TOOLCHAINS_REPOSITORY_ID},
                {"id": 1467938345},
            ],
        },
        {"total_count": 2, "repositories": [{"id": TOOLCHAINS_REPOSITORY_ID}]},
        {"total_count": 1, "repositories": []},
    ],
)
def test_toolchains_group_rejects_other_or_inconsistent_repository_selection(
    tmp_path: Path,
    jq_environment: dict[str, str],
    bash_executable: str,
    repositories: dict,
) -> None:
    result = _check_group(
        tmp_path, jq_environment, bash_executable, _group_payload(), repositories
    )

    assert result.returncode != 0


@pytest.mark.parametrize(
    "runners",
    [
        {"total_count": 1, "runners": [{"id": 12, "name": "unmanaged"}]},
        {"total_count": 0, "runners": [{"id": 12, "name": "inconsistent"}]},
        {"total_count": 1, "runners": []},
    ],
)
def test_toolchains_group_requires_no_existing_runners(
    tmp_path: Path,
    jq_environment: dict[str, str],
    bash_executable: str,
    runners: dict,
) -> None:
    result = _check_group(
        tmp_path,
        jq_environment,
        bash_executable,
        _group_payload(),
        _repository_payload(),
        runners,
    )

    assert result.returncode != 0
    assert "must be empty" in result.stderr


@pytest.mark.parametrize(
    ("cleanup_failure", "expected_status"),
    [("none", 0), ("container", 1), ("runner", 1)],
)
def test_once_posts_jit_config_to_org_endpoint_with_dedicated_group(
    tmp_path: Path,
    jq_environment: dict[str, str],
    bash_executable: str,
    cleanup_failure: str,
    expected_status: int,
) -> None:
    capture = tmp_path / "request.txt"
    events = tmp_path / "cleanup-events.txt"
    docker_args = tmp_path / "docker-args.txt"
    script = f"""\
set -euo pipefail
CAPTURE={json.dumps(str(capture))}
EVENTS={json.dumps(str(events))}
DOCKER_ARGS={json.dumps(str(docker_args))}
OWNER=ray-manaloto REPO=toolchains SCOPE=org RUNNERS=/orgs/ray-manaloto/actions/runners
SLOT=toolchains GROUP_ID=42 LABELS=self-hosted,linux,x64,toolchains-build-v1
TOOLCHAINS_HOOK={json.dumps(str(ROOT / "unix/home/.config/mise/assets/pc/toolchains-admit.sh"))}
MAXMIN=25 TOKEN=fixture IMAGE=fixture
DRAIN_SECONDS=300 STOPPING=0 BG_PID= BG_OUT= WARM_NAME=
SEED='true'
CLEANUP_FAILURE={json.dumps(cleanup_failure)}
die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
load_slot() {{ :; }}
slot_runtime_lock() {{ :; }}
qualification_lock() {{ :; }}
check_toolchains_memory_budget() {{ :; }}
check_service_fence() {{ :; }}
require_toolchains_service_disabled() {{ :; }}
maybe_wipe() {{ :; }}
ensure_volumes() {{ :; }}
check_toolchains_group() {{ :; }}
sleep() {{ :; }}
owner_args() {{ OWNER_ARGS=(--label gha-slot.owner-pid=1); }}
app_token() {{ printf 'fixture-token'; }}
cfg() {{ printf 'https://api.example.test'; }}
stat() {{ printf '0:555'; }}
flock() {{ :; }}
wait_for_runner() {{ :; }}
drop_previous_image() {{ :; }}
mapfile() {{ local line; args=(); while IFS= read -r line; do args[${{#args[@]}}]=$line; done; }}
job_args() {{ printf '%s\\n' run -d --name "$1"; }}
docker() {{ case "$1" in run) printf '%s\\n' "$@" > "$DOCKER_ARGS"; printf 'cid-123\\n' ;; rm) printf 'docker-rm\\n' >> "$EVENTS"; [[ "$CLEANUP_FAILURE" == container ]] && return 1 || return 0 ;; inspect) printf 'unused\\n' ;; *) return 2 ;; esac; }}
curl() {{
  local method= url= body= previous=
  for arg do
    [[ "$previous" == -X ]] && method=$arg
    [[ "$previous" == -d ]] && body=$arg
    previous=$arg
    url=$arg
  done
  if [[ "$method" == POST ]]; then
    printf 'post\\n' >> "$EVENTS"
    printf '%s\\n%s\\n%s\\n' "$method" "$url" "$body" > "$CAPTURE"
    printf '%s\\n' '{{"runner":{{"id":321}},"encoded_jit_config":"opaque"}}'
  else
    printf 'delete\\n' >> "$EVENTS"
    [[ "$CLEANUP_FAILURE" == runner ]] && printf '500' || printf '204'
  fi
}}
{_api_function()}
{_once_function()}
once toolchains manual
"""
    result = subprocess.run(
        [bash_executable, "-c", script],
        env=jq_environment,
        check=False,
        text=True,
        capture_output=True,
    )

    assert result.returncode == expected_status, result.stderr
    if cleanup_failure != "none":
        assert "cleanup" in result.stderr or "could not delete runner" in result.stderr
    method, endpoint, raw_body = capture.read_text().splitlines()
    assert method == "POST"
    assert (
        endpoint
        == "https://api.example.test/orgs/ray-manaloto/actions/runners/generate-jitconfig"
    )
    body = json.loads(raw_body)
    assert re.fullmatch(r"pc-x86-toolchains-\d{14}", body["name"])
    assert body["runner_group_id"] == 42
    assert body["labels"] == ["self-hosted", "linux", "x64", "toolchains-build-v1"]
    assert body["work_folder"] == "_work"
    args = docker_args.read_text().splitlines()
    assert args[args.index("--name") + 1] == body["name"]
    round_labels = [
        args[i + 1]
        for i, arg in enumerate(args[:-1])
        if arg == "--label" and args[i + 1].startswith("gha-slot.round=")
    ]
    assert len(round_labels) == 1
    assert re.fullmatch(r"gha-slot.round=\d+-\d+-\d+", round_labels[0])
    if cleanup_failure == "runner":
        assert events.read_text().splitlines() == [
            "post",
            # a transient delete failure is retried three times, in the round and again in the exit cleanup
            *["delete"] * 3,
            "docker-rm",
            *["delete"] * 3,
        ]
    elif cleanup_failure == "container":
        assert events.read_text().splitlines() == [
            "post",
            "delete",
            "docker-rm",
            "docker-rm",
        ]
    else:
        assert events.read_text().splitlines() == ["post", "delete", "docker-rm"]


def test_once_and_run_dispatch_preserve_service_mode(
    tmp_path: Path, bash_executable: str
) -> None:
    child = tmp_path / "launcher-child"
    calls = tmp_path / "calls.txt"
    child.write_text('#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$CALLS"\nexit 7\n')
    child.chmod(0o755)
    once_arm = _dispatch_arm("  once)", "  run)")
    run_arm = _dispatch_arm("  run)", "  *) sed")
    script = f"""\
set -euo pipefail
CALLS={json.dumps(str(calls))}
SELF={json.dumps(str(child))}
export CALLS
once() {{ printf '%s\\n' "$*"; }}
set -- once toolchains service
case once in
{once_arm}
esac
# The retry sleep runs in the background: stand in for systemctl stop arriving during it.
sleep() {{ kill -TERM "$$"; }}
die() {{ exit 1; }}
set -- run toolchains
case run in
{run_arm}
esac
"""
    result = subprocess.run(
        [bash_executable, "-c", script],
        check=False,
        text=True,
        capture_output=True,
    )

    assert result.returncode == 143, result.stderr
    assert result.stdout.strip() == "toolchains service"
    assert calls.read_text().strip() == "once toolchains service"


def test_toolchains_dry_run_uses_dedicated_group_label_and_read_only_hook(
    tmp_path: Path, jq_environment: dict[str, str], bash4_executable: str
) -> None:
    config = tmp_path / "runner.json"
    config.write_text(
        json.dumps(
            {
                "github": {"owner": "ray-manaloto"},
                "image": "fixture",
                "defaults": {
                    "cpus": 4,
                    "memory": "8g",
                    "pids_limit": 512,
                    "shm_size": "64m",
                    "max_job_minutes": 25,
                    "labels": ["self-hosted", "linux", "x64"],
                },
                "slots": {
                    "toolchains": {
                        "repo": "toolchains",
                        "scope": "org",
                        "group_id": 42,
                    }
                },
            }
        )
    )
    result = subprocess.run(
        [bash4_executable, str(LAUNCHER), "dry-run", "toolchains"],
        env={**jq_environment, "GHA_RUNNER_CONFIG": str(config)},
        check=False,
        text=True,
        capture_output=True,
    )

    assert result.returncode == 0, result.stderr
    assert "group: 42" in result.stdout
    assert "toolchains-build-v1" in result.stdout
    assert (
        "ACTIONS_RUNNER_HOOK_JOB_STARTED=/etc/gha-runner/toolchains-admit.sh"
        in result.stdout
    )
    assert "src=/etc/gha-runner/toolchains-admit.sh" in result.stdout
    assert "dst=/etc/gha-runner/toolchains-admit.sh" in result.stdout
    assert "readonly" in result.stdout
    assert "dotfiles-v2-admit.sh" not in result.stdout


def test_runbook_restores_manual_qualification_before_cache_requalification() -> None:
    runbook = " ".join(
        (ROOT / "docs/pc-machine-bootstrap.md").read_text().replace("`", "").split()
    )
    refresh = runbook.index("If a later toolchain change requires a cache refresh")
    refresh_instructions = runbook[refresh : runbook.index("8. To roll back", refresh)]

    restore_manual_route = refresh_instructions.index(
        "manual-only qualification routing"
    )
    keep_ordinary_hosted = refresh_instructions.index("ordinary builds remain hosted")
    warm_requalification = refresh_instructions.index("warm-cache qualification")
    cold_requalification = refresh_instructions.index("cold-cache qualification")
    service_promotion = refresh_instructions.index(
        "apply and verify the persistent service first"
    )
    ordinary_promotion = refresh_instructions.index(
        "routes ordinary builds to this group"
    )
    rollback_first = refresh_instructions.index("first complete the rollback in step 8")
    assert (
        "only the explicit workflow_dispatch with qualify_pc_runner=true on main "
        "selects toolchains-ci and toolchains-build-v1"
    ) in refresh_instructions

    assert (
        rollback_first
        < restore_manual_route
        < keep_ordinary_hosted
        < warm_requalification
        < cold_requalification
        < service_promotion
        < ordinary_promotion
    )

    rollback = runbook[runbook.index("8. To roll back") :]
    hosted_recheck = rollback.index(
        "recheck that ordinary and qualification dispatches still target hosted runners"
    )
    manual_restore = rollback.index("restore the manual-only route described in step 7")
    manual_selector = rollback.index(
        "only workflow_dispatch with qualify_pc_runner=true on main may select "
        "toolchains-ci and toolchains-build-v1"
    )
    assert hosted_recheck < manual_restore < manual_selector


def test_slot_add_verifies_and_persists_the_dedicated_group(
    tmp_path: Path,
    jq_environment: dict[str, str],
    bash_executable: str,
) -> None:
    if platform.system() != "Linux":
        pytest.skip("slot-add integration uses the Linux host's stat and flock tools")

    config = tmp_path / "runner.json"
    key = tmp_path / "app.pem"
    key.write_text("fixture key material")
    config.write_text(
        json.dumps(
            {
                "github": {
                    "owner": "ray-manaloto",
                    "api": "https://api.example.test",
                },
                "image": "fixture",
                "apps": {
                    "main": {
                        "app_id": 1,
                        "installation_id": 2,
                        "private_key_path": str(key),
                    }
                },
                "defaults": {
                    "cpus": 4,
                    "memory": "8g",
                    "pids_limit": 512,
                    "shm_size": "64m",
                    "max_job_minutes": 25,
                    "labels": ["self-hosted", "linux", "x64"],
                },
                "slots": {},
            }
        )
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text("#!/bin/sh\nexit 0\n")
    docker.chmod(0o755)
    curl = fake_bin / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        "for url do :; done\n"
        'case "$url" in\n'
        "  */app/installations/*/access_tokens) printf '%s\\n' '{\"token\":\"fixture\"}' ;;\n"
        '  */runner-groups/42) cat "$RUNNER_GROUP_JSON" ;;\n'
        '  */runner-groups/42/repositories) cat "$RUNNER_REPOSITORIES_JSON" ;;\n'
        "  */runner-groups/42/runners*) printf '%s\\n' '{\"total_count\":0,\"runners\":[]}' ;;\n"
        "  *) exit 22 ;;\n"
        "esac\n"
    )
    curl.chmod(0o755)
    openssl = fake_bin / "openssl"
    openssl.write_text("#!/bin/sh\ncat >/dev/null\nprintf '%s' 'fixture-signature'\n")
    openssl.chmod(0o755)
    group_file = tmp_path / "group.json"
    group_file.write_text(json.dumps(_group_payload()))
    repositories_file = tmp_path / "repositories.json"
    repositories_file.write_text(json.dumps(_repository_payload()))

    result = subprocess.run(
        [
            bash_executable,
            str(LAUNCHER),
            "slot",
            "add",
            "toolchains",
            "--name",
            "toolchains",
            "--group-id",
            "42",
            "--scope",
            "org",
        ],
        env={
            **jq_environment,
            "PATH": f"{fake_bin}:{jq_environment['PATH']}",
            "GHA_RUNNER_CONFIG": str(config),
            "RUNNER_GROUP_JSON": str(group_file),
            "RUNNER_REPOSITORIES_JSON": str(repositories_file),
        },
        check=False,
        text=True,
        capture_output=True,
    )

    assert result.returncode == 0, result.stderr
    saved = json.loads(config.read_text())
    assert saved["slots"]["toolchains"]["group_id"] == 42
    assert "group: 42" in result.stdout
    assert "toolchains-build-v1" in result.stdout
    assert (
        "ACTIONS_RUNNER_HOOK_JOB_STARTED=/etc/gha-runner/toolchains-admit.sh"
        in result.stdout
    )
