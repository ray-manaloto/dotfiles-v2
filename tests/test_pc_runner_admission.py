"""Exercise the host-installed GitHub job hook with runner contexts and webhook payloads."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

HOOK = (
    Path(__file__).resolve().parents[1]
    / "unix/home/.config/mise/assets/pc/toolchains-admit.sh"
)
REPO = 1479802645
REFUSAL = (
    "Runner admission refused: repository, workflow, event or ref is not authorized."
)


@pytest.fixture
def hook_environment() -> dict[str, str]:
    # conftest resolves pinned tools before isolating each test's HOME.
    env = {
        key: os.environ[key] for key in ("PATH", "HOME", "USER") if key in os.environ
    }
    try:
        subprocess.run(
            ["jq", "-ne", "true"], env=env, check=True, stdout=subprocess.DEVNULL
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        pytest.fail(f"Admission-hook tests require a working jq: {exc}", pytrace=False)
    return env


def run_hook(
    tmp_path: Path,
    hook_environment: dict[str, str],
    event: str = "workflow_dispatch",
    *,
    repo: int = REPO,
    repo_name: str = "ray-manaloto/toolchains",
    repo_id: int = REPO,
    ref: str = "refs/heads/main",
    workflow_ref: str = "ray-manaloto/toolchains/.github/workflows/build.yml@refs/heads/main",
    payload_ref: str = "main",
    raw: str | None = None,
) -> subprocess.CompletedProcess[str]:
    path = tmp_path / "event.json"
    payload = {
        "repository": {"id": repo, "full_name": repo_name},
        "ref": payload_ref,
    }
    path.write_text(json.dumps(payload) if raw is None else raw)
    return subprocess.run(
        ["bash", str(HOOK)],
        env={
            **hook_environment,
            "GITHUB_REPOSITORY": "ray-manaloto/toolchains",
            "GITHUB_REPOSITORY_ID": str(repo_id),
            "GITHUB_EVENT_NAME": event,
            "GITHUB_REF": ref,
            "GITHUB_WORKFLOW_REF": workflow_ref,
            "GITHUB_EVENT_PATH": str(path),
            "HOME": str(tmp_path),
        },
        check=False,
        capture_output=True,
        text=True,
    )


def test_toolchains_main_workflow_dispatch_is_admitted(
    tmp_path: Path, hook_environment: dict[str, str]
) -> None:
    result = run_hook(tmp_path, hook_environment)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / ".toolchains-job-admitted").is_file()
    # The host's idle-retirement claim uses the same noclobber create. Once the hook
    # wins, retirement must observe the marker and keep waiting for the job.
    claim = subprocess.run(
        [
            "bash",
            "-c",
            'set -C && : >"$1"',
            "-",
            str(tmp_path / ".toolchains-job-admitted"),
        ],
        check=False,
    )
    assert claim.returncode != 0


def test_idle_retirement_claim_prevents_a_late_job(
    tmp_path: Path, hook_environment: dict[str, str]
) -> None:
    (tmp_path / ".toolchains-job-admitted").touch()
    result = run_hook(tmp_path, hook_environment)
    assert result.returncode == 1
    assert REFUSAL in result.stderr.splitlines()


def _wait_for_runner_function() -> str:
    launcher = (
        Path(__file__).resolve().parents[1]
        / "unix/home/.config/mise/assets/pc/gha-slot"
    ).read_text()
    # wait_for_runner() waits through wait_container(), which sits just above it behind the BG_PID declaration.
    start = launcher.index("\nBG_PID=\n") + 1
    end = launcher.index("\n}\n\nqualification_lock()", start) + 2
    return launcher[start:end]


@pytest.mark.parametrize(
    ("mode", "expected", "expected_waits"),
    [
        ("legacy-timeout", 1, 1),
        ("retirement-wins", 1, 1),
        ("hook-wins", 0, 2),
        ("marker-check-fails", 1, 1),
        ("container-failed", 1, 1),
    ],
)
def test_wait_for_runner_arbitrates_timeout_with_atomic_marker(
    tmp_path: Path,
    hook_environment: dict[str, str],
    mode: str,
    expected: int,
    expected_waits: int,
) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is required to exercise the launcher timeout policy")
    script = f"""\
set -euo pipefail
MODE={json.dumps(mode)}
WAIT_LOG={json.dumps(str(tmp_path / "wait.log"))}
SLOT=toolchains
[[ "$MODE" == legacy-timeout ]] && SLOT=dotfiles
MAXMIN=25
STATE={json.dumps(str(tmp_path))}
WAITS=0
trap 'wc -l < "$WAIT_LOG" | tr -d " " | sed "s/^/WAITS=/"' EXIT
docker() {{
  case "$1" in
    wait)
      if [[ "$MODE" == container-failed ]]; then printf '%s\\n' 17; return 0; fi
      printf '%s\\n' 0
      return 0 ;;
    exec)
      [[ "$MODE" == legacy-timeout ]] && {{ printf '%s\\n' 'marker probe was unexpected' >&2; return 99; }}
      case "$3" in
        bash) [[ "$MODE" == retirement-wins ]] && return 0 || return 1 ;;
        test) [[ "$MODE" == hook-wins ]] && return 0 || return 1 ;;
      esac ;;
    inspect) printf '%s\\n' 'true 0' ;;
    *) return 2 ;;
  esac
}}
timeout() {{
  printf '%s\\n' timeout >> "$WAIT_LOG"
  local calls
  calls=$(wc -l < "$WAIT_LOG")
  [[ "$calls" =~ ^[[:space:]]*1[[:space:]]*$ && "$MODE" != container-failed ]] && return 124
  shift 2
  "$@"
}}
die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
{_wait_for_runner_function()}
wait_for_runner fixture
"""
    result = subprocess.run(
        [bash, "-c", script],
        env=hook_environment,
        check=False,
        text=True,
        capture_output=True,
    )

    assert result.returncode == expected, result.stderr
    assert f"WAITS={expected_waits}" in result.stdout
    if mode == "retirement-wins":
        assert "runner remained idle" in result.stderr
    elif mode == "hook-wins":
        assert "admitted job" not in result.stderr
    elif mode == "legacy-timeout":
        assert "did not receive a job within 25 minutes" in result.stderr
        assert "marker probe was unexpected" not in result.stderr
    elif mode == "container-failed":
        assert "exited with status 17" in result.stderr
    else:
        assert "cannot determine" in result.stderr


@pytest.mark.parametrize(
    "overrides",
    [
        {"repo": 1},
        {"repo_name": "ray-manaloto/dotfiles-v2"},
        {"repo_id": 1467938345},
        {"event": "push"},
        {"ref": "refs/heads/topic"},
        {"ref": "refs/tags/main"},
        {
            "workflow_ref": "ray-manaloto/toolchains/.github/workflows/build.yml@refs/heads/topic"
        },
        {
            "workflow_ref": "ray-manaloto/dotfiles-v2/.github/workflows/pc-gates.yml@refs/heads/main"
        },
        {"payload_ref": "refs/heads/main"},
        {"payload_ref": "topic"},
        {"raw": ""},
        {"raw": "{"},
        {"raw": "{}"},
    ],
)
def test_job_refused(
    tmp_path: Path, hook_environment: dict[str, str], overrides: dict
) -> None:
    result = run_hook(tmp_path, hook_environment, **overrides)
    assert result.returncode == 1
    assert REFUSAL in result.stderr.splitlines()
    assert not (tmp_path / ".toolchains-job-admitted").exists()
