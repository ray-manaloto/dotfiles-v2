"""Recovery decisions with no live Herdr, client or Docker process."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def resume():
    script = (
        Path(__file__).parents[1] / "unix/home/.gemini/config/hooks/herdr-resume.py"
    )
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
                "-c",
                "private=value",
                "prompt",
                "--search",
            ],
            ["--no-daemon", "-m", "m", "-c", 'model_reasoning_effort="high"'],
        ),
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
    ],
)
def test_keep_launch_choices_without_replaying_prompt_or_config(
    resume, tool, args, kept
):
    assert list(resume.options(tool, args)) == kept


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


def test_child_events_and_unrelated_pty_cannot_replace_parent(resume, monkeypatch):
    monkeypatch.setenv("HC_TERMINAL_ID", "t1")
    resume.registry = Mock(return_value={"t1": {"pid": 321, "keep": True}})
    resume.capture = Mock(
        side_effect=[json.dumps({"pid": 321, "argv": ["claude"]}), "1 pts/1"]
    )
    resume.os = SimpleNamespace(environ=resume.os.environ, getppid=lambda: 123)
    resume.report = Mock()
    resume.hook("claude", {"session_id": "child-id", "agent_id": "child"})
    resume.hook("agy", {"conversationId": "child-id", "invocationNum": 1})
    resume.registry.assert_not_called()
    with pytest.raises(ValueError, match="owning terminal"):
        resume.hook("claude", {"session_id": "parent-id"})
    resume.report.assert_not_called()


def test_reconnect_to_same_tab_across_docker_and_core_startup(resume, monkeypatch):
    # The viewer can be killed while inspect still says running. Exit 5 means
    # the guest core is not ready. A deliberate detach must end the wrapper.
    state = [b"true", b"true", b"true", b"false", b"true", b"true", b"true"]
    run = Mock(side_effect=[SimpleNamespace(stdout=value) for value in state])
    viewer = Mock(side_effect=[0, 137, 5, 0])
    resume.sp = SimpleNamespace(run=run, call=viewer)
    resume.time = Mock()
    resume.rearm = Mock()
    cid = "a" * 64
    monkeypatch.setenv("OSC7577_TOKEN", "test" + "-only")
    resume.capture = Mock(side_effect=[cid, json.dumps({"address": "t1"})])
    assert resume.guest("proj-example", "/build", "codex", "--no-daemon") == 0
    resume.rearm.assert_called_once_with("attach", cid, "t1", "codex")

    # Closing just the pc tab leaves the original guest running. Replaying the
    # stored command must never run the agent again, even after a retry.
    _, *target = resume.rearm.call_args.args
    assert resume.attach(*target) == 0
    assert resume.capture.call_count == 2  # initial inspect and hc run only
    assert viewer.call_count == 4
    for call in viewer.call_args_list:
        assert cid in call.args[0]
        assert call.args[0][-3:] == ["hc", "attach", "t1"]


def test_exec_without_agent_metadata_reports_the_right_tool(resume, capsys):
    cmd = ["herdr-resume", "exec", "codex", "resume", "session-id"]
    item = {"address": "t1", "state": "live"}
    resume.capture = Mock(return_value=json.dumps({"terminals": [item]}))
    row = {
        "keep": True,
        "argv": cmd,
        "resume": {"words": {"1": {"record": {"argv": cmd}}}},
    }
    resume.registry = Mock(return_value={"t1": row})
    assert resume.check("t1", "codex") == 0
    row["keep"] = False
    assert resume.check() == 1
    assert capsys.readouterr().err == "t1 codex has no kept resume command\n"


def test_wrong_or_departed_owner_has_no_coverage(resume):
    record = {"argv": ["herdr-resume", "exec", "codex", "resume", "session-id"]}
    row = {"keep": True, "resume": {"words": {"1": {"record": record}}}}
    assert resume.covered(row, "codex")
    assert not resume.covered(row, "claude")
    record["gone_since"] = 1
    assert not resume.covered(row, "codex")
