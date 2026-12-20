"""Tests for schema-first cross-OS `deps:audit`."""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

from deps_audit import auditor
from deps_audit.auditor import audit_dependencies
from dotfiles_py.generated.deps_audit_schema import (
    DepsAuditReturnCode,
    DepsAuditSourceKind,
    DepsAuditStatus,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_deps_audit_offline_covers_cross_os_configs_and_detects_skew(
    tmp_path: Path,
) -> None:
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    docker_dir = tmp_path / "docker" / "ubuntu"
    docker_dir.mkdir(parents=True)
    (tmp_path / "tasks" / "vm").mkdir(parents=True)

    (tmp_path / "mise.toml").write_text(
        'min_version = "2026.11.14"\n', encoding="utf-8"
    )
    (mise_dir / "config.toml").write_text(
        'min_version = "2026.11.13"\n[tools]\nhk = { version = "2.14.0" }\n',
        encoding="utf-8",
    )
    (mise_dir / "config.container.toml").write_text(
        '[tools]\ntailscale = { version = "1.104.7", os = ["linux"] }\n'
        '[bootstrap.packages]\n"apt:zsh" = "5.9-8ubuntu3"\n',
        encoding="utf-8",
    )
    (docker_dir / "Dockerfile").write_text(
        "FROM --platform=linux/arm64 ghcr.io/jdx/mise:2026.11.14@sha256:deadbeef AS mise\n"
        "FROM scratch\n"
        "FROM ubuntu:26.10@sha256:cafebabe AS runtime\n",
        encoding="utf-8",
    )
    (tmp_path / "tasks" / "vm" / "up").write_text(
        'MISE_VER="2026.11.14"\npackslip install --pin ps1_abc123\n',
        encoding="utf-8",
    )
    (tmp_path / "hk.pkl").write_text(
        'amends "https://raw.githubusercontent.com/ray-manaloto/hk-config/v1.2.0/presets.pkl"\n'
        'import "package://github.com/jdx/hk/releases/download/v2.13.0/hk@2.13.0#/Builtins.pkl"\n',
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.1.0"\ndependencies = ["pydantic==2.14.4"]\n',
        encoding="utf-8",
    )

    resp = audit_dependencies(
        tmp_path,
        offline=True,
        sources={
            DepsAuditSourceKind.MISE_BINARY,
            DepsAuditSourceKind.MISE_TOOL,
            DepsAuditSourceKind.UV_PACKAGE,
            DepsAuditSourceKind.OCI_IMAGE,
            DepsAuditSourceKind.HK_PRESET,
        },
        fail_on_outdated=True,
    )
    assert re.fullmatch(
        r"[0-9]{8}T[0-9]{6}\.[0-9]{9}(?:Z|[+-][0-9]{4})", resp.timestamp
    )
    assert resp.rc == 1
    by_name = {item.name: item for item in resp.items}
    assert by_name["mise"].status == DepsAuditStatus.OUTDATED
    assert "tailscale" in by_name
    assert by_name["tailscale"].os_scope == ["linux"]
    assert by_name["apt:zsh"].status == DepsAuditStatus.PINNED_HELD
    assert by_name["jdx/hk-builtins"].status == DepsAuditStatus.OUTDATED
    assert by_name["pydantic"].current_version == "2.14.4"
    assert by_name["ubuntu:26.10"].current_version == "sha256:cafebabe"
    assert "scratch" not in by_name


def test_deps_audit_reports_malformed_environment_fragment_as_mise_tool_error(
    tmp_path: Path,
) -> None:
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text(
        '[tools]\npython = "3.15.2"\n', encoding="utf-8"
    )
    (mise_dir / "config.container.toml").write_text(
        '[tools\npython = "3.15.3"\n', encoding="utf-8"
    )

    response = audit_dependencies(
        tmp_path,
        offline=True,
        sources={DepsAuditSourceKind.MISE_TOOL},
    )

    assert response.rc == 1
    assert response.summary.error == 1
    assert len(response.items) == 1
    assert response.items[0].source_kind == DepsAuditSourceKind.MISE_TOOL
    assert response.items[0].status == DepsAuditStatus.ERROR
    item_note = response.items[0].note or ""
    error_message = response.summary.errors[0].message or ""
    assert "config.container.toml" in item_note
    assert "config.container.toml" in error_message


def test_mise_tool_audit_keeps_shared_winner_provenance_and_role_coexistence(
    tmp_path: Path,
) -> None:
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    fragments = mise_dir / "conf.d"
    fragments.mkdir(parents=True)
    (fragments / "10-base.toml").write_text(
        '[tools]\npython = "3.13.0"\n', encoding="utf-8"
    )
    (fragments / "container-tools.toml").write_text(
        '[tools]\nnode = "26.14.0"\n', encoding="utf-8"
    )
    (mise_dir / "config.toml").write_text(
        '[tools]\npython = "3.14.0"\n', encoding="utf-8"
    )
    (mise_dir / "config.container.toml").write_text(
        '[tools]\npython = "3.15.2"\n', encoding="utf-8"
    )
    (mise_dir / "mise.lock").write_text(
        '[[tools.python]]\nversion = "3.14.0"\n[[tools.node]]\nversion = "26.14.0"\n',
        encoding="utf-8",
    )
    (mise_dir / "mise.container.lock").write_text(
        '[[tools.python]]\nversion = "3.15.2"\n', encoding="utf-8"
    )

    items = auditor._audit_mise_tools(tmp_path, offline=True)
    python_items = [item for item in items if item.name == "python"]
    node = next(item for item in items if item.name == "node")

    assert {item.file_path: item.current_version for item in python_items} == {
        "unix/home/.config/mise/config.toml": "3.14.0",
        "unix/home/.config/mise/config.container.toml": "3.15.2",
    }
    assert all(item.status == DepsAuditStatus.CURRENT for item in python_items)
    assert node.file_path == "unix/home/.config/mise/conf.d/container-tools.toml"
    assert node.os_scope == ["macos", "linux", "container", "vm"]
    assert node.status == DepsAuditStatus.CURRENT


def test_mise_tool_audit_uses_winning_shared_alias_for_fragmented_tool(
    tmp_path: Path,
) -> None:
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    fragments = mise_dir / "conf.d"
    fragments.mkdir(parents=True)
    (fragments / "10-old-alias.toml").write_text(
        '[tool_alias]\ntailscale = "http:old"\n', encoding="utf-8"
    )
    amd_url = "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.3_amd64.tgz"
    arm_url = "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.3_arm64.tgz"
    (fragments / "20-tool.toml").write_text(
        '[tools.tailscale]\nversion = "1.106.3"\n'
        "[tools.tailscale.platforms.linux-x64]\n"
        f'url = "{amd_url}"\n'
        "[tools.tailscale.platforms.linux-arm64]\n"
        f'url = "{arm_url}"\n',
        encoding="utf-8",
    )
    (mise_dir / "config.toml").write_text(
        '[tool_alias]\ntailscale = "http:winner"\n', encoding="utf-8"
    )
    (mise_dir / "mise.lock").write_text(
        '[[tools.tailscale]]\nversion = "1.106.3"\nbackend = "http:winner"\n'
        '[tools.tailscale."platforms.linux-arm64"]\n'
        'checksum = "sha256:' + "a" * 64 + f'"\nurl = "{arm_url}"\n'
        '[tools.tailscale."platforms.linux-x64"]\n'
        'checksum = "sha256:' + "b" * 64 + f'"\nurl = "{amd_url}"\n',
        encoding="utf-8",
    )

    item = next(
        item
        for item in auditor._audit_mise_tools(tmp_path, offline=True)
        if item.name == "tailscale"
    )

    assert item.file_path == "unix/home/.config/mise/conf.d/20-tool.toml"
    assert item.status == DepsAuditStatus.CURRENT


def test_mise_tool_audit_accepts_multiple_configured_versions(
    tmp_path: Path,
) -> None:
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text(
        '[tools]\npython = ["3.13.0", { version = "3.14.0" }]\n',
        encoding="utf-8",
    )
    (mise_dir / "mise.lock").write_text(
        '[[tools.python]]\nversion = "3.13.0"\n[[tools.python]]\nversion = "3.14.0"\n',
        encoding="utf-8",
    )

    items = auditor._audit_mise_tools(tmp_path, offline=True)

    assert [(item.name, item.current_version) for item in items] == [
        ("python", "3.13.0"),
        ("python", "3.14.0"),
    ]
    assert all(item.status == DepsAuditStatus.CURRENT for item in items)


@pytest.mark.parametrize(
    "source", [DepsAuditSourceKind.MISE_TOOL, DepsAuditSourceKind.HK_PRESET]
)
def test_deps_audit_reports_missing_base_mise_config(
    tmp_path: Path, source: DepsAuditSourceKind
) -> None:
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (tmp_path / "hk.pkl").write_text(
        'import "package://github.com/jdx/hk/releases/download/v2.14.0/hk@2.14.0#/Builtins.pkl"\n',
        encoding="utf-8",
    )

    response = audit_dependencies(tmp_path, offline=True, sources={source})

    assert response.rc == 1
    assert response.summary.error == 1
    assert len(response.items) == 1
    assert response.items[0].source_kind == source
    assert response.items[0].status == DepsAuditStatus.ERROR
    assert "missing required unix/home/.config/mise/config.toml" in (
        response.items[0].note or ""
    )


@pytest.mark.parametrize(
    "source", [DepsAuditSourceKind.MISE_TOOL, DepsAuditSourceKind.HK_PRESET]
)
def test_deps_audit_reports_malformed_tools_section(
    tmp_path: Path, source: DepsAuditSourceKind
) -> None:
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text('tools = "not-a-table"\n', encoding="utf-8")
    (tmp_path / "hk.pkl").write_text(
        'import "package://github.com/jdx/hk/releases/download/v2.14.0/hk@2.14.0#/Builtins.pkl"\n',
        encoding="utf-8",
    )

    response = audit_dependencies(tmp_path, offline=True, sources={source})

    assert response.rc == 1
    assert response.summary.error == 1
    assert len(response.items) == 1
    assert response.items[0].source_kind == source
    assert response.items[0].status == DepsAuditStatus.ERROR
    assert "expected [tools] to be a TOML table" in (response.items[0].note or "")


@pytest.mark.parametrize(
    "source", [DepsAuditSourceKind.MISE_TOOL, DepsAuditSourceKind.HK_PRESET]
)
def test_deps_audit_catches_shared_config_validation_value_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: DepsAuditSourceKind,
) -> None:
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text("", encoding="utf-8")
    (tmp_path / "hk.pkl").write_text(
        'import "package://github.com/jdx/hk/releases/download/v2.14.0/hk@2.14.0#/Builtins.pkl"\n',
        encoding="utf-8",
    )

    def invalid_shared_config(_mise_dir: Path) -> dict[str, object]:
        raise ValueError("shared config shape validation failed")

    monkeypatch.setattr(auditor, "global_config", invalid_shared_config)
    response = audit_dependencies(tmp_path, offline=True, sources={source})

    assert response.rc == 1
    assert response.summary.error == 1
    assert len(response.items) == 1
    assert response.items[0].source_kind == source
    assert response.items[0].status == DepsAuditStatus.ERROR
    assert "shared config shape validation failed" in (response.items[0].note or "")


def test_deps_audit_reports_malformed_shared_fragment_as_hk_preset_error(
    tmp_path: Path,
) -> None:
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    fragments = mise_dir / "conf.d"
    fragments.mkdir(parents=True)
    (mise_dir / "config.toml").write_text('[tools]\nhk = "2.14.0"\n', encoding="utf-8")
    (fragments / "broken.toml").write_text('[tools\nhk = "2.15.0"\n', encoding="utf-8")
    (tmp_path / "hk.pkl").write_text(
        'import "package://github.com/jdx/hk/releases/download/v2.14.0/hk@2.14.0#/Builtins.pkl"\n',
        encoding="utf-8",
    )

    with pytest.raises(tomllib.TOMLDecodeError, match=r"broken\.toml.*Expected"):
        auditor.global_config(mise_dir)

    response = audit_dependencies(
        tmp_path,
        offline=True,
        sources={DepsAuditSourceKind.HK_PRESET},
    )

    assert response.rc == 1
    assert response.summary.error == 1
    assert len(response.items) == 1
    assert response.items[0].source_kind == DepsAuditSourceKind.HK_PRESET
    assert response.items[0].status == DepsAuditStatus.ERROR
    item_note = response.items[0].note or ""
    error_message = response.summary.errors[0].message or ""
    assert "shared mise configuration" in item_note
    assert "broken.toml" in item_note
    assert "Expected ']'" in item_note
    assert "broken.toml" in error_message
    assert "Expected ']'" in error_message


def test_deps_audit_online_handles_unknowns_prereleases_pep440_tailscale_and_kb(
    tmp_path: Path, monkeypatch
) -> None:
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    docker_dir = tmp_path / "docker" / "ubuntu"
    docker_dir.mkdir(parents=True)
    (tmp_path / "tasks" / "vm").mkdir(parents=True)
    (tmp_path / "tasks" / "env").mkdir(parents=True)
    (tmp_path / ".github" / "workflows").mkdir(parents=True)

    (tmp_path / "mise.toml").write_text(
        'min_version = "2026.11.14"\n', encoding="utf-8"
    )
    (mise_dir / "config.toml").write_text(
        'min_version = "2026.11.14"\n[tools]\npython = "3.15.2"\nhk = "2.14.0"\n',
        encoding="utf-8",
    )
    (mise_dir / "config.container.toml").write_text(
        '[tools]\ntailscale = { version = "1.104.7", os = ["linux"] }\n',
        encoding="utf-8",
    )
    (docker_dir / "Dockerfile").write_text(
        "FROM --platform=linux/arm64 ghcr.io/jdx/mise:2026.11.14@sha256:aaaa\n",
        encoding="utf-8",
    )
    (tmp_path / "tasks" / "vm" / "up").write_text(
        'MISE_VER="2026.11.14"\nPACKSLIP_MISE_PIN="ps1_xyz"\n',
        encoding="utf-8",
    )
    (tmp_path / "tasks" / "env" / "doctor").write_text(
        'version_ge "${mise_ver}" "2026.11.14"\n', encoding="utf-8"
    )
    (tmp_path / ".github" / "workflows" / "ci.yml").write_text(
        "steps:\n  - uses: jdx/mise-action@123\n    with:\n      version: 2026.11.14\n",
        encoding="utf-8",
    )
    (tmp_path / "hk.pkl").write_text(
        'amends "https://raw.githubusercontent.com/ray-manaloto/hk-config/v1.0.0/presets.pkl"\n'
        'import "package://github.com/jdx/hk/releases/download/v2.14.0/hk@2.14.0#/Builtins.pkl"\n',
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.1.0"\n'
        'dependencies = ["dirty-equals==0.11.0", "dirty-equals==0.11.0"]\n',
        encoding="utf-8",
    )

    kb_dir = tmp_path / "kb"
    (kb_dir / "prototype" / "kb").mkdir(parents=True)
    kb_state = tmp_path / "kb_state"
    kb_state.mkdir()
    (kb_state / "pins.json").write_text(
        json.dumps(
            {
                "/tmp/repos/tailscale-tailscale": {
                    "name": "tailscale-tailscale",
                    "ref": "v1.104.7",
                    "commit": "abc123",
                },
                "/tmp/repos/mise-mise": {
                    "name": "mise-mise",
                    "ref": "v2026.11.14",
                    "commit": "def456",
                },
            }
        ),
        encoding="utf-8",
    )
    (kb_dir / "prototype" / "kb" / "__init__.py").write_text("", encoding="utf-8")
    (kb_dir / "prototype" / "kb" / "snap.py").write_text(
        "def outdated():\n"
        "    return [\n"
        "        {'name': 'tailscale-tailscale', 'ref': 'v1.104.7', 'state': 'OUTDATED', 'newest': 'v1.106.0'},\n"
        "        {'name': 'mise-mise', 'ref': 'v2026.11.14', 'state': 'current', 'newest': 'v2026.11.14'},\n"
        "    ]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("KB_STATE", str(kb_state))

    # Offline KB reads $KB_STATE/pins.json using rec["name"]
    kb_off = audit_dependencies(
        tmp_path,
        offline=True,
        sources={DepsAuditSourceKind.KB_WORKSPACE},
        kb_root=kb_dir,
    )
    kb_names = {i.name: i for i in kb_off.items}
    assert "tailscale-tailscale" in kb_names
    assert kb_names["tailscale-tailscale"].status == DepsAuditStatus.PINNED_HELD
    assert kb_names["mise-mise"].status == DepsAuditStatus.CURRENT

    # Mocked online probes: failed upstream -> UNKNOWN + RET_PARTIAL; 3.16.0a2 skipped; 0.11.0 == 0.11.
    monkeypatch.setattr(
        auditor, "_gh_latest_tag", lambda _repo: (None, "https://github.com/x/y")
    )
    monkeypatch.setattr(
        auditor.subprocess,
        "check_output",
        lambda cmd, **_kw: (
            (
                "3.15.2\n3.16.0a2\n"
                if cmd[:2] == ["mise", "ls-remote"] and cmd[2] == "python"
                else ("2.14.0\n" if cmd[2] == "hk" else "1.104.7\n1.106.0\n")
            )
            if cmd[:2] == ["mise", "ls-remote"]
            else (_ for _ in ()).throw(OSError("docker down"))
        ),
    )
    monkeypatch.setattr(
        auditor,
        "_http_json",
        lambda url: {"info": {"version": "0.11"}} if "dirty-equals" in url else None,
    )
    monkeypatch.setattr(auditor, "_http_head_exists", lambda _url: False)
    monkeypatch.setattr(
        auditor,
        "_http_text",
        lambda url: (
            '<a href="tailscale_1.106.0_amd64.tgz">amd64</a>'
            '<a href="tailscale_1.106.0_arm64.tgz">arm64</a>'
            if "/stable/" in url
            else None
        ),
    )

    online = audit_dependencies(
        tmp_path,
        offline=False,
        sources={
            DepsAuditSourceKind.MISE_BINARY,
            DepsAuditSourceKind.MISE_TOOL,
            DepsAuditSourceKind.UV_PACKAGE,
            DepsAuditSourceKind.OCI_IMAGE,
            DepsAuditSourceKind.HK_PRESET,
            DepsAuditSourceKind.KB_WORKSPACE,
        },
        kb_root=kb_dir,
    )
    by_name = {i.name: i for i in online.items}
    assert by_name["mise"].status == DepsAuditStatus.UNKNOWN
    assert by_name["ray-manaloto/hk-config"].status == DepsAuditStatus.UNKNOWN
    assert by_name["jdx/hk-builtins"].status == DepsAuditStatus.UNKNOWN
    assert by_name["ghcr.io/jdx/mise:2026.11.14"].status == DepsAuditStatus.UNKNOWN
    assert by_name["python"].status == DepsAuditStatus.CURRENT
    assert by_name["dirty-equals"].status == DepsAuditStatus.CURRENT
    assert by_name["tailscale"].status == DepsAuditStatus.UNKNOWN
    assert online.summary.returns[0].code == DepsAuditReturnCode.RET_PARTIAL


def test_deps_audit_tailscale_uses_configured_release_channel(
    tmp_path: Path, monkeypatch
) -> None:
    _write_tailscale_config(tmp_path)
    seen_urls: list[str] = []

    def http_text(url: str) -> str:
        seen_urls.append(url)
        assert "/release-candidate/" in url
        return (
            '<a href="tailscale_1.106.4_amd64.tgz">amd64</a>'
            '<a href="tailscale_1.106.4_arm64.tgz">arm64</a>'
        )

    def head_exists(url: str) -> bool:
        seen_urls.append(url)
        return "/release-candidate/tailscale_1.106.4_" in url

    monkeypatch.setattr(auditor, "_http_text", http_text)
    monkeypatch.setattr(auditor, "_http_head_exists", head_exists)

    items = auditor._audit_mise_tools(tmp_path, offline=False)

    tailscale = next(item for item in items if item.name == "tailscale")
    assert tailscale.current_version == "1.106.3"
    assert tailscale.latest_version == "1.106.4"
    assert tailscale.status == DepsAuditStatus.OUTDATED
    assert any(url.endswith("/release-candidate/") for url in seen_urls)
    assert all("/release-candidate/" in url for url in seen_urls)
    assert {url.rsplit("/", 1)[-1] for url in seen_urls if url.endswith(".tgz")} == {
        "tailscale_1.106.4_amd64.tgz",
        "tailscale_1.106.4_arm64.tgz",
    }


def _write_tailscale_config(tmp_path: Path, *, arm_url: str | None = None) -> None:
    arm_url = arm_url or (
        "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.3_arm64.tgz"
    )
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True, exist_ok=True)
    base_config = mise_dir / "config.toml"
    if not base_config.exists():
        base_config.write_text("[tools]\n", encoding="utf-8")
    (mise_dir / "config.container.toml").write_text(
        '[tools."http:tailscale"]\nversion = "1.106.3"\n'
        '[tools."http:tailscale".platforms.linux-x64]\n'
        'url = "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.3_amd64.tgz"\n'
        '[tools."http:tailscale".platforms.linux-arm64]\n'
        f'url = "{arm_url}"\n',
        encoding="utf-8",
    )


def test_tailscale_channel_reads_version_templated_urls() -> None:
    base = "https://pkgs.tailscale.com/stable/tailscale_{{ version }}_"
    spec = {
        "version": "1.106.4",
        "platforms": {
            "linux-x64": {"url": base + "amd64.tgz"},
            "linux-arm64": {"url": base + "arm64.tgz"},
        },
    }

    assert auditor._tailscale_channel(spec) == "stable"
    spec["platforms"]["linux-arm64"] = {
        "url": base.replace("stable", "unstable") + "arm64.tgz"
    }
    assert auditor._tailscale_channel(spec) is None


def test_tailscale_audit_ignores_checksum_links_and_does_not_claim_current(
    tmp_path: Path, monkeypatch
) -> None:
    _write_tailscale_config(tmp_path)
    head_calls: list[str] = []
    monkeypatch.setattr(
        auditor,
        "_http_text",
        lambda _url: (
            '<a href="tailscale_1.106.3_amd64.tgz.sha256">amd64 checksum</a>'
            '<a href="tailscale_1.106.3_arm64.tgz.sha256">arm64 checksum</a>'
        ),
    )
    monkeypatch.setattr(
        auditor, "_http_head_exists", lambda url: head_calls.append(url) or True
    )

    item = next(
        item
        for item in auditor._audit_mise_tools(tmp_path, offline=False)
        if item.name == "tailscale"
    )

    assert item.status == DepsAuditStatus.UNKNOWN
    assert item.latest_version is None
    assert head_calls == []


def test_tailscale_audit_transport_failure_is_unknown(
    tmp_path: Path, monkeypatch
) -> None:
    _write_tailscale_config(tmp_path)
    monkeypatch.setattr(
        auditor,
        "_http_text",
        lambda _url: (
            '<a href="tailscale_1.106.4_amd64.tgz">amd64</a>'
            '<a href="tailscale_1.106.4_arm64.tgz">arm64</a>'
        ),
    )

    def head_exists(url: str) -> bool | None:
        return None if url.endswith("arm64.tgz") else True

    monkeypatch.setattr(auditor, "_http_head_exists", head_exists)

    item = next(
        item
        for item in auditor._audit_mise_tools(tmp_path, offline=False)
        if item.name == "tailscale"
    )

    assert item.status == DepsAuditStatus.UNKNOWN
    assert item.latest_version == "1.106.4"


@pytest.mark.parametrize(
    "arm_url",
    [
        "https://pkgs.tailscale.com/stable/tailscale_1.106.3_arm64.tgz",
        "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.3_amd64.tgz",
        "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.3_arm64.tgz?mirror=1",
    ],
)
def test_tailscale_audit_rejects_mixed_or_unrecognized_platform_channels(
    tmp_path: Path, monkeypatch, arm_url: str
) -> None:
    _write_tailscale_config(tmp_path, arm_url=arm_url)
    listing_calls: list[str] = []
    monkeypatch.setattr(
        auditor, "_http_text", lambda url: listing_calls.append(url) or ""
    )

    item = next(
        item
        for item in auditor._audit_mise_tools(tmp_path, offline=False)
        if item.name == "tailscale"
    )

    assert item.status == DepsAuditStatus.UNKNOWN
    assert listing_calls == []


def test_tailscale_malformed_listing_link_does_not_drop_other_mise_results(
    tmp_path: Path, monkeypatch
) -> None:
    _write_tailscale_config(tmp_path)
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    (mise_dir / "config.toml").write_text(
        '[tools]\npython = "3.15.2"\n', encoding="utf-8"
    )
    monkeypatch.setattr(
        auditor,
        "_http_text",
        lambda _url: '<a href="https://[malformed">bad</a>',
    )
    monkeypatch.setattr(
        auditor,
        "_probe_mise_tool_remote",
        lambda *_args, **_kwargs: ("3.15.3", None),
    )

    items = auditor._audit_mise_tools(tmp_path, offline=False)
    by_name = {item.name: item for item in items}

    assert by_name["tailscale"].status == DepsAuditStatus.UNKNOWN
    assert by_name["python"].status == DepsAuditStatus.OUTDATED


def test_tailscale_audit_does_not_treat_older_release_as_an_update(
    tmp_path: Path, monkeypatch
) -> None:
    _write_tailscale_config(tmp_path)
    monkeypatch.setattr(
        auditor,
        "_http_text",
        lambda _url: (
            '<a href="tailscale_1.106.2_amd64.tgz">amd64</a>'
            '<a href="tailscale_1.106.2_arm64.tgz">arm64</a>'
        ),
    )
    monkeypatch.setattr(auditor, "_http_head_exists", lambda _url: True)

    item = next(
        item
        for item in auditor._audit_mise_tools(tmp_path, offline=False)
        if item.name == "tailscale"
    )

    assert item.current_version == "1.106.3"
    assert item.latest_version == "1.106.2"
    assert item.status == DepsAuditStatus.CURRENT


def test_tailscale_literal_backend_uses_display_identity_and_lock_key(
    tmp_path: Path,
) -> None:
    _write_tailscale_config(tmp_path)
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    (mise_dir / "mise.lock").write_text("[tools]\n", encoding="utf-8")
    (mise_dir / "mise.container.lock").write_text(
        '[[tools."http:tailscale"]]\n'
        'version = "1.106.3"\nbackend = "http:tailscale"\n'
        '[tools."http:tailscale"."platforms.linux-arm64"]\n'
        'checksum = "sha256:' + "a" * 64 + '"\n'
        'url = "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.3_arm64.tgz"\n'
        '[tools."http:tailscale"."platforms.linux-x64"]\n'
        'checksum = "sha256:' + "b" * 64 + '"\n'
        'url = "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.3_amd64.tgz"\n',
        encoding="utf-8",
    )

    item = next(
        item
        for item in auditor._audit_mise_tools(tmp_path, offline=True)
        if item.name == "tailscale"
    )

    assert item.current_version == "1.106.3"
    assert item.status == DepsAuditStatus.CURRENT


@pytest.mark.parametrize(
    "checksum",
    ["sha256:", "sha256:" + "a" * 63, "sha256:" + "g" * 64, "sha256:" + "a" * 65],
)
def test_tailscale_offline_audit_rejects_malformed_checksum(
    tmp_path: Path, checksum: str
) -> None:
    _write_tailscale_config(tmp_path)
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    (mise_dir / "mise.lock").write_text("[tools]\n", encoding="utf-8")
    (mise_dir / "mise.container.lock").write_text(
        '[[tools."http:tailscale"]]\n'
        'version = "1.106.3"\nbackend = "http:tailscale"\n'
        '[tools."http:tailscale"."platforms.linux-arm64"]\n'
        f'checksum = "{checksum}"\n'
        'url = "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.3_arm64.tgz"\n'
        '[tools."http:tailscale"."platforms.linux-x64"]\n'
        'checksum = "sha256:' + "b" * 64 + '"\n'
        'url = "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.3_amd64.tgz"\n',
        encoding="utf-8",
    )

    item = next(
        item
        for item in auditor._audit_mise_tools(tmp_path, offline=True)
        if item.name == "tailscale"
    )

    assert item.current_version == "1.106.3"
    assert item.status == DepsAuditStatus.OUTDATED


@pytest.mark.parametrize(
    ("lock_name", "lock_key", "backend"),
    [
        ("mise.container.lock", "tailscale", "http:tailscale"),
        ("mise.lock", "http:tailscale", "http:tailscale"),
        ("mise.container.lock", "http:tailscale", "http:tailscale"),
    ],
)
def test_tailscale_offline_audit_rejects_backend_or_environment_drift(
    tmp_path: Path, lock_name: str, lock_key: str, backend: str
) -> None:
    _write_tailscale_config(tmp_path)
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    (mise_dir / "mise.lock").write_text("[tools]\n", encoding="utf-8")
    (mise_dir / lock_name).write_text(
        f'[[tools."{lock_key}"]]\nversion = "1.106.3"\nbackend = "{backend}"\n',
        encoding="utf-8",
    )

    item = next(
        item
        for item in auditor._audit_mise_tools(tmp_path, offline=True)
        if item.name == "tailscale"
    )

    assert item.status == DepsAuditStatus.OUTDATED
    assert "mise.container.lock" in (item.note or "")


def test_deps_audit_cli_help_and_repo_offline_json(tmp_path: Path) -> None:
    help_proc = subprocess.run(
        ["bash", str(REPO_ROOT / "tasks" / "deps" / "audit"), "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "deps-audit" in help_proc.stdout
    assert "--offline" in help_proc.stdout

    json_proc = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "tasks" / "deps" / "audit"),
        ],
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "usage_offline": "true",
            "usage_json": "true",
            "usage_state_dir": str(tmp_path / "state"),
            "usage_write_log": "true",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(json_proc.stdout)
    assert payload["command"] == "deps:audit"
    assert payload["offline"] is True
    assert payload["rc"] == 0
    names = {i["name"] for i in payload["items"]}
    assert "tailscale" in names
    assert "agent-browser" in names
    assert "bun" in names
    hk_cfg = next(i for i in payload["items"] if i["name"] == "ray-manaloto/hk-config")
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", hk_cfg["current_version"])
    assert (tmp_path / "state" / "deps-audit.log.jsonl").is_file()


def test_kb_outdated_timeout_scales_with_pin_count(tmp_path: Path) -> None:
    from deps_audit import auditor

    pins = tmp_path / "pins.json"
    pins.write_text(
        json.dumps({f"r{i}": {"name": f"n{i}"} for i in range(85)}), encoding="utf-8"
    )
    # 85 pins took 31.5 s live; the old fixed 30 s limit killed the probe.
    assert auditor._kb_outdated_timeout_s(pins) > 31.5 * 2
    pins.write_text("{}", encoding="utf-8")
    assert auditor._kb_outdated_timeout_s(pins) == auditor.KB_OUTDATED_MIN_TIMEOUT_S
    pins.write_text(json.dumps({f"r{i}": {} for i in range(10_000)}), encoding="utf-8")
    assert auditor._kb_outdated_timeout_s(pins) == auditor.KB_OUTDATED_MAX_TIMEOUT_S
    pins.write_text("not json", encoding="utf-8")
    assert auditor._kb_outdated_timeout_s(pins) == auditor.KB_OUTDATED_MIN_TIMEOUT_S


def test_kb_outdated_probe_uses_scaled_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deps_audit import auditor

    kb_dir = tmp_path / "kb"
    (kb_dir / "prototype" / "kb").mkdir(parents=True)
    (kb_dir / "prototype" / "kb" / "snap.py").write_text("", encoding="utf-8")
    kb_state = tmp_path / "kb_state"
    kb_state.mkdir()
    (kb_state / "pins.json").write_text(
        json.dumps({f"r{i}": {"name": f"n{i}"} for i in range(85)}), encoding="utf-8"
    )
    monkeypatch.setenv("KB_STATE", str(kb_state))
    seen: list[float] = []

    def fake_run(*args, **kwargs):
        seen.append(kwargs["timeout"])
        return subprocess.CompletedProcess(args[0], 0, stdout="[]", stderr="")

    monkeypatch.setattr(auditor.subprocess, "run", fake_run)
    auditor._audit_kb_workspace(kb_dir, offline=False)
    assert seen and seen[0] > 30


def test_uv_package_filter_is_applied_before_registry_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["first-pkg==1.0", "excluded-pkg==2.0"]\n',
        encoding="utf-8",
    )
    requested: list[str] = []

    def http_json(url: str) -> dict[str, object]:
        requested.append(url)
        return {"info": {"version": "1.1"}}

    monkeypatch.setattr(auditor, "_http_json", http_json)
    response = audit_dependencies(
        tmp_path,
        sources={DepsAuditSourceKind.UV_PACKAGE},
        uv_package_names={"first_pkg"},
    )

    assert requested == ["https://pypi.org/pypi/first-pkg/json"]
    assert [item.name for item in response.items] == ["first-pkg"]
