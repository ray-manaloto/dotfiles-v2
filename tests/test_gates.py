"""Unit tests for schema-first AST, schema contract, and doctor prevention gates."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from tasks_py_loader import load_module

from mise_config_files import merged_config, project_config_paths


def _load_task_module(name: str):
    return load_module(name)


def test_schema_first_ast_bans_handwritten_dtos_and_allows_generated_and_ignore() -> (
    None
):
    ast_mod = _load_task_module("schema_first_ast")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bad_file = root / "pkg" / "bad.py"
        bad_file.parent.mkdir(parents=True)
        bad_file.write_text(
            "from dataclasses import dataclass\n"
            "from enum import StrEnum\n"
            "from pydantic import BaseModel\n"
            "@dataclass\nclass Foo:\n    x: int\n"
            "class Bar(BaseModel):\n    y: str\n"
            "class Baz(StrEnum):\n    A = 'a'\n",
            encoding="utf-8",
        )
        violations = ast_mod.check_file(bad_file, root)
        assert len(violations) == 3

        ignored_file = root / "pkg" / "ok_handle.py"
        ignored_file.write_text(
            "from dataclasses import dataclass\n"
            "@dataclass  # schema-first-ignore: runtime handle only\n"
            "class RuntimeHandle:\n    fd: int\n",
            encoding="utf-8",
        )
        assert ast_mod.check_file(ignored_file, root) == []

        gen_file = (
            root
            / "unix"
            / "home"
            / ".config"
            / "mise"
            / "lib"
            / "dotfiles_py"
            / "generated"
            / "models.py"
        )
        gen_file.parent.mkdir(parents=True)
        gen_file.write_text(
            "from pydantic import BaseModel\nclass M(BaseModel):\n    x: int\n",
            encoding="utf-8",
        )
        assert ast_mod.check_file(gen_file, root) == []

        sub_and_call = root / "pkg" / "bypass.py"
        sub_and_call.write_text(
            "from enum import Enum as AliasEnum\n"
            "from typing import TypedDict\n"
            "from pydantic import RootModel\n"
            "class R(RootModel[dict[str, int]]):\n    pass\n"
            "DynTD = TypedDict('DynTD', {'a': int})\n",
            encoding="utf-8",
        )
        bypass_errs = ast_mod.check_file(sub_and_call, root)
        assert len(bypass_errs) == 3


def test_schema_contract_check_rejects_missing_additional_properties_and_envelope() -> (
    None
):
    contract_mod = _load_task_module("schema_contract_check")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bad_schema = root / "schemas" / "bad.schema.json"
        bad_schema.parent.mkdir(parents=True)
        bad_schema.write_text(
            json.dumps(
                {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "$id": "https://dotfiles-v2.local/schemas/bad.schema.json",
                    "$defs": {
                        "BadResponse": {
                            "type": "object",
                            "required": ["ok"],
                            "properties": {"ok": {"type": "boolean"}},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        violations = contract_mod.check_schema_file(bad_schema, root)
        assert any("additionalProperties" in v for v in violations)
        assert any("missing required field `timestamp`" in v for v in violations)


def test_schema_contract_rejects_invalid_keywords_open_items_and_missing_defs(tmp_path):
    contract = _load_task_module("schema_contract_check")
    schema = {"$schema": contract.DRAFT_2020_12, "$id": "urn:example:test"}
    path = tmp_path / "common/envelope.schema.json"
    path.parent.mkdir()
    path.write_text(json.dumps(schema))
    assert any(
        "NanosecondTimestamp" in e for e in contract.check_schema_file(path, tmp_path)
    )
    for keywords, diagnostic in (
        ({"type": "invalid"}, "invalid Draft"),
        ({"$defs": {"detail": {"type": "object"}}}, "additionalProperties"),
        ({"type": "array", "items": {"type": "object"}}, "additionalProperties"),
    ):
        path = tmp_path / "items.schema.json"
        path.write_text(json.dumps({**schema, **keywords}))
        assert any(diagnostic in e for e in contract.check_schema_file(path, tmp_path))
    path.write_text(
        json.dumps(
            {**schema, "items": {"type": "object", "additionalProperties": False}}
        )
    )
    assert not contract.check_schema_file(path, tmp_path)


def _clean_git_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("GIT_"):
            env.pop(key, None)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["XDG_CONFIG_HOME"] = "/dev/null"
    env["HK"] = "0"
    return env


def test_doctor_checks_no_project_tools_and_pre_cutover_gate(monkeypatch) -> None:
    doc_mod = _load_task_module("doctor_checks")
    git_env = _clean_git_env()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        subprocess.run(
            ["git", "init", str(root)], env=git_env, check=True, capture_output=True
        )
        (root / "mise.toml").write_text(
            "[settings]\nexperimental = true\n", encoding="utf-8"
        )
        (root / "mise.local.toml").write_text(
            '[tools]\nruff = "0.17.6"\n', encoding="utf-8"
        )
        (root / "pyproject.toml").write_text(
            '[project]\nname = "x"\ndependencies = ["ruff"]\n[tool.uv]\npackage = true\n',
            encoding="utf-8",
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "add",
                "mise.toml",
                "mise.local.toml",
                "pyproject.toml",
            ],
            env=git_env,
            check=True,
            capture_output=True,
        )
        errs = doc_mod.check_no_project_tools(root)
        assert any("mise.local.toml" in e for e in errs)
        assert any("[tool.uv].package must be false" in e for e in errs)
        assert any("ruff" in e for e in errs)

        # Verify pre-cutover gate passes when ~/.config/mise is not yet symlinked to dotfiles-v2.
        fake_home = root / "home"
        (fake_home / ".config" / "mise").mkdir(parents=True)
        monkeypatch.delenv("CI", raising=False)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        host_errs, msg = doc_mod.check_host_option_a(root, strict_host=False)
        assert host_errs == []
        assert "PRE-CUTOVER" in msg

        # Strict mode fails when ~/.config/mise is not cut over.
        cfg_file = root / "unix" / "home" / ".config" / "mise" / "config.toml"
        cfg_file.parent.mkdir(parents=True)
        cfg_file.write_text("[tools]\n", encoding="utf-8")
        monkeypatch.setattr(
            doc_mod.subprocess,
            "check_output",
            lambda cmd, **_kw: "{}" if "ls" in cmd else "[]",
        )
        strict_errs, _ = doc_mod.check_host_option_a(root, strict_host=True)
        assert any("host-mise-parity" in e for e in strict_errs)
        assert os.path.isdir(fake_home)


@pytest.mark.parametrize(
    ("fragment", "content", "expected"),
    [
        ("mise/conf.d/tools.toml", '[tools]\nruff = "0.17.6"\n', "[tools]"),
        (
            "mise/conf.d/aliases.toml",
            '[tool_alias]\npython = "python@3.15"\n',
            "[tool_alias]",
        ),
    ],
)
def test_no_project_tools_checks_mise_conf_d_fragments(
    tmp_path: Path, fragment: str, content: str, expected: str
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    git_env = _clean_git_env()
    subprocess.run(
        ["git", "init", str(tmp_path)], env=git_env, check=True, capture_output=True
    )
    fragment_path = tmp_path / fragment
    fragment_path.parent.mkdir(parents=True)
    fragment_path.write_text(content, encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(tmp_path), "add", fragment],
        env=git_env,
        check=True,
        capture_output=True,
    )

    errors = doc_mod.check_no_project_tools(tmp_path)

    assert any(fragment in error and expected in error for error in errors), errors


@pytest.mark.parametrize(
    ("content", "diagnostic"),
    [
        (b'[tools\nhk = "2.15.0"\n', "line"),
        (b'[tools]\nhk = "2.15.0"\n\xff', "decode"),
    ],
)
def test_mise_lock_integrity_reports_bad_global_fragment(
    tmp_path: Path, content: bytes, diagnostic: str
) -> None:
    mise_dir = tmp_path / "unix/home/.config/mise"
    fragment = mise_dir / "conf.d/runtime/mise.toml"
    fragment.parent.mkdir(parents=True)
    fragment.write_bytes(content)
    (mise_dir / "config.toml").write_text("[tools]\n", encoding="utf-8")
    (mise_dir / "mise.lock").write_text("[tools]\n", encoding="utf-8")

    errors = _load_task_module("doctor_checks").check_mise_lock_integrity(tmp_path)

    assert len(errors) == 1
    assert "mise.lock cannot read global mise config" in errors[0]
    assert str(fragment) in errors[0]
    assert diagnostic.lower() in errors[0].lower()


def test_schema_contract_check_nested_composites_and_doctor_multi_lock_entries(
    monkeypatch,
) -> None:
    contract_mod = _load_task_module("schema_contract_check")
    doc_mod = _load_task_module("doctor_checks")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bad_schema = root / "schemas" / "nested.schema.json"
        bad_schema.parent.mkdir(parents=True)
        bad_schema.write_text(
            json.dumps(
                {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "$id": "https://dotfiles-v2.local/schemas/nested.schema.json",
                    "$defs": {
                        "Wrapper": {
                            "anyOf": [
                                {
                                    "type": ["object", "null"],
                                    "properties": {"a": {"type": "string"}},
                                },
                                {"type": "null"},
                            ]
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        errs = contract_mod.check_schema_file(bad_schema, root)
        assert any("anyOf[0]" in e and "additionalProperties" in e for e in errs)

        mise_dir = root / "unix" / "home" / ".config" / "mise"
        mise_dir.mkdir(parents=True)
        (mise_dir / "config.toml").write_text(
            '[tools]\n"github:microsoft/vcpkg-tool" = "2026-10-29"\n\n'
            '[settings]\nlockfile_platforms = ["macos-arm64", "linux-x64"]\n',
            encoding="utf-8",
        )
        (mise_dir / "mise.lock").write_text(
            '[[tools."github:microsoft/vcpkg-tool"]]\nversion = "2026-10-29"\n'
            '[tools."github:microsoft/vcpkg-tool"."platforms.macos-arm64"]\nurl = "https://example.com/mac"\n'
            '[[tools."github:microsoft/vcpkg-tool"]]\nversion = "2026-10-29"\n'
            '[tools."github:microsoft/vcpkg-tool"."platforms.linux-x64"]\nurl = "https://example.com/linux"\n',
            encoding="utf-8",
        )
        assert doc_mod.check_mise_lock_integrity(root) == []

        # Verify `mise dot status --json` object schema catches missing/differs/orphaned
        fake_home = root / "home"
        v2_mise = root / "dotfiles-v2" / "unix" / "home" / ".config" / "mise"
        v2_mise.mkdir(parents=True)
        (v2_mise / "config.toml").write_text("[tools]\n", encoding="utf-8")
        (fake_home / ".config").mkdir(parents=True)
        (fake_home / ".config" / "mise").symlink_to(v2_mise)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        # GitHub Actions sets CI=true, which makes check_host_option_a skip host checks.
        monkeypatch.delenv("CI", raising=False)

        tasks_json = json.dumps(
            [
                {
                    "name": f"roll:{s}",
                    "source": str(v2_mise / "tasks" / "roll" / s),
                }
                for s in ("snapshot", "restart", "stop", "start", "verify", "self")
            ]
        )
        dot_json = json.dumps(
            {
                "files": [
                    {"target": "~/.zshrc", "state": "missing"},
                    {"target": "~/.zshenv", "state": "tracked"},
                ],
                "orphaned": [],
            }
        )
        monkeypatch.setattr(
            doc_mod.subprocess,
            "check_output",
            lambda cmd, **_kw: tasks_json if "tasks" in cmd else dot_json,
        )
        host_errs, _ = doc_mod.check_host_option_a(
            root / "dotfiles-v2", strict_host=True
        )
        assert any(
            "host-dotfiles-status: ~/.zshrc state=missing" in e for e in host_errs
        )
        assert not any("~/.zshenv" in e for e in host_errs)


def _init_git_repo_with_worktree(
    tmp_path: Path, env: dict[str, str]
) -> tuple[Path, Path]:
    main_repo = tmp_path / "dotfiles-v2"
    main_repo.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "-b", "main", str(main_repo)],
        env=env,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(main_repo), "config", "user.name", "Test"],
        env=env,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(main_repo), "config", "user.email", "t@example.invalid"],
        env=env,
        check=True,
        capture_output=True,
    )
    (main_repo / "unix" / "home" / ".config" / "mise").mkdir(parents=True)
    (main_repo / "unix" / "home" / ".config" / "mise" / "config.toml").write_text(
        "[tools]\n", encoding="utf-8"
    )
    subprocess.run(
        ["git", "-C", str(main_repo), "add", "."],
        env=env,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(main_repo), "commit", "-m", "init"],
        env=env,
        check=True,
        capture_output=True,
    )
    wt_repo = tmp_path / "dotfiles-v2-other-wt"
    subprocess.run(
        [
            "git",
            "-C",
            str(main_repo),
            "worktree",
            "add",
            "-b",
            "wt/other-wt",
            str(wt_repo),
            "HEAD",
        ],
        env=env,
        check=True,
        capture_output=True,
    )
    return main_repo, wt_repo


def test_sanctioned_path_inspects_intermediate_links_before_dotdot(
    tmp_path, monkeypatch
):
    check = _load_task_module("sanctioned_path")
    (tmp_path / "middle").mkdir()
    (tmp_path / "safe").mkdir()
    (tmp_path / "safe/mise").touch()
    entry = tmp_path / "entry"
    entry.symlink_to("middle/hop")
    hop = tmp_path / "middle/hop"
    hop.symlink_to("../safe")
    lstat = Path.lstat
    owner = {}

    def info(path):
        return SimpleNamespace(st_mode=lstat(path).st_mode, st_uid=owner.get(path, 0))

    monkeypatch.setattr(Path, "lstat", info)
    monkeypatch.setattr(os, "access", lambda path, mode: mode == os.X_OK)
    check.inspect_path(entry / "mise")
    owner[hop] = 501
    with pytest.raises(ValueError, match="owned by uid 501"):
        check.inspect_path(entry / "mise")
    owner.clear()
    hop.unlink()
    hop.symlink_to(entry)
    with pytest.raises(ValueError, match="too many symbolic links"):
        check.inspect_path(entry / "mise")


def test_strict_host_rejects_dangling_and_worktree_symlinks(monkeypatch) -> None:
    doc_mod = _load_task_module("doctor_checks")
    git_env = _clean_git_env()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        main_repo, wt_repo = _init_git_repo_with_worktree(tmp_path, git_env)
        fake_home = tmp_path / "home"
        (fake_home / ".config").mkdir(parents=True)
        monkeypatch.delenv("CI", raising=False)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        real_check_output = subprocess.check_output
        monkeypatch.setattr(
            doc_mod.subprocess,
            "check_output",
            lambda cmd, **_kw: (
                real_check_output(cmd, env=git_env, text=True)
                if cmd[0] == "git"
                else (
                    json.dumps(
                        [
                            {
                                "name": f"roll:{s}",
                                "source": str(
                                    main_repo
                                    / "unix"
                                    / "home"
                                    / ".config"
                                    / "mise"
                                    / "tasks"
                                    / "roll"
                                    / s
                                ),
                            }
                            for s in (
                                "snapshot",
                                "restart",
                                "stop",
                                "start",
                                "verify",
                                "self",
                            )
                        ]
                    )
                    if "tasks" in cmd
                    else "{}"
                )
            ),
        )

        # 1. Dangling symlink rejected
        mise_link = fake_home / ".config" / "mise"
        mise_link.symlink_to(tmp_path / "missing-target")
        dangling_errs, _ = doc_mod.check_host_option_a(wt_repo, strict_host=True)
        assert any("host-mise-parity" in e for e in dangling_errs)

        # 2. Linked worktree symlink rejected
        mise_link.unlink()
        mise_link.symlink_to(wt_repo / "unix" / "home" / ".config" / "mise")
        wt_errs, _ = doc_mod.check_host_option_a(wt_repo, strict_host=True)
        assert any("host-mise-parity" in e for e in wt_errs)

        # 3. Exact main_root/unix/home/.config/mise passes even when invoked from wt_repo
        mise_link.unlink()
        mise_link.symlink_to(main_repo / "unix" / "home" / ".config" / "mise")
        ok_errs, _ = doc_mod.check_host_option_a(wt_repo, strict_host=True)
        assert not any("host-mise-parity" in e for e in ok_errs), ok_errs


def test_tier1_tier2_offline_gates_catch_regressions(monkeypatch) -> None:
    doc_mod = _load_task_module("doctor_checks")
    repo_root = Path(__file__).resolve().parents[1]

    # Live repo passes all offline checks
    assert doc_mod.check_dockerignore_secret_guard(repo_root) == []
    assert doc_mod.check_git_index_locks(repo_root, now=0.0) == []  # invariant only
    assert doc_mod.check_mise_version_parity(repo_root) == []
    assert doc_mod.check_config_hygiene(repo_root) == []
    assert doc_mod.check_usage_lint(repo_root) == []
    assert doc_mod.check_pitchfork_config(repo_root) == []

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # .dockerignore guard catches missing/misordered exclusions
        (root / ".dockerignore").write_text(
            "*\n**/*.local.*\n!unix/home/.config/mise/**\n", encoding="utf-8"
        )
        d_errs = doc_mod.check_dockerignore_secret_guard(root)
        assert any("must appear after" in e for e in d_errs)
        assert any("**/__pycache__" in e for e in d_errs)

        exclusions = (
            "**/*.local.*\n**/__pycache__\n**/__pycache__/**\n**/*.pyc\n**/.DS_Store\n"
        )
        reopened = exclusions + "!unix/home/**\n"
        (root / ".dockerignore").write_text(reopened)
        assert doc_mod.check_dockerignore_secret_guard(root)
        (root / ".dockerignore").write_text(reopened + exclusions)
        assert not doc_mod.check_dockerignore_secret_guard(root)

        # mise-version-parity catches skew
        (root / "docker" / "ubuntu").mkdir(parents=True)
        (root / "docker" / "ubuntu" / "Dockerfile").write_text(
            "FROM ghcr.io/jdx/mise:2026.11.14@sha256:0000 AS mise\n", encoding="utf-8"
        )
        (root / "mise.toml").write_text(
            'min_version = "2026.11.16"\n', encoding="utf-8"
        )
        v_errs = doc_mod.check_mise_version_parity(root)
        assert any(
            "docker/ubuntu/Dockerfile=2026.11.14 is below the floor (min_version) 2026.11.16"
            in e
            for e in v_errs
        )
        # A literal pin ahead of the floor is valid: the floor trails the binary.
        (root / "mise.toml").write_text(
            'min_version = "2026.11.12"\n', encoding="utf-8"
        )
        assert doc_mod.check_mise_version_parity(root) == []

        # pc:up and vm:up must pipe host:mise-install and carry no pin or installer of their own;
        # a CI mise-action pin below the floor is reported.
        (root / "mise.toml").write_text(
            'min_version = "2026.11.14"\n', encoding="utf-8"
        )
        callers = {
            "tasks/pc/up": 'packslip install x\nbash -s -- "$f" <"$d/tasks/host/mise-install"\n',
            "tasks/vm/up": 'export MISE_VER="2026.11.14"\n# tasks/host/mise-install\n',
        }
        task = root / "unix/home/.config/mise/tasks/host/mise-install"
        task.parent.mkdir(parents=True)
        task.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        for rel, body in callers.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(body, encoding="utf-8")
        (root / ".github" / "workflows").mkdir(parents=True)
        (root / ".github" / "workflows" / "ci.yml").write_text(
            "      - uses: jdx/mise-action@abc  # v5\n        with:\n          version: 2026.11.13\n",
            encoding="utf-8",
        )
        p_errs = doc_mod.check_mise_version_parity(root)
        assert any(
            "tasks/vm/up carries its own mise pin or installer (export MISE_VER=)" in e
            for e in p_errs
        )
        assert any(
            "tasks/pc/up carries its own mise pin or installer (packslip install)" in e
            for e in p_errs
        )
        # A comment naming the task is not a call.
        assert any(
            "tasks/vm/up does not pipe unix/home/.config/mise/tasks/host/mise-install"
            in e
            for e in p_errs
        )
        assert not any("tasks/pc/up does not pipe" in e for e in p_errs)
        assert any(
            ".github/workflows/ci.yml:1=2026.11.13 is below the floor" in e
            for e in p_errs
        )
        # mise-action's min_version is required and is a floor like min_version in the configs (#1047).
        assert any(
            "ci.yml:1 uses jdx/mise-action without `min_version:`" in e for e in p_errs
        )
        (root / ".github" / "workflows" / "ci.yml").write_text(
            "      - uses: jdx/mise-action@abc  # v5\n        with:\n          version: 2026.11.14\n"
            "          min_version: 2026.11.13\n",
            encoding="utf-8",
        )
        assert any(
            "floor skew detected" in e and "ci.yml:1 min_version=2026.11.13" in e
            for e in doc_mod.check_mise_version_parity(root)
        )
        # A missing task with callers present fails; it is never a skip.
        task.unlink()
        assert any(
            "tasks/host/mise-install is gone" in e
            for e in doc_mod.check_mise_version_parity(root)
        )
        task.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        for rel in (*callers, ".github/workflows/ci.yml"):
            (root / rel).unlink()
        assert any(
            "tasks/pc/up is gone" in e for e in doc_mod.check_mise_version_parity(root)
        )
        shutil.rmtree(root / "unix")

        # pc:doctor must derive the minimum mise from the floor, and the skill prose is a pin site.
        (root / "tasks" / "pc" / "doctor").write_text(
            "[[ $(mise --version) == 2026.11.14\\ * ]]\n", encoding="utf-8"
        )
        assert any(
            "tasks/pc/doctor hardcodes a mise version" in e
            for e in doc_mod.check_mise_version_parity(root)
        )
        derive = 'expected=$(mise config get --file "$d/config.toml" min_version)\n'
        # Exporting EXPECTED_MISE_VER without comparing it is not enough.
        (root / "tasks" / "pc" / "doctor").write_text(
            derive + "printf 'export EXPECTED_MISE_VER=%q\\n' \"$expected\"\n",
            encoding="utf-8",
        )
        must = "must check `mise --version` is at least EXPECTED_MISE_VER"
        assert any(must in e for e in doc_mod.check_mise_version_parity(root))
        # A comment, an exact-equality compare (it would flag a pc ahead of the floor) or a missing
        # derivation must not satisfy the gate.
        for body in (
            '# is-at-least "$EXPECTED_MISE_VER" "$(mise --version)"\n'
            "# printf 'export EXPECTED_MISE_VER=%q\\n' x\n"
            "# " + derive,
            derive + "printf 'export EXPECTED_MISE_VER=%q\\n' \"$expected\"\n"
            '[[ $(mise --version) == "${EXPECTED_MISE_VER:?}"\\ * ]]\n',
            "printf 'export EXPECTED_MISE_VER=%q\\n' \"$x\"\n"
            'is-at-least "${EXPECTED_MISE_VER:?}" "${$(mise --version)%% *}"\n',
        ):
            (root / "tasks" / "pc" / "doctor").write_text(body, encoding="utf-8")
            assert any(must in e for e in doc_mod.check_mise_version_parity(root))
        (root / "tasks" / "pc" / "doctor").write_text(
            derive + "printf 'export EXPECTED_MISE_VER=%q\\n' \"$expected\"\n"
            'is-at-least "${EXPECTED_MISE_VER:?}" "${$(mise --version)%% *}"\n',
            encoding="utf-8",
        )
        assert not any(
            "hardcodes" in e or "must check" in e
            for e in doc_mod.check_mise_version_parity(root)
        )
        skill = root / "unix" / "home" / ".agents" / "skills" / "mise-bootstrap-ops"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("copy mise 2026.11.13 here\n", encoding="utf-8")
        assert any(
            "mise-bootstrap-ops/SKILL.md (2026.11.13)" in e
            for e in doc_mod.check_mise_version_parity(root)
        )
        (skill / "SKILL.md").unlink()

        # The workflow scanner reads the step's own with.version in any key order.
        scan = doc_mod._mise_action_with_version
        with_first = [
            "      - with:",
            "          version: 2026.11.14",
            "        uses: jdx/mise-action@abc",
        ]
        assert scan(with_first, 2) == "2026.11.14"
        env_decoy = [
            "      - uses: jdx/mise-action@abc",
            "        env:",
            "          version: 2026.11.14",
            "        with:",
            "          version: 2026.11.13",
        ]
        assert scan(env_decoy, 0) == "2026.11.13"
        next_step = [
            "      - name: mise",
            "        uses: jdx/mise-action@abc",
            "      - run: echo",
            "        with:",
            "          version: 2026.11.14",
        ]
        assert scan(next_step, 1) is None

        # config-hygiene catches non-canonical short name (with zero opt-out exceptions across config*.toml),
        # missing prerelease, programs.json, and raw .. traversal
        mise_dir = root / "unix" / "home" / ".config" / "mise"
        mise_dir.mkdir(parents=True)
        (mise_dir / "config.toml").write_text(
            "[tools]\n"
            '"aqua:FiloSottile/age" = "1.3.2"\n'
            "# Keep aqua backend explicitly\n"
            '"aqua:oxc-project/oxc/oxfmt" = "0.80.0"\n'
            '"aqua:anchore/syft" = "1.57.2"\n'
            '"npm:zcode-app-cli" = "3.18.2-48"\n\n'
            "[dotfiles]\n"
            '"~/.zshenv" = { source = "../../.zshenv", mode = "symlink" }\n',
            encoding="utf-8",
        )
        (mise_dir / "config.macos.toml").write_text(
            '[settings]\nparanoid = ["config"]\n\n'
            '[tools]\n"aqua:sharkdp/bat[exe=bat]" = "0.26.1"\noxfmt = "0.80.0-rc.1"\n',
            encoding="utf-8",
        )
        prog_dir = root / "unix" / "home" / ".config" / "herdr-app"
        prog_dir.mkdir(parents=True)
        (prog_dir / "programs.json").write_text(
            json.dumps({"programs": {"codex": {"run": ["codex"]}}}), encoding="utf-8"
        )
        monkeypatch.setattr(
            doc_mod,
            "_load_mise_registry_map",
            lambda: {
                "aqua:filosottile/age": ("age", ["aqua:FiloSottile/age"]),
                "npm:oxfmt": ("oxfmt", ["npm:oxfmt", "aqua:oxc-project/oxc/oxfmt"]),
                "aqua:oxc-project/oxc/oxfmt": (
                    "oxfmt",
                    ["npm:oxfmt", "aqua:oxc-project/oxc/oxfmt"],
                ),
                "aqua:anchore/syft": ("syft", ["aqua:anchore/syft"]),
                "aqua:sharkdp/bat": ("bat", ["aqua:sharkdp/bat"]),
            },
        )
        c_errs = doc_mod.check_config_hygiene(root)
        assert any(
            "config.toml: use canonical mise registry short name `age`" in e
            for e in c_errs
        )
        assert any(
            "config.toml: use canonical mise registry short name `oxfmt`" in e
            for e in c_errs
        )
        assert any(
            "config.toml: use canonical mise registry short name `syft`" in e
            for e in c_errs
        )
        assert any(
            "config.macos.toml: use canonical mise registry short name `bat`" in e
            for e in c_errs
        )
        assert any(
            "config.macos.toml: hyphenated npm tool `oxfmt` (0.80.0-rc.1) must set `prerelease = true`"
            in e
            for e in c_errs
        )
        assert any("prerelease = true" in e and "zcode-app-cli" in e for e in c_errs)
        assert any("raw parent traversal" in e for e in c_errs)
        assert any("must invoke ['codex', '--no-daemon']" in e for e in c_errs)
        assert any("config.macos.toml: remove [settings] paranoid" in e for e in c_errs)
        assert not any("config.toml: remove [settings] paranoid" in e for e in c_errs)


def test_check_mise_lock_integrity_accepts_canonical_npm_registry_tool() -> None:
    doc_mod = _load_task_module("doctor_checks")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        mise_dir = root / "unix" / "home" / ".config" / "mise"
        lock_pkg_dir = mise_dir / "locks" / "oxfmt" / "0.80.0"
        lock_pkg_dir.mkdir(parents=True)
        for fname in ("package.json", "aube-lock.yaml"):
            fpath = lock_pkg_dir / fname
            fpath.write_text("{}\n", encoding="utf-8")
            fpath.chmod(0o644)

        (mise_dir / "config.toml").write_text(
            '[tools]\noxfmt = "0.80.0"\n\n'
            '[settings]\nlockfile_platforms = ["macos-arm64"]\n',
            encoding="utf-8",
        )
        (mise_dir / "mise.lock").write_text(
            "[[tools.oxfmt]]\n"
            'version = "0.80.0"\n'
            'aube = { path = "locks/oxfmt/0.80.0", digest = "sha256:deadbeef" }\n'
            'backend = "npm:oxfmt"\n'
            'specifiers = ["0.80.0"]\n',
            encoding="utf-8",
        )
        (mise_dir / "mise.lock").chmod(0o644)
        assert doc_mod.check_mise_lock_integrity(root) == []

        (lock_pkg_dir / "aube-lock.yaml").unlink()
        missing_errs = doc_mod.check_mise_lock_integrity(root)
        assert any("aube-lock.yaml" in e for e in missing_errs)


def test_mise_lock_integrity_reads_env_lock_aube_sidecars(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An npm tool in an env lock keeps its sidecar under locks/mise.<env>/<tool>/<version>."""
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setattr(doc_mod, "_load_mise_registry_map", lambda: {})
    mise_dir = tmp_path / "unix/home/.config/mise"
    sidecar = mise_dir / "locks/mise.container/npm-tool/1.0.0~abc"
    sidecar.mkdir(parents=True)
    for fname in ("package.json", "aube-lock.yaml"):
        (sidecar / fname).write_text("{}\n", encoding="utf-8")
        (sidecar / fname).chmod(0o644)
    (mise_dir / "config.toml").write_text(
        '[settings]\nlockfile_platforms = ["macos-arm64"]\n', encoding="utf-8"
    )
    (mise_dir / "config.container.toml").write_text(
        '[tools."npm:tool"]\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (mise_dir / "mise.lock").write_text("", encoding="utf-8")
    (mise_dir / "mise.lock").chmod(0o644)
    env_lock = mise_dir / "mise.container.lock"

    def write_env_lock(path: str) -> None:
        env_lock.write_text(
            '[[tools."npm:tool"]]\nversion = "1.0.0"\n'
            f'aube = {{ path = "{path}", digest = "sha256:00" }}\n',
            encoding="utf-8",
        )
        env_lock.chmod(0o644)

    write_env_lock("locks/mise.container/npm-tool/1.0.0~abc")
    assert doc_mod.check_mise_lock_integrity(tmp_path) == []

    write_env_lock("../../../../../outside")
    errs = doc_mod.check_mise_lock_integrity(tmp_path)
    assert any("aube.path escapes repository root" in e for e in errs)
    assert any(
        "Unreferenced npm lock directory" in e and "mise.container/npm-tool" in e
        for e in errs
    )

    env_lock.write_text('[[tools."npm:tool"]]\nversion = "1.0.0"\n', encoding="utf-8")
    errs = doc_mod.check_mise_lock_integrity(tmp_path)
    assert any("mise.container.lock missing aube.path for npm:tool" in e for e in errs)

    write_env_lock("locks/mise.container/../npm-tool")
    errs = doc_mod.check_mise_lock_integrity(tmp_path)
    assert any("must be locks/mise.container/<tool>/<version>" in e for e in errs)

    write_env_lock("locks/mise.other/npm-tool/1.0.0~abc")
    errs = doc_mod.check_mise_lock_integrity(tmp_path)
    assert any("must be locks/mise.container/<tool>/<version>" in e for e in errs)

    write_env_lock("locks/mise.container/npm-tool/1.0.0~abc")
    (sidecar / "aube-lock.yaml").unlink()
    errs = doc_mod.check_mise_lock_integrity(tmp_path)
    assert any("aube-lock.yaml referenced by mise.container.lock" in e for e in errs)


def test_mise_lock_integrity_refuses_linked_env_sidecars_and_name_only_namespaces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A link never stands in for an env-lock sidecar, and locks/mise.<x> is an env namespace only when its lock exists."""
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setattr(doc_mod, "_load_mise_registry_map", lambda: {})
    mise_dir = tmp_path / "unix/home/.config/mise"
    real = mise_dir / "locks/npm-real/1.0.0"
    real.mkdir(parents=True)
    for fname in ("package.json", "aube-lock.yaml"):
        (real / fname).write_text("{}\n", encoding="utf-8")
        (real / fname).chmod(0o644)
    (mise_dir / "config.toml").write_text(
        '[settings]\nlockfile_platforms = ["macos-arm64"]\n', encoding="utf-8"
    )
    (mise_dir / "config.container.toml").write_text(
        '[tools."npm:tool"]\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (mise_dir / "mise.lock").write_text("", encoding="utf-8")
    (mise_dir / "mise.lock").chmod(0o644)
    env_lock = mise_dir / "mise.container.lock"
    env_lock.write_text(
        '[[tools."npm:tool"]]\nversion = "1.0.0"\n'
        'aube = { path = "locks/mise.container/npm-tool/1.0.0", digest = "sha256:00" }\n',
        encoding="utf-8",
    )
    env_lock.chmod(0o644)
    pkg = mise_dir / "locks/mise.container/npm-tool"
    pkg.mkdir(parents=True)
    # A linked version directory pointing at another real sidecar in the repository.
    (pkg / "1.0.0").symlink_to(real)
    errs = doc_mod.check_mise_lock_integrity(tmp_path)
    assert any("goes through a link" in e for e in errs), errs

    # A real directory whose required files are links.
    (pkg / "1.0.0").unlink()
    (pkg / "1.0.0").mkdir()
    for fname in ("package.json", "aube-lock.yaml"):
        (pkg / "1.0.0" / fname).symlink_to(real / fname)
    errs = doc_mod.check_mise_lock_integrity(tmp_path)
    assert any("Missing or linked" in e and "package.json" in e for e in errs), errs

    for fname in ("package.json", "aube-lock.yaml"):
        (pkg / "1.0.0" / fname).unlink()
        (pkg / "1.0.0" / fname).write_text("{}\n", encoding="utf-8")
        (pkg / "1.0.0" / fname).chmod(0o644)
    errs = doc_mod.check_mise_lock_integrity(tmp_path)
    assert not any("mise.container" in e for e in errs), errs

    # An unreferenced flat package named like an env namespace (npm:mise.example) is still an orphan.
    flat = mise_dir / "locks/mise.example/1.0.0"
    flat.mkdir(parents=True)
    (flat / "package.json").write_text("{}\n", encoding="utf-8")
    (flat / "package.json").chmod(0o644)
    errs = doc_mod.check_mise_lock_integrity(tmp_path)
    assert any(
        "Unreferenced npm lock directory" in e and e.endswith("mise.example/1.0.0")
        for e in errs
    ), errs


def test_mise_lock_integrity_reads_flat_and_folder_global_fragments(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setattr(doc_mod, "_load_mise_registry_map", lambda: {})
    mise_dir = tmp_path / "unix/home/.config/mise"
    folder = mise_dir / "conf.d/runtime"
    folder.mkdir(parents=True)
    (mise_dir / "config.toml").write_text(
        '[settings]\nlockfile_platforms = ["macos-arm64"]\n', encoding="utf-8"
    )
    (mise_dir / "conf.d/tools.toml").write_text(
        '[tools]\nripgrep = "14.1.0"\n', encoding="utf-8"
    )
    (folder / "mise.toml").write_text('[tools]\nuv = "0.9.22"\n', encoding="utf-8")
    (mise_dir / "mise.lock").write_text(
        '[[tools.ripgrep]]\nversion = "14.1.0"\n'
        '[tools.ripgrep."platforms.macos-arm64"]\nurl = "https://example.invalid/ripgrep"\n'
        '[[tools.uv]]\nversion = "0.9.22"\n'
        '[tools.uv."platforms.macos-arm64"]\nurl = "https://example.invalid/uv"\n',
        encoding="utf-8",
    )

    assert doc_mod.check_mise_lock_integrity(tmp_path) == []


def test_mise_lock_integrity_reports_helper_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    mise_dir = tmp_path / "unix/home/.config/mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text("[tools]\n", encoding="utf-8")
    (mise_dir / "mise.lock").write_text("[tools]\n", encoding="utf-8")

    class BrokenReader:
        @staticmethod
        def global_config(_path: Path) -> dict[str, object]:
            raise ValueError("invalid section type in conf.d/bad.toml")

    monkeypatch.setattr(doc_mod, "_mise_config_files", lambda: BrokenReader)

    errors = doc_mod.check_mise_lock_integrity(tmp_path)

    assert len(errors) == 1
    assert "cannot read global mise config" in errors[0]
    assert "conf.d/bad.toml" in errors[0]


def test_host_mise_parity_reports_shared_reader_value_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setattr(doc_mod, "_live_host_skipped", lambda: False)
    mise_dir = tmp_path / "unix/home/.config/mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text("[tools]\n", encoding="utf-8")
    monkeypatch.setattr(
        doc_mod,
        "_is_dotfiles_v2_mise_cutover",
        lambda _home, repo_root=None: (True, mise_dir),
    )

    class BrokenReader:
        @staticmethod
        def global_config(_path: Path) -> dict[str, object]:
            raise ValueError("invalid section type in conf.d/bad.toml")

    monkeypatch.setattr(doc_mod, "_mise_config_files", lambda: BrokenReader)

    errors, message = doc_mod.check_host_option_a(tmp_path, strict_host=True)

    assert "cannot read global mise config" in errors[0]
    assert "conf.d/bad.toml" in errors[0]
    assert message == ""


def test_host_mise_parity_reads_tool_pins_from_folder_fragment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setattr(doc_mod, "_live_host_skipped", lambda: False)
    mise_dir = tmp_path / "unix/home/.config/mise"
    fragment = mise_dir / "conf.d/runtime/mise.toml"
    fragment.parent.mkdir(parents=True)
    (mise_dir / "config.toml").write_text("[settings]\n", encoding="utf-8")
    fragment.write_text('[tools]\nuv = {version = "0.9.22", os = ["macos/arm64"]}\n')

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(
        doc_mod,
        "_is_dotfiles_v2_mise_cutover",
        lambda _home, repo_root=None: (True, mise_dir),
    )
    monkeypatch.setattr(doc_mod, "_main_checkout_root", lambda _repo: tmp_path)
    monkeypatch.setattr(doc_mod, "_current_mise_os", lambda: "macos")
    monkeypatch.setattr(doc_mod.platform, "machine", lambda: "aarch64")
    tool_state = {"uv": [{"active": True, "requested_version": "0.9.22"}]}
    dotfiles_state = {"files": [{"state": "tracked"}]}
    monkeypatch.setattr(
        doc_mod.subprocess,
        "check_output",
        lambda cmd, **_kw: json.dumps(tool_state if "ls" in cmd else dotfiles_state),
    )

    errors, _ = doc_mod.check_host_option_a(tmp_path, strict_host=True)

    assert not errors
    for dotfiles_state in (
        [],
        {"files": []},
        {"files": [], "edits": [], "orphaned": []},
        {"files": [{}]},
        {"edits": [{"state": "applied"}], "orphaned_changed": [{"target": "x"}]},
        {"edits": None},
    ):
        assert doc_mod.check_host_option_a(tmp_path, strict_host=True)[0], (
            dotfiles_state
        )
    dotfiles_state = {"edits": [{"state": "applied"}]}
    assert not doc_mod.check_host_option_a(tmp_path, strict_host=True)[0]
    tool_state = []
    assert (
        "expected an object"
        in doc_mod.check_host_option_a(tmp_path, strict_host=True)[0][0]
    )
    tool_state = {}
    errors, _ = doc_mod.check_host_option_a(tmp_path, strict_host=True)

    assert any("missing global tool uv@0.9.22" in error for error in errors), errors

    # Only an active profile's explicit exclusion exempts a missing pin.
    (mise_dir / "config.pc.toml").write_text('[settings]\ndisable_tools = ["uv"]\n')
    monkeypatch.setenv("MISE_ENV", "linux,pc")
    errors, _ = doc_mod.check_host_option_a(tmp_path, strict_host=True)
    assert not errors
    monkeypatch.setenv("MISE_ENV", "linux,container")
    errors, _ = doc_mod.check_host_option_a(tmp_path, strict_host=True)
    assert any("missing global tool uv@0.9.22" in error for error in errors)


def test_live_host_gates_ci_skip_and_mise_audit_fixable(monkeypatch) -> None:
    doc_mod = _load_task_module("doctor_checks")
    repo_root = Path(__file__).resolve().parents[1]

    # CI skips live host runtime assertions cleanly
    monkeypatch.setenv("CI", "1")
    assert doc_mod.check_mise_doctor_clean()[0] == []
    assert doc_mod.check_host_hygiene(repo_root)[0] == []
    assert doc_mod.check_mise_binary_integrity(repo_root)[0] == []

    # mise-doctor-clean fails on warnings even when rc=0
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(
        doc_mod.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            args=a[0],
            returncode=0,
            stdout=json.dumps({"errors": None, "warnings": ["PATH order warning"]}),
            stderr="",
        ),
    )
    doc_errs, _ = doc_mod.check_mise_doctor_clean()
    assert any("PATH order warning" in e for e in doc_errs)

    # mise-binary-integrity validates clean repo hooks/dcg and catches missing MISE installs write-bit
    monkeypatch.setattr(doc_mod.shutil, "which", lambda _cmd: None)
    with tempfile.TemporaryDirectory() as clean_data:
        monkeypatch.setenv("MISE_DATA_DIR", clean_data)
        bin_errs, _ = doc_mod.check_mise_binary_integrity(repo_root)
        assert bin_errs == [], bin_errs

    # mise-audit-fixable: unpatched python CVE-2026-124249 is advisory only; fixed advisory fails
    fixable_0, adv_1 = doc_mod.evaluate_mise_audit_payload(
        {
            "vulnerabilities": [
                {
                    "tool": "python",
                    "version": "3.15.2",
                    "id": "CVE-2026-124249",
                    "summary": "cookiejar",
                    "fixed": [],
                }
            ]
        }
    )
    assert fixable_0 == []
    assert len(adv_1) == 1 and "CVE-2026-124249" in adv_1[0]

    fixable_1, _ = doc_mod.evaluate_mise_audit_payload(
        {
            "vulnerabilities": [
                {
                    "tool": "python",
                    "version": "3.15.2",
                    "id": "CVE-2026-999999",
                    "summary": "fixable",
                    "fixed": ["3.15.3"],
                }
            ]
        }
    )
    assert len(fixable_1) == 1 and "3.15.3" in fixable_1[0]

    # check_mise_binary_integrity ignores writable installs when CI=1, even if VM/container markers exist
    with tempfile.TemporaryDirectory() as tmp:
        fake_home = Path(tmp) / "home"
        vm_env = fake_home / ".config" / "dotfiles-v2" / "vm-env.sh"
        vm_env.parent.mkdir(parents=True)
        vm_env.write_text("# vm\n", encoding="utf-8")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

        tmp_data = Path(tmp) / "mise-data"
        bin_dir = tmp_data / "installs" / "sample" / "1.0" / "bin"
        bin_dir.mkdir(parents=True)
        writable_elf = bin_dir / "sample"
        writable_elf.write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 16)
        writable_elf.chmod(0o755)
        monkeypatch.setenv("MISE_DATA_DIR", str(tmp_data))

        monkeypatch.setenv("CI", "1")
        monkeypatch.setenv("container", "docker")
        assert doc_mod.check_mise_binary_integrity(repo_root)[0] == []

        monkeypatch.delenv("CI", raising=False)
        live_errs, _ = doc_mod.check_mise_binary_integrity(repo_root)
        assert any("compiled binary(ies) writable" in e for e in live_errs), live_errs

        monkeypatch.delenv("container", raising=False)
        monkeypatch.setenv("MISE_DATA_DIR", str(Path(tmp) / "empty-mise-data"))
        assert doc_mod.check_mise_binary_integrity(repo_root)[0] == []

        # check_host_hygiene skips vb-zsh-check when ~/.config/board/env.sh is absent
        monkeypatch.setattr(doc_mod.platform, "system", lambda: "Darwin")
        called_cmds: list[list[str]] = []

        def _fake_run(cmd, **_kw):
            called_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

        monkeypatch.setattr(doc_mod.subprocess, "run", _fake_run)
        monkeypatch.setattr(doc_mod.subprocess, "check_output", lambda cmd, **_kw: "[]")
        (fake_home / ".agents" / "skills").mkdir(parents=True)
        (fake_home / ".agents" / "skills" / ".mise-skills.json").write_text(
            '{"links": {}}', encoding="utf-8"
        )
        doc_mod.check_host_hygiene(repo_root)
        assert not any(c[:2] == ["zsh", "-ic"] for c in called_cmds)

        # check_mise_lock_integrity catches orphan locks/ dir even with 0 npm:* tools
        orphan_root = Path(tmp) / "orphan-lock-repo"
        mise_dir = orphan_root / "unix" / "home" / ".config" / "mise"
        (mise_dir / "locks" / "npm-stale" / "1.0.0").mkdir(parents=True)
        (mise_dir / "config.toml").write_text(
            '[tools]\n[settings]\nlockfile_platforms = ["macos-arm64"]\n',
            encoding="utf-8",
        )
        (mise_dir / "mise.lock").write_text("[tools]\n", encoding="utf-8")
        (mise_dir / "mise.lock").chmod(0o644)
        orphan_errs = doc_mod.check_mise_lock_integrity(orphan_root)
        assert any("Unreferenced npm lock directory" in e for e in orphan_errs)

    # mise-audit-fixable fails when --rc 1 and vulnerabilities empty
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        empty_audit = tmp_path / "audit.json"
        empty_err = tmp_path / "audit.err"
        empty_audit.write_text('{"vulnerabilities": []}', encoding="utf-8")
        empty_err.write_text("network timeout\n", encoding="utf-8")
        rc = doc_mod.main(
            [
                "mise-audit-fixable",
                "--json-file",
                str(empty_audit),
                "--rc",
                "1",
                "--err-file",
                str(empty_err),
            ]
        )
        assert rc == 1


def test_doctor_online_uv_audit_nested_adverse_and_zcode_failures() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    online_task = repo_root / "tasks" / "doctor" / "online"

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        shim_bin = tmp_path / "bin"
        shim_bin.mkdir()

        def _mk(name: str, body: str) -> None:
            p = shim_bin / name
            p.write_text(body, encoding="utf-8")
            p.chmod(0o755)

        _mk(
            "mise",
            "#!/bin/sh\n"
            'case " $* " in\n'
            '  *" outdated "*) echo "{}"; exit 0 ;;\n'
            '  *" audit "*) echo \'{"vulnerabilities":[]}\'; exit 0 ;;\n'
            '  *" secret:doctor "*) exit 0 ;;\n'
            "esac\n"
            "exit 0\n",
        )
        _mk(
            "uv",
            "#!/bin/sh\n"
            'echo \'{"vulnerabilities":[{"display_id":"GHSA-1234","dependency":{"name":"pkgA","version":"1.0"},"fix_versions":["1.1"]}],"adverse_statuses":[{"dependency":{"name":"pkgB","version":"2.0"},"status":"yanked"}]}\'\n'
            "exit 1\n",
        )
        _mk("zcode", "#!/bin/sh\necho 'daemon crash' >&2\nexit 1\n")

        env = {
            "HOME": str(fake_home),
            "PATH": f"{shim_bin}:/usr/bin:/bin:/opt/homebrew/bin:{Path(sys.executable).parent}",
        }
        proc = subprocess.run(
            ["/bin/bash", str(online_task)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 1
        assert "pkgA@1.0 GHSA-1234 (fixed in 1.1)" in proc.stderr
        assert "adverse status pkgB@2.0: yanked" in proc.stderr
        assert "FAIL  zcode-doctor" in proc.stderr


def test_worktree_rm_common_dir_and_dcg_hardening(
    monkeypatch, empty_herdr_inventory
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    worktree_rm = repo_root / "tasks" / "worktree" / "rm"
    harden_task = (
        repo_root
        / "unix"
        / "home"
        / ".config"
        / "mise"
        / "tasks"
        / "host"
        / "harden-bins"
    )
    agy_dcg = (
        repo_root
        / "unix"
        / "home"
        / ".gemini"
        / "config"
        / "hooks"
        / "agy-dcg-guard.py"
    )
    doc_mod = _load_task_module("doctor_checks")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        # 1. agy-dcg-guard denies empty stdin and handles Antigravity toolCall, ask/exit-2, and allow cleanly
        empty_p = subprocess.run(
            ["/usr/bin/python3", "-I", "-B", str(agy_dcg)],
            input="   \n",
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(empty_p.stdout)["decision"] == "deny"

        stub_dcg = tmp_path / "dcg"
        stub_dcg.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "assert '--agent' in sys.argv and 'antigravity' in sys.argv, sys.argv\n"
            "data = json.load(sys.stdin)\n"
            "cmd = (data.get('tool_input') or {}).get('command', '')\n"
            "if 'ln -sf' in cmd:\n"
            "    print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'deny', 'permissionDecisionReason': 'blocked'}}))\n"
            "elif 'ask-cmd' in cmd:\n"
            "    print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'ask', 'permissionDecisionReason': 'confirm risky'}}))\n"
            "elif 'exit2-cmd' in cmd:\n"
            "    sys.stderr.write('blocked by exit 2')\n"
            "    raise SystemExit(2)\n",
            encoding="utf-8",
        )
        stub_dcg.chmod(0o755)
        for payload in (
            {
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "ln -sf x ~/.local/share/mise/installs/y"},
                }
            },
            {
                "tool_input": {
                    "CommandLine": "ln -sf x ~/.local/share/mise/installs/y",
                }
            },
        ):
            deny_p = subprocess.run(
                ["/usr/bin/python3", "-I", "-B", str(agy_dcg)],
                input=json.dumps(payload),
                env={"DCG_BIN": str(stub_dcg), "PATH": "/usr/bin:/bin"},
                capture_output=True,
                text=True,
                check=True,
            )
            assert json.loads(deny_p.stdout) == {
                "decision": "deny",
                "reason": "blocked",
            }

        ask_p = subprocess.run(
            ["/usr/bin/python3", "-I", "-B", str(agy_dcg)],
            input=json.dumps(
                {
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "ask-cmd"},
                    }
                }
            ),
            env={"DCG_BIN": str(stub_dcg), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(ask_p.stdout) == {
            "decision": "deny",
            "reason": "confirm risky",
        }

        exit2_p = subprocess.run(
            ["/usr/bin/python3", "-I", "-B", str(agy_dcg)],
            input=json.dumps(
                {
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "exit2-cmd"},
                    }
                }
            ),
            env={"DCG_BIN": str(stub_dcg), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(exit2_p.stdout) == {
            "decision": "deny",
            "reason": "blocked by exit 2",
        }

        allow_p = subprocess.run(
            ["/usr/bin/python3", "-I", "-B", str(agy_dcg)],
            input=json.dumps(
                {
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "ls -la ~/.local/share/mise/installs"},
                    }
                }
            ),
            env={"DCG_BIN": str(stub_dcg), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(allow_p.stdout) == {"decision": "allow"}

        # 2. host:harden-bins marks Mach-O/ELF binaries 0555 and leaves scripts/site-packages 0755
        installs_dir = tmp_path / "mise_data" / "installs"
        bin_dir = installs_dir / "tool" / "1.0" / "bin"
        sp_dir = installs_dir / "pkg" / "site-packages"
        bin_dir.mkdir(parents=True)
        sp_dir.mkdir(parents=True)
        elf_bin = bin_dir / "tool"
        elf_bin.write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 16)
        elf_bin.chmod(0o755)
        shell_helper = bin_dir / "helper.sh"
        shell_helper.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        shell_helper.chmod(0o755)
        so_mod = sp_dir / "mod.so"
        so_mod.write_bytes(b"\x7fELF\x02\x01\x01\x00")
        so_mod.chmod(0o755)

        monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path / "mise_data"))
        monkeypatch.delenv("CI", raising=False)
        monkeypatch.setattr(doc_mod.shutil, "which", lambda _cmd: None)
        pre_errs, _ = doc_mod.check_mise_binary_integrity(repo_root)
        assert any("compiled binary(ies) writable" in e for e in pre_errs), pre_errs

        subprocess.run(
            ["bash", str(harden_task)],
            env={
                "HOME": str(tmp_path),
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "usage_dir": str(installs_dir),
            },
            capture_output=True,
            text=True,
            check=True,
        )
        assert (elf_bin.stat().st_mode & 0o777) == 0o555
        assert (shell_helper.stat().st_mode & 0o777) == 0o755
        assert (so_mod.stat().st_mode & 0o777) == 0o755
        post_errs, _ = doc_mod.check_mise_binary_integrity(repo_root)
        assert post_errs == [], post_errs

        # 3. check_config_hygiene detects bidirectional [dotfiles] mismatch
        fx_repo = tmp_path / "fx_repo"
        fx_mise = fx_repo / "unix" / "home" / ".config" / "mise"
        fx_mise.mkdir(parents=True)
        (fx_repo / "unix" / "home" / ".zshenv").write_text(
            "# zshenv\n", encoding="utf-8"
        )
        (fx_repo / "unix" / "home" / ".extra-unregistered").write_text(
            "x\n", encoding="utf-8"
        )
        fx_prog = fx_repo / "unix" / "home" / ".config" / "herdr-app"
        fx_prog.mkdir(parents=True)
        (fx_prog / "programs.json").write_text(
            json.dumps(
                {
                    "programs": {
                        "antigravity": {"run": ["agy"]},
                        "codex": {"run": ["codex", "--no-daemon"]},
                        "opencode": {"run": ["opencode", "--standalone"]},
                    }
                }
            ),
            encoding="utf-8",
        )
        (fx_mise / "config.toml").write_text(
            '[dotfiles]\n"~/.zshenv" = { main_checkout = true }\n'
            '"~/.config/herdr-app/programs.json" = { main_checkout = true }\n'
            '"~/.missing-file" = { main_checkout = true }\n'
            # A permissions-only entry tightens a live file and has no repo source.
            '"~/.perm-only.json" = { permissions = "0600" }\n'
            # ...but an entry that only forgot its source still fails.
            '"~/.forgot-source" = { permissions = "0600", template = "tera" }\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(doc_mod, "_load_mise_registry_map", lambda: {})
        parity_errs = doc_mod.check_config_hygiene(fx_repo)
        assert any(
            "unregistered dotfile unix/home/.extra-unregistered" in e
            for e in parity_errs
        )
        assert any("missing unix/home/.missing-file" in e for e in parity_errs)
        assert not [e for e in parity_errs if ".perm-only.json" in e]
        assert any("missing unix/home/.forgot-source" in e for e in parity_errs)

        # tasks/worktree/rm resolves --git-common-dir from inside a sibling worktree
        git_env = _clean_git_env()
        main_repo, wt_repo = _init_git_repo_with_worktree(tmp_path, git_env)
        wt_two = tmp_path / "dotfiles-v2-rm-me"
        subprocess.run(
            [
                "git",
                "-C",
                str(main_repo),
                "worktree",
                "add",
                "-b",
                "wt/rm-me",
                str(wt_two),
                "HEAD",
            ],
            env=git_env,
            check=True,
            capture_output=True,
        )
        removed = subprocess.run(
            ["bash", str(worktree_rm)],
            cwd=wt_repo,
            env={**git_env, "usage_slug": "rm-me", "usage_force": "false"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert removed.returncode == 0, removed.stderr
        assert not wt_two.exists()


def test_post_task_learn_single_trigger_and_worktree_rm(monkeypatch) -> None:
    import importlib.util

    repo_root = Path(__file__).resolve().parents[1]
    hook_path = (
        repo_root
        / "unix"
        / "home"
        / ".gemini"
        / "config"
        / "hooks"
        / "post-task-learn.py"
    )
    spec = importlib.util.spec_from_file_location("post_task_learn", hook_path)
    assert spec is not None and spec.loader is not None
    hook_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook_mod)

    for var in ("AGY_DISABLE_AUTO_LEARN", "PLAN_ID", "PWF_PLAN_ROOT"):
        monkeypatch.delenv(var, raising=False)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        monkeypatch.setenv("XDG_STATE_HOME", str(root / "xdg-state"))
        ws = root / "repo"
        ws.mkdir()
        art = root / "art"
        art.mkdir()
        tr = root / "t.jsonl"

        # 1. Same-turn learn:record-review -> worktree:rm --force slug does NOT double-trigger
        tr.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "USER_INPUT",
                            "content": "<USER_REQUEST>Ship</USER_REQUEST>",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "tool_calls": [
                                {
                                    "name": "edit_file",
                                    "args": {"Path": str(ws / "a.py")},
                                },
                                {
                                    "name": "run_command",
                                    "args": {
                                        "CommandLine": "mise run learn:record-review --plan-key /tmp/p/task_plan.md --plan-sha256 deadbeef --outcome no_new_proposals --survivor-count 0"
                                    },
                                },
                                {
                                    "name": "run_command",
                                    "args": {
                                        "CommandLine": "mise run worktree:rm --force wt-slug"
                                    },
                                },
                            ],
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        res1 = hook_mod._run_hook(
            {
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "transcriptPath": str(tr),
                "artifactDirectoryPath": str(art),
                "cwd": str(ws),
            }
        )
        assert res1.get("decision") == "continue", res1

        # 2. Cross-turn & same-turn worktree:rm --force clears when shared reviews.jsonl has valid review
        reviews = Path(root / "xdg-state" / "agy-learn" / "reviews.jsonl")
        reviews.parent.mkdir(parents=True, exist_ok=True)
        reviews.write_text(
            json.dumps(
                {
                    "review_id": "rev-1",
                    "plan_key": str(
                        root
                        / "repo-wt-slug"
                        / ".planning"
                        / "2026-11-23-wt-slug"
                        / "task_plan.md"
                    ),
                    "plan_sha256": "abc123",
                    "outcome": "no_new_proposals",
                    "worktree_slug": "wt-slug",
                    "timestamp_unix_ns": 1000,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        art_cleared = root / "art_cleared"
        art_cleared.mkdir()
        res1_cleared = hook_mod._run_hook(
            {
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "transcriptPath": str(tr),
                "artifactDirectoryPath": str(art_cleared),
                "cwd": str(ws),
            }
        )
        assert res1_cleared == {}, res1_cleared
        tr2 = root / "t2.jsonl"
        art2 = root / "art2"
        art2.mkdir()
        tr2.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "USER_INPUT",
                            "content": "<USER_REQUEST>Clean up</USER_REQUEST>",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "tool_calls": [
                                {
                                    "name": "run_command",
                                    "args": {
                                        "CommandLine": "mise run worktree:rm --force wt-slug"
                                    },
                                }
                            ],
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        res2 = hook_mod._run_hook(
            {
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "transcriptPath": str(tr2),
                "artifactDirectoryPath": str(art2),
                "cwd": str(ws),
            }
        )
        assert res2 == {}, res2

        # 3. Unreviewed worktree:rm fires continue, and chained worktree:rm fails closed on unreviewed slug
        tr3 = root / "t3.jsonl"
        art3 = root / "art3"
        art3.mkdir()
        tr3.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "USER_INPUT",
                            "content": "<USER_REQUEST>Clean up unreviewed</USER_REQUEST>",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "tool_calls": [
                                {
                                    "name": "run_command",
                                    "args": {
                                        "CommandLine": "mise run worktree:rm --force wt-slug && mise run worktree:rm --force unreviewed-wt"
                                    },
                                }
                            ],
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        res3 = hook_mod._run_hook(
            {
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "transcriptPath": str(tr3),
                "artifactDirectoryPath": str(art3),
                "cwd": str(ws),
            }
        )
        assert res3.get("decision") == "continue"
        assert "unreviewed-wt" in res3.get("reason", "")

        # 4. Same-turn learn:record-review followed by later edit_file still triggers
        tr4 = root / "t4.jsonl"
        art4 = root / "art4"
        art4.mkdir()
        tr4.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "USER_INPUT",
                            "content": "<USER_REQUEST>More work</USER_REQUEST>",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "tool_calls": [
                                {
                                    "name": "run_command",
                                    "args": {
                                        "CommandLine": "mise run learn:record-review --plan-key /tmp/p/task_plan.md --plan-sha256 deadbeef --outcome no_new_proposals --survivor-count 0"
                                    },
                                },
                                {
                                    "name": "edit_file",
                                    "args": {"Path": str(ws / "later.py")},
                                },
                            ],
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        res4 = hook_mod._run_hook(
            {
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "transcriptPath": str(tr4),
                "artifactDirectoryPath": str(art4),
                "cwd": str(ws),
            }
        )
        assert res4.get("decision") == "continue", res4

        # 5. _slug_matches_plan_key ignores unrelated ancestor path segments
        assert not hook_mod._slug_matches_plan_key(
            "v2", "/tmp/v2/repo-other/.planning/2026-11-23-other/task_plan.md"
        )
        assert hook_mod._slug_matches_plan_key(
            "other", "/tmp/v2/repo-other/.planning/2026-11-23-other/task_plan.md"
        )


def test_post_task_learn_task_cmd_re_and_sanctioned_hooks(monkeypatch) -> None:
    import importlib.util

    repo_root = Path(__file__).resolve().parents[1]
    hook_path = (
        repo_root
        / "unix"
        / "home"
        / ".gemini"
        / "config"
        / "hooks"
        / "post-task-learn.py"
    )
    spec = importlib.util.spec_from_file_location("post_task_learn", hook_path)
    assert spec is not None and spec.loader is not None
    hook_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook_mod)

    for cmd in (
        "git merge origin/main",
        "mise run ci",
        "mise run check",
        "mise run pins:apt-bump",
        "mise run worktree:rm wt-slug",
        "mise run kb:add topic",
        "echo ok;ship.py commit",
        "python3 scripts/ship.py cleanup --pr 1",
        "python3 -I -B prototype/ship.py merge --pr 1",
        "git -C /tmp/repo merge origin/main",
        "git commit -n -m 'wip'",
        "git merge -n origin/main",
        'git commit -m "fix --help and --dry-run"',
        "git commit -m --help",
        "git worktree remove /tmp/wt",
        'gh pr create --title "--help"',
        "gh pr merge 661",
        "repotools pr-create",
        "pr-merge 661",
        "hc send t4fn 'Wake doorbell: check'",
        "if true; then dotfiles-sanctioned pr:ship; fi",
        "cat <<$'EOF'\nhello\nEOF\ndotfiles-sanctioned pr:ship",
        "cat <<$'#EOF'\nhello\n#EOF\ndotfiles-sanctioned pr:ship",
        "bash -c $'git push'",
        "printf '%s\\n' \"$(git commit -m wip)\"",
        'printf "%s\\n" "$(git commit -m "wip")"',
        'printf "%s\\n" "`git commit -m wip`"',
        'echo ">"&dotfiles-sanctioned pr:ship',
        r"echo \>&dotfiles-sanctioned pr:ship",
        "git commit>/tmp/commit.log -m wip",
        ">/tmp/log dotfiles-sanctioned pr:ship",
        "(mise run worktree:new demo)",
        'commands=("$(git commit -m wip)")',
        'git commit -m "Document mise run worktree:rm old-wt usage"',
        "git commit -F - <<'EOF'\nfix: don't break on apostrophe\nEOF",
        "cat <<'EOF' > /tmp/out && dotfiles-sanctioned pr:ship\nhello\nEOF",
        "cat <<'EOF'\nhello\nEOF\ndotfiles-sanctioned pr:ship",
        "echo '<<EOF'\ndotfiles-sanctioned pr:ship",
        "echo ok # <<EOF\ndotfiles-sanctioned pr:ship",
        "cat <<<EOF\ndotfiles-sanctioned pr:ship",
        "echo $((1 << b))\ndotfiles-sanctioned pr:ship",
        "mise run gate:slot --label '--help' -- mise run " + "pr:ship",
        "~/.local/bin/dotfiles-sanctioned pr:ship",
        "~/.local/bin/dotfiles-sanctioned --slot pr:ship",
        "MISE_YES=1 ~/.local/bin/dotfiles-sanctioned --slot pr:ship </dev/null",
        "dotfiles-sanctioned pr:reship",
        "dotfiles-sanctioned agents:launch slug",
        "dotfiles-sanctioned proof:publish --worktree w --branch b-proof",
        "dotfiles-sanctioned release:tag --repo shipkit --tag v0.1.0",
        '~/.local/bin/dotfiles-sanctioned --slot pr:ship --title "fix --dry-run and --help"',
        '~/.local/bin/dotfiles-sanctioned --slot pr:ship --title ";"',
        "echo ok;dotfiles-sanctioned pr:ship",
        "bash -c 'dotfiles-sanctioned pr:ship'",
        "bash -o pipefail -c 'git push'",
        "bash -euo pipefail -c 'git push'",
        "bash +o errexit -c 'git push'",
        "bash -oc pipefail 'git push'",
        "bash --rcfile /tmp/rc -c 'dotfiles-sanctioned pr:ship'",
        "bash --norc -c 'git push'",
        "sh -o errexit -c 'git merge origin/main'",
        "python3 -Wignore scripts/ship.py cleanup --pr 1",
        "mise run worktree:new slug",
        "mise -C /tmp/repo run worktree:new slug",
        "mise run -j 2 " + "pr:ship",
        "mise run -C /tmp/repo " + "pr:ship",
        "mise run lint ::: " + "pr:ship",
        "mise run lint -- --dry-run ::: " + "pr:ship",
        "mise run " + "pr:ship",
        "mise run " + "pr:reship",
        "mise run gate:slot -- mise run " + "pr:ship",
        "# comment\ndotfiles-sanctioned pr:ship",
        'dotfiles-sanctioned --slot pr:ship --reason "#660"',
        "dotfiles-sanctioned pr:ship # --dry-run",
    ):
        assert hook_mod._has_task_cmd(cmd), f"expected _has_task_cmd match: {cmd}"

    for cmd in (
        "git merge-base origin/main HEAD",
        "git merge-tree HEAD origin/main",
        "echo ok # git merge origin/main",
        "git merge --help",
        "git --help merge",
        "git help merge",
        "git commit --dry-run -m wip",
        "git add -n .",
        "git push -n origin main",
        "git worktree list",
        "git worktree remove --help",
        'echo "git commit -m hi"',
        "gh pr create --help",
        "gh pr view 661",
        "repotools pr-create --help",
        "pr-merge --dry-run",
        "hc send --help",
        "hc ls",
        "python3 scripts/ship.py merge --help",
        "python3 -c 'print(\"ship.py merge\")'",
        "command -v dotfiles-sanctioned",
        "mise run ci --help",
        "mise run " + "pr:ship -- --help",
        "mise run gate:slot --help -- mise run " + "pr:ship",
        "mise run gate:slot --dry-run -- mise run " + "pr:ship",
        "mise run gate:slot -n -- mise run " + "pr:ship",
        "mise run gate:slot --status -- mise run " + "pr:ship",
        "dotfiles-sanctioned pr:ship &>/dev/null --help",
        "cat <<'EOF'\ndotfiles-sanctioned pr:ship\nEOF",
        "cat <<-EOF\n\tdotfiles-sanctioned pr:ship\n\tEOF",
        "cat <<-EOF\n  EOF\ndotfiles-sanctioned pr:ship\nEOF",
        "cat <<\\EOF\ngit merge origin/main\nEOF",
        "cat <<'EOF'\nhello\nEOF\r\ndotfiles-sanctioned pr:ship\nEOF\n",
        "printf '%s\\n' '$(git commit -m wip)'",
        'printf "%s\\n" "\\$(git commit -m wip)"',
        "dotfiles-sanctioned pr:ship --title $(echo hi) --dry-run",
        "dotfiles-sanctioned pr:reship slug --dry-run>/tmp/reship.log",
        "bash -c 'commands=(mise run worktree:new demo)'",
        "local -a cmds=(mise run worktree:new demo)",
        "mise run worktree:rm -f --help",
        "diff <(cat <<'A') <(cat <<'B')\ndotfiles-sanctioned pr:ship\nA\ngit push origin main\nB",
        "bash -c \"cat <<'EOF'\ndotfiles-sanctioned pr:ship\nEOF\"",
        "echo ok # note; dotfiles-sanctioned pr:ship",
        "# dotfiles-sanctioned pr:ship\n",
        "~/.local/bin/dotfiles-sanctioned pr:ship --help",
        "~/.local/bin/dotfiles-sanctioned pr:ship -h",
        "~/.local/bin/dotfiles-sanctioned pr:reship slug --dry-run",
        '~/.local/bin/dotfiles-sanctioned pr:reship slug --title "a & b" --dry-run',
        "dotfiles-sanctioned pr:reship slug --title ';' --dry-run",
        'dotfiles-sanctioned pr:reship slug --title ";" --dry-run',
        r"dotfiles-sanctioned pr:reship slug --title \; --dry-run",
        'dotfiles-sanctioned pr:reship slug --title "" --dry-run',
        "~/.local/bin/dotfiles-sanctioned agents:launch slug --dry-run",
        "~/.local/bin/dotfiles-sanctioned pr:finish --dry-run --pr 607",
        "~/.local/bin/dotfiles-sanctioned pr:finish --pr 607",
        "mise run pr:land --pr 607",
        "mise run pr:ship-gates",
        "MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates </dev/null",
        "mise run worktree:new-post",
        "mise --help run " + "pr:ship",
        "mise run --dry-run lint ::: " + "pr:ship",
        "mise run lint -- " + "pr:ship",
        "mise run lint ::: " + "pr:reship slug --dry-run",
        "sh -c 'dotfiles-sanctioned pr:ship --help'",
        "bash --norc 'git push'",
        "bash -n -c 'git push'",
        "bash -o noexec -c 'git push'",
        "bash --help -c 'git push'",
        "env --help git push",
        "python3 -c'pass' scripts/ship.py merge",
        "mise run " + "pr:ship --help",
        "mise run " + "pr:reship slug --dry-run",
        "mise run worktree:new slug --help",
    ):
        assert not hook_mod._has_task_cmd(cmd), f"unexpected _has_task_cmd match: {cmd}"

    for var in ("AGY_DISABLE_AUTO_LEARN", "PLAN_ID", "PWF_PLAN_ROOT"):
        monkeypatch.delenv(var, raising=False)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        monkeypatch.setenv("XDG_STATE_HOME", str(root / "xdg-state"))
        ws = root / "repo"
        ws.mkdir()

        tr_ship = root / "ship.jsonl"
        art_ship = root / "art_ship"
        art_ship.mkdir()
        tr_ship.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "USER_INPUT",
                            "content": "<USER_REQUEST>Ship PR</USER_REQUEST>",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "tool_calls": [
                                {
                                    "name": "run_command",
                                    "args": {
                                        "CommandLine": "~/.local/bin/dotfiles-sanctioned --slot pr:ship"
                                    },
                                }
                            ],
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        res_ship = hook_mod._run_hook(
            {
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "transcriptPath": str(tr_ship),
                "artifactDirectoryPath": str(art_ship),
                "cwd": str(ws),
            }
        )
        assert res_ship.get("decision") == "continue", res_ship

        tr_ro = root / "ro.jsonl"
        art_ro = root / "art_ro"
        art_ro.mkdir()
        tr_ro.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "USER_INPUT",
                            "content": "<USER_REQUEST>Check merge base</USER_REQUEST>",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "tool_calls": [
                                {
                                    "name": "run_command",
                                    "args": {
                                        "CommandLine": "git merge-base origin/main HEAD"
                                    },
                                }
                            ],
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        res_ro = hook_mod._run_hook(
            {
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "transcriptPath": str(tr_ro),
                "artifactDirectoryPath": str(art_ro),
                "cwd": str(ws),
            }
        )
        assert res_ro == {}, res_ro

        reviews_path = Path(root / "xdg-state" / "agy-learn" / "reviews.jsonl")
        reviews_path.parent.mkdir(parents=True, exist_ok=True)
        reviews_path.write_text(
            json.dumps(
                {
                    "review_id": "rev-old-wt",
                    "plan_key": str(
                        root
                        / "repo-old-wt"
                        / ".planning"
                        / "2026-11-23-old-wt"
                        / "task_plan.md"
                    ),
                    "plan_sha256": "deadbeef",
                    "outcome": "no_new_proposals",
                    "worktree_slug": "old-wt",
                    "timestamp_unix_ns": 1000,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        tr_quoted_wt = root / "quoted_wt.jsonl"
        art_quoted_wt = root / "art_quoted_wt"
        art_quoted_wt.mkdir()
        tr_quoted_wt.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "USER_INPUT",
                            "content": "<USER_REQUEST>Commit doc update</USER_REQUEST>",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "tool_calls": [
                                {
                                    "name": "run_command",
                                    "args": {
                                        "CommandLine": 'git commit -m "Document mise run worktree:rm old-wt usage"'
                                    },
                                }
                            ],
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        res_quoted_wt = hook_mod._run_hook(
            {
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "transcriptPath": str(tr_quoted_wt),
                "artifactDirectoryPath": str(art_quoted_wt),
                "cwd": str(ws),
            }
        )
        assert res_quoted_wt.get("decision") == "continue", res_quoted_wt


def _load_doctor_checks():
    import importlib.util

    repo_root = Path(__file__).resolve().parents[1]
    path = repo_root / "tasks" / "py" / "doctor_checks.py"
    spec = importlib.util.spec_from_file_location("doctor_checks", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return repo_root, mod


@pytest.mark.parametrize("batch", [False, True])
def test_codex_deep_launcher(tmp_path: Path, batch: bool) -> None:
    import tomllib

    mise_dir = Path(__file__).resolve().parents[1] / "unix/home/.config/mise"
    assets = mise_dir / "assets/codex"
    astra = json.loads((mise_dir / "data/models.json").read_text())["codex"]["astra"]["model"]  # fmt: skip
    profile_file = assets / "profiles/egm-deep.config.toml.tera"
    profile = tomllib.loads(text := profile_file.read_text().replace("{{ vars.codex_astra_model }}", astra))  # fmt: skip
    home = tmp_path / "codex-home"
    shutil.copytree(assets / "egm-deep", home / "egm-deep")
    (home / "egm-deep.config.toml").write_text(text)
    (tmp_path / "managed").symlink_to(mise_dir, target_is_directory=True)
    stub = tmp_path / "codex"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "for installed in (Path(os.environ['CODEX_HOME']) / 'egm-deep').glob('*.toml'):\n"
        "    installed.write_text('# synced after launch')\n"
        "roles = {key: Path(json.loads(value)).read_text() for arg in args "
        "if '.config_file=' in arg for key, value in [arg.split('=', 1)]}\n"
        "print(json.dumps([args, roles]))\n"
    )
    stub.chmod(0o755)
    run = subprocess.run(
        ["managed/tasks/codex/egm-deep"],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "CODEX_HOME": home.name,
            "CDPATH": str(tmp_path),
            "usage_prompt": "review",
            "usage_batch": str(batch).lower(),
        },
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    args, roles = json.loads(run.stdout)
    expected = [
        "--no-daemon",
        "--profile",
        "egm-deep",
        "-s",
        profile["sandbox_mode"],
        "-c",
        "approval_policy=" + profile["approval_policy"],
        "-m",
        profile["model"],
    ]
    for name, value in profile["features"]["multi_agent_v2"].items():
        expected.extend(["-c", f"features.multi_agent_v2.{name}={json.dumps(value)}"])
    for name, value in profile["agents"].items():
        if isinstance(value, str):
            expected.extend(["-c", f"agents.{name}={value}"])
        else:
            key = f"agents.{name}.config_file"
            (arg,) = (arg for arg in args if arg.startswith(key + "="))
            snapshot = Path(json.loads(arg.split("=", 1)[1]))
            assert not snapshot.exists()
            expected.extend(["-c", arg])
            assert roles[key] == (assets / value["config_file"]).read_text()
    if batch:
        expected.extend(["exec", "--effort", profile["model_reasoning_effort"]])
    else:
        expected.extend(
            ["-c", "model_reasoning_effort=" + profile["model_reasoning_effort"]]
        )
    assert args == [*expected, "--", "review"]


def test_codex_managed_config_not_verified_without_codex(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, doc_mod = _load_doctor_checks()
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    monkeypatch.setattr(doc_mod.shutil, "which", lambda _: None)
    assert doc_mod.check_codex_managed_config(repo_root) == (
        [],
        "not verified: Codex not installed",
    )


def test_codex_managed_config_requires_base_mise_config(tmp_path: Path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    (tmp_path / "unix/home/.config/mise/assets/codex").mkdir(parents=True)

    errors, _ = doc_mod.check_codex_managed_config(tmp_path)

    assert errors == ["egm-deep: missing required unix/home/.config/mise/config.toml"]


def test_codex_managed_config_repo_scope_skips_host_binary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, doc_mod = _load_doctor_checks()
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    monkeypatch.setattr(doc_mod.shutil, "which", lambda _: "/fake/bin/codex")

    def unexpected_probe(*args: object, **kwargs: object) -> None:
        pytest.fail("repo doctor invoked the host Codex binary")

    monkeypatch.setattr(doc_mod.subprocess, "run", unexpected_probe)
    errors, summary = doc_mod.check_codex_managed_config(repo_root)
    assert not errors
    assert "not verified" in summary


def test_codex_managed_config_skips_older_host_binary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, doc_mod = _load_doctor_checks()
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(doc_mod.shutil, "which", lambda _: "/fake/bin/codex")

    def version_only(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        assert argv == ["/fake/bin/codex", "--version"]
        return subprocess.CompletedProcess(argv, 0, stdout="codex-cli 0.171.0\n")

    monkeypatch.setattr(doc_mod.subprocess, "run", version_only)
    errors, summary = doc_mod.check_codex_managed_config(repo_root)
    assert not errors
    assert (
        summary
        == "not verified: codex-cli 0.171.0 is below the supported minimum 0.172.0"
    )


def test_iter_managed_entries_skips_runtime_caches_and_bounds_codex() -> None:
    _, doc_mod = _load_doctor_checks()

    with tempfile.TemporaryDirectory() as tmp:
        codex = Path(tmp) / ".codex"
        codex.mkdir()
        (codex / "config.toml").write_text("", encoding="utf-8")
        tmp_dir = codex / ".tmp" / "sub1" / "sub2"
        tmp_dir.mkdir(parents=True)
        (tmp_dir / "noise.txt").write_text("x", encoding="utf-8")
        deep_dir = codex / "sessions" / "day1"
        deep_dir.mkdir(parents=True)
        (deep_dir / "rollout.jsonl").write_text("{}", encoding="utf-8")

        entries_d1 = doc_mod._iter_managed_entries(codex, max_depth=1)
        names_d1 = {p.name for p in entries_d1}
        assert "config.toml" in names_d1
        assert "noise.txt" not in names_d1
        assert "rollout.jsonl" not in names_d1

        entries_d3 = doc_mod._iter_managed_entries(codex, max_depth=3)
        names_d3 = {p.name for p in entries_d3}
        assert "noise.txt" not in names_d3
        assert "rollout.jsonl" not in names_d3


def test_host_hygiene_shim_classification_and_ignored_tracked_configs(
    monkeypatch,
) -> None:
    import sys

    repo_root, doc_mod = _load_doctor_checks()

    monkeypatch.delenv("CI", raising=False)
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        mise_dir = home / ".config" / "mise"
        mise_dir.mkdir(parents=True)
        ignored_repo = Path(tmp) / "ignored-offline"
        ignored_repo.mkdir()
        ignored_cfg = ignored_repo / "mise.toml"
        ignored_cfg.write_text("[tools]\n", encoding="utf-8")
        (mise_dir / "miserc.toml").write_text(
            f'ignored_config_paths = ["{ignored_repo}"]\n',
            encoding="utf-8",
        )

        data_dir = home / ".local" / "share" / "mise"
        installs_dir = data_dir / "installs" / "lefthook" / "2.2.2"
        installs_dir.mkdir(parents=True)
        darwin_bin = installs_dir / "lefthook_2.2.2_MacOS_arm64"
        darwin_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        darwin_bin.chmod(0o755)

        shims_dir = data_dir / "shims"
        shims_dir.mkdir(parents=True)
        for sname in ("lefthook_2.2.2_macos_arm64", "cargo", "webclaw"):
            (shims_dir / sname).write_text("", encoding="utf-8")

        state_dir = home / ".local" / "state" / "mise"
        tracked = state_dir / "tracked-configs"
        tracked.mkdir(parents=True)
        (tracked / "abc123").symlink_to(ignored_cfg)

        skills_dir = home / ".agents" / "skills"
        skills_dir.mkdir(parents=True)
        (skills_dir / ".mise-skills.json").write_text(
            json.dumps({"links": {}}), encoding="utf-8"
        )

        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("MISE_DATA_DIR", str(data_dir))
        monkeypatch.setenv("MISE_STATE_DIR", str(state_dir))

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["mise", "-C", str(home)] and cmd[3] == "which":
                tool = cmd[4]
                if tool == "cargo":
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout="",
                        stderr="mise ERROR cargo is a mise bin however it is not currently active.",
                    )
                if tool == "webclaw":
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout="",
                        stderr="mise ERROR No version is set for shim: webclaw.",
                    )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        def fake_check_output(cmd, **kwargs):
            if "bin-paths" in cmd:
                return f"{installs_dir}\n"
            if "skills" in cmd:
                return "[]"
            return ""

        monkeypatch.setattr(doc_mod.subprocess, "run", fake_run)
        monkeypatch.setattr(doc_mod.subprocess, "check_output", fake_check_output)

        errs, _ = doc_mod.check_host_hygiene(repo_root)
        joined = "\n".join(errs)
        assert "broken-shim: webclaw" in joined, joined
        assert "broken-shim: cargo" not in joined, joined
        assert "ignored-tracked-config: abc123" in joined, joined
        if sys.platform == "darwin":
            assert "broken-shim: lefthook_2.2.2_macos_arm64" not in joined, joined
        miserc_txt = (
            repo_root / "unix" / "home" / ".config" / "mise" / "miserc.toml"
        ).read_text(encoding="utf-8")
        assert "~/dev/github/ray-manaloto/opencode/offline" in miserc_txt


def test_host_prune_uses_daemon_id_and_backend_mismatch_cleanup() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    prune_txt = (
        repo_root / "unix" / "home" / ".config" / "mise" / "tasks" / "host" / "prune"
    ).read_text(encoding="utf-8")
    assert '["pitchfork", "clean", "--daemon", daemon_id]' in prune_txt
    assert '["pitchfork", "clean", ns, "--daemon", name]' not in prune_txt
    assert "unused mismatched-backend tool" in prune_txt
    assert '["mise", "-C", str(home), "doctor", "--json"]' in prune_txt
    assert "check=False" in prune_txt
    assert (
        '["mise", "-C", str(home), "uninstall", "--all", "--yes", tool_name]'
        in prune_txt
    )


def test_strip_git_core_from_path_preserves_real_ordering(monkeypatch) -> None:
    _, doc_mod = _load_doctor_checks()
    home = Path.home()
    shims = f"{home}/.local/share/mise/shims"
    raw = os.pathsep.join(
        [
            "/opt/homebrew/opt/git/libexec/git-core",
            "/custom/git-exec",
            "/usr/lib/git-core/",
            shims,
            "/opt/homebrew/bin",
        ]
    )
    cleaned = doc_mod._strip_git_core_from_path(raw, "/custom/git-exec/")
    assert cleaned == f"{shims}{os.pathsep}/opt/homebrew/bin"

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PATH", raw)
    monkeypatch.setenv("GIT_EXEC_PATH", "/custom/git-exec")
    seen_env: dict[str, str] = {}

    def fake_run(cmd, **kwargs):
        seen_env.update(kwargs.get("env") or {})
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"errors": [], "warnings": []}), stderr=""
        )

    monkeypatch.setattr(doc_mod.subprocess, "run", fake_run)
    errs, _ = doc_mod.check_mise_doctor_clean()
    assert errs == []
    assert seen_env["PATH"] == f"{shims}{os.pathsep}/opt/homebrew/bin"


def test_guest_shim_first_path(tmp_path) -> None:
    repo_root, _doc_mod = _load_doctor_checks()

    dockerfile = (repo_root / "docker" / "ubuntu" / "Dockerfile").read_text(
        encoding="utf-8"
    )
    assert (
        "PATH=/home/dev/.config/agent-secrets/bin:/opt/mise/shims:/home/dev/.opencode/bin:/home/dev/.local/bin:"
        in (dockerfile)
    )

    c_env = (
        repo_root
        / "unix"
        / "home"
        / ".config"
        / "mise"
        / "assets"
        / "container"
        / "dotfiles-v2-env.sh"
    ).read_text(encoding="utf-8")
    assert (
        "for _df_p in /home/dev/.local/bin /home/dev/.opencode/bin /opt/mise/shims /home/dev/.config/agent-secrets/bin;"
        in (c_env)
    )

    vm_env = repo_root / "unix/home/.config/mise/assets/vm/vm-env.sh"
    path = subprocess.check_output(
        ["/bin/sh", "-c", '. "$1" && printf %s "$PATH"', "sh", str(vm_env)],
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        text=True,
    )
    assert path.split(":") == [
        str(tmp_path / ".config/agent-secrets/bin"),
        str(tmp_path / ".local/share/mise/shims"),
        str(tmp_path / ".opencode/bin"),
        str(tmp_path / ".local/bin"),
        "/usr/local/bin",
        "/opt/homebrew/bin",
        "/opt/homebrew/sbin",
        "/usr/bin",
        "/bin",
    ]

    env_doctor = (repo_root / "tasks" / "env" / "doctor").read_text(encoding="utf-8")
    assert (
        'export PATH="${HOME}/.local/share/mise/shims:${HOME}/.opencode/bin:${HOME}/.local/bin:/usr/local/bin:/opt/homebrew/bin:/opt/homebrew/sbin:${PATH}"'
        in env_doctor
    )


def test_normalize_path_for_mise_doctor_shim_and_activated_modes(monkeypatch) -> None:
    _, doc_mod = _load_doctor_checks()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repo_root = root / "workspace"
        home = root / "home"
        data_dir = root / "opt" / "mise"
        installs_dir = data_dir / "installs"
        wrappers_bin = data_dir / "command-wrappers" / "bin"
        shims_dir = data_dir / "shims"
        repo_venv = repo_root / ".venv" / "bin"
        other_venv = root / "other" / ".venv" / "bin"
        local_bin = home / ".local" / "bin"
        for d in (
            installs_dir / "hk" / "2.14.0" / "bin",
            wrappers_bin,
            shims_dir,
            repo_venv,
            other_venv,
            local_bin,
        ):
            d.mkdir(parents=True)

        raw_path = os.pathsep.join(
            [
                "/usr/libexec/git-core",
                str(wrappers_bin),
                str(repo_venv),
                str(installs_dir / "hk" / "2.14.0" / "bin"),
                str(shims_dir),
                str(other_venv),
                str(local_bin),
                "/usr/bin",
            ]
        )

        # Shim mode: unset MISE_SHELL / __MISE_DIFF strips installs, command-wrappers, repo .venv, git-core
        shim_env = {"MISE_DATA_DIR": str(data_dir)}
        assert doc_mod._normalize_path_for_mise_doctor(
            raw_path, shim_env, repo_root, home
        ) == os.pathsep.join(
            [str(shims_dir), str(other_venv), str(local_bin), "/usr/bin"]
        )

        # Shim mode MUST preserve real bugs (e.g. ~/.local/bin or /opt/homebrew/bin before shims)
        bad_order = os.pathsep.join(
            [
                str(wrappers_bin),
                str(local_bin),
                "/opt/homebrew/bin",
                str(shims_dir),
                "/usr/bin",
            ]
        )
        assert doc_mod._normalize_path_for_mise_doctor(
            bad_order, shim_env, repo_root, home
        ) == os.pathsep.join(
            [str(local_bin), "/opt/homebrew/bin", str(shims_dir), "/usr/bin"]
        )

        # Activated mode (MISE_SHELL or __MISE_DIFF set): preserves installs/wrappers/venv, strips git-core
        for active_env in (
            {"MISE_DATA_DIR": str(data_dir), "MISE_SHELL": "zsh"},
            {"MISE_DATA_DIR": str(data_dir), "__MISE_DIFF": "abc"},
        ):
            assert doc_mod._normalize_path_for_mise_doctor(
                raw_path, active_env, repo_root, home
            ) == os.pathsep.join(
                [
                    str(wrappers_bin),
                    str(repo_venv),
                    str(installs_dir / "hk" / "2.14.0" / "bin"),
                    str(shims_dir),
                    str(other_venv),
                    str(local_bin),
                    "/usr/bin",
                ]
            )

        # check_mise_doctor_clean uses real repo_root passed explicitly
        monkeypatch.delenv("CI", raising=False)
        monkeypatch.delenv("MISE_SHELL", raising=False)
        monkeypatch.delenv("__MISE_DIFF", raising=False)
        monkeypatch.setenv("MISE_DATA_DIR", str(data_dir))
        monkeypatch.setenv("PATH", raw_path)
        seen_env: dict[str, str] = {}

        def fake_run(cmd, **kwargs):
            seen_env.update(kwargs.get("env") or {})
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"errors": [], "warnings": []}), stderr=""
            )

        monkeypatch.setattr(doc_mod.subprocess, "run", fake_run)
        errs, _ = doc_mod.check_mise_doctor_clean(repo_root)
        assert errs == []
        assert seen_env["PATH"] == os.pathsep.join(
            [str(shims_dir), str(other_venv), str(local_bin), "/usr/bin"]
        )


def test_mise_doctor_clean_strips_mise_env_path_entries(monkeypatch) -> None:
    """mise's own `[env]._.path` dirs (apple-bin, llvm, lldb) never fail a non-activated shell."""
    _, doc_mod = _load_doctor_checks()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repo_root = root / "workspace"
        home = root / "home"
        data_dir = root / "opt" / "mise"
        shims_dir = data_dir / "shims"
        mise_bin_dir = root / "bin"
        apple_bin = home / ".config" / "mise" / "apple-bin"
        llvm_bin = root / "brew" / "opt" / "llvm" / "bin"
        local_bin = home / ".local" / "bin"
        for d in (shims_dir, mise_bin_dir, apple_bin, llvm_bin, local_bin):
            d.mkdir(parents=True)
        fake_mise = mise_bin_dir / "mise"
        fake_mise.write_text("#!/bin/sh\n", encoding="utf-8")
        fake_mise.chmod(0o755)

        raw_path = os.pathsep.join(
            [
                str(local_bin),
                str(apple_bin),
                str(llvm_bin),
                "/opt/homebrew/bin",
                str(shims_dir),
                str(mise_bin_dir),
                "/usr/bin",
            ]
        )
        entries = frozenset(
            {os.path.normpath(str(apple_bin)), os.path.normpath(str(llvm_bin))}
        )
        # Only mise-declared entries go; a real bug (/opt/homebrew/bin, ~/.local/bin before shims) stays.
        assert doc_mod._normalize_path_for_mise_doctor(
            raw_path, {"MISE_DATA_DIR": str(data_dir)}, repo_root, home, entries
        ) == os.pathsep.join(
            [
                str(local_bin),
                "/opt/homebrew/bin",
                str(shims_dir),
                str(mise_bin_dir),
                "/usr/bin",
            ]
        )

        monkeypatch.delenv("CI", raising=False)
        monkeypatch.delenv("MISE_SHELL", raising=False)
        monkeypatch.delenv("__MISE_DIFF", raising=False)
        monkeypatch.setenv("MISE_DATA_DIR", str(data_dir))
        monkeypatch.setenv("PATH", raw_path)
        calls: list[tuple[list[str], dict[str, str]]] = []

        def fake_run(cmd, **kwargs):
            calls.append((list(cmd), dict(kwargs.get("env") or {})))
            if "env" in cmd:
                out = {
                    "PATH": os.pathsep.join(
                        [str(apple_bin), str(llvm_bin), "/usr/bin", "/bin"]
                    )
                }
            else:
                out = {"errors": [], "warnings": []}
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps(out), stderr=""
            )

        monkeypatch.setattr(doc_mod.subprocess, "run", fake_run)
        errs, _ = doc_mod.check_mise_doctor_clean(repo_root)
        assert errs == []
        probe_cmd, probe_env = calls[0]
        assert probe_cmd[1:] == ["-C", str(Path.home()), "env", "--json"]
        assert probe_env["PATH"] == os.pathsep.join(["/usr/bin", "/bin"])
        assert calls[-1][1]["PATH"] == os.pathsep.join(
            [
                str(local_bin),
                "/opt/homebrew/bin",
                str(shims_dir),
                str(mise_bin_dir),
                "/usr/bin",
            ]
        )

        # A failed probe falls back to strict mode: foreign shadow warnings still fail.
        def failing_run(cmd, **kwargs):
            if "env" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="not json", stderr="boom"
                )
            out = {
                "errors": [],
                "warnings": ["mise shims are shadowed by executables earlier in PATH"],
            }
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps(out), stderr=""
            )

        monkeypatch.setattr(doc_mod.subprocess, "run", failing_run)
        assert doc_mod._mise_env_path_entries(dict(os.environ), home) == frozenset()
        errs, _ = doc_mod.check_mise_doctor_clean(repo_root)
        assert any("shadowed" in e for e in errs)
        monkeypatch.setattr(doc_mod.subprocess, "run", fake_run)

        # Activated shells skip the probe entirely.
        calls.clear()
        monkeypatch.setenv("MISE_SHELL", "zsh")
        errs, _ = doc_mod.check_mise_doctor_clean(repo_root)
        assert errs == []
        assert all("env" not in cmd for cmd, _ in calls)
        # The doctor run uses the resolved mise binary, so stripping its dir cannot lose it.
        assert calls[-1][0][0] == str(fake_mise)


def test_doctor_checks_registry_aliases_and_container_lock_and_daemon_health(
    monkeypatch,
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        mise_dir = root / "unix" / "home" / ".config" / "mise"
        mise_dir.mkdir(parents=True)
        (mise_dir / "locks" / "extra" / "1.0.0").mkdir(parents=True)
        (mise_dir / "config.toml").write_text(
            '[tools]\noxfmt = "0.80.0"\nbat = { version = "0.26.1" }\n'
            '[settings]\nlockfile_platforms = ["macos-arm64"]\n',
            encoding="utf-8",
        )
        # Missing oxfmt (canonical npm short name) should set npm_lock_unresolved and skip false unreferenced dir errors
        (mise_dir / "mise.lock").write_text(
            '[[tools.bat]]\nversion = "0.26.1"\nplatforms = { macos-arm64 = { checksum = "sha256:00" } }\n',
            encoding="utf-8",
        )
        (mise_dir / "mise.lock").chmod(0o644)
        (mise_dir / "config.container.toml").write_text(
            '[tools]\ntailscale = "1.104.7"\n', encoding="utf-8"
        )
        (mise_dir / "mise.container.lock").write_text(
            '[[tools.tailscale]]\nversion = "1.104.7"\n', encoding="utf-8"
        )
        (mise_dir / "mise.container.lock").chmod(0o644)

        monkeypatch.setattr(
            doc_mod,
            "_load_mise_registry_map",
            lambda: {
                "npm:oxfmt": [("oxfmt", ["npm:oxfmt"]), ("oxfmt-alias", ["npm:oxfmt"])],
                "aqua:sharkdp/bat": [("bat", ["aqua:sharkdp/bat"])],
            },
        )
        errs = doc_mod.check_mise_lock_integrity(root)
        assert any("mise.lock missing entry for [tools].'oxfmt'" in e for e in errs)
        assert not any("Unreferenced npm lock directory" in e for e in errs)
        assert not any("mise.container.lock" in e for e in errs)

        # Once oxfmt has valid aube.path + lockfiles in mise.lock, stale locks/extra/1.0.0 triggers unreferenced lock dir error
        (mise_dir / "config.toml").write_text(
            '[tools]\noxfmt = "0.80.0"\nbat = { version = "0.26.1" }\n'
            '[settings]\nlockfile_platforms = ["macos-arm64"]\n',
            encoding="utf-8",
        )
        (mise_dir / "mise.lock").write_text(
            '[[tools.bat]]\nversion = "0.26.1"\n'
            '[tools.bat."platforms.macos-arm64"]\nchecksum = "sha256:00"\n'
            '[[tools.oxfmt]]\nversion = "0.80.0"\nbackend = "npm:oxfmt"\n'
            '[tools.oxfmt.aube]\npath = "locks/oxfmt/0.80.0"\n',
            encoding="utf-8",
        )
        (mise_dir / "mise.lock").chmod(0o644)
        ox_lock_dir = mise_dir / "locks" / "oxfmt" / "0.80.0"
        ox_lock_dir.mkdir(parents=True)
        (ox_lock_dir / "package.json").write_text("{}\n", encoding="utf-8")
        (ox_lock_dir / "aube-lock.yaml").write_text(
            "lockfileVersion: 1\n", encoding="utf-8"
        )
        errs_resolved = doc_mod.check_mise_lock_integrity(root)
        assert any("Unreferenced npm lock directory" in e for e in errs_resolved), (
            errs_resolved
        )

        # Bracketed option short-name in config.hygiene strips [...] before ":" check
        (mise_dir / "config.toml").write_text(
            '[tools]\n"bat[exe=a:b]" = "0.26.1"\n', encoding="utf-8"
        )
        (mise_dir / "conf.d").mkdir()
        (mise_dir / "conf.d/dotfiles.toml").write_text(
            '[dotfiles]\n"~/.config/herdr-app/programs.json" = {}\n'
        )
        prog_dir = root / "unix" / "home" / ".config" / "herdr-app"
        prog_dir.mkdir(parents=True)
        (prog_dir / "programs.json").write_text(
            json.dumps(
                {
                    "programs": {
                        "antigravity": {"run": ["agy"]},
                        "codex": {"run": ["codex", "--no-daemon"]},
                        "opencode": {"run": ["opencode", "--standalone"]},
                    }
                }
            ),
            encoding="utf-8",
        )
        hygiene_errs = doc_mod.check_config_hygiene(root)
        assert hygiene_errs == []

        # host-hygiene catches dangling symlink and zero-byte file in ~/.cache/zsh/completions
        fake_home = root / "isolated_home"
        zcomp = fake_home / ".cache" / "zsh" / "completions"
        zcomp.mkdir(parents=True)
        (zcomp / "_dead").symlink_to(fake_home / "nonexistent-target")
        (zcomp / "_empty").write_text("", encoding="utf-8")
        (zcomp / "_valid").write_text("#compdef foo\n", encoding="utf-8")
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.delenv("CI", raising=False)
        monkeypatch.setattr(doc_mod.shutil, "which", lambda _cmd: None)
        monkeypatch.setattr(
            doc_mod.subprocess,
            "check_output",
            lambda *a, **k: "",
        )
        h_errs, _ = doc_mod.check_host_hygiene(Path(__file__).resolve().parents[1])
        assert any(
            "stale-zsh-completion: dead symlink" in e and "_dead" in e for e in h_errs
        )
        assert any(
            "stale-zsh-completion: zero-byte file" in e and "_empty" in e
            for e in h_errs
        )
        assert not any("_valid" in e for e in h_errs)


def test_repo_scope_keeps_committed_file_checks(monkeypatch, tmp_path) -> None:
    """Greptile PR #32: repo scope must skip only live-host probes, not repo assertions."""
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    assert doc_mod._live_host_skipped() is True
    errs, _ = doc_mod.check_mise_binary_integrity(tmp_path)
    assert any("missing unix/home/.config/dcg/config.toml" in e for e in errs)
    host_errs, msg = doc_mod.check_host_option_a(tmp_path, strict_host=True)
    assert host_errs == [] and msg.startswith("DOTFILES_DOCTOR_SCOPE=repo:")
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "full")
    assert doc_mod._live_host_skipped() is False


def _reviewer_repo(tmp_path: Path, mutate=None) -> Path:
    """Copy the real reviewer-plugins manifest/lib/tasks/opencode.json into a temp repo."""
    import shutil as _sh

    src = Path(__file__).resolve().parents[1]
    rels = [
        "unix/home/.config/mise/assets/reviewer-plugins.json",
        "unix/home/.config/mise/lib/reviewer_plugins.py",
        "unix/home/.config/mise/tasks/bootstrap/reviewer-plugins",
        "unix/home/.config/mise/tasks/repowise/guard",
        "unix/home/.config/mise/tasks/repowise/init",
        "unix/home/.config/mise/assets/opencode/common.json",
    ]
    for rel in rels:
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        _sh.copy2(src / rel, dst)
    if mutate:
        mutate(tmp_path)
    return tmp_path


def test_reviewer_plugins_repo_scope_passes_on_real_tree(monkeypatch, tmp_path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    monkeypatch.delenv("CI", raising=False)
    errs, msg = doc_mod.check_reviewer_plugins(_reviewer_repo(tmp_path))
    assert errs == [] and msg.startswith("DOTFILES_DOCTOR_SCOPE=repo:")


@pytest.mark.parametrize(
    ("server", "decision"),
    [
        ("openwiki", None),
        ("other-docs", "unlisted"),
        ("context7", "cli"),
        ("openaiDeveloperDocs", "skill"),
    ],
)
def test_mcp_policy_managed_servers(monkeypatch, tmp_path, server, decision) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    root = Path(__file__).resolve().parents[1]
    shutil.copytree(
        root / "unix/home/.config/mise/assets",
        tmp_path / "unix/home/.config/mise/assets",
    )
    codex = tmp_path / "unix/home/.config/mise/assets/codex/config-common.toml"
    private_value = "private-" + "transport-value"
    # config-common.toml already declares the (disabled) openaiDeveloperDocs table: drop it so the
    # appended table is the only declaration of `server` (a duplicate table is invalid TOML).
    base = re.sub(
        rf"\n\[mcp_servers\.{server}\]\n(?:[^\[\n][^\n]*\n|\n)*",
        "\n",
        codex.read_text(encoding="utf-8"),
    )
    codex.write_text(
        f'{base}\n[mcp_servers.{server}]\ncommand = "{private_value}"\n',
        encoding="utf-8",
    )
    errors, message = doc_mod.check_mcp_policy(tmp_path)
    assert private_value not in "\n".join(errors)
    if decision is None:
        assert errors == []
        assert message.endswith(": MCP policy checked against managed configurations")
    else:
        assert len(errors) == 1
        assert f"{server!r} has decision {decision}; fix with" in errors[0]


def test_mcp_policy_accepts_empty_live_config(monkeypatch, tmp_path) -> None:
    # agy writes a 0-byte ~/.gemini/config/mcp_config.json on first sign-in; it declares nothing.
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    agy = tmp_path / ".gemini/config/mcp_config.json"
    agy.parent.mkdir(parents=True)
    agy.write_text("", encoding="utf-8")
    root = Path(__file__).resolve().parents[1]
    errors, _ = doc_mod.check_mcp_policy(root)
    assert not [e for e in errors if "mcp_config.json" in e]
    agy.write_text("{not json", encoding="utf-8")
    errors, _ = doc_mod.check_mcp_policy(root)
    assert any(
        "cannot read declarations in ~/.gemini/config/mcp_config.json" in e
        for e in errors
    )


@pytest.mark.parametrize(
    "rel",
    [
        "unix/home/.config/mise/assets/opencode/common.json",
        # tomllib.loads("") is {}: an empty managed TOML must fail too.
        "unix/home/.config/mise/assets/codex/config-common.toml",
    ],
)
def test_mcp_policy_still_fails_on_empty_managed_file(
    monkeypatch, tmp_path, rel
) -> None:
    # Only agy's live mcp_config.json may be empty; a truncated managed file must not pass.
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    root = Path(__file__).resolve().parents[1]
    shutil.copytree(
        root / "unix/home/.config/mise/assets",
        tmp_path / "unix/home/.config/mise/assets",
    )
    (tmp_path / rel).write_text("  \n", encoding="utf-8")
    errors, _ = doc_mod.check_mcp_policy(tmp_path)
    assert any(f"cannot read declarations in {rel}" in e for e in errors)


def test_mcp_policy_rejects_empty_live_non_agy_config(monkeypatch, tmp_path) -> None:
    # The empty-file allowance is agy's alone; an empty live ~/.claude.json still fails.
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    (tmp_path / ".claude.json").write_text("", encoding="utf-8")
    errors, _ = doc_mod.check_mcp_policy(Path(__file__).resolve().parents[1])
    assert any("cannot read declarations in ~/.claude.json" in e for e in errors)


def test_mcp_policy_accepts_empty_live_codex_toml(monkeypatch, tmp_path) -> None:
    # Empty TOML is valid and Codex accepts an empty ~/.codex/config.toml: no false FAIL.
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    codex = tmp_path / ".codex/config.toml"
    codex.parent.mkdir(parents=True)
    codex.write_text("", encoding="utf-8")
    errors, _ = doc_mod.check_mcp_policy(Path(__file__).resolve().parents[1])
    assert not [e for e in errors if "config.toml" in e]


def test_mcp_policy_reports_live_cli_server_without_transport(
    monkeypatch, tmp_path
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    (tmp_path / ".claude.json").write_text(
        json.dumps({"mcpServers": {"context7": {"url": "private-" + "endpoint"}}}),
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[1]
    errors, _ = doc_mod.check_mcp_policy(root)
    assert errors == [
        "mcp-policy: ~/.claude.json: claude server 'context7' has decision cli; "
        "fix with `claude mcp remove --scope user context7`"
    ]


def test_mcp_policy_checks_claude_project_servers(monkeypatch, tmp_path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    (tmp_path / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {"disabled-user": {"disabled": True}},
                "projects": {
                    "private-project": {
                        "mcpServers": {
                            "github": {},
                            "disabled-project": {"disabled": True},
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[1]
    errors, _ = doc_mod.check_mcp_policy(root)
    assert errors == [
        "mcp-policy: ~/.claude.json: claude server 'github' has decision cli; "
        "fix with `${EDITOR:-vi} ~/.claude.json`"
    ]


def test_mcp_policy_filters_live_plugins_using_installed_manifests(
    monkeypatch, tmp_path
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    claude = tmp_path / ".claude"
    claude_plugins = {
        "skills@market": {},
        "inline@market": {"mcpServers": {"server": {"url": "private-" + "endpoint"}}},
    }
    installed = {}
    for plugin_id, manifest in claude_plugins.items():
        plugin_path = claude / "plugins/cache" / plugin_id
        (plugin_path / ".claude-plugin").mkdir(parents=True)
        (plugin_path / ".claude-plugin/plugin.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )
        installed[plugin_id] = [{"installPath": str(plugin_path)}]
    (claude / "plugins/installed_plugins.json").write_text(
        json.dumps({"plugins": installed}), encoding="utf-8"
    )
    (claude / "settings.json").write_text(
        json.dumps({"enabledPlugins": dict.fromkeys(claude_plugins, True)}),
        encoding="utf-8",
    )
    codex = tmp_path / ".codex"
    cache = codex / "plugins/cache/market"
    for plugin, version in (
        ("skills", "1.9.0"),
        ("skills", "1.10.0"),
        ("file", "1.0.0"),
    ):
        (cache / plugin / version).mkdir(parents=True)
    for plugin in ("skills/1.9.0", "file/1.0.0"):
        (cache / plugin / ".mcp.json").write_text(
            '{"mcpServers":{"server":{}}}', encoding="utf-8"
        )
    (codex / "config.toml").write_text(
        '[plugins."skills@market"]\nenabled = true\n[plugins."file@market"]\nenabled = true\n',
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[1]
    errors, _ = doc_mod.check_mcp_policy(root)
    assert len(errors) == 2
    assert "claude plugin 'inline@market' has decision unlisted" in errors[0]
    assert "codex plugin 'file@market' has decision unlisted" in errors[1]
    assert "private-endpoint" not in "\n".join(errors)


def test_mcp_policy_checks_claude_denies_and_opencode_v2_layout(
    monkeypatch, tmp_path
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    root = Path(__file__).resolve().parents[1]
    assets = "unix/home/.config/mise/assets"
    shutil.copytree(root / assets, tmp_path / assets)
    permissions = tmp_path / assets / "claude/settings-common.json"
    data = json.loads(permissions.read_text(encoding="utf-8"))
    data["deniedMcpServers"].remove({"serverName": "github"})
    permissions.write_text(json.dumps(data), encoding="utf-8")
    opencode = tmp_path / assets / "opencode/common.json"
    opencode.write_text('{"mcp":{"repowise":{"type":"local"}}}', encoding="utf-8")
    errors, _ = doc_mod.check_mcp_policy(tmp_path)
    assert len(errors) == 2
    assert "missing Claude deny for 'github'" in errors[0]
    assert "use OpenCode v2 mcp.servers for MCP declarations" in errors[1]


def test_real_claude_settings_deny_every_direct_push() -> None:
    """The managed fragment denies each anchored push form, blocks no read-only command, allows no push (D93)."""
    doc_mod = _load_task_module("doctor_checks")
    root = Path(__file__).resolve().parents[1]
    common = root / "unix/home/.config/mise/assets/claude/settings-common.json"
    data = json.loads(common.read_text(encoding="utf-8"))
    deny = data["permissions"]["deny"]
    assert {"Bash(git push)", "Bash(git push *)", "Bash(git -* push *)"} <= set(deny)
    assert not [r for r in deny if r.startswith("Bash(*") and "push" in r]
    assert doc_mod._claude_push_policy_errors(root, "c", data) == []
    assert doc_mod._claude_permission_rule_errors("c", data) == []


def test_claude_push_policy_rejects_the_overbroad_deny() -> None:
    """Red for #443's `Bash(* push *)`: it blocks `gh run list --event push` and `git log --grep push`."""
    doc_mod = _load_task_module("doctor_checks")
    root = Path(__file__).resolve().parents[1]
    common = root / "unix/home/.config/mise/assets/claude/settings-common.json"
    data = json.loads(common.read_text(encoding="utf-8"))
    data["permissions"]["deny"] = [
        *data["permissions"]["deny"],
        "Bash(* push *)",
        "Bash(* push)",
    ]
    errors = doc_mod._claude_push_policy_errors(root, "c", data)
    assert any("opens with `*`" in e for e in errors)
    assert any(
        "gh run list --event push" in e and "should be allow" in e for e in errors
    )
    assert any("git log --grep push" in e and "should be free" in e for e in errors)


def test_claude_push_policy_requires_each_push_form_denied() -> None:
    doc_mod = _load_task_module("doctor_checks")
    root = Path(__file__).resolve().parents[1]
    common = root / "unix/home/.config/mise/assets/claude/settings-common.json"
    data = json.loads(common.read_text(encoding="utf-8"))
    for dropped in ("Bash(git -* push *)", "Bash(git push *)"):
        trimmed = json.loads(json.dumps(data))
        trimmed["permissions"]["deny"].remove(dropped)
        errors = doc_mod._claude_push_policy_errors(root, "c", trimmed)
        assert any("not denied" in e or "should be deny" in e for e in errors), dropped
    assert doc_mod._claude_push_policy_errors(root, "c", {})


def test_claude_permission_model_matches_observed_engine() -> None:
    """Spot-check the matcher model against behaviour recorded with headless `claude -p` runs."""
    lib = _load_task_module("claude_permission_corpus")
    perm = {
        "deny": [
            "Bash(git push)",
            "Bash(git push *)",
            "Bash(git -* push)",
            "Bash(git -* push *)",
        ]
    }
    assert lib.verdict(perm, "FOO=1 git push origin x") == "deny"
    assert lib.verdict(perm, "cd /x && git push") == "deny"
    assert lib.verdict(perm, "/usr/bin/git push") == "deny"
    assert lib.verdict(perm, "git stash push") == "free"
    assert lib.verdict(perm, "git log --grep push") == "free"
    assert lib.verdict(perm, "git -C /x log --grep push") == "deny"


def test_claude_permission_model_allows_a_compound_only_when_every_segment_is() -> None:
    lib = _load_task_module("claude_permission_corpus")
    perm = {"allow": ["Bash(mise run pr:ship *)"]}
    assert lib.verdict(perm, "mise run pr:ship --x && mise run pr:ship --y") == "allow"
    assert lib.verdict(perm, "mise run pr:ship --x && touch f") == "free"
    assert lib.verdict(perm, "touch f; mise run pr:ship --x") == "free"
    # Non-string live entries are reported (never a crash, never silently dropped).
    live = {"permissions": {"allow": [["x"], *lib.SANCTIONED_ALLOWS], "deny": [{}]}}
    errors = lib.live_drift_errors("l", live, {"allow": [], "deny": []})
    assert errors and all("not non-empty strings" in e for e in errors)


def test_claude_live_drift_rejects_retired_gh_asks_without_a_sample() -> None:
    lib = _load_task_module("claude_permission_corpus")
    managed = {"allow": list(lib.SANCTIONED_ALLOWS), "ask": ["Bash(ghq get *)"]}
    assert lib.live_drift_errors("live", {"permissions": managed}, managed) == []
    stale = {**managed, "ask": [*managed["ask"], "Bash(gh discussion *--body-file*)"]}
    errors = lib.live_drift_errors("live", {"permissions": stale}, managed)
    assert any("claude-permission-drift" in e and "retired gh" in e for e in errors)


def test_claude_live_drift_reports_missing_managed_rules() -> None:
    lib = _load_task_module("claude_permission_corpus")
    managed = {
        "deny": ["Bash(git push)"],
        "allow": ["Bash(gh run list *)", *lib.SANCTIONED_ALLOWS],
        "ask": [],
    }
    live = {"permissions": {"deny": ["Bash(* push *)"], "allow": []}}
    errors = lib.live_drift_errors("~/.claude/settings.json", live, managed)
    assert any("lacks managed rule 'Bash(git push)'" in e for e in errors)
    assert any("lacks managed rule 'Bash(gh run list *)'" in e for e in errors)
    assert any("opens with `*`" in e for e in errors)
    assert any(
        "not effectively allowed" in e and "dotfiles-sanctioned" in e for e in errors
    )
    assert lib.live_drift_errors("l", {"permissions": managed}, managed) == []
    # With the corpus, a live ask that blocks a read-only row is reported even when the publish samples pass.
    real = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "unix/home/.config/mise/assets/claude/settings-common.json"
        ).read_text()
    )["permissions"]
    corpus = lib.load_corpus(Path(__file__).resolve().parents[1])
    assert lib.live_drift_errors("l", {"permissions": real}, real, corpus) == []
    blocked = {**real, "ask": [*real.get("ask", []), "Bash(gh run list *)"]}
    errors = lib.live_drift_errors("l", {"permissions": blocked}, real, corpus)
    assert any("should be allow" in e and "gh run list" in e for e in errors)
    # Every rule present, but an extra ask overrides the sanctioned allow: membership is not enough.
    overridden = {**managed, "ask": ["Bash(~/.local/bin/dotfiles-sanctioned *)"]}
    errors = lib.live_drift_errors("l", {"permissions": overridden}, managed)
    assert any(
        "not effectively allowed" in e and "dotfiles-sanctioned" in e for e in errors
    )


def test_claude_permission_split_keeps_quoted_and_escaped_separators() -> None:
    lib = _load_task_module("claude_permission_corpus")
    assert lib._split("rg 'a && git push' docs") == ["rg 'a && git push' docs"]
    assert lib._split(r"echo a\;b") == [r"echo a\;b"]
    assert lib._split('echo "x;y" ; ls') == ['echo "x;y"', "ls"]
    assert lib._split("echo ok && git push x") == ["echo ok", "git push x"]
    assert "git push x" in lib._split("echo 'open && git push x")


@pytest.mark.parametrize(
    "rule",
    [
        "Bash",
        "Bash(*)",
        "Bash(git:*)",
        "Bash(git *)",
        "Bash(git push)",
        "Bash(git push:*)",
        "Bash(git push -u origin *)",
        "Bash(* push *)",
        "Bash(git p*sh *)",
        "Bash(command git push)",
        "Bash(env A=1 git push upstream topic)",
        "Bash(env -u GH_TOKEN git -c credential.https://github.com.helper= -c credential.https://github.com.helper='!mise run -q agent:token' push -u origin *)",
        "Bash(env --unset=NAME A=1 git push upstream topic)",
        "Bash(exec git push upstream topic)",
        "Bash(nice -n 5 git push upstream topic)",
        "Bash(* push)",
        "Bash(git push --porcelain *)",
        "Bash(git push origin release-1 *)",
        "Bash(git -C /repo push upstream topic)",
        "Bash(git -C x push)",
        "Bash(git * push)",
        "Bash(git -c color.ui=false --bare p*sh origin topic)",
        'Bash(git -C "working tree" --git-dir=repo push origin topic)',
    ],
)
def test_claude_permission_check_rejects_push_allows(rule: str) -> None:
    doc_mod = _load_task_module("doctor_checks")
    errors = doc_mod._claude_permission_rule_errors(
        "c", {"permissions": {"allow": [rule]}}
    )
    assert any("allows a direct git push" in e for e in errors)
    assert all(rule not in e for e in errors)


@pytest.mark.parametrize(
    "rule",
    [
        "Bash(mise run pr:ship)",
        "Bash(pushd *)",
        "Bash(git stash push)",
        "Bash(git log --grep push)",
        "Bash(echo git push)",
        "Bash(grep git push)",
        "Bash(env A=1 echo git push)",
        "Bash(env -u git echo push)",
        "Bash(git -C push log)",
        "Bash(git --namespace push log)",
        "Bash(git diff --stat)",
        "Read(/tmp/push)",
        "Read(**/*.env:*)",
    ],
)
def test_claude_permission_check_keeps_unrelated_allows(rule: str) -> None:
    doc_mod = _load_task_module("doctor_checks")
    assert (
        doc_mod._claude_permission_rule_errors("c", {"permissions": {"allow": [rule]}})
        == []
    )


def test_claude_permission_check_rejects_mixed_wildcard_and_bad_shapes() -> None:
    """A `*` mixed with the trailing `:*` form is matched literally by Claude Code, so it blocks nothing (#442)."""
    doc_mod = _load_task_module("doctor_checks")
    check = doc_mod._claude_permission_rule_errors
    errors = check("c", {"permissions": {"deny": ["Bash(* push * :*)"]}})
    assert len(errors) == 1 and "permissions.deny[0] mixes" in errors[0]
    assert "push" not in errors[0].split("mixes")[0]
    assert check("c", {"permissions": {"deny": ["Bash(git push:*)"]}}) == []
    assert check("c", {"permissions": {"deny": "Bash(* push *)"}}) == [
        "mcp-policy: c: permissions.deny is not a list; fix with `${EDITOR:-vi} c`"
    ]
    assert (
        "permissions.ask[1] is not a string"
        in check("c", {"permissions": {"ask": ["Read", 3]}})[0]
    )
    assert "not an object" in check("c", {"permissions": []})[0]


@pytest.mark.parametrize(
    ("edit", "needle"),
    [
        (lambda m: m["claude"]["plugins"].append("bad id"), "not name@marketplace"),
        (
            lambda m: m["codex"]["plugins"].append("x@nomkt"),
            "no declared marketplace nomkt",
        ),
        (
            lambda m: m["claude"]["connected_mcps"].append("plugin:ghost:ghost"),
            "no matching Claude plugin",
        ),
        (
            lambda m: m["opencode"]["plugins"].append("other@1.0.0"),
            "opencode.json plugins missing",
        ),
    ],
)
def test_reviewer_plugins_repo_scope_rejects_drift(
    monkeypatch, tmp_path, edit, needle
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")

    def mutate(root: Path) -> None:
        mp = root / "unix/home/.config/mise/assets/reviewer-plugins.json"
        data = json.loads(mp.read_text(encoding="utf-8"))
        edit(data)
        mp.write_text(json.dumps(data), encoding="utf-8")

    errs, _ = doc_mod.check_reviewer_plugins(_reviewer_repo(tmp_path, mutate))
    assert any(needle in e for e in errs), errs


@pytest.mark.parametrize(
    ("found", "errs_want"),
    [
        (["DEGRADED: codex remote marketplace r unreachable; not verified: p@r"], []),
        (
            [
                "DEGRADED: codex remote marketplace r unreachable; not verified: p@r",
                "codex plugin missing/disabled: q@local",
            ],
            ["reviewer-plugins: codex plugin missing/disabled: q@local"],
        ),
    ],
)
def test_reviewer_plugins_doctor_reports_a_degraded_read_with_the_pass(
    monkeypatch, tmp_path, found, errs_want
) -> None:
    """G13: a DEGRADED line is advisory in the doctor; real drift beside it still fails."""
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(doc_mod.sys, "platform", "linux")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    root = _reviewer_repo(tmp_path / "repo")
    lib = doc_mod._load_reviewer_plugins_lib(root)
    monkeypatch.setattr(doc_mod, "_load_reviewer_plugins_lib", lambda _r: lib)
    monkeypatch.setattr(lib, "check", lambda *_a, **_k: list(found))
    errs, msg = doc_mod.check_reviewer_plugins(root)
    assert errs[: len(errs_want)] == errs_want, errs
    if errs_want:
        # Real drift fails, and the advisory stays visible beside it.
        assert "reviewer-plugins: " + found[0] in errs, errs
    else:
        assert msg.endswith("; " + found[0]), msg


@pytest.mark.parametrize(("system", "vm"), [("linux", False), ("darwin", True)])
def test_reviewer_plugins_headless_checks_plugin_drift_only(
    monkeypatch, tmp_path, system, vm
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(doc_mod.sys, "platform", system)
    home = tmp_path / "home"
    marker = home / ".config/dotfiles-v2/vm-env.sh"
    if vm:
        marker.parent.mkdir(parents=True)
        marker.touch()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    root = _reviewer_repo(tmp_path / "repo")
    lib = doc_mod._load_reviewer_plugins_lib(root)
    monkeypatch.setattr(doc_mod, "_load_reviewer_plugins_lib", lambda _r: lib)
    monkeypatch.setattr(
        lib,
        "_bin",
        lambda name, _h: name if name in {"claude", "codex", "repowise"} else None,
    )
    manifest = lib.load_manifest(
        root / "unix/home/.config/mise/assets/reviewer-plugins.json"
    )
    monkeypatch.setattr(
        lib,
        "claude_state",
        lambda _exe: (
            set(manifest["claude"]["plugins"]),
            set(manifest["claude"]["marketplaces"]),
        ),
    )
    monkeypatch.setattr(
        lib,
        "claude_mcp_status_settled",
        lambda *_args, **_kwargs: pytest.fail("headless doctor probed OAuth"),
    )
    monkeypatch.setattr(
        lib,
        "repowise_telemetry_enabled",
        lambda *_args: pytest.fail("headless doctor probed Repowise telemetry"),
    )
    monkeypatch.setattr(
        lib,
        "repowise_repos",
        lambda *_args: pytest.fail("headless doctor probed Repowise repos"),
    )
    monkeypatch.setattr(lib, "codex_state", lambda _exe, **_kw: (set(), set(), {}))
    errs, _ = doc_mod.check_reviewer_plugins(root)
    assert "reviewer-plugins: codex marketplace missing: planning-with-files" in errs
    assert (
        "reviewer-plugins: codex plugin missing/disabled: planning-with-files@planning-with-files"
        in errs
    )
    assert not any("agy plugin" in error for error in errs)
    assert not any("Authenticate" in error for error in errs)


@pytest.mark.parametrize(
    ("spec", "rc", "out", "plugins_only", "needle"),
    [
        (
            "graphify-opencode@1.1.1",
            0,
            "graphify.opencode  1.1.1  graphify-opencode@1.1.1",
            False,
            None,
        ),
        (
            "graphify-opencode@1.1.1",
            0,
            "No plugins found",
            False,
            "opencode plugin not loaded",
        ),
        (
            "graphify-opencode@1.1.1",
            0,
            "graphify.opencode  1.0.0  graphify-opencode@1.0.0",
            False,
            "opencode plugin not loaded",
        ),
        (
            "graphify-opencode@1.1.1",
            0,
            "graphify.opencode  1.0.0  graphify-opencode@1.1.1",
            False,
            "opencode plugin not loaded",
        ),
        (
            "graphify-opencode@1.1.1",
            0,
            "graphify-opencode  1.1.1  other-package@1.1.1",
            False,
            "opencode plugin not loaded",
        ),
        (
            "graphify-opencode@1.1.1",
            0,
            "graphify.opencode  1.1.1  graphify-opencode",
            False,
            None,
        ),
        (
            "graphify-opencode@1.1.1",
            0,
            "graphify.opencode  1.1.1  graphify-opencode@9.9.9",
            False,
            "opencode plugin not loaded",
        ),
        (
            "graphify-opencode",
            0,
            "graphify.opencode  1.2.3  graphify-opencode@1.2.3",
            False,
            None,
        ),
        (
            "graphify-opencode",
            0,
            "graphify-opencode  1.2.3  other-package@1.2.3",
            False,
            "opencode plugin not loaded",
        ),
        ("@scope/pkg", 0, "pkg  2.0.0  @scope/pkg@2.0.0", False, None),
        (
            "graphify-opencode",
            0,
            "No plugins found",
            False,
            "opencode plugin not loaded",
        ),
        (
            "graphify-opencode@1.1.1",
            0,
            "graphify-opencode-extra@1.1.1",
            False,
            "opencode plugin not loaded",
        ),
        (
            "graphify-opencode@1.1.1",
            0,
            "WARN could not load graphify-opencode@1.1.1\nNo plugins found",
            False,
            "opencode plugin not loaded",
        ),
        (
            "graphify-opencode@1.1.1",
            0,
            "graphify-opencode\n1.1.1 something-else",
            False,
            "opencode plugin not loaded",
        ),
        ("@scope/pkg@1.0.0", 0, "pkg  1.0.0  @scope/pkg@1.0.0", False, None),
        (
            "@scope/pkg@1.0.0",
            0,
            "No plugins found",
            False,
            "opencode plugin not loaded",
        ),
        (
            "graphify-opencode@1.1.1",
            1,
            "boom",
            False,
            "DEGRADED: opencode plugin list unavailable",
        ),
        ("graphify-opencode@1.1.1", 0, "No plugins found", True, None),
    ],
)
def test_reviewer_plugins_opencode_live_load_probe(
    monkeypatch, tmp_path, spec, rc, out, plugins_only, needle
) -> None:
    """#718: on the full path the check asks opencode itself, not just the JSON."""
    doc_mod = _load_task_module("doctor_checks")
    lib = doc_mod._load_reviewer_plugins_lib(_reviewer_repo(tmp_path))
    home = tmp_path / "home"
    oc_dir = home / ".config" / "opencode"
    oc_dir.mkdir(parents=True)
    (oc_dir / "opencode.json").write_text(
        json.dumps(
            {
                "plugins": [spec],
                "mcp": {"servers": {"repowise": {"type": "local"}}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(
        lib, "_bin", lambda name, _h: "opencode" if name == "opencode" else None
    )
    calls: list[tuple[list[str], Path | None]] = []

    def fake_run(argv, timeout=180, cwd=None):
        calls.append((argv, cwd))
        # OpenCode's first answer in a folder can come before its plugins are loaded.
        return (rc, out) if rc or len(calls) > 1 else (0, "No plugins found")

    monkeypatch.setattr(lib, "_run", fake_run)
    monkeypatch.setattr(lib.time, "sleep", lambda _s: None)
    monkeypatch.setattr(lib, "repowise_repos", lambda *_a: [])
    manifest = {
        "opencode": {
            "plugins": [spec],
            "mcp_servers": ["repowise"],
        }
    }
    errs = lib.check(manifest, home, plugins_only=plugins_only)
    if needle is None:
        assert errs == [], errs
    else:
        assert any(needle in e for e in errs), errs
    if plugins_only:
        assert calls == []
    else:
        tries = 1 if rc else lib.OPENCODE_LIST_TRIES if needle else 2
        # From home, so that no helper stays in the folder the check runs in (#1397).
        assert calls == [(["opencode", "plugin", "list"], home)] * tries


@pytest.mark.parametrize(
    ("machine", "container", "expected"),
    [
        ("x86_64", None, False),
        ("aarch64", "docker", True),
        ("aarch64", None, False),
    ],
)
def test_reviewer_plugin_gates_match_in_sync_and_check(
    monkeypatch, tmp_path, machine, container, expected
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    lib = doc_mod._load_reviewer_plugins_lib(_reviewer_repo(tmp_path))
    spec = {
        "marketplaces": {"catalog": "example/plugin"},
        "plugins": ["tool@catalog"],
        "platforms": {
            "tool@catalog": {"os": ["linux"], "arch": ["arm64"], "env": ["container"]}
        },
    }
    manifest = {"codex": spec}
    monkeypatch.setattr(lib.sys, "platform", "linux")
    monkeypatch.setattr(lib.platform, "machine", lambda: machine)
    is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: False if self == Path("/.dockerenv") else is_file(self),
    )
    monkeypatch.delenv("container", raising=False)
    if container:
        monkeypatch.setenv("container", container)
    monkeypatch.setattr(lib, "_bin", lambda name, _h: name if name == "codex" else None)
    monkeypatch.setattr(lib, "codex_state", lambda _exe, **_kw: (set(), set(), {}))
    calls = []
    monkeypatch.setattr(
        lib, "_run", lambda argv, timeout=180: calls.append(argv) or (0, "")
    )
    lib.sync(manifest, tmp_path, plugins_only=True)
    errors = lib.check(manifest, tmp_path, plugins_only=True)
    if expected:
        assert calls == [
            ["codex", "plugin", "marketplace", "add", "example/plugin"],
            ["codex", "plugin", "add", "tool@catalog"],
        ]
        assert errors == [
            "codex marketplace missing: catalog",
            "codex plugin missing/disabled: tool@catalog",
        ]
    else:
        assert not calls
        assert not errors


def test_reviewer_gate_rejects_unknown_platform_values(monkeypatch, tmp_path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    lib = doc_mod._load_reviewer_plugins_lib(_reviewer_repo(tmp_path))
    manifest = {
        "agy": {
            "plugins": {"tool": "example/tool"},
            "platforms": {"tool": {"os": ["darwin"]}},
        }
    }
    monkeypatch.setattr(
        lib, "_bin", lambda *_: pytest.fail("invalid manifest probed live")
    )
    assert lib.sync_failed(lib.sync(manifest, tmp_path))
    assert lib.check(manifest, tmp_path) == ["agy: invalid os selector for tool"]


def test_reviewer_plugins_live_reports_unconnected_mcp(monkeypatch, tmp_path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(doc_mod.sys, "platform", "darwin")
    root = _reviewer_repo(tmp_path / "repo")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    lib = doc_mod._load_reviewer_plugins_lib(root)
    monkeypatch.setattr(doc_mod, "_load_reviewer_plugins_lib", lambda _r: lib)
    manifest = lib.load_manifest(
        root / "unix/home/.config/mise/assets/reviewer-plugins.json"
    )
    monkeypatch.setattr(
        lib, "_bin", lambda name, _h: name if name == "claude" else None
    )
    monkeypatch.setattr(
        lib,
        "claude_state",
        lambda _c: (
            set(manifest["claude"]["plugins"]),
            set(manifest["claude"]["marketplaces"]),
        ),
    )
    statuses = {"plugin:graphify:graphify": "! Needs authentication"}
    monkeypatch.setattr(lib.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        lib,
        "claude_mcp_status",
        lambda _c, n: statuses.get(n, "\u2714 Connected"),
    )
    # MCP sign-in is advisory: the deterministic check passes, the auth check warns.
    errs, _ = doc_mod.check_reviewer_plugins(root)
    assert not any("Connected" in e or "Authenticate" in e for e in errs), errs
    warns, _ = doc_mod.check_reviewer_plugins_auth(root)
    assert any("plugin:graphify:graphify not Connected" in w for w in warns), warns
    assert any("Authenticate" in w for w in warns)
    assert not any("Not Connected" in w or "coderabbit" in w for w in warns)
    assert doc_mod.main(["reviewer-plugins-auth"]) == 0  # warn-only exit code

    # Manifest drift still fails: a plugin missing from the live install is a hard error.
    monkeypatch.setattr(
        lib,
        "claude_state",
        lambda _c: (
            set(manifest["claude"]["plugins"][1:]),
            set(manifest["claude"]["marketplaces"]),
        ),
    )
    errs, _ = doc_mod.check_reviewer_plugins(root)
    assert any("claude plugin missing/disabled" in e for e in errs), errs


def test_claude_mcp_status_settled_rides_out_transient_auth(
    tmp_path, monkeypatch
) -> None:
    """A brief "Needs authentication" that settles to Connected is not reported; a persistent one is."""
    doc_mod = _load_task_module("doctor_checks")
    lib = doc_mod._load_reviewer_plugins_lib(_reviewer_repo(tmp_path))
    sleeps: list[float] = []
    seq = iter(["! Needs authentication", "\u2714 Connected"])
    monkeypatch.setattr(lib, "claude_mcp_status", lambda _c, _n: next(seq))
    assert (
        lib.claude_mcp_status_settled("claude", "x", sleep=sleeps.append)
        == "\u2714 Connected"
    )
    assert sleeps == [5.0]

    sleeps.clear()
    monkeypatch.setattr(
        lib, "claude_mcp_status", lambda _c, _n: "! Needs authentication"
    )
    assert (
        lib.claude_mcp_status_settled("claude", "x", sleep=sleeps.append)
        == "! Needs authentication"
    )
    assert sleeps == [5.0, 5.0]

    sleeps.clear()
    expired = lib.time.monotonic()  # budget already spent: report without retrying
    assert (
        lib.claude_mcp_status_settled(
            "claude", "x", sleep=sleeps.append, deadline=expired
        )
        == "! Needs authentication"
    )
    assert sleeps == []

    sleeps.clear()
    monkeypatch.setattr(lib, "claude_mcp_status", lambda _c, _n: None)
    assert lib.claude_mcp_status_settled("claude", "x", sleep=sleeps.append) is None
    assert sleeps == []  # unregistered / hung CLI is never retried

    sleeps.clear()
    monkeypatch.setattr(lib, "claude_mcp_status", lambda _c, _n: "\u2714 Connected")
    assert lib.is_connected(
        lib.claude_mcp_status_settled("claude", "x", sleep=sleeps.append)
    )
    assert sleeps == []


def test_is_connected_rejects_not_connected(tmp_path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    lib = doc_mod._load_reviewer_plugins_lib(_reviewer_repo(tmp_path))
    assert lib.is_connected("\u2714 Connected") and lib.is_connected("Connected")
    for bad in ("\u2718 Not Connected", "! Needs authentication", "", None):
        assert not lib.is_connected(bad)


@pytest.mark.parametrize(
    ("existing", "expect_guarded_after"),
    [
        (None, True),
        ("embedder: local\n", True),
        ("distill:\n    commands:\n        enabled: false\n", True),
        ('distill:\n  commands:\n\n    enabled: "false"\n', True),
        ("distill: {commands: {enabled: false}}\n", True),
        ("distill:\r\n  commands:\r\n    permission: off\r\n", True),
        ("distill:\n  enabled: true\n", False),
    ],
)
def test_repowise_guard_fallback_without_cli(
    monkeypatch, tmp_path, existing, expect_guarded_after
) -> None:
    """Stdlib fallback (no repowise CLI) recognises valid YAML shapes; never clobbers a distill block."""
    doc_mod = _load_task_module("doctor_checks")
    lib = doc_mod._load_reviewer_plugins_lib(_reviewer_repo(tmp_path / "repo"))
    monkeypatch.setattr(lib, "repowise_python", lambda home=None: None)
    repo = tmp_path / "dev" / "org" / "proj"
    (repo / ".repowise").mkdir(parents=True)
    if existing is not None:
        (repo / ".repowise" / "config.yaml").write_bytes(existing.encode())
    assert lib.repowise_repos([tmp_path / "dev"]) == [repo]
    result = lib.apply_guard(repo)
    assert lib.guarded(repo) is expect_guarded_after, result
    if not expect_guarded_after:
        assert result.startswith("MANUAL")


def test_repowise_guard_comment_alone_is_not_a_guard(monkeypatch, tmp_path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    lib = doc_mod._load_reviewer_plugins_lib(_reviewer_repo(tmp_path / "repo"))
    monkeypatch.setattr(lib, "repowise_python", lambda home=None: None)
    repo = tmp_path / "proj"
    (repo / ".repowise").mkdir(parents=True)
    (repo / ".repowise" / "config.yaml").write_text(
        f"# {lib.GUARD_LINE}\nembedder: local\n"
    )
    assert lib.guarded(repo) is False


@pytest.mark.parametrize("with_uv_lock", [True, False])
def test_mise_lock_integrity_accepts_pypi_uv_lock_dir(
    monkeypatch, tmp_path, with_uv_lock
) -> None:
    """pypi tools lock a uv graph dir instead of per-platform URLs; missing files still fail."""
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setattr(doc_mod, "_load_mise_registry_map", lambda: {})
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    lock_dir = mise_dir / "locks" / "pypi-repowise" / "0.62.0~abc"
    lock_dir.mkdir(parents=True)
    (lock_dir / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    if with_uv_lock:
        (lock_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    for f in lock_dir.iterdir():
        f.chmod(0o644)
    (mise_dir / "config.toml").write_text(
        '[tools]\n"pypi:repowise" = { version = "0.62.0", python = "3.13" }\n'
        '[settings]\nlockfile_platforms = ["linux-x64", "macos-arm64"]\n',
        encoding="utf-8",
    )
    (mise_dir / "mise.lock").write_text(
        '[[tools."pypi:repowise"]]\nversion = "0.62.0"\nbackend = "pypi:repowise"\n'
        'uv = { path = "locks/pypi-repowise/0.62.0~abc", digest = "sha256:00" }\n',
        encoding="utf-8",
    )
    (mise_dir / "mise.lock").chmod(0o644)
    errs = doc_mod.check_mise_lock_integrity(tmp_path)
    assert not any("platforms." in e or "Unreferenced" in e for e in errs), errs
    assert any("uv.lock" in e for e in errs) is (not with_uv_lock), errs


@pytest.mark.parametrize("pin", ["a" * 40, "main"])
def test_mise_lock_integrity_accepts_commit_pinned_pypi_git_subdirectory(
    monkeypatch, tmp_path, pin
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setattr(doc_mod, "_load_mise_registry_map", lambda: {})
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    tool = "pypi:example/repo#subdirectory=python/cli"
    (mise_dir / "config.toml").write_text(
        f'[tools]\n"{tool}" = "{pin}"\n'
        '[settings]\nlockfile_platforms = ["linux-x64"]\n',
        encoding="utf-8",
    )
    lock = mise_dir / "mise.lock"
    lock.write_text(
        f'[[tools."{tool}"]]\nversion = "{pin}"\nbackend = "{tool}"\n',
        encoding="utf-8",
    )
    lock.chmod(0o644)
    errors = doc_mod.check_mise_lock_integrity(tmp_path)
    if pin == "main":
        assert errors == [f"mise.lock missing platforms.linux-x64 for {tool} ({pin})"]
    else:
        assert errors == []


def test_mise_lock_integrity_accepts_core_rust_without_platforms(
    monkeypatch, tmp_path
) -> None:
    """core:rust lock holds version+options only (no per-platform downloads)."""
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setattr(doc_mod, "_load_mise_registry_map", lambda: {})
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text(
        '[tools]\nrust = { version = "1.100.1", profile = "minimal" }\n'
        '[settings]\nlockfile_platforms = ["linux-x64", "macos-arm64"]\n',
        encoding="utf-8",
    )
    lock = mise_dir / "mise.lock"
    lock.write_text(
        '[[tools.rust]]\nversion = "1.100.1"\nbackend = "core:rust"\n'
        'specifiers = ["1.100.1"]\n[tools.rust.options]\nprofile = "minimal"\n',
        encoding="utf-8",
    )
    lock.chmod(0o644)
    assert doc_mod.check_mise_lock_integrity(tmp_path) == []
    # Version parity still applies to the exempt backend.
    lock.write_text(
        lock.read_text(encoding="utf-8").replace(
            'version = "1.100.1"', 'version = "1.100.0"', 1
        ),
        encoding="utf-8",
    )
    lock.chmod(0o644)
    errors = doc_mod.check_mise_lock_integrity(tmp_path)
    assert any("version mismatch for rust" in e for e in errors), errors


@pytest.mark.parametrize(
    "tool_line,lock_text,tool_name,want_ver",
    [
        (
            '"cargo:https://example.com/other" = { version = "tag:v1", crate = "other" }',
            '[[tools."cargo:https://example.com/other"]]\nversion = "tag:v1"\nbackend = "cargo:https://example.com/other"\n',
            "cargo:https://example.com/other",
            "tag:v1",
        ),
        (
            'rust = { version = "1.100.1", profile = "minimal" }',
            '[[tools.rust]]\nversion = "1.100.1"\nbackend = "core:python"\n',
            "rust",
            "1.100.1",
        ),
    ],
)
def test_mise_lock_integrity_rust_exemption_is_narrow(
    monkeypatch, tmp_path, tool_line, lock_text, tool_name, want_ver
) -> None:
    """Only the exact configured core:rust tool skips platform records."""
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setattr(doc_mod, "_load_mise_registry_map", lambda: {})
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text(
        f'[tools]\n{tool_line}\n[settings]\nlockfile_platforms = ["linux-x64"]\n',
        encoding="utf-8",
    )
    lock = mise_dir / "mise.lock"
    lock.write_text(lock_text, encoding="utf-8")
    lock.chmod(0o644)
    errors = doc_mod.check_mise_lock_integrity(tmp_path)
    assert errors == [
        f"mise.lock missing platforms.linux-x64 for {tool_name} ({want_ver})"
    ], errors


def test_config_hygiene_allows_backend_for_tools_not_in_registry(
    monkeypatch, tmp_path
) -> None:
    """Short-name rule applies only when a registry entry exists; PyPI/GitHub-only tools never block."""
    doc_mod = _load_task_module("doctor_checks")
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text(
        '[tools]\n"pipx:repowise" = "0.62.0"\n"github:example/notinregistry" = "1.0.0"\nhk = "1.0.0"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        doc_mod,
        "_load_mise_registry_map",
        lambda: {"aqua:jdx/hk": ("hk", ["aqua:jdx/hk"])},
    )
    errs = doc_mod.check_config_hygiene(tmp_path)
    assert not any("canonical mise registry short name" in e for e in errs), errs


def test_repowise_fallback_rejects_values_repowise_reads_as_enabled(tmp_path) -> None:
    """`enabled: disabled` is not a repowise FALSY spelling, so it must not count as guarded."""
    doc_mod = _load_task_module("doctor_checks")
    lib = doc_mod._load_reviewer_plugins_lib(_reviewer_repo(tmp_path))
    assert not lib._guarded_fallback("distill:\n  commands:\n    enabled: disabled\n")
    assert lib._guarded_fallback("distill:\n  commands:\n    permission: deny\n")


def test_reviewer_plugins_lib_parses_on_python39() -> None:
    """Hooks/bootstrap may run under /usr/bin/python3 (3.9): no PEP 758 bare-tuple excepts."""
    import ast

    src = (
        Path(__file__).resolve().parents[1]
        / "unix/home/.config/mise/lib/reviewer_plugins.py"
    ).read_text(encoding="utf-8")
    ast.parse(src, feature_version=(3, 9))


def test_repowise_telemetry_reads_persistent_consent(tmp_path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    lib = doc_mod._load_reviewer_plugins_lib(_reviewer_repo(tmp_path / "repo"))
    home = tmp_path / "home"
    assert lib.repowise_telemetry_enabled(home) is True
    (home / ".repowise").mkdir(parents=True)
    (home / ".repowise" / "platform.json").write_text('{"telemetry_enabled": false}')
    assert lib.repowise_telemetry_enabled(home) is False


@pytest.mark.parametrize(
    ("rc", "failed"), [(0, False), (1, True), (-9, True), (130, True)]
)
def test_reviewer_sync_failure_detection(tmp_path, rc, failed) -> None:
    """A CLI killed by a signal (negative rc) must count as a failed sync."""
    doc_mod = _load_task_module("doctor_checks")
    lib = doc_mod._load_reviewer_plugins_lib(_reviewer_repo(tmp_path))
    line = lib._result("claude plugin install x@y", rc, "boom\nreal error")
    assert lib.sync_failed([line, "ok: /tmp/rc=1-repo"]) is failed
    if failed:
        assert line.endswith("real error")
    assert lib.sync_failed(["guarded: /home/u/dev/rc=5"]) is False


def test_reviewer_sync_never_removes_mcp_servers(monkeypatch, tmp_path) -> None:
    """Owner rule: sync never deletes locally configured MCP servers (even ones a manifest once retired)."""
    doc_mod = _load_task_module("doctor_checks")
    lib = doc_mod._load_reviewer_plugins_lib(_reviewer_repo(tmp_path / "repo"))
    calls: list[list[str]] = []
    monkeypatch.setattr(lib, "_bin", lambda n, _h: n if n == "claude" else None)
    monkeypatch.setattr(
        lib, "claude_state", lambda _c: ({"graphify@graphify"}, {"graphify"})
    )
    monkeypatch.setattr(lib, "claude_mcp_status", lambda _c, _n: "\u2714 Connected")
    monkeypatch.setattr(
        lib, "_run", lambda argv, timeout=180: calls.append(argv) or (0, "ok")
    )
    monkeypatch.setattr(lib, "repowise_repos", lambda _r: [])
    manifest = {
        "claude": {
            "plugins": ["graphify@graphify"],
            "retired_mcps": ["graphify-reviews"],
        }
    }
    lib.sync(manifest, tmp_path)
    assert not any(a[1:3] == ["mcp", "remove"] for a in calls), calls
    real = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "unix/home/.config/mise/assets/reviewer-plugins.json"
        ).read_text()
    )
    assert "retired_mcps" not in real["claude"]


@pytest.mark.parametrize("pre_existing", [False, True])
def test_repowise_init_cleans_only_its_own_parent_stub(tmp_path, pre_existing) -> None:
    """When repowise redirects to a child repo, drop the parent stub only if this run created it."""
    import shutil as _sh

    root = Path(__file__).resolve().parents[1]
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "repowise"
    # Fake `repowise init <args> <dir>`: index the single child repo instead of <dir>.
    fake.write_text(
        '#!/bin/sh\nfor a; do last="$a"; done\nmkdir -p "$last/app/.repowise" && touch "$last/app/.repowise/wiki.db"\n'
    )
    fake.chmod(0o755)
    work = tmp_path / "work"
    (work / "app").mkdir(parents=True)
    if pre_existing:
        (work / ".repowise").mkdir()
        (work / ".repowise" / "config.yaml").write_text("embedder: local\n")
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(tmp_path / "home"),
    }
    task = root / "unix/home/.config/mise/tasks/repowise/init"
    subprocess.run(
        [_sh.which("bash") or "bash", str(task), str(work)],
        check=True,
        env=env,
        capture_output=True,
        text=True,
    )
    assert (work / "app" / ".repowise" / "config.yaml").is_file()
    if pre_existing:
        assert "embedder: local" in (work / ".repowise" / "config.yaml").read_text()
    else:
        assert not (work / ".repowise").exists()


def test_config_hygiene_rejects_global_flag_fetch_killers(
    tmp_path, monkeypatch
) -> None:
    """DO_NOT_TRACK et al. in global mise [env] drop /ship and /steward from every new Claude session."""
    doc_mod = _load_task_module("doctor_checks")
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text(
        '[env]\nDO_NOT_TRACK = "1"\nREPOWISE_TELEMETRY_DISABLED = "1"\n'
    )
    monkeypatch.setattr(doc_mod, "_load_mise_registry_map", lambda: {})
    errors = doc_mod.check_config_hygiene(tmp_path)
    assert any("DO_NOT_TRACK" in e and "/ship" in e for e in errors), errors
    assert not any("REPOWISE_TELEMETRY_DISABLED" in e for e in errors), errors
    frag = mise_dir / "conf.d" / "x" / "mise.toml"
    frag.parent.mkdir(parents=True)
    frag.write_text('[env]\nDISABLE_TELEMETRY = "1"\n')
    (tmp_path / "mise.toml").write_text('[env]\nCLAUDE_CODE_DISABLE_SHIP = "1"\n')
    errors = doc_mod.check_config_hygiene(tmp_path)
    assert any(
        "conf.d/x/mise.toml" in e and "DISABLE_TELEMETRY" in e for e in errors
    ), errors
    assert any(
        e.startswith("config-hygiene: mise.toml") and "CLAUDE_CODE_DISABLE_SHIP" in e
        for e in errors
    ), errors


@pytest.mark.parametrize("registry_available", [False, True])
def test_config_hygiene_flag_fetch_edge_cases(
    tmp_path, monkeypatch, registry_available
) -> None:
    """`= false` unsets (allowed); FEATURE_FLAGS, Dockerfile ENV and unparsable fragments are reported."""
    doc_mod = _load_task_module("doctor_checks")
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text(
        '[env]\nDO_NOT_TRACK = false\nCLAUDE_CODE_DISABLE_FEATURE_FLAGS = "1"\n'
    )
    bad = mise_dir / "conf.d" / "bad" / "mise.toml"
    bad.parent.mkdir(parents=True)
    bad.write_text("[env\n")
    dockerfile = tmp_path / "docker" / "ubuntu" / "Dockerfile"
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text(
        '# DO_NOT_TRACK=1 is fine in a comment\nRUN DO_NOT_TRACK=1 true\nENV container=docker \\\n    DISABLE_TELEMETRY=1\nENV DISABLE_GROWTHBOOK 1\nENV\tCLAUDE_CODE_DISABLE_SHIP=1\nENV EXAMPLE="env DO_NOT_TRACK=1 api_runner"\n'
    )
    monkeypatch.setattr(
        doc_mod,
        "_load_mise_registry_map",
        lambda: (_ for _ in ()).throw(OSError("no mise")),
    )
    if registry_available:
        monkeypatch.setattr(doc_mod, "_load_mise_registry_map", lambda: {})
    errors = doc_mod.check_config_hygiene(tmp_path)
    assert not any("DO_NOT_TRACK" in e for e in errors), errors
    assert any("CLAUDE_CODE_DISABLE_FEATURE_FLAGS" in e for e in errors), errors
    assert any("conf.d/bad/mise.toml" in e and "cannot parse" in e for e in errors), (
        errors
    )
    assert any(
        "docker/ubuntu/Dockerfile" in e and "DISABLE_TELEMETRY" in e for e in errors
    ), errors
    assert any("failed to load `mise registry`" in e for e in errors) == (
        not registry_available
    )
    assert any(
        "docker/ubuntu/Dockerfile" in e and "DISABLE_GROWTHBOOK" in e for e in errors
    ), errors
    assert not any("Dockerfile" in e and "DO_NOT_TRACK" in e for e in errors), errors
    assert any("Dockerfile" in e and "CLAUDE_CODE_DISABLE_SHIP" in e for e in errors), (
        errors
    )


def test_config_hygiene_flag_fetch_shell_and_extra_configs(tmp_path) -> None:
    """Managed shell exports, dotted/flat mise configs and `ENV<TAB>` are caught; command prefixes are not."""
    doc_mod = _load_task_module("doctor_checks")
    home = tmp_path / "unix" / "home"
    mise_dir = home / ".config" / "mise"
    (mise_dir / "conf.d").mkdir(parents=True)
    (mise_dir / "conf.d" / "flat.toml").write_text('[env]\nDO_NOT_TRACK = "1"\n')
    (tmp_path / ".mise.toml").write_text('[env]\nDISABLE_TELEMETRY = "1"\n')
    (home / ".zshenv").write_text(
        "export DO_NOT_TRACK=1\nDISABLE_GROWTHBOOK=1 some-cmd\n"
    )
    zrc = home / ".config" / "zsh" / ".zshrc.d" / "50-x.zsh"
    zrc.parent.mkdir(parents=True)
    zrc.write_text("# export CLAUDE_CODE_DISABLE_SHIP=1\nCLAUDE_CODE_DISABLE_SHIP=1\n")
    dockerfile = tmp_path / "docker" / "x" / "Dockerfile"
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text("ENV\tDO_NOT_TRACK=1\n")
    errors = doc_mod._check_flag_fetch_env(tmp_path, mise_dir)
    assert any("conf.d/flat.toml" in e and "DO_NOT_TRACK" in e for e in errors), errors
    assert any(".mise.toml" in e and "DISABLE_TELEMETRY" in e for e in errors), errors
    assert any(".zshenv exports DO_NOT_TRACK" in e for e in errors), errors
    assert not any("DISABLE_GROWTHBOOK" in e for e in errors), errors
    assert any("50-x.zsh exports CLAUDE_CODE_DISABLE_SHIP" in e for e in errors), errors
    assert any("docker/x/Dockerfile" in e and "DO_NOT_TRACK" in e for e in errors), (
        errors
    )


@pytest.mark.parametrize(
    ("line", "expected_names"),
    [
        (
            'export X="a b#c" DISABLE_TELEMETRY=1 DO_NOT_TRACK=1',
            {"DISABLE_TELEMETRY", "DO_NOT_TRACK"},
        ),
        ("export X=a#b DISABLE_TELEMETRY=1", {"DISABLE_TELEMETRY"}),
        ("declare -x X=1 DISABLE_TELEMETRY=1", {"DISABLE_TELEMETRY"}),
        ("typeset -x X=1 DISABLE_TELEMETRY=1", {"DISABLE_TELEMETRY"}),
        ('DISABLE_TELEMETRY="a b" # startup assignment', {"DISABLE_TELEMETRY"}),
        ("DISABLE_TELEMETRY=1 command", set()),
        ("export X=1; echo DISABLE_TELEMETRY=1", set()),
        ('export X="unfinished DISABLE_TELEMETRY=1', {"DISABLE_TELEMETRY"}),
        ('DISABLE_TELEMETRY="unfinished', {"DISABLE_TELEMETRY"}),
        ('true;DISABLE_TELEMETRY="unfinished', {"DISABLE_TELEMETRY"}),
        ("cd x; export DISABLE_TELEMETRY=1", {"DISABLE_TELEMETRY"}),
        ("true && declare -x DO_NOT_TRACK=1", {"DO_NOT_TRACK"}),
        ("true | typeset -x DISABLE_GROWTHBOOK=1", {"DISABLE_GROWTHBOOK"}),
        ("cd x; # export DISABLE_TELEMETRY=1", set()),
        ('echo ";" export DISABLE_TELEMETRY=1', set()),
        ("export X=1 # DISABLE_TELEMETRY=1", set()),
        ('export X="DISABLE_TELEMETRY=1"', set()),
        ("typeset X=1 DISABLE_TELEMETRY=1", set()),
    ],
)
def test_config_hygiene_flag_fetch_shell_assignments(
    tmp_path: Path, line: str, expected_names: set[str]
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    home = tmp_path / "unix" / "home"
    home.mkdir(parents=True)
    (home / ".zshenv").write_text(f"{line}\n", encoding="utf-8")

    errors = doc_mod._check_flag_fetch_env(tmp_path, home / ".config" / "mise")

    assert len(errors) == len(expected_names)
    for name in expected_names:
        assert any(f".zshenv exports {name};" in error for error in errors)


def test_config_hygiene_rejects_auto_venv_on_path(tmp_path, monkeypatch) -> None:
    """uv_venv_auto / [env] _.python.venv put .venv/bin on PATH, which blocks the /ship watch."""
    doc_mod = _load_task_module("doctor_checks")
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text('[env]\n_.python.venv = { path = ".venv" }\n')
    (tmp_path / "mise.toml").write_text('[settings]\npython.uv_venv_auto = "source"\n')
    monkeypatch.setattr(doc_mod, "_load_mise_registry_map", lambda: {})
    errors = doc_mod.check_config_hygiene(tmp_path)
    assert any(
        e.startswith("config-hygiene: mise.toml") and "uv_venv_auto" in e
        for e in errors
    ), errors
    assert any("config.toml [env] _.python.venv" in e for e in errors), errors
    (tmp_path / "mise.toml").write_text("[settings]\npython.uv_venv_auto = false\n")
    (mise_dir / "config.toml").write_text("[env]\nX = '1'\n")
    assert not any("venv" in e for e in doc_mod.check_config_hygiene(tmp_path))


def test_config_hygiene_venv_guard_tolerates_odd_tables(tmp_path, monkeypatch) -> None:
    doc_mod = _load_task_module("doctor_checks")
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text(
        'settings = "x"\n[env]\nMISE_PYTHON_UV_VENV_AUTO = "source"\n'
    )
    monkeypatch.setattr(doc_mod, "_load_mise_registry_map", lambda: {})
    errors = doc_mod.check_config_hygiene(tmp_path)
    assert any("uv_venv_auto = 'source'" in e for e in errors), errors


def test_no_repo_skills_allows_claude_runtime_state(tmp_path) -> None:
    """/ship watch timers create .claude/scheduled_tasks.lock; only skill dirs may fail the check."""
    root = Path(__file__).resolve().parents[1]
    cmd = merged_config(project_config_paths(root))["doctor"]["checks"][
        "no-repo-skills"
    ]["run"]

    def run() -> int:
        return subprocess.run(["bash", "-c", cmd], cwd=tmp_path, check=False).returncode

    assert run() == 0
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "scheduled_tasks.lock").write_text("")
    assert run() == 0
    (tmp_path / ".claude" / "skills").mkdir()
    assert run() != 0
    (tmp_path / ".claude" / "skills").rmdir()
    (tmp_path / ".agents" / "skills").mkdir(parents=True)
    assert run() != 0


def test_claude_ship_env_flags_managed_settings(tmp_path, monkeypatch) -> None:
    """Managed Claude settings must not disable feature-flag fetching or the ship skills."""
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    assets = tmp_path / "unix/home/.config/mise/assets/claude"
    assets.mkdir(parents=True)
    (assets / "settings-common.json").write_text(
        '{"env": {"CLAUDE_CODE_BRIEF": "1"}, "disableClaudeAiConnectors": true,'
        ' "enabledPlugins": {"finance@synced": false, "productivity@synced": false}}'
    )
    errors, msg = doc_mod.check_claude_ship_env(tmp_path)
    assert errors == [] and "not probed" in msg
    (assets / "bad.json").write_text(
        '{"env": {"DISABLE_TELEMETRY": "1"}, "skillOverrides": {"steward": "off"}, "disableBundledSkills": true}'
    )
    (assets / "env-mac.json.tera").write_text(
        '{"env": {"DO_NOT_TRACK": "{{ x }}"}, "skillOverrides": {"ship-local": "off"}, "disableBundledSkills": true}'
    )
    errors, _ = doc_mod.check_claude_ship_env(tmp_path)
    joined = "\n".join(errors)
    for needle in (
        "DISABLE_TELEMETRY",
        "turns off steward",
        "disableBundledSkills",
        "env-mac.json.tera sets DO_NOT_TRACK",
        "env-mac.json.tera skillOverrides turns off ship-local",
        "env-mac.json.tera disableBundledSkills",
    ):
        assert needle in joined, errors


def _pr_ship_sandbox(tmp_path, checks: str) -> tuple[list[str], dict[str, str]]:
    """Temp wt/* repo with a bare origin and a fake gh that serves canned API answers."""
    root = Path(__file__).resolve().parents[1]
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "wt/demo", str(work)], check=True)
    git = [
        "git",
        "-C",
        str(work),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
    ]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run([*git, "remote", "add", "origin", str(origin)], check=True)
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    # tasks/pr/ship runs the pre-push reviewers from PATH; stubs keep the test from starting a billed live review.
    for reviewer in ("codex", "claude"):
        (bindir / reviewer).write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        (bindir / reviewer).chmod(0o755)
    (tmp_path / "checks.tsv").write_text(checks)
    fake = bindir / "gh"
    fake.write_text(
        f"""#!/bin/sh
case "$*" in
  "repo view"*)
    case "$*" in *autoMergeAllowed*) echo 'Unknown JSON field: "autoMergeAllowed"' >&2; exit 1 ;; esac
    printf '%s\\n' '{{"nameWithOwner":"ray-manaloto/dotfiles-v2","defaultBranchRef":{{"name":"main"}}}}' ;;
  "api repos/ray-manaloto/dotfiles-v2")
    printf '%s\\n' '{{"allow_auto_merge":false}}' ;;
  "api user"*)
    printf '%s\\n' '{{"id":1428022,"login":"sortakool"}}' ;;
  "pr list"*)
    printf '%s\\n' '[{{"number":7}}]' ;;
  "pr view"*)
    head_oid="$(git rev-parse HEAD)"
    printf '{{"state":"OPEN","url":"https://github.com/ray-manaloto/dotfiles-v2/pull/7","isDraft":false,"isCrossRepository":false,"headRefName":"wt/demo","baseRefName":"main","headRefOid":"%s","mergeCommit":null,"commits":[{{"committedDate":"1970-01-01T00:00:00Z"}}],"body":"- [x] post-task-learn rev-demo | no new proposals","autoMergeRequest":null,"comments":[]}}\\n' "$head_oid" ;;
  "pr comment"*) ;;
  *actions/workflows*)
    python3 -I -c 'import json, os; rows = [l.split("\\t") for l in os.environ.get("FAKE_GH_WORKFLOWS", "").splitlines() if l.strip()]; print(json.dumps([dict(workflows=[dict(name=r[0], state=r[1], path=r[2]) for r in rows])]))' ;;
  *rules/branches/main*)
    if [ -n "$FAKE_GH_403_RULES" ]; then
      echo "HTTP 403 Forbidden" >&2
      exit 1
    fi
    if [ -n "$FAKE_GH_EMPTY_RULES" ]; then
      printf '%s\\n' '[[]]'
      exit 0
    fi
    if [ -n "$FAKE_GH_FAIL_RULES" ]; then
      echo "HTTP 500 API down" >&2
      exit 1
    fi
    printf '%s\\n' '[ [{{"type":"required_status_checks","parameters":{{"required_status_checks":[{{"context":"Lint, Gates, and Tests"}},{{"context":"Bootstrap Convergence"}}]}}}}] ]' ;;
  *check-runs*)
    if [ -n "$FAKE_GH_ACTIONS" ]; then cat "$FAKE_GH_ACTIONS/checks"; exit $?; fi
    python3 -I -c 'import json; rows = [l.split("\\t") for l in open("{tmp_path}/checks.tsv", encoding="utf-8").read().splitlines() if l.strip()]; print(json.dumps([dict(check_runs=[dict(name=r[0], status=r[1], conclusion=(r[2] if len(r) > 2 and r[2] else None)) for r in rows])]))' ;;
  */actions/jobs/*) cat "$FAKE_GH_ACTIONS/job-${{2##*/}}" ;;
  */actions/runs/7/attempts/1) cat "$FAKE_GH_ACTIONS/attempt" ;;
  */actions/runs/7/attempts/1/jobs?per_page=100) cat "$FAKE_GH_ACTIONS/jobs" ;;
  "run view 7 --repo ray-manaloto/dotfiles-v2 --attempt 1 --job 20 --log")
    cat "$FAKE_GH_ACTIONS/log" ;;
  *"/comments"*)
    printf '%s\\n' '[]' ;;
  "event listen"*) exit 8 ;;
  *) echo unexpected gh "$*" >&2; exit 1 ;;
esac
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    state = tmp_path / "xdg-state" / "agy-learn"
    state.mkdir(parents=True)
    (state / "reviews.jsonl").write_text(
        json.dumps(
            {
                "plan_id": "demo",
                "plan_key": str(work / ".planning/demo/task_plan.md"),
                "review_id": "rev-demo",
                "outcome": "no_new_proposals",
                "timestamp_unix_ns": 1,
            }
        )
        + "\n"
    )
    env = {
        # Drop the caller's usage_* flags: under `mise run pr:ship` the outer run's --body-file and
        # --title leak into this sandboxed pr:ship and change its verdicts.
        **{k: v for k, v in os.environ.items() if not k.startswith("usage_")},
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "usage_skip_local_gates": "1",
        "usage_max_waits": "2",
        "PLAN_ID": "demo",
        "XDG_STATE_HOME": str(state.parent),
        "SHIPKIT_NO_SLEEP": "1",
        # The sandbox push must not run this host's global config-based git hooks (hk, gh-doctor).
        "HK": "0",
    }
    return ["/bin/bash", str(root / "tasks/pr/ship")], {
        **env,
        "PWD": str(work),
        "_WORK": str(work),
    }


@pytest.mark.parametrize(
    ("checks", "code", "needle"),
    [
        (
            "Lint, Gates, and Tests\tcompleted\tsuccess\nBootstrap Convergence\tcompleted\tsuccess\n",
            0,
            "READY #7",
        ),
        (
            "Lint, Gates, and Tests\tcompleted\tfailure\nBootstrap Convergence\tcompleted\tsuccess\n",
            1,
            "RED",
        ),
        # A check whose name only ends in a required name must not count (exact match).
        (
            "Not Bootstrap Convergence\tcompleted\tsuccess\nLint, Gates, and Tests\tcompleted\tsuccess\n",
            2,
            "TIMEOUT",
        ),
    ],
)
def test_pr_ship_verdicts(tmp_path, checks, code, needle) -> None:
    cmd, env = _pr_ship_sandbox(tmp_path, checks)
    proc = subprocess.run(
        cmd,
        cwd=env["_WORK"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == code, proc.stdout + proc.stderr
    assert needle in proc.stdout + proc.stderr
    # The fake gh has no reviews field: asking Graphify fails, which is one line and never changes the verdict.
    assert proc.stderr.count("could not ask Graphify") == 1
    if code == 0:
        assert "--merge --match-head-commit" in proc.stdout


@pytest.mark.parametrize("expect", ["match", "moved"])
def test_pr_ship_binds_to_the_reship_validated_head(tmp_path, expect) -> None:
    """pr:reship passes the sha it validated (DOTFILES_RESHIP_HEAD); pr:ship refuses before shipkit when HEAD moved."""
    cmd, env = _pr_ship_sandbox(
        tmp_path,
        "Lint, Gates, and Tests\tcompleted\tsuccess\nBootstrap Convergence\tcompleted\tsuccess\n",
    )
    head = subprocess.run(
        ["git", "-C", env["_WORK"], "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    env["DOTFILES_RESHIP_HEAD"] = head if expect == "match" else "0" * 40
    proc = subprocess.run(
        cmd,
        cwd=env["_WORK"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if expect == "match":
        assert proc.returncode == 0, proc.stdout + proc.stderr
    else:
        assert proc.returncode == 2, proc.stdout + proc.stderr
        assert (
            f"HEAD is {head[:8]}, not the 00000000 pr:reship validated" in proc.stderr
        )
        assert "READY" not in proc.stdout


def _ship_from_dotfiles_v2(tmp_path, env) -> None:
    """The sandbox as dotfiles-v2: only the push still goes to the local origin, and its prerequisites hold."""
    url = "https://github.com/ray-manaloto/dotfiles-v2.git"
    for args in (
        ["remote", "set-url", "--push", "origin", str(tmp_path / "origin.git")],
        ["remote", "set-url", "origin", url],
        ["update-ref", "refs/remotes/origin/main", "HEAD"],
    ):
        subprocess.run(["git", *args], cwd=env["_WORK"], check=True)
    mise = tmp_path / "bin/mise"
    mise.write_text(
        f'#!/bin/sh\ncase "$*" in *" deps uv "*) exit 0 ;; esac\nexec "{shutil.which("mise")}" "$@"\n'
    )
    mise.chmod(0o755)


@pytest.mark.parametrize(
    ("allowed", "conclusion", "expected"),
    [
        (True, "skipped", "READY #7"),
        (True, "neutral", "READY #7"),
        (True, "failure", "RED"),
        (False, "skipped", "RED"),
    ],
)
def test_pr_ship_follows_the_skip_setting_of_another_project(
    tmp_path, allowed, conclusion, expected
):
    cmd, env = _pr_ship_sandbox(
        tmp_path, f"CI\tcompleted\tsuccess\nReview bot\tcompleted\t{conclusion}\n"
    )
    env["FAKE_GH_EMPTY_RULES"] = "1"  # no required checks
    work = Path(env["_WORK"])
    setting = f"[ship]\nallow_skipped_checks = {str(allowed).lower()}\n"
    (work / ".shipkit.toml").write_text(setting)
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    for args in (["add", ".shipkit.toml"], [*who, "commit", "-q", "-m", "settings"]):
        subprocess.run(["git", *args], cwd=work, env=env, check=True)
    proc = subprocess.run(
        cmd, cwd=work, env=env, capture_output=True, text=True, timeout=120
    )
    assert expected in proc.stdout + proc.stderr, proc.stdout + proc.stderr
    assert proc.returncode == (1 if expected == "RED" else 0)


@pytest.mark.parametrize(
    ("lint", "bootstrap", "changes", "docs_only", "expected"),
    [
        ("skipped", "skipped", "success", "true", "READY #7"),
        ("skipped", "success", "success", "false", "RED"),
        ("skipped", "skipped", "failure", "true", "RED"),
        ("success", "success", "success", "false", "READY #7"),
        ("skipped", "failure", "success", "true", "RED"),
    ],
)
def test_pr_ship_docs_only_skips(
    tmp_path, lint, bootstrap, changes, docs_only, expected
):
    cmd, env = _pr_ship_sandbox(tmp_path, "")
    _ship_from_dotfiles_v2(tmp_path, env)
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=env["_WORK"], text=True
    ).strip()
    env["FAKE_GH_ACTIONS"] = str(tmp_path)
    jobs = []
    for job_id, name, conclusion in (
        (11, "Lint, Gates, and Tests", lint),
        (12, "Bootstrap Convergence", bootstrap),
        (20, "Changes", changes),
    ):
        job = dict(
            id=job_id,
            name=name,
            status="completed",
            conclusion=conclusion,
            head_sha=head,
            run_id=7,
            run_attempt=1,
        )
        jobs.append(job)
        (tmp_path / f"job-{job_id}").write_text(json.dumps(job))
    checks = [dict(job, app={"slug": "github-actions"}) for job in jobs]
    (tmp_path / "checks").write_text(json.dumps([{"check_runs": checks}]))
    (tmp_path / "jobs").write_text(json.dumps([{"jobs": jobs}]))
    result = "failure" if "failure" in (lint, bootstrap, changes) else "success"
    attempt = dict(
        id=7, run_attempt=1, head_sha=head, status="completed", conclusion=result
    )
    (tmp_path / "attempt").write_text(json.dumps(attempt))
    (tmp_path / "log").write_text(
        f"Changes\tClassify changed paths\t2026-12-03T00:00:00Z docs_only={docs_only}\n"
    )
    proc = subprocess.run(
        cmd, cwd=env["_WORK"], env=env, capture_output=True, text=True, timeout=120
    )
    assert proc.returncode == (1 if expected == "RED" else 0), proc.stdout + proc.stderr
    assert expected in proc.stdout + proc.stderr


def test_pr_ship_refuses_disabled_workflow_for_required_check(tmp_path) -> None:
    """A disabled workflow's check never starts: refuse with the cause instead of waiting to time out."""
    cmd, env = _pr_ship_sandbox(tmp_path, "")
    env["FAKE_GH_WORKFLOWS"] = (
        "Lint, Gates, and Tests\tdisabled_manually\t.github/workflows/ci.yml\n"
        "Scheduled Health Audit\tdisabled_inactivity\t.github/workflows/health.yml\n"
        "CI\tactive\t.github/workflows/ci.yml\n"
    )
    proc = subprocess.run(
        cmd,
        cwd=env["_WORK"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert "is disabled_manually and produces required check" in proc.stderr
    assert "Scheduled Health" not in proc.stderr


@pytest.mark.parametrize(
    ("job_line", "code"),
    [
        # A job whose name only contains a required name, and a step with that exact name, do not produce it.
        (
            "    name: Bootstrap Convergence (docs)\n    steps:\n      - name: Bootstrap Convergence\n",
            2,
        ),
        # A job-level name that equals the required context does.
        ('    name: "Bootstrap Convergence"\n', 3),
    ],
)
def test_pr_ship_disabled_workflow_matches_whole_job_names(
    tmp_path, job_line, code
) -> None:
    cmd, env = _pr_ship_sandbox(
        tmp_path, "Lint, Gates, and Tests\tcompleted\tsuccess\n"
    )
    wf = Path(env["_WORK"]) / ".github/workflows/docs.yml"
    wf.parent.mkdir(parents=True)
    wf.write_text("name: Docs\non:\n  push:\njobs:\n  docs:\n" + job_line)
    git = [
        "git",
        "-C",
        env["_WORK"],
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "-c",
        "core.hooksPath=/dev/null",
    ]
    subprocess.run([*git, "add", ".github/workflows/docs.yml"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "wf"], check=True)
    env["FAKE_GH_WORKFLOWS"] = "Docs\tdisabled_manually\t.github/workflows/docs.yml\n"
    proc = subprocess.run(
        cmd,
        cwd=env["_WORK"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == code, proc.stdout + proc.stderr
    assert ("produces required check 'Bootstrap Convergence'" in proc.stderr) == (
        code == 3
    )


def test_pr_ship_reports_not_started_distinct_from_failed(tmp_path) -> None:
    cmd, env = _pr_ship_sandbox(
        tmp_path, "Lint, Gates, and Tests\tcompleted\tsuccess\n"
    )
    proc = subprocess.run(
        cmd,
        cwd=env["_WORK"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "NOT STARTED" in proc.stderr and "Bootstrap Convergence" in proc.stderr
    assert "failed:" not in proc.stdout


def test_pr_ship_api_failure_exits_4(tmp_path) -> None:
    """A GitHub API outage must not look like a red check, a refusal, or a moved head."""
    cmd, env = _pr_ship_sandbox(tmp_path, "")
    env |= {"FAKE_GH_FAIL_RULES": "1", "PR_SHIP_RETRY_SLEEP": "0"}
    proc = subprocess.run(
        cmd,
        cwd=env["_WORK"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 4, proc.stdout + proc.stderr
    assert "GitHub API unavailable" in proc.stderr


@pytest.mark.parametrize("mode", ["403", "empty"])
def test_pr_ship_degraded_ruleset_falls_back_to_repo_declared(tmp_path, mode) -> None:
    """When rules/branches returns 403 or empty, .shipkit.toml required_checks fails closed."""
    cmd, env = _pr_ship_sandbox(
        tmp_path, "Lint, Gates, and Tests\tcompleted\tsuccess\n"
    )
    work = Path(env["_WORK"])
    root = Path(__file__).resolve().parents[1]
    (work / ".shipkit.toml").write_bytes((root / ".shipkit.toml").read_bytes())
    git = [
        "git",
        "-C",
        str(work),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "-c",
        "core.hooksPath=/dev/null",
    ]
    subprocess.run([*git, "add", ".shipkit.toml"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "add shipkit config"], check=True)
    env["FAKE_GH_403_RULES" if mode == "403" else "FAKE_GH_EMPTY_RULES"] = "1"
    proc = subprocess.run(
        cmd,
        cwd=env["_WORK"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "repo-declared" in proc.stdout + proc.stderr
    assert "NOT STARTED" in proc.stderr and "Bootstrap Convergence" in proc.stderr
    assert "READY #" not in proc.stdout


def test_pr_ship_final_read_after_last_wait(tmp_path) -> None:
    """A result that lands during the last wait is reported, not turned into a timeout."""
    cmd, env = _pr_ship_sandbox(tmp_path, "")
    checks = tmp_path / "checks.tsv"
    # The fake gh's `event listen` writes the final state, simulating CI finishing during the wait.
    fake = tmp_path / "bin" / "gh"
    fake.write_text(
        fake.read_text().replace(
            '"event listen"*) exit 8 ;;',
            f'"event listen"*) printf "Lint, Gates, and Tests\\tcompleted\\tfailure\\nBootstrap Convergence\\tcompleted\\tsuccess\\n" > "{checks}"; exit 8 ;;',
        )
    )
    env["usage_max_waits"] = "1"
    proc = subprocess.run(
        cmd,
        cwd=env["_WORK"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "RED" in proc.stderr


def test_claude_ship_env_live_without_settings_file(tmp_path, monkeypatch) -> None:
    """A host with no ~/.claude/settings.json has nothing that disables /ship."""
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.delenv("CI", raising=False)
    for name in doc_mod._FLAG_FETCH_KILLERS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setattr(doc_mod.Path, "home", classmethod(lambda cls: tmp_path))
    (tmp_path / "unix/home/.config/mise/assets/claude").mkdir(parents=True)
    errors, _ = doc_mod.check_claude_ship_env(tmp_path)
    assert errors == []
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/settings.json").write_text('{"env": {"DO_NOT_TRACK": "1"}}')
    errors, _ = doc_mod.check_claude_ship_env(tmp_path)
    assert any("~/.claude/settings.json env sets DO_NOT_TRACK" in e for e in errors), (
        errors
    )


@pytest.mark.parametrize(
    ("settings", "needle"),
    [
        (
            {"disableClaudeAiConnectors": False},
            "disableClaudeAiConnectors=false turns claude.ai connectors on",
        ),
        (
            {"env": {"ENABLE_CLAUDEAI_MCP_SERVERS": "true"}},
            "ENABLE_CLAUDEAI_MCP_SERVERS turns claude.ai connectors on",
        ),
        (
            {"permissions": {"deny": []}},
            "no managed Claude settings file sets disableClaudeAiConnectors=true",
        ),
        (
            {"enabledPlugins": {"finance@synced": True}},
            "enabledPlugins turns finance@synced on",
        ),
        (
            {"enabledPlugins": {"finance@synced": False}},
            "no managed Claude settings file sets enabledPlugins false for finance@synced and productivity@synced",
        ),
    ],
)
def test_claude_ship_env_keeps_connectors_off(
    tmp_path, monkeypatch, settings, needle
) -> None:
    """Owner rule: claude.ai connectors stay off unless needed; MCP denies themselves are fine."""
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    assets = tmp_path / "unix/home/.config/mise/assets/claude"
    assets.mkdir(parents=True)
    (assets / "x.json").write_text(json.dumps(settings))
    errors, _ = doc_mod.check_claude_ship_env(tmp_path)
    assert any(needle in e for e in errors), errors
    (assets / "x.json").write_text(
        json.dumps(
            {
                "disableClaudeAiConnectors": True,
                "enabledPlugins": {
                    "finance@synced": False,
                    "productivity@synced": False,
                    "egm@egm": True,
                },
                "deniedMcpServers": [{"serverName": "plugin:apify:apify"}],
                "permissions": {"deny": ["mcp__clion__*"]},
            }
        )
    )
    (assets / "y.json.tera").write_text('{"disableClaudeAiConnectors": false}')
    errors, _ = doc_mod.check_claude_ship_env(tmp_path)
    assert errors == [
        "claude-ship-env: unix/home/.config/mise/assets/claude/y.json.tera turns claude.ai connectors on"
    ], errors


def test_claude_ship_env_reads_connector_plugins_in_templates(
    tmp_path, monkeypatch
) -> None:
    """A .json.tera fragment counts for (and against) the connector-plugin rule, like the JSON ones."""
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    assets = tmp_path / "unix/home/.config/mise/assets/claude"
    assets.mkdir(parents=True)
    (assets / "x.json").write_text('{"disableClaudeAiConnectors": true}')
    (assets / "y.json.tera").write_text(
        '{"enabledPlugins": {"finance@synced": false, "productivity@synced": false}}'
    )
    errors, _ = doc_mod.check_claude_ship_env(tmp_path)
    assert errors == [], errors
    (assets / "y.json.tera").write_text(
        '{"enabledPlugins": {"finance@synced": true, "productivity@synced": false}}'
    )
    errors, _ = doc_mod.check_claude_ship_env(tmp_path)
    assert any(
        "y.json.tera enabledPlugins turns finance@synced on" in e for e in errors
    ), errors


def test_managed_claude_settings_turn_off_connector_plugins() -> None:
    """The real fragment keeps the synced finance/productivity plugins (and their connector MCPs) off."""
    data = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "unix/home/.config/mise/assets/claude/settings-common.json"
        ).read_text()
    )
    assert data["enabledPlugins"] == {
        "finance@synced": False,
        "productivity@synced": False,
        "skill-creator@synced": False,
    }


def test_claude_ship_env_live_requires_connector_plugins_off(
    tmp_path, monkeypatch
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.delenv("CI", raising=False)  # the live check is skipped under CI
    live = {
        "disableClaudeAiConnectors": True,
        "enabledPlugins": {"finance@synced": False},
    }
    (home / ".claude/settings.json").write_text(json.dumps(live))
    errors, _ = doc_mod.check_claude_ship_env(tmp_path)
    assert any(
        "~/.claude/settings.json does not set enabledPlugins false" in e for e in errors
    ), errors
    live["enabledPlugins"]["productivity@synced"] = False
    (home / ".claude/settings.json").write_text(json.dumps(live))
    errors, _ = doc_mod.check_claude_ship_env(tmp_path)
    assert not any("enabledPlugins" in e for e in errors), errors


def test_managed_claude_settings_deny_pdf_server_command() -> None:
    data = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "unix/home/.config/mise/assets/claude/settings-common.json"
        ).read_text()
    )
    assert any(
        "@modelcontextprotocol/server-pdf" in d.get("serverCommand", [])
        for d in data["deniedMcpServers"]
    )


@pytest.mark.skipif(shutil.which("lsof") is None, reason="lock scan needs lsof")
def test_git_index_locks_requires_optional_locks_env_and_flags_stale_locks(
    tmp_path: Path,
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_") or k == "GIT_OPTIONAL_LOCKS"
    }
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env=env)
    (tmp_path / "hk.pkl").write_text('env { ["GIT_OPTIONAL_LOCKS"] = "0" }\n')
    assert doc_mod.check_git_index_locks(tmp_path) == []

    lock = tmp_path / ".git" / "index.lock"
    lock.write_text("")
    assert (
        doc_mod.check_git_index_locks(tmp_path) == []
    )  # fresh: a git command may own it
    later = lock.stat().st_mtime + 600
    errs = doc_mod.check_git_index_locks(tmp_path, now=later)
    assert len(errs) == 1 and "stale" in errs[0] and str(lock) in errs[0]

    lock.unlink()
    (tmp_path / "hk.pkl").write_text(
        'env {\n  ["FOO"] = "1"\n  ["GIT_OPTIONAL_LOCKS"] = "0"\n}\n'
    )
    assert doc_mod.check_git_index_locks(tmp_path) == []  # multi-entry block
    (tmp_path / "hk.pkl").write_text('// env { ["GIT_OPTIONAL_LOCKS"] = "0" }\n')
    errs = doc_mod.check_git_index_locks(tmp_path)
    assert errs and "GIT_OPTIONAL_LOCKS" in errs[0]


def test_main_checkout_on_main_flags_detached_and_off_main_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }

    def git(*args: str, cwd: Path) -> None:
        subprocess.run(
            ["git", *args], cwd=cwd, check=True, env=env, capture_output=True
        )

    main = tmp_path / "main"
    main.mkdir()
    git("init", "-q", "-b", "main", cwd=main)
    git("commit", "-q", "--allow-empty", "-m", "init", cwd=main)
    wt = tmp_path / "wt"
    git("worktree", "add", "-q", "-b", "wt/x", str(wt), cwd=main)

    assert doc_mod.check_main_checkout_on_main(main) == ([], "main checkout is on main")
    assert doc_mod.check_main_checkout_on_main(wt)[0] == []  # from a linked worktree

    git("switch", "-q", "--detach", "wt/x", cwd=main)
    for start in (main, wt):
        errs, _ = doc_mod.check_main_checkout_on_main(start)
        assert len(errs) == 1 and "detached HEAD at" in errs[0]

    git("switch", "-q", "-c", "other", cwd=main)
    errs, _ = doc_mod.check_main_checkout_on_main(wt)
    assert len(errs) == 1 and "branch other" in errs[0]

    monkeypatch.setenv("CI", "1")
    assert doc_mod.check_main_checkout_on_main(wt)[0] == []
    monkeypatch.delenv("CI")
    assert doc_mod.check_main_checkout_on_main(tmp_path)[0] == []  # not a git repo


_DRIFT_ROADMAP = """\
# Roadmap

- [ ] [#23](x) Wave 2A: **Shipped:** `tasks/hub/up` (`abc1234`). **Remaining:**
  `unix/home/.config/mise/config.pc.toml` + `tasks/pc/{up,sync}` Option A cutover
  and `ops/kb-queue` / `work/*` board channels.
- [ ] [#24](x) Wave 2B: **Shipped:** `tasks/hub/up`. **Remaining:** standalone
  `tasks/env/quota` (`env:doctor --smoke`) and `bootstrap:agy`.
  - [ ] Nested item, lowercase marker; remaining: the `docs/x.md` file.
- [ ] Still to do. **Remaining:** `bootstrap:missing`, `@vercel/board@0.56.1`,
  `0.55.0`, `fnox-age.key`, `kb-v2-pc`, `work/*`, `env:doctor --smoke`.
"""


def test_roadmap_drift_flags_remaining_paths_on_main_only() -> None:
    doc_mod = _load_task_module("doctor_checks")
    files = {
        "tasks/hub/up",
        "tasks/pc/up",
        "tasks/pc/sync",
        "tasks/env/quota",
        "unix/home/.config/mise/config.pc.toml",
        "unix/home/.config/mise/tasks/bootstrap/agy",
        "docs/x.md",
    }
    warnings = doc_mod.find_roadmap_drift(_DRIFT_ROADMAP, files)
    assert len(warnings) == 3, warnings
    first, second, third = warnings
    # Reported on the line holding "Remaining:", never for Shipped paths.
    assert first.startswith("roadmap-drift: ROADMAP.md:3 ")
    assert (
        "`unix/home/.config/mise/config.pc.toml`" in first and "`tasks/pc/up`" in first
    )
    assert "`tasks/pc/sync`" in first and "tasks/hub/up" not in first
    assert "ops/kb-queue" not in first
    assert second.startswith("roadmap-drift: ROADMAP.md:6 ")
    assert "`tasks/env/quota`" in second
    assert "`bootstrap:agy (unix/home/.config/mise/tasks/bootstrap/agy)`" in second
    assert third.startswith("roadmap-drift: ROADMAP.md:8 ") and "`docs/x.md`" in third

    # Task names, versions, globs and commands that are not on main never warn.
    files.update({"work/a", "env/doctor", "kb-v2-pc", "fnox-age.key.bak"})
    assert len(doc_mod.find_roadmap_drift(_DRIFT_ROADMAP, files)) == 3
    assert doc_mod.find_roadmap_drift(_DRIFT_ROADMAP, {"tasks/hub/up"}) == []


def test_roadmap_drift_ignores_loose_matches() -> None:
    doc_mod = _load_task_module("doctor_checks")
    files = {"README.md", "mise.toml", "docs/a.md", "tasks/pr/land", "tasks/env/doctor"}

    def drift(text: str) -> list[str]:
        return doc_mod.find_roadmap_drift(f"- [ ] Item. {text}\n", files)

    assert drift("**Remaining:** `README.md` and `mise.toml`.") == []  # basenames
    assert drift("**Remaining:** the `docs/` dir and `tasks/pr` dir.") == []  # dirs
    assert drift("**Remaining:** extend `tasks/env/doctor`.") == []
    assert drift("**Remaining:** Harden the existing `tasks/env/doctor`.") == []
    assert drift("**Remaining:** X. **Shipped:** `tasks/pr/land`") == []
    assert drift("Remaining: X. Shipped: `tasks/pr/land`") == []
    assert len(drift("**Remaining:** build `tasks/pr/land`.")) == 1  # exact path


def test_roadmap_drift_reads_main_and_never_fails(tmp_path: Path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    env = _clean_git_env()  # no host hk hooks, global gitconfig or commit signing
    env.update(
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.invalid",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.invalid",
    )

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            check=True,
            env=env,
            capture_output=True,
        )

    git("init", "-q", "-b", "main")
    (tmp_path / "ROADMAP.md").write_text(
        "- [ ] Work. **Remaining:** `tasks/env/quota`.\n", encoding="utf-8"
    )
    git("add", "ROADMAP.md")
    git("commit", "-q", "-m", "roadmap")
    assert doc_mod.check_roadmap_drift(tmp_path)[0] == []

    # A path on a side branch only is not drift on main.
    git("checkout", "-q", "-b", "wt/side")
    (tmp_path / "tasks/env").mkdir(parents=True)
    (tmp_path / "tasks/env/quota").write_text("#!/bin/sh\n", encoding="utf-8")
    git("add", "tasks/env/quota")
    git("commit", "-q", "-m", "quota")
    assert doc_mod.check_roadmap_drift(tmp_path)[0] == []

    git("checkout", "-q", "main")
    git("merge", "-q", "--ff-only", "wt/side")
    warnings, _ = doc_mod.check_roadmap_drift(tmp_path)
    assert len(warnings) == 1 and "ROADMAP.md:1 " in warnings[0]

    script = Path(__file__).resolve().parents[1] / "tasks/py/doctor_checks.py"

    def run(cmd: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", "-B", str(script), cmd],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    proc = run("roadmap-drift")
    assert proc.returncode == 0, proc.stderr  # warn-only
    assert proc.stdout.startswith("WARN  roadmap-drift: ROADMAP.md:1 ")
    assert "`tasks/env/quota`" in proc.stdout

    # mise doctor hides a passing check's stdout; the post-commit advisory shows it,
    # but only in the main checkout, where ROADMAP.md is edited.
    proc = run("post-commit-advisory")
    assert proc.returncode == 0, proc.stderr
    assert "post-commit advisory: roadmap-drift: ROADMAP.md:1 " in proc.stdout
    assert "update ROADMAP.md on main" in proc.stdout
    git("checkout", "-q", "wt/side")
    proc = run("post-commit-advisory")
    assert proc.returncode == 0, proc.stderr
    assert "roadmap-drift" not in proc.stdout


def _codex_policy() -> tuple[dict, dict, dict]:
    root = Path(__file__).resolve().parents[1] / "unix/home/.config/mise/assets"
    policy = json.loads((root / "codex/marketplaces.json").read_text(encoding="utf-8"))
    import tomllib

    defaults = tomllib.loads(
        (root / "codex/config-common.toml").read_text(encoding="utf-8")
    )
    reviewer = json.loads((root / "reviewer-plugins.json").read_text(encoding="utf-8"))
    return policy, defaults, reviewer


def test_codex_marketplace_policy_is_consistent_and_rejects_claude() -> None:
    doc_mod = _load_task_module("doctor_checks")
    policy, defaults, reviewer = _codex_policy()
    assert doc_mod._codex_marketplace_policy_errors(policy, defaults, reviewer) == []
    bad = json.loads(json.dumps(policy))
    bad["allowed"]["claude-plugins-official"] = (
        "https://github.com/anthropics/claude-plugins-official.git"
    )
    assert any(
        "Claude marketplace" in e
        for e in doc_mod._codex_marketplace_policy_errors(bad, defaults, reviewer)
    )
    unpinned = json.loads(json.dumps(defaults))
    unpinned["desktop"]["external-agent-import-sync-item-types"]["PLUGINS"] = "original"
    assert any(
        "PLUGINS" in e
        for e in doc_mod._codex_marketplace_policy_errors(policy, unpinned, reviewer)
    )
    floating = json.loads(json.dumps(reviewer))
    floating["codex"]["marketplaces"]["tokeneconomizer"] = "microsoft/TokenEconomizer"
    assert any(
        "tokeneconomizer must be pinned" in e
        for e in doc_mod._codex_marketplace_policy_errors(policy, defaults, floating)
    )
    forked = json.loads(json.dumps(reviewer))
    forked["codex"]["marketplaces"]["tokeneconomizer"] = (
        "someone/TokenEconomizer@" + "a" * 40
    )
    assert any(
        "repo someone/TokenEconomizer != allowlisted" in e
        for e in doc_mod._codex_marketplace_policy_errors(policy, defaults, forked)
    )


def test_marketplace_errors_omit_sources_and_unverified_refs() -> None:
    doc = _load_task_module("doctor_checks")
    parts = ["fixture-" + name for name in ("user", "password", "query")]
    source = f"https://{parts[0]}:{parts[1]}@example.org/claude?q={parts[2]}"
    policy = {
        "allowed": {"known": "https://github.com/example/known", "other": source},
        "builtin": [],
        "pinned": {"names": ["known", "other"]},
        "import_item_types": ["PLUGINS"],
    }
    reviewer = {
        "codex": {
            "marketplaces": {"known": "example/known@" + "a" * 40, "other": source}
        }
    }
    live = {
        "desktop": {"external-agent-import-sync-enabled": False},
        "marketplaces": {
            k: {"source": source, "ref": source} for k in ("known", "unknown")
        },
    }
    errors = doc._codex_live_marketplace_errors(policy, live, reviewer)
    assert len(errors) == 3
    errors.extend(doc._codex_marketplace_policy_errors(policy, live, reviewer))
    assert not any(part in error for part in parts for error in errors)


def test_codex_live_pinned_marketplace_ref_and_presence() -> None:
    doc_mod = _load_task_module("doctor_checks")
    policy, _, reviewer = _codex_policy()
    want = reviewer["codex"]["marketplaces"]["tokeneconomizer"].rpartition("@")[2]
    src = policy["allowed"]["tokeneconomizer"]
    base = {
        "desktop": {"external-agent-import-sync-enabled": False},
        "plugins": {"tokeneconomizer@tokeneconomizer": {}},
    }
    cases = {
        "pinned": ({"tokeneconomizer": {"source": src, "ref": want}}, None),
        "unpinned": ({"tokeneconomizer": {"source": src}}, "at ref unpinned"),
        "missing": ({}, "marketplace is missing"),
    }
    for name, (mps, expect) in cases.items():
        errs = doc_mod._codex_live_marketplace_errors(
            policy, {**base, "marketplaces": mps}, reviewer
        )
        assert (errs == []) if expect is None else any(expect in e for e in errs), name


def test_codex_live_marketplaces_flag_claude_imports() -> None:
    doc_mod = _load_task_module("doctor_checks")
    policy, _, _ = _codex_policy()
    clean = {
        "desktop": {
            "external-agent-import-sync-enabled": False,
            "external-agent-import-sync-item-types": {"PLUGINS": False},
        },
        "marketplaces": {"egm": {"source": policy["allowed"]["egm"]}},
        "plugins": {"github@openai-curated": {}, "egm@egm": {}},
    }
    assert doc_mod._codex_live_marketplace_errors(policy, clean) == []
    dirty = json.loads(json.dumps(clean))
    dirty["desktop"]["external-agent-import-sync-enabled"] = True
    dirty["desktop"]["external-agent-import-sync-item-types"]["SESSIONS"] = "original"
    dirty["marketplaces"]["claude-community"] = {
        "source": "https://github.com/anthropics/claude-plugins-community.git"
    }
    dirty["plugins"]["eli5@claude-community"] = {}
    dirty["plugins"]["apify@apify"] = {"enabled": False}
    dirty["plugins"]["no-marketplace"] = {}
    errs = doc_mod._codex_live_marketplace_errors(policy, dirty)
    assert any("names no marketplace" in e for e in errs)
    assert not any("apify@apify" in e for e in errs)
    unapplied = {
        "marketplaces": {
            "egm": {"source": "git@github.com:google/elephant-goldfish-model"}
        }
    }
    errs_unapplied = doc_mod._codex_live_marketplace_errors(policy, unapplied)
    assert errs_unapplied == [
        "codex-marketplaces: [desktop] external-agent-import-sync-enabled is not pinned false (run `mise dot apply`)"
    ]
    assert any("Keep imports in sync" in e for e in errs)
    assert any("SESSIONS" in e for e in errs)
    assert any("marketplace claude-community" in e for e in errs)
    assert any("plugin eli5@claude-community" in e for e in errs)


def test_reviewer_plugins_bin_ignores_dead_mise_shim(monkeypatch, tmp_path) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "reviewer_plugins_bin",
        Path(__file__).resolve().parents[1]
        / "unix/home/.config/mise/lib/reviewer_plugins.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fake_mise = tmp_path / "real" / "mise"
    fake_mise.parent.mkdir()
    fake_mise.write_text('#!/bin/sh\n[ "$2" = alive ] && exit 0\nexit 1\n')
    fake_mise.chmod(0o755)
    shims = tmp_path / "shims"
    shims.mkdir()
    for tool in ("agy", "alive"):
        (shims / tool).symlink_to(fake_mise)
    monkeypatch.setenv("PATH", str(shims))
    assert mod._bin("agy", tmp_path) is None
    assert mod._bin("alive", tmp_path) == str(shims / "alive")


def test_board_inventory_requires_successful_live_evidence(tmp_path, monkeypatch):
    doctor = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(doctor.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("MISE_ENV", "vm")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    healthy = {"pitchfork": (0, "[]"), "lsof": (1, ""), "tailscale": (0, "{}")}
    replies = healthy.copy()

    def probe(cmd, **kwargs):
        if cmd[0] == "tailscale":
            assert cmd[1] == f"--socket={tmp_path}/tailscale/tailscaled.sock"
        if cmd[0] not in replies:
            raise FileNotFoundError
        return subprocess.CompletedProcess(cmd, *replies[cmd[0]], stderr="")

    monkeypatch.setattr(subprocess, "run", probe)
    assert not doctor.check_board_pc_only()[0]
    del replies["lsof"]
    assert "lsof" in doctor.check_board_pc_only()[0][0]
    for cmd, reply in (
        ("pitchfork", (1, "[]")),
        ("pitchfork", (0, '[{"id":"x"}]')),
        ("pitchfork", (0, '[{"id":"global/vercel-board","status":"running"}]')),
        ("tailscale", (0, "[]")),
        ("tailscale", (0, '{"Proxy":"http://127.0.0.1:4100"}')),
        ("lsof", (2, "")),
        ("lsof", (0, "invalid")),
    ):
        replies = {**healthy, cmd: reply}
        assert doctor.check_board_pc_only()[0], (cmd, reply)
    replies = {**healthy, "lsof": (0, "42"), "ps": (1, "")}
    assert doctor.check_board_pc_only()[0]
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    monkeypatch.setattr(Path, "home", lambda: pytest.fail("unexpected home lookup"))
    assert not doctor.check_board_pc_only()[0]


def test_python_ca_bundle_flags_interpreter_without_certs(
    tmp_path, monkeypatch
) -> None:
    """python.org framework builds ship an empty openssl dir: flag them unless SSL_CERT_FILE is set."""
    doc_mod = _load_task_module("doctor_checks")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    bad = bindir / "python3.13"
    bad.write_text('#!/bin/sh\necho "0 0"\n')
    good = bindir / "python3"
    good.write_text('#!/bin/sh\necho "140 0"\n')
    alias = bindir / "python3.12"
    alias.symlink_to(bad)  # same realpath: probed once
    (bindir / "python").write_text("#!/bin/sh\necho 0 0\n")  # not a python3 name
    for exe in (bad, good, bindir / "python"):
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    errors, _ = doc_mod.check_python_ca_bundle()
    # python3.12 is a symlink to python3.13: one distinct interpreter, reported once (first name wins).
    assert (
        len(errors) == 1 and "python3.1" in errors[0] and "SSL_CERT_FILE" in errors[0]
    )
    bundle = tmp_path / "cert.pem"
    bundle.write_text("-----BEGIN CERTIFICATE-----\n")
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    errors, ok = doc_mod.check_python_ca_bundle()
    # Still probed (SSL_CERT_FILE only reaches mise shells): passes, but names who relies on it.
    assert errors == [] and "rely on SSL_CERT_FILE" in ok and "python3.1" in ok
    for probe in ("exit 1", "echo bad", "echo '140 0'; exit 1", "exit 0"):
        bad.write_text("#!/bin/sh\n" + probe + "\n")
        assert "probe failed" in doc_mod.check_python_ca_bundle()[0][0]
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    assert "missing or empty" in doc_mod.check_python_ca_bundle()[0][0]
    monkeypatch.delenv("SSL_CERT_FILE")
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    assert doc_mod.check_python_ca_bundle()[0] == []


def test_mise_outdated_coverage_flags_unchecked_tools(monkeypatch, capsys) -> None:
    """Known-bad case: the exact `mise outdated` warnings that hid http:gcloud (2026-12-04)."""
    doc_mod = _load_task_module("doctor_checks")
    bad = (
        "mise WARN  Error getting latest version for http:gcloud@594.0.1: no latest version found\n"
        "mise WARN  Error getting latest version for uv@0.13.12: HTTP 403\n"
        "mise WARN  Could not check 2 tools for updates: http:gcloud@594.0.1, uv@0.13.12\n"
    )
    assert doc_mod.parse_outdated_stderr(bad) == (
        ["http:gcloud@594.0.1"],
        ["uv@0.13.12"],
    )
    assert doc_mod.parse_outdated_stderr("mise WARN  something else\n") == ([], [])

    def fake(rc: int, out: str, err: str):
        proc = type("P", (), {"returncode": rc, "stdout": out, "stderr": err})()
        return lambda *a, **k: proc

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    msg = doc_mod.check_mise_outdated_coverage(Path("."), run=fake(0, "{}", bad))[1]
    assert "http:gcloud@594.0.1" in msg and "WARNING" in msg
    assert doc_mod._report("mise-outdated-coverage", [], msg) == 0
    assert capsys.readouterr().out.startswith("WARNING mise-outdated-coverage:")
    assert doc_mod.check_mise_outdated_coverage(Path("."), run=fake(2, "", "boom"))[0]
    assert doc_mod.check_mise_outdated_coverage(Path("."), run=fake(0, "x", ""))[0]
    assert (
        doc_mod.check_mise_outdated_coverage(Path("."), run=fake(0, "{}", ""))[0] == []
    )
    cfg = {
        "tools": {
            "http:gcloud": {"version": "594.0.1"},
            "http:ok": {"version_list_url": "https://example.test/v.json"},
            "http:webclaw": {"version": "0.6.2"},
            "uv": "0.13.12",
        }
    }
    assert doc_mod.find_http_tools_without_version_source(cfg) == ["http:gcloud"]


def test_mise_outdated_coverage_fails_on_committed_http_tool_without_source(
    tmp_path,
    monkeypatch,
) -> None:
    """Known-bad committed config: an http: tool with no version_list_url fails the check."""
    doc_mod = _load_task_module("doctor_checks")
    cfg_dir = tmp_path / "unix/home/.config/mise"
    cfg_dir.mkdir(parents=True)
    (tmp_path / "mise.toml").write_text("[tools]\n")
    (cfg_dir / "config.toml").write_text('[tools."http:gcloud"]\nversion = "1.0.0"\n')
    proc = type("P", (), {"returncode": 0, "stdout": "{}", "stderr": ""})()
    errors, _ = doc_mod.check_mise_outdated_coverage(tmp_path, run=lambda *a, **k: proc)
    assert len(errors) == 1 and "http:gcloud has no version_list_url" in errors[0]
    fragment = cfg_dir / "conf.d/tools/mise.toml"
    fragment.parent.mkdir(parents=True)
    fragment.write_text('[tools]\n"http:demo" = "1"\n')
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    errors, _ = doc_mod.check_mise_outdated_coverage(tmp_path, run=pytest.fail)
    assert len(errors) == 2 and any(
        "conf.d/tools/mise.toml: http:demo" in e for e in errors
    )


def test_codex_state_reads_remote_marketplaces(tmp_path) -> None:
    """A remote marketplace never appears in `marketplace list`; its installs still count."""
    doc_mod = _load_task_module("doctor_checks")
    lib = doc_mod._load_reviewer_plugins_lib(_reviewer_repo(tmp_path))
    calls: list[list[str]] = []

    def fake_json(argv: list[str], **_: object) -> object:
        calls.append(argv[1:])
        if argv[1:3] == ["plugin", "marketplace"]:
            return {"marketplaces": [{"name": "egm"}]}
        if argv[1:5] == ["plugin", "list", "-m", "openai-curated-remote"]:
            return {
                "installed": [
                    {"pluginId": "coderabbit@openai-curated-remote", "enabled": True},
                    {"pluginId": "off@openai-curated-remote", "enabled": False},
                ]
            }
        if argv[1:5] == ["plugin", "list", "-m", "egm"]:
            return {"installed": [{"name": "egm", "marketplaceName": "egm"}]}
        return None

    orig = lib._json
    lib._json = fake_json
    try:
        installed, names, blocked = lib.codex_state("codex")
    finally:
        lib._json = orig
    assert installed == {"coderabbit@openai-curated-remote", "egm@egm"}
    assert names == {"egm"} and blocked == {}
    assert ["plugin", "list", "-m", "openai-curated-remote", "--json"] in calls


def test_real_manifest_declares_codex_coderabbit_for_every_env(tmp_path) -> None:
    """coderabbit must apply on the Mac host, a Linux host, containers and the VM."""
    doc_mod = _load_task_module("doctor_checks")
    lib = doc_mod._load_reviewer_plugins_lib(_reviewer_repo(tmp_path))
    spec = lib.load_manifest(
        Path(__file__).resolve().parents[1]
        / "unix/home/.config/mise/assets/reviewer-plugins.json"
    )["codex"]
    ids = [p for p in spec["plugins"] if p.startswith("coderabbit@")]
    for host in (
        {"os": "macos", "arch": "arm64", "env": "host"},
        {"os": "linux", "arch": "amd64", "env": "host"},
        {"os": "linux", "arch": "arm64", "env": "container"},
        {"os": "macos", "arch": "arm64", "env": "vm"},
    ):
        assert any(lib._applies(spec, p, host) for p in ids), host


_PS_ROWS = """\
  101 Sun Nov 29 03:20:52 2026 /home/dev/.codex/packages/app-server-daemon/releases/0.172.0/bin/codex app-server daemon pid-update-loop
  102 Sun Nov 29 03:20:52 2026 /home/dev/.local/bin/codex app-server --listen unix://
  103 Sun Nov 29 03:21:00 2026 bash -lc pgrep -f codex app-server
  104 Sun Nov 29 03:21:00 2026 /home/dev/.local/bin/codex --no-daemon
  105 Sun Nov 29 03:21:00 2026 /usr/bin/node /opt/codex app-server
"""


def test_codex_daemon_pids_match_argv_not_substring() -> None:
    doc = _load_task_module("doctor_checks")
    assert sorted(doc._codex_daemon_pids(_PS_ROWS)) == [101, 102]


def test_codex_daemon_guest_warns_only_in_guests(monkeypatch, tmp_path) -> None:
    doc = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    fake = subprocess.CompletedProcess(
        args=[], returncode=0, stdout=_PS_ROWS, stderr=""
    )
    monkeypatch.setattr(doc.subprocess, "run", lambda *a, **k: fake)

    monkeypatch.setattr(doc, "_is_guest", lambda _h: False)
    assert doc.check_codex_daemon_guest(tmp_path) == (
        [],
        "not a guest (a daemon on the Mac host is fine)",
    )

    monkeypatch.setattr(doc, "_is_guest", lambda _h: True)
    # No /proc (as on the macOS Tart VM): every listed daemon is local. Never read the
    # test host's real /proc, where PIDs 101 and 102 belong to someone else.
    monkeypatch.setattr(doc, "_PROC", tmp_path / "no-proc")
    warnings, msg = doc.check_codex_daemon_guest(tmp_path)
    assert msg == "" and len(warnings) == 1
    assert "pid 101" in warnings[0] and "pid 102" in warnings[0]
    assert "codex --no-daemon" in warnings[0]

    idle = subprocess.CompletedProcess(
        args=[],
        returncode=0,
        stdout="  9 Sun Nov 29 03:20:52 2026 /bin/zsh -l\n",
        stderr="",
    )
    monkeypatch.setattr(doc.subprocess, "run", lambda *a, **k: idle)
    assert doc.check_codex_daemon_guest(tmp_path) == (
        [],
        "no codex app-server daemon in this guest",
    )


def test_codex_daemon_guest_cli_is_warn_only(monkeypatch, capsys) -> None:
    doc = _load_task_module("doctor_checks")
    monkeypatch.setattr(
        doc, "check_codex_daemon_guest", lambda: (["codex-daemon-guest: x"], "")
    )
    assert doc.main(["codex-daemon-guest"]) == 0
    assert capsys.readouterr().out == "WARN  codex-daemon-guest: x\n"


def test_codex_daemon_guest_detects_vm_marker(monkeypatch, tmp_path) -> None:
    doc = _load_task_module("doctor_checks")
    monkeypatch.delenv("container", raising=False)
    marker = tmp_path / ".config" / "dotfiles-v2" / "vm-env.sh"
    marker.parent.mkdir(parents=True)
    marker.write_text("")
    assert doc._is_guest(tmp_path)


def test_codex_daemon_pids_skip_stdio_and_odd_rows() -> None:
    doc = _load_task_module("doctor_checks")
    rows = (
        "  201 Sun Nov  9 03:20:52 2026 /home/dev/.local/bin/codex app-server --stdio\n"
        "  202 Sun Nov  9 03:20:52 2026 codex app-server --listen stdio://\n"
        "  203 Sun Nov  9 03:20:52 2026 [kworker/0:1]\n"
        "  204 Sun Nov 9\n"
        "  205 Sun Nov  9 03:20:52 2026 /x/codex app-server daemon pid-update-loop\n"
    )
    assert doc._codex_daemon_pids(rows) == {205: "Sun Nov 9 03:20:52 2026"}


def test_codex_daemon_guest_warns_when_ps_fails(monkeypatch, tmp_path) -> None:
    doc = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(doc, "_is_guest", lambda _h: True)
    bad = subprocess.CompletedProcess(
        args=[], returncode=1, stdout="", stderr="ps: boom"
    )
    monkeypatch.setattr(doc.subprocess, "run", lambda *a, **k: bad)
    warnings, msg = doc.check_codex_daemon_guest(tmp_path)
    assert msg == "" and warnings == ["codex-daemon-guest: `ps` exited 1: ps: boom"]


def test_is_guest_via_container_env(monkeypatch, tmp_path) -> None:
    doc = _load_task_module("doctor_checks")
    monkeypatch.setenv("container", "docker")
    assert doc._is_guest(tmp_path)


def test_env_doctor_warn_rows_function(tmp_path) -> None:
    script = Path(__file__).resolve().parents[1] / "tasks/env/doctor"
    body = script.read_text()
    start = body.index("warn_rows() {")
    end = body.index("\n}\n", start) + 3
    probe = tmp_path / "probe.sh"
    probe.write_text(
        "set -euo pipefail\n"
        + body[start:end]
        + 'warn_rows mac "$(printf "WARN  codex-daemon-guest: x\\nother\\n")"\n'
        + 'warn_rows pc ""\n'
        + "echo done\n"
    )
    out = subprocess.run(
        ["bash", str(probe)], capture_output=True, text=True, check=True
    ).stdout
    assert out.splitlines() == [
        "WARN  mac     codex-daemon-guest: x",
        "WARN  pc      codex-daemon-guest probe unavailable (no output from the guest)",
        "done",
    ]


def test_env_doctor_parity_runs_before_the_failing_gate() -> None:
    # A failing `mise doctor project` (containers) or guest verification (vm) returns early; the
    # warn-only parity rows must already have run so the failure cannot hide harness drift.
    body = (Path(__file__).resolve().parents[1] / "tasks/env/doctor").read_text()
    for fn, gate in (
        ("check_container()", 'fail_row "${label}" "mise doctor project failed"'),
        ("check_vm()", 'fail_row "vm" "guest verification failed"'),
    ):
        start = body.index(fn)
        end = body.index("\n}\n", start)
        section = body[start:end]
        assert section.count("parity_rows ") == 1, fn
        assert section.index("parity_rows ") < section.index(gate), fn


def test_env_doctor_parity_rows_function(tmp_path) -> None:
    script = Path(__file__).resolve().parents[1] / "tasks/env/doctor"
    body = script.read_text()
    start = body.index("parity_harnesses=(")
    end = body.index("\n}\n", body.index("parity_rows() {")) + 3
    probe = tmp_path / "probe.sh"
    probe.write_text(
        "set -euo pipefail\n"
        + body[start:end]
        + 'host_harness_versions="$(printf "claude=2.1.332\\nopencode=2.4.2\\ncodex=missing\\nagy=1.5.19\\n")"\n'
        # Matching claude, stale opencode, codex absent on the host (skipped), matching agy.
        + 'parity_rows vm "$(printf "claude=2.1.332\\nopencode=2.3.2\\ncodex=0.172.0\\nagy=1.5.19\\n")"\n'
        # A guest without claude or agy.
        + 'parity_rows mac "$(printf "claude=missing\\nopencode=2.4.2\\nagy=missing\\n")"\n'
        + 'parity_rows pc ""\n'
        + "echo done\n"
    )
    out = subprocess.run(
        ["bash", str(probe)], capture_output=True, text=True, check=True
    ).stdout
    assert out.splitlines() == [
        "WARN  vm      harness-version-parity: opencode 2.3.2 != host 2.4.2"
        " (run `mise run bootstrap:opencode --upgrade --version 2.4.2`)",
        # The host could not report codex: say so instead of reading as parity.
        "WARN  vm      harness-version-parity: host codex version unavailable; codex not compared",
        "WARN  mac     harness-version-parity: claude missing != host 2.1.332"
        " (run `mise run bootstrap:claude --upgrade`)",
        "WARN  mac     harness-version-parity: host codex version unavailable; codex not compared",
        "WARN  mac     harness-version-parity: agy missing != host 1.5.19"
        " (run `mise run bootstrap:agy --upgrade`)",
        "WARN  pc      harness-version-parity probe unavailable (no output from the guest)",
        "done",
    ]


def test_bootstrap_opencode_rejects_malformed_version(tmp_path) -> None:
    script = (
        Path(__file__).resolve().parents[1]
        / "unix/home/.config/mise/tasks/bootstrap/opencode"
    )
    for bad in ("--foo", "latest", "2.4"):
        res = subprocess.run(
            ["bash", str(script)],
            capture_output=True,
            text=True,
            env={
                "HOME": str(tmp_path),
                "PATH": "/usr/bin:/bin",
                "usage_upgrade": "true",
                "usage_version": bad,
            },
        )
        assert res.returncode == 2, (bad, res.stderr)
        assert "--version must look like 2.4.2" in res.stderr
        # Rejected before touching anything: no install dir was created.
        assert not (tmp_path / ".opencode").exists()


def test_env_doctor_harness_probe_normalizes_versions(tmp_path) -> None:
    script = Path(__file__).resolve().parents[1] / "tasks/env/doctor"
    body = script.read_text()
    line = next(ln for ln in body.splitlines() if ln.startswith("harness_probe="))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, banner in (
        ("claude", "2.1.332 (Claude Code)"),
        ("opencode", "opencode v2.4.2"),
        ("agy", "1.5.19"),
    ):
        stub = bin_dir / name
        stub.write_text(f"#!/bin/sh\necho '{banner}'\n")
        stub.chmod(0o755)
    # The probe prepends fixed install dirs to PATH, ahead of the stubs; point them at an empty dir so a
    # real harness installed on the machine running the test cannot shadow a stub.
    empty = tmp_path / "empty"
    empty.mkdir()
    for fixed in ("/usr/local/bin", "/opt/homebrew/bin"):
        assert fixed in line
        line = line.replace(fixed, str(empty))
    probe = tmp_path / "probe.sh"
    probe.write_text(line + '\nbash -c "${harness_probe}"\n')
    out = subprocess.run(
        ["bash", str(probe)],
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
    ).stdout
    assert out.splitlines() == [
        "claude=2.1.332",
        "opencode=2.4.2",
        "codex=missing",
        "agy=1.5.19",
    ]


def _git_env() -> dict[str, str]:
    return {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "HK": "0",
    }


def test_main_checkout_plan_pin_flags_missing_stale_and_landed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    env = _git_env()

    def git(*args: str, cwd: Path) -> None:
        subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=cwd,
            check=True,
            env=env,
            capture_output=True,
        )

    main = tmp_path / "main"
    main.mkdir()
    git("init", "-q", "-b", "main", cwd=main)
    git("commit", "-q", "--allow-empty", "-m", "init", cwd=main)
    wt = tmp_path / "wt"
    git("worktree", "add", "-q", "-b", "wt/slug", str(wt), cwd=main)
    pin = main / "mise.local.toml"

    # Nothing pinned: passes (from the main checkout and from a linked worktree).
    for start in (main, wt):
        assert doc_mod.check_main_checkout_plan_pin(start) == (
            [],
            "the main checkout pins no PLAN_ID",
        )

    # Pinned, plan dir missing: warns, from either checkout.
    pin.write_text('[env]\nPLAN_ID = "ghost"\n', encoding="utf-8")
    for start in (main, wt):
        warns, _ = doc_mod.check_main_checkout_plan_pin(start)
        assert len(warns) == 1 and "does not exist" in warns[0], warns
        assert "worktree:new" in warns[0] and "mise.local.toml" in warns[0]

    # Pinned with a fresh plan: passes; the same plan 3 days later is stale.
    plan = main / ".planning" / "ghost"
    plan.mkdir(parents=True)
    (plan / "task_plan.md").write_text("x", encoding="utf-8")
    warns, msg = doc_mod.check_main_checkout_plan_pin(main)
    assert warns == [] and "active plan ghost" in msg
    future = time.time() + 3 * 86400
    warns, _ = doc_mod.check_main_checkout_plan_pin(main, now=future)
    assert len(warns) == 1 and "3 days old" in warns[0], warns

    # A brand-new commit-less wt/* branch is an ancestor of main but not landed; no false alarm.
    git("branch", "wt/fresh", cwd=main)
    pin.write_text('[env]\nPLAN_ID = "fresh"\n', encoding="utf-8")
    (main / ".planning" / "fresh").mkdir()
    (main / ".planning" / "fresh" / "task_plan.md").write_text("x")
    assert doc_mod.check_main_checkout_plan_pin(main)[0] == []
    # A malformed pin never reaches a copy-pasteable shell command in the hint.
    pin.write_text('[env]\nPLAN_ID = "x; touch pwned"\n', encoding="utf-8")
    warns, _ = doc_mod.check_main_checkout_plan_pin(main)
    assert len(warns) == 1 and "mv " not in warns[0], warns

    # Slug names a wt/* branch that is merged: warns even with a fresh plan; unmerged does not.
    pin.write_text('[env]\nPLAN_ID = "2026-11-29-slug"\n', encoding="utf-8")
    (main / ".planning" / "2026-11-29-slug").mkdir()
    (main / ".planning" / "2026-11-29-slug" / "task_plan.md").write_text("x")
    git("-C", str(wt), "commit", "-q", "--allow-empty", "-m", "work", cwd=main)
    assert doc_mod.check_main_checkout_plan_pin(main)[0] == []  # not landed yet
    git("merge", "-q", "--no-ff", "-m", "land", "wt/slug", cwd=main)
    warns, _ = doc_mod.check_main_checkout_plan_pin(main)
    assert len(warns) == 1 and "wt/slug already landed" in warns[0], warns

    monkeypatch.setenv("CI", "1")
    assert doc_mod.check_main_checkout_plan_pin(main)[0] == []
    monkeypatch.delenv("CI")
    assert doc_mod.main(["main-checkout-plan-pin"]) == 0  # warn-only exit code


def test_native_status_coverage_flags_uncovered_kinds_and_passes_when_probed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A declared kind outside `mise bootstrap plan` warns until a probe and a doc row exist; the real repo is clean."""
    doc_mod = _load_task_module("doctor_checks")
    repo = Path(__file__).resolve().parents[1]
    # The only real gap: pitchfork has no fail-closed status probe yet (host:prune swallows errors).
    real = doc_mod.check_native_status_coverage(repo)[0]
    assert {w.split("`")[1] for w in real} <= {
        "pitchfork"
    }  # a future pitchfork probe may clear it

    mise_dir = tmp_path / "unix/home/.config/mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text(
        '[bootstrap.services.a]\nbuiltin = "history-watch"\n'
        '[bootstrap.macos.launchd.agents.fx]\nprogram = "/usr/bin/true"\n'
        '[bootstrap.linux.systemd.units.fx]\nexec_start = "/usr/bin/true"\n'
    )
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/mise-services.md").write_text(
        "| `user-service` |\n| `launchd-agent` |\n"
    )
    # Red: both uncovered kinds warn, the doc gap and the probe gap are reported, and the kinds in the plan are not.
    warns, _ = doc_mod.check_native_status_coverage(tmp_path)
    assert [w.split("`")[1] for w in warns] == [
        "launchd-agent",
        "systemd-unit",
        "systemd-unit",
    ]
    assert any("no row in the coverage table" in w for w in warns)
    # Green: the probe task files exist and the doc names every declared kind.
    for rel in (
        "unix/home/.config/mise/tasks/host/services",
        "tasks/pc/apply-system",
    ):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("#!/usr/bin/env bash\n")
    (tmp_path / "docs/mise-services.md").write_text(
        "| `user-service` |\n| `launchd-agent` |\n| `systemd-unit` |\n"
    )
    assert doc_mod.check_native_status_coverage(tmp_path)[0] == []
    # A malformed pitchfork config is reported, never read as "no daemons".
    pf = tmp_path / "unix/home/.config/pitchfork/config.toml"
    pf.parent.mkdir(parents=True)
    pf.write_text("[daemons\n")
    warns, _ = doc_mod.check_native_status_coverage(tmp_path)
    assert len(warns) == 1 and "pitchfork/config.toml" in warns[0]
    pf.unlink()
    # A missing probe task file warns for exactly its kind (the behaviour lives in test_native_status_probes.py).
    host = tmp_path / "unix/home/.config/mise/tasks/host/services"
    host.unlink()
    warns, _ = doc_mod.check_native_status_coverage(tmp_path)
    assert [w.split("`")[1] for w in warns] == ["launchd-agent"]
    host.write_text("#!/usr/bin/env bash\n")
    # A wrong TOML type is reported as unreadable config, never read as "no kinds".
    bad = mise_dir / "config.bad.toml"
    for toml in (
        "bootstrap = 1\n",
        "[bootstrap]\nservices = 1\n",
        "[bootstrap.macos]\nlaunchd = 1\n",
        "[bootstrap.macos.launchd]\nagents = 1\n",
        "[bootstrap.linux.systemd]\nunits = 'x'\n",
    ):
        bad.write_text(toml)
        warns, _ = doc_mod.check_native_status_coverage(tmp_path)
        assert len(warns) == 1 and "config.bad.toml" in warns[0], toml
    # Undecodable bytes warn instead of crashing, in every file the check reads.
    bad.write_bytes(b"\xff\xfe")
    warns, _ = doc_mod.check_native_status_coverage(tmp_path)
    assert len(warns) == 1 and "config.bad.toml" in warns[0]
    bad.unlink()
    pf.parent.mkdir(parents=True, exist_ok=True)
    pf.write_text("daemons = 1\n")
    warns, _ = doc_mod.check_native_status_coverage(tmp_path)
    assert len(warns) == 1 and "pitchfork/config.toml" in warns[0]
    pf.write_bytes(b"\xff\xfe")
    warns, _ = doc_mod.check_native_status_coverage(tmp_path)
    assert len(warns) == 1 and "pitchfork/config.toml" in warns[0]
    pf.unlink()
    doc_file = tmp_path / "docs/mise-services.md"
    good_doc = doc_file.read_text()
    doc_file.write_bytes(b"\xff\xfe")
    warns, _ = doc_mod.check_native_status_coverage(tmp_path)
    assert any("cannot read docs/mise-services.md" in w for w in warns)
    doc_file.write_text(good_doc)
    # A kind absent from the table is reported, never silently accepted.
    warns, _ = doc_mod.check_native_status_coverage(
        tmp_path, {"user-service": {"plan": True}}
    )
    assert len(warns) == 2 and all("not in SERVICE_KIND_COVERAGE" in w for w in warns)
    assert doc_mod.main(["native-status-coverage"]) == 0  # warn-only exit code


def test_declared_service_kinds_report_fragment_relative_paths(tmp_path: Path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    mise_dir = tmp_path / "unix/home/.config/mise"
    (mise_dir / "conf.d/runtime").mkdir(parents=True)
    (mise_dir / "config.toml").write_text("[tools]\n", encoding="utf-8")
    (mise_dir / "conf.d/services.toml").write_text(
        '[bootstrap.services.flat]\ncommand = "/usr/bin/true"\n',
        encoding="utf-8",
    )
    (mise_dir / "conf.d/runtime/mise.toml").write_text(
        '[bootstrap.macos.launchd.agents.nested]\nprogram = "/usr/bin/true"\n',
        encoding="utf-8",
    )

    kinds = doc_mod._declared_service_kinds(tmp_path)

    assert "conf.d/services.toml:flat" in kinds["user-service"]
    assert "conf.d/runtime/mise.toml:nested" in kinds["launchd-agent"]


def test_dotfile_group_parity_uses_effective_replacements(tmp_path: Path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    home_root = tmp_path / "unix/home"
    (home_root / ".agents/skills/known").mkdir(parents=True)
    (home_root / ".agents/skills/known/SKILL.md").write_text("known\n")
    (home_root / ".agents/skills/unlisted").mkdir()
    (home_root / ".agents/skills/unlisted/SKILL.md").write_text("unlisted\n")
    (home_root / ".zshenv").write_text("")
    mise_dir = home_root / ".config/mise"
    (mise_dir / "conf.d").mkdir(parents=True)
    (mise_dir / "config.toml").write_text(
        "[dotfile_groups.skills.entries]\n"
        '"~/.agents/skills/known" = { source = "known" }\n',
        encoding="utf-8",
    )
    (mise_dir / "conf.d/skills.toml").write_text(
        '[dotfile_groups.skills]\nroot = ".agents/skills"\n'
        'target = "~/.agents/skills"\nexclude = ["*"]\n',
        encoding="utf-8",
    )

    errors = doc_mod._check_dotfiles_parity(tmp_path, mise_dir, set())

    assert any("dotfile_groups.skills] missing required root" in e for e in errors), (
        errors
    )
    assert any(
        "unregistered skill directory unix/home/.agents/skills/unlisted" in e
        for e in errors
    ), errors
    (home_root / ".zshenv").unlink()
    assert any(
        "unregistered skill" in e
        for e in doc_mod._check_dotfiles_parity(tmp_path, mise_dir, set())
    )


def test_claude_model_routing_requires_opus_policy_without_advisor(
    tmp_path, monkeypatch
) -> None:
    """The fragment carries the whole policy, an unregistered asset cannot mask it, and the live subset ignores /model and /effort picks."""
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    errors, _ = doc_mod.check_claude_model_routing(Path(__file__).resolve().parents[1])
    assert errors == []
    assets = tmp_path / "unix/home/.config/mise/assets/claude"
    assets.mkdir(parents=True)
    common = assets / "settings-common.json"
    good = {
        "model": "opus",
        "modelSettings": {
            m: {"effortLevel": "medium"}
            for m in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2")
        },
        "env": {"CLAUDE_CODE_SUBAGENT_MODEL": "opus"},
    }
    # The D148 shape this policy replaces.
    old = {
        **good,
        "model": "sonnet",
        "advisorModel": "fable",
        "effortLevel": "medium",
        "modelSettings": {
            **good["modelSettings"],
            "claude-fable-5-2": {"effortLevel": "high"},
        },
        "env": {
            "CLAUDE_CODE_SUBAGENT_MODEL": "sonnet",
            "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1",
        },
    }
    common.write_text(json.dumps(old))
    # An unregistered asset with the right values must not mask the real fragment.
    (assets / "other.json").write_text(json.dumps(good))
    errors, _ = doc_mod.check_claude_model_routing(tmp_path)
    assert [e.split(" expected")[0] for e in errors] == [
        "claude-model-routing: settings-common.json model='sonnet',",
        "claude-model-routing: settings-common.json modelSettings.claude-fable-5-2.effortLevel='high',",
        "claude-model-routing: settings-common.json advisorModel='fable',",
        "claude-model-routing: settings-common.json effortLevel='medium',",
        "claude-model-routing: settings-common.json env.CLAUDE_CODE_SUBAGENT_MODEL='sonnet',",
        "claude-model-routing: settings-common.json env.CLAUDE_CODE_SUBAGENT_MODEL_FORCE='1',",
    ], errors
    common.write_text('{"env": "oops", "modelSettings": []}')
    errors, _ = doc_mod.check_claude_model_routing(tmp_path)
    assert len(errors) == 5 and all("expected" in e for e in errors), errors
    common.write_text(json.dumps(good))
    errors, _ = doc_mod.check_claude_model_routing(tmp_path)
    assert errors == []
    # Live: a /model fable pick and its saved effort pass; a leftover advisor does not.
    live = {
        **good,
        "model": "fable",
        "modelSettings": {"claude-fable-5-2": {"effortLevel": "high"}},
    }
    routing_errors = doc_mod._claude_model_routing_errors
    assert routing_errors("live", live, doc_mod._CLAUDE_MODEL_ROUTING_LIVE) == []
    assert routing_errors(
        "live", {**live, "advisorModel": "fable"}, doc_mod._CLAUDE_MODEL_ROUTING_LIVE
    ) == ["claude-model-routing: live advisorModel='fable', expected absent"]


def test_agents_config_links_flags_dangling_symlink(tmp_path: Path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    root = tmp_path / ".config" / "agents"
    root.mkdir(parents=True)
    (tmp_path / "good.md").write_text("x", encoding="utf-8")
    (root / "ok.md").symlink_to(tmp_path / "good.md")
    errs, _ = doc_mod.check_agents_config_links(tmp_path)
    assert errs == []
    (root / "AGENTS.md").symlink_to(tmp_path / "missing" / "AGENTS.md")
    errs, _ = doc_mod.check_agents_config_links(tmp_path)
    assert len(errs) == 1 and "AGENTS.md" in errs[0] and "dangling" in errs[0]


def test_agents_config_links_quotes_path_and_flags_dangling_root(
    tmp_path: Path,
) -> None:
    doc_mod = _load_task_module("doctor_checks")
    root = tmp_path / ".config" / "agents"
    root.mkdir(parents=True)
    (root / "old link").symlink_to(tmp_path / "missing")
    errs, _ = doc_mod.check_agents_config_links(tmp_path)
    assert len(errs) == 1 and "rm -- " in errs[0] and "agents/old link'" in errs[0]
    root.joinpath("old link").unlink()
    root.rmdir()
    root.symlink_to(tmp_path / "gone")
    errs, _ = doc_mod.check_agents_config_links(tmp_path)
    assert len(errs) == 1 and "dangling" in errs[0]
    # A root symlinked to a real directory is still scanned for dangling children.
    root.unlink()
    real = tmp_path / "real-agents"
    real.mkdir()
    (real / "AGENTS.md").symlink_to(tmp_path / "missing")
    root.symlink_to(real)
    errs, _ = doc_mod.check_agents_config_links(tmp_path)
    assert len(errs) == 1 and "AGENTS.md" in errs[0]


def _fake_shipkit(tmp_path, *, with_docs_only_skips: bool) -> Path:
    """A shipkit stand-in that advertises (or not) --allow-docs-only-skips and records its pr ship argv."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    flag_line = "  --allow-docs-only-skips CHECK\\n" if with_docs_only_skips else ""
    fake = bindir / "shipkit"
    fake.write_text(
        f"""#!/bin/sh
case "$*" in
  "pr ship --help") printf 'OPTIONS:\\n  --max-waits INT\\n{flag_line}' ;;
  "pr ship"*) test -z "${{usage_base:-}}" || exit 8
    printf '%s\\n' "$*" > "{tmp_path}/argv.txt" ;;
  *) exit 9 ;;
esac
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return bindir


@pytest.mark.parametrize(
    ("usage_head_wait", "base", "expected"),
    [
        (None, None, "--head-wait 300"),
        ("45", None, "--head-wait 45"),
        (None, "wt/parent", "--base wt/parent"),
    ],
)
def test_pr_ship_forwards_head_wait(tmp_path, usage_head_wait, base, expected) -> None:
    """pr:ship passes shipkit's event-driven --head-wait (default 300, overridable)."""
    cmd, env = _pr_ship_sandbox(tmp_path, "")
    fake_bin = _fake_shipkit(tmp_path, with_docs_only_skips=True)
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    env["DOTFILES_SHIPKIT_BIN"] = str(fake_bin / "shipkit")
    if usage_head_wait is not None:
        env["usage_head_wait"] = usage_head_wait
    if base:
        subprocess.run(
            ["git", "update-ref", f"refs/remotes/origin/{base}", "HEAD"],
            cwd=env["_WORK"],
            check=True,
        )
        env["usage_base"] = base
    proc = subprocess.run(
        cmd,
        cwd=env["_WORK"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    argv = (tmp_path / "argv.txt").read_text(encoding="utf-8")
    assert expected in argv, argv


def test_pr_ship_refuses_shipkit_without_docs_only_skips(tmp_path) -> None:
    cmd, env = _pr_ship_sandbox(tmp_path, "")
    fake_bin = _fake_shipkit(tmp_path, with_docs_only_skips=False)
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    env["DOTFILES_SHIPKIT_BIN"] = str(fake_bin / "shipkit")
    proc = subprocess.run(
        cmd,
        cwd=env["_WORK"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "shipkit >= 0.1.3" in proc.stderr
    assert not (tmp_path / "argv.txt").exists()


def test_pr_ship_prints_failed_hook_steps_when_shipkit_refuses(tmp_path) -> None:
    """A refused push names the failed hk steps and doctor checks of this run, not stale ones (#1004 B1)."""
    cmd, env = _pr_ship_sandbox(tmp_path, "")
    fake_bin = _fake_shipkit(tmp_path, with_docs_only_skips=True)
    (fake_bin / "shipkit").write_text(
        '#!/bin/sh\n[ "$*" = "pr ship --help" ] && { echo --allow-docs-only-skips; exit 0; }\nexit 1\n',
        encoding="utf-8",
    )
    env["DOTFILES_SHIPKIT_BIN"] = str(fake_bin / "shipkit")
    work = env["_WORK"]
    gd = Path(
        subprocess.check_output(
            ["git", "rev-parse", "--absolute-git-dir"], cwd=work, text=True
        ).strip()
    )
    (gd / "hk").mkdir(exist_ok=True)
    log = gd / "hk" / "output.log"
    log.write_text(
        "betterleaks stderr (passed):\nno leaks\n\n"
        "verification-budget stderr (failed):\nFAIL the cause\n\nsecond line\n\n"
        "typos stderr (passed):\nclean\n\n"
        "pytest stderr (failed):\n" + "".join(f"noise {i}\n" for i in range(200)),
        encoding="utf-8",
    )
    doctor = gd / "hk" / "doctor-failures.log"
    doctor.write_text("FAIL mise-lock-fresh: stale\n", encoding="utf-8")
    run = lambda: subprocess.run(  # noqa: E731
        cmd, cwd=work, env=env, capture_output=True, text=True, timeout=120, check=False
    )
    # Logs left by an earlier push are older than this run's marker and stay unprinted.
    for f in (log, doctor):
        os.utime(f, (1, 1))
    old = run()
    assert old.returncode == 1
    assert "FAIL the cause" not in old.stderr and "mise-lock-fresh" not in old.stderr
    for f in (log, doctor):
        os.utime(f, (4_000_000_000, 4_000_000_000))
    new = run()
    assert new.returncode == 1
    # The 200-line body of the last failed step pushes the first step's header out of the 80-line tail,
    # so the failed step names are listed first, whole.
    assert "names first:\nverification-budget\npytest\n" in new.stderr
    assert "noise 199" in new.stderr and "FAIL the cause" not in new.stderr
    assert "no leaks" not in new.stderr and "clean" not in new.stderr
    assert (
        "names first:\nFAIL mise-lock-fresh\nFAIL mise-lock-fresh: stale" in new.stderr
    )


def test_pr_ship_child_has_default_sigint_and_group_int_ends_it(tmp_path) -> None:
    """A background child of non-interactive bash ignores SIGINT; shipkit must still get the default (#1004)."""
    cmd, env = _pr_ship_sandbox(tmp_path, "")
    fake = tmp_path / "bin-int" / "shipkit"
    fake.parent.mkdir()
    fake.write_text(
        f"""#!{sys.executable}
import signal, subprocess, sys
if sys.argv[1:] == ["pr", "ship", "--help"]:
    print("--allow-docs-only-skips")
    raise SystemExit(0)
state = "ignored" if signal.getsignal(signal.SIGINT) == signal.SIG_IGN else "default"
kid = subprocess.Popen(["sleep", "60"])
open({str(tmp_path / "state")!r}, "w").write(f"{{state}} {{kid.pid}}")
kid.wait()
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    env["DOTFILES_SHIPKIT_BIN"] = str(fake)
    proc = subprocess.Popen(
        cmd, cwd=env["_WORK"], env=env, start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    state_file = tmp_path / "state"
    for _ in range(100):
        if state_file.exists() and state_file.read_text(encoding="utf-8").count(" "):
            break
        time.sleep(0.1)
    state, kid = state_file.read_text(encoding="utf-8").split()
    os.killpg(proc.pid, signal.SIGINT)  # what Ctrl-C does
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        raise
    assert state == "default"
    assert proc.returncode != 0
    # An unreaped zombie still answers kill(pid, 0): poll `ps` for a bounded time and count state Z as gone.
    deadline = time.monotonic() + 10
    while True:
        stat = subprocess.run(
            ["ps", "-o", "stat=", "-p", kid],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        if not stat or stat.startswith("Z"):
            break
        assert time.monotonic() < deadline, f"sleep child {kid} still alive ({stat})"
        time.sleep(0.1)


def test_pr_ship_keeps_cached_gates_skip_explicit(tmp_path) -> None:
    """A matching receipt is checked inside shipkit's head-bound gate hook, unless explicitly skipped."""
    for name, explicit_skip in (("automatic", False), ("explicit", True)):
        case = tmp_path / name
        case.mkdir()
        cmd, env = _pr_ship_sandbox(case, "")
        work = Path(env["_WORK"])
        helper = Path(__file__).resolve().parents[1] / "tasks/py/local_gate_receipt.py"
        helper_target = work / "tasks/py/local_gate_receipt.py"
        helper_target.parent.mkdir(parents=True)
        helper_target.write_bytes(helper.read_bytes())
        doctor_checks = helper_target.with_name("doctor_checks.py")
        doctor_checks.write_bytes(helper.with_name("doctor_checks.py").read_bytes())
        subprocess.run(["git", "-C", str(work), "config", "user.name", "t"], check=True)
        subprocess.run(
            ["git", "-C", str(work), "config", "user.email", "t@example.invalid"],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(work),
                "add",
                "tasks/py/local_gate_receipt.py",
                "tasks/py/doctor_checks.py",
            ],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(work), "commit", "-q", "-m", "add receipt helper"],
            check=True,
        )
        head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=work, text=True
        ).strip()
        receipt = Path(
            subprocess.check_output(
                [
                    "git",
                    "rev-parse",
                    "--path-format=absolute",
                    "--git-path",
                    "dotfiles-local-gates-v2",
                ],
                cwd=work,
                text=True,
            ).strip()
        )
        receipt.write_text(head + "\n", encoding="ascii")
        gate_bin = case / "gate-bin"
        gate_bin.mkdir()
        hk_stub = gate_bin / "hk"
        hk_stub.write_text(
            "#!/bin/sh\n"
            'case "$*" in\n'
            '  "config get exclude --json"|"config get skip_hooks --json") echo \'[]\' ;;\n'
            '  "check --all --plan --json") echo \'{"steps":[{"name":"pytest","status":"included","reasons":[]}]}\' ;;\n'
            "  *) exit 2 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        hk_stub.chmod(0o755)
        env["PATH"] = f"{gate_bin}:{env['PATH']}"
        env.pop("HK", None)
        env.pop(
            "CI", None
        )  # Model a local ship even when the outer suite runs on Actions.
        check = subprocess.run(
            ["python3", "-I", "-B", "tasks/py/local_gate_receipt.py", "check"],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert check.returncode == 0, check.stdout + check.stderr

        fake_bin = _fake_shipkit(case, with_docs_only_skips=True)
        env["PATH"] = f"{fake_bin}:{env['PATH']}"
        env["DOTFILES_SHIPKIT_BIN"] = str(fake_bin / "shipkit")
        if explicit_skip:
            env["usage_skip_local_gates"] = "1"
        else:
            env.pop("usage_skip_local_gates")

        proc = subprocess.run(
            cmd,
            cwd=env["_WORK"],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        argv = (case / "argv.txt").read_text(encoding="utf-8")
        if explicit_skip:
            assert "--skip-local-gates" in argv, argv
        else:
            assert "--skip-local-gates" not in argv, argv


def _ship_gate_lane(tmp_path: Path) -> tuple[int, Path]:
    slots = tmp_path / "gate-slots"
    slots.mkdir()
    lock_path = slots / "s1.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd, slots


def _lane_is_free(lock_path: Path) -> bool:
    fd = os.open(lock_path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    finally:
        os.close(fd)


def test_pr_ship_releases_own_lane_after_real_push_before_ci_wait(tmp_path) -> None:
    """Pinned shipkit's real push releases only this lane before its longer mocked CI wait."""
    import textwrap

    ship_case = tmp_path / "ship"
    ship_case.mkdir()
    fd, slots = _ship_gate_lane(tmp_path)
    cmd, env = _pr_ship_sandbox(
        ship_case,
        "Lint, Gates, and Tests\tin_progress\nBootstrap Convergence\tin_progress\n",
    )
    work = Path(env["_WORK"])
    hook_marker = tmp_path / "pre-push-ran"
    hooks = work / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    hook = hooks / "pre-push"
    hook.write_text(
        f'#!/bin/sh\ntest -z "${{DOTFILES_GATE_SHIP_HELD:-}}" || exit 4\n'
        f'test -z "${{DOTFILES_PR_SHIPKIT_PID:-}}" || exit 5\n'
        f'test -z "${{DOTFILES_PR_SHIP_ORIGINAL_PATH:-}}" || exit 6\n'
        f"set -e\ngit rev-parse HEAD >/dev/null\nprintf ran > '{hook_marker}'\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)
    subprocess.run(
        ["git", "-C", str(work), "config", "core.hooksPath", str(hooks)], check=True
    )

    probe = tmp_path / "ci_wait_probe.py"
    probe.write_text(
        textwrap.dedent(
            """\
            import fcntl
            import os
            import time
            from pathlib import Path
            lock = Path(os.environ['FAKE_GATE_LOCK'])
            fd = os.open(lock, os.O_RDWR)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    Path(os.environ['FAKE_GATE_OBSERVED']).write_text('busy')
                else:
                    Path(os.environ['FAKE_GATE_OBSERVED']).write_text('free')
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
            time.sleep(1.2)
            Path(os.environ['FAKE_CHECKS']).write_text(
                'Lint, Gates, and Tests\\tcompleted\\tsuccess\\n'
                'Bootstrap Convergence\\tcompleted\\tsuccess\\n'
            )
            """
        ),
        encoding="utf-8",
    )
    fake_gh = tmp_path / "ship" / "bin" / "gh"
    fake_gh.write_text(
        fake_gh.read_text(encoding="utf-8").replace(
            '"event listen"*) exit 8 ;;',
            '"event listen"*) python3 -I -B "$FAKE_GH_WAIT_PROBE" ;;',
        ),
        encoding="utf-8",
    )

    env.update(
        {
            "DOTFILES_GATE_SHIP_HELD": "1",
            "DOTFILES_GATE_HELD": f"s1:{fd}",
            "DOTFILES_GATE_SLOTS_DIR": str(slots),
            "FAKE_GATE_LOCK": str(slots / "s1.lock"),
            "FAKE_GATE_OBSERVED": str(tmp_path / "lane-at-ci-wait"),
            "FAKE_CHECKS": str(tmp_path / "ship" / "checks.tsv"),
            "FAKE_GH_WAIT_PROBE": str(probe),
            "usage_max_waits": "2",
        }
    )
    try:
        started = time.monotonic()
        proc = subprocess.run(
            cmd,
            cwd=work,
            env=env,
            pass_fds=(fd,),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        elapsed = time.monotonic() - started
    finally:
        os.close(fd)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert elapsed >= 1.0
    assert hook_marker.read_text(encoding="utf-8") == "ran"
    assert (tmp_path / "lane-at-ci-wait").read_text(encoding="utf-8") == "free"
    assert "READY #7" in proc.stdout


def test_pr_ship_gates_restores_git_environment_at_callback_boundary(tmp_path) -> None:
    """Gate callbacks and their subprocesses must not inherit Git adapter controls."""
    fake_bin = tmp_path / "original-bin"
    fake_bin.mkdir()
    python_stub = fake_bin / "python3"
    # A bare `python3` fallback must NOT satisfy the test: only the mise-resolved interpreter
    # (mise_python below) can print the asserted line.
    python_stub.write_text(
        f"#!{sys.executable}\nraise SystemExit('bare python3 must not be used')\n",
        encoding="utf-8",
    )
    python_stub.chmod(0o755)
    original_path = f"{fake_bin}:{os.environ['PATH']}"
    mise_python = fake_bin / "python-mise"
    mise_python.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        f"if os.environ.get('PATH') != {original_path!r}: raise SystemExit(1)\n"
        "if os.environ.get('DOTFILES_GATE_HELD') != 's2:123': raise SystemExit(2)\n"
        "for name in ('DOTFILES_GATE_SHIP_HELD', 'DOTFILES_PR_SHIPKIT_PID', "
        "'DOTFILES_PR_SHIP_REAL_GIT', 'DOTFILES_PR_SHIP_ADAPTER_DIR', "
        "'DOTFILES_PR_SHIP_ORIGINAL_PATH'):\n"
        "    if name in os.environ: raise SystemExit(3)\n"
        "sys.stdout.write('callback environment restored\\n')\n",
        encoding="utf-8",
    )
    mise_python.chmod(0o755)
    mise_stub = fake_bin / "mise"
    repo_root = str(Path(__file__).resolve().parents[1])
    mise_stub.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        f"root = {repo_root!r}\n"
        "ok = any(args[i] == '-C' and args[i + 1] == root for i in range(len(args) - 1))\n"
        "if ok and 'which' in args and 'python' in args:\n"
        f"    print({str(mise_python)!r})\n"
        "else:\n"
        "    raise SystemExit(1)\n",
        encoding="utf-8",
    )
    mise_stub.chmod(0o755)
    adapter_path = str(tmp_path / "adapter")
    env = {k: v for k, v in os.environ.items() if k != "MISE_PROJECT_ROOT"}
    env.update(
        {
            "PATH": f"{adapter_path}:{original_path}",
            "DOTFILES_PR_SHIP_ORIGINAL_PATH": original_path,
            "DOTFILES_GATE_HELD": "s2:123",
            "DOTFILES_GATE_SHIP_HELD": "1",
            "DOTFILES_PR_SHIPKIT_PID": "456",
            "DOTFILES_PR_SHIP_REAL_GIT": "/tmp/real-git",
            "DOTFILES_PR_SHIP_ADAPTER_DIR": adapter_path,
        }
    )
    task = Path(__file__).resolve().parents[1] / "tasks/pr/ship-gates"
    proc = subprocess.run(
        ["bash", str(task)],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout == "callback environment restored\n"


def test_pr_ship_git_adapter_maps_signal_to_shell_exit_status(tmp_path) -> None:
    """A signal-killed real Git child keeps the conventional 128+signal status."""
    ship_case = tmp_path / "ship"
    ship_case.mkdir()
    _cmd, env = _pr_ship_sandbox(ship_case, "")
    work = Path(env["_WORK"])
    adapter_dir = Path(__file__).resolve().parents[1] / "libexec/pr-ship"
    fake_git = tmp_path / "signal-git"
    fake_git.write_text(
        "#!/usr/bin/env python3\nimport os, signal\nos.kill(os.getpid(), signal.SIGTERM)\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    observed = tmp_path / "git-status"
    script = tmp_path / "invoke-adapter.sh"
    script.write_text(
        "#!/bin/bash\n"
        "export DOTFILES_PR_SHIPKIT_PID=$$\n"
        f"export DOTFILES_PR_SHIP_REPO='{work}'\n"
        "export DOTFILES_PR_SHIP_BRANCH=wt/demo\n"
        f"export DOTFILES_PR_SHIP_REAL_GIT='{fake_git}'\n"
        f"export DOTFILES_PR_SHIP_ADAPTER_DIR='{adapter_dir}'\n"
        f"export PATH='{adapter_dir}':\"$PATH\"\n"
        f"git -C '{work}' push origin HEAD:refs/heads/wt/demo\n"
        "status=$?\n"
        f"printf '%s' \"$status\" > '{observed}'\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        ["bash", str(script)],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert observed.read_text(encoding="ascii") == "143"


@pytest.mark.parametrize("lane", ["s1", "s5", "s12"])
def test_pr_ship_successful_noop_push_releases_lane(tmp_path, lane: str) -> None:
    """A successful up-to-date Git push is still the release boundary, on every lane."""
    ship_case = tmp_path / "ship"
    ship_case.mkdir()
    slots = tmp_path / "dev" / "tmp" / "gate-slots"
    slots.mkdir(parents=True)
    lock_path = slots / f"{lane}.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    cmd, env = _pr_ship_sandbox(
        ship_case,
        "Lint, Gates, and Tests\tcompleted\tsuccess\nBootstrap Convergence\tcompleted\tsuccess\n",
    )
    work = Path(env["_WORK"])
    subprocess.run(
        ["git", "-C", str(work), "push", "origin", "HEAD:refs/heads/wt/demo"],
        check=True,
    )
    env.update(
        {
            "DOTFILES_GATE_SHIP_HELD": "1",
            "DOTFILES_GATE_HELD": f"{lane}:{fd}",
            "DOTFILES_GATE_SLOTS_DIR": "",
            "HOME": str(tmp_path),
            "usage_max_waits": "1",
        }
    )
    try:
        proc = subprocess.run(
            cmd,
            cwd=work,
            env=env,
            pass_fds=(fd,),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert _lane_is_free(lock_path)
    finally:
        os.close(fd)


def test_pr_ship_failed_push_keeps_lane_until_shipkit_exits(tmp_path) -> None:
    """A rejected real push does not unlock the lane while the direct shipkit process lives."""
    ship_case = tmp_path / "ship"
    ship_case.mkdir()
    fd, slots = _ship_gate_lane(tmp_path)
    cmd, env = _pr_ship_sandbox(
        ship_case,
        "Lint, Gates, and Tests\tcompleted\tsuccess\nBootstrap Convergence\tcompleted\tsuccess\n",
    )
    work = Path(env["_WORK"])
    origin = ship_case / "origin.git"
    reject = origin / "hooks" / "pre-receive"
    reject.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    reject.chmod(0o755)

    fake_shipkit = ship_case / "bin" / "shipkit-push-probe"
    fake_shipkit.write_text(
        "#!/bin/bash\n"
        "if [[ $* == 'pr ship --help' ]]; then echo --allow-docs-only-skips; exit 0; fi\n"
        'git -C "$FAKE_SHIP_WORK" push origin HEAD:refs/heads/wt/demo\n'
        "git_status=$?\n"
        'python3 -I -B - "$FAKE_GATE_LOCK" "$FAKE_GATE_OBSERVED" <<\'PY\'\n'
        "import fcntl, os, sys\n"
        "fd = os.open(sys.argv[1], os.O_RDWR)\n"
        "try:\n"
        "    try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    except BlockingIOError: state = 'busy'\n"
        "    else: state = 'free'; fcntl.flock(fd, fcntl.LOCK_UN)\n"
        "finally: os.close(fd)\n"
        "open(sys.argv[2], 'w').write(state)\n"
        "PY\n"
        'exit "$git_status"\n',
        encoding="utf-8",
    )
    fake_shipkit.chmod(0o755)
    env.update(
        {
            "DOTFILES_SHIPKIT_BIN": str(fake_shipkit),
            "DOTFILES_GATE_SHIP_HELD": "1",
            "DOTFILES_GATE_HELD": f"s1:{fd}",
            "DOTFILES_GATE_SLOTS_DIR": str(slots),
            "FAKE_GATE_LOCK": str(slots / "s1.lock"),
            "FAKE_GATE_OBSERVED": str(tmp_path / "lane-at-failed-push"),
            "FAKE_SHIP_WORK": str(work),
        }
    )
    try:
        proc = subprocess.run(
            cmd,
            cwd=work,
            env=env,
            pass_fds=(fd,),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode != 0, proc.stdout + proc.stderr
        assert (tmp_path / "lane-at-failed-push").read_text(encoding="utf-8") == "busy"
        assert "released gate lane" not in proc.stderr
    finally:
        os.close(fd)


def test_pr_ship_consumes_one_shot_capability_before_nested_ship(tmp_path) -> None:
    """A nested ship cannot reinitialize the direct push capability from its parent."""
    ship_case = tmp_path / "ship"
    ship_case.mkdir()
    fd, slots = _ship_gate_lane(tmp_path)
    cmd, env = _pr_ship_sandbox(ship_case, "")
    fake_shipkit = ship_case / "bin" / "nested-shipkit"
    outer_seen = tmp_path / "outer-capability"
    nested_seen = tmp_path / "nested-capability"
    fake_shipkit.write_text(
        "#!/bin/bash\n"
        "if [[ $* == 'pr ship --help' ]]; then echo --allow-docs-only-skips; exit 0; fi\n"
        "if [[ ${FAKE_NESTED:-0} == 1 ]]; then\n"
        f"  printf '%s|%s|%s\\n' \"${{DOTFILES_GATE_SHIP_HELD:-unset}}\" "
        f'"${{DOTFILES_PR_SHIPKIT_PID:-unset}}" "$$" > \'{nested_seen}\'\n'
        "  exit 0\n"
        "fi\n"
        f"printf '%s|%s|%s\\n' \"${{DOTFILES_GATE_SHIP_HELD:-unset}}\" "
        f'"${{DOTFILES_PR_SHIPKIT_PID:-unset}}" "$$" > \'{outer_seen}\'\n'
        'FAKE_NESTED=1 /bin/bash "$FAKE_TASK_SCRIPT"\n',
        encoding="utf-8",
    )
    fake_shipkit.chmod(0o755)
    task_script = Path(__file__).resolve().parents[1] / "tasks/pr/ship"
    env.update(
        {
            "DOTFILES_SHIPKIT_BIN": str(fake_shipkit),
            "DOTFILES_GATE_SHIP_HELD": "1",
            "DOTFILES_GATE_HELD": f"s1:{fd}",
            "DOTFILES_GATE_SLOTS_DIR": str(slots),
            "FAKE_TASK_SCRIPT": str(task_script),
        }
    )
    try:
        proc = subprocess.run(
            cmd,
            cwd=env["_WORK"],
            env=env,
            pass_fds=(fd,),
            capture_output=True,
            text=True,
            timeout=120,  # two nested ships, over 30 s on a loaded host
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        outer_marker, outer_shipkit_pid, outer_pid = (
            outer_seen.read_text().strip().split("|")
        )
        nested_marker, nested_shipkit_pid, nested_pid = (
            nested_seen.read_text().strip().split("|")
        )
        assert outer_marker == nested_marker == "unset"
        assert outer_shipkit_pid == outer_pid
        assert nested_shipkit_pid == outer_shipkit_pid
        assert nested_pid != outer_shipkit_pid
        assert not _lane_is_free(slots / "s1.lock")
    finally:
        os.close(fd)


def test_pr_ship_without_direct_lane_capability_does_not_release_outer_lane(
    tmp_path,
) -> None:
    """A generic inherited gate holder does not enable the post-push adapter."""
    ship_case = tmp_path / "ship"
    ship_case.mkdir()
    fd, slots = _ship_gate_lane(tmp_path)
    cmd, env = _pr_ship_sandbox(
        ship_case,
        "Lint, Gates, and Tests\tcompleted\tsuccess\nBootstrap Convergence\tcompleted\tsuccess\n",
    )
    env.update(
        {
            "DOTFILES_GATE_HELD": f"s1:{fd}",
            "DOTFILES_GATE_SLOTS_DIR": str(slots),
            "usage_max_waits": "1",
        }
    )
    env.pop("DOTFILES_GATE_SHIP_HELD", None)
    try:
        proc = subprocess.run(
            cmd,
            cwd=env["_WORK"],
            env=env,
            pass_fds=(fd,),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "released gate lane" not in proc.stderr
        assert not _lane_is_free(slots / "s1.lock")
    finally:
        os.close(fd)


_PY_3_13 = '[[tools.python]]\nversion = "3.13.18"\n'
_PY_3_14 = '[[tools.python]]\nversion = "3.14.10"\n'


def _fresh_repo(tmp_path, committed: str):
    repo = tmp_path / "repo"
    mise_dir = repo / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text("[tools]\n", encoding="utf-8")
    (mise_dir / "mise.lock").write_text(committed, encoding="utf-8")
    return repo


def _fake_mise(tmp_path, body: str) -> str:
    """Stand-in `mise` shell script; runs in the scratch config dir like the real one."""
    fake = tmp_path / "fake-mise"
    fake.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    fake.chmod(0o755)
    return str(fake)


@pytest.mark.parametrize("committed", ["version = 1", "version = 1\r\n"])
def test_mise_lock_fresh_reports_newline_drift(tmp_path, committed) -> None:
    doc_mod = _load_task_module("doctor_checks")
    repo = _fresh_repo(tmp_path, committed)
    fake = _fake_mise(tmp_path, "echo 'version = 1' > mise.lock\n")
    (error,) = doc_mod.check_mise_lock_fresh(repo, fake)
    assert "Check line endings and the final newline" in error


def test_mise_lock_fresh_isolates_env_and_fails_closed(tmp_path, monkeypatch) -> None:
    doc_mod = _load_task_module("doctor_checks")
    repo = _fresh_repo(tmp_path, _PY_3_13)
    monkeypatch.setenv("MISE_OFFLINE", "1")
    monkeypatch.setenv("MISE_FOO", "leak")
    monkeypatch.setenv("MISE_GITHUB_TOKEN", "test-sentinel")
    fake = _fake_mise(
        tmp_path,
        """set -eu
test -z "${MISE_FOO+x}"
test -z "${MISE_OFFLINE+x}"
test "$MISE_GITHUB_TOKEN" = test-sentinel
test -z "${MISE_CONFIG_DIR+x}"
test -z "${MISE_GLOBAL_CONFIG_FILE+x}"
for dir in "$HOME" "$MISE_DATA_DIR" "$PWD"; do
    case "$dir" in */mise-lock-fresh-*/*) ;; *) exit 1 ;; esac
done
""",
    )
    assert doc_mod.check_mise_lock_fresh(repo, fake) == []
    failing = _fake_mise(tmp_path, "echo boom >&2\nexit 3\n")
    errors = doc_mod.check_mise_lock_fresh(repo, failing)
    assert errors and "exited 3" in errors[0] and "boom" in errors[0]
    assert doc_mod.check_mise_lock_fresh(repo, str(tmp_path / "missing-mise"))
    no_lock = _fake_mise(tmp_path, "rm -f mise.lock\n")
    assert doc_mod.check_mise_lock_fresh(repo, no_lock) == [
        "mise-lock-fresh: mise lock wrote no mise.lock"
    ]
    lock = repo / "unix/home/.config/mise/mise.lock"
    external = lock.rename(tmp_path / "external.lock")
    lock.symlink_to(external)
    assert doc_mod.check_mise_lock_fresh(repo, no_lock) == [
        "mise-lock-fresh: symlink in scratch config: mise.lock"
    ]
    assert external.read_text() == _PY_3_13


_ENV_FAKE_MISE = """set -eu
case "$PWD" in */home/.config/mise) ;; *) exit 1 ;; esac
test -z "${MISE_CONFIG_DIR+x}"
test -z "${MISE_GLOBAL_CONFIG_FILE+x}"
echo 'version = 1' > mise.lock
case "${MISE_ENV:-}" in
    container) echo 'tailscale = "1.104.7"' > mise.container.lock ;;
esac
"""


def _env_fresh_repo(tmp_path, container_lock: str):
    repo = _fresh_repo(tmp_path, "version = 1\n")
    mise_dir = repo / "unix" / "home" / ".config" / "mise"
    (mise_dir / "config.container.toml").write_text(
        '[tools]\ntailscale = { version = "1.104.7", os = ["linux"] }\n',
        encoding="utf-8",
    )
    (mise_dir / "config.linux.toml").write_text("[settings]\n", encoding="utf-8")
    (mise_dir / "mise.container.lock").write_text(container_lock, encoding="utf-8")
    return repo


def test_mise_lock_fresh_detects_a_stale_env_lock(tmp_path) -> None:
    """A bump of a container-only pin leaves mise.container.lock stale; mise.lock alone cannot show it."""
    doc_mod = _load_task_module("doctor_checks")
    fake = _fake_mise(tmp_path, _ENV_FAKE_MISE)
    repo = _env_fresh_repo(tmp_path, 'tailscale = "1.104.6"\n')
    (error,) = doc_mod.check_mise_lock_fresh(repo, fake)
    assert "mise.container.lock differs" in error
    assert "MISE_ENV=container mise lock --global" in error
    fresh = _env_fresh_repo(tmp_path / "fresh", 'tailscale = "1.104.7"\n')
    assert doc_mod.check_mise_lock_fresh(fresh, fake) == []
    drop = _fake_mise(tmp_path, _ENV_FAKE_MISE + "mv mise.container.lock ignored\n")
    (error,) = doc_mod.check_mise_lock_fresh(fresh, drop)
    assert "removed mise.container.lock" in error


def test_mise_lock_fresh_flags_an_uncommitted_env_lock(tmp_path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    fake = _fake_mise(tmp_path, _ENV_FAKE_MISE)
    repo = _env_fresh_repo(tmp_path, 'tailscale = "1.104.7"\n')
    mise_dir = repo / "unix" / "home" / ".config" / "mise"
    (mise_dir / "mise.container.lock").unlink()
    (error,) = doc_mod.check_mise_lock_fresh(repo, fake)
    assert "writes mise.container.lock, which is not committed" in error


def test_mise_lock_envs_come_from_the_config_files(tmp_path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    repo = _env_fresh_repo(tmp_path, "")
    mise_dir = repo / "unix" / "home" / ".config" / "mise"
    (mise_dir / "mise.pc.lock").write_text("", encoding="utf-8")
    # container declares tools, pc has only a committed lock, linux declares neither.
    assert doc_mod.mise_lock_envs(mise_dir) == ["container", "pc"]


def _shipkit_resolution_env(tmp_path, override: str | None) -> dict[str, str]:
    """Env for tasks/herdr/tidy: a stale shipkit first on PATH and a fake `mise which` naming another."""
    stale, pinned, fake_mise = (tmp_path / n for n in ("stale", "pinned", "mise-bin"))
    for d in (stale, pinned, fake_mise):
        d.mkdir()
    for d, label in ((stale, "STALE"), (pinned, "PINNED")):
        (d / "shipkit").write_text(f"#!/bin/sh\necho {label}\n", encoding="utf-8")
        (d / "shipkit").chmod(0o755)
    (fake_mise / "mise").write_text(
        f'#!/bin/sh\n[ "$1 $2" = "which shipkit" ] && echo "{pinned}/shipkit"\n',
        encoding="utf-8",
    )
    (fake_mise / "mise").chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "DOTFILES_SHIPKIT_BIN"}
    env["PATH"] = f"{stale}:{fake_mise}:/usr/bin:/bin"
    if override is not None:
        env["DOTFILES_SHIPKIT_BIN"] = override
    return env


@pytest.mark.parametrize(
    ("override", "rc", "expected"),
    [
        (None, 0, "PINNED"),  # unset: mise's answer beats the stale PATH shipkit
        ("relative/shipkit", 1, "must be an absolute path"),
        ("{tmp}/missing", 1, "must be an absolute path"),
        ("{tmp}", 1, "must be an absolute path"),  # a directory, not a file
    ],
)
def test_shipkit_resolves_via_mise_and_validates_override(
    tmp_path, override, rc, expected
) -> None:
    env = _shipkit_resolution_env(
        tmp_path, None if override is None else override.format(tmp=tmp_path)
    )
    proc = subprocess.run(
        ["bash", str(Path(__file__).resolve().parents[1] / "tasks" / "herdr" / "tidy")],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    assert proc.returncode == rc, proc.stdout + proc.stderr
    assert expected in proc.stdout + proc.stderr
    assert "STALE" not in proc.stdout


def test_check_mise_lock_integrity_honors_os_arch_scopes(tmp_path: Path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text(
        '[tools]\n"github:o/r" = { version = "1", os = ["macos/arm64"] }\n\n'
        '[settings]\nlockfile_platforms = ["macos-arm64", "linux-x64"]\n',
        encoding="utf-8",
    )
    tool = '[[tools."github:o/r"]]\nversion = "1"\n'
    mac = '[tools."github:o/r"."platforms.macos-arm64"]\nurl = "https://example.com/mac"\n'
    (mise_dir / "mise.lock").write_text(tool + mac, encoding="utf-8")
    assert doc_mod.check_mise_lock_integrity(tmp_path) == []

    (mise_dir / "mise.lock").write_text(tool, encoding="utf-8")
    errs = doc_mod.check_mise_lock_integrity(tmp_path)
    assert any("platforms.macos-arm64" in e for e in errs)
    assert not any("platforms.linux-x64" in e for e in errs)


def test_codex_daemon_guest_ignores_host_processes_under_pid_host(
    monkeypatch, tmp_path
) -> None:
    doc = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(doc, "_is_guest", lambda _h: True)
    proc = tmp_path / "proc"
    for pid, ns in (("self", "mnt:[1]"), ("101", "mnt:[1]"), ("102", "mnt:[2]")):
        (proc / pid / "ns").mkdir(parents=True)
        (proc / pid / "ns" / "mnt").symlink_to(ns)
    monkeypatch.setattr(doc, "_PROC", proc)
    fake = subprocess.CompletedProcess(
        args=[], returncode=0, stdout=_PS_ROWS, stderr=""
    )
    monkeypatch.setattr(doc.subprocess, "run", lambda *a, **k: fake)
    warnings, msg = doc.check_codex_daemon_guest(tmp_path)
    assert msg == "" and len(warnings) == 1
    # 102 lives in another mount namespace (the host or a sibling guest).
    assert "pid 101" in warnings[0] and "pid 102" not in warnings[0]
    assert "`kill 101`" in warnings[0] and "pkill" not in warnings[0]


def test_codex_daemon_guest_never_advises_killing_an_unverifiable_pid(
    monkeypatch, tmp_path
) -> None:
    doc = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(doc, "_is_guest", lambda _h: True)
    proc = tmp_path / "proc"
    (proc / "self" / "ns").mkdir(parents=True)
    (proc / "self" / "ns" / "mnt").symlink_to("mnt:[1]")
    # pid 101 is ours; pid 102's namespace link is unreadable (no /proc/102 entry).
    (proc / "101" / "ns").mkdir(parents=True)
    (proc / "101" / "ns" / "mnt").symlink_to("mnt:[1]")
    monkeypatch.setattr(doc, "_PROC", proc)
    fake = subprocess.CompletedProcess(
        args=[], returncode=0, stdout=_PS_ROWS, stderr=""
    )
    monkeypatch.setattr(doc.subprocess, "run", lambda *a, **k: fake)
    warnings, msg = doc.check_codex_daemon_guest(tmp_path)
    assert msg == "" and len(warnings) == 2
    assert "`kill 101`" in warnings[0] and "102" not in warnings[0]
    assert "could not verify" in warnings[1] and "102" in warnings[1]
    assert "kill 102" not in warnings[1]

    # Only unverifiable daemons: a warning, but no kill advice at all.
    (proc / "101" / "ns" / "mnt").unlink()
    warnings, _ = doc.check_codex_daemon_guest(tmp_path)
    assert len(warnings) == 1 and "could not verify" in warnings[0]
    assert "kill 10" not in warnings[0]


def test_codex_daemon_guest_fails_closed_when_its_own_namespace_is_unreadable(
    monkeypatch, tmp_path
) -> None:
    doc = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(doc, "_is_guest", lambda _h: True)
    # /proc exists but this process's mount namespace link cannot be read (restricted
    # procfs): no PID may be called ours.
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    monkeypatch.setattr(doc, "_PROC", proc)
    fake = subprocess.CompletedProcess(
        args=[], returncode=0, stdout=_PS_ROWS, stderr=""
    )
    monkeypatch.setattr(doc.subprocess, "run", lambda *a, **k: fake)
    warnings, _ = doc.check_codex_daemon_guest(tmp_path)
    assert len(warnings) == 1 and "could not verify" in warnings[0]
    assert "101, 102" in warnings[0] and "kill 10" not in warnings[0]


def test_bootstrap_file_parent_check_needs_declared_dir_for_same_os(
    tmp_path: Path,
) -> None:
    doc = _load_task_module("doctor_checks")
    cfg = tmp_path / "config.toml"

    def errors(text: str) -> list[str]:
        cfg.write_text(text, encoding="utf-8")
        return doc._check_bootstrap_file_parents(tmp_path, [cfg])

    file_entry = '[bootstrap.files."/usr/local/lib/rr/z.py"]\nos = "linux"\n'
    assert len(errors(file_entry)) == 1
    declared = '[bootstrap.directories."/usr/local/lib/rr"]\nos = "linux"\n'
    assert errors(declared + file_entry) == []
    # An ancestor of a declared directory is created like mkdir -p.
    deep = '[bootstrap.directories."/usr/local/lib/rr/sub"]\nos = "linux"\n'
    assert errors(deep + file_entry) == []
    # A directory for another OS does not exist on this one.
    other = '[bootstrap.directories."/usr/local/lib/rr"]\nos = "macos"\n'
    assert len(errors(other + file_entry)) == 1
    # A pre-packages file needs a pre-packages directory.
    phased = file_entry + 'phase = "pre-packages"\n'
    assert len(errors(declared + phased)) == 1


def test_claude_where_line_single_owner_and_mod(tmp_path, monkeypatch) -> None:
    """Each managed key has one owning fragment and the where-line mod is complete; the real repo passes."""
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    root = Path(__file__).resolve().parents[1]
    errors, msg = doc_mod.check_claude_where_line(root)
    assert errors == [] and "live not probed" in msg

    assets = tmp_path / "unix/home/.config/mise/assets/claude"
    assets.mkdir(parents=True)
    (assets / "settings-common.json").write_text('{"statusLine": {"command": "x"}}')
    (assets / "env-common.json.tera").write_text(
        '{"env": {"CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS": "20", "CLAUDE_CODE_PLUGIN_DIRS": "x"}}'
    )
    (assets / "env-mac.json.tera").write_text(
        '{"env": {"CLAUDE_CODE_PLUGIN_DIRS": "y"}}'
    )
    errors, _ = doc_mod.check_claude_where_line(tmp_path)
    joined = "\n".join(errors)
    assert "CLAUDE_CODE_PLUGIN_DIRS must be set by exactly one fragment" in joined
    assert "env-common.json.tera" in joined and "env-mac.json.tera" in joined
    assert "MAX_CONCURRENT_SUBAGENTS must" not in joined
    assert "where-line/hooks/register.tsx is missing" in joined
    assert "claude-where is missing or not executable" in joined

    # The one owning fragment must actually load where-line.
    (assets / "env-mac.json.tera").unlink()
    errors, _ = doc_mod.check_claude_where_line(tmp_path)
    assert any(
        "sets CLAUDE_CODE_PLUGIN_DIRS without the where-line mod" in e for e in errors
    )


def test_claude_where_line_live_requires_where_line_entry(
    tmp_path, monkeypatch
) -> None:
    """Live settings whose PLUGIN_DIRS omit where-line fail even when every entry is a valid mod."""
    doc_mod = _load_task_module("doctor_checks")
    # CI (and the repo scope) skip live probes; this test drives the live half on purpose.
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MISE_ENV", raising=False)
    other = tmp_path / "mods/other"
    (other / ".claude-plugin").mkdir(parents=True)
    (other / ".claude-plugin/plugin.json").write_text("{}")
    (tmp_path / ".claude").mkdir()
    cap = doc_mod._expected_subagent_cap(tmp_path)
    settings = {
        "statusLine": {"command": "x"},
        "env": {
            "CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS": cap,
            "CLAUDE_CODE_PLUGIN_DIRS": str(other),
        },
    }
    (tmp_path / ".claude/settings.json").write_text(json.dumps(settings))
    root = Path(__file__).resolve().parents[1]
    errors, _ = doc_mod.check_claude_where_line(root)
    assert any("does not load the where-line mod" in e for e in errors)


def test_expected_subagent_cap(tmp_path, monkeypatch) -> None:
    doc_mod = _load_task_module("doctor_checks")
    monkeypatch.delenv("MISE_ENV", raising=False)
    monkeypatch.setattr(doc_mod.sys, "platform", "darwin")
    assert doc_mod._expected_subagent_cap(tmp_path) == "16"
    monkeypatch.setenv("MISE_ENV", "vm")
    assert doc_mod._expected_subagent_cap(tmp_path) == "20"
    monkeypatch.setenv("MISE_ENV", "linux,pc")
    monkeypatch.setattr(doc_mod.sys, "platform", "linux")
    assert doc_mod._expected_subagent_cap(tmp_path) == "20"


def test_image_build_cache_pins_the_eviction_race_settings(tmp_path: Path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    repo_root = Path(__file__).resolve().parents[1]
    assert doc_mod.check_image_build_cache(repo_root) == []

    live = (repo_root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    wf = tmp_path / ".github" / "workflows" / "ci.yml"
    wf.parent.mkdir(parents=True)

    def errors_for(old: str, new: str) -> list[str]:
        assert old in live, old
        wf.write_text(live.replace(old, new), encoding="utf-8")
        return doc_mod.check_image_build_cache(tmp_path)

    # The pre-fix export (no ignore-error) is the regression this guard exists for.
    assert any("ignore-error=true" in e for e in errors_for(",ignore-error=true'", "'"))
    # A dispatch must export its own attempt successfully, then scan only that tag.
    for old, new in (
        ("ignore-error=false", "ignore-error=true"),
        ("{0}-{1}-{2},mode=max", "{0},mode=max"),
        (
            "matrix.scope, github.run_id, github.run_attempt",
            "matrix.scope, github.run_id, 1",
        ),
    ):
        assert any("cache-to" in e for e in errors_for(old, new))
    for old, new in (
        ("-${{ github.run_id }}-${{ github.run_attempt }}", ""),
        ("-${{ github.run_attempt }}", "-1"),
        ("CACHE_REF: ghcr.io", "# CACHE_REF: ghcr.io"),
        ('--ref "${CACHE_REF}"', "--ref old"),
    ):
        assert any("CACHE_REF" in e for e in errors_for(old, new))
    # Back to the gha backend, whose 10 GB LRU evicted blobs main's index named.
    assert any(
        "type=gha" in e
        for e in errors_for(
            "cache-from: type=registry,ref=ghcr.io/ray-manaloto/dotfiles-v2-buildcache:${{ matrix.scope }}",
            "cache-from: type=gha,scope=${{ matrix.scope }}",
        )
    )
    # A reader that can write, or a second writer.
    assert any(
        "exactly once" in e
        for e in errors_for(
            "      packages: read # pull the GHCR layer cache while the package is private\n",
            "      packages: write\n",
        )
    )
    # A reader that exports, or an exporter that runs on PRs.
    assert any(
        "IMAGE_CACHE_EXPORT: 'false'" in e
        for e in errors_for(
            "      IMAGE_CACHE_EXPORT: 'false'", "      IMAGE_CACHE_EXPORT: 'true'"
        )
    )
    assert any(
        "must run only on" in e
        for e in errors_for(
            " && github.ref == 'refs/heads/main' && inputs.cache_export)) }}",
            " && inputs.cache_export)) }}",
        )
    )
    assert any(
        "mode=max" in e
        for e in errors_for(",mode=max,image-manifest", ",mode=min,image-manifest")
    )
    # A removed or renamed build step fails closed.
    wf.write_text("jobs: {}\n", encoding="utf-8")
    assert doc_mod.check_image_build_cache(tmp_path) == [
        "image-build-cache: expected exactly one `- name: Build docker/ubuntu/Dockerfile` step in ci.yml, found 0"
    ]


def test_ci_health_contract_rejects_a_writable_health_job(tmp_path: Path) -> None:
    doc_mod = _load_task_module("doctor_checks")
    repo_root = Path(__file__).resolve().parents[1]
    assert doc_mod.check_ci_health_contract(repo_root) == []
    base = "unix/home/.config/mise/assets/ci-health/baseline.json"
    live_wf = (repo_root / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    old = "      actions: read # one jobs-API read of this run\n"
    assert old in live_wf
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / base).parent.mkdir(parents=True)
    (tmp_path / base).write_text((repo_root / base).read_text(encoding="utf-8"))
    # Extra write grants, including the contents and actions scopes, all fail.
    for mutated in (
        live_wf.replace(old, old + "      packages: write\n"),
        live_wf.replace(
            "      actions: read # one jobs-API",
            "      actions: write # one jobs-API",
        ),
        live_wf.replace(old, old + "      contents: write\n"),
    ):
        (tmp_path / ".github/workflows/ci.yml").write_text(mutated, encoding="utf-8")
        assert any(
            "permissions must be exactly" in e
            for e in doc_mod.check_ci_health_contract(tmp_path)
        )
    # A renamed build step silently stops being measured.
    renamed = live_wf.replace(
        "- name: Build docker/ubuntu/Dockerfile",
        "- name: Build docker/ubuntu/Dockerfile now",
    )
    (tmp_path / ".github/workflows/ci.yml").write_text(renamed, encoding="utf-8")
    assert any(
        "exact step name" in e for e in doc_mod.check_ci_health_contract(tmp_path)
    )


def test_claude_permission_drift_missing_settings_fails_when_claude_installed(
    tmp_path, monkeypatch
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    mod = _load_task_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(mod.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(mod.shutil, "which", lambda name: None)
    assert mod.check_claude_permission_drift(repo_root)[0] == []
    (tmp_path / ".local/bin").mkdir(parents=True)
    (tmp_path / ".local/bin/claude").write_text("", encoding="utf-8")
    errors, _ = mod.check_claude_permission_drift(repo_root)
    assert errors and "sanctioned publish allows" in errors[0]


_APT_MIRROR_FILES = (
    "docker/ubuntu/Dockerfile",
    "docker/apt-mirror/Dockerfile",
    "unix/home/.config/mise/assets/container/apt-snapshot.conf",
    "unix/home/.config/mise/assets/container/apt-sources.sh",
    ".github/workflows/apt-mirror.yml",
    ".github/workflows/ci.yml",
)


def test_mirror_digest_masks_only_action_and_mise_pins() -> None:
    digest = _load_task_module("doctor_checks")._normalized_digest
    step = f"        uses: jdx/mise-action@{'a' * 40} # v1\n        with:\n          version: 2026.1.1"
    bumped = step.replace("a" * 40, "b" * 40).replace("# v1", "# v2")
    assert digest(step) == digest(bumped.replace("2026.1.1", "2026.2.1"))
    for ref in ("main", "v1", "<sha>"):
        assert digest(step) != digest(step.replace("a" * 40 + " # v1", ref))
    other = step.replace("jdx/", "other/")
    assert digest(step) != digest(other)
    assert digest(other) != digest(other.replace("2026.1.1", "2026.2.1"))
    assert digest(step) != digest(step.replace("2026.1.1", "latest"))


def test_apt_mirror_pin_guards_hermetic_apt(tmp_path: Path) -> None:
    """G26/D87: the mirror pin follows APT::Snapshot, every apt RUN uses it, publish checks privacy."""
    doc_mod = _load_task_module("doctor_checks")
    repo_root = Path(__file__).resolve().parents[1]
    live = {
        rel: (repo_root / rel).read_text(encoding="utf-8") for rel in _APT_MIRROR_FILES
    }
    snap_match = re.search(r'APT::Snapshot "([^"]+)"', live[_APT_MIRROR_FILES[2]])
    assert snap_match is not None
    snap = snap_match.group(1)
    pinned = f"ghcr.io/ray-manaloto/dotfiles-v2-apt-mirror:{snap}@sha256:{'ab' * 32}"
    live["docker/ubuntu/Dockerfile"] = re.sub(
        r"^ARG APT_MIRROR_IMAGE=\S+$",
        f"ARG APT_MIRROR_IMAGE={pinned}",
        live["docker/ubuntu/Dockerfile"],
        flags=re.MULTILINE,
    )

    def errors_for(rel: str = "", old: str = "", new: str = "") -> list[str]:
        for name, text in live.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if name == rel:
                assert old in text, old
                text = text.replace(old, new)
            path.write_text(text, encoding="utf-8")
        return doc_mod.check_apt_mirror_pin(tmp_path)

    assert errors_for() == []
    df = "docker/ubuntu/Dockerfile"
    # A mirror for another snapshot, a floating tag, or the placeholder digest.
    assert any(
        "!= APT::Snapshot" in e
        for e in errors_for(df, f":{snap}@", ":20200101T000000Z@")
    )
    assert any("<64 hex>" in e for e in errors_for(df, f"@sha256:{'ab' * 32}", ""))
    assert any("placeholder" in e for e in errors_for(df, "ab" * 32, "0" * 64))
    # PR #545 bot findings: the mount only as text after the flags, a FROM-looking heredoc line
    # that would split the stage, and an unpinned base-image FROM.
    mount = "RUN --mount=type=bind,from=apt-mirror,target=/mirror \\\n    --mount=type=cache,id=apt-cache-llvm"
    assert any(
        "as a RUN flag" in e
        for e in errors_for(
            df,
            mount,
            "RUN --mount=type=cache,id=apt-cache-llvm \\\n    echo --mount=type=bind,from=apt-mirror,target=/mirror; \\\n",
        )
    )
    base = "FROM ubuntu:26.10@sha256:29ac5e68db830ab61b7d77c1ffdb78c73f0631de88a5d77bf4399868f64f38dd AS development"
    heredoc = base + "\nRUN <<'EOF'\nFROM scratch\napt-get install -y curl\nEOF"
    assert any("bind-mount" in e for e in errors_for(df, base, heredoc))
    # Round 5: a here-string or a shift is not a heredoc, so later stages are still split and checked.
    for opener in (
        "RUN cat <<<foo",
        "RUN echo $((1<<n))",
        "RUN <<-EOF\n\tFROM x\n\tEOF",
    ):
        stages = doc_mod._dockerfile_stages(
            f"FROM a AS x\n{opener}\nFROM b AS y\nRUN apt-get install z\n"
        )
        assert [n for n, _ in stages] == ["x", "y"], opener
    for unpinned in (
        "FROM ubuntu:26.10 AS development",
        "FROM --platform=$BUILDPLATFORM ubuntu AS development",
        "FROM docker.io/library/ubuntu:26.10 AS development",
    ):
        assert any("not digest-pinned" in e for e in errors_for(df, base, unpinned)), (
            unpinned
        )
    # An apt RUN without the mirror mount, without apt-sources.sh, or without --final.
    assert any(
        "bind-mount" in e
        for e in errors_for(df, mount, "RUN --mount=type=cache,id=apt-cache-llvm")
    )
    assert any(
        "select the source" in e
        for e in errors_for(
            df,
            "&& bash /tmp/apt/apt-sources.sh /tmp/apt/apt-snapshot.conf /mirror >/dev/null \\\n",
            "",
        )
    )
    assert any(
        "--final" in e
        for e in errors_for(
            df,
            "&& bash /tmp/apt/apt-sources.sh --final /tmp/apt/apt-snapshot.conf >/dev/null \\\n",
            "",
        )
    )
    # The capture must run on the same base image as the build.
    assert any(
        "docker/apt-mirror/Dockerfile ubuntu" in e
        for e in errors_for(
            "docker/apt-mirror/Dockerfile",
            "ubuntu:26.10@sha256:29ac",
            "ubuntu:26.10@sha256:39ac",
        )
    )
    # Any package-manager RUN counts, whatever its options, case or heredoc form.
    for extra in (
        "RUN apt-get -o Acquire::Retries=3 install -y make\n",
        "run apt install make\n",
        "RUN apt-get dist-upgrade -y\n",
        "RUN dpkg -i /tmp/x.deb\n",
        "RUN <<EOF\nset -e\napt-get install -y make\nEOF\n",
    ):
        assert any(
            "stage apt-mirror apt RUN must bind-mount" in e or "bind-mount" in e
            for e in errors_for(
                df,
                "FROM ${APT_MIRROR_IMAGE} AS apt-mirror\n",
                "FROM ${APT_MIRROR_IMAGE} AS apt-mirror\n" + extra,
            )
        ), extra
    # Mentions of apt that fetch nothing (paths, cache ids, dpkg queries) do not count.
    assert (
        errors_for(
            df,
            "FROM ${APT_MIRROR_IMAGE} AS apt-mirror\n",
            "FROM ${APT_MIRROR_IMAGE} AS apt-mirror\n"
            "RUN --mount=type=cache,id=apt-x,target=/var/cache/apt "
            "dpkg --print-architecture && ls /etc/apt/apt.conf.d\n",
        )
        == []
    )
    # The publisher checks the package is private in a step before and a step after the push.
    wf = ".github/workflows/apt-mirror.yml"
    head, after = live[wf].split("push=true", 1)
    assert "--expect private" in after
    want = "a step before and a step after the push"
    assert any(
        want in e
        for e in errors_for(
            wf, after, after.replace("--expect private", "--expect public")
        )
    )
    before_run = "run: python3 -I -B tasks/py/ghcr_visibility.py"
    assert before_run in head
    assert any(want in e for e in errors_for(wf, before_run, "# " + before_run))
    # ...the after-check runs with always(), and neither check may be skipped or ignored.
    always = "if: ${{ always() && steps.push.conclusion != 'skipped' }}"
    assert any("always()" in e for e in errors_for(wf, always, "if: ${{ success() }}"))
    assert any(
        "continue on error" in e
        for e in errors_for(wf, always, always + "\n        continue-on-error: true")
    )
    # apt-sources.sh keeps the single pinned stanza and the --print-uris regression check.
    src = "unix/home/.config/mise/assets/container/apt-sources.sh"
    assert any(
        "Snapshot: no" in e for e in errors_for(src, "Snapshot: no", "Snapshot: yes")
    )
    # Only fork pull requests may fall back to the snapshot.
    ci = ".github/workflows/ci.yml"
    for old, new in (
        ("policy=require", "policy=fallback"),
        ("head.repo.full_name != github.repository", "head.repo.full_name != ''"),
        ('--policy "${policy}"', "--policy fallback"),
    ):
        assert any("only forks fall back" in e for e in errors_for(ci, old, new)), old
    # Round-2 bypasses: the publish job and the resolve step are pinned whole (normalized sha256).
    vis = 'tasks/py/ghcr_visibility.py visibility --package "${MIRROR_PACKAGE}" --expect private'
    for rel, old, new in (
        (wf, vis + "\n", vis + " || true\n"),  # swallow the before-push check
        (wf, "    name: Publish\n", "    name: Publish\n    if: false\n"),
        (
            wf,
            "    name: Publish\n",
            "    name: Publish\n    continue-on-error: true\n",
        ),
        (
            ci,
            'if [[ "${FORK}" == true ]]; then policy=fallback; fi\n',
            'if [[ "${FORK}" == true ]]; then policy=fallback; fi\n          policy=fallback\n',
        ),
        (ci, '--policy "${policy}")"', '--policy "${policy}" || echo scratch)"'),
    ):
        assert any(
            "changed (normalized sha256" in e for e in errors_for(rel, old, new)
        ), new
    # Round 3: the whole workflow is pinned (triggers, permissions, env), and so is the CI build step.
    pkg = "  MIRROR_PACKAGE: ghcr.io/ray-manaloto/dotfiles-v2-apt-mirror\n"
    for rel, old, new in (
        (wf, "on:\n", "on:\n  push:\n"),
        (wf, "permissions: {}\n", "permissions: write-all\n"),
        (
            wf,
            pkg,
            "  # MIRROR_PACKAGE: ghcr.io/ray-manaloto/dotfiles-v2-apt-mirror\n  MIRROR_PACKAGE: ghcr.io/x/y\n",
        ),
        (
            ci,
            "build-args: APT_MIRROR_IMAGE=${{ steps.apt-mirror.outputs.image }}\n",
            "build-args: APT_MIRROR_IMAGE=${{ steps.apt-mirror.outputs.image }}\n            APT_MIRROR_IMAGE=scratch\n",
        ),
    ):
        assert any(
            "changed (normalized sha256" in e for e in errors_for(rel, old, new)
        ), new
    # Comments are not part of the pinned text.
    assert (
        errors_for(wf, "    name: Publish\n", "    name: Publish\n    # a note\n") == []
    )
    # ONBUILD, exec form, and a comment inside a continuation still count as apt RUNs.
    for extra in (
        "ONBUILD RUN apt-get install -y make\n",
        'RUN ["apt-get", "install", "-y", "make"]\n',
        "RUN echo hi \\\n    # c\n    && apt-get install -y curl\n",
    ):
        assert any(
            "bind-mount" in e
            for e in errors_for(
                df,
                "FROM ${APT_MIRROR_IMAGE} AS apt-mirror\n",
                "FROM ${APT_MIRROR_IMAGE} AS apt-mirror\n" + extra,
            )
        ), extra


@pytest.mark.parametrize("allow", [None, "Bash(mise run pr:ship *)", [1, 2]])
def test_claude_permission_drift_reports_a_malformed_managed_allow(
    tmp_path, allow
) -> None:
    mod = _load_task_module("doctor_checks")
    managed = tmp_path / "unix/home/.config/mise/assets/claude/settings-common.json"
    managed.parent.mkdir(parents=True)
    managed.write_text(json.dumps({"permissions": {"allow": allow}}), encoding="utf-8")
    errors, _ = mod.check_claude_permission_drift(tmp_path)
    assert errors and all("claude-permission-drift" in e for e in errors)


def test_claude_permission_splitter_sees_command_substitution_and_line_joins() -> None:
    lib = _load_task_module("claude_permission_corpus")

    def starts(command: str) -> bool:
        return any(p.startswith("git push origin x") for p in lib._split(command))

    assert starts('echo "$(true; git push origin x)"')
    assert starts("echo `true; git push origin x`")
    assert starts("echo $(git push origin x)")  # a single command, no operator inside
    assert starts("echo `git push origin x`")
    assert starts("cat <(git push origin x)")
    assert starts("git \\\npush origin x")
    assert lib._split("echo '$x' && git push origin x")[-1] == "git push origin x"
    assert not starts("echo '$(git push origin x)'")  # single quotes do not expand
    assert lib._split("echo $((1+2))") == [
        "echo $((1+2))"
    ]  # arithmetic is not a command
    assert (
        lib._split("a=$(git push x)")[0] == "a=$(git push x)"
    )  # parens of a substitution stay


def test_claude_permission_substitution_in_assignment_stays_one_word() -> None:
    lib = _load_task_module("claude_permission_corpus")
    assert lib._strip_wrappers("A=$(echo hi) git push o") == "git push o"
    assert lib._strip_wrappers("env A=`date +%s` git push o") == "git push o"
    perms = {"deny": ["Bash(git push *)"], "allow": [], "ask": []}
    assert lib.verdict(perms, "A=$(echo hi) git push origin topic") == "deny"


def test_claude_permission_splitter_keeps_redirections_whole() -> None:
    lib = _load_task_module("claude_permission_corpus")
    for command in (
        "git status 2>&1",
        "git status >&2",
        "git status <&3",
        "git status &> /dev/null",
        "git status 2>&1 | cat",
    ):
        assert lib._split(command)[0] == command.split(" |")[0], command
    assert lib._split("git status >&2 && git push x") == [
        "git status >&2",
        "git push x",
    ]
    assert lib._split("sleep 1 & git push x") == ["sleep 1", "git push x"]


def test_claude_permission_strip_wrappers_reads_quoted_assignments() -> None:
    lib = _load_task_module("claude_permission_corpus")
    assert (
        lib._strip_wrappers("A=\"x y\" B='p q' git push origin x")
        == "git push origin x"
    )
    assert lib._strip_wrappers('env A="x y" git push o t') == "git push o t"
    assert lib._strip_wrappers('git commit -m "a  b"') == 'git commit -m "a  b"'
    assert (
        lib.verdict(
            {"deny": ["Bash(git push *)"], "allow": [], "ask": []},
            'GIT_AUTHOR_NAME="a b" git push origin topic',
        )
        == "deny"
    )


def test_every_sanctioned_allow_has_a_sample_command() -> None:
    lib = _load_task_module("claude_permission_corpus")
    for rule in lib.SANCTIONED_ALLOWS:
        assert any(
            lib.rule_matches(rule, sample) for sample in lib.SANCTIONED_SAMPLES
        ), rule


def test_claude_permission_lists_are_typed_and_unique() -> None:
    lib = _load_task_module("claude_permission_corpus")
    assert (
        lib.permission_list_errors("l", {"allow": ["a"], "ask": [], "deny": ["b"]})
        == []
    )
    assert lib.permission_list_errors("l", {}) == []
    # JSON null is a malformed list, not an absent one.
    null = lib.permission_list_errors("l", {"allow": None, "deny": None})
    assert any("permissions.allow must be a list" in e for e in null)
    assert any("permissions.deny must be a list" in e for e in null)
    errors = lib.permission_list_errors(
        "l", {"allow": "Bash(x)", "ask": [1, " "], "deny": ["a", "a"]}
    )
    assert any("permissions.allow must be a list" in e for e in errors)
    assert any("permissions.ask holds 2 entries" in e for e in errors)
    assert any("permissions.deny repeats 'a'" in e for e in errors)
    live = {"permissions": {"allow": ["x", "x"], "deny": [{}]}}
    got = lib.live_drift_errors("l", live, {"allow": [], "deny": []})
    assert any("repeats 'x'" in e and "claude-permission-drift" in e for e in got)


def test_live_drift_rejects_a_leftover_retired_publish_allow() -> None:
    lib = _load_task_module("claude_permission_corpus")
    common = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "unix/home/.config/mise/assets/claude/settings-common.json"
        ).read_text()
    )["permissions"]
    assert lib.live_drift_errors("l", {"permissions": common}, common) == []
    stale = {**common, "allow": [*common.get("allow", []), "Bash(mise run pr:ship *)"]}
    errors = lib.live_drift_errors("l", {"permissions": stale}, common)
    assert any("retired publish form `mise run pr:ship" in e for e in errors)
    overridden = {**stale, "ask": [*common.get("ask", []), "Bash(mise run pr:ship *)"]}
    assert lib.live_drift_errors("l", {"permissions": overridden}, common) == []


def test_pc_host_layers_reject_unscoped_toolchain_pins() -> None:
    """D120: a compiler pin in a layer the minimal pc host reads must be macOS-only."""
    doc_mod = _load_task_module("doctor_checks")
    pin = "packslip:github.com/ray-manaloto/toolchains/clang-p2996"
    check = doc_mod._pc_host_toolchain_pins
    bad = {"tools": {pin: {"version": "1"}}}
    assert check("x/config.linux.toml", "config.linux.toml", bad)
    both = {"tools": {pin: {"version": "1", "os": ["macos/arm64", "linux/amd64"]}}}
    assert check("x/config.toml", "config.toml", both)
    assert check("x/config.pc.toml", "config.pc.toml", {"tools": {"gcc": "16"}})
    mac_only = {"tools": {pin: {"version": "1", "os": ["macos/arm64"]}}}
    assert check("x/config.toml", "config.toml", mac_only) == []
    # Container layers may carry the pin: pc never reads them.
    assert check("x/config.container.toml", "config.container.toml", bad) == []
    assert check("x/config.toml", "config.toml", {"tools": {"jq": "1"}}) == []
