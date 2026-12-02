"""Tests for complete mise config/lock reconciliation."""

from __future__ import annotations

import json
from pathlib import Path

from tasks_py_loader import load_module

inventory = load_module("deps_bulk_mise_inventory")
mise = load_module("deps_bulk_mise")
CPP_TOOL = "pypi:ray-manaloto/cpp-standard#subdirectory=python/repo"
CPP_SHA = "6eec09e90f98d53190662fef4519432c840fde71"


def _root(tmp_path: Path) -> Path:
    config = tmp_path / inventory.CONFIG_RELATIVE
    config.mkdir(parents=True)
    (config / "config.toml").write_text(
        "[tools]\n"
        '"github:microsoft/vcpkg-tool" = "2026-10-29"\n'
        f'"{CPP_TOOL}" = "{CPP_SHA}"\n',
        encoding="utf-8",
    )
    (config / "config.container.toml").write_text(
        '[tools]\ntailscale = { version = "1.104.7", os = ["linux"] }\n',
        encoding="utf-8",
    )
    (config / "config.pc.toml").write_text(
        '[tools]\nollama = "0.40.18"\n', encoding="utf-8"
    )
    (config / "mise.lock").write_text(
        f'[[tools."github:microsoft/vcpkg-tool"]]\nversion = "2026-10-29"\n'
        'backend = "github:microsoft/vcpkg-tool"\n\n'
        f'[[tools."{CPP_TOOL}"]]\nversion = "{CPP_SHA}"\n'
        f'backend = "{CPP_TOOL}"\n',
        encoding="utf-8",
    )
    (config / "mise.container.lock").write_text(
        '[[tools.tailscale]]\nversion = "1.104.7"\n'
        'backend = "aqua:tailscale/tailscale"\n',
        encoding="utf-8",
    )
    (config / "mise.pc.lock").write_text(
        '[[tools.ollama]]\nversion = "0.40.18"\nbackend = "aqua:ollama/ollama"\n',
        encoding="utf-8",
    )
    return tmp_path


def _fake_mise(tmp_path: Path) -> Path:
    executable = tmp_path / "mise-fake"
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "env = os.environ.get('MISE_ENV', '')\n"
        "capture = pathlib.Path(__file__ + '.calls')\n"
        "with capture.open('a') as stream: stream.write(json.dumps({'env': env, 'args': args}) + '\\n')\n"
        "if args[0] == 'config': raise SystemExit(0)\n"
        "if args[0] != 'outdated': raise SystemExit(2)\n"
        "bump = '--bump' in args\n"
        "names = [arg for arg in args if not arg.startswith('--') and arg != 'outdated']\n"
        "versions = {\n"
        " '': {'github:microsoft/vcpkg-tool': ('2026-10-29', '2026-11-28', '2026-11-28')},\n"
        " 'container': {'tailscale': ('1.104.7', '1.106.0', '2.0.0')},\n"
        " 'pc': {'ollama': ('0.40.18', '0.40.19', '1.0.0')},\n"
        "}\n"
        "payload = {}\n"
        "for name in names:\n"
        " item = versions.get(env, {}).get(name)\n"
        " if item:\n"
        "  old, in_range, all_latest = item\n"
        "  latest = all_latest if bump else in_range\n"
        "  payload[name] = {'requested': old, 'current': old, 'latest': latest, 'bump': ('2' if name == 'tailscale' else '1') if bump else None, 'source': {'path': str(pathlib.Path.cwd() / ('config.' + env + '.toml' if env else 'config.toml'))}}\n"
        "print(json.dumps(payload))\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    return executable


def test_reconcile_covers_config_and_actual_lock_tools_with_links(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    fake = _fake_mise(tmp_path)
    existing_vcpkg = {
        "name": "github:microsoft/vcpkg-tool",
        "source": "mise-tool",
        "old": "2026-10-29",
        "new": "2026-11-28",
        "environment": "",
        "location": "unix/home/.config/mise/config.toml",
        "status": "candidate",
        "candidate_kind": "in-range",
        "url": "",
    }

    rows = inventory.reconcile(root, [existing_vcpkg], str(fake), mise._isolated_config)

    candidates = [row for row in rows if row["status"] == "candidate"]
    by_key = {
        (row["name"], row["environment"], row["candidate_kind"]): row
        for row in candidates
    }
    assert by_key[("tailscale", "container", "in-range")]["new"] == "1.106.0"
    assert by_key[("tailscale", "container", "bump")]["new"] == "2.0.0"
    assert by_key[("tailscale", "container", "bump")]["major"] is True
    assert by_key[("ollama", "pc", "in-range")]["new"] == "0.40.19"
    assert existing_vcpkg["new"] == "2026-11-28"
    assert existing_vcpkg["url"] == "https://github.com/microsoft/vcpkg-tool/releases"
    assert by_key[("tailscale", "container", "in-range")]["url"] == (
        "https://github.com/tailscale/tailscale/releases"
    )
    assert by_key[("ollama", "pc", "in-range")]["url"] == (
        "https://github.com/ollama/ollama/releases"
    )

    calls = [
        json.loads(line)
        for line in fake.with_suffix(fake.suffix + ".calls").read_text().splitlines()
    ]
    queried = {
        (call["env"], arg)
        for call in calls
        for arg in call["args"]
        if not arg.startswith("-") and arg != "outdated"
    }
    assert ("container", "tailscale") in queried
    assert not any(name == "github:microsoft/vcpkg-tool" for _env, name in queried)
    assert ("pc", "ollama") in queried
    assert not any(CPP_TOOL in name for _env, name in queried)

    observations = [row for row in rows if row["name"] == CPP_TOOL]
    assert len(observations) == 1
    assert observations[0]["status"] == observations[0]["source_status"] == "observed"
    assert observations[0]["old"] == observations[0]["new"] == CPP_SHA
    assert "mutable tag" in observations[0]["reason"]


def test_reconcile_overwrites_mutable_candidate_for_immutable_git_sha(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    fake = _fake_mise(tmp_path)
    candidate = {
        "name": CPP_TOOL,
        "source": "mise-tool",
        "old": CPP_SHA,
        "new": "9.9.9",
        "environment": "",
        "candidate_kind": "in-range",
        "status": "candidate",
        "url": "",
    }

    rows = inventory.reconcile(root, [candidate], str(fake), mise._isolated_config)

    assert rows[0]["status"] == rows[0]["source_status"] == "observed"
    assert rows[0]["old"] == rows[0]["new"] == CPP_SHA
    assert not any(
        row["name"] == CPP_TOOL and row["status"] == "candidate" for row in rows
    )
    calls = fake.with_suffix(fake.suffix + ".calls").read_text()
    assert CPP_TOOL not in calls


def test_reconcile_surfaces_query_failures_instead_of_silently_dropping(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    fake = tmp_path / "mise-fail"
    fake.write_text(
        "#!/usr/bin/env python3\nimport sys\nprint('backend unavailable', file=sys.stderr)\nsys.exit(7)\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)

    existing_pc_error = {
        "name": "mise",
        "source": "mise-tool",
        "old": "",
        "new": "",
        "environment": "pc",
        "status": "error",
        "reason": "original discovery failure",
    }
    rows = inventory.reconcile(
        root, [existing_pc_error], str(fake), mise._isolated_config
    )

    errors = [row for row in rows if row["status"] == "error"]
    assert {row["environment"] for row in errors} == {"container", "pc"}
    assert sum(row["environment"] == "pc" for row in errors) == 1
    assert any("backend unavailable" in row["reason"] for row in errors)
    assert any("original discovery failure" in row["reason"] for row in errors)
    assert any(row["status"] == "observed" and row["name"] == CPP_TOOL for row in rows)
