"""Codex resumes use the thread's saved model and effort, even after a switch."""

import shlex
from pathlib import Path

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
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    flags = CodexAdapter().codex_flags
    with pytest.raises(AdapterSkipError, match="skipped-unsupported") as missing:
        flags(["codex", "--profile=missing"], "")
    assert "mise dot apply" in missing.value.notes[0]
    profile = tmp_path / "custom.config.toml"
    profile.write_text('model="old"\nmodel_reasoning_effort="medium"\n')
    assert flags(["codex", "-p", "custom"], "") == []
    profile.write_text('sandbox_mode="read-only"\n')
    assert flags(["codex", "--profile=custom"], "") == ["--profile", "custom"]
    profile.write_text('model="old"\nsandbox_mode="read-only"\n')
    with pytest.raises(AdapterSkipError, match="skipped-unsupported") as mixed:
        flags(["codex", "--profile", "custom"], "")
    assert "Resume manually" in mixed.value.notes[0]
