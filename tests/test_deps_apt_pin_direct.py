"""Offline vectors for the direct-index `deps:apt-pin` resolver and the `APT::Snapshot` mover.

Each test builds a tiny `dists/` tree (checksummed `InRelease` plus `Packages.xz` per component and
architecture) and reads it through `--indexes DIR` (`file:` URIs), the same code path as the network.
"""

from __future__ import annotations

import hashlib
import lzma
import re
from datetime import UTC, datetime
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
    clearsigned: bool = False,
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
        if clearsigned:
            body = (
                "-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA512\n\n"
                + body
                + "-----BEGIN PGP SIGNATURE-----\n\nxxxx\n-----END PGP SIGNATURE-----\n"
            )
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
    (tmp_path / "repo" / "docker" / "ubuntu").mkdir(parents=True)
    (tmp_path / "repo" / "docker" / "ubuntu" / "Dockerfile").write_text(
        "FROM ubuntu:26.10@sha256:" + "a" * 64 + "\n", encoding="utf-8"
    )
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
    again = run(repo, idx, "check")
    assert again.rc == 0 and again.snapshot is not None and not again.snapshot.moved


def test_clearsigned_inrelease_and_sha256_ubuntu_are_read(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    idx = make_indexes(tmp_path, algo="SHA256", clearsigned=True)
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
    assert (
        cli_main(["--repo", str(repo), "--max-snapshot-age", "14"]) == 2
    )  # needs --check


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
    text = rel.read_text()
    rel.write_text(re.sub(r" [0-9a-f]{128} ", " " + "0" * 128 + " ", text, count=1))
    resp = run(repo, idx, "group=ubuntu")
    assert resp.rc == 2 and read_cfg(repo, "config.container.toml") == CONFIG


def test_release_without_strong_checksums_is_refused(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    rel = idx / "ubuntu/dists/stonking/InRelease"
    rel.write_text(rel.read_text().replace("SHA512:", "MD5Sum:"))
    resp = run(repo, idx, "group=ubuntu")
    assert resp.rc == 2
    assert any("lists no SHA512 or SHA256" in (e.message or "") for e in resp.errors)


def test_missing_release_file_refuses_group(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    (idx / "llvm/dists" / LLVM_SUITE / "InRelease").unlink()
    resp = run(repo, idx, "group=llvm")
    assert resp.rc == 2 and read_cfg(repo, "config.container-cpp.toml") == CONFIG_CPP


def test_pin_missing_from_every_index_blocks_and_fails(tmp_path: Path) -> None:
    repo, idx = make_repo(tmp_path), make_indexes(tmp_path)
    cfg = repo / "unix/home/.config/mise/config.container.toml"
    cfg.write_text(CONFIG + '"apt:ghost" = "1.0-1"\n', encoding="utf-8")
    resp = run(repo, idx)
    assert resp.rc == 2
    assert any("ghost: in no index" in (e.message or "") for e in resp.errors)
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


def test_stale_snapshot_fails_check_only_past_max_age(tmp_path: Path, capsys) -> None:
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
