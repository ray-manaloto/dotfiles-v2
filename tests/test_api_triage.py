"""api:triage: the local review replays recorded GitHub reads and settles at the metered cost (D10 pilot)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "tasks/api/triage"
PIPELINE = ROOT / ".github/openai-review"
REPO = "example/repo"
ARGS = {"repo": REPO, "pr": "7", "private": "false", "allow_private": "false"}


def _load():
    spec = importlib.util.spec_from_file_location(
        "api_triage_replay", ROOT / "unix/home/.config/mise/lib/api_triage/replay.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


replay = _load()


def pr(state: str = "open") -> dict:
    return {
        "state": state,
        "base": {
            "repo": {"full_name": REPO, "private": False},
            "ref": "main",
            "sha": "b" * 40,
        },
        "head": {"sha": "a" * 40, "repo": {"full_name": REPO}},
        "changed_files": 1,
    }


FILES = [
    {
        "filename": "src/file.py",
        "status": "modified",
        "additions": 1,
        "deletions": 1,
        "patch": "@@ -1 +1 @@\n-old\n+new",
    }
]


FULL = {"input_tokens": 1000, "output_tokens": 100}
FINDING = {
    "id": "F1",
    "file": "src/file.py",
    "line": 1,
    "severity": "high",
    "claim": "The new value breaks the caller.",
    "suggested_fix": "Restore the old value.",
}


def openai_ok(usage: dict | None = FULL, findings: list | None = None) -> dict:
    out: dict = {
        "status": "completed",
        "output": [
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": json.dumps({"findings": findings or []}),
                    }
                ],
            }
        ],
    }
    if usage is not None:
        out["usage"] = usage
    return out


def decisions_ok(usage: dict | None) -> dict:
    out: dict = {
        "answers": [
            {"type": "predicate", "name": "F1_defect", "probability": 0.99},
            {"type": "score", "name": "F1_severity", "score": 3},
        ]
    }
    if usage is not None:
        out["usage"] = usage
    return out


@pytest.fixture
def review(monkeypatch):
    module = replay.load_review(PIPELINE)
    yield module
    sys.path.remove(str(PIPELINE))
    for name in ("review", "triage", "repo_config"):
        sys.modules.pop(name, None)


def github(responses):
    def fake(url):
        if url.endswith("/pulls/7"):
            return responses["pr"]
        if "/pulls/7/files" in url:
            return FILES
        raise AssertionError(url)

    return fake


def test_collect_records_in_order_and_stops_at_the_model(
    tmp_path, monkeypatch, review
) -> None:
    monkeypatch.setattr(replay, "gh_get", github({"pr": pr()}))
    rec = tmp_path / "rec.json"
    assert replay.collect(PIPELINE, rec, tmp_path / "out", ARGS) == 0
    urls = [url for url, _ in json.loads(rec.read_text())]
    assert (
        urls[0].endswith("/pulls/7")
        and "/files" in urls[1]
        and urls[2].endswith("/pulls/7")
    )


def test_collect_declines_a_closed_pr_without_a_recording(
    tmp_path, monkeypatch, review, capsys
) -> None:
    monkeypatch.setattr(replay, "gh_get", github({"pr": pr("closed")}))
    rec = tmp_path / "rec.json"
    assert replay.collect(PIPELINE, rec, tmp_path / "out", ARGS) == 3
    assert not rec.exists()
    assert "nothing spent" in capsys.readouterr().out


def _recorded(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(replay, "gh_get", github({"pr": pr()}))
    rec = tmp_path / "rec.json"
    assert replay.collect(PIPELINE, rec, tmp_path / "collect", ARGS) == 0
    return rec


@pytest.mark.parametrize(
    ("usage", "settles"),
    [
        (FULL, True),
        (None, False),
        (
            {"input_tokens": 1000},
            False,
        ),  # no output_tokens: review.metered would price it at 0
        ({"input_tokens": 1000, "output_tokens": -1}, False),
    ],
)
def test_replay_settles_metered_cost_with_margin_only_when_every_response_is_metered(
    tmp_path, monkeypatch, review, usage, settles
) -> None:
    rec = _recorded(tmp_path, monkeypatch)
    monkeypatch.setattr(
        review, "request_json", lambda url, key, body=None: openai_ok(usage)
    )
    settle = tmp_path / "settle.json"
    monkeypatch.setenv("OPENAI_REVIEW_API_KEY", "placeholder")
    monkeypatch.setenv("API_LEDGER_SETTLE_FILE", str(settle))
    assert replay.replay(PIPELINE, rec, tmp_path / "replay", ARGS) == 0
    findings = json.loads((tmp_path / "replay/review/findings.json").read_text())
    assert findings["triage"] == "completed"
    if settles:
        expected = findings["cost_usd"] * replay.SETTLE_MARGIN
        assert json.loads(settle.read_text())["usd"] == pytest.approx(
            expected, abs=1e-5
        )
        assert findings["cost_usd"] > 0
    else:
        assert not settle.exists()


def test_replay_refuses_an_unrecorded_github_request(
    tmp_path, monkeypatch, review
) -> None:
    rec = _recorded(tmp_path, monkeypatch)
    log = json.loads(rec.read_text())
    rec.write_text(json.dumps([log[0], log[2]]))
    called = []
    monkeypatch.setattr(
        review, "request_json", lambda *a, **k: called.append(a) or openai_ok()
    )
    monkeypatch.setenv("OPENAI_REVIEW_API_KEY", "placeholder")
    assert replay.replay(PIPELINE, rec, tmp_path / "replay", ARGS) == 2
    assert called == []


def test_replay_without_a_key_refuses(tmp_path, monkeypatch, review) -> None:
    rec = _recorded(tmp_path, monkeypatch)
    monkeypatch.delenv("OPENAI_REVIEW_API_KEY", raising=False)
    assert replay.replay(PIPELINE, rec, tmp_path / "replay", ARGS) == 2


def _task(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(TASK)],
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": "/nonexistent",
            **dict(a.split("=", 1) for a in args),
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_task_validates_inputs_before_any_network_call(tmp_path) -> None:
    assert _task("usage_pr=abc").returncode == 2
    low = _task("usage_pr=7", "usage_budget_usd=0.4")
    assert low.returncode == 2 and "at least 0.50" in low.stderr
    (tmp_path / "ro").mkdir(mode=0o555)
    bad = _task("usage_pr=7", f"usage_out={tmp_path / 'ro/f.json'}")
    assert bad.returncode == 2 and "--out must be" in bad.stderr


def test_task_reserves_in_the_openai_pilot_group() -> None:
    text = TASK.read_text()
    assert "--pool openai --group openai-pilot" in text
    assert "-P api-review --no-defaults proxy run" in text


@pytest.mark.parametrize(
    ("decisions_usage", "settles"), [({"input_tokens": 500}, True), (None, False)]
)
def test_replay_through_decisions_requires_its_usage_too(
    tmp_path, monkeypatch, review, decisions_usage, settles
) -> None:
    rec = _recorded(tmp_path, monkeypatch)

    def fake(url, key, body=None):
        if url == review.OPENAI_ENDPOINT:
            return openai_ok(FULL, [FINDING])
        return decisions_ok(decisions_usage)

    monkeypatch.setattr(review, "request_json", fake)
    settle = tmp_path / "settle.json"
    monkeypatch.setenv("OPENAI_REVIEW_API_KEY", "placeholder")
    monkeypatch.setenv("API_LEDGER_SETTLE_FILE", str(settle))
    assert replay.replay(PIPELINE, rec, tmp_path / "replay", ARGS) == 0
    findings = json.loads((tmp_path / "replay/review/findings.json").read_text())
    assert [f["id"] for f in findings["findings"]] == ["F1"]
    assert settle.exists() is settles


def test_budget_floor_covers_the_reviewer_worst_case(review) -> None:
    text = TASK.read_text()
    floor = float(text.split("min_budget_usd=")[1].split()[0])
    price_in, _, price_out = review.PRICES[review.MODEL]
    overhead = (
        4000  # instructions plus findings.schema.json, in bytes (one token per byte)
    )
    schema_bytes = review.FINDINGS_SCHEMA.stat().st_size
    assert schema_bytes < overhead
    per_chunk = (
        review.MAX_PATCH_BYTES + overhead
    ) * price_in + review.MAX_OUTPUT_TOKENS * price_out
    decisions = review.triage.MAX_REQUEST_BYTES * review.PRICES[review.triage.MODEL][0]
    worst = review.MAX_REVIEW_CHUNKS * (per_chunk + decisions) / 1_000_000
    assert worst <= floor
