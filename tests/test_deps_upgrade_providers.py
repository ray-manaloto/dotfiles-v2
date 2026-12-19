"""Offline coverage for the custom mise upgrade providers (plan/apply/run logic, no network)."""

from __future__ import annotations

import json

import pytest
from tasks_py_loader import load_module

prov = load_module("deps_upgrade_providers")

D1 = "1" * 64
D2 = "2" * 64


def _release(
    tag, published="2026-12-15T00:00:00Z", assets=(), draft=False, prerelease=False
):
    return {
        "tag_name": tag,
        "published_at": published,
        "draft": draft,
        "prerelease": prerelease,
        "assets": [
            {"name": name, "digest": f"sha256:{digest}"} for name, digest in assets
        ],
    }


def test_releases_filters_drafts_prereleases_and_tags_and_sorts_numerically():
    data = [
        _release("llvmorg-23.1.9"),
        _release("llvmorg-23.1.10", prerelease=True),
        _release("llvmorg-24.1.0"),
        _release("llvmorg-23.1.11", draft=True),
        _release("llvmorg-23.1.8"),
        _release("llvmorg-23.1.10-rc1"),
    ]
    found = prov.releases(
        "llvm/llvm-project", r"llvmorg-(23\.\d+\.\d+)", fetch=lambda _: data
    )
    assert [version for version, _ in found] == ["23.1.9", "23.1.8"]


def test_asset_digest_requires_a_sha256_digest():
    release = {"tag_name": "v1", "assets": [{"name": "a", "digest": None}]}
    with pytest.raises(RuntimeError, match="no sha256"):
        prov.asset_digest(release, "a")
    with pytest.raises(RuntimeError, match="no asset b"):
        prov.asset_digest(release, "b")


LLVM_TEXT = (
    "ARG LLVM_VER=23.1.7\n"
    f"ARG LLVM_SHA256_AMD64={'a' * 64}\n"
    f"ARG LLVM_SHA256_ARM64={'b' * 64}\n"
    "...\n"
    f"ARG LLVM_SRC_SHA256={'c' * 64}\n"
)


def test_llvm_plan_proposes_newest_with_release_date_and_nothing_when_current():
    rel = _release("llvmorg-23.1.8", published="2026-12-15T10:00:00Z")
    change = prov.llvm_plan(
        LLVM_TEXT, [("23.1.8", rel), ("23.1.7", _release("llvmorg-23.1.7"))]
    )
    assert change == [
        {
            "path": "docker/ubuntu/Dockerfile",
            "name": "llvm",
            "from": "23.1.7",
            "to": "23.1.8",
            "breaking": False,
            "published_at": "2026-12-15T10:00:00Z",
        }
    ]
    assert prov.llvm_plan(LLVM_TEXT, [("23.1.7", rel)]) == []


def test_llvm_apply_moves_version_and_all_three_hashes_so_replanning_is_empty():
    rel = _release(
        "llvmorg-23.1.8",
        assets=[
            ("LLVM-23.1.8-Linux-X64.tar.zst", D1),
            ("LLVM-23.1.8-Linux-ARM64.tar.zst", D2),
            ("llvm-project-23.1.8.src.tar.xz", "3" * 64),
        ],
    )
    text = prov.llvm_apply(LLVM_TEXT, "23.1.8", rel)
    assert f"ARG LLVM_SHA256_AMD64={D1}" in text
    assert f"ARG LLVM_SHA256_ARM64={D2}" in text
    assert f"ARG LLVM_SRC_SHA256={'3' * 64}" in text
    assert prov.llvm_plan(text, [("23.1.8", rel)]) == []


def test_llvm_apply_fails_when_an_asset_is_missing():
    with pytest.raises(RuntimeError, match="no asset"):
        prov.llvm_apply(LLVM_TEXT, "23.1.8", _release("llvmorg-23.1.8"))


RUNNER_TEXT = (
    f"ARG RUNNER_VERSION=2.339.1@sha256:{'a' * 64}\n"
    f"ARG MISE_VERSION=2026.12.12@sha256:{'b' * 64}\n"
    "ARG SCCACHE_VERSION=0.21.0\n"
    "ARG UV_VERSION=0.14.0\n"
)


def test_runner_plan_and_apply_carry_the_image_digest_only_for_the_runner():
    latest = {
        "RUNNER_VERSION": ("2.340.0", "2026-12-18T00:00:00Z"),
        "SCCACHE_VERSION": ("0.21.0", "2026-01-01T00:00:00Z"),
        "UV_VERSION": ("0.14.1", "2026-12-18T01:00:00Z"),
    }
    changes = prov.runner_plan(RUNNER_TEXT, latest)
    assert [(c["name"], c["from"], c["to"]) for c in changes] == [
        ("actions/runner", "2.339.1", "2.340.0"),
        ("astral-sh/uv", "0.14.0", "0.14.1"),
    ]
    text = prov.runner_apply(RUNNER_TEXT, changes, lambda image, tag: D1)
    assert f"ARG RUNNER_VERSION=2.340.0@sha256:{D1}" in text
    assert "ARG UV_VERSION=0.14.1\n" in text
    assert f"ARG MISE_VERSION=2026.12.12@sha256:{'b' * 64}" in text
    assert prov.runner_plan(text, latest) == []


def test_images_plan_and_apply_rewrite_tag_and_digest():
    texts = {
        prov.IMAGE_FILES[
            0
        ]: f"x ghcr.io/analogj/scrutiny:v0.10.0-omnibus@sha256:{'a' * 64}'\n",
        prov.IMAGE_FILES[
            1
        ]: f"    image: tecnativa/docker-socket-proxy:3.4@sha256:{'b' * 64}\n",
    }
    latest = {
        "ghcr.io/analogj/scrutiny": ("0.11.0", "2026-12-16T19:23:12Z"),
        "tecnativa/docker-socket-proxy": ("3.4", "2026-01-01T00:00:00Z"),
    }
    changes = prov.images_plan(texts, latest)
    assert [(c["name"], c["from"], c["to"]) for c in changes] == [
        ("ghcr.io/analogj/scrutiny", "0.10.0", "0.11.0")
    ]
    seen = []
    out = prov.images_apply(
        dict(texts), changes, lambda site, tag: seen.append(tag) or D2
    )
    assert seen == ["v0.11.0-omnibus"]
    assert (
        f"ghcr.io/analogj/scrutiny:v0.11.0-omnibus@sha256:{D2}'"
        in out[prov.IMAGE_FILES[0]]
    )
    assert prov.images_plan(out, latest) == []


def test_commits_plan_apply_and_refuse_two_different_pins():
    old, new = "a" * 40, "b" * 40
    url = "https://raw.githubusercontent.com/ray-manaloto/hk-config/{}/presets.pkl"
    texts = {
        "hk.pkl": url.format(old) + "\n" + url.format(old).replace("presets", "helpers")
    }
    heads = {"ray-manaloto/hk-config": (new, "2026-12-19T20:03:44Z")}
    changes = prov.commits_plan("hk-config", texts, heads)
    assert [(c["from"], c["to"], c["published_at"]) for c in changes] == [
        (old, new, "2026-12-19T20:03:44Z")
    ]
    out = prov.commits_apply(dict(texts), changes)
    assert old not in out["hk.pkl"] and out["hk.pkl"].count(new) == 2
    assert prov.commits_plan("hk-config", out, heads) == []
    with pytest.raises(RuntimeError, match="expected one pinned commit"):
        prov.commits_plan(
            "hk-config", {"hk.pkl": url.format(old) + url.format(new)}, heads
        )


def test_marketplace_pins_match_only_the_named_repo():
    path = "unix/home/.config/mise/assets/reviewer-plugins.json"
    text = json.dumps(
        {
            "a": f"repowise-dev/repowise@{'a' * 40}",
            "b": f"google-gemini/gemini-skills@{'a' * 40}",
        }
    )
    changes = [
        {
            "path": path,
            "name": "repowise-dev/repowise",
            "from": "a" * 40,
            "to": "c" * 40,
        }
    ]
    out = prov.commits_apply({path: text}, changes)[path]
    assert f"repowise-dev/repowise@{'c' * 40}" in out
    assert f"google-gemini/gemini-skills@{'a' * 40}" in out


@pytest.fixture
def bootstrap_tree(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    files = {
        "mise.toml": 'min_version = "2026.12.11"\n',
        "unix/home/.config/mise/config.toml": 'min_version = "2026.12.11"\n',
        "tasks/env/doctor": 'local mise_floor="2026.12.11"\ntest "2026.12.11" = "2026.12.11"\n',
        "tasks/vm/up": f'MISE_VER="2026.12.12"\nPACKSLIP_VER="v1.12.1"\nPACKSLIP_SHA256_MACOS_ARM64="{"a" * 64}"\n',
        "tasks/pc/up": f'MISE_VER="2026.12.12"\nPACKSLIP_VER="v1.12.1"\nPACKSLIP_SHA256_LINUX_X64="{"b" * 64}"\n',
        "docker/ubuntu/Dockerfile": f"FROM ghcr.io/jdx/mise:2026.12.12@sha256:{'c' * 64} AS mise\n",
        "docker/apt-mirror/Dockerfile": f"FROM ghcr.io/jdx/mise:2026.12.12@sha256:{'c' * 64} AS mise\n",
        "unix/home/.config/mise/assets/pc/gha-runner.Dockerfile": f"ARG MISE_VERSION=2026.12.12@sha256:{'c' * 64}\n",
        ".github/workflows/ci.yml": (
            "      - uses: jdx/mise-action@deadbeef # v5\n        with:\n          version: 2026.12.12\n"
            "          cache: false\n"
        ),
    }
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    return tmp_path


def test_bootstrap_run_moves_every_mise_and_packslip_site(bootstrap_tree):
    files = dict(prov.BOOTSTRAP_FILES, workflows=prov.workflow_files())
    prov.bootstrap_run(
        "2026.12.14",
        D1,
        D2,
        ("v1.13.0", {"darwin-arm64": "d" * 64, "linux-x64": "e" * 64}),
        files,
    )
    read = lambda p: (bootstrap_tree / p).read_text()  # noqa: E731
    assert read("mise.toml") == 'min_version = "2026.12.14"\n'
    assert '"2026.12.11"' not in read("tasks/env/doctor")
    assert 'MISE_VER="2026.12.14"' in read("tasks/vm/up")
    assert f'PACKSLIP_SHA256_MACOS_ARM64="{"d" * 64}"' in read("tasks/vm/up")
    assert f'PACKSLIP_SHA256_LINUX_X64="{"e" * 64}"' in read("tasks/pc/up")
    assert f"ghcr.io/jdx/mise:2026.12.14@sha256:{D1}" in read(
        "docker/ubuntu/Dockerfile"
    )
    assert f"ARG MISE_VERSION=2026.12.14@sha256:{D2}" in read(
        "unix/home/.config/mise/assets/pc/gha-runner.Dockerfile"
    )
    assert "version: 2026.12.14\n          cache: false" in read(
        ".github/workflows/ci.yml"
    )


def test_bootstrap_run_never_moves_a_pin_backwards(bootstrap_tree):
    files = dict(prov.BOOTSTRAP_FILES, workflows=prov.workflow_files())
    before = {
        p: (bootstrap_tree / p).read_text()
        for p in ["tasks/vm/up", "docker/ubuntu/Dockerfile", "mise.toml"]
    }
    prov.bootstrap_run(
        "2026.12.10",
        D1,
        D2,
        ("v1.12.0", {"darwin-arm64": "d" * 64, "linux-x64": "e" * 64}),
        files,
    )
    assert {p: (bootstrap_tree / p).read_text() for p in before} == before


PYPROJECT = 'dependencies = [\n  "PyYAML==6.0.5",\n  "pydantic==2.14.4",\n]\nlint = ["datamodel-code-generator[ruff]==0.114.0"]\n'


def test_pyproject_pins_keep_extras_and_plan_moves_only_forward():
    assert prov.pyproject_pins(PYPROJECT) == {
        "PyYAML": "6.0.5",
        "pydantic": "2.14.4",
        "datamodel-code-generator": "0.114.0",
    }
    latest = {
        "PyYAML": ("6.0.5", "2026-01-01T00:00:00Z"),
        "pydantic": ("2.14.3", "2026-01-01T00:00:00Z"),
        "datamodel-code-generator": ("0.115.0", "2026-12-18T00:00:00Z"),
    }
    changes = prov.pyproject_plan(PYPROJECT, latest)
    assert [(c["name"], c["to"]) for c in changes] == [
        ("datamodel-code-generator", "0.115.0")
    ]
    text = prov.pyproject_apply(PYPROJECT, changes)
    assert '"datamodel-code-generator[ruff]==0.115.0"' in text
    assert prov.pyproject_plan(text, latest) == []


def test_pypi_latest_skips_prereleases_yanked_and_empty_releases():
    data = {
        "releases": {
            "2.0.0": [{"yanked": True, "upload_time_iso_8601": "2026-12-01T00:00:00Z"}],
            "1.10.0": [
                {"yanked": False, "upload_time_iso_8601": "2026-11-01T00:00:00Z"}
            ],
            "1.9.0": [
                {"yanked": False, "upload_time_iso_8601": "2026-10-01T00:00:00Z"}
            ],
            "2.1.0rc1": [
                {"yanked": False, "upload_time_iso_8601": "2026-12-02T00:00:00Z"}
            ],
            "3.0.0": [],
        }
    }
    assert prov.pypi_latest("x", fetch=lambda _: data) == (
        "1.10.0",
        "2026-11-01T00:00:00Z",
    )


def test_lock_updates_reads_uv_dry_run_and_leaves_direct_pins_to_the_manifest():
    out = "Resolved 83 packages\nUpdate argcomplete v3.9.1 -> v3.9.3\nUpdate pydantic v2.14.4 -> v2.14.5\n"
    assert prov.lock_updates(out, {"pydantic": "2.14.4"}) == [
        ("argcomplete", "3.9.1", "3.9.3")
    ]


def test_version_key_orders_tags_with_and_without_v():
    assert (
        prov.version_key("v1.12.1")
        == prov.version_key("1.12.1")
        < prov.version_key("v1.13.0")
    )


def test_a_major_version_move_is_breaking_and_a_commit_pin_never_is():
    assert prov._change("f", "n", "2.339.1", "3.0.0", "t")["breaking"] is True
    assert prov._change("f", "n", "v0.11.0", "v0.12.0", "t")["breaking"] is False
    assert prov._change("f", "n", "a" * 40, "b" * 40, "t")["breaking"] is False
