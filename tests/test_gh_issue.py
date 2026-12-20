"""gh:issue opens one issue in one ray-manaloto repository after leak scans that fail closed, and refuses the rest with exit 2."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "tasks/py/gh_issue.py"
_spec = importlib.util.spec_from_file_location("gh_issue", _PATH)
assert _spec and _spec.loader
gi = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gi
_spec.loader.exec_module(gi)

# Fakes built from pieces so the repository's own leak gates do not match them.
HOME = "/home/" + "someone-else"
NAME = "zebra" + "-falcon-91"


@pytest.fixture(autouse=True)
def _caller_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("DOTFILES_CALLER_DIR", str(tmp_path))


def _patterns(tmp_path: Path, text: str, mode: int = 0o600) -> str:
    path = tmp_path / "pp.txt"
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return str(path)


def test_title_rules():
    assert gi.title_text("  Fix the gate  ") == "Fix the gate"
    for bad, why in [
        ("   ", "empty"),
        ("x" * 257, "longer"),
        ("two\nlines", "control"),
        ("zero\u200bwidth", "control or format"),
    ]:
        with pytest.raises(gi.Refused, match=why):
            gi.title_text(bad)


def test_label_rules():
    assert gi.label_names(["bug", "good first issue", "bug"]) == [
        "bug",
        "good first issue",
    ]
    with pytest.raises(gi.Refused, match="at most"):
        gi.label_names([f"l{i}" for i in range(11)])
    for bad in ["-x", "a\nb", "x" * 51, ""]:
        with pytest.raises(gi.Refused, match="plain label"):
            gi.label_names([bad])


def test_home_paths_keep_privacy_scan_lengths_and_refuse_when_unrendered():
    assert gi.home_paths(f"{HOME}\n/Users//\nshort") == [HOME.encode(), b"/Users//"]
    for rendered in (None, "", "short\n"):
        with pytest.raises(gi.Refused, match="not rendered"):
            gi.home_paths(rendered)


def test_private_regexes_load_and_fail_closed(tmp_path):
    regexes = gi.private_regexes(
        _patterns(tmp_path, f"# comment\n\n{NAME[:5]}-falcon-[0-9]+\n")
    )
    assert len(regexes) == 1 and regexes[0].search(NAME.upper())
    with pytest.raises(gi.Refused, match="not rendered"):
        gi.private_regexes(None)
    with pytest.raises(gi.Refused, match="cannot read"):
        gi.private_regexes(str(tmp_path / "missing.txt"))
    with pytest.raises(gi.Refused, match="readable by others"):
        gi.private_regexes(_patterns(tmp_path, "x+\n", 0o644))
    with pytest.raises(gi.Refused, match="holds no pattern"):
        gi.private_regexes(_patterns(tmp_path, "# only\n\n"))
    with pytest.raises(gi.Refused, match=r"line 2 .* not a valid regex"):
        gi.private_regexes(_patterns(tmp_path, "ok\n(unclosed\n"))


def _scan(text, run, tmp_path, where="body"):
    return gi.scan(
        [("title", "T"), (where, text)] if where != "title" else [(where, text)],
        paths=[HOME.encode()],
        regexes=gi.private_regexes(_patterns(tmp_path, "zebra-falcon-[0-9]+\n")),
        betterleaks="/bin/betterleaks",
        env={"PATH": "/usr/bin"},
        run=run,
    )


def test_scan_refuses_without_printing_the_match(tmp_path, monkeypatch):
    monkeypatch.setattr(gi.betterleaks_cli, "stdin_scan", lambda b: [b, "stdin"])
    calls = []

    def clean(cmd, **kw):
        calls.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, 0)

    _scan("all fine", clean, tmp_path)
    ((cmd, kw),) = calls
    assert cmd == ["/bin/betterleaks", "stdin"] and kw["input"] == "T\nall fine"
    assert kw["env"] == {"PATH": "/usr/bin"} and kw["timeout"] == gi.BETTERLEAKS_TIMEOUT
    assert not os.path.exists(kw["cwd"]), "betterleaks runs in a fresh, empty directory"

    with pytest.raises(
        gi.Refused, match=r"the body holds a private home path \(line 2\)"
    ) as exc:
        _scan(f"ok\nsee {HOME}/notes", clean, tmp_path)
    assert HOME not in str(exc.value)
    with pytest.raises(
        gi.Refused, match=r"the label matches a private-name pattern \(line 1\)"
    ) as exc:
        _scan(f"about {NAME}", clean, tmp_path, where="label")
    assert NAME not in str(exc.value)
    split = NAME[:3] + "\u200b" + NAME[3:]  # a zero-width space must not hide the name
    with pytest.raises(
        gi.Refused, match=r"the body matches a private-name pattern \(line 3\)"
    ):
        _scan(f"one\ntwo\n{split}", clean, tmp_path)

    with pytest.raises(gi.Refused, match="betterleaks flagged"):
        _scan("x", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1), tmp_path)

    def broken(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)

    with pytest.raises(gi.Refused, match="could not scan"):
        _scan("x", broken, tmp_path)


def test_short_reads_never_drop_patterns(tmp_path, monkeypatch):
    path = _patterns(tmp_path, "first-name\nsecond-name\n")
    real_read = os.read
    monkeypatch.setattr(gi.os, "read", lambda fd, n: real_read(fd, min(n, 3)))
    regexes = gi.private_regexes(path)
    assert [rx.pattern for rx in regexes] == ["first-name", "second-name"]


def test_a_pattern_matching_only_the_published_spelling_is_refused(tmp_path):
    ligature = "\ufb01le-codename"  # NFKC turns the U+FB01 ligature into "fi"
    regexes = gi.private_regexes(_patterns(tmp_path, ligature + "\n"))
    assert not regexes[0].search(gi._plain(ligature))
    with pytest.raises(
        gi.Refused, match=r"the body matches a private-name pattern \(line 1\)"
    ):
        gi.scan(
            [("body", f"see {ligature}")],
            paths=[HOME.encode()],
            regexes=regexes,
            betterleaks="/bin/betterleaks",
            env={},
            run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0),
        )


def test_a_pattern_spanning_a_line_break_is_refused_at_its_first_line(tmp_path):
    regexes = gi.private_regexes(_patterns(tmp_path, "zebra\\s+falcon\n"))
    with pytest.raises(
        gi.Refused, match=r"the body matches a private-name pattern \(line 2\)"
    ):
        gi.scan(
            [("body", "intro\nthe zebra\nfalcon here")],
            paths=[HOME.encode()],
            regexes=regexes,
            betterleaks="/bin/betterleaks",
            env={},
            run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0),
        )


def test_missing_labels_is_a_read_only_lookup_per_label():
    seen = []

    def run(cmd, **kw):
        seen.append(cmd)
        ok = cmd[-1].endswith("/bug")
        return subprocess.CompletedProcess(
            cmd, 0 if ok else 1, "", "" if ok else "gh: Not Found (HTTP 404)"
        )

    assert gi.missing_labels(
        "ray-manaloto/x", ["bug", "good first"], gh="/gh", env={}, run=run
    ) == ["good first"]
    assert seen[1][-1] == "repos/ray-manaloto/x/labels/good%20first"
    assert all("-X" not in c and "--input" not in c for c in seen)


def test_a_failed_label_lookup_is_not_reported_as_a_missing_label():
    def run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, "", "gh: Bad credentials (HTTP 401)")

    with pytest.raises(gi.Refused, match="could not look up label 'bug'"):
        gi.missing_labels("ray-manaloto/x", ["bug"], gh="/gh", env={}, run=run)


def test_a_fifo_patterns_file_refuses_instead_of_blocking(tmp_path):
    fifo = tmp_path / "pp.fifo"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(gi.Refused, match="not a regular file"):
        gi.private_regexes(str(fifo))
    with pytest.raises(gi.Refused, match="larger than"):
        gi.private_regexes(
            _patterns(tmp_path, "x\n" * (gi.MAX_PATTERNS_BYTES // 2 + 1))
        )


class _FakeRp:
    class Refused(Exception):
        pass

    @staticmethod
    def _resolve_tool(name, guest_lease=False):
        return f"/bin/{name}"

    @staticmethod
    def _sanitized_env():
        return {"HOME": "/h"}

    @staticmethod
    def _tool_env(env, tool):
        return {**env, "PATH": "/bin"}


def _origin(url, rc=0):
    def run(cmd, **kw):
        assert cmd[-3:] == ["remote", "get-url", "origin"]
        return subprocess.CompletedProcess(cmd, rc, url + "\n", "")

    return run


def test_caller_root_must_be_a_ray_manaloto_checkout_below_home(tmp_path):
    home = tmp_path / "home"
    checkout = home / "dev/repo"
    (checkout / ".git").mkdir(parents=True)
    gi.caller_root(None, str(home))
    ours = _origin("https://github.com/ray-manaloto/dotfiles-v2.git")
    gi.caller_root(str(checkout), str(home), run=ours)
    for bad in ("/", str(home), str(tmp_path)):
        with pytest.raises(gi.Refused, match="home directory or above"):
            gi.caller_root(bad, str(home), run=ours)
    with pytest.raises(gi.Refused, match="not a git top level"):
        gi.caller_root(str(home / "dev"), str(home), run=ours)
    for run in (_origin("https://github.com/cli/cli.git"), _origin("", rc=2)):
        with pytest.raises(
            gi.Refused, match=r"origin is missing or not a github\.com/ray-manaloto"
        ):
            gi.caller_root(str(checkout), str(home), run=run)


def _main_setup(tmp_path, monkeypatch, *, post=None):
    seen = []
    monkeypatch.setattr(gi, "caller_root", lambda raw, home: seen.append(raw))
    body = tmp_path / "body.md"
    body.write_text("Body text.\n", encoding="utf-8")
    monkeypatch.setenv("PRIVATE_PATTERNS", HOME)
    monkeypatch.setenv(
        "PRIVATE_PATTERNS_FILE", _patterns(tmp_path, "zebra-falcon-[0-9]+\n")
    )
    monkeypatch.setattr(gi.gh_reply, "_load_ref_publish", lambda: _FakeRp)
    monkeypatch.setattr(gi, "scan", lambda text, **kw: None)
    monkeypatch.setattr(gi, "missing_labels", lambda repo, labels, **kw: [])
    if post:
        monkeypatch.setattr(gi.gh_reply, "api_post", post)
    return str(body)


def test_main_creates_the_issue_and_prints_its_url(tmp_path, monkeypatch, capsys):
    sent = {}

    def post(path, payload, *, gh, env):
        sent.update(path=path, payload=payload, gh=gh)
        return subprocess.CompletedProcess(
            [],
            0,
            json.dumps({"html_url": "https://github.com/ray-manaloto/x/issues/7"}),
            "",
        )

    body = _main_setup(tmp_path, monkeypatch, post=post)
    rc = gi.main(
        [
            "--repo",
            "ray-manaloto/x",
            "--title",
            "T",
            "--label",
            "bug",
            "--body-file",
            body,
        ]
    )
    assert rc == 0
    assert (
        capsys.readouterr().out
        == "created: https://github.com/ray-manaloto/x/issues/7\n"
    )
    assert sent == {
        "path": "repos/ray-manaloto/x/issues",
        "payload": {"title": "T", "body": "Body text.\n", "labels": ["bug"]},
        "gh": "/bin/gh",
    }


def test_main_without_a_returned_url_fails(tmp_path, monkeypatch):
    body = _main_setup(
        tmp_path,
        monkeypatch,
        post=lambda *a, **k: subprocess.CompletedProcess([], 0, "{}", ""),
    )
    assert (
        gi.main(["--repo", "ray-manaloto/x", "--title", "T", "--body-file", body]) == 1
    )


def test_dry_run_checks_everything_and_posts_nothing(tmp_path, monkeypatch, capsys):
    def no_post(*_a, **_k):
        raise AssertionError("dry run must not post")

    body = _main_setup(tmp_path, monkeypatch, post=no_post)
    assert (
        gi.main(
            [
                "--repo",
                "ray-manaloto/x",
                "--title",
                "T",
                "--body-file",
                body,
                "--dry-run",
            ]
        )
        == 0
    )
    assert "leak scans passed" in capsys.readouterr().out


def test_main_refuses_with_exit_2(tmp_path, monkeypatch, capsys):
    body = _main_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(gi, "missing_labels", lambda repo, labels, **kw: ["nope"])
    assert (
        gi.main(
            [
                "--repo",
                "ray-manaloto/x",
                "--title",
                "T",
                "--label",
                "nope",
                "--body-file",
                body,
            ]
        )
        == 2
    )
    assert "has no label 'nope'" in capsys.readouterr().err
    monkeypatch.delenv("PRIVATE_PATTERNS_FILE")
    assert (
        gi.main(["--repo", "ray-manaloto/x", "--title", "T", "--body-file", body]) == 2
    )
    assert gi.main(["--repo", "octo/x", "--title", "T", "--body-file", body]) == 2
