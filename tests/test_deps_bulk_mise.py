"""Tests for mise discovery isolation and per-environment application."""

from __future__ import annotations

import importlib.util
import json
import os
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "deps_bulk_mise", REPO / "tasks/py/deps_bulk_mise.py"
)
assert SPEC is not None and SPEC.loader is not None
deps_bulk_mise = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deps_bulk_mise)


def _fixture_root(tmp_path: Path) -> Path:
    config_dir = tmp_path / deps_bulk_mise.CONFIG_RELATIVE
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text('[tools]\npython = "3.14.0"\n')
    (config_dir / "config.pc.toml").write_text('[tools]\nruff = "0.14.0"\n')
    (config_dir / "mise.pc.lock").write_text("lockfile_version = 5\n")
    return tmp_path


def _fake_mise(tmp_path: Path) -> Path:
    executable = tmp_path / "mise-fake"
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        "if sys.argv[1] == 'outdated':\n"
        "    pathlib.Path(__file__ + '.capture').write_text(json.dumps({'home': os.environ['HOME'], 'data': os.environ['MISE_DATA_DIR'], 'auto_install': os.environ['MISE_AUTO_INSTALL']}))\n"
        "    if os.environ.get('MISE_ENV') == 'pc':\n"
        "        print('temporary lookup failure', file=sys.stderr); raise SystemExit(5)\n"
        "    latest = '3.15.0' if '--bump' in sys.argv else '3.14.2'\n"
        "    print(json.dumps({'python': {'requested': '3.14.0', 'current': '3.14.0', 'latest': latest, 'bump': '3.15.0' if '--bump' in sys.argv else None, 'source': {'path': str(pathlib.Path.cwd() / 'config.toml')}}}))\n"
        "elif sys.argv[1] == 'config':\n"
        "    import re\n"
        "    config = pathlib.Path(sys.argv[sys.argv.index('--file') + 1])\n"
        "    key, version = sys.argv[-2:]\n"
        "    tool_key = key.removeprefix('tools.').split('.', 1)[0]\n"
        "    tool = json.loads(tool_key)\n"
        "    content = config.read_text()\n"
        "    if key.endswith('.version'):\n"
        "        content = re.sub(r'(?<=version = )\\\"[^\\\"]*\\\"', '\\\"' + version + '\\\"', content, count=1)\n"
        "    else:\n"
        "        content = re.sub(r'(?m)^(' + re.escape(tool) + r'\\s*=\\s*)[^\\n]+$', lambda m: m.group(1) + '\\\"' + version + '\\\"', content)\n"
        "    config.write_text(content)\n"
        "elif sys.argv[1] == 'lock':\n"
        "    import re\n"
        "    tool, version = sys.argv[-1].rsplit('@', 1)\n"
        "    tool = tool.removeprefix('pypi:')\n"
        "    config_name = 'config.' + os.environ['MISE_ENV'] + '.toml' if os.environ.get('MISE_ENV') else 'config.toml'\n"
        "    config = pathlib.Path.cwd() / config_name\n"
        "    content = config.read_text()\n"
        "    content = re.sub(r'(?m)^(' + re.escape(tool) + r'\\s*=\\s*)[^\\n]+$', lambda m: m.group(1) + '\\\"' + version + '\\\"', content)\n"
        "    config.write_text(content)\n"
        "    lock_name = 'mise.' + os.environ['MISE_ENV'] + '.lock' if os.environ.get('MISE_ENV') else 'mise.lock'\n"
        "    prior = pathlib.Path.cwd() / lock_name\n"
        "    prior_content = prior.read_text() if prior.exists() else ''\n"
        "    prior_content = re.sub(r'(?ms)^\\[tools\\.' + re.escape(tool) + r'\\]\\n.*?(?=^\\[|\\Z)', '', prior_content)\n"
        "    lock_content = prior_content.rstrip() + ('\\n\\n' if prior_content.strip() else '') + '[tools.' + tool + ']\\nversion = \\\"' + version + '\\\"\\n'\n"
        "    if pathlib.Path(__file__ + '.collateral').exists(): lock_content += '[tools.ruff]\\nversion = \\\"0.15.0\\\"\\n'\n"
        "    (pathlib.Path.cwd() / lock_name).write_text(lock_content)\n"
        "    pathlib.Path(__file__ + '.capture').write_text(json.dumps({'argv': sys.argv[1:], 'env': dict(os.environ)}))\n"
        "else:\n"
        "    config_name = 'config.' + os.environ['MISE_ENV'] + '.toml' if os.environ.get('MISE_ENV') else 'config.toml'\n"
        "    config = pathlib.Path.cwd() / config_name; config.write_text(config.read_text() + '# isolated update\\n')\n"
        "    pathlib.Path(__file__ + '.capture').write_text(json.dumps({'argv': sys.argv[1:], 'env': dict(os.environ)}))\n"
    )
    executable.chmod(0o755)
    return executable


def test_discovery_isolates_environment_and_keeps_successes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _fixture_root(tmp_path)
    fake = _fake_mise(tmp_path)
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path / "must-not-be-used"))

    rows = deps_bulk_mise.discover(root, str(fake))

    candidates = [row for row in rows if row["status"] == "candidate"]
    errors = [row for row in rows if row["status"] == "error"]
    assert [(row["environment"], row["candidate_kind"]) for row in candidates] == [
        ("", "in-range"),
        ("", "bump"),
    ]
    assert candidates[0]["new"] == "3.14.2"
    assert candidates[0]["major"] is False
    assert candidates[0]["requires_bump"] is False
    assert candidates[1]["new"] == "3.15.0"
    assert candidates[1]["major"] is False
    assert candidates[1]["requires_bump"] is True
    assert candidates[0]["location"] == "unix/home/.config/mise/config.toml"
    assert [row["environment"] for row in errors] == ["pc"]
    assert "exited 5" in errors[0]["reason"]
    isolated = json.loads(fake.with_suffix(fake.suffix + ".capture").read_text())
    assert isolated["home"] != str(Path.home())
    assert isolated["data"] != str(tmp_path / "must-not-be-used")
    assert isolated["auto_install"] == "0"


def test_apply_uses_env_and_major_flag_in_disposable_checkout(tmp_path: Path) -> None:
    fake = _fake_mise(tmp_path)
    root = _fixture_root(tmp_path)
    row = {
        "source": "mise-tool",
        "status": "candidate",
        "name": "ruff",
        "old": "0.14.0",
        "new": "0.15.0",
        "environment": "pc",
        "location": "unix/home/.config/mise/config.pc.toml",
        "requires_bump": True,
    }

    deps_bulk_mise.apply(root, row, str(fake))

    captured = json.loads(fake.with_suffix(fake.suffix + ".capture").read_text())
    assert captured["argv"] == ["lock", "--global", "ruff@0.15.0"]
    assert captured["env"]["MISE_ENV"] == "pc"
    assert captured["env"]["MISE_DATA_DIR"] != str(Path.home() / ".local/share/mise")
    assert captured["env"]["MISE_AUTO_INSTALL"] == "0"
    assert captured["env"]["HOME"] != str(Path.home())
    assert (
        (tmp_path / deps_bulk_mise.CONFIG_RELATIVE / "config.pc.toml")
        .read_text()
        .endswith('ruff = "0.15.0"\n')
    )
    assert (
        "# isolated update"
        not in (tmp_path / deps_bulk_mise.CONFIG_RELATIVE / "config.toml").read_text()
    )


def test_apply_rejects_error_rows(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="successful mise-tool candidate"):
        deps_bulk_mise.apply(
            tmp_path,
            {"source": "mise-tool", "status": "error", "name": "mise"},
            "mise",
        )


def test_config_set_preserves_tool_options(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        '[tools]\nfnox = { version = "1.50.0", workflow = "release.yml" }\n'
    )
    fake = _fake_mise(tmp_path)

    deps_bulk_mise._set_tool_request(
        str(fake), config, "fnox", "1.51.0", "1.50.0", {"PATH": os.environ["PATH"]}
    )

    parsed = tomllib.loads(config.read_text())
    assert parsed["tools"]["fnox"] == {
        "version": "1.51.0",
        "workflow": "release.yml",
    }


def test_relock_updates_selected_tools_in_isolated_environment(tmp_path: Path) -> None:
    root = _fixture_root(tmp_path)
    fake = _fake_mise(tmp_path)
    config_dir = root / deps_bulk_mise.CONFIG_RELATIVE
    (config_dir / "config.toml").write_text('[tools]\npython = "3.14.2"\n')
    (config_dir / "config.pc.toml").write_text('[tools]\nruff = "0.14.2"\n')
    (config_dir / "mise.pc.lock").write_text('[tools.python]\nversion = "3.14.0"\n')

    deps_bulk_mise.relock(
        root,
        [
            {
                "source": "mise-tool",
                "status": "selected",
                "name": "python",
                "new": "3.14.2",
                "environment": "",
                "location": "unix/home/.config/mise/config.toml",
            },
            {
                "source": "mise-tool",
                "status": "selected",
                "name": "ruff",
                "new": "0.14.2",
                "environment": "pc",
                "location": "unix/home/.config/mise/config.pc.toml",
            },
        ],
        str(fake),
    )

    assert (
        '[tools.python]\nversion = "3.14.2"\n' in (config_dir / "mise.lock").read_text()
    )
    pc_lock = (config_dir / "mise.pc.lock").read_text()
    assert '[tools.python]\nversion = "3.14.2"\n' in pc_lock
    assert '[tools.ruff]\nversion = "0.14.2"\n' in pc_lock
    captured = json.loads(fake.with_suffix(fake.suffix + ".capture").read_text())
    assert captured["env"]["MISE_DATA_DIR"] != str(Path.home() / ".local/share/mise")
    assert captured["env"]["MISE_AUTO_INSTALL"] == "0"


def test_relock_rejects_unselected_lock_changes(tmp_path: Path) -> None:
    root = _fixture_root(tmp_path)
    fake = _fake_mise(tmp_path)
    fake.with_suffix(fake.suffix + ".collateral").touch()

    with pytest.raises(RuntimeError, match="unselected tools"):
        deps_bulk_mise.relock(
            root,
            [
                {
                    "source": "mise-tool",
                    "status": "selected",
                    "name": "python",
                    "new": "3.14.2",
                }
            ],
            str(fake),
        )
