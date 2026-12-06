from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tasks_py_loader import load_module

deps_bulk_sources = load_module("deps_bulk_sources")


def _apt_update_json(*, rc: int, errors: list[dict[str, Any]]) -> str:
    timestamp = "20261203T120000.000000000+0000"
    summary = {
        "files_checked": 1,
        "files_modified": 0,
        "total": 1,
        "current": 0,
        "updated": 0,
        "drifted": 1,
        "skewed": 0,
        "errors_count": len(errors),
        "timestamp": timestamp,
        "timestamp_unix_ns": 0,
        "errors": errors,
        "returns": [],
    }
    return json.dumps(
        {
            "command": "deps:apt-pin",
            "repo_root": "/repo",
            "base_image": None,
            "check_only": False,
            "apt_cache_used": False,
            "rc": rc,
            "summary": summary,
            "items": [],
            "timestamp": timestamp,
            "timestamp_unix_ns": 0,
            "errors": errors,
            "returns": [],
            "resolver": "direct",
            "group": "llvm",
            "installable_only": False,
            "snapshot": None,
        }
    )


@pytest.fixture(autouse=True)
def isolate_apt_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEPS_APT_PIN_KEYRING_UBUNTU", raising=False)


def test_apt_respects_the_direct_resolvers_keyring_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ring = tmp_path / "ubuntu.gpg"
    monkeypatch.setenv("DEPS_APT_PIN_KEYRING_UBUNTU", str(ring))
    with pytest.raises(deps_bulk_sources.ResolverInfrastructureError):
        deps_bulk_sources._ubuntu_host_keyring()
    ring.touch()
    assert deps_bulk_sources._ubuntu_host_keyring() == ring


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
        deps_bulk_sources.cancellation,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 2, output, ""),
    )

    rows = deps_bulk_sources._apt_items(Path("/repo"))

    assert rows[0]["status"] == "error"
    assert rows[0]["reason"] == "keyring unavailable"
    assert rows[0]["error_code"] == "ERR_SUBPROCESS_FAILED"


@pytest.mark.parametrize(
    ("source_code", "expected_code"),
    [
        ("ERR_CONFIG_PARSE", "ERR_PRECONDITION_FAILED"),
        ("ERR_INDEX_FAILED", "ERR_SUBPROCESS_FAILED"),
        ("ERR_IO_FAILURE", "ERR_IO_FAILURE"),
        ([], "ERR_INVALID_INPUT"),
        ({}, "ERR_INVALID_INPUT"),
    ],
)
def test_apt_structured_failures_keep_public_error_categories(
    monkeypatch: pytest.MonkeyPatch, source_code: object, expected_code: str
) -> None:
    payload = {
        "items": [],
        "errors": [{"code": source_code, "message": f"detail: {source_code}"}],
    }
    process = subprocess.CompletedProcess(["mise"], 2, "", "")
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args, **_kwargs: (process, payload, "direct", None),
    )

    row = deps_bulk_sources._apt_items(Path("/repo"))[0]

    assert row["status"] == "error"
    assert row["reason"] == (
        f"detail: {source_code}"
        if isinstance(source_code, str)
        else "apt-pin check returned a malformed error entry"
    )
    assert row["error_code"] == expected_code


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

    monkeypatch.setattr(deps_bulk_sources.cancellation, "run", run)

    rows = deps_bulk_sources._apt_items(Path("/repo"))

    assert len(seen) == 1
    assert "--resolver" in seen[0]
    aggregate = next(row for row in rows if row["name"] == "apt:ubuntu")
    assert aggregate["status"] == aggregate["source_status"] == "unknown"
    assert "exact Ubuntu pin discovery is incomplete" in aggregate["reason"]
    resolver = next(row for row in rows if row["name"] == "apt-pin resolver")
    assert resolver["status"] == "unknown"
    assert "read-only apt-pin resolver observation" in resolver["reason"]
    assert "APT::Snapshot" in resolver["reason"]


def test_current_container_fallback_remains_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "items": [
            {
                "file_path": "config.container.toml",
                "package": "curl",
                "current_amd64": "2",
                "current_arm64": "2",
                "candidate_amd64": "2",
                "candidate_arm64": "2",
                "status": "current",
                "action": "unchanged",
                "group": "ubuntu",
            }
        ],
        "errors": [],
    }
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args: (
            subprocess.CompletedProcess(["mise"], 0, json.dumps(payload), ""),
            payload,
            "container",
            "signed resolver unavailable",
        ),
    )

    rows = deps_bulk_sources._apt_items(Path("/repo"))

    assert not any(row["name"] == "apt:ubuntu" for row in rows)
    resolver = next(row for row in rows if row["name"] == "apt-pin resolver")
    assert resolver["status"] == "unknown"
    assert "snapshot" in resolver["reason"].casefold()


def test_malformed_apt_status_and_action_types_are_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "items": [
            {
                "file_path": "config.container.toml",
                "package": "curl",
                "status": [],
                "action": {},
                "group": "ubuntu",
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

    rows = deps_bulk_sources._apt_items(Path("/repo"))

    assert any(
        row["status"] == "error" and "malformed item" in row["reason"] for row in rows
    )


def test_malformed_apt_group_type_is_reported_without_crashing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "items": [
            {
                "file_path": "config.container.toml",
                "package": "curl",
                "current_amd64": "1",
                "candidate_amd64": "2",
                "status": "drifted",
                "action": "update",
                "group": [],
            }
        ],
        "errors": [],
    }
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args, **_kwargs: (
            subprocess.CompletedProcess(["mise"], 0, "", ""),
            payload,
            "direct",
            None,
        ),
    )

    rows = deps_bulk_sources._apt_items(Path("/repo"))

    assert any(
        row["status"] == "error" and "malformed item" in row["reason"] for row in rows
    )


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

    monkeypatch.setattr(deps_bulk_sources.cancellation, "run", run)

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


def test_ubuntu_apt_update_prefers_host_keyring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_keyring = tmp_path / "host-keyring.gpg"
    host_keyring.write_bytes(b"host keyring")
    captured: dict[str, Any] = {}

    def extract(*_args: Any) -> str:
        pytest.fail("host keyring should be preferred")

    def update(
        repo: Path,
        command: list[str],
        *,
        env_overrides: dict[str, str] | None = None,
    ) -> None:
        captured.update(repo=repo, command=command, env_overrides=env_overrides)

    monkeypatch.setattr(deps_bulk_sources, "_UBUNTU_HOST_KEYRING", host_keyring)
    monkeypatch.setattr(deps_bulk_sources, "_extract_ubuntu_keyring", extract)
    monkeypatch.setattr(deps_bulk_sources, "_run_update", update)

    command = ["mise", "run", "deps:apt-pin"]
    deps_bulk_sources._run_ubuntu_apt_update(tmp_path, command)

    assert captured["repo"] == tmp_path
    assert captured["command"] == command
    assert captured["env_overrides"] == {
        "DEPS_APT_PIN_KEYRING_UBUNTU": str(host_keyring)
    }


def test_ubuntu_apt_update_uses_temporary_extracted_keyring_when_host_keyring_missing(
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
    monkeypatch.setattr(
        deps_bulk_sources, "_UBUNTU_HOST_KEYRING", tmp_path / "missing-keyring.gpg"
    )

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
                "file_path": "config.container.toml",
                "package": "curl",
                "current_amd64": "2",
                "current_arm64": "2",
                "status": "current",
            }
        ],
        "errors": [],
        "snapshot": {"current": "20261201T120000Z", "target": "20261201T120000Z"},
    }
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args, **_kwargs: (
            subprocess.CompletedProcess(["mise"], 0, "", ""),
            payload,
            "direct",
            None,
        ),
    )
    monkeypatch.setattr(
        deps_bulk_sources, "_apt_snapshot_id", lambda _repo: "20261201T120000Z"
    )
    row = {
        "name": "apt:ubuntu",
        "source": "apt-pin",
        "group": "ubuntu",
        "snapshot_target": "20261201T120000Z",
        "members": [
            {
                "package": "curl",
                "location": "config.container.toml",
                "new": "amd64=2, arm64=2",
            }
        ],
    }

    deps_bulk_sources._verify_apt_row(Path("/repo"), row)

    payload["items"][0]["current_arm64"] = "3"
    with pytest.raises(
        RuntimeError, match="did not confirm selected versions for curl"
    ):
        deps_bulk_sources._verify_apt_row(Path("/repo"), row)


def test_apt_apply_verification_matches_package_and_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "items": [
            {
                "file_path": "config.container.toml",
                "package": "curl",
                "current_amd64": "2",
                "current_arm64": "2",
                "status": "current",
            },
            {
                "file_path": "config.container-cpp.toml",
                "package": "curl",
                "current_amd64": "2",
                "current_arm64": "2",
                "status": "current",
            },
        ],
        "errors": [],
        "snapshot": {"current": "20261201T120000Z", "target": "20261201T120000Z"},
    }
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args, **_kwargs: (
            subprocess.CompletedProcess(["mise"], 0, "", ""),
            payload,
            "direct",
            None,
        ),
    )
    monkeypatch.setattr(
        deps_bulk_sources, "_apt_snapshot_id", lambda _repo: "20261201T120000Z"
    )
    row = {
        "name": "apt:ubuntu",
        "source": "apt-pin",
        "group": "ubuntu",
        "snapshot_target": "20261201T120000Z",
        "members": [
            {
                "package": "curl",
                "location": "config.container.toml",
                "new": "amd64=2, arm64=2",
            },
            {
                "package": "curl",
                "location": "config.container-cpp.toml",
                "new": "amd64=2, arm64=2",
            },
        ],
    }

    deps_bulk_sources._verify_apt_row(Path("/repo"), row)

    row["members"][0]["location"] = "config.unknown.toml"
    with pytest.raises(RuntimeError, match="selected package and file"):
        deps_bulk_sources._verify_apt_row(Path("/repo"), row)


def test_apt_apply_verification_rejects_nonzero_exit_and_unplanned_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "items": [
            {
                "file_path": "config.container.toml",
                "package": "curl",
                "current_amd64": "2",
                "current_arm64": "2",
                "status": "current",
            },
            {
                "file_path": "config.container-cpp.toml",
                "package": "libfoo",
                "current_amd64": "4",
                "current_arm64": "4",
                "status": "drifted",
            },
        ],
        "errors": [],
        "snapshot": {"current": "20261201T120000Z", "target": "20261201T120000Z"},
    }
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args, **_kwargs: (
            subprocess.CompletedProcess(["mise"], 1, "", ""),
            payload,
            "direct",
            None,
        ),
    )
    monkeypatch.setattr(
        deps_bulk_sources, "_apt_snapshot_id", lambda _repo: "20261201T120000Z"
    )
    row = {
        "name": "apt:ubuntu",
        "source": "apt-pin",
        "group": "ubuntu",
        "snapshot_target": "20261201T120000Z",
        "members": [
            {
                "package": "curl",
                "location": "config.container.toml",
                "new": "amd64=2, arm64=2",
            }
        ],
    }

    with pytest.raises(RuntimeError, match="exited 1"):
        deps_bulk_sources._verify_apt_row(Path("/repo"), row)

    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args, **_kwargs: (
            subprocess.CompletedProcess(["mise"], 0, "", ""),
            payload,
            "direct",
            None,
        ),
    )
    with pytest.raises(RuntimeError, match="unplanned Ubuntu pin set"):
        deps_bulk_sources._verify_apt_row(Path("/repo"), row)


@pytest.mark.parametrize(
    ("returncode", "stderr", "payload", "strategy"),
    [
        (127, "mise executable missing", None, "direct"),
        (1, "TLS connection timed out", None, "direct"),
        (
            1,
            "",
            {"items": [], "errors": [{"code": "ERR_INDEX_FAILED"}]},
            "direct",
        ),
    ],
)
def test_apt_apply_aborts_on_signed_resolver_infrastructure_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    stderr: str,
    payload: dict[str, Any] | None,
    strategy: str,
) -> None:
    monkeypatch.setattr(
        deps_bulk_sources, "_run_update", lambda *_args, **_kwargs: None
    )
    process = subprocess.CompletedProcess(["mise"], returncode, "", stderr)
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args, **_kwargs: (process, payload, strategy, None),
    )

    with pytest.raises(deps_bulk_sources.ResolverInfrastructureError):
        deps_bulk_sources.apply(
            tmp_path,
            {
                "source": "apt-pin",
                "name": "apt:libfoo",
                "status": "drifted",
                "source_status": "drifted",
                "group": "llvm",
                "package": "libfoo",
                "location": "config.llvm.toml",
                "new": "amd64=2",
            },
        )


@pytest.mark.parametrize("group", ["ubuntu", "llvm"])
def test_apt_apply_updates_request_json_and_abort_on_index_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, group: str
) -> None:
    keyring = tmp_path / "ubuntu.gpg"
    keyring.touch()
    monkeypatch.setattr(deps_bulk_sources, "_ubuntu_host_keyring", lambda: keyring)
    monkeypatch.setattr(
        deps_bulk_sources,
        "_apt_snapshot_id",
        lambda _repo: "20261201T120000Z",
    )
    commands: list[list[str]] = []
    output = _apt_update_json(
        rc=2,
        errors=[
            {
                "code": "ERR_INDEX_FAILED",
                "message": "HTTP Error 503 while fetching signed package index",
            }
        ],
    )

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 2, output, "")

    monkeypatch.setattr(deps_bulk_sources.cancellation, "run", run)
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args, **_kwargs: pytest.fail(
            "verification must not follow failed update"
        ),
    )
    row: dict[str, Any] = {
        "name": f"apt:{group}",
        "source": "apt-pin",
        "group": group,
        "status": "selected",
        "source_status": "drifted",
        "new": "amd64=2, arm64=2",
    }
    if group == "ubuntu":
        row.update(
            aggregate=True,
            snapshot_current="20261201T120000Z",
            members=[
                {
                    "package": "curl",
                    "location": "config.container.toml",
                    "new": "amd64=2, arm64=2",
                }
            ],
        )
    else:
        row.update(package="llvm", location="config.container.toml")

    with pytest.raises(deps_bulk_sources.ResolverInfrastructureError):
        deps_bulk_sources.apply(tmp_path, row)

    assert len(commands) == 1
    assert "--json" in commands[0]
    assert commands[0][commands[0].index("--group") + 1] == group


@pytest.mark.parametrize(
    "code",
    ["ERR_SNAPSHOT_STALE", "ERR_DOWNGRADE_REFUSED", "ERR_PACKAGE_UNAVAILABLE"],
)
def test_apt_apply_keeps_expected_structured_refusals_candidate_specific(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    output = _apt_update_json(rc=2, errors=[{"code": code}])
    monkeypatch.setattr(
        deps_bulk_sources.cancellation,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 2, output, ""),
    )

    with pytest.raises(RuntimeError, match="update exited 2") as error:
        deps_bulk_sources.apply(
            tmp_path,
            {
                "source": "apt-pin",
                "name": "apt:llvm",
                "group": "llvm",
                "package": "llvm",
                "location": "config.container.toml",
                "new": "amd64=2",
                "status": "drifted",
                "source_status": "drifted",
            },
        )

    assert not isinstance(error.value, deps_bulk_sources.ResolverInfrastructureError)


@pytest.mark.parametrize("output", ["", "not json", '{"items": [], "errors": []}'])
def test_apt_apply_requires_a_valid_structured_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    monkeypatch.setattr(
        deps_bulk_sources.cancellation,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 1, output, ""),
    )

    with pytest.raises(deps_bulk_sources.ResolverInfrastructureError):
        deps_bulk_sources.apply(
            tmp_path,
            {
                "source": "apt-pin",
                "name": "apt:llvm",
                "group": "llvm",
                "package": "llvm",
                "location": "config.container.toml",
                "new": "amd64=2",
                "status": "drifted",
                "source_status": "drifted",
            },
        )


def test_apt_apply_rejects_schema_invalid_response_with_valid_outer_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    malformed = json.loads(_apt_update_json(rc=1, errors=[]))
    malformed["summary"] = {"files_checked": "one"}
    output = json.dumps(malformed)
    monkeypatch.setattr(
        deps_bulk_sources.cancellation,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 1, output, ""),
    )

    with pytest.raises(deps_bulk_sources.ResolverInfrastructureError):
        deps_bulk_sources.apply(
            tmp_path,
            {
                "source": "apt-pin",
                "name": "apt:llvm",
                "group": "llvm",
                "package": "llvm",
                "location": "config.container.toml",
                "new": "amd64=2",
                "status": "drifted",
                "source_status": "drifted",
            },
        )


def test_apt_apply_preserves_structured_io_error_category(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = _apt_update_json(
        rc=2,
        errors=[{"code": "ERR_IO_FAILURE", "message": "index cache read failed"}],
    )
    monkeypatch.setattr(
        deps_bulk_sources.cancellation,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 2, output, ""),
    )

    with pytest.raises(deps_bulk_sources.ResolverFilesystemError) as error:
        deps_bulk_sources.apply(
            tmp_path,
            {
                "source": "apt-pin",
                "name": "apt:llvm",
                "group": "llvm",
                "package": "llvm",
                "location": "config.container.toml",
                "new": "amd64=2",
                "status": "drifted",
                "source_status": "drifted",
            },
        )

    assert deps_bulk_sources._exception_error_code(error.value) == "ERR_IO_FAILURE"


def test_apt_verification_preserves_structured_io_error_category(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = _apt_update_json(
        rc=2,
        errors=[{"code": "ERR_IO_FAILURE", "message": "index cache read failed"}],
    )
    payload = json.loads(output)
    process = subprocess.CompletedProcess(["mise"], 2, output, "")
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args, **_kwargs: (process, payload, "direct", None),
    )

    with pytest.raises(deps_bulk_sources.ResolverFilesystemError) as error:
        deps_bulk_sources._verify_apt_row(tmp_path, {"group": "llvm"})

    assert deps_bulk_sources._exception_error_code(error.value) == "ERR_IO_FAILURE"


def test_uv_lock_discovery_uses_isolated_scratch_and_lists_transitive_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UV_PROJECT", "/outside/project")
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", "/outside/python")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/managed/certs.pem")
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

    monkeypatch.setattr(deps_bulk_sources.cancellation, "run", run)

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
    assert captured_env["UV_PROJECT"] == str(
        Path(captured_env["HOME"]).parent.resolve()
    )
    assert captured_env["UV_PYTHON_DOWNLOADS"] == "never"
    assert captured_env["UV_PYTHON_INSTALL_DIR"].startswith(
        str(Path(captured_env["HOME"]).parent)
    )
    assert captured_env["HTTPS_PROXY"] == "http://proxy.invalid:8080"
    assert captured_env["NODE_EXTRA_CA_CERTS"] == "/managed/certs.pem"
    assert (tmp_path / "uv.lock").read_text(encoding="utf-8") == old_lock


def test_uv_lock_discovery_pins_direct_candidates_before_transitive_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["direct-pkg==1.0"]\n', encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text(
        "version = 1\nrevision = 3\n"
        '[[package]]\nname = "direct-pkg"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n\n'
        '[[package]]\nname = "transitive-pkg"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n',
        encoding="utf-8",
    )
    direct = {
        "name": "direct-pkg",
        "source": "uv-package",
        "old": "1.0",
        "new": "1.1",
        "status": "outdated",
        "group": None,
        "extras": "",
        "required_group": "uv-closure-test",
    }
    calls: list[list[str]] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        scratch = Path(kwargs["cwd"])
        if command[1] == "add":
            (scratch / "pyproject.toml").write_text(
                '[project]\ndependencies = ["direct-pkg==1.1"]\n', encoding="utf-8"
            )
        else:
            (scratch / "uv.lock").write_text(
                "version = 1\nrevision = 3\n"
                '[[package]]\nname = "direct-pkg"\nversion = "1.1"\nsource = { registry = "https://pypi.org/simple" }\n\n'
                '[[package]]\nname = "transitive-pkg"\nversion = "2.0"\nsource = { registry = "https://pypi.org/simple" }\n',
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(deps_bulk_sources.cancellation, "run", run)
    rows = deps_bulk_sources._uv_lock_items(
        tmp_path,
        {"project": {"dependencies": ["direct-pkg==1.0"]}},
        direct_updates=[direct],
    )

    assert calls[0][-1] == "direct-pkg==1.1"
    assert calls[1] == [
        "uv",
        "lock",
        "--no-progress",
        "--upgrade-package",
        "direct-pkg",
    ]
    assert [(row["name"], row["old"], row["new"]) for row in rows] == [
        ("transitive-pkg", "1.0", "2.0")
    ]
    assert rows[0]["required_by"] == ["direct-pkg"]
    assert rows[0]["required_group"] == direct["required_group"]


def test_uv_closure_resolution_only_probes_selected_direct_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    selected = {
        "name": "selected-pkg",
        "source": "uv-package",
        "old": "1.0",
        "new": "1.1",
        "status": "selected",
        "source_status": "outdated",
    }
    held = {
        "name": "held-pkg",
        "source": "uv-package",
        "old": "1.0",
        "new": "2.0",
        "status": "skipped",
        "source_status": "outdated",
    }
    calls: list[list[str]] = []

    def resolve(_repo: Path, _project: dict[str, Any], *, direct_updates=None):
        names = [row["name"] for row in direct_updates or []]
        calls.append(names)
        return []

    monkeypatch.setattr(deps_bulk_sources, "_uv_lock_items", resolve)
    rows = [selected, held]
    deps_bulk_sources.resolve_uv_closures(
        tmp_path,
        rows,
        only=["selected-pkg"],
        exclude=[],
        include_majors=False,
        include_held=False,
    )
    assert calls == [["selected-pkg"]]
    assert selected["status"] == "selected"
    assert held["status"] == "skipped"


def test_uv_only_lock_selection_uses_targeted_upgrade_not_global_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = importlib.import_module("deps_bulk_policy")
    monkeypatch.setattr(
        policy,
        "plan",
        lambda _repo, rows, *_args: [dict(row, status="selected") for row in rows],
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["direct-pkg==1.0"]\n', encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text(
        "version = 1\nrevision = 3\n"
        '[[package]]\nname = "direct-pkg"\nversion = "1.0"\n\n'
        '[[package]]\nname = "transitive-pkg"\nversion = "2.0"\n',
        encoding="utf-8",
    )
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        (Path(kwargs["cwd"]) / "uv.lock").write_text(
            "version = 1\nrevision = 3\n"
            '[[package]]\nname = "direct-pkg"\nversion = "1.0"\n\n'
            '[[package]]\nname = "transitive-pkg"\nversion = "2.1"\n',
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(deps_bulk_sources.cancellation, "run", run)
    rows: list[dict[str, Any]] = []

    deps_bulk_sources.resolve_uv_closures(
        tmp_path,
        rows,
        only=["transitive-pkg"],
        exclude=[],
        include_majors=False,
        include_held=False,
    )

    assert commands == [
        ["uv", "lock", "--no-progress", "--upgrade-package", "transitive-pkg"]
    ]
    assert len(rows) == 1
    assert rows[0]["name"] == "transitive-pkg"
    assert rows[0]["status"] == "selected"
    assert rows[0]["required_group"].startswith("uv-closure-")


def test_uv_competing_closures_keep_incompatible_candidates_for_separate_trials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = importlib.import_module("deps_bulk_policy")
    monkeypatch.setattr(
        policy,
        "plan",
        lambda _repo, rows, *_args: [dict(row, status="selected") for row in rows],
    )
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    first = {
        "name": "first",
        "source": "uv-package",
        "old": "1.0",
        "new": "1.1",
        "status": "selected",
        "source_status": "outdated",
    }
    second = {
        "name": "second",
        "source": "uv-package",
        "old": "1.0",
        "new": "1.1",
        "status": "selected",
        "source_status": "outdated",
    }

    def resolve(_repo: Path, _project: dict[str, Any], *, direct_updates=None):
        if not direct_updates:
            return []
        version = "3.0" if direct_updates[0]["name"] == "first" else "4.0"
        return [
            {
                "name": "shared-transitive",
                "source": "uv-lock",
                "old": "2.0",
                "new": version,
                "status": "outdated",
                "source_status": "outdated",
            }
        ]

    monkeypatch.setattr(deps_bulk_sources, "_uv_lock_items", resolve)
    rows = [first, second]

    deps_bulk_sources.resolve_uv_closures(
        tmp_path,
        rows,
        only=[],
        exclude=[],
        include_majors=True,
        include_held=False,
    )

    assert first["status"] == "selected"
    assert second["status"] == "selected"
    shared = [row for row in rows if row.get("name") == "shared-transitive"]
    assert len(shared) == 2
    assert {row["new"] for row in shared} == {"3.0", "4.0"}
    assert len({first["required_group"], second["required_group"]}) == 2
    assert {row["required_group"] for row in shared} == {
        first["required_group"],
        second["required_group"],
    }
    assert not any(row.get("status") == "error" for row in rows)


def test_uv_overlapping_marker_records_merge_by_full_lock_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = importlib.import_module("deps_bulk_policy")
    monkeypatch.setattr(
        policy,
        "plan",
        lambda _repo, rows, *_args: [dict(row, status="selected") for row in rows],
    )
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    roots: list[dict[str, Any]] = [
        {
            "name": name,
            "source": "uv-package",
            "old": "1.0",
            "new": "1.1",
            "status": "selected",
            "source_status": "outdated",
        }
        for name in ("first", "second")
    ]
    marker_records = {
        "first": ("sys_platform == 'linux'", "1.0", "2.0"),
        "second": ("sys_platform == 'win32'", "1.0", "3.0"),
    }

    def resolve(_repo, _project, *, direct_updates=None):
        if not direct_updates:
            return []
        owner = direct_updates[0]["name"]
        marker, old, new = marker_records[owner]

        def record(version):
            return {
                "version": version,
                "marker": marker,
                "source_id": "registry-id",
                "requires_python": None,
            }

        return [
            {
                "name": "shared",
                "source": "uv-lock",
                "old": old,
                "new": new,
                "version_records_old": [record(old)],
                "version_records_new": [record(new)],
                "status": "outdated",
                "source_status": "outdated",
            }
        ]

    monkeypatch.setattr(deps_bulk_sources, "_uv_lock_items", resolve)
    rows: list[dict[str, Any]] = list(roots)

    deps_bulk_sources.resolve_uv_closures(
        tmp_path,
        rows,
        only=[],
        exclude=[],
        include_majors=True,
        include_held=False,
    )

    shared = [row for row in rows if row["name"] == "shared"]
    assert len(shared) == 1
    assert shared[0]["new"] == "2.0, 3.0"
    assert {record["marker"] for record in shared[0]["version_records_new"]} == {
        "sys_platform == 'linux'",
        "sys_platform == 'win32'",
    }
    assert roots[0]["required_group"] == roots[1]["required_group"]
    assert shared[0]["required_group"] == roots[0]["required_group"]


def test_uv_closure_bridge_merges_all_compatible_overlapping_groups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = importlib.import_module("deps_bulk_policy")
    monkeypatch.setattr(
        policy,
        "plan",
        lambda _repo, rows, *_args: [dict(row, status="selected") for row in rows],
    )
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    roots: list[dict[str, Any]] = [
        {
            "name": name,
            "source": "uv-package",
            "old": "1.0",
            "new": "1.1",
            "status": "selected",
            "source_status": "outdated",
        }
        for name in ("alpha", "beta", "bridge")
    ]

    def lock_row(name: str, new: str) -> dict[str, Any]:
        return {
            "name": name,
            "source": "uv-lock",
            "old": "1.0",
            "new": new,
            "status": "outdated",
            "source_status": "outdated",
        }

    def resolve(
        _repo: Path,
        _project: dict[str, Any],
        *,
        direct_updates: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if not direct_updates:
            return []
        name = direct_updates[0]["name"]
        if name == "alpha":
            return [lock_row("left", "2.0")]
        if name == "beta":
            return [lock_row("right", "3.0")]
        return [lock_row("left", "2.0"), lock_row("right", "3.0")]

    monkeypatch.setattr(deps_bulk_sources, "_uv_lock_items", resolve)
    rows: list[dict[str, Any]] = list(roots)

    deps_bulk_sources.resolve_uv_closures(
        tmp_path,
        rows,
        only=[],
        exclude=[],
        include_majors=True,
        include_held=False,
    )

    assert len({row["required_group"] for row in roots}) == 1
    lock_rows = [row for row in rows if row.get("source") == "uv-lock"]
    assert {row["name"] for row in lock_rows} == {"left", "right"}
    assert {row["required_group"] for row in lock_rows} == {roots[0]["required_group"]}


def test_uv_competing_lock_only_filters_reconcile_before_returning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = importlib.import_module("deps_bulk_policy")
    monkeypatch.setattr(
        policy,
        "plan",
        lambda _repo, rows, *_args: [dict(row, status="selected") for row in rows],
    )
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text(
        "version = 1\n"
        '[[package]]\nname = "package-a"\nversion = "1.0"\n\n'
        '[[package]]\nname = "package-b"\nversion = "1.0"\n\n'
        '[[package]]\nname = "shared"\nversion = "2.0"\n',
        encoding="utf-8",
    )

    def resolve(
        _repo: Path,
        _project: dict[str, Any],
        *,
        direct_updates=None,
        upgrade_packages=None,
    ):
        assert not direct_updates
        assert upgrade_packages
        target = upgrade_packages[0]
        version = "3.0" if target == "package-a" else "4.0"
        return [
            {
                "name": target,
                "package_name": target,
                "source": "uv-lock",
                "old": "1.0",
                "new": "1.1",
                "status": "outdated",
                "source_status": "outdated",
            },
            {
                "name": "shared",
                "package_name": "shared",
                "source": "uv-lock",
                "old": "2.0",
                "new": version,
                "status": "outdated",
                "source_status": "outdated",
            },
        ]

    monkeypatch.setattr(deps_bulk_sources, "_uv_lock_items", resolve)
    rows: list[dict[str, Any]] = []

    deps_bulk_sources.resolve_uv_closures(
        tmp_path,
        rows,
        only=["package-a", "package-b"],
        exclude=[],
        include_majors=True,
        include_held=False,
    )

    package_a = next(row for row in rows if row["name"] == "package-a")
    package_b = next(row for row in rows if row["name"] == "package-b")
    assert package_a["status"] == package_b["status"] == "selected"
    shared = [row for row in rows if row["name"] == "shared"]
    assert len(shared) == 2
    assert len({package_a["required_group"], package_b["required_group"]}) == 2
    assert {row["required_group"] for row in shared} == {
        package_a["required_group"],
        package_b["required_group"],
    }
    assert shared[0]["new"] == "3.0"
    assert shared[0]["status"] == "selected"


def test_uv_candidate_specific_incompatibility_drops_only_that_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    bad = {
        "name": "bad",
        "source": "uv-package",
        "old": "1",
        "new": "2",
        "status": "selected",
    }
    good = {
        "name": "good",
        "source": "uv-package",
        "old": "1",
        "new": "2",
        "status": "selected",
    }

    def resolve(_repo: Path, _project: dict[str, Any], *, direct_updates=None):
        if direct_updates:
            if direct_updates[0]["name"] == "bad":
                return [
                    {
                        "name": "uv lock discovery",
                        "source": "uv-lock",
                        "old": None,
                        "new": None,
                        "status": "error",
                        "error_code": "ERR_PRECONDITION_FAILED",
                        "reason": "candidate cannot resolve",
                    }
                ]
            return []
        return []

    monkeypatch.setattr(deps_bulk_sources, "_uv_lock_items", resolve)
    rows = [bad, good]
    deps_bulk_sources.resolve_uv_closures(
        tmp_path,
        rows,
        only=[],
        exclude=[],
        include_majors=False,
        include_held=False,
    )
    assert bad["status"] == "dropped"
    assert good["status"] == "selected"


def test_uv_lock_discovery_pairs_major_versions_by_marker_and_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname = 'fixture'\n", encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text(
        "version = 1\nrevision = 3\n"
        '[[package]]\nname = "marker-pkg"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\nmarker = "sys_platform == \'linux\'"\n\n'
        '[[package]]\nname = "marker-pkg"\nversion = "2.1"\nsource = { registry = "https://pypi.org/simple" }\nmarker = "sys_platform == \'win32\'"\n',
        encoding="utf-8",
    )

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        (Path(kwargs["cwd"]) / "uv.lock").write_text(
            "version = 1\nrevision = 3\n"
            '[[package]]\nname = "marker-pkg"\nversion = "1.1"\nsource = { registry = "https://pypi.org/simple" }\nmarker = "sys_platform == \'linux\'"\n\n'
            '[[package]]\nname = "marker-pkg"\nversion = "2.2"\nsource = { registry = "https://pypi.org/simple" }\nmarker = "sys_platform == \'win32\'"\n',
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(deps_bulk_sources.cancellation, "run", run)
    rows = deps_bulk_sources._uv_lock_items(tmp_path, {"project": {"name": "fixture"}})

    assert len(rows) == 1
    row = rows[0]
    assert row["version_records_old"] == [
        {
            "version": "1.0",
            "marker": "sys_platform == 'linux'",
            "source_id": deps_bulk_sources._uv_source_id(
                {"registry": "https://pypi.org/simple"}
            ),
            "requires_python": None,
        },
        {
            "version": "2.1",
            "marker": "sys_platform == 'win32'",
            "source_id": deps_bulk_sources._uv_source_id(
                {"registry": "https://pypi.org/simple"}
            ),
            "requires_python": None,
        },
    ]
    assert [record["version"] for record in row["version_records_new"]] == [
        "1.1",
        "2.2",
    ]


def test_uv_apply_environment_replaces_uv_paths_and_preserves_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UV_PROJECT", "/outside/project")
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", "/outside/python")
    monkeypatch.setenv("UV_INDEX_URL", "https://outside.invalid/simple")
    monkeypatch.setenv("UV_NATIVE_TLS", "1")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/managed/certs.pem")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/outside/config")

    env = deps_bulk_sources._uv_env(tmp_path, tmp_path / "scratch")
    scratch = tmp_path / "scratch"

    assert env["UV_PROJECT"] == str(tmp_path.resolve())
    assert env["UV_PYTHON_INSTALL_DIR"] == str(scratch / "uv-python")
    assert env["UV_PROJECT_ENVIRONMENT"] == str(scratch / ".venv")
    assert env["UV_INDEX_URL"] == "https://outside.invalid/simple"
    assert env["UV_NATIVE_TLS"] == "1"
    assert env["UV_PYTHON_DOWNLOADS"] == "never"
    assert env["HOME"] == str(scratch / "home")
    assert env["XDG_CONFIG_HOME"] == str(scratch / "xdg-config")
    assert env["MISE_SYSTEM_CONFIG_DIR"] == str(scratch / "mise-system-config")
    assert env["HTTPS_PROXY"] == "http://proxy.invalid:8080"
    assert env["NODE_EXTRA_CA_CERTS"] == "/managed/certs.pem"


def test_uv_apply_classifies_command_launch_failure_as_infrastructure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        deps_bulk_sources.cancellation,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(["uv"], 127, "", ""),
    )

    with pytest.raises(deps_bulk_sources.ResolverInfrastructureError):
        deps_bulk_sources._run_update(tmp_path, ["uv", "lock"])


@pytest.mark.parametrize(
    ("diagnostic", "expected"),
    [
        (
            "No solution: failed to resolve hostname-tools==3.0",
            RuntimeError,
        ),
        (
            "Caused by: HTTP status server error (503 Service Unavailable) "
            "for url (https://pypi.org/simple/tool)",
            deps_bulk_sources.ResolverInfrastructureError,
        ),
    ],
)
def test_uv_apply_wrapper_classifies_structured_solver_and_http_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnostic: str,
    expected: type[BaseException],
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"print({diagnostic!r}, file=sys.stderr)\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])

    with pytest.raises(expected) as error:
        deps_bulk_sources._run_update(tmp_path, ["uv", "lock"])

    assert diagnostic not in str(error.value)


@pytest.mark.parametrize(
    "stderr",
    [
        "No solution found because networkx==9.9 was unavailable",
        "No solution: failed to resolve hostname-tools==3.0",
        "failed to resolve networkx package metadata",
        "HTTP 404 from https://networkx.org/simple/networkx/",
        "HTTP 403 from https://pypi.org/simple/networkx/",
        "Caused by: HTTP status client error (404 Not Found) for url (...) ",
        "networkx-HTTP 503 package metadata unavailable",
    ],
)
def test_resolver_classifier_does_not_treat_package_or_http_client_errors_as_outage(
    stderr: str,
) -> None:
    assert not deps_bulk_sources._resolver_infrastructure_failure(1, stderr)


@pytest.mark.parametrize(
    "stderr",
    [
        "temporary failure resolving pypi.org",
        "TLS connection timed out to pypi.org",
        "certificate verify failed",
        "invalid peer certificate: UnknownIssuer",
        "dns error: failed to lookup address information",
        "client error (Connect)",
        "HTTP 429 Too Many Requests",
        "status code: 503 from package index",
        "Caused by: HTTP status server error (503 Service Unavailable) for url (...) ",
        "Caused by: HTTP status client error (429 Too Many Requests) for url (...) ",
    ],
)
def test_resolver_classifier_recognizes_transport_and_retryable_http_failures(
    stderr: str,
) -> None:
    assert deps_bulk_sources._resolver_infrastructure_failure(1, stderr)


@pytest.mark.parametrize(
    "diagnostic",
    [
        "error: failed to initialize cache: Permission denied (os error 13)",
        "No space left on device while writing cache entry",
        "failed to write cache: Input/output error",
        "cache error: EIO",
    ],
)
def test_uv_resolver_classifies_local_filesystem_failures_as_io(
    diagnostic: str,
) -> None:
    assert deps_bulk_sources._resolver_filesystem_failure(diagnostic)
    assert deps_bulk_sources._resolver_error_code(1, diagnostic) == "ERR_IO_FAILURE"


@pytest.mark.parametrize(
    "diagnostic",
    [
        "Because project depends on eio==2.0, version solving failed.",
        "No solution: project depends on eio==2.0 which is unavailable.",
    ],
)
def test_uv_resolver_classifier_keeps_eio_package_conflicts_candidate_specific(
    diagnostic: str,
) -> None:
    assert not deps_bulk_sources._resolver_filesystem_failure(diagnostic)
    assert (
        deps_bulk_sources._resolver_error_code(1, diagnostic)
        == "ERR_PRECONDITION_FAILED"
    )


def test_uv_apply_aborts_on_local_filesystem_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    diagnostic = "failed to initialize cache: Permission denied (os error 13)"
    monkeypatch.setattr(
        deps_bulk_sources.cancellation,
        "run",
        lambda args, **_kwargs: subprocess.CompletedProcess(args, 2, "", diagnostic),
    )

    with pytest.raises(deps_bulk_sources.ResolverFilesystemError):
        deps_bulk_sources._run_update(tmp_path, ["uv", "lock"])


def test_uv_lock_read_preserves_filesystem_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = tmp_path / "uv.lock"
    lock.write_text("version = 1\n", encoding="utf-8")
    read_text = Path.read_text

    def fail_lock_read(path: Path, *args, **kwargs):
        if path == lock:
            raise OSError(5, "input/output error")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_lock_read)
    with pytest.raises(OSError):
        deps_bulk_sources._uv_lock_state(tmp_path)


def test_apt_apply_classifies_transient_resolver_failure_as_infrastructure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        deps_bulk_sources.cancellation,
        "run",
        lambda *args, **_kwargs: subprocess.CompletedProcess(
            args[0], 1, "", "temporary failure resolving archive.ubuntu.com"
        ),
    )

    with pytest.raises(deps_bulk_sources.ResolverInfrastructureError):
        deps_bulk_sources._run_update(
            tmp_path, ["mise", "run", "deps:apt-pin", "--group", "ubuntu"]
        )


def test_apt_discovery_classifies_transient_failure_without_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = subprocess.CompletedProcess(
        ["mise", "run", "deps:apt-pin"], 1, "", "TLS connection timed out"
    )
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args, **_kwargs: (process, None, "direct", None),
    )
    rows = deps_bulk_sources._apt_items(tmp_path)
    assert rows[0]["status"] == "error"
    assert rows[0]["error_code"] == "ERR_SUBPROCESS_FAILED"


def test_apt_discovery_classifies_missing_mise_as_subprocess_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("mise executable missing")

    monkeypatch.setattr(deps_bulk_sources.cancellation, "run", missing)
    process, payload = deps_bulk_sources._run_apt_check_command(tmp_path, "direct")
    monkeypatch.setattr(
        deps_bulk_sources,
        "_run_apt_check",
        lambda *_args, **_kwargs: (process, payload, "direct", None),
    )

    row = deps_bulk_sources._apt_items(tmp_path)[0]

    assert row["status"] == "error"
    assert row["error_code"] == "ERR_SUBPROCESS_FAILED"


def test_gh_missing_executable_keeps_subprocess_class_through_renovate_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("gh executable missing")

    monkeypatch.setattr(deps_bulk_sources.cancellation, "run", missing)

    rows = deps_bulk_sources._renovate_rows(tmp_path)

    assert len(rows) == 2
    assert all(row["status"] == "error" for row in rows)
    assert all(row["error_code"] == "ERR_SUBPROCESS_FAILED" for row in rows)


def test_gh_malformed_upstream_json_is_precondition_through_renovate_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def malformed(
        command: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 0, "{invalid", "")

    monkeypatch.setattr(deps_bulk_sources.cancellation, "run", malformed)

    rows = deps_bulk_sources._renovate_rows(tmp_path)

    assert len(rows) == 2
    assert all(row["status"] == "error" for row in rows)
    assert all(row["error_code"] == "ERR_PRECONDITION_FAILED" for row in rows)


def test_uv_audit_transient_error_keeps_subprocess_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    from deps_audit import auditor

    monkeypatch.setattr(
        auditor,
        "audit_dependencies",
        lambda *_args, **_kwargs: SimpleNamespace(
            items=[],
            errors=[SimpleNamespace(code="ERR_NETWORK_FAILED")],
        ),
    )

    rows = deps_bulk_sources._uv_items(tmp_path)

    assert rows[0]["status"] == "error"
    assert rows[0]["error_code"] == "ERR_SUBPROCESS_FAILED"


def test_uv_direct_audit_receives_only_selected_nonexcluded_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["keep-pkg==1.0", "skip-pkg==2.0"]\n',
        encoding="utf-8",
    )
    from deps_audit import auditor

    selections: list[set[str] | None] = []

    def audit(_repo: Path, **kwargs: Any) -> SimpleNamespace:
        selections.append(kwargs["uv_package_names"])
        return SimpleNamespace(items=[], errors=[])

    monkeypatch.setattr(auditor, "audit_dependencies", audit)

    deps_bulk_sources._uv_items(
        tmp_path,
        only=["uv-package:keep-pkg"],
        exclude=["skip-pkg"],
    )
    deps_bulk_sources._uv_items(tmp_path, exclude=["uv-package:keep-pkg"])

    assert selections == [{"keep-pkg"}, {"skip-pkg"}]


def test_uv_scoped_lock_discovery_omits_excluded_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text(
        "version = 1\n"
        '[[package]]\nname = "excluded-pkg"\nversion = "1.0"\n\n'
        '[[package]]\nname = "eligible-pkg"\nversion = "1.0"\n',
        encoding="utf-8",
    )
    calls: list[list[str]] = []

    def resolve(_repo, _project, *, upgrade_packages=None, direct_updates=None):
        assert not direct_updates
        assert upgrade_packages
        calls.append(upgrade_packages)
        target = upgrade_packages[0]
        return [
            {
                "name": target,
                "source": "uv-lock",
                "old": "1.0",
                "new": "1.1",
                "status": "outdated",
                "source_status": "outdated",
            }
        ]

    monkeypatch.setattr(deps_bulk_sources, "_uv_lock_items", resolve)
    policy = importlib.import_module("deps_bulk_policy")
    monkeypatch.setattr(
        policy,
        "plan",
        lambda _repo, rows, *_args: [dict(row, status="selected") for row in rows],
    )
    rows: list[dict[str, Any]] = []

    deps_bulk_sources.resolve_uv_closures(
        tmp_path,
        rows,
        only=[],
        exclude=["uv-lock:excluded-pkg"],
        include_majors=True,
        include_held=False,
    )

    assert calls == [["eligible-pkg"]]
    assert [row["name"] for row in rows] == ["eligible-pkg"]


def test_uv_only_target_can_select_held_transitive_package(tmp_path: Path, monkeypatch):
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "renovate.json5").write_text(
        '{"packageRules":[{"matchDepNames":["held-pkg"],'
        '"dependencyDashboardApproval":true}]}\n',
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text(
        'version = 1\n[[package]]\nname = "held-pkg"\nversion = "1.0"\n',
        encoding="utf-8",
    )

    def resolve(
        _repo: Path,
        _project: dict[str, Any],
        *,
        upgrade_packages: list[str] | None = None,
        direct_updates: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        assert upgrade_packages is not None
        return [
            {
                "name": upgrade_packages[0],
                "source": "uv-lock",
                "old": "1.0",
                "new": "1.1",
                "version_records_old": [
                    {
                        "version": "1.0",
                        "marker": None,
                        "source_id": "registry-id",
                        "requires_python": None,
                    }
                ],
                "version_records_new": [
                    {
                        "version": "1.1",
                        "marker": None,
                        "source_id": "registry-id",
                        "requires_python": None,
                    }
                ],
                "status": "outdated",
                "source_status": "outdated",
            }
        ]

    monkeypatch.setattr(deps_bulk_sources, "_uv_lock_items", resolve)
    rows: list[dict[str, Any]] = []

    deps_bulk_sources.resolve_uv_closures(
        tmp_path,
        rows,
        only=["uv-lock:held-pkg"],
        exclude=[],
        include_majors=False,
        include_held=False,
    )

    assert len(rows) == 1
    assert rows[0]["name"] == "held-pkg"
    assert rows[0]["status"] == "selected"


def test_uv_direct_candidate_is_blocked_by_held_unselected_closure_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "renovate.json5").write_text(
        '{"packageRules":[{"matchDepNames":["held-pkg"],'
        '"dependencyDashboardApproval":true}]}\n',
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["direct-pkg==1.0"]\n', encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text(
        'version = 1\n[[package]]\nname = "held-pkg"\nversion = "1.0"\n',
        encoding="utf-8",
    )

    def resolve(
        _repo: Path,
        _project: dict[str, Any],
        *,
        upgrade_packages: list[str] | None = None,
        direct_updates: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if not direct_updates:
            return []
        return [
            {
                "name": "held-pkg",
                "source": "uv-lock",
                "old": "1.0",
                "new": "1.1",
                "version_records_old": [
                    {
                        "version": "1.0",
                        "marker": None,
                        "source_id": "registry-id",
                        "requires_python": None,
                    }
                ],
                "version_records_new": [
                    {
                        "version": "1.1",
                        "marker": None,
                        "source_id": "registry-id",
                        "requires_python": None,
                    }
                ],
                "status": "outdated",
                "source_status": "outdated",
            }
        ]

    monkeypatch.setattr(deps_bulk_sources, "_uv_lock_items", resolve)
    direct = {
        "name": "direct-pkg",
        "source": "uv-package",
        "old": "1.0",
        "new": "1.1",
        "status": "selected",
        "source_status": "outdated",
    }
    rows: list[dict[str, Any]] = [direct]

    deps_bulk_sources.resolve_uv_closures(
        tmp_path,
        rows,
        only=["uv-package:direct-pkg"],
        exclude=[],
        include_majors=False,
        include_held=False,
    )

    assert direct["status"] == "dropped"
    assert "held by Renovate approval" in direct["reason"]


def test_uv_exclusion_normalizes_pep503_name_in_transitive_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "renovate.json5").write_text("{}\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["consumer-pkg==1.0"]\n', encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text(
        'version = 1\n[[package]]\nname = "pydantic-core"\nversion = "1.0"\n',
        encoding="utf-8",
    )

    def resolve(
        _repo: Path,
        _project: dict[str, Any],
        *,
        upgrade_packages: list[str] | None = None,
        direct_updates: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if not direct_updates:
            return []
        return [
            {
                "name": "pydantic_core",
                "source": "uv-lock",
                "old": "1.0",
                "new": "1.1",
                "version_records_old": [
                    {
                        "version": "1.0",
                        "marker": None,
                        "source_id": "registry-id",
                        "requires_python": None,
                    }
                ],
                "version_records_new": [
                    {
                        "version": "1.1",
                        "marker": None,
                        "source_id": "registry-id",
                        "requires_python": None,
                    }
                ],
                "status": "outdated",
                "source_status": "outdated",
            }
        ]

    monkeypatch.setattr(deps_bulk_sources, "_uv_lock_items", resolve)
    consumer = {
        "name": "consumer-pkg",
        "source": "uv-package",
        "old": "1.0",
        "new": "1.1",
        "status": "selected",
        "source_status": "outdated",
    }
    rows: list[dict[str, Any]] = [consumer]

    deps_bulk_sources.resolve_uv_closures(
        tmp_path,
        rows,
        only=[],
        exclude=["pydantic_core"],
        include_majors=False,
        include_held=False,
    )

    assert consumer["status"] == "dropped"
    assert "excluded by --exclude" in consumer["reason"]
    assert not any(
        row.get("name") == "pydantic_core" and row.get("status") == "selected"
        for row in rows
    )


def test_uv_lock_discovery_classifies_missing_executable_as_subprocess_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_uv_project(tmp_path, direct="direct-pkg==1.0", lock_packages="")

    def missing(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("uv executable missing")

    monkeypatch.setattr(deps_bulk_sources.cancellation, "run", missing)

    rows = deps_bulk_sources._uv_lock_items(
        tmp_path, {"project": {"dependencies": ["direct-pkg==1.0"]}}
    )

    assert rows[0]["status"] == "error"
    assert rows[0]["error_code"] == "ERR_SUBPROCESS_FAILED"


def test_uv_project_read_failure_is_io_error_in_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text("[project]\n", encoding="utf-8")
    from deps_audit import auditor

    monkeypatch.setattr(
        auditor,
        "audit_dependencies",
        lambda *_args, **_kwargs: SimpleNamespace(items=[], errors=[]),
    )
    monkeypatch.setattr(deps_bulk_sources, "_apt_items", lambda _repo: [])
    monkeypatch.setattr(deps_bulk_sources, "_renovate_rows", lambda _repo: [])
    original_read_text = Path.read_text

    def fail_project_read(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == project:
            raise PermissionError("fixture unreadable pyproject")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_project_read)

    rows = deps_bulk_sources.discover(tmp_path)

    assert len(rows) == 1
    assert rows[0]["status"] == "error"
    assert rows[0]["error_code"] == "ERR_IO_FAILURE"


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
        assert args[:3] == ["issue", "view", "279"]
        return {
            "number": 279,
            "title": "Dependency Dashboard",
            "url": "https://github.com/ray-manaloto/dotfiles-v2/issues/279",
            "state": "OPEN",
            "body": (
                "- [x] Update package <!-- renovate: datasource=github-tags -->\n"
                "- [ ] Hold another package\n"
                "### Awaiting Approval\n"
                "- [ ] Pending dependency\n"
                "- [ ] <!-- manual job --> Lock file maintenance\n"
                "- [ ] <!-- rebase-all -->\n"
                "- [ ] Rebase all open PRs\n"
            ),
        }, None

    monkeypatch.setattr(deps_bulk_sources, "_gh_json", gh_json)

    rows = deps_bulk_sources._renovate_rows(Path("/repo"))

    assert [(row["name"], row["status"]) for row in rows] == [
        ("Renovate PR #4", "observed"),
        ("Update package", "approved"),
        ("Hold another package", "held"),
        ("Pending dependency", "held"),
    ]
    assert "chore(deps): update curl to 8.20.1" in rows[0]["reason"]
    assert "<!--" not in rows[1]["name"]
    assert rows[2]["reason"] == "unchecked dashboard item explicitly marked as a hold"
    assert (
        rows[3]["reason"] == "unchecked item is awaiting Dependency Dashboard approval"
    )


@pytest.mark.parametrize("kind", ["pr", "issue"])
def test_dashboard_source_wrong_shape_is_an_explicit_error_row(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    def gh_json(_repo: Path, args: list[str]) -> tuple[Any, str | None]:
        if args[0] == "pr":
            return ({"not": "a list"} if kind == "pr" else []), None
        return ({"not": "an issue record"} if kind == "issue" else []), None

    monkeypatch.setattr(deps_bulk_sources, "_gh_json", gh_json)

    rows = deps_bulk_sources._renovate_rows(Path("/repo"))

    assert any(
        row["source"] == ("renovate-pr" if kind == "pr" else "renovate-dashboard")
        and row["status"] == "error"
        and (
            "invalid" in row["reason"]
            or "definitive" in row["reason"]
            or "canonical" in row["reason"]
        )
        for row in rows
    )


def test_dashboard_rejects_noncanonical_issue_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gh_json(_repo: Path, args: list[str]) -> tuple[Any, str | None]:
        if args[0] == "pr":
            return [], None
        return {
            "number": 279,
            "title": "Dependency Dashboard",
            "url": "https://example.invalid/279",
            "state": "OPEN",
            "body": "- [x] Do not treat this as an approval",
        }, None

    monkeypatch.setattr(deps_bulk_sources, "_gh_json", gh_json)

    rows = deps_bulk_sources._renovate_rows(Path("/repo"))

    assert len(rows) == 1
    assert rows[0]["source"] == "renovate-dashboard"
    assert rows[0]["status"] == "error"
    assert "canonical open Dependency Dashboard #279" in rows[0]["reason"]


def test_renovate_pr_reports_inventory_at_limit_as_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gh_json(_repo: Path, args: list[str]) -> tuple[Any, str | None]:
        return [
            {
                "number": number,
                "title": f"chore(deps): update example to {number}",
                "url": f"https://example.invalid/{number}",
                "headRefName": f"renovate/example-{number}",
            }
            for number in range(1000)
        ], None

    monkeypatch.setattr(deps_bulk_sources, "_gh_json", gh_json)

    rows = deps_bulk_sources._renovate_rows(Path("/repo"))

    assert any(
        row["source"] == "renovate-pr"
        and row["status"] == "error"
        and "may be truncated" in row["reason"]
        for row in rows
    )


def test_dashboard_queries_and_accepts_canonical_issue_279(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def gh_json(_repo: Path, args: list[str]) -> tuple[Any, str | None]:
        calls.append(args)
        if args[0] == "pr":
            return [], None
        return {
            "number": 279,
            "title": "Dependency Dashboard",
            "url": "https://github.com/ray-manaloto/dotfiles-v2/issues/279",
            "state": "OPEN",
            "body": "- [ ] pending",
        }, None

    monkeypatch.setattr(deps_bulk_sources, "_gh_json", gh_json)
    rows = deps_bulk_sources._renovate_rows(Path("/repo"))

    assert calls[1][:3] == ["issue", "view", "279"]
    assert rows[0]["name"] == "pending"
    assert rows[0]["status"] == "observed"


def test_dashboard_empty_issue_result_is_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        deps_bulk_sources,
        "_gh_json",
        lambda _repo, args: ([], None) if args[0] == "pr" else (None, None),
    )

    rows = deps_bulk_sources._renovate_rows(Path("/repo"))

    assert len(rows) == 1
    assert rows[0]["source"] == "renovate-dashboard"
    assert rows[0]["status"] == "error"


def test_dashboard_with_canonical_identity_but_no_checklist_is_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gh_json(_repo: Path, args: list[str]) -> tuple[Any, str | None]:
        if args[0] == "pr":
            return [], None
        return {
            "number": 279,
            "title": "Dependency Dashboard",
            "url": "https://github.com/ray-manaloto/dotfiles-v2/issues/279",
            "state": "OPEN",
            "body": "## Dependency Dashboard\n\nNo body data was returned.",
        }, None

    monkeypatch.setattr(deps_bulk_sources, "_gh_json", gh_json)

    rows = deps_bulk_sources._renovate_rows(Path("/repo"))

    assert len(rows) == 1
    assert rows[0]["source"] == "renovate-dashboard"
    assert rows[0]["status"] == "error"
    assert "no definitive checklist entries" in rows[0]["reason"]


def test_dashboard_with_controls_only_is_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gh_json(_repo: Path, args: list[str]) -> tuple[Any, str | None]:
        if args[0] == "pr":
            return [], None
        return {
            "number": 279,
            "title": "Dependency Dashboard",
            "url": "https://github.com/ray-manaloto/dotfiles-v2/issues/279",
            "state": "OPEN",
            "body": "- [ ] Rebase all\n- [ ] Manual job",
        }, None

    monkeypatch.setattr(deps_bulk_sources, "_gh_json", gh_json)
    rows = deps_bulk_sources._renovate_rows(Path("/repo"))
    assert len(rows) == 1
    assert rows[0]["status"] == "error"


def test_dashboard_accepts_recognized_empty_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gh_json(_repo: Path, args: list[str]) -> tuple[Any, str | None]:
        if args[0] == "pr":
            return [], None
        return {
            "number": 279,
            "title": "Dependency Dashboard",
            "url": "https://github.com/ray-manaloto/dotfiles-v2/issues/279",
            "state": "OPEN",
            "body": "No pending updates.",
        }, None

    monkeypatch.setattr(deps_bulk_sources, "_gh_json", gh_json)
    assert deps_bulk_sources._renovate_rows(Path("/repo")) == []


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
        "--bounds",
        "exact",
        "--group",
        "test",
        "pytest==9.2.0",
        "uv",
        "lock",
        "--upgrade-package",
        "pytest",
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
            '[project]\ndependencies = ["pytest==9.2.0"]\n'
            '[dependency-groups]\ntest = ["pytest==9.1.0"]\n',
            encoding="utf-8",
        )
        (repo / "uv.lock").write_text(
            "version = 1\nrevision = 3\n"
            '[[package]]\nname = "pytest"\nversion = "9.2.0"\n\n'
            '[[package]]\nname = "pluggy"\nversion = "1.1.0"\n',
            encoding="utf-8",
        )

    monkeypatch.setattr(deps_bulk_sources, "_run_update", run)

    with pytest.raises(RuntimeError, match="collateral lock records: pluggy"):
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


def test_uv_apply_group_realizes_selected_direct_and_transitive_updates_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_uv_project(
        tmp_path,
        direct="direct-pkg==1.0",
        lock_packages=(
            '[[package]]\nname = "direct-pkg"\nversion = "1.0"\n\n'
            '[[package]]\nname = "transitive-pkg"\nversion = "2.0"\n'
        ),
    )
    calls: list[list[str]] = []

    def run(repo: Path, command: list[str]) -> None:
        calls.append(command)
        if command[1] == "add":
            (repo / "pyproject.toml").write_text(
                '[project]\ndependencies = ["direct-pkg==1.1"]\n'
                '[dependency-groups]\ntest = ["pytest==9.1.0"]\n',
                encoding="utf-8",
            )
            return
        (repo / "uv.lock").write_text(
            "version = 1\nrevision = 3\n"
            '[[package]]\nname = "direct-pkg"\nversion = "1.1"\n\n'
            '[[package]]\nname = "transitive-pkg"\nversion = "2.1"\n',
            encoding="utf-8",
        )

    monkeypatch.setattr(deps_bulk_sources, "_run_update", run)

    deps_bulk_sources.apply_group(
        tmp_path,
        [
            {
                "source": "uv-package",
                "name": "direct-pkg",
                "old": "1.0",
                "new": "1.1",
                "status": "selected",
                "source_status": "outdated",
                "group": None,
            },
            {
                "source": "uv-lock",
                "name": "transitive-pkg",
                "old": "2.0",
                "new": "2.1",
                "status": "selected",
                "source_status": "outdated",
                "version_records_old": [
                    {
                        "version": "2.0",
                        "marker": None,
                        "source_id": None,
                        "requires_python": None,
                    }
                ],
                "version_records_new": [
                    {
                        "version": "2.1",
                        "marker": None,
                        "source_id": None,
                        "requires_python": None,
                    }
                ],
            },
        ],
    )

    assert len(calls) == 2
    assert calls[0][-1] == "direct-pkg==1.1"
    assert calls[1] == [
        "uv",
        "lock",
        "--upgrade-package",
        "direct-pkg",
        "--upgrade-package",
        "transitive-pkg",
    ]


def test_uv_apply_aborts_on_network_download_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_uv_project(
        tmp_path,
        direct="direct-pkg==1.0",
        lock_packages=('[[package]]\nname = "transitive-pkg"\nversion = "2.0"\n'),
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "print('Failed to download distribution due to network timeout', file=sys.stderr)\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])

    with pytest.raises(deps_bulk_sources.ResolverInfrastructureError):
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


def test_uv_apply_group_rejects_unselected_full_lock_record_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_uv_project(
        tmp_path,
        direct="pytest==9.1.0",
        lock_packages=(
            '[[package]]\nname = "pytest"\nversion = "9.1.0"\n\n'
            '[[package]]\nname = "pluggy"\nversion = "1.0.0"\nsource = { registry = "https://a.invalid/simple" }\n'
        ),
    )

    def run(repo: Path, _command: list[str]) -> None:
        (repo / "pyproject.toml").write_text(
            '[project]\ndependencies = ["pytest==9.2.0"]\n'
            '[dependency-groups]\ntest = ["pytest==9.1.0"]\n',
            encoding="utf-8",
        )
        (repo / "uv.lock").write_text(
            "version = 1\nrevision = 3\n"
            '[[package]]\nname = "pytest"\nversion = "9.2.0"\n\n'
            '[[package]]\nname = "pluggy"\nversion = "1.0.0"\nsource = { registry = "https://b.invalid/simple" }\n',
            encoding="utf-8",
        )

    monkeypatch.setattr(deps_bulk_sources, "_run_update", run)

    with pytest.raises(RuntimeError, match="collateral lock records: pluggy"):
        deps_bulk_sources.apply_group(
            tmp_path,
            [
                {
                    "source": "uv-package",
                    "name": "pytest",
                    "old": "9.1.0",
                    "new": "9.2.0",
                    "status": "selected",
                    "source_status": "outdated",
                }
            ],
        )


@pytest.mark.parametrize("change_windows_source", [False, True])
def test_uv_apply_validates_changed_record_identity_and_preserves_other_markers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change_windows_source: bool,
) -> None:
    linux = "sys_platform == 'linux'"
    windows = "sys_platform == 'win32'"
    source = "https://pypi.org/simple"
    _write_uv_project(
        tmp_path,
        direct="",
        lock_packages=(
            f'[[package]]\nname = "marker-pkg"\nversion = "1.0"\nsource = {{ registry = "{source}" }}\nmarker = "{linux}"\n\n'
            f'[[package]]\nname = "marker-pkg"\nversion = "2.1"\nsource = {{ registry = "{source}" }}\nmarker = "{windows}"\n'
        ),
    )
    source_id = deps_bulk_sources._uv_source_id({"registry": source})
    row = {
        "source": "uv-lock",
        "name": "marker-pkg",
        "old": "1.0",
        "new": "1.1",
        "status": "selected",
        "source_status": "outdated",
        "version_records_old": [
            {
                "version": "1.0",
                "marker": linux,
                "source_id": source_id,
                "requires_python": None,
            }
        ],
        "version_records_new": [
            {
                "version": "1.1",
                "marker": linux,
                "source_id": source_id,
                "requires_python": None,
            }
        ],
    }

    def run(repo: Path, _command: list[str]) -> None:
        windows_source = (
            "https://alternate.invalid/simple" if change_windows_source else source
        )
        (repo / "uv.lock").write_text(
            "version = 1\nrevision = 3\n"
            f'[[package]]\nname = "marker-pkg"\nversion = "1.1"\nsource = {{ registry = "{source}" }}\nmarker = "{linux}"\n\n'
            f'[[package]]\nname = "marker-pkg"\nversion = "2.1"\nsource = {{ registry = "{windows_source}" }}\nmarker = "{windows}"\n',
            encoding="utf-8",
        )

    monkeypatch.setattr(deps_bulk_sources, "_run_update", run)
    if change_windows_source:
        with pytest.raises(RuntimeError, match="marker or source identities"):
            deps_bulk_sources.apply_group(tmp_path, [row])
    else:
        deps_bulk_sources.apply_group(tmp_path, [row])


def test_uv_apply_allows_selected_specifier_in_real_virtual_lock_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "dotfiles-v2"\nversion = "0.1.0"\n'
        'dependencies = ["cyclopts==5.6.0", "filelock==4.3.2"]\n',
        encoding="utf-8",
    )
    lock_prefix = (
        "version = 1\nrevision = 5\n\n"
        '[[package]]\nname = "cyclopts"\nversion = "5.6.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n\n'
        '[[package]]\nname = "dotfiles-v2"\nversion = "0.1.0"\n'
        'source = { virtual = "." }\n'
        'dependencies = [{ name = "cyclopts" }, { name = "filelock" }]\n\n'
        "[package.metadata]\nrequires-dist = [\n"
        '    { name = "cyclopts", specifier = "==5.6.0" },\n'
        '    { name = "filelock", specifier = "==4.3.2" },\n'
        "]\n"
    )
    (tmp_path / "uv.lock").write_text(
        lock_prefix,
        encoding="utf-8",
    )

    def run(repo: Path, _command: list[str]) -> None:
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "dotfiles-v2"\nversion = "0.1.0"\n'
            'dependencies = ["cyclopts==5.7.0", "filelock==4.3.2"]\n',
            encoding="utf-8",
        )
        (repo / "uv.lock").write_text(
            lock_prefix.replace("cyclopts==5.6.0", "cyclopts==5.7.0")
            .replace('version = "5.6.0"', 'version = "5.7.0"')
            .replace('specifier = "==5.6.0"', 'specifier = "==5.7.0"'),
            encoding="utf-8",
        )

    monkeypatch.setattr(deps_bulk_sources, "_run_update", run)

    deps_bulk_sources.apply_group(
        tmp_path,
        [
            {
                "source": "uv-package",
                "name": "cyclopts",
                "old": "5.6.0",
                "new": "5.7.0",
                "status": "selected",
                "source_status": "outdated",
            }
        ],
    )


def test_uv_virtual_metadata_tracks_transitive_dependency_group_includes() -> None:
    before = {
        "metadata": {
            "requires-dev": {
                "dev": [{"name": "ty", "specifier": "==0.0.115"}],
                "lint": [{"name": "ty", "specifier": "==0.0.115"}],
                "test": [],
            }
        }
    }
    project = {
        "dependency-groups": {
            "dev": [{"include-group": "lint"}, {"include-group": "test"}],
            "lint": ["ty==0.0.115"],
            "test": [],
        }
    }
    expected = deps_bulk_sources._expected_virtual_record(
        before,
        {"ty": ("ty", {"1.0.0"}, "lint", "", "0.0.115")},
        project,
    )

    assert expected["metadata"]["requires-dev"]["dev"] == [
        {"name": "ty", "specifier": "==1.0.0"}
    ]
    assert expected["metadata"]["requires-dev"]["lint"] == [
        {"name": "ty", "specifier": "==1.0.0"}
    ]
    assert expected["metadata"]["requires-dev"]["test"] == []


def test_uv_apply_rejects_unselected_virtual_requirement_metadata_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "dotfiles-v2"\nversion = "0.1.0"\n'
        'dependencies = ["cyclopts==5.6.0", "filelock==4.3.2"]\n',
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text(
        "version = 1\nrevision = 5\n\n"
        '[[package]]\nname = "cyclopts"\nversion = "5.6.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n\n'
        '[[package]]\nname = "dotfiles-v2"\nversion = "0.1.0"\n'
        'source = { virtual = "." }\n'
        'dependencies = [{ name = "cyclopts" }, { name = "filelock" }]\n\n'
        "[package.metadata]\nrequires-dist = [\n"
        '    { name = "cyclopts", specifier = "==5.6.0" },\n'
        '    { name = "filelock", specifier = "==4.3.2" },\n'
        "]\n",
        encoding="utf-8",
    )

    def run(repo: Path, _command: list[str]) -> None:
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "dotfiles-v2"\nversion = "0.1.0"\n'
            'dependencies = ["cyclopts==5.7.0", "filelock==4.3.2"]\n',
            encoding="utf-8",
        )
        (repo / "uv.lock").write_text(
            "version = 1\nrevision = 5\n\n"
            '[[package]]\nname = "cyclopts"\nversion = "5.7.0"\n'
            'source = { registry = "https://pypi.org/simple" }\n\n'
            '[[package]]\nname = "dotfiles-v2"\nversion = "0.1.0"\n'
            'source = { virtual = "." }\n'
            'dependencies = [{ name = "cyclopts" }]\n\n'
            "[package.metadata]\nrequires-dist = [\n"
            '    { name = "cyclopts", specifier = "==5.7.0" },\n'
            "]\n",
            encoding="utf-8",
        )

    monkeypatch.setattr(deps_bulk_sources, "_run_update", run)

    with pytest.raises(RuntimeError, match="unrelated virtual project lock metadata"):
        deps_bulk_sources.apply_group(
            tmp_path,
            [
                {
                    "source": "uv-package",
                    "name": "cyclopts",
                    "old": "5.6.0",
                    "new": "5.7.0",
                    "status": "selected",
                    "source_status": "outdated",
                }
            ],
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
        deps_bulk_sources.cancellation,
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
