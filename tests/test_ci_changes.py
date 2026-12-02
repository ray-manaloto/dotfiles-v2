"""ci.yml path gating: docs-only skips heavy jobs, image triggers cover every Dockerfile input."""

from __future__ import annotations

import re
from pathlib import Path

from tasks_py_loader import load_module

ROOT = Path(__file__).resolve().parent.parent
ci = load_module("ci_changes")
pr_finish = load_module("pr_finish")
WORKFLOW = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")


def test_docs_only_skips_everything_heavy():
    r = ci.classify(["ROADMAP.md", "README.md"])
    assert r["docs_only"] is True and r["image"] is False


def test_agent_markdown_is_not_docs():
    for p in ("AGENTS.md", "unix/home/.agents/skills/x/SKILL.md", "sub/CLAUDE.md"):
        assert ci.classify([p])["docs_only"] is False


def test_mixed_docs_and_dockerfile_builds_image():
    r = ci.classify(["ROADMAP.md", "docker/ubuntu/Dockerfile"])
    assert r == {**r, "docs_only": False, "image": True}


def test_python_only_change_skips_image_but_runs_gates():
    r = ci.classify(["tasks/py/gate_slot.py"])
    assert r["docs_only"] is False and r["image"] is False


def test_empty_diff_fails_open():
    r = ci.classify([])
    assert r["docs_only"] is False and r["image"] is True


def test_unknown_event_fails_open(capsys):
    assert ci.main(["--event", "workflow_dispatch", "--base", "abc"]) == 0
    out = capsys.readouterr().out
    assert "docs_only=false" in out and "image=true" in out


def test_docs_definition_matches_pr_finish_and_openai_workflow():
    assert tuple(ci.REVIEWED_MARKDOWN) == tuple(pr_finish.REVIEWED_MARKDOWN)
    sample = [
        "ROADMAP.md",
        "docs/a.txt",
        "AGENTS.md",
        "a/SKILL.md",
        "x/CLAUDE.md",
        "tasks/py/a.py",
        "README.md",
    ]
    for p in sample:
        assert ci.is_docs(p) == pr_finish.openai_ignores(p), p
    wf = (ROOT / ".github/workflows/openai-pr-review.yml").read_text(encoding="utf-8")
    for reviewed in ci.REVIEWED_MARKDOWN:
        assert f"'**/{reviewed}'" in wf


def _dockerfile_sources():
    text = (
        (ROOT / "docker/ubuntu/Dockerfile")
        .read_text(encoding="utf-8")
        .replace("\\\n", " ")
    )
    sources = []
    for line in text.splitlines():
        m = re.match(r"\s*(?:COPY|ADD)\s+(.*)", line)
        if not m or "--from=" in m.group(1):
            continue
        toks = [t for t in m.group(1).split() if not t.startswith("--")]
        sources.extend(toks[:-1])
    return sources


def test_every_dockerfile_copy_source_is_an_image_trigger():
    sources = _dockerfile_sources()
    assert sources, "no COPY sources parsed"
    for s in sources:
        assert ci.is_image_trigger(s), (
            f"COPY source {s} is not covered by IMAGE_TRIGGERS"
        )
    assert ci.is_image_trigger("docker/ubuntu/Dockerfile")


def test_every_dockerignore_allowlist_entry_is_an_image_trigger():
    entries = [
        ln[1:].strip()
        for ln in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if ln.startswith("!")
    ]
    assert entries
    for e in entries:
        assert ci.is_image_trigger(e.replace("**", "x")), (
            f"allowlisted {e} is not an image trigger"
        )


def test_every_compose_file_is_an_image_trigger():
    for f in (ROOT / "docker").glob("*/compose.yaml"):
        assert ci.is_image_trigger(str(f.relative_to(ROOT)))


def test_workflow_wires_the_gate():
    assert "tasks/py/ci_changes.py" in WORKFLOW
    for needle in ("needs.changes.outputs.docs_only", "needs.changes.outputs.image"):
        assert needle in WORKFLOW


def test_checked_docs_still_gate():
    assert ci.classify(["docs/decisions/decisions-log.md"])["docs_only"] is False
    assert ci.classify(["docs/pr-shipping-protocol.md"])["docs_only"] is False
    assert ci.classify(["unix/home/.config/mise/README.md"])["docs_only"] is False


def test_rename_out_of_dockerfile_is_seen(tmp_path, monkeypatch):
    import subprocess

    def git(*a):
        subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "a@b.c")
    git("config", "user.name", "t")
    (tmp_path / "docker/ubuntu").mkdir(parents=True)
    (tmp_path / "docker/ubuntu/Dockerfile").write_text("FROM x\n" * 20)
    git("add", "-A")
    git("commit", "-qm", "a")
    git("mv", "docker/ubuntu/Dockerfile", "NOTES.md")
    git("commit", "-qam", "b")
    monkeypatch.chdir(tmp_path)
    paths = ci.changed_paths("HEAD~1")
    assert "docker/ubuntu/Dockerfile" in paths
    assert ci.classify(paths)["docs_only"] is False


def test_gate_job_requires_changes_and_accepts_skipped():
    gate = WORKFLOW.split("image-build-gate:")[1]
    assert "needs: [changes, image-build, compose-config]" in gate
    assert '"${r}" == "skipped"' in gate


def test_markdown_outside_docs_is_not_light():
    for p in (
        ".github/openai-review/autofix-prompt.md",
        "unix/home/.agents/review-standards.md",
        "unix/home/.gemini/config/rules/a.md",
        "docs/mise-services.md",
        "docs/diagram.png",
        "docs/guide/x.md",
    ):
        assert ci.classify([p])["docs_only"] is False, p
    assert ci.classify(["ROADMAP.md", "README.md"])["docs_only"] is True


def test_gate_accepts_skips_only_when_changes_authorised_them():
    gate = WORKFLOW.split("image-build-gate:")[1]
    assert "needs.changes.outputs.image" in gate
    assert "needs.changes.result" in gate


def test_non_utf8_path_fails_open(monkeypatch, capsys):
    def boom(*_a, **_k):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(ci.subprocess, "run", boom)
    assert ci.main(["--event", "pull_request", "--base", "HEAD~1"]) == 0
    out = capsys.readouterr().out
    assert "docs_only=false" in out and "image=true" in out
