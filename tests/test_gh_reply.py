"""gh:reply posts only a review-thread reply or an issue comment in one ray-manaloto repository, and refuses the rest with exit 2."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "tasks/py/gh_reply.py"
_spec = importlib.util.spec_from_file_location("gh_reply", _PATH)
assert _spec and _spec.loader
gr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gr)


@pytest.fixture(autouse=True)
def _caller_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("DOTFILES_CALLER_DIR", str(tmp_path))


def test_review_thread_reply_endpoint():
    what, path = gr.endpoint("578", "4813459899", None, "ray-manaloto/dotfiles-v2")
    assert (
        path == "repos/ray-manaloto/dotfiles-v2/pulls/578/comments/4813459899/replies"
    )
    assert "4813459899" in what


def test_issue_comment_endpoint():
    _, path = gr.endpoint(None, None, "578", "ray-manaloto/knowledge-base-v2")
    assert path == "repos/ray-manaloto/knowledge-base-v2/issues/578/comments"


@pytest.mark.parametrize(
    ("pr", "cid", "issue", "why"),
    [
        (None, None, None, "exactly one"),
        ("1", "2", "3", "exactly one"),
        ("1", None, None, "--comment-id"),
        (None, "2", "3", "applies only with --pr"),
        ("0", "2", None, "positive integer"),
        ("1x", "2", None, "positive integer"),
        ("1", "../2", None, "positive integer"),
        ("1", "2\n", None, "positive integer"),
        (None, None, "-1", "positive integer"),
        (None, None, "12345678901", "positive integer"),
    ],
)
def test_refused_forms(pr, cid, issue, why):
    with pytest.raises(gr.Refused, match=why):
        gr.endpoint(pr, cid, issue, "ray-manaloto/dotfiles-v2")


def test_body_file_rules(tmp_path):
    good = tmp_path / "ok.md"
    good.write_text("Fixed in abc123.\n", encoding="utf-8")
    assert gr.read_body(str(good)) == "Fixed in abc123.\n"
    cases = {
        "big.md": (b"x" * (gr.MAX_BODY_BYTES + 1), "larger than"),
        "empty.md": (b" \n", "empty"),
        "bin.md": (b"\xff\xfe", "UTF-8"),
        "nul.md": (b"a\0b", "NUL"),
    }
    for name, (data, why) in cases.items():
        path = tmp_path / name
        path.write_bytes(data)
        with pytest.raises(gr.Refused, match=why):
            gr.read_body(str(path))
    (tmp_path / "sub").mkdir()
    with pytest.raises(gr.Refused, match="regular file"):
        gr.read_body(str(tmp_path / "sub"))
    with pytest.raises(gr.Refused, match="regular file"):
        gr.read_body(str(tmp_path / "missing.md"))
    exact = tmp_path / "exact.md"
    exact.write_bytes(b"x" * gr.MAX_BODY_BYTES)
    assert len(gr.read_body(str(exact))) == gr.MAX_BODY_BYTES


def test_post_builds_a_pinned_hostname_call_with_the_body_on_stdin(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return subprocess.CompletedProcess(cmd, 0, "{}", "")

    monkeypatch.setattr(gr.subprocess, "run", fake_run)
    gr.post(
        "repos/ray-manaloto/dotfiles-v2/issues/1/comments",
        "-f evil=1 $(x)",
        gh="/t/gh",
        env={"A": "b"},
    )
    cmd = seen["cmd"]
    assert cmd[:6] == ["/t/gh", "api", "--hostname", "github.com", "-X", "POST"]
    assert cmd[-3:] == [
        "repos/ray-manaloto/dotfiles-v2/issues/1/comments",
        "--input",
        "-",
    ]
    assert not any("evil" in part for part in cmd)  # the body never reaches argv
    assert json.loads(seen["input"]) == {"body": "-f evil=1 $(x)"}
    assert seen["env"] == {"A": "b"}


def test_main_refuses_with_exit_2(tmp_path, capsys):
    body = tmp_path / "b.md"
    body.write_text("hi")
    assert (
        gr.main(
            ["--issue", "1", "--pr", "2", "--comment-id", "3", "--body-file", str(body)]
        )
        == 2
    )
    assert "refused" in capsys.readouterr().err
    assert gr.main(["--issue", "1", "--body-file", str(tmp_path / "nope")]) == 2
    capsys.readouterr()
    assert gr.main(["--issue", "1", "--body-file", str(body), "--repo", "evil/x"]) == 2
    assert "--repo must be ray-manaloto/<name>" in capsys.readouterr().err


@pytest.mark.parametrize(
    "repo",
    [
        "evil/x",
        "ray-manaloto",
        "ray-manaloto/",
        "ray-manaloto/.",
        "ray-manaloto/..",
        "ray-manaloto/a/b",
        "ray-manaloto/x.git",
        "ray-manaloto/a?x=1",
        "ray-manaloto/a b",
        "Ray-Manaloto/x",
        "ray-manaloto/x\n",
    ],
)
def test_repo_outside_the_org_or_malformed_is_refused(repo):
    with pytest.raises(gr.Refused, match="--repo must be"):
        gr.repository(repo)


def test_explicit_repo_is_used_as_given():
    assert gr.repository("ray-manaloto/hk-config") == "ray-manaloto/hk-config"


def _origin(url: str, rc: int = 0):
    def fake_run(cmd, **_):
        assert cmd[:2] == ["git", "-C"] and cmd[3:] == ["remote", "get-url", "origin"]
        return subprocess.CompletedProcess(cmd, rc, url + "\n", "")

    return fake_run


@pytest.mark.parametrize(
    ("url", "repo"),
    [
        (
            "git@github.com:ray-manaloto/knowledge-base-v2.git",
            "ray-manaloto/knowledge-base-v2",
        ),
        ("https://github.com/ray-manaloto/cpp-core", "ray-manaloto/cpp-core"),
        ("ssh://git@github.com/ray-manaloto/hk-config.git", "ray-manaloto/hk-config"),
    ],
)
def test_default_repo_is_the_caller_origin(url, repo):
    assert gr.repository(None, run=_origin(url)) == repo


@pytest.mark.parametrize(
    ("url", "rc"),
    [
        ("git@github.com:someone-else/x.git", 0),
        ("https://x-access-token:t@github.com/ray-manaloto/x.git", 0),
        ("https://gitlab.com/ray-manaloto/x.git", 0),
        ("", 2),
    ],
)
def test_default_repo_refuses_a_foreign_or_missing_origin(url, rc):
    with pytest.raises(gr.Refused, match="pass --repo"):
        gr.repository(None, run=_origin(url, rc))


def test_default_repo_needs_a_caller_checkout(monkeypatch):
    monkeypatch.delenv("DOTFILES_CALLER_DIR", raising=False)
    with pytest.raises(gr.Refused, match="no caller checkout"):
        gr.repository(None)


def test_main_posts_and_reports_the_url(tmp_path, monkeypatch, capsys):
    body = tmp_path / "b.md"
    body.write_text("Thanks, fixed.")

    class FakeRp:
        Refused = RuntimeError

        @staticmethod
        def _resolve_tool(name, **_):
            return "/abs/gh"

        @staticmethod
        def _tool_env(env, tool):
            return env

        @staticmethod
        def _sanitized_env():
            return {}

    calls = []

    def fake_post(path, text, *, gh, env):
        calls.append((path, text, gh))
        return subprocess.CompletedProcess(
            [], 0, json.dumps({"html_url": "https://github.com/x/y#c1"}), ""
        )

    monkeypatch.setattr(gr, "_load_ref_publish", lambda: FakeRp)
    monkeypatch.setattr(gr, "post", fake_post)
    assert (
        gr.main(
            [
                "--pr",
                "9",
                "--comment-id",
                "7",
                "--repo",
                "ray-manaloto/knowledge-base-v2",
                "--body-file",
                str(body),
            ]
        )
        == 0
    )
    assert calls == [
        (
            "repos/ray-manaloto/knowledge-base-v2/pulls/9/comments/7/replies",
            "Thanks, fixed.",
            "/abs/gh",
        )
    ]
    assert "https://github.com/x/y#c1" in capsys.readouterr().out


def test_dry_run_resolves_everything_and_posts_nothing(tmp_path, monkeypatch, capsys):
    body = tmp_path / "b.md"
    body.write_text("Thanks, fixed.")

    class FakeRp:
        Refused = RuntimeError

        @staticmethod
        def _resolve_tool(name, **_):
            return "/lease/gh"

        @staticmethod
        def _tool_env(env, tool):
            return env

        @staticmethod
        def _sanitized_env():
            return {}

    def no_post(*_a, **_k):
        raise AssertionError("dry run must not post")

    monkeypatch.setattr(gr, "_load_ref_publish", lambda: FakeRp)
    monkeypatch.setattr(gr, "post", no_post)
    argv = [
        "--issue",
        "4",
        "--repo",
        "ray-manaloto/hk-config",
        "--body-file",
        str(body),
        "--dry-run",
    ]
    assert gr.main(argv) == 0
    out = capsys.readouterr().out
    assert (
        "POST repos/ray-manaloto/hk-config/issues/4/comments" in out
        and "/lease/gh" in out
    )


def test_body_file_cannot_exfiltrate_a_file_outside_the_body_roots(
    tmp_path, monkeypatch
):
    with pytest.raises(gr.Refused, match="must live in"):
        gr.read_body("/etc/ssh/ssh_config")
    with pytest.raises(gr.Refused, match="must live in"):
        gr.read_body("/etc/hosts")
    (tmp_path / "wt").mkdir()
    (tmp_path / "wt" / "ok.md").write_text("fine")
    assert gr.read_body(str(tmp_path / "wt" / "ok.md")) == "fine"


def test_body_file_refuses_a_symlink_and_a_fifo(tmp_path):
    real = tmp_path / "real.md"
    real.write_text("hello")
    link = tmp_path / "link.md"
    link.symlink_to(real)
    with pytest.raises(gr.Refused, match="regular file"):
        gr.read_body(str(link))
    fifo = tmp_path / "fifo.md"
    os.mkfifo(fifo)
    with pytest.raises(gr.Refused, match="regular file"):
        gr.read_body(str(fifo))
    elsewhere = tmp_path / "dir"
    elsewhere.symlink_to(Path("/etc"))
    with pytest.raises(gr.Refused, match="must live in"):
        gr.read_body(str(elsewhere / "hosts"))


def test_a_caller_set_tmpdir_does_not_widen_the_body_roots(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", "/etc")
    monkeypatch.delenv("DOTFILES_CALLER_DIR", raising=False)
    roots = {str(root) for root in gr.body_roots()}
    assert "/etc" not in roots and "/private/etc" not in roots
