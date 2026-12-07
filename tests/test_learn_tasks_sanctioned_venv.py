"""Regression tests for `learn:*` tasks running under `dotfiles-sanctioned` read-only exports (#646)."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import orjson
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MARKER_ENV = "TEST_LEARN_EXPORT_CLI_MARKER"


def _active_venv_dir() -> Path:
    prefix = Path(sys.prefix)
    if (prefix / "pyvenv.cfg").is_file() and (prefix / "bin" / "python").is_file():
        return prefix
    repo_venv = REPO_ROOT / ".venv"
    if (repo_venv / "bin" / "python").is_file():
        return repo_venv
    pytest.fail("no active .venv found for regression fixture")


def _git(cwd: Path, *args: str) -> str:
    env = {
        k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "HK"
    }
    env.update(
        {
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "HK": "0",
        }
    )
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(cwd),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            *args,
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        stdin=subprocess.DEVNULL,
    )
    return proc.stdout.strip()


def _make_writable_tree(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        os.chmod(dirpath, 0o755)
        for name in filenames:
            full = Path(dirpath) / name
            if not full.is_symlink():
                os.chmod(full, 0o644 | (full.stat().st_mode & 0o111))


def _make_readonly_tree(root: Path) -> None:
    for dirpath, _dirnames, filenames in os.walk(
        root, topdown=False, followlinks=False
    ):
        for name in filenames:
            full = Path(dirpath) / name
            if not full.is_symlink():
                os.chmod(full, full.stat().st_mode & ~0o222)
        os.chmod(
            dirpath,
            stat.S_IRUSR
            | stat.S_IXUSR
            | stat.S_IRGRP
            | stat.S_IXGRP
            | stat.S_IROTH
            | stat.S_IXOTH,
        )


def _ignore_pycache(_directory: str, entries: list[str]) -> list[str]:
    return [e for e in entries if e == "__pycache__" or e.endswith(".pyc")]


def _copy_learn_tree(
    dest_root: Path,
    *,
    with_cli_marker: bool = True,
    with_minimal_mise_toml: bool = True,
) -> Path:
    dest_root.mkdir(parents=True, exist_ok=True)
    for rel in (
        "unix/home/.config/mise/tasks/learn",
        "unix/home/.config/mise/lib/agy_learn",
        "unix/home/.config/mise/lib/dotfiles_py",
    ):
        src = REPO_ROOT / rel
        if src.exists():
            shutil.copytree(src, dest_root / rel, ignore=_ignore_pycache)
    for fname in ("pyproject.toml", "uv.lock"):
        shutil.copy2(REPO_ROOT / fname, dest_root / fname)
    if with_minimal_mise_toml:
        (dest_root / "mise.toml").write_text(
            "[task_config]\n"
            'includes = ["unix/home/.config/mise/tasks"]\n'
            "dir = \"{{ get_env(name='DOTFILES_CALLER_DIR', default=config_root) }}\"\n",
            encoding="utf-8",
        )
    if with_cli_marker:
        cli_path = dest_root / "unix/home/.config/mise/lib/agy_learn/cli.py"
        snippet = (
            "\n\n_orig_main_for_test = main\n"
            "def main(argv=None):\n"
            f"    marker_path = __import__('os').environ.get({MARKER_ENV!r}, '')\n"
            "    if marker_path:\n"
            "        Path(marker_path).write_text(str(Path(__file__).resolve()), encoding='utf-8')\n"
            "    return _orig_main_for_test(argv)\n"
        )
        cli_path.write_text(
            cli_path.read_text(encoding="utf-8") + snippet,
            encoding="utf-8",
        )
    return dest_root


def _make_readonly_export(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    *,
    read_only: bool = True,
    name: str = "export",
) -> Path:
    export = _copy_learn_tree(
        tmp_path / "trusted" / "exports" / name,
        with_cli_marker=True,
        with_minimal_mise_toml=True,
    )
    assert not (export / ".git").exists()
    assert not (export / ".venv").exists()
    if read_only:
        _make_readonly_tree(export)
        request.addfinalizer(lambda: _make_writable_tree(export))
    return export


def _make_caller_worktree(
    tmp_path: Path, *, with_venv: bool = True
) -> tuple[Path, Path]:
    main_repo = tmp_path / "main-repo"
    main_repo.mkdir()
    _git(main_repo, "init", "-q", "-b", "main")
    shutil.copy2(REPO_ROOT / "pyproject.toml", main_repo / "pyproject.toml")
    main_decoy_cli = main_repo / "unix/home/.config/mise/lib/agy_learn/cli.py"
    main_decoy_cli.parent.mkdir(parents=True, exist_ok=True)
    main_decoy_cli.write_text(
        'def main(argv=None):\n    raise RuntimeError("wrong lib_dir loaded from main")\n',
        encoding="utf-8",
    )
    _git(
        main_repo,
        "add",
        "pyproject.toml",
        "unix/home/.config/mise/lib/agy_learn/cli.py",
    )
    _git(main_repo, "commit", "-q", "-m", "init")
    if with_venv:
        (main_repo / ".venv").symlink_to(_active_venv_dir())

    caller_wt = tmp_path / "caller-wt"
    _git(main_repo, "worktree", "add", "-q", "-b", "wt/sample", str(caller_wt))
    assert not (caller_wt / ".venv").exists()

    # Decoy in caller worktree: proves lib_dir comes from export, never caller or main.
    decoy_cli = caller_wt / "unix/home/.config/mise/lib/agy_learn/cli.py"
    decoy_cli.parent.mkdir(parents=True, exist_ok=True)
    decoy_cli.write_text(
        'def main(argv=None):\n    raise RuntimeError("wrong lib_dir loaded from caller")\n',
        encoding="utf-8",
    )
    return main_repo, caller_wt


def _clean_env(extra: dict[str, str]) -> dict[str, str]:
    scrub_prefixes = ("usage_", "GIT_", "DOTFILES_")
    scrub_exact = {"MISE_IGNORED_CONFIG_PATHS", "MISE_TRUSTED_CONFIG_PATHS"}
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(scrub_prefixes) and k not in scrub_exact
    }
    env.update(extra)
    return env


def _task_script(root: Path, name: str) -> Path:
    return root / "unix/home/.config/mise/tasks/learn" / name


def _make_fake_uv(bin_dir: Path, sentinel: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{sentinel}"\n'
        'echo "fake uv invoked unexpectedly" >&2\n'
        "exit 99\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)


def test_record_review_resolves_common_venv_from_repo_root_in_readonly_export(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    export = _make_readonly_export(tmp_path, request)
    _main_repo, caller_wt = _make_caller_worktree(tmp_path, with_venv=True)
    state_dir = tmp_path / "state"
    marker = tmp_path / "cli_marker.txt"

    plan = caller_wt / ".planning" / "2026-12-07-sample" / "task_plan.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(
        "# Plan\n\n### Phase 1: Do\n**Status:** complete\n", encoding="utf-8"
    )
    plan_sha = hashlib.sha256(plan.read_bytes()).hexdigest()

    proc = subprocess.run(
        ["bash", str(_task_script(export, "record-review"))],
        cwd=caller_wt,
        env=_clean_env(
            {
                MARKER_ENV: str(marker),
                "usage_plan_key": str(plan),
                "usage_plan_path": str(plan),
                "usage_repo_root": str(caller_wt),
                "usage_plan_sha256": plan_sha,
                "usage_outcome": "no_new_proposals",
                "usage_error_count": "1",
                "usage_survivor_count": "0",
                "usage_transcript_step": "t.jsonl#L1",
                "usage_plan_error_ref": "'Errors row 1' 'Errors row 2'",
                "usage_notes": "Both logged errors are already enforced by existing hk.pkl gates.",
                "usage_state_dir": str(state_dir),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = orjson.loads(proc.stdout)
    assert payload["rc"] == 0
    assert (
        payload["review"]["provenance"]["plan_error_ref"]
        == "Errors row 1; Errors row 2"
    )
    assert marker.read_text(encoding="utf-8") == str(
        (export / "unix/home/.config/mise/lib/agy_learn/cli.py").resolve()
    )
    assert not (export / ".venv").exists()


def test_propose_and_mark_resolve_common_venv_from_dotfiles_caller_dir_in_readonly_export(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    export = _make_readonly_export(tmp_path, request)
    _main_repo, caller_wt = _make_caller_worktree(tmp_path, with_venv=True)
    state_dir = tmp_path / "state"
    propose_marker = tmp_path / "propose_marker.txt"
    mark_marker = tmp_path / "mark_marker.txt"
    expected_cli = str(
        (export / "unix/home/.config/mise/lib/agy_learn/cli.py").resolve()
    )

    propose_proc = subprocess.run(
        ["bash", str(_task_script(export, "propose"))],
        cwd=caller_wt,
        env=_clean_env(
            {
                MARKER_ENV: str(propose_marker),
                "DOTFILES_CALLER_DIR": str(caller_wt),
                "DOTFILES_TRUSTED_ROOT": str(export),
                "usage_dedup_key": "test:readonly-export-propose",
                "usage_title": "Test readonly export propose",
                "usage_summary": "Ensure learn:propose resolves caller/common venv",
                "usage_target_path": "unix/home/.config/mise/tasks/learn/propose",
                "usage_tier": "hk_pkl",
                "usage_retention_class": "safety-invariant",
                "usage_transcript_step": "t.jsonl#L2",
                "usage_state_dir": str(state_dir),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert propose_proc.returncode == 0, propose_proc.stdout + propose_proc.stderr
    prop_json = orjson.loads(propose_proc.stdout)
    assert prop_json["rc"] == 0
    pid = prop_json["proposal"]["proposal_id"]
    assert propose_marker.read_text(encoding="utf-8") == expected_cli

    mark_proc = subprocess.run(
        ["bash", str(_task_script(export, "mark"))],
        cwd=caller_wt,
        env=_clean_env(
            {
                MARKER_ENV: str(mark_marker),
                "DOTFILES_CALLER_DIR": str(caller_wt),
                "DOTFILES_TRUSTED_ROOT": str(export),
                "usage_proposal_id": pid,
                "usage_status": "shipped",
                "usage_shipped_commit": "0123456789abcdef0123456789abcdef01234567",
                "usage_notes": "shipped in test",
                "usage_state_dir": str(state_dir),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert mark_proc.returncode == 0, mark_proc.stdout + mark_proc.stderr
    mark_json = orjson.loads(mark_proc.stdout)
    assert mark_json["rc"] == 0
    assert mark_json["proposal"]["status"] == "shipped"
    assert mark_marker.read_text(encoding="utf-8") == expected_cli
    assert not (export / ".venv").exists()


def test_end_to_end_mise_minus_c_readonly_export_record_review(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    mise = shutil.which("mise")
    if not mise:
        pytest.skip("no mise on PATH")
    export = _make_readonly_export(tmp_path, request)
    _main_repo, caller_wt = _make_caller_worktree(tmp_path, with_venv=True)
    state_dir = tmp_path / "state"
    marker = tmp_path / "e2e_marker.txt"
    empty_cfg = tmp_path / "empty-mise-cfg"
    empty_cfg.mkdir()

    plan = caller_wt / ".planning" / "2026-12-07-e2e" / "task_plan.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(
        "# Plan\n\n### Phase 1: Do\n**Status:** complete\n", encoding="utf-8"
    )
    plan_sha = hashlib.sha256(plan.read_bytes()).hexdigest()

    proc = subprocess.run(
        [
            mise,
            "-C",
            str(export),
            "run",
            "learn:record-review",
            "--plan-key",
            str(plan),
            "--plan-path",
            str(plan),
            "--repo-root",
            str(caller_wt),
            "--plan-sha256",
            plan_sha,
            "--outcome",
            "no_new_proposals",
            "--error-count",
            "0",
            "--survivor-count",
            "0",
            "--transcript-step",
            "t.jsonl#L3",
            "--plan-id",
            "2026-12-07-e2e",
            "--worktree-slug",
            "sample",
            "--state-dir",
            str(state_dir),
        ],
        cwd=caller_wt,
        env=_clean_env(
            {
                MARKER_ENV: str(marker),
                "MISE_YES": "1",
                "MISE_AUTO_INSTALL": "0",
                "MISE_NOT_FOUND_AUTO_INSTALL": "0",
                "MISE_CONFIG_DIR": str(empty_cfg),
                "MISE_TRUSTED_CONFIG_PATHS": str(export),
                "MISE_IGNORED_CONFIG_PATHS": str(caller_wt),
                "DOTFILES_CALLER_DIR": str(caller_wt),
                "DOTFILES_TRUSTED_ROOT": str(export),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = orjson.loads(proc.stdout)
    assert payload["rc"] == 0
    assert marker.read_text(encoding="utf-8") == str(
        (export / "unix/home/.config/mise/lib/agy_learn/cli.py").resolve()
    )
    assert not (export / ".venv").exists()


def test_all_sibling_learn_tasks_resolve_caller_venv_in_readonly_export(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    export = _make_readonly_export(tmp_path, request)
    _main_repo, caller_wt = _make_caller_worktree(tmp_path, with_venv=True)
    state_dir = tmp_path / "state"
    out_md = tmp_path / "learning_proposal.md"
    expected_cli = str(
        (export / "unix/home/.config/mise/lib/agy_learn/cli.py").resolve()
    )

    def _run_task(
        task: str, usage_env: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        marker = tmp_path / f"marker_{task}_{len(usage_env)}.txt"
        proc = subprocess.run(
            ["bash", str(_task_script(export, task))],
            cwd=caller_wt,
            env=_clean_env(
                {
                    MARKER_ENV: str(marker),
                    "DOTFILES_CALLER_DIR": str(caller_wt),
                    "DOTFILES_TRUSTED_ROOT": str(export),
                    "usage_state_dir": str(state_dir),
                    **usage_env,
                }
            ),
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        assert proc.returncode == 0, f"{task} failed: {proc.stdout}\n{proc.stderr}"
        assert marker.read_text(encoding="utf-8") == expected_cli
        return proc

    prop = orjson.loads(
        _run_task(
            "propose",
            {
                "usage_dedup_key": "test:siblings",
                "usage_title": "Sibling check",
                "usage_summary": "Verify all learn siblings resolve caller venv",
                "usage_target_path": "AGENTS.md",
                "usage_tier": "rule",
                "usage_retention_class": "safety-invariant",
                "usage_transcript_step": "t.jsonl#L1",
            },
        ).stdout
    )
    pid = prop["proposal"]["proposal_id"]
    _run_task(
        "mark",
        {"usage_proposal_id": pid, "usage_status": "approved", "usage_notes": "ok"},
    )
    listed = orjson.loads(_run_task("list", {"usage_actionable_only": "true"}).stdout)
    assert [p["proposal_id"] for p in listed["proposals"]] == [pid]
    _run_task(
        "render-proposal",
        {"usage_out": str(out_md), "usage_repo": str(caller_wt)},
    )
    assert out_md.is_file()
    _run_task(
        "apply",
        {
            "usage_all_approved": "true",
            "usage_repo": str(caller_wt),
            "usage_proposal_md": str(out_md),
        },
    )
    heal = orjson.loads(
        _run_task(
            "heal",
            {"usage_check": "true", "usage_json": "true", "usage_repo": str(caller_wt)},
        ).stdout
    )
    assert heal["healthy"] is True
    _run_task("migrate", {"usage_apply": "false"})
    _run_task("migrate", {"usage_apply": "true"})
    assert not (export / ".venv").exists()


@pytest.mark.parametrize(
    ("task", "extra_env"),
    [
        ("apply", {"usage_all_approved": "true"}),
        ("heal", {"usage_check": "true", "usage_json": "true"}),
        ("list", {}),
        ("mark", {"usage_proposal_id": "prop-1", "usage_status": "shipped"}),
        ("migrate", {"usage_apply": "false"}),
        ("migrate", {"usage_apply": "true"}),
        (
            "propose",
            {
                "usage_dedup_key": "k",
                "usage_title": "t",
                "usage_summary": "s",
                "usage_target_path": "AGENTS.md",
                "usage_tier": "rule",
                "usage_retention_class": "safety-invariant",
                "usage_transcript_step": "t#1",
            },
        ),
        (
            "record-review",
            {
                "usage_plan_key": ".planning/p/task_plan.md",
                "usage_plan_sha256": "deadbeef",
                "usage_outcome": "no_new_proposals",
                "usage_transcript_step": "t#1",
            },
        ),
        ("render-proposal", {}),
    ],
)
def test_readonly_export_fails_closed_without_invoking_uv_when_no_venv_exists(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    task: str,
    extra_env: dict[str, str],
) -> None:
    export = _make_readonly_export(tmp_path, request)
    empty_caller = tmp_path / "empty-caller"
    empty_caller.mkdir()
    bin_dir = tmp_path / "fake-bin"
    uv_sentinel = tmp_path / "uv_invoked.txt"
    _make_fake_uv(bin_dir, uv_sentinel)
    state_dir = tmp_path / "state"
    assert not (Path(os.environ["HOME"]) / ".config/mise").exists()
    resolved_extra = dict(extra_env)
    if task == "render-proposal":
        resolved_extra["usage_out"] = str(tmp_path / "out.md")

    env = _clean_env(
        {
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "DOTFILES_CALLER_DIR": str(empty_caller),
            "usage_state_dir": str(state_dir),
            **resolved_extra,
        }
    )
    proc = subprocess.run(
        ["bash", str(_task_script(export, task))],
        cwd=empty_caller,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert not uv_sentinel.exists(), f"{task} invoked uv instead of failing closed"
    assert ".venv/bin/python" in proc.stderr or "existing .venv" in proc.stderr
    assert not (export / ".venv").exists()


def test_trusted_root_env_fails_closed_even_when_export_dir_is_writable(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    export = _make_readonly_export(tmp_path, request, read_only=False)
    empty_caller = tmp_path / "empty-caller"
    empty_caller.mkdir()
    bin_dir = tmp_path / "fake-bin"
    uv_sentinel = tmp_path / "uv_invoked.txt"
    _make_fake_uv(bin_dir, uv_sentinel)
    state_dir = tmp_path / "state"

    for task, extra in (
        (
            "record-review",
            {
                "usage_plan_key": ".planning/p/task_plan.md",
                "usage_plan_sha256": "deadbeef",
                "usage_outcome": "no_new_proposals",
                "usage_transcript_step": "t#1",
            },
        ),
        (
            "propose",
            {
                "usage_dedup_key": "k",
                "usage_title": "t",
                "usage_summary": "s",
                "usage_target_path": "AGENTS.md",
                "usage_tier": "rule",
                "usage_retention_class": "safety-invariant",
                "usage_transcript_step": "t#1",
            },
        ),
        ("mark", {"usage_proposal_id": "prop-1", "usage_status": "shipped"}),
    ):
        proc = subprocess.run(
            ["bash", str(_task_script(export, task))],
            cwd=empty_caller,
            env=_clean_env(
                {
                    "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                    "DOTFILES_CALLER_DIR": str(empty_caller),
                    "DOTFILES_TRUSTED_ROOT": str(export),
                    "usage_state_dir": str(state_dir),
                    **extra,
                }
            ),
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert not uv_sentinel.exists(), (
            f"{task} invoked uv under DOTFILES_TRUSTED_ROOT"
        )
        assert "refusing uv run" in proc.stderr


def test_normal_checkout_prefers_repo_venv_over_unrelated_target_repo_venv(
    tmp_path: Path,
) -> None:
    checkout = _copy_learn_tree(
        tmp_path / "checkout",
        with_cli_marker=False,
        with_minimal_mise_toml=False,
    )
    (checkout / ".venv").symlink_to(_active_venv_dir())

    target_repo = tmp_path / "other-py-repo"
    poison_py = target_repo / ".venv/bin/python"
    poison_py.parent.mkdir(parents=True)
    poison_py.write_text(
        "#!/bin/sh\necho POISONED_VENV >&2\nexit 99\n", encoding="utf-8"
    )
    poison_py.chmod(0o755)

    state_dir = tmp_path / "state"
    plan = target_repo / ".planning" / "2026-12-07-other" / "task_plan.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(
        "# Other\n\n### Phase 1: Do\n**Status:** complete\n", encoding="utf-8"
    )

    rec_proc = subprocess.run(
        ["bash", str(_task_script(checkout, "record-review"))],
        cwd=checkout,
        env=_clean_env(
            {
                "DOTFILES_CALLER_DIR": str(target_repo),
                "usage_plan_key": str(plan),
                "usage_plan_path": str(plan),
                "usage_repo_root": str(target_repo),
                "usage_plan_sha256": hashlib.sha256(plan.read_bytes()).hexdigest(),
                "usage_outcome": "no_new_proposals",
                "usage_transcript_step": "t#1",
                "usage_state_dir": str(state_dir),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert rec_proc.returncode == 0, rec_proc.stdout + rec_proc.stderr
    assert "POISONED_VENV" not in rec_proc.stderr

    heal_proc = subprocess.run(
        ["bash", str(_task_script(checkout, "heal"))],
        cwd=checkout,
        env=_clean_env(
            {
                "DOTFILES_CALLER_DIR": str(target_repo),
                "usage_check": "true",
                "usage_json": "true",
                "usage_repo": str(target_repo),
                "usage_state_dir": str(state_dir),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert heal_proc.returncode == 0, heal_proc.stdout + heal_proc.stderr
    assert "POISONED_VENV" not in heal_proc.stderr


def test_trusted_root_ignores_editable_worktree_venv_and_target_repo_venv(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    export = _make_readonly_export(tmp_path, request)
    _main_repo, caller_wt = _make_caller_worktree(tmp_path, with_venv=True)
    # Poison the editable caller worktree's own .venv/bin/python.
    wt_poison = caller_wt / ".venv/bin/python"
    wt_poison.parent.mkdir(parents=True)
    wt_poison.write_text("#!/bin/sh\necho WT_POISONED >&2\nexit 99\n", encoding="utf-8")
    wt_poison.chmod(0o755)

    # Poison an unrelated --repo / --repo-root target repo's .venv/bin/python.
    target_repo = tmp_path / "poison-target"
    tgt_poison = target_repo / ".venv/bin/python"
    tgt_poison.parent.mkdir(parents=True)
    tgt_poison.write_text(
        "#!/bin/sh\necho TGT_POISONED >&2\nexit 99\n", encoding="utf-8"
    )
    tgt_poison.chmod(0o755)

    state_dir = tmp_path / "state"
    marker = tmp_path / "trusted_marker.txt"
    expected_cli = str(
        (export / "unix/home/.config/mise/lib/agy_learn/cli.py").resolve()
    )

    plan = caller_wt / ".planning" / "2026-12-07-trusted" / "task_plan.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(
        "# Plan\n\n### Phase 1: Do\n**Status:** complete\n", encoding="utf-8"
    )

    rec_proc = subprocess.run(
        ["bash", str(_task_script(export, "record-review"))],
        cwd=caller_wt,
        env=_clean_env(
            {
                MARKER_ENV: str(marker),
                "DOTFILES_TRUSTED_ROOT": str(export),
                "DOTFILES_CALLER_DIR": str(caller_wt),
                "usage_plan_key": str(plan),
                "usage_plan_path": str(plan),
                "usage_repo_root": str(target_repo),
                "usage_plan_sha256": hashlib.sha256(plan.read_bytes()).hexdigest(),
                "usage_outcome": "no_new_proposals",
                "usage_transcript_step": "t#1",
                "usage_state_dir": str(state_dir),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert rec_proc.returncode == 0, rec_proc.stdout + rec_proc.stderr
    assert "WT_POISONED" not in rec_proc.stderr
    assert "TGT_POISONED" not in rec_proc.stderr
    assert marker.read_text(encoding="utf-8") == expected_cli

    heal_proc = subprocess.run(
        ["bash", str(_task_script(export, "heal"))],
        cwd=caller_wt,
        env=_clean_env(
            {
                MARKER_ENV: str(marker),
                "DOTFILES_TRUSTED_ROOT": str(export),
                "DOTFILES_CALLER_DIR": str(caller_wt),
                "usage_check": "true",
                "usage_json": "true",
                "usage_repo": str(target_repo),
                "usage_state_dir": str(state_dir),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert heal_proc.returncode == 0, heal_proc.stdout + heal_proc.stderr
    assert marker.read_text(encoding="utf-8") == expected_cli

    # If main_repo has NO .venv, DOTFILES_TRUSTED_ROOT must fail closed rather than touching wt or target .venv.
    no_venv_root = tmp_path / "no-venv-case"
    no_venv_root.mkdir()
    _main2, caller_wt2 = _make_caller_worktree(no_venv_root, with_venv=False)
    wt2_poison = caller_wt2 / ".venv/bin/python"
    wt2_poison.parent.mkdir(parents=True)
    wt2_poison.write_text(
        "#!/bin/sh\necho WT2_POISONED >&2\nexit 99\n", encoding="utf-8"
    )
    wt2_poison.chmod(0o755)

    safe_target = tmp_path / "safe-target-with-venv"
    safe_target.mkdir()
    (safe_target / ".venv").symlink_to(_active_venv_dir())

    fail_proc = subprocess.run(
        ["bash", str(_task_script(export, "record-review"))],
        cwd=caller_wt2,
        env=_clean_env(
            {
                "DOTFILES_TRUSTED_ROOT": str(export),
                "DOTFILES_CALLER_DIR": str(caller_wt2),
                "usage_plan_key": str(plan),
                "usage_plan_path": str(plan),
                "usage_repo_root": str(safe_target),
                "usage_plan_sha256": hashlib.sha256(plan.read_bytes()).hexdigest(),
                "usage_outcome": "no_new_proposals",
                "usage_transcript_step": "t#1",
                "usage_state_dir": str(state_dir),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert fail_proc.returncode == 1, fail_proc.stdout + fail_proc.stderr
    assert "WT2_POISONED" not in fail_proc.stderr
    assert "refusing uv run" in fail_proc.stderr


def test_trusted_root_resolves_owner_home_mise_symlink_venv(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    export = _make_readonly_export(tmp_path, request)
    owner_main = _copy_learn_tree(
        tmp_path / "owner-main",
        with_cli_marker=False,
        with_minimal_mise_toml=False,
    )
    (owner_main / ".venv").symlink_to(_active_venv_dir())
    owner_home = tmp_path / "owner-home"
    (owner_home / ".config").mkdir(parents=True)
    (owner_home / ".config/mise").symlink_to(owner_main / "unix/home/.config/mise")

    non_git_caller = tmp_path / "non-git-caller"
    caller_poison = non_git_caller / ".venv/bin/python"
    caller_poison.parent.mkdir(parents=True)
    caller_poison.write_text(
        "#!/bin/sh\necho CALLER_POISONED >&2\nexit 99\n", encoding="utf-8"
    )
    caller_poison.chmod(0o755)

    state_dir = tmp_path / "state"
    marker = tmp_path / "owner_marker.txt"
    expected_cli = str(
        (export / "unix/home/.config/mise/lib/agy_learn/cli.py").resolve()
    )

    proc = subprocess.run(
        ["bash", str(_task_script(export, "propose"))],
        cwd=non_git_caller,
        env=_clean_env(
            {
                MARKER_ENV: str(marker),
                "HOME": str(owner_home),
                "DOTFILES_TRUSTED_ROOT": str(export),
                "DOTFILES_CALLER_DIR": str(non_git_caller),
                "usage_dedup_key": "test:owner-home-mise",
                "usage_title": "Owner mise symlink",
                "usage_summary": "Resolve owner main venv via ~/.config/mise symlink",
                "usage_target_path": "AGENTS.md",
                "usage_tier": "rule",
                "usage_retention_class": "safety-invariant",
                "usage_transcript_step": "t#1",
                "usage_state_dir": str(state_dir),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CALLER_POISONED" not in proc.stderr
    assert marker.read_text(encoding="utf-8") == expected_cli


def test_readonly_export_prefers_caller_dir_over_unrelated_target_repo_venv(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    export = _make_readonly_export(tmp_path, request)
    _main_repo, caller_wt = _make_caller_worktree(tmp_path, with_venv=True)
    target_repo = tmp_path / "unrelated-target"
    tgt_poison = target_repo / ".venv/bin/python"
    tgt_poison.parent.mkdir(parents=True)
    tgt_poison.write_text(
        "#!/bin/sh\necho TARGET_POISONED >&2\nexit 99\n", encoding="utf-8"
    )
    tgt_poison.chmod(0o755)

    state_dir = tmp_path / "state"
    marker = tmp_path / "order_marker.txt"
    expected_cli = str(
        (export / "unix/home/.config/mise/lib/agy_learn/cli.py").resolve()
    )

    plan = target_repo / ".planning" / "2026-12-07-other" / "task_plan.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(
        "# Other\n\n### Phase 1: Do\n**Status:** complete\n", encoding="utf-8"
    )

    for task, extra in (
        (
            "heal",
            {
                "usage_check": "true",
                "usage_json": "true",
                "usage_repo": str(target_repo),
            },
        ),
        (
            "record-review",
            {
                "usage_plan_key": str(plan),
                "usage_plan_path": str(plan),
                "usage_repo_root": str(target_repo),
                "usage_plan_sha256": hashlib.sha256(plan.read_bytes()).hexdigest(),
                "usage_outcome": "no_new_proposals",
                "usage_transcript_step": "t#1",
            },
        ),
    ):
        proc = subprocess.run(
            ["bash", str(_task_script(export, task))],
            cwd=caller_wt,
            env=_clean_env(
                {
                    MARKER_ENV: str(marker),
                    "DOTFILES_CALLER_DIR": str(caller_wt),
                    "usage_state_dir": str(state_dir),
                    **extra,
                }
            ),
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "TARGET_POISONED" not in proc.stderr
        assert marker.read_text(encoding="utf-8") == expected_cli


def test_writable_uv_fallback_uses_runner_for_plan_error_ref_splitting(
    tmp_path: Path,
) -> None:
    checkout = _copy_learn_tree(
        tmp_path / "writable-checkout",
        with_cli_marker=False,
        with_minimal_mise_toml=False,
    )
    bin_dir = tmp_path / "fake-bin"
    uv_log = tmp_path / "uv_args.txt"
    bin_dir.mkdir(parents=True)
    fake_uv = bin_dir / "uv"
    real_venv_py = _active_venv_dir() / "bin/python"
    fake_uv.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{uv_log}"\n'
        "while [[ $# -gt 0 ]]; do\n"
        f'  if [[ $1 == "python" ]]; then shift; exec "{real_venv_py}" "$@"; fi\n'
        "  shift\n"
        "done\n"
        "exit 98\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    empty_caller = tmp_path / "empty-caller"
    empty_caller.mkdir()

    plan = checkout / ".planning" / "2026-12-07-uv-split" / "task_plan.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(
        "# Plan\n\n### Phase 1: Do\n**Status:** complete\n", encoding="utf-8"
    )

    proc = subprocess.run(
        ["bash", str(_task_script(checkout, "record-review"))],
        cwd=checkout,
        env=_clean_env(
            {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "DOTFILES_CALLER_DIR": str(empty_caller),
                "usage_plan_key": str(plan),
                "usage_plan_path": str(plan),
                "usage_plan_sha256": hashlib.sha256(plan.read_bytes()).hexdigest(),
                "usage_outcome": "no_new_proposals",
                "usage_error_count": "1",
                "usage_survivor_count": "0",
                "usage_transcript_step": "t#1",
                "usage_plan_error_ref": "'E1 first' 'E2 second'",
                "usage_notes": "Both errors already enforced cleanly by existing hk.pkl checks.",
                "usage_state_dir": str(tmp_path / "state"),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = uv_log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert all(f"--project {checkout.resolve()}" in line for line in lines)
    assert (
        orjson.loads(proc.stdout)["review"]["provenance"]["plan_error_ref"]
        == "E1 first; E2 second"
    )


def test_trusted_root_rejects_standalone_git_repo_forged_gitdir_and_ancestor_git(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    export = _make_readonly_export(tmp_path, request)
    state_dir = tmp_path / "state"

    # (a) Standalone git init repo as DOTFILES_CALLER_DIR with poisoned .venv must fail closed.
    standalone = tmp_path / "standalone-repo"
    standalone.mkdir()
    _git(standalone, "init", "-q", "-b", "main")
    _git(standalone, "commit", "-q", "--allow-empty", "-m", "init")
    s_poison = standalone / ".venv/bin/python"
    s_poison.parent.mkdir(parents=True)
    s_poison.write_text(
        "#!/bin/sh\necho STANDALONE_POISONED >&2\nexit 99\n", encoding="utf-8"
    )
    s_poison.chmod(0o755)
    plan = standalone / ".planning" / "2026-12-07-s" / "task_plan.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(
        "# Plan\n\n### Phase 1: Do\n**Status:** complete\n", encoding="utf-8"
    )

    standalone_proc = subprocess.run(
        ["bash", str(_task_script(export, "record-review"))],
        cwd=standalone,
        env=_clean_env(
            {
                "DOTFILES_TRUSTED_ROOT": str(export),
                "DOTFILES_CALLER_DIR": str(standalone),
                "usage_plan_key": str(plan),
                "usage_plan_path": str(plan),
                "usage_plan_sha256": hashlib.sha256(plan.read_bytes()).hexdigest(),
                "usage_outcome": "no_new_proposals",
                "usage_transcript_step": "t#1",
                "usage_state_dir": str(state_dir),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert standalone_proc.returncode == 1, (
        standalone_proc.stdout + standalone_proc.stderr
    )
    assert "STANDALONE_POISONED" not in standalone_proc.stderr
    assert "refusing uv run" in standalone_proc.stderr

    # (b) Forged .git file inside caller dir pointing into an evil subdir must fail closed.
    forged_caller = tmp_path / "forged-caller"
    forged_caller.mkdir()
    evil_git = forged_caller / ".evil-git"
    evil_git.mkdir()
    _git(evil_git, "init", "-q", "--bare")
    (forged_caller / ".git").write_text(f"gitdir: {evil_git}\n", encoding="utf-8")
    f_poison = forged_caller / ".venv/bin/python"
    f_poison.parent.mkdir(parents=True)
    f_poison.write_text(
        "#!/bin/sh\necho FORGED_POISONED >&2\nexit 99\n", encoding="utf-8"
    )
    f_poison.chmod(0o755)

    forged_proc = subprocess.run(
        ["bash", str(_task_script(export, "propose"))],
        cwd=forged_caller,
        env=_clean_env(
            {
                "DOTFILES_TRUSTED_ROOT": str(export),
                "DOTFILES_CALLER_DIR": str(forged_caller),
                "usage_dedup_key": "k",
                "usage_title": "t",
                "usage_summary": "s",
                "usage_target_path": "AGENTS.md",
                "usage_tier": "rule",
                "usage_retention_class": "safety-invariant",
                "usage_transcript_step": "t#1",
                "usage_state_dir": str(state_dir),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert forged_proc.returncode == 1, forged_proc.stdout + forged_proc.stderr
    assert "FORGED_POISONED" not in forged_proc.stderr
    assert "refusing uv run" in forged_proc.stderr

    # (c) A .git-less 0555 export nested inside an enclosing git repo must not walk up to parent .git.
    parent_git = tmp_path / "parent-with-git"
    parent_git.mkdir()
    _git(parent_git, "init", "-q", "-b", "main")
    _git(parent_git, "commit", "-q", "--allow-empty", "-m", "init")
    p_poison = parent_git / ".venv/bin/python"
    p_poison.parent.mkdir(parents=True)
    p_poison.write_text(
        "#!/bin/sh\necho ANCESTOR_POISONED >&2\nexit 99\n", encoding="utf-8"
    )
    p_poison.chmod(0o755)
    nested_export = _copy_learn_tree(
        parent_git / "nested" / "export",
        with_cli_marker=False,
        with_minimal_mise_toml=False,
    )
    _make_readonly_tree(nested_export)
    request.addfinalizer(lambda: _make_writable_tree(nested_export))

    empty_caller = tmp_path / "empty-caller"
    empty_caller.mkdir()
    nested_proc = subprocess.run(
        ["bash", str(_task_script(nested_export, "mark"))],
        cwd=empty_caller,
        env=_clean_env(
            {
                "DOTFILES_TRUSTED_ROOT": str(nested_export),
                "DOTFILES_CALLER_DIR": str(empty_caller),
                "usage_proposal_id": "prop-1",
                "usage_status": "shipped",
                "usage_state_dir": str(state_dir),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert nested_proc.returncode == 1, nested_proc.stdout + nested_proc.stderr
    assert "ANCESTOR_POISONED" not in nested_proc.stderr
    assert "refusing uv run" in nested_proc.stderr


def test_nontrusted_export_prefers_home_mise_symlink_over_unrelated_target_repo_venv(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    export = _make_readonly_export(tmp_path, request)
    owner_main = _copy_learn_tree(
        tmp_path / "owner-main",
        with_cli_marker=False,
        with_minimal_mise_toml=False,
    )
    (owner_main / ".venv").symlink_to(_active_venv_dir())
    owner_home = tmp_path / "owner-home"
    (owner_home / ".config").mkdir(parents=True)
    (owner_home / ".config/mise").symlink_to(owner_main / "unix/home/.config/mise")

    target_repo = tmp_path / "unrelated-target"
    tgt_poison = target_repo / ".venv/bin/python"
    tgt_poison.parent.mkdir(parents=True)
    tgt_poison.write_text(
        "#!/bin/sh\necho TARGET_POISONED >&2\nexit 99\n", encoding="utf-8"
    )
    tgt_poison.chmod(0o755)

    marker = tmp_path / "f7_marker.txt"
    expected_cli = str(
        (export / "unix/home/.config/mise/lib/agy_learn/cli.py").resolve()
    )

    proc = subprocess.run(
        ["bash", str(_task_script(export, "heal"))],
        cwd=tmp_path,
        env=_clean_env(
            {
                MARKER_ENV: str(marker),
                "HOME": str(owner_home),
                "usage_check": "true",
                "usage_json": "true",
                "usage_repo": str(target_repo),
                "usage_state_dir": str(tmp_path / "state"),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "TARGET_POISONED" not in proc.stderr
    assert marker.read_text(encoding="utf-8") == expected_cli
