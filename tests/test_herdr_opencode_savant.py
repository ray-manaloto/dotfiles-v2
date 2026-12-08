"""Unit tests for the temporary herdr-opencode-savant launch helper."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "unix/home/.agents/skills/herdr-opencode-savant/scripts/launch.py"
)


def _load_launch() -> Any:
    spec = importlib.util.spec_from_file_location("savant_launch", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_home(tmp_path: Path, *, with_egm: bool = True) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    if with_egm:
        egm = home / ".agents/skills/egm-adversarial-review/SKILL.md"
        egm.parent.mkdir(parents=True)
        egm.write_text("---\nname: egm-adversarial-review\n---\n", encoding="utf-8")
    return home


def test_probe_matches_bare_model_id_even_when_launched_with_variant(
    tmp_path: Path,
) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)

    def runner(argv: list[str], *, timeout: float = 30.0) -> tuple[int, str, str]:
        assert argv == ["opencode", "models"]
        assert timeout == launch.PROBE_TIMEOUT_SECONDS
        return (
            0,
            "opencode/deepseek-v4.1-flash-free\nopencode/subq-savant-1.4-free\n",
            "",
        )

    rc, info = launch.probe_model(runner=runner, home=home)
    assert rc == 0
    assert info["available"] is True
    assert info["model_id"] == "opencode/subq-savant-1.4-free"
    assert info["model"] == "opencode/subq-savant-1.4-free#max"
    assert info["egm_skill_present"] is True


def test_probe_fails_open_with_exit_2_when_retired_or_errored(tmp_path: Path) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=False)

    rc, info = launch.probe_model(
        runner=lambda argv, **kw: (0, "opencode/deepseek-v4.1-flash-free\n", ""),
        home=home,
    )
    assert rc == 2
    assert info["available"] is False
    assert info["egm_skill_present"] is False

    rc2, info2 = launch.probe_model(
        runner=lambda argv, **kw: (127, "", "opencode not found"),
        home=home,
    )
    assert rc2 == 2
    assert info2["available"] is False
    assert "opencode not found" in info2["reason"]


def test_is_matching_savant_argv_requires_mini_model_and_plan_agent() -> None:
    launch = _load_launch()
    assert launch.is_matching_savant_argv(
        [
            "/usr/local/bin/opencode",
            "mini",
            "--model",
            "opencode/subq-savant-1.4-free#max",
            "--agent",
            "plan",
        ]
    )
    assert launch.is_matching_savant_argv(
        [
            "opencode",
            "mini",
            "-m",
            "opencode/subq-savant-1.4-free#max",
            "--agent=plan",
        ]
    )
    assert not launch.is_matching_savant_argv(
        [
            "opencode",
            "mini",
            "--model",
            "opencode/subq-savant-1.4-free#max",
        ]
    )
    assert not launch.is_matching_savant_argv(
        [
            "opencode",
            "mini",
            "--model",
            "opencode/subq-savant-1.4-free#max",
            "--agent",
            "build",
        ]
    )


def test_ensure_reuses_matching_readonly_tab_without_spawning(tmp_path: Path) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)
    calls: list[list[str]] = []

    def runner(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        calls.append(list(argv))
        if argv == ["opencode", "models"]:
            return 0, "opencode/subq-savant-1.4-free\n", ""
        if argv == ["hc", "ls", "--json"]:
            return (
                0,
                json.dumps(
                    {
                        "terminals": [
                            {
                                "address": "t4g7",
                                "state": "live",
                                "agent": "zsh",
                                "where": "dotfiles-v2 / review-savant",
                                "labels": {"herdr.tab": "tb44"},
                            }
                        ]
                    }
                ),
                "",
            )
        if argv == ["hc", "get", "t4g7", "--json"]:
            return (
                0,
                json.dumps(
                    {
                        "address": "t4g7",
                        "foreground": {
                            "cwd": str(tmp_path),
                            "argv": launch.build_launch_argv(),
                        },
                    }
                ),
                "",
            )
        raise AssertionError(f"unexpected command: {argv}")

    rc, info = launch.ensure_tab(folder=tmp_path, runner=runner, home=home, env={})
    assert rc == 0
    assert info["status"] == "existing"
    assert info["terminal"] == "t4g7"
    assert info["tab"] == "tb44"
    assert len(calls) == 3


def test_ensure_rejects_same_name_tab_in_wrong_agent_mode(tmp_path: Path) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)

    def runner(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        if argv == ["opencode", "models"]:
            return 0, "opencode/subq-savant-1.4-free\n", ""
        if argv == ["hc", "ls", "--json"]:
            return (
                0,
                json.dumps(
                    {
                        "terminals": [
                            {
                                "address": "t4g6",
                                "state": "live",
                                "where": "dotfiles-v2 / review-savant",
                            }
                        ]
                    }
                ),
                "",
            )
        if argv == ["hc", "get", "t4g6", "--json"]:
            return (
                0,
                json.dumps(
                    {
                        "foreground": {
                            "argv": [
                                "opencode",
                                "mini",
                                "--model",
                                "opencode/subq-savant-1.4-free#max",
                            ]
                        }
                    }
                ),
                "",
            )
        raise AssertionError(f"unexpected command: {argv}")

    rc, info = launch.ensure_tab(folder=tmp_path, runner=runner, home=home, env={})
    assert rc == 1
    assert info["status"] == "error"
    assert "not running read-only" in info["error"]


def test_ensure_launches_via_herdr_app_and_falls_back_to_hc_bg(
    tmp_path: Path,
) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    seen: list[list[str]] = []

    def runner_gui(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        seen.append(list(argv))
        if argv == ["opencode", "models"]:
            return 0, "opencode/subq-savant-1.4-free\n", ""
        if argv == ["hc", "ls", "--json"]:
            return 0, json.dumps({"terminals": []}), ""
        if argv == ["herdr-app", "ls"]:
            return (
                0,
                json.dumps(
                    {
                        "spaces": [
                            {
                                "id": "spc1",
                                "machine": None,
                                "tabs": [
                                    {"id": "tb1", "terminals": [{"terminal": "t4fn"}]}
                                ],
                            }
                        ]
                    }
                ),
                "",
            )
        if argv[:3] == ["herdr-app", "do", "tab.new"]:
            return 0, json.dumps({"space": "spc1", "tab": "tb9", "terminal": "t9"}), ""
        raise AssertionError(f"unexpected command: {argv}")

    rc, info = launch.ensure_tab(
        folder=repo, runner=runner_gui, home=home, env={"HC_TERMINAL_ID": "t4fn"}
    )
    assert rc == 0
    assert info["status"] == "launched"
    assert info["transport"] == "herdr-app"
    assert info["terminal"] == "t9"
    tab_cmd = seen[-1]
    assert "--focus" in tab_cmd and "false" in tab_cmd
    assert json.loads(tab_cmd[-1]) == [
        "opencode",
        "mini",
        "--model",
        "opencode/subq-savant-1.4-free#max",
        "--agent",
        "plan",
    ]

    hc_seen: list[list[str]] = []

    def runner_hc(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        hc_seen.append(list(argv))
        if argv == ["opencode", "models"]:
            return 0, "opencode/subq-savant-1.4-free\n", ""
        if argv == ["hc", "ls", "--json"]:
            return 0, json.dumps({"terminals": []}), ""
        if argv[:3] == ["hc", "run", "--bg"]:
            return 0, "[hc] started t12\n", ""
        raise AssertionError(f"unexpected command: {argv}")

    rc_hc, info_hc = launch.ensure_tab(
        folder=repo, runner=runner_hc, home=home, env={}, hc_bg=True
    )
    assert rc_hc == 0
    assert info_hc["status"] == "launched"
    assert info_hc["transport"] == "hc"
    assert info_hc["terminal"] == "t12"
    assert hc_seen[-1][:6] == [
        "hc",
        "run",
        "--bg",
        "--name",
        "review-savant",
        "--cwd",
    ]


def test_ensure_fails_open_when_retired_and_checks_missing_egm(tmp_path: Path) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=False)

    rc_skip, info_skip = launch.ensure_tab(
        folder=tmp_path,
        runner=lambda argv, **kw: (0, "opencode/deepseek-v4.1-flash-free\n", ""),
        home=home,
        env={},
    )
    assert rc_skip == 2
    assert info_skip["status"] == "skipped"

    rc_err, info_err = launch.ensure_tab(
        folder=tmp_path,
        runner=lambda argv, **kw: (0, "opencode/subq-savant-1.4-free\n", ""),
        home=home,
        env={},
    )
    assert rc_err == 1
    assert info_err["status"] == "error"
    assert "egm-adversarial-review" in info_err["error"]
