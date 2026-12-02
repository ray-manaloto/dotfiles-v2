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
import tomllib
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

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
    ) -> None:
        self.calls: list[list[str]] = []
        self.observed_configs: list[tuple[int, int, str]] = []
        self.remote_hashes: dict[str, str] = dict(remote_hashes or {})
        self.upload_rc = upload_rc
        self.lsjson_rc = lsjson_rc
        self.hashsum_rc = hashsum_rc
        self.omit_lsjson_sha256 = omit_lsjson_sha256
        self.about_payload = about_payload
        self.about_rc = about_rc
        self.age_rc = age_rc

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
            return 0, "", ""

        if cmd[0] == "rclone":
            sub = cmd[1] if len(cmd) > 1 else ""
            conf_path = self._flag_value(cmd, "--config")
            self._record_conf(conf_path)
            if sub == "copyto":
                if self.upload_rc != 0:
                    return self.upload_rc, "", "upload error"
                src = Path(cmd[-2])
                remote_full = cmd[-1]
                self.remote_hashes.setdefault(
                    remote_full, _sha256_bytes(src.read_bytes())
                )
                return 0, "", ""
            if sub == "lsjson":
                if self.lsjson_rc != 0:
                    return self.lsjson_rc, "", "lsjson error"
                remote_full = cmd[-1]
                digest = self.remote_hashes.get(remote_full)
                if digest is None:
                    return 0, "[]", ""
                hashes = {} if self.omit_lsjson_sha256 else {"sha256": digest}
                row = {
                    "Name": remote_full.rsplit("/", 1)[-1],
                    "Size": 12,
                    "Hashes": hashes,
                }
                return 0, json.dumps([row]), ""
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


def _test_policy(
    *,
    mode: OffloadMode = OffloadMode.OFFLOAD,
    encryption: OffloadEncryption = OffloadEncryption.AGE,
    min_age_days: int = 14,
) -> Path:
    raise NotImplementedError


def _make_policy_file(
    tmp_path: Path,
    *,
    host: str = "mac",
    mode: str = "offload",
    encryption: str = "age",
    min_age_days: int = 14,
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
            "min_age_days": min_age_days,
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
    assert "/Users/" not in text
    assert "nzxth1" not in text
    policy = core.load_policy(POLICY_ASSET)
    assert policy.remote_name == "gdrive"
    assert policy.remote_root == "Offload"
    by_id = {r.id: r for r in policy.rules}
    assert set(by_id) == {"mac-backups", "pc-backups"}
    mac = by_id["mac-backups"]
    assert mac.host is OffloadHost.MAC
    assert mac.mode is OffloadMode.OFFLOAD
    assert mac.encryption is OffloadEncryption.AGE
    assert mac.min_age_days == 14
    assert mac.remote_prefix == "mac/backups"
    pc = by_id["pc-backups"]
    assert pc.host is OffloadHost.PC
    assert pc.mode is OffloadMode.COPY
    assert pc.encryption is OffloadEncryption.AGE
    assert pc.remote_prefix == "pc/backups"


@pytest.mark.parametrize(
    ("mutator", "pattern"),
    [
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
        env={},
        home=tmp_path,
        state_root=tmp_path / "state",
        platform="darwin",
    )
    assert rc_sched == 0
    assert "not provisioned" in capsys.readouterr().out

    rc_inter = cli.run_main(
        ["--apply", "--policy", str(policy_path)],
        runner=FakeRunner(),
        env={},
        home=tmp_path,
        state_root=tmp_path / "state",
        platform="darwin",
    )
    assert rc_inter == 2
    assert "docs/offload.md" in capsys.readouterr().err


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
    tmp_path: Path,
) -> None:
    policy_path = _make_policy_file(tmp_path, encryption="none", min_age_days=1)
    policy = core.load_policy(policy_path)
    _write_archive(tmp_path / "backups/a.tar.zst", b"payload", age_days=5)
    runner = FakeRunner(upload_rc=1)

    before_tmp = set(Path("/tmp").glob("offload-rclone-*"))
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
    for parent_mode, file_mode, text in runner.observed_configs:
        assert parent_mode == 0o700
        assert file_mode == 0o600
        assert "[gdrive]" in text
        assert "scope = drive.file" in text
        assert "123456-fakeclient.apps.example" in text
    assert set(Path("/tmp").glob("offload-rclone-*")) == before_tmp


# ------------------------------------------------------------------ dry-run, pipeline, TOCTOU, manifest, age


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
        env={},
    )
    assert resp.apply is False
    assert resp.returns[0].code is CommonReturnCode.RET_DRY_RUN
    assert len(resp.actions) == 1
    assert resp.actions[0].status is OffloadActionStatus.PLANNED
    assert resp.actions[0].remote_path == "gdrive:Offload/mac/backups/old.tar.zst.age"
    assert runner.calls == []
    assert archive.exists()


def test_verify_failure_or_mismatch_never_deletes(tmp_path: Path) -> None:
    policy_path = _make_policy_file(
        tmp_path, mode="offload", encryption="none", min_age_days=14
    )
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
    policy_path = _make_policy_file(
        tmp_path, mode="offload", encryption="none", min_age_days=14
    )
    policy = core.load_policy(policy_path)
    archive = _write_archive(tmp_path / "backups/fresh.tar.zst", b"fresh", age_days=5)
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
    policy_path = _make_policy_file(
        tmp_path, host="pc", mode="copy", encryption="none", min_age_days=14
    )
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
    policy_path = _make_policy_file(
        tmp_path, mode="offload", encryption="none", min_age_days=14
    )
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
    tmp_path: Path, monkeypatch
) -> None:
    policy_path = _make_policy_file(
        tmp_path, mode="offload", encryption="none", min_age_days=14
    )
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
    policy_path = _make_policy_file(
        tmp_path, mode="offload", encryption="age", min_age_days=14
    )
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
    policy_path = _make_policy_file(
        tmp_path, mode="copy", encryption="none", min_age_days=14
    )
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
        (500, 300, OffloadQuotaLevel.WARN),  # 80%
        (600, 350, OffloadQuotaLevel.FAIL),  # 95%
    ],
)
def test_quota_maps_pooled_usage_to_levels_and_caches(
    tmp_path: Path, used: int, other: int, expected_level: OffloadQuotaLevel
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
        state_root=state_root,
        platform="darwin",
        now_s=1200.0,
    )
    assert rc == 0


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
    assert daemon["run"] == "mise -C ~ run offload:run --apply --scheduled"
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

    for task_name in ("run", "verify", "quota"):
        task_path = ROOT / f"unix/home/.config/mise/tasks/offload/{task_name}"
        text = task_path.read_text(encoding="utf-8")
        assert "-P gdrive --no-defaults exec --" in text
        assert "config.pc.toml" in text

    # Execute actual bash wrappers with a failing fake fnox to verify offline/unprovisioned fallback.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_fnox = bindir / "fnox"
    fake_fnox.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
    fake_fnox.chmod(0o755)
    fake_sysctl = bindir / "sysctl"
    fake_sysctl.write_text("#!/bin/sh\necho 0\n", encoding="utf-8")
    fake_sysctl.chmod(0o755)

    policy_path = _make_policy_file(tmp_path)
    _write_archive(tmp_path / "backups/demo.tar.zst", b"demo", age_days=20)
    env = {
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PATH": f"{bindir}:{Path(sys.executable).parent}:/usr/bin:/bin",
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
    assert res_run.returncode == 0, res_run.stderr
    assert json.loads(res_run.stdout)["actions"][0]["status"] == "planned"

    res_quota = subprocess.run(
        ["bash", str(ROOT / "unix/home/.config/mise/tasks/offload/quota")],
        env={**env, "usage_json": "false", "usage_check": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_quota.returncode == 0, res_quota.stderr
    assert "SKIP: drive-quota" in res_quota.stdout


def test_future_mtime_not_deleted_even_when_min_age_zero(tmp_path: Path) -> None:
    policy_path = _make_policy_file(
        tmp_path, mode="offload", encryption="none", min_age_days=0
    )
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


def test_quota_check_warns_on_invalid_credentials(tmp_path: Path, capsys) -> None:
    policy_path = _make_policy_file(tmp_path)
    env = _fake_env()
    env["RCLONE_GDRIVE_CLIENT_ID"] = ""
    rc = cli.quota_main(
        ["--check", "--policy", str(policy_path)],
        runner=FakeRunner(),
        env=env,
        state_root=tmp_path / "state",
        platform="darwin",
    )
    assert rc == 0
    assert capsys.readouterr().out.startswith("WARN  drive-quota (credentials invalid:")
