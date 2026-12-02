"""Freshness policy core: thresholds, allowlist, version math, grading, lookup cache.

Pure logic shared by every plugin source kind in `deps_audit.freshness_sources`. Age is
measured from when the newer upstream version appeared, never from install time. Nothing
here installs or updates anything: a finding carries the exact fix command and stops.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Generator, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from dotfiles_py.generated.deps_audit_schema import (
    AuditItem,
    DepsAuditSourceKind,
    DepsAuditStatus,
    FreshnessSeverity,
)
from dotfiles_py.generated.freshness_config_schema import (
    FreshnessAllowlistEntry,
    FreshnessConfig,
    FreshnessPolicy,
)

CONFIG_RELPATH = Path("unix/home/.config/mise/assets/freshness.json")
_HTTP_TIMEOUT_S = 15
_VERSION_RE = re.compile(r"\d+")
_SHA_RE = re.compile(r"[0-9a-f]{7,40}")


class RouteFailure(Exception):
    """A network or CLI lookup failed; `route` names it so the finding can say which."""

    def __init__(self, route: str, message: str) -> None:
        super().__init__(f"{route}: {message}")
        self.route = route
        self.message = message


class NotFound(RouteFailure):
    """The route answered but the object does not exist (HTTP 404)."""


Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


_GIT_REPO_ENV = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
        "GIT_OBJECT_DIRECTORY",
    }
)


def scrub(text: str) -> str:
    """Drop URL userinfo, query strings and fragments from diagnostic text."""
    text = re.sub(r"://[^/@\s]+@", "://", text)
    return re.sub(r"[?#][^\s]*", "", text)


def run_cmd(argv: Sequence[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    """Run *argv* without a shell and without stdin; a missing binary raises RouteFailure.

    Repository-selecting git variables are dropped: inside an hk hook GIT_DIR points at the
    committing repo and would override `git -C <marketplace clone>`.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in _GIT_REPO_ENV
        and not k.startswith(("GIT_CONFIG", "GIT_ALTERNATE", "GIT_NAMESPACE"))
        and k not in {"SSH_ASKPASS", "GIT_ASKPASS"}
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "true"  # no credential prompt: a failed auth WARNs the route
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    try:
        return subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RouteFailure(f"cmd:{argv[0]}", scrub(str(exc))[:200]) from exc


@contextlib.contextmanager
def _locked(path: Path) -> Generator[None]:
    """Exclusive advisory lock around a read-merge-replace of *path* (concurrent hooks)."""
    with open(path.with_name(f"{path.name}.lock"), "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class LookupCache:
    """On-disk JSON cache of successful upstream lookups (failures are never cached)."""

    def __init__(self, path: Path | None, ttl_seconds: int, now: Callable[[], float]):
        self.path = path
        self.ttl = ttl_seconds
        self._now = now
        self._data: dict[str, dict[str, Any]] = {}
        if path is not None:
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._data = loaded
            except OSError, ValueError:
                self._data = {}

    def get(self, key: str) -> tuple[bool, Any]:
        hit = self._data.get(key)
        if (
            isinstance(hit, dict)
            and isinstance(hit.get("at"), (int, float))
            and 0 <= self._now() - float(hit["at"]) < self.ttl
        ):
            return True, hit.get("data")
        return False, None

    def put(self, key: str, data: Any) -> None:
        self._data[key] = {"at": self._now(), "data": data}

    def flush(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with _locked(self.path):
                merged: dict[str, Any] = {}
                try:  # merge concurrent hooks: the fresher lookup wins per key
                    disk = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(disk, dict):
                        merged = disk
                except OSError, ValueError:
                    merged = {}
                for k, v in self._data.items():
                    old = merged.get(k)
                    old_at = old.get("at") if isinstance(old, dict) else None
                    mine_at = v.get("at") if isinstance(v, dict) else None
                    if not isinstance(old_at, (int, float)) or (
                        isinstance(mine_at, (int, float)) and mine_at >= old_at
                    ):
                        merged[k] = v
                tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(merged), encoding="utf-8")
                tmp.replace(self.path)
        except OSError:
            pass


class SeenStore:
    """First time each (item, newer version) pair was observed: a conservative age lower bound.

    Used when upstream gives no reliable date for a version (curated catalogs, skills) or
    when the newest touching commit may be a non-version edit.
    """

    def __init__(self, path: Path | None, now: datetime) -> None:
        self.path = path
        self._now = now
        self._data: dict[str, str] = {}
        self._dirty = False
        self._deleted: set[str] = set()
        if path is not None:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._data = {str(k): str(v) for k, v in raw.items()}
            except OSError, ValueError:
                self._data = {}

    def first_seen(self, key: str, version: str) -> datetime:
        slot = f"{key}|{version}"
        found = parse_ts(self._data.get(slot, ""))
        if found is not None:
            return found
        self._data[slot] = self._now.strftime("%Y-%m-%dT%H:%M:%SZ")
        self._dirty = True
        return self._now

    def forget_missing(self, key_prefix: str, live: set[str]) -> None:
        """Drop observations under *key_prefix* whose item is no longer behind."""
        stale = [
            k
            for k in self._data
            if k.startswith(f"{key_prefix}:") and k.split("|", 1)[0] not in live
        ]
        for k in stale:
            del self._data[k]
            self._deleted.add(k)
            self._dirty = True

    def flush(self) -> None:
        if self.path is None or not self._dirty:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with _locked(self.path):
                merged = dict(self._data)
                try:  # merge concurrent scans: the earliest first-seen wins
                    disk = json.loads(self.path.read_text(encoding="utf-8"))
                except OSError, ValueError:
                    disk = {}
                for k, v in (disk if isinstance(disk, dict) else {}).items():
                    if k in self._deleted:
                        continue
                    mine, theirs = parse_ts(merged.get(k, "")), parse_ts(str(v))
                    if theirs is not None and (mine is None or theirs < mine):
                        merged[str(k)] = str(v)
                tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(merged), encoding="utf-8")
                tmp.replace(self.path)
        except OSError:
            pass


class Ctx:
    """Everything a probe needs; tests inject fakes for `gh_json`, `fetch_json` and `run`."""

    def __init__(
        self,
        policy: FreshnessPolicy,
        allow: dict[str, FreshnessAllowlistEntry],
        now: datetime,
        home: Path,
        offline: bool = False,
        gh_json: Callable[[str], Any] | None = None,
        fetch_json: Callable[[str], Any] | None = None,
        run: Runner = run_cmd,
        seen: SeenStore | None = None,
        pinned_marketplaces: frozenset[str] = frozenset(),
        gated_claude: frozenset[str] = frozenset(),
    ) -> None:
        self.pinned_marketplaces = pinned_marketplaces
        self.gated_claude = gated_claude
        self.seen = seen
        self.policy = policy
        self.allow = allow
        self.now = now
        self.home = home
        self.offline = offline
        self.gh_json: Callable[[str], Any] = gh_json or (lambda _p: None)
        self.fetch_json: Callable[[str], Any] = fetch_json or (lambda _u: None)
        self.run = run

    def read_file(self, repo: str, path: str, ref: str | None = None) -> str | None:
        """Text of *path* in GitHub *repo* at *ref* (default branch); None on 404."""
        api = f"repos/{repo}/contents/{path}".rstrip("/")
        if ref:
            api += f"?ref={ref}"
        try:
            doc = self.gh_json(api)
        except NotFound:
            return None
        if not isinstance(doc, dict) or doc.get("encoding") != "base64":
            return None
        return base64.b64decode(doc.get("content", "")).decode("utf-8", "replace")

    def last_commit(
        self, repo: str, path: str = "", ref: str | None = None
    ) -> tuple[str, datetime] | None:
        """`(sha, committed_at)` of the newest commit touching *path* (whole repo when empty)."""
        api = f"repos/{repo}/commits?per_page=1"
        if path:
            api += f"&path={path}"
        if ref:
            api += f"&sha={ref}"
        rows = self.gh_json(api)
        if not isinstance(rows, list) or not rows:
            return None
        row = rows[0]
        when = parse_ts(
            ((row.get("commit") or {}).get("committer") or {}).get("date", "")
        )
        sha = row.get("sha")
        if not isinstance(sha, str) or when is None:
            return None
        return sha, when


def parse_ts(text: str) -> datetime | None:
    """Parse an ISO-8601 timestamp (with `Z`) to an aware UTC datetime."""
    if not isinstance(text, str) or not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def load_config(repo_root: Path) -> FreshnessConfig:
    """Load and schema-validate the freshness config asset."""
    text = (repo_root / CONFIG_RELPATH).read_text(encoding="utf-8")
    return FreshnessConfig.model_validate_json(text)


def allowlist_problems(cfg: FreshnessConfig, today: date) -> list[tuple[str, str]]:
    """`(entry id, message)` for every invalid or expired allowlist entry (each FAILs)."""
    problems: list[tuple[str, str]] = []
    cap = cfg.policy.allowlist_max_days
    for entry in cfg.allowlist:
        if entry.expires <= entry.added:
            problems.append((entry.id, "expires must be after added"))
        elif (entry.expires - entry.added).days > cap:
            problems.append(
                (entry.id, f"expiry is more than {cap} days after it was added")
            )
        if entry.added > today:
            problems.append(
                (
                    entry.id,
                    f"allowlist entry starts in the future ({entry.added.isoformat()})",
                )
            )
        if entry.expires < today:
            problems.append(
                (
                    entry.id,
                    f"allowlist entry expired {entry.expires.isoformat()}; "
                    f"update the item or renew with fresh evidence ({scrub(entry.upstream_url)})",
                )
            )
    return problems


def active_allowlist(
    cfg: FreshnessConfig, today: date
) -> dict[str, FreshnessAllowlistEntry]:
    """Entries that are valid and unexpired, keyed by item id."""
    bad = {eid for eid, _ in allowlist_problems(cfg, today)}
    return {e.id: e for e in cfg.allowlist if e.id not in bad}


def numeric_version(text: str) -> tuple[int, ...] | None:
    """Dotted numeric tuple of *text*, dropping a leading `v` and a `-<sha>` or `+build` tail."""
    base = text.strip().lstrip("vV").split("+", 1)[0].split("-", 1)[0]
    if not re.fullmatch(r"\d+(\.\d+)*", base):
        return None
    return tuple(int(n) for n in _VERSION_RE.findall(base))


def is_sha_like(text: str) -> bool:
    return (
        bool(_SHA_RE.fullmatch(text.strip().lower())) and numeric_version(text) is None
    )


def compare_versions(installed: str, latest: str) -> int | None:
    """-1 when installed is older, 0 equal, 1 newer; None when either is not comparable."""
    a, b = numeric_version(installed), numeric_version(latest)
    if a is None or b is None:
        return None
    width = max(len(a), len(b))
    a += (0,) * (width - len(a))
    b += (0,) * (width - len(b))
    if a == b:  # a prerelease sorts before its final release
        return _is_prerelease(latest) - _is_prerelease(installed)
    return (a > b) - (a < b)


def _is_prerelease(text: str) -> int:
    tail = text.strip().split("+", 1)[0].partition("-")[2]
    return int(bool(re.match(r"(?i)(alpha|beta|rc|pre|dev|a\d|b\d)", tail)))


def is_major_bump(installed: str, latest: str) -> bool:
    a, b = numeric_version(installed), numeric_version(latest)
    return bool(a and b and b[0] > a[0])


def whole_days(newer_since: datetime | None, now: datetime) -> int | None:
    if newer_since is None:
        return None
    return max(0, (now - newer_since).days)


def grade_age(
    behind_days: int | None, warn_days: int, fail_days: int
) -> FreshnessSeverity:
    """Severity for an item that is behind. Unknown age warns: it cannot be proven young."""
    if behind_days is None:
        return FreshnessSeverity.WARN
    if behind_days >= fail_days:
        return FreshnessSeverity.FAIL
    if behind_days >= warn_days:
        return FreshnessSeverity.WARN
    return FreshnessSeverity.OK


class Verdict:
    __slots__ = ("behind_days", "major", "note", "severity")

    def __init__(
        self,
        severity: FreshnessSeverity,
        behind_days: int | None,
        major: bool,
        note: str,
    ) -> None:
        self.severity = severity
        self.behind_days = behind_days
        self.major = major
        self.note = note


def judge_behind(
    ctx: Ctx,
    key: str,
    *,
    installed: str,
    latest: str,
    newer_since: datetime | None,
    token: str | None = None,
) -> Verdict:
    """Grade an item known to be behind: thresholds, major cap, then the allowlist."""
    observed = (
        ctx.seen.first_seen(key, token or latest) if ctx.seen is not None else None
    )
    anchor = newer_since
    if observed is not None and (anchor is None or observed < anchor):
        anchor = observed
    days = whole_days(anchor, ctx.now)
    sev = grade_age(days, ctx.policy.warn_days, ctx.policy.fail_days)
    major = is_major_bump(installed, latest)
    notes: list[str] = []
    if newer_since is None and observed is not None:
        # No upstream date: the first observation is only a lower bound, so never go green.
        if sev is FreshnessSeverity.OK:
            sev = FreshnessSeverity.WARN
        notes.append(f"upstream date unknown; first seen {days}d ago")
    elif days is None:
        notes.append("age of the newer release unknown")
    else:
        notes.append(f"newer release is {days}d old")
    if major:
        sev = FreshnessSeverity.WARN  # visible at any age, never FAIL
        notes.append("major bump: owner approval required")
    entry = ctx.allow.get(key)
    if entry is not None and sev is not FreshnessSeverity.OK:
        sev = FreshnessSeverity.OK
        notes.append(
            f"allowlisted until {entry.expires.isoformat()} ({scrub(entry.upstream_url)})"
        )
    return Verdict(sev, days, major, "; ".join(notes))


def severity_rank(sev: FreshnessSeverity | None) -> int:
    return {None: 0, FreshnessSeverity.OK: 0, FreshnessSeverity.WARN: 1}.get(sev, 2)


def make_item(
    kind: DepsAuditSourceKind,
    name: str,
    file_path: str,
    *,
    status: DepsAuditStatus,
    severity: FreshnessSeverity,
    current: str | None = None,
    latest: str | None = None,
    note: str | None = None,
    fix: str | None = None,
    behind_days: int | None = None,
    major: bool = False,
    route: str | None = None,
    release_url: str | None = None,
    compare_url: str | None = None,
) -> AuditItem:
    if severity is FreshnessSeverity.OK and status is DepsAuditStatus.OUTDATED:
        status = (
            DepsAuditStatus.PINNED_HELD
        )  # allowlisted: held on purpose, not outdated
    return AuditItem(
        name=name,
        source_kind=kind,
        file_path=file_path,
        os_scope=["macos", "linux"],
        current_version=current,
        latest_version=latest,
        status=status,
        release_url=release_url,
        compare_url=compare_url,
        note=note,
        severity=severity,
        fix_command=fix,
        behind_days=behind_days,
        major_bump=major,
        route=route,
    )


def failure_item(
    kind: DepsAuditSourceKind, name: str, file_path: str, exc: RouteFailure
) -> AuditItem:
    """A lookup failure WARNs and names the route; it is never silently green."""
    return make_item(
        kind,
        name,
        file_path,
        status=DepsAuditStatus.UNKNOWN,
        severity=FreshnessSeverity.WARN,
        note=scrub(f"lookup failed via {exc.route}: {exc.message}"),
        route=exc.route,
    )


def item_key(item: AuditItem) -> str:
    return f"{item.source_kind.value}:{item.name}"


def make_gh_json(run: Runner, cache: LookupCache | None) -> Callable[[str], Any]:
    """`gh api <path>` returning parsed JSON, cached on success, 404 -> NotFound."""

    def gh_json(path: str) -> Any:
        route = f"gh:{path.split('?', 1)[0].split('/contents/', 1)[0]}"
        if cache is not None:
            hit, data = cache.get(f"gh:{path}")
            if hit:
                return data
        proc = run(["gh", "api", path])
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()[:200]
            if "404" in err or "Not Found" in err:
                raise NotFound(route, "HTTP 404")
            raise RouteFailure(route, err or f"gh exited {proc.returncode}")
        try:
            data = json.loads(proc.stdout)
        except ValueError as exc:
            raise RouteFailure(route, f"unparsable JSON: {exc}") from exc
        if cache is not None:
            cache.put(f"gh:{path}", data)
        return data

    return gh_json


def make_fetch_json(cache: LookupCache | None) -> Callable[[str], Any]:
    """HTTPS GET returning parsed JSON, cached on success."""
    import urllib.error
    import urllib.request

    def fetch_json(url: str) -> Any:
        if not url.startswith("https://"):
            raise RouteFailure(f"http:{url[:60]}", "refusing a non-https URL")
        route = "http:" + url.split("/", 3)[2]
        if cache is not None:
            hit, data = cache.get(f"http:{url}")
            if hit:
                return data
        req = urllib.request.Request(
            url, headers={"User-Agent": "dotfiles-v2-freshness/1.0"}
        )
        try:
            with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (OSError, ValueError, urllib.error.URLError) as exc:
            raise RouteFailure(route, str(exc)[:200]) from exc
        if cache is not None:
            cache.put(f"http:{url}", data)
        return data

    return fetch_json


def pinned_codex_marketplaces(repo_root: Path) -> frozenset[str]:
    """Hook-bearing Codex marketplaces pinned by policy (assets/codex/marketplaces.json)."""
    path = repo_root / "unix/home/.config/mise/assets/codex/marketplaces.json"
    try:
        names = json.loads(path.read_text(encoding="utf-8"))["pinned"]["names"]
    except OSError, ValueError, KeyError, TypeError:
        return frozenset()
    return frozenset(str(n) for n in names) if isinstance(names, list) else frozenset()


def gated_claude_marketplaces(repo_root: Path) -> frozenset[str]:
    """`plugin@marketplace` ids that plugins:update tree-reviews (assets/plugins-tracked.json)."""
    path = repo_root / "unix/home/.config/mise/assets/plugins-tracked.json"
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))["plugins"]
        return frozenset(f"{r['plugin']}@{r['marketplace']}" for r in rows)
    except OSError, ValueError, KeyError, TypeError:
        return frozenset()


def build_ctx(
    repo_root: Path,
    *,
    offline: bool = False,
    home: Path | None = None,
    cache_dir: Path | None = None,
    now: datetime | None = None,
    run: Runner = run_cmd,
) -> tuple[Ctx, LookupCache]:
    """Production wiring: config from the repo asset, six-hour (configurable) lookup cache."""
    cfg = load_config(repo_root)
    stamp = now or datetime.now(UTC)
    base = cache_dir or (Path.home() / ".cache" / "dotfiles-v2")
    cache = LookupCache(
        base / "freshness.json",
        cfg.policy.cache_ttl_hours * 3600,
        time.time,
    )
    ctx = Ctx(
        pinned_marketplaces=pinned_codex_marketplaces(repo_root),
        gated_claude=gated_claude_marketplaces(repo_root),
        policy=cfg.policy,
        allow=active_allowlist(cfg, stamp.date()),
        now=stamp,
        home=home or Path.home(),
        offline=offline,
        gh_json=make_gh_json(run, cache),
        fetch_json=make_fetch_json(cache),
        run=run,
        seen=SeenStore(
            Path.home() / ".local" / "state" / "dotfiles-v2" / "freshness-seen.json"
            if cache_dir is None
            else cache_dir / "freshness-seen.json",
            stamp,
        ),
    )
    return ctx, cache


def repo_scope_items(repo_root: Path, today: date | None = None) -> list[AuditItem]:
    """Offline findings: config schema and allowlist hygiene (invalid or expired entries FAIL)."""
    path = str(CONFIG_RELPATH)
    kind = DepsAuditSourceKind.FRESHNESS_ALLOWLIST
    try:
        cfg = load_config(repo_root)
    except (OSError, ValueError) as exc:
        return [
            make_item(
                kind,
                "freshness.json",
                path,
                status=DepsAuditStatus.ERROR,
                severity=FreshnessSeverity.FAIL,
                note=f"cannot load freshness config: {str(exc)[:300]}",
                fix=f"fix {path} against schemas/freshness_config.schema.json",
            )
        ]
    items: list[AuditItem] = []
    pol = cfg.policy
    if pol.warn_days >= pol.fail_days or (
        pol.marketplace_warn_days >= pol.marketplace_fail_days
    ):
        items.append(
            make_item(
                kind,
                "policy",
                path,
                status=DepsAuditStatus.ERROR,
                severity=FreshnessSeverity.FAIL,
                note="warn thresholds must be below fail thresholds",
                fix=f"edit policy in {path}",
            )
        )
    problems = allowlist_problems(cfg, today or datetime.now(UTC).date())
    for eid, msg in problems:
        items.append(
            make_item(
                kind,
                eid,
                path,
                status=DepsAuditStatus.OUTDATED,
                severity=FreshnessSeverity.FAIL,
                note=msg,
                fix=f"update the item, or edit its allowlist entry in {path}",
            )
        )
    if not items:
        items.append(
            make_item(
                kind,
                "freshness.json",
                path,
                status=DepsAuditStatus.CURRENT,
                severity=FreshnessSeverity.OK,
                note=f"{len(cfg.allowlist)} allowlist entr(y/ies), all valid",
            )
        )
    return items


def days_from_now(days: int, now: datetime) -> datetime:
    return now - timedelta(days=days)
