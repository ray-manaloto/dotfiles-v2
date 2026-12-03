"""Exercise the dedicated toolchains runner's GitHub policy and dry-run wiring."""

import json
import os
import platform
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
        except OSError, subprocess.CalledProcessError, IndexError:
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


def _check_group(
    tmp_path: Path,
    jq_environment: dict[str, str],
    bash_executable: str,
    group: object,
    repositories: object,
) -> subprocess.CompletedProcess[str]:
    group_file = tmp_path / "group.json"
    repositories_file = tmp_path / "repositories.json"
    group_file.write_text(json.dumps(group))
    repositories_file.write_text(json.dumps(repositories))
    script = f"""\
set -euo pipefail
OWNER=ray-manaloto
GROUP_ID=42
TOOLCHAINS_WORKFLOW={json.dumps(TOOLCHAINS_WORKFLOW)}
GROUP_FILE={json.dumps(str(group_file))}
REPOSITORIES_FILE={json.dumps(str(repositories_file))}
die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
api() {{
  case "$2" in
    /orgs/ray-manaloto/actions/runner-groups/42) cat "$GROUP_FILE" ;;
    /orgs/ray-manaloto/actions/runner-groups/42/repositories) cat "$REPOSITORIES_FILE" ;;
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
