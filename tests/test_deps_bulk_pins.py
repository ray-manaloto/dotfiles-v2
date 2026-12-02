"""Offline coverage for Renovate and upstream pin resolution."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from tasks_py_loader import TASKS_PY_DIR, load_module

sys.path.insert(0, str(TASKS_PY_DIR))
pins = load_module("deps_bulk_pins")


SHA = "a" * 40
NEXT_SHA = "b" * 40
DIGEST = "sha256:" + "1" * 64
NEXT_DIGEST = "sha256:" + "2" * 64


def test_retag_preserves_release_and_reports_both_commits(tmp_path, monkeypatch):
    root = _repo(tmp_path, monkeypatch, [])
    path = _track(
        root, ".github/workflows/ci.yml", f"- uses: actions/checkout@{SHA} # v4.2.2\n"
    )
    monkeypatch.setattr(
        pins,
        "resolve",
        lambda group: (
            "v4.2.2",
            "https://github.com/actions/checkout/releases",
            {"digest": NEXT_SHA},
        ),
    )
    (row,) = pins.discover(root)
    assert (row["old"], row["new"]) == (SHA, NEXT_SHA)
    pins.apply(root, row)
    assert path.read_text() == f"- uses: actions/checkout@{NEXT_SHA} # v4.2.2\n"


def test_apply_refuses_digest_change_after_discovery_at_same_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path, monkeypatch, [])
    path = _track(
        root, ".github/workflows/ci.yml", f"- uses: actions/checkout@{SHA} # v4.2.2\n"
    )
    monkeypatch.setattr(
        pins,
        "resolve",
        lambda _group: (
            "v4.2.2",
            "https://github.com/actions/checkout/releases/tag/v4.2.2",
            {"digest": NEXT_SHA},
        ),
    )
    (row,) = pins.discover(root)
    assert row["owned_paths"] == [".github/workflows/ci.yml"]
    assert row["site_expectations"] == [
        (".github/workflows/ci.yml", f"- uses: actions/checkout@{SHA} # v4.2.2")
    ]
    path.write_text(f"- uses: actions/checkout@{NEXT_SHA} # v4.2.2\n")
    with pytest.raises(ValueError, match="changed after discovery"):
        pins.apply(root, row)


def _repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managers: list[dict]
) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.setattr(
        pins.policy, "read_config", lambda _root: {"customManagers": managers}
    )
    return tmp_path


def _track(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    subprocess.run(["git", "add", "--", rel], cwd=root, check=True)
    return path


def _manager(pattern: str, match: str, **values: str) -> dict:
    return {
        "managerFilePatterns": [f"/{pattern}/"],
        "matchStrings": [match],
        **values,
    }


def test_sites_discovers_regex_and_actions_managers_with_captured_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(
        tmp_path,
        monkeypatch,
        [
            _manager(
                r"^tasks/vm/up$",
                r'PACKSLIP_VER="(?<currentValue>v[0-9]+\.[0-9]+\.[0-9]+)"\nPACKSLIP_SHA256_MACOS_ARM64="(?<currentDigest>[a-f0-9]{64})"',
                datasourceTemplate="github-release-attachments",
                depNameTemplate="packslip",
                packageNameTemplate="jdx/packslip",
            )
        ],
    )
    _track(
        root,
        "tasks/vm/up",
        f'PACKSLIP_VER="v1.2.3"\nPACKSLIP_SHA256_MACOS_ARM64="{"c" * 64}"\n',
    )
    _track(
        root,
        ".github/workflows/ci.yml",
        f"steps:\n  - uses: actions/checkout@{SHA} # v4.2.2\n  - uses: actions/setup-python@{NEXT_SHA} # v5.3.0\n",
    )

    found = list(pins.sites(root))

    assert [
        (site["name"], site["repo"], site["kind"], site["old"]) for site in found
    ] == [
        ("packslip", "jdx/packslip", "github-release-attachments", "v1.2.3"),
        ("actions/checkout", "actions/checkout", "github-actions", "v4.2.2"),
        ("actions/setup-python", "actions/setup-python", "github-actions", "v5.3.0"),
    ]
    assert found[1]["match"].group("currentDigest") == SHA
    assert found[1]["match"].group("currentValue") == "v4.2.2"


def test_resolve_action_uses_latest_stable_release_and_validates_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_gh(path: str):
        calls.append(path)
        if path.startswith("repos/actions/checkout/releases?per_page=100&page=1"):
            return [
                {
                    "draft": False,
                    "prerelease": True,
                    "tag_name": "v9.0.0-rc.1",
                    "assets": [],
                },
                {
                    "draft": True,
                    "prerelease": False,
                    "tag_name": "v8.0.0",
                    "assets": [],
                },
                {
                    "draft": False,
                    "prerelease": False,
                    "tag_name": "v4.3.0",
                    "assets": [],
                },
            ]
        return {"sha": NEXT_SHA}

    monkeypatch.setattr(pins, "gh", fake_gh)
    site = {
        "kind": "github-actions",
        "name": "actions/checkout",
        "repo": "actions/checkout",
        "old": "v4.2.2",
        "extract": None,
    }

    new, url, metadata = pins.resolve([site])

    assert new == "v4.3.0"
    assert url == "https://github.com/actions/checkout/releases/tag/v4.3.0"
    assert metadata == {"digest": NEXT_SHA}
    assert calls == [
        "repos/actions/checkout/releases?per_page=100&page=1",
        "repos/actions/checkout/commits/v4.3.0",
    ]


def test_resolve_rejects_prerelease_only_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pins,
        "gh",
        lambda _path: [
            {
                "draft": False,
                "prerelease": True,
                "tag_name": "v2.0.0-rc.1",
                "assets": [],
            }
        ],
    )
    site = {
        "kind": "github-releases",
        "name": "toy",
        "repo": "example/toy",
        "old": "1.0.0",
        "extract": None,
    }

    with pytest.raises(ValueError, match="no compatible stable release"):
        pins.resolve([site])


def test_resolve_docker_uses_registry_digest_after_stable_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pins, "_registry_tags", lambda _image: ["v0.8.0-omnibus", "v0.8.1-omnibus"]
    )
    seen: list[str] = []

    def fake_image_digest(ref: str) -> str:
        seen.append(ref)
        return NEXT_DIGEST

    monkeypatch.setattr(pins, "image_digest", fake_image_digest)
    site = {
        "kind": "docker",
        "name": "ghcr.io/analogj/scrutiny",
        "repo": "ghcr.io/analogj/scrutiny",
        "old": "v0.8.0-omnibus",
        "extract": None,
        "versioning": "regex:^v(?<major>\\d+)\\.(?<minor>\\d+)\\.(?<patch>\\d+)-omnibus$",
    }

    new, _url, metadata = pins.resolve([site])

    assert new == "v0.8.1-omnibus"
    assert metadata == {"digest": NEXT_DIGEST}
    assert seen == ["ghcr.io/analogj/scrutiny:v0.8.1-omnibus"]


def test_docker_resolution_rolls_registry_digest_without_version_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pins, "_registry_tags", lambda _image: ["v0.8.1-omnibus"])
    monkeypatch.setattr(pins, "image_digest", lambda _ref: NEXT_DIGEST)
    site = {
        "kind": "docker",
        "name": "ghcr.io/analogj/scrutiny",
        "repo": "ghcr.io/analogj/scrutiny",
        "old": "v0.8.1-omnibus",
        "versioning": "regex:^v(?<major>\\d+)\\.(?<minor>\\d+)\\.(?<patch>\\d+)-omnibus$",
    }
    new, _url, metadata = pins.resolve([site])
    assert new == "v0.8.1-omnibus"
    assert metadata == {"digest": NEXT_DIGEST}


@pytest.mark.parametrize(
    "next_link",
    [
        "https://evil.example/v2/other/tags/list?n=2",
        "https://ghcr.io/v2/other/tags/list?n=2",
        "https://ghcr.io/v2/analogj/scrutiny/manifests/latest",
    ],
)
def test_ghcr_pagination_rejects_out_of_repository_next_link_before_auth(
    monkeypatch: pytest.MonkeyPatch,
    next_link: str,
) -> None:
    class Response:
        def __init__(self, body: bytes, headers: dict[str, str] | None = None) -> None:
            self.body = body
            self.headers = headers or {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self) -> bytes:
            return self.body

    seen = []

    def urlopen(request, timeout):
        seen.append(request.full_url)
        assert timeout == 30
        if len(seen) == 1:
            return Response(b'{"token":"opaque"}')
        assert request.get_header("Authorization") == "Bearer opaque"
        return Response(
            b'{"name":"analogj/scrutiny","tags":["v0.8.1-omnibus"]}',
            {"Link": f'<{next_link}>; rel="next"'},
        )

    monkeypatch.setattr(pins.urllib.request, "urlopen", urlopen)
    with pytest.raises(ValueError, match="out-of-scope"):
        pins._registry_tags("ghcr.io/analogj/scrutiny")
    assert len(seen) == 2


def test_github_release_metadata_requires_assets_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pins,
        "gh",
        lambda _path: [{"draft": False, "prerelease": False, "tag_name": "v1.2.3"}],
    )
    with pytest.raises(ValueError, match="invalid assets list"):
        pins.github_releases("example/tool")


@pytest.mark.parametrize("metadata", [None, [], {"sha": None}, {"sha": "bad"}])
def test_git_ref_rejects_malformed_commit_metadata(
    monkeypatch: pytest.MonkeyPatch, metadata: object
) -> None:
    monkeypatch.setattr(pins, "gh", lambda _path: metadata)
    site = {
        "kind": "git-refs",
        "name": "repo/tool",
        "repo": "repo/tool",
        "old": SHA,
        "branch": "main",
        "extract": None,
    }
    with pytest.raises(ValueError, match="invalid commit"):
        pins.resolve([site])


def test_resolve_packslip_reads_verified_arch_asset_digests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pins,
        "gh",
        lambda _path: [
            {
                "draft": False,
                "prerelease": False,
                "tag_name": "v2.4.0",
                "assets": [
                    {"name": "packslip-v2.4.0-darwin-arm64", "digest": NEXT_DIGEST},
                    {"name": "packslip-v2.4.0-linux-x64", "digest": DIGEST},
                ],
            }
        ],
    )
    site = {
        "kind": "github-release-attachments",
        "name": "packslip",
        "repo": "jdx/packslip",
        "old": "v2.3.1",
        "extract": None,
    }

    new, _url, metadata = pins.resolve([site])

    assert new == "v2.4.0"
    assert metadata == {"darwin-arm64": "2" * 64, "linux-x64": "1" * 64}


def test_resolve_packslip_checks_digest_roll_at_pinned_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pins,
        "gh",
        lambda _path: [
            {
                "draft": False,
                "prerelease": False,
                "tag_name": "v2.4.0",
                "assets": [
                    {"name": "packslip-v2.4.0-darwin-arm64", "digest": NEXT_DIGEST},
                    {"name": "packslip-v2.4.0-linux-x64", "digest": DIGEST},
                ],
            }
        ],
    )
    site = {
        "kind": "github-release-attachments",
        "name": "packslip",
        "repo": "jdx/packslip",
        "old": "v2.4.0",
        "extract": None,
    }
    new, _url, metadata = pins.resolve([site])
    assert new == "v2.4.0"
    assert metadata == {"darwin-arm64": "2" * 64, "linux-x64": "1" * 64}


def test_malformed_github_release_inventory_is_an_explicit_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pins, "gh", lambda _path: {"message": "unexpected object"})
    site = {
        "kind": "github-releases",
        "name": "toy",
        "repo": "example/toy",
        "old": "1.0.0",
        "extract": None,
    }
    with pytest.raises(ValueError, match="invalid shape"):
        pins.resolve([site])


def test_action_ref_without_supported_sha_and_version_comment_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path, monkeypatch, [])
    _track(root, ".github/workflows/ci.yml", "steps:\n  - uses: actions/checkout@v4\n")
    (row,) = pins.discover(root)
    assert row["status"] == "error"
    assert row["name"] == "actions/checkout"
    assert row["owned_paths"] == [".github/workflows/ci.yml"]
    assert "unsupported GitHub Action reference" in row["reason"]


def test_resolve_git_ref_tracks_configured_branch_and_rejects_bad_sha(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_gh(path: str):
        calls.append(path)
        return {"sha": NEXT_SHA}

    monkeypatch.setattr(pins, "gh", fake_gh)
    site = {
        "kind": "git-refs",
        "name": "repo/tool",
        "repo": "repo/tool",
        "old": SHA,
        "branch": "main",
        "extract": None,
    }

    new, url, metadata = pins.resolve([site])

    assert new == NEXT_SHA
    assert url == f"https://github.com/repo/tool/compare/{SHA}...{NEXT_SHA}"
    assert metadata == {"digest": NEXT_SHA}
    assert calls == ["repos/repo/tool/commits/main"]

    monkeypatch.setattr(pins, "gh", lambda _path: {"sha": "bad"})
    with pytest.raises(ValueError, match="invalid commit"):
        pins.resolve([site])


def test_apply_rewrites_only_matching_scopes_and_preserves_other_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(
        tmp_path,
        monkeypatch,
        [
            _manager(
                r"^tasks/vm/up$",
                r'PACKSLIP_VER="(?<currentValue>v[0-9]+\.[0-9]+\.[0-9]+)"\nPACKSLIP_SHA256_MACOS_ARM64="(?<currentDigest>[a-f0-9]{64})"',
                datasourceTemplate="github-release-attachments",
                depNameTemplate="packslip",
                packageNameTemplate="jdx/packslip",
            ),
            _manager(
                r"^tasks/pc/up$",
                r'PACKSLIP_VER="(?<currentValue>v[0-9]+\.[0-9]+\.[0-9]+)"\nPACKSLIP_SHA256_LINUX_X64="(?<currentDigest>[a-f0-9]{64})"',
                datasourceTemplate="github-release-attachments",
                depNameTemplate="packslip",
                packageNameTemplate="jdx/packslip",
            ),
        ],
    )
    vm = _track(
        root,
        "tasks/vm/up",
        f'PACKSLIP_VER="v1.2.3"\nPACKSLIP_SHA256_MACOS_ARM64="{"c" * 64}"\n',
    )
    pc = _track(
        root,
        "tasks/pc/up",
        f'PACKSLIP_VER="v1.2.3"\nPACKSLIP_SHA256_LINUX_X64="{"d" * 64}"\n',
    )
    unrelated = _track(root, "tasks/other/up", 'PACKSLIP_VER="v1.2.3"\n')
    keep = _track(root, "tasks/vm/other", 'PACKSLIP_VER="v9.9.9"\n')
    row = {
        "name": "packslip",
        "old": "v1.2.3",
        "new": "v1.3.0",
        "metadata": {"darwin-arm64": "2" * 64, "linux-x64": "3" * 64},
    }

    pins.apply(root, row)

    assert (
        vm.read_text()
        == f'PACKSLIP_VER="v1.3.0"\nPACKSLIP_SHA256_MACOS_ARM64="{"2" * 64}"\n'
    )
    assert (
        pc.read_text()
        == f'PACKSLIP_VER="v1.3.0"\nPACKSLIP_SHA256_LINUX_X64="{"3" * 64}"\n'
    )
    assert unrelated.read_text() == 'PACKSLIP_VER="v1.2.3"\n'
    assert keep.read_text() == 'PACKSLIP_VER="v9.9.9"\n'
