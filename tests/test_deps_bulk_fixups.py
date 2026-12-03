from __future__ import annotations

import importlib.util
import json
import re
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

import pytest

REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "deps_bulk_fixups", REPO / "tasks/py/deps_bulk_fixups.py"
)
assert SPEC is not None and SPEC.loader is not None
deps_bulk_fixups = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deps_bulk_fixups)
REGISTRY_PATH = deps_bulk_fixups.REGISTRY_PATH


def _registry(root: Path) -> None:
    path = root / REGISTRY_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).parents[1] / REGISTRY_PATH
    path.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    schema_source = Path(__file__).parents[1] / "schemas/deps_bulk_fixups.schema.json"
    schema_target = root / "schemas/deps_bulk_fixups.schema.json"
    schema_target.parent.mkdir(parents=True, exist_ok=True)
    schema_target.write_text(
        schema_source.read_text(encoding="utf-8"), encoding="utf-8"
    )


def test_registry_declares_all_required_special_cases() -> None:
    root = Path(__file__).parents[1]
    fixups = deps_bulk_fixups.load_registry(root)
    assert {"ollama", "pypi:*", "mise", "llvm", "hk", "tailscale"} <= fixups.keys()
    assert fixups["ollama"].get("aliases", []) == []
    assert fixups["tailscale"]["aliases"] == ["brew:tailscale"]


def test_registry_accepts_a_new_dependency_entry_without_schema_changes(
    tmp_path: Path,
) -> None:
    _registry(tmp_path)
    path = tmp_path / REGISTRY_PATH
    registry = json.loads(path.read_text(encoding="utf-8"))
    registry["fixups"]["example-tool"] = {
        "kind": "lockstep_note",
        "description": "An additional dependency special case.",
        "files": registry["fixups"]["hk"]["files"],
    }
    path.write_text(json.dumps(registry), encoding="utf-8")
    assert "example-tool" in deps_bulk_fixups.load_registry(tmp_path)


@pytest.mark.parametrize(
    ("second_name", "second_alias"),
    [("other", "brew:tailscale"), ("brew:tailscale", "alternate:tailscale")],
)
def test_registry_rejects_duplicate_or_colliding_aliases(
    tmp_path: Path, second_name: str, second_alias: str
) -> None:
    _registry(tmp_path)
    path = tmp_path / REGISTRY_PATH
    registry = json.loads(path.read_text(encoding="utf-8"))
    registry["fixups"][second_name] = {
        "kind": "tailscale_asset_check",
        "description": "A conflicting alias fixture.",
        "aliases": [second_alias],
    }
    path.write_text(json.dumps(registry), encoding="utf-8")
    with pytest.raises(RuntimeError, match="alias"):
        deps_bulk_fixups.load_registry(tmp_path)


@pytest.mark.parametrize(("name", "version"), [("ollama", "0.40.19"), ("hk", "2.15.0")])
def test_mutating_fixups_reject_missing_file_entries(
    tmp_path: Path, name: str, version: str
) -> None:
    _registry(tmp_path)
    path = tmp_path / REGISTRY_PATH
    registry = json.loads(path.read_text(encoding="utf-8"))
    del registry["fixups"][name]["files"]
    path.write_text(json.dumps(registry), encoding="utf-8")

    with pytest.raises(RuntimeError, match=r"requires at least one configured file"):
        deps_bulk_fixups.apply(tmp_path, {"name": name, "old": version, "new": version})


def test_fixup_schema_requires_files_for_mutating_handlers() -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(
        (REPO / "schemas/deps_bulk_fixups.schema.json").read_text(encoding="utf-8")
    )
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)
    registry = json.loads((REPO / REGISTRY_PATH).read_text(encoding="utf-8"))
    assert validator.is_valid(registry)

    for name in ("ollama", "hk"):
        invalid = json.loads(json.dumps(registry))
        del invalid["fixups"][name]["files"]
        assert not validator.is_valid(invalid)


def test_ollama_fixup_updates_all_three_pins_idempotently(tmp_path: Path) -> None:
    _registry(tmp_path)
    files = {
        "unix/home/.config/mise/config.pc.toml": 'ollama = "0.40.18"\n',
        "tasks/hub/up": 'ollama_ver="0.40.18"\n',
        "unix/home/.config/mise/lib/pc_hub/config.py": 'OLLAMA_VERSION = "0.40.18"\n',
    }
    for relative_path, content in files.items():
        path = tmp_path / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    row = {"name": "ollama", "old": "0.40.18", "new": "0.40.19"}
    assert deps_bulk_fixups.apply(tmp_path, row)
    assert deps_bulk_fixups.apply(tmp_path, row)
    for relative_path in files:
        assert "0.40.19" in (tmp_path / relative_path).read_text(encoding="utf-8")


def test_ollama_fixup_refuses_unexpected_existing_pin(tmp_path: Path) -> None:
    _registry(tmp_path)
    path = tmp_path / "unix/home/.config/mise/config.pc.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('ollama = "0.40.17"\n', encoding="utf-8")
    with pytest.raises(RuntimeError, match="Unexpected version pin"):
        deps_bulk_fixups.apply(
            tmp_path, {"name": "ollama", "old": "0.40.18", "new": "0.40.19"}
        )


def test_actual_registry_updates_copies_of_tracked_ollama_targets(
    tmp_path: Path,
) -> None:
    targets = [
        "unix/home/.config/mise/config.pc.toml",
        "tasks/hub/up",
        "unix/home/.config/mise/lib/pc_hub/config.py",
    ]
    originals = {path: (REPO / path).read_bytes() for path in targets}
    versions = []
    patterns = [
        r'(?m)^ollama\s*=\s*"([^"]+)"$',
        r'(?m)^ollama_ver="([^"]+)"$',
        r'(?m)^OLLAMA_VERSION = "([^"]+)"$',
    ]
    for relative_path, pattern in zip(targets, patterns, strict=True):
        target = tmp_path / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(originals[relative_path])
        match = re.search(pattern, originals[relative_path].decode())
        assert match is not None
        versions.append(match.group(1))
    assert len(set(versions)) == 1
    old = versions[0]
    _registry(tmp_path)

    deps_bulk_fixups.apply(
        tmp_path,
        {"name": "ollama", "old": old, "new": "9.9.9"},
    )
    for relative_path in targets:
        assert '"9.9.9"' in (tmp_path / relative_path).read_text(encoding="utf-8")
        assert (REPO / relative_path).read_bytes() == originals[relative_path]


def test_pypi_fixup_marks_tool_for_isolated_mise_relock(tmp_path: Path) -> None:
    _registry(tmp_path)
    notes = deps_bulk_fixups.apply(
        tmp_path, {"name": "pypi:ruff", "old": "0.1", "new": "0.2"}
    )
    assert "isolated per-environment mise relock with uv on PATH" in notes[0]


def test_llvm_fixup_updates_release_version_and_three_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registry(tmp_path)
    dockerfile = tmp_path / "docker/ubuntu/Dockerfile"
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text(
        "ARG LLVM_VER=23.1.7\n"
        "ARG LLVM_SHA256_AMD64=old-amd64\n"
        "ARG LLVM_SHA256_ARM64=old-arm64\n"
        "ARG LLVM_SRC_SHA256=old-source\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        deps_bulk_fixups,
        "_github_json",
        lambda request_path: (
            {
                "tag_name": "llvmorg-23.1.8",
                "assets": [
                    {
                        "name": "LLVM-23.1.8-Linux-X64.tar.zst",
                        "digest": "sha256:" + "a" * 64,
                    },
                    {
                        "name": "LLVM-23.1.8-Linux-ARM64.tar.zst",
                        "digest": "sha256:" + "b" * 64,
                    },
                    {
                        "name": "llvm-project-23.1.8.src.tar.xz",
                        "digest": "sha256:" + "c" * 64,
                    },
                ],
            }
            if request_path == "repos/llvm/llvm-project/releases/tags/llvmorg-23.1.8"
            else None
        ),
    )
    deps_bulk_fixups.apply(tmp_path, {"name": "llvm", "old": "23.1.7", "new": "23.1.8"})
    result = dockerfile.read_text(encoding="utf-8")
    assert "ARG LLVM_VER=23.1.8" in result
    assert f"ARG LLVM_SHA256_AMD64={'a' * 64}" in result
    assert f"ARG LLVM_SHA256_ARM64={'b' * 64}" in result
    assert f"ARG LLVM_SRC_SHA256={'c' * 64}" in result


def test_llvm_fixup_rejects_missing_published_asset_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registry(tmp_path)
    path = tmp_path / "docker/ubuntu/Dockerfile"
    path.parent.mkdir(parents=True)
    original = "ARG LLVM_VER=23.1.7\nARG LLVM_SHA256_AMD64=old\nARG LLVM_SHA256_ARM64=old\nARG LLVM_SRC_SHA256=old\n"
    path.write_text(original, encoding="utf-8")
    monkeypatch.setattr(
        deps_bulk_fixups,
        "_github_json",
        lambda _path: {"tag_name": "llvmorg-23.1.8", "assets": []},
    )
    with pytest.raises(RuntimeError, match="no published SHA-256"):
        deps_bulk_fixups.apply(
            tmp_path, {"name": "llvm", "old": "23.1.7", "new": "23.1.8"}
        )
    assert path.read_text(encoding="utf-8") == original


def test_tailscale_floor_and_github_release_prerequisite_are_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registry(tmp_path)
    calls: list[str] = []

    def github_json(path: str) -> dict[str, object]:
        calls.append(path)
        return {"tag_name": "v1.106.3", "draft": False, "prerelease": False}

    assets: list[str] = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    def urlopen(request: Request, timeout: int) -> Response:
        assert timeout == 20
        assert request.get_method() == "HEAD"
        assets.append(request.full_url)
        return Response()

    monkeypatch.setattr(deps_bulk_fixups, "_github_json", github_json)
    monkeypatch.setattr(deps_bulk_fixups.urllib.request, "urlopen", urlopen)
    deps_bulk_fixups.before_apply(
        tmp_path,
        {"name": "brew:tailscale", "old": "1.104.7", "new": "1.106.3"},
    )
    assert calls == ["repos/tailscale/tailscale/releases/tags/v1.106.3"]
    assert set(assets) == {
        "https://pkgs.tailscale.com/stable/tailscale_1.106.3_amd64.tgz",
        "https://pkgs.tailscale.com/stable/tailscale_1.106.3_arm64.tgz",
    }

    with pytest.raises(RuntimeError, match=r">= 1\.104\.4"):
        deps_bulk_fixups.before_apply(
            tmp_path, {"name": "tailscale", "old": "1.104.7", "new": "1.104.3"}
        )


def test_tailscale_missing_published_arch_asset_blocks_before_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registry(tmp_path)
    monkeypatch.setattr(
        deps_bulk_fixups,
        "_github_json",
        lambda _path: {"tag_name": "v1.106.3", "draft": False, "prerelease": False},
    )

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    def urlopen(request: Request, timeout: int) -> Response:
        if "_arm64.tgz" in request.full_url:
            raise HTTPError(request.full_url, 404, "Not Found", Message(), None)
        return Response()

    monkeypatch.setattr(deps_bulk_fixups.urllib.request, "urlopen", urlopen)
    with pytest.raises(RuntimeError, match="missing for arm64"):
        deps_bulk_fixups.before_apply(
            tmp_path, {"name": "tailscale", "old": "1.104.7", "new": "1.106.3"}
        )


def test_hk_prerequisite_blocks_before_mutation_until_baseline_matches(
    tmp_path: Path,
) -> None:
    _registry(tmp_path)
    checks = tmp_path / "tasks/py/doctor_checks.py"
    checks.parent.mkdir(parents=True, exist_ok=True)
    checks.write_text('GATE_INERT_BASELINE_HK = "2.14.0"\n', encoding="utf-8")
    with pytest.raises(RuntimeError, match="knowledge-base-v2 hk-pin-match"):
        deps_bulk_fixups.before_apply(
            tmp_path, {"name": "hk", "old": "2.14.0", "new": "2.15.0"}
        )
    assert checks.read_text(encoding="utf-8") == 'GATE_INERT_BASELINE_HK = "2.14.0"\n'


def test_pypi_prerequisite_fails_before_apply_when_uv_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registry(tmp_path)
    monkeypatch.setattr(deps_bulk_fixups.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="before relocking"):
        deps_bulk_fixups.before_apply(
            tmp_path, {"name": "pypi:ruff", "old": "0.1", "new": "0.2"}
        )


def test_hk_fixup_updates_builtins_import_and_returns_lockstep_requirement(
    tmp_path: Path,
) -> None:
    _registry(tmp_path)
    path = tmp_path / "hk.pkl"
    path.write_text(
        'import "package://github.com/jdx/hk/releases/download/v2.14.0/hk@2.14.0#/Builtins.pkl"\n',
        encoding="utf-8",
    )
    notes = deps_bulk_fixups.apply(
        tmp_path, {"name": "hk", "old": "2.14.0", "new": "2.15.0"}
    )
    assert "download/v2.15.0/hk@2.15.0" in path.read_text(encoding="utf-8")
    assert deps_bulk_fixups.apply(
        tmp_path, {"name": "hk", "old": "2.14.0", "new": "2.15.0"}
    )
    assert "knowledge-base-v2 hk-pin-match" in notes[0]


def test_unknown_dependency_has_no_fixup(tmp_path: Path) -> None:
    _registry(tmp_path)
    assert deps_bulk_fixups.apply(tmp_path, {"name": "unrelated-tool"}) == []


def test_mise_preflight_refuses_below_floor_with_actionable_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registry(tmp_path)
    config = tmp_path / "unix/home/.config/mise/config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('min_version = "2026.12.0"\n', encoding="utf-8")
    monkeypatch.setattr(deps_bulk_fixups.shutil, "which", lambda _name: "/bin/mise")

    class Result:
        stdout = "mise 2026.11.30 macos-arm64"

    monkeypatch.setattr(
        deps_bulk_fixups.subprocess, "run", lambda *_args, **_kwargs: Result()
    )
    with pytest.raises(RuntimeError, match=r"mise self-update 2026\.12\.0"):
        deps_bulk_fixups.preflight(
            tmp_path, [{"name": "mise", "source": "renovate-regex"}]
        )


def test_mise_preflight_uses_maximum_current_and_incoming_mise_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registry(tmp_path)
    config = tmp_path / "unix/home/.config/mise/config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('min_version = "2026.12.0"\n', encoding="utf-8")
    (tmp_path / "mise.toml").write_text('min_version = "2026.12.2"\n', encoding="utf-8")
    monkeypatch.setattr(deps_bulk_fixups.shutil, "which", lambda _name: "/bin/mise")

    class Result:
        stdout = "mise 2026.12.0 macos-arm64"

    monkeypatch.setattr(
        deps_bulk_fixups.subprocess, "run", lambda *_args, **_kwargs: Result()
    )
    with pytest.raises(RuntimeError, match=r"mise self-update 2026\.12\.3"):
        deps_bulk_fixups.preflight(
            tmp_path,
            [
                {"name": "mise", "source": "renovate-regex", "new": "2026.12.1"},
                {
                    "name": "mise",
                    "source": "renovate-regex",
                    "new": "sha256:" + "a" * 64,
                    "new_pin": "2026.12.3",
                },
            ],
        )


def test_mise_fixup_note_reports_semver_pin_for_digest_retag() -> None:
    notes = deps_bulk_fixups._apply_host_mise_preflight_note(
        Path("."),
        {
            "name": "mise",
            "new": "sha256:" + "b" * 64,
            "new_pin": "2026.12.4",
        },
        {},
    )
    assert notes == ["Host mise preflight passed for selected version 2026.12.4."]


def test_mise_preflight_accepts_floor_and_newer_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registry(tmp_path)
    config = tmp_path / "unix/home/.config/mise/config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('min_version = "2026.12.0"\n', encoding="utf-8")
    monkeypatch.setattr(deps_bulk_fixups.shutil, "which", lambda _name: "/bin/mise")

    class Result:
        stdout = "mise 2027.1.2 macos-arm64"

    monkeypatch.setattr(
        deps_bulk_fixups.subprocess, "run", lambda *_args, **_kwargs: Result()
    )
    assert deps_bulk_fixups.preflight(tmp_path, []) == [
        "Host mise 2027.1.2 satisfies the required floor 2026.12.0."
    ]
