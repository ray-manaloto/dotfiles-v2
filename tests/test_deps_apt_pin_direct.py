"""Offline vectors for the direct-index `deps:apt-pin` resolver and the `APT::Snapshot` mover.

Each test builds a tiny `dists/` tree (checksummed `InRelease` plus `Packages.xz` per component and
architecture) and reads it through `--indexes DIR` (`file:` URIs), the same code path as the network.
"""

from __future__ import annotations

import gzip
import hashlib
import lzma
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from deps_apt_pin import direct
from deps_apt_pin.cli import main as cli_main
from deps_apt_pin.cli import run_apt_pin
from deps_apt_pin.direct_run import SNAPSHOT_REL
from dotfiles_py.generated.deps_apt_pin_schema import (
    AptPinErrorCode,
    AptPinGroupSelector,
    AptPinResolver,
    AptPinResponse,
    AptPinStatus,
)

GPG = shutil.which("gpg")
pytestmark = pytest.mark.skipif(
    GPG is None or shutil.which("gpgv") is None,
    reason="gpg and gpgv are needed to sign the InRelease fixtures",
)


class _Keys:
    """Two throwaway signing keys (good and wrong) in a short-path GNUPGHOME."""

    def __init__(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="gk", dir="/tmp"))
        self.home.chmod(0o700)
        self.rings: dict[str, Path] = {}
        for name in ("good", "wrong"):
            self._gpg(
                "--quick-generate-key",
                f"{name} <{name}@example.invalid>",
                "ed25519",
                "sign",
                "never",
            )
            ring = self.home / f"{name}.gpg"
            ring.write_bytes(self._gpg("--export", f"{name}@example.invalid").stdout)
            self.rings[name] = ring

    def _gpg(
        self, *args: str, data: bytes | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        done = subprocess.run(
            [
                GPG or "gpg",
                "--homedir",
                str(self.home),
                "--batch",
                "--yes",
                "--pinentry-mode",
                "loopback",
                "--passphrase",
                "",
                *args,
            ],
            input=data,
            capture_output=True,
            check=True,
            timeout=60,
        )
        return done

    def sign(self, body: str, who: str = "good") -> str:
        out = self._gpg(
            "--local-user",
            f"{who}@example.invalid",
            "--digest-algo",
            "SHA512",
            "--clearsign",
            data=body.encode(),
        )
        return out.stdout.decode()


@pytest.fixture(scope="module")
def keys() -> Iterator[_Keys]:
    made = _Keys()
    yield made
    subprocess.run(
        ["gpgconf", "--homedir", str(made.home), "--kill", "all"],
        check=False,
        capture_output=True,
    )
    shutil.rmtree(made.home, ignore_errors=True)


@pytest.fixture(autouse=True)
def _pinned_keyrings(keys: _Keys, monkeypatch: pytest.MonkeyPatch) -> None:
    global _KEYS
    _KEYS = keys
    monkeypatch.setenv("DEPS_APT_PIN_KEYRING_UBUNTU", str(keys.rings["good"]))
    monkeypatch.setenv("DEPS_APT_PIN_KEYRING_LLVM", str(keys.rings["good"]))


_KEYS: _Keys | None = None


def resign(path: Path, edit, who: str = "good") -> None:
    """Rewrite a signed InRelease's body with *edit* and sign it again (the edit is then signed)."""
    text = path.read_text()
    body = (
        text.split("\n\n", 1)[1].split("\n-----BEGIN PGP SIGNATURE-----", 1)[0] + "\n"
    )
    assert _KEYS is not None
    path.write_text(_KEYS.sign(edit(body), who))


SNAP_OLD = "20261129T031930Z"
UBUNTU_DATE = datetime(2026, 12, 1, 0, 55, 40, tzinfo=UTC)
LLVM_SUITE = "llvm-toolchain-resolute-23"
LLVM_OLD = "1:23.1.7~++20261130-1~exp1"
LLVM_NEW = "1:23.1.8~++20261201-1~exp1"

CONFIG = (
    "[bootstrap.packages]\n"
    '"apt:ca-certificates" = "20261130ubuntu0.26.10.1"\n'
    '"apt:zsh" = "5.9-8ubuntu3"\n'
)
CONFIG_CPP = (
    "[bootstrap.apt.sources.llvm]\n"
    'components = "main"\n'
    f'suites = "{LLVM_SUITE}"\n'
    'uris = "https://apt.llvm.org/resolute/"\n'
    "\n"
    "[bootstrap.packages]\n"
    f'"apt:clang-23" = "{LLVM_OLD}"\n'
    '"apt:make" = "4.4.1-3"\n'
)


def _stamp(*, days: int = 0, hours: int = 0) -> str:
    """A GitHub-style ISO-8601 UTC timestamp relative to now."""
    moment = datetime.now(UTC) - timedelta(days=days, hours=hours)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _stanzas(pkgs: dict[str, list[str]]) -> str:
    out = []
    for name, versions in pkgs.items():
        for ver in versions:
            out.append(f"Package: {name}\nVersion: {ver}\nArchitecture: all\n")
    return "\n".join(out) + "\n"


def write_source(
    root: Path,
    name: str,
    suites: dict[str, dict[str, list[str]]],
    *,
    algo: str = "SHA512",
    date: datetime = UBUNTU_DATE,
    components: tuple[str, ...] | None = None,
    arm64: dict[str, dict[str, list[str]]] | None = None,
) -> Path:
    """Write `root/name/dists/<suite>/...`; *suites* maps suite -> {package: [versions]}."""
    base = root / name
    components = components or (
        ("main", "universe") if name.startswith("ubuntu") else ("main",)
    )
    for suite, pkgs in suites.items():
        sums: list[str] = []
        for comp in components:
            for arch in ("amd64", "arm64"):
                use = pkgs if arch == "amd64" or arm64 is None else arm64[suite]
                data = lzma.compress(
                    _stanzas(use if comp == components[0] else {}).encode()
                )
                rel = f"{comp}/binary-{arch}/Packages.xz"
                path = base / "dists" / suite / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                digest = hashlib.new(algo.lower(), data).hexdigest()
                sums.append(f" {digest} {len(data)} {rel}")
        body = (
            f"Origin: Test\nSuite: {suite}\nDate: {date.strftime('%a, %d %b %Y %H:%M:%S UTC')}\n"
            f"{algo}:\n" + "\n".join(sums) + "\n"
        )
        assert _KEYS is not None
        body = _KEYS.sign(body)
        (base / "dists" / suite / "InRelease").write_text(body, encoding="utf-8")
    return base


UBUNTU_SUITES = {
    "stonking": {"ca-certificates": ["20250101"], "zsh": ["5.9-8ubuntu3"]},
    "stonking-updates": {"ca-certificates": ["20261201ubuntu0.26.10.1"]},
    "stonking-security": {"make": ["4.4.1-3"]},
}


def make_repo(tmp_path: Path, *, snapshot: str = SNAP_OLD) -> Path:
    mise = tmp_path / "repo" / "unix" / "home" / ".config" / "mise"
    (mise / "assets" / "container").mkdir(parents=True)
    (mise / "config.container.toml").write_text(CONFIG, encoding="utf-8")
    (mise / "config.container-cpp.toml").write_text(CONFIG_CPP, encoding="utf-8")
    (tmp_path / "repo" / SNAPSHOT_REL).write_text(
        f'# header\nAPT::Snapshot "{snapshot}";\n', encoding="utf-8"
    )
    return tmp_path / "repo"


def make_indexes(tmp_path: Path, *, llvm_new: bool = True, **kw) -> Path:
    idx = tmp_path / "indexes"
    write_source(idx, "ubuntu", UBUNTU_SUITES, **kw)
    write_source(
        idx,
        "llvm",
        {LLVM_SUITE: {"clang-23": [LLVM_OLD, LLVM_NEW] if llvm_new else [LLVM_OLD]}},
        algo="SHA256",
        date=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
    )
    return idx


def run(repo: Path, idx: Path, *args: str) -> AptPinResponse:
    return run_apt_pin(
        repo,
        indexes_dir=idx,
        resolver=AptPinResolver.DIRECT,
        **{k: v for k, v in _kwargs(args).items()},
    )


def _kwargs(args: tuple[str, ...]) -> dict:
    out: dict = {}
    for a in args:
        if a == "check":
            out["check_only"] = True
        elif a == "gone":
            out["installable_only"] = True
        elif a.startswith("group="):
            out["group"] = AptPinGroupSelector(a.split("=")[1])
        elif a.startswith("pkg="):
            out["packages"] = [a.split("=")[1]]
    return out


def snapshot_of(repo: Path) -> str:
    m = re.search(r'APT::Snapshot "([^"]+)";', (repo / SNAPSHOT_REL).read_text())
    assert m
    return m.group(1)


def read_cfg(repo: Path, name: str) -> str:
    return (repo / "unix/home/.config/mise" / name).read_text()


def test_bump_moves_pins_and_snapshot_together_and_only_versions(
    tmp_path: Path,
) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    resp = run(repo, idx)
    assert resp.rc == 0, resp.errors
    assert 'APT::Snapshot "20261201T005540Z";' in (repo / SNAPSHOT_REL).read_text()
    assert read_cfg(repo, "config.container.toml") == CONFIG.replace(
        "20261130ubuntu0.26.10.1", "20261201ubuntu0.26.10.1"
    )
    assert read_cfg(repo, "config.container-cpp.toml") == CONFIG_CPP.replace(
        LLVM_OLD, LLVM_NEW
    )
    assert resp.snapshot is not None and resp.snapshot.moved
    assert resp.snapshot.current == SNAP_OLD
    assert {i.package: i.group.value for i in resp.items if i.group} == {
        "ca-certificates": "ubuntu",
        "zsh": "ubuntu",
        "clang-23": "llvm",
        "make": "ubuntu",
    }
    # Second run is a no-op: nothing to change, the snapshot stays.
    write_source(
        idx, "ubuntu-snapshot", UBUNTU_SUITES
    )  # the moved snapshot must have its own tree
    again = run(repo, idx, "check")
    assert again.rc == 0 and again.snapshot is not None and not again.snapshot.moved


def test_clearsigned_inrelease_and_sha256_ubuntu_are_read(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    idx = make_indexes(tmp_path, algo="SHA256")
    assert run(repo, idx).rc == 0
    assert "20261201ubuntu0.26.10.1" in read_cfg(repo, "config.container.toml")


def test_snapshot_does_not_move_when_no_ubuntu_pin_changes(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    cfg = repo / "unix/home/.config/mise/config.container.toml"
    cfg.write_text(CONFIG.replace("20261130", "20261201"), encoding="utf-8")
    resp = run(repo, idx)
    assert resp.rc == 0
    assert snapshot_of(repo) == SNAP_OLD
    assert resp.snapshot is not None and not resp.snapshot.moved
    assert LLVM_NEW in read_cfg(repo, "config.container-cpp.toml")


def test_llvm_only_run_never_moves_the_snapshot(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    resp = run(repo, idx, "group=llvm")
    assert resp.rc == 0, resp.errors
    assert snapshot_of(repo) == SNAP_OLD
    assert read_cfg(repo, "config.container.toml") == CONFIG


def test_filtered_run_never_moves_ubuntu_pins_ahead_of_the_snapshot(
    tmp_path: Path,
) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    resp = run(repo, idx, "pkg=ca-certificates")
    assert resp.rc == 2
    assert any(e.code == AptPinErrorCode.ERR_INVALID_INPUT for e in resp.errors)
    assert snapshot_of(repo) == SNAP_OLD
    assert read_cfg(repo, "config.container.toml") == CONFIG


def test_stale_check_without_a_snapshot_file_is_an_error(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    (repo / SNAPSHOT_REL).unlink()
    base = ["--repo", str(repo), "--indexes", str(idx), "--check"]
    assert cli_main([*base, "--max-snapshot-age", "14"]) == 2


def test_the_snapshot_moves_alone_only_when_it_is_too_old(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    assert run(repo, idx, "group=ubuntu").rc == 0  # the pins are current now
    archive_date, pins = snapshot_of(repo), read_cfg(repo, "config.container.toml")
    conf = repo / SNAPSHOT_REL
    old = "20200101T000000Z"
    conf.write_text(conf.read_text().replace(archive_date, old))

    def bump(max_age: int | None) -> str:
        resp = run_apt_pin(
            repo,
            indexes_dir=idx,
            resolver=AptPinResolver.DIRECT,
            group=AptPinGroupSelector.UBUNTU,
            max_snapshot_age=max_age,
        )
        assert resp.rc == 0
        return snapshot_of(repo)

    assert bump(None) == old
    assert bump(100_000) == old
    assert bump(12) == archive_date
    assert bump(0) == archive_date  # the archive has no newer date
    assert read_cfg(repo, "config.container.toml") == pins


def test_group_llvm_leaves_ubuntu_pins_and_group_ubuntu_leaves_llvm(
    tmp_path: Path,
) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    run(repo, idx, "group=llvm")
    assert read_cfg(repo, "config.container.toml") == CONFIG
    assert LLVM_NEW in read_cfg(repo, "config.container-cpp.toml")
    run(repo, idx, "group=ubuntu")
    assert snapshot_of(repo) == "20261201T005540Z"
    assert "20261201ubuntu0.26.10.1" in read_cfg(repo, "config.container.toml")


def test_corrupt_index_refuses_its_group_only_and_writes_nothing_for_it(
    tmp_path: Path,
) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    xz = idx / "ubuntu/dists/stonking-updates/main/binary-amd64/Packages.xz"
    xz.write_bytes(xz.read_bytes() + b"x")  # size and SHA512 no longer match
    resp = run(repo, idx)
    assert resp.rc == 2
    assert any(
        e.code == AptPinErrorCode.ERR_INDEX_FAILED and "checksum" in (e.message or "")
        for e in resp.errors
    )
    assert read_cfg(repo, "config.container.toml") == CONFIG
    assert snapshot_of(repo) == SNAP_OLD
    # The unaffected llvm group still moved.
    assert LLVM_NEW in read_cfg(repo, "config.container-cpp.toml")


def test_tampered_release_checksum_is_refused(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    rel = idx / "ubuntu/dists/stonking/InRelease"
    resign(rel, lambda t: re.sub(r" [0-9a-f]{128} ", " " + "0" * 128 + " ", t, count=1))
    resp = run(repo, idx, "group=ubuntu")
    assert resp.rc == 2 and read_cfg(repo, "config.container.toml") == CONFIG


def test_release_without_strong_checksums_is_refused(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    rel = idx / "ubuntu/dists/stonking/InRelease"
    resign(rel, lambda t: t.replace("SHA512:", "MD5Sum:"))
    resp = run(repo, idx, "group=ubuntu")
    assert resp.rc == 2
    assert any("lists no SHA512 or SHA256" in (e.message or "") for e in resp.errors)


def test_missing_release_file_refuses_group(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    (idx / "llvm/dists" / LLVM_SUITE / "InRelease").unlink()
    resp = run(repo, idx, "group=llvm")
    assert resp.rc == 2 and read_cfg(repo, "config.container-cpp.toml") == CONFIG_CPP


def test_signed_index_missing_package_on_one_arch_is_candidate_refusal(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    idx = tmp_path / "indexes"
    write_source(
        idx,
        "ubuntu",
        UBUNTU_SUITES,
        arm64={
            "stonking": {"ca-certificates": ["20250101"]},
            "stonking-updates": {"ca-certificates": ["20261201ubuntu0.26.10.1"]},
            "stonking-security": {"make": ["4.4.1-3"]},
        },
    )
    write_source(
        idx,
        "llvm",
        {LLVM_SUITE: {"clang-23": [LLVM_OLD, LLVM_NEW]}},
        algo="SHA256",
        date=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
    )

    response = run(repo, idx, "group=ubuntu")

    assert response.rc == 2
    assert any(
        error.code == AptPinErrorCode.ERR_PACKAGE_UNAVAILABLE
        and "zsh" in (error.message or "")
        and "arm64" in (error.message or "")
        for error in response.errors
    )
    assert all(
        error.code != AptPinErrorCode.ERR_INDEX_FAILED for error in response.errors
    )
    assert snapshot_of(repo) == SNAP_OLD
    assert read_cfg(repo, "config.container.toml") == CONFIG


def test_pin_missing_from_every_index_blocks_and_fails(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    cfg = repo / "unix/home/.config/mise/config.container.toml"
    cfg.write_text(CONFIG + '"apt:ghost" = "1.0-1"\n', encoding="utf-8")
    resp = run(repo, idx)
    assert resp.rc == 2
    assert any("ghost: in no index" in (e.message or "") for e in resp.errors)
    assert any(e.code == AptPinErrorCode.ERR_PACKAGE_UNAVAILABLE for e in resp.errors)
    assert all(e.code != AptPinErrorCode.ERR_INDEX_FAILED for e in resp.errors)
    assert cfg.read_text() == CONFIG + '"apt:ghost" = "1.0-1"\n'
    assert snapshot_of(repo) == SNAP_OLD


def test_package_in_both_indexes_is_refused(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    write_source(
        idx, "llvm", {LLVM_SUITE: {"clang-23": [LLVM_NEW], "zsh": ["9"]}}, algo="SHA256"
    )
    resp = run(repo, idx)
    assert resp.rc == 2
    assert any(
        "both ubuntu and llvm" in (e.message or "")
        or "both llvm and ubuntu" in (e.message or "")
        for e in resp.errors
    )
    assert any(e.code == AptPinErrorCode.ERR_PACKAGE_UNAVAILABLE for e in resp.errors)
    assert all(e.code != AptPinErrorCode.ERR_INDEX_FAILED for e in resp.errors)
    assert read_cfg(repo, "config.container.toml") == CONFIG


def test_snapshot_index_missing_package_on_arch_fails_closed_with_availability_code(
    tmp_path: Path,
) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    write_source(
        idx,
        "ubuntu-snapshot",
        UBUNTU_SUITES,
        arm64={
            "stonking": {"ca-certificates": ["20250101"]},
            "stonking-updates": {"ca-certificates": ["20261130ubuntu0.26.10.1"]},
            "stonking-security": {"make": ["4.4.1-3"]},
        },
    )

    response = run(repo, idx, "check")

    assert response.rc == 2
    assert any(
        error.code == AptPinErrorCode.ERR_PACKAGE_UNAVAILABLE
        and "zsh" in (error.message or "")
        and "arm64" in (error.message or "")
        for error in response.errors
    )
    assert all(
        error.code != AptPinErrorCode.ERR_INDEX_FAILED for error in response.errors
    )
    assert snapshot_of(repo) == SNAP_OLD
    assert read_cfg(repo, "config.container.toml") == CONFIG


def test_a_pin_never_moves_backwards(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path, llvm_new=False)
    cfg = repo / "unix/home/.config/mise/config.container-cpp.toml"
    newer = "1:23.9.9~++20270101-1~exp1"
    cfg.write_text(CONFIG_CPP.replace(LLVM_OLD, newer), encoding="utf-8")
    resp = run(repo, idx)
    assert resp.rc == 2
    assert any(e.code == AptPinErrorCode.ERR_DOWNGRADE_REFUSED for e in resp.errors)
    assert newer in cfg.read_text()


def test_snapshot_not_newer_than_current_refuses_ubuntu_group(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path, snapshot="20270101T000000Z"), make_indexes(tmp_path)
    resp = run(repo, idx, "group=ubuntu")
    assert resp.rc == 2
    assert any(e.code == AptPinErrorCode.ERR_SNAPSHOT_STALE for e in resp.errors)
    assert all(e.code != AptPinErrorCode.ERR_INDEX_FAILED for e in resp.errors)
    assert snapshot_of(repo) == "20270101T000000Z"
    assert read_cfg(repo, "config.container.toml") == CONFIG


def test_check_reports_drift_and_fail_on_gone_only_fails_on_missing_pin(
    tmp_path: Path,
) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    ok_snap = {
        "stonking": {"ca-certificates": ["20250101"], "zsh": ["5.9-8ubuntu3"]},
        "stonking-updates": {"ca-certificates": ["20261130ubuntu0.26.10.1"]},
        "stonking-security": {"make": ["4.4.1-3"]},
    }
    write_source(idx, "ubuntu-snapshot", ok_snap)
    drift = run(repo, idx, "check")
    assert drift.rc == 1  # pins would move
    only_gone = run(repo, idx, "check", "gone")
    assert only_gone.rc == 0  # every pin is still installable from the snapshot
    # Snapshot view lacks the pinned ca-certificates: that pin is gone.
    write_source(
        idx,
        "ubuntu-snapshot",
        {
            "stonking": {"ca-certificates": ["20250101"], "zsh": ["5.9-8ubuntu3"]},
            "stonking-updates": {},
            "stonking-security": {"make": ["4.4.1-3"]},
        },
    )
    gone = run(repo, idx, "check", "gone")
    assert gone.rc == 1
    bad = [i for i in gone.items if i.status == AptPinStatus.UNAVAILABLE]
    assert [i.package for i in bad] == ["ca-certificates"]
    assert read_cfg(repo, "config.container.toml") == CONFIG  # --check never writes


def test_cli_flags_json_and_container_rejects_group(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    rc = cli_main(
        [
            "--repo",
            str(repo),
            "--indexes",
            str(idx),
            "--group",
            "llvm",
            "--check",
            "--json",
        ]
    )
    resp = AptPinResponse.model_validate_json(capsys.readouterr().out)
    assert rc == resp.rc == 1
    assert (
        resp.resolver == AptPinResolver.DIRECT
        and resp.group == AptPinGroupSelector.LLVM
    )
    assert {i.group.value for i in resp.items if i.group} == {"llvm"}
    # The container resolver reads its image from the Dockerfile; the direct one works without it.
    (repo / "docker" / "ubuntu").mkdir(parents=True)
    (repo / "docker" / "ubuntu" / "Dockerfile").write_text(
        "FROM ubuntu:26.10@sha256:" + "a" * 64 + "\n", encoding="utf-8"
    )
    rc = cli_main(
        [
            "--repo",
            str(repo),
            "--resolver",
            "container",
            "--group",
            "llvm",
            "--check",
            "--json",
        ]
    )
    resp = AptPinResponse.model_validate_json(capsys.readouterr().out)
    assert rc == 2 and resp.errors[0].code == AptPinErrorCode.ERR_INVALID_INPUT
    assert cli_main(["--repo", str(repo), "--fail-on", "bogus"]) == 2


def test_arch_skew_is_kept_as_split_pins(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    idx = make_indexes(tmp_path)
    write_source(
        idx,
        "ubuntu",
        UBUNTU_SUITES,
        arm64={
            **{k: dict(v) for k, v in UBUNTU_SUITES.items()},
            "stonking-updates": {"ca-certificates": ["20261130ubuntu0.26.10.1"]},
        },
    )
    resp = run(repo, idx, "group=ubuntu")
    assert resp.rc == 0, resp.errors
    text = read_cfg(repo, "config.container.toml")
    assert (
        '"apt:ca-certificates:amd64" = { version = "20261201ubuntu0.26.10.1", os = "linux/x64" }'
        in text
    )
    assert (
        '"apt:ca-certificates:arm64" = { version = "20261130ubuntu0.26.10.1", os = "linux/arm64" }'
        in text
    )


def test_fetch_refuses_plain_http_and_http_redirects() -> None:
    with pytest.raises(direct.AptPinIndexError, match="only https"):
        direct.fetch("http://archive.ubuntu.com/ubuntu/dists/stonking/InRelease")
    handler = direct._HttpsRedirects()
    req = type("R", (), {"full_url": "https://a.example/x"})()
    with pytest.raises(direct.AptPinIndexError, match="not https"):
        handler.redirect_request(req, None, 302, "Found", {}, "http://evil.example/x")


def test_packages_parser_and_snapshot_regex() -> None:
    text = (
        "Package: a\nVersion: 1\n\nPackage: b\nVersion: 2\n\nPackage: a\nVersion: 3\n"
    )
    assert direct.parse_packages(text) == {"a": ["1", "3"], "b": ["2"]}
    assert direct.parse_packages(text, {"b"}) == {"b": ["2"]}
    assert (
        direct.read_snapshot_id('x\nAPT::Snapshot "20261201T005540Z";\n')
        == "20261201T005540Z"
    )
    assert direct.read_snapshot_id("APT::Snapshot nope;") is None


def test_stale_snapshot_fails_check_only_past_max_age(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("deps_apt_pin.cli.snapshot_canary_failure", lambda: None)
    repo, idx = make_repo(tmp_path, snapshot="20200101T000000Z"), make_indexes(tmp_path)
    ok_snap = {s: dict(p) for s, p in UBUNTU_SUITES.items()}
    ok_snap["stonking-updates"] = {"ca-certificates": ["20261130ubuntu0.26.10.1"]}
    write_source(idx, "ubuntu-snapshot", ok_snap)
    base = [
        "--repo",
        str(repo),
        "--indexes",
        str(idx),
        "--check",
        "--fail-on",
        "gone",
        "--json",
    ]
    assert cli_main(base) == 0  # no age limit: unchanged behaviour
    capsys.readouterr()
    assert cli_main([*base, "--max-snapshot-age", "14"]) == 2
    assert "ERR_SNAPSHOT_STALE" in capsys.readouterr().out
    assert cli_main([*base, "--max-snapshot-age", "100000"]) == 0


def test_stale_snapshot_only_warns_while_the_canary_is_failing(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("deps_apt_pin.cli.snapshot_canary_failure", lambda: "#724")
    repo, idx = make_repo(tmp_path, snapshot="20200101T000000Z"), make_indexes(tmp_path)
    ok_snap = {s: dict(p) for s, p in UBUNTU_SUITES.items()}
    ok_snap["stonking-updates"] = {"ca-certificates": ["20261130ubuntu0.26.10.1"]}
    write_source(idx, "ubuntu-snapshot", ok_snap)
    rc = cli_main(
        [
            "--repo",
            str(repo),
            "--indexes",
            str(idx),
            "--check",
            "--fail-on",
            "gone",
            "--max-snapshot-age",
            "14",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "exempt" in out and "#724" in out


def test_snapshot_canary_failure_reads_the_rolling_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deps_apt_pin.cli import snapshot_canary_failure

    log = tmp_path / "gh.log"
    gh = tmp_path / "gh"
    gh.write_text(
        f"""#!/bin/sh
printf '%s\\n' "$*" >> "{log}"
case "$*" in
  *"issue list"*) printf '%s' "${{CANARY_ISSUES:-[]}}" ;;
  *"run list"*) printf '%s' "${{CANARY_RUNS:-[]}}" ;;
  *"run view"*) if [ -n "${{CANARY_JOBS:-}}" ]; then printf '%s' "${{CANARY_JOBS}}"; else printf '%s' '{{"jobs": []}}'; fi ;;
  *) exit 1 ;;
esac
exit "${{CANARY_RC:-0}}"
""",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv(
        "CANARY_ISSUES",
        '[{"number": 724, "title": "CI health: snapshot.ubuntu.com canary failing (rolling tracking issue)"}]',
    )
    failing = (
        '[{"databaseId": 42, "status": "completed", "conclusion": "failure", '
        f'"updatedAt": "{_stamp(hours=0)}"}}]'
    )
    probes_failing = (
        '{"jobs": [{"name": "probe amd64", "conclusion": "failure"}, '
        '{"name": "probe arm64", "conclusion": "failure"}, '
        '{"name": "tracking issue", "conclusion": "success"}]}'
    )
    monkeypatch.setenv("CANARY_RUNS", failing)
    monkeypatch.setenv("CANARY_JOBS", probes_failing)
    assert snapshot_canary_failure(repo="o/r") == "#724"
    # Only scheduled production runs count: a manual red-case dispatch never does.
    assert "--event schedule" in log.read_text()
    # A stopped canary keeps an old failure and an open issue: its verdict is stale.
    monkeypatch.setenv(
        "CANARY_RUNS",
        '[{"databaseId": 41, "status": "completed", "conclusion": "failure", '
        f'"updatedAt": "{_stamp(days=3)}"}}]',
    )
    assert snapshot_canary_failure(repo="o/r") is None
    monkeypatch.setenv(
        "CANARY_RUNS",
        '[{"databaseId": 41, "status": "completed", "conclusion": "failure"}]',
    )
    assert snapshot_canary_failure(repo="o/r") is None  # no timestamp is stale too
    # A future timestamp (clock skew or malformed updatedAt) is not recent either.
    monkeypatch.setenv(
        "CANARY_RUNS",
        '[{"databaseId": 41, "status": "completed", "conclusion": "failure", '
        f'"updatedAt": "{_stamp(hours=-72)}"}}]',
    )
    assert snapshot_canary_failure(repo="o/r") is None
    # The issue stays open through the first healthy rounds: a recovered canary stops
    # the exemption, and an in-flight run is skipped for the newest completed one.
    monkeypatch.setenv(
        "CANARY_RUNS",
        '[{"databaseId": 43, "status": "completed", "conclusion": "success", '
        f'"updatedAt": "{_stamp(hours=0)}"}}]',
    )
    assert snapshot_canary_failure(repo="o/r") is None
    # A failed run whose probes all passed is the alert job, not the canary.
    monkeypatch.setenv(
        "CANARY_JOBS",
        '{"jobs": [{"name": "probe amd64", "conclusion": "success"}, '
        '{"name": "probe arm64", "conclusion": "success"}, '
        '{"name": "tracking issue", "conclusion": "failure"}]}',
    )
    assert snapshot_canary_failure(repo="o/r") is None
    monkeypatch.setenv(
        "CANARY_RUNS",
        '[{"databaseId": 44, "status": "in_progress", "conclusion": null}, '
        f'{{"databaseId": 42, "status": "completed", "conclusion": "failure", "updatedAt": "{_stamp(hours=0)}"}}]',
    )
    monkeypatch.setenv("CANARY_JOBS", probes_failing)
    assert snapshot_canary_failure(repo="o/r") == "#724"
    monkeypatch.setenv("CANARY_RUNS", "[]")
    assert snapshot_canary_failure(repo="o/r") is None
    monkeypatch.setenv(
        "CANARY_RUNS",
        '[{"databaseId": 45, "status": "completed", "conclusion": "cancelled", '
        f'"updatedAt": "{_stamp(hours=0)}"}}]',
    )
    assert snapshot_canary_failure(repo="o/r") is None
    monkeypatch.setenv("CANARY_ISSUES", "[]")
    monkeypatch.setenv("CANARY_RUNS", failing)
    assert snapshot_canary_failure(repo="o/r") is None
    monkeypatch.setenv("CANARY_RC", "1")
    assert snapshot_canary_failure(repo="o/r") is None
    monkeypatch.setenv("PATH", "/nonexistent")
    assert snapshot_canary_failure(repo="o/r") is None


def test_failed_pin_write_rolls_back_every_write_of_the_run(
    tmp_path: Path, monkeypatch
) -> None:
    from deps_apt_pin import rewriter

    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    real = rewriter._atomic_write

    def flaky(path, text, **kw):
        if path.name == "config.container-cpp.toml" and text != CONFIG_CPP:
            raise OSError("disk full")
        return real(path, text, **kw)

    monkeypatch.setattr(rewriter, "_atomic_write", flaky)
    resp = run(repo, idx)
    assert resp.rc != 0
    assert snapshot_of(repo) == SNAP_OLD
    assert read_cfg(repo, "config.container.toml") == CONFIG
    assert read_cfg(repo, "config.container-cpp.toml") == CONFIG_CPP
    assert all(i.status.value != "updated" for i in resp.items)


@pytest.mark.parametrize("group", ["ubuntu", "llvm"])
def test_pin_missing_from_every_index_fails_even_when_one_group_is_asked(
    tmp_path: Path, group: str
) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    cfg = repo / "unix/home/.config/mise/config.container.toml"
    cfg.write_text(
        cfg.read_text().replace('"apt:zsh"', '"apt:ghost" = "1.0-1"\n"apt:zsh"', 1),
        encoding="utf-8",
    )
    resp = run(repo, idx, f"group={group}")
    assert resp.rc != 0
    assert snapshot_of(repo) == SNAP_OLD


def _msgs(resp: AptPinResponse) -> str:
    return " ".join(e.message or "" for e in resp.errors)


def test_release_signed_by_the_wrong_key_is_refused(
    tmp_path: Path, keys: _Keys
) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    resign(idx / "ubuntu/dists/stonking/InRelease", lambda t: t, who="wrong")
    resp = run(repo, idx, "group=ubuntu")
    assert resp.rc == 2 and "no valid signature" in _msgs(resp)
    assert read_cfg(repo, "config.container.toml") == CONFIG


def test_tampered_signed_body_is_refused(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    rel = idx / "ubuntu/dists/stonking/InRelease"
    rel.write_text(rel.read_text().replace("Origin: Test", "Origin: Evil", 1))
    resp = run(repo, idx, "group=ubuntu")
    assert resp.rc == 2 and "no valid signature" in _msgs(resp)
    assert read_cfg(repo, "config.container.toml") == CONFIG


def test_unsigned_inrelease_is_refused(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    rel = idx / "ubuntu/dists/stonking/InRelease"
    body = (
        rel.read_text()
        .split("\n\n", 1)[1]
        .split("\n-----BEGIN PGP SIGNATURE-----", 1)[0]
    )
    rel.write_text(body + "\n")
    resp = run(repo, idx, "group=ubuntu")
    assert resp.rc == 2 and "no valid signature" in _msgs(resp)
    assert read_cfg(repo, "config.container.toml") == CONFIG


def test_forged_armor_without_a_real_signature_is_refused(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    rel = idx / "llvm/dists" / LLVM_SUITE / "InRelease"
    rel.write_text(
        "-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA512\n\n"
        + rel.read_text()
        .split("\n\n", 1)[1]
        .split("\n-----BEGIN PGP SIGNATURE-----", 1)[0]
        + "\n-----BEGIN PGP SIGNATURE-----\n\nxxxx\n-----END PGP SIGNATURE-----\n"
    )
    resp = run(repo, idx, "group=llvm")
    assert resp.rc == 2 and "no valid signature" in _msgs(resp)
    assert read_cfg(repo, "config.container-cpp.toml") == CONFIG_CPP


def test_missing_keyring_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    monkeypatch.setenv("DEPS_APT_PIN_KEYRING_UBUNTU", str(tmp_path / "absent.gpg"))
    resp = run(repo, idx, "group=ubuntu")
    assert resp.rc == 2 and "keyring" in _msgs(resp)


def test_llvm_without_key_or_override_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    monkeypatch.delenv("DEPS_APT_PIN_KEYRING_LLVM")
    resp = run(repo, idx, "group=llvm")
    assert resp.rc == 2 and "no keyring" in _msgs(resp)


def test_llvm_key_must_carry_the_configured_fingerprint(
    tmp_path: Path, keys: _Keys, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DEPS_APT_PIN_KEYRING_LLVM")
    armored = keys._gpg("--armor", "--export", "good@example.invalid").stdout
    key = tmp_path / "llvm.asc"
    key.write_bytes(armored)
    key_fp = next(
        ln.split(":")[9]
        for ln in keys._gpg("--with-colons", "--fingerprint", "good@example.invalid")
        .stdout.decode()
        .splitlines()
        if ln.startswith(direct._KEY_RECORD)
    )
    src = direct.Source(
        "llvm",
        "https://x/",
        ("s",),
        ("main",),
        key_url=key.as_uri(),
        fingerprint=key_fp,
    )
    ring = direct.source_keyring(src, direct.fetch, tmp_path)
    assert ring.is_file()
    bad = direct.Source(
        "llvm",
        "https://x/",
        ("s",),
        ("main",),
        key_url=key.as_uri(),
        fingerprint="0" * 40,
    )
    with pytest.raises(direct.AptPinIndexError, match="fingerprint"):
        direct.source_keyring(bad, direct.fetch, tmp_path)


def test_only_inrelease_is_ever_fetched(tmp_path: Path) -> None:
    idx = make_indexes(tmp_path)
    seen: list[str] = []

    def spy(url: str) -> bytes:
        seen.append(url)
        return direct.fetch(url)

    src = direct.build_sources(None, indexes_dir=idx)["ubuntu"]
    direct.read_index(src, {"zsh"}, spy)
    releases = [
        u
        for u in seen
        if "/dists/" in u
        and u.rsplit("/", 1)[1] in {"InRelease", "Release", "Release.gpg"}
    ]
    assert releases and {u.rsplit("/", 1)[1] for u in releases} == {"InRelease"}


def test_file_index_falls_through_to_a_compression_the_mirror_holds(
    tmp_path: Path,
) -> None:
    """The OCI mirror stores Packages.gz; its verbatim InRelease lists Packages.xz first."""
    idx = make_indexes(tmp_path)
    ubuntu = idx / "ubuntu"
    for suite in UBUNTU_SUITES:
        dists = ubuntu / "dists" / suite

        def add_gz(body: str, dists: Path = dists) -> str:
            out: list[str] = []
            for line in body.splitlines():
                out.append(line)
                m = re.match(r"^ ([0-9a-f]+) (\d+) (.+/Packages)\.xz$", line)
                if m:
                    data = (dists / f"{m.group(3)}.gz").read_bytes()
                    out.append(
                        f" {hashlib.sha512(data).hexdigest()} {len(data)} {m.group(3)}.gz"
                    )
            return "\n".join(out) + "\n"

        for comp in ("main", "universe"):
            for arch in ("amd64", "arm64"):
                xz = dists / comp / f"binary-{arch}" / "Packages.xz"
                gz = xz.with_suffix(".gz")
                gz.write_bytes(gzip.compress(lzma.decompress(xz.read_bytes())))
                xz.unlink()
        resign(dists / "InRelease", add_gz)  # keeps the .xz lines, adds the .gz ones

    seen: list[str] = []

    def spy(url: str) -> bytes:
        seen.append(url)
        return direct.fetch(url)

    src = direct.build_sources(None, indexes_dir=idx)["ubuntu"]
    index = direct.read_index(src, {"zsh"}, spy)
    assert index.packages["amd64"]["zsh"] == ["5.9-8ubuntu3"]
    assert not [u for u in seen if u.endswith("Packages.xz")]


def test_file_index_with_none_of_the_listed_names_on_disk_is_refused(
    tmp_path: Path,
) -> None:
    idx = make_indexes(tmp_path)
    for xz in (idx / "ubuntu").rglob("Packages.xz"):
        xz.unlink()
    src = direct.build_sources(None, indexes_dir=idx)["ubuntu"]
    with pytest.raises(direct.AptPinIndexError, match="holds none of the listed"):
        direct.read_index(src, {"zsh"})


def test_unrelated_malformed_config_does_not_crash_the_llvm_lookup(
    tmp_path: Path,
) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    mise = repo / "unix" / "home" / ".config" / "mise"
    (mise / "config.container-broken.toml").write_text("[bootstrap\n", encoding="utf-8")
    resp = run_apt_pin(
        repo,
        indexes_dir=idx,
        resolver=AptPinResolver.DIRECT,
        files=["config.container-cpp.toml"],
        group=AptPinGroupSelector.LLVM,
    )
    assert resp.rc == 0, _msgs(resp)
    assert LLVM_NEW in read_cfg(repo, "config.container-cpp.toml")


def _primary_fp(keys: _Keys, who: str) -> str:
    listing = keys._gpg("--with-colons", "--fingerprint", f"{who}@example.invalid")
    return next(
        ln.split(":")[9]
        for ln in listing.stdout.decode().splitlines()
        if ln.startswith(direct._KEY_RECORD)
    )


def test_llvm_key_bundle_trusts_only_the_pinned_key(
    tmp_path: Path, keys: _Keys, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DEPS_APT_PIN_KEYRING_LLVM")
    bundle = tmp_path / "bundle.asc"
    bundle.write_bytes(
        keys._gpg(
            "--armor", "--export", "good@example.invalid", "wrong@example.invalid"
        ).stdout
    )
    src = direct.Source(
        "llvm",
        "https://x/",
        ("s",),
        ("main",),
        key_url=bundle.as_uri(),
        fingerprint=_primary_fp(keys, "good"),
    )
    ring = direct.source_keyring(src, direct.fetch, tmp_path)
    forged = tmp_path / "forged"
    forged.write_text(keys.sign("Date: x\n", who="wrong"))
    with pytest.raises(direct.AptPinIndexError, match="no valid signature"):
        direct.verify_inrelease(forged.read_bytes(), "u", ring, tmp_path)
    ok = tmp_path / "ok"
    ok.write_text(keys.sign("Date: x\n", who="good"))
    assert b"Date: x" in direct.verify_inrelease(ok.read_bytes(), "u", ring, tmp_path)


def test_signature_by_an_expired_key_is_refused(tmp_path: Path, keys: _Keys) -> None:
    keys._gpg(
        "--faked-system-time",
        "20200101T000000",
        "--quick-generate-key",
        "old <old@example.invalid>",
        "ed25519",
        "sign",
        "1d",
    )
    signed = keys._gpg(
        "--faked-system-time",
        "20200101T120000",
        "--local-user",
        "old@example.invalid",
        "--clearsign",
        data=b"Date: x\n",
    ).stdout
    ring = tmp_path / "old.gpg"
    ring.write_bytes(keys._gpg("--export", "old@example.invalid").stdout)
    with pytest.raises(direct.AptPinIndexError, match="no valid signature"):
        direct.verify_inrelease(signed, "u", ring, tmp_path)


def test_snapshot_age_compares_the_full_elapsed_time(tmp_path: Path) -> None:
    from deps_apt_pin.cli import _stale_snapshot
    from dotfiles_py.generated.deps_apt_pin_schema import AptPinSnapshot

    stamp = (datetime.now(UTC) - timedelta(days=14, hours=1)).strftime("%Y%m%dT%H%M%SZ")
    snap = AptPinSnapshot(path=SNAPSHOT_REL, current=stamp, target=None, moved=False)
    result = _stale_snapshot(snap, 14)
    assert result is not None
    msg, exemptable = result
    assert "14 days 1 hours" in msg  # 14d1h is older than 14 days
    assert exemptable  # a failing canary can exempt an old pin
    assert _stale_snapshot(snap, 15) is None
    missing = AptPinSnapshot(path=SNAPSHOT_REL, current=None, target=None, moved=False)
    assert _stale_snapshot(missing, 14) == (
        "APT::Snapshot is missing or unreadable, so its age cannot be judged",
        False,
    )


def test_fetch_retries_a_truncated_read(monkeypatch: pytest.MonkeyPatch) -> None:
    import http.client

    calls: list[int] = []

    class _Resp:
        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def read(self) -> bytes:
            calls.append(1)
            if len(calls) == 1:
                raise http.client.IncompleteRead(b"x")
            return b"ok"

    monkeypatch.setattr(direct._OPENER, "open", lambda *a, **k: _Resp())
    monkeypatch.setattr(direct.time, "sleep", lambda s: None)
    assert direct.fetch("https://example.invalid/x") == b"ok"
    assert len(calls) == 2


def test_unreadable_unselected_config_never_breaks_the_llvm_lookup(
    tmp_path: Path,
) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    bad = repo / "unix/home/.config/mise/config.container-bad.toml"
    bad.write_bytes(b"\xff\xfe not utf-8")
    resp = run(repo, idx, "check")
    assert all(e.code != AptPinErrorCode.ERR_INDEX_FAILED for e in resp.errors)


def test_early_error_keeps_the_requested_resolver(tmp_path: Path) -> None:
    resp = run_apt_pin(tmp_path, resolver=AptPinResolver.CONTAINER)
    assert resp.rc != 0
    assert resp.resolver == AptPinResolver.CONTAINER


def test_file_filtered_apply_reports_held_ubuntu_pins(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    before = read_cfg(repo, "config.container.toml")
    resp = run_apt_pin(
        repo,
        indexes_dir=idx,
        resolver=AptPinResolver.DIRECT,
        files=["config.container.toml"],
    )
    assert resp.rc != 0
    assert any(e.code == AptPinErrorCode.ERR_INVALID_INPUT for e in resp.errors)
    assert read_cfg(repo, "config.container.toml") == before


def test_snapshot_view_needs_its_own_tree(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)  # no ubuntu-snapshot tree
    resp = run(repo, idx, "check")
    assert resp.rc != 0
    assert any(e.code == AptPinErrorCode.ERR_INDEX_FAILED for e in resp.errors)


def test_check_judges_ubuntu_pins_by_the_snapshot_not_the_live_downgrade_guard(
    tmp_path: Path,
) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    live = {
        **UBUNTU_SUITES,
        "stonking-updates": {"ca-certificates": ["20261129ubuntu0.26.10.1"]},
    }
    write_source(
        idx, "ubuntu", live
    )  # live is older than the pin, the snapshot serves it
    write_source(
        idx,
        "ubuntu-snapshot",
        {
            **UBUNTU_SUITES,
            "stonking-updates": {"ca-certificates": ["20261130ubuntu0.26.10.1"]},
        },
    )
    resp = run(repo, idx, "check", "gone")
    assert all(e.code != AptPinErrorCode.ERR_DOWNGRADE_REFUSED for e in resp.errors)


def test_group_filter_still_refuses_a_package_both_sources_publish(
    tmp_path: Path,
) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    write_source(
        idx,
        "llvm",
        {LLVM_SUITE: {"clang-23": [LLVM_OLD, LLVM_NEW], "zsh": ["5.9-8ubuntu3"]}},
        algo="SHA256",
        date=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
    )
    before = read_cfg(repo, "config.container.toml")
    resp = run(repo, idx, "group=llvm")
    assert resp.rc != 0
    assert any("in both" in (e.message or "") for e in resp.errors)
    assert read_cfg(repo, "config.container.toml") == before
