"""Drive the publication gate against real Git objects and a real betterleaks scan."""

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MARKER = "PRIVATE-" + "PROSE[fixture]"
HOME_PATH = "/" + "Users/" + "old-author/fixture"


def git(repo, *args):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return subprocess.run(
        [
            "git",
            "-C",
            repo,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=test@example.org",
            *args,
        ],
        check=True,
        capture_output=True,
        env=env,
    ).stdout


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "release"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "commit", "--allow-empty", "-qm", "public release")
    return repo


def gate(repo, **flags):
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("usage_")
    }
    env.update({f"usage_{key}": str(value) for key, value in flags.items()})
    env["usage_repo"] = str(repo)
    return subprocess.run(
        [sys.executable, "-I", "-B", ROOT / "tasks/py/publication_gate.py"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def refused(result, reason):
    assert result.returncode != 0
    assert "pub:gate REFUSED" in result.stderr
    assert reason in result.stderr
    assert MARKER not in result.stderr
    assert HOME_PATH not in result.stderr


def test_clean_and_old_blob(repo):
    original = git(repo, "rev-parse", "HEAD").decode().strip()
    file = repo / "note"
    # A binary patch does not reveal the old bytes. Only a historical blob scan finds them.
    file.write_bytes(b"\0" + HOME_PATH.encode())
    git(repo, "add", "note")
    git(repo, "commit", "-qm", "original")
    file.write_text("public")
    git(repo, "commit", "-qam", "replace")
    result = gate(repo)
    refused(result, "blob ")
    assert "private path" in result.stderr
    result = gate(repo, ref=original, publish_ref="refs/heads/public")
    assert result.returncode == 0, result.stderr
    assert "PASS" in result.stdout


def test_nested_unknown_field_and_commit_message(repo):
    (repo / "allowed.json").write_text(
        json.dumps({"allowed": {"extra": [{"unknown": MARKER}]}})
    )
    git(repo, "add", "allowed.json")
    git(repo, "commit", "-qm", "add config")
    refused(gate(repo), "private marker")
    git(repo, "commit", "--allow-empty", "-qm", MARKER)
    refused(gate(repo), "commit ")


@pytest.mark.parametrize(
    "option", ["pr_title_file", "pr_body_file", "release_title_file"]
)
def test_pr_text(repo, tmp_path, option):
    text = tmp_path / "proposal"
    text.write_text(MARKER)
    refused(gate(repo, **{option: text}), "private marker")


def test_artifact_inputs(repo, tmp_path):
    target = tmp_path / "reports"
    refused(gate(repo, artifacts=target), "artifact directory")
    target.mkdir()
    report = target / ".report"
    report.write_text("private wording")
    markers = tmp_path / "markers"
    markers.write_text("private wording\n")
    refused(
        gate(repo, artifacts=target, markers_file=markers),
        "artifact file contains a private marker",
    )
    target.chmod(0)
    try:
        if os.geteuid() != 0:
            refused(gate(repo, artifacts=target), "cannot read artifact directory")
    finally:
        target.chmod(0o700)


def test_betterleaks_secret_and_private_host(repo, tmp_path):
    report = tmp_path / "report"
    report.write_text("token = " + "AKIA" + "IOSFODNN7EXAMPLE")
    # Use a candidate outside betterleaks' published example-value exclusions.
    report.write_text(report.read_text().replace("EXAMPLE", "J3K7LMQ"))
    refused(gate(repo, pr_body_file=report), "betterleaks finding")
    report.write_text("box." + "fixture.ts" + ".net")
    refused(gate(repo, pr_title_file=report), "hostname")


def test_encoded_reports(repo, tmp_path):
    report = tmp_path / "bundle"
    report.write_bytes(json.dumps({"outer": [{"unknown": MARKER}]}).encode("utf-16"))
    refused(gate(repo, pr_body_file=report), "private marker")
    report.write_text(
        json.dumps({"outer": [{"unknown": MARKER}]}).replace("P", r"\u0050")
    )
    refused(gate(repo, pr_body_file=report), "private marker")
    embedded = report.read_text()
    for prefix in ('{"public":true}\n', "Markdown report\n"):
        report.write_text(prefix + embedded)
        refused(gate(repo, pr_body_file=report), "private marker")
    report.write_text(json.dumps({"event": embedded}))
    refused(gate(repo, pr_body_file=report), "private marker")
    phrases = tmp_path / "phrases"
    for encoding in ("utf-8-sig", "utf-16"):
        phrases.write_bytes("project-only phrase\n".encode(encoding))
        report.write_text("project-only phrase")
        refused(gate(repo, pr_body_file=report, markers_file=phrases), "private marker")
    with zipfile.ZipFile(report, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("payload", MARKER)
    refused(gate(repo, pr_body_file=report), "binary")
    report.write_text(
        "version https://git-lfs.github.com/spec/v1\noid sha256:"
        + "a" * 64
        + "\nsize 64\n"
    )
    refused(gate(repo, pr_body_file=report), "external")


def test_mise_artifact_arguments(repo, tmp_path):
    scanner = shutil.which("betterleaks")
    if scanner is None or Path(scanner).parent.name == "shims":
        pytest.skip(
            "pinned betterleaks executable is unavailable in the test environment"
        )
    # Keep the resolved executable visible when mise reconstructs the task PATH.
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "betterleaks").symlink_to(scanner)
    first = tmp_path / "public reports"
    second = tmp_path / "more reports"
    first.mkdir()
    second.mkdir()
    (second / "report").write_text(MARKER)
    result = subprocess.run(
        [
            "mise",
            "run",
            "pub:gate",
            "--repo",
            repo,
            "--artifacts",
            first,
            "--artifacts",
            second,
        ],
        cwd=ROOT,
        env=dict(os.environ, PATH=os.pathsep.join((str(tools), os.environ["PATH"]))),
        check=False,
        capture_output=True,
        text=True,
    )
    refused(result, "artifact file contains a private marker")


def test_missing_betterleaks_refuses(repo, tmp_path, monkeypatch):
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    refused(gate(repo), "betterleaks unavailable")


def test_tree_and_tag_markers(repo):
    git(repo, "tag", "-a", "release", "-m", MARKER)
    refused(gate(repo, ref="refs/tags/release"), "tag ")
    (repo / MARKER).write_text("public")
    git(repo, "add", MARKER)
    tree = git(repo, "write-tree").decode().strip()
    refused(gate(repo, ref=tree, publish_ref="refs/tags/snapshot"), "tree ")


def test_published_names(repo, tmp_path):
    phrase = "internal-release-fixture"
    markers = tmp_path / "phrases"
    markers.write_text(phrase)
    git(repo, "checkout", "-qb", phrase)
    git(repo, "tag", phrase + "-tag")
    for ref in ("HEAD", "refs/heads/" + phrase, "refs/tags/" + phrase + "-tag"):
        refused(gate(repo, ref=ref, markers_file=markers), "published ref name")
    oid = git(repo, "rev-parse", "HEAD").decode().strip()
    refused(gate(repo, ref=oid), "destination ref")
    refused(
        gate(repo, ref=oid, publish_ref="refs/heads/" + phrase, markers_file=markers),
        "published ref name",
    )
    git(repo, "checkout", "--detach", "-q", oid)
    refused(gate(repo), "destination ref")
    assert gate(repo, publish_ref="refs/heads/public").returncode == 0


def test_published_artifact_paths(repo, tmp_path):
    phrase = "internal-upload-fixture"
    markers = tmp_path / "phrases"
    markers.write_text(phrase)
    root = tmp_path / phrase
    root.mkdir()
    (root / "public.txt").write_text("ready")
    refused(
        gate(repo, artifacts=root, markers_file=markers),
        "artifact root name",
    )
    markers.write_text(phrase + "/public.txt")
    refused(gate(repo, artifacts=root, markers_file=markers), "artifact name")


@pytest.mark.parametrize("role", ["AUTHOR", "COMMITTER"])
def test_identity_in_second_merge_parent(repo, monkeypatch, role):
    parent = git(repo, "rev-parse", "HEAD").decode().strip()
    tree = git(repo, "write-tree").decode().strip()
    with monkeypatch.context() as identity:
        identity.setenv(f"GIT_{role}_NAME", MARKER)
        side = (
            git(repo, "commit-tree", tree, "-p", parent, "-m", "side").decode().strip()
        )
    merge = (
        git(repo, "commit-tree", tree, "-p", parent, "-p", side, "-m", "merge")
        .decode()
        .strip()
    )
    refused(
        gate(repo, ref=merge, publish_ref="refs/heads/public"),
        f"commit {side[:12]} contains a private marker",
    )


def test_shallow_and_artifact_symlink(repo, tmp_path):
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "-q", "--depth=1", repo.as_uri(), str(shallow))
    refused(gate(shallow), "shallow history")
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "link").symlink_to(repo)
    refused(gate(repo, artifacts=reports), "not a regular file")
