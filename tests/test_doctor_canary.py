"""Exercise PR binding, comparison and fail-closed decisions without a live guest."""

import json
import subprocess
from pathlib import Path

import pytest
from tasks_py_loader import load_module

dc = load_module("doctor_canary")
HEAD, BASE = "a" * 40, "b" * 40
IMAGE = "sha256:" + "c" * 64


def report(status):
    return {
        "errors": [],
        "checks": [
            {
                "name": name,
                "status": value,
                "source": "/workspace/mise/conf.d/check.toml",
            }
            for name, value in (("existing", "fail"), ("sample", status))
        ],
    }


@pytest.fixture
def rig(monkeypatch):
    info = {
        "state": "open",
        "number": 7,
        "changed_files": 1,
        "base": {"repo": {"full_name": dc.REPO}, "ref": "main", "sha": BASE},
        "head": {"repo": {"full_name": dc.REPO}, "sha": HEAD},
    }
    files = [
        {"filename": "docs/x", "status": "renamed", "previous_filename": "tasks/x"}
    ]
    runs, comments = [], []
    answers = {HEAD: report("pass"), BASE: report("pass")}

    def command(argv, **kwargs):
        rc = 0
        if argv[0] == "gh":
            out = json.dumps([files] if "--paginate" in argv else info)
        elif argv[1] == "gh:reply":
            assert argv[2:6] == ["--repo", dc.REPO, "--issue", "7"]
            assert kwargs["timeout"] >= 180
            comments.append(Path(argv[-1]).read_text())
            out = ""
        elif "inspect" in argv:
            out = IMAGE
        elif "run" in argv:
            assert "--rm" in argv and "container=docker" in argv and IMAGE in argv
            assert not list(Path(argv[argv.index("--config") + 1]).iterdir())
            runs.append(tuple(argv[-2:]))
            doc = answers[argv[-2]]
            out = json.dumps(doc)
            rows = doc.get("checks", []) if isinstance(doc, dict) else []
            rc = int(any(c["status"] in {"fail", "error"} for c in rows))
        else:
            assert "ps" in argv and argv[-1].startswith("label=dotfiles.doctor-canary=")
            out = ""
        return subprocess.CompletedProcess(argv, rc, out.encode())

    monkeypatch.setattr(dc.subprocess, "run", command)
    monkeypatch.setattr(dc.lockstep_sync, "held_targets", lambda: ({}, ""))
    return info, files, runs, answers, comments


@pytest.mark.parametrize(
    ("status", "verdict", "rc"),
    [("pass", "PASS", 0), ("fail", "BLOCK", 1), ("error", "BLOCK", 1)],
)
def test_new_failure_and_existing_failure_on_a_renamed_path(rig, status, verdict, rc):
    _, _, runs, answers, comments = rig
    answers[HEAD] = report(status)
    assert dc.run("7", HEAD) == rc
    assert runs == [(BASE, BASE), (HEAD, BASE)]
    assert len(comments) == 1 and verdict in comments[0]
    assert HEAD in comments[0] and BASE in comments[0]
    assert "existing" in comments[0] and ("sample" in comments[0]) == bool(rc)


def test_out_of_scope_and_truncated_files(rig):
    info, files, runs, _, comments = rig
    files[0] = {"filename": "docs/example.md", "status": "added"}
    assert dc.run("7", HEAD) == 0 and not comments
    info["changed_files"] = 2
    assert dc.run("7", HEAD) != 0 and "NOT PROVEN" in comments[0]
    assert not runs


def test_fork_and_head_movement_do_not_publish(rig, monkeypatch):
    info, _, runs, _, comments = rig
    info["head"]["repo"]["full_name"] = "other/project"
    with pytest.raises(dc.NotProven):
        dc.run("7", HEAD)
    assert not runs
    info["head"]["repo"]["full_name"] = dc.REPO

    def move(*_):
        info["head"]["sha"] = "d" * 40
        return "PASS", "old"

    monkeypatch.setattr(dc, "compare", move)
    with pytest.raises(dc.NotProven):
        dc.run("7", HEAD)
    assert not comments


@pytest.mark.parametrize(
    "bad",
    [None, {}, {"errors": [], "checks": []}, {"errors": ["config"]}, report("unknown")],
)
def test_unusable_reports_cannot_pass(rig, bad):
    _, _, _, answers, comments = rig
    answers[HEAD] = bad
    assert dc.run("7", HEAD) != 0
    assert "NOT PROVEN" in comments[0]


def test_exit_and_project_evidence_must_agree():
    doc = report("pass")
    with pytest.raises(dc.NotProven):
        dc.rows(json.dumps(doc), 0)
    doc["checks"] = [doc["checks"][1]]
    assert dc.rows(json.dumps(doc), 0) == {"sample": "pass"}
    doc["checks"][0]["status"] = "skipped"
    with pytest.raises(dc.NotProven):
        dc.rows(json.dumps(doc), 0)
    doc["checks"][0].update(status="pass", source="/global/check.toml")
    with pytest.raises(dc.NotProven):
        dc.rows(json.dumps(doc), 0)


@pytest.mark.parametrize("before,after", [("fail", "error"), ("error", "fail")])
def test_changed_failure_status_blocks(rig, before, after):
    _, _, _, answers, comments = rig
    answers[BASE], answers[HEAD] = report(before), report(after)
    assert dc.run("7", HEAD) == 1
    assert "New failures (1) sample" in comments[0]


@pytest.mark.parametrize(
    "path", ["pyproject.toml", "uv.lock", ".mode", ".github/workflows/ci.yml"]
)
def test_clean_run_and_skipped_prerequisite(rig, path):
    _, files, _, answers, comments = rig
    files[0] = {"filename": path, "status": "modified"}
    for doc in answers.values():
        doc["checks"][0]["status"] = "pass"
        doc["checks"].append({"name": "dependent", "status": "blocked"})
        doc["checks"][1]["status"] = "skipped"
    assert dc.run("7", HEAD) == 0
    assert "PASS" in comments[0]
    answers[HEAD]["checks"][1]["status"] = "fail"
    assert dc.run("7", HEAD) == 1
    assert "New failures (1) sample" in comments[1] and "dependent" not in comments[1]
    answers[HEAD]["checks"][0]["status"] = "skipped"
    answers[HEAD]["checks"][1]["status"] = "skipped"
    assert dc.run("7", HEAD) == 1
    assert "NOT PROVEN" in comments[2]


def test_hold_placed_during_baseline_stops_head(rig, monkeypatch):
    _, _, runs, _, comments = rig
    monkeypatch.setattr(
        dc.lockstep_sync,
        "held_targets",
        lambda: ({"ctr-pc": "held"} if runs else {}, ""),
    )
    assert dc.run("7", HEAD) != 0 and runs == [(BASE, BASE)]
    assert "NOT PROVEN" in comments[0] and "held" in comments[0]


def test_failed_removal_stops_comparison(rig, monkeypatch):
    _, _, runs, _, comments = rig
    command = dc.invoke

    def leftover(argv, **kwargs):
        if "ps" in argv:
            return subprocess.CompletedProcess(argv, 0, b"leftover")
        return command(argv, **kwargs)

    monkeypatch.setattr(dc, "invoke", leftover)
    assert dc.run("7", HEAD) != 0 and runs == [(BASE, BASE)]
    assert "removal not confirmed" in comments[0]


@pytest.mark.parametrize(
    "rc,stage", [(10, "checkout"), (11, "bootstrap"), (12, "checkout verification")]
)
def test_setup_failure_survives_cleanup_failure(rig, monkeypatch, rc, stage):
    _, _, _, _, comments = rig
    command = dc.subprocess.run

    def fail(argv, **kwargs):
        if "run" in argv:
            return subprocess.CompletedProcess(argv, rc, b"")
        if "ps" in argv:
            raise OSError("not for the PR")
        return command(argv, **kwargs)

    monkeypatch.setattr(dc.subprocess, "run", fail)
    assert dc.run("7", HEAD) == 1
    assert stage in comments[0] and "removal not confirmed" in comments[0]
    assert "not for the PR" not in comments[0]


def test_timeout_reaps_only_the_selected_container(rig, monkeypatch):
    _, _, _, _, comments = rig
    command = dc.subprocess.run
    container_id = "e" * 64
    queries, removed = [], []

    def timeout(argv, **kwargs):
        if "run" in argv:
            raise subprocess.TimeoutExpired(argv, 1)
        if "ps" in argv:
            queries.append(argv[-1])
            return subprocess.CompletedProcess(
                argv, 0, b"" if removed else container_id.encode()
            )
        if "rm" in argv:
            removed.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, b"")
        return command(argv, **kwargs)

    monkeypatch.setattr(dc.subprocess, "run", timeout)
    assert dc.run("7", HEAD) == 1 and "timed out" in comments[0]
    assert removed == [container_id]
    assert len(queries) == 2 and queries[0] == queries[1]


def test_publication_must_succeed_at_the_same_base(rig, monkeypatch):
    info, *_ = rig

    def publish(*_):
        info["base"]["sha"] = "e" * 40

    monkeypatch.setattr(dc, "post", publish)
    with pytest.raises(dc.NotProven, match="changed while publishing"):
        dc.run("7", HEAD)

    def refuse(*_):
        raise dc.NotProven("comment refused")

    info["base"]["sha"] = BASE
    monkeypatch.setattr(dc, "post", refuse)
    with pytest.raises(dc.NotProven, match="comment refused"):
        dc.run("7", HEAD)
