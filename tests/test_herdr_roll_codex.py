"""Codex resumes use the thread's saved model and effort, even after a switch."""

import shlex
from pathlib import Path
from unittest.mock import Mock

import pytest

from herdr_roll.adapters import AdapterSkipError, CodexAdapter
from herdr_roll.graph import build_terminal
from herdr_roll.models import HarnessKind, TerminalSnapshot

SESSION = "b77a2e25-0e84-4ee7-bbad-0330fd85f90d"


def _capture(
    monkeypatch: pytest.MonkeyPatch, process: Mock, argv: list[str]
) -> TerminalSnapshot:
    live = Mock(info={}, terminals={})
    live.foreground.return_value = (123, argv)
    live.tree.return_value = [123]
    monkeypatch.setattr("psutil.Process", process)
    monkeypatch.setattr(CodexAdapter, "session_id", Mock(return_value=SESSION))
    term = build_terminal(live, "t1", None)
    return TerminalSnapshot.model_validate_json(term.model_dump_json())


def test_resume_leaves_model_and_effort_to_the_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = Mock()
    process.return_value.environ.return_value = {"HOME": str(tmp_path)}
    term = _capture(
        monkeypatch,
        process,
        shlex.split(
            f"codex --no-daemon resume {SESSION} -m old --model=older "
            '-c model_reasoning_effort=high --config="model_reasoning_effort = persistent" '
            "-c model=original -c shell_environment_policy.inherit=all "
            '-s read-only -c features.foo=true "old prompt"'
        ),
    )
    # The saved PID now belongs to a different user of Codex.
    process.return_value.environ.return_value = {"CODEX_HOME": str(tmp_path / "other")}
    assert CodexAdapter().resume_argv(
        term,
        session_id=SESSION,
        is_coordinator=False,
        prompt="continue",
        screen_text="GPT-Old medium · stale footer",
    ) == [
        "/usr/bin/env",
        f"CODEX_HOME={tmp_path / '.codex'}",
        *shlex.split(
            f"codex --no-daemon resume {SESSION} -s read-only -c features.foo=true continue"
        ),
    ]


def test_resume_checks_the_selected_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The roller and foreground Codex can use different files for the same name.
    home = tmp_path / "session home"
    home.mkdir()
    (tmp_path / "custom.config.toml").write_text('model="roller"\n')
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    process = Mock()
    process.return_value.environ.return_value = {"CODEX_HOME": str(home)}
    term = _capture(monkeypatch, process, ["codex", "-p", "custom"])
    process.side_effect = AssertionError("closed tab's PID must not be consulted")

    def resume() -> list[str]:
        return CodexAdapter().resume_argv(
            term, session_id=SESSION, is_coordinator=False, prompt=None, screen_text=""
        )

    with pytest.raises(AdapterSkipError, match="skipped-unsupported") as missing:
        resume()
    assert "mise dot apply" in missing.value.notes[0]
    base = [
        "/usr/bin/env",
        f"CODEX_HOME={home}",
        "codex",
        "--no-daemon",
        "resume",
        SESSION,
    ]
    profile = home / "custom.config.toml"
    profile.write_text('model="old"\nmodel_reasoning_effort="medium"\n')
    assert resume() == base
    profile.write_text('sandbox_mode="read-only"\n')
    assert resume() == [*base, "-p", "custom"]
    profile.write_text('model="old"\nsandbox_mode="read-only"\n')
    with pytest.raises(AdapterSkipError, match="skipped-unsupported") as mixed:
        resume()
    assert "Resume manually" in mixed.value.notes[0]


@pytest.mark.parametrize("argv", [["codex"], ["codex", "-p", "custom"]])
@pytest.mark.parametrize("case", ["unreadable", "relative", "replaced", "legacy"])
def test_unknown_home_skips_resume(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], case: str
) -> None:
    process = Mock()
    process.return_value.environ.return_value = {"HOME": "/other"}
    if case == "legacy":
        monkeypatch.setattr("psutil.Process", process)
        term = TerminalSnapshot(
            address="t1", kind=HarnessKind.CODEX, fg_pid=123, fg_argv=argv
        )
    else:
        if case == "unreadable":
            process.return_value.environ.side_effect = PermissionError
        elif case == "relative":
            process.return_value.environ.return_value = {
                "CODEX_HOME": "./relative",
                "HOME": "/other",
            }
        else:
            process.return_value.is_running.return_value = False
        term = _capture(monkeypatch, process, argv)

    with pytest.raises(AdapterSkipError, match="skipped-unsupported") as unknown:
        CodexAdapter().resume_argv(
            term, session_id=SESSION, is_coordinator=False, prompt=None, screen_text=""
        )
    assert "CODEX_HOME" in unknown.value.notes[0]
    assert "Resume manually" in unknown.value.notes[0]
