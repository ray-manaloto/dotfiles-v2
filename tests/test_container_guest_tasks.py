"""container:guest-smoke, container:auth, and env:zcode-login --project behave and fail closed."""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
GUEST_SMOKE = REPO / "tasks" / "container" / "guest-smoke"
AUTH = REPO / "tasks" / "container" / "auth"
ZCODE_LOGIN = REPO / "tasks" / "env" / "zcode-login"
# macOS ships Bash 3.2, where an empty array under `set -u` is an unbound variable; run the stock one.
SHELL = "/bin/bash" if Path("/bin/bash").exists() else "bash"
GUEST_ID = "b" * 64


def _login_guest() -> dict:
    return {
        "Id": GUEST_ID,
        "Name": "/proj-fixture",
        "Running": True,
        "Project": "ray-manaloto/fixture",
        "Mounts": [
            {
                "Type": "volume",
                "Name": f"proj-fixture-{tool}",
                "Destination": f"/home/dev/{directory}",
                "RW": True,
            }
            for tool, directory in (
                ("codex", ".codex"),
                ("zcode", ".zcode"),
                ("claude", ".claude"),
                ("opencode", ".local/share/opencode"),
            )
        ],
    }


def _fake_mise(tmp_path: Path) -> Path:
    """A mise stand-in that logs each call and fails the calls named in FAKE_FAIL."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    fake = bindir / "mise"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        '{ for a in "$@"; do printf " %q" "$a"; done; printf "\\n"; } >>"${FAKE_LOG:?}"\n'
        '[[ "$*" != *"env:zcode-login"* || -z ${DOCKER_CONTEXT:-} ]] || exit 98\n'
        '[[ -z ${FAKE_FAIL:-} || "$*" != *"${FAKE_FAIL}"* ]] || exit 3\n'
        'if [[ "$*" == *"env:smoke"* ]]; then\n'
        '  if [[ -n ${FAKE_SMOKE_OUT:-} ]]; then printf "%b" "${FAKE_SMOKE_OUT}"; else printf "  [OK] claude\\n  [OK] codex\\n  [OK] agy\\n  [OK] opencode\\n  [OK] zcode\\n"; fi\n'
        '  exit "${FAKE_SMOKE_RC:-0}"\n'
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return bindir


def _fake_docker(tmp_path: Path) -> Path:
    """A docker stand-in: guests always running, harness logins behave unless FAKE_FAIL matches."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    fake = bindir / "docker"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        '{ printf "DOCKER_HOST=%s" "${DOCKER_HOST:-}"; for a in "$@"; do printf " %q" "$a"; done; printf "\\n"; printf "%s\\n" "$*"; } >>"${FAKE_DOCKER_LOG:?}"\n'
        '[[ -z ${DOCKER_CONTEXT:-} || "$*" == "--context desktop-linux "* ]] || exit 98\n'
        'if [[ "$*" == *"container inspect"* ]]; then\n'
        '  if [[ "$*" == *".Mounts"* ]]; then echo "$FAKE_INSPECT"\n'
        "  elif [[ ${FAKE_RUNNING:-true} == false ]]; then echo false\n"
        f'  elif [[ "$*" == *".Id"* ]]; then echo {GUEST_ID}\n'
        "  else echo true; fi\n"
        '  exit "${FAKE_INSPECT_RC:-0}"\n'
        "fi\n"
        '[[ -z ${FAKE_FAIL:-} || "$*" != *"${FAKE_FAIL}"* ]] || exit 3\n'
        '[[ "$*" == *"codex login --device-auth"* ]] && { if [[ ${FAKE_CHUNKED:-0} == 1 ]]; then printf "open https://chatgpt.com/device"; sleep "${FAKE_SLEEP:-2}"; printf "\\ncode ABCD-EFGH\\n"; elif [[ -n ${FAKE_SLEEP:-} ]]; then sleep "${FAKE_SLEEP}"; echo "open https://chatgpt.com/device"; echo "code ABCD-EFGH"; else echo "open https://chatgpt.com/device"; echo "code ABCD-EFGH"; fi; exit 0; }\n'
        '[[ "$*" == *"codex login status"* ]] && { echo "${FAKE_CODEX_STATUS_TEXT:-Logged in using ChatGPT}"; exit "${FAKE_CODEX_STATUS_RC:-0}"; }\n'
        '[[ "$*" == *"claude mcp login"* ]] && { echo "approve then paste the redirect URL"; exit 0; }\n'
        '[[ "$*" == *"claude mcp get"* ]] && { if [[ ${FAKE_MCP_NOT_CONNECTED:-0} == 1 ]]; then echo "Status: ✘ Not Connected"; elif [[ ${FAKE_MCP_NEEDS_AUTH:-0} == 1 ]]; then echo "Status: ! Needs authentication"; else echo "${FAKE_ROW-Status: ✔ Connected}"; fi; exit "${FAKE_STATUS_RC:-0}"; }\n'
        '[[ "$*" == *"claude mcp list"* ]] && { if [[ ${FAKE_MCP_NEEDS_AUTH:-0} == 1 ]]; then echo "plugin:coderabbit:coderabbit: https://mcp.coderabbit.ai/ (HTTP) - ! Needs authentication"; else echo "plugin:coderabbit:coderabbit: https://mcp.coderabbit.ai/ (HTTP) - Connected"; fi; exit 0; }\n'
        '[[ "$*" == *"opencode mcp auth graphify"* ]] && { echo "graphify approved"; exit 0; }\n'
        '[[ "$*" == *"opencode mcp list"* ]] && { if [[ ${FAKE_GRAPHIFY_PREFIX_ONLY:-0} == 1 ]]; then echo "graphify2 connected"; echo "other https://graphify.example connected"; elif [[ ${FAKE_GRAPHIFY_NEEDS_AUTH:-0} == 1 ]]; then echo "graphify needs-auth"; else echo "${FAKE_ROW-graphify connected}"; fi; exit "${FAKE_STATUS_RC:-0}"; }\n'
        'exit "${FAKE_EXEC_RC:-0}"\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return bindir


def _run_guest_smoke(
    tmp_path: Path, *, fail: str = "", **flags: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bindir = _fake_mise(tmp_path)
    log = tmp_path / "calls.log"
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "usage_project": "ray-manaloto/knowledge-base-v2",
        "usage_host": "pc",
    }
    # Tests inject FAKE_* controls via monkeypatch.setenv; the helper's own values are
    # authoritative so an inherited variable cannot redirect the log or force a failure.
    env.update({k: v for k, v in os.environ.items() if k.startswith("FAKE_")})
    env.update({"FAKE_LOG": str(log), "FAKE_FAIL": fail})
    env.update({f"usage_{k}": v for k, v in flags.items()})
    res = subprocess.run(
        [SHELL, str(GUEST_SMOKE)], env=env, capture_output=True, text=True, check=False
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return res, calls


def _run_auth(
    tmp_path: Path,
    *,
    codex_rc: str = "0",
    inspection: str | None = None,
    context: str = "",
    **flags: str,
) -> tuple[subprocess.CompletedProcess[str], list[str], list[str]]:
    bindir = _fake_mise(tmp_path)
    _fake_docker(tmp_path)
    log = tmp_path / "calls.log"
    docker_log = tmp_path / "docker.log"
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "usage_project": "ray-manaloto/fixture",
        "usage_host": "pc",
        "DOCKER_CONTEXT": context,
    }
    # Tests inject FAKE_* controls via monkeypatch.setenv; the helper's own values stay
    # authoritative so an inherited variable can never redirect logs or override codex_rc.
    env.update({k: v for k, v in os.environ.items() if k.startswith("FAKE_")})
    if inspection is None:
        guest = _login_guest()
        guest["Running"] = env.get("FAKE_RUNNING") != "false"
        inspection = json.dumps(guest)
    env.update(
        {
            "FAKE_LOG": str(log),
            "FAKE_INSPECT": inspection,
            "FAKE_DOCKER_LOG": str(docker_log),
            "FAKE_CODEX_STATUS_RC": codex_rc,
        }
    )
    env.update({f"usage_{k}": v for k, v in flags.items()})
    res = subprocess.run(
        [SHELL, str(AUTH)], env=env, capture_output=True, text=True, check=False
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    docker_calls = (
        docker_log.read_text(encoding="utf-8").splitlines()
        if docker_log.exists()
        else []
    )
    return res, calls, docker_calls


def _run_zcode_login(
    tmp_path: Path,
    *,
    exec_rc: str = "0",
    inspection: str | None = None,
    context: str = "unrelated",
    **flags: str,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    _fake_docker(tmp_path)
    docker_log = tmp_path / "docker.log"
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "FAKE_DOCKER_LOG": str(docker_log),
        "FAKE_EXEC_RC": exec_rc,
        "DOCKER_CONTEXT": context,
        "FAKE_INSPECT": json.dumps(_login_guest())
        if inspection is None
        else inspection,
    }
    env.update({f"usage_{k}": v for k, v in flags.items()})
    res = subprocess.run(
        [SHELL, str(ZCODE_LOGIN)], env=env, capture_output=True, text=True, check=False
    )
    docker_calls = (
        docker_log.read_text(encoding="utf-8").splitlines()
        if docker_log.exists()
        else []
    )
    return res, docker_calls


def test_guest_smoke_all_pass_reports_ready(tmp_path: Path) -> None:
    res, calls = _run_guest_smoke(tmp_path)
    assert res.returncode == 0, res.stderr
    assert "container:guest-smoke: PASS smoke" in res.stdout
    assert "container:guest-smoke: proj-knowledge-base-v2 READY" in res.stdout
    assert len(calls) == 2
    assert "rev-parse" in calls[0]
    # %q log: the whole in-guest command must arrive as ONE container:shell argument.
    assert calls[1].endswith(
        "mise\\ -C\\ /workspace\\ run\\ env:smoke\\ --timeout\\ 120\\ --harness\\ claude\\,codex\\,agy\\,opencode\\,zcode"
    )
    assert "--project ray-manaloto/knowledge-base-v2" in calls[1]


def test_guest_smoke_forwards_selection_flags(tmp_path: Path) -> None:
    res, calls = _run_guest_smoke(
        tmp_path, harness="claude,codex", dry_run="true", timeout="30"
    )
    assert res.returncode == 0, res.stderr
    assert calls[1].endswith(
        "mise\\ -C\\ /workspace\\ run\\ env:smoke\\ --timeout\\ 30\\ --harness\\ claude\\,codex\\ --dry-run"
    )


def test_guest_smoke_failure_reports_not_ready(tmp_path: Path) -> None:
    res, _calls = _run_guest_smoke(tmp_path, fail="env:smoke")
    assert res.returncode == 1
    assert "container:guest-smoke: FAIL smoke (exit 3;" in res.stdout
    assert "proj-knowledge-base-v2 NOT READY (failed: smoke)" in res.stdout


def test_guest_smoke_skip_missing_is_not_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "FAKE_SMOKE_OUT",
        "  [OK] claude\n  [SKIP_MISSING] codex\n  [OK] agy\n  [OK] opencode\n  [OK] zcode\n",
    )
    res, _calls = _run_guest_smoke(tmp_path)
    assert res.returncode == 1
    assert "codex:SKIP_MISSING" in res.stdout
    assert "PASS smoke" not in res.stdout


def test_guest_smoke_quota_skip_stays_acceptable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "FAKE_SMOKE_OUT",
        "  [OK] claude\n  [OK] codex\n  [OK] agy\n  [OK] opencode\n  [SKIP_QUOTA] zcode\n",
    )
    res, _calls = _run_guest_smoke(tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "proj-knowledge-base-v2 READY" in res.stdout


def test_guest_smoke_helper_controls_beat_inherited_fakes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An inherited FAKE_LOG/FAKE_FAIL must not redirect the fake or force a failure.
    hijack = tmp_path / "hijack.log"
    monkeypatch.setenv("FAKE_LOG", str(hijack))
    monkeypatch.setenv("FAKE_FAIL", "env:smoke")
    res, calls = _run_guest_smoke(tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    assert calls, "the fake mise log was redirected by the inherited FAKE_LOG"
    assert not hijack.exists(), "the inherited FAKE_LOG was used"


def test_guest_smoke_missing_line_is_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_SMOKE_OUT", "  [OK] claude\n")
    res, _calls = _run_guest_smoke(tmp_path)
    assert res.returncode == 1
    assert "codex:MISSING" in res.stdout


def test_guest_smoke_dry_run_reports_preflight_only(tmp_path: Path) -> None:
    res, _calls = _run_guest_smoke(tmp_path, dry_run="true")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "PASS preflight" in res.stdout
    assert "READY" not in res.stdout


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        ({"project": "ray-manaloto/dotfiles-v2"}, "--project takes"),
        ({"project": "someone-else/repo"}, "--project takes"),
        ({"host": "-oProxyCommand=x"}, "--host takes"),
        ({"harness": "claude,bogus"}, "--harness takes"),
        ({"harness": "claude\ntouch-pwned-marker"}, "--harness takes"),
        ({"harness": "hermes"}, "guest-excluded"),
        ({"harness": "claude,hermes"}, "guest-excluded"),
        ({"timeout": "0"}, "--timeout takes"),
        ({"timeout": "1x"}, "--timeout takes"),
        ({"timeout": "3601"}, "--timeout takes"),
        ({"timeout": "08"}, "--timeout takes"),
        ({"harness": "claude,"}, "--harness takes"),
        ({"timeout": "99999999999999999999999999"}, "--timeout takes"),
    ],
)
def test_guest_smoke_bad_input_is_refused_before_any_call(
    tmp_path: Path, flags: dict[str, str], message: str
) -> None:
    res, calls = _run_guest_smoke(tmp_path, **flags)
    assert res.returncode == 64
    assert message in res.stderr
    assert calls == []


def test_auth_codex_flow_prints_url_and_passes(tmp_path: Path) -> None:
    # no_open: never open a real browser from a unit test on macOS.
    res, _calls, docker_calls = _run_auth(tmp_path, flow="codex", no_open="true")
    assert res.returncode == 0, res.stderr
    assert "https://chatgpt.com/device" in res.stdout
    assert "codex login saved" in res.stdout
    device = next(i for i, c in enumerate(docker_calls) if "--device-auth" in c)
    status = next(i for i, c in enumerate(docker_calls) if "codex login status" in c)
    assert device < status
    assert any("proj-fixture" in c for c in docker_calls)
    assert any(c.startswith("DOCKER_HOST=ssh://pc") for c in docker_calls)


def test_auth_codex_flow_fails_when_guest_not_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_RUNNING", "false")
    res, _calls, docker_calls = _run_auth(tmp_path, flow="codex", no_open="true")
    assert res.returncode == 1
    assert "not running" in res.stdout
    assert not any("--device-auth" in c for c in docker_calls)


def test_auth_codex_status_miss_starts_no_flow(tmp_path: Path) -> None:
    res, _calls, docker_calls = _run_auth(
        tmp_path, flow="codex", status="true", codex_rc="1"
    )
    assert res.returncode == 1
    assert "MISS" in res.stdout
    assert not any("--device-auth" in c for c in docker_calls)


def test_auth_codex_flow_fails_when_status_still_missing(tmp_path: Path) -> None:
    res, _calls, _docker_calls = _run_auth(
        tmp_path, flow="codex", no_open="true", codex_rc="1"
    )
    assert res.returncode == 1
    assert "codex login did not complete" in res.stdout


def test_auth_zcode_flow_delegates_with_project(tmp_path: Path) -> None:
    res, calls, _docker_calls = _run_auth(tmp_path, flow="zcode")
    assert res.returncode == 0, res.stderr
    assert (
        "run env:zcode-login --project ray-manaloto/fixture --target pc --host pc"
        in calls[0]
    )


def test_auth_zcode_flow_forwards_status_and_no_open(tmp_path: Path) -> None:
    res, calls, _docker_calls = _run_auth(
        tmp_path, flow="zcode", status="true", no_open="true"
    )
    assert res.returncode == 0, res.stderr
    assert (
        "--status" in calls[0] and "--no-open" in calls[0] and "--force" not in calls[0]
    )


def test_auth_zcode_flow_forwards_force_without_status(tmp_path: Path) -> None:
    res, calls, _docker_calls = _run_auth(tmp_path, flow="zcode", force="true")
    assert res.returncode == 0, res.stderr
    assert "--force" in calls[0] and "--status" not in calls[0]


def test_auth_claude_mcp_flow_logins_and_verifies(tmp_path: Path) -> None:
    res, _calls, docker_calls = _run_auth(
        tmp_path, flow="claude-mcp", server="plugin:coderabbit:coderabbit"
    )
    assert res.returncode == 0, res.stderr
    assert any(
        "claude mcp login" in c
        and "plugin:coderabbit:coderabbit" in c
        and "--no-browser" in c
        and "CLAUDE_CODE_OAUTH_TOKEN" in c
        for c in docker_calls
    )
    assert any("claude mcp get" in c for c in docker_calls)
    assert "login stored" in res.stdout


def test_auth_graphify_flow_logins_and_verifies(tmp_path: Path) -> None:
    res, _calls, docker_calls = _run_auth(tmp_path, flow="opencode-graphify")
    assert res.returncode == 0, res.stderr
    assert any("opencode mcp auth graphify" in c for c in docker_calls)
    assert "graphify login stored" in res.stdout


@pytest.mark.parametrize("flow", ["codex", "claude-mcp", "opencode-graphify"])
def test_auth_selects_only_the_checked_guest(tmp_path: Path, flow: str) -> None:
    opts = {"server": "graphify"} if flow == "claude-mcp" else {}
    if flow == "codex":
        opts["no_open"] = "true"
    guest = _login_guest()
    guest["Mounts"] = [
        m for m in guest["Mounts"] if m["Name"] == "proj-fixture-" + flow.split("-")[0]
    ]
    result, _, docker = _run_auth(
        tmp_path, flow=flow, context="other", inspection=json.dumps(guest), **opts
    )
    assert result.returncode == 0, result.stdout
    assert sum(line.startswith("container inspect ") for line in docker) == 1
    execs = [line for line in docker if line.startswith("exec ")]
    assert len(execs) == 2 and all(f" {GUEST_ID} " in line for line in execs)


@pytest.mark.parametrize(
    "bad",
    [
        "Name",
        "Project",
        "Id",
        "RW",
        "Type",
        "volume",
        "missing",
        "duplicate",
        "multiple",
        "error",
    ],
)
def test_auth_refuses_unverified_guest(tmp_path: Path, monkeypatch, bad: str) -> None:
    guest = _login_guest()
    mounts = guest["Mounts"]
    if bad == "error":
        monkeypatch.setenv("FAKE_INSPECT_RC", "1")
    elif bad in ("Name", "Project", "Id"):
        guest[bad] = "other"
    elif bad == "missing":
        mounts.pop(0)
    elif bad == "duplicate":
        mounts.append(mounts[0])
    elif bad != "multiple":
        mounts[0][{"volume": "Name"}.get(bad, bad)] = False if bad == "RW" else "other"
    inspection = json.dumps(guest)
    if bad == "multiple":
        inspection += "\n" + json.dumps(guest)
    result, calls, docker = _run_auth(
        tmp_path, flow="codex", inspection=inspection, status="true"
    )
    assert result.returncode == 1 and not calls
    assert not any(line.startswith("exec ") for line in docker)


@pytest.mark.parametrize(
    ("flow", "row", "rc", "ok"),
    [
        ("claude-mcp", "Status: ✔ Connected", 1, False),
        ("claude-mcp", "Status: Connected\nStatus: Failed", 0, False),
        ("opencode-graphify", "graphify connected", 1, False),
        ("opencode-graphify", "graphify.other connected", 0, False),
        ("opencode-graphify", "graphify connected\ngraphify failed", 0, False),
        ("opencode-graphify", "✓ graphify connected\n✗ graphify failed", 0, False),
        ("opencode-graphify", "graphify failed (last connected yesterday)", 0, False),
        ("opencode-graphify", "✓ graphify  connected", 0, True),
        ("opencode-graphify", "graphify ✓ Connected", 0, True),
    ],
)
def test_auth_requires_one_successful_status(tmp_path, monkeypatch, flow, row, rc, ok):
    monkeypatch.setenv("FAKE_ROW", row)
    monkeypatch.setenv("FAKE_STATUS_RC", str(rc))
    opts = {"server": "graphify"} if flow == "claude-mcp" else {}
    result, _, _ = _run_auth(tmp_path, flow=flow, **opts)
    assert (result.returncode == 0) == ok
    assert ("PASS" in result.stdout) == ok


def test_auth_claude_mcp_needs_auth_row_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_MCP_NEEDS_AUTH", "1")
    res, _calls, _docker_calls = _run_auth(
        tmp_path,
        flow="claude-mcp",
        server="plugin:coderabbit:coderabbit",
    )
    assert res.returncode == 1
    assert "did not complete" in res.stdout
    assert "PASS" not in res.stdout


def test_auth_claude_mcp_login_failure_still_verifies_and_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_FAIL", "mcp login")
    res, _calls, docker_calls = _run_auth(
        tmp_path,
        flow="claude-mcp",
        server="plugin:coderabbit:coderabbit",
    )
    assert res.returncode == 1
    assert "did not complete (exit 3" in res.stdout
    login_at = next(i for i, c in enumerate(docker_calls) if "mcp login" in c)
    get_at = next(i for i, c in enumerate(docker_calls) if "mcp get" in c)
    assert login_at < get_at


def test_auth_claude_mcp_not_connected_row_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_MCP_NOT_CONNECTED", "1")
    res, _calls, _docker_calls = _run_auth(
        tmp_path,
        flow="claude-mcp",
        server="plugin:coderabbit:coderabbit",
    )
    assert res.returncode == 1
    assert "did not complete" in res.stdout
    assert "PASS" not in res.stdout


def test_auth_graphify_needs_auth_row_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_GRAPHIFY_NEEDS_AUTH", "1")
    res, _calls, _docker_calls = _run_auth(tmp_path, flow="opencode-graphify")
    assert res.returncode == 1
    assert "did not complete" in res.stdout
    assert "PASS" not in res.stdout


def test_auth_graphify_prefix_rows_do_not_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_GRAPHIFY_PREFIX_ONLY", "1")
    res, _calls, _docker_calls = _run_auth(tmp_path, flow="opencode-graphify")
    assert res.returncode == 1
    assert "did not complete" in res.stdout
    assert "PASS" not in res.stdout


def test_auth_codex_chunked_line_survives_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_CHUNKED", "1")
    monkeypatch.setenv("FAKE_SLEEP", "2")
    res, _calls, _docker_calls = _run_auth(tmp_path, flow="codex", no_open="true")
    assert res.returncode == 0, res.stderr
    assert "[codex] open https://chatgpt.com/device\n" in res.stdout


def test_auth_codex_targeted_sigint_exits_promptly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir = _fake_mise(tmp_path)
    _fake_docker(tmp_path)
    monkeypatch.setenv("FAKE_SLEEP", "30")
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "FAKE_LOG": str(tmp_path / "calls.log"),
        "FAKE_DOCKER_LOG": str(tmp_path / "docker.log"),
        "FAKE_SLEEP": "30",
        "FAKE_INSPECT": json.dumps(_login_guest()),
        "usage_project": "ray-manaloto/fixture",
        "usage_host": "pc",
        "usage_flow": "codex",
        "usage_no_open": "true",
    }
    proc = subprocess.Popen(
        [SHELL, str(AUTH)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        time.sleep(1.5)
        proc.send_signal(signal.SIGINT)
        out, _ = proc.communicate(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 130, out


def test_doctor_flag_needles_match_usage_lines_only(tmp_path: Path) -> None:
    # A flag removed from #USAGE must fail even if the spelling survives in an error string.
    task = tmp_path / "tasks" / "container"
    task.mkdir(parents=True)
    text = (REPO / "tasks" / "container" / "guest-smoke").read_text()
    broken = text.replace(
        '#USAGE flag "--dry-run"',
        '# flag "--dry-run" is documented here in prose only',
    )
    assert broken != text and '"--dry-run"' in broken  # still mentioned outside #USAGE
    (task / "guest-smoke").write_text(broken)
    (task / "guest-smoke").chmod(0o755)
    res = subprocess.run(
        [
            sys.executable,
            str(REPO / "tasks" / "py" / "guest_harness_tasks_check.py"),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    assert "missing '\"--dry-run\"'" in res.stderr


def test_doctor_comment_stripper_cases() -> None:
    spec = importlib.util.spec_from_file_location(
        "guest_harness_tasks_check",
        REPO / "tasks" / "py" / "guest_harness_tasks_check.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    strip = mod.strip_trailing_comment
    assert strip("true;# needle") == "true;"
    assert strip("echo '# kept'") == "echo '# kept'"
    assert strip("echo \\\\'# kept") == "echo \\\\'# kept"
    assert strip("#USAGEFUL needle") == ""
    assert strip('#USAGE --flag "x"') == '#USAGE --flag "x"'
    assert strip("x // needle", slash=True) == "x"
    assert strip('x "a // b"', slash=True) == 'x "a // b"'
    assert strip("echo $'a\\'b' # needle") == "echo $'a\\'b'"
    blocked = "\n".join(
        mod.strip_block_comments(["x /* needle */ y /* multi", "line */ z"])
    )
    assert "needle" not in blocked and "multi" not in blocked
    kept = mod.strip_block_comments(['x "a /* kept */ b"'])[0]
    assert "kept" in kept
    assert mod.output_only('echo "run env:zcode-login"')
    assert mod.output_only("printf '%s' x")
    assert not mod.output_only('echo "starting"; mise -C /workspace run env:smoke')
    # A separator inside quotes is output text; a real && is code.
    assert not mod.output_only('echo "a; b" && true')
    assert mod.output_only('echo "a; b"')
    raw = mod.strip_block_comments(
        ['x = #"""', "a /* needle kept */ b", '"""#', "y = 1"]
    )
    assert "needle" in raw[1] and raw[3] == "y = 1"
    seg = mod.strip_block_comments(
        [
            'x /* gone1 */ = #"""',
            "raw /* kept */ text",
            '"""# /* gone2 */ y = 1',
            'a = #""" /* kept2 */ """# /* gone3 */ b = 2',
            "c = 3 /* gone4 */",
        ]
    )
    assert "gone1" not in seg[0] and "kept" in seg[1]
    assert "gone2" not in seg[2] and "y = 1" in seg[2]
    assert "kept2" in seg[3] and "gone3" not in seg[3] and "b = 2" in seg[3]
    assert "gone4" not in seg[4]


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        ({"flow": "bogus"}, "--flow takes"),
        ({"flow": "claude-mcp"}, "--server <name>"),
        ({"flow": "claude-mcp", "server": "x; rm -rf /"}, "--server <name>"),
        ({"flow": "codex", "server": "graphify"}, "--server applies only"),
        (
            {"flow": "claude-mcp", "server": "graphify", "status": "true"},
            "--status applies",
        ),
        ({"flow": "codex", "project": "ray-manaloto/dotfiles-v2"}, "--project takes"),
        ({"flow": "codex", "host": "-oProxyCommand=x"}, "--host takes"),
        ({"flow": "codex", "force": "true"}, "--force applies only"),
        (
            {"flow": "claude-mcp", "server": "graphify", "no_open": "true"},
            "--no-open applies only",
        ),
        ({"flow": "zcode", "status": "true", "force": "true"}, "mutually exclusive"),
    ],
)
def test_auth_bad_input_is_refused_before_any_call(
    tmp_path: Path, flags: dict[str, str], message: str
) -> None:
    res, calls, docker_calls = _run_auth(tmp_path, **flags)
    assert res.returncode == 64
    assert message in res.stderr
    assert calls == [] and docker_calls == []


def test_zcode_login_project_status_checks_the_proj_guest(tmp_path: Path) -> None:
    res, docker_calls = _run_zcode_login(
        tmp_path,
        project="ray-manaloto/fixture",
        status="true",
    )
    assert res.returncode == 0, res.stderr
    assert "OK" in res.stdout and "pc" in res.stdout
    assert any("container inspect" in c and "proj-fixture" in c for c in docker_calls)
    assert any(f"exec -i {GUEST_ID} " in c for c in docker_calls)


@pytest.mark.parametrize("fault", ["", "foreign", "missing"])
def test_zcode_login_pins_the_verified_volume_owner(tmp_path: Path, fault: str) -> None:
    guest = _login_guest()
    if fault == "foreign":
        guest["Project"] = "ray-manaloto/other"
    if fault == "missing":
        guest["Mounts"].pop(1)
    result, docker = _run_zcode_login(
        tmp_path,
        project="ray-manaloto/fixture",
        force="true",
        no_open="true",
        inspection=json.dumps(guest),
        context="" if fault else "other",
    )
    assert (result.returncode == 0) == (not fault)
    execs = [line for line in docker if line.startswith("exec ")]
    assert len(execs) == (0 if fault else 2)
    assert all(f" {GUEST_ID} " in line for line in execs)


def test_zcode_login_project_miss_reports_missing(tmp_path: Path) -> None:
    res, _docker_calls = _run_zcode_login(
        tmp_path,
        project="ray-manaloto/fixture",
        status="true",
        exec_rc="1",
    )
    assert res.returncode == 1
    assert "MISS" in res.stdout


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        ({"project": "someone-else/repo", "status": "true"}, "--project takes"),
        (
            {"project": "ray-manaloto/knowledge-base-v2", "target": "mac"},
            "pc only",
        ),
        (
            {
                "project": "ray-manaloto/knowledge-base-v2",
                "target": "pc",
                "host": "-oProxyCommand=x",
            },
            "--host takes",
        ),
    ],
)
def test_zcode_login_bad_project_is_refused_before_any_call(
    tmp_path: Path, flags: dict[str, str], message: str
) -> None:
    res, docker_calls = _run_zcode_login(tmp_path, **flags)
    assert res.returncode == 64
    assert message in res.stderr
    assert docker_calls == []


@pytest.mark.parametrize("target", ["pc", "mac"])
def test_zcode_login_dotfiles_v2_spelling_keeps_all_targets(
    tmp_path: Path, target: str
) -> None:
    res, docker_calls = _run_zcode_login(
        tmp_path,
        project="ray-manaloto/dotfiles-v2",
        target=target,
        status="true",
    )
    assert res.returncode == 0, res.stderr
    assert any("container inspect" in c for c in docker_calls)
    assert not any("proj-dotfiles-v2" in c for c in docker_calls)
    assert any(f"exec -i {GUEST_ID} " in c for c in docker_calls)
