"""Unit tests for the temporary herdr-opencode-savant launch helper."""

from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import sys
import threading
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
    assert launch.is_matching_savant_argv(
        [
            "opencode",
            "mini",
            "--model",
            "opencode/subq-savant-1.4-free#max",
            "--agent",
            "build",
            "--agent",
            "plan",
        ]
    )
    assert not launch.is_matching_savant_argv(
        [
            "opencode",
            "mini",
            "--model",
            "opencode/subq-savant-1.4-free#max",
            "--agent",
            "plan",
            "--agent",
            "build",
        ]
    )
    assert not launch.is_matching_savant_argv(
        [
            "opencode",
            "run",
            "--prompt",
            "mini",
            "--model",
            "opencode/subq-savant-1.4-free#max",
            "--agent",
            "plan",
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
                            },
                            {
                                "address": "pc/t4g7",
                                "state": "live",
                                "agent": "zsh",
                                "where": "dotfiles-v2 / review-savant",
                            },
                        ]
                    }
                ),
                "",
            )
        if argv == ["herdr-app", "ls"]:
            return (
                0,
                json.dumps(
                    {
                        "spaces": [
                            {
                                "id": "spc1",
                                "machine": None,
                                "folder": str(tmp_path),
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
                        "labels": {"herdr.tab": "tb44", "herdr.space": "spc1"},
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
    assert len(calls) == 4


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
        if argv == ["herdr-app", "ls"]:
            return (
                0,
                json.dumps(
                    {
                        "spaces": [
                            {
                                "id": "spc1",
                                "machine": None,
                                "folder": str(tmp_path),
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
                        "labels": {"herdr.space": "spc1"},
                        "foreground": {
                            "argv": [
                                "opencode",
                                "mini",
                                "--model",
                                "opencode/subq-savant-1.4-free#max",
                            ]
                        },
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
            return 0, json.dumps({"address": "t12", "state": "live"}), ""
        raise AssertionError(f"unexpected command: {argv}")

    rc_hc, info_hc = launch.ensure_tab(
        folder=repo, runner=runner_hc, home=home, env={}, hc_bg=True
    )
    assert rc_hc == 0
    assert info_hc["status"] == "launched"
    assert info_hc["transport"] == "hc"
    assert info_hc["terminal"] == "t12"
    assert hc_seen[-1][:9] == [
        "hc",
        "run",
        "--bg",
        "--no-parent",
        "--outlive-parent",
        "--json",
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


def test_ensure_fails_closed_on_degraded_hc_get_and_tab_new(tmp_path: Path) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)

    def runner_get_fail(argv: list[str], **kw: Any) -> tuple[int, str, str]:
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
                                "where": "dotfiles-v2 / review-savant",
                            }
                        ]
                    }
                ),
                "",
            )
        if argv == ["herdr-app", "ls"]:
            return (
                0,
                json.dumps(
                    {
                        "spaces": [
                            {
                                "id": "spc1",
                                "machine": None,
                                "folder": str(tmp_path),
                            }
                        ]
                    }
                ),
                "",
            )
        if argv == ["hc", "get", "t4g7", "--json"]:
            return 1, "", "daemon timeout"
        raise AssertionError(f"unexpected command: {argv}")

    rc, info = launch.ensure_tab(
        folder=tmp_path, runner=runner_get_fail, home=home, env={}
    )
    assert rc == 1
    assert info["status"] == "error"
    assert "hc get t4g7 --json failed" in info["error"]
    assert "not running read-only" not in info["error"]

    def runner_bad_tab(argv: list[str], **kw: Any) -> tuple[int, str, str]:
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
                                "id": "spc_remote",
                                "machine": "pc",
                                "folder": str(tmp_path),
                                "tabs": [],
                            },
                            {
                                "id": "spc_local",
                                "machine": None,
                                "folder": str(tmp_path),
                                "tabs": [],
                            },
                        ]
                    }
                ),
                "",
            )
        if argv[:3] == ["herdr-app", "do", "tab.new"]:
            assert "spc_local" in argv
            return 0, json.dumps({"terminal": "", "error": "spawn failed"}), ""
        raise AssertionError(f"unexpected command: {argv}")

    rc2, info2 = launch.ensure_tab(
        folder=tmp_path, runner=runner_bad_tab, home=home, env={}
    )
    assert rc2 == 1
    assert info2["status"] == "error"
    assert "spawn failed" in info2["error"]


def test_ensure_scopes_tab_by_space_and_cwd_and_supports_folder_lookup(
    tmp_path: Path,
) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    repo_a.mkdir()
    repo_b.mkdir()

    def runner_cross_space(argv: list[str], **kw: Any) -> tuple[int, str, str]:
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
                                "where": "repo-a / review-savant",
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
                        "labels": {"herdr.space": "spc_a", "herdr.tab": "tb_a"},
                        "foreground": {
                            "cwd": str(repo_a),
                            "argv": launch.build_launch_argv(),
                        },
                    }
                ),
                "",
            )
        if argv == ["herdr-app", "ls"]:
            return (
                0,
                json.dumps(
                    {
                        "spaces": [
                            {"id": "spc_a", "machine": None, "folder": str(repo_a)},
                            {"id": "spc_b", "machine": None, "folder": str(repo_b)},
                        ]
                    }
                ),
                "",
            )
        if argv[:3] == ["herdr-app", "do", "tab.new"]:
            assert "spc_b" in argv
            return (
                0,
                json.dumps({"space": "spc_b", "tab": "tb_b", "terminal": "t99"}),
                "",
            )
        raise AssertionError(f"unexpected command: {argv}")

    rc, info = launch.ensure_tab(
        folder=repo_b, runner=runner_cross_space, home=home, env={}
    )
    assert rc == 0
    assert info["status"] == "launched"
    assert info["space"] == "spc_b"
    assert info["terminal"] == "t99"


def test_ensure_prefers_folder_space_and_skips_other_space_wrong_mode(
    tmp_path: Path,
) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    repo_a.mkdir()
    repo_b.mkdir()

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
                                "where": "repo-a / review-savant",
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
                        "address": "t4g6",
                        "labels": {"herdr.space": "spc_a", "herdr.tab": "tb_a"},
                        "foreground": {"cwd": str(repo_a), "argv": ["zsh"]},
                    }
                ),
                "",
            )
        if argv == ["herdr-app", "ls"]:
            return (
                0,
                json.dumps(
                    {
                        "spaces": [
                            {
                                "id": "spc_a",
                                "machine": None,
                                "folder": str(repo_a),
                                "tabs": [
                                    {
                                        "id": "tb_caller",
                                        "terminals": [{"terminal": "t_caller"}],
                                    }
                                ],
                            },
                            {"id": "spc_b", "machine": None, "folder": str(repo_b)},
                        ]
                    }
                ),
                "",
            )
        if argv[:3] == ["herdr-app", "do", "tab.new"]:
            assert "spc_b" in argv
            return (
                0,
                json.dumps({"space": "spc_b", "tab": "tb_b", "terminal": "t101"}),
                "",
            )
        raise AssertionError(f"unexpected command: {argv}")

    rc, info = launch.ensure_tab(
        folder=repo_b,
        runner=runner,
        home=home,
        env={"HC_TERMINAL_ID": "t_caller"},
    )
    assert rc == 0
    assert info["space"] == "spc_b"
    assert info["terminal"] == "t101"


def test_ensure_does_not_reuse_same_cwd_tab_from_another_space(tmp_path: Path) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)
    repo = tmp_path / "repo"
    repo.mkdir()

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
                                "address": "t_other",
                                "state": "live",
                                "where": "repo / review-savant",
                            }
                        ]
                    }
                ),
                "",
            )
        if argv == ["herdr-app", "ls"]:
            return (
                0,
                json.dumps(
                    {
                        "spaces": [
                            {"id": "spc_b", "machine": None, "folder": str(repo)},
                            {"id": "spc_a", "machine": None, "folder": str(repo)},
                        ]
                    }
                ),
                "",
            )
        if argv == ["hc", "get", "t_other", "--json"]:
            return (
                0,
                json.dumps(
                    {
                        "address": "t_other",
                        "labels": {"herdr.space": "spc_a", "herdr.tab": "tb_a"},
                        "foreground": {
                            "cwd": str(repo),
                            "argv": launch.build_launch_argv(),
                        },
                    }
                ),
                "",
            )
        if argv[:3] == ["herdr-app", "do", "tab.new"]:
            assert "spc_b" in argv
            return (
                0,
                json.dumps({"space": "spc_b", "tab": "tb_b", "terminal": "t_new"}),
                "",
            )
        raise AssertionError(f"unexpected command: {argv}")

    rc, info = launch.ensure_tab(folder=repo, runner=runner, home=home, env={})
    assert rc == 0
    assert info["status"] == "launched"
    assert info["space"] == "spc_b"
    assert info["terminal"] == "t_new"


def test_ensure_does_not_reuse_unlabelled_tab_when_gui_space_resolved(
    tmp_path: Path,
) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)
    repo = tmp_path / "repo"
    repo.mkdir()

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
                                "address": "t_headless",
                                "state": "live",
                                "where": "repo / review-savant",
                            }
                        ]
                    }
                ),
                "",
            )
        if argv == ["herdr-app", "ls"]:
            return (
                0,
                json.dumps(
                    {"spaces": [{"id": "spc_b", "machine": None, "folder": str(repo)}]}
                ),
                "",
            )
        if argv == ["hc", "get", "t_headless", "--json"]:
            return (
                0,
                json.dumps(
                    {
                        "address": "t_headless",
                        "labels": {"herdr.tab": "tb_headless"},
                        "foreground": {
                            "cwd": str(repo),
                            "argv": launch.build_launch_argv(),
                        },
                    }
                ),
                "",
            )
        if argv[:3] == ["herdr-app", "do", "tab.new"]:
            assert "spc_b" in argv
            return (
                0,
                json.dumps({"space": "spc_b", "tab": "tb_b", "terminal": "t_new"}),
                "",
            )
        raise AssertionError(f"unexpected command: {argv}")

    rc, info = launch.ensure_tab(folder=repo, runner=runner, home=home, env={})
    assert rc == 0
    assert info["status"] == "launched"
    assert info["space"] == "spc_b"
    assert info["terminal"] == "t_new"


def test_ensure_fails_closed_on_missing_terminals_and_missing_cwd(
    tmp_path: Path,
) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)

    rc_ls, info_ls = launch.ensure_tab(
        folder=tmp_path,
        runner=lambda argv, **kw: (
            (0, "opencode/subq-savant-1.4-free\n", "")
            if argv == ["opencode", "models"]
            else (0, json.dumps({"ok": True}), "")
        ),
        home=home,
        env={},
    )
    assert rc_ls == 1
    assert "missing terminals list" in info_ls["error"]

    rc_cwd, info_cwd = launch.ensure_tab(
        folder=tmp_path,
        runner=lambda argv, **kw: (
            (0, "opencode/subq-savant-1.4-free\n", "")
            if argv == ["opencode", "models"]
            else (
                0,
                json.dumps(
                    {
                        "terminals": [
                            {
                                "address": "t4g7",
                                "state": "live",
                                "where": "repo / review-savant",
                            }
                        ]
                    }
                ),
                "",
            )
            if argv == ["hc", "ls", "--json"]
            else (
                0,
                json.dumps(
                    {
                        "spaces": [
                            {
                                "id": "spc1",
                                "machine": None,
                                "folder": str(tmp_path),
                            }
                        ]
                    }
                ),
                "",
            )
            if argv == ["herdr-app", "ls"]
            else (
                0,
                json.dumps(
                    {
                        "address": "t4g7",
                        "labels": {"herdr.space": "spc1"},
                        "foreground": {"argv": launch.build_launch_argv()},
                    }
                ),
                "",
            )
        ),
        home=home,
        env={},
    )
    assert rc_cwd == 1
    assert "cwd is unknown" in info_cwd["error"]


def test_main_cli_probe_and_ensure_allow_missing_egm(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=False)
    monkeypatch.setattr(launch.Path, "home", lambda: home)
    monkeypatch.setattr(
        launch,
        "_default_runner",
        lambda argv, **kw: (
            (0, "opencode/subq-savant-1.4-free\n", "")
            if argv == ["opencode", "models"]
            else (0, json.dumps({"terminals": []}), "")
            if argv == ["hc", "ls", "--json"]
            else (1, "", "no gui")
            if argv == ["herdr-app", "ls"]
            else (0, json.dumps({"address": "t77"}), "")
        ),
    )
    assert launch.main(["probe"]) == 0
    probe_out = json.loads(capsys.readouterr().out)
    assert probe_out["available"] is True
    assert (
        launch.main(["ensure", "--folder", str(tmp_path), "--allow-missing-egm"]) == 0
    )
    ens_out = json.loads(capsys.readouterr().out)
    assert ens_out["terminal"] == "t77"


def test_ensure_filters_named_other_space_tabs_and_isolates_hc_bg(
    tmp_path: Path,
) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    repo_a.mkdir()
    repo_b.mkdir()

    def runner_named_other_space(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        if argv == ["opencode", "models"]:
            return 0, "opencode/subq-savant-1.4-free\n", ""
        if argv == ["hc", "ls", "--json"]:
            return (
                0,
                json.dumps(
                    {
                        "terminals": [
                            {
                                "address": "t_a",
                                "state": "live",
                                "name": "review-savant",
                                "where": "repo-a / review-savant",
                            },
                            {
                                "address": "t_b",
                                "state": "live",
                                "name": "review-savant",
                                "where": "repo-b / review-savant",
                            },
                        ]
                    }
                ),
                "",
            )
        if argv == ["herdr-app", "ls"]:
            return (
                0,
                json.dumps(
                    {
                        "spaces": [
                            {"id": "spc_a", "machine": None, "folder": str(repo_a)},
                            {"id": "spc_b", "machine": None, "folder": str(repo_b)},
                        ]
                    }
                ),
                "",
            )
        if argv[:2] == ["hc", "get"]:
            addr = argv[2]
            if addr == "t_a":
                return (
                    0,
                    json.dumps(
                        {
                            "address": "t_a",
                            "labels": {"herdr.space": "spc_a", "herdr.tab": "tb_a"},
                            "foreground": {
                                "cwd": str(repo_b),
                                "argv": launch.build_launch_argv(),
                            },
                        }
                    ),
                    "",
                )
            if addr == "t_b":
                return (
                    0,
                    json.dumps(
                        {
                            "address": "t_b",
                            "labels": {"herdr.space": "spc_b", "herdr.tab": "tb_b"},
                            "foreground": {
                                "cwd": str(repo_b),
                                "argv": launch.build_launch_argv(),
                            },
                        }
                    ),
                    "",
                )
        raise AssertionError(f"unexpected command: {argv}")

    rc, info = launch.ensure_tab(
        folder=repo_b, runner=runner_named_other_space, home=home, env={}
    )
    assert rc == 0
    assert info["status"] == "existing"
    assert info["terminal"] == "t_b"

    launched_bg: list[list[str]] = []

    def runner_hc_bg_skips_gui(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        if argv == ["opencode", "models"]:
            return 0, "opencode/subq-savant-1.4-free\n", ""
        if argv == ["hc", "ls", "--json"]:
            return (
                0,
                json.dumps(
                    {
                        "terminals": [
                            {
                                "address": "t_gui",
                                "state": "live",
                                "where": "repo-b / review-savant",
                            }
                        ]
                    }
                ),
                "",
            )
        if argv[:3] == ["hc", "run", "--bg"]:
            launched_bg.append(list(argv))
            return 0, json.dumps({"address": "t_headless", "state": "live"}), ""
        raise AssertionError(f"unexpected command: {argv}")

    rc_bg, info_bg = launch.ensure_tab(
        folder=repo_b, runner=runner_hc_bg_skips_gui, home=home, env={}, hc_bg=True
    )
    assert rc_bg == 0
    assert info_bg["status"] == "launched"
    assert info_bg["transport"] == "hc"
    assert info_bg["terminal"] == "t_headless"
    assert len(launched_bg) == 1


def test_ensure_serializes_concurrent_calls_with_flock(tmp_path: Path) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    created: list[str] = []
    entered_ls = threading.Event()
    release_first = threading.Event()

    def runner(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        if argv == ["opencode", "models"]:
            return 0, "opencode/subq-savant-1.4-free\n", ""
        if argv == ["hc", "ls", "--json"]:
            if not created:
                entered_ls.set()
                release_first.wait(timeout=5.0)
                return 0, json.dumps({"terminals": []}), ""
            return (
                0,
                json.dumps(
                    {
                        "terminals": [
                            {
                                "address": "t_first",
                                "state": "live",
                                "where": "repo / review-savant",
                            }
                        ]
                    }
                ),
                "",
            )
        if argv == ["hc", "get", "t_first", "--json"]:
            return (
                0,
                json.dumps(
                    {
                        "address": "t_first",
                        "labels": {"herdr.space": "spc1", "herdr.tab": "tb1"},
                        "foreground": {
                            "cwd": str(repo),
                            "argv": launch.build_launch_argv(),
                        },
                    }
                ),
                "",
            )
        if argv == ["herdr-app", "ls"]:
            return (
                0,
                json.dumps(
                    {"spaces": [{"id": "spc1", "machine": None, "folder": str(repo)}]}
                ),
                "",
            )
        if argv[:3] == ["herdr-app", "do", "tab.new"]:
            created.append("t_first")
            return (
                0,
                json.dumps({"space": "spc1", "tab": "tb1", "terminal": "t_first"}),
                "",
            )
        raise AssertionError(f"unexpected command: {argv}")

    results: list[tuple[int, dict[str, Any]]] = []

    def worker() -> None:
        results.append(launch.ensure_tab(folder=repo, runner=runner, home=home, env={}))

    t1 = threading.Thread(target=worker)
    t1.start()
    assert entered_ls.wait(timeout=5.0)
    # While the first worker is paused inside hc ls it must hold the lock:
    # an independent nonblocking acquisition has to report contention (this
    # fails if the exclusive acquisition is removed, unlike join order alone).
    lock_path = next(
        (home / ".local/state/herdr-opencode-savant").glob("ensure-*.lock")
    )
    with lock_path.open("a+") as probe_fh:
        try:
            fcntl.flock(probe_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            fcntl.flock(probe_fh.fileno(), fcntl.LOCK_UN)
            raise AssertionError("ensure lock not held while first worker is in hc ls")
    t2 = threading.Thread(target=worker)
    t2.start()
    release_first.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert len(results) == 2
    assert len(created) == 1
    statuses = sorted(r[1]["status"] for r in results)
    assert statuses == ["existing", "launched"]
    assert all(r[0] == 0 and r[1]["terminal"] == "t_first" for r in results)
    locks = list((home / ".local/state/herdr-opencode-savant").glob("ensure-*.lock"))
    assert len(locks) == 1


def test_ensure_fails_closed_when_foreground_metadata_missing_despite_startup_fields(
    tmp_path: Path,
) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)
    cases: list[tuple[dict[str, Any], str]] = [
        (
            {
                "argv": launch.build_launch_argv(),
                "cwd": str(tmp_path),
                "foreground": None,
            },
            "no verifiable foreground argv",
        ),
        (
            {
                "argv": launch.build_launch_argv(),
                "cwd": str(tmp_path),
                "foreground": {},
            },
            "no verifiable foreground argv",
        ),
        (
            {
                "argv": launch.build_launch_argv(),
                "cwd": str(tmp_path),
                "foreground": {"argv": launch.build_launch_argv()},
            },
            "cwd is unknown",
        ),
    ]

    for idx, (get_payload, expected_err) in enumerate(cases):
        folder = tmp_path / f"repo-{idx}"
        folder.mkdir()
        payload = json.loads(json.dumps(get_payload))
        payload["cwd"] = str(folder)
        payload["labels"] = {"herdr.space": "spc1"}

        def runner(
            argv: list[str],
            *,
            expected_payload: dict[str, Any] = payload,
            folder: Path = folder,
            **kw: Any,
        ) -> tuple[int, str, str]:
            if argv == ["opencode", "models"]:
                return 0, "opencode/subq-savant-1.4-free\n", ""
            if argv == ["hc", "ls", "--json"]:
                return (
                    0,
                    json.dumps(
                        {
                            "terminals": [
                                {
                                    "address": "t_stale",
                                    "state": "live",
                                    "where": "repo / review-savant",
                                }
                            ]
                        }
                    ),
                    "",
                )
            if argv == ["herdr-app", "ls"]:
                return (
                    0,
                    json.dumps(
                        {
                            "spaces": [
                                {
                                    "id": "spc1",
                                    "machine": None,
                                    "folder": str(folder),
                                }
                            ]
                        }
                    ),
                    "",
                )
            if argv == ["hc", "get", "t_stale", "--json"]:
                return 0, json.dumps(expected_payload), ""
            raise AssertionError(f"unexpected command: {argv}")

        rc, info = launch.ensure_tab(folder=folder, runner=runner, home=home, env={})
        assert rc == 1
        assert expected_err in str(info.get("error") or "")


def test_ensure_lock_contention_skips_after_bounded_wait(
    tmp_path: Path, monkeypatch: Any
) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(launch, "ENSURE_LOCK_TIMEOUT_SECONDS", 0.25)
    lock_dir = home / ".local/state/herdr-opencode-savant"
    lock_dir.mkdir(parents=True)
    digest = hashlib.sha256(f"{repo.resolve()}\0review-savant".encode()).hexdigest()[
        :16
    ]
    lock_path = lock_dir / f"ensure-{digest}.lock"

    def runner(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        if argv == ["opencode", "models"]:
            return 0, "opencode/subq-savant-1.4-free\n", ""
        raise AssertionError(f"unexpected command: {argv}")

    with lock_path.open("a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        rc, info = launch.ensure_tab(folder=repo, runner=runner, home=home, env={})
    assert rc == 2
    assert info["status"] == "skipped"
    assert "lock contention" in info["reason"]


def test_ensure_lock_setup_failure_returns_structured_error(tmp_path: Path) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)
    (home / ".local").write_text("not a directory", encoding="utf-8")

    def runner(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        if argv == ["opencode", "models"]:
            return 0, "opencode/subq-savant-1.4-free\n", ""
        raise AssertionError(f"unexpected command: {argv}")

    rc, info = launch.ensure_tab(folder=tmp_path, runner=runner, home=home, env={})
    assert rc == 1
    assert info["status"] == "error"
    assert "ensure lock setup failed" in info["error"]


def test_ensure_failed_space_lookup_does_not_reuse_other_space_tab(
    tmp_path: Path,
) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)
    repo = tmp_path / "repo"
    repo.mkdir()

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
                                "address": "t_other",
                                "state": "live",
                                "where": "other / review-savant",
                            }
                        ]
                    }
                ),
                "",
            )
        if argv == ["herdr-app", "ls"]:
            return 1, "", "herdr-app ls timed out"
        if argv[:3] == ["hc", "run", "--bg"]:
            return 0, json.dumps({"address": "t_bg", "state": "live"}), ""
        raise AssertionError(f"unexpected command: {argv}")

    rc, info = launch.ensure_tab(folder=repo, runner=runner, home=home, env={})
    assert rc == 0
    assert info["status"] == "launched"
    assert info["terminal"] == "t_bg"


def test_ensure_excludes_snapshot_out_of_space_tab_before_hc_get(
    tmp_path: Path,
) -> None:
    launch = _load_launch()
    home = _make_home(tmp_path, with_egm=True)
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    repo_a.mkdir()
    repo_b.mkdir()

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
                                "address": "t_a",
                                "state": "live",
                                "where": "repo-a / review-savant",
                            },
                            {
                                "address": "t_b",
                                "state": "live",
                                "where": "repo-b / review-savant",
                            },
                        ]
                    }
                ),
                "",
            )
        if argv == ["herdr-app", "ls"]:
            return (
                0,
                json.dumps(
                    {
                        "spaces": [
                            {
                                "id": "spc_a",
                                "machine": None,
                                "folder": str(repo_a),
                                "tabs": [
                                    {"id": "tb_a", "terminals": [{"terminal": "t_a"}]}
                                ],
                            },
                            {
                                "id": "spc_b",
                                "machine": None,
                                "folder": str(repo_b),
                                "tabs": [
                                    {"id": "tb_b", "terminals": [{"terminal": "t_b"}]}
                                ],
                            },
                        ]
                    }
                ),
                "",
            )
        if argv == ["hc", "get", "t_a", "--json"]:
            return 1, "", "terminal closed"
        if argv == ["hc", "get", "t_b", "--json"]:
            return (
                0,
                json.dumps(
                    {
                        "address": "t_b",
                        "labels": {"herdr.space": "spc_b", "herdr.tab": "tb_b"},
                        "foreground": {
                            "cwd": str(repo_b),
                            "argv": launch.build_launch_argv(),
                        },
                    }
                ),
                "",
            )
        raise AssertionError(f"unexpected command: {argv}")

    rc, info = launch.ensure_tab(folder=repo_b, runner=runner, home=home, env={})
    assert rc == 0
    assert info["status"] == "existing"
    assert info["terminal"] == "t_b"
