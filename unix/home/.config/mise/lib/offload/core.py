"""Policy loading, host gating, ephemeral rclone auth, and 3-stage verified Google Drive offload."""

from __future__ import annotations

import contextlib
import fcntl
import fnmatch
import hashlib
import os
import re
import shutil
import stat
import tempfile
import time
from collections.abc import Generator, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import orjson

from dotfiles_py.generated.common.envelope_schema import CommonReturnCode, ReturnEntry
from dotfiles_py.generated.fleet_registry_schema import FleetHost
from dotfiles_py.generated.offload_policy_schema import (
    OffloadEncryption,
    OffloadHost,
    OffloadMode,
    OffloadPolicy,
    OffloadRule,
)
from dotfiles_py.generated.offload_report_schema import (
    OffloadActionStatus,
    OffloadCommand,
    OffloadErrorCode,
    OffloadErrorEntry,
    OffloadFileAction,
    OffloadManifestRecord,
    OffloadQuota,
    OffloadQuotaLevel,
    OffloadReportResponse,
)
from dotfiles_py.time_ns import now_ns_pair
from fleet.core import Runner, detect_local_host

DEFAULT_POLICY = Path(__file__).resolve().parents[2] / "assets" / "offload-policy.json"
STATE_SUBDIR = Path("dotfiles-v2") / "offload"
QUOTA_CACHE_TTL_S = 900.0
_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_AGE_RECIPIENT_RE = re.compile(r"^age1[0-9a-z]+$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CLIENT_ENV = (
    "RCLONE_GDRIVE_CLIENT_ID",
    "RCLONE_GDRIVE_CLIENT_SECRET",
    "RCLONE_GDRIVE_TOKEN",
)


class CredentialsMissingError(RuntimeError):
    """Required Google Drive OAuth credentials are not provisioned in the environment."""


class CredentialsInvalidError(RuntimeError):
    """Provided Google Drive OAuth credentials are empty, placeholder, or malformed."""


class RunLockBusyError(RuntimeError):
    """Another offload run already holds the exclusive flock run lock."""


class Candidate:
    """One local archive candidate matched by a policy rule."""

    def __init__(
        self,
        *,
        rule: OffloadRule,
        source_path: Path,
        remote_rel: str,
        remote_full: str,
        bytes_size: int,
        mtime_ns: int,
        inode: int,
        age_days: float,
        encrypt_with_age: bool,
    ) -> None:
        self.rule = rule
        self.source_path = source_path
        self.remote_rel = remote_rel
        self.remote_full = remote_full
        self.bytes = bytes_size
        self.mtime_ns = mtime_ns
        self.inode = inode
        self.age_days = age_days
        self.encrypt_with_age = encrypt_with_age


def _validate_rel_subpath(value: str, *, field: str) -> None:
    if (
        not value
        or value.startswith(("~", "/"))
        or ":" in value
        or ".." in Path(value).parts
    ):
        raise ValueError(
            f"{field} must be a relative path without ~, leading /, :, or ..: {value!r}"
        )


def load_policy(path: Path | None = None) -> OffloadPolicy:
    """Load and validate offload-policy.json; raises ValueError on any schema or semantic defect."""
    target = path or DEFAULT_POLICY
    try:
        raw = orjson.loads(target.read_bytes())
    except (OSError, orjson.JSONDecodeError) as exc:
        raise ValueError(f"cannot read {target}: {exc}") from exc
    try:
        policy = OffloadPolicy.model_validate(raw)
    except ValueError as exc:
        raise ValueError(
            f"{target} does not match offload_policy.schema.json: {exc}"
        ) from exc

    if not _REMOTE_NAME_RE.fullmatch(policy.remote_name):
        raise ValueError(
            f"{target}: invalid remote_name {policy.remote_name!r}; expected [A-Za-z0-9_-]+"
        )
    _validate_rel_subpath(policy.remote_root, field=f"{target}: remote_root")
    if not _AGE_RECIPIENT_RE.fullmatch(policy.age_recipient):
        raise ValueError(
            f"{target}: invalid age_recipient {policy.age_recipient!r}; expected age1... public key"
        )
    if policy.limits.quota_warn_percent >= policy.limits.quota_fail_percent:
        raise ValueError(
            f"{target}: quota_warn_percent must be below quota_fail_percent"
        )

    seen_ids: set[str] = set()
    for rule in policy.rules:
        if rule.id in seen_ids:
            raise ValueError(f"{target}: duplicate rule id {rule.id!r}")
        seen_ids.add(rule.id)
        _validate_rel_subpath(
            rule.source_dir, field=f"{target} rule {rule.id}: source_dir"
        )
        _validate_rel_subpath(
            rule.remote_prefix, field=f"{target} rule {rule.id}: remote_prefix"
        )
        if any(not g.strip() for g in rule.include_globs):
            raise ValueError(
                f"{target} rule {rule.id}: include_globs cannot contain blank patterns"
            )
    return policy


def detect_offload_host(
    runner: Runner,
    platform: str | None = None,
    home: Path | None = None,
    root: Path | None = None,
) -> OffloadHost | None:
    """Map fleet.core.detect_local_host to Mac or pc; VM and containers return None."""
    fleet_host = detect_local_host(runner, platform=platform, home=home, root=root)
    if fleet_host is FleetHost.MAC:
        return OffloadHost.MAC
    if fleet_host is FleetHost.PC:
        return OffloadHost.PC
    return None


def state_dir(state_root: Path | None = None) -> Path:
    """Return 0700 offload state directory under $XDG_STATE_HOME/dotfiles-v2/offload."""
    if state_root is not None:
        base = state_root
    else:
        xdg = os.environ.get("XDG_STATE_HOME", "").strip()
        base = (
            Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".local" / "state"
        )
    path = base / STATE_SUBDIR
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path


def load_credentials(env: Mapping[str, str] | None = None) -> tuple[str, str, str]:
    """Read and validate OAuth credentials from env without logging or echoing secrets."""
    source = os.environ if env is None else env
    fnox_err = source.get("DOTFILES_OFFLOAD_FNOX_ERROR", "").strip()
    if "RCLONE_GDRIVE_CLIENT_ID" in source:
        raw_id = source["RCLONE_GDRIVE_CLIENT_ID"]
        cid = raw_id.strip()
        if not cid:
            raise CredentialsInvalidError(
                "RCLONE_GDRIVE_CLIENT_ID must not be empty; never fall back to rclone's shared client"
            )
    missing = [name for name in _CLIENT_ENV if name not in source]
    if missing:
        detail = f" ({fnox_err})" if fnox_err else ""
        raise CredentialsMissingError(
            f"Google Drive OAuth credentials not provisioned ({', '.join(missing)} absent){detail}"
        )

    client_id = source["RCLONE_GDRIVE_CLIENT_ID"].strip()
    client_secret = source["RCLONE_GDRIVE_CLIENT_SECRET"].strip()
    token_raw = source["RCLONE_GDRIVE_TOKEN"].strip()

    for name, val in (
        ("RCLONE_GDRIVE_CLIENT_ID", client_id),
        ("RCLONE_GDRIVE_CLIENT_SECRET", client_secret),
        ("RCLONE_GDRIVE_TOKEN", token_raw),
    ):
        if not val:
            raise CredentialsInvalidError(f"{name} must not be empty")
        if val.startswith("fnox-placeholder"):
            raise CredentialsInvalidError(f"{name} resolved to a proxy placeholder")
        if "\n" in val or "\r" in val:
            raise CredentialsInvalidError(f"{name} must be a single line")

    try:
        token_obj = orjson.loads(token_raw)
    except orjson.JSONDecodeError as exc:
        raise CredentialsInvalidError("RCLONE_GDRIVE_TOKEN is not valid JSON") from exc
    if not isinstance(token_obj, dict):
        raise CredentialsInvalidError("RCLONE_GDRIVE_TOKEN must be a JSON object")
    if not any(
        isinstance(token_obj.get(k), str) and token_obj[k].strip()
        for k in ("refresh_token", "access_token")
    ):
        raise CredentialsInvalidError(
            "RCLONE_GDRIVE_TOKEN must contain a non-empty refresh_token or access_token"
        )
    normalized_token = orjson.dumps(token_obj).decode("utf-8")
    return client_id, client_secret, normalized_token


@contextlib.contextmanager
def ephemeral_rclone_config(
    remote_name: str, client_id: str, client_secret: str, token: str
) -> Generator[Path]:
    """Create a 0700 temp dir holding a 0600 rclone.conf and remove it in finally."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="offload-rclone-"))
    os.chmod(tmp_dir, 0o700)
    conf_path = tmp_dir / "rclone.conf"
    body = (
        f"[{remote_name}]\n"
        "type = drive\n"
        "scope = drive.file\n"
        f"client_id = {client_id}\n"
        f"client_secret = {client_secret}\n"
        f"token = {token}\n"
    )
    try:
        fd = os.open(conf_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, body.encode("utf-8"))
        finally:
            os.close(fd)
        yield conf_path
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@contextlib.contextmanager
def acquire_run_lock(lock_path: Path) -> Generator[None]:
    """Hold an exclusive non-blocking flock on *lock_path* for the duration of a run."""
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(lock_path.parent, 0o700)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RunLockBusyError(f"another offload run holds {lock_path}") from exc
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def sha256_file(path: Path) -> str:
    """Stream SHA-256 hex digest of *path*."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _matches_rule(name: str, rule: OffloadRule) -> bool:
    if not any(fnmatch.fnmatchcase(name, pat) for pat in rule.include_globs):
        return False
    return not any(fnmatch.fnmatchcase(name, pat) for pat in rule.exclude_globs)


def _select_rules(
    policy: OffloadPolicy, host: OffloadHost, rule_id: str | None
) -> list[OffloadRule]:
    host_rules = [r for r in policy.rules if r.host is host]
    if rule_id is None:
        return host_rules
    matched = [r for r in host_rules if r.id == rule_id]
    if not matched:
        known = ", ".join(r.id for r in host_rules) or "none"
        raise ValueError(
            f"unknown rule {rule_id!r} for host {host.value} (available: {known})"
        )
    return matched


def plan_candidates(
    policy: OffloadPolicy,
    host: OffloadHost,
    now: datetime,
    *,
    home: Path | None = None,
    rule_id: str | None = None,
) -> list[Candidate]:
    """Discover sorted regular-file archive candidates matching rules for *host*."""
    base_home = home if home is not None else Path.home()
    rules = _select_rules(policy, host, rule_id)
    now_ns = int(now.timestamp() * 1_000_000_000)
    candidates: list[Candidate] = []
    root_prefix = policy.remote_root.strip("/")

    for rule in rules:
        src_dir = base_home / rule.source_dir
        if not src_dir.is_dir():
            continue
        for entry in sorted(src_dir.iterdir(), key=lambda p: p.name):
            try:
                st = os.lstat(entry)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if not _matches_rule(entry.name, rule):
                continue
            encrypt_with_age = (
                rule.encryption is OffloadEncryption.AGE
                and not entry.name.endswith(".age")
            )
            remote_name = f"{entry.name}.age" if encrypt_with_age else entry.name
            rel_prefix = rule.remote_prefix.strip("/")
            remote_rel = "/".join(
                p for p in (root_prefix, rel_prefix, remote_name) if p
            )
            remote_full = f"{policy.remote_name}:{remote_rel}"
            age_days = (now_ns - st.st_mtime_ns) / (86_400 * 1_000_000_000)
            candidates.append(
                Candidate(
                    rule=rule,
                    source_path=entry,
                    remote_rel=remote_rel,
                    remote_full=remote_full,
                    bytes_size=int(st.st_size),
                    mtime_ns=int(st.st_mtime_ns),
                    inode=int(st.st_ino),
                    age_days=age_days,
                    encrypt_with_age=encrypt_with_age,
                )
            )
    return candidates


def _extract_sha256_from_lsjson(
    stdout: str, expected_name: str
) -> tuple[bool, str | None, str | None]:
    """Return (found_entry, sha256_or_none, parse_error)."""
    try:
        rows = orjson.loads(stdout.strip() or "[]")
    except orjson.JSONDecodeError as exc:
        return False, None, f"invalid lsjson output: {exc}"
    if not isinstance(rows, list):
        return False, None, "lsjson output was not a JSON array"
    if not rows:
        return False, None, None
    target_row = next(
        (
            r
            for r in rows
            if isinstance(r, dict)
            and r.get("IsDir") is not True
            and r.get("Name") == expected_name
        ),
        rows[0]
        if len(rows) == 1
        and isinstance(rows[0], dict)
        and rows[0].get("IsDir") is not True
        else None,
    )
    if target_row is None:
        return False, None, None
    hashes = target_row.get("Hashes")
    if not isinstance(hashes, dict):
        return True, None, None
    lowered = {str(k).lower(): v for k, v in hashes.items()}
    sha = lowered.get("sha256") or lowered.get("sha-256")
    if isinstance(sha, str) and _SHA256_HEX_RE.fullmatch(sha.strip()):
        return True, sha.strip().lower(), None
    return True, None, None


def verify_remote_sha256(
    runner: Runner,
    conf_path: Path,
    remote_full: str,
    expected_sha256: str | None,
) -> tuple[bool, str | None, str | None]:
    """Verify remote file hash via `rclone lsjson --hash`, falling back to `rclone hashsum sha256 --download`.

    Returns `(ok, remote_sha256, failure_note)`.
    """
    rc, out, err = runner(
        [
            "rclone",
            "lsjson",
            "--config",
            str(conf_path),
            "--hash",
            "--drive-scope",
            "drive.file",
            remote_full,
        ],
        120.0,
    )
    if rc != 0:
        return False, None, f"rclone lsjson failed (rc={rc}): {err.strip()[:200]}"
    expected_name = remote_full.rsplit("/", 1)[-1]
    found, remote_sha, parse_err = _extract_sha256_from_lsjson(out, expected_name)
    if parse_err:
        return False, None, parse_err
    if not found:
        return False, None, "remote object missing"

    if remote_sha is None:
        hrc, hout, herr = runner(
            [
                "rclone",
                "hashsum",
                "sha256",
                "--download",
                "--config",
                str(conf_path),
                "--drive-scope",
                "drive.file",
                remote_full,
            ],
            300.0,
        )
        if hrc != 0:
            return (
                False,
                None,
                f"rclone hashsum sha256 failed (rc={hrc}): {herr.strip()[:200]}",
            )
        for line in hout.splitlines():
            parts = line.strip().split(maxsplit=1)
            if parts and _SHA256_HEX_RE.fullmatch(parts[0]):
                remote_sha = parts[0].lower()
                break
        if remote_sha is None:
            return False, None, "rclone hashsum sha256 produced no digest"

    if expected_sha256 is not None and remote_sha != expected_sha256.lower():
        return (
            False,
            remote_sha,
            f"checksum mismatch: local={expected_sha256[:12]} remote={remote_sha[:12]}",
        )
    return True, remote_sha, None


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    line = orjson.dumps(payload) + b"\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


def _load_upload_receipts(uploads_path: Path) -> dict[tuple[str, str], str]:
    """Map `(remote_path, plaintext_sha256) -> remote_sha256` from previous encrypted uploads."""
    receipts: dict[tuple[str, str], str] = {}
    if not uploads_path.is_file():
        return receipts
    try:
        for line in uploads_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = orjson.loads(line)
            if (
                isinstance(row, dict)
                and isinstance(row.get("remote_path"), str)
                and isinstance(row.get("plaintext_sha256"), str)
                and isinstance(row.get("remote_sha256"), str)
            ):
                receipts[(row["remote_path"], row["plaintext_sha256"])] = row[
                    "remote_sha256"
                ]
    except OSError, orjson.JSONDecodeError:
        return receipts
    return receipts


def _err(code: OffloadErrorCode, message: str, **detail: str) -> OffloadErrorEntry:
    return OffloadErrorEntry(code=code, message=message, detail=detail or None)


def _make_response(
    *,
    command: OffloadCommand,
    host: OffloadHost | None,
    apply: bool,
    actions: list[OffloadFileAction],
    errors: list[OffloadErrorEntry],
    return_code: CommonReturnCode,
    return_msg: str | None = None,
    quota: OffloadQuota | None = None,
) -> OffloadReportResponse:
    ts, ns = now_ns_pair()
    return OffloadReportResponse(
        command=command,
        host=host,
        apply=apply,
        actions=actions,
        quota=quota,
        timestamp=ts,
        timestamp_unix_ns=ns,
        errors=errors,
        returns=[ReturnEntry(code=return_code, message=return_msg)],
    )


def _upload_flags(policy: OffloadPolicy) -> list[str]:
    limits = policy.limits
    return [
        "--checksum",
        "--drive-stop-on-upload-limit",
        "--max-transfer",
        limits.max_transfer,
        "--cutoff-mode=soft",
        "--tpslimit",
        str(limits.tps_limit),
        "--tpslimit-burst",
        str(limits.tps_burst),
        "--drive-chunk-size",
        limits.drive_chunk_size,
        "--drive-scope",
        "drive.file",
    ]


def _check_candidate_unchanged(cand: Candidate) -> str | None:
    """Return an error reason if *cand* vanished, became a non-regular file, or mutated."""
    try:
        cur = os.lstat(cand.source_path)
    except OSError as exc:
        return f"TOCTOU lstat failed: {exc}"
    if (
        not stat.S_ISREG(cur.st_mode)
        or int(cur.st_size) != cand.bytes
        or int(cur.st_mtime_ns) != cand.mtime_ns
        or int(cur.st_ino) != cand.inode
    ):
        return "TOCTOU check failed: source file changed after planning; keeping local copy"
    return None


def _process_candidate_apply(
    cand: Candidate,
    policy: OffloadPolicy,
    host: OffloadHost,
    runner: Runner,
    conf_path: Path,
    sdir: Path,
) -> tuple[OffloadFileAction, list[OffloadErrorEntry]]:
    stage_root = sdir / "stage"
    stage_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(stage_root, 0o700)
    stage_path: Path | None = None
    errors: list[OffloadErrorEntry] = []

    try:
        if (toctou_msg := _check_candidate_unchanged(cand)) is not None:
            errors.append(
                _err(
                    OffloadErrorCode.ERR_TOCTOU_CHANGED,
                    toctou_msg,
                    source=str(cand.source_path),
                )
            )
            return (
                OffloadFileAction(
                    rule_id=cand.rule.id,
                    source_path=str(cand.source_path),
                    remote_path=cand.remote_full,
                    bytes=cand.bytes,
                    encryption=cand.rule.encryption,
                    status=OffloadActionStatus.FAILED,
                    note=toctou_msg,
                ),
                errors,
            )

        plaintext_sha = sha256_file(cand.source_path)
        upload_source = cand.source_path
        expected_remote_sha = plaintext_sha

        if cand.encrypt_with_age:
            fd, raw_stage = tempfile.mkstemp(
                prefix=f"{cand.source_path.name}.", suffix=".age", dir=stage_root
            )
            os.close(fd)
            os.chmod(raw_stage, 0o600)
            stage_path = Path(raw_stage)
            arc, _, aerr = runner(
                [
                    "age",
                    "-r",
                    policy.age_recipient,
                    "-o",
                    str(stage_path),
                    str(cand.source_path),
                ],
                600.0,
            )
            if arc != 0 or not stage_path.is_file():
                msg = f"age encryption failed (rc={arc}): {aerr.strip()[:200]}"
                errors.append(
                    _err(
                        OffloadErrorCode.ERR_ENCRYPT_FAILED,
                        msg,
                        rule_id=cand.rule.id,
                        source=str(cand.source_path),
                    )
                )
                return (
                    OffloadFileAction(
                        rule_id=cand.rule.id,
                        source_path=str(cand.source_path),
                        remote_path=cand.remote_full,
                        bytes=cand.bytes,
                        sha256=plaintext_sha,
                        encryption=cand.rule.encryption,
                        status=OffloadActionStatus.FAILED,
                        note=msg,
                    ),
                    errors,
                )
            upload_source = stage_path
            expected_remote_sha = sha256_file(stage_path)

        # Stage A: upload
        urc, _, uerr = runner(
            [
                "rclone",
                "copyto",
                "--config",
                str(conf_path),
                *_upload_flags(policy),
                str(upload_source),
                cand.remote_full,
            ],
            3600.0,
        )
        if urc != 0:
            msg = f"rclone copyto failed (rc={urc}): {uerr.strip()[:200]}"
            errors.append(
                _err(
                    OffloadErrorCode.ERR_UPLOAD_FAILED,
                    msg,
                    rule_id=cand.rule.id,
                    remote=cand.remote_full,
                )
            )
            return (
                OffloadFileAction(
                    rule_id=cand.rule.id,
                    source_path=str(cand.source_path),
                    remote_path=cand.remote_full,
                    bytes=cand.bytes,
                    sha256=expected_remote_sha,
                    encryption=cand.rule.encryption,
                    status=OffloadActionStatus.FAILED,
                    note=msg,
                ),
                errors,
            )

        # Stage B: mandatory independent verification before any deletion
        v_ok, remote_sha, v_note = verify_remote_sha256(
            runner, conf_path, cand.remote_full, expected_remote_sha
        )
        if not v_ok:
            code = (
                OffloadErrorCode.ERR_CHECKSUM_MISMATCH
                if v_note and "mismatch" in v_note
                else OffloadErrorCode.ERR_VERIFY_FAILED
            )
            msg = v_note or "remote verification failed"
            errors.append(
                _err(
                    code,
                    msg,
                    rule_id=cand.rule.id,
                    remote=cand.remote_full,
                )
            )
            return (
                OffloadFileAction(
                    rule_id=cand.rule.id,
                    source_path=str(cand.source_path),
                    remote_path=cand.remote_full,
                    bytes=cand.bytes,
                    sha256=expected_remote_sha,
                    remote_sha256=remote_sha,
                    encryption=cand.rule.encryption,
                    status=OffloadActionStatus.FAILED,
                    note=msg,
                ),
                errors,
            )

        assert remote_sha is not None
        verified_ts, verified_ns = now_ns_pair()
        try:
            _append_jsonl(
                sdir / "uploads.jsonl",
                {
                    "rule_id": cand.rule.id,
                    "source_path": str(cand.source_path),
                    "remote_path": cand.remote_full,
                    "plaintext_sha256": plaintext_sha,
                    "remote_sha256": remote_sha,
                    "verified_at": verified_ts,
                    "timestamp_unix_ns": verified_ns,
                },
            )
        except OSError as exc:
            # Non-fatal for offload pipeline: manifest.jsonl still guards any delete below.
            errors.append(
                _err(
                    OffloadErrorCode.ERR_MANIFEST_FAILED,
                    f"failed recording upload receipt: {exc}",
                    remote=cand.remote_full,
                )
            )

        # Stage C: delete only if mode == offload AND aged past min_age_days
        if (
            cand.rule.mode is OffloadMode.OFFLOAD
            and cand.age_days >= cand.rule.min_age_days
        ):
            if (toctou_msg := _check_candidate_unchanged(cand)) is not None:
                errors.append(
                    _err(
                        OffloadErrorCode.ERR_TOCTOU_CHANGED,
                        toctou_msg,
                        source=str(cand.source_path),
                    )
                )
                return (
                    OffloadFileAction(
                        rule_id=cand.rule.id,
                        source_path=str(cand.source_path),
                        remote_path=cand.remote_full,
                        bytes=cand.bytes,
                        sha256=expected_remote_sha,
                        remote_sha256=remote_sha,
                        encryption=cand.rule.encryption,
                        status=OffloadActionStatus.FAILED,
                        note=toctou_msg,
                    ),
                    errors,
                )

            del_ts, del_ns = now_ns_pair()
            record = OffloadManifestRecord(
                rule_id=cand.rule.id,
                host=host,
                source_path=str(cand.source_path),
                remote_path=cand.remote_full,
                bytes=cand.bytes,
                plaintext_sha256=plaintext_sha,
                remote_sha256=remote_sha,
                encryption=cand.rule.encryption,
                verified_at=verified_ts,
                timestamp=del_ts,
                timestamp_unix_ns=del_ns,
            )
            try:
                _append_jsonl(sdir / "manifest.jsonl", record.model_dump(mode="json"))
            except OSError as exc:
                msg = f"failed writing offload manifest before unlink: {exc}"
                errors.append(_err(OffloadErrorCode.ERR_MANIFEST_FAILED, msg))
                return (
                    OffloadFileAction(
                        rule_id=cand.rule.id,
                        source_path=str(cand.source_path),
                        remote_path=cand.remote_full,
                        bytes=cand.bytes,
                        sha256=expected_remote_sha,
                        remote_sha256=remote_sha,
                        encryption=cand.rule.encryption,
                        status=OffloadActionStatus.FAILED,
                        note=msg,
                    ),
                    errors,
                )
            try:
                cand.source_path.unlink()
            except OSError as exc:
                msg = f"manifest recorded, unlink failed: {exc}"
                errors.append(_err(OffloadErrorCode.ERR_DELETE_FAILED, msg))
                return (
                    OffloadFileAction(
                        rule_id=cand.rule.id,
                        source_path=str(cand.source_path),
                        remote_path=cand.remote_full,
                        bytes=cand.bytes,
                        sha256=expected_remote_sha,
                        remote_sha256=remote_sha,
                        encryption=cand.rule.encryption,
                        status=OffloadActionStatus.FAILED,
                        note=msg,
                    ),
                    errors,
                )
            return (
                OffloadFileAction(
                    rule_id=cand.rule.id,
                    source_path=str(cand.source_path),
                    remote_path=cand.remote_full,
                    bytes=cand.bytes,
                    sha256=expected_remote_sha,
                    remote_sha256=remote_sha,
                    encryption=cand.rule.encryption,
                    status=OffloadActionStatus.DELETED,
                    note="verified and logged to manifest before unlink",
                ),
                errors,
            )

        note = (
            "verified (copy mode; local copy kept)"
            if cand.rule.mode is OffloadMode.COPY
            else f"verified (age {cand.age_days:.1f}d < min_age_days {cand.rule.min_age_days}d; local copy kept)"
        )
        return (
            OffloadFileAction(
                rule_id=cand.rule.id,
                source_path=str(cand.source_path),
                remote_path=cand.remote_full,
                bytes=cand.bytes,
                sha256=expected_remote_sha,
                remote_sha256=remote_sha,
                encryption=cand.rule.encryption,
                status=OffloadActionStatus.VERIFIED,
                note=note,
            ),
            errors,
        )
    finally:
        if stage_path is not None:
            stage_path.unlink(missing_ok=True)


def run_offload(
    policy: OffloadPolicy,
    host: OffloadHost,
    runner: Runner,
    now: datetime,
    *,
    apply: bool = False,
    rule_id: str | None = None,
    home: Path | None = None,
    state_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> OffloadReportResponse:
    """Plan (default) or apply verified 3-stage offload for *host*."""
    candidates = plan_candidates(policy, host, now, home=home, rule_id=rule_id)
    if not apply:
        actions = [
            OffloadFileAction(
                rule_id=c.rule.id,
                source_path=str(c.source_path),
                remote_path=c.remote_full,
                bytes=c.bytes,
                encryption=c.rule.encryption,
                status=OffloadActionStatus.PLANNED,
                note=(
                    f"would {'encrypt+upload' if c.encrypt_with_age else 'upload'}"
                    + (
                        " and delete after verify"
                        if c.rule.mode is OffloadMode.OFFLOAD
                        and c.age_days >= c.rule.min_age_days
                        else " and keep local copy"
                    )
                ),
            )
            for c in candidates
        ]
        return _make_response(
            command=OffloadCommand.RUN,
            host=host,
            apply=False,
            actions=actions,
            errors=[],
            return_code=CommonReturnCode.RET_DRY_RUN
            if actions
            else CommonReturnCode.RET_NOOP,
        )

    sdir = state_dir(state_root)
    client_id, client_secret, token = load_credentials(env)
    actions: list[OffloadFileAction] = []
    errors: list[OffloadErrorEntry] = []
    with (
        acquire_run_lock(sdir / "run.lock"),
        ephemeral_rclone_config(
            policy.remote_name, client_id, client_secret, token
        ) as conf_path,
    ):
        for cand in candidates:
            action, errs = _process_candidate_apply(
                cand, policy, host, runner, conf_path, sdir
            )
            actions.append(action)
            errors.extend(errs)

    ret_code = (
        CommonReturnCode.RET_PARTIAL
        if errors
        else (CommonReturnCode.RET_OK if actions else CommonReturnCode.RET_NOOP)
    )
    return _make_response(
        command=OffloadCommand.RUN,
        host=host,
        apply=True,
        actions=actions,
        errors=errors,
        return_code=ret_code,
    )


def verify_offload(
    policy: OffloadPolicy,
    host: OffloadHost,
    runner: Runner,
    now: datetime,
    *,
    rule_id: str | None = None,
    home: Path | None = None,
    state_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> OffloadReportResponse:
    """Verify local candidates against Google Drive checksums without uploading or deleting."""
    candidates = plan_candidates(policy, host, now, home=home, rule_id=rule_id)
    sdir = state_dir(state_root)
    receipts = _load_upload_receipts(sdir / "uploads.jsonl")
    client_id, client_secret, token = load_credentials(env)

    actions: list[OffloadFileAction] = []
    errors: list[OffloadErrorEntry] = []
    with ephemeral_rclone_config(
        policy.remote_name, client_id, client_secret, token
    ) as conf_path:
        for cand in candidates:
            local_sha = sha256_file(cand.source_path)
            expected: str | None = local_sha
            note_prefix = "verified remote sha256"
            if cand.encrypt_with_age:
                expected = receipts.get((cand.remote_full, local_sha))
                note_prefix = (
                    "verified remote encrypted sha256 against upload receipt"
                    if expected is not None
                    else "verified remote ciphertext presence (no local upload receipt for age file)"
                )
            ok, remote_sha, v_note = verify_remote_sha256(
                runner, conf_path, cand.remote_full, expected
            )
            if ok:
                actions.append(
                    OffloadFileAction(
                        rule_id=cand.rule.id,
                        source_path=str(cand.source_path),
                        remote_path=cand.remote_full,
                        bytes=cand.bytes,
                        sha256=expected,
                        remote_sha256=remote_sha,
                        encryption=cand.rule.encryption,
                        status=OffloadActionStatus.VERIFIED,
                        note=note_prefix,
                    )
                )
            else:
                code = (
                    OffloadErrorCode.ERR_CHECKSUM_MISMATCH
                    if v_note and "mismatch" in v_note
                    else OffloadErrorCode.ERR_VERIFY_FAILED
                )
                msg = v_note or "remote verify failed"
                errors.append(_err(code, msg, remote=cand.remote_full))
                actions.append(
                    OffloadFileAction(
                        rule_id=cand.rule.id,
                        source_path=str(cand.source_path),
                        remote_path=cand.remote_full,
                        bytes=cand.bytes,
                        sha256=expected,
                        remote_sha256=remote_sha,
                        encryption=cand.rule.encryption,
                        status=OffloadActionStatus.FAILED,
                        note=msg,
                    )
                )

    ret_code = (
        CommonReturnCode.RET_PARTIAL
        if errors
        else (CommonReturnCode.RET_OK if actions else CommonReturnCode.RET_NOOP)
    )
    return _make_response(
        command=OffloadCommand.VERIFY,
        host=host,
        apply=False,
        actions=actions,
        errors=errors,
        return_code=ret_code,
    )


def _quota_level(used_percent: float, policy: OffloadPolicy) -> OffloadQuotaLevel:
    if used_percent >= policy.limits.quota_fail_percent:
        return OffloadQuotaLevel.FAIL
    if used_percent >= policy.limits.quota_warn_percent:
        return OffloadQuotaLevel.WARN
    return OffloadQuotaLevel.OK


def fetch_quota(
    policy: OffloadPolicy,
    runner: Runner,
    *,
    state_root: Path | None = None,
    refresh: bool = False,
    env: Mapping[str, str] | None = None,
    now_s: float | None = None,
) -> OffloadQuota:
    """Query Google One pooled quota via `rclone about <remote>: --json` with a 15-min cache."""
    sdir = state_dir(state_root)
    cache_path = sdir / "quota-cache.json"
    cur_s = time.time() if now_s is None else now_s

    if not refresh and cache_path.is_file():
        try:
            raw_cache = orjson.loads(cache_path.read_bytes())
            cached_at = float(raw_cache["cached_at"])
            if 0 <= cur_s - cached_at <= QUOTA_CACHE_TTL_S:
                q = OffloadQuota.model_validate({**raw_cache["quota"], "cached": True})
                return q
        except OSError, orjson.JSONDecodeError, KeyError, TypeError, ValueError:
            pass

    client_id, client_secret, token = load_credentials(env)
    with ephemeral_rclone_config(
        policy.remote_name, client_id, client_secret, token
    ) as conf_path:
        rc, out, err = runner(
            [
                "rclone",
                "about",
                f"{policy.remote_name}:",
                "--config",
                str(conf_path),
                "--drive-scope",
                "drive.file",
                "--json",
            ],
            60.0,
        )
    if rc != 0:
        raise RuntimeError(f"rclone about failed (rc={rc}): {err.strip()[:200]}")
    try:
        about = orjson.loads(out)
    except orjson.JSONDecodeError as exc:
        raise RuntimeError(f"rclone about returned invalid JSON: {exc}") from exc
    if not isinstance(about, dict):
        raise RuntimeError("rclone about output was not a JSON object")

    total = max(0, int(about.get("total") or 0))
    drive_used = max(0, int(about.get("used") or 0))
    trashed = max(0, int(about.get("trashed") or 0))
    other = max(0, int(about.get("other") or 0))
    pooled_used = drive_used + other
    raw_free = about.get("free")
    free = (
        max(0, int(raw_free)) if raw_free is not None else max(0, total - pooled_used)
    )
    used_percent = (
        float(round(min(100.0, 100.0 * pooled_used / total), 1)) if total > 0 else 0.0
    )
    level = _quota_level(used_percent, policy)
    quota = OffloadQuota(
        total=total,
        drive_used=drive_used,
        trashed=trashed,
        other=other,
        pooled_used=pooled_used,
        free=free,
        used_percent=used_percent,
        level=level,
        cached=False,
    )

    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".quota-cache-", dir=sdir)
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(tmp_fd, "wb") as fh:
            fh.write(
                orjson.dumps(
                    {"cached_at": cur_s, "quota": quota.model_dump(mode="json")}
                )
            )
        os.replace(tmp_name, cache_path)
    except OSError:
        Path(tmp_name).unlink(missing_ok=True)
    return quota


def quota_report(
    policy: OffloadPolicy,
    runner: Runner,
    *,
    host: OffloadHost | None = None,
    refresh: bool = False,
    state_root: Path | None = None,
    env: Mapping[str, str] | None = None,
    now_s: float | None = None,
) -> OffloadReportResponse:
    """Return a schema-validated OffloadReportResponse wrapping `fetch_quota`."""
    quota = fetch_quota(
        policy,
        runner,
        state_root=state_root,
        refresh=refresh,
        env=env,
        now_s=now_s,
    )
    return _make_response(
        command=OffloadCommand.QUOTA,
        host=host,
        apply=False,
        actions=[],
        errors=[],
        return_code=CommonReturnCode.RET_OK,
        quota=quota,
    )
