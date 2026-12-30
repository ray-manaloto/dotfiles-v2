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
    url = "hk:/git/github.com/ray-manaloto/hk-config@{}/presets.pkl"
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


def test_marketplace_coverage_finds_unmanaged_and_retired_pins(tmp_path, monkeypatch):
    site = prov.MARKETPLACES
    path = tmp_path / site
    path.parent.mkdir(parents=True)
    sites = [(site, "org/pinned", "main")]
    monkeypatch.setitem(prov.COMMIT_SITES, "codex-marketplaces", sites)
    sources = {"first": f"org/pinned@{'a' * 40}", "second": "org/floating"}
    data = {
        "codex": {"marketplaces": sources},
        "claude": {"marketplaces": {"other": "org/other@tag"}},
    }
    path.write_text(json.dumps(data))
    assert prov.marketplace_pin_errors(tmp_path) == []
    sources["second"] += "@" + "b" * 40
    path.write_text(json.dumps(data))
    assert prov.marketplace_pin_errors(tmp_path) == [
        "second: no updater for pinned Codex marketplace"
    ]
    sites.append((site, "org/floating", "master"))
    assert prov.marketplace_pin_errors(tmp_path) == []
    del sources["first"]
    path.write_text(json.dumps(data))
    assert prov.marketplace_pin_errors(tmp_path) == [
        "org/pinned: no Codex marketplace pin for updater"
    ]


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
        "docker/ubuntu/Dockerfile": f"FROM ghcr.io/jdx/mise:2026.12.12@sha256:{'c' * 64} AS mise\n",
        "docker/apt-mirror/Dockerfile": f"FROM ghcr.io/jdx/mise:2026.12.12@sha256:{'c' * 64} AS mise\n",
        "unix/home/.config/mise/assets/pc/gha-runner.Dockerfile": f"ARG MISE_VERSION=2026.12.12@sha256:{'c' * 64}\n",
        ".github/workflows/ci.yml": (
            "      - uses: jdx/mise-action@deadbeef # v5\n        with:\n          version: 2026.12.12\n"
            "          min_version: 2026.12.11\n          cache: false\n"
        ),
    }
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    return tmp_path


def test_bootstrap_run_moves_every_binary_pin_and_no_floor(bootstrap_tree):
    files = dict(prov.BOOTSTRAP_FILES, workflows=prov.workflow_files())
    prov.bootstrap_run(
        "2026.12.14",
        D1,
        D2,
        files,
    )
    read = lambda p: (bootstrap_tree / p).read_text()  # noqa: E731
    # Floors never move: the running mise would refuse its own reloaded config.
    assert read("mise.toml") == 'min_version = "2026.12.11"\n'
    assert read("unix/home/.config/mise/config.toml") == 'min_version = "2026.12.11"\n'
    assert "2026.12.14" not in read("tasks/env/doctor")
    assert f"ghcr.io/jdx/mise:2026.12.14@sha256:{D1}" in read(
        "docker/ubuntu/Dockerfile"
    )
    assert f"ARG MISE_VERSION=2026.12.14@sha256:{D2}" in read(
        "unix/home/.config/mise/assets/pc/gha-runner.Dockerfile"
    )
    assert (
        "version: 2026.12.14\n          min_version: 2026.12.11\n          cache: false"
        in read(".github/workflows/ci.yml")
    )


def test_bootstrap_run_never_moves_a_pin_backwards(bootstrap_tree):
    files = dict(prov.BOOTSTRAP_FILES, workflows=prov.workflow_files())
    before = {
        p: (bootstrap_tree / p).read_text()
        for p in ["docker/ubuntu/Dockerfile", "mise.toml"]
    }
    prov.bootstrap_run(
        "2026.12.10",
        D1,
        D2,
        files,
    )
    assert {p: (bootstrap_tree / p).read_text() for p in before} == before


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


def test_herdr_mods_pin_moves_and_reads_with_its_own_token(monkeypatch):
    old, new = "a" * 40, "b" * 40
    path = "unix/home/.config/mise/config.macos.toml"
    texts = {path: f'HERDR_MODS_PIN = "ray-manaloto/herdr-mods@{old}"\n'}
    heads = {"ray-manaloto/herdr-mods": (new, "2026-12-19T00:00:00Z")}
    (change,) = prov.commits_plan("herdr-mods", texts, heads)
    assert (change["path"], change["from"], change["to"]) == (path, old, new)
    out = prov.commits_apply(texts, [change])
    assert out[path] == f'HERDR_MODS_PIN = "ray-manaloto/herdr-mods@{new}"\n'
    seen = {}
    monkeypatch.setattr(
        prov,
        "github",
        lambda path, token_var="DEPS_UPGRADE_READ_TOKEN": (
            seen.setdefault("call", (path, token_var))
            and {"sha": new, "commit": {"committer": {"date": "d"}}}
        ),
    )
    assert prov.branch_head("ray-manaloto/herdr-mods", "main") == (new, "d")
    assert seen["call"] == (
        "repos/ray-manaloto/herdr-mods/commits/main",
        "DEPS_UPGRADE_HERDR_MODS_TOKEN",
    )


def test_apm_catalog_moves_each_file_that_names_the_catalog():
    latest = ("1.2.0", "2026-12-27T00:00:00Z")
    texts = {
        prov.APM_CATALOG_FILE: "    - ray-manaloto/skills/catalog#v1.1.0\n",
        prov.APM_LIVE_FILE: "    - jdx/mise/packaging/claude-code/mise#abc # v1.0.0\n",
    }
    plan = prov.apm_catalog_plan(texts, latest)
    assert [c["path"] for c in plan] == [prov.APM_CATALOG_FILE]
    texts[prov.APM_LIVE_FILE] = "    - ray-manaloto/skills/catalog-live#v1.1.0\n"
    plan = prov.apm_catalog_plan(texts, latest)
    assert [c["path"] for c in plan] == [prov.APM_CATALOG_FILE, prov.APM_LIVE_FILE]
    other = {"name": "somebody/else", "path": prov.APM_LIVE_FILE, "to": "9.9.9"}
    done = prov.apm_catalog_apply(dict(texts), [*plan, other])
    assert done == {
        prov.APM_CATALOG_FILE: "    - ray-manaloto/skills/catalog#v1.2.0\n",
        prov.APM_LIVE_FILE: "    - ray-manaloto/skills/catalog-live#v1.2.0\n",
    }
    assert prov.apm_catalog_plan(done, latest) == []
    with pytest.raises(RuntimeError, match="expected one pinned tag"):
        prov.apm_catalog_plan({prov.APM_CATALOG_FILE: "dependencies: {}\n"}, latest)


@pytest.mark.parametrize(
    "pin", ["#main", "#v1.2", "", "#main #was ray-manaloto/skills/catalog-live#v1.1.0"]
)
def test_apm_catalog_refuses_a_live_pin_it_cannot_read(pin):
    texts = {prov.APM_LIVE_FILE: f"    - ray-manaloto/skills/catalog-live{pin}\n"}
    with pytest.raises(RuntimeError, match="expected one pinned tag"):
        prov.apm_catalog_plan(texts, ("1.2.0", "2026-12-27T00:00:00Z"))


def test_macos_images_plan_and_apply_cover_tart_tag_digest_and_runner_label():
    old_d, new_d = "a" * 64, "b" * 64
    texts = {
        prov.MACOS_VM_FILE: (
            f'DISK_GB=192\nBASE_IMAGE="ghcr.io/cirruslabs/macos-golden-gate-xcode@sha256:{old_d}" # tag: 27.3\n'
        ),
        prov.MACOS_RUNNER_FILE: (
            "          - runner: xcode-27\n            platform: macos-arm64\n"
            "          - runner: ubuntu-24.04\n            platform: linux-x64\n"
        ),
    }
    assert (
        prov.macos_images_plan(
            texts,
            ("27.3", old_d, "2026-12-27T00:00:00Z"),
            ("xcode-27", "2026-12-27T00:00:00Z"),
        )
        == []
    )
    # Same-tag monthly digest refresh + xcode-27 -> macos-27 (non-breaking within macOS 27).
    changes = prov.macos_images_plan(
        texts,
        ("27.3", new_d, "2027-01-15T00:00:00Z"),
        ("macos-27", "2027-01-15T00:00:00Z"),
    )
    assert [(c["path"], c["from"], c["to"], c["breaking"]) for c in changes] == [
        (prov.MACOS_VM_FILE, f"27.3@{old_d[:12]}", f"27.3@{new_d[:12]}", False),
        (prov.MACOS_RUNNER_FILE, "xcode-27", "macos-27", False),
    ]
    out = prov.macos_images_apply(dict(texts), changes, lambda _repo, _tag: new_d)
    assert f'@sha256:{new_d}" # tag: 27.3' in out[prov.MACOS_VM_FILE]
    assert (
        "- runner: macos-27\n            platform: macos-arm64"
        in out[prov.MACOS_RUNNER_FILE]
    )
    assert (
        "- runner: ubuntu-24.04\n            platform: linux-x64"
        in out[prov.MACOS_RUNNER_FILE]
    )
    assert (
        prov.macos_images_plan(
            out,
            ("27.3", new_d, "2027-01-15T00:00:00Z"),
            ("macos-27", "2027-01-15T00:00:00Z"),
        )
        == []
    )
    # Point release on the same macOS 27 codename (non-breaking) + major runner bump (breaking).
    next_up = prov.macos_images_plan(
        out, ("27.4", D1, "2027-03-01T00:00:00Z"), ("xcode-28", "2027-10-01T00:00:00Z")
    )
    assert [(c["to"], c["breaking"]) for c in next_up] == [
        (f"27.4@{D1[:12]}", False),
        ("xcode-28", True),
    ]
    out2 = prov.macos_images_apply(dict(out), next_up, lambda _repo, _tag: D1)
    assert f'@sha256:{D1}" # tag: 27.4' in out2[prov.MACOS_VM_FILE]
    assert (
        "- runner: xcode-28\n            platform: macos-arm64"
        in out2[prov.MACOS_RUNNER_FILE]
    )


def test_macos_images_plan_ignores_older_and_fails_on_missing_pin():
    old_d = "a" * 64
    texts = {
        prov.MACOS_VM_FILE: f'BASE_IMAGE="ghcr.io/cirruslabs/macos-golden-gate-xcode@sha256:{old_d}" # tag: 27.3\n',
        prov.MACOS_RUNNER_FILE: "          - runner: xcode-27\n            platform: macos-arm64\n",
    }
    assert (
        prov.macos_images_plan(
            texts,
            ("27.2", D2, "2026-11-01T00:00:00Z"),
            ("macos-26", "2026-11-01T00:00:00Z"),
        )
        == []
    )
    with pytest.raises(RuntimeError, match="Tart BASE_IMAGE pin not found"):
        prov.macos_images_plan(
            {
                prov.MACOS_VM_FILE: "BASE_IMAGE=other\n",
                prov.MACOS_RUNNER_FILE: texts[prov.MACOS_RUNNER_FILE],
            },
            ("27.3", old_d, "t"),
            ("xcode-27", "t"),
        )
    with pytest.raises(RuntimeError, match="macos-arm64 runner not found"):
        prov.macos_images_plan(
            {
                prov.MACOS_VM_FILE: texts[prov.MACOS_VM_FILE],
                prov.MACOS_RUNNER_FILE: "runner: ubuntu-24.04\n",
            },
            ("27.3", old_d, "t"),
            ("xcode-27", "t"),
        )
