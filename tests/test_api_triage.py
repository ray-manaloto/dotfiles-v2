"""api:triage: the local review replays recorded GitHub reads and settles at the metered cost (D10 pilot)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import zipfile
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


GOOD_RUN = {
    "path": ".github/workflows/openai-pr-review.yml",
    "event": "pull_request_target",
    "conclusion": "success",
    "run_started_at": "2026-11-29T09:00:00Z",
}


FAKE_GH = """#!/usr/bin/env bash
# Fake gh for api:triage: an open PR, a failing CI lookup step (FAIL_ON regex), a public repo,
# and a closed PR for the collect pass (so the local path declines at $0).
args="$*"
if [[ $args =~ ${FAIL_ON} ]]; then echo "fake gh: failure" >&2; exit 1; fi
case "$args" in
  *"repos/example/repo/pulls/7 --jq"*) printf 'open\\t%s\\t%s\\n' "$BASE" "$HEAD" ;;
  *"repos/example/repo --jq"*) echo false ;;
  *"actions/artifacts --method GET"*) if [[ $args == *-ready* ]]; then cat "$ARTIFACT"; fi ;;
  *"actions/runs/"*) cat "$RUN" ;;
  *"/zip"*) cat "$ZIP" ;;
  *"repos/example/repo/pulls/7"*) cat "$CLOSED_PR" ;;
  *) echo "fake gh: unexpected $args" >&2; exit 9 ;;
esac
"""


@pytest.mark.parametrize(
    ("fail_on", "step"),
    [
        ("actions/artifacts --method", "CI review lookup failed (artifact list)"),
        ("actions/runs/", "CI review lookup failed (workflow run 42)"),
        ("/zip", "CI review lookup failed (artifact download)"),
        (
            "^never$",
            "did not come from a successful openai-pr-review.yml run for this head",
        ),
        # The three below keep every gh call working but break the data it returns.
        ("^meta$", "CI review lookup failed (artifact metadata)"),
        ("^parse$", "CI review lookup failed (workflow run 42 parse)"),
        ("^listparse$", "CI review lookup failed (artifact list parse)"),
    ],
)
def test_task_falls_back_to_local_review_when_a_lookup_step_fails(
    tmp_path, fail_on, step
) -> None:
    # "^never$" keeps every call working but gives the artifact a run from another workflow.
    run_json = {"path": ".github/workflows/other.yml"} if fail_on == "^never$" else None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    base, head = "b" * 40, "a" * 40
    name = f"openai-review-auto-7-{base}-{head}-ready"
    artifact = json.dumps(
        {
            "id": 1,
            "name": name,
            "workflow_run": {"id": 42},
            "created_at": "2026-11-29T10:00:00Z",
        }
        | ({"workflow_run": None} if fail_on == "^meta$" else {})
    )
    (tmp_path / "artifact.json").write_text(
        "{not json" if fail_on == "^listparse$" else artifact
    )
    (tmp_path / "run.json").write_text(
        "<html>not json</html>"
        if fail_on == "^parse$"
        else json.dumps(
            run_json if run_json is not None else GOOD_RUN | {"head_sha": head}
        )
    )
    (tmp_path / "closed.json").write_text(json.dumps(pr("closed")))
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "usage_pr": "7",
        "usage_dry_run": "true",
        "FAIL_ON": fail_on,
        "BASE": base,
        "HEAD": head,
        "ARTIFACT": str(tmp_path / "artifact.json"),
        "RUN": str(tmp_path / "run.json"),
        "ZIP": str(tmp_path / "missing.zip"),
        "CLOSED_PR": str(tmp_path / "closed.json"),
    }
    text = TASK.read_text().replace(
        'repo="ray-manaloto/dotfiles-v2"', 'repo="example/repo"'
    )
    script = tmp_path / "triage"
    # The copy resolves repo_root from its own location; point it back at the checkout.
    script.write_text(
        text.replace(
            'repo_root="$(cd "${script_dir}/../.." && pwd -P)"', f'repo_root="{ROOT}"'
        )
    )
    proc = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, check=False
    )
    assert f"{step}; reviewing locally (dry run, no OpenAI request)" in proc.stdout, (
        proc.stderr
    )
    assert proc.stdout.count("reviewing locally") == 1
    # Reached the local path: the collect pass declined the (now closed) PR without spending.
    assert proc.returncode == 3 and "nothing spent" in proc.stdout


def test_summarize_names_held_and_skipped_files(tmp_path, capsys) -> None:
    path = tmp_path / "findings.json"
    skipped = [
        {"path": f"gen/{i}.py\x1b[2J", "reason": "generated-or-lockfile"}
        for i in range(7)
    ]
    path.write_text(
        json.dumps({"findings": [], "shadow": [{"path": "x"}], "skipped": skipped})
    )
    assert replay.summarize(path) == 0
    out = capsys.readouterr().out
    assert "0 finding(s) passed triage, 1 held, 7 file(s) not reviewed" in out
    assert "not reviewed: gen/0.py[2J (generated-or-lockfile)" in out
    assert "gen/5.py" not in out and "... and 2 more" in out


def test_summarize_refuses_a_malformed_file(tmp_path) -> None:
    path = tmp_path / "findings.json"
    path.write_text(json.dumps({"findings": "nope"}))
    assert replay.summarize(path) == 2


@pytest.mark.parametrize(
    "tamper",
    [
        {"pr": "8"},
        {"skipped": None},
        {"shadow": "x"},
        {"omitted": -1},
        {"omitted": "3"},
    ],
    ids=[
        "other-pr",
        "skipped-not-list",
        "shadow-not-list",
        "omitted-negative",
        "omitted-not-int",
    ],
)
def test_task_refuses_a_verified_artifact_whose_content_does_not_match(
    tmp_path, tamper
) -> None:

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    base, head = "b" * 40, "a" * 40
    name = f"openai-review-auto-7-{base}-{head}-ready"
    created = "2026-11-29T10:00:00Z"
    (tmp_path / "artifact.json").write_text(
        json.dumps(
            {"id": 1, "name": name, "workflow_run": {"id": 42}, "created_at": created}
        )
    )
    run = {
        "path": ".github/workflows/openai-pr-review.yml",
        "event": "pull_request_target",
        "conclusion": "success",
        "run_started_at": "2026-11-29T09:00:00Z",
        "head_sha": head,
    }
    (tmp_path / "run.json").write_text(json.dumps(run))
    # Provenance checks pass, but the findings name another PR: tampering, never a fallback.
    with zipfile.ZipFile(tmp_path / "ci.zip", "w") as z:
        z.writestr(
            "findings.json",
            json.dumps(
                {
                    "pr": "7",
                    "base": base,
                    "head": head,
                    "triage": "completed",
                    "findings": [{"id": "F1"}],
                }
                | tamper
            ),
        )
    text = TASK.read_text().replace(
        'repo="ray-manaloto/dotfiles-v2"', 'repo="example/repo"'
    )
    text = text.replace(
        'repo_root="$(cd "${script_dir}/../.." && pwd -P)"', f'repo_root="{ROOT}"'
    )
    script = tmp_path / "triage"
    script.write_text(text)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "usage_pr": "7",
        "usage_dry_run": "true",
        "FAIL_ON": "^never$",
        "BASE": base,
        "HEAD": head,
        "ARTIFACT": str(tmp_path / "artifact.json"),
        "RUN": str(tmp_path / "run.json"),
        "ZIP": str(tmp_path / "ci.zip"),
        "CLOSED_PR": str(tmp_path / "closed.json"),
    }
    proc = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 2
    assert "does not match this PR revision" in proc.stderr
    assert "reviewing locally" not in proc.stdout


def test_summarize_bounds_each_skipped_path(tmp_path, capsys) -> None:
    path = tmp_path / "findings.json"
    long = "d/" + "x" * 500
    path.write_text(
        json.dumps(
            {
                "findings": [],
                "shadow": [],
                "skipped": [{"path": long, "reason": "r" * 99}],
            }
        )
    )
    assert replay.summarize(path) == 0
    line = next(x for x in capsys.readouterr().out.splitlines() if "not reviewed:" in x)
    assert line.endswith(f"not reviewed: {long[:200]} ({'r' * 40})")


def test_local_triage_prints_the_passed_and_held_counts_once(
    tmp_path, monkeypatch, review, capsys
) -> None:
    rec = _recorded(tmp_path, monkeypatch)
    monkeypatch.setattr(
        review, "request_json", lambda url, key, body=None: openai_ok(FULL)
    )
    monkeypatch.setenv("OPENAI_REVIEW_API_KEY", "placeholder")
    assert replay.replay(PIPELINE, rec, tmp_path / "replay", ARGS) == 0
    # tasks/api/triage `deliver` summarizes the delivered file after replay.
    assert replay.summarize(tmp_path / "replay/review/findings.json") == 0
    out = capsys.readouterr().out
    assert out.count("passed triage") == 1
    assert "metered $" in out


@pytest.mark.parametrize(("omitted", "shown"), [(3, True), (0, False), (None, False)])
def test_summarize_reports_findings_omitted_by_the_cap(
    tmp_path, capsys, omitted, shown
) -> None:
    path = tmp_path / "findings.json"
    data = {"findings": [{"id": "F1"}], "shadow": [], "skipped": []}
    if omitted is not None:
        data["omitted"] = omitted
    path.write_text(json.dumps(data))
    assert replay.summarize(path) == 0
    out = capsys.readouterr().out
    assert ("3 finding(s) omitted by the review cap" in out) is shown
    assert "omitted" in out if shown else "omitted" not in out


def test_summarize_refuses_a_malformed_omitted_count(tmp_path) -> None:
    path = tmp_path / "findings.json"
    for bad in ("3", -1, True, 1.5):
        path.write_text(json.dumps({"findings": [], "omitted": bad}))
        assert replay.summarize(path) == 2


@pytest.mark.parametrize(
    ("dry_run", "cost"),
    [("true", "dry run, no OpenAI request"), ("false", "paid, up to $1.0")],
)
def test_local_flag_prints_the_cost_line_once(tmp_path, dry_run, cost) -> None:
    # --local skips the CI lookup, so any artifact or run call fails loudly; the collect pass
    # then declines the (now closed) PR at $0, so the paid variant spends nothing.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    (tmp_path / "closed.json").write_text(json.dumps(pr("closed")))
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "usage_pr": "7",
        "usage_local": "true",
        "usage_dry_run": dry_run,
        "FAIL_ON": "actions/",
        "BASE": "b" * 40,
        "HEAD": "a" * 40,
        "CLOSED_PR": str(tmp_path / "closed.json"),
    }
    text = TASK.read_text().replace(
        'repo="ray-manaloto/dotfiles-v2"', 'repo="example/repo"'
    )
    script = tmp_path / "triage"
    script.write_text(
        text.replace(
            'repo_root="$(cd "${script_dir}/../.." && pwd -P)"', f'repo_root="{ROOT}"'
        )
    )
    proc = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, check=False
    )
    line = f"--local; reviewing locally ({cost})"
    assert proc.stdout.count(line) == 1, (proc.stdout, proc.stderr)
    assert proc.stdout.count("reviewing locally") == 1
    assert "CI review lookup" not in proc.stdout + proc.stderr
    assert proc.returncode == 3 and "nothing spent" in proc.stdout
