"""Offline coverage for Renovate and upstream pin resolution."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from tasks_py_loader import TASKS_PY_DIR, load_module

sys.path.insert(0, str(TASKS_PY_DIR))
pins = load_module("deps_bulk_pins")


SHA = "a" * 40
NEXT_SHA = "b" * 40
DIGEST = "sha256:" + "1" * 64
NEXT_DIGEST = "sha256:" + "2" * 64
REPO = Path(__file__).resolve().parents[1]


def test_image_digest_uses_managed_child_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(stdout=f"Digest: {DIGEST}\n")

    monkeypatch.setattr(pins.cancellation, "run", run)

    assert pins.image_digest("ghcr.io/example/tool:1.0") == DIGEST
    assert calls[0][0] == [
        "docker",
        "buildx",
        "imagetools",
        "inspect",
        "ghcr.io/example/tool:1.0",
    ]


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
    assert row["pin_sites"] == [
        {
            "path": ".github/workflows/ci.yml",
            "datasource": "github-actions",
            "old_pin": f"- uses: actions/checkout@{SHA} # v4.2.2",
            "target_pin": f"- uses: actions/checkout@{NEXT_SHA} # v4.2.2",
        }
    ]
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


def _repo_with_real_mise_pin_sites(tmp_path, monkeypatch):
    source_sites = list(pins.sites(REPO))
    release_sites = [
        site
        for site in source_sites
        if site["name"] == "mise"
        and site["kind"] == "github-releases"
        and site["location"] == ".github/workflows/health.yml"
    ]
    docker_sites = [
        site
        for site in source_sites
        if site["name"] == "mise"
        and site["kind"] == "docker"
        and site["location"] == "docker/ubuntu/Dockerfile"
    ]
    common_versions = {site["old"] for site in release_sites} & {
        site["old"] for site in docker_sites
    }
    assert common_versions
    old_version = sorted(common_versions, key=pins.version_key)[-1]
    selected = [
        site for site in [*release_sites, *docker_sites] if site["old"] == old_version
    ]
    assert {site["kind"] for site in selected} == {"github-releases", "docker"}
    config = pins.policy.read_config(REPO)
    root = _repo(tmp_path, monkeypatch, config["customManagers"])
    monkeypatch.setattr(pins.policy, "read_config", lambda _root: config)
    for site in selected:
        _track(root, site["location"], site["match"].group(0) + "\n")
    return root, selected, old_version


@pytest.mark.parametrize(
    "digest_only",
    [False, True],
)
@pytest.mark.parametrize("reverse_sites", [False, True])
def test_real_mise_pin_group_resolves_release_and_registry_independently(
    tmp_path,
    monkeypatch,
    digest_only,
    reverse_sites,
):
    root, selected, old_version = _repo_with_real_mise_pin_sites(tmp_path, monkeypatch)
    version_parts = [int(part) for part in old_version.split(".")]
    version_parts[-1] += 1
    bumped_version = ".".join(map(str, version_parts))
    release_version = old_version if digest_only else bumped_version
    registry_tags = [old_version] if digest_only else [old_version, bumped_version]
    original_sites = pins.sites
    if reverse_sites:
        monkeypatch.setattr(
            pins,
            "sites",
            lambda repo: list(reversed(list(original_sites(repo)))),
        )
    new_digest = "sha256:" + "c" * 64
    resolved_images = []
    registry_images = []

    monkeypatch.setattr(
        pins,
        "gh",
        lambda path: (
            [
                {
                    "draft": False,
                    "prerelease": False,
                    "tag_name": f"v{release_version}",
                    "assets": [],
                }
            ]
            if path.startswith("repos/jdx/mise/releases?")
            # The workflow site carries the `uses: jdx/mise-action@` line too; no newer action here.
            else []
            if path.startswith("repos/jdx/mise-action/releases?")
            else pytest.fail(f"unexpected GitHub request: {path}")
        ),
    )
    monkeypatch.setattr(
        pins,
        "_registry_tags",
        lambda image: registry_images.append(image) or registry_tags,
    )
    monkeypatch.setattr(
        pins,
        "image_digest",
        lambda image: resolved_images.append(image) or new_digest,
    )

    (row,) = [r for r in pins.discover(root) if r["name"] == "mise"]

    assert row["name"] == "mise"
    assert row["owned_paths"] == [
        ".github/workflows/health.yml",
        "docker/ubuntu/Dockerfile",
    ]
    assert row["new_pin"] == release_version
    assert registry_images == ["ghcr.io/jdx/mise"]
    assert resolved_images == [f"ghcr.io/jdx/mise:{release_version}"]
    if digest_only:
        original_docker = next(site for site in selected if site["kind"] == "docker")
        assert row["update_type"] == "digest"
        assert row["old"] == original_docker["match"].group("currentDigest")
        assert row["new"] == new_digest
    else:
        assert row["new"] == release_version

    pins.apply(root, row)

    dockerfile = (root / "docker/ubuntu/Dockerfile").read_text()
    assert f"ghcr.io/jdx/mise:{release_version}@{new_digest}" in dockerfile
    workflow = (root / ".github/workflows/health.yml").read_text()
    assert f"version: {release_version}" in workflow


def test_pin_discovery_ignores_ambient_git_repository_and_index_overrides(
    tmp_path, monkeypatch
):
    root = _repo(tmp_path, monkeypatch, [])
    _track(root, ".github/workflows/ci.yml", "steps:\n  - uses: actions/checkout@v4\n")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "not-a-repository"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "another-tree"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "empty-index"))
    monkeypatch.setenv("GIT_COMMON_DIR", str(tmp_path / "common-directory"))

    (row,) = pins.discover(root)

    assert row["name"] == "actions/checkout"
    assert row["status"] == "error"
    assert "unsupported GitHub Action reference" in row["reason"]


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


def test_docker_resolution_refuses_downgrade_when_pinned_tag_is_excluded_by_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = "v0.9.0-legacy"
    monkeypatch.setattr(pins, "_registry_tags", lambda _image: [old, "v0.8.1-stable"])
    monkeypatch.setattr(
        pins,
        "image_digest",
        lambda _image: pytest.fail("must not resolve an older image"),
    )
    site = {
        "kind": "docker",
        "name": "ghcr.io/example/tool",
        "repo": "ghcr.io/example/tool",
        "old": old,
        "versioning": "regex:^v(?<major>\\d+)\\.(?<minor>\\d+)\\.(?<patch>\\d+)-stable$",
    }

    with pytest.raises(ValueError, match="pinned container tag does not match"):
        pins.resolve([site])


def test_ghcr_registry_failure_keeps_other_pin_rows_and_sanitizes_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(
        r"^docker/[^/]+$",
        r"(?<depName>ghcr.io/example/(?:failing|working)):(?<currentValue>\d+\.\d+\.\d+)",
        datasourceTemplate="docker",
        versioningTemplate=r"regex:^(?<major>\d+)\.(?<minor>\d+)\.(?<patch>\d+)$",
    )
    root = _repo(tmp_path, monkeypatch, [manager])
    _track(root, "docker/failing", "ghcr.io/example/failing:1.0.0\n")
    _track(root, "docker/working", "ghcr.io/example/working:1.0.0\n")

    original_registry_tags = pins._registry_tags

    def fail_token_request(_request, *, timeout: int):
        assert timeout == 30
        raise OSError("sensitive transport detail")

    monkeypatch.setattr(pins.urllib.request, "urlopen", fail_token_request)

    def registry_tags(image: str) -> list[str]:
        if image.endswith("/failing"):
            return original_registry_tags(image)
        return ["1.0.0", "1.1.0"]

    monkeypatch.setattr(pins, "_registry_tags", registry_tags)
    monkeypatch.setattr(pins, "image_digest", lambda _image: NEXT_DIGEST)

    rows = pins.discover(root)

    failed = next(row for row in rows if row["name"] == "ghcr.io/example/failing")
    resolved = next(row for row in rows if row["name"] == "ghcr.io/example/working")
    assert failed["status"] == "error"
    assert failed["error_code"] == "ERR_IO_FAILURE"
    assert failed["reason"] == "GHCR tag lookup failed"
    assert "sensitive transport detail" not in failed["reason"]
    assert resolved["new_pin"] == "1.1.0"
    assert resolved["pin_sites"][0]["path"] == "docker/working"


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

    class Opener:
        def open(self, request, timeout):
            return urlopen(request, timeout)

    monkeypatch.setattr(pins.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(
        pins.urllib.request,
        "build_opener",
        lambda *_handlers: Opener(),
    )
    with pytest.raises(ValueError, match="out-of-scope"):
        pins._registry_tags("ghcr.io/analogj/scrutiny")
    assert len(seen) == 2


@pytest.mark.parametrize(
    "redirect_url",
    [
        "https://evil.example/v2/analogj/scrutiny/tags/list?n=1000",
        "https://ghcr.io/v2/other/tags/list?n=1000",
        "http://ghcr.io/v2/analogj/scrutiny/tags/list?n=1000",
        "https://ghcr.io/v2/analogj/scrutiny/manifests/latest",
    ],
)
def test_ghcr_authenticated_redirect_rejects_out_of_scope_before_following(
    redirect_url: str,
) -> None:
    request = pins.urllib.request.Request(
        "https://ghcr.io/v2/analogj/scrutiny/tags/list?n=1000",
        headers={"Authorization": "Bearer opaque"},
    )
    handler = pins._GHCRRedirectHandler("/v2/analogj/scrutiny/tags/list")

    with pytest.raises(ValueError, match="out-of-scope"):
        handler.redirect_request(request, None, 302, "Found", {}, redirect_url)


def test_ghcr_authenticated_redirect_allows_same_scoped_endpoint() -> None:
    request = pins.urllib.request.Request(
        "https://ghcr.io/v2/analogj/scrutiny/tags/list?n=1000",
        headers={"Authorization": "Bearer opaque"},
    )
    handler = pins._GHCRRedirectHandler("/v2/analogj/scrutiny/tags/list")

    redirected = handler.redirect_request(
        request,
        None,
        302,
        "Found",
        {},
        "https://ghcr.io/v2/analogj/scrutiny/tags/list?n=500",
    )

    assert redirected is not None
    assert redirected.full_url.endswith("n=500")
    assert redirected.get_header("Authorization") == "Bearer opaque"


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


@pytest.mark.parametrize(
    ("failure", "expected_code", "expected_message"),
    [
        (
            ValueError("GitHub releases response has an invalid shape"),
            "ERR_PRECONDITION_FAILED",
            "invalid shape",
        ),
        (
            subprocess.CalledProcessError(1, ["gh", "api"]),
            "ERR_SUBPROCESS_FAILED",
            "upstream lookup failed",
        ),
    ],
)
def test_pin_discovery_preserves_source_error_category_in_public_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    expected_code: str,
    expected_message: str,
) -> None:
    root = _repo(
        tmp_path,
        monkeypatch,
        [
            _manager(
                r"^\.github/workflows/ci\.yml$",
                r"uses:\s+(?<depName>actions/checkout)@(?<currentDigest>[0-9a-f]{40})",
                datasourceTemplate="github-actions",
            )
        ],
    )
    _track(
        root,
        ".github/workflows/ci.yml",
        f"uses: actions/checkout@{SHA} # v4.2.2\n",
    )

    def fail(_group):
        raise failure

    monkeypatch.setattr(pins, "resolve", fail)
    rows = pins.discover(root)
    row = next(item for item in rows if item.get("error_code") == expected_code)
    output = tmp_path / "summary.json"
    summary = pins.policy.write_summary(output, rows, "20261202T120000.000000001-0600")

    assert row["error_code"] == expected_code
    error = next(item for item in summary["errors"] if item["code"] == expected_code)
    assert expected_message in error["message"]


@pytest.mark.parametrize(
    ("ref", "old"),
    [
        ("docker://alpine:3.19", "3.19"),
        ("docker://alpine@sha256:" + "a" * 64, "sha256:" + "a" * 64),
        ('"docker://alpine:3.19"', "3.19"),
        ("'docker://alpine:3.19'", "3.19"),
        ('"docker://alpine@sha256:' + "a" * 64 + '"', "sha256:" + "a" * 64),
        ("'docker://alpine@sha256:" + "a" * 64 + "'", "sha256:" + "a" * 64),
    ],
)
def test_docker_based_github_actions_are_reported_as_unsupported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ref: str,
    old: str,
) -> None:
    root = _repo(tmp_path, monkeypatch, [])
    _track(root, ".github/workflows/ci.yml", f"uses: {ref}\n")

    (row,) = pins.discover(root)

    assert row["name"] == "docker://alpine"
    assert row["old"] == old
    assert row["status"] == "error"
    assert row["error_code"] == "ERR_PRECONDITION_FAILED"
    assert "Docker-based GitHub Action" in row["reason"]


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


def test_replacements_skip_optional_group_that_did_not_match() -> None:
    match = pins.pattern(
        r"ARG TOOL=(?<currentValue>\d+\.\d+\.\d+)(?:@(?<currentDigest>sha256:[a-f0-9]{64}))?"
    ).search("ARG TOOL=1.2.3")
    assert match is not None
    site = {
        "match": match,
        "name": "tool",
        "repo": "ghcr.io/example/tool",
        "location": "Dockerfile",
        "kind": "docker",
    }
    # A non-participating optional group has span (-1, -1): no phantom digest edit, and no
    # splice at the end of the file when the row is applied. The digest metadata is present,
    # so only the span guard can keep the digest edit out.
    assert list(pins.replacements(site, "1.2.4", {"digest": DIGEST})) == [
        (*match.span("currentValue"), "1.2.4")
    ]
