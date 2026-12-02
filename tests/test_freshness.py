"""Freshness gate: thresholds, majors, allowlist, route failures, scope and builtin rules."""

from __future__ import annotations

import base64
import json
import re
import subprocess
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from deps_audit import cli, freshness
from deps_audit import freshness_sources as fs
from dotfiles_py.generated.deps_audit_schema import (
    DepsAuditSourceKind as K,
)
from dotfiles_py.generated.deps_audit_schema import (
    DepsAuditStatus,
    FreshnessSeverity,
)
from dotfiles_py.generated.freshness_config_schema import (
    FreshnessAllowlistEntry,
    FreshnessConfig,
    FreshnessPolicy,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
SEV = FreshnessSeverity


def iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def allow_entry(
    item_id: str, *, added: date, expires: date, url: str = "https://example.com/x"
) -> FreshnessAllowlistEntry:
    return FreshnessAllowlistEntry.model_validate_json(
        json.dumps(
            {
                "id": item_id,
                "upstream_url": url,
                "added": added.isoformat(),
                "expires": expires.isoformat(),
                "reason": "pinned by test",
            }
        )
    )


def b64_manifest(version: str) -> dict[str, str]:
    body = json.dumps({"name": "p", "version": version}).encode()
    return {"encoding": "base64", "content": base64.b64encode(body).decode()}


class FakeGithub:
    """Routes `gh api` paths: manifest versions and last-commit dates per repo path."""

    def __init__(self) -> None:
        self.manifests: dict[str, str] = {}  # "owner/repo:path" -> version
        self.commits: dict[str, tuple[str, float]] = {}  # same key -> (sha, days_ago)
        self.failing: set[str] = set()
        self.calls: list[str] = []

    def __call__(self, path: str) -> Any:
        self.calls.append(path)
        repo = "/".join(path.split("/")[1:3])
        if repo in self.failing:
            raise freshness.RouteFailure(f"gh:repos/{repo}", "rate limited")
        if "/contents/" in path:
            rel = path.split("/contents/", 1)[1].split("?", 1)[0]
            ver = self.manifests.get(f"{repo}:{rel}")
            if ver is None:
                raise freshness.NotFound(f"gh:repos/{repo}", "HTTP 404")
            return b64_manifest(ver)
        if "/commits?" in path:
            query = path.split("?", 1)[1]
            rel = dict(p.split("=", 1) for p in query.split("&")).get("path", "")
            hit = self.commits.get(f"{repo}:{rel}")
            if hit is None:
                return []
            sha, ago = hit
            return [{"sha": sha, "commit": {"committer": {"date": iso(ago)}}}]
        raise AssertionError(f"unexpected gh path {path}")


def make_ctx(
    home: Path,
    gh: Any = None,
    *,
    allow: dict[str, FreshnessAllowlistEntry] | None = None,
    offline: bool = False,
    run: Any = None,
    fetch: Any = None,
) -> freshness.Ctx:
    def no_run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        raise freshness.RouteFailure(f"cmd:{argv[0]}", "not available in test")

    return freshness.Ctx(
        policy=FreshnessPolicy(),
        allow=allow or {},
        now=NOW,
        home=home,
        offline=offline,
        gh_json=gh or FakeGithub(),
        fetch_json=fetch or (lambda _u: {}),
        run=run or no_run,
    )


def write_claude_state(
    home: Path,
    installed: dict[str, list[dict[str, Any]]],
    known: dict[str, dict[str, Any]],
    catalogs: dict[str, list[dict[str, Any]]] | None = None,
) -> None:
    plug = home / ".claude" / "plugins"
    plug.mkdir(parents=True)
    (plug / "installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": installed}), encoding="utf-8"
    )
    for mp, meta in known.items():
        loc = plug / "marketplaces" / mp
        (loc / ".claude-plugin").mkdir(parents=True)
        meta.setdefault("installLocation", str(loc))
        (loc / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"plugins": (catalogs or {}).get(mp, [])}), encoding="utf-8"
        )
    (plug / "known_marketplaces.json").write_text(json.dumps(known), encoding="utf-8")


def gh_source(repo: str) -> dict[str, Any]:
    return {"source": {"source": "github", "repo": repo}, "lastUpdated": iso(0.1)}


# ---------------------------------------------------------------- pure grading


@pytest.mark.parametrize(
    ("days", "expected"),
    [
        (0, SEV.OK),
        (2, SEV.OK),
        (3, SEV.WARN),
        (13, SEV.WARN),
        (14, SEV.FAIL),
        (90, SEV.FAIL),
        (None, SEV.WARN),  # unknown age can never be proven young
    ],
)
def test_grade_age_default_thresholds(days: int | None, expected: SEV) -> None:
    pol = FreshnessPolicy()
    assert freshness.grade_age(days, pol.warn_days, pol.fail_days) is expected


def test_thresholds_are_configurable() -> None:
    assert freshness.grade_age(5, 5, 6) is SEV.WARN
    assert freshness.grade_age(6, 5, 6) is SEV.FAIL


def test_age_counts_from_newer_release_not_install(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    young = freshness.judge_behind(
        ctx, "k", installed="1.0.0", latest="1.1.0", newer_since=NOW - timedelta(days=1)
    )
    old = freshness.judge_behind(
        ctx,
        "k",
        installed="1.0.0",
        latest="1.1.0",
        newer_since=NOW - timedelta(days=20),
    )
    assert (young.severity, old.severity) == (SEV.OK, SEV.FAIL)
    assert old.behind_days == 20


def test_major_bump_only_warns_and_needs_owner(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    v = freshness.judge_behind(
        ctx,
        "k",
        installed="0.0.115",
        latest="1.0.0",
        newer_since=NOW - timedelta(days=60),
    )
    assert v.severity is SEV.WARN
    assert v.major is True
    assert "owner approval" in v.note
    minor = freshness.judge_behind(
        ctx,
        "k",
        installed="1.0.0",
        latest="1.9.0",
        newer_since=NOW - timedelta(days=60),
    )
    assert minor.severity is SEV.FAIL and minor.major is False


def test_version_math() -> None:
    assert freshness.compare_versions("3.29.1", "3.29.3") == -1
    assert freshness.compare_versions("v1.2", "1.2.0") == 0
    assert freshness.compare_versions("local", "1.0") is None
    assert freshness.numeric_version("1.2.3-rc1") == (1, 2, 3)


# ---------------------------------------------------------------- allowlist


def test_allowlist_entry_suppresses_one_item_until_expiry(tmp_path: Path) -> None:
    entry = allow_entry(
        "claude-plugin:a@m", added=date(2026, 11, 20), expires=date(2026, 12, 20)
    )
    ctx = make_ctx(tmp_path, allow={"claude-plugin:a@m": entry})
    v = freshness.judge_behind(
        ctx,
        "claude-plugin:a@m",
        installed="1.0.0",
        latest="1.1.0",
        newer_since=NOW - timedelta(days=30),
    )
    assert v.severity is SEV.OK and "allowlisted until 2026-12-20" in v.note
    other = freshness.judge_behind(
        ctx,
        "claude-plugin:b@m",
        installed="1.0.0",
        latest="1.1.0",
        newer_since=NOW - timedelta(days=30),
    )
    assert other.severity is SEV.FAIL


def _config(entries: list[FreshnessAllowlistEntry]) -> FreshnessConfig:
    return FreshnessConfig(policy=FreshnessPolicy(), allowlist=entries)


def test_expired_allowlist_entry_fails_and_stops_suppressing() -> None:
    expired = allow_entry("x", added=date(2026, 9, 1), expires=date(2026, 11, 1))
    cfg = _config([expired])
    problems = freshness.allowlist_problems(cfg, date(2026, 12, 2))
    assert [pid for pid, _ in problems] == ["x"]
    assert "expired 2026-11-01" in problems[0][1]
    assert freshness.active_allowlist(cfg, date(2026, 12, 2)) == {}


def test_allowlist_expiry_beyond_90_days_is_invalid() -> None:
    too_long = allow_entry("y", added=date(2026, 12, 1), expires=date(2027, 3, 15))
    problems = freshness.allowlist_problems(_config([too_long]), date(2026, 12, 2))
    assert any("more than 90 days" in msg for _, msg in problems)
    ok = allow_entry("z", added=date(2026, 12, 1), expires=date(2027, 2, 28))
    assert freshness.allowlist_problems(_config([ok]), date(2026, 12, 2)) == []


def test_allowlist_requires_https_upstream_url() -> None:
    with pytest.raises(ValueError):
        allow_entry(
            "w", added=date(2026, 12, 1), expires=date(2026, 12, 9), url="http://x"
        )


def test_repo_scope_fails_on_expired_entry_and_passes_clean(tmp_path: Path) -> None:
    asset = tmp_path / freshness.CONFIG_RELPATH
    asset.parent.mkdir(parents=True)
    doc = {
        "policy": FreshnessPolicy().model_dump(),
        "allowlist": [
            {
                "id": "claude-plugin:old@m",
                "upstream_url": "https://example.com/issue/1",
                "added": "2026-08-01",
                "expires": "2026-10-01",
                "reason": "pending upstream fix",
            }
        ],
    }
    asset.write_text(json.dumps(doc), encoding="utf-8")
    items = freshness.repo_scope_items(tmp_path, date(2026, 12, 2))
    assert [i.severity for i in items] == [SEV.FAIL]
    assert items[0].name == "claude-plugin:old@m"
    assert items[0].fix_command

    doc["allowlist"] = []
    asset.write_text(json.dumps(doc), encoding="utf-8")
    clean = freshness.repo_scope_items(tmp_path, date(2026, 12, 2))
    assert [i.severity for i in clean] == [SEV.OK]


def test_repo_scope_fails_on_invalid_config(tmp_path: Path) -> None:
    asset = tmp_path / freshness.CONFIG_RELPATH
    asset.parent.mkdir(parents=True)
    asset.write_text('{"policy": {"warn_days": "three"}}', encoding="utf-8")
    items = freshness.repo_scope_items(tmp_path)
    assert items[0].severity is SEV.FAIL
    assert items[0].status is DepsAuditStatus.ERROR


def test_committed_config_asset_is_valid() -> None:
    cfg = freshness.load_config(REPO_ROOT)
    assert cfg.policy.warn_days == 3 and cfg.policy.fail_days == 14
    assert (
        cfg.policy.marketplace_warn_days == 7 and cfg.policy.marketplace_fail_days == 14
    )
    assert [i.severity for i in freshness.repo_scope_items(REPO_ROOT)] == [SEV.OK]


# ---------------------------------------------------------------- claude user scope


def _claude_home(tmp_path: Path, version: str, *, installed_ago: float = 40) -> Path:
    home = tmp_path / "home"
    write_claude_state(
        home,
        {
            "egm@mk": [
                {
                    "scope": "user",
                    "version": version,
                    "lastUpdated": iso(installed_ago),
                    "gitCommitSha": "abc",
                }
            ]
        },
        {"mk": gh_source("o/mk")},
        {"mk": [{"name": "egm", "source": "./plugins/egm"}]},
    )
    return home


def test_claude_plugin_fail_when_newer_release_is_old(tmp_path: Path) -> None:
    gh = FakeGithub()
    gh.manifests["o/mk:plugins/egm/.claude-plugin/plugin.json"] = "0.2.0"
    gh.commits["o/mk:plugins/egm/.claude-plugin/plugin.json"] = ("d" * 40, 20)
    items = fs.audit_claude_plugins(make_ctx(_claude_home(tmp_path, "0.1.1"), gh))
    (item,) = items
    assert item.severity is SEV.FAIL and item.behind_days == 20
    assert item.current_version == "0.1.1" and item.latest_version == "0.2.0"
    assert item.fix_command == (
        "claude plugin marketplace update mk && claude plugin update egm@mk --scope user"
    )
    assert not any("releases" in c for c in gh.calls)  # never releases/latest


def test_claude_plugin_warn_when_newer_release_is_recent(tmp_path: Path) -> None:
    gh = FakeGithub()
    gh.manifests["o/mk:plugins/egm/.claude-plugin/plugin.json"] = "0.2.0"
    gh.commits["o/mk:plugins/egm/.claude-plugin/plugin.json"] = ("d" * 40, 5)
    (item,) = fs.audit_claude_plugins(make_ctx(_claude_home(tmp_path, "0.1.1"), gh))
    assert item.severity is SEV.WARN


def test_claude_plugin_current_is_ok(tmp_path: Path) -> None:
    gh = FakeGithub()
    gh.manifests["o/mk:plugins/egm/.claude-plugin/plugin.json"] = "0.2.0"
    gh.commits["o/mk:plugins/egm/.claude-plugin/plugin.json"] = ("d" * 40, 50)
    (item,) = fs.audit_claude_plugins(make_ctx(_claude_home(tmp_path, "0.2.0"), gh))
    assert item.severity is SEV.OK and item.status is DepsAuditStatus.CURRENT


def test_claude_plugin_major_bump_warns_even_when_ancient(tmp_path: Path) -> None:
    gh = FakeGithub()
    gh.manifests["o/mk:plugins/egm/.claude-plugin/plugin.json"] = "2.0.0"
    gh.commits["o/mk:plugins/egm/.claude-plugin/plugin.json"] = ("d" * 40, 90)
    (item,) = fs.audit_claude_plugins(make_ctx(_claude_home(tmp_path, "1.4.0"), gh))
    assert item.severity is SEV.WARN and item.major_bump is True


def test_claude_plugin_network_failure_warns_and_names_route(tmp_path: Path) -> None:
    gh = FakeGithub()
    gh.failing.add("o/mk")
    (item,) = fs.audit_claude_plugins(make_ctx(_claude_home(tmp_path, "0.1.1"), gh))
    assert item.severity is SEV.WARN and item.status is DepsAuditStatus.UNKNOWN
    assert item.route == "gh:repos/o/mk"
    assert "lookup failed via gh:repos/o/mk" in (item.note or "")


def test_claude_plugin_allowlisted_is_ok(tmp_path: Path) -> None:
    gh = FakeGithub()
    gh.manifests["o/mk:plugins/egm/.claude-plugin/plugin.json"] = "0.2.0"
    gh.commits["o/mk:plugins/egm/.claude-plugin/plugin.json"] = ("d" * 40, 30)
    entry = allow_entry(
        "claude-plugin:egm@mk", added=date(2026, 12, 1), expires=date(2027, 1, 15)
    )
    ctx = make_ctx(
        _claude_home(tmp_path, "0.1.1"), gh, allow={"claude-plugin:egm@mk": entry}
    )
    (item,) = fs.audit_claude_plugins(ctx)
    assert item.severity is SEV.OK


def test_builtin_plugins_are_skipped(tmp_path: Path) -> None:
    home = tmp_path / "home"
    write_claude_state(
        home,
        {
            "core@builtin": [{"scope": "user", "version": "1"}],
            "x@builtin": [{"scope": "project", "version": "1", "projectPath": "/p"}],
        },
        {},
    )
    gh = FakeGithub()
    ctx = make_ctx(home, gh)
    assert fs.audit_claude_plugins(ctx) == []
    assert fs.audit_claude_project_scope(ctx) == []
    assert gh.calls == []


def test_claude_managed_marketplace_not_in_known_list_is_skipped(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    write_claude_state(
        home, {"a@anthropic-plugin-directory": [{"scope": "user", "version": "1"}]}, {}
    )
    gh = FakeGithub()
    assert fs.audit_claude_plugins(make_ctx(home, gh)) == []
    assert gh.calls == []


def test_offline_skips_network_probes(tmp_path: Path) -> None:
    gh = FakeGithub()
    ctx = make_ctx(_claude_home(tmp_path, "0.1.1"), gh, offline=True)
    assert fs.audit_claude_plugins(ctx) == []
    assert fs.audit_codex_marketplaces(ctx) == []
    assert fs.audit_agy_plugins(ctx) == []
    assert gh.calls == []


# ---------------------------------------------------------------- project scope


def test_project_scope_copy_fails_with_cd_and_uninstall_fix(tmp_path: Path) -> None:
    home = tmp_path / "home"
    proj = tmp_path / "proj"
    proj.mkdir()
    write_claude_state(
        home,
        {
            "last30days@mk": [
                {"scope": "user", "version": "4.9.0"},
                {"scope": "project", "version": "3.24.0", "projectPath": str(proj)},
                {"scope": "local", "version": "3.0.0", "projectPath": str(proj)},
            ]
        },
        {"mk": gh_source("o/mk")},
    )
    items = fs.audit_claude_project_scope(make_ctx(home))
    assert [i.severity for i in items] == [SEV.FAIL, SEV.FAIL]
    assert items[0].fix_command == (
        f"cd {proj} && claude plugin uninstall last30days@mk --scope project --keep-data"
    )
    assert "--scope local --keep-data" in (items[1].fix_command or "")
    assert all(i.source_kind is K.CLAUDE_PLUGIN_PROJECT for i in items)


def test_user_scope_only_has_no_project_findings(tmp_path: Path) -> None:
    home = tmp_path / "home"
    write_claude_state(
        home, {"a@mk": [{"scope": "user", "version": "1"}]}, {"mk": gh_source("o/mk")}
    )
    assert fs.audit_claude_project_scope(make_ctx(home)) == []


# ---------------------------------------------------------------- marketplace age


@pytest.mark.parametrize(
    ("age", "expected"),
    [(6, SEV.OK), (7, SEV.WARN), (13, SEV.WARN), (14, SEV.FAIL), (40, SEV.FAIL)],
)
def test_marketplace_age_thresholds(tmp_path: Path, age: int, expected: SEV) -> None:
    home = tmp_path / "home"
    meta = gh_source("o/mk")
    meta["lastUpdated"] = iso(age + 0.01)
    write_claude_state(home, {}, {"mk": meta})
    (item,) = fs.audit_marketplace_age(make_ctx(home))
    assert item.severity is expected
    if expected is not SEV.OK:
        assert item.fix_command == "claude plugin marketplace update mk"


def test_marketplace_age_missing_timestamp_warns(tmp_path: Path) -> None:
    home = tmp_path / "home"
    meta = gh_source("o/mk")
    meta.pop("lastUpdated")
    write_claude_state(home, {}, {"mk": meta})
    (item,) = fs.audit_marketplace_age(make_ctx(home))
    assert item.severity is SEV.WARN


def test_local_directory_marketplaces_are_not_age_checked(tmp_path: Path) -> None:
    home = tmp_path / "home"
    write_claude_state(
        home,
        {},
        {
            "loc": {
                "source": {"source": "directory", "path": "/x"},
                "lastUpdated": iso(99),
            }
        },
    )
    assert fs.audit_marketplace_age(make_ctx(home)) == []


# ---------------------------------------------------------------- codex / agy / skills


def _cp(out: str, rc: int = 0, err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, out, err)


def test_codex_marketplace_behind_uses_oldest_unseen_commit_age(tmp_path: Path) -> None:
    root = tmp_path / "clone"
    root.mkdir()
    listing = {
        "marketplaces": [
            {
                "name": "repowise",
                "root": str(root),
                "marketplaceSource": {
                    "sourceType": "git",
                    "source": "https://github.com/o/repowise.git",
                },
            }
        ]
    }

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["codex", "plugin", "marketplace"]:
            return _cp(json.dumps(listing))
        if "rev-parse" in argv:
            return _cp("a" * 40 + "\n")
        if "ls-remote" in argv:
            return _cp("b" * 40 + "\tHEAD\n")
        raise AssertionError(argv)

    def gh(path: str) -> Any:
        assert "compare/" + "a" * 40 + "..." + "b" * 40 in path
        return {
            "ahead_by": 375,
            "commits": [{"commit": {"committer": {"date": iso(20)}}}],
        }

    (item,) = fs.audit_codex_marketplaces(make_ctx(tmp_path, gh, run=run))
    assert item.severity is SEV.FAIL and item.behind_days == 20
    assert item.fix_command == "codex plugin marketplace upgrade repowise"
    assert "375 commit(s) behind" in (item.note or "")


def test_codex_marketplace_cli_failure_warns(tmp_path: Path) -> None:
    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return _cp("", rc=1, err="codex: not logged in")

    (item,) = fs.audit_codex_marketplaces(make_ctx(tmp_path, run=run))
    assert item.severity is SEV.WARN and item.route == "cmd:codex"


def test_codex_project_scope_plugin_fails(tmp_path: Path) -> None:
    listing = {
        "installed": [
            {
                "pluginId": "p@m",
                "name": "p",
                "scope": "project",
                "projectPath": "/w",
                "version": "1",
            }
        ]
    }

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return _cp(json.dumps(listing))

    (item,) = fs.audit_codex_plugins(make_ctx(tmp_path, run=run, offline=True))
    assert item.severity is SEV.FAIL
    assert item.fix_command == "cd /w && codex plugin remove p@m"


def test_agy_catalog_plugin_behind_warns(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg = home / ".gemini" / "config"
    cfg.mkdir(parents=True)
    (cfg / "config.json").write_text(
        json.dumps(
            {
                "plugins": {
                    "apify": {
                        "installedFrom": {"marketplace": "antigravity-plugins-partners"}
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return _cp(json.dumps([{"name": "apify", "version": "1.0.0", "path": "/x"}]))

    def fetch(url: str) -> Any:
        return {"plugins": [{"name": "apify", "version": "1.0.1"}]}

    (item,) = fs.audit_agy_plugins(make_ctx(home, run=run, fetch=fetch))
    assert item.severity is SEV.WARN and item.latest_version == "1.0.1"
    assert item.fix_command == "agy plugin install apify@antigravity-plugins-partners"


def test_agy_catalog_fetch_failure_warns_and_names_route(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg = home / ".gemini" / "config"
    cfg.mkdir(parents=True)
    (cfg / "config.json").write_text(
        json.dumps(
            {
                "plugins": {
                    "apify": {
                        "installedFrom": {"marketplace": "antigravity-plugins-partners"}
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return _cp(json.dumps([{"name": "apify", "version": "1.0.0", "path": "/x"}]))

    def fetch(url: str) -> Any:
        raise freshness.RouteFailure("http:www.gstatic.com", "timed out")

    (item,) = fs.audit_agy_plugins(make_ctx(home, run=run, fetch=fetch))
    assert item.severity is SEV.WARN and item.route == "http:www.gstatic.com"


def test_skill_lock_reports_upstream_updates_even_when_command_exits_nonzero(
    tmp_path: Path,
) -> None:
    out = (
        "Checking skills from source: a/b\n"
        "↑ cli-anything has an update\n"
        "↑ devcontainer-setup has an update\n"
        "2 skill(s) can be updated\n"
    )

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["mise", "skills"]:
            return _cp("[]")
        return _cp(out, rc=1)

    for name in ("cli-anything", "devcontainer-setup"):
        (tmp_path / ".agents" / "skills" / name).mkdir(parents=True)
    items = fs.audit_skill_lock(make_ctx(tmp_path, run=run))
    assert [i.name for i in items] == ["cli-anything", "devcontainer-setup"]
    assert all(
        i.severity is SEV.WARN and i.fix_command == "skills update -g" for i in items
    )


def test_skill_lock_missing_skill_is_local_drift_not_a_release(tmp_path: Path) -> None:
    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["mise", "skills"]:
            return _cp("[]")
        return _cp("Checking skills from source: a/b\n↑ gone has an update\n", rc=1)

    (item,) = fs.audit_skill_lock(make_ctx(tmp_path, run=run))
    assert item.severity is SEV.WARN and "missing on disk" in (item.note or "")
    assert item.fix_command == "mise run bootstrap:skills"


def test_skill_lock_incomplete_scan_warns_and_keeps_observations(
    tmp_path: Path,
) -> None:
    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["mise", "skills"]:
            return _cp("[]")
        return _cp(
            "Checking skills from source: a/b\nx is no longer in this download\n",
            rc=1,
        )

    items = fs.audit_skill_lock(make_ctx(tmp_path, run=run))
    assert items and all(i.severity is SEV.WARN for i in items)
    assert "no longer in this download" in (items[0].note or "")


def test_scrub_removes_userinfo_and_query_strings() -> None:
    out = freshness.scrub("fetch https://u:p@h.example/x.zip?sig=abc&t=1#frag failed")
    assert "sig" not in out and "u:p" not in out and "frag" not in out


def test_unreadable_marketplace_registry_warns(tmp_path: Path) -> None:
    reg = tmp_path / ".claude" / "plugins" / "known_marketplaces.json"
    reg.parent.mkdir(parents=True)
    reg.write_text("{not json")
    (item,) = fs.audit_marketplace_age(make_ctx(tmp_path))
    assert item.severity is SEV.WARN and "unreadable" in (item.note or "")


def test_skill_lock_command_failure_warns(tmp_path: Path) -> None:
    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["mise", "skills"]:
            return _cp("[]")
        return _cp("", rc=1, err="network down")

    (item,) = fs.audit_skill_lock(make_ctx(tmp_path, run=run))
    assert item.severity is SEV.WARN and item.route == "cmd:skills"


# ---------------------------------------------------------------- cache, helpers, cli


def test_lookup_cache_ttl_and_failures_not_cached(tmp_path: Path) -> None:
    clock = {"t": 1000.0}
    path = tmp_path / "c.json"
    cache = freshness.LookupCache(path, 60, lambda: clock["t"])
    cache.put("k", {"v": 1})
    cache.flush()
    again = freshness.LookupCache(path, 60, lambda: clock["t"] + 30)
    assert again.get("k") == (True, {"v": 1})
    stale = freshness.LookupCache(path, 60, lambda: clock["t"] + 61)
    assert stale.get("k") == (False, None)

    calls: list[str] = []

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        calls.append(" ".join(argv))
        return _cp("", rc=1, err="HTTP 404: Not Found")

    gh = freshness.make_gh_json(run, cache)
    with pytest.raises(freshness.NotFound):
        gh("repos/o/r/contents/x")
    with pytest.raises(freshness.NotFound):
        gh("repos/o/r/contents/x")
    assert len(calls) == 2  # failures are never served from the cache


def test_gh_json_nonzero_exit_is_route_failure() -> None:
    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return _cp("", rc=1, err="API rate limit exceeded")

    with pytest.raises(freshness.RouteFailure) as err:
        freshness.make_gh_json(run, None)("repos/o/r/commits?per_page=1")
    assert err.value.route == "gh:repos/o/r/commits"


def test_github_repo_forms() -> None:
    assert fs.github_repo({"source": "github", "repo": "o/r"}) == "o/r"
    assert fs.github_repo("https://github.com/o/r.git") == "o/r"
    assert fs.github_repo({"source": "git-subdir", "url": "o/r"}) == "o/r"
    assert fs.github_repo({"source": "directory", "path": "/x"}) is None


def test_cli_source_accepts_underscore_spelling(tmp_path: Path) -> None:
    rc = cli.main(["--repo", str(tmp_path), "--offline", "--source", "native_harness"])
    assert rc in {0, 1}  # parsed, not rejected with the invalid-source exit code 2
    assert cli.main(["--repo", str(tmp_path), "--offline", "--source", "nope"]) == 2


def test_cli_freshness_scope_repo_fails_on_expired_allowlist(tmp_path: Path) -> None:
    asset = tmp_path / freshness.CONFIG_RELPATH
    asset.parent.mkdir(parents=True)
    asset.write_text(
        json.dumps(
            {
                "policy": FreshnessPolicy().model_dump(),
                "allowlist": [
                    {
                        "id": "skill-lock:x",
                        "upstream_url": "https://example.com/1",
                        "added": "2025-01-01",
                        "expires": "2025-02-01",
                        "reason": "r",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert cli.main(["--repo", str(tmp_path), "--freshness-scope", "repo"]) == 1
    assert cli.main(["--repo", str(tmp_path), "--freshness-scope", "bogus"]) == 2


def test_run_cmd_drops_repo_selecting_git_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "other.git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "idx"))
    proc = freshness.run_cmd(["env"])
    assert "GIT_DIR=" not in proc.stdout and "GIT_INDEX_FILE=" not in proc.stdout


def test_allowlist_entry_starting_in_the_future_is_invalid() -> None:
    future = allow_entry("f", added=date(2026, 12, 20), expires=date(2027, 1, 10))
    problems = freshness.allowlist_problems(_config([future]), date(2026, 12, 2))
    assert any("starts in the future" in msg for _, msg in problems)
    assert freshness.active_allowlist(_config([future]), date(2026, 12, 2)) == {}


def test_first_seen_store_ages_items_without_an_upstream_date(tmp_path: Path) -> None:
    path = tmp_path / "seen.json"
    first = freshness.SeenStore(path, NOW - timedelta(days=20))
    ctx = make_ctx(tmp_path)
    ctx.now = NOW - timedelta(days=20)
    ctx.seen = first
    young = freshness.judge_behind(
        ctx, "agy-plugin:x", installed="1.0.0", latest="1.1.0", newer_since=None
    )
    assert young.severity is SEV.WARN  # unknown upstream date never goes green
    first.flush()
    later = make_ctx(tmp_path)
    later.seen = freshness.SeenStore(path, NOW)
    aged = freshness.judge_behind(
        later, "agy-plugin:x", installed="1.0.0", latest="1.1.0", newer_since=None
    )
    assert aged.severity is SEV.FAIL and aged.behind_days == 20
    # A newer version restarts the clock.
    fresh = freshness.judge_behind(
        later, "agy-plugin:x", installed="1.0.0", latest="1.2.0", newer_since=None
    )
    assert fresh.behind_days == 0


def test_first_seen_never_makes_a_dated_release_look_younger(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    ctx.seen = freshness.SeenStore(None, NOW)
    v = freshness.judge_behind(
        ctx,
        "k",
        installed="1.0.0",
        latest="1.1.0",
        newer_since=NOW - timedelta(days=30),
    )
    assert v.severity is SEV.FAIL and v.behind_days == 30


def test_forget_missing_prunes_resolved_items() -> None:
    store = freshness.SeenStore(None, NOW)
    store.first_seen("skill-lock:a", "0")
    store.first_seen("skill-lock:b", "0")
    store.forget_missing("skill-lock", {"skill-lock:a"})
    assert list(store._data) == ["skill-lock:a|0"]


def test_pinned_codex_marketplace_caps_at_warn_and_points_at_the_pin(
    tmp_path: Path,
) -> None:
    root = tmp_path / "clone"
    root.mkdir()
    listing = {
        "marketplaces": [
            {
                "name": "repowise",
                "root": str(root),
                "marketplaceSource": {
                    "sourceType": "git",
                    "source": "https://github.com/o/repowise.git",
                },
            }
        ]
    }

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["codex", "plugin", "marketplace"]:
            return _cp(json.dumps(listing))
        if "rev-parse" in argv:
            return _cp("a" * 40)
        return _cp("b" * 40 + "\tHEAD\n")

    def gh(path: str) -> Any:
        return {
            "ahead_by": 9,
            "commits": [{"commit": {"committer": {"date": iso(60)}}}],
        }

    ctx = make_ctx(tmp_path, gh, run=run)
    ctx.pinned_marketplaces = frozenset({"repowise"})
    (item,) = fs.audit_codex_marketplaces(ctx)
    assert item.severity is SEV.WARN
    assert "reviewer-plugins.json" in (item.fix_command or "")


def test_codex_marketplace_compare_failure_names_the_github_route(
    tmp_path: Path,
) -> None:
    root = tmp_path / "clone"
    root.mkdir()
    listing = {
        "marketplaces": [
            {
                "name": "m",
                "root": str(root),
                "marketplaceSource": {
                    "sourceType": "git",
                    "source": "https://github.com/o/m.git",
                },
            }
        ]
    }

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["codex", "plugin", "marketplace"]:
            return _cp(json.dumps(listing))
        if "rev-parse" in argv:
            return _cp("a" * 40)
        return _cp("b" * 40 + "\tHEAD\n")

    gh = FakeGithub()
    gh.failing.add("o/m")
    (item,) = fs.audit_codex_marketplaces(make_ctx(tmp_path, gh, run=run))
    assert item.severity is SEV.WARN
    assert item.route == "gh:repos/o/m"


def test_skill_lock_per_source_failure_is_reported_even_with_exit_zero(
    tmp_path: Path,
) -> None:
    out = (
        "Checking skills from source: a/b\nFailed to check skills from a/b: HTTP 403\n"
    )

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return _cp("[]") if argv[:2] == ["mise", "skills"] else _cp(out)

    (item,) = fs.audit_skill_lock(make_ctx(tmp_path, run=run))
    assert item.severity is SEV.WARN and item.route == "cmd:skills"


def test_project_scope_fix_quotes_paths_with_spaces(tmp_path: Path) -> None:
    home = tmp_path / "home"
    write_claude_state(
        home,
        {
            "p@mk": [
                {"scope": "project", "version": "1", "projectPath": "/work/my proj"}
            ]
        },
        {"mk": gh_source("o/mk")},
    )
    (item,) = fs.audit_claude_project_scope(make_ctx(home))
    assert item.fix_command == (
        "cd '/work/my proj' && claude plugin uninstall p@mk --scope project --keep-data"
    )


def test_catalog_only_version_prefers_the_upstream_catalog(tmp_path: Path) -> None:
    home = tmp_path / "home"
    write_claude_state(
        home,
        {"cat@mk": [{"scope": "user", "version": "1.0.0", "lastUpdated": iso(1)}]},
        {"mk": gh_source("o/mk")},
        {"mk": [{"name": "cat", "source": "./plugins/cat", "version": "1.0.0"}]},
    )
    gh = FakeGithub()
    gh.manifests["o/mk:.claude-plugin/marketplace.json"] = json.dumps(
        {"plugins": [{"name": "cat", "version": "1.4.0"}]}
    )
    # FakeGithub encodes {"name","version"} bodies; supply a raw catalog instead.
    body = json.dumps({"plugins": [{"name": "cat", "version": "1.4.0"}]}).encode()
    real = gh.__call__

    def wrapped(path: str) -> Any:
        if path.startswith("repos/o/mk/contents/.claude-plugin/marketplace.json"):
            return {"encoding": "base64", "content": base64.b64encode(body).decode()}
        return real(path)

    gh.commits["o/mk:plugins/cat/.claude-plugin/plugin.json"] = ("c" * 40, 30)
    gh.commits["o/mk:plugins/cat"] = ("c" * 40, 30)
    (item,) = fs.audit_claude_plugins(make_ctx(home, wrapped))
    assert item.latest_version == "1.4.0" and item.severity is SEV.FAIL


def test_cli_repo_scope_fails_when_the_config_asset_is_missing(tmp_path: Path) -> None:
    assert cli.main(["--repo", str(tmp_path), "--freshness-scope", "repo"]) == 1


def test_skills_listing_failure_warns_and_names_the_route(tmp_path: Path) -> None:
    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["mise", "skills"]:
            return subprocess.CompletedProcess(list(argv), 2, "", "boom")
        return _cp("")

    items = fs.audit_skill_lock(make_ctx(tmp_path, run=run))
    assert any(i.severity is SEV.WARN and i.route == "cmd:mise" for i in items)


def test_allowlist_upstream_url_must_have_a_host_and_path() -> None:
    schema = json.loads(
        (REPO_ROOT / "schemas" / "freshness_config.schema.json").read_text(
            encoding="utf-8"
        )
    )
    pattern = re.compile(
        json.dumps(schema)
        .split('"pattern": "', 1)[1]
        .split('"', 1)[0]
        .replace("\\\\", "\\")
    )
    assert not pattern.match("https://")
    assert pattern.match("https://example.com/issue/1")


def test_major_bump_warns_even_when_the_release_is_brand_new(tmp_path: Path) -> None:
    v = freshness.judge_behind(
        make_ctx(tmp_path),
        "k",
        installed="1.9.0",
        latest="2.0.0",
        newer_since=NOW - timedelta(days=1),
    )
    assert v.severity is SEV.WARN and v.major


def test_allowlist_max_days_cannot_exceed_90_in_the_schema() -> None:
    schema = json.loads(
        (REPO_ROOT / "schemas" / "freshness_config.schema.json").read_text(
            encoding="utf-8"
        )
    )
    assert '"maximum": 90' in json.dumps(schema, indent=1).replace(
        ": 90", ": 90"
    ).replace('"maximum":90', '"maximum": 90')


def test_gated_claude_marketplace_points_at_the_review_gate(tmp_path: Path) -> None:
    home = tmp_path / "home"
    write_claude_state(
        home,
        {"p@mk": [{"scope": "user", "version": "1.0.0", "lastUpdated": iso(40)}]},
        {"mk": gh_source("o/mk")},
        {"mk": [{"name": "p", "source": "./p", "version": "1.0.0"}]},
    )
    gh = FakeGithub()
    gh.manifests["o/mk:p/.claude-plugin/plugin.json"] = "1.2.0"
    gh.commits["o/mk:p/.claude-plugin/plugin.json"] = ("c" * 40, 30)
    gh.commits["o/mk:p"] = ("c" * 40, 30)
    ctx = make_ctx(home, gh)
    ctx.gated_claude = frozenset({"p@mk"})
    (item,) = fs.audit_claude_plugins(ctx)
    assert item.fix_command == "mise run plugins:update --apply"


def test_missing_config_fails_host_scope_too(tmp_path: Path) -> None:
    assert (
        cli.main(["--repo", str(tmp_path), "--freshness-scope", "host", "--offline"])
        == 1
    )


def test_prerelease_sorts_before_its_final_release() -> None:
    assert freshness.compare_versions("1.2.3-rc.1", "1.2.3") == -1
    assert freshness.compare_versions("1.2.3", "1.2.3-rc.1") == 1
    assert freshness.compare_versions("1.2.3-abc123", "1.2.3") == 0


def test_seen_store_flush_merges_a_concurrent_earlier_observation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "seen.json"
    early = freshness.SeenStore(path, NOW - timedelta(days=10))
    early.first_seen("k", "2")
    late = freshness.SeenStore(path, NOW)
    late.first_seen("k", "2")
    late.first_seen("other", "1")
    late.flush()
    early.flush()  # the earlier observation must win even though it wrote last
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["k|2"].startswith((NOW - timedelta(days=10)).strftime("%Y-%m-%d"))
    assert "other|1" in data


def test_skills_output_with_ansi_escapes_is_still_parsed(tmp_path: Path) -> None:
    out = "\x1b[1mChecking skills from source: a/b\x1b[0m\n  \x1b[33m\u2191\x1b[0m x has an update\n"

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return _cp("[]") if argv[:2] == ["mise", "skills"] else _cp(out)

    items = fs.audit_skill_lock(make_ctx(tmp_path, run=run))
    assert any(i.name == "x" for i in items)


def test_malformed_claude_inventory_warns_instead_of_reading_as_empty(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    (home / ".claude" / "plugins").mkdir(parents=True)
    (home / ".claude" / "plugins" / "installed_plugins.json").write_text("{ nope")
    for audit in (fs.audit_claude_plugins, fs.audit_claude_project_scope):
        (item,) = audit(make_ctx(home))
        assert item.severity is SEV.WARN and item.route == "file:installed_plugins.json"


def test_seen_store_forgotten_entries_survive_flush(
    tmp_path: Path,
) -> None:
    path = tmp_path / "seen.json"
    store = freshness.SeenStore(path, NOW - timedelta(days=5))
    store.first_seen("skill-lock:a", "0")
    store.flush()
    again = freshness.SeenStore(path, NOW)
    again.forget_missing("skill-lock", set())
    again.flush()
    assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_resolve_upstream_keeps_hidden_directory_dots(tmp_path: Path) -> None:
    gh = FakeGithub()
    gh.manifests["o/r:.agents/plugins/x/.claude-plugin/plugin.json"] = "2.0.0"
    up = fs.resolve_upstream(
        make_ctx(tmp_path, gh), "o/r", ".agents/plugins/x", ".claude-plugin"
    )
    assert up.version == "2.0.0"
    gh.manifests["o/r:.claude-plugin/plugin.json"] = "3.0.0"
    root = fs.resolve_upstream(make_ctx(tmp_path, gh), "o/r", "./", ".claude-plugin")
    assert root.version == "3.0.0"


def test_codex_marketplace_route_redacts_url_credentials(tmp_path: Path) -> None:
    root = tmp_path / "clone"
    root.mkdir()
    listing = {
        "marketplaces": [
            {
                "name": "priv",
                "root": str(root),
                "marketplaceSource": {
                    "sourceType": "git",
                    "source": "https://user:hunter2@example.com/o/priv.git",
                },
            }
        ]
    }

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["codex", "plugin", "marketplace"]:
            return _cp(json.dumps(listing))
        if "rev-parse" in argv:
            return _cp("a" * 40 + "\n")
        return _cp(
            "", rc=128, err="fatal: https://user:hunter2@example.com/o/priv.git denied"
        )

    items = fs.audit_codex_marketplaces(make_ctx(tmp_path, run=run))
    assert items
    text = " ".join(f"{i.note} {i.route} {i.name}" for i in items)
    assert "hunter2" not in text


def test_run_cmd_failure_message_redacts_url_credentials() -> None:
    with pytest.raises(freshness.RouteFailure) as err:
        freshness.run_cmd(
            [
                "git",
                "ls-remote",
                "https://user:" + "hunter" + "2@example.invalid/x.git",
            ],
            timeout=0,
        )
    assert "hunter" + "2" not in str(err.value) + err.value.route


@pytest.mark.parametrize(
    "url",
    [
        "https://@/x",
        "https://user" + ":pw@host/x",
        "https://h/x?tok" + "en=1",
        "https://h/",
    ],
)
def test_allowlist_rejects_hostless_credentialed_or_query_urls(url: str) -> None:
    with pytest.raises(ValueError):
        allow_entry("w", added=date(2026, 12, 1), expires=date(2026, 12, 9), url=url)


def test_cli_source_selection_exits_nonzero_on_policy_fail(tmp_path: Path) -> None:
    asset = tmp_path / freshness.CONFIG_RELPATH
    asset.parent.mkdir(parents=True)
    asset.write_text(
        json.dumps(
            {
                "policy": FreshnessPolicy().model_dump(),
                "allowlist": [
                    {
                        "id": "skill-lock:x",
                        "upstream_url": "https://example.com/1",
                        "added": "2025-01-01",
                        "expires": "2025-02-01",
                        "reason": "r",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    argv = ["--repo", str(tmp_path), "--source", "freshness-allowlist"]
    assert cli.main(argv) == 1


def test_run_cmd_sanitizes_git_config_and_askpass_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_CONFIG" + "_COUNT", "1")
    monkeypatch.setenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", "/x")
    monkeypatch.setenv("GIT_ASKPASS", "/bin/evil")
    out = freshness.run_cmd(["env"]).stdout
    assert "GIT_CONFIG" not in out and "ALTERNATE" not in out
    assert "GIT_ASKPASS=true" in out and "GIT_TERMINAL_PROMPT=0" in out


def test_lookup_cache_flush_keeps_concurrent_writers_entries(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    a = freshness.LookupCache(path, 3600, lambda: 100.0)
    b = freshness.LookupCache(path, 3600, lambda: 101.0)
    a.put("k1", 1)
    b.put("k2", 2)
    a.flush()
    b.flush()
    c = freshness.LookupCache(path, 3600, lambda: 102.0)
    assert c.get("k1") == (True, 1) and c.get("k2") == (True, 2)
