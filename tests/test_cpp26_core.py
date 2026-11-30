"""Unit tests for C++26 Phase 1A declarative config, Dockerfile, runtime flags, and cpp:cert."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
from tasks_py_loader import load_module

from deps_audit import auditor

REPO_ROOT = Path(__file__).resolve().parents[1]
ENV_SCRIPT = (
    REPO_ROOT
    / "unix"
    / "home"
    / ".config"
    / "mise"
    / "assets"
    / "container"
    / "dotfiles-v2-env.sh"
)
CPP_CERT = REPO_ROOT / "tasks" / "cpp" / "cert"
CONTAINER_UP = REPO_ROOT / "tasks" / "container" / "up"


def _load_doctor_checks() -> Any:
    return load_module("doctor_checks")


def _seed_cpp26_tree(tmp_path: Path) -> Path:
    """Copy minimal files required by check_cpp26_core into a scratch tree."""
    for rel in (
        "unix/home/.config/mise/config.container-cpp.toml",
        "unix/home/.config/mise/config.ubuntu-cache.toml",
        "docker/ubuntu/Dockerfile",
        "tasks/container/up",
    ):
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, dst)
    return tmp_path


def test_check_cpp26_core_passes_on_repo() -> None:
    doc = _load_doctor_checks()
    assert doc.check_cpp26_core(REPO_ROOT) == []


@pytest.mark.parametrize(
    ("rel_path", "old", "new", "expected_fragment"),
    [
        (
            "unix/home/.config/mise/config.container-cpp.toml",
            '"apt:g++-16" = "latest"',
            '"apt:g++" = "latest"',
            "must not install 'apt:g++'",
        ),
        (
            "unix/home/.config/mise/config.container-cpp.toml",
            '"apt:clang-23" = "',
            '"apt:clang-23" = "latest" # was "',
            "'apt:clang-23' must use plain exact string version pin",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "sed -i 's|http://HTTPS///|https://|g' /etc/apt/sources.list.d/mise-llvm.sources",
            "true",
            "Dockerfile missing",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "find /tmp/phase1b/locks -type f -exec chmod 0644",
            "true",
            "Dockerfile missing",
        ),
        (
            "tasks/container/up",
            "--cap-add PERFMON",
            "--privileged",
            "must never use --privileged",
        ),
        (
            "unix/home/.config/mise/config.ubuntu-cache.toml",
            'Acquire::https::Proxy "DIRECT";',
            'Acquire::By-Hash "no";',
            "must not set",
        ),
    ],
)
def test_check_cpp26_core_fails_closed_on_regressions(
    tmp_path: Path,
    rel_path: str,
    old: str,
    new: str,
    expected_fragment: str,
) -> None:
    doc = _load_doctor_checks()
    root = _seed_cpp26_tree(tmp_path)
    target = root / rel_path
    txt = target.read_text(encoding="utf-8")
    assert old in txt
    target.write_text(txt.replace(old, new), encoding="utf-8")
    errs = doc.check_cpp26_core(root)
    assert any(expected_fragment in err for err in errs), errs


def test_dotfiles_env_deduplicates_llvm23_and_preserves_order(tmp_path: Path) -> None:
    env_copy = tmp_path / "env.sh"
    env_copy.write_text(
        ENV_SCRIPT.read_text(encoding="utf-8").replace(
            "/usr/lib/llvm-23/bin", str(tmp_path / "llvm23-bin")
        ),
        encoding="utf-8",
    )
    llvm_bin = tmp_path / "llvm23-bin"
    llvm_bin.mkdir()
    seed_path = f"/usr/local/bin:{llvm_bin}:/usr/bin:/bin"
    out = subprocess.check_output(
        [
            "env",
            "-i",
            f"HOME={tmp_path}",
            f"PATH={seed_path}",
            "sh",
            "-c",
            f'. "{env_copy}" && printf "%s" "$PATH"',
        ],
        text=True,
    )
    parts = out.split(":")
    assert len(parts) == len(set(parts)), f"duplicate PATH entries: {parts}"
    assert parts[:5] == [
        "/opt/mise/shims",
        "/home/dev/.opencode/bin",
        "/home/dev/.local/bin",
        "/usr/local/bin",
        str(llvm_bin),
    ]


def test_container_up_flags_and_recreate_without_privileged() -> None:
    up_txt = CONTAINER_UP.read_text(encoding="utf-8")
    assert "--privileged" not in up_txt
    for needle in (
        "--security-opt seccomp=unconfined",
        "--cap-add SYS_PTRACE",
        "--cap-add PERFMON",
        '-v "${name}-build:/build"',
        "have_build_volume",
        "have_sec_opts",
        "have_caps",
    ):
        assert needle in up_txt, f"missing {needle!r} in tasks/container/up"


@pytest.mark.parametrize(
    ("env_overrides", "expected_msg"),
    [
        ({"usage_target": "bogus"}, "invalid --target"),
        (
            {"usage_target": "mac", "usage_build": "true", "usage_container": "c1"},
            "--build cannot be combined",
        ),
        (
            {"usage_target": "mac", "usage_image": "img:1", "usage_container": "c1"},
            "--container and --image",
        ),
        (
            {"usage_target": "all", "usage_container": "c1"},
            "--container cannot be combined with --target all",
        ),
    ],
)
def test_cpp_cert_cli_validation(
    env_overrides: dict[str, str], expected_msg: str
) -> None:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": os.environ.get("HOME", "/tmp"),
        **env_overrides,
    }
    proc = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert expected_msg in proc.stderr


def test_glob_discovery_picks_up_extra_configs_and_locks(tmp_path: Path) -> None:
    doc = _load_doctor_checks()
    mise_dir = tmp_path / "unix" / "home" / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (tmp_path / "state").mkdir()

    (mise_dir / "config.custom.toml").write_text(
        '[tools]\ncustomtool = "1.0.0"\n', encoding="utf-8"
    )
    (mise_dir / "mise.lock").write_text(
        '[[tools.basetool]]\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (mise_dir / "mise.custom.lock").write_text(
        '[[tools.customtool]]\nversion = "2.0.0"\n', encoding="utf-8"
    )

    _wrappers, used = doc._collect_host_tools_and_wrappers(mise_dir, tmp_path / "state")
    assert "customtool" in used

    locked = auditor._load_locked_versions(mise_dir)
    assert locked == {"basetool": {"1.0.0"}, "customtool": {"2.0.0"}}


def test_check_cpp26_core_detects_final_stage_digest_mismatch(tmp_path: Path) -> None:
    doc = _load_doctor_checks()
    root = _seed_cpp26_tree(tmp_path)
    df = root / "docker" / "ubuntu" / "Dockerfile"
    txt = df.read_text(encoding="utf-8")
    stale_digest = "sha256:" + "0" * 64
    prefix, sep, suffix = txt.rpartition("\nFROM ubuntu:26.10@")
    assert sep
    df.write_text(
        f"{prefix}{sep}{stale_digest}{suffix[len('sha256:' + '0' * 64) :]}",
        encoding="utf-8",
    )
    errs = doc.check_cpp26_core(root)
    assert any("mismatches final FROM digest" in err for err in errs), errs


def test_cpp_cert_cleans_up_container_and_volume_on_set_e_failure(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "docker.log"
    docker_stub = fake_bin / "docker"
    docker_stub.write_text(
        "\n".join(
            [
                "#!/bin/sh",
                f'printf "%s\\n" "$*" >> "{log}"',
                'case "$1" in',
                '  info) if [ "$3" = "{{.NCPU}}" ]; then echo 4; else echo aarch64; fi ;;',
                "  image|container) exit 0 ;;",
                "  volume) exit 0 ;;",
                "  run) exit 0 ;;",
                "  exec) exit 42 ;;",
                "  *) exit 0 ;;",
                "esac",
                "",
            ]
        ),
        encoding="utf-8",
    )
    docker_stub.chmod(0o755)
    env = {
        "PATH": f"{fake_bin}:{os.environ.get('PATH', os.defpath)}",
        "HOME": os.environ.get("HOME", "/tmp"),
        "usage_target": "local",
        "usage_image": "fake:1",
    }
    proc = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 42
    lines = log.read_text(encoding="utf-8").splitlines()
    assert any(
        line.startswith("rm -f dotfiles-v2-cpp-cert-local-") for line in lines
    ), lines
    assert any(
        line.startswith("volume rm -f dotfiles-v2-cpp-cert-build-local-")
        for line in lines
    ), lines


def test_renovate_deb_manager_covers_all_container_cpp_llvm_pins() -> None:
    renovate_txt = (REPO_ROOT / ".github" / "renovate.json5").read_text(
        encoding="utf-8"
    )
    cpp_toml = (
        REPO_ROOT / "unix" / "home" / ".config" / "mise" / "config.container-cpp.toml"
    ).read_text(encoding="utf-8")
    assert "suite=llvm-toolchain-resolute-23" in renovate_txt
    assert 'groupName: "llvm-23"' in renovate_txt
    assert 'matchRegistryUrls: ["https://apt.llvm.org/**"]' in renovate_txt
    assert "groupSingleUpdates: true" in renovate_txt
    assert "separateMajorMinor: false" in renovate_txt

    assert r'(?:^|\\n)[ \\t]*"apt:(?<depName>[^"]+)"' in renovate_txt

    # Verify the custom deb manager regex extracts every apt package in config.container-cpp.toml.
    pkgs = tomllib.loads(cpp_toml)["bootstrap"]["packages"]
    deb_re = re.compile(
        r'(?:^|\n)[ \t]*"apt:(?P<depName>[^"]+)"[ \t]*=[ \t]*"(?P<currentValue>[^"]+)"'
    )
    extracted = {
        m.group("depName"): m.group("currentValue") for m in deb_re.finditer(cpp_toml)
    }
    assert extracted == {k.removeprefix("apt:"): v for k, v in pkgs.items()}

    llvm_pkg_re = re.compile(
        r"^(clang|clangd|clang-format|clang-tidy|libclang|libc\+\+|libc\+\+abi|libfuzzer|libunwind|lld|lldb|llvm|libllvm|libomp|mlir|flang|bolt|polly|python3-lldb)(-|$)"
    )
    for pat_part in (
        "libfuzzer",
        "python3-lldb",
        r"llvm-toolchain-resolute-23",
    ):
        assert pat_part in renovate_txt

    pinned_llvm = [name for name, ver in extracted.items() if ver != "latest"]
    assert pinned_llvm
    assert all(llvm_pkg_re.match(name) for name in pinned_llvm), pinned_llvm
