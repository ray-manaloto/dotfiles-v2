"""Offline contract and prompt-gating tests for the standalone quota driver."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import pytest

from dotfiles_py.generated.api_ledger_schema import ApiPool
from dotfiles_py.generated.env_quota_schema import EnvQuotaResponse
from env_quota import cli, credits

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


def _codex_meter(monkeypatch, limits, config_reply, *, config_first=False):
    def rpc(args, messages, accept):
        requests = {m["method"]: m for m in messages}
        assert set(requests) == {
            "initialize",
            "initialized",
            "account/rateLimits/read",
            "config/read",
        }
        assert requests["config/read"]["params"] == {"includeLayers": False}
        replies = [
            {
                "id": requests["account/rateLimits/read"]["id"],
                "result": {"rateLimitsByLimitId": limits},
            },
            {"id": requests["config/read"]["id"], **config_reply},
        ]
        if config_first:
            replies.reverse()
        assert not accept({"method": "notification"})
        assert not accept(replies[0])
        assert accept(replies[1])
        return replies[1]

    monkeypatch.setattr(cli.quota, "rpc", rpc)
    monkeypatch.setattr(cli, "read_credits", lambda now: [])
    return cli.collect([cli.EnvSmokeHarness.CODEX])


@pytest.mark.parametrize("config_first", [False, True])
@pytest.mark.parametrize(
    "session_left, smoke_left, shared_left, expected",
    [(0, 90, 80, 0), (90, 0, 80, 80), (65, 90, 0, 0), (35, 90, 80, 35)],
)
def test_codex_meter_uses_the_session_and_shared_limits(
    monkeypatch, config_first, session_left, smoke_left, shared_left, expected
):
    def bucket(model, left):
        return {"normalModelSlug": model, "primary": {"usedPercent": 100 - left}}

    limits = {
        "codex": bucket(None, shared_left),
        "session": bucket("configured-model", session_left),
        "smoke": bucket(cli.quota.CODEX_SMOKE_MODEL, smoke_left),
        "unrelated": bucket("other", 0),
    }
    config = {"result": {"config": {"model": "configured-model"}}}
    response = _codex_meter(monkeypatch, limits, config, config_first=config_first)
    result = response.readings[0].quota
    assert result.model == "configured-model" and result.percent_left == expected
    assert result.can_review.value == ("yes" if expected else "no")


# The limits still count when only the settings reply is late, missing or too large.
@pytest.mark.parametrize("error", ["sent no supported result", "response too large"])
@pytest.mark.parametrize("limits_first", [True, False])
@pytest.mark.parametrize("shared_used, expected", [(100, "no"), (20, "yes")])
def test_codex_limits_count_without_a_settings_reply(
    monkeypatch, error, limits_first, shared_used, expected
):
    limits = {"codex": {"primary": {"usedPercent": shared_used}}}

    def rpc(args, messages, accept):
        reply = {"id": 2, "result": {"rateLimitsByLimitId": limits}}
        if any(m.get("method") == "config/read" for m in messages):
            if limits_first:  # otherwise the client gave up before reading them
                assert not accept(reply)
            raise ValueError(f"meter {error}")
        assert accept(reply)
        return reply

    monkeypatch.setattr(cli.quota, "rpc", rpc)
    monkeypatch.setattr(cli, "read_credits", lambda now: [])
    result = cli.collect([cli.EnvSmokeHarness.CODEX]).readings[0].quota
    assert result.model is None
    assert result.can_review.value == expected


# A second limit counts whether or not it names its model.
@pytest.mark.parametrize("extra", [{"normalModelSlug": "some-model"}, {}, None])
@pytest.mark.parametrize(
    "reply",
    [
        {"error": {"message": "unrelated settings detail"}},
        {"result": {"config": {"model": " "}}},
        {"result": {"config": {"model": None}}},
        {"result": {"config": ["unrelated settings detail"]}},
    ],
)
def test_codex_unreadable_model_only_prevents_a_model_specific_choice(
    monkeypatch, extra, reply
):
    split = extra is not None
    limits = {"codex": {"primary": {"usedPercent": 20}}}
    if split:
        limits["extra"] = {**extra, "primary": {"usedPercent": 100}}
    response = _codex_meter(monkeypatch, limits, reply)
    result = response.readings[0].quota
    assert result.model is None
    assert result.can_review.value == ("unknown" if split else "yes")
    assert result.fresh is not split
    assert "unrelated settings detail" not in response.model_dump_json()


NOW = datetime(2031, 1, 5, 12, tzinfo=UTC)


def credit_row(tmp_path, monkeypatch, pool: str, content: str | None, cap=30.0):
    """The row of one provider, from a made-up file (None: no file) and a made-up monthly limit (None: unreadable)."""
    monkeypatch.setenv("HERDR_USAGE_CONSOLE_CACHE", str(tmp_path / "console-balance.json"))  # fmt: skip
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(credits, "CAPS", tmp_path / "caps.toml")
    credits.CAPS.write_text("" if cap is None else f"[caps]\nanthropic = {cap}\nopenai = {cap}\ngoogle = 1.0\n")  # fmt: skip
    if content is not None:
        (tmp_path / credits.FILES[ApiPool(pool)]).write_text(content)
    return {row.provider.value: row for row in credits.read_credits(NOW)}[pool]


def oai_grant(usd: float, expires: str | None, received="2030-12-10", available=True):
    return {"received_at": received, "available": available, "remaining_usd": usd, "expires_at": expires}  # fmt: skip


def openai_file(**changes) -> str:
    reading = {
        "ok": True, "total_usd": 12.34, "auto_reload": False, "grants": [oai_grant(12.34, "2031-01-09")],
        "read_at": "2031-01-05T10:00:00.123Z",
    }  # fmt: skip
    return json.dumps({"reading": reading | changes})


def test_a_credit_is_the_smaller_of_what_is_left_and_our_limit(tmp_path, monkeypatch):
    row = partial(credit_row, tmp_path, monkeypatch, "openai")
    got = row(openai_file())
    assert (got.usable_usd, got.left_usd, got.cap_left_usd) == (12.34, 12.34, 30.0)
    assert (got.next_expiry_usd, got.next_expiry_at) == (12.34, "2031-01-09")
    assert (got.age_seconds, got.reason) == (7199, None)
    assert row(openai_file(), cap=5.0).usable_usd == 5
    unread = row(openai_file(), cap=None)
    assert (unread.usable_usd, unread.cap_left_usd, unread.left_usd) == (None, None, 12.34)  # fmt: skip
    # Expired since the reading: that grant is gone.
    late = oai_grant(9.84, "2031-01-20", received="2030-12-20")
    gone = row(openai_file(grants=[oai_grant(2.5, "2031-01-05"), late]))
    assert (gone.usable_usd, gone.next_expiry_at) == (9.84, "2031-01-20")
    # Purchased credit lasts a year, so it is never free; neither is a grant that is not available.
    bought = oai_grant(9, "2031-01-20", received="2030-01-10")
    used = oai_grant(9, None, available=False)
    paid = row(openai_file(grants=[oai_grant(3, "2031-01-09"), bought, used]))
    assert (paid.usable_usd, paid.left_usd) == (3, 3)
    assert row(openai_file(grants=[bought])).usable_usd == 0
    zero = row(openai_file(total_usd=0.0, grants=[]))
    assert (zero.usable_usd, zero.reason) == (0, None)
    assert "$5.00 usable, $12.34 free credit left, our monthly limit leaves $5.00, $12.34 expires 2031-01-09, read 1h ago" in (
        credits.describe_credit(row(openai_file(), cap=5.0))
    )  # fmt: skip


def test_a_used_up_limit_leaves_nothing_whatever_the_credit(tmp_path, monkeypatch):
    row = partial(credit_row, tmp_path, monkeypatch, "openai", openai_file())
    row(cap=10.0)
    credits.Ledger().reserve(ApiPool.OPENAI, 7, credits.load_caps(credits.CAPS))
    assert row(cap=10.0).usable_usd == 3
    got = row(cap=5.0)  # 2 dollars over the limit
    assert (got.usable_usd, got.cap_left_usd, got.left_usd) == (0, 0, 12.34)
    assert got.reason == "our monthly limit leaves nothing"


def test_claude_credit_counts_each_grant_until_it_expires(tmp_path, monkeypatch):
    def grant(usd: float, day: int, expired=False) -> dict:
        at = f"2031-01-{day:02d}T00:00:00Z"
        program = "subscription_api_credit"
        return {"remaining_usd": usd, "expires_at": at, "expired": expired, "program": program}  # fmt: skip

    promo = [grant(8, 20), grant(4, 5), grant(3, 9), grant(0, 6), grant(1, 2, True)]
    promo.append(grant(2, 9) | {"program": "something_else"})
    reading = {"read_at": "2031-01-04T10:00:00Z", "total_usd": 17, "promo": promo, "auto_reload": False}  # fmt: skip
    got = credit_row(
        tmp_path, monkeypatch, "anthropic", json.dumps({"reading": reading})
    )
    assert (got.left_usd, got.next_expiry_usd) == (11, 3)
    assert got.next_expiry_at == "2031-01-09T00:00:00Z"


@pytest.mark.parametrize(
    "content",
    [
        None,
        "",
        "{",
        "[]",
        '{"reading": null}',
        '{"reading": {"read_at": "2031-01-05T10:00:00Z"}}',
        openai_file(total_usd=None),
        openai_file(total_usd="nan"),
        openai_file(read_at="soon"),
        openai_file(read_at="2031-01-03T11:00:00Z"),  # 49 hours old
        openai_file(read_at="2031-02-05T10:00:00Z"),  # from the future
        openai_file(grants=None),
        openai_file(grants=[oai_grant(3, "soon")]),
        openai_file(grants=[oai_grant(3, "2031-01-09", received="soon")]),
        openai_file(auto_reload=True),
        openai_file(auto_reload=None),
        openai_file().replace("12.34", "NaN"),
    ],
)
def test_a_missing_old_or_broken_credit_file_is_unknown(tmp_path, monkeypatch, content):
    got = credit_row(tmp_path, monkeypatch, "openai", content)
    assert (got.usable_usd, got.left_usd, got.cap_left_usd) == (None, None, 30)
    assert got.reason and "unknown usable" in credits.describe_credit(got)


@pytest.mark.parametrize("smoke", [True, False])
def test_doctor_host_snapshot_before_parallel_targets(tmp_path, smoke):
    calls = tmp_path / "calls"
    harnesses = ["claude", "codex", "agy", "opencode", "zcode", "hermes"]
    readings = [
        {
            "harness": name,
            "quota": {
                # codex here is the session model; env:smoke pins another and gates it itself.
                "may_try": name not in ("claude", "codex", "zcode"),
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
    # The first worker must hear from the last before it exits. Keep the FIFO
    # open in the parent so either worker can start first without blocking open.
    os.mkfifo(f"{calls}.started")
    probes = """
exec 9<>"$CALLS.started"
check_container() { echo "$1:$skip_claude:$skip_opencode:$skip_zcode" >> "$CALLS"; }
check_vm() { echo started >&9; check_container vm; }
check_mac_host() { read -r -t 5 <&9; check_container mac-host; }
check_pc_host() { check_container pc-host; }
"""
    script = (
        DOCTOR[: DOCTOR.index("check_container()")]
        + probes
        + DOCTOR[DOCTOR.index("start_doctor_target()") :]
    )
    # Re-enter the same file for each worker. Keep git and host harnesses offline.
    task = tmp_path / "doctor"
    task.write_text(script.replace('bash -c "${harness_probe}"', "true"))
    git = tmp_path / "git"
    git.write_text("#!/bin/sh\necho abc\n")
    git.chmod(0o755)
    result = subprocess.run(
        ["bash", str(task)],
        capture_output=True,
        text=True,
        timeout=20,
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
    for label in ("mac-host", "pc-host", "mac-ctr", "pc-ctr", "vm"):
        assert f"=== env:doctor [{label}] (rc=0) ===" in result.stdout
    lines = calls.read_text().splitlines()
    if smoke:
        assert lines[0] == "run env:quota --json"
        assert sorted(lines[1:-1]) == sorted(
            f"{target}:SKIP_QUOTA(claude resets next-week)::SKIP_QUOTA(zcode resets unknown)"
            for target in ("mac", "pc", "vm", "mac-host", "pc-host")
        )
        assert lines[-1] == "run env:smoke --harness agy,codex,hermes,opencode"
        assert "SKIP_QUOTA(codex" not in result.stdout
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
