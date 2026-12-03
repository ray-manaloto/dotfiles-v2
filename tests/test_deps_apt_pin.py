"""Tests for schema-first `deps:apt-pin`, `container-apt-pins` guard, and Renovate deb patterns."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import os
import re
import subprocess
import tarfile
from pathlib import Path

import pytest

from deps_apt_pin import resolver, rewriter
from deps_apt_pin.cli import main as cli_main
from deps_apt_pin.cli import run_apt_pin
from deps_audit.auditor import audit_dependencies
from dotfiles_py.generated.deps_apt_pin_schema import (
    AptPinAction,
    AptPinErrorCode,
    AptPinResolver,
    AptPinResponse,
    AptPinReturnCode,
    AptPinStatus,
)
from dotfiles_py.generated.deps_audit_schema import (
    DepsAuditSourceKind,
    DepsAuditStatus,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIGEST = "sha256:" + "a" * 64
SAMPLE_IMAGE = f"ubuntu:26.10@{SAMPLE_DIGEST}"


def _load_doctor_checks():
    spec = importlib.util.spec_from_file_location(
        "doctor_checks", REPO_ROOT / "tasks" / "py" / "doctor_checks.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_synthetic_pgp_v4_key(
    payload_seed: bytes = b"synthetic-key",
) -> tuple[bytes, str, str]:
    """Build a valid RFC 4880 tag-6 v4 public-key packet `(raw_packet, armored_text, fp_hex)`."""
    body = b"\x04\x69\x00\x00\x00\x01" + hashlib.sha256(payload_seed).digest()
    fp = hashlib.sha1(b"\x99" + len(body).to_bytes(2, "big") + body).hexdigest().upper()
    pkt = bytes([0x99]) + len(body).to_bytes(2, "big") + body
    b64 = base64.b64encode(pkt).decode("ascii")
    armored = (
        "-----BEGIN PGP PUBLIC KEY BLOCK-----\n\n"
        f"{b64}\n"
        "-----END PGP PUBLIC KEY BLOCK-----\n"
    )
    return pkt, armored, fp


def _write_min_repo(
    root: Path,
    cfg_text: str,
    *,
    cfg_name: str = "config.container.toml",
    dockerfile_text: str | None = None,
) -> Path:
    mise_dir = root / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True, exist_ok=True)
    docker_dir = root / "docker" / "ubuntu"
    docker_dir.mkdir(parents=True, exist_ok=True)
    df = dockerfile_text or f"FROM {SAMPLE_IMAGE}\n"
    (docker_dir / "Dockerfile").write_text(df, encoding="utf-8")
    cfg_path = mise_dir / cfg_name
    cfg_path.write_text(cfg_text, encoding="utf-8")
    return cfg_path


def test_exact_version_validation_and_dpkg_compare() -> None:
    for valid in (
        "20260816ubuntu0.26.10.2",
        "8.20.0-2ubuntu11.1",
        "1:2.55.0-1ubuntu1.1",
        "1:23.1.7~++20261130074748+579f172ca5b5-1~exp1~20261130074759.100",
        "1.0.0~beta.3+repack-0ubuntu2",
        "5.9-8ubuntu3",
    ):
        assert rewriter.is_exact_deb_version(valid), valid

    for invalid in (
        "",
        "latest",
        "LATEST",
        "8.20.*",
        ">=8.20.0",
        "1.0-",
        ":1.0",
        "1:",
        "a:1.0",
        "abc123",
        "1.0 2.0",
    ):
        assert not rewriter.is_exact_deb_version(invalid), invalid

    assert rewriter.dpkg_compare("1.0~rc1-1", "1.0-1") < 0
    assert rewriter.dpkg_compare("1:1.0-1", "99.0-1") > 0
    assert rewriter.dpkg_compare("8.20.0-2ubuntu11", "8.20.0-2ubuntu11.1") < 0
    assert rewriter.dpkg_compare("8.20.0-2ubuntu2", "8.20.0-2ubuntu11") < 0
    assert (
        rewriter.dpkg_compare(
            "1:23.1.7~++20261129000000+aaa-1~exp1~1.1",
            "1:23.1.7~++20261130074748+bbb-1~exp1~2.1",
        )
        < 0
    )


def test_direct_producer_marks_snapshot_policy_refusal_as_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from deps_apt_pin.direct import DirectResult

    snapshot = tmp_path / "unix/home/.config/mise/assets/container/apt-snapshot.conf"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text('APT::Snapshot "20261201T000000Z";\n', encoding="utf-8")
    _write_min_repo(
        tmp_path,
        '[bootstrap.packages]\n"apt:curl" = "1.0-1"\n',
    )
    live = DirectResult(
        candidates={"amd64": {"curl": "2.0-1"}, "arm64": {"curl": "2.0-1"}},
        groups={"curl": "ubuntu"},
        present={"amd64": {}, "arm64": {}},
        ubuntu_date=datetime(2026, 12, 1, tzinfo=UTC),
        problems=[],
        refused_groups=set(),
    )
    monkeypatch.setattr(
        "deps_apt_pin.direct_run.resolve_direct",
        lambda *_args, **_kwargs: live,
    )

    result = run_apt_pin(tmp_path, resolver=AptPinResolver.DIRECT)

    assert result.rc == 2
    assert [entry.code for entry in result.errors] == [
        AptPinErrorCode.ERR_SNAPSHOT_STALE
    ]


def test_rewriter_latest_update_skew_collapse_and_multiline_safety(
    tmp_path: Path,
) -> None:
    cfg_text = (
        "#:schema https://mise.jdx.dev/schema/mise.json\n"
        '[bootstrap.files."/etc/demo"]\n'
        'content = """\n'
        "[bootstrap.packages]\n"
        '"apt:curl" = "fake"\n'
        '"""\n\n'
        "[bootstrap.packages]\n"
        '"apt:ca-certificates" = "20260816ubuntu0.26.10.2"\n'
        '"apt:curl" = "8.20.0-2ubuntu11"  # pinned curl\n'
        '"apt:zsh" = "latest"\n'
        '"apt:gcc-16" = "16.2.0-3ubuntu1"\n'
        '"apt:make:amd64" = { version = "4.4.1-3", os = "linux/x64" }\n'
        '"apt:make:arm64" = { version = "4.4.1-4", os = "linux/arm64" }\n'
    )
    cfg_path = _write_min_repo(tmp_path, cfg_text)
    os.chmod(cfg_path, 0o640)
    rel = cfg_path.relative_to(tmp_path).as_posix()

    candidates = {
        "amd64": {
            "ca-certificates": "20260816ubuntu0.26.10.2",
            "curl": "8.20.0-2ubuntu11.1",
            "zsh": "5.9-8ubuntu3",
            "gcc-16": "16.2.0-3ubuntu1+b1",
            "make": "4.4.1-5",
        },
        "arm64": {
            "ca-certificates": "20260816ubuntu0.26.10.2",
            "curl": "8.20.0-2ubuntu11.1",
            "zsh": "5.9-8ubuntu3",
            "gcc-16": "16.2.0-3ubuntu1+b2",
            "make": "4.4.1-5",
        },
    }

    # --check must fail with drift and never touch disk.
    chk_items, chk_mod = rewriter.plan_and_rewrite_file(
        cfg_path, rel, candidates, check_only=True
    )
    assert chk_mod is False
    assert cfg_path.read_text(encoding="utf-8") == cfg_text
    by_pkg = {i.package: i for i in chk_items}
    assert by_pkg["ca-certificates"].status == AptPinStatus.CURRENT
    assert by_pkg["curl"].status == AptPinStatus.DRIFTED
    assert by_pkg["curl"].action == AptPinAction.UPDATE
    assert by_pkg["zsh"].status == AptPinStatus.DRIFTED
    assert by_pkg["zsh"].action == AptPinAction.CONVERT_LATEST
    assert by_pkg["gcc-16"].status == AptPinStatus.SKEWED
    assert by_pkg["gcc-16"].action == AptPinAction.SPLIT_ARCH
    assert by_pkg["make"].status == AptPinStatus.DRIFTED
    assert by_pkg["make"].action == AptPinAction.COLLAPSE_ARCH

    # Apply rewrite atomically and verify result + idempotence.
    upd_items, upd_mod = rewriter.plan_and_rewrite_file(
        cfg_path, rel, candidates, check_only=False
    )
    assert upd_mod is True
    assert (cfg_path.stat().st_mode & 0o777) == 0o640
    rewritten = cfg_path.read_text(encoding="utf-8")
    assert '"apt:curl" = "8.20.0-2ubuntu11.1"  # pinned curl' in rewritten
    assert '"apt:zsh" = "5.9-8ubuntu3"' in rewritten
    assert (
        '"apt:gcc-16:amd64" = { version = "16.2.0-3ubuntu1+b1", os = "linux/x64" }'
        in rewritten
    )
    assert (
        '"apt:gcc-16:arm64" = { version = "16.2.0-3ubuntu1+b2", os = "linux/arm64" }'
        in rewritten
    )
    assert '"apt:make" = "4.4.1-5"' in rewritten
    assert ":amd64" not in rewritten.split('"apt:make"')[1]
    assert 'content = """\n[bootstrap.packages]\n"apt:curl" = "fake"\n"""' in rewritten
    assert {i.package: i.status for i in upd_items}["gcc-16"] == AptPinStatus.UPDATED

    # Re-checking after rewrite must be clean (idempotent, even for skewed gcc-16).
    re_items, re_mod = rewriter.plan_and_rewrite_file(
        cfg_path, rel, candidates, check_only=True
    )
    assert re_mod is False
    assert all(i.status == AptPinStatus.CURRENT for i in re_items)
    assert all(i.action == AptPinAction.UNCHANGED for i in re_items)


def test_rewriter_refuses_downgrade_unless_allowed(tmp_path: Path) -> None:
    cfg_path = _write_min_repo(
        tmp_path,
        '[bootstrap.packages]\n"apt:curl" = "8.20.0-2ubuntu11.2"\n',
    )
    rel = cfg_path.relative_to(tmp_path).as_posix()
    cands = {
        "amd64": {"curl": "8.20.0-2ubuntu11.1"},
        "arm64": {"curl": "8.20.0-2ubuntu11.1"},
    }

    with pytest.raises(rewriter.AptPinDowngradeError):
        rewriter.plan_and_rewrite_file(cfg_path, rel, cands)

    items, modified = rewriter.plan_and_rewrite_file(
        cfg_path, rel, cands, allow_downgrade=True
    )
    assert modified is True
    assert items[0].status == AptPinStatus.UPDATED


def test_resolver_dockerfile_pgp_policy_and_proxy_fallback(tmp_path: Path) -> None:
    df = tmp_path / "Dockerfile"
    df.write_text(
        f"FROM ghcr.io/jdx/mise:2026.11.15@{'sha256:' + 'b' * 64} AS mise\n"
        f"FROM {SAMPLE_IMAGE} AS extract\n"
        f"FROM {SAMPLE_IMAGE}\n",
        encoding="utf-8",
    )
    assert resolver.parse_dockerfile_ubuntu_image(df) == SAMPLE_IMAGE

    bad_df = tmp_path / "Dockerfile.bad"
    bad_df.write_text(
        f"FROM {SAMPLE_IMAGE} AS one\nFROM ubuntu:26.10@{'sha256:' + 'c' * 64}\n",
        encoding="utf-8",
    )
    with pytest.raises(resolver.AptPinResolveError):
        resolver.parse_dockerfile_ubuntu_image(bad_df)

    # OpenPGP v4 primary fingerprint check (both binary and armored).
    pkt, armored, fp = _make_synthetic_pgp_v4_key()
    assert resolver.extract_openpgp_primary_fingerprints(pkt) == {fp}
    assert resolver.extract_openpgp_primary_fingerprints(armored.encode("utf-8")) == {
        fp
    }
    assert resolver.fetch_and_verify_apt_key(
        "https://apt.llvm.org/llvm-snapshot.gpg.key",
        [fp.lower()],
        fetcher=lambda _u: armored.encode("utf-8"),
    ).startswith("-----BEGIN PGP PUBLIC KEY BLOCK-----")
    with pytest.raises(resolver.AptPinKeyError):
        resolver.fetch_and_verify_apt_key(
            "https://apt.llvm.org/llvm-snapshot.gpg.key",
            ["0" * 40],
            fetcher=lambda _u: armored.encode("utf-8"),
        )
    with pytest.raises(resolver.AptPinKeyError):
        resolver.fetch_and_verify_apt_key("http://apt.llvm.org/key", [fp])

    # Bundle containing an extra undeclared primary key must fail closed.
    pkt2, _armored2, _fp2 = _make_synthetic_pgp_v4_key(b"extra-unapproved-key")
    with pytest.raises(resolver.AptPinKeyError):
        resolver.fetch_and_verify_apt_key(
            "https://apt.llvm.org/llvm-snapshot.gpg.key",
            [fp],
            fetcher=lambda _u: pkt + pkt2,
        )

    # Out-of-order END before BEGIN must raise AptPinKeyError cleanly.
    bad_order_armor = (
        "-----END PGP PUBLIC KEY BLOCK-----\n"
        "-----BEGIN PGP PUBLIC KEY BLOCK-----\n\nabc\n"
    )
    with pytest.raises(resolver.AptPinKeyError):
        resolver.extract_openpgp_primary_fingerprints(bad_order_armor.encode("utf-8"))

    # deb822 rendering keeps HTTPS URLs intact and rejects control chars/newlines.
    src_cfg = {
        "uris": "https://apt.llvm.org/resolute/",
        "suites": "llvm-toolchain-resolute-23",
        "components": "main",
    }
    rendered = resolver.render_deb822_source("llvm", src_cfg, armored)
    assert "URIs: https://apt.llvm.org/resolute/" in rendered
    assert "http://HTTPS///" not in rendered
    assert "Signed-By:\n -----BEGIN PGP PUBLIC KEY BLOCK-----" in rendered
    with pytest.raises(rewriter.AptPinConfigError):
        resolver.render_deb822_source(
            "llvm",
            {**src_cfg, "suites": "stonking\nSigned-By: evil"},
            armored,
        )

    # apt-cache policy parsing fails closed on missing or (none).
    policy_out = (
        "curl:\n"
        "  Installed: (none)\n"
        "  Candidate: 8.20.0-2ubuntu11.1\n"
        "  Version table:\n"
        "git:arm64:\n"
        "  Installed: (none)\n"
        "  Candidate: 1:2.55.0-1ubuntu1.1\n"
    )
    assert resolver.parse_apt_cache_policy(policy_out, ["curl", "git"], "arm64") == {
        "curl": "8.20.0-2ubuntu11.1",
        "git": "1:2.55.0-1ubuntu1.1",
    }
    with pytest.raises(resolver.AptPinResolveError):
        resolver.parse_apt_cache_policy(
            "curl:\n  Candidate: (none)\n", ["curl"], "amd64"
        )

    # Proxy fallback to direct when proxied run fails, container security flags, tar-stdin staging, and --error-on=any.
    ca_file = tmp_path / "host-ca.pem"
    ca_file.write_text("dummy-ca", encoding="utf-8")
    seen_cmds: list[list[str]] = []

    def fake_run(cmd, **kw):
        seen_cmds.append(list(cmd))
        assert "-e" in cmd and "container=docker" in cmd
        assert "--rm" in cmd and "-i" in cmd
        assert "--privileged" not in cmd
        assert "-v" not in cmd
        assert "--error-on=any" in cmd[-1]
        assert (
            "Acquire::https::CaInfo=/tmp/extra-sources/ca-certificates.crt" in cmd[-1]
        )
        tar_payload = kw["input"]
        assert isinstance(tar_payload, bytes)
        with tarfile.open(fileobj=io.BytesIO(tar_payload), mode="r:gz") as tf:
            names = set(tf.getnames())
            assert {
                "packages.txt",
                "sources/mise-llvm.sources",
                "ca-certificates.crt",
            } <= names
        if len(seen_cmds) == 1:
            assert "Acquire::http::Proxy=http://10.0.0.2:3142" in cmd[-1]
            assert "Acquire::https::Proxy=DIRECT" in cmd[-1]
            return subprocess.CompletedProcess(
                cmd, 100, stdout=b"", stderr=b"proxy down"
            )
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=b"curl:\n  Installed: (none)\n  Candidate: 8.20.0-2ubuntu11.1\n",
            stderr=b"",
        )

    resolved, used_cache = resolver.resolve_packages_in_container(
        image=SAMPLE_IMAGE,
        arch="amd64",
        packages=["curl"],
        extra_sources=[("llvm", src_cfg, armored)],
        apt_cache_url="http://10.0.0.2:3142",
        docker_context="desktop-linux",
        ca_bundle=ca_file,
        runner=fake_run,
    )
    assert resolved == {"curl": "8.20.0-2ubuntu11.1"}
    assert used_cache is False
    assert len(seen_cmds) == 2


def test_guard_check_container_apt_pins_rejects_bad_and_accepts_exact(
    tmp_path: Path,
) -> None:
    doc = _load_doctor_checks()
    # Repo main must pass today.
    assert doc.check_container_apt_pins(REPO_ROOT) == []

    # Valid plain + arch-split fixture passes.
    _write_min_repo(
        tmp_path,
        (REPO_ROOT / "unix/home/.config/mise/config.container-cpp.toml").read_text(),
        cfg_name="config.container-cpp.toml",
    )
    _write_min_repo(
        tmp_path,
        "[bootstrap.packages]\n"
        '"apt:curl" = "8.20.0-2ubuntu11.1"\n'
        '"apt:gcc-16:amd64" = { version = "16.2.0-3ubuntu1+b1", os = "linux/x64" }\n'
        '"apt:gcc-16:arm64" = { version = "16.2.0-3ubuntu1+b2", os = "linux/arm64" }\n'
        '"apt:zsh:amd64" = { version = "5.9-8ubuntu3", os = ["linux/x64"] }\n',
    )
    assert doc.check_container_apt_pins(tmp_path) == []

    # Invalid cases must fail closed.
    bad_configs = [
        '[bootstrap.packages]\n"apt:curl" = "latest"\n',
        '[bootstrap.packages]\n"apt:curl" = "LATEST"\n',
        '[bootstrap.packages]\n"apt:curl" = ""\n',
        '[bootstrap.packages]\n"apt:curl" = "8.20.*"\n',
        '[bootstrap.packages]\n"apt:curl" = ">=8.20"\n',
        '[bootstrap.packages]\n"apt:curl" = { os = "linux" }\n',
        '[bootstrap.packages]\n"apt:curl:amd64" = "8.20.0-2ubuntu11.1"\n',
        '[bootstrap.packages]\n"apt:curl:amd64" = { version = "8.20.0-2ubuntu11.1", os = "linux/arm64" }\n',
        '[bootstrap.packages]\n"apt:curl" = "8.20.0-2ubuntu11.1"\n"apt:curl:amd64" = { version = "8.20.0-2ubuntu11.1", os = "linux/x64" }\n',
    ]
    for bad in bad_configs:
        _write_min_repo(tmp_path, bad)
        errs = doc.check_container_apt_pins(tmp_path)
        assert errs, f"expected guard failure for:\n{bad}"


def test_guard_requires_p2996_build_deps_in_container_cpp(tmp_path: Path) -> None:
    doc = _load_doctor_checks()
    deps = list(doc._P2996_BUILD_DEPS)
    assert sorted(deps) == sorted(
        [
            "zstd",
            "python3-dev",
            "swig",
            "libedit-dev",
            "libxml2-dev",
            "zlib1g-dev",
            "libzstd-dev",
            "libncurses-dev",
            "libffi-dev",
        ]
    )
    full = "[bootstrap.packages]\n" + "".join(
        f'"apt:{d}" = "4.0-1"\n' for d in ("python3", *deps)
    )
    _write_min_repo(tmp_path, full, cfg_name="config.container-cpp.toml")
    assert doc.check_container_apt_pins(tmp_path) == []
    for missing in deps:
        body = full.replace(f'"apt:{missing}" = "4.0-1"\n', "")
        _write_min_repo(tmp_path, body, cfg_name="config.container-cpp.toml")
        errs = doc.check_container_apt_pins(tmp_path)
        assert any(f"'apt:{missing}'" in e for e in errs), missing
    one_arch = full.replace(
        '"apt:swig" = "4.0-1"\n',
        '"apt:swig:amd64" = { version = "4.5.0-3", os = "linux/x64" }\n',
    )
    _write_min_repo(tmp_path, one_arch, cfg_name="config.container-cpp.toml")
    assert any("'apt:swig'" in e for e in doc.check_container_apt_pins(tmp_path))
    arm64 = '"apt:swig:arm64" = { version = "2:10.0-1", os = "linux/arm64" }\n'
    cpp = _write_min_repo(
        tmp_path, one_arch + arm64, cfg_name="config.container-cpp.toml"
    )
    assert doc.check_container_apt_pins(tmp_path) == []
    for old_swig in ("3.0.12-2", "12:3.0.12-2"):
        cpp.write_text(one_arch + arm64.replace("2:10.0-1", old_swig))
        errors = doc.check_container_apt_pins(tmp_path)
        assert len(errors) == 1 and "SWIG 4" in errors[0] and "arm64" in errors[0]
    mismatch = full.replace('"apt:python3" = "4.0-1"', '"apt:python3" = "3.14.7-3"')
    _write_min_repo(tmp_path, mismatch, cfg_name="config.container-cpp.toml")
    assert any("must match" in e for e in doc.check_container_apt_pins(tmp_path))


def test_guard_requires_cpp_overlay_and_package_table(tmp_path: Path) -> None:
    doc = _load_doctor_checks()
    _write_min_repo(tmp_path, "[bootstrap]\n")
    assert any(
        "config.container-cpp.toml" in e for e in doc.check_container_apt_pins(tmp_path)
    )
    for empty in ("", "[bootstrap]\n"):
        _write_min_repo(tmp_path, empty, cfg_name="config.container-cpp.toml")
        errors = doc.check_container_apt_pins(tmp_path)
        assert any(
            "config.container-cpp.toml" in e and "[bootstrap.packages]" in e
            for e in errors
        )
        assert all("config.container.toml" not in e for e in errors)


@pytest.mark.parametrize("split_pkg", ["python3", "python3-dev"])
def test_guard_compares_python_versions_per_arch(
    tmp_path: Path, split_pkg: str
) -> None:
    doc = _load_doctor_checks()
    base = "[bootstrap.packages]\n" + "".join(
        f'"apt:{dep}" = "4"\n' for dep in doc._P2996_BUILD_DEPS if dep != "python3-dev"
    )
    plain_pkg = "python3" if split_pkg == "python3-dev" else "python3-dev"
    common = base + f'"apt:{plain_pkg}" = {{ version = "1" }}\n'
    amd64 = f'"apt:{split_pkg}:amd64" = {{ version = "1", os = "linux/x64" }}\n'
    arm64 = f'"apt:{split_pkg}:arm64" = {{ version = "2", os = ["linux/arm64"] }}\n'
    path = _write_min_repo(
        tmp_path, common + amd64 + arm64, cfg_name="config.container-cpp.toml"
    )
    errors = doc.check_container_apt_pins(tmp_path)
    assert len(errors) == 1 and "must match" in errors[0] and "arm64" in errors[0]
    path.write_text(common + amd64)
    errors = doc.check_container_apt_pins(tmp_path)
    assert (
        len(errors) == 1 and f"'apt:{split_pkg}'" in errors[0] and "arm64" in errors[0]
    )
    path.write_text(
        base
        + amd64
        + arm64
        + (amd64 + arm64).replace(f"apt:{split_pkg}:", f"apt:{plain_pkg}:")
    )
    assert doc.check_container_apt_pins(tmp_path) == []


def test_guard_requires_p2996_host_tools_declared(tmp_path: Path) -> None:
    doc = _load_doctor_checks()
    assert doc.check_p2996_host_tools(REPO_ROOT) == []
    cfg = tmp_path / "unix" / "home" / ".config" / "mise" / "config.toml"
    cfg.parent.mkdir(parents=True)
    for body in (
        "[tools]\n",
        '[tools]\n"pypi:swig" = "4.5.1"\n',
        '[tools]\n"pypi:swig" = { version = "4.5.1" }\n',
        '[tools]\n"pypi:swig" = { version = "latest", os = ["macos"] }\n',
        '[tools]\n"pypi:swig" = { version = "4.5", os = ["macos"] }\n',
        '[tools]\n"pypi:swig" = { version = "3.0.12", os = ["macos"] }\n',
        '[tools]\n"pypi:swig" = { version = 4, os = ["macos"] }\n',
        '[tools]\n"pypi:swig" = { version = "4.5.1", os = ["macos", "linux"] }\n',
    ):
        cfg.write_text(body, encoding="utf-8")
        assert doc.check_p2996_host_tools(tmp_path), body
    for version in ("4.0.0", "4.5.1.post1", "10.0.0"):
        cfg.write_text(
            f'[tools]\n"pypi:swig" = {{ version = "{version}", os = ["macos"] }}\n',
            encoding="utf-8",
        )
        assert doc.check_p2996_host_tools(tmp_path) == []
    cfg.write_text('[tools]\n"pypi:swig" = { version = "4.5.1", os = "macos" }\n')
    assert doc.check_p2996_host_tools(tmp_path) == []


def _extract_deb_match_strings(renovate_text: str) -> list[str]:
    patterns: list[str] = []
    pos = 0
    n = len(renovate_text)
    while True:
        marker = renovate_text.find('datasourceTemplate: "deb"', pos)
        if marker < 0:
            break
        ms_idx = renovate_text.index("matchStrings:", marker)
        i = renovate_text.index("[", ms_idx) + 1
        closed = False
        while i < n:
            ch = renovate_text[i]
            if renovate_text.startswith("//", i):
                nl = renovate_text.find("\n", i)
                i = n if nl < 0 else nl + 1
                continue
            if renovate_text.startswith("/*", i):
                end_c = renovate_text.find("*/", i + 2)
                if end_c < 0:
                    raise AssertionError("unterminated block comment in matchStrings")
                i = end_c + 2
                continue
            if ch == "]":
                pos = i + 1
                closed = True
                break
            if ch in {"'", '"'}:
                quote = ch
                i += 1
                buf: list[str] = []
                closed_str = False
                while i < n:
                    cur = renovate_text[i]
                    if cur == "\\":
                        i += 1
                        if i >= n:
                            raise AssertionError("unterminated escape in matchStrings")
                        esc = renovate_text[i]
                        if esc == "n":
                            buf.append("\n")
                        elif esc == "t":
                            buf.append("\t")
                        elif esc == "r":
                            buf.append("\r")
                        else:
                            buf.append(esc)
                        i += 1
                        continue
                    if cur == quote:
                        i += 1
                        closed_str = True
                        break
                    buf.append(cur)
                    i += 1
                if not closed_str:
                    raise AssertionError("unterminated string literal in matchStrings")
                patterns.append("".join(buf))
                continue
            i += 1
        if not closed:
            raise AssertionError("unterminated matchStrings array")
    return patterns


def test_renovate_deb_regexes_match_plain_and_arch_split_lines() -> None:
    renovate_text = (REPO_ROOT / ".github" / "renovate.json5").read_text(
        encoding="utf-8"
    )
    raw_patterns = _extract_deb_match_strings(renovate_text)
    assert len(raw_patterns) == 2
    split_raw = next(p for p in raw_patterns if "(?<arch>" in p)
    plain_raw = next(p for p in raw_patterns if "(?<arch>" not in p)
    plain_pat = re.compile(plain_raw.replace("(?<", "(?P<"))
    split_pat = re.compile(split_raw.replace("(?<", "(?P<"))

    assert "(?:^|\\\\n)" in renovate_text
    assert "github>ray-manaloto/renovate-config#v" in renovate_text
    assert 'minimumReleaseAge: "1 hour"' not in renovate_text
    assert "minimumReleaseAgeBehaviour" not in renovate_text
    assert "binaryArch=arm64" in renovate_text
    assert "https://ports.ubuntu.com/ubuntu-ports" in renovate_text

    sample = (
        "[bootstrap.packages]\n"
        '"apt:curl" = "8.20.0-2ubuntu11.1"\n'
        '"apt:clang-23" = "1:23.1.7~++20261130074748+579f172ca5b5-1~exp1~20261130074759.100"\n'
        '"apt:gcc-16:amd64" = { version = "16.2.0-3ubuntu1+b1", os = "linux/x64" }\n'
        '"apt:gcc-16:arm64" = { version = "16.2.0-3ubuntu1+b2", os = "linux/arm64" }\n'
    )
    plain_matches = [m.groupdict() for m in plain_pat.finditer(sample)]
    split_matches = [m.groupdict() for m in split_pat.finditer(sample)]
    assert plain_matches == [
        {"depName": "curl", "currentValue": "8.20.0-2ubuntu11.1"},
        {
            "depName": "clang-23",
            "currentValue": "1:23.1.7~++20261130074748+579f172ca5b5-1~exp1~20261130074759.100",
        },
    ]
    assert split_matches == [
        {"depName": "gcc-16", "arch": "amd64", "currentValue": "16.2.0-3ubuntu1+b1"},
        {"depName": "gcc-16", "arch": "arm64", "currentValue": "16.2.0-3ubuntu1+b2"},
    ]


def test_deps_audit_handles_arch_split_apt_tables(tmp_path: Path) -> None:
    _write_min_repo(
        tmp_path,
        "[bootstrap.packages]\n"
        '"apt:gcc-16:amd64" = { version = "16.2.0-3ubuntu1", os = "linux/x64" }\n',
    )
    (tmp_path / "unix" / "home" / ".config" / "mise" / "config.toml").write_text(
        'min_version = "2026.11.15"\n', encoding="utf-8"
    )
    resp = audit_dependencies(
        tmp_path,
        offline=True,
        sources={DepsAuditSourceKind.MISE_TOOL},
    )
    by_name = {i.name: i for i in resp.items}
    item = by_name["apt:gcc-16:amd64"]
    assert item.current_version == "16.2.0-3ubuntu1"
    assert item.os_scope == ["linux/x64"]
    assert item.status == DepsAuditStatus.PINNED_HELD


def test_cli_help_filters_json_envelope_and_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    help_proc = subprocess.run(
        ["bash", str(REPO_ROOT / "tasks" / "deps" / "apt-pin"), "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "deps-apt-pin" in help_proc.stdout
    assert "--check" in help_proc.stdout
    assert "--package" in help_proc.stdout
    assert "--file" in help_proc.stdout

    _write_min_repo(
        tmp_path,
        '[bootstrap.packages]\n"apt:curl" = "8.20.0-2ubuntu11.1"\n"apt:zsh" = "latest"\n',
    )
    _write_min_repo(
        tmp_path,
        '[bootstrap.packages]\n"apt:make" = "4.4.1-3"\n',
        cfg_name="config.container-extra.toml",
    )

    monkeypatch.setattr("deps_apt_pin.cli.probe_apt_cache_url", lambda: None)
    monkeypatch.setattr("deps_apt_pin.cli.find_ca_bundle", lambda: None)

    def fake_resolve(**kwargs):
        pkgs = {s.package for s in kwargs["spans"]}
        out = {"amd64": {}, "arm64": {}}
        for p in pkgs:
            if p == "curl":
                out["amd64"][p] = out["arm64"][p] = "8.20.0-2ubuntu11.1"
            elif p == "zsh":
                out["amd64"][p] = out["arm64"][p] = "5.9-8ubuntu3"
            elif p == "make":
                out["amd64"][p] = out["arm64"][p] = "4.4.1-3"
        return out, False

    monkeypatch.setattr("deps_apt_pin.cli.resolve_for_spans", fake_resolve)

    # Unmatched --package exits 2 cleanly.
    bad_resp = run_apt_pin(
        tmp_path, packages=["nonexistent"], resolver=AptPinResolver.CONTAINER
    )
    assert bad_resp.rc == 2
    assert bad_resp.errors[0].code == AptPinErrorCode.ERR_INVALID_INPUT

    # Filtered --file + --package --check -> exit 1 (drift on zsh), --write-log writes JSONL.
    state_dir = tmp_path / "state"
    rc_chk = cli_main(
        [
            "--repo",
            str(tmp_path),
            "--resolver",
            "container",
            "--file",
            "config.container.toml",
            "--package",
            "zsh",
            "--check",
            "--json",
            "--state-dir",
            str(state_dir),
            "--write-log",
        ]
    )
    assert rc_chk == 1
    captured = capsys.readouterr()
    parsed = AptPinResponse.model_validate_json(captured.out)
    assert parsed.rc == 1
    assert parsed.summary.drifted == 1
    assert parsed.summary.returns[0].code == AptPinReturnCode.RET_DRIFT
    assert re.fullmatch(
        r"[0-9]{8}T[0-9]{6}\.[0-9]{9}(?:Z|[+-][0-9]{4})", parsed.timestamp
    )
    assert (state_dir / "deps-apt-pin.log.jsonl").is_file()

    # Actual write on config.container.toml converts zsh, then check passes rc=0.
    rc_upd = cli_main(
        [
            "--repo",
            str(tmp_path),
            "--resolver",
            "container",
            "--file",
            "config.container.toml",
            "--json",
        ]
    )
    assert rc_upd == 0
    upd_payload = AptPinResponse.model_validate_json(capsys.readouterr().out)
    assert upd_payload.summary.files_modified == 1
    assert upd_payload.summary.updated == 1
    assert upd_payload.summary.current == 1
    assert upd_payload.summary.returns[0].code == AptPinReturnCode.RET_UPDATED

    rc_clean = cli_main(
        [
            "--repo",
            str(tmp_path),
            "--resolver",
            "container",
            "--check",
            "--json",
        ]
    )
    assert rc_clean == 0
    clean_payload = AptPinResponse.model_validate_json(capsys.readouterr().out)
    assert clean_payload.summary.files_checked == 2
    assert clean_payload.summary.returns[0].code == AptPinReturnCode.RET_OK


def test_task_wrapper_fails_closed_on_malformed_filter_quoting(tmp_path: Path) -> None:
    orig_body = '[bootstrap.packages]\n"apt:zsh" = "latest"\n'
    cfg_path = _write_min_repo(tmp_path, orig_body)
    task_script = REPO_ROOT / "tasks" / "deps" / "apt-pin"

    for bad_env in (
        {"usage_package": "'unclosed"},
        {"usage_file": '"unclosed'},
    ):
        env = {k: v for k, v in os.environ.items() if not k.startswith("usage_")}
        env["usage_repo"] = str(tmp_path)
        env.update(bad_env)
        proc = subprocess.run(
            ["bash", str(task_script)],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2
        assert "invalid filter quoting" in proc.stderr
        assert cfg_path.read_text(encoding="utf-8") == orig_body


def test_rewriter_and_cli_hardening_regression_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    doc = _load_doctor_checks()
    huge_epoch = ("9" * 5000) + ":1.0-1"
    assert not rewriter.is_exact_deb_version(huge_epoch)
    assert not doc._is_exact_apt_version(huge_epoch)

    # [[array]] resets table scope; single-quoted literal pins rewrite; CRLF bytes stay CRLF;
    # arm64-first comments stay attached to their arch and merge distinct notes on collapse.
    crlf_cfg = (
        "[bootstrap.packages]\r\n"
        "'apt:zsh' = 'latest'\r\n"
        '"apt:gcc-16:arm64" = { version = "16.2.0-3ubuntu1+b1", os = "linux/arm64" }  # arm note\r\n'
        '"apt:gcc-16:amd64" = { version = "16.2.0-3ubuntu1+b2", os = "linux/x64" }  # amd note\r\n'
        "\r\n[[other]]\r\n"
        '"apt:curl" = "ignored-in-other-table"\r\n'
    )
    cfg_path = _write_min_repo(tmp_path, "")
    cfg_path.write_bytes(crlf_cfg.encode("utf-8"))
    rel = cfg_path.relative_to(tmp_path).as_posix()

    cands = {
        "amd64": {"zsh": "5.9-8ubuntu3", "gcc-16": "16.2.0-3ubuntu2+b1"},
        "arm64": {"zsh": "5.9-8ubuntu3", "gcc-16": "16.2.0-3ubuntu2+b2"},
    }
    _, mod = rewriter.plan_and_rewrite_file(cfg_path, rel, cands, check_only=False)
    assert mod is True
    raw_bytes = cfg_path.read_bytes()
    assert b"\r\n" in raw_bytes
    assert (
        b"\r\n" in raw_bytes and b'"apt:curl" = "ignored-in-other-table"' in raw_bytes
    )
    text_after = rewriter.read_text_preserve_newlines(cfg_path)
    assert '"apt:zsh" = "5.9-8ubuntu3"\r\n' in text_after
    assert (
        '"apt:gcc-16:amd64" = { version = "16.2.0-3ubuntu2+b1", os = "linux/x64" }  # amd note\r\n'
        in text_after
    )
    assert (
        '"apt:gcc-16:arm64" = { version = "16.2.0-3ubuntu2+b2", os = "linux/arm64" }  # arm note\r\n'
        in text_after
    )

    # Collapse preserves both distinct comments.
    _, mod2 = rewriter.plan_and_rewrite_file(
        cfg_path,
        rel,
        {
            "amd64": {"zsh": "5.9-8ubuntu3", "gcc-16": "16.2.0-3ubuntu3"},
            "arm64": {"zsh": "5.9-8ubuntu3", "gcc-16": "16.2.0-3ubuntu3"},
        },
        check_only=False,
    )
    assert mod2 is True
    assert (
        '"apt:gcc-16" = "16.2.0-3ubuntu3"  # amd note; arm note\r\n'
        in rewriter.read_text_preserve_newlines(cfg_path)
    )

    # Concurrent edit between snapshot and write aborts cleanly without overwriting.
    snap = rewriter.read_text_preserve_newlines(cfg_path)
    edited_externally = snap.replace("5.9-8ubuntu3", "5.9-8ubuntu4")
    cfg_path.write_bytes(edited_externally.encode("utf-8"))
    with pytest.raises(rewriter.AptPinConfigError, match="modified concurrently"):
        rewriter.plan_and_rewrite_file(
            cfg_path,
            rel,
            {
                "amd64": {"zsh": "5.9-8ubuntu5", "gcc-16": "16.2.0-3ubuntu3"},
                "arm64": {"zsh": "5.9-8ubuntu5", "gcc-16": "16.2.0-3ubuntu3"},
            },
            expected_raw_text=snap,
            check_only=False,
        )
    assert rewriter.read_text_preserve_newlines(cfg_path) == edited_externally

    # Unqualified entry with os filter fails closed.
    bad_os_cfg = _write_min_repo(
        tmp_path,
        '[bootstrap.packages]\n"apt:curl" = { version = "1.0", os = "linux/x64" }\n',
        cfg_name="config.container-bad.toml",
    )
    with pytest.raises(rewriter.AptPinConfigError, match="cannot carry an `os` filter"):
        rewriter.parse_config_apt_pins(
            rewriter.read_text_preserve_newlines(bad_os_cfg),
            bad_os_cfg.name,
        )
    bad_os_cfg.unlink()

    # Partial unmatched --file must fail ERR_INVALID_INPUT.
    monkeypatch.setattr("deps_apt_pin.cli.probe_apt_cache_url", lambda: None)
    monkeypatch.setattr("deps_apt_pin.cli.find_ca_bundle", lambda: None)
    unmatched = run_apt_pin(
        tmp_path, files=["config.container.toml", "config.container-typo.toml"]
    )
    assert unmatched.rc == 2
    assert unmatched.errors[0].code == AptPinErrorCode.ERR_INVALID_INPUT

    # --state-dir pointing to a regular file fails closed with valid AptPinResponse JSON.
    bad_state_file = tmp_path / "not-a-dir"
    bad_state_file.write_text("x", encoding="utf-8")
    rc_log_err = cli_main(
        [
            "--repo",
            str(tmp_path),
            "--resolver",
            "container",
            "--check",
            "--json",
            "--state-dir",
            str(bad_state_file),
            "--write-log",
        ]
    )
    assert rc_log_err == 2
    log_err_resp = AptPinResponse.model_validate_json(capsys.readouterr().out)
    assert log_err_resp.errors[0].code == AptPinErrorCode.ERR_IO_FAILURE

    # Unreadable/non-UTF-8 Dockerfile returns ERR_IO_FAILURE.
    (tmp_path / "docker" / "ubuntu" / "Dockerfile").write_bytes(b"\xff\xfe\xfd")
    df_err = run_apt_pin(tmp_path, resolver=AptPinResolver.CONTAINER)
    assert df_err.rc == 2
    assert df_err.errors[0].code == AptPinErrorCode.ERR_IO_FAILURE

    # Wrapper resolves caller-relative --file against MISE_ORIGINAL_CWD.
    (tmp_path / "docker" / "ubuntu" / "Dockerfile").write_text(
        f"FROM {SAMPLE_IMAGE}\n", encoding="utf-8"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("usage_")}
    env["MISE_ORIGINAL_CWD"] = str(tmp_path / "unix" / "home" / ".config")
    env["usage_repo"] = str(tmp_path)
    env["usage_file"] = "mise/config.container.toml"
    env["usage_docker_context"] = "nonexistent-context"
    env["usage_no_cache"] = "true"
    env["usage_json"] = "true"
    env["usage_resolver"] = "container"
    proc = subprocess.run(
        ["bash", str(REPO_ROOT / "tasks" / "deps" / "apt-pin")],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    # Reaches Docker resolution (ERR_DOCKER_FAILED) instead of rejecting --file!
    wrap_resp = AptPinResponse.model_validate_json(proc.stdout)
    assert wrap_resp.errors[0].code == AptPinErrorCode.ERR_DOCKER_FAILED


def test_cli_mixed_valid_and_unknown_package_fails_before_resolving_or_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orig_body = '[bootstrap.packages]\n"apt:zsh" = "latest"\n"apt:curl" = "8.20.0-2ubuntu11.1"\n'
    cfg_path = _write_min_repo(tmp_path, orig_body)

    def fail_if_called(*args, **kwargs):
        raise AssertionError(
            "Pass 2 helpers must not run when Pass 1 pre-validation fails"
        )

    monkeypatch.setattr("deps_apt_pin.cli.probe_apt_cache_url", fail_if_called)
    monkeypatch.setattr("deps_apt_pin.cli.find_ca_bundle", fail_if_called)
    monkeypatch.setattr("deps_apt_pin.cli.resolve_for_spans", fail_if_called)

    resp = run_apt_pin(
        tmp_path,
        packages=["zsh", "nonexistent"],
        check_only=False,
        resolver=AptPinResolver.CONTAINER,
    )
    assert resp.rc == 2
    assert resp.items == []
    assert resp.apt_cache_used is False
    assert resp.summary.files_modified == 0
    assert resp.errors[0].code == AptPinErrorCode.ERR_INVALID_INPUT
    assert "nonexistent" in (resp.errors[0].message or "")
    assert cfg_path.read_text(encoding="utf-8") == orig_body


def test_invalid_utf8_and_doctor_inline_table_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = _write_min_repo(
        tmp_path, '[bootstrap.packages]\n"apt:curl" = "8.20.0-2ubuntu11.1"\n'
    )
    _write_min_repo(
        tmp_path,
        '[bootstrap.packages]\n"apt:zsh" = "latest"\n',
        cfg_name="config.container-extra.toml",
    )
    cfg_path.write_bytes(b"\xff\xfe[bootstrap.packages]\n")

    def fail_if_called(*args, **kwargs):
        raise AssertionError(
            "Pass 2 helpers must not run when Pass 1 config read/parse fails"
        )

    monkeypatch.setattr("deps_apt_pin.cli.probe_apt_cache_url", fail_if_called)
    monkeypatch.setattr("deps_apt_pin.cli.find_ca_bundle", fail_if_called)
    monkeypatch.setattr("deps_apt_pin.cli.resolve_for_spans", fail_if_called)
    resp = run_apt_pin(tmp_path, check_only=False, resolver=AptPinResolver.CONTAINER)
    assert resp.rc == 2
    assert resp.items == []
    assert resp.apt_cache_used is False
    assert resp.errors[0].code == AptPinErrorCode.ERR_IO_FAILURE

    doctor_mod = _load_doctor_checks()
    doc_errors = doctor_mod.check_container_apt_pins(tmp_path)
    assert any("config.container.toml" in e and "invalid TOML" in e for e in doc_errors)
    assert any(
        "config.container-extra.toml" in e and "'apt:zsh'" in e for e in doc_errors
    )

    (
        tmp_path / "unix" / "home" / ".config" / "mise" / "config.container-extra.toml"
    ).unlink()
    cfg_path.write_text(
        "[bootstrap.packages]\n"
        '"apt:curl" = { version = "8.20.0-2ubuntu11.1", os = "linux/x64" }\n'
        '"apt:zsh:amd64" = { version = "5.9-8ubuntu3", os = "linux/x64", extra = true }\n',
        encoding="utf-8",
    )
    parity_errors = doctor_mod.check_container_apt_pins(tmp_path)
    assert any("unqualified 'apt:curl'" in e and "os" in e for e in parity_errors)
    assert any(
        "'apt:zsh:amd64'" in e and "unsupported inline-table keys" in e
        for e in parity_errors
    )


def test_quoted_hash_table_header_and_leading_zero_epoch(tmp_path: Path) -> None:
    # Unrelated quoted array-of-tables header containing `#` must exit [bootstrap.packages]
    # and fail closed when the real bootstrap pin uses unsupported multiline syntax.
    bad_cfg = _write_min_repo(
        tmp_path,
        '[bootstrap.packages]\n"apt:curl" = """1.0"""\n[["other#name"]]\n"apt:curl" = "2.0"\n',
    )
    with pytest.raises(rewriter.AptPinConfigError):
        rewriter.parse_config_apt_pins(
            rewriter.read_text_preserve_newlines(bad_cfg), bad_cfg.name
        )

    ok_cfg = _write_min_repo(
        tmp_path,
        '[bootstrap.packages]\n"apt:zsh" = "5.9-8ubuntu2"\n'
        '[["other#name"]]\n"apt:curl" = "2.0"\n',
    )
    spans = rewriter.parse_config_apt_pins(
        rewriter.read_text_preserve_newlines(ok_cfg), ok_cfg.name
    )
    assert [s.package for s in spans] == ["zsh"]
    _, modified = rewriter.plan_and_rewrite_file(
        ok_cfg,
        ok_cfg.name,
        {"amd64": {"zsh": "5.9-8ubuntu3"}, "arm64": {"zsh": "5.9-8ubuntu3"}},
    )
    assert modified is True
    assert '[["other#name"]]\n"apt:curl" = "2.0"\n' in ok_cfg.read_text(
        encoding="utf-8"
    )

    # 5,000 leading zeroes in epoch must not trigger CPython int_max_str_digits ValueError.
    zero_epoch = ("0" * 5000) + ":1.0"
    assert rewriter.is_exact_deb_version(zero_epoch)
    assert rewriter.dpkg_compare(zero_epoch, "1.0") == 0
    assert rewriter.dpkg_compare(zero_epoch, "2.0") < 0
    assert _load_doctor_checks()._is_exact_apt_version(zero_epoch)
    zcfg = _write_min_repo(
        tmp_path, f'[bootstrap.packages]\n"apt:zsh" = "{zero_epoch}"\n'
    )
    items, zmod = rewriter.plan_and_rewrite_file(
        zcfg, zcfg.name, {"amd64": {"zsh": "2.0"}, "arm64": {"zsh": "2.0"}}
    )
    assert zmod is True
    assert items[0].status == AptPinStatus.UPDATED
    assert '"apt:zsh" = "2.0"' in zcfg.read_text(encoding="utf-8")


def test_deb822_rejects_leading_trailing_control_chars_before_strip() -> None:
    _, armored, _ = _make_synthetic_pgp_v4_key(b"deb822-raw")
    for field, bad_val in (
        ("uris", "\nhttps://apt.llvm.org/resolute/"),
        ("uris", "https://apt.llvm.org/resolute/\r"),
        ("uris", "\thttps://apt.llvm.org/resolute/"),
        ("suites", "\n"),
        ("suites", "llvm-toolchain-resolute\n"),
        ("components", "\nmain"),
        ("architectures", "amd64\r"),
    ):
        cfg: dict[str, str] = {
            "uris": "https://apt.llvm.org/resolute/",
            "suites": "llvm",
        }
        cfg[field] = bad_val
        with pytest.raises(resolver.AptPinConfigError, match="control characters"):
            resolver.render_deb822_source("llvm", cfg, armored)

    rendered = resolver.render_deb822_source(
        "llvm",
        {"uris": "  https://apt.llvm.org/resolute/  ", "suites": "  llvm  "},
        armored,
    )
    assert "URIs: https://apt.llvm.org/resolute/\nSuites: llvm\n" in rendered


def test_atomic_write_lock_and_pre_replace_race_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from filelock import FileLock

    cfg = _write_min_repo(
        tmp_path, '[bootstrap.packages]\n"apt:zsh" = "5.9-8ubuntu2"\n'
    )
    lock = FileLock(str(rewriter._config_lock_path(cfg)))
    monkeypatch.setattr(rewriter, "_CONFIG_LOCK_TIMEOUT_S", 0.05)
    with (
        lock,
        pytest.raises(rewriter.AptPinConfigError, match="concurrent config lock"),
    ):
        rewriter.plan_and_rewrite_file(
            cfg,
            cfg.name,
            {"amd64": {"zsh": "5.9-8ubuntu3"}, "arm64": {"zsh": "5.9-8ubuntu3"}},
        )
    assert '"apt:zsh" = "5.9-8ubuntu2"' in cfg.read_text(encoding="utf-8")

    # Simulate an uncooperative external writer between pre-write check and os.replace().
    orig_chmod = os.chmod

    def race_during_chmod(target: Path, mode: int) -> None:
        orig_chmod(target, mode)
        cfg.write_text(
            '[bootstrap.packages]\n"apt:zsh" = "5.9-8ubuntu99"\n', encoding="utf-8"
        )

    monkeypatch.setattr(os, "chmod", race_during_chmod)
    with pytest.raises(rewriter.AptPinConfigError, match="before atomic replace"):
        rewriter.plan_and_rewrite_file(
            cfg,
            cfg.name,
            {"amd64": {"zsh": "5.9-8ubuntu3"}, "arm64": {"zsh": "5.9-8ubuntu3"}},
        )
    assert '"apt:zsh" = "5.9-8ubuntu99"' in cfg.read_text(encoding="utf-8")
    leftovers = [
        p for p in cfg.parent.iterdir() if p.name.startswith(".config.container")
    ]
    assert leftovers == []


def test_tool_os_list_normalizes_scalar_and_list_filters() -> None:
    doc = _load_doctor_checks()
    assert doc._tool_os_list({"version": "1", "os": "macOS"}) == ["macos"]
    assert doc._tool_os_list({"version": "1", "os": ["macos", "Linux"]}) == [
        "macos",
        "linux",
    ]
    assert doc._tool_os_list({"version": "1"}) is None
    assert doc._tool_os_list("1.0") is None
