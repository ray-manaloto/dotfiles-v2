"""Exercise the audit against GitHub response fixtures, including the delete boundary."""

import base64
import sys
from datetime import UTC, datetime, timedelta

import orjson
import pytest

import actions_audit as audit


@pytest.mark.parametrize("firing", [True, False])
def test_repository_snapshot_and_prune(monkeypatch, firing):
    now = datetime(2026, 12, 3, tzinfo=UTC)
    repo = dict(
        name="old",
        archived=not firing,
        pushed_at=(now - timedelta(days=31 if firing else 29)).isoformat(),
    )
    base = "repos/ray-manaloto/old"
    cap = 10 if firing else 20
    size = (cap * 1024**3 * 9) // 10 + int(firing)
    caches = [
        dict(id=n, ref=ref, size_in_bytes=1)
        for n, ref in enumerate(
            [
                "refs/heads/main",
                "refs/pull/1/merge",
                "refs/pull/2/merge",
                "refs/pull/1/merge/suffix",
                "refs/pull/1/head",
            ],
            1,
        )
    ]
    path = ".github/workflows/week.yml"
    trigger = "schedule: [{cron: '0 1 * * *'}]" if firing else "push: {}"
    state = "closed" if firing else "open"
    merged = firing
    calls = []

    def response(endpoint, *, pages=False, delete=False):
        nonlocal state
        calls.append((endpoint, delete))
        assert endpoint.startswith(base)
        suffix = endpoint[len(base) :]
        if delete:
            assert suffix == "/actions/caches/2" and state == "closed"
            return None
        if suffix == "/actions/cache/storage-limit" and firing:
            raise audit.ApiError(endpoint, 402, "payment method")
        fixtures = {
            "/actions/cache/usage": dict(
                active_caches_size_in_bytes=size, active_caches_count=5
            ),
            "/actions/cache/storage-limit": dict(max_cache_size_gb=cap),
            "/actions/caches?per_page=100": [
                dict(actions_caches=caches[:1]),
                dict(actions_caches=caches[1:]),
            ],
            "/pulls/1": dict(state=state, merged=merged),
            "/pulls/2": dict(state="open", merged=False),
            "/actions/workflows?per_page=100": [
                dict(
                    workflows=[
                        dict(name="week", path=path, state="active"),
                        dict(name="disabled", path="unused", state="disabled_manually"),
                    ]
                )
            ],
            "/contents/" + path: dict(
                content=base64.b64encode(("on:\n  " + trigger).encode()).decode()
            ),
            "/actions/runs?per_page=100&page=1": dict(
                workflow_runs=[
                    dict(
                        id=10,
                        created_at=now.isoformat(),
                        event="push",
                        actor=dict(login="bot"),
                    )
                ]
            ),
            "/actions/runs?status=queued&per_page=1": dict(total_count=2),
            "/actions/runs?status=in_progress&per_page=1": dict(total_count=1),
        }
        return fixtures[suffix]

    monkeypatch.setattr(audit, "api", response)
    result = audit.inspect_repo(repo, {"old"}, now)
    assert set(result.findings) == (
        {
            "sunset-unarchived",
            "cache-over-90-percent",
            "closed-pr-caches",
            "inactive-schedule",
        }
        if firing
        else set()
    )
    assert result.reported_limit_gb == (None if firing else cap)
    assert result.effective_limit_gb == cap
    assert (audit.LIMIT_NOTE in result.limit_note) == firing
    assert result.active_workflows[0].scheduled == firing
    assert result.recent_runs[0].model_dump() == dict(
        event="push", actor="bot", count=1
    )
    assert (result.queued, result.in_progress) == (2, 1)
    assert not any(delete for _, delete in calls)
    snapshot = audit.ActionsAuditSnapshot.model_validate(
        dict(
            timestamp="20261203T120000.000000000+0000",
            timestamp_unix_ns=0,
            organization=audit.OWNER,
            total_cache_bytes=size,
            runners=[],
            repositories=[result],
            errors=[],
            returns=[dict(code="ok")],
        )
    )
    state = "open"
    skipped = audit.prune(snapshot)
    assert all(row.outcome == "skipped-open" for row in skipped.prune_results)
    assert not any(delete for _, delete in calls)
    state = "closed"
    merged = False
    skipped = audit.prune(snapshot)
    assert all(row.outcome == "skipped-unmerged" for row in skipped.prune_results)
    assert not any(delete for _, delete in calls)
    applied = audit.prune(snapshot, include_unmerged=True)
    assert all(row.outcome == "deleted" for row in applied.prune_results)
    assert not applied.repositories[0].closed_pr_caches
    assert [p for p, d in calls if d] == (
        [base + "/actions/caches/2"] if firing else []
    )

    if firing:
        merged = True
        applied = audit.prune(snapshot)
        assert applied.prune_results[0].outcome == "deleted"

        def fail_delete(path, **kwargs):
            if kwargs.get("delete"):
                raise audit.ApiError(path, 503, "unavailable")
            return response(path, **kwargs)

        monkeypatch.setattr(audit, "api", fail_delete)
        failed = audit.prune(snapshot)
        assert failed.errors[0].code == "prune-failed"
        assert failed.returns[0].code == "partial"
        assert failed.errors[0].scope == "old/cache/2"
        assert failed.prune_results[0].outcome == "failed"


@pytest.mark.parametrize(
    ("field", "pages"),
    [
        (None, []),
        (None, [{}]),
        ("actions_caches", [{}]),
        ("actions_caches", [{"actions_caches": {}}]),
        ("actions_caches", [{"actions_caches": [], "total_count": 1}]),
    ],
)
def test_incomplete_pages_raise(monkeypatch, field, pages):
    monkeypatch.setattr(audit, "api", lambda *args, **kwargs: pages)
    with pytest.raises(ValueError, match="example"):
        audit.rows("example", field)


def test_unknown_pr_state_raises(monkeypatch):
    monkeypatch.setattr(audit, "api", lambda path: {"state": ""})
    with pytest.raises(ValueError, match="pulls/4"):
        audit.pull_state("pulls/4")


def test_active_workflow_without_default_branch_file(monkeypatch):
    def missing(path):
        raise audit.ApiError(path, 404, "Not Found")

    monkeypatch.setattr(audit, "api", missing)
    assert (
        audit.workflow_schedule("repos/owner/repo", ".github/workflows/old.yml") is None
    )


@pytest.mark.parametrize("content", ["", "null", "- item", "scalar"])
def test_unreadable_workflow_schedule(monkeypatch, content):
    monkeypatch.setattr(
        audit,
        "api",
        lambda path: {"content": base64.b64encode(content.encode()).decode()},
    )
    assert (
        audit.workflow_schedule("repos/owner/repo", ".github/workflows/file.yml")
        is None
    )


def test_stale_json_is_parseable(tmp_path, capsys, monkeypatch):
    doc = dict(
        timestamp="20000101T000000.000000000+0000",
        timestamp_unix_ns=946684800000000000,
        organization=audit.OWNER,
        total_cache_bytes=0,
        runners=[],
        repositories=[],
        errors=[],
        returns=[dict(code="ok")],
    )
    (tmp_path / "weekly.json").write_bytes(orjson.dumps(doc))
    monkeypatch.setattr(audit, "STATE", tmp_path)
    monkeypatch.setattr(sys, "argv", ["actions-audit", "--check", "--json"])
    assert audit.main() == 0
    streams = capsys.readouterr()
    assert orjson.loads(streams.out) == {**doc, "prune_results": []}
    assert "stale" in streams.err


def test_unattended_closed_unmerged_refused(monkeypatch):
    monkeypatch.setattr(
        sys, "argv", ["audit", "--prune-closed-pr-caches", "--include-closed-unmerged"]
    )
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(SystemExit) as exc:
        audit.main()
    assert exc.value.code == 2
