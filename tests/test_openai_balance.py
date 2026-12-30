"""api:openai-balance: the page-text parser fails closed and the task closes its tab (made-up page text only)."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "tasks/api/openai-balance"
PARSER = ROOT / "unix/home/.config/mise/lib/openai_balance.py"
URL = "https://platform.openai.com/settings/organization/billing/overview"

spec = importlib.util.spec_from_file_location("openai_balance", PARSER)
assert spec and spec.loader
openai_balance = importlib.util.module_from_spec(spec)
spec.loader.exec_module(openai_balance)

PAGE = (
    "Billing\nOverview\nPay as you go\nAPI credit balance\n$12.34\nView usage and spend\nAuto-reload is\nOFF\n"
    "When your credit balance reaches $5, your API requests will stop working.\n\n"
    "Next expiration: $2.50 on Jan 9, 2031. View credit grants\n\nWallet balance\n\n$7.00\n"
)


def test_reads_balance_and_next_expiry_and_ignores_the_wallet_and_threshold() -> None:
    got = openai_balance.parse(URL, PAGE)
    assert got["ok"] is True
    assert (got["total_usd"], got["next_expiry_usd"], got["next_expiry_at"]) == (
        12.34,
        2.5,
        "2031-01-09",
    )
    assert got["read_at"].endswith("Z")
    assert set(got) == {
        "ok",
        "total_usd",
        "next_expiry_usd",
        "next_expiry_at",
        "auto_reload",
        "grants",
        "read_at",
    }
    assert (got["auto_reload"], got["grants"]) == (False, None)


GRANTS_URL = "https://platform.openai.com/settings/organization/billing/credit-grants"
GRANTS = (
    "Credit Grants\nUSD\n$14.00 / $251.00\nReceived\tState\tBalance\tExpires\n"
    "Jan 09, 2031\tAvailable\t$2.50 / $200.00\tFeb 09, 2031\n"
    "Jan 06, 2031\tInactive\t$0.00 / $151.00\t-\n"
)


def test_reads_every_grant_or_none() -> None:
    got = openai_balance.parse(URL, PAGE, GRANTS_URL, GRANTS)
    assert got["ok"] is True
    assert got["grants"] == [
        {
            "received_at": "2031-01-09",
            "available": True,
            "remaining_usd": 2.5,
            "granted_usd": 200.0,
            "expires_at": "2031-02-09",
        },
        {
            "received_at": "2031-01-06",
            "available": False,
            "remaining_usd": 0.0,
            "granted_usd": 151.0,
            "expires_at": None,
        },
    ]
    odd = GRANTS.replace("$0.00 / $151.00", "none")
    assert openai_balance.parse_grants(GRANTS_URL, odd) is None
    assert openai_balance.parse_grants(URL, GRANTS) is None
    assert openai_balance.parse_grants(GRANTS_URL, "Credit Grants\n") is None


@pytest.mark.parametrize("word,want", [("ON", True), ("OFF", False), ("?", None)])
def test_auto_reload(word: str, want: bool | None) -> None:
    text = PAGE.replace("reload is\nOFF", f"reload is\n{word}")
    assert openai_balance.parse(URL, text)["auto_reload"] is want


def test_thousands_separator_and_zero_balance_without_expiry() -> None:
    assert (
        openai_balance.parse(URL, PAGE.replace("$12.34", "$1,234.50"))["total_usd"]
        == 1234.5
    )
    zero = openai_balance.parse(URL, "API credit balance\n$0.00\nOFF\n")
    assert (
        zero["ok"] is True
        and zero["next_expiry_usd"] is None
        and zero["next_expiry_at"] is None
    )


@pytest.mark.parametrize(
    "url,text",
    [
        ("https://auth.openai.com/log-in", PAGE),  # signed out
        (
            "https://platform.openai.com.evil.example/settings/organization/billing/overview",
            PAGE,
        ),
        (URL, "Log in\nEmail address\nContinue\n"),  # sign-in text on the right url
        (
            URL,
            PAGE.replace("API credit balance\n$12.34", "API credit balance\nLoading"),
        ),  # not drawn yet
        (URL, PAGE + "API credit balance\n$3.00\n"),  # two candidates
        (
            URL,
            PAGE.replace("Next expiration: $2.50 on Jan 9, 2031.", ""),
        ),  # balance without expiry line
        (URL, PAGE + "Next expiration: $1.00 on Feb 1, 2031.\n"),  # two expiry lines
        (URL, PAGE.replace("Jan 9, 2031", "Foo 9, 2031")),
        (None, PAGE),
        (URL, None),
    ],
)
def test_fails_closed(url: object, text: object) -> None:
    got = openai_balance.parse(url, text)
    assert got["ok"] is False and isinstance(got["error"], str)
    assert "12.34" not in got["error"] and "2.50" not in got["error"]


def test_cli_prints_one_json_line_and_exit_status() -> None:
    good = subprocess.run(
        ["python3", "-I", "-B", str(PARSER)],
        input=json.dumps({"url": URL, "text": PAGE}),
        capture_output=True,
        text=True,
    )
    assert good.returncode == 0 and json.loads(good.stdout)["ok"] is True
    bad = subprocess.run(
        ["python3", "-I", "-B", str(PARSER)],
        input="not json",
        capture_output=True,
        text=True,
    )
    assert bad.returncode == 1 and json.loads(bad.stdout) == {
        "ok": False,
        "error": "page read was not valid JSON",
    }


def _fake_browse(tmp_path: Path, mode: str) -> dict[str, str]:
    """A fake browse CLI: `mode` is 'good', 'signedout' or 'closed' (Chrome not running)."""
    log = tmp_path / "calls.log"
    page = json.dumps(
        {
            "url": URL if mode == "good" else "https://auth.openai.com/log-in",
            "text": PAGE,
        }
    )
    script = tmp_path / "bin" / "browse"
    script.parent.mkdir()
    script.write_text(
        "#!/bin/bash\n"
        f'printf "%s\\n" "$1 $2 $3" >> "{log}"\n'
        f"[ {mode} = closed ] && exit 1\n"
        'case "$1" in\n'
        '  tabs) case "$3" in *new*) echo \'{"tab":77}\' ;; esac ;;\n'
        f"  eval) echo '{page}' ;;\n"
        "esac\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return {
        "PATH": f"{script.parent}:{os.path.dirname(shutil.which('jq') or '/usr/bin/jq')}:/usr/bin:/bin",
        "HOME": str(tmp_path),
    }


def _run_task(
    tmp_path: Path, mode: str
) -> tuple[subprocess.CompletedProcess[str], str]:
    env = _fake_browse(tmp_path, mode)
    env["usage_json"] = "true"
    env["DOTFILES_OPENAI_BALANCE_URL"] = "https://unrelated.example/"
    got = subprocess.run(
        ["bash", str(TASK)], env=env, capture_output=True, text=True, check=False
    )
    calls = (
        (tmp_path / "calls.log").read_text()
        if (tmp_path / "calls.log").exists()
        else ""
    )
    return got, calls


def test_task_reads_and_closes_its_tab(tmp_path: Path) -> None:
    got, calls = _run_task(tmp_path, "good")
    assert got.returncode == 0, got.stderr
    assert json.loads(got.stdout)["total_usd"] == 12.34
    assert calls.count("tabs --json") == 2 and "eval" in calls
    opened = json.loads(calls.splitlines()[0].removeprefix("tabs --json "))
    assert opened["url"] == URL
    assert opened["allowedOrigins"] == ["platform.openai.com", "auth.openai.com"]


@pytest.mark.parametrize(
    "amount,expiry_later,expected_ms",
    [
        ("$1,234.50", True, 1000),
        ("$0.01", False, 25000),
        ("$0.00", False, 0),
        ("-$1.25", False, 0),
    ],
)
def test_page_wait(
    tmp_path: Path, amount: str, expiry_later: bool, expected_ms: int
) -> None:
    """Run the actual browse expression with a virtual clock and an incremental render."""
    _, calls = _run_task(tmp_path, "good")
    command = next(
        line for line in calls.splitlines() if line.startswith("eval --json ")
    )
    expr = json.loads(command.removeprefix("eval --json "))["expression"]
    balance = f"API credit balance\n{amount}\n"
    frames = [balance]
    if expiry_later:
        frames += [balance + "Next expiration: Loading", PAGE.replace("$12.34", amount)]
    script = f"""
const location = new URL({json.dumps(URL)});
const frames = {json.dumps(frames)};
let ms = 0;
const setTimeout = (resolve, delay) => {{
    ms += delay;
    if (ms > 25000) throw Error("wait exceeded budget");
    if (frames.length > 1) frames.shift();
    resolve();
}};
const document = {{body: {{get innerText() {{return frames[0];}}}}}};
(async () => {{ {expr} }})().then(page => console.log(JSON.stringify({{ms, page}})));
"""
    output = subprocess.run(
        ["node", "-"],
        input=script,
        text=True,
        capture_output=True,
        check=True,
        timeout=5,
    )
    result = json.loads(output.stdout)
    assert result["ms"] == expected_ms
    page = result["page"]
    assert page["text"] == frames[-1]
    assert openai_balance.parse(page["url"], page["text"])["ok"] is (
        expected_ms < 25000
    )


def test_task_fails_closed_signed_out_and_still_closes_the_tab(tmp_path: Path) -> None:
    got, calls = _run_task(tmp_path, "signedout")
    assert got.returncode == 1 and json.loads(got.stdout)["ok"] is False
    assert calls.count("tabs --json") == 2  # new, then close


def test_task_reads_nothing_when_chrome_is_not_running(tmp_path: Path) -> None:
    got, calls = _run_task(tmp_path, "closed")
    assert got.returncode == 1 and json.loads(got.stdout)["ok"] is False
    assert "eval" not in calls


def test_expiring_amount_above_the_balance_fails_closed() -> None:
    assert openai_balance.parse(URL, PAGE.replace("$12.34", "$1.00"))["ok"] is False


def test_negative_balance_duplicate_and_malformed_expiry_and_renamed_label() -> None:
    owed = openai_balance.parse(URL, "API credit balance\n-$1.25\nOFF\n")
    assert (
        owed["ok"] is True
        and owed["total_usd"] == -1.25
        and owed["next_expiry_at"] is None
    )
    assert openai_balance.parse(URL, PAGE + "Next expiration: oops\n")["ok"] is False
    assert (
        openai_balance.parse(URL, PAGE.replace("Jan 9, 2031", "Jan 9, 20310"))["ok"]
        is False
    )
    assert (
        openai_balance.parse(
            URL, PAGE.replace("API credit balance", "Previous API credit balance")
        )["ok"]
        is False
    )


def test_ambiguous_or_negative_expiry_line_fails_closed() -> None:
    assert (
        openai_balance.parse(URL, PAGE.replace("2031.", "2031 or Jan 10, 2031."))["ok"]
        is False
    )
    assert openai_balance.parse(URL, PAGE.replace("$2.50", "-$2.50"))["ok"] is False
