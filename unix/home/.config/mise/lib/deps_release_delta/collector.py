"""Zero-LLM collector: upstream releases newer than the last reviewed one, mapped to repo files.

`collect_release_delta` reads the declarative tool list, lists each tool's releases through
`gh api` (or `--fixture-dir` JSON files), keeps those newer than `last_reviewed`, and records
the breaking-change lines, pull request links, and keyword hits with the repo files that use
each key. Judgment (ranking, adoption) belongs to the `toolchain-update-review` skill.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import re
import subprocess
from collections.abc import Callable, Generator, Sequence
from pathlib import Path
from typing import Any

from dotfiles_py.generated.deps_release_delta_schema import (
    HitSource,
    KeywordHit,
    ReleaseDeltaCounts,
    ReleaseDeltaEntry,
    ReleaseDeltaErrorCode,
    ReleaseDeltaErrorEntry,
    ReleaseDeltaItem,
    ReleaseDeltaResponse,
    ReleaseDeltaReturnCode,
    ReleaseDeltaReturnEntry,
    ReleaseDeltaStatus,
)
from dotfiles_py.generated.release_review_tools_schema import (
    ReleaseReviewTools,
    ReviewedTool,
)
from dotfiles_py.time_ns import now_ns_pair

ASSET = "unix/home/.config/mise/assets/release-review-tools.json"
PER_PAGE = 50
MAX_PAGES = 4  # newest 200 releases; `truncated` flags a window that never reached last_reviewed
MAX_RELEASES = 20  # per tool, newest kept
NOTES_LIMIT = 6000
LINE_LIMIT = 300
MAX_FILES = 8
MAX_HITS = 40  # per release
MAX_BREAKING = 30  # per release
MIN_TOKEN_LEN = 5

# `fetch(repo, page)` returns one page of GitHub release objects, newest first.
Fetcher = Callable[[str, int], list[dict[str, Any]]]
# `grep(keyword, paths, ignore_case)` returns the tracked files containing the keyword.
Grepper = Callable[[str, Sequence[str], bool], list[str]]

_BREAKING_LINE = re.compile(
    r"(?<!no )(?<!no-)(?<!non-)(?<!non )(?<!not )\bbreaking\b|^\s*[-*]\s*(?:\*\*)?(?:removed|deprecated)\b|\(\w+\)!:",
    re.IGNORECASE,
)
_BREAKING_WORD = re.compile(
    r"(?<!no )(?<!no-)(?<!non-)(?<!non )(?<!not )\bbreaking\b", re.IGNORECASE
)
_BASELINE = re.compile(r"v?\d+(?:\.\d+)*")
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_TABLE_RULE = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
_PR_PATH = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
_PR_REF = re.compile(r"(?<![\w/&])#(\d{2,})\b")


class DeltaError(RuntimeError):
    """A per-tool failure (upstream read, pin read) that marks that item `error`."""


def version_tuple(text: str | None) -> tuple[int, ...] | None:
    m = re.search(r"\d+(?:\.\d+)*", text or "")
    return tuple(int(p) for p in m.group(0).split(".")) if m else None


def is_newer(candidate: str, baseline: str) -> bool:
    a, b = version_tuple(candidate), version_tuple(baseline)
    if a is None or b is None:
        return False
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def _clip(text: str, limit: int = LINE_LIMIT) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def breaking_lines(body: str) -> list[str]:
    """Lines under a Breaking heading, plus any line that announces a breaking, removed, or deprecated item."""
    out: list[str] = []
    level: int | None = None  # heading level of the open Breaking section
    in_fence = False
    for raw in body.splitlines():
        if raw.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        h = _HEADING.match(raw)
        if h:
            depth = len(h.group(1))
            if level is not None and depth <= level:
                level = None
            if _BREAKING_WORD.search(h.group(2)):
                level = depth
            continue
        line = raw.strip()
        if not line or _TABLE_RULE.match(line):
            continue
        if level is not None or _BREAKING_LINE.search(line):
            out.append(_clip(line))
        if len(out) >= MAX_BREAKING:
            break
    return out


def breaking_tokens(lines: Sequence[str]) -> list[str]:
    """Config keys named in code spans of breaking lines (`env.mise.*` -> `env.mise`)."""
    seen: dict[str, None] = {}
    for line in lines:
        for span in _CODE_SPAN.findall(line):
            for tok in _TOKEN.findall(span):
                tok = tok.strip(".*-")
                if len(tok) >= MIN_TOKEN_LEN:
                    seen.setdefault(tok)
            plain = span.strip().strip(".*")
            if len(plain) >= MIN_TOKEN_LEN and re.fullmatch(r"[\w.\[\]-]+", plain):
                seen.setdefault(plain)
    return list(seen)


def pr_links(body: str, repo: str) -> list[str]:
    seen: dict[str, None] = {}
    for owner_repo, num in _PR_PATH.findall(body):
        seen.setdefault(f"https://github.com/{owner_repo}/pull/{num}")
    for num in _PR_REF.findall(body):
        seen.setdefault(f"https://github.com/{repo}/pull/{num}")
    return list(seen)


def _git_grep(repo_root: Path) -> Grepper:
    def grep(keyword: str, paths: Sequence[str], ignore_case: bool) -> list[str]:
        cmd = ["git", "-C", str(repo_root), "grep", "-l", "-F"]
        if ignore_case:
            cmd.append("-i")
        cmd += ["-e", keyword, "--", *paths]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        if r.returncode not in (0, 1):
            raise DeltaError(
                f"git grep {keyword!r}: {r.stderr.strip() or r.returncode}"
            )
        return sorted(line for line in r.stdout.splitlines() if line)

    return grep


def _gh_fetch(repo: str, page: int) -> list[dict[str, Any]]:
    r = subprocess.run(
        ["gh", "api", f"repos/{repo}/releases?per_page={PER_PAGE}&page={page}"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if r.returncode != 0:
        raise DeltaError(f"gh api releases {repo}: {r.stderr.strip() or r.returncode}")
    return _release_list(json.loads(r.stdout), repo)


def _release_list(payload: Any, label: str) -> list[dict[str, Any]]:
    if not isinstance(payload, list) or not all(isinstance(x, dict) for x in payload):
        raise DeltaError(f"{label}: expected a JSON array of release objects")
    return payload


def fixture_fetcher(fixture_dir: Path, tool_id: str) -> Fetcher:
    """Serve `<fixture_dir>/<tool id>.json` (a gh release list) as page 1; later pages are empty."""

    def fetch(_repo: str, page: int) -> list[dict[str, Any]]:
        if page > 1:
            return []
        try:
            return _release_list(
                json.loads(
                    (fixture_dir / f"{tool_id}.json").read_text(encoding="utf-8")
                ),
                f"fixture {tool_id}.json",
            )
        except (OSError, ValueError) as exc:
            raise DeltaError(f"fixture {tool_id}.json: {exc}") from exc

    return fetch


def pinned_version(repo_root: Path, tool: ReviewedTool) -> str | None:
    if tool.pin is None:
        return None
    try:
        text = (repo_root / tool.pin.file).read_text(encoding="utf-8")
        m = re.search(tool.pin.pattern, text, re.MULTILINE)
    except (OSError, re.error) as exc:
        raise DeltaError(f"pin {tool.pin.file}: {exc}") from exc
    if not m or not m.groups():
        raise DeltaError(f"pin {tool.pin.file} no longer matches its pattern")
    return m.group(1)


class _KeywordIndex:
    """Memoised keyword -> repo files, so one run greps each key once."""

    def __init__(self, grep: Grepper, paths: Sequence[str]) -> None:
        self._grep, self._paths = grep, tuple(paths)
        self._cache: dict[tuple[str, bool], list[str]] = {}

    def files(self, keyword: str, *, ignore_case: bool) -> list[str]:
        key = (keyword, ignore_case)
        if key not in self._cache:
            self._cache[key] = self._grep(keyword, self._paths, ignore_case)
        return self._cache[key]


def _hit(keyword: str, source: HitSource, line: str, files: list[str]) -> KeywordHit:
    return KeywordHit(
        keyword=keyword,
        source=source,
        line=_clip(line),
        repo_file_count=len(files),
        repo_files=files[:MAX_FILES],
    )


def build_entry(
    rel: dict[str, Any], tool: ReviewedTool, index: _KeywordIndex
) -> ReleaseDeltaEntry:
    body = rel.get("body") or ""
    tag = rel["tag_name"]
    breaking = breaking_lines(body)
    hits: list[KeywordHit] = []
    cleared: list[KeywordHit] = []
    taken: set[tuple[str, str]] = set()
    for tok in breaking_tokens(breaking):
        line = next(ln for ln in breaking if tok in ln)
        files = index.files(tok, ignore_case=False)
        (hits if files else cleared).append(
            _hit(tok, HitSource.BREAKING_TOKEN, line, files)
        )
        taken.add((tok, "b"))
    lines = [ln for ln in body.splitlines() if ln.strip()]
    for kw in tool.keywords:
        low = kw.lower()
        line = next((ln for ln in lines if low in ln.lower()), None)
        if line is not None and (kw, "b") not in taken:
            hits.append(
                _hit(kw, HitSource.KEYWORD, line, index.files(kw, ignore_case=True))
            )
    return ReleaseDeltaEntry(
        tag=tag,
        version=_tag_version(tag, tool),
        url=rel.get("html_url") or f"https://github.com/{tool.repo}/releases/tag/{tag}",
        published_at=rel.get("published_at"),
        breaking=breaking,
        pr_links=pr_links(body, tool.repo),
        keyword_hits=(hits + cleared)[
            :MAX_HITS
        ],  # used breaking keys, keywords, then cleared keys
        notes=body[:NOTES_LIMIT],
        notes_truncated=len(body) > NOTES_LIMIT,
    )


def _tag_version(tag: str, tool: ReviewedTool) -> str:
    stripped = tag[len(tool.tag_prefix) :] if tool.tag_prefix else tag
    v = version_tuple(stripped)
    return ".".join(map(str, v)) if v else stripped


def _eligible(
    rel: dict[str, Any], tool: ReviewedTool, *, include_prerelease: bool
) -> bool:
    tag = rel.get("tag_name") or ""
    if rel.get("draft") or (rel.get("prerelease") and not include_prerelease):
        return False
    if tool.tag_prefix and not tag.startswith(tool.tag_prefix):
        return False
    return version_tuple(tag[len(tool.tag_prefix or "") :]) is not None


def collect_tool(
    repo_root: Path,
    tool: ReviewedTool,
    *,
    baseline: str,
    fetch: Fetcher,
    grep: Grepper,
    include_prerelease: bool = False,
) -> ReleaseDeltaItem:
    if not _BASELINE.fullmatch(baseline.strip()):
        raise DeltaError(f"baseline {baseline!r} is not a version")
    pinned = pinned_version(repo_root, tool)
    stable: list[dict[str, Any]] = []
    reached = False
    quiet_pages = 0  # consecutive eligible pages with nothing newer
    for page in range(1, MAX_PAGES + 1):
        batch = fetch(tool.repo, page)
        newer_on_page = False
        eligible_on_page = False
        baseline_seen = False
        for rel in batch:
            if _eligible(rel, tool, include_prerelease=include_prerelease):
                stable.append(rel)
                eligible_on_page = True
                ver = _tag_version(rel["tag_name"], tool)
                if is_newer(ver, baseline):
                    newer_on_page = True
                elif not is_newer(baseline, ver):
                    baseline_seen = True
        # GitHub orders by creation date, not version. The scan is complete on
        # the last (short) page, or once the baseline release itself is on a
        # page: every release created after it sits on this or an earlier page.
        # Two quiet pages in a row without the baseline stop the scan but leave
        # it unproven (truncated), so a run of backports cannot pass as complete.
        if eligible_on_page and not newer_on_page:
            quiet_pages += 1
        elif newer_on_page:
            quiet_pages = 0
        if len(batch) < PER_PAGE or baseline_seen:
            reached = True
            break
        if quiet_pages >= 2:
            break
    versions = [(_tag_version(r["tag_name"], tool), r) for r in stable]
    latest = None
    for ver, _ in versions:
        if latest is None or is_newer(ver, latest):
            latest = ver
    newer = sorted(
        (vr for vr in versions if is_newer(vr[0], baseline)),
        key=lambda vr: version_tuple(vr[0]) or (),
    )
    capped = len(newer) > MAX_RELEASES
    newer = newer[-MAX_RELEASES:]
    index = _KeywordIndex(grep, tool.grep_paths)
    entries = [build_entry(rel, tool, index) for _, rel in newer]
    return ReleaseDeltaItem(
        id=tool.id,
        repo=tool.repo,
        status=ReleaseDeltaStatus.DELTA if entries else ReleaseDeltaStatus.CURRENT,
        last_reviewed=baseline,
        pinned=pinned,
        latest=latest,
        needs_bump=bool(pinned and latest and is_newer(latest, pinned)),
        truncated=capped or not reached,
        releases=entries,
    )


def load_tools(repo_root: Path) -> ReleaseReviewTools:
    return ReleaseReviewTools.model_validate_json(
        (repo_root / ASSET).read_text(encoding="utf-8")
    )


def mark_reviewed(repo_root: Path, newest: dict[str, str]) -> None:
    """Persist `last_reviewed` for the given tool ids, byte-preserving everything else."""
    path = repo_root / ASSET
    with _asset_lock(path):
        _rewrite_last_reviewed(path, newest)


@contextlib.contextmanager
def _asset_lock(path: Path) -> Generator[None]:
    """Serialise concurrent --mark-reviewed runs so none writes a stale copy."""
    with open(path.with_suffix(".json.lock"), "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _rewrite_last_reviewed(path: Path, newest: dict[str, str]) -> None:
    text = path.read_text(encoding="utf-8")
    for tool_id, version in newest.items():
        pattern = re.compile(
            r'("id":\s*"'
            + re.escape(tool_id)
            + r'"[^{}]*?"last_reviewed":\s*")[^"]*(")'
        )
        text, count = pattern.subn(
            lambda m, v=version: m.group(1) + v + m.group(2), text
        )
        if count != 1:
            raise DeltaError(f"asset has no last_reviewed to update for {tool_id}")
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _error_item(tool: ReviewedTool, baseline: str, message: str) -> ReleaseDeltaItem:
    return ReleaseDeltaItem(
        id=tool.id,
        repo=tool.repo,
        status=ReleaseDeltaStatus.ERROR,
        last_reviewed=baseline,
        pinned=None,
        latest=None,
        needs_bump=False,
        truncated=False,
        releases=[],
        error=message,
    )


def collect_release_delta(
    repo_root: Path,
    *,
    tool_ids: Sequence[str] | None = None,
    from_version: str | None = None,
    fixture_dir: Path | None = None,
    include_prerelease: bool = False,
    fetch: Fetcher | None = None,
    grep: Grepper | None = None,
) -> ReleaseDeltaResponse:
    root = repo_root.resolve()
    errors: list[ReleaseDeltaErrorEntry] = []
    items: list[ReleaseDeltaItem] = []
    try:
        tools = load_tools(root).tools
    except (OSError, ValueError) as exc:
        errors.append(
            ReleaseDeltaErrorEntry(
                code=ReleaseDeltaErrorCode.ERR_ASSET_PARSE, message=str(exc)
            )
        )
        tools = []
    wanted = set(tool_ids or ())
    unknown = wanted - {t.id for t in tools}
    if unknown and tools:
        errors.append(
            ReleaseDeltaErrorEntry(
                code=ReleaseDeltaErrorCode.ERR_INVALID_INPUT,
                message=f"unknown tool id(s): {', '.join(sorted(unknown))}",
            )
        )
        tools = []
    grepper = grep or _git_grep(root)
    for tool in tools:
        if wanted and tool.id not in wanted:
            continue
        baseline = from_version or tool.last_reviewed
        fetcher = fetch or (
            fixture_fetcher(fixture_dir, tool.id) if fixture_dir else _gh_fetch
        )
        try:
            items.append(
                collect_tool(
                    root,
                    tool,
                    baseline=baseline,
                    fetch=fetcher,
                    grep=grepper,
                    include_prerelease=include_prerelease,
                )
            )
        except (
            DeltaError,
            OSError,
            subprocess.SubprocessError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
        ) as exc:
            items.append(_error_item(tool, baseline, str(exc)))
            errors.append(
                ReleaseDeltaErrorEntry(
                    code=ReleaseDeltaErrorCode.ERR_UPSTREAM_FETCH,
                    message=f"{tool.id}: {exc}",
                )
            )
    return _response(
        root, items, errors, offline=fixture_dir is not None or fetch is not None
    )


def _response(
    root: Path,
    items: list[ReleaseDeltaItem],
    errors: list[ReleaseDeltaErrorEntry],
    *,
    offline: bool,
) -> ReleaseDeltaResponse:
    ts, ns = now_ns_pair()
    with_delta = [i for i in items if i.releases]
    if errors:
        rc, ret = 2, ReleaseDeltaReturnCode.RET_ERROR
    elif with_delta:
        rc, ret = 0, ReleaseDeltaReturnCode.RET_DELTA
    else:
        rc, ret = 0, ReleaseDeltaReturnCode.RET_OK
    return ReleaseDeltaResponse(
        command="deps:release-delta",
        repo_root=str(root),
        offline=offline,
        rc=rc,
        summary=ReleaseDeltaCounts(
            tools=len(items),
            with_delta=len(with_delta),
            releases=sum(len(i.releases) for i in items),
            breaking_lines=sum(len(r.breaking) for i in items for r in i.releases),
            errors_count=len(errors),
        ),
        items=items,
        timestamp=ts,
        timestamp_unix_ns=ns,
        errors=errors,
        returns=[ReleaseDeltaReturnEntry(code=ret)],
    )
