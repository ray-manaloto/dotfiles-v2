"""push_leak_scan.py: which commits the pre-push betterleaks step scans."""

from __future__ import annotations

import io
import subprocess

import pytest
from tasks_py_loader import load_module

scan = load_module("push_leak_scan")

Z40 = "0" * 40
A, B, C, D, E = ("a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40)


@pytest.fixture(autouse=True)
def fake_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """D is never fetched locally; the server holds C (fetched) and D (not fetched)."""
    monkeypatch.setattr(scan, "known_commits", lambda oids: {o for o in oids if o != D})
    monkeypatch.setattr(scan, "server_oids", lambda remote: [C, D])


def line(local: str, remote: str, ref: str = "refs/heads/x") -> bytes:
    return f"{ref} {local} {ref} {remote}".encode()


def test_every_pushed_ref_is_a_tip_and_new_refs_use_server_oids() -> None:
    stdin = b"\n".join([line(A, Z40), line(B, E, "refs/heads/y")])
    assert scan.push_log_opts(stdin, "url") == [A, B, "--not", E, C]


def test_update_of_known_ref_is_bounded_by_its_old_oid_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scan, "server_oids", lambda remote: pytest.fail("no ls-remote"))
    assert scan.push_log_opts(line(A, C), "url") == [A, "--not", C]


def test_delete_only_push_publishes_nothing() -> None:
    assert scan.push_log_opts(line(Z40, A), "url") is None


def test_delete_is_skipped_but_other_refs_are_scanned() -> None:
    stdin = b"\n".join([line(Z40, E), line(A, Z40, "refs/heads/y")])
    assert scan.push_log_opts(stdin, "url") == [A, "--not", C]


def test_unfetched_remote_oid_falls_back_to_server_oids() -> None:
    assert scan.push_log_opts(line(A, D), "url") == [A, "--not", C]


def test_server_listing_failure_blocks_the_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(remote: str) -> list[str]:
        raise ValueError("git ls-remote url failed")

    monkeypatch.setattr(scan, "server_oids", boom)
    with pytest.raises(ValueError):
        scan.push_log_opts(line(A, Z40), "url")


def test_sha256_zero_oid_is_a_delete() -> None:
    assert scan.push_log_opts(line("0" * 64, A), "url") is None


def test_malformed_hook_line_fails_closed() -> None:
    with pytest.raises(ValueError):
        scan.push_log_opts(("refs/heads/x " + A).encode(), "url")


def test_hook_parser_preserves_utf8_and_non_utf8_ref_names() -> None:
    # Git's field delimiters are ASCII spaces and LF. NBSP is a valid ref byte
    # sequence and must not be treated as whitespace while parsing the fields.
    refs = ["refs/heads/café release".encode(), b"refs/heads/bad-\xff-name"]
    stdin = b"\n".join(
        ref + b" " + A.encode() + b" " + ref + b" " + Z40.encode() for ref in refs
    )
    assert [record[0] for record in scan.parse_push_records(stdin)] == refs
    assert scan.push_log_opts(stdin, "url") == [A, "--not", C]


def test_hook_parser_rejects_empty_fields_and_non_hex_object_ids() -> None:
    for stdin in (
        b"refs/heads/x  " + A.encode() + b" " + Z40.encode(),
        b"refs/heads/x " + b"g" * 40 + b" refs/heads/x " + Z40.encode(),
    ):
        with pytest.raises(ValueError):
            scan.parse_push_records(stdin)


def test_hook_stdin_read_error_blocks_the_push(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class BrokenInput:
        buffer = None

        def __init__(self) -> None:
            self.buffer = self

        def read(self) -> bytes:
            raise OSError("input unavailable")

    monkeypatch.setattr(scan.sys, "stdin", BrokenInput())
    assert scan.main(["origin url"]) == 2
    assert "input unavailable" in capsys.readouterr().err


def test_pushed_commits_are_resolved_by_git_and_handed_to_betterleaks_on_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commits = [f"{i:040x}" for i in range(1, 1002)]
    opts = [*commits, "--not", C]
    calls: list[tuple[list[str], dict[str, object]]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append((command, kwargs))
        stdout = "\n".join(commits).encode() if command[0] == "git" else b""
        return subprocess.CompletedProcess(command, 0, stdout)

    monkeypatch.setattr(scan, "betterleaks_major", lambda: 2)
    monkeypatch.setattr(scan.subprocess, "run", run)
    assert scan.scan_with_betterleaks(opts) == 0
    command, kwargs = calls[0]
    assert command == ["git", "rev-list", "--stdin"]
    assert kwargs["input"] == ("\n".join(opts) + "\n").encode()
    assert kwargs["check"] is True
    env = kwargs.get("env")
    assert isinstance(env, dict)
    assert env.get("GIT_NO_REPLACE_OBJECTS") == "1"
    scan_command, scan_kwargs = calls[1]
    assert scan_command[-1] == "--commit-list-file=-"
    assert "--include=merges" in scan_command
    assert "--verbose" not in scan_command and "-v" not in scan_command
    assert scan_kwargs["input"] == ("\n".join(commits) + "\n").encode()
    assert len(calls) == 2


def test_betterleaks_1_host_keeps_the_log_opts_flow_until_it_syncs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commits = [f"{i:040x}" for i in range(1, 1002)]
    opts = [*commits, "--not", C]
    calls: list[tuple[list[str], dict[str, object]]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append((command, kwargs))
        stdout = "\n".join(commits).encode() if command[0] == "git" else b""
        return subprocess.CompletedProcess(command, 0, stdout)

    monkeypatch.setattr(scan, "betterleaks_major", lambda: 1)
    monkeypatch.setattr(scan, "MAX_LOG_OPTS_BYTES", 1)
    monkeypatch.setattr(scan.subprocess, "run", run)
    assert scan.scan_with_betterleaks(opts) == 0
    command, kwargs = calls[0]
    assert command == ["git", "rev-list", "--stdin"]
    assert kwargs["input"] == ("\n".join(opts) + "\n").encode()
    assert kwargs["check"] is True
    env = kwargs.get("env")
    assert isinstance(env, dict)
    assert env.get("GIT_NO_REPLACE_OBJECTS") == "1"
    assert [cmd[-1] for cmd, _ in calls[1:]] == [
        "--log-opts=--no-walk " + " ".join(commits[:1000]),
        "--log-opts=--no-walk " + commits[-1],
    ]


def test_fallback_range_and_delete() -> None:
    assert scan.range_log_opts("origin/main", "HEAD") == ["origin/main..HEAD"]
    assert scan.range_log_opts("origin/main", Z40) == ["--all", "--not", "--remotes"]
    assert scan.range_log_opts(Z40, "HEAD") == ["HEAD", "--not", "--remotes"]
    with pytest.raises(ValueError):
        scan.range_log_opts("", "")


def test_hook_args_preserves_the_complete_destination() -> None:
    destination = "/tmp/remote repository with spaces.git"
    assert scan.parse_hook_args(f"origin {destination}") == ("origin", destination)
    assert scan.parse_hook_args(f"{destination} {destination}") == (
        destination,
        destination,
    )
    assert scan.parse_hook_args("origin  /tmp/leading space.git") == (
        "origin",
        " /tmp/leading space.git",
    )


@pytest.mark.parametrize("hook_args", ["", " "])
def test_manual_empty_input_scans_requested_range(monkeypatch, hook_args):
    class HookInput:
        buffer = io.BytesIO(b"")

    scanned = []
    monkeypatch.setattr(scan.sys, "stdin", HookInput())
    monkeypatch.setenv("HK_FROM_REF", A)
    monkeypatch.setenv("HK_TO_REF", C)
    monkeypatch.setattr(
        scan, "scan_with_betterleaks", lambda opts: scanned.append(opts) or 0
    )
    assert scan.main([hook_args]) == 0
    assert scanned == [[f"{A}..{C}"]]


@pytest.mark.parametrize(("stdin", "expected"), [(b"", 0), (b" ", 2), (b"\n", 2)])
def test_real_push_accepts_only_zero_bytes_as_no_updates(monkeypatch, stdin, expected):
    class HookInput:
        buffer = io.BytesIO(stdin)

    monkeypatch.setattr(scan.sys, "stdin", HookInput())
    assert scan.main(["origin url"]) == expected


def test_main_preserves_a_spaced_direct_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class HookInput:
        buffer = io.BytesIO(line(A, Z40))

    destination = "/tmp/direct push repository.git"
    received: list[tuple[bytes, str]] = []

    def push_log_opts(hook_stdin: bytes, remote: str) -> None:
        received.append((hook_stdin, remote))
        return None

    monkeypatch.setattr(scan.sys, "stdin", HookInput())
    monkeypatch.setattr(scan, "push_log_opts", push_log_opts)
    assert scan.main([f"{destination} {destination}"]) == 0
    assert received == [(line(A, Z40), destination)]


PASSWORD = "not" + "-a-real-one"
URL = "https://user:" + PASSWORD + "@example.invalid/r.git"


def test_ls_remote_error_never_echoes_url_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Failed:
        returncode = 128
        stdout = b""
        stderr = f"fatal: unable to access '{URL}/'".encode()

    monkeypatch.undo()  # drop the fake server_oids so the real one runs
    monkeypatch.setattr(scan.subprocess, "run", lambda *a, **k: Failed())
    with pytest.raises(ValueError) as err:
        scan.server_oids(URL)
    assert PASSWORD not in str(err.value)
    assert str(err.value) == "git ls-remote of the push target failed (exit 128)"


def test_hook_lookup_failure_omits_child_diagnostic_and_destination(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class HookInput:
        buffer = io.BytesIO(line(A, Z40))

    class Failed:
        returncode = 128
        stdout = b""
        stderr = f"transport rejected {URL}?token={PASSWORD}".encode()

    monkeypatch.undo()
    monkeypatch.setattr(scan.sys, "stdin", HookInput())
    monkeypatch.setattr(scan.subprocess, "run", lambda *args, **kwargs: Failed())
    destination = f"{URL}?token={PASSWORD}"
    assert scan.main([f"origin {destination}"]) == 2
    diagnostic = capsys.readouterr().err
    assert (
        diagnostic
        == "push-leak-scan: git ls-remote of the push target failed (exit 128)\n"
    )
    assert PASSWORD not in diagnostic
    assert "?token=" not in diagnostic
