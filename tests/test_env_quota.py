"""Offline contract and prompt-gating tests for the standalone quota driver."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from dotfiles_py.generated.env_quota_schema import EnvQuotaResponse
from env_quota import cli

ROOT = Path(__file__).resolve().parents[1]
DOCTOR = (ROOT / "tasks/env/doctor").read_text()


def test_response_contract_and_log(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    args = ["--harness", "opencode", "--write-log", "--state-dir", str(tmp_path)]
    assert cli.main([*args, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    response = EnvQuotaResponse.model_validate(data)
    assert data["readings"][0]["quota"]["can_review"] == "unknown"
    assert (
        response.timestamp.split(".")[1][:9]
        == f"{response.timestamp_unix_ns % 10**9:09d}"
    )
    assert data["errors"] == [] and data["returns"][0]["code"] == "RET_OK"
    event = json.loads((tmp_path / "env-quota.log.jsonl").read_text().splitlines()[-1])
    assert event["response"] == data
    assert cli.main(args) == 0
    assert "opencode: UNKNOWN" in capsys.readouterr().out


def test_unknown_quota_is_visible(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cli.main(["--harness", "zcode", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["returns"][0]["code"] == "RET_PARTIAL"
    assert data["errors"][0]["detail"] == {"harness": "zcode"}
    assert not data["readings"][0]["quota"]["probe_ok"]


def test_one_crashing_probe_leaves_the_other_readings(monkeypatch, tmp_path):
    def crash(*_a, **_kw):
        raise OverflowError("int too large to convert to float")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli.quota, "probe_agy", crash)
    response = cli.collect(cli.parse_harnesses(["agy", "opencode"]))
    agy, opencode = (row.quota for row in response.readings)
    assert (agy.can_review.value, agy.probe_ok) == ("unknown", False)
    assert opencode.probe_ok and len(response.errors) == 1


@pytest.mark.parametrize("smoke", [True, False])
def test_doctor_host_snapshot_before_parallel_targets(tmp_path, smoke):
    calls = tmp_path / "calls"
    harnesses = ["claude", "codex", "agy", "opencode", "zcode", "hermes"]
    readings = [
        {
            "harness": name,
            "quota": {
                "may_try": name not in ("claude", "zcode"),
                "resets_at": "next-week" if name == "claude" else None,
            },
        }
        for name in harnesses
    ]
    # Antigravity has one reading per model group; one that may run is enough.
    readings.append({"harness": "agy", "quota": {"may_try": False, "resets_at": None}})
    mise = tmp_path / "mise"
    mise.write_text(
        '#!/bin/bash\necho "$*" >> "$CALLS"\nif [[ "$2" == env:quota ]]; then echo "$DATA"; fi\n'
    )
    mise.chmod(0o755)
    # Replace target infrastructure checks, retaining the real gate, fan-out and host smoke.
    probes = """
check_container() { echo "$1:$skip_claude:$skip_opencode:$skip_zcode" >> "$CALLS"; }
check_vm() { check_container vm; }
check_mac_host() { check_container mac-host; }
check_pc_host() { check_container pc-host; }
"""
    script = (
        DOCTOR[: DOCTOR.index("check_container()")]
        + probes
        + DOCTOR[DOCTOR.index("run_doctor_target()") :]
    )
    result = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env=dict(
            os.environ,
            PATH=f"{tmp_path}:{os.environ['PATH']}",
            DATA=json.dumps({"readings": readings}),
            CALLS=str(calls),
            usage_smoke=str(smoke).lower(),
            usage_target="all",
        ),
    )
    assert result.returncode == 0, result.stderr
    lines = calls.read_text().splitlines()
    if smoke:
        assert lines[0] == "run env:quota --json"
        assert sorted(lines[1:-1]) == sorted(
            f"{target}:SKIP_QUOTA(claude resets next-week)::SKIP_QUOTA(zcode resets unknown)"
            for target in ("mac", "pc", "vm", "mac-host", "pc-host")
        )
        assert lines[-1] == "run env:smoke --harness agy,codex,hermes,opencode"
    else:
        assert sorted(lines) == [
            "mac-host:::",
            "mac:::",
            "pc-host:::",
            "pc:::",
            "vm:::",
        ]


@pytest.mark.parametrize("delimiter", ["CONTAINER", "GUEST"])
def test_guest_skips_exhausted_prompts(delimiter):
    # Exercise the actual guest shell fragment without contacting either transport.
    guest = DOCTOR.split(f"<<'{delimiter}'", 1)[1].split(f"\n{delimiter}\n", 1)[0]
    block = guest[guest.index('smoke_suffix=""') : guest.rindex("\nprintf")]
    result = subprocess.run(
        ["/bin/bash", "-euc", block + '\necho "$smoke_suffix"'],
        text=True,
        capture_output=True,
        env={
            "SMOKE": "true",
            "SKIP_CLAUDE": "SKIP_QUOTA(claude resets soon)",
            "SKIP_OPENCODE": "SKIP_QUOTA(opencode resets unknown)",
            "SKIP_ZCODE": "SKIP_QUOTA(zcode resets later)",
            "PATH": "/nonexistent",
        },
    )
    assert result.returncode == 0, result.stderr
    assert "claude-smoke=SKIP_QUOTA(claude resets soon)" in result.stdout
    assert "zcode-smoke=SKIP_QUOTA(zcode resets later)" in result.stdout
