"""packslip-mise-pin doctor check: offline skip, pin mismatch, missing bundle, digest tamper."""

from __future__ import annotations

import hashlib
import http.client
import subprocess
import sys
import urllib.error
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import pytest
from tasks_py_loader import load_module

PIN = "ps1_" + "a" * 26
BINARY = b"fake-packslip"
SHA = hashlib.sha256(BINARY).hexdigest()


@pytest.fixture
def doc_mod():
    return load_module("doctor_checks")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    # Pin the host platform so the test does not depend on where it runs.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    (tmp_path / "tasks" / "vm").mkdir(parents=True)
    (tmp_path / "tasks" / "pc").mkdir(parents=True)
    common = (
        f'MISE_VER="2026.11.15"\nPACKSLIP_VER="v1.11.5"\nPACKSLIP_MISE_PIN="{PIN}"\n'
    )
    (tmp_path / "tasks" / "vm" / "up").write_text(
        common + 'PACKSLIP_SHA256_MACOS_ARM64="' + "0" * 64 + '"\n', encoding="utf-8"
    )
    (tmp_path / "tasks" / "pc" / "up").write_text(
        common + f'PACKSLIP_SHA256_LINUX_X64="{SHA}"\n', encoding="utf-8"
    )
    return tmp_path


def _fetch_ok(url: str, dest: Path) -> None:
    dest.write_bytes(BINARY if "packslip-v" in url else b"{}")


def _run(
    rc: int, out: str = "ok: github.com/jdx/mise 2026.11.15 published", err: str = ""
):
    return lambda *a, **k: SimpleNamespace(returncode=rc, stdout=out, stderr=err)


def test_pin_verifies(doc_mod, repo, tmp_path) -> None:
    errs, warns = doc_mod.check_packslip_mise_pin(
        repo, fetch=_fetch_ok, run=_run(0), cache_dir=tmp_path / "c"
    )
    assert (errs, warns) == ([], [])


def test_pin_mismatch_fails(doc_mod, repo, tmp_path) -> None:
    errs, _ = doc_mod.check_packslip_mise_pin(
        repo,
        fetch=_fetch_ok,
        run=_run(1, "", "verification failed: signed by ps1_x, but the pin is ps1_y"),
        cache_dir=tmp_path / "c",
    )
    assert any("does not verify mise v2026.11.15" in e for e in errs)


def test_wrong_release_in_bundle_fails(doc_mod, repo, tmp_path) -> None:
    errs, _ = doc_mod.check_packslip_mise_pin(
        repo,
        fetch=_fetch_ok,
        run=_run(0, "ok: github.com/jdx/mise 2026.11.14 published"),
        cache_dir=tmp_path / "c",
    )
    assert any("does not describe" in e for e in errs)


def test_offline_warns_and_skips(doc_mod, repo, tmp_path) -> None:
    def down(url: str, dest: Path) -> None:
        raise urllib.error.URLError("no network")

    errs, warns = doc_mod.check_packslip_mise_pin(
        repo, fetch=down, run=_run(1), cache_dir=tmp_path / "c"
    )
    assert errs == []
    assert any("skipped signer verification" in w for w in warns)


def test_missing_bundle_is_error(doc_mod, repo, tmp_path) -> None:
    def fetch(url: str, dest: Path) -> None:
        if "sigstore" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", Message(), None)
        _fetch_ok(url, dest)

    errs, _ = doc_mod.check_packslip_mise_pin(
        repo, fetch=fetch, run=_run(0), cache_dir=tmp_path / "c"
    )
    assert any("publishes no packslip.sigstore.json" in e for e in errs)


def test_tampered_binary_is_error(doc_mod, repo, tmp_path) -> None:
    def fetch(url: str, dest: Path) -> None:
        dest.write_bytes(b"tampered")

    errs, _ = doc_mod.check_packslip_mise_pin(
        repo, fetch=fetch, run=_run(0), cache_dir=tmp_path / "c"
    )
    assert any("does not match PACKSLIP_SHA256_LINUX_X64" in e for e in errs)


def test_malformed_or_skewed_pin_is_error(doc_mod, repo, tmp_path) -> None:
    vm_up = repo / "tasks" / "vm" / "up"
    vm_up.write_text(
        vm_up.read_text().replace(PIN, "ps1_" + "b" * 26), encoding="utf-8"
    )
    errs, _ = doc_mod.check_packslip_mise_pin(repo, fetch=_fetch_ok, run=_run(0))
    assert any("differs between tasks" in e for e in errs)
    vm_up.write_text(
        vm_up.read_text().replace("ps1_" + "b" * 26, "ps1_short"), encoding="utf-8"
    )
    errs, _ = doc_mod.check_packslip_mise_pin(repo, fetch=_fetch_ok, run=_run(0))
    assert any("well-formed" in e for e in errs)


def test_real_repo_offline_parts_pass(doc_mod, tmp_path) -> None:
    root = Path(__file__).resolve().parents[1]

    def down(url: str, dest: Path) -> None:
        raise urllib.error.URLError("offline")

    errs, _ = doc_mod.check_packslip_mise_pin(
        root, fetch=down, run=subprocess.run, cache_dir=tmp_path / "c"
    )
    assert errs == []


def test_binary_404_is_error(doc_mod, repo, tmp_path) -> None:
    def fetch(url: str, dest: Path) -> None:
        raise urllib.error.HTTPError(url, 404, "Not Found", Message(), None)

    errs, warns = doc_mod.check_packslip_mise_pin(
        repo, fetch=fetch, run=_run(0), cache_dir=tmp_path / "c"
    )
    assert any("PACKSLIP_VER is wrong" in e for e in errs)
    assert warns == []


def test_incomplete_read_and_verify_timeout_warn(doc_mod, repo, tmp_path) -> None:
    def partial(url: str, dest: Path) -> None:
        raise http.client.IncompleteRead(b"x")

    errs, warns = doc_mod.check_packslip_mise_pin(
        repo, fetch=partial, run=_run(0), cache_dir=tmp_path / "c1"
    )
    assert errs == [] and warns

    def slow(*a, **k):
        raise subprocess.TimeoutExpired("packslip", 30)

    errs, warns = doc_mod.check_packslip_mise_pin(
        repo, fetch=_fetch_ok, run=slow, cache_dir=tmp_path / "c2"
    )
    assert errs == [] and any("timed out" in w for w in warns)


def test_cached_binary_is_reused_and_poisoned_one_replaced(
    doc_mod, repo, tmp_path
) -> None:
    cache = tmp_path / "c"
    calls: list[str] = []

    def fetch(url: str, dest: Path) -> None:
        calls.append(url)
        _fetch_ok(url, dest)

    doc_mod.check_packslip_mise_pin(repo, fetch=fetch, run=_run(0), cache_dir=cache)
    calls.clear()
    errs, _ = doc_mod.check_packslip_mise_pin(
        repo, fetch=fetch, run=_run(0), cache_dir=cache
    )
    assert errs == []
    assert calls and all("sigstore" in u for u in calls)
    assert not list(cache.glob("*.json"))  # per-run bundle is removed after verify
    for f in cache.glob("packslip-v*"):
        f.write_bytes(b"poisoned")
    calls.clear()
    errs, _ = doc_mod.check_packslip_mise_pin(
        repo, fetch=fetch, run=_run(0), cache_dir=cache
    )
    assert errs == [] and any("packslip-v1.11.5" in u for u in calls)


def _cli(env_extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    import os

    script = Path(__file__).resolve().parents[1] / "tasks" / "py" / "doctor_checks.py"
    env = {k: v for k, v in os.environ.items() if k != "CI"}
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-I", "-B", str(script), "packslip-mise-pin"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        cwd=script.parents[2],
    )


def test_cli_skip_is_warning_locally_but_error_in_ci(tmp_path: Path) -> None:
    # A cache dir below a regular file cannot be created, even when run as root.
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    offline = {"XDG_CACHE_HOME": str(blocker / "cache"), "HOME": str(blocker / "home")}
    assert _cli(offline).returncode == 0
    strict = _cli({**offline, "CI": "true"})
    assert strict.returncode != 0
    assert "skipped in CI" in strict.stdout + strict.stderr


def test_pin_with_trailing_characters_is_malformed(doc_mod, repo, tmp_path) -> None:
    for rel in ("vm", "pc"):
        f = repo / "tasks" / rel / "up"
        f.write_text(f.read_text().replace(PIN + '"', PIN + 'zz"'), encoding="utf-8")
    errors, _ = doc_mod.check_packslip_mise_pin(
        repo, fetch=lambda *_: None, cache_dir=tmp_path / "c"
    )
    assert any("well-formed" in e for e in errors)


def test_cached_binary_without_exec_bit_is_repaired(doc_mod, repo, tmp_path) -> None:
    cache = tmp_path / "c"
    doc_mod.check_packslip_mise_pin(repo, fetch=_fetch_ok, run=_run(0), cache_dir=cache)
    for f in cache.glob("packslip-v*"):
        f.chmod(0o644)
    doc_mod.check_packslip_mise_pin(repo, fetch=_fetch_ok, run=_run(0), cache_dir=cache)
    assert all(f.stat().st_mode & 0o100 for f in cache.glob("packslip-v*"))
