"""Exercise replay changes with local fixtures and fake providers."""

import importlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def replay_modules(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / ".github/openai-review"))
    monkeypatch.syspath_prepend(str(ROOT / "tasks/openai/replay"))
    return [
        importlib.import_module(name) for name in ("inputs", "grade", "batch", "spend")
    ]


@pytest.mark.parametrize("private", [False, True])
def test_collect_persists_oversized_decline(
    tmp_path, monkeypatch, replay_modules, private
):
    inputs, *_ = replay_modules
    review = inputs.review
    repo = inputs.REPOS[0]
    endpoint = f"repos/{repo}/pulls/123"
    pr = {
        "merged": True,
        "base": {
            "repo": {"full_name": repo, "default_branch": "main", "private": private},
            "ref": "main",
            "sha": "a" * 40,
        },
        "head": {"sha": "b" * 40},
        "merge_commit_sha": "c" * 40,
        "merged_at": "2026-11-01T00:00:00Z",
        "changed_files": 1,
    }
    files = [
        {
            "filename": "script.py",
            "additions": 1,
            "deletions": 0,
            "patch": "@@ -0,0 +1 @@\n+" + "a" * review.MAX_PATCH_BYTES,
        }
    ]
    monkeypatch.setattr(
        inputs,
        "github",
        {
            endpoint: pr,
            f"{endpoint}/files?per_page={review.FILES_PER_PAGE}": files,
        }.__getitem__,
    )

    if private:
        with pytest.raises(RuntimeError, match="--allow-private"):
            inputs.collect_one(tmp_path, repo, 123, private=private)
        assert not list(tmp_path.glob("pr-*.json"))

    row = inputs.collect_one(
        tmp_path, repo, 123, private=private, allow_private=private
    )

    assert "data" not in row
    assert row["decline"] == "No reviewable files remain after patch checks."
    assert row["skipped"] == {"oversized": 1}
    assert (
        inputs.collect_one(tmp_path, repo, 123, private=private, allow_private=private)
        == row
    )
    if private:
        with pytest.raises(RuntimeError, match="--allow-private"):
            inputs.collect_one(tmp_path, repo, 123, private=private)


def test_missing_line_has_no_patch_excerpt(replay_modules):
    _, grade, *_ = replay_modules
    assert grade.patch_excerpt("", 99) == "[Cited line absent from the supplied patch.]"
    patch = "@@ -0,0 +1 @@\n+some code"
    assert (
        grade.patch_excerpt(patch, 99) == "[Cited line absent from the supplied patch.]"
    )
    assert grade.patch_excerpt(patch, 1) == patch


def test_decisions_retry_respects_spend_cap(tmp_path, monkeypatch, replay_modules):
    _, grade, _, spend = replay_modules
    body = {"input": "fixture"}
    cost = spend.upper_cost(spend.token_bound(body))
    dispatches = []

    def respond(*_args, **_kwargs):
        dispatches.append(None)
        if len(dispatches) == 1:
            raise grade.review.ReviewError("Fake transport failure.")
        return {
            "usage": {
                "input_tokens": 12,
                "input_tokens_details": {"cached_tokens": None},
            }
        }

    monkeypatch.setattr(grade.review, "request_json", respond)
    monkeypatch.setattr(spend, "CAP", 2 * cost - 1)
    with pytest.raises(RuntimeError, match="Cached Decisions"):
        grade.decisions(tmp_path, None, "finding", body)
    with pytest.raises(grade.review.ReviewError):
        grade.decisions(tmp_path, "placeholder", "finding", body)
    with pytest.raises(RuntimeError, match="--retry-reserved"):
        grade.decisions(tmp_path, "placeholder", "finding", body)
    with pytest.raises(RuntimeError, match="spend ceiling"):
        grade.decisions(tmp_path, "placeholder", "finding", body, retry_reserved=True)
    assert len(dispatches) == 1

    monkeypatch.setattr(spend, "CAP", 2 * cost)
    result = grade.decisions(
        tmp_path, "placeholder", "finding", body, retry_reserved=True
    )
    assert grade.decisions(tmp_path, None, "finding", body) == result
    assert len(dispatches) == 2
    assert sorted(map(spend.charge, spend.totals(tmp_path))) == [2, cost]


def test_decisions_distinguishes_payloads_and_preserves_old_charges(
    tmp_path, monkeypatch, replay_modules
):
    inputs, grade, _, spend = replay_modules
    calls = []
    body = {"model": "fixture", "input": "evidence"}
    changed = {**body, "input": "new evidence"}

    def respond(_url, _key, *, body):
        calls.append(body)
        return {"usage": {"input_tokens": 12}, "fixture": body["input"]}

    monkeypatch.setattr(grade.review, "request_json", respond)
    result = grade.decisions(tmp_path, "placeholder", "finding", body)
    assert (
        grade.decisions(tmp_path, None, "finding", dict(reversed(list(body.items()))))
        == result
    )
    fingerprint = inputs.payload_fingerprint(body)
    path = tmp_path / f"decision-finding-{fingerprint}.json"
    original = path.read_bytes()

    for key in (None, "placeholder"):
        with pytest.raises(grade.PayloadMismatch, match="payload changed"):
            grade.decisions(tmp_path, key, "finding", changed)
    assert calls == [body]

    replacement = grade.decisions(
        tmp_path, "placeholder", "finding", changed, retry_reserved=True
    )
    assert replacement != result
    assert grade.decisions(tmp_path, None, "finding", changed) == replacement
    assert path.read_bytes() == original
    assert inputs.read_json(path)["fingerprint"] == fingerprint
    assert calls == [body, changed]
    assert list(map(spend.charge, spend.totals(tmp_path))) == [2, 2]


def test_batch_late_retry_meters_only_successful_reservation(
    tmp_path, monkeypatch, replay_modules
):
    _, _, batch, spend = replay_modules
    requests = [{"custom_id": "fixture"}]
    replies = iter([b"{}", b'{"id":"batch_success"}'])
    monkeypatch.setattr(batch, "upload", lambda *_: "file-fixture")
    monkeypatch.setattr(batch, "api", lambda *_args, **_kwargs: next(replies))
    with pytest.raises(RuntimeError, match="invalid replay identifier"):
        batch.submit(tmp_path, "placeholder", requests, {"batch": 100})
    with pytest.raises(RuntimeError, match="--retry-reserved"):
        batch.submit(tmp_path, "placeholder", requests, {"batch": 100})
    assert (
        batch.submit(
            tmp_path, "placeholder", requests, {"batch": 100}, retry_reserved=True
        )
        == "batch_success"
    )
    spend.meter(
        batch.reservation_path(tmp_path),
        [{"input_tokens": 10, "output_tokens": 1}],
        batch=True,
    )

    assert sorted(map(spend.charge, spend.totals(tmp_path))) == [15, 100]


def test_regrade_rebuilds_summary_from_receipt(tmp_path, monkeypatch, replay_modules):
    inputs, *_ = replay_modules
    independent = importlib.import_module("independent")
    rows = [
        {
            "id": "0-123-finding",
            "scores": (0.91, 0.0),
            "luna": "incorrect",
            "finding": {"claim": "fixture claim"},
            "prior": [],
        }
    ]
    sent = []

    def respond(url, _key, *, body):
        sent.append(body)
        assert url == independent.review.OPENAI_ENDPOINT
        assert body["model"] == "gpt-6-sol"
        assert body["store"] is False
        assert "incorrect" not in body["input"][1]["content"]
        return {
            "model": "gpt-6-sol",
            "status": "completed",
            "usage": {"input_tokens": 12, "output_tokens": 3},
            "output": [
                {
                    "type": "message",
                    "content": [
                        {"type": "output_text", "text": '{"verdict":"defect"}'}
                    ],
                }
            ],
        }

    monkeypatch.setattr(independent.review, "request_json", respond)
    with pytest.raises(RuntimeError, match="Cached independent response"):
        independent.regrade(tmp_path, None, rows)
    assert not sent
    independent.regrade(tmp_path, "placeholder", rows)
    path = tmp_path / "independent-summary.json"
    first = path.read_bytes()
    path.unlink()

    independent.regrade(tmp_path, None, rows)

    assert len(sent) == 1
    assert path.read_bytes() == first
    assert inputs.read_json(path)["rows"][0]["verdict"] == "defect"

    reporting = importlib.import_module("reporting")
    summary = inputs.read_json(path)
    assert summary["thresholds"] == {"proposed": [0.85, 0.0], "baseline": [0.85, 1.0]}
    graded = [("defect", 0.91, 0.0, True)]
    original_report = reporting.independent_section(summary, graded)
    with monkeypatch.context() as context:
        context.setattr(independent, "PROBABILITY", 0.95)
        context.setattr(independent.triage, "MIN_PROBABILITY", 0.95)
        independent.regrade(tmp_path, None, rows)
        assert path.read_bytes() == first
        assert reporting.independent_section(summary, graded) == original_report

    original_path = tmp_path / "independent-0-123-finding.json"
    original_receipt = original_path.read_bytes()
    inputs.write_json(
        tmp_path / "evidence-0-123-finding.json", {"merged_file_excerpt": "new context"}
    )
    for key in (None, "placeholder"):
        with pytest.raises(RuntimeError, match="No matching independent receipt"):
            independent.regrade(tmp_path, key, rows)
    assert len(sent) == 1
    independent.regrade(tmp_path, "placeholder", rows, retry_reserved=True)
    independent.regrade(tmp_path, None, rows)
    assert len(sent) == 2
    assert original_path.read_bytes() == original_receipt
    replacement = inputs.read_json(tmp_path / "independent-0-123-finding-retry-1.json")
    original = inputs.read_json(original_path)
    assert replacement["fingerprint"] != original["fingerprint"]
    assert (
        inputs.read_json(path)["estimate"]
        == original["reserved"] + replacement["reserved"]
    )


def test_regrade_retry_keeps_ambiguous_attempt_charged(
    tmp_path, monkeypatch, replay_modules
):
    inputs, *_ = replay_modules
    independent = importlib.import_module("independent")
    rows = [
        {
            "id": "0-123-finding",
            "scores": (0.91, 0.0),
            "luna": "incorrect",
            "finding": {"claim": "fixture claim"},
            "prior": [],
        }
    ]
    replies = iter(
        (None, {"model": "gpt-6-sol", "status": "incomplete", "usage": None})
    )

    def respond(*_args, **_kwargs):
        reply = next(replies)
        if reply is None:
            raise independent.review.ReviewError("Fake transport failure.")
        return reply

    monkeypatch.setattr(independent.review, "request_json", respond)
    with pytest.raises(independent.review.ReviewError):
        independent.regrade(tmp_path, "placeholder", rows)
    first = tmp_path / "independent-0-123-finding.json"
    reservation = inputs.read_json(first)
    cost = reservation["reserved"]
    with pytest.raises(RuntimeError, match="--retry-reserved"):
        independent.regrade(tmp_path, "placeholder", rows)
    monkeypatch.setattr(independent, "CAP", 2 * cost - 1)
    with pytest.raises(RuntimeError, match="added"):
        independent.regrade(tmp_path, "placeholder", rows, retry_reserved=True)

    monkeypatch.setattr(independent, "CAP", 2 * cost)
    independent.regrade(tmp_path, "placeholder", rows, retry_reserved=True)
    independent.regrade(tmp_path, None, rows)
    summary = inputs.read_json(tmp_path / "independent-summary.json")

    assert inputs.read_json(first) == reservation
    assert summary["estimate"] == 2 * cost
    assert summary["unreconciled"] == cost


@pytest.fixture
def replay_cli(tmp_path, monkeypatch, replay_modules):
    _, _, batch, _ = replay_modules
    run = importlib.import_module("run")
    plan = tmp_path / ".planning" / "fixture"
    plan.mkdir(parents=True)
    (plan / "task_plan.md").touch()
    monkeypatch.setenv("PLAN_ID", plan.name)
    monkeypatch.setattr(run, "ROOT", tmp_path)
    monkeypatch.setattr(run, "configure_logging", lambda **_: None)
    monkeypatch.setattr(run.os, "umask", lambda _: None)

    def stop_after_privacy_check(*_args):
        raise ValueError("Validation reached request preparation.")

    monkeypatch.setattr(batch, "prepare", stop_after_privacy_check)
    return run


@pytest.mark.parametrize("phase", ["submit", "evidence", "finish", "regrade"])
@pytest.mark.parametrize("private", [True, None], ids=["private", "unknown"])
def test_live_phases_check_fresh_visibility(
    monkeypatch, replay_modules, replay_cli, phase, private
):
    inputs, *_ = replay_modules
    repo = inputs.REPOS[0]
    reads = []

    def github(endpoint):
        reads.append(endpoint)
        return {"full_name": repo, "private": private}

    monkeypatch.setattr(inputs, "github", github)
    monkeypatch.setattr(
        replay_cli, "collect", lambda *_, **__: [{"repo": repo, "private": False}]
    )
    monkeypatch.setattr(sys, "argv", ["run.py", phase])
    with pytest.raises(RuntimeError, match="--allow-private"):
        replay_cli.main()

    monkeypatch.setattr(sys, "argv", ["run.py", phase, "--allow-private"])
    with pytest.raises(ValueError, match="Validation reached request preparation"):
        replay_cli.main()
    assert reads == [f"repos/{repo}", f"repos/{repo}"]


@pytest.mark.parametrize("phase", ["finish", "regrade"])
@pytest.mark.parametrize("row", [{"private": True}, {}], ids=["private", "unknown"])
def test_cache_only_checks_saved_visibility(
    monkeypatch, replay_modules, replay_cli, phase, row
):
    inputs, *_ = replay_modules
    monkeypatch.setattr(
        inputs, "github", lambda *_: pytest.fail("cache-only attempted a GitHub read")
    )
    monkeypatch.setattr(replay_cli, "collect", lambda *_, **__: [row])
    argv = ["run.py", phase, "--cached-only"]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(RuntimeError, match="--allow-private"):
        replay_cli.main()

    monkeypatch.setattr(sys, "argv", [*argv, "--allow-private"])
    with pytest.raises(ValueError, match="Validation reached request preparation"):
        replay_cli.main()


def test_prepare_rechecks_visibility_before_using_cached_inputs(
    tmp_path, monkeypatch, replay_modules
):
    inputs, *_ = replay_modules
    repo = inputs.REPOS[0]
    inputs.write_json(tmp_path / "inventory.json", [[repo, 123]])
    path = tmp_path / "pr-0-123.json"
    inputs.write_json(path, {"private": False})
    monkeypatch.setattr(
        inputs,
        "github",
        {
            f"repos/{name}": {"full_name": name, "private": name == repo}
            for name in inputs.REPOS
        }.__getitem__,
    )
    with pytest.raises(RuntimeError, match="--allow-private"):
        inputs.collect(tmp_path)
    assert inputs.read_json(path) == {"private": False}
    assert inputs.collect(tmp_path, allow_private=True) == [{"private": True}]
    assert inputs.read_json(path) == {"private": True}


def test_production_floor_is_per_repository(replay_modules):
    inputs, grade, *_ = replay_modules
    own, other = inputs.REPOS
    policy = json.loads((ROOT / ".github/openai-review/repo.json").read_text())
    # dotfiles-v2 opted into the 0.0 floor in #241; other replayed repos keep the shared default.
    assert policy["triage_min_severity"] == 0.0
    assert grade.production_floor(own) == 0.0
    assert grade.production_floor(other) == grade.triage.MIN_SEVERITY == 1.0


def test_analyze_triages_each_row_at_its_repository_floor(
    replay_modules, monkeypatch, tmp_path
):
    inputs, *_ = replay_modules
    run = importlib.import_module("run")
    own, other = inputs.REPOS
    patch = "@@ -0,0 +1 @@\n+x = 1\n"
    rows = [
        {
            "id": "0-1",
            "repo": own,
            "data": json.dumps([{"path": "a.py", "patch": patch}]),
        },
        {
            "id": "1-1",
            "repo": other,
            "data": json.dumps([{"path": "a.py", "patch": patch}]),
        },
    ]
    candidate = {"id": "F1", "file": "a.py", "line": 1, "claim": "c"}
    monkeypatch.setattr(
        run,
        "batch_reviews",
        lambda requests, result: ({"0-1": {}, "1-1": {}}, {"0-1", "1-1"}),
    )
    monkeypatch.setattr(run, "candidates_for", lambda output, schema: [dict(candidate)])
    floors = {}

    def scores(cache, key, row_id, findings, patches, *, min_severity, **kwargs):
        floors[row_id] = min_severity
        return {"F1": (0.9, 0.0)}, set()

    monkeypatch.setattr(run, "production_scores", scores)
    monkeypatch.setattr(run, "grade", lambda *a, **k: ("defect", False))
    _, graded, _ = run.analyze(tmp_path, None, rows, [], {}, {"status": "incomplete"})
    assert floors == {"0-1": 0.0, "1-1": 1.0}
    assert [row[4] for row in graded] == [0.0, 1.0]


def test_report_counts_production_at_each_row_floor(replay_modules):
    reporting = importlib.import_module("reporting")
    graded = [
        ("defect", 0.9, 0.0, True, 0.0),  # posts at a 0.0 floor
        ("defect", 0.9, 0.0, True, 1.0),  # held at the shared 1.0 floor
        ("insufficient-evidence", 0.9, 2.0, True, 1.0),
        ("defect", 0.5, 3.0, True, 0.0),  # below MIN_PROBABILITY
    ]
    assert reporting.production(graded) == (2, 1, 1)
    label = reporting.production_label()
    for repo in importlib.import_module("inputs").REPOS:
        assert f"for {repo.rsplit('/', 1)[1]}" in label


def pipeline_repo(tmp_path, monkeypatch):
    """A throwaway git repo holding a fake review pipeline; returns (root, first sha)."""
    import subprocess

    pin = importlib.import_module("pin")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    root = tmp_path / "repo"
    directory = root / pin.PIPELINE_DIR
    directory.mkdir(parents=True)
    for name in pin.PIPELINE_FILES:
        (directory / name).write_text(f"{name} v1\n", encoding="utf-8")

    def git(*args):
        subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                *args,
            ],
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    git("add", ".")
    git("commit", "-q", "-m", "one")
    first = pin.current(root)
    (directory / "review.py").write_text("review.py v2\n", encoding="utf-8")
    git("commit", "-qam", "two")
    return root, first, pin


def test_pin_rebuilds_from_pinned_revision_not_the_working_tree(
    tmp_path, monkeypatch, replay_modules
):
    root, first, pin = pipeline_repo(tmp_path, monkeypatch)
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "batch.json").write_text(json.dumps({"pipeline": first}), encoding="utf-8")

    directory = pin.resolve(root, cache)

    assert (directory / "review.py").read_text(encoding="utf-8") == "review.py v1\n"
    assert (root / pin.PIPELINE_DIR / "review.py").read_text() == "review.py v2\n"
    assert pin.digest(directory) == first["digest"] != pin.current(root)["digest"]


def test_pin_refuses_unavailable_unknown_and_inconsistent_revisions(
    tmp_path, monkeypatch, replay_modules
):
    root, first, pin = pipeline_repo(tmp_path, monkeypatch)
    cache = tmp_path / "cache"
    cache.mkdir()
    receipt = cache / "batch.json"

    receipt.write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="--pipeline-revision"):
        pin.resolve(root, cache)
    receipt.write_text(
        json.dumps({"pipeline": {"sha": "1" * 40, "digest": "0" * 64}}),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="git fetch --unshallow"):
        pin.resolve(root, cache)
    receipt.write_text(
        json.dumps({"pipeline": {"sha": first["sha"], "digest": "1" * 64}}),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="inconsistent"):
        pin.resolve(root, cache)
    (root / pin.PIPELINE_DIR / "triage.py").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Commit the pipeline change"):
        pin.current(root)


def test_pin_adopts_a_legacy_cache_once_the_revision_is_named(
    tmp_path, monkeypatch, replay_modules
):
    root, first, pin = pipeline_repo(tmp_path, monkeypatch)
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "batch.json").write_text("{}", encoding="utf-8")

    directory = pin.resolve(root, cache, first["sha"][:8])
    pin.adopt(cache, directory, pin.expand(root, first["sha"][:8]))

    assert json.loads((cache / "batch.json").read_text())["pipeline"] == first
    assert pin.resolve(root, cache) == directory


def test_submit_records_the_pipeline_pin(tmp_path, monkeypatch, replay_modules):
    _, _, batch, _ = replay_modules
    monkeypatch.setattr(batch, "upload", lambda *_: "file-fixture")
    monkeypatch.setattr(
        batch, "api", lambda *_args, **_kwargs: b'{"id":"batch_success"}'
    )
    pipeline = {"sha": "a" * 40, "digest": "d" * 64}

    batch.submit(tmp_path, "k", [{"custom_id": "x"}], {"batch": 1}, pipeline=pipeline)

    assert json.loads((tmp_path / "batch.json").read_text())["pipeline"] == pipeline


def test_pin_heals_partial_materialisation_and_rejects_malformed_pins(
    tmp_path, monkeypatch, replay_modules
):
    root, first, pin = pipeline_repo(tmp_path, monkeypatch)
    cache = tmp_path / "cache"
    partial = cache / "pipeline" / first["sha"]
    partial.mkdir(parents=True)
    (partial / "review.py").write_text("partial\n", encoding="utf-8")
    (cache / "batch.json").write_text(json.dumps({"pipeline": first}), encoding="utf-8")

    assert pin.digest(pin.resolve(root, cache)) == first["digest"]
    (cache / "batch.json").write_text(
        json.dumps({"pipeline": {"sha": first["sha"]}}), encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="malformed"):
        pin.resolve(root, cache)


def test_pin_heals_content_corrupted_materialisation(
    tmp_path, monkeypatch, replay_modules
):
    root, first, pin = pipeline_repo(tmp_path, monkeypatch)
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "batch.json").write_text(json.dumps({"pipeline": first}), encoding="utf-8")
    directory = pin.resolve(root, cache)
    (directory / "review.py").write_text("tampered\n", encoding="utf-8")

    assert pin.digest(pin.resolve(root, cache)) == first["digest"]


def regrade_summary():
    """A re-grade where the 0.0 floor recovers one more defect than the 1.0 baseline."""
    usage = {"input_tokens": 1, "output_tokens": 1}
    row = {"luna": "defect", "verdict": "defect", "completed": True, "usage": usage}
    return {
        "rows": [
            {**row, "selected": True, "baseline": True},
            {**row, "selected": True, "baseline": False},
            {**row, "selected": False, "baseline": False, "verdict": "incorrect"},
        ],
        "total_rejected": 1,
        "seed": "fixture",
        "estimate": 0,
        "thresholds": {"proposed": [0.85, 0.0], "baseline": [0.85, 1.0]},
    }


@pytest.mark.parametrize(
    ("floors", "adopted", "pending"),
    [
        (
            {"dotfiles-v2": 0.0, "knowledge-base-v2": 1.0},
            ["dotfiles-v2"],
            ["knowledge-base-v2"],
        ),
        (
            {"dotfiles-v2": 0.0, "knowledge-base-v2": 0.0},
            ["dotfiles-v2", "knowledge-base-v2"],
            [],
        ),
        (
            {"dotfiles-v2": 1.0, "knowledge-base-v2": 1.0},
            [],
            ["dotfiles-v2", "knowledge-base-v2"],
        ),
    ],
)
def test_recommendation_reflects_each_repository_floor(
    replay_modules, monkeypatch, floors, adopted, pending
):
    """The re-grade's severity proposal is reported against each repo's live floor, not as stale advice."""
    reporting = importlib.import_module("reporting")
    monkeypatch.setattr(
        reporting, "production_floor", lambda repo: floors[repo.rsplit("/", 1)[1]]
    )
    graded = [("defect", 0.9, 0.0, True, 0.0)]
    text = "\n".join(reporting.independent_section(regrade_summary(), graded))
    section = text.split("### Severity floor recommendation", 1)[1]
    assert "Revised recommendation" not in text
    for name in adopted:
        assert f"{name} already posts at severity floor 0.0" in section
    for name in pending:
        assert f"{name} still posts at severity floor 1.0" in section
    if pending:
        assert "lower `triage_min_severity` to `0.0`" in section
    else:
        assert "No floor change is pending" in section


def test_production_floor_reads_the_live_policy_not_the_pinned_pipeline(
    replay_modules, monkeypatch
):
    """Under a #251 pin the pipeline's repo.json can predate #241; the floor is today's policy."""
    inputs, grade, *_ = replay_modules
    # A pre-#241 pinned pipeline: its repo_config has no triage_min_severity.
    monkeypatch.setattr(grade.review, "REPO_CONFIG", {"decline_channel": "artifact"})
    live = json.loads(grade.LIVE_POLICY.read_text())["triage_min_severity"]
    assert grade.production_floor(inputs.REPOS[0]) == live == 0.0
    assert grade.production_floor(inputs.REPOS[1]) == 1.0


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({"triage_min_severity": 2.0}, 2.0),
        ({}, 1.0),
        ({"triage_min_severity": True}, ValueError),
    ],
)
def test_production_floor_is_decided_by_the_live_policy_file(
    replay_modules, monkeypatch, tmp_path, override, expected
):
    inputs, grade, *_ = replay_modules
    policy = json.loads(grade.LIVE_POLICY.read_text())
    policy.pop("triage_min_severity", None)
    path = tmp_path / "repo.json"
    path.write_text(json.dumps({**policy, **override}))
    monkeypatch.setattr(grade, "LIVE_POLICY", path)
    if expected is ValueError:
        with pytest.raises(ValueError, match="triage_min_severity"):
            grade.production_floor(inputs.REPOS[0])
    else:
        assert grade.production_floor(inputs.REPOS[0]) == expected


def _decisions_send(answers):
    def send(_url, _key, *, body):
        return {"answers": answers(body)}

    return send


def _scripted_answers(probability, severity):
    def answers(body):
        out = []
        for question in body["questions"]:
            name = question["name"]
            if question["type"] == "predicate":
                out.append(
                    {"name": name, "type": "predicate", "probability": probability}
                )
            else:
                out.append({"name": name, "type": "score", "score": severity})
        return out

    return answers


def _four_arg_select(monkeypatch, grade):
    """A #251-pinned pre-#241 triage.select: four arguments, hardcoded MIN_SEVERITY (1.0)."""
    real = grade.triage.partition

    def select(findings, patches, key, send):
        return [f for f in real(findings, patches, key, send)[0]]

    monkeypatch.setattr(grade.triage, "select", select)


def test_production_scores_applies_the_floor_replay_side_for_a_four_argument_select(
    replay_modules, monkeypatch, tmp_path
):
    _, grade, *_ = replay_modules
    _four_arg_select(monkeypatch, grade)
    monkeypatch.setattr(
        grade,
        "decisions",
        lambda cache, key, rid, body, **kw: {
            "answers": _scripted_answers(0.9, 0.5)(body)
        },
    )
    findings = [{"id": "F1", "file": "a.py", "line": 1, "claim": "c"}]
    # Severity 0.5: below the pinned 1.0 floor, above today's 0.0 floor.
    _, at_zero = grade.production_scores(
        tmp_path, None, "r", findings, [], min_severity=0.0
    )
    _, at_one = grade.production_scores(
        tmp_path, None, "r", findings, [], min_severity=1.0
    )
    assert at_zero == {"F1"}
    assert at_one == set()


def test_production_scores_passes_the_floor_to_a_current_select(
    replay_modules, monkeypatch, tmp_path
):
    _, grade, *_ = replay_modules
    monkeypatch.setattr(
        grade,
        "decisions",
        lambda cache, key, rid, body, **kw: {
            "answers": _scripted_answers(0.9, 0.5)(body)
        },
    )
    findings = [{"id": "F1", "file": "a.py", "line": 1, "claim": "c"}]
    _, accepted = grade.production_scores(
        tmp_path, None, "r", findings, [], min_severity=0.0
    )
    assert accepted == {"F1"}


def test_an_incompatible_select_signature_fails_loudly(
    replay_modules, monkeypatch, tmp_path
):
    _, grade, *_ = replay_modules
    monkeypatch.setattr(grade.triage, "select", lambda findings, patches: [])
    with pytest.raises(grade.PipelineApiMismatch, match="does not accept"):
        grade.production_scores(tmp_path, None, "r", [], [], min_severity=0.0)


def test_analyze_fails_when_triage_is_unavailable_for_every_attempted_row(
    replay_modules, monkeypatch, tmp_path
):
    inputs, *_ = replay_modules
    run = importlib.import_module("run")
    patch = "@@ -0,0 +1 @@\n+x = 1\n"
    rows = [
        {
            "id": "0-1",
            "repo": inputs.REPOS[0],
            "data": json.dumps([{"path": "a.py", "patch": patch}]),
        }
    ]
    candidate = {"id": "F1", "file": "a.py", "line": 1, "claim": "c"}
    monkeypatch.setattr(
        run, "batch_reviews", lambda requests, result: ({"0-1": {}}, {"0-1"})
    )
    monkeypatch.setattr(run, "candidates_for", lambda output, schema: [dict(candidate)])

    def unavailable(*args, **kwargs):
        raise KeyError("missing")

    monkeypatch.setattr(run, "production_scores", unavailable)
    monkeypatch.setattr(run, "grade", lambda *a, **k: ("defect", False))
    with pytest.raises(RuntimeError, match="unavailable for all 1 rows"):
        run.analyze(tmp_path, None, rows, [], {}, {"status": "incomplete"})


def test_analyze_reports_partial_triage_unavailability(
    replay_modules, monkeypatch, tmp_path
):
    inputs, *_ = replay_modules
    run = importlib.import_module("run")
    patch = "@@ -0,0 +1 @@\n+x = 1\n"
    data = json.dumps([{"path": "a.py", "patch": patch}])
    rows = [{"id": f"0-{n}", "repo": inputs.REPOS[0], "data": data} for n in (1, 2)]
    candidate = {"id": "F1", "file": "a.py", "line": 1, "claim": "c"}
    monkeypatch.setattr(
        run,
        "batch_reviews",
        lambda requests, result: ({"0-1": {}, "0-2": {}}, {"0-1", "0-2"}),
    )
    monkeypatch.setattr(run, "candidates_for", lambda output, schema: [dict(candidate)])

    def scores(cache, key, row_id, *args, **kwargs):
        if row_id == "0-1":
            raise KeyError("missing")
        return {"F1": (0.9, 0.0)}, {"F1"}

    monkeypatch.setattr(run, "production_scores", scores)
    monkeypatch.setattr(run, "grade", lambda *a, **k: ("defect", False))
    counts, *_ = run.analyze(tmp_path, None, rows, [], {}, {"status": "incomplete"})
    assert counts["production_triage_unavailable"] == 1


@pytest.mark.parametrize(
    ("named", "expected_kwargs"),
    [(False, {}), (True, {"min_severity": 0.0})],
)
def test_production_scores_passes_the_floor_by_keyword_only_when_named(
    replay_modules, monkeypatch, tmp_path, named, expected_kwargs
):
    _, grade, *_ = replay_modules
    seen = []
    if named:

        def select(findings, patches, key, send, *, min_severity=None):
            seen.append({"min_severity": min_severity})
            return []

    else:

        def select(findings, patches, key, send, **kw):
            seen.append(dict(kw))
            return []

    monkeypatch.setattr(grade.triage, "select", select)
    _, accepted = grade.production_scores(tmp_path, None, "r", [], [], min_severity=0.0)
    assert seen == [expected_kwargs]
    assert accepted == set()
