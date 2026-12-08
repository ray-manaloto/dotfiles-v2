"""Tests for mise discovery isolation and per-environment application."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import tomllib
from pathlib import Path

import pytest
from tasks_py_loader import load_module

deps_bulk_mise = load_module("deps_bulk_mise")
deps_bulk_mise_inventory = load_module("deps_bulk_mise_inventory")


def _fixture_root(tmp_path: Path) -> Path:
    config_dir = tmp_path / deps_bulk_mise.CONFIG_RELATIVE
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text('[tools]\npython = "3.14.0"\n')
    (config_dir / "config.pc.toml").write_text('[tools]\nruff = "0.14.0"\n')
    (config_dir / "mise.pc.lock").write_text("lockfile_version = 5\n")
    return tmp_path


def test_global_fragment_locations_and_config_precedence(tmp_path: Path) -> None:
    config_dir = tmp_path / "mise"
    (config_dir / "conf.d" / "10-runtime").mkdir(parents=True)
    (config_dir / "conf.d" / "20-overrides").mkdir(parents=True)
    paths = {
        Path("conf.d/10-runtime/mise.toml"): b'[tools]\npython = "3.14"\n',
        Path("conf.d/20-overrides/mise.toml"): b'[tools]\nruff = "0.14"\n',
        Path("config.toml"): b'[tools]\npython = "3.15"\n',
        Path("config.pc.toml"): b'[tools]\npython = "3.13"\n',
    }
    for relative, content in paths.items():
        destination = config_dir / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)

    assert deps_bulk_mise._effective_config_path(config_dir, "", "python") == (
        config_dir / "config.toml"
    )
    assert deps_bulk_mise._effective_config_path(config_dir, "pc", "python") == (
        config_dir / "config.pc.toml"
    )
    assert deps_bulk_mise._config_relative_for_row(
        {
            "location": str(
                deps_bulk_mise.CONFIG_RELATIVE / "conf.d/10-runtime/mise.toml"
            )
        }
    ) == Path("conf.d/10-runtime/mise.toml")
    assert deps_bulk_mise._managed_config_files(config_dir).keys() >= paths.keys()


def test_effective_global_config_anchors_base_config_to_config_directory(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    config_dir = root / deps_bulk_mise.CONFIG_RELATIVE
    (config_dir / "conf.d").mkdir(parents=True)
    nested = config_dir / "conf.d" / "config.toml"
    nested.write_text('[tools]\nruff = "0.14"\n')
    with pytest.raises(RuntimeError, match="no global mise config found"):
        deps_bulk_mise._effective_global_config_path(config_dir, [nested], "python")


def test_global_config_validation_ignores_hidden_and_rejects_role_fragments(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "mise"
    fragments = config_dir / "conf.d"
    (fragments / ".hidden-topic").mkdir(parents=True)
    (fragments / ".hidden-topic" / "mise.toml").write_text('[tools]\npython = "3.14"\n')
    hidden_fragment = fragments / ".hidden.toml"
    hidden_fragment.write_text('[tools]\npython = "3.14"\n')
    hidden_paths = deps_bulk_mise._validated_global_config_paths(config_dir)
    assert not any(path.name == ".hidden.toml" for path in hidden_paths)
    assert not any(path.parent.name == ".hidden-topic" for path in hidden_paths)

    hidden_fragment.unlink()
    (fragments / "topic").mkdir()
    (fragments / "topic" / "mise.pc.toml").write_text('[tools]\npython = "3.15"\n')
    with pytest.raises(ValueError, match="environment-specific mise fragments"):
        deps_bulk_mise._validated_global_config_paths(config_dir, environments=True)


def test_discover_returns_structured_error_for_effective_config_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _fixture_root(tmp_path)
    config_dir = root / deps_bulk_mise.CONFIG_RELATIVE
    (config_dir / "config.toml").write_text("[tools\n")

    def outdated(command, **kwargs):
        payload = {
            "python": {
                "requested": "3.14.0",
                "current": "3.14.0",
                "latest": "3.14.2",
            }
        }
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr(deps_bulk_mise.cancellation, "run", outdated)
    rows = deps_bulk_mise.discover(root, "mise")
    failures = [row for row in rows if row.get("status") == "error"]

    assert {row["environment"] for row in failures if row["name"] == "mise"} >= {
        "",
        "pc",
    }
    assert all(isinstance(row.get("reason"), str) and row["reason"] for row in failures)


def test_relock_rejects_malformed_environment_tools_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _fixture_root(tmp_path)
    config_dir = root / deps_bulk_mise.CONFIG_RELATIVE
    (config_dir / "config.toml").write_text('[tools]\npython = "3.14"\n')
    (config_dir / "config.pc.toml").write_text('tools = "python"\n')
    monkeypatch.setattr(deps_bulk_mise, "_lock_owners", lambda *_: {"pc"})

    with pytest.raises(
        RuntimeError, match=r"malformed tools table in config\.pc\.toml"
    ):
        deps_bulk_mise.relock(
            root,
            [
                {
                    "source": "mise-tool",
                    "status": "selected",
                    "name": "python",
                    "old": "3.14",
                    "new": "3.14.2",
                    "environment": "",
                    "location": "unix/home/.config/mise/config.toml",
                }
            ],
            "must-not-run",
        )


def test_lock_config_resolution_respects_fragment_and_environment_owner() -> None:
    files = {
        Path("conf.d/10-runtime/mise.toml"): b'[tools]\npython = "3.14"\n',
        Path("config.toml"): b'[tools]\nruff = "0.14"\n',
        Path("config.pc.toml"): b'[tools]\npython = "3.15"\n',
    }

    assert deps_bulk_mise._config_for_lock(Path("mise.lock"), files, "python") == Path(
        "conf.d/10-runtime/mise.toml"
    )
    assert deps_bulk_mise._config_for_lock(
        Path("mise.pc.lock"), files, "python"
    ) == Path("config.pc.toml")


def test_discover_apply_and_relock_update_global_fragment_owner(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    config_dir = root / deps_bulk_mise.CONFIG_RELATIVE
    fragment = config_dir / "conf.d" / "10-runtime" / "mise.toml"
    fragment.parent.mkdir(parents=True)
    fragment.write_text('[tools]\npython = "3.14.0"\n')
    (config_dir / "config.toml").write_text("[settings]\nauto_install = false\n")
    fake = _fake_mise(tmp_path)
    rows = deps_bulk_mise.discover(root, str(fake))
    row = next(
        row
        for row in rows
        if row.get("name") == "python" and row.get("candidate_kind") == "bump"
    )
    assert row["location"].endswith("conf.d/10-runtime/mise.toml")
    row["status"] = "selected"

    deps_bulk_mise.apply(root, row, str(fake))
    deps_bulk_mise.relock(root, [row], str(fake))

    assert 'python = "3.15.0"' in fragment.read_text()
    assert "python" not in (config_dir / "config.toml").read_text()
    lock_entry = tomllib.loads((config_dir / "mise.lock").read_text())["tools"][
        "python"
    ]
    if isinstance(lock_entry, list):
        lock_entry = lock_entry[0]
    assert lock_entry["version"] == "3.15.0"


def test_global_config_path_guard_rejects_hidden_and_linked_fragments(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "mise"
    (config_dir / "conf.d").mkdir(parents=True)
    assert not deps_bulk_mise._is_global_config_relative(Path("conf.d/.hidden.toml"))
    assert not deps_bulk_mise._is_global_config_relative(
        Path("conf.d/.hidden/mise.toml")
    )

    (config_dir / "conf.d" / "topic").symlink_to(tmp_path / "missing-topic")
    with pytest.raises(ValueError, match=r"conf.d entry must not be a symlink"):
        deps_bulk_mise._managed_config_files(config_dir)

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    fragment = Path("conf.d/topic/mise.toml")
    with pytest.raises(ValueError, match=r"conf.d entry must not be a symlink"):
        deps_bulk_mise._publish_lock_changes(
            config_dir,
            scratch,
            {fragment: b'[tools]\npython = "3.13"\n'},
            {fragment: b'[tools]\npython = "3.14"\n'},
            {"python": "3.14"},
        )


def test_discover_and_snapshot_accept_toml_named_folder_fragment(
    tmp_path: Path,
) -> None:
    root = _fixture_root(tmp_path)
    config_dir = root / deps_bulk_mise.CONFIG_RELATIVE
    (config_dir / "config.toml").write_text('[tools]\nruff = "0.14.0"\n')
    fragment = Path("conf.d/sdk.toml/mise.toml")
    fragment_path = config_dir / fragment
    fragment_path.parent.mkdir(parents=True)
    fragment_path.write_text('[tools]\npython = "3.14.0"\n')

    managed = deps_bulk_mise._managed_config_files(config_dir)
    rows = deps_bulk_mise.discover(root, str(_fake_mise(tmp_path)))

    assert fragment in managed
    assert (
        deps_bulk_mise._config_relative_for_row(
            {"location": str(deps_bulk_mise.CONFIG_RELATIVE / fragment)}
        )
        == fragment
    )
    assert any(
        row.get("name") == "python"
        and row.get("status") == "candidate"
        and row.get("location", "").endswith("conf.d/sdk.toml/mise.toml")
        for row in rows
    )
    assert not any(
        row.get("name") == "mise inventory" and row.get("status") == "error"
        for row in rows
    )


def test_managed_snapshot_ignores_unrelated_symlink_but_isolation_fails_closed(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    config_dir = root / deps_bulk_mise.CONFIG_RELATIVE
    (config_dir / "conf.d").mkdir(parents=True)
    (config_dir / "config.toml").write_text('[tools]\npython = "3.14.0"\n')
    target = tmp_path / "README-target.md"
    target.write_text("unrelated documentation\n")
    (config_dir / "conf.d" / "README.md").symlink_to(target)

    managed = deps_bulk_mise._managed_config_files(config_dir)
    records = deps_bulk_mise_inventory._inventory(config_dir)

    assert Path("config.toml") in managed
    assert records["\0python"]["request"] == "3.14.0"
    assert not any(
        row.get("name") == "mise inventory" and row.get("status") == "error"
        for row in deps_bulk_mise.discover(root, "must-not-run")
    )
    with pytest.raises(ValueError, match="mise config contains symlinks"):
        deps_bulk_mise._isolated_environment(config_dir, "")


def test_bootstrap_inventory_ignores_unsupported_config_names(tmp_path: Path) -> None:
    config_dir = tmp_path / deps_bulk_mise.CONFIG_RELATIVE
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text(
        '[bootstrap.packages]\n"brew:tailscale" = "1.104.7"\n'
    )
    (config_dir / "config.pc.other.toml").write_text(
        '[bootstrap.packages]\n"brew:unsupported" = "9.99"\n'
    )

    rows = deps_bulk_mise._bootstrap_observations(config_dir)

    assert [row["name"] for row in rows] == ["brew:tailscale"]


def _write_pypi_sidecar(config: Path, relative: str, payload: str) -> str:
    directory = config / relative
    directory.mkdir(parents=True)
    package = relative.split("/")[1].removeprefix("pypi-")
    version = relative.split("/")[-1].split("~", 1)[0]
    (directory / "pyproject.toml").write_text(
        '[project]\nname = "mise-pypi-tool-environment"\n'
        f'dependencies = ["{package}=={version}"]\n'
    )
    lock_path = directory / "uv.lock"
    lock_path.write_text(
        payload
        + '\n[[package]]\nname = "mise-pypi-tool-environment"\n'
        + 'version = "0.0.0"\nsource = { virtual = "." }\n'
        + f'dependencies = [{{ name = "{package}" }}]\n'
        + "\n[package.metadata]\n"
        + f'requires-dist = [{{ name = "{package}", specifier = "=={version}" }}]\n'
        + f'\n[[package]]\nname = "{package}"\nversion = "{version}"\n'
        + 'source = { registry = "https://pypi.org/simple/" }\n'
    )
    digest = hashlib.sha256(lock_path.read_bytes()).hexdigest()
    return f"sha256:{digest}"


def _fake_mise(tmp_path: Path, interpreter: str = sys.executable) -> Path:
    executable = tmp_path / "mise-fake"
    source = tmp_path / "mise-fake.py"
    source.write_text(
        "import json, os, pathlib, sys\n"
        "fake_executable = pathlib.Path(os.environ['DEPS_BULK_FAKE_MISE_PATH'])\n"
        "if sys.argv[1] == 'probe':\n"
        "    print(sys.executable)\n"
        "elif sys.argv[1] == 'outdated':\n"
        "    pathlib.Path(str(fake_executable) + '.capture').write_text(json.dumps({'home': os.environ['HOME'], 'data': os.environ['MISE_DATA_DIR'], 'system_config': os.environ['MISE_SYSTEM_CONFIG_DIR'], 'auto_install': os.environ['MISE_AUTO_INSTALL'], 'https_proxy_present': bool(os.environ.get('HTTPS_PROXY')), 'ca_present': bool(os.environ.get('NODE_EXTRA_CA_CERTS')), 'ssh_agent_present': bool(os.environ.get('SSH_AUTH_SOCK')), 'global_config_present': bool(os.environ.get('GIT_CONFIG_GLOBAL'))}))\n"
        "    if os.environ.get('MISE_ENV') == 'pc':\n"
        "        secret = 'not' + '-a-real-one'\n"
        "        url = 'https://' + 'user:' + secret + '@example.invalid/tool?token=' + secret\n"
        "        print('temporary lookup failure ' + url, file=sys.stderr); raise SystemExit(5)\n"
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
        "    resolved = {'latest': '3.14.2', '3.14': '3.14.2', '3.14.0': '3.14.2', '3': '3.14.2', '3.15': '3.15.0'}.get(version, version)\n"
        "    tool = tool.removeprefix('pypi:')\n"
        "    lock_name = 'mise.' + os.environ['MISE_ENV'] + '.lock' if os.environ.get('MISE_ENV') else 'mise.lock'\n"
        "    prior = pathlib.Path.cwd() / lock_name\n"
        "    prior_content = prior.read_text() if prior.exists() else ''\n"
        "    if not prior_content.strip(): prior_content = 'lockfile_version = 5\\n'\n"
        "    prior_content = re.sub(r'(?ms)^\\[tools\\.' + re.escape(tool) + r'\\]\\n.*?(?=^\\[|\\Z)', '', prior_content)\n"
        "    lock_content = prior_content.rstrip() + ('\\n\\n' if prior_content.strip() else '') + '[tools.' + tool + ']\\nversion = \\\"' + resolved + '\\\"\\n'\n"
        "    if pathlib.Path(str(fake_executable) + '.collateral').exists(): lock_content += '[tools.ruff]\\nversion = \\\"0.15.0\\\"\\n'\n"
        "    (pathlib.Path.cwd() / lock_name).write_text(lock_content)\n"
        "    pathlib.Path(str(fake_executable) + '.capture').write_text(json.dumps({'argv': sys.argv[1:], 'env': dict(os.environ)}))\n"
        "else:\n"
        "    config_name = 'config.' + os.environ['MISE_ENV'] + '.toml' if os.environ.get('MISE_ENV') else 'config.toml'\n"
        "    config = pathlib.Path.cwd() / config_name; config.write_text(config.read_text() + '# isolated update\\n')\n"
        "    pathlib.Path(str(fake_executable) + '.capture').write_text(json.dumps({'argv': sys.argv[1:], 'env': dict(os.environ)}))\n"
    )
    executable.write_text(
        "#!/bin/sh\n"
        f'DEPS_BULK_FAKE_MISE_PATH={shlex.quote(str(executable))} exec {shlex.quote(interpreter)} {shlex.quote(str(source))} "$@"\n'
    )
    executable.chmod(0o755)
    return executable


def test_fake_mise_launcher_handles_interpreter_paths_with_spaces(
    tmp_path: Path,
) -> None:
    interpreter_dir = tmp_path / "python interpreter"
    interpreter_dir.mkdir()
    interpreter = interpreter_dir / "python3"
    interpreter.symlink_to(sys.executable)
    fake_dir = tmp_path / "fake mise"
    fake_dir.mkdir()

    fake = _fake_mise(fake_dir, str(interpreter))
    result = subprocess.run(
        [str(fake), "probe"], capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr
    assert Path(result.stdout.strip()) == interpreter


def test_discover_returns_structured_errors_for_invalid_fragment_symlink(
    tmp_path: Path,
) -> None:
    root = _fixture_root(tmp_path)
    config_dir = root / deps_bulk_mise.CONFIG_RELATIVE
    (config_dir / "conf.d").mkdir()
    (config_dir / "conf.d" / "linked-topic").symlink_to(tmp_path / "missing-topic")

    rows = deps_bulk_mise.discover(root, "must-not-run")

    errors = [row for row in rows if row.get("status") == "error"]
    mise_errors = [row for row in errors if row.get("name") == "mise"]
    assert {row["environment"] for row in mise_errors} >= {"", "pc"}
    assert all(isinstance(row.get("reason"), str) and row["reason"] for row in errors)
    assert all(row["source"] == "mise-tool" for row in errors)
    assert any("symlink" in row["reason"] for row in mise_errors)


def test_discovery_isolates_environment_and_keeps_successes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _fixture_root(tmp_path)
    fake = _fake_mise(tmp_path)
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path / "must-not-be-used"))
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1055")
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", str(tmp_path / "test-ca.pem"))
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "ssh-agent.sock"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "global-gitconfig"))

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
    assert errors[0]["reason"] == "mise outdated exited 5"
    assert "example.invalid" not in errors[0]["reason"]
    assert "token=" not in errors[0]["reason"]
    isolated = json.loads(fake.with_suffix(fake.suffix + ".capture").read_text())
    assert isolated["home"] != str(Path.home())
    assert isolated["data"] != str(tmp_path / "must-not-be-used")
    assert isolated["system_config"] != "/etc/mise"
    assert isolated["auto_install"] == "0"
    assert isolated["https_proxy_present"] is True
    assert isolated["ca_present"] is True
    assert isolated["ssh_agent_present"] is False
    assert isolated["global_config_present"] is False


def test_discovery_keeps_inherited_candidates_seen_only_in_environment_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _fixture_root(tmp_path)

    def outdated(command, **kwargs):
        environment = kwargs["env"].get("MISE_ENV", "")
        bump = "--bump" in command
        latest = "3.15.0" if bump else "3.14.2"
        payload = {
            "python": {
                "requested": "3.14.0",
                "current": "3.14.0",
                "latest": latest,
                "bump": "3.15.0" if bump else None,
                "source": {
                    "path": str(root / deps_bulk_mise.CONFIG_RELATIVE / "config.toml")
                },
            }
        }
        if environment == "pc":
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
        return subprocess.CompletedProcess(command, 0, "{}", "")

    monkeypatch.setattr(deps_bulk_mise.cancellation, "run", outdated)
    rows = deps_bulk_mise.discover(root, "mise")
    candidates = [row for row in rows if row["name"] == "python"]

    assert {(row["environment"], row["candidate_kind"]) for row in candidates} == {
        ("", "in-range"),
        ("", "bump"),
    }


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
        "candidate_kind": "bump",
        "bump_request": "0.15.0",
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


@pytest.mark.parametrize(
    ("selector", "resolved", "candidate_kind", "bump_request", "target"),
    [
        ("latest", "3.14.2", "in-range", "", "latest"),
        ("3.14", "3.14.2", "in-range", "", "3.14"),
        ("3", "3.15.0", "bump", "3.15", "3.15"),
    ],
)
def test_apply_and_relock_preserve_selector_and_lock_resolved_version(
    tmp_path: Path,
    selector: str,
    resolved: str,
    candidate_kind: str,
    bump_request: str,
    target: str,
) -> None:
    root = _fixture_root(tmp_path)
    config_dir = root / deps_bulk_mise.CONFIG_RELATIVE
    (config_dir / "config.toml").write_text(f'[tools]\npython = "{selector}"\n')
    fake = _fake_mise(tmp_path)
    row = {
        "source": "mise-tool",
        "status": "candidate",
        "name": "python",
        "old": selector,
        "new": resolved,
        "config_request": selector,
        "resolved_version": resolved,
        "bump_request": bump_request,
        "candidate_kind": candidate_kind,
        "environment": "",
        "location": "unix/home/.config/mise/config.toml",
    }

    deps_bulk_mise.apply(root, row, str(fake))
    deps_bulk_mise.relock(root, [row], str(fake))

    captured = json.loads(fake.with_suffix(fake.suffix + ".capture").read_text())
    assert captured["argv"] == ["lock", "--global", f"python@{target}"]
    expected_request = selector if candidate_kind == "in-range" else target
    assert (
        tomllib.loads((config_dir / "config.toml").read_text())["tools"]["python"]
        == expected_request
    )
    assert f'version = "{resolved}"' in (config_dir / "mise.lock").read_text()


@pytest.mark.parametrize(
    ("old", "new", "same"),
    [
        ("2026-10-29", "2026-11-30", False),
        ("v4.0.0-50", "4.0.0", False),
        ("v4.0", "4.0.0", True),
        ("v4.0.0", "4.0.0", True),
    ],
)
def test_same_version_keeps_date_and_prerelease_changes_visible(
    old: str, new: str, same: bool
) -> None:
    assert deps_bulk_mise._same_version(old, new) is same


def test_major_policy_treats_date_tags_as_calendar_versions() -> None:
    assert deps_bulk_mise._is_major_version("2026-10-29", "2027-01-05") is False
    assert deps_bulk_mise._is_major_version("unknown-tag", "next-tag") is True


def test_discovery_reports_inherited_request_once_at_config_owner(
    tmp_path: Path,
) -> None:
    root = _fixture_root(tmp_path)
    config_dir = root / deps_bulk_mise.CONFIG_RELATIVE
    (config_dir / "config.toml").write_text('[tools]\npython = "3.14"\n')
    (config_dir / "mise.pc.lock").write_text('[[tools.python]]\nversion = "3.14.0"\n')
    fake = tmp_path / "mise-inherited"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        "bump = '--bump' in sys.argv\n"
        "latest = '3.15.0' if bump else '3.14.2'\n"
        "print(json.dumps({'python': {'requested': '3.14', 'current': '3.14', "
        "'latest': latest, 'bump': '3.15' if bump else None, "
        "'source': {'path': str(pathlib.Path.cwd() / 'config.toml')}}}))\n"
    )
    fake.chmod(0o755)

    rows = deps_bulk_mise.discover(root, str(fake))
    candidates = [row for row in rows if row["name"] == "python"]

    assert [(row["environment"], row["candidate_kind"]) for row in candidates] == [
        ("", "in-range"),
        ("", "bump"),
    ]
    assert all(row["location"].endswith("config.toml") for row in candidates)


def test_discovery_prefers_in_range_when_bump_resolves_to_same_target(
    tmp_path: Path,
) -> None:
    root = _fixture_root(tmp_path)
    fake = tmp_path / "mise-same-target"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if sys.argv[1] == 'outdated':\n"
        " print(json.dumps({'python': {'requested': '3.14.0', 'current': '3.14.0', 'latest': '3.15.0', 'bump': '3.15.0'}}))\n"
        "else: raise SystemExit(0)\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)

    rows = deps_bulk_mise.discover(root, str(fake))

    candidates = [row for row in rows if row.get("name") == "python"]
    assert len(candidates) == 1
    assert candidates[0]["candidate_kind"] == "in-range"
    assert candidates[0]["requires_bump"] is False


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
    (root / deps_bulk_mise.CONFIG_RELATIVE / "config.toml").write_text(
        '[tools]\npython = "3.14.2"\n'
    )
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


def test_relock_resolves_inherited_lock_owners_and_skips_overridden_envs(
    tmp_path: Path,
) -> None:
    root = _fixture_root(tmp_path)
    config_dir = root / deps_bulk_mise.CONFIG_RELATIVE
    (config_dir / "config.toml").write_text('[tools]\npython = "3.14.0"\n')
    (config_dir / "config.pc.toml").write_text('[tools]\npython = "3.13.0"\n')
    (config_dir / "config.container.toml").write_text('[tools]\nruff = "0.14.0"\n')
    (config_dir / "mise.lock").write_text('[tools.python]\nversion = "3.14.0"\n')
    (config_dir / "mise.pc.lock").write_text('[tools.python]\nversion = "3.13.0"\n')
    (config_dir / "mise.container.lock").write_text(
        '[tools.python]\nversion = "3.14.0"\n'
    )

    assert deps_bulk_mise._lock_owners(config_dir, "python") == {"", "container"}


@pytest.mark.parametrize(
    ("lock_text", "message"),
    [
        (
            '[[tools.python]]\nversion = "3.14.2"\n'
            '[tools.python.platforms.macos-arm64]\nchecksum = "x"\n',
            "missing linux-arm64, linux-x64",
        ),
        (
            '[[tools.python]]\nversion = "3.14.2"\n'
            '[tools.python.platforms.linux-arm64]\nchecksum = "x"\n'
            '[tools.python.platforms.linux-x64]\nchecksum = "x"\n'
            '[tools.python.platforms.macos-arm64]\nchecksum = "x"\n'
            '[tools.python.platforms.macos-x64]\nchecksum = "x"\n',
            "unexpected macos-x64",
        ),
    ],
)
def test_assert_locked_version_requires_exact_declared_platform_coverage(
    tmp_path: Path, lock_text: str, message: str
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text(
        "[settings]\n"
        'lockfile_platforms = ["linux-arm64", "linux-x64", "macos-arm64"]\n'
        '[tools]\npython = "3.14.2"\n'
    )
    (config_dir / "mise.lock").write_text(lock_text)

    with pytest.raises(RuntimeError, match=message):
        deps_bulk_mise._assert_locked_version(config_dir, "", "python", "3.14.2")


def test_assert_locked_version_filters_lock_coverage_by_configured_architecture(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text(
        "[settings]\n"
        'lockfile_platforms = ["linux-arm64", "linux-x64", "macos-arm64"]\n'
        '[tools]\npython = { version = "3.14.2", os = ["linux/arm64"] }\n'
    )
    (config_dir / "mise.lock").write_text(
        '[[tools.python]]\nversion = "3.14.2"\nbackend = "core:python"\n'
        'specifiers = ["3.14.2"]\n'
        '[tools.python."platforms.linux-arm64"]\n'
        'checksum = "sha256:' + "a" * 64 + '"\n'
        'url = "https://example.invalid/python.tar.gz"\n'
    )

    deps_bulk_mise._assert_locked_version(config_dir, "", "python", "3.14.2")


def test_assert_locked_version_rejects_missing_required_sidecar_metadata(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text('[tools]\n"npm:tool" = "1.2.0"\n')
    (config_dir / "mise.lock").write_text(
        '[[tools."npm:tool"]]\nversion = "1.2.0"\nbackend = "npm:tool"\n'
    )

    with pytest.raises(RuntimeError, match="missing required aube sidecar metadata"):
        deps_bulk_mise._assert_locked_version(config_dir, "", "npm:tool", "1.2.0")


def _python_lock_entry(version: str, specifier: str) -> str:
    digest = "a" * 64
    return (
        "[[tools.python]]\n"
        f'version = "{version}"\nbackend = "core:python"\n'
        f'specifiers = ["{specifier}"]\n'
        '[tools.python."platforms.linux-arm64"]\n'
        f'checksum = "sha256:{digest}"\nurl = "https://example.invalid/a.tar.gz"\n'
        '[tools.python."platforms.linux-x64"]\n'
        f'checksum = "sha256:{digest}"\nurl = "https://example.invalid/b.tar.gz"\n'
        '[tools.python."platforms.macos-arm64"]\n'
        f'checksum = "sha256:{digest}"\nurl = "https://example.invalid/c.tar.gz"\n'
    )


def test_assert_locked_version_selects_python_record_by_configured_specifier(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text(
        "[settings]\n"
        'lockfile_platforms = ["linux-arm64", "linux-x64", "macos-arm64"]\n'
        '[tools]\npython = "3.15.2"\n'
    )
    (config_dir / "mise.lock").write_text(
        _python_lock_entry("3.15.2", "3.15.2")
        + _python_lock_entry("3.14.10", "3.14")
        + _python_lock_entry("3.13.18", "3.13")
    )

    deps_bulk_mise._assert_locked_version(config_dir, "", "python", "3.15.2")


@pytest.mark.parametrize(
    "specifiers",
    [
        'specifiers = ["3.14.2"]',
        'specifiers = "3.14.2"',
    ],
)
def test_selected_lock_record_rejects_a_mismatching_explicit_selector(
    specifiers: str,
) -> None:
    entries = [{"version": "3.15.2", "specifiers": ["3.14.2"]}]
    if specifiers.startswith('specifiers = "'):
        entries = [{"version": "3.15.2", "specifiers": "3.14.2"}]

    with pytest.raises(RuntimeError, match="cannot identify the configured"):
        deps_bulk_mise._selected_lock_indices(entries, "3.15.2", "mise.lock", "python")


@pytest.mark.parametrize(
    "specifiers",
    [None, [], ["3.14.2", 3], 42],
)
def test_selected_lock_record_only_uses_legacy_fallback_when_selector_is_absent(
    specifiers: object,
) -> None:
    entry = {"version": "3.15.2"}
    if specifiers is not None:
        entry["specifiers"] = specifiers

    if specifiers is None:
        assert deps_bulk_mise._selected_lock_indices(
            [entry], "3.15.2", "mise.lock", "python"
        ) == [0]
    else:
        with pytest.raises(RuntimeError, match="malformed explicit specifiers"):
            deps_bulk_mise._selected_lock_indices(
                [entry], "3.15.2", "mise.lock", "python"
            )


@pytest.mark.parametrize(
    ("fragment", "diagnostic"),
    [
        ('settings = "malformed"', r"settings table is malformed in mise\.toml"),
        (
            '[settings]\nlockfile_platforms = "bad"',
            "must be an array of platform names",
        ),
    ],
)
def test_expected_platforms_rejects_malformed_settings_before_later_files(
    tmp_path: Path,
    fragment: str,
    diagnostic: str,
) -> None:
    config_dir = tmp_path / "mise"
    fragment_dir = config_dir / "conf.d" / "10-runtime"
    fragment_dir.mkdir(parents=True)
    (fragment_dir / "mise.toml").write_text(fragment)
    (config_dir / "config.toml").write_text(
        '[settings]\nlockfile_platforms = ["linux-x64"]\n'
    )
    (config_dir / "config.pc.toml").write_text(
        '[settings]\nlockfile_platforms = ["macos-arm64"]\n'
    )

    with pytest.raises(RuntimeError, match=diagnostic):
        deps_bulk_mise._expected_platforms(config_dir, "pc", "python")


def test_assert_locked_version_accepts_platform_partitioned_records(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    digest = "a" * 64
    (config_dir / "config.toml").write_text(
        '[settings]\nlockfile_platforms = ["linux-arm64", "linux-x64", "macos-arm64"]\n'
        '[tools]\n"github:org/tool" = "1.2.0"\n'
    )
    entries = []
    for platform in ("linux-arm64", "linux-x64", "macos-arm64"):
        entries.append(
            '[[tools."github:org/tool"]]\nversion = "1.2.0"\n'
            'backend = "github:org/tool"\nspecifiers = ["1.2.0"]\n'
            f'[tools."github:org/tool"."platforms.{platform}"]\n'
            f'checksum = "sha256:{digest}"\nurl = "https://example.invalid/{platform}.tar.gz"\n'
        )
    (config_dir / "mise.lock").write_text("".join(entries))

    deps_bulk_mise._assert_locked_version(config_dir, "", "github:org/tool", "1.2.0")


def test_platform_asset_override_does_not_narrow_lock_coverage(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    digest = "a" * 64
    (config_dir / "config.toml").write_text(
        "[settings]\n"
        'lockfile_platforms = ["linux-arm64", "macos-arm64"]\n'
        '\n[tools."github:org/tool"]\n'
        'version = "1.2.0"\n'
        '\n[tools."github:org/tool".platforms.linux-arm64]\n'
        'asset_pattern = "tool-linux-arm64.tar.gz"\n',
        encoding="utf-8",
    )
    (config_dir / "mise.lock").write_text(
        '[[tools."github:org/tool"]]\nversion = "1.2.0"\n'
        'backend = "github:org/tool"\nspecifiers = ["1.2.0"]\n'
        '[tools."github:org/tool"."platforms.linux-arm64"]\n'
        f'checksum = "sha256:{digest}"\nurl = "https://example.invalid/linux.tar.gz"\n'
        '[tools."github:org/tool"."platforms.macos-arm64"]\n'
        f'checksum = "sha256:{digest}"\nurl = "https://example.invalid/macos.tar.gz"\n',
        encoding="utf-8",
    )

    deps_bulk_mise._assert_locked_version(config_dir, "", "github:org/tool", "1.2.0")


def test_platform_asset_override_still_requires_backend_default_platform_lock(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    digest = "a" * 64
    (config_dir / "config.toml").write_text(
        "[settings]\n"
        'lockfile_platforms = ["linux-arm64", "macos-arm64"]\n'
        '\n[tools."github:org/tool"]\n'
        'version = "1.2.0"\n'
        '\n[tools."github:org/tool".platforms.linux-arm64]\n'
        'asset_pattern = "tool-linux-arm64.tar.gz"\n',
        encoding="utf-8",
    )
    (config_dir / "mise.lock").write_text(
        '[[tools."github:org/tool"]]\nversion = "1.2.0"\n'
        'backend = "github:org/tool"\nspecifiers = ["1.2.0"]\n'
        '[tools."github:org/tool"."platforms.linux-arm64"]\n'
        f'checksum = "sha256:{digest}"\nurl = "https://example.invalid/linux.tar.gz"\n',
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="missing macos-arm64"):
        deps_bulk_mise._assert_locked_version(
            config_dir, "", "github:org/tool", "1.2.0"
        )


def test_assert_locked_version_accepts_native_bun_variants(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    digest = "b" * 64
    (config_dir / "config.toml").write_text(
        '[settings]\nlockfile_platforms = ["linux-arm64", "linux-x64", "macos-arm64"]\n'
        '[tools]\nbun = "1.4.5"\n'
    )
    variants = (
        "linux-arm64",
        "linux-arm64-musl",
        "linux-x64",
        "linux-x64-baseline",
        "linux-x64-musl",
        "linux-x64-musl-baseline",
        "macos-arm64",
    )
    lock = '[[tools.bun]]\nversion = "1.4.5"\nbackend = "core:bun"\nspecifiers = ["1.4.5"]\n'
    for platform in variants:
        lock += (
            f'[tools.bun."platforms.{platform}"]\nchecksum = "sha256:{digest}"\n'
            f'url = "https://example.invalid/{platform}.zip"\n'
        )
    (config_dir / "mise.lock").write_text(lock)

    deps_bulk_mise._assert_locked_version(config_dir, "", "bun", "1.4.5")


@pytest.mark.parametrize(
    ("returncode", "stderr", "expected"),
    [
        (1, "version not found for selected request", RuntimeError),
        (1, "tool async-timeout has no compatible release", RuntimeError),
        (1, "could not resolve version 9.9 for tool", RuntimeError),
        (
            1,
            "network timeout while fetching registry",
            deps_bulk_mise.MiseInfrastructureError,
        ),
        (
            2,
            "failed to initialize cache: Permission denied (os error 13)",
            deps_bulk_mise.MiseFilesystemError,
        ),
        (
            2,
            "No space left on device while writing lock",
            deps_bulk_mise.MiseFilesystemError,
        ),
        (75, "", deps_bulk_mise.MiseInfrastructureError),
    ],
)
def test_mise_lock_failure_classifies_candidate_and_infrastructure(
    returncode: int, stderr: str, expected: type[Exception]
) -> None:
    result = subprocess.CompletedProcess(
        args=["mise", "lock"], returncode=returncode, stdout="", stderr=stderr
    )
    assert isinstance(deps_bulk_mise._lock_failure("lock", "tool", result), expected)


def test_mise_lock_read_preserves_filesystem_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = tmp_path / "mise.lock"
    lock.write_text('[tools.python]\nversion = "3.14.2"\n', encoding="utf-8")
    read_text = Path.read_text

    def fail_lock_read(path: Path, *args, **kwargs):
        if path == lock:
            raise OSError(5, "input/output error")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_lock_read)
    with pytest.raises(deps_bulk_mise.MiseFilesystemError):
        deps_bulk_mise._assert_locked_version(tmp_path, "", "python", "3.14.2")


def test_mise_config_read_preserves_filesystem_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.toml"
    config.write_text('[tools.python]\nversion = "3.14.2"\n', encoding="utf-8")
    read_text = Path.read_text

    def fail_config_read(path: Path, *args, **kwargs):
        if path == config:
            raise OSError(13, "permission denied", str(tmp_path / "private-cache"))
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_config_read)
    with pytest.raises(deps_bulk_mise.MiseFilesystemError) as error:
        deps_bulk_mise._requested_version(config, "python")
    from tasks_py_loader import load_module

    bulk = load_module("deps_bulk")
    private_path = str(tmp_path / "private-cache")
    assert private_path not in str(error.value)
    assert private_path not in bulk._failure_reason(tmp_path, error.value)


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("timeout", deps_bulk_mise.MiseInfrastructureError),
        ("signal", deps_bulk_mise.MiseInfrastructureError),
        ("network", deps_bulk_mise.MiseInfrastructureError),
        ("candidate", RuntimeError),
    ],
)
def test_mise_config_set_failure_classifies_infrastructure_and_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    expected: type[Exception],
) -> None:
    config = tmp_path / "config.toml"
    config.write_text('[tools.sample]\nversion = "1.0.0"\n', encoding="utf-8")

    def fail_config_set(*_args, **_kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired("mise config set", timeout=60)
        result = subprocess.CompletedProcess(
            args=["mise", "config", "set"],
            returncode=-15 if failure == "signal" else 1,
            stdout="",
            stderr=(
                "network timeout while writing config"
                if failure == "network"
                else "version not found"
            ),
        )
        return result

    monkeypatch.setattr(deps_bulk_mise.cancellation, "run", fail_config_set)

    with pytest.raises(expected) as caught:
        deps_bulk_mise._set_tool_request("mise", config, "sample", "1.1.0", "1.0.0", {})
    assert type(caught.value) is expected


@pytest.mark.parametrize("failure", ["timeout", "signal"])
def test_tailscale_config_set_failure_is_infrastructure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    config = tmp_path / "config.toml"

    def fail_config_set(*_args, **_kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired("mise config set", timeout=60)
        return subprocess.CompletedProcess(
            args=["mise", "config", "set"],
            returncode=-15,
            stdout="",
            stderr="",
        )

    monkeypatch.setattr(deps_bulk_mise.cancellation, "run", fail_config_set)

    with pytest.raises(deps_bulk_mise.MiseInfrastructureError):
        deps_bulk_mise._set_tailscale_urls(
            "mise",
            config,
            "http:tailscale",
            {"linux-arm64": {"url": "https://example.invalid/archive.tgz"}},
            {},
        )


def test_assert_locked_version_rejects_missing_platform_artifact_metadata(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text(
        '[settings]\nlockfile_platforms = ["linux-arm64"]\n[tools]\npython = "3.14.2"\n'
    )
    (config_dir / "mise.lock").write_text(
        '[[tools.python]]\nversion = "3.14.2"\nbackend = "core:python"\n'
        'specifiers = ["3.14.2"]\n'
        '[tools.python."platforms.linux-arm64"]\nchecksum = "sha256:' + "a" * 64 + '"\n'
    )

    with pytest.raises(RuntimeError, match="incomplete core:python artifact metadata"):
        deps_bulk_mise._assert_locked_version(config_dir, "", "python", "3.14.2")


def test_publish_lock_changes_preserves_unselected_python_runtime_records(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "target"
    scratch_dir = tmp_path / "scratch"
    config_dir.mkdir()
    scratch_dir.mkdir()
    config = Path("config.toml")
    lock = Path("mise.lock")
    before = {
        config: b'[tools]\npython = "3.15.2"\n',
        lock: (
            b"lockfile_version = 5\n"
            + _python_lock_entry("3.15.2", "3.15.2").encode()
            + _python_lock_entry("3.14.10", "3.14").encode()
            + _python_lock_entry("3.13.18", "3.13").encode()
        ),
    }
    after = {
        config: b'[tools]\npython = "3.15.3"\n',
        lock: (
            b"lockfile_version = 5\n"
            + _python_lock_entry("3.15.3", "3.15.3").encode()
            + _python_lock_entry("3.14.10", "3.14").encode()
            + _python_lock_entry("3.13.18", "3.13").encode()
        ),
    }
    for relative, content in before.items():
        (config_dir / relative).write_bytes(content)

    deps_bulk_mise._publish_lock_changes(
        config_dir,
        scratch_dir,
        before,
        after,
        {"python": "3.15.3"},
        selected_requests={"python": "3.15.3"},
        planned_scopes={""},
    )

    actual = tomllib.loads((config_dir / lock).read_text())["tools"]["python"]
    assert [entry["version"] for entry in actual] == ["3.15.3", "3.14.10", "3.13.18"]


def test_publisher_records_owned_paths_before_malformed_trial_lock(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path
    config_dir = repo_root / deps_bulk_mise.CONFIG_RELATIVE
    scratch_dir = tmp_path / "scratch"
    config_dir.mkdir(parents=True)
    scratch_dir.mkdir()
    config = Path("config.toml")
    lock = Path("mise.lock")
    before = {
        config: b'[tools]\npython = "3.15.2"\n',
        lock: b"lockfile_version = 5\n"
        + _python_lock_entry("3.15.2", "3.15.2").encode(),
    }
    after = {
        config: b'[tools]\npython = "3.15.3"\n',
        lock: b"lockfile_version = 5\n"
        + _python_lock_entry("3.15.3", "3.15.3").encode(),
    }
    for relative, content in before.items():
        (config_dir / relative).write_bytes(content)
    owned_paths: list[str] = []

    deps_bulk_mise._publish_lock_changes(
        config_dir,
        scratch_dir,
        before,
        after,
        {"python": "3.15.3"},
        selected_requests={"python": "3.15.3"},
        planned_scopes={""},
        repo_root=repo_root,
        owned_paths=owned_paths,
    )
    (config_dir / lock).write_text("[tools\nmalformed")
    import tasks_py_loader

    bulk = tasks_py_loader.load_module("deps_bulk")
    row = {"name": "python", "source": "mise-tool", "owned_paths": owned_paths}
    discovered = bulk._row_owned_paths(repo_root, row)

    assert "unix/home/.config/mise/config.toml" in owned_paths
    assert "unix/home/.config/mise/mise.lock" in owned_paths
    assert "unix/home/.config/mise/mise.lock" in discovered


def test_publish_lock_changes_rolls_back_on_sigterm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "target"
    scratch_dir = tmp_path / "scratch"
    config_dir.mkdir()
    scratch_dir.mkdir()
    config = Path("config.toml")
    lock = Path("mise.lock")
    before = {
        config: b'[tools]\npython = "3.14.0"\n',
        lock: b'lockfile_version = 5\n[tools.python]\nversion = "3.14.0"\n',
    }
    after = {
        config: b'[tools]\npython = "3.14.2"\n',
        lock: b'lockfile_version = 5\n[tools.python]\nversion = "3.14.2"\n',
    }
    for relative, content in before.items():
        (config_dir / relative).write_bytes(content)
    original_write = deps_bulk_mise._atomic_write
    interrupted = False

    def interrupt(path: Path, content: bytes) -> None:
        nonlocal interrupted
        original_write(path, content)
        if not interrupted:
            interrupted = True
            signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(deps_bulk_mise, "_atomic_write", interrupt)
    with pytest.raises(
        deps_bulk_mise.cancellation.CancellationRequested, match="SIGTERM"
    ):
        deps_bulk_mise._publish_lock_changes(
            config_dir, scratch_dir, before, after, {"python": "3.14.2"}
        )

    assert {path: (config_dir / path).read_bytes() for path in before} == before
    assert signal.getsignal(signal.SIGTERM) != signal.SIG_IGN


def test_publish_sigterm_survives_sidecar_discard_identity_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "target"
    scratch_dir = tmp_path / "scratch"
    config_dir.mkdir()
    scratch_dir.mkdir()
    config = Path("config.toml")
    lock = Path("mise.lock")
    before = {
        config: b'[tools]\npython = "3.14.0"\n',
        lock: b'lockfile_version = 5\n[tools.python]\nversion = "3.14.0"\n',
    }
    after = {
        config: b'[tools]\npython = "3.14.2"\n',
        lock: b'lockfile_version = 5\n[tools.python]\nversion = "3.14.2"\n',
    }
    for relative, content in before.items():
        (config_dir / relative).write_bytes(content)
    for relative, content in after.items():
        (scratch_dir / relative).write_bytes(content)

    class SidecarPublisher:
        @staticmethod
        def publish_sidecars(*_args, **_kwargs):
            return [], []

        @staticmethod
        def discard_staged_sidecars(*_args, **_kwargs):
            raise ValueError("staged sidecar identity changed")

    monkeypatch.setitem(sys.modules, "deps_bulk_sidecars", SidecarPublisher)
    original_write = deps_bulk_mise._atomic_write
    interrupted = False

    def write_then_sigterm(path: Path, content: bytes) -> None:
        nonlocal interrupted
        original_write(path, content)
        if not interrupted:
            interrupted = True
            signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(deps_bulk_mise, "_atomic_write", write_then_sigterm)
    with pytest.raises(
        deps_bulk_mise.cancellation.CancellationRequested, match="SIGTERM"
    ) as captured:
        deps_bulk_mise._publish_lock_changes(
            config_dir,
            scratch_dir,
            before,
            after,
            {"python": "3.14.2"},
        )

    assert interrupted
    assert {path: (config_dir / path).read_bytes() for path in before} == before
    assert any(
        "staged sidecar identity changed" in note
        for note in getattr(captured.value, "__notes__", ())
    )
    assert signal.getsignal(signal.SIGTERM) != signal.SIG_IGN

    changed_unselected = {
        config: after[config],
        lock: (
            b"lockfile_version = 5\n"
            + _python_lock_entry("3.15.3", "3.15.3").encode()
            + _python_lock_entry("3.14.11", "3.14").encode()
            + _python_lock_entry("3.13.18", "3.13").encode()
        ),
    }
    with pytest.raises(RuntimeError, match="changed unselected python records"):
        deps_bulk_mise._publish_lock_changes(
            config_dir,
            scratch_dir,
            after,
            changed_unselected,
            {"python": "3.15.3"},
            selected_requests={"python": "3.15.3"},
            planned_scopes={""},
        )


def _run_nested_sidecar_sigterm_case(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    verify_sig_block: bool = False,
) -> None:
    """Exercise SIGTERM during nested sidecar install verification and assert rollback notes."""
    deps_bulk_sidecars = load_module("deps_bulk_sidecars")
    monkeypatch.setitem(sys.modules, "deps_bulk_sidecars", deps_bulk_sidecars)

    target = root / "target"
    scratch = root / "scratch"
    target.mkdir()
    scratch.mkdir()
    old_dir = "locks/pypi-ruff/1.0.0"
    new_dir = "locks/pypi-ruff/1.1.0"
    old_digest = _write_pypi_sidecar(target, old_dir, "version = 1\n")
    new_digest = _write_pypi_sidecar(scratch, new_dir, "version = 2\n")
    config = Path("config.toml")
    lock = Path("mise.lock")
    before = {
        config: b'[tools]\n"pypi:ruff" = "1.0.0"\n',
        lock: (
            'lockfile_version = 5\n[[tools."pypi:ruff"]]\nversion = "1.0.0"\n'
            'backend = "pypi:ruff"\nspecifiers = ["1.0.0"]\n'
            f'uv = {{ path = "{old_dir}", digest = "{old_digest}" }}\n'
        ).encode(),
    }
    after = {
        config: b'[tools]\n"pypi:ruff" = "1.1.0"\n',
        lock: (
            'lockfile_version = 5\n[[tools."pypi:ruff"]]\nversion = "1.1.0"\n'
            'backend = "pypi:ruff"\nspecifiers = ["1.1.0"]\n'
            f'uv = {{ path = "{new_dir}", digest = "{new_digest}" }}\n'
        ).encode(),
    }
    (target / config).write_bytes(before[config])
    (target / lock).write_bytes(before[lock])
    (scratch / config).write_bytes(after[config])
    (scratch / lock).write_bytes(after[lock])
    original_verify = deps_bulk_sidecars._verify_sidecar
    interrupted = False
    completed_blocked = False

    def corrupt_lock_and_sigterm_after_install(
        config_dir: Path, ref: dict[str, str]
    ) -> None:
        nonlocal completed_blocked, interrupted
        if config_dir == target and ref["path"] == new_dir and not interrupted:
            interrupted = True
            if verify_sig_block:
                assert signal.SIGTERM in signal.pthread_sigmask(signal.SIG_BLOCK, set())
            (target / lock).write_bytes(b"[tools\nmalformed")
            signal.raise_signal(signal.SIGTERM)
        original_verify(config_dir, ref)
        if config_dir == target and ref["path"] == new_dir:
            completed_blocked = True

    monkeypatch.setattr(
        deps_bulk_sidecars,
        "_verify_sidecar",
        corrupt_lock_and_sigterm_after_install,
    )
    with pytest.raises(
        deps_bulk_mise.cancellation.CancellationRequested, match="SIGTERM"
    ) as captured:
        deps_bulk_mise._publish_lock_changes(
            target,
            scratch,
            before,
            after,
            {"pypi:ruff": "1.1.0"},
            selected_requests={"pypi:ruff": "1.1.0"},
            planned_scopes={""},
        )

    notes = "\n".join(getattr(captured.value, "__notes__", ()))
    assert interrupted
    if verify_sig_block:
        assert completed_blocked
    assert "sidecar staging rollback failed (ValueError)" in notes
    assert "publication rollback was incomplete" in notes
    assert (target / config).read_bytes() == before[config]
    assert (target / lock).read_bytes() == b"[tools\nmalformed"
    assert (target / old_dir / "uv.lock").is_file()
    assert (target / new_dir / "uv.lock").is_file()
    assert signal.getsignal(signal.SIGTERM) != signal.SIG_IGN


def test_nested_sidecar_sigterm_preserves_interruption_when_discard_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_nested_sidecar_sigterm_case(tmp_path, monkeypatch)


def test_nested_sidecar_sigterm_is_deterministic_with_background_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop = threading.Event()

    def background_io() -> None:
        while not stop.wait(0.001):
            pass

    worker = threading.Thread(target=background_io, daemon=True)
    worker.start()
    try:
        for iteration in range(5):
            case_dir = tmp_path / f"iter-{iteration}"
            case_dir.mkdir()
            with monkeypatch.context() as scoped:
                _run_nested_sidecar_sigterm_case(
                    case_dir, scoped, verify_sig_block=True
                )
    finally:
        stop.set()
        worker.join(timeout=5.0)
        assert not worker.is_alive()


def test_sidecar_cleanup_sigterm_overrides_candidate_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deps_bulk_sidecars = load_module("deps_bulk_sidecars")
    monkeypatch.setitem(sys.modules, "deps_bulk_sidecars", deps_bulk_sidecars)

    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    target.mkdir()
    scratch.mkdir()
    old_dir = "locks/pypi-ruff/1.0.0"
    new_dir = "locks/pypi-ruff/1.1.0"
    old_digest = _write_pypi_sidecar(target, old_dir, "version = 1\n")
    new_digest = _write_pypi_sidecar(scratch, new_dir, "version = 2\n")
    config = Path("config.toml")
    lock = Path("mise.lock")
    before = {
        config: b'[tools]\n"pypi:ruff" = "1.0.0"\n',
        lock: (
            'lockfile_version = 5\n[[tools."pypi:ruff"]]\nversion = "1.0.0"\n'
            'backend = "pypi:ruff"\nspecifiers = ["1.0.0"]\n'
            f'uv = {{ path = "{old_dir}", digest = "{old_digest}" }}\n'
        ).encode(),
    }
    after = {
        config: b'[tools]\n"pypi:ruff" = "1.1.0"\n',
        lock: (
            'lockfile_version = 5\n[[tools."pypi:ruff"]]\nversion = "1.1.0"\n'
            'backend = "pypi:ruff"\nspecifiers = ["1.1.0"]\n'
            f'uv = {{ path = "{new_dir}", digest = "{new_digest}" }}\n'
        ).encode(),
    }
    for relative, content in before.items():
        (target / relative).write_bytes(content)
    for relative, content in after.items():
        (scratch / relative).write_bytes(content)

    original_verify = deps_bulk_sidecars._verify_sidecar

    def fail_after_install(config_dir: Path, ref: dict[str, str]) -> None:
        if config_dir == target and ref["path"] == new_dir:
            raise ValueError("injected installed graph verification failure")
        original_verify(config_dir, ref)

    original_discard = deps_bulk_sidecars.discard_staged_sidecars
    signalled = False

    def sigterm_during_discard(
        config_dir: Path, owned: list[tuple[str, int, int]]
    ) -> None:
        nonlocal signalled
        if not signalled:
            signalled = True
            signal.raise_signal(signal.SIGTERM)
        original_discard(config_dir, owned)

    monkeypatch.setattr(deps_bulk_sidecars, "_verify_sidecar", fail_after_install)
    monkeypatch.setattr(
        deps_bulk_sidecars, "discard_staged_sidecars", sigterm_during_discard
    )
    with pytest.raises(deps_bulk_mise.cancellation.CancellationRequested) as captured:
        deps_bulk_mise._publish_lock_changes(
            target,
            scratch,
            before,
            after,
            {"pypi:ruff": "1.1.0"},
            selected_requests={"pypi:ruff": "1.1.0"},
            planned_scopes={""},
        )

    assert signalled
    assert isinstance(captured.value.__cause__, ValueError)
    assert "injected installed graph verification failure" in str(
        captured.value.__cause__
    )
    assert {path: (target / path).read_bytes() for path in before} == before
    assert (target / old_dir / "uv.lock").is_file()
    assert not (target / new_dir).exists()
    assert signal.getsignal(signal.SIGTERM) != signal.SIG_IGN


def test_publish_lock_changes_rejects_lock_from_unplanned_scope(tmp_path: Path) -> None:
    config_dir = tmp_path / "target"
    scratch_dir = tmp_path / "scratch"
    config_dir.mkdir()
    scratch_dir.mkdir()
    lock = Path("mise.lock")
    before = {lock: b'lockfile_version = 5\n[tools.python]\nversion = "3.14.0"\n'}
    after = {lock: b'lockfile_version = 5\n[tools.python]\nversion = "3.14.2"\n'}

    with pytest.raises(RuntimeError, match="unplanned scope default"):
        deps_bulk_mise._publish_lock_changes(
            config_dir,
            scratch_dir,
            before,
            after,
            {"python": "3.14.2"},
            planned_scopes={"vm"},
        )


def test_sidecar_publication_keeps_old_graph_if_lock_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    target.mkdir()
    scratch.mkdir()
    old_dir = "locks/pypi-ruff/1.0.0"
    new_dir = "locks/pypi-ruff/1.1.0"

    old_digest = _write_pypi_sidecar(target, old_dir, "version = 1\n")
    new_digest = _write_pypi_sidecar(scratch, new_dir, "version = 2\n")
    old_config = Path("config.toml")
    lock = Path("mise.lock")
    old_lock_text = (
        'lockfile_version = 5\n[[tools."pypi:ruff"]]\nversion = "1.0.0"\n'
        'backend = "pypi:ruff"\nspecifiers = ["1.0.0"]\n'
        f'uv = {{ path = "{old_dir}", digest = "{old_digest}" }}\n'
    )
    new_lock_text = (
        'lockfile_version = 5\n[[tools."pypi:ruff"]]\nversion = "1.1.0"\n'
        'backend = "pypi:ruff"\nspecifiers = ["1.1.0"]\n'
        f'uv = {{ path = "{new_dir}", digest = "{new_digest}" }}\n'
    )
    before = {
        old_config: b'[tools]\n"pypi:ruff" = "1.0.0"\n',
        lock: old_lock_text.encode(),
    }
    after = {
        old_config: b'[tools]\n"pypi:ruff" = "1.1.0"\n',
        lock: new_lock_text.encode(),
    }
    target.joinpath(lock).write_bytes(before[lock])
    target.joinpath(old_config).write_bytes(before[old_config])
    scratch.joinpath(lock).write_bytes(after[lock])
    scratch.joinpath(old_config).write_bytes(after[old_config])
    original_atomic_write = deps_bulk_mise._atomic_write
    failed = False

    def fail_lock_replace(path: Path, content: bytes) -> None:
        nonlocal failed
        if path.name == "mise.lock" and not failed:
            failed = True
            raise OSError("injected lock replace failure")
        original_atomic_write(path, content)

    monkeypatch.setattr(deps_bulk_mise, "_atomic_write", fail_lock_replace)
    with pytest.raises(OSError, match="lock replace failure"):
        deps_bulk_mise._publish_lock_changes(
            target,
            scratch,
            before,
            after,
            {"pypi:ruff": "1.1.0"},
            selected_requests={"pypi:ruff": "1.1.0"},
            planned_scopes={""},
        )

    assert (target / old_dir / "uv.lock").read_text().startswith("version = 1\n")
    assert not (target / new_dir).exists()
    assert old_lock_text.encode() == (target / lock).read_bytes()
    assert before[old_config] == (target / old_config).read_bytes()


def test_old_graph_cleanup_failure_keeps_committed_lock_and_private_residue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    target.mkdir()
    scratch.mkdir()
    old_dir = "locks/pypi-ruff/1.0.0"
    new_dir = "locks/pypi-ruff/1.1.0"

    old_digest = _write_pypi_sidecar(target, old_dir, "version = 1\n")
    new_digest = _write_pypi_sidecar(scratch, new_dir, "version = 2\n")
    old_config = Path("config.toml")
    lock = Path("mise.lock")
    old_lock_text = (
        'lockfile_version = 5\n[[tools."pypi:ruff"]]\nversion = "1.0.0"\n'
        'backend = "pypi:ruff"\nspecifiers = ["1.0.0"]\n'
        f'uv = {{ path = "{old_dir}", digest = "{old_digest}" }}\n'
    )
    new_lock_text = (
        'lockfile_version = 5\n[[tools."pypi:ruff"]]\nversion = "1.1.0"\n'
        'backend = "pypi:ruff"\nspecifiers = ["1.1.0"]\n'
        f'uv = {{ path = "{new_dir}", digest = "{new_digest}" }}\n'
    )
    before = {
        old_config: b'[tools]\n"pypi:ruff" = "1.0.0"\n',
        lock: old_lock_text.encode(),
    }
    after = {
        old_config: b'[tools]\n"pypi:ruff" = "1.1.0"\n',
        lock: new_lock_text.encode(),
    }
    for path, content in before.items():
        (target / path).write_bytes(content)
    for path, content in after.items():
        (scratch / path).write_bytes(content)

    sidecars = load_module("deps_bulk_sidecars")
    monkeypatch.setitem(sys.modules, "deps_bulk_sidecars", sidecars)
    original_remove = sidecars._remove_tree_at

    def fail_retired_graph_cleanup(
        parent_fd: int, name: str, identity: tuple[int, int]
    ) -> bool:
        if identity == retired_identity:
            raise OSError("injected old graph cleanup failure")
        return original_remove(parent_fd, name, identity)

    original_graph = (target / old_dir).stat()
    retired_identity = (original_graph.st_dev, original_graph.st_ino)
    monkeypatch.setattr(sidecars, "_remove_tree_at", fail_retired_graph_cleanup)
    with pytest.warns(RuntimeWarning, match="cleanup failed"):
        deps_bulk_mise._publish_lock_changes(
            target,
            scratch,
            before,
            after,
            {"pypi:ruff": "1.1.0"},
            selected_requests={"pypi:ruff": "1.1.0"},
            planned_scopes={""},
        )

    assert (target / new_dir / "uv.lock").read_text().startswith("version = 2\n")
    assert not (target / old_dir).exists()
    assert new_lock_text.encode() == (target / lock).read_bytes()
    assert after[old_config] == (target / old_config).read_bytes()
    retired = list(target.glob("deps-bulk-retired-*/graph"))
    assert len(retired) == 1
    assert (retired[0] / "uv.lock").read_text().startswith("version = 1\n")


def test_publisher_keeps_committed_graphs_if_retirement_cleanup_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    target.mkdir()
    scratch.mkdir()
    old_dir = "locks/pypi-ruff/1.0.0"
    new_dir = "locks/pypi-ruff/1.1.0"

    old_digest = _write_pypi_sidecar(target, old_dir, "version = 1\n")
    new_digest = _write_pypi_sidecar(scratch, new_dir, "version = 2\n")
    config = Path("config.toml")
    lock = Path("mise.lock")
    old_lock = (
        'lockfile_version = 5\n[[tools."pypi:ruff"]]\nversion = "1.0.0"\n'
        'backend = "pypi:ruff"\nspecifiers = ["1.0.0"]\n'
        f'uv = {{ path = "{old_dir}", digest = "{old_digest}" }}\n'
    ).encode()
    new_lock = (
        'lockfile_version = 5\n[[tools."pypi:ruff"]]\nversion = "1.1.0"\n'
        'backend = "pypi:ruff"\nspecifiers = ["1.1.0"]\n'
        f'uv = {{ path = "{new_dir}", digest = "{new_digest}" }}\n'
    ).encode()
    before = {config: b'[tools]\n"pypi:ruff" = "1.0.0"\n', lock: old_lock}
    after = {config: b'[tools]\n"pypi:ruff" = "1.1.0"\n', lock: new_lock}
    (target / config).write_bytes(before[config])
    (target / lock).write_bytes(before[lock])
    (scratch / config).write_bytes(after[config])
    (scratch / lock).write_bytes(after[lock])
    assert not (scratch / old_dir).exists()

    sidecars = load_module("deps_bulk_sidecars")
    monkeypatch.setitem(sys.modules, "deps_bulk_sidecars", sidecars)
    original_remove = sidecars._remove_tree_at
    interrupted = False

    def interrupt_after_retirement(
        parent_fd: int, name: str, identity: tuple[int, int]
    ) -> bool:
        nonlocal interrupted
        if not interrupted and identity == retired_identity:
            interrupted = True
            raise InterruptedError("retirement cleanup interrupted")
        return original_remove(parent_fd, name, identity)

    original_graph = (target / old_dir).stat()
    retired_identity = (original_graph.st_dev, original_graph.st_ino)
    monkeypatch.setattr(sidecars, "_remove_tree_at", interrupt_after_retirement)
    with pytest.raises(InterruptedError, match="retirement cleanup interrupted"):
        deps_bulk_mise._publish_lock_changes(
            target,
            scratch,
            before,
            after,
            {"pypi:ruff": "1.1.0"},
            selected_requests={"pypi:ruff": "1.1.0"},
            planned_scopes={""},
        )

    assert interrupted
    assert not (target / old_dir).exists()
    assert (target / new_dir / "uv.lock").read_text().startswith("version = 2\n")
    assert new_lock == (target / lock).read_bytes()
    assert after[config] == (target / config).read_bytes()
    retired = list(target.glob("deps-bulk-retired-*/graph"))
    assert len(retired) == 1
    assert (retired[0] / "uv.lock").read_text().startswith("version = 1\n")


def test_publisher_keeps_new_graph_if_retirement_is_interrupted_before_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    target.mkdir()
    scratch.mkdir()
    old_dir = "locks/pypi-ruff/1.0.0"
    new_dir = "locks/pypi-ruff/1.1.0"
    old_digest = _write_pypi_sidecar(target, old_dir, "version = 1\n")
    new_digest = _write_pypi_sidecar(scratch, new_dir, "version = 2\n")
    config = Path("config.toml")
    lock = Path("mise.lock")
    old_lock = (
        'lockfile_version = 5\n[[tools."pypi:ruff"]]\nversion = "1.0.0"\n'
        'backend = "pypi:ruff"\nspecifiers = ["1.0.0"]\n'
        f'uv = {{ path = "{old_dir}", digest = "{old_digest}" }}\n'
    ).encode()
    new_lock = (
        'lockfile_version = 5\n[[tools."pypi:ruff"]]\nversion = "1.1.0"\n'
        'backend = "pypi:ruff"\nspecifiers = ["1.1.0"]\n'
        f'uv = {{ path = "{new_dir}", digest = "{new_digest}" }}\n'
    ).encode()
    before = {config: b'[tools]\n"pypi:ruff" = "1.0.0"\n', lock: old_lock}
    after = {config: b'[tools]\n"pypi:ruff" = "1.1.0"\n', lock: new_lock}
    (target / config).write_bytes(before[config])
    (target / lock).write_bytes(old_lock)
    (scratch / config).write_bytes(after[config])
    (scratch / lock).write_bytes(new_lock)

    sidecars = load_module("deps_bulk_sidecars")
    monkeypatch.setitem(sys.modules, "deps_bulk_sidecars", sidecars)
    original_remove = sidecars._remove_tree_at

    def interrupt_recovery_cleanup(
        parent_fd: int, name: str, identity: tuple[int, int]
    ) -> bool:
        if identity == retired_identity:
            raise InterruptedError("retirement interrupted")
        return original_remove(parent_fd, name, identity)

    original_graph = (target / old_dir).stat()
    retired_identity = (original_graph.st_dev, original_graph.st_ino)
    monkeypatch.setattr(sidecars, "_remove_tree_at", interrupt_recovery_cleanup)
    with pytest.raises(InterruptedError, match="retirement interrupted"):
        deps_bulk_mise._publish_lock_changes(
            target,
            scratch,
            before,
            after,
            {"pypi:ruff": "1.1.0"},
            selected_requests={"pypi:ruff": "1.1.0"},
            planned_scopes={""},
        )

    assert new_lock == (target / lock).read_bytes()
    assert (target / new_dir / "uv.lock").read_text().startswith("version = 2\n")
    assert not (target / old_dir).exists()
    retired = list(target.glob("deps-bulk-retired-*/graph"))
    assert len(retired) == 1
    assert (retired[0] / "uv.lock").read_text().startswith("version = 1\n")


def test_publish_lock_changes_rejects_deleted_managed_lock(tmp_path: Path) -> None:
    config_dir = tmp_path / "target"
    scratch_dir = tmp_path / "scratch"
    config_dir.mkdir()
    scratch_dir.mkdir()
    lock = Path("mise.lock")
    before = {lock: b'lockfile_version = 5\n[tools.python]\nversion = "3.14.0"\n'}
    after: dict[Path, bytes] = {}

    with pytest.raises(RuntimeError, match=r"removed managed files: mise\.lock"):
        deps_bulk_mise._publish_lock_changes(
            config_dir, scratch_dir, before, after, {"python": "3.14.2"}
        )


def test_publish_lock_changes_rejects_lockfile_metadata_change(tmp_path: Path) -> None:
    config_dir = tmp_path / "target"
    scratch_dir = tmp_path / "scratch"
    config_dir.mkdir()
    scratch_dir.mkdir()
    lock = Path("mise.lock")
    before = {lock: b'lockfile_version = 5\n[tools.python]\nversion = "3.14.0"\n'}
    after = {lock: b'lockfile_version = 6\n[tools.python]\nversion = "3.14.2"\n'}

    with pytest.raises(RuntimeError, match="metadata outside \\[tools\\]"):
        deps_bulk_mise._publish_lock_changes(
            config_dir, scratch_dir, before, after, {"python": "3.14.2"}
        )


def test_publish_lock_changes_rejects_live_managed_file_drift(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "target"
    scratch_dir = tmp_path / "scratch"
    config_dir.mkdir()
    scratch_dir.mkdir()
    config = Path("config.toml")
    lock = Path("mise.lock")
    before = {
        config: b'[tools]\npython = "3.14.0"\n',
        lock: b'lockfile_version = 5\n[tools.python]\nversion = "3.14.0"\n',
    }
    after = {
        config: b'[tools]\npython = "3.14.2"\n',
        lock: b'lockfile_version = 5\n[tools.python]\nversion = "3.14.2"\n',
    }
    for path, content in before.items():
        (config_dir / path).write_bytes(content)
    drift = b'[tools]\nruff = "0.15.0"\n'
    (config_dir / "config.pc.toml").write_bytes(drift)

    with pytest.raises(
        deps_bulk_mise.MiseManagedFilesDrift,
        match="changed during isolated lock operation",
    ):
        deps_bulk_mise._publish_lock_changes(
            config_dir,
            scratch_dir,
            before,
            after,
            {"python": "3.14.2"},
            selected_requests={"python": "3.14.2"},
            planned_scopes={""},
        )

    assert (config_dir / config).read_bytes() == before[config]
    assert (config_dir / lock).read_bytes() == before[lock]
    assert (config_dir / "config.pc.toml").read_bytes() == drift


def test_publish_rollback_preserves_concurrent_managed_file_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "target"
    scratch_dir = tmp_path / "scratch"
    config_dir.mkdir()
    scratch_dir.mkdir()
    config = Path("config.toml")
    lock = Path("mise.lock")
    before = {
        config: b'[tools]\npython = "3.14.0"\n',
        lock: b'lockfile_version = 5\n[tools.python]\nversion = "3.14.0"\n',
    }
    after = {
        config: b'[tools]\npython = "3.14.2"\n',
        lock: b'lockfile_version = 5\n[tools.python]\nversion = "3.14.2"\n',
    }
    for path, content in before.items():
        (config_dir / path).write_bytes(content)
    original_atomic_write = deps_bulk_mise._atomic_write
    concurrent_edit = b'[tools]\npython = "3.14.2"\nruff = "0.15.0"\n'

    def drift_then_fail_lock(path: Path, content: bytes) -> None:
        if path.name == "mise.lock":
            raise OSError("injected lock replace failure")
        original_atomic_write(path, content)
        path.write_bytes(concurrent_edit)

    monkeypatch.setattr(deps_bulk_mise, "_atomic_write", drift_then_fail_lock)
    with pytest.raises(deps_bulk_mise.MiseManagedFilesDrift) as conflict:
        deps_bulk_mise._publish_lock_changes(
            config_dir,
            scratch_dir,
            before,
            after,
            {"python": "3.14.2"},
            selected_requests={"python": "3.14.2"},
            planned_scopes={""},
        )

    assert conflict.value.paths == ("unix/home/.config/mise/config.toml",)
    assert isinstance(conflict.value.__cause__, OSError)
    assert str(conflict.value.__cause__) == "injected lock replace failure"
    assert (config_dir / config).read_bytes() == concurrent_edit
    assert (config_dir / lock).read_bytes() == before[lock]


def test_publish_lock_changes_accepts_a_new_valid_scoped_lock(tmp_path: Path) -> None:
    config_dir = tmp_path / "target"
    scratch_dir = tmp_path / "scratch"
    config_dir.mkdir()
    scratch_dir.mkdir()
    lock = Path("mise.vm.lock")
    after = {lock: b'lockfile_version = 5\n[tools.python]\nversion = "3.14.2"\n'}

    deps_bulk_mise._publish_lock_changes(
        config_dir, scratch_dir, {}, after, {"python": "3.14.2"}
    )

    assert (config_dir / lock).read_bytes() == after[lock]


def _http_tailscale_config(path: Path, version: str = "1.106.3") -> None:
    path.write_text(
        '[tools."http:tailscale"]\n'
        f'version = "{version}"\n'
        '\n[tools."http:tailscale".platforms.linux-arm64]\n'
        f'url = "https://pkgs.tailscale.com/release-candidate/tailscale_{version}_arm64.tgz"\n'
        f'checksum_url = "https://pkgs.tailscale.com/release-candidate/tailscale_{version}_arm64.tgz.sha256"\n'
        '\n[tools."http:tailscale".platforms.linux-x64]\n'
        f'url = "https://pkgs.tailscale.com/release-candidate/tailscale_{version}_amd64.tgz"\n'
        f'checksum_url = "https://pkgs.tailscale.com/release-candidate/tailscale_{version}_amd64.tgz.sha256"\n',
        encoding="utf-8",
    )


def test_tailscale_relock_tracks_release_candidate_archives_and_checksum_urls(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.container.toml"
    _http_tailscale_config(config)

    urls = deps_bulk_mise._tailscale_target_urls(
        config, "http:tailscale", "1.106.3", "1.106.4"
    )

    assert urls == {
        "linux-arm64": {
            "url": "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.4_arm64.tgz",
            "checksum_url": "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.4_arm64.tgz.sha256",
        },
        "linux-x64": {
            "url": "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.4_amd64.tgz",
            "checksum_url": "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.4_amd64.tgz.sha256",
        },
    }


def test_tailscale_lock_requires_matching_urls_and_sha256_per_arch(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.container.toml"
    _http_tailscale_config(config, "1.106.4")
    urls = deps_bulk_mise._tailscale_target_urls(
        config, "http:tailscale", "1.106.4", "1.106.4"
    )
    entries = [
        {
            "backend": "http:tailscale",
            "platforms": {
                platform: {
                    "url": fields["url"],
                    "checksum": f"sha256:{'a' * 64}",
                }
                for platform, fields in urls.items()
            },
        }
    ]

    deps_bulk_mise._assert_tailscale_lock(
        entries, config, "mise.container.lock", "1.106.4"
    )
    entries[0]["platforms"]["linux-x64"]["checksum"] = "sha256:invalid"
    with pytest.raises(RuntimeError, match="valid Tailscale SHA-256"):
        deps_bulk_mise._assert_tailscale_lock(
            entries, config, "mise.container.lock", "1.106.4"
        )


def test_publish_lock_changes_accepts_reordered_unselected_python_records(
    tmp_path: Path,
) -> None:
    """mise 2026.12.4 re-sorts multi-version python records; that is not a change."""
    config_dir = tmp_path / "target"
    scratch_dir = tmp_path / "scratch"
    config_dir.mkdir()
    scratch_dir.mkdir()
    config = Path("config.toml")
    lock = Path("mise.lock")
    pythons = {
        version: _python_lock_entry(version, specifier).encode()
        for version, specifier in (
            ("3.15.2", "3.15.2"),
            ("3.14.10", "3.14"),
            ("3.13.18", "3.13"),
        )
    }
    tool = b'[[tools.ty]]\nversion = "%s"\nbackend = "aqua:astral-sh/ty"\n'
    before = {
        config: b'[tools]\nty = "1.1.0"\n',
        lock: b"lockfile_version = 5\n"
        + tool % b"1.1.0"
        + pythons["3.15.2"]
        + pythons["3.14.10"]
        + pythons["3.13.18"],
    }
    after = {
        config: b'[tools]\nty = "1.2.0"\n',
        lock: b"lockfile_version = 5\n"
        + tool % b"1.2.0"
        + pythons["3.13.18"]
        + pythons["3.14.10"]
        + pythons["3.15.2"],
    }
    for relative, content in before.items():
        (config_dir / relative).write_bytes(content)

    deps_bulk_mise._publish_lock_changes(
        config_dir,
        scratch_dir,
        before,
        after,
        {"ty": "1.2.0"},
        selected_requests={"ty": "1.2.0"},
        planned_scopes={""},
    )

    published = tomllib.loads((config_dir / lock).read_text())["tools"]
    assert published["ty"][0]["version"] == "1.2.0"
    assert {entry["version"] for entry in published["python"]} == {
        "3.15.2",
        "3.14.10",
        "3.13.18",
    }


def test_publish_lock_changes_accepts_reordered_unselected_records_of_selected_tool(
    tmp_path: Path,
) -> None:
    """Index filtering picks the selected record; the rest compare as a set.

    The new lock interleaves the selected python record between the
    unselected ones and flips their relative order. Sorting happens after
    the index-based selected/unselected split, so this must not read as
    "changed unselected python records".
    """
    config_dir = tmp_path / "target"
    scratch_dir = tmp_path / "scratch"
    config_dir.mkdir()
    scratch_dir.mkdir()
    config = Path("config.toml")
    lock = Path("mise.lock")
    before = {
        config: b'[tools]\npython = "3.15.2"\n',
        lock: (
            b"lockfile_version = 5\n"
            + _python_lock_entry("3.15.2", "3.15.2").encode()
            + _python_lock_entry("3.14.10", "3.14").encode()
            + _python_lock_entry("3.13.18", "3.13").encode()
        ),
    }
    after = {
        config: b'[tools]\npython = "3.15.3"\n',
        lock: (
            b"lockfile_version = 5\n"
            + _python_lock_entry("3.13.18", "3.13").encode()
            + _python_lock_entry("3.15.3", "3.15.3").encode()
            + _python_lock_entry("3.14.10", "3.14").encode()
        ),
    }
    for relative, content in before.items():
        (config_dir / relative).write_bytes(content)

    deps_bulk_mise._publish_lock_changes(
        config_dir,
        scratch_dir,
        before,
        after,
        {"python": "3.15.3"},
        selected_requests={"python": "3.15.3"},
        planned_scopes={""},
    )

    actual = tomllib.loads((config_dir / lock).read_text())["tools"]["python"]
    assert [entry["version"] for entry in actual] == ["3.13.18", "3.15.3", "3.14.10"]
