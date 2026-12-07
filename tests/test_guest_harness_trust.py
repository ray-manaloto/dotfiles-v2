"""guest-harness-trust: a project guest starts Claude and Codex without first-run prompts (G32 item 4c)."""

from __future__ import annotations

import json
import os
import runpy
import subprocess
import sys

from test_container_up_preflight import REPO_ROOT

DOCTOR = runpy.run_path(str(REPO_ROOT / "tasks/doctor/guest-harness-trust"))
judge = DOCTOR["judge"]
GREEN = "onboarding=ok\ntrust=ok\nhost=ok\ncodex=ok\n"


def test_green_report_has_no_problems() -> None:
    assert judge(GREEN) == []


def test_each_missing_fact_is_named_and_unknown_fails_closed() -> None:
    problems = judge("onboarding=missing\ntrust=ok\nhost=fail 1\n")
    assert len(problems) == 3
    assert "hasCompletedOnboarding is missing" in problems[0]
    assert "host:trust --check` fails (fail 1)" in problems[1]
    assert "codex:hook-trust --check` fails (unknown)" in problems[2]


def _state(tmp_path, doc, config_dir: bool) -> str:
    target = tmp_path / ".claude" if config_dir else tmp_path
    target.mkdir(parents=True, exist_ok=True)
    (target / ".claude.json").write_text(json.dumps(doc))
    env = {"HOME": str(tmp_path), "PATH": os.defpath}
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = str(target)
    return subprocess.run(
        [sys.executable, "-I", "-c", DOCTOR["STATE"]],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_state_reads_the_file_claude_config_dir_points_at(tmp_path) -> None:
    done = {
        "hasCompletedOnboarding": True,
        "projects": {"/project": {"hasTrustDialogAccepted": True}},
    }
    assert _state(tmp_path, done, config_dir=True) == "onboarding=ok\ntrust=ok\n"
    # The ignored ~/.claude.json must not count when CLAUDE_CONFIG_DIR moves the state file.
    (tmp_path / ".claude.json").write_text(json.dumps(done))
    assert (
        _state(tmp_path, {}, config_dir=True) == "onboarding=missing\ntrust=missing\n"
    )


ENV_SH = REPO_ROOT / "unix/home/.config/mise/assets/container/dotfiles-v2-env.sh"


def _trusted(root: str | None) -> list[str]:
    env = {"PATH": os.defpath, "HOME": "/nonexistent"}
    if root is not None:
        env["DOTFILES_V2_ROOT"] = root
    out = subprocess.run(
        ["sh", "-c", f'. "{ENV_SH}" && printf %s "$MISE_TRUSTED_CONFIG_PATHS"'],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return out.split(":")


def test_login_shell_trust_keeps_workspace_beside_a_root_override() -> None:
    # /workspace stays trusted when DOTFILES_V2_ROOT points elsewhere; /project is the one addition (D127 work).
    for root, extra in (
        (None, []),
        ("/workspace", []),
        ("/srv/dotfiles", ["/srv/dotfiles"]),
    ):
        paths = _trusted(root)
        assert set(paths) == {
            "/workspace",
            "/project",
            "/home/dev/.config/mise",
            *extra,
        }, (root, paths)


def test_probe_workers_are_capped_at_four(monkeypatch) -> None:
    seen_workers: list[int] = []
    real_pool = DOCTOR["ThreadPoolExecutor"]

    class RecordingPool:
        def __init__(self, *, max_workers: int):
            seen_workers.append(max_workers)
            self._inner = real_pool(max_workers=1)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

        def map(self, _fn, items):
            return [(name, []) for name in items]

    guests = "\n".join(f"proj-repo{i}" for i in range(10))
    monkeypatch.setitem(DOCTOR["main"].__globals__, "ThreadPoolExecutor", RecordingPool)
    monkeypatch.setitem(DOCTOR["main"].__globals__, "output", lambda *_a, **_k: guests)
    assert DOCTOR["main"]() == 0
    assert seen_workers == [4]
