"""Recovery decisions with no live Herdr, client or Docker process."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

HOME_SRC = Path(__file__).parents[1] / "unix/home"
GUEST_MISE = ["/usr/local/bin/mise", "exec", "--no-deps", "--"]


@pytest.fixture
def resume():
    script = HOME_SRC / ".gemini/config/hooks/herdr-resume.py"
    spec = importlib.util.spec_from_file_location("herdr_resume", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("tool", "args", "kept"),
    [
        (
            "claude",
            ["--name", "one two", "--permission-mode=plan", "hello"],
            ["--name", "one two", "--permission-mode", "plan"],
        ),
        (
            "codex",
            [
                "--no-daemon",
                "-m",
                "m",
                "-c",
                'model_reasoning_effort="high"',
                "prompt",
            ],
            ["--no-daemon"],
        ),
        (
            "codex",
            ["resume", "--model", "m", "--last", "-a", "never"],
            ["--no-daemon", "-a", "never"],
        ),
        ("codex", ["resume", "--last", "-m", "m"], ["--no-daemon"]),
        ("codex", ["prompt", "-s", "read-only"], ["--no-daemon", "-s", "read-only"]),
        (
            "claude",
            ["--resume", "--permission-mode", "plan"],
            ["--permission-mode", "plan"],
        ),
        ("claude", ["--resume=prior", "--model=m"], ["--model", "m"]),
        ("claude", ["-r", "--name", "one"], ["--name", "one"]),
        ("claude", ["--remote-control"], ["--remote-control"]),
        (
            "claude",
            ["--remote-control", "--model", "opus", "hello"],
            ["--remote-control", "--model", "opus"],
        ),
        (
            "claude",
            ["--remote-control", "project one", "hello"],
            ["--remote-control", "project one"],
        ),
        ("claude", ["--remote-control=project"], ["--remote-control=project"]),
        ("agy", ["--mode", "plan", "-i", "hello"], ["--mode", "plan"]),
        ("opencode", ["--standalone", "-s", "previous"], ["--standalone"]),
        # "--" ends the options: what follows is the opening prompt, however it looks
        ("claude", ["--add-dir", "d", "--", "--settings x"], ["--add-dir", "d"]),
        # claude's --add-dir takes a list
        ("claude", ["--add-dir", "a", "b", "--", "task"], ["--add-dir", "a", "b"]),
        (
            "claude",
            ["--add-dir", "a", "b", "--model", "m"],
            ["--add-dir", "a", "b", "--model", "m"],
        ),
        ("claude", ["--add-dir=a", "task"], ["--add-dir", "a"]),
        ("codex", ["--add-dir", "a", "task"], ["--no-daemon", "--add-dir", "a"]),
        (
            "codex",
            ["-s", "read-only", "--", "--enable"],
            ["--no-daemon", "-s", "read-only"],
        ),
        ("agy", ["--mode", "plan", "--", "--sandbox"], ["--mode", "plan"]),
        ("opencode", ["--standalone", "--", "--model"], ["--standalone"]),
    ],
)
def test_keep_launch_choices_without_replaying_prompt_or_config(
    resume, tool, args, kept
):
    assert list(resume.options(tool, args)) == kept


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("codex", ["--enable", "feature", "-s", "read-only"]),
        ("codex", ["--model", "m", "-c", "sandbox_mode=read-only"]),
        ("codex", ["prompt", "--unrecognized", "--profile", "restricted"]),
        ("codex", ["resume", "--last", "--read-only"]),
        ("agy", ["--sandbox", "--mode", "plan"]),
        ("opencode", ["--agent", "plan", "--model", "m"]),
        ("claude", ["--resume", "--disallowedTools", "Write"]),
        ("claude", ["--resume=prior", "--settings=restricted"]),
        ("claude", ["--name", "--settings", "restricted"]),
        # agy takes "--" as the value of these, and reads the options after it
        ("agy", ["-i", "--", "--sandbox"]),
        ("agy", ["--conversation", "--", "--mode", "plan"]),
    ],
)
def test_unrepresentable_launch_is_rejected_in_full(resume, tool, args):
    with pytest.raises(ValueError):
        list(resume.options(tool, args))


@pytest.mark.parametrize(
    ("settings", "kept"),
    [
        ('# opt in\n\nmodel = "old"\nmodel_reasoning_effort = "medium"\n', []),
        ('sandbox_mode = "read-only"\n', ["-p", "custom"]),
        ('model = "old"\nsandbox_mode = "read-only"\n', None),
        ('sandbox_mode = "read-only"\n"model" = "old"\n', None),
        (r'"mo\u0064el" = "old"' + '\nsandbox_mode = "read-only"\n', None),
        (r'"model_reasoning_\u0065ffort" = "high"', None),
        (None, None),
    ],
    ids=[
        "choices",
        "restriction",
        "mixed",
        "quoted-key",
        "escaped-model",
        "escaped-effort",
        "missing",
    ],
)
def test_profile_never_replays_an_old_model_or_loses_a_restriction(
    resume, monkeypatch, tmp_path, settings, kept
):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    if settings is not None:
        (tmp_path / "custom.config.toml").write_text(settings)
    args = ["-p", "custom", "-s", "read-only"]
    if kept is None:
        with pytest.raises((OSError, ValueError)):
            list(resume.options("codex", args))
    else:
        want = ["--no-daemon", *kept, "-s", "read-only"]
        assert list(resume.options("codex", args)) == want


@pytest.fixture
def terminal(resume, monkeypatch):
    monkeypatch.setenv("HC_TERMINAL_ID", "t1")
    monkeypatch.delenv("CODEX_HOOK_PROBE", raising=False)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    current = {"pid": 321, "argv": ["claude"]}
    row = dict(current, keep=True, cwd="/launch", resume={"token": None})
    resume.registry = Mock(return_value={"t1": row})
    resume.os = SimpleNamespace(environ=resume.os.environ, getppid=lambda: 321)
    resume.report = Mock()
    resume.capture = Mock(
        side_effect=lambda *args: (
            "1 pts/3 claude" if args[0] == "ps" else json.dumps(current)
        )
    )
    return current


def test_probe_never_consults_live_terminal(resume, terminal, monkeypatch):
    monkeypatch.setenv("CODEX_HOOK_PROBE", "1")
    resume.hook("claude", {"session_id": "hook-probe"})
    resume.registry.assert_not_called()
    resume.report.assert_not_called()


def test_same_tool_descendant_cannot_report_as_its_ancestor(resume, terminal):
    resume.os.getppid = lambda: 234
    resume.capture.side_effect = [json.dumps(terminal), "321 pts/3 claude"]
    with pytest.raises(ValueError, match="owning terminal"):
        resume.hook("claude", {"session_id": "child-id"})
    resume.report.assert_not_called()


@pytest.mark.parametrize("guest", [False, True])
def test_child_with_its_own_foreground_group_cannot_replace_root(
    resume, terminal, guest
):
    if guest:
        terminal["argv"][:0] = GUEST_MISE
    terminal["foreground"] = {"pid": 234, "argv": ["claude", "--name", "child"]}
    resume.os.getppid = lambda: 234
    resume.hook("claude", {"session_id": "child-id"})
    resume.report.assert_not_called()


@pytest.mark.parametrize("nested", [False, True])
def test_foreground_agent_under_a_shell_must_be_the_outer_client(
    resume, terminal, nested
):
    terminal["argv"][:] = ["zsh"]
    terminal["foreground"] = {"pid": 234, "argv": ["claude"]}
    resume.os.getppid = lambda: 234
    middle = "claude" if nested else "sh"
    resume.capture.side_effect = [
        json.dumps(terminal),
        "222 pts/3 claude",
        f"321 pts/3 {middle}",
        "1 pts/3 zsh",
    ]
    if nested:
        with pytest.raises(ValueError, match="owning terminal"):
            resume.hook("claude", {"session_id": "child-id"})
        resume.report.assert_not_called()
    else:
        resume.hook("claude", {"session_id": "root-id"})
        resume.report.assert_called_once()


@pytest.mark.parametrize("rewritten", [False, True])
@pytest.mark.parametrize("guest", [False, True])
def test_unknown_restriction_never_writes_a_partial_command(
    resume, terminal, rewritten, guest
):
    if guest:
        terminal["argv"][:0] = GUEST_MISE
    terminal["argv"].extend(["--name", "one", "--settings", "restricted"])
    if rewritten:
        terminal["foreground"] = {"pid": 321, "argv": ["claude"]}
    with pytest.raises(ValueError):
        resume.hook("claude", {"session_id": "root-id"})
    resume.report.assert_not_called()


@pytest.mark.parametrize("guest", [False, True])
def test_launch_permissions_survive_foreground_argv_rewrite(resume, terminal, guest):
    if guest:
        terminal["argv"][:0] = GUEST_MISE
    terminal["argv"].extend(["--permission-mode", "plan"])
    terminal["foreground"] = {"pid": 321, "argv": ["claude"]}
    resume.hook("claude", {"session_id": "root-id"})
    assert resume.report.call_args.args[2][2:4] == ["--permission-mode", "plan"]


@pytest.mark.parametrize("rearmed", [True, False], ids=["recovered", "shell"])
@pytest.mark.parametrize(
    ("tool", "flags"),
    [
        ("claude", ["--permission-mode", "plan"]),
        ("codex", ["--no-daemon", "-s", "read-only", "-a", "untrusted"]),
        ("agy", ["--mode", "plan"]),
        ("opencode", ["--standalone"]),
    ],
)
def test_session_change_keeps_options_recorded_before_title_rewrite(
    resume, terminal, tool, flags, rearmed
):
    # Herdr records the shell on recovery and when a shell starts the client.
    terminal["argv"][:] = ["zsh"]
    pid = 321 if rearmed else 234
    terminal["foreground"] = {"pid": pid, "argv": [tool]}
    if not rearmed:
        resume.os.getppid = lambda: pid
        resume.capture.side_effect = [
            json.dumps(terminal),
            f"321 pts/3 {tool}",
            "1 pts/3 zsh",
        ]
    saved = ["exec", tool, *flags, resume.RESUME[tool], "first-id"]
    record = {"owner": {"pid": pid, "start": 42}, "argv": [resume.BIN, *saved]}
    resume.registry.return_value["t1"]["resume"].update(
        rearmed=rearmed, words={str(pid): {"record": record}}
    )
    resume.hook(tool, {"session_id": "second-id"})
    assert resume.report.call_args.args[2] == [*saved[:-1], "second-id"]


@pytest.mark.parametrize(
    "problem", ["pending", "other-pid", "gone", "other-tool", "attach", "incomplete"]
)
def test_restored_client_needs_its_own_live_record(resume, terminal, problem):
    terminal["argv"][:] = ["zsh"]
    terminal["foreground"] = {"pid": 321, "argv": ["claude"]}
    record = {
        "owner": {"pid": 234 if problem == "other-pid" else 321, "start": 42},
        "argv": ["herdr-resume", "exec", "claude", "--resume", "first-id"],
        "gone_since": 42 if problem == "gone" else None,
    }
    if problem == "other-tool":
        record["argv"] = ["herdr-resume", "exec", "codex", "resume", "first-id"]
    elif problem == "attach":
        record["argv"] = ["herdr-resume", "attach", "a" * 64, "t2", "claude"]
    elif problem == "incomplete":
        record["argv"] = ["herdr-resume", "exec", "claude", "--resume"]
    words = {} if problem == "pending" else {"321": {"record": record}}
    resume.registry.return_value["t1"]["resume"].update(rearmed=True, words=words)
    resume.hook("claude", {"session_id": "second-id"})
    resume.report.assert_not_called()


@pytest.mark.parametrize("project", [None, "/project"])
def test_hook_keeps_launch_directory_after_cd(resume, terminal, monkeypatch, project):
    if project:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", project)
    resume.hook("claude", {"session_id": "root-id", "cwd": "/later"})
    assert resume.report.call_args.args[-1] == (project or "/launch")


def test_opencode_missing_state_requests_retry(resume, monkeypatch, tmp_path):
    monkeypatch.setenv("HC_TERMINAL_ID", "t1")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    result = subprocess.run(
        [sys.executable, "-I", "-B", resume.__file__, "opencode"],
        input='{"session_id":"root-id"}',
        text=True,
        capture_output=True,
        timeout=5,
    )
    assert result.returncode != 0
    assert "Herdr" in result.stderr and "root-id" not in result.stderr


def test_opencode_serializes_switches_and_retries_failures(tmp_path, monkeypatch):
    monkeypatch.setenv("HC_TERMINAL_ID", "t1")
    plugin = HOME_SRC / ".config/opencode/plugins/herdr-resume/tui.js"
    js = """
    import assert from 'node:assert/strict';
    import child from 'node:child_process';
    import timers from 'node:timers';
    import { syncBuiltinESMExports } from 'node:module';
    let tick, selected = 'first';
    const writes = [], done = [];
    timers.setInterval = callback => { tick = callback; };
    child.execFile = (file, args, opts, cb) => {
      done.push(cb);
      return {stdin: {on() { return this; }, end(body) {
        writes.push(JSON.parse(body).session_id);
      }}};
    };
    syncBuiltinESMExports();
    const plugin = (await import(process.argv[1])).default;
    plugin.setup({ui: {router: {current: () => ({type:'session',sessionID:selected})}},
                  data: {session: {get: id => ({id})}}});
    tick(); selected = 'second'; tick();
    assert.deepEqual(writes, ['first']);
    done[0](null); tick();
    assert.deepEqual(writes, ['first','second']);
    done[1](new Error('missing state')); tick();
    done[2](null); tick();
    assert.deepEqual(writes, ['first','second','second']);
    """
    subprocess.run(
        ["node", "--input-type=module", "-e", js, plugin.as_uri()],
        cwd=tmp_path,
        timeout=10,
        check=True,
    )


def test_supervised_opencode_reuses_paid_launcher(resume):
    server = "http://127.0.0.1:49375"
    flags = list(resume.options("opencode", ["--server", server, "--session", "old"]))
    assert flags == ["--server", server]
    assert list(resume.options("opencode", ["--server=" + server])) == flags
    assert resume.launch(["opencode", *flags, "--session", "ses_saved"]) == [
        "mise",
        "run",
        "--global",
        "--raw",
        "--quiet",
        "opencode:paid",
        "--session",
        "ses_saved",
    ]
    with pytest.raises(ValueError):
        list(resume.options("opencode", ["--server", server + "?private=value"]))


def test_child_events_and_unrelated_pty_cannot_replace_parent(resume, terminal):
    resume.os.getppid = lambda: 123
    resume.capture.side_effect = [json.dumps(terminal), "1 pts/1 sh"]
    resume.hook("claude", {"session_id": "child-id", "agent_id": "child"})
    resume.hook("agy", {"conversationId": "child-id", "invocationNum": 1})
    resume.registry.assert_not_called()
    with pytest.raises(ValueError, match="owning terminal"):
        resume.hook("claude", {"session_id": "parent-id"})
    resume.report.assert_not_called()


@pytest.mark.parametrize("capable", [True, False])
def test_reconnect_to_same_tab_across_docker_and_core_startup(
    resume, monkeypatch, capable
):
    # The viewer can be killed while inspect still says running. Exit 5 means
    # the guest core is not ready. A deliberate detach must end the wrapper.
    cid = "a" * 64
    state = [cid, "true", "true", "true", "true", "false", "true", "true", "true"]
    run = Mock(
        side_effect=[SimpleNamespace(stdout=s.encode(), returncode=0) for s in state]
    )
    viewer = Mock(side_effect=[0, 137, 5, 0])
    monkeypatch.setattr(resume.sp, "run", run)
    monkeypatch.setattr(resume.sp, "call", viewer)
    resume.time = SimpleNamespace(monotonic=lambda: 0, sleep=Mock())
    resume.rearm = Mock()
    monkeypatch.setenv("OSC7577_TOKEN", "test" + "-only")

    def capture(*cmd, timeout):
        if "can-activate" in cmd:
            assert cmd[-2:] == ("can-activate", "/build")
            if not capable:
                raise subprocess.CalledProcessError(1, cmd)
            return "ready"
        return json.dumps({"address": "t1"})

    resume.capture = Mock(side_effect=capture)
    assert (
        resume.guest(
            "proj-example", "/build", "codex", "--no-daemon", "--sandbox", "read-only"
        )
        == 0
    )
    start = resume.capture.call_args.args
    assert start[start.index("--cwd") :] == (
        "--cwd",
        "/build",
        "--",
        *(GUEST_MISE if capable else []),
        "codex",
        "--no-daemon",
        "--sandbox",
        "read-only",
    )
    resume.rearm.assert_called_once_with("attach", cid, "t1", "codex")

    # Closing just the pc tab leaves the original guest running. Replaying the
    # stored command must never run the agent again, even after a retry.
    _, *target = resume.rearm.call_args.args
    assert resume.attach(*target) == 0
    probe, run = resume.capture.call_args_list
    assert "can-activate" in probe.args and run.args == start
    assert viewer.call_count == 4
    for call in viewer.call_args_list:
        assert cid in call.args[0]
        assert call.args[0][-3:] == ["hc", "attach", "t1"]


def test_inspect_timeout_during_slow_stop_keeps_the_same_viewer_target(
    resume, monkeypatch
):
    up = SimpleNamespace(stdout=b"true", returncode=0)
    inspect = Mock(
        side_effect=[
            up,
            subprocess.TimeoutExpired("docker", 5),
            SimpleNamespace(returncode=1, stderr=b"daemon unavailable", stdout=b""),
            SimpleNamespace(stdout=b"false", returncode=0),
            up,
            up,
            up,
            up,
        ]
    )
    viewer = Mock(side_effect=[137, 1, 125, 0])
    monkeypatch.setattr(resume.sp, "run", inspect)
    monkeypatch.setattr(resume.sp, "call", viewer)
    resume.time = SimpleNamespace(monotonic=lambda: 0, sleep=Mock())
    resume.rearm = Mock()
    cid = "b" * 64
    assert resume.attach(cid, "t7", "codex") == 0
    assert viewer.call_count == 4
    assert all(
        c.args[0] == resume.docker(cid, "hc", "attach", "t7", tty=True)
        for c in viewer.call_args_list
    )
    assert all(cid in c.args[0] for c in inspect.call_args_list)


def test_guest_recovers_lost_launch_reply_without_starting_twice(resume, monkeypatch):
    cid = "c" * 64
    timeout = subprocess.TimeoutExpired("docker", 5)
    down = SimpleNamespace(returncode=1, stderr=b"unavailable")
    up = SimpleNamespace(returncode=0, stdout=b"true")
    inspect = Mock(
        side_effect=[
            timeout,
            down,
            SimpleNamespace(returncode=0, stdout=cid.encode()),
            up,
            up,
            up,
        ]
    )
    monkeypatch.setattr(resume.sp, "run", inspect)
    monkeypatch.setenv("OSC7577_TOKEN", "test" + "-only")
    resume.time = SimpleNamespace(monotonic=lambda: 0, sleep=Mock())
    resume.capture = Mock(
        side_effect=[
            "ready",
            timeout,
            subprocess.CalledProcessError(5, "hc"),
            '{"address":"t2"}',
        ]
    )
    resume.attach = Mock()
    resume.guest("proj-example", "/build", "claude")
    probe, start, lookup, retry = (call.args for call in resume.capture.call_args_list)
    assert "can-activate" in probe and "run" not in probe
    assert "run" in start and cid in start
    name = start[start.index("--name") + 1]
    assert lookup == retry == tuple(resume.docker(cid, "hc", "get", name, "--json"))
    resume.attach.assert_called_once_with(cid, "t2", "claude", resume.RECOVERY_SECONDS)


def test_removed_container_stops_with_explanation(resume, monkeypatch):
    gone = SimpleNamespace(returncode=1, stderr=b"Error: No such container: original")
    monkeypatch.setattr(resume.sp, "run", Mock(return_value=gone))
    resume.rearm = Mock()
    with pytest.raises(SystemExit, match="original container was removed"):
        resume.attach("original", "t1", "codex")


def test_failed_retries_share_a_deadline_but_live_session_can_outlast_it(
    resume, monkeypatch
):
    elapsed = 0

    def advance(delay):
        nonlocal elapsed
        elapsed += delay

    def viewer(*args, **kwargs):
        if not elapsed:
            advance(3600)
            return 137
        return 5

    resume.time = SimpleNamespace(monotonic=lambda: elapsed, sleep=advance)
    resume.rearm = Mock()
    resume.running = Mock(return_value=True)
    monkeypatch.setattr(resume.sp, "call", viewer)
    with pytest.raises(SystemExit, match="timed out waiting"):
        resume.attach("original", "t1", "codex")
    assert elapsed == 3600 + resume.RECOVERY_SECONDS


@pytest.mark.parametrize(
    ("duration", "status", "recovers"),
    [
        (10, 137, True),
        (9, 137, False),
        (12, 5, False),
        (12, 8, False),
        (12, 125, False),
    ],
)
def test_only_a_stable_viewer_replenishes_the_outage_budget(
    resume, monkeypatch, duration, status, recovers
):
    clock = Mock(side_effect=[0, duration, duration, duration + 2, duration + 2])
    resume.time = SimpleNamespace(monotonic=clock, sleep=Mock())
    resume.rearm = Mock()
    resume.running = Mock(return_value=True)
    monkeypatch.setattr(resume.sp, "call", Mock(side_effect=[status, 0]))
    # Startup already consumed all but five seconds. A failed attach must
    # consume its own runtime. A stable one starts a new outage at disconnect.
    if recovers:
        assert resume.attach("original", "t1", "codex", 5) == 0
        assert resume.running.call_args.args[1] == duration + resume.RECOVERY_SECONDS
    else:
        with pytest.raises(SystemExit, match="timed out waiting"):
            resume.attach("original", "t1", "codex", 5)


@pytest.fixture
def installer(tmp_path, monkeypatch):
    binary = tmp_path / ".local/bin"
    binary.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("MISE_OFFLINE", "0")
    monkeypatch.setenv("PATH", f"{binary}:/usr/bin:/bin")
    (tmp_path / "tabs").write_text('{"terminals":[]}')
    hc = binary / "hc"
    hc.write_text(
        '#!/bin/sh\nif [ "$*" = "ls --json" ]; then cat "$HOME/tabs"; '
        'elif [ "$1" = update ]; then touch "$HOME/new"; '
        'elif [ -f "$HOME/new" ]; then echo "hc 0.1.23"; else echo "hc 0.1.19"; fi\n'
    )
    hc.chmod(0o700)
    return ["bash", HOME_SRC / ".config/mise/tasks/bootstrap/herdr-core"]


@pytest.mark.parametrize("remote", [[], [{"state": "live", "address": "pc/t7"}]])
def test_installer_defers_only_local_live_tabs(installer, tmp_path, remote):
    tabs = tmp_path / "tabs"
    local = {"address": "t8", "state": "live", "name": "private-tab"}
    tabs.write_text(json.dumps({"terminals": [local, *remote]}))
    result = subprocess.run(installer, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0
    assert "local live terminals (1)" in result.stdout
    assert "private-tab" not in result.stdout + result.stderr
    assert not (tmp_path / "new").exists()
    assert not (tmp_path / "herdr-resume-installed").exists()
    tabs.write_text(json.dumps({"terminals": remote, "hidden_finished": 1}))
    subprocess.run(installer, check=True, timeout=5)
    assert (tmp_path / "new").exists()
    assert (tmp_path / "herdr-resume-installed").is_dir()


@pytest.mark.parametrize(
    "listing",
    [
        "",
        "invalid",
        "{}",
        '{"terminals":{}}',
        '{"terminals":[null]}',
        '{"terminals":[{"state":"live"}]}',
        '{"terminals":[{"state":"live","address":"pc/bad"}]}',
        '{"terminals":[{"state":"live","address":"t8/t7"}]}',
        '{"terminals":[{"state":"live","address":"pc/t7/t8"}]}',
        '{"terminals":[{"state":"unknown","address":"pc/t7"}]}',
    ],
)
def test_installer_rejects_an_unreadable_tab_list(installer, tmp_path, listing):
    (tmp_path / "tabs").write_text(listing)
    result = subprocess.run(installer, capture_output=True, text=True, timeout=5)
    assert result.returncode != 0 and "hc ls" in result.stderr
    assert not (tmp_path / "new").exists()
    assert not (tmp_path / "herdr-resume-installed").exists()


@pytest.mark.parametrize("command", ["--version", "ls", "update"])
def test_installer_stops_on_deadline(tmp_path, installer, command):
    timer = tmp_path / ".local/bin/timeout"
    timer.write_text(
        '#!/bin/sh\n[ "$1" = -k ] || exit 2\nshift 3\n'
        f'[ "$2" = "{command}" ] && exit 124\nexec "$@"\n'
    )
    timer.chmod(0o700)
    result = subprocess.run(installer, capture_output=True, text=True, timeout=5)
    assert result.returncode == 124 and command in result.stderr
    assert not (tmp_path / "new").exists()


def test_only_tabs_predating_first_install_are_advisory(
    resume, installer, tmp_path, capsys
):
    resume.STATE = tmp_path
    subprocess.run(installer, timeout=5, check=True)
    os.utime(tmp_path / "herdr-resume-installed", (100, 100))
    subprocess.run(installer, timeout=5, check=True)
    live = {"terminals": [{"state": "live", "address": "t2", "agent": "codex"}]}
    resume.capture = Mock(return_value=json.dumps(live))
    row = {"created_ms": 99000, "keep": False}
    resume.registry = Mock(return_value={"t2": row})
    assert resume.check() == 0
    assert "NOTE" in capsys.readouterr().err
    assert resume.check("t2", "codex") == 1
    row["program_started_ms"] = 101000
    assert resume.check() == 1
    assert "NOTE" not in capsys.readouterr().err
    live["terminals"].append({"state": "live", "address": "t3", "agent": "agy"})
    resume.capture.return_value = json.dumps(live)
    resume.registry.return_value["t3"] = {"created_ms": 99000}
    assert resume.check() == 1
    assert "NOTE" in capsys.readouterr().err


@pytest.mark.parametrize("guest", [False, True])
def test_exec_without_agent_metadata_reports_the_right_tool(resume, capsys, guest):
    cmd = ["herdr-resume", "exec", "codex", "resume", "session-id"]
    item = {"address": "t1", "state": "live"}
    resume.capture = Mock(return_value=json.dumps({"terminals": [item]}))
    row = {
        "keep": True,
        "argv": [*GUEST_MISE, "codex"] if guest else cmd,
        "resume": {"words": {"1": {"record": {"argv": cmd}}}},
    }
    resume.registry = Mock(return_value={"t1": row})
    assert resume.check("t1", "codex") == 0
    row["keep"] = False
    assert resume.check() == 1
    assert capsys.readouterr().err == "t1 codex has no kept resume command\n"


@pytest.mark.parametrize("tool", ["agy", "claude", "codex"])
def test_recovery_activates_tools_only_for_the_guest(resume, monkeypatch, tool):
    args = [tool, resume.RESUME[tool], "session-id"]
    probe = Mock()
    monkeypatch.setattr(resume.sp, "run", probe)
    monkeypatch.delenv("container", raising=False)
    assert resume.launch(args) == args
    probe.assert_not_called()
    monkeypatch.setenv("container", "docker")
    assert resume.launch(args) == [*GUEST_MISE, *args]
    probe.side_effect = subprocess.CalledProcessError(1, "mise")
    assert resume.launch(args) == args


def test_wrong_or_departed_owner_has_no_coverage(resume):
    record = {"argv": ["herdr-resume", "exec", "codex", "resume", "session-id"]}
    row = {"keep": True, "resume": {"words": {"1": {"record": record}}}}
    assert resume.covered(row, "codex")
    assert not resume.covered(row, "claude")
    record["gone_since"] = 1
    assert not resume.covered(row, "codex")


@pytest.mark.parametrize("launched", ["directly", "from-a-shell"])
def test_check_says_why_a_launch_is_not_kept(resume, capsys, launched):
    item = {"address": "t1", "state": "live", "agent": "claude-code"}
    argv = ["/opt/bin/claude", "--settings=private-value", "--", "task"]
    answers = {"ls": {"terminals": [item]}, "get": {"foreground": {"argv": argv}}}
    resume.capture = Mock(side_effect=lambda *a, **k: json.dumps(answers[a[1]]))
    row = {"keep": True, "argv": argv if launched == "directly" else ["zsh", "-il"]}
    resume.registry = Mock(return_value={"t1": row})

    assert resume.check() == 1
    assert capsys.readouterr().err == (
        "t1 claude has no kept resume command: unsupported launch option --settings\n"
    )


@pytest.mark.parametrize(
    "reply",
    [
        {"argv": []},
        {"argv": None},
        {"argv": [None]},
        {"argv": ["/opt/bin/claude", None]},
        [],
    ],
    ids=repr,
)
def test_check_survives_an_odd_reply_about_a_tab(resume, capsys, reply):
    item = {"address": "t1", "state": "live", "agent": "claude-code"}
    answers = {"ls": {"terminals": [item]}, "get": reply}
    resume.capture = Mock(side_effect=lambda *a, **k: json.dumps(answers[a[1]]))
    resume.registry = Mock(return_value={"t1": {"keep": True, "argv": ["zsh"]}})

    assert resume.check() == 1
    assert capsys.readouterr().err == "t1 claude has no kept resume command\n"


def test_a_value_joined_to_a_short_flag_is_not_printed(resume):
    with pytest.raises(ValueError, match=r"unsupported launch option \?$"):
        list(resume.options("claude", ["-psecretword"]))
