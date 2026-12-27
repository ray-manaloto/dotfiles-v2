"""Codex resumes use the thread's saved model and effort, even after a switch."""

import shlex
from pathlib import Path
from unittest.mock import Mock

import pytest

from herdr_roll.adapters import AdapterSkipError, CodexAdapter
from herdr_roll.models import HarnessKind, TerminalSnapshot


def test_resume_leaves_model_and_effort_to_the_thread() -> None:
    session = "b77a2e25-0e84-4ee7-bbad-0330fd85f90d"
    term = TerminalSnapshot(
        address="t1",
        kind=HarnessKind.CODEX,
        fg_argv=shlex.split(
            f"codex --no-daemon resume {session} -m old --model=older "
            '-c model_reasoning_effort=high --config="model_reasoning_effort = persistent" '
            "-c model=original -c shell_environment_policy.inherit=all "
            '-s read-only -c features.foo=true "old prompt"'
        ),
    )
    assert CodexAdapter().resume_argv(
        term,
        session_id=session,
        is_coordinator=False,
        prompt="continue",
        screen_text="GPT-Old medium · stale footer",
    ) == shlex.split(
        f"codex --no-daemon resume {session} -s read-only -c features.foo=true continue"
    )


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
    monkeypatch.setattr("psutil.Process", process)
    session = "b77a2e25-0e84-4ee7-bbad-0330fd85f90d"
    term = TerminalSnapshot(
        address="t1",
        kind=HarnessKind.CODEX,
        fg_pid=123,
        fg_argv=["codex", "-p", "custom"],
        term_argv=["env", f"CODEX_HOME={home}", "codex", "-p", "custom"],
    )

    def resume() -> list[str]:
        return CodexAdapter().resume_argv(
            term, session_id=session, is_coordinator=False, prompt=None, screen_text=""
        )

    with pytest.raises(AdapterSkipError, match="skipped-unsupported") as missing:
        resume()
    assert "mise dot apply" in missing.value.notes[0]
    process.assert_called_once_with(123)
    base = [
        "/usr/bin/env",
        f"CODEX_HOME={home}",
        "codex",
        "--no-daemon",
        "resume",
        session,
    ]
    profile = home / "custom.config.toml"
    profile.write_text('model="old"\nmodel_reasoning_effort="medium"\n')
    assert resume() == base
    profile.write_text('sandbox_mode="read-only"\n')
    assert resume() == [*base, "-p", "custom"]
    process.return_value.environ.return_value = {"HOME": str(tmp_path)}
    (tmp_path / ".codex").symlink_to(home, target_is_directory=True)
    assert resume()[-2:] == ["-p", "custom"]
    profile.write_text('model="old"\nsandbox_mode="read-only"\n')
    with pytest.raises(AdapterSkipError, match="skipped-unsupported") as mixed:
        resume()
    assert "Resume manually" in mixed.value.notes[0]
    process.return_value.environ.side_effect = PermissionError
    with pytest.raises(AdapterSkipError, match="skipped-unsupported") as unknown:
        resume()
    assert "CODEX_HOME" in unknown.value.notes[0]
