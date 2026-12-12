"""guest-mcp-auth: a project guest's OAuth MCP servers each hold a completed login (owner ruling 2026-12-06)."""

from __future__ import annotations

import ast
import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

from tasks_py_loader import load_module
from test_container_up_preflight import REPO_ROOT

DOCTOR = runpy.run_path(str(REPO_ROOT / "tasks/doctor/guest-mcp-auth"))
judge = DOCTOR["judge"]
owner_step = DOCTOR["owner_step"]
CODERABBIT = "plugin:coderabbit:coderabbit"
GRAPHIFY = "plugin:graphify:graphify"
# Build the fake token from pieces so secret scanners see no literal.
FAKE_TOKEN = "not" + "-a-real-token"


def _report(*needs: str) -> str:
    """A probe report as the guest prints it: one JSON object."""
    return json.dumps({"state": "ok", "needs": list(needs)})


def test_ok_report_has_no_problems() -> None:
    assert judge(_report(), "ray-manaloto/shipkit") == []


def test_each_server_needing_login_gets_its_own_owner_step() -> None:
    problems = judge(_report(CODERABBIT, GRAPHIFY), "ray-manaloto/shipkit")
    assert len(problems) == 2
    assert f'claude mcp login "{CODERABBIT}" --no-browser' in problems[0]
    assert "--project ray-manaloto/shipkit" in problems[0]
    # The native binary with the long-lived token variables removed, like container:rc.
    assert "env -u CLAUDE_CODE_OAUTH_TOKEN" in problems[1]


def test_owner_step_uses_the_registered_project_not_a_guessed_owner() -> None:
    # The project comes from the guest's registration (`<name>/repo`), never rebuilt from the guest name.
    usable = DOCTOR["usable_project"]
    assert usable("proj-shipkit", "ray-manaloto/ShipKit") == "ray-manaloto/shipkit"
    problems = judge(_report(CODERABBIT), "ray-manaloto/shipkit")
    assert "--project ray-manaloto/shipkit" in problems[0]


def test_registration_container_shell_would_refuse_gets_the_mcp_fallback() -> None:
    # Only a project container:shell accepts AND whose guest is this one is printed; anything else
    # (another owner, a repo naming another guest, dotfiles-v2, odd characters) falls back to /mcp.
    usable = DOCTOR["usable_project"]
    for guest, project in (
        ("proj-shipkit", "other-owner/shipkit"),
        ("proj-foo", "ray-manaloto/bar"),
        ("proj-foo-bar", "ray-manaloto/foo_bar"),
        ("proj-dotfiles-v2", "ray-manaloto/dotfiles-v2"),
        ("proj-x", None),
    ):
        assert usable(guest, project) is None, (guest, project)
    step = owner_step(CODERABBIT, "other-owner/shipkit")
    assert "--project" not in step and "/mcp" in step


def test_unusable_registered_project_never_reaches_the_shell_line() -> None:
    for project in (None, "x;rm -rf /", "a/b/c", "$(id)/x"):
        step = owner_step(CODERABBIT, project)
        assert "--project" not in step, project
        assert "rm -rf" not in step and "$(id)" not in step
        assert "/mcp" in step


def test_inventory_maps_each_guest_to_its_registered_project() -> None:
    parse = DOCTOR["parse_inventory"]
    text = "proj-shipkit\tray-manaloto/shipkit\nproj-odd\tother/odd\nproj-bare\nnot-a-guest\tx/y\n"
    assert parse(text) == {
        "proj-shipkit": "ray-manaloto/shipkit",
        "proj-odd": "other/odd",
        "proj-bare": None,
    }


def test_inventory_script_reads_each_registration_repo_file(tmp_path) -> None:
    state = tmp_path / ".local/state/agent-secrets"
    for name, repo in (
        ("proj-shipkit", "ray-manaloto/shipkit\n"),
        ("proj-odd", "other/odd\n"),
    ):
        (state / name).mkdir(parents=True)
        (state / name / "repo").write_text(repo)
    (state / "proj-unregistered").mkdir()
    out = subprocess.run(
        ["sh", "-c", DOCTOR["INVENTORY"]],
        env={"HOME": str(tmp_path), "PATH": os.defpath},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert DOCTOR["parse_inventory"](out) == {
        "proj-odd": "other/odd",
        "proj-shipkit": "ray-manaloto/shipkit",
    }


def test_silent_or_unreadable_probe_fails_closed() -> None:
    assert judge("", "ray-manaloto/x")
    assert judge(json.dumps({"state": "unreadable"}), "ray-manaloto/x")


def test_odd_server_name_is_not_placed_in_a_shell_line() -> None:
    step = owner_step("x; rm -rf /", "ray-manaloto/x")
    assert "rm -rf" not in step
    assert "/mcp" in step


def test_odd_server_name_is_never_echoed_in_the_verdict() -> None:
    # A name read from guest files (shell metacharacters, terminal escapes) is reported by a fixed line only.
    hostile = "x$(touch /tmp/pwn)\x1b[2J"
    problems = judge(_report(hostile), "ray-manaloto/x")
    assert len(problems) == 1
    assert "touch" not in problems[0]
    assert "\x1b" not in problems[0]
    assert "/mcp" in problems[0]


def test_mcp_policy_verifies_expected_guest_servers(monkeypatch, tmp_path) -> None:
    doc_mod = load_module("doctor_checks")
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    shutil.copytree(
        REPO_ROOT / "unix/home/.config/mise/assets",
        tmp_path / "unix/home/.config/mise/assets",
    )
    opencode = tmp_path / "unix/home/.config/opencode"
    opencode.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "unix/home/.config/opencode/opencode.json", opencode)
    target = tmp_path / "tasks/doctor/guest-mcp-auth"
    target.parent.mkdir(parents=True)

    target.write_text(
        'EXPECTED = ("plugin:coderabbit:coderabbit",)\n', encoding="utf-8"
    )
    errors, _ = doc_mod.check_mcp_policy(tmp_path)
    assert not [e for e in errors if "guest-mcp-auth" in e], errors

    target.write_text('EXPECTED = ("plugin:bogus:bogus",)\n', encoding="utf-8")
    errors, _ = doc_mod.check_mcp_policy(tmp_path)
    assert any("plugin:bogus:bogus" in e for e in errors), errors


def _probe(tmp_path, creds: dict | None, cache: dict | None) -> str:
    root = tmp_path / ".claude"
    root.mkdir()
    if creds is not None:
        (root / ".credentials.json").write_text(json.dumps(creds))
    if cache is not None:
        (root / "mcp-needs-auth-cache.json").write_text(json.dumps(cache))
    env = {"HOME": str(tmp_path), "CLAUDE_CONFIG_DIR": str(root), "PATH": os.defpath}
    return subprocess.run(
        [sys.executable, "-I", "-c", DOCTOR["probe_source"]()],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_probe_red_stub_login_and_flagged_cache_need_login(tmp_path) -> None:
    stub = {"serverName": GRAPHIFY, "accessToken": "", "discoveryState": {}}
    out = _probe(
        tmp_path,
        {"mcpOAuth": {f"{GRAPHIFY}|abc": stub}},
        {CODERABBIT: {"timestamp": 1}},
    )
    assert json.loads(out) == {"state": "ok", "needs": [CODERABBIT, GRAPHIFY]}


def test_probe_green_when_every_flagged_server_holds_a_token(tmp_path) -> None:
    done = {"serverName": GRAPHIFY, "accessToken": FAKE_TOKEN}
    other = {"serverName": CODERABBIT, "accessToken": FAKE_TOKEN}
    out = _probe(
        tmp_path,
        {"mcpOAuth": {f"{GRAPHIFY}|a": done, f"{CODERABBIT}|b": other}},
        {CODERABBIT: {"timestamp": 1}},
    )
    assert json.loads(out) == {"state": "ok", "needs": []}
    assert FAKE_TOKEN not in out


def test_probe_with_no_files_at_all_still_demands_the_expected_servers(
    tmp_path,
) -> None:
    out = _probe(tmp_path, None, None)
    assert json.loads(out) == {"state": "ok", "needs": [CODERABBIT, GRAPHIFY]}


def test_probe_bare_signed_name_does_not_clear_its_plugin_form(tmp_path) -> None:
    both = {
        f"{n}|h": {"serverName": n, "accessToken": FAKE_TOKEN}
        for n in ("coderabbit", "graphify")
    }
    out = _probe(tmp_path, {"mcpOAuth": both}, None)
    assert json.loads(out) == {"state": "ok", "needs": [CODERABBIT, GRAPHIFY]}


def test_probe_same_tail_under_another_plugin_does_not_hide_the_expected_server(
    tmp_path,
) -> None:
    other = {
        "plugin:x:graphify|h": {
            "serverName": "plugin:x:graphify",
            "accessToken": FAKE_TOKEN,
        }
    }
    out = _probe(tmp_path, {"mcpOAuth": other}, None)
    assert GRAPHIFY in json.loads(out)["needs"]


def test_probe_non_object_credentials_are_unreadable(tmp_path) -> None:
    root = tmp_path / ".claude"
    root.mkdir()
    (root / ".credentials.json").write_text("[]")
    env = {"HOME": str(tmp_path), "CLAUDE_CONFIG_DIR": str(root), "PATH": os.defpath}
    out = subprocess.run(
        [sys.executable, "-I", "-c", DOCTOR["probe_source"]()],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert json.loads(out) == {"state": "unreadable"}


def test_probe_adds_a_flagged_server_that_is_not_expected(tmp_path) -> None:
    extra = "plugin:repowise:repowise"
    out = _probe(tmp_path, None, {extra: {}})
    assert extra in json.loads(out)["needs"]


def test_probe_unreadable_credentials_say_so(tmp_path) -> None:
    root = tmp_path / ".claude"
    root.mkdir()
    (root / ".credentials.json").write_text("{not json")
    env = {"HOME": str(tmp_path), "CLAUDE_CONFIG_DIR": str(root), "PATH": os.defpath}
    out = subprocess.run(
        [sys.executable, "-I", "-c", DOCTOR["probe_source"]()],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert json.loads(out) == {"state": "unreadable"}


def test_empty_guest_value_is_an_error_not_every_guest(monkeypatch, capsys) -> None:
    # `--guest ''` must fail clearly (exit 2) before any ssh, never fall through to checking every guest.
    def no_ssh(*_args, **_kwargs):
        raise AssertionError("ssh must not run")

    monkeypatch.setitem(DOCTOR, "output", no_ssh)
    for argv in (["--guest", ""], ["--guest", "  "], ["--guest"]):
        assert DOCTOR["main"](argv) == 2, argv
        assert "--guest needs a value" in capsys.readouterr().out


def test_probe_workers_are_capped_at_four_and_at_least_one() -> None:
    workers = DOCTOR["worker_count"]
    assert [workers(n) for n in (0, 1, 3, 4, 10)] == [1, 1, 3, 4, 4]


def test_probe_counts_only_a_nonblank_string_token_as_signed_in(tmp_path) -> None:
    # A boolean, object, number or whitespace accessToken is malformed: the server still needs login.
    for index, bad in enumerate((True, {"v": 1}, 7, "   ", "")):
        case = tmp_path / str(index)
        case.mkdir()
        entry = {"serverName": GRAPHIFY, "accessToken": bad}
        other = {"serverName": CODERABBIT, "accessToken": FAKE_TOKEN}
        out = _probe(case, {"mcpOAuth": {"g|a": entry, "c|b": other}}, None)
        assert json.loads(out) == {"state": "ok", "needs": [GRAPHIFY]}, bad


def test_a_newline_in_a_server_name_cannot_forge_a_second_record(tmp_path) -> None:
    # The probe result is one JSON object; a decoded name is validated whole, so an embedded
    # newline yields one odd-name problem, never a separate `needs` entry for another server.
    forged = f"x\nneeds={CODERABBIT}"
    out = _probe(tmp_path, None, {forged: {}})
    needs = json.loads(out)["needs"]
    assert forged in needs
    problems = judge(out, "ray-manaloto/x")
    odd = [p for p in problems if "unexpected name" in p]
    assert len(odd) == 1
    assert not any(p.startswith("x") for p in problems)


def test_malformed_report_shapes_fail_closed() -> None:
    for report in (
        "[]",
        '{"state": "ok"}',
        '{"state": "ok", "needs": "x"}',
        "state=ok\n",
        "{",
    ):
        assert judge(report, "ray-manaloto/x"), report
    problems = judge(json.dumps({"state": "ok", "needs": [7]}), "ray-manaloto/x")
    assert problems and "unexpected name" in problems[0]


def test_deeply_nested_report_fails_closed_instead_of_crashing() -> None:
    # A guest can print anything: nesting deep enough to exhaust the JSON decoder's recursion
    # is one guest's fail-closed verdict, never a crash that loses every other guest's result.
    hostile = "[" * 100_000 + "]" * 100_000
    problems = judge(hostile, "ray-manaloto/x")
    assert problems and "fail closed" in problems[0]


def test_invalid_utf8_from_a_guest_is_decoded_not_raised() -> None:
    # Guest bytes are untrusted: a stray 0xff must not raise UnicodeDecodeError out of the worker
    # pool (losing every guest's verdict); it decodes with replacement and then fails closed.
    text = DOCTOR["output"](["printf", "\\377needs"])
    assert isinstance(text, str)
    assert judge(text, "ray-manaloto/x")


# altitude-ok: verifies the task executable itself parses and runs under Python < 3.14
def test_script_parses_and_runs_under_python_pre_314() -> None:
    script = REPO_ROOT / "tasks/doctor/guest-mcp-auth"
    ast.parse(script.read_text(encoding="utf-8"), str(script), feature_version=(3, 9))
    py39 = Path("/usr/bin/python3")
    if py39.is_file():
        proc = subprocess.run(
            [str(py39), "-I", "-B", str(script), "--guest", ""],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2, proc.stderr
        assert "--guest needs a value" in proc.stdout


def test_owner_step_includes_non_default_host_and_omits_pc() -> None:
    step_pc = owner_step(CODERABBIT, "ray-manaloto/shipkit", host="pc")
    assert "--host" not in step_pc
    assert "--project ray-manaloto/shipkit" in step_pc

    step_alt = owner_step(CODERABBIT, "ray-manaloto/shipkit", host="alternate")
    assert "--host alternate --project ray-manaloto/shipkit" in step_alt

    problems = judge(_report(CODERABBIT), "ray-manaloto/shipkit", host="alternate")
    assert len(problems) == 1
    assert "--host alternate --project ray-manaloto/shipkit" in problems[0]

    for bad_host in ("", "pc; rm -rf /", "-oProxyCommand=x", "host name"):
        bad = owner_step(CODERABBIT, "ray-manaloto/shipkit", host=bad_host)
        assert "--project" not in bad and "/mcp" in bad
        assert "rm -rf" not in bad and "ProxyCommand" not in bad


def test_invalid_or_empty_host_is_an_error_before_ssh(monkeypatch, capsys) -> None:
    def no_ssh(*_args, **_kwargs):
        raise AssertionError("ssh must not run")

    monkeypatch.setitem(DOCTOR["main"].__globals__, "output", no_ssh)
    for argv in (
        ["--host", ""],
        ["--host", "  "],
        ["--host"],
        ["--host=-oProxyCommand=id"],
        ["--host", "a;b"],
    ):
        assert DOCTOR["main"](argv) == 2, argv
        assert "--host" in capsys.readouterr().out


def test_main_passes_selected_host_to_inventory_probe_and_owner_step(
    monkeypatch, capsys
) -> None:
    seen: list[list[str]] = []

    def fake_output(command: list[str], timeout: int = 30) -> str:
        _ = timeout
        seen.append(command)
        if len(seen) == 1:
            return "proj-shipkit\tray-manaloto/shipkit\n"
        return _report(CODERABBIT)

    monkeypatch.setitem(DOCTOR["main"].__globals__, "output", fake_output)
    rc = DOCTOR["main"](["--host", "alternate", "--guest", "proj-shipkit"])
    assert rc == 1
    assert len(seen) == 2
    for cmd in seen:
        assert cmd[cmd.index("--") + 1] == "alternate", cmd
    assert "--host alternate --project ray-manaloto/shipkit" in capsys.readouterr().out


def test_output_closes_stdin_and_ssh_passes_n(monkeypatch) -> None:
    recorded_kwargs: list[dict] = []

    def fake_run(command, **kwargs):
        recorded_kwargs.append({"command": command, **kwargs})
        return subprocess.CompletedProcess(
            command, 0, stdout="proj-shipkit\tray-manaloto/shipkit\n", stderr=""
        )

    monkeypatch.setattr(DOCTOR["subprocess"], "run", fake_run)
    DOCTOR["output"](["echo", "ok"])
    assert recorded_kwargs[-1]["stdin"] is subprocess.DEVNULL

    monkeypatch.setattr(
        DOCTOR["subprocess"],
        "run",
        lambda command, **kwargs: (
            recorded_kwargs.append({"command": command, **kwargs})
            or subprocess.CompletedProcess(
                command,
                0,
                stdout=(
                    "proj-shipkit\tray-manaloto/shipkit\n"
                    if any("head -n 1" in a for a in command)
                    else json.dumps({"state": "ok", "needs": []})
                ),
                stderr="",
            )
        ),
    )
    rc = DOCTOR["main"](["--host", "alternate", "--guest", "proj-shipkit"])
    assert rc == 0
    for call in recorded_kwargs[1:]:
        assert call["stdin"] is subprocess.DEVNULL
        assert call["command"][0] == "ssh" and "-n" in call["command"]
