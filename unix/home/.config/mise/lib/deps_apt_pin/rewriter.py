"""Debian version comparison, strict exact-pin parsing, and atomic TOML rewriting."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from filelock import FileLock
from filelock import Timeout as FileLockTimeout

from dotfiles_py.generated.deps_apt_pin_schema import (
    AptArch,
    AptPinAction,
    AptPinItem,
    AptPinSpan,
    AptPinStatus,
)

APT_ARCH_TO_MISE_OS: dict[str, str] = {
    "amd64": "linux/x64",
    "arm64": "linux/arm64",
}

_APT_MAX_EPOCH = 2147483647
_APT_PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]+$")
_APT_KEY_RE = re.compile(r"^apt:([a-z0-9][a-z0-9+.-]+)(?::(amd64|arm64))?$")
_UPSTREAM_RE = re.compile(r"^[0-9][A-Za-z0-9.+~:-]*$")
_REVISION_RE = re.compile(r"^[A-Za-z0-9.+~]+$")

_PLAIN_LINE_RE = re.compile(
    r"""^(?P<indent>[ \t]*)(?P<kq>["'])(?P<raw_key>apt:[^"'\r\n]+)(?P=kq)[ \t]*=[ \t]*(?P<vq>["'])(?P<ver>[^"'\r\n]*)(?P=vq)[ \t]*(?P<comment>#[^\r\n]*)?$"""
)
_TABLE_LINE_RE = re.compile(
    r"""^(?P<indent>[ \t]*)(?P<kq>["'])(?P<raw_key>apt:[^"'\r\n]+)(?P=kq)[ \t]*=[ \t]*\{(?P<body>[^\r\n}]*)\}[ \t]*(?P<comment>#[^\r\n]*)?$"""
)


class AptPinConfigError(ValueError):
    """Raised when a container mise config declares malformed or unsupported apt pins."""


class AptPinDowngradeError(ValueError):
    """Raised when a candidate version would downgrade an existing exact pin."""


def parse_apt_pin_key(raw_key: str) -> tuple[str, AptArch | None]:
    """Validate and split `'apt:<pkg>'` or `'apt:<pkg>:<arch>'` into `(pkg, arch)`."""
    match = _APT_KEY_RE.fullmatch(raw_key.strip())
    if match is None:
        msg = (
            f"invalid apt package key {raw_key!r}; expected "
            "'apt:<pkg>' or 'apt:<pkg>:(amd64|arm64)'"
        )
        raise AptPinConfigError(msg)
    pkg, raw_arch = match.group(1), match.group(2)
    return pkg, (AptArch(raw_arch) if raw_arch is not None else None)


def is_exact_deb_version(ver: str) -> bool:
    """Return True iff *ver* is a strict Debian Policy §5.6.12 exact version string."""
    if not isinstance(ver, str) or not ver:
        return False
    if ver.lower() == "latest":
        return False
    if any(ch.isspace() for ch in ver):
        return False

    epoch_part, sep, rest = ver.partition(":")
    if sep:
        if not epoch_part or not (epoch_part.isascii() and epoch_part.isdigit()):
            return False
        norm_epoch = epoch_part.lstrip("0") or "0"
        if len(norm_epoch) > 10 or int(norm_epoch) > _APT_MAX_EPOCH:
            return False
    else:
        rest = ver

    if not rest:
        return False

    upstream, rev_sep, revision = rest.rpartition("-")
    if rev_sep:
        if not revision or _REVISION_RE.fullmatch(revision) is None:
            return False
    else:
        upstream = rest

    if _UPSTREAM_RE.fullmatch(upstream) is None:
        return False
    return not (not sep and ":" in upstream)


def _dpkg_order(ch: str) -> int:
    if not ch or (ch.isascii() and ch.isdigit()):
        return 0
    if ch.isascii() and ch.isalpha():
        return ord(ch)
    if ch == "~":
        return -1
    return ord(ch) + 256


def _verrevcmp(a: str, b: str) -> int:
    """Compare two Debian version components using dpkg's verrevcmp algorithm."""
    i = 0
    j = 0
    la = len(a)
    lb = len(b)
    while i < la or j < lb:
        while (i < la and not (a[i].isascii() and a[i].isdigit())) or (
            j < lb and not (b[j].isascii() and b[j].isdigit())
        ):
            ac = _dpkg_order(a[i] if i < la else "")
            bc = _dpkg_order(b[j] if j < lb else "")
            if ac != bc:
                return ac - bc
            i += 1
            j += 1
        while i < la and a[i] == "0":
            i += 1
        while j < lb and b[j] == "0":
            j += 1
        first_diff = 0
        while (
            i < la
            and a[i].isascii()
            and a[i].isdigit()
            and j < lb
            and b[j].isascii()
            and b[j].isdigit()
        ):
            if not first_diff:
                first_diff = ord(a[i]) - ord(b[j])
            i += 1
            j += 1
        if i < la and a[i].isascii() and a[i].isdigit():
            return 1
        if j < lb and b[j].isascii() and b[j].isdigit():
            return -1
        if first_diff:
            return first_diff
    return 0


def _split_deb_version(ver: str) -> tuple[int, str, str]:
    epoch_str, sep, rest = ver.partition(":")
    if sep:
        norm_epoch = epoch_str.lstrip("0") or "0"
        if not (epoch_str.isascii() and epoch_str.isdigit()) or len(norm_epoch) > 10:
            msg = f"invalid dpkg epoch in version {ver!r}"
            raise ValueError(msg)
        epoch = int(norm_epoch)
        if epoch > _APT_MAX_EPOCH:
            msg = f"dpkg epoch exceeds max ({_APT_MAX_EPOCH}) in version {ver!r}"
            raise ValueError(msg)
    else:
        epoch = 0
        rest = ver
    upstream, rev_sep, revision = rest.rpartition("-")
    if not rev_sep:
        return epoch, rest, ""
    return epoch, upstream, revision


def dpkg_compare(a: str, b: str) -> int:
    """Return negative, 0, or positive as Debian version *a* sorts before/equal/after *b*."""
    if a == b:
        return 0
    ea, ua, ra = _split_deb_version(a)
    eb, ub, rb = _split_deb_version(b)
    if ea != eb:
        return -1 if ea < eb else 1
    cmp_u = _verrevcmp(ua, ub)
    if cmp_u:
        return -1 if cmp_u < 0 else 1
    cmp_r = _verrevcmp(ra, rb)
    if cmp_r:
        return -1 if cmp_r < 0 else 1
    return 0


def _update_toml_scan_state(
    line: str, active_quote: str | None, bracket_depth: int
) -> tuple[str | None, int]:
    """Track unescaped multiline quotes (`\"\"\"` / `'''`) and array `[...]` depth across lines."""
    i = 0
    n = len(line)
    in_single_quote = False
    in_double_quote = False
    while i < n:
        ch = line[i]
        if active_quote == '"""':
            if ch == "\\":
                i += 2
                continue
            if line.startswith('"""', i):
                active_quote = None
                i += 3
                continue
            i += 1
            continue
        if active_quote == "'''":
            if line.startswith("'''", i):
                active_quote = None
                i += 3
                continue
            i += 1
            continue
        if in_double_quote:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_double_quote = False
            i += 1
            continue
        if in_single_quote:
            if ch == "'":
                in_single_quote = False
            i += 1
            continue
        if ch == "#":
            break
        if line.startswith('"""', i):
            active_quote = '"""'
            i += 3
            continue
        if line.startswith("'''", i):
            active_quote = "'''"
            i += 3
            continue
        if ch == '"':
            in_double_quote = True
        elif ch == "'":
            in_single_quote = True
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]" and bracket_depth > 0:
            bracket_depth -= 1
        i += 1
    return active_quote, bracket_depth


def _parse_toml_table_header(line: str) -> str | None:
    """Return `'bootstrap.packages'` for `[bootstrap.packages]`, `''` for other headers, else `None`."""
    if not line.lstrip(" \t").startswith("["):
        return None
    try:
        parsed_hdr = tomllib.loads(line)
    except tomllib.TOMLDecodeError:
        return None
    if not isinstance(parsed_hdr, dict) or not parsed_hdr:
        return None
    if parsed_hdr == {"bootstrap": {"packages": {}}}:
        return "bootstrap.packages"
    return ""


def parse_config_apt_pins(text: str, rel_path: str) -> list[AptPinSpan]:
    """Parse single-line `apt:*` declarations under `[bootstrap.packages]` cleanly."""
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        msg = f"{rel_path}: invalid TOML: {exc}"
        raise AptPinConfigError(msg) from exc

    bootstrap = parsed.get("bootstrap")
    if bootstrap is None:
        return []
    if not isinstance(bootstrap, dict):
        msg = f"{rel_path}: [bootstrap] must be a table"
        raise AptPinConfigError(msg)
    packages = bootstrap.get("packages")
    if packages is None:
        return []
    if not isinstance(packages, dict):
        msg = f"{rel_path}: [bootstrap.packages] must be a table"
        raise AptPinConfigError(msg)

    apt_truth: dict[str, Any] = {
        str(k): v for k, v in packages.items() if str(k).startswith("apt:")
    }
    if not apt_truth:
        return []

    spans: list[AptPinSpan] = []
    seen_keys: set[str] = set()
    active_quote: str | None = None
    bracket_depth = 0
    section = ""
    lines = text.splitlines()

    for idx, line in enumerate(lines):
        if active_quote is not None:
            active_quote, bracket_depth = _update_toml_scan_state(
                line, active_quote, bracket_depth
            )
            continue

        if bracket_depth == 0:
            hdr_section = _parse_toml_table_header(line)
            if hdr_section is not None:
                section = hdr_section
                continue

        if section == "bootstrap.packages":
            plain_m = _PLAIN_LINE_RE.match(line)
            table_m = _TABLE_LINE_RE.match(line) if plain_m is None else None
            match = plain_m or table_m
            if match is not None:
                raw_key = match.group("raw_key")
                if raw_key in seen_keys:
                    msg = f"{rel_path}:{idx + 1}: duplicate apt pin declaration for {raw_key!r}"
                    raise AptPinConfigError(msg)
                if raw_key in apt_truth:
                    pkg, arch = parse_apt_pin_key(raw_key)
                    truth_val = apt_truth[raw_key]
                    if plain_m is not None:
                        if not isinstance(truth_val, str):
                            msg = f"{rel_path}:{idx + 1}: expected string value for {raw_key!r}"
                            raise AptPinConfigError(msg)
                        spans.append(
                            AptPinSpan(
                                package=pkg,
                                arch=arch,
                                raw_key=raw_key,
                                version=truth_val,
                                os_filter=None,
                                is_table=False,
                                line_index=idx,
                                indent=match.group("indent"),
                            )
                        )
                    else:
                        if not isinstance(truth_val, dict):
                            msg = f"{rel_path}:{idx + 1}: expected inline table for {raw_key!r}"
                            raise AptPinConfigError(msg)
                        extra_keys = set(truth_val) - {"version", "os"}
                        if extra_keys:
                            msg = (
                                f"{rel_path}:{idx + 1}: unsupported fields "
                                f"{sorted(extra_keys)} on {raw_key!r}"
                            )
                            raise AptPinConfigError(msg)
                        raw_ver = truth_val.get("version", "latest")
                        if not isinstance(raw_ver, str):
                            msg = f"{rel_path}:{idx + 1}: `version` for {raw_key!r} must be a string"
                            raise AptPinConfigError(msg)
                        raw_os = truth_val.get("os")
                        os_str: str | None = None
                        if raw_os is not None:
                            if isinstance(raw_os, str):
                                os_str = raw_os
                            elif (
                                isinstance(raw_os, list)
                                and len(raw_os) == 1
                                and isinstance(raw_os[0], str)
                            ):
                                os_str = raw_os[0]
                            else:
                                msg = f"{rel_path}:{idx + 1}: unsupported multi-value `os` on {raw_key!r}"
                                raise AptPinConfigError(msg)
                        if arch is not None:
                            expected_os = APT_ARCH_TO_MISE_OS[arch.value]
                            if os_str != expected_os:
                                msg = (
                                    f"{rel_path}:{idx + 1}: arch-qualified {raw_key!r} "
                                    f"must set os = {expected_os!r} (got {os_str!r})"
                                )
                                raise AptPinConfigError(msg)
                        elif os_str is not None:
                            msg = (
                                f"{rel_path}:{idx + 1}: unqualified {raw_key!r} cannot carry an `os` "
                                f"filter ({os_str!r}); use arch-qualified `{raw_key}:amd64` / `{raw_key}:arm64`"
                            )
                            raise AptPinConfigError(msg)
                        spans.append(
                            AptPinSpan(
                                package=pkg,
                                arch=arch,
                                raw_key=raw_key,
                                version=raw_ver,
                                os_filter=os_str,
                                is_table=True,
                                line_index=idx,
                                indent=match.group("indent"),
                            )
                        )
                    seen_keys.add(raw_key)

        active_quote, bracket_depth = _update_toml_scan_state(
            line, active_quote, bracket_depth
        )

    missing = set(apt_truth) - seen_keys
    if missing:
        msg = (
            f"{rel_path}: unsupported apt pin syntax for {sorted(missing)}; "
            'use single-line `"apt:<pkg>" = "<ver>"` or `"apt:<pkg>:<arch>" = { version = "...", os = "..." }` under `[bootstrap.packages]`'
        )
        raise AptPinConfigError(msg)

    by_pkg: dict[str, set[str | None]] = {}
    for span in spans:
        arch_key = span.arch.value if span.arch is not None else None
        by_pkg.setdefault(span.package, set()).add(arch_key)
    for pkg, arches in by_pkg.items():
        if None in arches and len(arches) > 1:
            msg = f"{rel_path}: package {pkg!r} mixes plain `apt:{pkg}` and arch-qualified entries"
            raise AptPinConfigError(msg)

    return spans


def _format_plain_line(indent: str, pkg: str, version: str) -> str:
    return f'{indent}"apt:{pkg}" = "{version}"'


def _format_arch_line(indent: str, pkg: str, arch: str, version: str) -> str:
    os_val = APT_ARCH_TO_MISE_OS[arch]
    return f'{indent}"apt:{pkg}:{arch}" = {{ version = "{version}", os = "{os_val}" }}'


_CONFIG_LOCK_TIMEOUT_S = 5.0


def _config_lock_path(path: Path) -> Path:
    digest = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"dotfiles-apt-pin-{digest}.lock"


def _atomic_write(
    path: Path,
    content: str,
    *,
    expected_raw_text: str | None = None,
) -> None:
    """Write *content* atomically via sibling temp file, preserving file mode."""
    mode = path.stat().st_mode & 0o7777
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        os.chmod(tmp_path, mode)
        if (
            expected_raw_text is not None
            and read_text_preserve_newlines(path) != expected_raw_text
        ):
            msg = f"{path.name}: file modified concurrently before atomic replace; aborting write"
            raise AptPinConfigError(msg)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def read_text_preserve_newlines(path: Path) -> str:
    """Read UTF-8 text without normalizing CRLF line endings."""
    with path.open("r", encoding="utf-8", newline="") as handle:
        return handle.read()


def _line_comment(line: str) -> str:
    """Extract trailing `# ...` comment outside TOML quotes."""
    quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if quote == '"' and ch == "\\":
            escaped = True
            continue
        if ch in {'"', "'"}:
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
        elif ch == "#" and quote is None:
            return line[idx:]
    return ""


def _combine_comments(primary: str, secondary: str) -> str:
    if not primary:
        return secondary
    if not secondary or primary.strip() == secondary.strip():
        return primary
    body2 = secondary.lstrip("#").strip()
    return f"{primary}; {body2}" if body2 else primary


def _with_comment(rendered: str, comment: str) -> str:
    return f"{rendered}  {comment}" if comment else rendered


def _check_not_downgrade(
    pkg: str,
    arch: str,
    current_ver: str | None,
    candidate_ver: str,
    *,
    allow_downgrade: bool,
) -> None:
    if allow_downgrade or current_ver is None or not is_exact_deb_version(current_ver):
        return
    if dpkg_compare(candidate_ver, current_ver) < 0:
        msg = (
            f"{pkg} ({arch}): candidate {candidate_ver} is older than current "
            f"exact pin {current_ver}; pass --allow-downgrade to override"
        )
        raise AptPinDowngradeError(msg)


def plan_and_rewrite_file(
    path: Path,
    rel_path: str,
    candidates: Mapping[str, Mapping[str, str]],
    *,
    package_filter: set[str] | None = None,
    check_only: bool = False,
    allow_downgrade: bool = False,
    expected_raw_text: str | None = None,
) -> tuple[list[AptPinItem], bool]:
    """Evaluate all matching apt pins in *path*, optionally rewrite atomically, and return `(items, modified)`."""
    raw_text = (
        expected_raw_text
        if expected_raw_text is not None
        else read_text_preserve_newlines(path)
    )
    spans = parse_config_apt_pins(raw_text, rel_path)
    if not spans:
        return [], False

    grouped: dict[str, list[AptPinSpan]] = {}
    for span in spans:
        if package_filter is not None and span.package not in package_filter:
            continue
        grouped.setdefault(span.package, []).append(span)

    if not grouped:
        return [], False

    newline = "\r\n" if "\r\n" in raw_text else "\n"
    ends_with_nl = raw_text.endswith("\n")
    lines = raw_text.splitlines()

    replacements: dict[int, list[str]] = {}
    items: list[AptPinItem] = []

    for pkg, pkg_spans in grouped.items():
        by_arch: dict[str | None, AptPinSpan] = {
            (s.arch.value if s.arch is not None else None): s for s in pkg_spans
        }
        plain_span = by_arch.get(None)
        amd64_span = by_arch.get("amd64")
        arm64_span = by_arch.get("arm64")

        cur_amd64 = (
            plain_span.version
            if plain_span is not None
            else (amd64_span.version if amd64_span is not None else None)
        )
        cur_arm64 = (
            plain_span.version
            if plain_span is not None
            else (arm64_span.version if arm64_span is not None else None)
        )

        cand_amd64 = (
            candidates.get("amd64", {}).get(pkg) if cur_amd64 is not None else None
        )
        cand_arm64 = (
            candidates.get("arm64", {}).get(pkg) if cur_arm64 is not None else None
        )

        if cur_amd64 is not None and (
            not cand_amd64 or not is_exact_deb_version(cand_amd64)
        ):
            msg = f"{rel_path}: failed to resolve exact amd64 candidate for {pkg!r} (got {cand_amd64!r})"
            raise AptPinConfigError(msg)
        if cur_arm64 is not None and (
            not cand_arm64 or not is_exact_deb_version(cand_arm64)
        ):
            msg = f"{rel_path}: failed to resolve exact arm64 candidate for {pkg!r} (got {cand_arm64!r})"
            raise AptPinConfigError(msg)

        if cur_amd64 is not None and cand_amd64 is not None:
            _check_not_downgrade(
                pkg, "amd64", cur_amd64, cand_amd64, allow_downgrade=allow_downgrade
            )
        if cur_arm64 is not None and cand_arm64 is not None:
            _check_not_downgrade(
                pkg, "arm64", cur_arm64, cand_arm64, allow_downgrade=allow_downgrade
            )

        amd64_comment = _line_comment(
            lines[(amd64_span or plain_span or pkg_spans[0]).line_index]
        )
        arm64_comment = (
            _line_comment(lines[arm64_span.line_index])
            if arm64_span is not None
            else ""
        )
        indent = pkg_spans[0].indent

        # Compute canonical target TOML lines for this package.
        if cur_amd64 is not None and cur_arm64 is not None:
            assert cand_amd64 is not None and cand_arm64 is not None
            is_skewed = cand_amd64 != cand_arm64
            if is_skewed:
                target_lines = [
                    _with_comment(
                        _format_arch_line(indent, pkg, "amd64", cand_amd64),
                        amd64_comment,
                    ),
                    _with_comment(
                        _format_arch_line(indent, pkg, "arm64", cand_arm64),
                        arm64_comment,
                    ),
                ]
            else:
                collapsed_comment = _combine_comments(amd64_comment, arm64_comment)
                target_lines = [
                    _with_comment(
                        _format_plain_line(indent, pkg, cand_amd64), collapsed_comment
                    )
                ]
        elif cur_amd64 is not None:
            assert cand_amd64 is not None
            is_skewed = False
            target_lines = [
                _with_comment(
                    _format_arch_line(indent, pkg, "amd64", cand_amd64),
                    amd64_comment,
                )
            ]
        else:
            assert cand_arm64 is not None
            is_skewed = False
            target_lines = [
                _with_comment(
                    _format_arch_line(indent, pkg, "arm64", cand_arm64),
                    arm64_comment,
                )
            ]

        existing_lines = [lines[s.line_index] for s in pkg_spans]
        had_non_exact = any(not is_exact_deb_version(s.version) for s in pkg_spans)
        # Canonicalize non-exact declarations and plain-vs-split representation changes.
        unchanged = existing_lines == target_lines and not had_non_exact

        note: str | None = None
        if unchanged:
            status = AptPinStatus.CURRENT
            action = AptPinAction.UNCHANGED
            if is_skewed:
                note = "per-arch version skew (already pinned)"
        else:
            if had_non_exact:
                action = AptPinAction.CONVERT_LATEST
                if is_skewed:
                    note = "converted non-exact pin to arch-split exact pins"
            elif plain_span is not None and is_skewed:
                action = AptPinAction.SPLIT_ARCH
                note = (
                    "split into amd64/arm64 inline tables due to per-arch version skew"
                )
            elif (
                plain_span is None
                and amd64_span is not None
                and arm64_span is not None
                and not is_skewed
            ):
                action = AptPinAction.COLLAPSE_ARCH
                note = "collapsed matching amd64/arm64 pins back to plain entry"
            else:
                action = AptPinAction.UPDATE
                if is_skewed:
                    note = "updated arch-split exact pins"

            if check_only:
                status = (
                    AptPinStatus.SKEWED
                    if action == AptPinAction.SPLIT_ARCH
                    else AptPinStatus.DRIFTED
                )
            else:
                status = AptPinStatus.UPDATED

            replacements[pkg_spans[0].line_index] = target_lines
            for extra_span in pkg_spans[1:]:
                replacements[extra_span.line_index] = []

        items.append(
            AptPinItem(
                file_path=rel_path,
                package=pkg,
                current_amd64=cur_amd64,
                current_arm64=cur_arm64,
                candidate_amd64=cand_amd64,
                candidate_arm64=cand_arm64,
                status=status,
                action=action,
                note=note,
            )
        )

    modified = False
    if replacements:
        new_lines: list[str] = []
        for idx, orig_line in enumerate(lines):
            if idx in replacements:
                new_lines.extend(replacements[idx])
            else:
                new_lines.append(orig_line)
        new_text = newline.join(new_lines)
        if ends_with_nl:
            new_text += newline
        if new_text != raw_text:
            try:
                tomllib.loads(new_text)
            except tomllib.TOMLDecodeError as exc:
                msg = f"{rel_path}: rewritten TOML failed validation: {exc}"
                raise AptPinConfigError(msg) from exc
            if not check_only:
                lock = FileLock(
                    str(_config_lock_path(path)),
                    timeout=_CONFIG_LOCK_TIMEOUT_S,
                )
                try:
                    with lock:
                        if read_text_preserve_newlines(path) != raw_text:
                            msg = (
                                f"{rel_path}: file modified concurrently during resolution; "
                                "aborting write"
                            )
                            raise AptPinConfigError(msg)
                        _atomic_write(path, new_text, expected_raw_text=raw_text)
                        modified = True
                except FileLockTimeout as exc:
                    msg = f"{rel_path}: timed out waiting for concurrent config lock: {exc}"
                    raise AptPinConfigError(msg) from exc

    return items, modified


def resolve_container_config_files(
    repo_root: Path,
    file_filters: Sequence[str] | None = None,
) -> tuple[list[Path], list[str]]:
    """Return `(matched_paths, unmatched_filters)` for `config.container*.toml`."""
    mise_dir = repo_root / "unix" / "home" / ".config" / "mise"
    all_files = sorted(mise_dir.glob("config.container*.toml"))
    normalized_filters = [f.strip() for f in (file_filters or ()) if f.strip()]
    if not normalized_filters:
        return all_files, []

    matched: list[Path] = []
    seen_paths: set[Path] = set()
    unmatched: list[str] = []
    for raw_filter in normalized_filters:
        f_path = Path(raw_filter)
        hits = [
            path
            for path in all_files
            if raw_filter == path.relative_to(repo_root).as_posix()
            or raw_filter == path.name
            or (
                f_path.is_absolute()
                and f_path.resolve(strict=False) == path.resolve(strict=False)
            )
            or f_path.as_posix() == path.relative_to(repo_root).as_posix()
        ]
        if not hits:
            unmatched.append(raw_filter)
        else:
            for path in hits:
                if path not in seen_paths:
                    seen_paths.add(path)
                    matched.append(path)
    return matched, unmatched


def list_container_config_files(
    repo_root: Path,
    file_filters: Sequence[str] | None = None,
) -> list[Path]:
    """Return sorted `unix/home/.config/mise/config.container*.toml` paths matching *file_filters*."""
    matched, _ = resolve_container_config_files(repo_root, file_filters)
    return matched
