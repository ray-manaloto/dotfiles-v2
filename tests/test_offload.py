"""Tests for Workstream C (gmail-offload): policy, rclone/age offload pipeline, TOCTOU, quota, scheduling."""

from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from dotfiles_py.generated.common.envelope_schema import CommonReturnCode
from dotfiles_py.generated.offload_policy_schema import (
    OffloadEncryption,
    OffloadHost,
    OffloadMode,
)
from dotfiles_py.generated.offload_report_schema import (
    OffloadActionStatus,
    OffloadErrorCode,
    OffloadQuotaLevel,
)
from offload import cli, core

ROOT = Path(__file__).resolve().parents[1]
POLICY_ASSET = ROOT / "unix/home/.config/mise/assets/offload-policy.json"
NOW = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)
BACKUP_AGE = {"DOTFILES_BACKUP_LOCAL_DAYS": "3"}


def _fake_env() -> dict[str, str]:
    token = json.dumps(
        {
            "access_token": "tok-" + "access-123",
            "token_type": "Bearer",
            "refresh_token": "tok-" + "refresh-456",
            "expiry": "2026-12-02T00:00:00Z",
        }
    )
    return {
        **BACKUP_AGE,
        "RCLONE_GDRIVE_CLIENT_ID": "123456-" + "fakeclient.apps.example",
        "RCLONE_GDRIVE_CLIENT_SECRET": "sec-" + "fakevalue",
        "RCLONE_GDRIVE_TOKEN": token,
    }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeRunner:
    """Fake subprocess runner recording argv and inspecting ephemeral rclone.conf / age staging."""

    def __init__(
        self,
        *,
        remote_hashes: dict[str, str] | None = None,
        upload_rc: int = 0,
        lsjson_rc: int = 0,
        hashsum_rc: int = 0,
        omit_lsjson_sha256: bool = False,
        about_payload: dict | None = None,
        about_rc: int = 0,
        age_rc: int = 0,
        limit_on_upload_call: int | None = None,
        mutate_during_copy: tuple[Path, bytes] | None = None,
        mutate_during_age: tuple[Path, bytes] | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self.observed_configs: list[tuple[int, int, str]] = []
        self.observed_conf_dirs: list[Path] = []
        self.remote_hashes: dict[str, str] = dict(remote_hashes or {})
        self.upload_rc = upload_rc
        self.lsjson_rc = lsjson_rc
        self.hashsum_rc = hashsum_rc
        self.omit_lsjson_sha256 = omit_lsjson_sha256
        self.about_payload = about_payload
        self.about_rc = about_rc
        self.age_rc = age_rc
        self.limit_on_upload_call = limit_on_upload_call
        self.mutate_during_copy = mutate_during_copy
        self.mutate_during_age = mutate_during_age
        self._upload_count = 0

    @staticmethod
    def _flag_value(argv: Sequence[str], flag: str) -> str | None:
        for idx, item in enumerate(argv):
            if item == flag and idx + 1 < len(argv):
                return argv[idx + 1]
        return None

    def _record_conf(self, conf_path: str | None) -> None:
        if not conf_path:
            return
        path = Path(conf_path)
        parent_mode = stat.S_IMODE(path.parent.stat().st_mode)
        file_mode = stat.S_IMODE(path.stat().st_mode)
        self.observed_conf_dirs.append(path.parent)
        self.observed_configs.append(
            (parent_mode, file_mode, path.read_text(encoding="utf-8"))
        )

    def __call__(self, argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
        del timeout
        cmd = list(argv)
        self.calls.append(cmd)
        if not cmd:
            return 1, "", "empty argv"

        if cmd[0] == "sysctl":
            return 0, "0\n", ""

        if cmd[0] == "age":
            if self.age_rc != 0:
                return self.age_rc, "", "age encrypt failed"
            out_path = self._flag_value(cmd, "-o")
            src_path = cmd[-1]
            if out_path is None:
                return 2, "", "missing -o"
            plaintext = Path(src_path).read_bytes()
            Path(out_path).write_bytes(b"AGE-CIPHER:" + plaintext)
            if self.mutate_during_age is not None:
                target, new_bytes = self.mutate_during_age
                self.mutate_during_age = None
                target.write_bytes(new_bytes)
            return 0, "", ""

        if cmd[0] == "rclone":
            sub = cmd[1] if len(cmd) > 1 else ""
            conf_path = self._flag_value(cmd, "--config")
            self._record_conf(conf_path)
            if sub == "copyto":
                self._upload_count += 1
                if (
                    self.limit_on_upload_call is not None
                    and self._upload_count >= self.limit_on_upload_call
                ):
                    return (
                        1,
                        "",
                        "Max transfer limit reached as set by --max-transfer - stopping transfers",
                    )
                if self.upload_rc != 0:
                    return self.upload_rc, "", "upload error"
                src = Path(cmd[-2])
                remote_full = cmd[-1]
                self.remote_hashes.setdefault(
                    remote_full, _sha256_bytes(src.read_bytes())
                )
                if self.mutate_during_copy is not None:
                    target, new_bytes = self.mutate_during_copy
                    self.mutate_during_copy = None
                    target.write_bytes(new_bytes)
                return 0, "", ""
            if sub == "lsjson":
                if self.lsjson_rc != 0:
                    return self.lsjson_rc, "", "lsjson error"
                remote_full = cmd[-1]
                digest = self.remote_hashes.get(remote_full)
                is_stat = "--stat" in cmd
                if digest is None:
                    return (3, "", "directory not found") if is_stat else (0, "[]", "")
                hashes = {} if self.omit_lsjson_sha256 else {"sha256": digest}
                row = {
                    "Name": remote_full.rsplit("/", 1)[-1],
                    "Size": 12,
                    "Hashes": hashes,
                }
                return 0, json.dumps(row if is_stat else [row]), ""
            if sub == "hashsum":
                if self.hashsum_rc != 0:
                    return self.hashsum_rc, "", "hashsum error"
                remote_full = cmd[-1]
                digest = self.remote_hashes.get(remote_full)
                if digest is None:
                    return 0, "", ""
                return 0, f"{digest}  {remote_full.rsplit('/', 1)[-1]}\n", ""
            if sub == "about":
                if self.about_rc != 0:
                    return self.about_rc, "", "about error"
                payload = self.about_payload or {
                    "total": 20_000_000_000_000,
                    "used": 1_000_000_000_000,
                    "trashed": 50_000_000_000,
                    "other": 2_000_000_000_000,
                    "free": 17_000_000_000_000,
                }
                return 0, json.dumps(payload), ""

        return 127, "", f"unexpected command: {' '.join(cmd)}"


def _write_archive(
    path: Path, content: bytes, *, age_days: int, now: datetime = NOW
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    ts = (now - timedelta(days=age_days)).timestamp()
    os.utime(path, (ts, ts))
    return path


def _make_policy_file(
    tmp_path: Path,
    *,
    host: str = "mac",
    mode: str = "offload",
    encryption: str = "age",
    source_dir: str = "backups",
) -> Path:
    raw = json.loads(POLICY_ASSET.read_text(encoding="utf-8"))
    raw["rules"] = [
        {
            "id": "test-rule",
            "host": host,
            "source_dir": source_dir,
            "include_globs": ["*.tar.zst", "*.tar.zst.age"],
            "exclude_globs": ["*.part"],
            **({"min_age_days": 0} if mode == "copy" else {}),
            "remote_prefix": f"{host}/backups",
            "mode": mode,
            "encryption": encryption,
        }
    ]
    p = tmp_path / "policy.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    return p


# ------------------------------------------------------------------ policy


def test_shipped_policy_is_schema_valid_and_has_no_private_paths() -> None:
    text = POLICY_ASSET.read_text(encoding="utf-8")
    assert "/" + "Users/" not in text
    assert "nzxt" + "h1" not in text
    policy = core.load_policy(POLICY_ASSET)
    assert policy.remote_name == "gdrive"
    assert policy.remote_root == "Offload"
    by_id = {r.id: r for r in policy.rules}
    assert set(by_id) == {"first-plans", "mac-backups", "pc-backups", "plans"}
    mac = by_id["mac-backups"]
    assert mac.host is OffloadHost.MAC
    assert mac.mode is OffloadMode.OFFLOAD
    assert mac.encryption is OffloadEncryption.AGE
    assert mac.remote_prefix == "mac/backups"
    assert mac.source_dir == "dev/github/ray-manaloto/_backups"
    pc = by_id["pc-backups"]
    assert pc.host is OffloadHost.PC
    assert pc.mode is OffloadMode.OFFLOAD
    assert pc.encryption is OffloadEncryption.AGE
    assert pc.remote_prefix == "pc/backups"
    assert pc.source_dir == "backups"


def test_plans_upload_immediately_and_remain_after_fourteen_days(
    tmp_path: Path,
) -> None:
    policy = core.load_policy(POLICY_ASSET)
    backups = tmp_path / "backups/mac-plan-files"
    archives = [
        _write_archive(backups / "mac-20261201.tar.zst.age", b"mac", age_days=0),
        _write_archive(backups / "pc-20261101.tar.zst.age", b"pc", age_days=30),
        _write_archive(
            tmp_path / "dev/tmp/work-lead/backup/out/mac-plan-files-manual.tar.zst.age",
            b"first",
            age_days=20,
        ),
    ]
    _write_archive(backups / "torn.age.tmp", b"incomplete", age_days=30)
    _write_archive(backups / "other.tar.zst.age", b"unrelated", age_days=30)
    runner = FakeRunner()
    result = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=tmp_path / "state",
        env=_fake_env(),
    )
    assert not result.errors
    assert len(result.actions) == len(archives)
    assert all(a.status is OffloadActionStatus.VERIFIED for a in result.actions)
    assert runner.remote_hashes == {
        f"gdrive:Offload/mac/plans/{a.name}": core.sha256_file(a) for a in archives
    }
    assert all(a.is_file() for a in archives)
    assert not core.plan_candidates(
        policy, OffloadHost.PC, NOW, home=tmp_path, rule_id="pc-backups"
    )


@pytest.mark.parametrize(
    ("mutator", "pattern"),
    [
        (lambda r: r["plans"].__setitem__("days", 0), "days"),
        (lambda r: r["plans"].__setitem__("months", -1), "months"),
        (lambda r: r["plans"].__setitem__("max_bytes", 5_000_001), "max_bytes"),
        (lambda r: r["plans"].__setitem__("mac", []), "mac"),
        (lambda r: r["plans"].__setitem__("pc", []), "pc"),
        (lambda r: r["plans"].__setitem__("exclude", ""), "exclude"),
        (
            lambda r: r["limits"].__setitem__("quota_warn_percent", 95),
            "quota_warn_percent",
        ),
        (lambda r: r["rules"][0].__setitem__("source_dir", "../escape"), "source_dir"),
        (lambda r: r["rules"][0].__setitem__("source_dir", "/abs/path"), "source_dir"),
        (lambda r: r["rules"][0].__setitem__("extra_bad", 1), "offload_policy"),
        (lambda r: r.__setitem__("remote_name", "bad:remote"), "remote_name"),
    ],
)
def test_load_policy_rejects_invalid_configs(
    tmp_path: Path, mutator, pattern: str
) -> None:
    raw = json.loads(POLICY_ASSET.read_text(encoding="utf-8"))
    mutator(raw)
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match=pattern):
        core.load_policy(bad)


# ------------------------------------------------------------------ host identity


def test_detect_offload_host_accepts_mac_and_pc_and_rejects_vm_and_container(
    tmp_path: Path,
) -> None:
    mac_runner = FakeRunner()
    assert (
        core.detect_offload_host(mac_runner, platform="darwin", home=tmp_path)
        is OffloadHost.MAC
    )

    def vm_sysctl(argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
        del argv, timeout
        return 0, "1\n", ""

    (tmp_path / ".config/dotfiles-v2").mkdir(parents=True)
    (tmp_path / ".config/dotfiles-v2/vm-env.sh").write_text("export VM=1\n")
    assert core.detect_offload_host(vm_sysctl, platform="darwin", home=tmp_path) is None

    pc_home = tmp_path / "pc-home"
    (pc_home / ".config/dotfiles-v2").mkdir(parents=True)
    (pc_home / ".config/dotfiles-v2/pc-env.sh").write_text("export PC=1\n")
    root_clean = tmp_path / "root-clean"
    root_clean.mkdir()
    assert (
        core.detect_offload_host(
            mac_runner, platform="linux", home=pc_home, root=root_clean
        )
        is OffloadHost.PC
    )

    root_ctr = tmp_path / "root-ctr"
    root_ctr.mkdir()
    (root_ctr / ".dockerenv").write_text("")
    assert (
        core.detect_offload_host(
            mac_runner, platform="linux", home=pc_home, root=root_ctr
        )
        is None
    )


def test_cli_non_fleet_host_and_probe_error(tmp_path: Path, capsys) -> None:
    policy_path = _make_policy_file(tmp_path)
    root_ctr = tmp_path / "ctr"
    root_ctr.mkdir()
    (root_ctr / ".dockerenv").write_text("")

    rc_sched = cli.run_main(
        ["--scheduled", "--policy", str(policy_path)],
        runner=FakeRunner(),
        env=_fake_env(),
        home=tmp_path,
        state_root=tmp_path / "state",
        platform="linux",
        root=root_ctr,
    )
    assert rc_sched == 0
    assert "SKIP" in capsys.readouterr().out

    rc_inter = cli.run_main(
        ["--policy", str(policy_path)],
        runner=FakeRunner(),
        env=_fake_env(),
        home=tmp_path,
        state_root=tmp_path / "state",
        platform="linux",
        root=root_ctr,
    )
    assert rc_inter == 2

    def broken_sysctl(argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
        del argv, timeout
        return 1, "", "sysctl boom"

    rc_probe = cli.run_main(
        ["--scheduled", "--policy", str(policy_path)],
        runner=broken_sysctl,
        env=_fake_env(),
        home=tmp_path,
        state_root=tmp_path / "state",
        platform="darwin",
    )
    assert rc_probe == 1


# ------------------------------------------------------------------ credentials & ephemeral conf


def test_missing_credentials_skip_scheduled_and_fail_interactive(
    tmp_path: Path, capsys
) -> None:
    policy_path = _make_policy_file(tmp_path)
    rc_sched = cli.run_main(
        ["--apply", "--scheduled", "--policy", str(policy_path)],
        runner=FakeRunner(),
        env=BACKUP_AGE,
        home=tmp_path,
        state_root=tmp_path / "state",
        platform="darwin",
    )
    assert rc_sched == 0
    assert "not provisioned" in capsys.readouterr().out

    rc_inter = cli.run_main(
        ["--apply", "--policy", str(policy_path)],
        runner=FakeRunner(),
        env=BACKUP_AGE,
        home=tmp_path,
        state_root=tmp_path / "state",
        platform="darwin",
    )
    assert rc_inter == 2
    assert "docs/offload.md" in capsys.readouterr().err


def test_pc_rules_accept_offload_and_copy(tmp_path: Path) -> None:
    # D145: pc follows the same three-stage rule as the Mac; both modes stay valid.
    core.load_policy(_make_policy_file(tmp_path, host="pc", mode="offload"))
    core.load_policy(_make_policy_file(tmp_path, host="pc", mode="copy"))


def test_source_dir_schema_pattern_rejects_escapes() -> None:
    from pydantic import ValidationError

    from dotfiles_py.generated.offload_policy_schema import OffloadRule

    base: dict[str, Any] = {
        "id": "r",
        "host": "mac",
        "include_globs": ["*.zst"],
        "min_age_days": 0,
        "remote_prefix": "mac/r",
        "mode": "copy",
    }
    for bad in ("../backups", "/abs", "~/x", "a/../b", "a/.."):
        with pytest.raises(ValidationError):
            OffloadRule(**base, source_dir=bad)
    OffloadRule(**base, source_dir="ok/dir")


def test_unreadable_receipt_ledger_stops_the_run(tmp_path: Path) -> None:
    ledger = tmp_path / "uploads.jsonl"
    ledger.write_text("{}\n", encoding="utf-8")
    ledger.chmod(0)
    try:
        if os.access(ledger, os.R_OK):
            pytest.skip("running with privileges that ignore file modes")
        with pytest.raises(ValueError, match="unreadable"):
            core._load_upload_receipts(ledger)
    finally:
        ledger.chmod(0o600)
    assert core._load_upload_receipts(tmp_path / "missing.jsonl") == {}


def test_malformed_receipt_line_stops_the_run(tmp_path: Path) -> None:
    good = "a" * 64
    row = {"remote_path": "r/x", "plaintext_sha256": good, "remote_sha256": good}
    for bad in (
        "{not json",
        "[]",
        '{"remote_path": "r/x"}',
        json.dumps({**row, "remote_sha256": "zz"}),
    ):
        ledger = tmp_path / "uploads.jsonl"
        ledger.write_text(json.dumps(row) + "\n" + bad + "\n", encoding="utf-8")
        with pytest.raises(ValueError, match="malformed"):
            core._load_upload_receipts(ledger)
    ledger.write_text(json.dumps(row) + "\n\n", encoding="utf-8")
    assert core._load_upload_receipts(ledger) == {("r/x", good): good}


def test_symlinked_parent_of_source_dir_is_never_traversed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    _write_archive(outside / "inner/x.tar.zst", b"x", age_days=5)
    (tmp_path / "linkparent").symlink_to(outside)
    policy = core.load_policy(
        _make_policy_file(tmp_path, source_dir="linkparent/inner")
    )
    assert core.plan_candidates(policy, OffloadHost.MAC, NOW, home=tmp_path) == []


def test_malformed_ledger_run_exits_2_with_json_and_no_rclone(tmp_path: Path) -> None:
    policy_path = _make_policy_file(tmp_path, mode="copy", encryption="age")
    _write_archive(tmp_path / "backups/a.tar.zst", b"hello", age_days=5)
    state_root = tmp_path / "state"
    ledger = state_root / "dotfiles-v2/offload/uploads.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_text("{truncated\n", encoding="utf-8")
    runner = FakeRunner()
    rc = cli.run_main(
        ["--apply", "--json", "--policy", str(policy_path)],
        runner=runner,
        env=_fake_env(),
        home=tmp_path,
        state_root=state_root,
        platform="darwin",
        now=NOW,
    )
    assert rc == 2
    assert not any("copyto" in " ".join(c) for c in runner.calls)
    assert (tmp_path / "backups/a.tar.zst").exists()


def test_ledger_that_is_a_directory_fails_closed(tmp_path: Path) -> None:
    ledger = tmp_path / "uploads.jsonl"
    ledger.mkdir()
    with pytest.raises(ValueError, match="unreadable"):
        core._load_upload_receipts(ledger)


def test_receipt_write_failure_keeps_local_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy_path = _make_policy_file(tmp_path, mode="offload")
    policy = core.load_policy(policy_path)
    f = _write_archive(tmp_path / "backups/c.tar.zst", b"keepme", age_days=5)
    real_append = core._append_jsonl

    def flaky(path: Path, payload: dict[str, Any]) -> None:
        if path.name == "uploads.jsonl":
            raise OSError("disk full")
        real_append(path, payload)

    monkeypatch.setattr(core, "_append_jsonl", flaky)
    resp = core.run_offload(
        policy,
        OffloadHost.MAC,
        FakeRunner(),
        NOW,
        apply=True,
        home=tmp_path,
        state_root=tmp_path / "state",
        env=_fake_env(),
    )
    assert f.exists()
    assert resp.actions[0].status is OffloadActionStatus.VERIFIED
    assert "receipt not saved" in (resp.actions[0].note or "")
    assert any(e.code is OffloadErrorCode.ERR_MANIFEST_FAILED for e in resp.errors)


def test_quota_check_local_oserror_honors_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    policy_path = _make_policy_file(tmp_path)

    def boom(*_a: Any, **_k: Any) -> None:
        raise OSError("state dir unreadable")

    monkeypatch.setattr(cli, "_setup_logging", boom)
    kwargs: dict[str, Any] = {
        "runner": FakeRunner(),
        "env": _fake_env(),
        "home": tmp_path,
        "state_root": tmp_path / "state",
        "platform": "darwin",
    }
    rc = cli.quota_main(["--check", "--policy", str(policy_path)], **kwargs)
    assert rc == 0
    assert "WARN  drive-quota (local error:" in capsys.readouterr().out
    rc_json = cli.quota_main(
        ["--check", "--json", "--policy", str(policy_path)], **kwargs
    )
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["errors"]


def test_same_remote_name_with_different_content_never_overwrites(
    tmp_path: Path,
) -> None:
    policy_path = _make_policy_file(tmp_path, mode="offload", encryption="age")
    policy = core.load_policy(policy_path)
    state_root = tmp_path / "state"
    f = _write_archive(tmp_path / "backups/b.tar.zst", b"first", age_days=5)
    runner = FakeRunner()
    first = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=state_root,
        env=_fake_env(),
    )
    assert first.actions[0].status is OffloadActionStatus.DELETED
    assert not f.exists()

    _write_archive(tmp_path / "backups/b.tar.zst", b"second", age_days=5)
    runner2 = FakeRunner()
    second = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner2,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=state_root,
        env=_fake_env(),
    )
    assert second.actions[0].status is OffloadActionStatus.FAILED
    assert any(e.code is OffloadErrorCode.ERR_INVALID_INPUT for e in second.errors)
    assert not any(c[:2] == ["rclone", "copyto"] for c in runner2.calls)
    assert (tmp_path / "backups/b.tar.zst").exists()


def test_scheduled_fnox_failure_is_not_a_green_skip(tmp_path: Path) -> None:
    policy_path = _make_policy_file(tmp_path)
    common: dict[str, Any] = {
        "runner": FakeRunner(),
        "home": tmp_path,
        "state_root": tmp_path / "state",
        "platform": "darwin",
        "now": NOW,
    }
    argv = ["--apply", "--scheduled", "--policy", str(policy_path)]
    rc_unprovisioned = cli.run_main(
        argv,
        env={**BACKUP_AGE, "DOTFILES_OFFLOAD_FNOX_ERROR": "fnox unavailable on PATH"},
        **common,
    )
    assert rc_unprovisioned == 0
    rc_fnox_failed = cli.run_main(
        argv,
        env={**BACKUP_AGE, "DOTFILES_OFFLOAD_FNOX_ERROR": "fnox exited 1"},
        **common,
    )
    assert rc_fnox_failed == 2


def test_scheduled_without_apply_is_dry_run(tmp_path: Path) -> None:
    policy_path = _make_policy_file(tmp_path, mode="offload")
    archive = _write_archive(tmp_path / "backups/a.tar.zst", b"x", age_days=5)
    runner = FakeRunner()
    rc = cli.run_main(
        ["--scheduled", "--policy", str(policy_path)],
        runner=runner,
        env=_fake_env(),
        home=tmp_path,
        state_root=tmp_path / "state",
        platform="darwin",
        now=NOW,
    )
    assert rc == 0
    assert archive.exists()
    assert not any(c[:2] == ["rclone", "copyto"] for c in runner.calls)


def test_empty_client_id_refused_and_never_falls_back(tmp_path: Path) -> None:
    env = _fake_env()
    env["RCLONE_GDRIVE_CLIENT_ID"] = "   "
    with pytest.raises(core.CredentialsInvalidError, match="RCLONE_GDRIVE_CLIENT_ID"):
        core.load_credentials(env)

    policy_path = _make_policy_file(tmp_path)
    _write_archive(tmp_path / "backups/a.tar.zst", b"hello", age_days=20)
    runner = FakeRunner()
    rc = cli.run_main(
        ["--apply", "--scheduled", "--policy", str(policy_path)],
        runner=runner,
        env=env,
        home=tmp_path,
        state_root=tmp_path / "state",
        platform="darwin",
        now=NOW,
    )
    assert rc == 2
    assert not any(c[0] == "rclone" for c in runner.calls)


def test_ephemeral_rclone_config_permissions_and_cleanup_on_failure(
    tmp_path: Path, monkeypatch
) -> None:
    tmp_dir = tmp_path / "tmpdir"
    tmp_dir.mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_dir))
    monkeypatch.setattr(tempfile, "tempdir", None)

    policy_path = _make_policy_file(tmp_path, encryption="none")
    policy = core.load_policy(policy_path)
    _write_archive(tmp_path / "backups/a.tar.zst", b"payload", age_days=5)
    runner = FakeRunner(upload_rc=1)

    resp = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=tmp_path / "state",
        env=_fake_env(),
    )
    assert resp.actions[0].status is OffloadActionStatus.FAILED
    assert runner.observed_configs
    assert runner.observed_conf_dirs
    for conf_dir in runner.observed_conf_dirs:
        assert conf_dir.parent.resolve() == tmp_dir.resolve()
        assert not conf_dir.exists()
    for parent_mode, file_mode, text in runner.observed_configs:
        assert parent_mode == 0o700
        assert file_mode == 0o600
        assert "[gdrive]" in text
        assert "scope = drive.file" in text
        assert "123456-fakeclient.apps.example" in text
    assert list(tmp_dir.iterdir()) == []

    # Also verify ephemeral_rclone_config removes 0700 dir on exception
    seen_dir: Path | None = None
    with (
        pytest.raises(RuntimeError, match="boom"),
        core.ephemeral_rclone_config(
            "gdrive", "cid", "sec", '{"access_token":"x"}'
        ) as conf_path,
    ):
        seen_dir = conf_path.parent
        assert seen_dir.parent == tmp_dir
        assert seen_dir.exists()
        raise RuntimeError("boom")
    assert seen_dir is not None and not seen_dir.exists()


# ------------------------------------------------------------------ dry-run, pipeline, TOCTOU, manifest, age


@pytest.mark.parametrize("bad", [None, "", "0", "later"])
def test_offload_refuses_bad_age_before_upload_or_deletion(tmp_path: Path, bad) -> None:
    policy = core.load_policy(_make_policy_file(tmp_path, encryption="none"))
    archive = _write_archive(tmp_path / "backups/old.tar.zst", b"keep", age_days=51)
    runner = FakeRunner()
    env = _fake_env()
    if bad is None:
        env.pop("DOTFILES_BACKUP_LOCAL_DAYS")
    else:
        env["DOTFILES_BACKUP_LOCAL_DAYS"] = bad
    with pytest.raises(
        ValueError, match=r"DOTFILES_BACKUP_LOCAL_DAYS.*No files uploaded or deleted"
    ):
        core.run_offload(
            policy,
            OffloadHost.MAC,
            runner,
            NOW,
            apply=True,
            home=tmp_path,
            state_root=tmp_path / "state",
            env=env,
        )
    assert runner.calls == []
    assert archive.read_bytes() == b"keep"


def test_dry_run_never_calls_rclone_copy_or_age_or_unlink(tmp_path: Path) -> None:
    policy_path = _make_policy_file(tmp_path, mode="offload", encryption="age")
    policy = core.load_policy(policy_path)
    archive = _write_archive(tmp_path / "backups/old.tar.zst", b"old-data", age_days=30)
    runner = FakeRunner()

    resp = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner,
        NOW,
        apply=False,
        home=tmp_path,
        state_root=tmp_path / "state",
        env=BACKUP_AGE,
    )
    assert resp.apply is False
    assert resp.returns[0].code is CommonReturnCode.RET_DRY_RUN
    assert len(resp.actions) == 1
    assert resp.actions[0].status is OffloadActionStatus.PLANNED
    assert resp.actions[0].remote_path == "gdrive:Offload/mac/backups/old.tar.zst.age"
    assert runner.calls == []
    assert archive.exists()


def test_verify_failure_or_mismatch_never_deletes(tmp_path: Path) -> None:
    policy_path = _make_policy_file(tmp_path, mode="offload", encryption="none")
    policy = core.load_policy(policy_path)
    archive = _write_archive(
        tmp_path / "backups/old.tar.zst", b"real-bytes", age_days=30
    )

    bad_verify = FakeRunner(lsjson_rc=1)
    resp1 = core.run_offload(
        policy,
        OffloadHost.MAC,
        bad_verify,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=tmp_path / "state",
        env=_fake_env(),
    )
    assert resp1.actions[0].status is OffloadActionStatus.FAILED
    assert archive.exists()
    assert not (tmp_path / "state/dotfiles-v2/offload/manifest.jsonl").exists()

    mismatch = FakeRunner(
        remote_hashes={"gdrive:Offload/mac/backups/old.tar.zst": "0" * 64}
    )
    resp2 = core.run_offload(
        policy,
        OffloadHost.MAC,
        mismatch,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=tmp_path / "state",
        env=_fake_env(),
    )
    assert resp2.actions[0].status is OffloadActionStatus.FAILED
    assert any(e.code is OffloadErrorCode.ERR_CHECKSUM_MISMATCH for e in resp2.errors)
    assert archive.exists()
    assert not (tmp_path / "state/dotfiles-v2/offload/manifest.jsonl").exists()


def test_young_file_uploaded_and_verified_but_not_deleted(tmp_path: Path) -> None:
    policy_path = _make_policy_file(tmp_path, mode="offload", encryption="none")
    policy = core.load_policy(policy_path)
    archive = _write_archive(tmp_path / "backups/fresh.tar.zst", b"fresh", age_days=2)
    runner = FakeRunner()

    resp = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=tmp_path / "state",
        env=_fake_env(),
    )
    assert resp.actions[0].status is OffloadActionStatus.VERIFIED
    assert archive.exists()
    assert not (tmp_path / "state/dotfiles-v2/offload/manifest.jsonl").exists()


def test_copy_mode_rule_never_deletes_even_when_aged(tmp_path: Path) -> None:
    policy_path = _make_policy_file(tmp_path, host="pc", mode="copy", encryption="none")
    policy = core.load_policy(policy_path)
    archive = _write_archive(tmp_path / "backups/pc.tar.zst", b"pc-data", age_days=90)
    runner = FakeRunner()

    resp = core.run_offload(
        policy,
        OffloadHost.PC,
        runner,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=tmp_path / "state",
        env=_fake_env(),
    )
    assert resp.actions[0].status is OffloadActionStatus.VERIFIED
    assert archive.exists()
    assert not (tmp_path / "state/dotfiles-v2/offload/manifest.jsonl").exists()


def test_manifest_written_before_unlink_on_aged_verified_offload(
    tmp_path: Path, monkeypatch
) -> None:
    policy_path = _make_policy_file(tmp_path, mode="offload", encryption="none")
    policy = core.load_policy(policy_path)
    archive = _write_archive(
        tmp_path / "backups/aged.tar.zst", b"aged-bytes", age_days=20
    )
    manifest = tmp_path / "state/dotfiles-v2/offload/manifest.jsonl"

    saw_manifest_before_unlink: list[bool] = []
    real_unlink = Path.unlink

    def spy_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == archive:
            saw_manifest_before_unlink.append(
                manifest.is_file() and "aged.tar.zst" in manifest.read_text()
            )
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", spy_unlink)
    runner = FakeRunner()
    resp = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=tmp_path / "state",
        env=_fake_env(),
    )
    assert resp.actions[0].status is OffloadActionStatus.DELETED
    assert saw_manifest_before_unlink == [True]
    assert not archive.exists()
    lines = manifest.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["plaintext_sha256"] == _sha256_bytes(b"aged-bytes")
    assert rec["remote_path"] == "gdrive:Offload/mac/backups/aged.tar.zst"


def test_toctou_guard_refuses_delete_if_size_or_mtime_changes(
    tmp_path: Path,
) -> None:
    policy_path = _make_policy_file(tmp_path, mode="offload", encryption="none")
    policy = core.load_policy(policy_path)
    archive = _write_archive(tmp_path / "backups/mut.tar.zst", b"original", age_days=20)

    class MutatingRunner(FakeRunner):
        def __call__(self, argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
            res = super().__call__(argv, timeout)
            if len(argv) > 1 and argv[0] == "rclone" and argv[1] == "lsjson":
                archive.write_bytes(b"mutated-concurrently")
            return res

    runner = MutatingRunner()
    resp = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=tmp_path / "state",
        env=_fake_env(),
    )
    assert resp.actions[0].status is OffloadActionStatus.FAILED
    assert any(e.code is OffloadErrorCode.ERR_TOCTOU_CHANGED for e in resp.errors)
    assert archive.exists()
    assert not (tmp_path / "state/dotfiles-v2/offload/manifest.jsonl").exists()


def test_age_staging_encrypts_verifies_and_cleans_up_even_on_error(
    tmp_path: Path,
) -> None:
    policy_path = _make_policy_file(tmp_path, mode="offload", encryption="age")
    policy = core.load_policy(policy_path)
    archive = _write_archive(
        tmp_path / "backups/sec.tar.zst", b"secret-zip", age_days=20
    )
    state_root = tmp_path / "state"

    runner_ok = FakeRunner()
    resp_ok = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner_ok,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=state_root,
        env=_fake_env(),
    )
    assert resp_ok.actions[0].status is OffloadActionStatus.DELETED
    assert any(c[0] == "age" and "-r" in c for c in runner_ok.calls)
    assert list((state_root / "dotfiles-v2/offload/stage").glob("*")) == []
    assert not archive.exists()

    archive2 = _write_archive(
        tmp_path / "backups/fail.tar.zst", b"secret-zip-2", age_days=20
    )
    runner_fail = FakeRunner(upload_rc=1)
    resp_fail = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner_fail,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=state_root,
        env=_fake_env(),
    )
    assert resp_fail.actions[0].status is OffloadActionStatus.FAILED
    assert list((state_root / "dotfiles-v2/offload/stage").glob("*")) == []
    assert archive2.exists()


def test_verify_fallback_hashsum_when_lsjson_lacks_sha256(tmp_path: Path) -> None:
    policy_path = _make_policy_file(tmp_path, mode="copy", encryption="none")
    policy = core.load_policy(policy_path)
    payload = b"fallback-payload"
    _write_archive(tmp_path / "backups/fb.tar.zst", payload, age_days=5)
    runner = FakeRunner(
        remote_hashes={"gdrive:Offload/mac/backups/fb.tar.zst": _sha256_bytes(payload)},
        omit_lsjson_sha256=True,
    )
    resp = core.verify_offload(
        policy,
        OffloadHost.MAC,
        runner,
        NOW,
        home=tmp_path,
        state_root=tmp_path / "state",
        env=_fake_env(),
    )
    assert resp.actions[0].status is OffloadActionStatus.VERIFIED
    assert any(c[:2] == ["rclone", "hashsum"] for c in runner.calls)


def test_flock_busy_skips_scheduled_and_fails_interactive(
    tmp_path: Path, capsys
) -> None:
    policy_path = _make_policy_file(tmp_path)
    state_root = tmp_path / "state"
    lock_dir = state_root / "dotfiles-v2/offload"
    lock_dir.mkdir(parents=True)
    lock_path = lock_dir / "run.lock"
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            rc_sched = cli.run_main(
                ["--apply", "--scheduled", "--policy", str(policy_path)],
                runner=FakeRunner(),
                env=_fake_env(),
                home=tmp_path,
                state_root=state_root,
                platform="darwin",
                now=NOW,
            )
            assert rc_sched == 0
            assert "busy" in capsys.readouterr().out

            rc_inter = cli.run_main(
                ["--apply", "--policy", str(policy_path)],
                runner=FakeRunner(),
                env=_fake_env(),
                home=tmp_path,
                state_root=state_root,
                platform="darwin",
                now=NOW,
            )
            assert rc_inter == 1
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


# ------------------------------------------------------------------ quota


@pytest.mark.parametrize(
    ("used", "other", "expected_level"),
    [
        (100, 100, OffloadQuotaLevel.OK),  # 20%
        (400, 390, OffloadQuotaLevel.OK),  # 79%
        (500, 410, OffloadQuotaLevel.WARN),  # 91%
        (500, 420, OffloadQuotaLevel.FAIL),  # 92% (fail threshold)
        (500, 300, OffloadQuotaLevel.WARN),  # 80%
        (600, 350, OffloadQuotaLevel.FAIL),  # 95%
    ],
)
def test_quota_maps_pooled_usage_to_levels_and_caches(
    tmp_path: Path, used: int, other: int, expected_level: OffloadQuotaLevel, capsys
) -> None:
    policy_path = _make_policy_file(tmp_path)
    policy = core.load_policy(policy_path)
    total = 1000
    runner = FakeRunner(
        about_payload={
            "total": total,
            "used": used,
            "trashed": 10,
            "other": other,
            "free": total - used - other,
        }
    )
    state_root = tmp_path / "state"
    q1 = core.fetch_quota(
        policy, runner, state_root=state_root, env=_fake_env(), now_s=1000.0
    )
    assert q1.pooled_used == used + other
    assert q1.level is expected_level
    assert q1.cached is False
    cache_file = state_root / "dotfiles-v2/offload/quota-cache.json"
    assert stat.S_IMODE(cache_file.stat().st_mode) == 0o600

    # Within 15-min TTL -> cache hit, no rclone about call
    calls_before = len(runner.calls)
    q2 = core.fetch_quota(
        policy, runner, state_root=state_root, env=_fake_env(), now_s=1200.0
    )
    assert q2.cached is True
    assert len(runner.calls) == calls_before

    # Doctor `--check` never exits non-zero even at FAIL
    rc = cli.quota_main(
        ["--check", "--policy", str(policy_path)],
        runner=runner,
        env=_fake_env(),
        home=tmp_path,
        state_root=state_root,
        platform="darwin",
        now_s=1200.0,
    )
    assert rc == 0
    out_check = capsys.readouterr().out
    expected_prefix = {
        OffloadQuotaLevel.OK: "OK    drive-quota",
        OffloadQuotaLevel.WARN: "WARN  drive-quota",
        OffloadQuotaLevel.FAIL: "WARN  drive-quota (fail)",
    }[expected_level]
    assert out_check.startswith(expected_prefix)
    assert "[cached]" in out_check

    # Interactive `quota` exits non-zero on FAIL (0 on OK/WARN)
    rc_inter = cli.quota_main(
        ["--policy", str(policy_path)],
        runner=runner,
        env=_fake_env(),
        home=tmp_path,
        state_root=state_root,
        platform="darwin",
        now_s=1200.0,
    )
    assert rc_inter == (1 if expected_level is OffloadQuotaLevel.FAIL else 0)
    capsys.readouterr()


# ------------------------------------------------------------------ wiring & config invariants


def test_scheduling_fnox_and_task_wrappers_wired(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location(
        "pc_system_apply", ROOT / "tasks/py/pc_system_apply.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert "drive-offload" in mod.USER_SYSTEMD_UNITS
    assert "drive-offload-timer" in mod.USER_SYSTEMD_UNITS

    pitchfork_cfg = tomllib.loads(
        (ROOT / "unix/home/.config/pitchfork/config.toml").read_text(encoding="utf-8")
    )
    daemon = pitchfork_cfg["daemons"]["drive-offload"]
    assert daemon["run"].endswith("; mise -C ~ run offload:run --apply --scheduled")
    assert daemon["cron"]["schedule"] == "0 11 5 * * *"

    pc_cfg = tomllib.loads(
        (ROOT / "unix/home/.config/mise/config.pc.toml").read_text(encoding="utf-8")
    )
    units = pc_cfg["bootstrap"]["linux"]["systemd"]["units"]
    assert "drive-offload" in units
    assert "drive-offload-timer" in units
    assert units["drive-offload-timer"]["unit"] == "drive-offload"

    for fnox_name in ("config.toml", "config.pc.toml"):
        fnox_cfg = tomllib.loads(
            (ROOT / f"unix/home/.config/fnox/{fnox_name}").read_text(encoding="utf-8")
        )
        profile = fnox_cfg["profiles"]["gdrive"]
        assert profile["inherits"] == ["doppler-auth"]
        assert set(profile["secrets"]) == {
            "RCLONE_GDRIVE_CLIENT_ID",
            "RCLONE_GDRIVE_CLIENT_SECRET",
            "RCLONE_GDRIVE_TOKEN",
        }
        for spec_val in profile["secrets"].values():
            if isinstance(spec_val, dict):
                assert "if_missing" not in spec_val
    mac_fnox = tomllib.loads(
        (ROOT / "unix/home/.config/fnox/config.toml").read_text(encoding="utf-8")
    )
    client_prof = mac_fnox["profiles"]["gdrive-client"]
    assert client_prof["inherits"] == ["doppler-auth"]
    assert set(client_prof["secrets"]) == {
        "RCLONE_GDRIVE_CLIENT_ID",
        "RCLONE_GDRIVE_CLIENT_SECRET",
    }

    launch = ROOT / "unix/home/.config/mise/lib/offload/launch.sh"
    for wanted in ("-P gdrive --no-defaults exec --", "config.pc.toml", "vm-env.sh"):
        assert wanted in launch.read_text(encoding="utf-8")
    for task_name in ("run", "verify", "quota"):
        task_path = ROOT / f"unix/home/.config/mise/tasks/offload/{task_name}"
        assert '&& pwd -P)/offload/launch.sh"' in task_path.read_text(encoding="utf-8")

    # Execute actual bash wrappers with a failing fake fnox to verify offline/unprovisioned fallback.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_fnox = bindir / "fnox"
    fake_fnox.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
    fake_fnox.chmod(0o755)
    fake_sysctl = bindir / "sysctl"
    fake_sysctl.write_text("#!/bin/sh\necho 0\n", encoding="utf-8")
    fake_sysctl.chmod(0o755)
    fake_tmpdir = tmp_path / "wrap-tmp"
    fake_tmpdir.mkdir()
    (tmp_path / ".config/dotfiles-v2").mkdir(parents=True)
    if sys.platform.startswith("linux"):
        (tmp_path / ".config/dotfiles-v2/pc-env.sh").write_text(
            "export DOTFILES_PC=1\n", encoding="utf-8"
        )
        host = "pc"
    else:
        host = "mac"

    in_container = sys.platform.startswith("linux") and (
        Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()
    )
    expected_error = (
        "ERR_HOST_UNSUPPORTED" if in_container else "ERR_CREDENTIALS_MISSING"
    )
    quota_reason = "not an offload fleet host" if in_container else "not provisioned"

    policy_path = _make_policy_file(
        tmp_path, host=host, mode="copy" if host == "pc" else "offload"
    )
    _write_archive(tmp_path / "backups/demo.tar.zst", b"demo", age_days=20)
    env = {
        **BACKUP_AGE,
        "HOME": str(tmp_path),
        "TMPDIR": str(fake_tmpdir),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PATH": f"{bindir}:{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin",
        "usage_policy": str(policy_path),
        "usage_json": "true",
    }
    res_run = subprocess.run(
        ["bash", str(ROOT / "unix/home/.config/mise/tasks/offload/run")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    run_payload = json.loads(res_run.stdout)
    if in_container:
        assert res_run.returncode == 2
        assert run_payload["returns"][0]["code"] == "RET_PARTIAL"
        assert run_payload["errors"][0]["code"] == expected_error
        assert run_payload["actions"] == []
    else:
        assert res_run.returncode == 0, res_run.stderr
        assert run_payload["actions"][0]["status"] == "planned"

    res_sched = subprocess.run(
        ["bash", str(ROOT / "unix/home/.config/mise/tasks/offload/run")],
        env={**env, "usage_apply": "true", "usage_scheduled": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_sched.returncode == 0, res_sched.stderr
    sched_payload = json.loads(res_sched.stdout)
    assert sched_payload["returns"][0]["code"] == "RET_SKIPPED"
    assert sched_payload["errors"][0]["code"] == expected_error

    res_verify = subprocess.run(
        ["bash", str(ROOT / "unix/home/.config/mise/tasks/offload/verify")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_verify.returncode == 2
    ver_payload = json.loads(res_verify.stdout)
    assert ver_payload["returns"][0]["code"] == "RET_PARTIAL"
    assert ver_payload["errors"][0]["code"] == expected_error

    res_quota = subprocess.run(
        ["bash", str(ROOT / "unix/home/.config/mise/tasks/offload/quota")],
        env={**env, "usage_json": "false", "usage_check": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_quota.returncode == 0, res_quota.stderr
    assert "SKIP: drive-quota" in res_quota.stdout
    assert quota_reason in res_quota.stdout

    res_quota_json = subprocess.run(
        ["bash", str(ROOT / "unix/home/.config/mise/tasks/offload/quota")],
        env={**env, "usage_json": "true", "usage_check": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_quota_json.returncode == 0, res_quota_json.stderr
    quota_payload = json.loads(res_quota_json.stdout)
    assert quota_payload["returns"][0]["code"] == "RET_SKIPPED"
    assert quota_payload["errors"][0]["code"] == expected_error
    assert quota_reason in quota_payload["errors"][0]["message"]

    # A file in place of the state directory fails before logging is configured.
    blocked = subprocess.run(
        res_quota_json.args,
        env={**env, "usage_check": "true", "XDG_STATE_HOME": str(policy_path)},
        capture_output=True,
        text=True,
        check=True,
    )
    partial = json.loads(blocked.stdout)
    assert partial["errors"][0]["code"] == "ERR_QUOTA_FAILED"
    assert partial["returns"][0]["code"] == "RET_PARTIAL"
    assert list(fake_tmpdir.iterdir()) == []


def test_future_mtime_not_deleted(tmp_path: Path) -> None:
    policy_path = _make_policy_file(tmp_path, mode="offload", encryption="none")
    policy = core.load_policy(policy_path)
    archive = _write_archive(tmp_path / "backups/future.tar.zst", b"fut", age_days=-3)
    runner = FakeRunner()
    resp = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=tmp_path / "state",
        env=_fake_env(),
    )
    assert resp.actions[0].status is OffloadActionStatus.VERIFIED
    assert archive.exists()


def test_lsjson_rejects_dir_and_non_hex_sha256(tmp_path: Path) -> None:
    conf = tmp_path / "rclone.conf"
    conf.write_text("[gdrive]\n", encoding="utf-8")

    def dir_runner(argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
        del argv, timeout
        return (
            0,
            json.dumps(
                [{"Name": "x.tar.zst", "IsDir": True, "Hashes": {"sha256": "a" * 64}}]
            ),
            "",
        )

    ok_dir, sha_dir, note_dir = core.verify_remote_sha256(
        dir_runner, conf, "gdrive:Offload/mac/backups/x.tar.zst", "a" * 64
    )
    assert not ok_dir
    assert sha_dir is None
    assert note_dir == "remote object missing"

    def bad_hex_runner(argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
        del timeout
        if argv[1] == "lsjson":
            return (
                0,
                json.dumps([{"Name": "x.tar.zst", "Hashes": {"sha256": "z" * 64}}]),
                "",
            )
        return 0, "not-64-hex  x.tar.zst\n", ""

    ok_hex, sha_hex, note_hex = core.verify_remote_sha256(
        bad_hex_runner, conf, "gdrive:Offload/mac/backups/x.tar.zst", "a" * 64
    )
    assert not ok_hex
    assert sha_hex is None
    assert note_hex == "rclone hashsum sha256 produced no digest"

    def present_runner(argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
        del argv, timeout
        return (
            0,
            json.dumps([{"Name": "x.tar.zst", "Hashes": {"sha256": "a" * 64}}]),
            "",
        )

    ok_none, _, note_none = core.verify_remote_sha256(
        present_runner,
        conf,
        "gdrive:Offload/mac/backups/x.tar.zst",
        None,  # ty: ignore[invalid-argument-type]
    )
    assert not ok_none
    assert "no expected digest" in (note_none or "")


def test_ctime_change_is_detected_by_toctou_guard(tmp_path: Path) -> None:
    f = _write_archive(tmp_path / "backups/c.tar.zst", b"data", age_days=5)
    policy = core.load_policy(_make_policy_file(tmp_path))
    (cand,) = core.plan_candidates(policy, OffloadHost.MAC, NOW, home=tmp_path)
    assert core._check_candidate_unchanged(cand) is None
    cand.ctime_ns -= 1
    assert core._check_candidate_unchanged(cand) is not None
    assert f.exists()


def test_quota_check_warns_on_invalid_credentials(tmp_path: Path, capsys) -> None:
    policy_path = _make_policy_file(tmp_path)
    env = _fake_env()
    env["RCLONE_GDRIVE_CLIENT_ID"] = ""
    rc = cli.quota_main(
        ["--check", "--policy", str(policy_path)],
        runner=FakeRunner(),
        env=env,
        home=tmp_path,
        state_root=tmp_path / "state",
        platform="darwin",
    )
    assert rc == 0
    assert capsys.readouterr().out.startswith("WARN  drive-quota (credentials invalid:")

    rc_json = cli.quota_main(
        ["--check", "--json", "--policy", str(policy_path)],
        runner=FakeRunner(),
        env=env,
        home=tmp_path,
        state_root=tmp_path / "state",
        platform="darwin",
    )
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["returns"][0]["code"] == "RET_SKIPPED"
    assert payload["errors"][0]["code"] == "ERR_CREDENTIALS_INVALID"


# ------------------------------------------------------------------ Round 1 regression & edge tests


def test_quota_cache_invalidation_refresh_corrupt_and_about_error(
    tmp_path: Path,
) -> None:
    policy_path = _make_policy_file(tmp_path)
    policy = core.load_policy(policy_path)
    state_root = tmp_path / "state"
    runner = FakeRunner(
        about_payload={
            "total": 1000,
            "used": 200,
            "trashed": 0,
            "other": 0,
            "free": 800,
        }
    )

    q1 = core.fetch_quota(
        policy, runner, state_root=state_root, env=_fake_env(), now_s=1000.0
    )
    assert q1.level is OffloadQuotaLevel.OK
    assert q1.cached is False

    # Past 900s TTL -> re-queries
    runner.about_payload = {
        "total": 1000,
        "used": 850,
        "trashed": 0,
        "other": 0,
        "free": 150,
    }
    q2 = core.fetch_quota(
        policy, runner, state_root=state_root, env=_fake_env(), now_s=1901.0
    )
    assert q2.cached is False
    assert q2.level is OffloadQuotaLevel.WARN

    # --refresh bypasses TTL
    runner.about_payload = {
        "total": 1000,
        "used": 950,
        "trashed": 0,
        "other": 0,
        "free": 50,
    }
    q3 = core.fetch_quota(
        policy,
        runner,
        state_root=state_root,
        refresh=True,
        env=_fake_env(),
        now_s=1910.0,
    )
    assert q3.cached is False
    assert q3.level is OffloadQuotaLevel.FAIL

    # Threshold change recomputes level from cached bytes without rclone call
    calls_before = len(runner.calls)
    relaxed = policy.model_copy(
        update={
            "limits": policy.limits.model_copy(
                update={"quota_warn_percent": 98, "quota_fail_percent": 99}
            )
        }
    )
    q_recomputed = core.fetch_quota(
        relaxed, runner, state_root=state_root, env=_fake_env(), now_s=1920.0
    )
    assert q_recomputed.cached is True
    assert q_recomputed.level is OffloadQuotaLevel.OK
    assert len(runner.calls) == calls_before

    # Different remote_name misses cache
    other_remote = policy.model_copy(update={"remote_name": "gdrive2"})
    q_other = core.fetch_quota(
        other_remote, runner, state_root=state_root, env=_fake_env(), now_s=1925.0
    )
    assert q_other.cached is False

    # Corrupt cache is ignored cleanly and rewritten
    cache_file = state_root / "dotfiles-v2/offload/quota-cache.json"
    cache_file.write_text("{not-json", encoding="utf-8")
    q_recovered = core.fetch_quota(
        policy, runner, state_root=state_root, env=_fake_env(), now_s=1930.0
    )
    assert q_recovered.cached is False

    # `rclone about` non-zero raises RuntimeError
    failing_runner = FakeRunner(about_rc=1)
    with pytest.raises(RuntimeError, match="rclone about failed"):
        core.fetch_quota(
            policy,
            failing_runner,
            state_root=state_root,
            refresh=True,
            env=_fake_env(),
            now_s=2000.0,
        )


def test_verify_offload_with_age_receipts_and_cli_exit(tmp_path: Path, capsys) -> None:
    policy_path = _make_policy_file(tmp_path, mode="copy", encryption="age")
    policy = core.load_policy(policy_path)
    a_ok = _write_archive(tmp_path / "backups/ok.tar.zst", b"ok-data", age_days=5)
    a_bad = _write_archive(tmp_path / "backups/bad.tar.zst", b"bad-data", age_days=5)
    a_orphan = _write_archive(
        tmp_path / "backups/orphan.tar.zst", b"no-receipt", age_days=5
    )

    state_root = tmp_path / "state"
    runner = FakeRunner()
    run_resp = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=state_root,
        env=_fake_env(),
    )
    assert run_resp.returns[0].code is CommonReturnCode.RET_OK
    assert all(x.exists() for x in (a_ok, a_bad, a_orphan))

    # Corrupt remote digest for `bad.tar.zst.age` and strip `orphan`'s receipt from uploads.jsonl
    runner.remote_hashes["gdrive:Offload/mac/backups/bad.tar.zst.age"] = "0" * 64
    uploads_path = state_root / "dotfiles-v2/offload/uploads.jsonl"
    kept_lines = [
        line
        for line in uploads_path.read_text(encoding="utf-8").splitlines()
        if "orphan.tar.zst" not in line
    ]
    kept_lines.append("{corrupt json line should be skipped")
    kept_lines.append(
        json.dumps(
            {
                "src_path": str(a_orphan),
                "src_sha256": _sha256_bytes(b"no-receipt"),
                "remote_sha256": "not-hex",
                "remote_full": "gdrive:Offload/mac/backups/orphan.tar.zst.age",
            }
        )
    )
    uploads_path.write_text("\n".join(kept_lines) + "\n", encoding="utf-8")

    ver_resp = core.verify_offload(
        policy,
        OffloadHost.MAC,
        runner,
        NOW,
        home=tmp_path,
        state_root=state_root,
        env=_fake_env(),
    )
    by_name = {Path(a.source_path).name: a for a in ver_resp.actions}
    assert by_name["ok.tar.zst"].status is OffloadActionStatus.VERIFIED
    assert by_name["bad.tar.zst"].status is OffloadActionStatus.FAILED
    assert by_name["orphan.tar.zst"].status is OffloadActionStatus.FAILED
    assert "no recorded ciphertext sha256" in (by_name["orphan.tar.zst"].note or "")
    assert ver_resp.returns[0].code is CommonReturnCode.RET_PARTIAL

    rc_cli = cli.verify_main(
        ["--json", "--policy", str(policy_path)],
        runner=runner,
        env=_fake_env(),
        home=tmp_path,
        state_root=state_root,
        platform="darwin",
        now=NOW,
    )
    assert rc_cli == 1
    assert json.loads(capsys.readouterr().out)["returns"][0]["code"] == "RET_PARTIAL"


def test_unchanged_age_receipt_reused_without_reencrypt_or_upload(
    tmp_path: Path,
) -> None:
    policy_path = _make_policy_file(tmp_path, mode="copy", encryption="age")
    policy = core.load_policy(policy_path)
    _write_archive(tmp_path / "backups/same.tar.zst", b"stable-data", age_days=5)
    runner = FakeRunner()
    state_root = tmp_path / "state"

    r1 = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=state_root,
        env=_fake_env(),
    )
    assert r1.actions[0].status is OffloadActionStatus.VERIFIED
    age_calls_1 = sum(1 for c in runner.calls if c[0] == "age")
    copy_calls_1 = sum(1 for c in runner.calls if c[:2] == ["rclone", "copyto"])
    assert age_calls_1 == 1 and copy_calls_1 == 1

    # Second run reuses upload receipt + verifies remote hash without age or copyto
    r2 = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=state_root,
        env=_fake_env(),
    )
    assert r2.actions[0].status is OffloadActionStatus.VERIFIED
    assert sum(1 for c in runner.calls if c[0] == "age") == 1
    assert sum(1 for c in runner.calls if c[:2] == ["rclone", "copyto"]) == 1


def test_per_run_max_transfer_budget_and_limit_abort(tmp_path: Path) -> None:
    raw = json.loads(POLICY_ASSET.read_text(encoding="utf-8"))
    raw["limits"]["max_transfer"] = "10"
    raw["rules"] = [
        {
            "id": "r1",
            "host": "mac",
            "source_dir": "backups",
            "include_globs": ["*.tar.zst"],
            "exclude_globs": [],
            "min_age_days": 0,
            "remote_prefix": "mac/backups",
            "mode": "copy",
            "encryption": "none",
        }
    ]
    p = tmp_path / "policy-budget.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    policy = core.load_policy(p)
    _write_archive(tmp_path / "backups/01.tar.zst", b"123456", age_days=5)
    _write_archive(tmp_path / "backups/02.tar.zst", b"123456", age_days=5)

    runner = FakeRunner()
    resp = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=tmp_path / "state",
        env=_fake_env(),
    )
    by_name = {Path(a.source_path).name: a for a in resp.actions}
    assert by_name["01.tar.zst"].status is OffloadActionStatus.VERIFIED
    assert by_name["02.tar.zst"].status is OffloadActionStatus.SKIPPED
    assert "max_transfer budget" in (by_name["02.tar.zst"].note or "")

    # Also abort remaining files when rclone reports max-transfer limit error
    raw["limits"]["max_transfer"] = "100G"
    p.write_text(json.dumps(raw), encoding="utf-8")
    policy2 = core.load_policy(p)
    runner2 = FakeRunner(limit_on_upload_call=1)
    resp2 = core.run_offload(
        policy2,
        OffloadHost.MAC,
        runner2,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=tmp_path / "state2",
        env=_fake_env(),
    )
    assert any(
        c[:2] == ["rclone", "copyto"] and "--immutable" in c for c in runner.calls
    )
    assert [a.status for a in resp2.actions] == [
        OffloadActionStatus.FAILED,
        OffloadActionStatus.SKIPPED,
    ]
    assert sum(1 for c in runner2.calls if c[:2] == ["rclone", "copyto"]) == 1
    assert any(e.code is OffloadErrorCode.ERR_UPLOAD_FAILED for e in resp2.errors)


def test_remote_collision_aborts_both_without_unlink(tmp_path: Path) -> None:
    policy_path = _make_policy_file(tmp_path, mode="offload", encryption="age")
    policy = core.load_policy(policy_path)
    plain = _write_archive(tmp_path / "backups/dup.tar.zst", b"plain", age_days=5)
    already_enc = _write_archive(
        tmp_path / "backups/dup.tar.zst.age", b"cipher", age_days=5
    )
    runner = FakeRunner()
    resp = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=tmp_path / "state",
        env=_fake_env(),
    )
    assert plain.exists() and already_enc.exists()
    assert all(a.status is OffloadActionStatus.FAILED for a in resp.actions)
    assert not any(c[:2] == ["rclone", "copyto"] for c in runner.calls)


def test_pre_and_post_age_toctou_and_symlinks_never_delete(tmp_path: Path) -> None:
    policy_path = _make_policy_file(tmp_path, mode="offload", encryption="age")
    policy = core.load_policy(policy_path)
    src = _write_archive(tmp_path / "backups/race.tar.zst", b"before-age", age_days=5)
    (tmp_path / "backups/dir.tar.zst").mkdir()
    target = tmp_path / "outside.tar.zst"
    target.write_bytes(b"secret")
    (tmp_path / "backups/link.tar.zst").symlink_to(target)

    # Mutate during age -> pre-upload TOCTOU catches it
    runner_pre = FakeRunner(mutate_during_age=(src, b"changed!!"))
    resp_pre = core.run_offload(
        policy,
        OffloadHost.MAC,
        runner_pre,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=tmp_path / "state1",
        env=_fake_env(),
    )
    assert len(resp_pre.actions) == 1
    assert resp_pre.actions[0].status is OffloadActionStatus.FAILED
    assert src.exists() and target.exists()

    # Inode swap of same size and mtime after copy -> caught by inode check
    src2 = _write_archive(tmp_path / "backups/swap.tar.zst", b"same-size!", age_days=5)
    st = src2.stat()

    class SwapRunner(FakeRunner):
        def __call__(self, argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
            res = super().__call__(argv, timeout)
            if list(argv)[:2] == ["rclone", "copyto"]:
                tmp_new = tmp_path / "backups/swap.tmp"
                tmp_new.write_bytes(b"same-size!")
                os.utime(tmp_new, ns=(st.st_atime_ns, st.st_mtime_ns))
                tmp_new.replace(src2)
            return res

    resp_swap = core.run_offload(
        policy,
        OffloadHost.MAC,
        SwapRunner(),
        NOW,
        apply=True,
        home=tmp_path,
        state_root=tmp_path / "state2",
        env=_fake_env(),
    )
    by_name = {Path(a.source_path).name: a for a in resp_swap.actions}
    assert by_name["swap.tar.zst"].status is OffloadActionStatus.FAILED
    assert any(e.code is OffloadErrorCode.ERR_TOCTOU_CHANGED for e in resp_swap.errors)
    assert src2.exists()


def test_credential_and_path_validation_hardening(tmp_path: Path) -> None:
    bad_newline = _fake_env()
    bad_newline["RCLONE_GDRIVE_CLIENT_SECRET"] = "abc\n[evil]\ntype = local"
    with pytest.raises(core.CredentialsInvalidError, match="single line"):
        core.load_credentials(bad_newline)

    bad_bracket = _fake_env()
    bad_bracket["RCLONE_GDRIVE_CLIENT_ID"] = "bad[id]"
    with pytest.raises(core.CredentialsInvalidError, match="INI bracket"):
        core.load_credentials(bad_bracket)

    nested_placeholder = _fake_env()
    nested_placeholder["RCLONE_GDRIVE_TOKEN"] = json.dumps(
        {"access_token": "fnox-placeholder-token"}
    )
    with pytest.raises(core.CredentialsInvalidError, match="proxy placeholder"):
        core.load_credentials(nested_placeholder)

    with (
        pytest.raises(core.CredentialsInvalidError, match="invalid remote_name"),
        core.ephemeral_rclone_config(
            "bad remote!", "cid", "sec", '{"access_token":"x"}'
        ),
    ):
        pass

    for bad_sub in (".", "..", "a/./b", "a/", "~/b", "a:b", " a "):
        with pytest.raises(ValueError, match="clean relative path"):
            core._validate_rel_subpath(bad_sub, field="source_dir")

    # Symlinked source_dir under HOME is never traversed
    real_dir = tmp_path / "real_outside"
    real_dir.mkdir()
    _write_archive(real_dir / "x.tar.zst", b"x", age_days=5)
    (tmp_path / "backups").symlink_to(real_dir)
    policy = core.load_policy(_make_policy_file(tmp_path))
    assert core.plan_candidates(policy, OffloadHost.MAC, NOW, home=tmp_path) == []


def test_age_failure_cleans_up_temp_and_manifest_hashes_differ(
    tmp_path: Path, capsys
) -> None:
    policy_path = _make_policy_file(tmp_path, mode="copy", encryption="age")
    policy = core.load_policy(policy_path)
    _write_archive(tmp_path / "backups/a.tar.zst", b"hello-age", age_days=5)

    # age failure skips copyto and returns exit 1 + RET_PARTIAL in --json
    fail_runner = FakeRunner(age_rc=2)
    rc_fail = cli.run_main(
        ["--apply", "--json", "--policy", str(policy_path)],
        runner=fail_runner,
        env=_fake_env(),
        home=tmp_path,
        state_root=tmp_path / "state-fail",
        platform="darwin",
        now=NOW,
    )
    assert rc_fail == 1
    payload_fail = json.loads(capsys.readouterr().out)
    assert payload_fail["returns"][0]["code"] == "RET_PARTIAL"
    assert not any(c[:2] == ["rclone", "copyto"] for c in fail_runner.calls)

    # Success records distinct plaintext src_sha256 vs ciphertext remote_sha256
    ok_runner = FakeRunner()
    state_root = tmp_path / "state-ok"
    core.run_offload(
        policy,
        OffloadHost.MAC,
        ok_runner,
        NOW,
        apply=True,
        home=tmp_path,
        state_root=state_root,
        env=_fake_env(),
    )
    uploads = [
        json.loads(line)
        for line in (state_root / "dotfiles-v2/offload/uploads.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert len(uploads) == 1
    assert uploads[0]["plaintext_sha256"] == _sha256_bytes(b"hello-age")
    assert uploads[0]["remote_sha256"] == _sha256_bytes(b"AGE-CIPHER:hello-age")
    assert uploads[0]["plaintext_sha256"] != uploads[0]["remote_sha256"]
    copy_cmd = next(c for c in ok_runner.calls if c[:2] == ["rclone", "copyto"])
    for flag in (
        "--drive-scope",
        "drive.file",
        "--max-transfer",
        "--tpslimit",
    ):
        assert flag in copy_cmd


def test_rule_filter_unknown_rule_and_exclude_globs(tmp_path: Path, capsys) -> None:
    raw = json.loads(POLICY_ASSET.read_text(encoding="utf-8"))
    raw["rules"] = [
        {
            "id": "r1",
            "host": "mac",
            "source_dir": "backups/r1",
            "include_globs": ["*.tar.zst"],
            "exclude_globs": ["*.part"],
            "min_age_days": 0,
            "remote_prefix": "mac/r1",
            "mode": "copy",
            "encryption": "none",
        },
        {
            "id": "r2",
            "host": "mac",
            "source_dir": "backups/r2",
            "include_globs": ["*.tar.zst"],
            "exclude_globs": [],
            "min_age_days": 0,
            "remote_prefix": "mac/r2",
            "mode": "copy",
            "encryption": "none",
        },
    ]
    p = tmp_path / "multi.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    policy = core.load_policy(p)
    _write_archive(tmp_path / "backups/r1/a.tar.zst", b"a", age_days=5)
    _write_archive(tmp_path / "backups/r1/a.tar.zst.part", b"part", age_days=5)
    _write_archive(tmp_path / "backups/r2/b.tar.zst", b"b", age_days=5)

    resp = core.run_offload(
        policy,
        OffloadHost.MAC,
        FakeRunner(),
        NOW,
        apply=False,
        rule_id="r1",
        home=tmp_path,
        state_root=tmp_path / "state",
        env=BACKUP_AGE,
    )
    assert [Path(a.source_path).name for a in resp.actions] == ["a.tar.zst"]

    rc_unknown = cli.run_main(
        ["--rule", "nonexistent", "--json", "--policy", str(p)],
        runner=FakeRunner(),
        env=BACKUP_AGE,
        home=tmp_path,
        state_root=tmp_path / "state",
        platform="darwin",
        now=NOW,
    )
    assert rc_unknown == 2
    assert json.loads(capsys.readouterr().out)["returns"][0]["code"] == "RET_PARTIAL"
    assert (tmp_path / "state/dotfiles-v2/offload/offload.log.jsonl").exists()


def test_default_offload_runner_scrubs_ambient_rclone_env(monkeypatch) -> None:
    monkeypatch.setenv("RCLONE_CONFIG", "/should/be/stripped")
    monkeypatch.setenv("RCLONE_TPSLIMIT", "999")
    monkeypatch.setenv("RCLONE_GDRIVE_CLIENT_ID", "keep-me")
    rc, out, err = core.default_offload_runner(
        [
            sys.executable,
            "-c",
            (
                "import os, json; "
                "print(json.dumps({k: v for k, v in os.environ.items() if k.startswith('RCLONE_')}))"
            ),
        ],
        timeout=10.0,
    )
    assert rc == 0, err
    assert json.loads(out) == {"RCLONE_GDRIVE_CLIENT_ID": "keep-me"}
