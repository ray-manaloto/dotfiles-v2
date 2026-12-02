"""Plugin, marketplace and skill source kinds for the freshness gate (`deps:audit`).

Upstream truth is the manifest (`plugin.json`) on the marketplace's default branch, or
the newest commit touching the plugin directory. `releases/latest` is never consulted:
it reported 0.1.1 for egm while main was at 0.2.0. Probes only read and print fix
commands; they never install, update or uninstall anything.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from deps_audit.freshness import (
    Ctx,
    NotFound,
    RouteFailure,
    compare_versions,
    failure_item,
    is_sha_like,
    judge_behind,
    make_item,
    parse_ts,
    scrub,
    whole_days,
)
from dotfiles_py.generated.deps_audit_schema import (
    AuditItem,
    DepsAuditSourceKind,
    DepsAuditStatus,
    FreshnessSeverity,
)

K = DepsAuditSourceKind
S = DepsAuditStatus
SEV = FreshnessSeverity

_GITHUB_RE = re.compile(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$")
GSTATIC_CATALOGS = {
    "antigravity-plugins-official": "https://www.gstatic.com/antigravity/plugins/marketplace.json",
    "antigravity-plugins-partners": "https://www.gstatic.com/antigravity/plugins-partners/marketplace.json",
}
_WORKERS = 8


def github_repo(spec: Any) -> str | None:
    """`owner/repo` from a marketplace source dict or a GitHub URL; None for anything else."""
    if isinstance(spec, dict):
        if spec.get("source") == "github" and isinstance(spec.get("repo"), str):
            return spec["repo"]
        spec = spec.get("url") or spec.get("source")
    if isinstance(spec, str):
        m = _GITHUB_RE.search(spec.strip())
        if m:
            return m.group(1)
        if re.fullmatch(r"[\w.-]+/[\w.-]+", spec.strip()):
            return spec.strip()
    return None


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None


def _manifest_version(text: str | None) -> str | None:
    if not text:
        return None
    try:
        ver = json.loads(text).get("version")
    except ValueError, AttributeError:
        return None
    return str(ver) if ver else None


class Upstream:
    __slots__ = ("directory", "ref", "repo", "sha", "since", "version")

    def __init__(
        self,
        repo: str,
        directory: str,
        ref: str | None,
        version: str | None,
        sha: str | None,
        since: Any,  # datetime | None
    ) -> None:
        self.repo = repo
        self.directory = directory
        self.ref = ref
        self.version = version
        self.sha = sha
        self.since = since


def _upstream_catalog_version(ctx: Ctx, repo: str, name: str) -> str | None:
    """Version of *name* in the upstream marketplace catalog (None when unreadable or >1 MiB)."""
    text = ctx.read_file(repo, ".claude-plugin/marketplace.json")
    if not text:
        return None
    try:
        rows = json.loads(text).get("plugins") or []
    except ValueError, AttributeError:
        return None
    for row in rows:
        if isinstance(row, dict) and row.get("name") == name and row.get("version"):
            return str(row["version"])
    return None


def resolve_upstream(
    ctx: Ctx,
    repo: str,
    directory: str,
    manifest_dir: str,
    *,
    ref: str | None = None,
    catalog_version: str | None = None,
    catalog_repo: str | None = None,
    plugin_name: str | None = None,
) -> Upstream:
    """Upstream manifest version plus when it last changed, for one plugin directory."""
    base = directory[2:] if directory.startswith("./") else directory
    base = "" if base == "." else base.strip("/")  # keep leading dots of hidden dirs
    manifest = (
        f"{base}/{manifest_dir}/plugin.json" if base else f"{manifest_dir}/plugin.json"
    )
    version = _manifest_version(ctx.read_file(repo, manifest, ref))
    if version is None and catalog_repo and plugin_name:
        # Catalog-only version: the local clone may be the stale side, so ask upstream first.
        version = _upstream_catalog_version(ctx, catalog_repo, plugin_name)
    version = version or catalog_version
    touched = ctx.last_commit(repo, manifest if version else base, ref)
    if touched is None:
        return Upstream(repo, base, ref, version, None, None)
    return Upstream(repo, base, ref, version, touched[0], touched[1])


def _grade_versioned(
    ctx: Ctx,
    kind: K,
    key_name: str,
    file_path: str,
    installed: str,
    up: Upstream,
    fix: str,
    *,
    installed_at: Any = None,
    installed_commit: str | None = None,
) -> AuditItem:
    release_url = f"https://github.com/{up.repo}"
    route = f"gh:{up.repo}"
    cmp_ = compare_versions(installed, up.version) if up.version and installed else None
    if up.version is None or cmp_ is None:
        # No comparable declared version: fall back to the newest commit for the directory.
        if up.sha is None or up.since is None:
            return make_item(
                kind,
                key_name,
                file_path,
                status=S.UNKNOWN,
                severity=SEV.WARN,
                current=installed,
                note="upstream has no comparable version or commit",
                route=route,
                release_url=release_url,
            )
        if installed_commit is None and installed_at is None:
            return make_item(
                kind,
                key_name,
                file_path,
                status=S.UNKNOWN,
                severity=SEV.OK,
                current=installed,
                latest=up.sha[:12],
                route=route,
                note="no comparable version and no installed commit; not provably behind",
                release_url=release_url,
            )
        same = bool(installed_commit) and up.sha.startswith(installed_commit[:12])
        same = same or (is_sha_like(installed) and up.sha.startswith(installed.lower()))
        newer = installed_at is None or up.since > installed_at
        if same or not newer:
            return make_item(
                kind,
                key_name,
                file_path,
                status=S.CURRENT,
                severity=SEV.OK,
                current=installed,
                latest=up.sha[:12],
                route=route,
                release_url=release_url,
            )
        verdict = judge_behind(
            ctx,
            f"{kind.value}:{key_name}",
            installed=installed,
            latest=up.sha[:12],
            newer_since=up.since,
        )
        return make_item(
            kind,
            key_name,
            file_path,
            status=S.OUTDATED,
            severity=verdict.severity,
            current=installed,
            latest=up.sha[:12],
            note=verdict.note,
            fix=fix,
            behind_days=verdict.behind_days,
            route=route,
            release_url=release_url,
        )
    if cmp_ >= 0:
        return make_item(
            kind,
            key_name,
            file_path,
            status=S.CURRENT,
            severity=SEV.OK,
            current=installed,
            latest=up.version,
            route=route,
            release_url=release_url,
        )
    verdict = judge_behind(
        ctx,
        f"{kind.value}:{key_name}",
        installed=installed,
        latest=up.version,
        newer_since=up.since,
    )
    return make_item(
        kind,
        key_name,
        file_path,
        status=S.OUTDATED,
        severity=verdict.severity,
        current=installed,
        latest=up.version,
        note=verdict.note,
        fix=fix,
        behind_days=verdict.behind_days,
        major=verdict.major,
        route=route,
        release_url=release_url,
    )


def _parallel[T](jobs: Sequence[Callable[[], T]]) -> list[T]:
    if not jobs:
        return []
    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        return list(pool.map(lambda j: j(), jobs))


# ---------------------------------------------------------------- Claude


def _installed_claude(ctx: Ctx) -> tuple[Path, dict[str, list[dict[str, Any]]]]:
    path = ctx.home / ".claude" / "plugins" / "installed_plugins.json"
    doc = _read_json(path)
    plugins = doc.get("plugins") if isinstance(doc, dict) else None
    if not isinstance(plugins, dict):
        if path.exists():
            raise RouteFailure(f"file:{path.name}", "inventory unreadable or malformed")
        return path, {}
    return path, plugins


def _known_marketplaces(ctx: Ctx) -> tuple[Path, dict[str, dict[str, Any]]]:
    path = ctx.home / ".claude" / "plugins" / "known_marketplaces.json"
    doc = _read_json(path)
    if not isinstance(doc, dict):
        if path.exists():
            raise RouteFailure(f"file:{path.name}", "registry unreadable or malformed")
        return path, {}
    return path, doc


def audit_claude_plugins(ctx: Ctx) -> list[AuditItem]:
    """User-scope Claude plugins against the marketplace's default-branch manifest."""
    if ctx.offline:
        return []
    try:
        inst_path, installed = _installed_claude(ctx)
    except RouteFailure as exc:
        return [
            failure_item(
                K.CLAUDE_PLUGIN,
                "installed_plugins.json",
                "~/.claude/plugins/installed_plugins.json",
                exc,
            )
        ]
    try:
        _, known = _known_marketplaces(ctx)
    except RouteFailure as exc:
        return [
            failure_item(
                K.CLAUDE_PLUGIN,
                "known_marketplaces.json",
                "~/.claude/plugins/known_marketplaces.json",
                exc,
            )
        ]
    fp = str(inst_path)
    catalogs: dict[str, Any] = {}

    def catalog(mp: str, repo: str) -> list[dict[str, Any]]:
        # The local clone only maps plugin name -> source directory (stable); versions and
        # change dates always come from upstream. Large catalogs (>1 MiB) cannot be read
        # through the GitHub contents API, which is why the clone is used.
        if mp not in catalogs:
            loc = (known.get(mp) or {}).get("installLocation")
            doc = _read_json(Path(str(loc)) / ".claude-plugin" / "marketplace.json")
            plugins = doc.get("plugins") if isinstance(doc, dict) else None
            catalogs[mp] = plugins if isinstance(plugins, list) else []
        return catalogs[mp]

    # Warm each marketplace catalog once, serially, so workers share the result.
    jobs: list[Callable[[], AuditItem]] = []
    items: list[AuditItem] = []
    for pid, entries in sorted(installed.items()):
        name, _, mp = pid.rpartition("@")
        if not name or mp == "builtin":
            continue
        user = next((e for e in entries if e.get("scope") == "user"), None)
        if user is None:
            continue
        if mp not in known:
            if mp != "anthropic-plugin-directory":  # Claude-managed catalog
                items.append(
                    failure_item(
                        K.CLAUDE_PLUGIN,
                        pid,
                        fp,
                        RouteFailure(
                            f"marketplace:{mp}",
                            "marketplace is not registered; upstream not checkable",
                        ),
                    )
                )
            continue
        src = known[mp].get("source")
        if isinstance(src, dict) and src.get("source") in {"directory", "file"}:
            continue
        repo = github_repo(src)
        fix = (
            f"claude plugin marketplace update {mp} && "
            f"claude plugin update {pid} --scope user"
        )
        if pid in ctx.gated_claude:
            # Tree-reviewed marketplaces must go through the diff gate (docs/plugin-updates.md).
            fix = "mise run plugins:update --apply"

        def job(pid=pid, name=name, mp=mp, repo=repo, user=user, fix=fix) -> AuditItem:
            try:
                if repo is None:
                    raise RouteFailure(
                        f"marketplace:{mp}",
                        "marketplace source is not a GitHub repo; upstream not checkable",
                    )
                entry = next(
                    (p for p in catalog(mp, repo) if p.get("name") == name), None
                )
                if entry is None:
                    # Not in the local clone: try the conventional ./<name> directory.
                    entry = {"name": name, "source": f"./{name}"}
                up = _claude_upstream(ctx, repo, entry)
                graded = _grade_versioned(
                    ctx,
                    K.CLAUDE_PLUGIN,
                    pid,
                    fp,
                    str(user.get("version") or ""),
                    up,
                    fix,
                    installed_at=parse_ts(str(user.get("lastUpdated") or "")),
                    installed_commit=str(user.get("gitCommitSha") or "") or None,
                )
                if pid in ctx.gated_claude and graded.severity != SEV.OK:
                    # plugins:update installs the latest release tag, not the default-branch manifest.
                    graded = graded.model_copy(
                        update={
                            "note": f"{graded.note or ''} (if plugins:update reports nothing to apply, "
                            "the manifest is ahead of the latest release tag: wait for the release)".strip()
                        }
                    )
                return graded
            except RouteFailure as exc:
                return failure_item(K.CLAUDE_PLUGIN, pid, fp, exc)

        jobs.append(job)
    # Prefetch catalogs before fanning out (dict writes are not safe to race).
    for mp in {p.rpartition("@")[2] for p in installed}:
        if mp in known:
            catalog(mp, github_repo(known[mp].get("source")) or "")
    return items + _parallel(jobs)


def _claude_upstream(ctx: Ctx, repo: str, entry: dict[str, Any]) -> Upstream:
    source = entry.get("source")
    catalog_version = str(entry["version"]) if entry.get("version") else None
    if isinstance(source, str):
        return resolve_upstream(
            ctx,
            repo,
            source,
            ".claude-plugin",
            catalog_version=catalog_version,
            catalog_repo=repo,
            plugin_name=str(entry.get("name") or ""),
        )
    if isinstance(source, dict):
        other = github_repo(source)
        if other is None:
            raise RouteFailure(
                f"plugin-source:{entry.get('name')}", "plugin source is not GitHub"
            )
        sub = str(source.get("path") or "")
        ref = source.get("ref")
        return resolve_upstream(
            ctx, other, sub, ".claude-plugin", ref=ref, catalog_version=catalog_version
        )
    raise RouteFailure(
        f"plugin-source:{entry.get('name')}", "unrecognised plugin source"
    )


def audit_claude_project_scope(ctx: Ctx) -> list[AuditItem]:
    """Project- or local-scope Claude installs are forbidden: every copy FAILs."""
    try:
        path, installed = _installed_claude(ctx)
    except RouteFailure as exc:
        return [
            failure_item(
                K.CLAUDE_PLUGIN_PROJECT,
                "installed_plugins.json",
                "~/.claude/plugins/installed_plugins.json",
                exc,
            )
        ]
    items: list[AuditItem] = []
    for pid, entries in sorted(installed.items()):
        if pid.endswith("@builtin"):
            continue
        for e in entries:
            scope = e.get("scope")
            if scope not in {"project", "local"}:
                continue
            where = str(e.get("projectPath") or "")
            uninstall = (
                f"claude plugin uninstall {shlex.quote(pid)} "
                f"--scope {scope} --keep-data"
            )
            fix = f"cd {shlex.quote(where)} && {uninstall}" if where else uninstall
            items.append(
                make_item(
                    K.CLAUDE_PLUGIN_PROJECT,
                    f"{pid} ({where or scope})",
                    str(path),
                    status=S.OUTDATED,
                    severity=SEV.FAIL,
                    current=str(e.get("version") or ""),
                    note=f"{scope}-scope plugin copy is forbidden; plugins live at user scope only",
                    fix=fix,
                    route="file:installed_plugins.json",
                )
            )
    return items


def audit_marketplace_age(ctx: Ctx) -> list[AuditItem]:
    """Marketplace clones that have not refreshed: `claude plugin update` trusts the clone."""
    try:
        path, known = _known_marketplaces(ctx)
    except RouteFailure as exc:
        return [
            failure_item(
                K.MARKETPLACE_AGE,
                "known_marketplaces.json",
                "~/.claude/plugins/known_marketplaces.json",
                exc,
            )
        ]
    items: list[AuditItem] = []
    for mp, meta in sorted(known.items()):
        src = meta.get("source")
        if isinstance(src, dict) and src.get("source") in {"directory", "file"}:
            continue
        refreshed = parse_ts(str(meta.get("lastUpdated") or ""))
        fix = f"claude plugin marketplace update {mp}"
        if refreshed is None:
            items.append(
                make_item(
                    K.MARKETPLACE_AGE,
                    mp,
                    str(path),
                    status=S.UNKNOWN,
                    severity=SEV.WARN,
                    note="lastUpdated missing or unparsable",
                    fix=fix,
                )
            )
            continue
        age = whole_days(refreshed, ctx.now) or 0
        sev = SEV.OK
        if age >= ctx.policy.marketplace_fail_days:
            sev = SEV.FAIL
        elif age >= ctx.policy.marketplace_warn_days:
            sev = SEV.WARN
        entry = ctx.allow.get(f"{K.MARKETPLACE_AGE.value}:{mp}")
        note = (
            f"catalog clone refreshed {age}d ago; `claude plugin update` compares "
            "against this clone (claude-code#25244)"
        )
        if entry is not None and sev is not SEV.OK:
            sev = SEV.OK
            note += f"; allowlisted until {entry.expires.isoformat()}"
        items.append(
            make_item(
                K.MARKETPLACE_AGE,
                mp,
                str(path),
                status=S.CURRENT if sev is SEV.OK else S.OUTDATED,
                severity=sev,
                note=note,
                fix=fix if sev is not SEV.OK else None,
                behind_days=age,
            )
        )
    return items


# ---------------------------------------------------------------- Codex


def _codex_json(ctx: Ctx, argv: list[str], route: str) -> Any:
    proc = ctx.run(argv)
    if proc.returncode != 0:
        raise RouteFailure(
            route, (proc.stderr or proc.stdout).strip()[:200] or "failed"
        )
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise RouteFailure(route, f"unparsable JSON: {exc}") from exc


def audit_codex_marketplaces(ctx: Ctx) -> list[AuditItem]:
    """Git-backed Codex marketplaces: local clone HEAD against the remote default branch."""
    if ctx.offline:
        return []
    fp = "codex plugin marketplace list --json"
    try:
        doc = _codex_json(
            ctx, ["codex", "plugin", "marketplace", "list", "--json"], "cmd:codex"
        )
    except RouteFailure as exc:
        return [failure_item(K.CODEX_MARKETPLACE, "codex", fp, exc)]
    rows = [
        m
        for m in (doc.get("marketplaces") or [])
        if isinstance(m, dict)
        and (m.get("marketplaceSource") or {}).get("sourceType") == "git"
    ]

    def job(m: dict[str, Any]) -> AuditItem:
        name = str(m.get("name"))
        url = str(m["marketplaceSource"].get("source"))
        fix = f"codex plugin marketplace upgrade {name}"
        repo = github_repo(url)
        route = f"git:{name}"
        try:
            local = ctx.run(["git", "-C", str(m.get("root")), "rev-parse", "HEAD"])
            if local.returncode != 0:
                raise RouteFailure("cmd:git", f"{name}: no local clone HEAD")
            local_sha = local.stdout.strip()
            remote = ctx.run(["git", "ls-remote", url, "HEAD"])
            if remote.returncode != 0 or not remote.stdout.strip():
                raise RouteFailure(
                    route,
                    scrub((remote.stderr or "ls-remote failed").strip())[:200],
                )
            remote_sha = remote.stdout.split()[0]
            if remote_sha == local_sha:
                return make_item(
                    K.CODEX_MARKETPLACE,
                    name,
                    fp,
                    status=S.CURRENT,
                    severity=SEV.OK,
                    current=local_sha[:12],
                    latest=remote_sha[:12],
                    route=route,
                )
            since = None
            note = "clone trails the remote default branch"
            if repo:
                try:
                    cmp_ = ctx.gh_json(
                        f"repos/{repo}/compare/{local_sha}...{remote_sha}"
                    )
                    commits = cmp_.get("commits") or []
                    if cmp_.get("ahead_by") == 0 and not commits:
                        return make_item(
                            K.CODEX_MARKETPLACE,
                            name,
                            fp,
                            status=S.CURRENT,
                            severity=SEV.OK,
                            current=local_sha[:12],
                            latest=remote_sha[:12],
                            note="clone is not behind the remote default branch",
                            route=route,
                        )
                    if commits:
                        since = parse_ts(commits[0]["commit"]["committer"]["date"])
                    note = f"{cmp_.get('ahead_by', '?')} commit(s) behind"
                except KeyError, TypeError, AttributeError:
                    pass  # unusable compare payload: no age, still reported behind
            verdict = judge_behind(
                ctx,
                f"{K.CODEX_MARKETPLACE.value}:{name}",
                installed="0",
                latest="0",
                newer_since=since,
                token=remote_sha,
            )
            sev = verdict.severity
            if name in ctx.pinned_marketplaces:
                # Hook-bearing marketplace pinned on purpose: bump the pin, never unpin.
                if sev is SEV.FAIL:
                    sev = SEV.WARN
                fix = (
                    "bump the pinned commit for this marketplace in "
                    "unix/home/.config/mise/assets/reviewer-plugins.json (Renovate), "
                    "then re-sync"
                )
                note += "; pinned marketplace (hook approvals)"
            return make_item(
                K.CODEX_MARKETPLACE,
                name,
                fp,
                status=S.OUTDATED,
                severity=sev,
                current=local_sha[:12],
                latest=remote_sha[:12],
                note=f"{note}; {verdict.note}",
                fix=fix,
                behind_days=verdict.behind_days,
                route=route,
                release_url=f"https://github.com/{repo}" if repo else None,
            )
        except RouteFailure as exc:
            return failure_item(K.CODEX_MARKETPLACE, name, fp, exc)

    return _parallel([lambda m=m: job(m) for m in rows])


def audit_codex_plugins(ctx: Ctx) -> list[AuditItem]:
    """Installed Codex plugins from git marketplaces against upstream manifests; flags project scope."""
    fp = "codex plugin list --json"
    try:
        doc = _codex_json(ctx, ["codex", "plugin", "list", "--json"], "cmd:codex")
    except RouteFailure as exc:
        return [] if ctx.offline else [failure_item(K.CODEX_PLUGIN, "codex", fp, exc)]
    if not isinstance(doc.get("installed"), list):
        return [
            failure_item(
                K.CODEX_PLUGIN,
                "codex",
                fp,
                RouteFailure("cmd:codex", "plugin list has no `installed` array"),
            )
        ]
    items: list[AuditItem] = []
    jobs: list[Callable[[], AuditItem]] = []
    for row in doc["installed"]:
        if not isinstance(row, dict):
            continue
        pid = str(row.get("pluginId"))
        scope = row.get("scope")
        if scope in {"project", "local", "workspace"}:
            where = str(row.get("projectPath") or "")
            items.append(
                make_item(
                    K.CODEX_PLUGIN,
                    f"{pid} ({scope})",
                    fp,
                    status=S.OUTDATED,
                    severity=SEV.FAIL,
                    current=str(row.get("version") or ""),
                    note="project-scope plugin copy is forbidden",
                    fix=(f"cd {shlex.quote(where)} && " if where else "")
                    + f"codex plugin remove {shlex.quote(pid)}",
                )
            )
            continue
        msrc = row.get("marketplaceSource") or {}
        if ctx.offline or msrc.get("sourceType") != "git":
            continue
        repo = github_repo(str(msrc.get("source")))
        if repo is None:
            continue
        name = str(row.get("name"))
        mp = str(row.get("marketplaceName"))
        fix = f"codex plugin marketplace upgrade {mp}"
        if mp in ctx.pinned_marketplaces:
            fix = (
                "bump the pinned commit for this marketplace in "
                "unix/home/.config/mise/assets/reviewer-plugins.json (Renovate), "
                "then re-sync"
            )

        def job(row=row, pid=pid, name=name, repo=repo, mp=mp, fix=fix) -> AuditItem:
            try:
                directory = _codex_plugin_dir(ctx, row, name)
                up = resolve_upstream(ctx, repo, directory, ".codex-plugin")
                return _grade_versioned(
                    ctx, K.CODEX_PLUGIN, pid, fp, str(row.get("version") or ""), up, fix
                )
            except RouteFailure as exc:
                return failure_item(K.CODEX_PLUGIN, pid, fp, exc)

        jobs.append(job)
    return items + _parallel(jobs)


def _codex_plugin_dir(ctx: Ctx, row: dict[str, Any], name: str) -> str:
    """Plugin directory inside the marketplace repo, from the local clone's marketplace.json."""
    parts = Path(str((row.get("source") or {}).get("path") or "")).parts
    # `source.path` is `<...>/marketplaces/<marketplace>/<plugin dir inside the repo>`.
    if "marketplaces" in parts:
        idx = len(parts) - 1 - parts[::-1].index("marketplaces")
        return "/".join(parts[idx + 2 :])
    return ""


# ---------------------------------------------------------------- agy


def _catalog_versions(ctx: Ctx, marketplace: str) -> dict[str, str]:
    doc = ctx.fetch_json(GSTATIC_CATALOGS[marketplace])
    plugins = doc.get("plugins") if isinstance(doc, dict) else doc
    out: dict[str, str] = {}
    for p in plugins or []:
        if isinstance(p, dict) and p.get("name") and p.get("version"):
            out[str(p["name"])] = str(p["version"])
    return out


def audit_agy_plugins(ctx: Ctx) -> list[AuditItem]:
    """agy plugins: gstatic catalog for curated installs, GitHub manifest otherwise."""
    if ctx.offline:
        return []
    fp = "agy plugin list --json"
    try:
        rows = _codex_json(ctx, ["agy", "plugin", "list", "--json"], "cmd:agy")
    except RouteFailure as exc:
        return [failure_item(K.AGY_PLUGIN, "agy", fp, exc)]
    cfg = _read_json(ctx.home / ".gemini" / "config" / "config.json") or {}
    prov = cfg.get("plugins") if isinstance(cfg, dict) else None
    if not isinstance(prov, dict):
        prov = {}
    catalogs: dict[str, dict[str, str] | RouteFailure] = {}
    for mp in GSTATIC_CATALOGS:
        try:
            catalogs[mp] = _catalog_versions(ctx, mp)
        except RouteFailure as exc:
            catalogs[mp] = exc

    def job(row: dict[str, Any]) -> AuditItem | None:
        name = str(row.get("name"))
        version = str(row.get("version") or "")
        fix = f"agy plugin install {name}"
        mp = ((prov.get(name) or {}).get("installedFrom") or {}).get("marketplace")
        try:
            if mp in GSTATIC_CATALOGS:
                cat = catalogs[mp]
                if isinstance(cat, RouteFailure):
                    raise cat
                latest = cat.get(name)
                route = f"http:www.gstatic.com ({mp})"
                if latest is None or not version:
                    raise RouteFailure(route, "plugin or installed version not found")
                fix = f"agy plugin install {name}@{mp}"
                cmp = compare_versions(version, latest)
                if cmp is None:
                    raise RouteFailure(
                        route, f"incomparable versions {version} vs {latest}"
                    )
                if cmp >= 0:
                    return make_item(
                        K.AGY_PLUGIN,
                        name,
                        fp,
                        status=S.CURRENT,
                        severity=SEV.OK,
                        current=version,
                        latest=latest,
                        route=route,
                    )
                verdict = judge_behind(
                    ctx,
                    f"{K.AGY_PLUGIN.value}:{name}",
                    installed=version,
                    latest=latest,
                    newer_since=None,
                )
                return make_item(
                    K.AGY_PLUGIN,
                    name,
                    fp,
                    status=S.OUTDATED,
                    severity=verdict.severity,
                    current=version,
                    latest=latest,
                    note=verdict.note,
                    fix=fix,
                    major=verdict.major,
                    route=route,
                )
            repo = _agy_repo(ctx, row)
            if repo is None or not version:
                raise RouteFailure(
                    f"agy:{name}", "no upstream repository or catalog to check against"
                )
            fix = f"agy plugin install https://github.com/{repo}"
            for mdir in ("", ".antigravity-plugin", ".claude-plugin"):
                up = (
                    resolve_upstream(ctx, repo, "", mdir)
                    if mdir
                    else _agy_root(ctx, repo)
                )
                if up.version:
                    break
            return _grade_versioned(ctx, K.AGY_PLUGIN, name, fp, version, up, fix)
        except RouteFailure as exc:
            return failure_item(K.AGY_PLUGIN, name, fp, exc)

    out = _parallel([lambda r=r: job(r) for r in rows if isinstance(r, dict)])
    return [i for i in out if i is not None]


def _agy_root(ctx: Ctx, repo: str) -> Upstream:
    """Upstream manifest at the repo root (`plugin.json`, no manifest subdirectory)."""
    text = ctx.read_file(repo, "plugin.json")
    version = _manifest_version(text)
    touched = ctx.last_commit(repo, "plugin.json") if text else None
    return Upstream(
        repo,
        "",
        None,
        version,
        touched[0] if touched else None,
        touched[1] if touched else None,
    )


def _agy_repo(ctx: Ctx, row: dict[str, Any]) -> str | None:
    raw = str(row.get("path") or "")
    if not raw or not Path(raw).is_absolute():
        return None
    path = Path(raw)
    if (path / ".git").exists():
        proc = ctx.run(["git", "-C", str(path), "config", "--get", "remote.origin.url"])
        if proc.returncode == 0 and (repo := github_repo(proc.stdout.strip())):
            return repo
    manifest = _read_json(path / "plugin.json") or {}
    repository = manifest.get("repository") if isinstance(manifest, dict) else None
    if isinstance(repository, dict):
        repository = repository.get("url")
    return github_repo(repository) if isinstance(repository, str) else None


# ---------------------------------------------------------------- skills


def audit_skill_lock(ctx: Ctx) -> list[AuditItem]:
    """Upstream skills (`skills check -g`) and the mise skill mirror under ~/.agents/skills."""
    items: list[AuditItem] = []
    fp = str(ctx.home / ".agents" / ".skill-lock.json")
    try:
        proc = ctx.run(["mise", "skills", "ls", "-J"])
        if proc.returncode != 0:
            raise RouteFailure("cmd:mise", f"mise skills ls exited {proc.returncode}")
        rows = json.loads(proc.stdout)
    except RouteFailure as exc:
        items.append(failure_item(K.SKILL_LOCK, "mise skills ls", fp, exc))
        rows = []
    except ValueError as exc:
        items.append(
            failure_item(
                K.SKILL_LOCK, "mise skills ls", fp, RouteFailure("cmd:mise", str(exc))
            )
        )
        rows = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        name, want = row.get("name"), row.get("path")
        if not name or not want:
            continue
        link = ctx.home / ".agents" / "skills" / str(name)
        got = link.resolve() if link.exists() else None
        if got is not None and got == Path(str(want)).resolve():
            continue
        items.append(
            make_item(
                K.SKILL_LOCK,
                f"mise-skill:{name}",
                fp,
                status=S.OUTDATED,
                severity=SEV.WARN,
                current=str(got) if got else None,
                latest=str(want),
                note="skill mirror does not point at the active tool version",
                fix="mise skills sync --global --prune",
            )
        )
    if ctx.offline:
        return items
    try:
        proc = ctx.run(["skills", "check", "-g"])
        text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", proc.stdout or "")
        if proc.returncode != 0 and "Checking skills from source" not in text:
            raise RouteFailure(
                "cmd:skills",
                scrub((proc.stderr or text).strip())[:200],
            )
    except RouteFailure as exc:
        return [*items, failure_item(K.SKILL_LOCK, "skills check -g", fp, exc)]
    failed = [
        ln.strip()
        for ln in text.splitlines() + (proc.stderr or "").splitlines()
        if re.search(r"failed to check|no longer in this download", ln, re.IGNORECASE)
    ]
    for ln in failed:
        items.append(
            failure_item(
                K.SKILL_LOCK,
                "skills check -g",
                fp,
                RouteFailure("cmd:skills", scrub(ln)[:200]),
            )
        )
    if proc.returncode != 0 and not failed and "has an update" not in text:
        items.append(
            failure_item(
                K.SKILL_LOCK,
                "skills check -g",
                fp,
                RouteFailure(
                    "cmd:skills", f"exit {proc.returncode} after partial output"
                ),
            )
        )
    live: set[str] = set()
    for line in text.splitlines():
        m = re.match(r"\s*↑\s+(\S+)\s+has an update", line)
        if not m:
            continue
        live.add(f"{K.SKILL_LOCK.value}:{m.group(1)}")
        if not (ctx.home / ".agents" / "skills" / m.group(1)).exists():
            # The CLI also prints "has an update" for a locked skill missing on disk: local drift, no age clock.
            items.append(
                make_item(
                    K.SKILL_LOCK,
                    m.group(1),
                    fp,
                    status=S.OUTDATED,
                    severity=SEV.WARN,
                    note="locked skill is missing on disk (local drift, not a newer release)",
                    fix="mise run bootstrap:skills",
                    route="cmd:skills",
                )
            )
            continue
        verdict = judge_behind(
            ctx,
            f"{K.SKILL_LOCK.value}:{m.group(1)}",
            installed="0",
            latest="0",
            newer_since=None,
        )
        items.append(
            make_item(
                K.SKILL_LOCK,
                m.group(1),
                fp,
                status=S.OUTDATED,
                severity=verdict.severity,
                note=verdict.note,
                fix="skills update -g",
                route="cmd:skills",
            )
        )
    if ctx.seen is not None and not failed and (proc.returncode == 0 or live):
        ctx.seen.forget_missing(K.SKILL_LOCK.value, live)
    return items


__all__ = [
    "NotFound",
    "audit_agy_plugins",
    "audit_claude_plugins",
    "audit_claude_project_scope",
    "audit_codex_marketplaces",
    "audit_codex_plugins",
    "audit_marketplace_age",
    "audit_skill_lock",
]
