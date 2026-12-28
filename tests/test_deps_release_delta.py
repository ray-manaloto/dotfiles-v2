"""Tests for the zero-LLM `deps:release-delta` collector (no network)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from deps_release_delta import collector
from deps_release_delta.collector import (
    ASSET,
    breaking_lines,
    breaking_tokens,
    collect_release_delta,
    is_newer,
    load_tools,
    mark_reviewed,
    pr_links,
)
from dotfiles_py.generated.deps_release_delta_schema import (
    HitSource,
    ReleaseDeltaResponse,
    ReleaseDeltaReturnCode,
    ReleaseDeltaStatus,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "release_delta"


def _mise_body() -> str:
    return json.loads((FIXTURES / "mise.json").read_text(encoding="utf-8"))[0]["body"]


def _fake_grep(keyword: str, _paths: object, _ignore_case: bool) -> list[str]:
    return {"shorthands_file": ["mise.toml"], "env._": ["a.toml", "b.toml"]}.get(
        keyword, []
    )


def _repo(tmp_path: Path, last_reviewed: str = "2026.11.16") -> Path:
    asset = tmp_path / ASSET
    asset.parent.mkdir(parents=True)
    asset.write_text(
        json.dumps(
            {
                "$schema": "x",
                "tools": [
                    {
                        "id": "mise",
                        "repo": "jdx/mise",
                        "last_reviewed": last_reviewed,
                        "pin": {"file": "pin.txt", "pattern": r"^mise=(\S+)$"},
                        "keywords": ["bootstrap"],
                        "grep_paths": ["."],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "pin.txt").write_text("mise=2026.11.16\n", encoding="utf-8")
    return tmp_path


def test_version_compare_pads_and_rejects_non_versions() -> None:
    assert is_newer("2026.12.0", "2026.11.16")
    assert not is_newer("2026.11.16", "2026.11.16")
    assert is_newer("1.2.1", "1.2")
    assert not is_newer("latest", "1.0")


def test_breaking_section_yields_mise_removals() -> None:
    lines = breaking_lines(_mise_body())
    joined = "\n".join(lines)
    assert "env.mise.*" in joined
    assert "shorthands_file" in joined
    assert "`values`" in joined
    tokens = breaking_tokens(lines)
    assert {"env.mise", "shorthands_file", "MISE_SHORTHANDS_FILE"} <= set(tokens)
    assert "values" in tokens


def test_breaking_lines_ignores_unrelated_sections_and_fences() -> None:
    body = "## Added\n- new thing\n```\nbreaking in fence\n```\n## Fixed\n- ok\n"
    assert breaking_lines(body) == []
    assert breaking_lines("- Removed `old_key` setting\n") == [
        "- Removed `old_key` setting"
    ]


def test_pr_links_dedupe_and_qualify_bare_refs() -> None:
    body = "see https://github.com/jdx/mise/pull/12 and [#12] [#34] x/#5"
    assert pr_links(body, "jdx/mise") == [
        "https://github.com/jdx/mise/pull/12",
        "https://github.com/jdx/mise/pull/34",
    ]


def test_collect_reports_only_stable_releases_newer_than_baseline(
    tmp_path: Path,
) -> None:
    resp = collect_release_delta(_repo(tmp_path), fixture_dir=FIXTURES, grep=_fake_grep)
    assert resp.rc == 0
    assert resp.offline is True
    assert resp.returns[0].code is ReleaseDeltaReturnCode.RET_DELTA
    (item,) = resp.items
    assert item.status is ReleaseDeltaStatus.DELTA
    assert [r.tag for r in item.releases] == ["v2026.12.0"]  # no rc, no draft
    assert item.latest == "2026.12.0"
    assert item.pinned == "2026.11.16"
    assert item.needs_bump is True
    entry = item.releases[0]
    assert entry.version == "2026.12.0"
    assert entry.pr_links
    hits = {h.keyword: h for h in entry.keyword_hits}
    assert hits["shorthands_file"].source is HitSource.BREAKING_TOKEN
    assert hits["shorthands_file"].repo_files == ["mise.toml"]
    assert hits["env._"].repo_file_count == 2
    assert hits["bootstrap"].source is HitSource.KEYWORD


def test_collect_current_when_baseline_is_latest(tmp_path: Path) -> None:
    resp = collect_release_delta(
        _repo(tmp_path),
        from_version="2026.12.0",
        fixture_dir=FIXTURES,
        grep=_fake_grep,
    )
    assert resp.returns[0].code is ReleaseDeltaReturnCode.RET_OK
    assert resp.items[0].status is ReleaseDeltaStatus.CURRENT
    assert resp.items[0].releases == []


def test_include_prerelease_adds_the_rc(tmp_path: Path) -> None:
    resp = collect_release_delta(
        _repo(tmp_path),
        fixture_dir=FIXTURES,
        include_prerelease=True,
        grep=_fake_grep,
    )
    assert [r.tag for r in resp.items[0].releases] == [
        "v2026.12.0",
        "v2026.12.1-rc.1",
    ]


def test_missing_fixture_marks_item_error_and_rc_2(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    resp = collect_release_delta(_repo(tmp_path), fixture_dir=empty, grep=_fake_grep)
    assert resp.rc == 2
    assert resp.items[0].status is ReleaseDeltaStatus.ERROR
    assert resp.errors[0].code.value == "ERR_UPSTREAM_FETCH"


def test_unknown_tool_id_is_invalid_input(tmp_path: Path) -> None:
    resp = collect_release_delta(
        _repo(tmp_path), tool_ids=["nope"], fixture_dir=FIXTURES, grep=_fake_grep
    )
    assert resp.rc == 2
    assert resp.errors[0].code.value == "ERR_INVALID_INPUT"


def test_broken_asset_is_asset_parse_error(tmp_path: Path) -> None:
    (tmp_path / ASSET).parent.mkdir(parents=True)
    (tmp_path / ASSET).write_text("{", encoding="utf-8")
    resp = collect_release_delta(tmp_path, fixture_dir=FIXTURES, grep=_fake_grep)
    assert resp.rc == 2
    assert resp.errors[0].code.value == "ERR_ASSET_PARSE"


def test_stale_pin_pattern_is_an_item_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "pin.txt").write_text("renamed\n", encoding="utf-8")
    resp = collect_release_delta(repo, fixture_dir=FIXTURES, grep=_fake_grep)
    assert resp.items[0].status is ReleaseDeltaStatus.ERROR
    assert "no longer matches" in (resp.items[0].error or "")


def test_mark_reviewed_rewrites_only_last_reviewed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    mark_reviewed(repo, {"mise": "2026.12.0"})
    data = json.loads((repo / ASSET).read_text(encoding="utf-8"))
    assert data["tools"][0]["last_reviewed"] == "2026.12.0"
    assert data["tools"][0]["keywords"] == ["bootstrap"]


def test_shipped_asset_validates_and_pins_resolve() -> None:
    tools = load_tools(REPO_ROOT).tools
    assert {t.id for t in tools} >= {"mise", "hk", "claude-code", "codex"}
    for tool in tools:
        if tool.pin is not None:
            assert collector.pinned_version(REPO_ROOT, tool), tool.id


def test_mark_reviewed_preserves_formatting(tmp_path: Path) -> None:
    repo = tmp_path
    (repo / ASSET).parent.mkdir(parents=True)
    src = (REPO_ROOT / ASSET).read_text(encoding="utf-8")
    (repo / ASSET).write_text(src, encoding="utf-8")
    mark_reviewed(repo, {"hk": "9.9.9"})
    out = (repo / ASSET).read_text(encoding="utf-8")
    assert out.count("9.9.9") == 1
    assert out.replace("9.9.9", "2.14.0") == src


def test_unparsable_baseline_is_an_error_not_current(tmp_path: Path) -> None:
    resp = collect_release_delta(
        _repo(tmp_path), from_version="oops", fixture_dir=FIXTURES, grep=_fake_grep
    )
    assert resp.rc == 2
    assert resp.items[0].status is ReleaseDeltaStatus.ERROR


def test_non_list_payload_is_an_item_error(tmp_path: Path) -> None:
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "mise.json").write_text('{"message": "rate limited"}', encoding="utf-8")
    resp = collect_release_delta(_repo(tmp_path), fixture_dir=bad, grep=_fake_grep)
    assert resp.items[0].status is ReleaseDeltaStatus.ERROR


def test_backport_on_page_one_does_not_hide_newer_pages(tmp_path: Path) -> None:
    def rel(tag: str) -> dict[str, object]:
        return {"tag_name": tag, "body": "", "draft": False, "prerelease": False}

    pages = [
        [rel("v2026.11.30")] + [rel(f"v2026.11.{i}") for i in range(31, 80)],
        [rel("v2026.12.0")],
    ]
    pages[0] = pages[0][: collector.PER_PAGE]

    def fetch(_repo: str, page: int) -> list[dict[str, object]]:
        return pages[page - 1] if page <= len(pages) else []

    resp = collect_release_delta(_repo(tmp_path), fetch=fetch, grep=_fake_grep)
    assert "v2026.12.0" in [r.tag for r in resp.items[0].releases]


def test_negated_breaking_phrases_are_ignored() -> None:
    assert breaking_lines("No breaking changes here\nnon-breaking tweak\n") == []


def test_negated_heading_does_not_open_a_breaking_section() -> None:
    body = "## No breaking changes\n- fixed foo\n- added `bar_baz`\n## Other\n- x\n"
    assert breaking_lines(body) == []
    assert breaking_lines("a no-breaking fix\nnon breaking thing\n") == []


def test_mark_reviewed_cli_guards(tmp_path: Path) -> None:
    from deps_release_delta.cli import main

    repo = _repo(tmp_path)
    fx = str(FIXTURES)
    assert main(["--repo", str(repo), "--mark-reviewed", "--fixture-dir", fx]) == 2
    assert main(["--repo", str(repo), "--mark-reviewed", "--include-prerelease"]) == 2
    assert main(["--repo", str(repo), "--through", "1.0.0"]) == 2


def test_through_marks_only_the_named_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deps_release_delta import cli

    repo = _repo(tmp_path)
    real = cli.collect_release_delta

    def fixture_collect(
        root: Path,
        *,
        tool_ids: list[str] | None = None,
        from_version: str | None = None,
        fixture_dir: Path | None = None,
        include_prerelease: bool = False,
    ) -> ReleaseDeltaResponse:
        return real(
            root,
            tool_ids=tool_ids,
            from_version=from_version,
            fixture_dir=FIXTURES,
            include_prerelease=include_prerelease,
            grep=_fake_grep,
        )

    monkeypatch.setattr(cli, "collect_release_delta", fixture_collect)
    asset = repo / "unix/home/.config/mise/assets/release-review-tools.json"
    before = asset.read_text(encoding="utf-8")
    base = ["--repo", str(repo), "--tool", "mise", "--mark-reviewed"]
    assert cli.main([*base, "--through", "9.9.9"]) == 2
    assert asset.read_text(encoding="utf-8") == before
    assert cli.main([*base, "--through", "2026.12.0"]) == 0
    assert '"last_reviewed": "2026.12.0"' in asset.read_text(encoding="utf-8")


def test_through_refuses_a_truncated_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from deps_release_delta import cli

    repo = _repo(tmp_path)
    real = cli.collect_release_delta

    def truncated_collect(root: Path, **kw: object) -> ReleaseDeltaResponse:
        resp = real(
            root,
            tool_ids=["mise"],
            fixture_dir=FIXTURES,
            grep=_fake_grep,
        )
        items = [i.model_copy(update={"truncated": True}) for i in resp.items]
        return resp.model_copy(update={"items": items})

    monkeypatch.setattr(cli, "collect_release_delta", truncated_collect)
    asset = repo / "unix/home/.config/mise/assets/release-review-tools.json"
    before = asset.read_text(encoding="utf-8")
    base = ["--repo", str(repo), "--tool", "mise", "--mark-reviewed"]
    assert cli.main([*base, "--through", "2026.12.0"]) == 2
    assert (
        "mise truncated; refusing --through, nothing marked" in capsys.readouterr().err
    )
    assert asset.read_text(encoding="utf-8") == before


def test_mark_reviewed_skips_truncated_tool_without_through(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from deps_release_delta import cli

    repo = _repo(tmp_path)
    real = cli.collect_release_delta

    def truncated_collect(root: Path, **kw: object) -> ReleaseDeltaResponse:
        resp = real(
            root,
            tool_ids=["mise"],
            fixture_dir=FIXTURES,
            grep=_fake_grep,
        )
        items = [i.model_copy(update={"truncated": True}) for i in resp.items]
        return resp.model_copy(update={"items": items})

    monkeypatch.setattr(cli, "collect_release_delta", truncated_collect)
    asset = repo / "unix/home/.config/mise/assets/release-review-tools.json"
    before = asset.read_text(encoding="utf-8")
    assert cli.main(["--repo", str(repo), "--tool", "mise", "--mark-reviewed"]) == 0
    assert (
        "mise truncated, not marked; review the gap, then edit last_reviewed by hand"
        in capsys.readouterr().err
    )
    assert asset.read_text(encoding="utf-8") == before


def test_full_page_of_old_backports_does_not_hide_newer_release(tmp_path: Path) -> None:
    def rel(tag: str) -> dict[str, object]:
        return {"tag_name": tag, "body": "", "draft": False, "prerelease": False}

    old = [rel(f"v2026.10.{i}") for i in range(collector.PER_PAGE)]
    pages = [old, [rel("v2026.12.0"), *old[: collector.PER_PAGE - 1]]]

    def fetch(_repo: str, page: int) -> list[dict[str, object]]:
        return pages[page - 1] if page <= len(pages) else []

    resp = collect_release_delta(_repo(tmp_path), fetch=fetch, grep=_fake_grep)
    assert "v2026.12.0" in [r.tag for r in resp.items[0].releases]


def test_mark_reviewed_keeps_both_concurrent_updates(tmp_path: Path) -> None:
    import threading

    repo = _repo(tmp_path)
    asset = repo / ASSET
    data = json.loads(asset.read_text(encoding="utf-8"))
    second = dict(data["tools"][0], id="other")
    data["tools"].append(second)
    asset.write_text(json.dumps(data, indent=2), encoding="utf-8")
    errors: list[BaseException] = []

    def run(tool_id: str) -> None:
        try:
            for n in range(20):
                mark_reviewed(repo, {tool_id: f"2026.12.{n}"})
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(t,)) for t in ("mise", "other")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    final = {
        t["id"]: t["last_reviewed"]
        for t in json.loads(asset.read_text(encoding="utf-8"))["tools"]
    }
    assert not errors
    assert final == {"mise": "2026.12.19", "other": "2026.12.19"}


def test_two_quiet_pages_without_the_baseline_are_truncated(tmp_path: Path) -> None:
    def rel(tag: str) -> dict[str, object]:
        return {"tag_name": tag, "body": "", "draft": False, "prerelease": False}

    page = [rel(f"v2026.10.{i}") for i in range(collector.PER_PAGE)]

    def fetch(_repo: str, _page: int) -> list[dict[str, object]]:
        return page

    resp = collect_release_delta(_repo(tmp_path), fetch=fetch, grep=_fake_grep)
    assert resp.items[0].truncated


def test_baseline_release_on_a_full_page_ends_the_scan_complete(tmp_path: Path) -> None:
    def rel(tag: str) -> dict[str, object]:
        return {"tag_name": tag, "body": "", "draft": False, "prerelease": False}

    page = [rel("v2026.12.0"), rel("v2026.11.16")] + [
        rel(f"v2026.10.{i}") for i in range(collector.PER_PAGE - 2)
    ]

    def fetch(_repo: str, _page: int) -> list[dict[str, object]]:
        return page

    resp = collect_release_delta(_repo(tmp_path), fetch=fetch, grep=_fake_grep)
    assert not resp.items[0].truncated
    assert [r.tag for r in resp.items[0].releases] == ["v2026.12.0"]


def test_baseline_with_leading_text_is_rejected(tmp_path: Path) -> None:
    resp = collect_release_delta(
        _repo(tmp_path), from_version="oops1.0", fetch=lambda *_: [], grep=_fake_grep
    )
    assert resp.items[0].status is ReleaseDeltaStatus.ERROR


def test_collect_preserves_full_notes_across_length_unicode_and_blank_cases(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path, last_reviewed="2.1.353")
    asset = repo / ASSET
    before_asset = asset.read_text(encoding="utf-8")
    final_sentence = "Distinct final sentence: /loop support landed."
    cases = [
        ("v2.1.354", ("a" * 6001) + "\n" + final_sentence),
        ("v2.1.355", "b" * 6000),
        ("v2.1.356", ("é🚀" * 3100) + "\n" + final_sentence),
        ("v2.1.357", ""),
        ("v2.1.358", None),
    ]
    fix = tmp_path / "fixtures"
    fix.mkdir()
    (fix / "mise.json").write_text(
        json.dumps(
            [
                {
                    "tag_name": tag,
                    "body": body,
                    "draft": False,
                    "prerelease": False,
                    "published_at": "2026-12-20T00:00:00Z",
                }
                for tag, body in reversed(cases)
            ]
        ),
        encoding="utf-8",
    )

    first = collect_release_delta(repo, fixture_dir=fix, grep=_fake_grep)
    second = collect_release_delta(repo, fixture_dir=fix, grep=_fake_grep)

    assert first.rc == 0
    assert not hasattr(collector, "NOTES_LIMIT")
    (item,) = first.items
    assert item.truncated is False
    assert [(r.tag, r.notes, r.notes_truncated) for r in item.releases] == [
        (tag, body or "", False) for tag, body in cases
    ]
    assert final_sentence in item.releases[0].notes
    assert len(item.releases[1].notes) == 6000
    assert item.releases[3].notes == ""
    assert item.releases[4].notes == ""
    assert [
        (r.tag, r.version, r.notes, r.notes_truncated) for r in second.items[0].releases
    ] == [(r.tag, r.version, r.notes, r.notes_truncated) for r in item.releases]
    assert asset.read_text(encoding="utf-8") == before_asset


def test_collect_21_newer_stable_releases_sets_truncated_with_rc_0(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path, last_reviewed="2.1.333")
    releases = [
        {
            "tag_name": f"v2.1.{334 + i}",
            "body": f"Release {i}",
            "draft": False,
            "prerelease": False,
        }
        for i in range(21)
    ]
    fix = tmp_path / "fixtures"
    fix.mkdir()
    (fix / "mise.json").write_text(
        json.dumps(list(reversed(releases))), encoding="utf-8"
    )

    resp = collect_release_delta(repo, fixture_dir=fix, grep=_fake_grep)

    assert resp.rc == 0
    (item,) = resp.items
    assert item.truncated is True
    assert len(item.releases) == collector.MAX_RELEASES
    assert item.releases[0].tag == "v2.1.335"
    assert item.releases[-1].tag == "v2.1.354"
    assert all(not r.notes_truncated for r in item.releases)


def test_collect_page_fetch_error_fails_item_with_rc_2(tmp_path: Path) -> None:
    def rel(tag: str) -> dict[str, object]:
        return {"tag_name": tag, "body": "ok", "draft": False, "prerelease": False}

    page1 = [rel(f"v2026.12.{i}") for i in range(collector.PER_PAGE)]

    def fetch(_repo: str, page: int) -> list[dict[str, object]]:
        if page == 1:
            return page1
        raise collector.DeltaError("page 2 upstream failure")

    resp = collect_release_delta(_repo(tmp_path), fetch=fetch, grep=_fake_grep)

    assert resp.rc == 2
    (item,) = resp.items
    assert item.status is ReleaseDeltaStatus.ERROR
    assert item.releases == []
    assert "page 2 upstream failure" in (item.error or "")
    assert resp.errors[0].code.value == "ERR_UPSTREAM_FETCH"


def test_collect_filters_tag_prefix_across_pages(tmp_path: Path) -> None:
    repo = tmp_path
    asset = repo / ASSET
    asset.parent.mkdir(parents=True)
    asset.write_text(
        json.dumps(
            {
                "$schema": "x",
                "tools": [
                    {
                        "id": "codex",
                        "repo": "openai/codex",
                        "tag_prefix": "rust-v",
                        "last_reviewed": "0.172.0",
                        "keywords": ["config.toml"],
                        "grep_paths": ["."],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    def rel(tag: str, *, prerelease: bool = False) -> dict[str, object]:
        return {
            "tag_name": tag,
            "body": f"notes for {tag}",
            "draft": False,
            "prerelease": prerelease,
        }

    filler = [rel(f"v0.999.{i}") for i in range(collector.PER_PAGE - 2)]
    pages = [
        [rel("rust-v0.173.0"), rel("rust-v0.174.0-alpha.1", prerelease=True), *filler],
        [rel("cli-v0.175.0"), rel("rust-v0.172.5"), rel("rust-v0.172.0")],
    ]

    def fetch(_repo: str, page: int) -> list[dict[str, object]]:
        return pages[page - 1] if page <= len(pages) else []

    resp = collect_release_delta(repo, fetch=fetch, grep=_fake_grep)

    assert resp.rc == 0
    (item,) = resp.items
    assert item.truncated is False
    assert [r.tag for r in item.releases] == ["rust-v0.172.5", "rust-v0.173.0"]
    assert [r.version for r in item.releases] == ["0.172.5", "0.173.0"]
