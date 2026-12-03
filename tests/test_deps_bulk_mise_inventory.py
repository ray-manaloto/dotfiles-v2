"""Tests for complete mise config/lock reconciliation."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path


def _load_module(name: str):
    path = Path(__file__).resolve().parents[1] / "tasks" / "py" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


inventory = _load_module("deps_bulk_mise_inventory")
mise = _load_module("deps_bulk_mise")
policy = _load_module("deps_bulk_policy")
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
    monkeypatch,
) -> None:
    monkeypatch.setattr(inventory, "_host_os", lambda: "macos")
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
    monkeypatch,
) -> None:
    monkeypatch.setattr(inventory, "_host_os", lambda: "macos")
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
    assert len([row for row in rows if row["name"] == CPP_TOOL]) == 1
    assert not any(
        row["name"] == CPP_TOOL and row["status"] == "candidate" for row in rows
    )
    calls = fake.with_suffix(fake.suffix + ".calls").read_text()
    assert CPP_TOOL not in calls


def test_inventory_resolves_environment_lock_to_inherited_config_owner(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    config = root / inventory.CONFIG_RELATIVE
    (config / "config.toml").write_text('[tools]\npython = "3.14"\n')
    (config / "mise.pc.lock").write_text(
        '[[tools.python]]\nversion = "3.14.2"\nbackend = "aqua:python/cpython"\n'
    )

    record = inventory._inventory(config)["pc\0python"]

    assert record["request"] == "3.14"
    assert record["config_file"] == "config.toml"
    assert record["location"] == str(inventory.CONFIG_RELATIVE / "config.toml")
    assert record["lock_location"] == str(inventory.CONFIG_RELATIVE / "mise.pc.lock")
    assert record["lock_version"] == "3.14.2"


def test_inventory_reads_ordered_global_fragment_owners(tmp_path: Path) -> None:
    root = _root(tmp_path)
    config = root / inventory.CONFIG_RELATIVE
    first = config / "conf.d" / "10-runtime" / "mise.toml"
    second = config / "conf.d" / "20-runtime" / "mise.toml"
    first.parent.mkdir(parents=True)
    second.parent.mkdir(parents=True)
    first.write_text('[tools]\npython = "3.13"\n')
    second.write_text('[tools]\npython = "3.14"\n')
    (config / "config.toml").write_text("[settings]\nauto_install = false\n")

    record = inventory._inventory(config)["\0python"]

    assert record["request"] == "3.14"
    assert record["config_file"] == "conf.d/20-runtime/mise.toml"
    assert record["location"] == str(
        inventory.CONFIG_RELATIVE / "conf.d/20-runtime/mise.toml"
    )


def test_inventory_reads_flat_global_fragments(tmp_path: Path) -> None:
    root = _root(tmp_path)
    config = root / inventory.CONFIG_RELATIVE
    fragment = config / "conf.d" / "python.toml"
    fragment.parent.mkdir(parents=True)
    fragment.write_text('[tools]\npython = "3.14"\n')

    record = inventory._inventory(config)["\0python"]

    assert record["request"] == "3.14"
    assert record["config_file"] == "conf.d/python.toml"
    assert record["location"] == str(inventory.CONFIG_RELATIVE / "conf.d/python.toml")


def test_inventory_ignores_unsupported_top_level_config_names(tmp_path: Path) -> None:
    config = tmp_path / inventory.CONFIG_RELATIVE
    config.mkdir(parents=True)
    (config / "config.toml").write_text('[tools]\npython = "3.13"\n')
    (config / "config.pc.toml").write_text('[tools]\npython = "3.14"\n')
    (config / "config.pc.other.toml").write_text('[tools]\npython = "9.99"\n')

    records = inventory._inventory(config)

    assert records["\0python"]["request"] == "3.13"
    assert records["pc\0python"]["request"] == "3.14"


def test_immutable_inherited_pin_uses_config_sha_not_environment_lock_tag() -> None:
    inherited = {
        "name": CPP_TOOL,
        "environment": "container",
        "request": CPP_SHA,
        "config_file": "config.toml",
        "location": str(inventory.CONFIG_RELATIVE / "config.toml"),
        "lock_version": "p2996-linux-arm64-8b6bef756dc36eb3",
    }
    base = {**inherited, "environment": ""}

    assert inventory._immutable_observation(inherited) is None
    observation = inventory._immutable_observation(base)
    assert observation is not None
    assert observation["old"] == observation["new"] == CPP_SHA


def test_inventory_version_comparison_preserves_dates_prereleases_and_prefixes() -> (
    None
):
    assert inventory._same_version("2026-10-29", "2026-11-30") is False
    assert inventory._same_version("v4.0.0-50", "4.0.0") is False
    assert inventory._same_version("v4.0", "4.0.0") is True


def test_inventory_host_filter_normalizes_os_and_arch_aliases(
    monkeypatch,
) -> None:
    monkeypatch.setattr(inventory, "_host_arch", lambda: "x64")

    assert (
        inventory._is_host_only(
            {"os": ["darwin/amd64"], "platforms": [], "environment": ""},
            "macos",
        )
        is False
    )
    assert (
        inventory._is_host_only(
            {"os": ["darwin/arm64"], "platforms": [], "environment": ""},
            "macos",
        )
        is True
    )
    assert (
        inventory._is_host_only(
            {"os": [], "arch": ["arm64"], "platforms": [], "environment": ""},
            "macos",
        )
        is True
    )
    assert (
        inventory._is_host_only(
            {
                "os": [],
                "arch": [],
                "platform_sources": {"linux-arm64": {"asset_pattern": "linux"}},
                "environment": "",
            },
            "macos",
        )
        is False
    )


def test_inventory_linux_asset_override_does_not_make_tool_host_only(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text(
        '[tools."github:org/tool"]\n'
        'version = "1.2.0"\n'
        '\n[tools."github:org/tool".platforms.linux-arm64]\n'
        'asset_pattern = "tool-linux-arm64.tar.gz"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(inventory, "_host_arch", lambda: "arm64")

    record = inventory._inventory(config_dir)["\0github:org/tool"]

    assert set(record["platform_sources"]) == {"linux-arm64"}
    assert inventory._is_host_only(record, "macos") is False


def test_inventory_major_policy_excludes_date_tag_transitions() -> None:
    assert inventory._major("2026-10-29", "2027-01-05") is False
    assert inventory._major("unknown-tag", "next-tag") is True


def test_arch_only_restriction_is_widened_for_supplemental_query(
    tmp_path: Path, monkeypatch
) -> None:
    root = _root(tmp_path)
    config = root / inventory.CONFIG_RELATIVE / "config.pc.toml"
    config.write_text('[tools]\nollama = { version = "0.40.18", arch = ["arm64"] }\n')
    monkeypatch.setattr(inventory, "_host_os", lambda: "linux")
    monkeypatch.setattr(inventory, "_host_arch", lambda: "x64")
    fake = _fake_mise(tmp_path)

    rows = inventory.reconcile(root, [], str(fake), mise._isolated_config)

    assert any(row["name"] == "ollama" and row["status"] == "candidate" for row in rows)
    calls = [
        json.loads(line)
        for line in fake.with_suffix(fake.suffix + ".calls").read_text().splitlines()
    ]
    config_args = [call["args"] for call in calls if call["args"][0] == "config"]
    assert any('tools."ollama".arch' in args for args in config_args)
    assert any('tools."ollama".os' in args for args in config_args)


def test_inventory_rejects_missing_outdated_versions_as_incomplete(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(inventory, "_host_os", lambda: "macos")
    root = _root(tmp_path)
    config = root / inventory.CONFIG_RELATIVE
    (config / "config.container.toml").write_text(
        '[tools]\ntailscale = { version = "1.104.7", os = ["linux"] }\n'
    )
    fake = tmp_path / "mise-incomplete"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if sys.argv[1] == 'config': raise SystemExit(0)\n"
        "print(json.dumps({'tailscale': {'requested': '1.104.7', 'latest': None}}))\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)

    rows = inventory.reconcile(root, [], str(fake), mise._isolated_config)

    errors = [row for row in rows if row["status"] == "error"]
    assert any("missing old or latest" in row["reason"] for row in errors)


def test_reconcile_inherits_supplemental_candidate_at_config_owner(
    tmp_path: Path, monkeypatch
) -> None:
    root = _root(tmp_path)
    config = root / inventory.CONFIG_RELATIVE
    (config / "config.toml").write_text(
        '[tools]\npython = { version = "3.14", os = ["windows"] }\n'
    )
    (config / "mise.pc.lock").write_text(
        '[[tools.python]]\nversion = "3.14.2"\nbackend = "aqua:python/cpython"\n'
    )
    monkeypatch.setattr(inventory, "_host_os", lambda: "linux")
    fake = tmp_path / "mise-python"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "if sys.argv[1] == 'config': raise SystemExit(0)\n"
        "bump = '--bump' in sys.argv\n"
        "print(json.dumps({'python': {'requested': '3.14', 'latest': '3.15.0' if bump else '3.14.9', 'bump': '3.15' if bump else None}}))\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)

    rows = inventory.reconcile(root, [], str(fake), mise._isolated_config)

    candidates = [
        row for row in rows if row["name"] == "python" and row["status"] == "candidate"
    ]
    assert candidates
    assert all(row["environment"] == "" for row in candidates)
    assert all(row["location"].endswith("config.toml") for row in candidates)


def test_supplemental_equal_target_prefers_in_range_request(
    tmp_path: Path, monkeypatch
) -> None:
    config = tmp_path / inventory.CONFIG_RELATIVE
    config.mkdir(parents=True)
    (config / "config.toml").write_text(
        '[tools]\npython = { version = "3.14", os = ["windows"] }\n'
    )
    monkeypatch.setattr(inventory, "_host_os", lambda: "linux")
    fake = tmp_path / "mise-equal-target"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if sys.argv[1] == 'config': raise SystemExit(0)\n"
        "print(json.dumps({'python': {'requested': '3.14', 'current': '3.14.9', "
        "'latest': '3.15.0', 'bump': '3.15' if '--bump' in sys.argv else None}}))\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)

    rows = inventory.reconcile(tmp_path, [], str(fake), mise._isolated_config)
    candidates = [row for row in rows if row.get("name") == "python"]

    assert {(row["candidate_kind"], row["new"]) for row in candidates} == {
        ("in-range", "3.15.0"),
        ("bump", "3.15.0"),
    }
    for row in candidates:
        row["status"] = "selected"
    policy._choose_candidate_rows(candidates)

    assert (
        next(row for row in candidates if row["candidate_kind"] == "in-range")["status"]
        == "selected"
    )
    bump = next(row for row in candidates if row["candidate_kind"] == "bump")
    assert bump["status"] == "skipped"
    assert "superseded by in-range" in bump["reason"]


def test_declared_environments_and_bootstrap_packages_are_observed(
    tmp_path: Path,
) -> None:
    config = tmp_path / mise.CONFIG_RELATIVE
    config.mkdir(parents=True)
    (config / "config.vm.toml").write_text(
        '[bootstrap.packages]\n"brew:tailscale" = "1.104.7"\n'
    )
    (config / "config.broken.toml").write_text("[tools\n")
    (config / "mise.pc.lock").write_text("lockfile_version = 5\n")

    assert mise._environments(config) == ["", "broken", "pc", "vm"]
    rows = mise._bootstrap_observations(config)
    tailscale = next(row for row in rows if row["name"] == "brew:tailscale")
    assert tailscale["environment"] == "vm"
    assert tailscale["status"] == tailscale["source_status"] == "observed"
    assert "not a pinned [tools] version" in tailscale["reason"]


def test_reconcile_surfaces_query_failures_instead_of_silently_dropping(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(inventory, "_host_os", lambda: "macos")
    root = _root(tmp_path)
    fake = tmp_path / "mise-fail"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "secret = 'not' + '-a-real-one'\n"
        "print('backend unavailable https://' + 'user:' + secret + '@example.invalid/path?token=' + secret, file=sys.stderr)\n"
        "sys.exit(7)\n",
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
    assert any("exit 7" in row["reason"] for row in errors)
    assert all("example.invalid" not in row["reason"] for row in errors)
    assert all("token=" not in row["reason"] for row in errors)
    assert any("original discovery failure" in row["reason"] for row in errors)
    assert any(row["status"] == "observed" and row["name"] == CPP_TOOL for row in rows)


def test_reconcile_marks_lock_only_tool_unsupported(tmp_path: Path) -> None:
    root = _root(tmp_path)
    config = root / inventory.CONFIG_RELATIVE
    (config / "mise.pc.lock").write_text(
        '[[tools.ghost]]\nversion = "1.2.3"\nbackend = "aqua:example/ghost"\n'
    )
    fake = _fake_mise(tmp_path)

    rows = inventory.reconcile(root, [], str(fake), mise._isolated_config)

    ghost = [row for row in rows if row["name"] == "ghost"]
    assert len(ghost) == 1
    assert ghost[0]["status"] == ghost[0]["source_status"] == "observed"
    assert "no config owner" in ghost[0]["reason"]


def test_reconcile_reports_malformed_lock_tool_records_as_errors(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    fake = _fake_mise(tmp_path)
    lock = root / inventory.CONFIG_RELATIVE / "mise.lock"
    lock.write_text(
        lock.read_text(encoding="utf-8") + '\n[tools.ghost]\nversion = "1.0.0"\n',
        encoding="utf-8",
    )

    rows = inventory.reconcile(root, [], str(fake), mise._isolated_config)

    errors = [row for row in rows if row["status"] == "error"]
    assert len(errors) == 1
    assert errors[0]["source_status"] == "error"
    assert "mise.lock" in errors[0]["reason"]
    assert "ghost" in errors[0]["reason"]


def test_http_tailscale_candidate_uses_native_release_candidate_channel(
    monkeypatch,
) -> None:
    channel_latest = []
    checksum_checks = []
    monkeypatch.setattr(
        inventory,
        "_tailscale_channel_latest",
        lambda channel: channel_latest.append(channel) or "1.106.4",
    )
    monkeypatch.setattr(
        inventory,
        "_tailscale_tarball_available",
        lambda version, channel: (
            version == "1.106.4" and channel == "release-candidate"
        ),
    )
    monkeypatch.setattr(
        inventory,
        "_tailscale_http_head_exists",
        lambda url: checksum_checks.append(url) or True,
    )
    record = {
        "name": "http:tailscale",
        "request": "1.106.3",
        "environment": "container",
        "location": "unix/home/.config/mise/config.container.toml",
        "platform_sources": inventory.tailscale_urls("release-candidate", "1.106.3"),
    }

    row = inventory._tailscale_candidate(record)

    assert channel_latest == ["release-candidate"]
    assert row["status"] == "candidate"
    assert row["new"] == "1.106.4"
    assert row["bump_request"] == "1.106.4"
    assert row["url"] == "https://pkgs.tailscale.com/release-candidate/"
    assert checksum_checks == [
        "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.4_arm64.tgz.sha256",
        "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.4_amd64.tgz.sha256",
    ]


def test_http_tailscale_missing_channel_checksum_is_held(monkeypatch) -> None:
    monkeypatch.setattr(
        inventory, "_tailscale_channel_latest", lambda _channel: "1.106.4"
    )
    monkeypatch.setattr(
        inventory, "_tailscale_tarball_available", lambda _version, _channel: True
    )
    monkeypatch.setattr(inventory, "_tailscale_http_head_exists", lambda _url: False)
    record = {
        "name": "http:tailscale",
        "request": "1.106.3",
        "environment": "container",
        "location": "unix/home/.config/mise/config.container.toml",
        "platform_sources": inventory.tailscale_urls("release-candidate", "1.106.3"),
    }

    row = inventory._tailscale_candidate(record)

    assert row["status"] == row["source_status"] == "held"
    assert row["new"] == "1.106.3"
