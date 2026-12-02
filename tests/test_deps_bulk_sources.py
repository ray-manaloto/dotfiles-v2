from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from tasks_py_loader import load_module

deps_bulk_sources = load_module("deps_bulk_sources")


def test_json_payload_ignores_mise_task_preamble() -> None:
    payload = deps_bulk_sources._json_payload(
        '[deps:apt-pin] $ task --check\n{\n  "items": [],\n  "errors": []\n}\n'
    )

    assert payload == {"items": [], "errors": []}


def test_apt_discovery_maps_drifted_llvm_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    output = (
        '{"items":[{"file_path":"config.container.toml","package":"llvm",'
        '"current_amd64":"1","current_arm64":"1","candidate_amd64":"2",'
        '"candidate_arm64":"2","status":"drifted","action":"update","group":"llvm"}],'
        '"errors":[]}\n'
    )
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args: (
            subprocess.CompletedProcess(["mise"], 1, output, ""),
            deps_bulk_sources._json_payload(output),
            "direct",
            None,
        ),
    )

    rows = deps_bulk_sources._apt_items(Path("/repo"))

    assert rows == [
        {
            "name": "apt:llvm",
            "source": "apt-pin",
            "old": "amd64=1, arm64=1",
            "new": "amd64=2, arm64=2",
            "location": "config.container.toml",
            "status": "drifted",
            "source_status": "drifted",
            "group": "llvm",
            "package": "llvm",
            "verification": "direct",
            "note": None,
            "url": "https://github.com/llvm/llvm-project/releases",
        }
    ]


def test_apt_check_error_is_preserved_as_a_row(monkeypatch: pytest.MonkeyPatch) -> None:
    output = '{"items":[],"errors":[{"code":"ERR_INDEX_FAILED","message":"keyring unavailable"}]}\n'
    monkeypatch.setattr(
        deps_bulk_sources.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 2, output, ""),
    )

    rows = deps_bulk_sources._apt_items(Path("/repo"))

    assert rows[0]["status"] == "error"
    assert rows[0]["reason"] == "keyring unavailable"


def test_apt_discovery_aggregates_ubuntu_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "items": [
            {
                "file_path": "config.container.toml",
                "package": "libfoo",
                "current_amd64": "1.0-1",
                "current_arm64": "1.0-1",
                "candidate_amd64": "2.0-1",
                "candidate_arm64": "2.0-1",
                "status": "drifted",
                "action": "update",
                "group": "ubuntu",
            },
            {
                "file_path": "config.container-cpp.toml",
                "package": "libbar",
                "current_amd64": "3.0-1",
                "current_arm64": "3.0-1",
                "candidate_amd64": "3.1-1",
                "candidate_arm64": "3.1-1",
                "status": "drifted",
                "action": "update",
                "group": "ubuntu",
            },
        ],
        "errors": [],
    }
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args: (
            subprocess.CompletedProcess(["mise"], 1, json.dumps(payload), ""),
            payload,
            "direct",
            None,
        ),
    )
    rows = deps_bulk_sources._apt_items(Path("/repo"))

    assert len(rows) == 1
    assert rows[0]["name"] == "apt:ubuntu"
    assert rows[0]["aggregate"] is True
    assert [member["name"] for member in rows[0]["members"]] == [
        "apt:libfoo",
        "apt:libbar",
    ]
    assert "apt:libfoo" in rows[0]["old"]


def test_apt_discovery_falls_back_to_container_when_host_keyring_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        deps_bulk_sources, "_UBUNTU_HOST_KEYRING", tmp_path / "missing-keyring.gpg"
    )
    monkeypatch.setattr(
        deps_bulk_sources,
        "_extract_ubuntu_keyring",
        lambda *_args: "pinned Ubuntu image keyring extraction exited 1",
    )
    container = subprocess.CompletedProcess(
        ["mise"],
        0,
        '{"items":[{"file_path":"config.container.toml","package":"curl",'
        '"current_amd64":"1","current_arm64":"1","candidate_amd64":"2",'
        '"candidate_arm64":"2","status":"drifted","action":"update",'
        '"group":"ubuntu"}],"errors":[]}',
        "",
    )
    seen: list[list[str]] = []

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(command)
        return container

    monkeypatch.setattr(deps_bulk_sources.subprocess, "run", run)

    rows = deps_bulk_sources._apt_items(Path("/repo"))

    assert len(seen) == 1
    assert "--resolver" in seen[0]
    aggregate = next(row for row in rows if row["name"] == "apt:ubuntu")
    assert aggregate["status"] == aggregate["source_status"] == "unknown"
    assert "exact Ubuntu pin discovery is incomplete" in aggregate["reason"]
    resolver = next(row for row in rows if row["name"] == "apt-pin resolver")
    assert "read-only apt-pin resolver observation" in resolver["reason"]
    assert "APT::Snapshot" in resolver["reason"]


def test_direct_apt_check_extracts_keyring_from_pinned_ubuntu_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest = "a" * 64
    (tmp_path / "docker" / "ubuntu").mkdir(parents=True)
    (tmp_path / "docker" / "ubuntu" / "Dockerfile").write_text(
        f"FROM ubuntu:26.10@sha256:{digest} AS development\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        deps_bulk_sources, "_UBUNTU_HOST_KEYRING", tmp_path / "host-keyring.gpg"
    )
    invocations: list[tuple[list[str], dict[str, str], bytes | None]] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        env = kwargs["env"]
        if command[0] == "docker":
            invocations.append((command, env, None))
            return subprocess.CompletedProcess(command, 0, b"pinned key bytes", b"")
        keyring_path = Path(env["DEPS_APT_PIN_KEYRING_UBUNTU"])
        invocations.append((command, env, keyring_path.read_bytes()))
        assert keyring_path.stat().st_mode & 0o777 == 0o600
        return subprocess.CompletedProcess(command, 0, '{"items":[],"errors":[]}', "")

    monkeypatch.setattr(deps_bulk_sources.subprocess, "run", run)

    process, payload, strategy, note = deps_bulk_sources._run_apt_check(
        tmp_path, "direct"
    )

    assert process.returncode == 0
    assert payload == {"items": [], "errors": []}
    assert strategy == "direct"
    assert note is None
    docker_command, docker_env, _ = invocations[0]
    assert docker_command[:4] == ["docker", "--context", "desktop-linux", "run"]
    assert "container=docker" in docker_command
    assert docker_command[7] == f"ubuntu:26.10@sha256:{digest}"
    assert docker_env.get("DOCKER_HOST") is None
    apt_command, apt_env, keyring_bytes = invocations[1]
    assert apt_command[0] == "mise"
    assert keyring_bytes == b"pinned key bytes"
    assert not Path(apt_env["DEPS_APT_PIN_KEYRING_UBUNTU"]).exists()


def test_apt_aggregate_with_any_unavailable_member_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "items": [
            {
                "file_path": "config.container.toml",
                "package": "curl",
                "current_amd64": "1",
                "current_arm64": "1",
                "candidate_amd64": "2",
                "candidate_arm64": "2",
                "status": "drifted",
                "action": "update",
                "group": "ubuntu",
            },
            {
                "file_path": "config.container-cpp.toml",
                "package": "libbar",
                "current_amd64": "3",
                "current_arm64": "3",
                "candidate_amd64": None,
                "candidate_arm64": None,
                "status": "unavailable",
                "action": "unchanged",
                "group": "ubuntu",
            },
        ],
        "errors": [],
    }
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args: (
            subprocess.CompletedProcess([], 1, "", ""),
            payload,
            "direct",
            None,
        ),
    )

    aggregate = next(
        row
        for row in deps_bulk_sources._apt_items(Path("/repo"))
        if row["name"] == "apt:ubuntu"
    )

    assert aggregate["status"] == aggregate["source_status"] == "unknown"
    assert "cannot be applied" in aggregate["reason"]
    assert aggregate["url"] == "https://packages.ubuntu.com/stonking/curl"


def test_ubuntu_apt_update_uses_temporary_extracted_keyring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def extract(_repo: Path, destination: Path) -> None:
        destination.write_bytes(b"fixture keyring")
        return None

    def update(
        repo: Path,
        command: list[str],
        *,
        env_overrides: dict[str, str] | None = None,
    ) -> None:
        captured.update(repo=repo, command=command, env_overrides=env_overrides)
        assert env_overrides is not None
        keyring = Path(env_overrides["DEPS_APT_PIN_KEYRING_UBUNTU"])
        assert keyring.read_bytes() == b"fixture keyring"

    monkeypatch.setattr(deps_bulk_sources, "_extract_ubuntu_keyring", extract)
    monkeypatch.setattr(deps_bulk_sources, "_run_update", update)

    deps_bulk_sources._run_ubuntu_apt_update(tmp_path, ["mise", "run", "deps:apt-pin"])

    assert captured["repo"] == tmp_path
    assert captured["command"] == ["mise", "run", "deps:apt-pin"]
    assert not Path(captured["env_overrides"]["DEPS_APT_PIN_KEYRING_UBUNTU"]).exists()


def test_apt_apply_verification_requires_signed_selected_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "items": [
            {
                "package": "curl",
                "current_amd64": "2",
                "current_arm64": "2",
                "status": "current",
            }
        ],
        "errors": [],
    }
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args: (
            subprocess.CompletedProcess(["mise"], 0, "", ""),
            payload,
            "direct",
            None,
        ),
    )
    row = {
        "name": "apt:ubuntu",
        "source": "apt-pin",
        "group": "ubuntu",
        "members": [{"package": "curl", "new": "amd64=2, arm64=2"}],
    }

    deps_bulk_sources._verify_apt_row(Path("/repo"), row)

    payload["items"][0]["current_arm64"] = "3"
    with pytest.raises(
        RuntimeError, match="did not confirm selected versions for curl"
    ):
        deps_bulk_sources._verify_apt_row(Path("/repo"), row)


def test_uv_lock_discovery_uses_isolated_scratch_and_lists_transitive_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["direct-pkg==1.0"]\n', encoding="utf-8"
    )
    old_lock = (
        "version = 1\nrevision = 3\n"
        '[[package]]\nname = "direct-pkg"\nversion = "1.0"\n\n'
        '[[package]]\nname = "transitive-pkg"\nversion = "2.0"\n'
    )
    (tmp_path / "uv.lock").write_text(old_lock, encoding="utf-8")
    captured_env: dict[str, str] = {}

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_env.update(kwargs["env"])
        scratch = Path(kwargs["cwd"])
        (scratch / "uv.lock").write_text(
            "version = 1\nrevision = 3\n"
            '[[package]]\nname = "direct-pkg"\nversion = "1.0"\n\n'
            '[[package]]\nname = "transitive-pkg"\nversion = "2.1"\n',
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(deps_bulk_sources.subprocess, "run", run)

    rows = deps_bulk_sources._uv_lock_items(
        tmp_path,
        {"project": {"dependencies": ["direct-pkg==1.0"]}},
    )

    assert len(rows) == 1
    assert rows[0]["name"] == "transitive-pkg"
    assert (rows[0]["old"], rows[0]["new"]) == ("2.0", "2.1")
    assert captured_env["MISE_AUTO_INSTALL"] == "0"
    assert (
        Path(captured_env["MISE_DATA_DIR"]).parent == Path(captured_env["HOME"]).parent
    )
    assert (tmp_path / "uv.lock").read_text(encoding="utf-8") == old_lock


def test_dashboard_checked_and_unchecked_rows_are_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gh_json(_repo: Path, args: list[str]) -> tuple[Any, str | None]:
        if args[0] == "pr":
            return [
                {
                    "number": 4,
                    "title": "chore(deps): update curl to 8.20.1",
                    "url": "https://example.invalid/pr/4",
                    "headRefName": "renovate/curl-8.x",
                }
            ], None
        return [
            {
                "number": 17,
                "url": "https://example.invalid/17",
                "body": (
                    "- [x] Update package <!-- renovate: datasource=github-tags -->\n"
                    "- [ ] Hold another package\n"
                    "- [ ] Pending dependency\n"
                    "- [ ] <!-- manual job --> Lock file maintenance\n"
                    "- [ ] <!-- rebase-all -->\n"
                    "- [ ] Rebase all open PRs\n"
                ),
            }
        ], None

    monkeypatch.setattr(deps_bulk_sources, "_gh_json", gh_json)

    rows = deps_bulk_sources._renovate_rows(Path("/repo"))

    assert [(row["name"], row["status"]) for row in rows] == [
        ("Renovate PR #4", "observed"),
        ("Update package", "approved"),
        ("Hold another package", "held"),
        ("Pending dependency", "observed"),
    ]
    assert "chore(deps): update curl to 8.20.1" in rows[0]["reason"]
    assert "<!--" not in rows[1]["name"]
    assert rows[2]["reason"] == "unchecked dashboard item explicitly marked as a hold"


def _write_uv_project(tmp_path: Path, *, direct: str, lock_packages: str) -> None:
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\ndependencies = ["{direct}"]\n'
        '[dependency-groups]\ntest = ["pytest==9.1.0"]\n',
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text(
        "version = 1\nrevision = 3\n" + lock_packages,
        encoding="utf-8",
    )


def test_uv_apply_uses_group_and_never_syncs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[str] = []
    _write_uv_project(
        tmp_path,
        direct="direct-pkg==1.0",
        lock_packages=(
            '[[package]]\nname = "direct-pkg"\nversion = "1.0"\n\n'
            '[[package]]\nname = "pytest"\nversion = "9.1.0"\n'
        ),
    )

    def run(repo: Path, command: list[str]) -> None:
        captured.extend(command)
        (repo / "pyproject.toml").write_text(
            '[project]\ndependencies = ["direct-pkg==1.0"]\n'
            '[dependency-groups]\ntest = ["pytest==9.2.0"]\n',
            encoding="utf-8",
        )
        (repo / "uv.lock").write_text(
            "version = 1\nrevision = 3\n"
            '[[package]]\nname = "direct-pkg"\nversion = "1.0"\n\n'
            '[[package]]\nname = "pytest"\nversion = "9.2.0"\n',
            encoding="utf-8",
        )

    monkeypatch.setattr(deps_bulk_sources, "_run_update", run)

    deps_bulk_sources.apply(
        tmp_path,
        {
            "source": "uv-package",
            "name": "pytest",
            "old": "9.1.0",
            "new": "9.2.0",
            "status": "selected",
            "source_status": "outdated",
            "group": "test",
        },
    )

    assert captured == [
        "uv",
        "add",
        "--no-sync",
        "--no-install-project",
        "--bounds",
        "exact",
        "--group",
        "test",
        "pytest==9.2.0",
    ]


def test_uv_package_apply_fails_when_selected_version_is_not_reached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_uv_project(
        tmp_path,
        direct="pytest==9.1.0",
        lock_packages='[[package]]\nname = "pytest"\nversion = "9.1.0"\n',
    )
    monkeypatch.setattr(deps_bulk_sources, "_run_update", lambda *_args: None)

    with pytest.raises(RuntimeError, match="did not resolve pytest"):
        deps_bulk_sources.apply(
            tmp_path,
            {
                "source": "uv-package",
                "name": "pytest",
                "old": "9.1.0",
                "new": "9.2.0",
                "status": "selected",
                "source_status": "outdated",
                "group": None,
            },
        )


def test_uv_package_apply_fails_when_lock_changes_collateral_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_uv_project(
        tmp_path,
        direct="pytest==9.1.0",
        lock_packages=(
            '[[package]]\nname = "pytest"\nversion = "9.1.0"\n\n'
            '[[package]]\nname = "pluggy"\nversion = "1.0.0"\n'
        ),
    )

    def run(repo: Path, _command: list[str]) -> None:
        (repo / "pyproject.toml").write_text(
            '[project]\ndependencies = ["pytest==9.2.0"]\n', encoding="utf-8"
        )
        (repo / "uv.lock").write_text(
            "version = 1\nrevision = 3\n"
            '[[package]]\nname = "pytest"\nversion = "9.2.0"\n\n'
            '[[package]]\nname = "pluggy"\nversion = "1.1.0"\n',
            encoding="utf-8",
        )

    monkeypatch.setattr(deps_bulk_sources, "_run_update", run)

    with pytest.raises(RuntimeError, match="collateral lock packages: pluggy"):
        deps_bulk_sources.apply(
            tmp_path,
            {
                "source": "uv-package",
                "name": "pytest",
                "old": "9.1.0",
                "new": "9.2.0",
                "status": "selected",
                "source_status": "outdated",
            },
        )


def test_uv_lock_apply_targets_one_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[str] = []
    _write_uv_project(
        tmp_path,
        direct="direct-pkg==1.0",
        lock_packages=('[[package]]\nname = "transitive-pkg"\nversion = "2.0"\n'),
    )

    def run(repo: Path, command: list[str]) -> None:
        captured.extend(command)
        (repo / "uv.lock").write_text(
            "version = 1\nrevision = 3\n"
            '[[package]]\nname = "transitive-pkg"\nversion = "2.1"\n',
            encoding="utf-8",
        )

    monkeypatch.setattr(deps_bulk_sources, "_run_update", run)

    deps_bulk_sources.apply(
        tmp_path,
        {
            "source": "uv-lock",
            "name": "transitive-pkg",
            "old": "2.0",
            "new": "2.1",
            "status": "selected",
            "source_status": "outdated",
        },
    )

    assert captured == ["uv", "lock", "--upgrade-package", "transitive-pkg"]


def test_update_failure_does_not_expose_command_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        deps_bulk_sources.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, 1, "stdout detail", "sensitive stderr detail"
        ),
    )

    with pytest.raises(RuntimeError) as error:
        deps_bulk_sources._run_update(tmp_path, ["uv", "add", "pkg==1.0"])

    assert "exited 1" in str(error.value)
    assert "sensitive stderr detail" not in str(error.value)
    assert "stdout detail" not in str(error.value)


def test_ubuntu_apt_update_requires_aggregate_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_update",
        lambda *_args: pytest.fail("must not update only one Ubuntu pin"),
    )

    with pytest.raises(ValueError, match="aggregate apt:ubuntu"):
        deps_bulk_sources.apply(
            Path("/repo"),
            {
                "source": "apt-pin",
                "name": "apt:libfoo",
                "new": "2",
                "status": "drifted",
                "group": "ubuntu",
                "package": "libfoo",
                "location": "config.container.toml",
            },
        )


def test_observed_renovate_rows_cannot_be_applied() -> None:
    with pytest.raises(ValueError, match="informational"):
        deps_bulk_sources.apply(
            Path("/repo"),
            {"source": "renovate-pr", "name": "Renovate PR #1", "status": "observed"},
        )
