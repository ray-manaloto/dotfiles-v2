"""Tests for schema-first `deps:apt-pin`, `container-apt-pins` guard, and Renovate deb patterns."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest

from deps_apt_pin import resolver, rewriter
from deps_apt_pin.cli import main as cli_main
from deps_apt_pin.cli import run_apt_pin
from deps_audit.auditor import audit_dependencies
from dotfiles_py.generated.deps_apt_pin_schema import (
    AptPinAction,
    AptPinErrorCode,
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

    # deb822 rendering keeps HTTPS URLs intact (acu-trial handles HTTP only while HTTPS goes DIRECT).
    src_cfg = {
        "uris": "https://apt.llvm.org/resolute/",
        "suites": "llvm-toolchain-resolute-23",
        "components": "main",
    }
    rendered = resolver.render_deb822_source("llvm", src_cfg, armored)
    assert "URIs: https://apt.llvm.org/resolute/" in rendered
    assert "http://HTTPS///" not in rendered
    assert "Signed-By:\n -----BEGIN PGP PUBLIC KEY BLOCK-----" in rendered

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

    # Proxy fallback to direct when proxied run fails, container security flags, and CA staging.
    ca_file = tmp_path / "host-ca.pem"
    ca_file.write_text("dummy-ca", encoding="utf-8")
    seen_cmds: list[list[str]] = []

    def fake_run(cmd, **_kw):
        seen_cmds.append(list(cmd))
        assert "-e" in cmd and "container=docker" in cmd
        assert "--rm" in cmd
        assert "--privileged" not in cmd
        assert sum(1 for tok in cmd if tok == "-v") == 1
        assert (
            "Acquire::https::CaInfo=/tmp/extra-sources/ca-certificates.crt" in cmd[-1]
        )
        if len(seen_cmds) == 1:
            assert "Acquire::http::Proxy=http://10.0.0.2:3142" in cmd[-1]
            assert "Acquire::https::Proxy=DIRECT" in cmd[-1]
            return subprocess.CompletedProcess(cmd, 100, stdout="", stderr="proxy down")
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="curl:\n  Installed: (none)\n  Candidate: 8.20.0-2ubuntu11.1\n",
            stderr="",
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
        while i < n:
            ch = renovate_text[i]
            if ch == "]":
                pos = i + 1
                break
            if ch in {"'", '"'}:
                quote = ch
                i += 1
                buf: list[str] = []
                while i < n:
                    cur = renovate_text[i]
                    if cur == "\\":
                        i += 1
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
                        break
                    buf.append(cur)
                    i += 1
                patterns.append("".join(buf))
                continue
            i += 1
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
    assert 'minimumReleaseAge: "1 hour"' in renovate_text
    assert 'minimumReleaseAgeBehaviour: "timestamp-optional"' in renovate_text
    assert 'matchDepTypes: ["apt-arm64"]' in renovate_text
    assert "binaryArch=arm64" in renovate_text
    assert "ports.ubuntu.com/ubuntu-ports" in renovate_text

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
    bad_resp = run_apt_pin(tmp_path, packages=["nonexistent"])
    assert bad_resp.rc == 2
    assert bad_resp.errors[0].code == AptPinErrorCode.ERR_INVALID_INPUT

    # Filtered --file + --package --check -> exit 1 (drift on zsh), --write-log writes JSONL.
    state_dir = tmp_path / "state"
    rc_chk = cli_main(
        [
            "--repo",
            str(tmp_path),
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
