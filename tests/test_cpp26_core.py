"""Unit tests for C++26 Phase 1A declarative config, Dockerfile, runtime flags, and cpp:cert."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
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
        "unix/home/.config/mise/config.container.toml",
        "unix/home/.config/mise/config.ubuntu-cache.toml",
        "unix/home/.config/mise/assets/container/apt-snapshot-preflight.sh",
        "unix/home/.config/mise/assets/container/apt-snapshot-guard.sh",
        "docker/ubuntu/Dockerfile",
        "tasks/lib/guest-run-flags.sh",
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
            '"apt:g++-16" = "',
            '"apt:g++" = "',
            "must not install 'apt:g++'",
        ),
        (
            "unix/home/.config/mise/config.container-cpp.toml",
            '"apt:make" = "',
            '"apt:clang-23" = "1:23.1.7-1"\n"apt:make" = "',
            "must not install apt LLVM package 'apt:clang-23'",
        ),
        (
            "unix/home/.config/mise/config.container-cpp.toml",
            '"apt:make" = "',
            '"apt:make:amd64" = { os = "linux/x64" }\n"apt:make" = "',
            "'apt:make:amd64' must use plain exact string version pin (got None)",
        ),
        (
            "unix/home/.config/mise/config.container-cpp.toml",
            '"apt:make" = "',
            '"apt:libc++-dev" = "1:23.1.7-1"\n"apt:make" = "',
            "must not install apt LLVM package 'apt:libc++-dev'",
        ),
        (
            "unix/home/.config/mise/config.container-cpp.toml",
            '"apt:make" = "',
            '"apt:python3-lldb" = "1:23.1.7-1"\n"apt:make" = "',
            "must not install apt LLVM package 'apt:python3-lldb'",
        ),
        (
            "unix/home/.config/mise/config.container-cpp.toml",
            "[bootstrap.packages]\n",
            '[bootstrap.apt.sources.llvm]\nuris = "https://apt.llvm.org/resolute/"\n\n[bootstrap.packages]\n',
            "must not add an apt.llvm.org source",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "AS llvm-tarball",
            "AS llvm-other",
            "Dockerfile missing 'AS llvm-tarball'",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "RUN ldconfig",
            "RUN true",
            "Dockerfile missing 'RUN ldconfig'",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "unresolved shared libraries in the LLVM tarball:",
            "resolved-ok",
            "Dockerfile missing 'unresolved shared libraries in the LLVM tarball:'",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "sha256sum -c -",
            "true",
            "Dockerfile missing 'sha256sum -c -'",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "ARG LLVM_SHA256_ARM64=c857d14fc85529a275f37299592886b6e15054200c33694527a07f34fc216260",
            "ARG LLVM_SHA256_ARM64=deadbeef",
            "LLVM_SHA256_ARM64 must be a 64-hex sha256",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "find /tmp/phase1b/locks -type f -exec chmod 0644",
            "true",
            "Dockerfile missing",
        ),
        (
            "tasks/lib/guest-run-flags.sh",
            "\t\t--privileged\n",
            "",
            "guest-run-flags.sh missing '--privileged'",
        ),
        (
            "tasks/lib/guest-run-flags.sh",
            "--cgroupns host\n",
            "--cgroupns host\n\t\t--uts host\n",
            "no --uts=host",
        ),
        (
            "tasks/container/up",
            'source "${root}/tasks/lib/guest-run-flags.sh"',
            "",
            "must source tasks/lib/guest-run-flags.sh",
        ),
        (
            "tasks/container/up",
            '\t\t\t--name "${launch_name}" \\\n',
            '\t\t\t--cap-add SYS_PTRACE \\\n\t\t\t--name "${launch_name}" \\\n',
            "still uses retired '--cap-add'",
        ),
        (
            "unix/home/.config/mise/config.container.toml",
            'Acquire::https::CaInfo "/etc/ssl/certs/ca-certificates.crt";',
            "",
            "must keep Acquire::https::CaInfo",
        ),
        (
            "unix/home/.config/mise/config.container-cpp.toml",
            'Acquire::https::CaInfo "/etc/ssl/certs/ca-certificates.crt";',
            "",
            "must keep Acquire::https::CaInfo",
        ),
        (
            "unix/home/.config/mise/config.ubuntu-cache.toml",
            'Acquire::https::Proxy "DIRECT";',
            'Acquire::By-Hash "no";',
            "must not set",
        ),
        (
            "unix/home/.config/mise/config.container.toml",
            'APT::Update::Error-Mode "any";\n',
            "",
            "10-retries must keep 'APT::Update::Error-Mode \"any\";'",
        ),
        (
            "unix/home/.config/mise/config.container-cpp.toml",
            'Acquire::Retries::Delay::Maximum "60";\n',
            "",
            "10-retries must keep 'Acquire::Retries::Delay::Maximum \"60\";'",
        ),
        (
            "unix/home/.config/mise/config.container-cpp.toml",
            'Acquire::Retries "8";',
            'Acquire::Retries "5";',
            "10-retries must keep 'Acquire::Retries \"8\";'",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "apt-get update -o Acquire::Retries=8 -o Acquire::Retries::Delay::Maximum=60 -o APT::Update::Error-Mode=any \\\n        -o Acquire::https::CaInfo",
            "apt-get update -o Acquire::Retries=8 -o Acquire::Retries::Delay::Maximum=60 \\\n        -o Acquire::https::CaInfo",
            "apt-get line missing '-o APT::Update::Error-Mode=any'",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "--no-install-recommends -o Acquire::Retries=8 -o Acquire::Retries::Delay::Maximum=60 \\\n        cmake",
            "--no-install-recommends -o Acquire::Retries=5 \\\n        cmake",
            "apt-get line missing '-o Acquire::Retries=8'",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "else bash /tmp/phase1/assets/container/apt-snapshot-preflight.sh /tmp/phase1/assets/container/apt-snapshot.conf; fi",
            "fi",
            "Dockerfile missing 'else bash /tmp/phase1/assets/container/apt-snapshot-preflight.sh",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "COPY unix/home/.config/mise/assets/container/apt-snapshot-preflight.sh /tmp/phase1-cpp/",
            "COPY unix/home/.config/mise/assets/container/other.sh /tmp/phase1-cpp/",
            "Dockerfile missing 'COPY unix/home/.config/mise/assets/container/apt-snapshot-preflight.sh",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "--no-install-recommends -o Acquire::Retries=8 -o Acquire::Retries::Delay::Maximum=60 \\\n        -o Acquire::https::CaInfo=/etc/ssl/certs/ca-certificates.crt ca-certificates",
            "--no-install-recommends -o Acquire::Retries=80 -o Acquire::Retries::Delay::Maximum=60 \\\n        -o Acquire::https::CaInfo=/etc/ssl/certs/ca-certificates.crt ca-certificates",
            "apt-get line missing '-o Acquire::Retries=8'",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "apt-get update -o Acquire::Retries=8 -o Acquire::Retries::Delay::Maximum=60 -o APT::Update::Error-Mode=any \\\n        -o Acquire::https::CaInfo",
            "apt-get \\\n        update \\\n        -o Acquire::https::CaInfo",
            "apt-get line missing '-o APT::Update::Error-Mode=any'",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "apt-get update -o Acquire::Retries=8 -o Acquire::Retries::Delay::Maximum=60 -o APT::Update::Error-Mode=any \\\n        -o Acquire::https::CaInfo",
            "apt-get -o Acquire::Retries=5 update \\\n        -o Acquire::https::CaInfo",
            "apt-get line missing '-o APT::Update::Error-Mode=any'",
        ),
        (
            "unix/home/.config/mise/assets/container/apt-snapshot-preflight.sh",
            "unavailable (${reason}); retry later",
            "failed",
            "apt-snapshot-preflight.sh missing",
        ),
        (
            "docker/ubuntu/Dockerfile",
            'APT_SNAPSHOT_DEADLINE="${DOTFILES_APT_DEADLINE}" bash /tmp/phase1/assets/container/apt-snapshot-guard.sh \\\n       /tmp/phase1/assets/container/apt-snapshot.conf mise',
            "mise",
            "1 of 2 Dockerfile package bootstraps not wrapped in apt-snapshot-guard.sh",
        ),
        (
            "docker/ubuntu/Dockerfile",
            "COPY unix/home/.config/mise/assets/container/apt-snapshot-guard.sh /tmp/phase1-cpp/",
            "COPY unix/home/.config/mise/assets/container/apt-snapshot-gaurd.sh /tmp/phase1-cpp/",
            "Dockerfile missing 'COPY unix/home/.config/mise/assets/container/apt-snapshot-guard.sh",
        ),
        (
            "docker/ubuntu/Dockerfile",
            'APT_SNAPSHOT_DEADLINE="${DOTFILES_APT_DEADLINE}" bash /tmp/phase1-cpp/',
            "bash /tmp/phase1-cpp/",
            "1 of 2 Dockerfile package bootstraps not wrapped in apt-snapshot-guard.sh",
        ),
        (
            "unix/home/.config/mise/assets/container/apt-snapshot-guard.sh",
            "timeout -k 30",
            "",
            "apt-snapshot-guard.sh missing 'timeout -k'",
        ),
        (
            "unix/home/.config/mise/assets/container/apt-snapshot-preflight.sh",
            '"${apt_helper}" cat-file',
            '"${apt_helper}" show-file',
            "apt-snapshot-preflight.sh missing '\"${apt_helper}\" cat-file'",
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


def test_check_cpp26_core_accepts_arch_table_pin_and_rejects_bad_table(
    tmp_path: Path,
) -> None:
    doc = _load_doctor_checks()
    root = _seed_cpp26_tree(tmp_path)
    target = root / "unix/home/.config/mise/config.container-cpp.toml"
    txt = target.read_text(encoding="utf-8")
    good = '"apt:make" = "4.4.1-3"\n"apt:make:amd64" = { version = "4.4.1-3", os = "linux/x64" }'
    assert '"apt:make" = "4.4.1-3"' in txt
    target.write_text(txt.replace('"apt:make" = "4.4.1-3"', good), encoding="utf-8")
    assert not [e for e in doc.check_cpp26_core(root) if "apt:make" in e]
    for bad in ('{ version = "1.0-", os = "linux/x64" }', "{}"):
        target.write_text(
            txt.replace(
                '"apt:make" = "4.4.1-3"',
                '"apt:make" = "4.4.1-3"\n"apt:make:amd64" = ' + bad,
            ),
            encoding="utf-8",
        )
        errs = doc.check_cpp26_core(root)
        assert any("'apt:make:amd64' must use plain exact" in e for e in errs), errs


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
    assert parts[:6] == [
        # The agent-secrets gh wrapper (rotating guest GitHub token) precedes the shims.
        "/home/dev/.config/agent-secrets/bin",
        "/opt/mise/shims",
        "/home/dev/.opencode/bin",
        "/home/dev/.local/bin",
        "/usr/local/bin",
        str(llvm_bin),
    ]


def test_container_up_launches_guests_only_through_the_shared_flags() -> None:
    up_txt = CONTAINER_UP.read_text(encoding="utf-8")
    # Preflight, pc launch and mac launch use the library; the two git-only
    # workspace helpers keep Docker's default isolation.
    assert up_txt.count('"${guest_flags[@]}"') == 3
    workspace = (REPO_ROOT / "tasks/lib/project-workspace.sh").read_text(
        encoding="utf-8"
    )
    assert workspace.count("--ipc private") == 2
    assert "persistent-mounts.jq" in workspace
    for retired in ("--cap-add", "seccomp_profile", "seccomp.json", "--privileged"):
        assert retired not in up_txt + workspace, retired
    for needle in (
        'source "${root}/tasks/lib/guest-run-flags.sh"',
        "guest_run_flags pc",
        "guest_run_flags mac",
        '-v "${name}-build:/build"',
        'source "${root}/tasks/lib/project-workspace.sh"',
        'include "host-equivalent"',
    ):
        assert needle in up_txt, f"missing {needle!r} in tasks/container/up"


@pytest.mark.parametrize(
    ("existing", "flags", "cuda"),
    [
        ("", {}, False),
        ("true", {}, True),
        ("false", {}, False),
        ("empty", {}, False),
        ("", {"usage_cuda": "true"}, True),
        ("true", {"usage_no_cuda": "true"}, False),
    ],
)
def test_pc_build_preserves_cuda_selection(
    tmp_path: Path, existing: str, flags: dict[str, str], cuda: bool
) -> None:
    # Stop at the build boundary, before any container or image is changed.
    docker = tmp_path / "docker"
    docker.write_text(
        """#!/bin/sh
printf '%s\\n' "$*" >>"$DOCKER_LOG"
case "$1 $2" in
  'container ls') if [ -n "$SELECTED_CONTAINER" ]; then printf 'abc123\\n'; fi ;;
  'container inspect')
    case "$*" in
      *'{{.Id}}'*) printf 'abc123\\n' ;;
      *io.dotfiles-v2.cuda*) [ "$SELECTED_CONTAINER" = empty ] || printf '%s\\n' "$SELECTED_CONTAINER" ;;
      *State.Running*) printf 'true\\n' ;;
      *'{{json .Mounts}}'*) printf '%s\\n' "$FIXTURE_MOUNTS" ;;
    esac ;;
  'buildx build') exit 1 ;;
  *) exit 2 ;;
esac
"""
    )
    ssh = tmp_path / "ssh"
    ssh.write_text('#!/bin/sh\nprintf "/tmp/dev\\n"\n')
    docker.chmod(0o755)
    ssh.chmod(0o755)
    log = tmp_path / "docker.log"
    mounts = json.loads((REPO_ROOT / "tests/fixtures/desktop-mounts.json").read_text())
    for mount in mounts:
        if mount["Destination"] == "/workspace":
            mount["Source"] = "/tmp/dev/dev/containers/dotfiles-v2"
        elif mount["Destination"] == "/run/agent-secrets":
            mount["Source"] = "/tmp/dev"
    result = subprocess.run(
        ["/bin/bash", str(CONTAINER_UP)],
        cwd=REPO_ROOT,
        env={
            "PATH": f"{tmp_path}:{os.defpath}",
            "HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path),
            "DOCKER_LOG": str(log),
            "FIXTURE_MOUNTS": json.dumps(mounts),
            "SELECTED_CONTAINER": existing,
            "usage_allow_drift": "true",
            **flags,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, result.stderr
    commands = log.read_text().splitlines()
    assert commands[-1].startswith("buildx build ")
    assert ("--target pc-cuda" in commands[-1]) is cuda
    assert "--filter name=^/dotfiles-v2$" in commands[0]
    assert not any(c.startswith(("rm ", "container rm", "run ")) for c in commands)


def _host_equivalent_hostconfig(*, pc: bool, cuda: bool) -> dict[str, Any]:
    """HostConfig as docker inspect records it for a D46 guest (probed on pc and mac)."""
    mounts = [
        {"Type": "bind", "Source": src, "Target": src, **extra}
        for src, extra in (
            ("/sys/kernel/tracing", {}),
            ("/sys/kernel/debug", {}),
            ("/sys/fs/bpf", {}),
            ("/sys/kernel/btf", {"ReadOnly": True}),
        )
    ]
    return {
        "Privileged": True,
        "Init": True,
        "SecurityOpt": ["seccomp=unconfined", "apparmor=unconfined", "label=disable"],
        "CapAdd": None,
        "CapDrop": None,
        "PidMode": "host",
        "IpcMode": "host",
        "NetworkMode": "host",
        "CgroupnsMode": "host",
        "UsernsMode": "",
        "Mounts": [
            *(mounts if pc else []),
            {"Type": "volume", "Source": "dotfiles-v2-build", "Target": "/build"},
        ],
        "Devices": [],
        "DeviceCgroupRules": None,
        "DeviceRequests": [
            {
                "Driver": "",
                "Count": 0,
                "DeviceIDs": ["0"],
                "Capabilities": [["compute", "utility", "gpu"]],
                "Options": {},
            }
        ]
        if cuda
        else None,
        "Ulimits": [
            {"Name": name, "Soft": limit, "Hard": limit}
            for name, limit in (
                ("core", -1),
                ("memlock", -1),
                ("nofile", 1048576),
                ("rtprio", 99),
            )
        ],
    }


def _host_equivalent_matches(record: dict[str, Any], *, pc: bool, cuda: bool) -> bool:
    proc = subprocess.run(
        [
            "jq",
            "-L",
            str(REPO_ROOT / "docker/ubuntu"),
            "-e",
            "--argjson",
            "cuda",
            json.dumps(cuda),
            "--argjson",
            "is_pc",
            json.dumps(pc),
            'include "host-equivalent"; matches_development_hostconfig($cuda; $is_pc)',
        ],
        input=json.dumps(record),
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode in (0, 1), proc.stderr
    return proc.returncode == 0


@pytest.mark.parametrize("pc", [True, False])
def test_host_equivalent_runtime_accepts_the_recorded_guest(pc: bool) -> None:
    assert _host_equivalent_matches(
        _host_equivalent_hostconfig(pc=pc, cuda=pc), pc=pc, cuda=pc
    )
    # Docker records label=disable itself; the predicate also holds without it.
    record = _host_equivalent_hostconfig(pc=pc, cuda=False)
    record["SecurityOpt"] = ["apparmor=unconfined", "seccomp=unconfined"]
    assert _host_equivalent_matches(record, pc=pc, cuda=False)


@pytest.mark.parametrize(
    "override",
    [
        {"Privileged": False},
        {"Init": False},
        {"SecurityOpt": ["seccomp=unconfined", "label=disable"]},
        {"SecurityOpt": ["apparmor=unconfined", "label=disable"]},
        {"SecurityOpt": ["seccomp=/tmp/profile.json", "apparmor=unconfined"]},
        {
            "SecurityOpt": [
                "seccomp=unconfined",
                "apparmor=unconfined",
                "no-new-privileges",
            ]
        },
        {"CapAdd": ["CAP_SYS_PTRACE"]},
        {"CapDrop": ["MKNOD"]},
        {"PidMode": ""},
        {"IpcMode": "private"},
        {"NetworkMode": "bridge"},
        {"CgroupnsMode": "private"},
        {"UsernsMode": "host"},
        {"Ulimits": []},
        {"Devices": [{"PathOnHost": "/dev/kvm"}]},
        {"DeviceRequests": None},
        {"Mounts": []},
    ],
)
def test_host_equivalent_runtime_rejects_each_drift(override: dict[str, Any]) -> None:
    record = _host_equivalent_hostconfig(pc=True, cuda=True) | override
    assert not _host_equivalent_matches(record, pc=True, cuda=True)


def test_host_equivalent_runtime_requires_exact_kernel_fs_binds() -> None:
    pc = _host_equivalent_hostconfig(pc=True, cuda=False)
    # pc binds are wrong on mac, and mac's set is incomplete on pc.
    assert not _host_equivalent_matches(pc, pc=False, cuda=False)
    assert not _host_equivalent_matches(
        _host_equivalent_hostconfig(pc=False, cuda=False), pc=True, cuda=False
    )
    writable_btf = json.loads(json.dumps(pc))
    del writable_btf["Mounts"][3]["ReadOnly"]
    assert not _host_equivalent_matches(writable_btf, pc=True, cuda=False)
    extra = json.loads(json.dumps(pc))
    extra["Mounts"].append(
        {"Type": "bind", "Source": "/sys/fs/cgroup", "Target": "/sys/fs/cgroup"}
    )
    assert not _host_equivalent_matches(extra, pc=True, cuda=False)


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
        (
            {"usage_target": "mac"},
            "specify one of --build, --image <ref>, or --container <name>",
        ),
        (
            {"usage_target": "mac", "usage_image": "img:1", "usage_keep_image": "true"},
            "--keep-image requires --build",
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

    locked = auditor._load_locked_entries(mise_dir)
    assert locked == {
        "mise.lock": {"basetool": [{"version": "1.0.0"}]},
        "mise.custom.lock": {"customtool": [{"version": "2.0.0"}]},
    }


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


def test_renovate_deb_manager_covers_all_container_cpp_pins() -> None:
    renovate_txt = (REPO_ROOT / ".github" / "renovate.json5").read_text(
        encoding="utf-8"
    )
    cpp_toml = (
        REPO_ROOT / "unix" / "home" / ".config" / "mise" / "config.container-cpp.toml"
    ).read_text(encoding="utf-8")
    # LLVM 23 now comes from the checksum-pinned release tarball: no apt.llvm.org manager remains.
    assert "apt.llvm.org" not in renovate_txt
    assert "llvm-23" not in renovate_txt

    assert r'(?:^|\\n)[ \\t]*"apt:(?<depName>[^"]+)"' in renovate_txt
    assert (
        r'(?:^|\\n)[ \\t]*"apt:(?<depName>[^":]+):(?<arch>amd64|arm64)"' in renovate_txt
    )

    # Verify the custom deb manager regexes extract every apt package in config.container-cpp.toml.
    pkgs = tomllib.loads(cpp_toml)["bootstrap"]["packages"]
    deb_plain_re = re.compile(
        r'(?:^|\n)[ \t]*"apt:(?P<depName>[^"]+)"[ \t]*=[ \t]*"(?P<currentValue>[^"]+)"'
    )
    deb_arch_re = re.compile(
        r'(?:^|\n)[ \t]*"apt:(?P<depName>[^":]+):(?P<arch>amd64|arm64)"[ \t]*=[ \t]*\{[^\n}]*\bversion[ \t]*=[ \t]*"(?P<currentValue>[^"]+)"[^\n}]*\}'
    )
    extracted: dict[str, str] = {}
    for m in deb_plain_re.finditer(cpp_toml):
        extracted[f"apt:{m.group('depName')}"] = m.group("currentValue")
    for m in deb_arch_re.finditer(cpp_toml):
        extracted[f"apt:{m.group('depName')}:{m.group('arch')}"] = m.group(
            "currentValue"
        )
    expected = {
        k: (v["version"] if isinstance(v, dict) else v) for k, v in pkgs.items()
    }
    assert extracted == expected
    assert all(ver != "latest" for ver in extracted.values()), extracted

    assert not [k for k in extracted if "-23" in k], extracted


@pytest.mark.parametrize(
    ("bad_toml", "expected_fragment"),
    [
        ('bootstrap = "invalid"\n', "missing or invalid [bootstrap] table"),
        (
            "[bootstrap]\napt = []\npackages = []\n",
            "missing [bootstrap.packages]",
        ),
    ],
)
def test_check_cpp26_core_handles_malformed_bootstrap_shape(
    tmp_path: Path,
    bad_toml: str,
    expected_fragment: str,
) -> None:
    doc = _load_doctor_checks()
    root = _seed_cpp26_tree(tmp_path)
    cpp_toml = root / "unix" / "home" / ".config" / "mise" / "config.container-cpp.toml"
    cpp_toml.write_text(bad_toml, encoding="utf-8")
    errs = doc.check_cpp26_core(root)
    assert any(expected_fragment in err for err in errs), errs


@pytest.mark.parametrize(
    "bad_pin",
    [
        "1:23.*",
        ">= 1:23.1.7",
        " 1:23.1.7-1",
        "1:23.1.7-",
    ],
)
def test_check_cpp26_core_rejects_non_exact_pin(
    tmp_path: Path,
    bad_pin: str,
) -> None:
    doc = _load_doctor_checks()
    root = _seed_cpp26_tree(tmp_path)
    cpp_toml = root / "unix" / "home" / ".config" / "mise" / "config.container-cpp.toml"
    txt = cpp_toml.read_text(encoding="utf-8")
    m = re.search(r'"apt:make"\s*=\s*"([^"]+)"', txt)
    assert m is not None
    cpp_toml.write_text(
        txt.replace(f'"apt:make" = "{m.group(1)}"', f'"apt:make" = "{bad_pin}"'),
        encoding="utf-8",
    )
    errs = doc.check_cpp26_core(root)
    assert any(
        "'apt:make' must use plain exact string version pin" in err for err in errs
    ), errs


@pytest.mark.parametrize("flag", ["--probes", "--only", "--json-out"])
def test_ubuntu_probes_missing_flag_value_fails_fast(flag: str) -> None:
    probes_sh = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    proc = subprocess.run(
        ["/bin/bash", str(probes_sh), flag],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 2
    assert "requires a value" in proc.stderr


def test_ubuntu_probes_a3_and_a7_reject_emulated_amd64_and_mismatched_provenance(
    tmp_path: Path,
) -> None:
    probes_sh = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    for name, body in (
        ("dpkg", "#!/bin/sh\necho amd64\n"),
        (
            "uname",
            '#!/bin/sh\nif [ "$1" = "-m" ]; then echo x86_64; else echo 6.14.0; fi\n',
        ),
        ("ldd", "#!/bin/sh\necho 'ldd (Ubuntu GLIBC 2.44) 2.44'\n"),
    ):
        p = fake_bin / name
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)
    sha = "a" * 64
    bad_llvm_src = tmp_path / "llvm-bad.provenance"
    bad_llvm_src.write_text(
        f"version=23.1.7\nasset=LLVM-23.1.7-Linux-ARM64.tar.zst\nsha256={sha}\n",
        encoding="utf-8",
    )  # ARM64 asset on an x86_64 container
    good_llvm_src = tmp_path / "llvm-good.provenance"
    good_llvm_src.write_text(
        f"version=23.1.7\nasset=LLVM-23.1.7-Linux-X64.tar.zst\nsha256={sha}\n",
        encoding="utf-8",
    )
    base_env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CLANGD": "/usr/bin/true",
        "HOST_BINFMT_X86": "no",
    }
    proc_bad = subprocess.run(
        [
            "/bin/bash",
            str(probes_sh),
            "--probes",
            str(probes_dir),
            "--only",
            "A3,A7",
        ],
        cwd=tmp_path,
        env={
            **base_env,
            "HOST_ARCH": "aarch64",
            "LLVM_PROVENANCE_FILE": str(bad_llvm_src),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_bad.returncode == 1
    assert proc_bad.stderr == "", proc_bad.stderr
    assert "A3    FAIL" in proc_bad.stdout, proc_bad.stdout
    assert "A7    FAIL llvm tarball provenance" in proc_bad.stdout, proc_bad.stdout

    proc_good = subprocess.run(
        [
            "/bin/bash",
            str(probes_sh),
            "--probes",
            str(probes_dir),
            "--only",
            "A3,A7",
        ],
        cwd=tmp_path,
        env={
            **base_env,
            "HOST_ARCH": "x86_64",
            "LLVM_PROVENANCE_FILE": str(good_llvm_src),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_good.stderr == "", proc_good.stderr
    assert (
        "A3    PASS amd64 x86_64; Docker host x86_64; no qemu-x86_64 in host binfmt_misc: native\n"
        in proc_good.stdout
    ), proc_good.stdout
    assert "(non-privileged)" not in probes_sh.read_text(encoding="utf-8")
    assert (
        f"A7    PASS LLVM 23.1.7 release tarball LLVM-23.1.7-Linux-X64.tar.zst sha256 {sha}"
        in proc_good.stdout
    ), proc_good.stdout


def test_ubuntu_probes_a8_offload_skips_without_gpu_and_requires_device_run(
    tmp_path: Path,
) -> None:
    probes_sh = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    (probes_dir / "omp_offload.c").write_text("int main(void){return 0;}\n")
    bin_dir = tmp_path / "llvm-bin"
    bin_dir.mkdir()
    cuda = tmp_path / "cuda"
    cuda.mkdir()
    fake_clang = bin_dir / "clang"
    # The "compiled" program is a script that prints FAKE_RUN's value, captured at compile time.
    fake_clang.write_text(
        "#!/bin/sh\n"
        'while [ $# -gt 0 ]; do if [ "$1" = -o ]; then out="$2"; fi; shift; done\n'
        'printf \'#!/bin/sh\\n%s\\n\' "$FAKE_RUN" > "$out"\n'
        'chmod +x "$out"\n',
        encoding="utf-8",
    )
    fake_clang.chmod(0o755)
    arch = bin_dir / "nvptx-arch"

    smi = bin_dir / "nvidia-smi"

    def set_smi(works: bool) -> None:
        body = "echo GPU 0: fake" if works else "exit 1"
        smi.write_text("#!/bin/sh\n" + body + "\n")
        smi.chmod(0o755)

    set_smi(False)
    nv_none = tmp_path / "dev-none"
    nv_none.mkdir()
    nv_present = tmp_path / "dev-nvidia"
    nv_present.mkdir()
    (nv_present / "nvidiactl").write_text("")

    def run(
        *, gpu: bool, run_line: str, cuda_dir: Path, nv_dir: Path = nv_none
    ) -> subprocess.CompletedProcess[str]:
        arch.write_text(
            "#!/bin/sh\n"
            + (
                "echo sm_75"
                if gpu
                else "echo 'nvptx-arch: CUDA error: no CUDA-capable device' >&2; exit 1"
            )
            + "\n"
        )
        arch.chmod(0o755)
        return subprocess.run(
            ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "A8"],
            cwd=tmp_path,
            env={
                "PATH": f"{bin_dir}:/usr/bin:/bin",
                "HOME": str(tmp_path),
                "CUDA_PATH": str(cuda_dir),
                "OMP_CLANG": str(fake_clang),
                "FAKE_RUN": run_line,
                "LD_LIBRARY_PATH": "/poisoned",
                "NVIDIA_DEV_DIR": str(nv_dir),
            },
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    no_toolkit = run(gpu=True, run_line="exit 0", cuda_dir=tmp_path / "absent")
    assert no_toolkit.returncode == 0, no_toolkit.stdout + no_toolkit.stderr
    assert re.search(r"A8\s+N/A\s+no .*absent", no_toolkit.stdout), no_toolkit.stdout
    arch.unlink(missing_ok=True)
    no_arch = subprocess.run(
        ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "A8"],
        cwd=tmp_path,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "CUDA_PATH": str(cuda),
            "OMP_CLANG": str(fake_clang),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert no_arch.returncode == 1, no_arch.stdout + no_arch.stderr
    assert re.search(r"A8\s+FAIL .*nvptx-arch missing", no_arch.stdout), no_arch.stdout
    no_gpu = run(gpu=False, run_line="exit 0", cuda_dir=cuda)
    assert no_gpu.returncode == 0, no_gpu.stdout + no_gpu.stderr
    assert re.search(r"A8\s+N/A\s+no NVIDIA GPU", no_gpu.stdout), no_gpu.stdout
    set_smi(True)
    smi_only = run(gpu=False, run_line="exit 0", cuda_dir=cuda)
    set_smi(False)
    assert smi_only.returncode == 1, smi_only.stdout + smi_only.stderr
    assert re.search(r"A8\s+FAIL NVIDIA device present", smi_only.stdout), (
        smi_only.stdout
    )
    broken_gpu = run(gpu=False, run_line="exit 0", cuda_dir=cuda, nv_dir=nv_present)
    assert broken_gpu.returncode == 1, broken_gpu.stdout + broken_gpu.stderr
    assert re.search(
        r"A8\s+FAIL NVIDIA device present.*no CUDA-capable device", broken_gpu.stdout
    ), broken_gpu.stdout
    ok = run(
        gpu=True,
        run_line="echo devices=1 initial_device=0 ran_on_host=0 value=42 ld=${LD_LIBRARY_PATH:-unset}",
        cuda_dir=cuda,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert re.search(r"A8\s+PASS .*sm_75.*ran_on_host=0.*ld=unset", ok.stdout), (
        ok.stdout
    )
    host = run(
        gpu=True,
        run_line="echo devices=0 initial_device=1 ran_on_host=1 value=42",
        cuda_dir=cuda,
    )
    assert host.returncode == 1, host.stdout + host.stderr
    assert re.search(r"A8\s+FAIL offload run rc=0", host.stdout), host.stdout


def _write_cert_docker_stub(
    tmp_path: Path,
    *,
    cp_exit: int = 0,
    container_arch: str = "aarch64",
    host_arch: str = "aarch64",
    tar_extract_exit: int = 0,
    capture_shipkit_tar: Path | None = None,
    context_name: str = "default",
    context_endpoint: str = "unix:///var/run/docker.sock",
    container_id: str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    argv_jsonl: Path | None = None,
    log_buildx_builder: bool = False,
) -> tuple[Path, Path]:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    log = tmp_path / "docker.log"
    argv_hook = ""
    if argv_jsonl is not None:
        argv_hook = f'"{sys.executable}" -I -B -c \'import json, sys; open(sys.argv[1], "a", encoding="utf-8").write(json.dumps(sys.argv[2:]) + "\\n")\' "{argv_jsonl}" "$@"'
    builder_hook = ""
    if log_buildx_builder:
        builder_hook = (
            f'if [ "${{BUILDX_BUILDER+set}}" = "set" ]; then '
            f'printf "BUILDX_BUILDER=%s\\n" "$BUILDX_BUILDER" >> "{log}"; '
            f'else printf "BUILDX_BUILDER=<unset>\\n" >> "{log}"; fi'
        )
    tar_capture = (
        f'cat > "{capture_shipkit_tar}"' if capture_shipkit_tar else "cat >/dev/null"
    )
    docker_stub = fake_bin / "docker"
    docker_stub.write_text(
        "\n".join(
            [
                "#!/bin/sh",
                f'printf "%s\\n" "$*" >> "{log}"',
                builder_hook,
                argv_hook,
                'if [ "$1" = "--context" ]; then shift 2; fi',
                'case "$1" in',
                f'  info) if [ "$3" = "{{{{.NCPU}}}}" ]; then echo 4; else echo "{host_arch}"; fi ;;',
                "  context)",
                f'    if [ "$2" = "show" ]; then echo "{context_name}";',
                f'    elif [ "$2" = "inspect" ]; then echo "{context_endpoint}"; fi',
                "    exit 0",
                "    ;;",
                "  buildx|image|volume|inspect|run) exit 0 ;;",
                "  container)",
                '    if [ "$2" = "inspect" ]; then',
                '      case "$*" in',
                f'        *"{{{{.Id}}}}"*) echo "{container_id}" ;;',
                '        *"{{{{json .HostConfig}}}}"*) echo "{}" ;;',
                "      esac",
                "    fi",
                "    exit 0 ;;",
                "  exec)",
                '    for arg in "$@"; do :; done',
                '    case "$*" in',
                f'      *"uname -m"*) echo "{container_arch}" ;;',
                '      *"mktemp -d /tmp/cpp-cert.XXXXXX"*) echo "/tmp/cpp-cert.stub12" ;;',
                '      *"mktemp -d /build/.cpp-cert-shipkit.XXXXXX"*) echo "/build/.cpp-cert-shipkit.stub99" ;;',
                '      *"tar -C /build/.cpp-cert-shipkit.stub99/src -xf -"*)',
                f"        {tar_capture}",
                f"        exit {tar_extract_exit}",
                "        ;;",
                "    esac",
                "    cat >/dev/null",
                "    exit 0",
                "    ;;",
                f"  cp) exit {cp_exit} ;;",
                "  *) exit 0 ;;",
                "esac",
                "",
            ]
        ),
        encoding="utf-8",
    )
    docker_stub.chmod(0o755)
    return fake_bin, log


def test_cpp_cert_pins_named_container_to_immutable_id(tmp_path: Path) -> None:
    container_id = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
    fake_bin, log = _write_cert_docker_stub(tmp_path, container_id=container_id)
    proc = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env={
            "PATH": f"{fake_bin}:{os.environ.get('PATH', os.defpath)}",
            "HOME": str(tmp_path),
            "usage_target": "local",
            "usage_container": "mutable-name",
            "usage_only": "V2",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    commands = log.read_text(encoding="utf-8").splitlines()
    resolve = "container inspect --format {{.Id}} mutable-name"
    assert resolve in commands
    assert sum("mutable-name" in command for command in commands) == 1, commands
    assert any(
        command.startswith(f"exec -i {container_id} mktemp -d /tmp/cpp-cert.")
        for command in commands
    ), commands
    assert f"exec {container_id} rm -rf /tmp/cpp-cert.stub12" in commands, commands
    assert not any(command.startswith("rm -f mutable-name") for command in commands)


def test_cpp_cert_unique_build_tag_and_isolated_shipkit_dir(tmp_path: Path) -> None:
    fake_bin, log = _write_cert_docker_stub(tmp_path)
    shipkit_stub = tmp_path / "shipkit-src"
    shipkit_stub.mkdir()
    ssh_stub = fake_bin / "ssh"
    ssh_stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    ssh_stub.chmod(0o755)

    free_gib = tmp_path / "free-gib"
    free_gib.write_text("1000", encoding="utf-8")
    base_env = {
        "PATH": f"{fake_bin}:{os.environ.get('PATH', os.defpath)}",
        "HOME": str(tmp_path),
        "DOTFILES_GATE_TEST_HOOKS": "1",
        "DOTFILES_MAC_BUILD_FREE_GIB_FILE": str(free_gib),
    }

    # 1. --build must use an invocation-unique tag, not shared dotfiles-v2-cpp-cert:<sha12>.
    proc_build = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env={**base_env, "usage_target": "local", "usage_build": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_build.returncode == 0, proc_build.stderr
    build_lines = log.read_text(encoding="utf-8").splitlines()
    buildx_line = next(line for line in build_lines if line.startswith("buildx build "))
    rm_img_line = next(line for line in build_lines if line.startswith("image rm "))
    built_tag = buildx_line.split(" -t ", 1)[1].split(" ", 1)[0]
    assert "-local-" in built_tag, built_tag
    assert rm_img_line == f"image rm {built_tag}"
    assert "image rm -f" not in "\n".join(build_lines)

    # 1b. --build + --keep-image must retain the image and print a --image reuse hint.
    log.unlink()
    proc_keep = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env={
            **base_env,
            "usage_target": "local",
            "usage_build": "true",
            "usage_keep_image": "true",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_keep.returncode == 0, proc_keep.stderr
    keep_lines = log.read_text(encoding="utf-8").splitlines()
    keep_buildx = next(line for line in keep_lines if line.startswith("buildx build "))
    kept_tag = keep_buildx.split(" -t ", 1)[1].split(" ", 1)[0]
    assert f"(reuse with --target local --image {kept_tag})" in proc_keep.stdout
    assert "image rm " not in "\n".join(keep_lines)

    # 2. --container + --shipkit must isolate in /build/.cpp-cert-shipkit.* and never wipe /build/shipkit-src.
    log.unlink()
    proc_sk = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env={
            **base_env,
            "usage_target": "local",
            "usage_container": "existing-ct",
            "usage_shipkit": str(shipkit_stub),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_sk.returncode == 0, proc_sk.stderr
    sk_log = log.read_text(encoding="utf-8")
    assert "rm -rf /build/shipkit-src" not in sk_log
    assert "/build/.cpp-cert-shipkit.stub99/src" in sk_log


def test_cpp_cert_json_out_fails_closed_and_keeps_existing_file_on_cp_error(
    tmp_path: Path,
) -> None:
    fake_bin, _log = _write_cert_docker_stub(tmp_path, cp_exit=1)
    jout = tmp_path / "report.json"
    jout.write_text('{"previous": true}\n', encoding="utf-8")
    proc = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env={
            "PATH": f"{fake_bin}:{os.environ.get('PATH', os.defpath)}",
            "HOME": str(tmp_path),
            "usage_target": "local",
            "usage_container": "existing-ct",
            "usage_json_out": str(jout),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "failed to copy JSON report" in proc.stderr
    assert jout.read_text(encoding="utf-8") == '{"previous": true}\n'


def test_ubuntu_probes_k2_h2_and_json_out_failure_propagation(
    tmp_path: Path,
) -> None:
    probes_sh = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    probes_txt = probes_sh.read_text(encoding="utf-8")
    assert (
        "static_assert(_LIBCPP_HARDENING_MODE == _LIBCPP_HARDENING_MODE_NONE)"
        in probes_txt
    )
    assert '${a} == "0"' in probes_txt
    assert "a -le 125" not in probes_txt

    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    for name in ("zip", "unzip", "pkg-config", "xz", "tar"):
        p = fake_bin / name
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        p.chmod(0o755)
    for name, body in (
        ("dpkg", "#!/bin/sh\necho amd64\n"),
        (
            "uname",
            '#!/bin/sh\nif [ "$1" = "-m" ]; then echo x86_64; else echo 6.14.0; fi\n',
        ),
        ("ldd", "#!/bin/sh\necho 'ldd (Ubuntu GLIBC 2.44) 2.44'\n"),
    ):
        p = fake_bin / name
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)

    vcpkg_bin = fake_bin / "vcpkg"
    vcpkg_bin.write_text(
        "#!/bin/sh\necho 'error: unknown command: version'\nexit 1\n",
        encoding="utf-8",
    )
    vcpkg_bin.chmod(0o755)

    base_env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CLANGD": "/usr/bin/true",
        "HOST_ARCH": "x86_64",
        "HOST_BINFMT_X86": "no",
    }
    proc_k2_bad = subprocess.run(
        [
            "/bin/bash",
            str(probes_sh),
            "--probes",
            str(probes_dir),
            "--only",
            "K2",
        ],
        cwd=tmp_path,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_k2_bad.returncode == 1
    assert "K2    FAIL" in proc_k2_bad.stdout, proc_k2_bad.stdout

    vcpkg_bin.write_text(
        "#!/bin/sh\necho 'vcpkg package management program version 2026-10-29'\nexit 0\n",
        encoding="utf-8",
    )
    proc_k2_good = subprocess.run(
        [
            "/bin/bash",
            str(probes_sh),
            "--probes",
            str(probes_dir),
            "--only",
            "K2",
        ],
        cwd=tmp_path,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_k2_good.returncode == 0, proc_k2_good.stdout + proc_k2_good.stderr
    assert "K2    PASS" in proc_k2_good.stdout, proc_k2_good.stdout

    # Passing A3 must still exit non-zero when --json-out cannot be written.
    proc_json_fail = subprocess.run(
        [
            "/bin/bash",
            str(probes_sh),
            "--probes",
            str(probes_dir),
            "--only",
            "A3",
            "--json-out",
            str(tmp_path / "missing-dir" / "out.json"),
        ],
        cwd=tmp_path,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_json_fail.returncode != 0
    assert "A3    PASS" in proc_json_fail.stdout, proc_json_fail.stdout


def test_cpp_cert_pc_unsets_docker_context(tmp_path: Path) -> None:
    fake_bin, log = _write_cert_docker_stub(tmp_path)
    docker_stub = fake_bin / "docker"
    docker_stub.write_text(
        docker_stub.read_text(encoding="utf-8").replace(
            'printf "%s\\n" "$*" >>',
            'printf "ctx=%s host=%s %s\\n" "${DOCKER_CONTEXT:-}" "${DOCKER_HOST:-}" "$*" >>',
        ),
        encoding="utf-8",
    )
    ssh_stub = fake_bin / "ssh"
    ssh_stub.write_text("#!/bin/sh\necho no\n", encoding="utf-8")
    ssh_stub.chmod(0o755)
    proc = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env={
            "PATH": f"{fake_bin}:{os.environ.get('PATH', os.defpath)}",
            "HOME": str(tmp_path),
            "DOCKER_CONTEXT": "desktop-linux",
            "usage_target": "pc",
            "usage_container": "existing-ct",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines
    assert all(line.startswith("ctx= host=ssh://pc ") for line in lines), lines
    cert_txt = CPP_CERT.read_text(encoding="utf-8")
    assert (
        'run_one_target pc env -u DOCKER_CONTEXT "DOCKER_HOST=ssh://${host}" docker'
        in cert_txt
    )


def test_ubuntu_probes_v4_isolated_temp_dir_and_ubsan_fixture() -> None:
    ubsan_cpp = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "probes" / "ubsan.cpp"
    assert ubsan_cpp.is_file()
    ubsan_src = ubsan_cpp.read_text(encoding="utf-8")
    assert "INT_MAX" in ubsan_src
    assert "new int[" not in ubsan_src

    probes_sh = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    probes_txt = probes_sh.read_text(encoding="utf-8")
    assert 'mktemp -d "${BUILD_DIR}/.v4_cm.XXXXXX"' in probes_txt
    assert "${BUILD_DIR}/v4_cm" not in probes_txt
    assert (
        'san_fires "${cxx}" undefined \'signed integer overflow\' "${tag}" "${flags}" "${PROBE}/ubsan.cpp"'
        in probes_txt
    )


def test_cpp_cert_shipkit_derives_arch_from_container_uname(tmp_path: Path) -> None:
    shipkit_stub = tmp_path / "shipkit-src"
    shipkit_stub.mkdir()
    fake_bin, log = _write_cert_docker_stub(tmp_path, container_arch="x86_64")
    ssh_stub = fake_bin / "ssh"
    ssh_stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    ssh_stub.chmod(0o755)

    env = {
        "PATH": f"{fake_bin}:{os.environ.get('PATH', os.defpath)}",
        "HOME": str(tmp_path),
        "usage_target": "local",
        "usage_container": "existing-ct",
        "usage_shipkit": str(shipkit_stub),
    }

    # docker info returns aarch64, but container uname -m returns x86_64 -> must select x64.
    proc_x64 = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_x64.returncode == 0, proc_x64.stderr
    log_x64 = log.read_text(encoding="utf-8")
    assert "SK_PRESET=linux-x64-gcc16-debug" in log_x64
    assert "SK_CLANG_TRIPLET=x64-linux-clang23" in log_x64

    # Unsupported container uname -m must fail closed before running shipkit.
    _write_cert_docker_stub(tmp_path, container_arch="riscv64")
    log.unlink()
    proc_bad = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode == 1
    assert "unsupported container architecture 'riscv64'" in proc_bad.stderr
    assert "SK_PRESET=" not in log.read_text(encoding="utf-8")


def test_cpp_cert_passes_only_and_json_out_unconditionally(tmp_path: Path) -> None:
    argv_jsonl = tmp_path / "docker.argv.jsonl"
    fake_bin, _log = _write_cert_docker_stub(tmp_path, argv_jsonl=argv_jsonl)
    proc = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env={
            "PATH": f"{fake_bin}:{os.environ.get('PATH', os.defpath)}",
            "HOME": str(tmp_path),
            "usage_target": "local",
            "usage_container": "existing-ct",
            "ONLY": "NONEXISTENT",
            "JSON_OUT": "/tmp/ambient-env.json",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    invocations = [
        json.loads(line) for line in argv_jsonl.read_text(encoding="utf-8").splitlines()
    ]
    probe_argv = next(
        argv for argv in invocations if "/tmp/cpp-cert.stub12/ubuntu-probes.sh" in argv
    )
    assert not any(tok.startswith(("ONLY=", "JSON_OUT=")) for tok in probe_argv), (
        probe_argv
    )
    assert probe_argv[-6:] == [
        "--probes",
        "/tmp/cpp-cert.stub12/probes",
        "--only",
        "",
        "--json-out",
        "",
    ]

    argv_jsonl.unlink()
    proc_json = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env={
            "PATH": f"{fake_bin}:{os.environ.get('PATH', os.defpath)}",
            "HOME": str(tmp_path),
            "usage_target": "local",
            "usage_container": "existing-ct",
            "usage_json_out": str(tmp_path / "cert-out.json"),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_json.returncode == 0, proc_json.stderr
    invocations_json = [
        json.loads(line) for line in argv_jsonl.read_text(encoding="utf-8").splitlines()
    ]
    probe_argv_json = next(
        argv
        for argv in invocations_json
        if "/tmp/cpp-cert.stub12/ubuntu-probes.sh" in argv
    )
    assert not any(tok.startswith("JSON_OUT=") for tok in probe_argv_json), (
        probe_argv_json
    )
    assert probe_argv_json[-6:] == [
        "--probes",
        "/tmp/cpp-cert.stub12/probes",
        "--only",
        "",
        "--json-out",
        "/tmp/cpp-cert.stub12/result.json",
    ]

    probes_sh = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    pbin = tmp_path / "probe-bin"
    pbin.mkdir()
    (pbin / "python3").symlink_to(sys.executable)
    for name, body in (
        ("dpkg", "#!/bin/sh\necho amd64\n"),
        (
            "uname",
            '#!/bin/sh\nif [ "$1" = "-m" ]; then echo x86_64; else echo 6.14.0; fi\n',
        ),
        ("ldd", "#!/bin/sh\necho 'ldd (Ubuntu GLIBC 2.44) 2.44'\n"),
    ):
        p = pbin / name
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)
    ambient_json = tmp_path / "ambient.json"
    proc_only = subprocess.run(
        [
            "/bin/bash",
            str(probes_sh),
            "--probes",
            str(probes_dir),
            "--only",
            "A3",
            "--json-out",
            "",
        ],
        cwd=tmp_path,
        env={
            "PATH": f"{pbin}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "CLANGD": "/usr/bin/true",
            "HOST_ARCH": "x86_64",
            "HOST_BINFMT_X86": "no",
            "ONLY": "NONEXISTENT",
            "usage_only": "NONEXISTENT",
            "JSON_OUT": str(ambient_json),
            "usage_json_out": str(ambient_json),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_only.returncode == 0, proc_only.stdout + proc_only.stderr
    assert "A3    PASS" in proc_only.stdout, proc_only.stdout
    assert not ambient_json.exists()


def test_ubuntu_probes_relative_json_out_b2_t6_u5_and_msan(
    tmp_path: Path,
) -> None:
    msan_cpp = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "probes" / "msan.cpp"
    assert msan_cpp.is_file()
    msan_src = msan_cpp.read_text(encoding="utf-8")
    assert "a[argc - 1]" in msan_src
    assert "new int[" not in msan_src
    assert "std::thread" not in msan_src

    probes_sh = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    probes_txt = probes_sh.read_text(encoding="utf-8")
    assert (
        'memory) san_fires "${cxx}" memory \'use-of-uninitialized-value\' "${tag}" "${flags}" "${PROBE}/msan.cpp" && fired="${fired} msan" ;;'
        in probes_txt
    )
    assert '[[ ${f} == "asan tsan ubsan msan" ]]' in probes_txt
    assert '"${PROBE}/u5a")" &&' in probes_txt
    assert '"${PROBE}/u5r")" || ref=""' in probes_txt

    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    (probes_dir / "p.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    for name, body in (
        ("dpkg", "#!/bin/sh\necho amd64\n"),
        (
            "uname",
            '#!/bin/sh\nif [ "$1" = "-m" ]; then echo x86_64; else echo 6.14.0; fi\n',
        ),
        ("ldd", "#!/bin/sh\necho 'ldd (Ubuntu GLIBC 2.44) 2.44'\n"),
    ):
        p = fake_bin / name
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)

    cppcheck = fake_bin / "cppcheck"
    cppcheck.write_text(
        "\n".join(
            [
                "#!/bin/sh",
                'if [ "$1" = "--version" ]; then echo "Cppcheck 2.18"; exit 0; fi',
                'case "$*" in *cppcheck_bad.cpp*) exit 137 ;; esac',
                "exit 0",
                "",
            ]
        ),
        encoding="utf-8",
    )
    cppcheck.chmod(0o755)

    base_env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CLANGD": "/usr/bin/true",
        "HOST_ARCH": "x86_64",
        "HOST_BINFMT_X86": "no",
    }

    # 1. Relative --json-out must survive cd "${PROBE}" and persist in caller cwd.
    proc_json = subprocess.run(
        [
            "/bin/bash",
            str(probes_sh),
            "--probes",
            str(probes_dir),
            "--only",
            "A3",
            "--json-out",
            "rel-out.json",
        ],
        cwd=tmp_path,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_json.returncode == 0, proc_json.stdout + proc_json.stderr
    rel_out = tmp_path / "rel-out.json"
    assert rel_out.is_file()
    assert json.loads(rel_out.read_text(encoding="utf-8"))["pass"] == 1

    # 2. B2 must FAIL with gcc-16->missing when required compilers are absent from PATH.
    b2_bin = tmp_path / "b2-bin"
    b2_bin.mkdir()
    for tool in ("cp", "cut", "grep", "mktemp", "rm", "tr", "wc"):
        resolved = shutil.which(tool)
        if resolved:
            (b2_bin / tool).symlink_to(resolved)
    for stub in fake_bin.iterdir():
        if stub.name not in {"cp", "cut", "grep", "mktemp", "rm", "tr", "wc"}:
            (b2_bin / stub.name).symlink_to(stub)
    proc_b2 = subprocess.run(
        [
            "/bin/bash",
            str(probes_sh),
            "--probes",
            str(probes_dir),
            "--only",
            "B2",
        ],
        cwd=tmp_path,
        env={**base_env, "PATH": str(b2_bin)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_b2.returncode == 1
    assert "B2    FAIL" in proc_b2.stdout
    assert "gcc-16->missing" in proc_b2.stdout

    # 3. T6 must FAIL if negative run crashes (137, no diagnostic), then PASS with code 42 + OOB text.
    proc_t6_bad = subprocess.run(
        [
            "/bin/bash",
            str(probes_sh),
            "--probes",
            str(probes_dir),
            "--only",
            "T6",
        ],
        cwd=tmp_path,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_t6_bad.returncode == 1
    assert "T6    FAIL" in proc_t6_bad.stdout

    cppcheck.write_text(
        "\n".join(
            [
                "#!/bin/sh",
                'if [ "$1" = "--version" ]; then echo "Cppcheck 2.18"; exit 0; fi',
                'case "$*" in *cppcheck_bad.cpp*) echo "cppcheck_bad.cpp:1:32: error: Array \'a[2]\' accessed at index 3, which is out of bounds. [arrayIndexOutOfBounds]" >&2; exit 42 ;; esac',
                "exit 0",
                "",
            ]
        ),
        encoding="utf-8",
    )
    proc_t6_good = subprocess.run(
        [
            "/bin/bash",
            str(probes_sh),
            "--probes",
            str(probes_dir),
            "--only",
            "T6",
        ],
        cwd=tmp_path,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_t6_good.returncode == 0, proc_t6_good.stdout + proc_t6_good.stderr
    assert "T6    PASS" in proc_t6_good.stdout


def test_dap_probe_reports_launch_rejection_immediately(tmp_path: Path) -> None:
    dap_probe = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "probes" / "dap_probe.py"
    adapter = tmp_path / "dap_stub.py"
    adapter.write_text(
        "\n".join(
            [
                "#!" + sys.executable,
                "import json, sys",
                "def read_msg():",
                "    hdr = b''",
                "    while b'\\r\\n\\r\\n' not in hdr:",
                "        c = sys.stdin.buffer.read(1)",
                "        if not c: return None",
                "        hdr += c",
                "    n = int(hdr.decode().split('Content-Length:')[1].split('\\r\\n')[0])",
                "    return json.loads(sys.stdin.buffer.read(n).decode())",
                "def send_msg(obj):",
                "    raw = json.dumps(obj).encode()",
                "    sys.stdout.buffer.write(f'Content-Length: {len(raw)}\\r\\n\\r\\n'.encode() + raw)",
                "    sys.stdout.buffer.flush()",
                "while True:",
                "    req = read_msg()",
                "    if req is None: break",
                "    cmd = req.get('command')",
                "    ok = cmd != 'launch'",
                "    resp = {'seq': req['seq'], 'type': 'response', 'request_seq': req['seq'], 'command': cmd, 'success': ok}",
                "    if not ok:",
                "        resp['message'] = 'launch denied'",
                "    send_msg(resp)",
                "    if not ok: break",
                "",
            ]
        ),
        encoding="utf-8",
    )
    adapter.chmod(0o755)
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(dap_probe),
            str(adapter),
            "/bin/true",
            "/dev/null",
            "1",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 1
    assert "FAIL: RuntimeError: launch: launch denied" in proc.stdout


def test_ubuntu_probes_json_out_is_lf_only(
    tmp_path: Path,
) -> None:
    probes_sh = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    probes_txt = probes_sh.read_text(encoding="utf-8")
    assert 'json.dumps([{"directory": sys.argv[1]' in probes_txt
    assert 'newline="\\n"' in probes_txt
    assert ".splitlines()" not in probes_txt
    assert "apt.llvm.org" not in probes_txt

    # U+2028 inside check evidence must not be split into a partial record by --json-out.
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    for name, body in (
        ("dpkg", "#!/bin/sh\necho amd64\n"),
        (
            "uname",
            '#!/bin/sh\nif [ "$1" = "-m" ]; then echo x86_64; else echo 6.14.0; fi\n',
        ),
        ("ldd", "#!/bin/sh\necho 'ldd (Ubuntu GLIBC 2.44) 2.44'\n"),
    ):
        p = fake_bin / name
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)
    jout = tmp_path / "u2028.json"
    proc_u2028 = subprocess.run(
        [
            "/bin/bash",
            str(probes_sh),
            "--probes",
            str(probes_dir),
            "--only",
            "A3",
            "--json-out",
            str(jout),
        ],
        cwd=tmp_path,
        env={
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "CLANGD": "/usr/bin/true",
            "HOST_ARCH": "x86_64\u2028bad",
            "HOST_BINFMT_X86": "no",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_u2028.returncode == 1  # A3 fails because host_arch != ARCH
    payload = json.loads(jout.read_text(encoding="utf-8"))
    assert payload["fail"] == 1
    assert "x86_64\u2028bad" in payload["checks"][0]["evidence"]


def test_cpp_cert_shipkit_aborts_when_archive_extract_fails(tmp_path: Path) -> None:
    shipkit_stub = tmp_path / "shipkit-src"
    shipkit_stub.mkdir()
    (shipkit_stub / "uncommitted.cpp").write_text(
        "int ok() { return 0; }\n", encoding="utf-8"
    )
    nested_keep = shipkit_stub / "sub" / "build" / "keep.txt"
    nested_keep.parent.mkdir(parents=True)
    nested_keep.write_text("keep\n", encoding="utf-8")
    for rel in (".git/HEAD", "build/stale.o", "build-x64/tmp.o", "out/app.bin"):
        p = shipkit_stub / rel
        p.parent.mkdir(parents=True)
        p.write_text("skip\n", encoding="utf-8")

    # 1. Working-tree streaming must include uncommitted & nested sub/build files while skipping top-level build/.git/out.
    staged_tar = tmp_path / "staged.tar"
    fake_bin, log = _write_cert_docker_stub(
        tmp_path,
        container_arch="aarch64",
        capture_shipkit_tar=staged_tar,
    )
    ssh_stub = fake_bin / "ssh"
    ssh_stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    ssh_stub.chmod(0o755)
    base_env = {
        "PATH": f"{fake_bin}:{os.environ.get('PATH', os.defpath)}",
        "HOME": str(tmp_path),
        "usage_target": "local",
        "usage_container": "existing-ct",
        "usage_shipkit": str(shipkit_stub),
    }
    proc_stage = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_stage.returncode == 0, proc_stage.stderr
    with tarfile.open(staged_tar, "r:") as tf:
        members = set(tf.getnames())
    assert "uncommitted.cpp" in members
    assert "sub/build/keep.txt" in members
    assert not any(
        m.split("/", 1)[0] in {".git", "build", "build-x64", "out"} for m in members
    ), members

    # 2. If container-side tar extraction fails, run_shipkit_in_container must abort before configure/build.
    log.unlink()
    _write_cert_docker_stub(tmp_path, container_arch="aarch64", tar_extract_exit=1)
    proc = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    log_txt = log.read_text(encoding="utf-8")
    assert "tar -C /build/.cpp-cert-shipkit.stub99/src -xf -" in log_txt
    assert "SK_PRESET=" not in log_txt


def test_dap_probe_requires_zero_exit_status(tmp_path: Path) -> None:
    probes_sh = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    (probes_dir / "dap.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")
    dapd = probes_dir / "dapd"
    dapd.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    dapd.chmod(0o755)
    dap_stub = probes_dir / "dap_probe.py"
    dap_stub.write_text("print('PASS')\nraise SystemExit(1)\n", encoding="utf-8")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    timeout_stub = fake_bin / "timeout"
    timeout_stub.write_text('#!/bin/sh\nshift\nexec "$@"\n', encoding="utf-8")
    timeout_stub.chmod(0o755)
    for name, body in (
        ("dpkg", "#!/bin/sh\necho amd64\n"),
        (
            "uname",
            '#!/bin/sh\nif [ "$1" = "-m" ]; then echo x86_64; else echo 6.14.0; fi\n',
        ),
        ("ldd", "#!/bin/sh\necho 'ldd (Ubuntu GLIBC 2.44) 2.44'\n"),
    ):
        p = fake_bin / name
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)

    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CLANGD": "/usr/bin/true",
        "HOST_ARCH": "x86_64",
        "HOST_BINFMT_X86": "no",
    }

    # DB3 must FAIL if dap_probe.py prints PASS and then exits non-zero.
    proc_fail = subprocess.run(
        ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "DB3"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_fail.returncode == 1
    assert "DB3   FAIL" in proc_fail.stdout, proc_fail.stdout
    assert "rc=1" in proc_fail.stdout, proc_fail.stdout

    # Positive control: exiting 0 with PASS passes DB3.
    dap_stub.write_text("print('PASS')\n", encoding="utf-8")
    proc_pass = subprocess.run(
        ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "DB3"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_pass.returncode == 0, proc_pass.stdout + proc_pass.stderr
    assert "DB3   PASS" in proc_pass.stdout, proc_pass.stdout


def test_cpp_cert_platform_aware_target_default_and_fail_fast(
    tmp_path: Path,
) -> None:
    fake_bin, log = _write_cert_docker_stub(tmp_path)
    docker_stub = fake_bin / "docker"
    docker_stub.write_text(
        docker_stub.read_text(encoding="utf-8").replace(
            'printf "%s\\n" "$*" >>',
            'printf "host=%s %s\\n" "${DOCKER_HOST:-}" "$*" >>',
        ),
        encoding="utf-8",
    )
    ssh_stub = fake_bin / "ssh"
    ssh_stub.write_text("#!/bin/sh\necho no\n", encoding="utf-8")
    ssh_stub.chmod(0o755)
    uname_stub = fake_bin / "uname"
    uname_stub.write_text(
        '#!/bin/sh\nif [ "$1" = "-s" ]; then echo Linux; else echo x86_64; fi\n',
        encoding="utf-8",
    )
    uname_stub.chmod(0o755)

    free_gib = tmp_path / "free-gib"
    free_gib.write_text("1000", encoding="utf-8")
    base_env = {
        "PATH": f"{fake_bin}:{os.environ.get('PATH', os.defpath)}",
        "HOME": str(tmp_path),
        "DOTFILES_GATE_TEST_HOOKS": "1",
        "DOTFILES_MAC_BUILD_FREE_GIB_FILE": str(free_gib),
    }

    # On Linux, omitting --target must default to pc (never all/mac).
    proc_default = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env={**base_env, "usage_container": "existing-ct"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_default.returncode == 0, proc_default.stderr
    log_lines = log.read_text(encoding="utf-8").splitlines()
    assert log_lines
    assert all(line.startswith("host=ssh://pc ") for line in log_lines), log_lines

    # Explicit --target all or --target mac on non-Darwin must fail fast before spawning pc.
    for bad_target in ("all", "mac"):
        log.unlink(missing_ok=True)
        proc_bad = subprocess.run(
            ["/bin/bash", str(CPP_CERT)],
            cwd=REPO_ROOT,
            env={**base_env, "usage_target": bad_target, "usage_build": "true"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_bad.returncode == 2
        assert f"--target {bad_target} must run on macOS" in proc_bad.stderr
        assert not log.exists()


@pytest.mark.parametrize("probe_rc", [0, 1])
@pytest.mark.parametrize(
    ("probe", "command", "args", "output", "success", "failure"),
    [
        (
            "V2",
            "unshare",
            "--user --map-root-user --pid --fork --mount-proc id -u",
            "0",
            "with fresh /proc",
            "V2    FAIL",
        ),
        (
            "V6",
            "chrt",
            "--fifo 1 /bin/true",
            "scheduler-fixture",
            "child ran under SCHED_FIFO",
            "SCHED_FIFO probe: scheduler-fixture",
        ),
    ],
)
def test_runtime_probe_reports_child_result(
    tmp_path: Path,
    probe_rc: int,
    probe: str,
    command: str,
    args: str,
    output: str,
    success: str,
    failure: str,
) -> None:
    cert = REPO_ROOT / "docker/ubuntu/cpp-cert"
    stub = tmp_path / command
    stub.write_text(
        f'#!/bin/sh\n[ "$*" = "{args}" ] || exit 2\necho {output}\nexit {probe_rc}\n'
    )
    stub.chmod(0o755)
    result = subprocess.run(
        [
            "bash",
            str(cert / "ubuntu-probes.sh"),
            "--probes",
            str(cert / "probes"),
            "--only",
            probe,
        ],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == probe_rc
    assert (failure if probe_rc else success) in result.stdout


def test_mac_hardware_probes_report_unsupported(tmp_path: Path) -> None:
    cert = REPO_ROOT / "docker/ubuntu/cpp-cert"
    report = tmp_path / "results.json"
    subprocess.run(
        [
            "bash",
            str(cert / "ubuntu-probes.sh"),
            "--probes",
            str(cert / "probes"),
            "--only",
            "R2,R8,R9,R10",
            "--json-out",
            str(report),
        ],
        env={**os.environ, "CERT_TARGET": "mac"},
        check=True,
        capture_output=True,
        timeout=30,
    )
    checks = json.loads(report.read_text())["checks"]
    assert [row["id"] for row in checks] == ["R2", "R8", "R9", "R10"]
    assert all(
        row["status"] == "N/A" and row["evidence"].startswith("unsupported-on-target")
        for row in checks
    )


def test_ubuntu_probes_v4_requires_zero_exit_status(tmp_path: Path) -> None:
    probes_sh = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    probes_dir = tmp_path / "probes"
    (probes_dir / "cmake").mkdir(parents=True)
    build_dir = tmp_path / "build"
    build_dir.mkdir()

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    for name, body in (
        ("dpkg", "#!/bin/sh\necho amd64\n"),
        (
            "uname",
            '#!/bin/sh\nif [ "$1" = "-m" ]; then echo x86_64; else echo 6.14.0; fi\n',
        ),
        ("ldd", "#!/bin/sh\necho 'ldd (Ubuntu GLIBC 2.44) 2.44'\n"),
        ("stat", "#!/bin/sh\necho ext4\n"),
    ):
        p = fake_bin / name
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)

    cmake_stub = fake_bin / "cmake"
    cmake_stub.write_text(
        "\n".join(
            [
                "#!/bin/sh",
                'if [ "$1" = "--build" ]; then exit 0; fi',
                'bdir=""',
                'prev=""',
                'for a in "$@"; do',
                '  if [ "$prev" = "-B" ]; then bdir="$a"; fi',
                '  prev="$a"',
                "done",
                'mkdir -p "$bdir"',
                'cat > "$bdir/m" <<EOF',
                "#!/bin/sh",
                "echo 'import std ok; probe_mod 42'",
                'exit "${TEST_M_EXIT:-1}"',
                "EOF",
                'chmod 755 "$bdir/m"',
                "exit 0",
                "",
            ]
        ),
        encoding="utf-8",
    )
    cmake_stub.chmod(0o755)

    base_env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CLANGD": "/usr/bin/true",
        "GXX": "/usr/bin/true",
        "BUILD_DIR": str(build_dir),
        "HOST_ARCH": "x86_64",
        "HOST_BINFMT_X86": "no",
    }

    proc_fail = subprocess.run(
        ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "V4"],
        cwd=tmp_path,
        env={**base_env, "TEST_M_EXIT": "1"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_fail.returncode == 1
    assert "V4    FAIL" in proc_fail.stdout, proc_fail.stdout
    assert "rc=1" in proc_fail.stdout, proc_fail.stdout
    assert list(build_dir.iterdir()) == []

    proc_pass = subprocess.run(
        ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "V4"],
        cwd=tmp_path,
        env={**base_env, "TEST_M_EXIT": "0"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_pass.returncode == 0, proc_pass.stdout + proc_pass.stderr
    assert "V4    PASS" in proc_pass.stdout, proc_pass.stdout


def test_cpp_cert_local_linux_binfmt_unknown_outside_default_unix_daemon(
    tmp_path: Path,
) -> None:
    argv_jsonl = tmp_path / "docker.argv.jsonl"

    def _run_case(
        *,
        context_name: str = "default",
        context_endpoint: str = "unix:///var/run/docker.sock",
        extra_env: dict[str, str] | None = None,
    ) -> str:
        argv_jsonl.unlink(missing_ok=True)
        fake_bin, _log = _write_cert_docker_stub(
            tmp_path,
            context_name=context_name,
            context_endpoint=context_endpoint,
            argv_jsonl=argv_jsonl,
        )
        uname_stub = fake_bin / "uname"
        uname_stub.write_text(
            '#!/bin/sh\nif [ "$1" = "-s" ]; then echo Linux; else echo x86_64; fi\n',
            encoding="utf-8",
        )
        uname_stub.chmod(0o755)
        env = {
            "PATH": f"{fake_bin}:{os.environ.get('PATH', os.defpath)}",
            "HOME": str(tmp_path),
            "usage_target": "local",
            "usage_container": "existing-ct",
        }
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            ["/bin/bash", str(CPP_CERT)],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        invocations = [
            json.loads(line)
            for line in argv_jsonl.read_text(encoding="utf-8").splitlines()
        ]
        probe_argv = next(
            argv
            for argv in invocations
            if "/tmp/cpp-cert.stub12/ubuntu-probes.sh" in argv
        )
        val = next(
            tok.split("=", 1)[1]
            for tok in probe_argv
            if tok.startswith("HOST_BINFMT_X86=")
        )
        return val

    assert _run_case(extra_env={"DOCKER_HOST": "ssh://remote"}) == "unknown"
    assert _run_case(extra_env={"DOCKER_CONTEXT": "desktop-linux"}) == "unknown"
    assert _run_case(context_name="remote-ctx") == "unknown"
    assert _run_case(context_endpoint="ssh://remote") == "unknown"
    assert _run_case() in {"yes", "no"}


def test_cpp_cert_shipkit_vcpkg_cache_falls_back_to_sk_root(tmp_path: Path) -> None:
    cert_txt = CPP_CERT.read_text(encoding="utf-8")
    snippet_block = (
        "\t\tif mkdir -p /build/vcpkg-cache 2>/dev/null && [[ -w /build/vcpkg-cache ]]; then\n"
        "\t\t\texport VCPKG_DEFAULT_BINARY_CACHE=/build/vcpkg-cache\n"
        "\t\telse\n"
        '\t\t\texport VCPKG_DEFAULT_BINARY_CACHE="${SK_ROOT}/vcpkg-cache"\n'
        '\t\t\tmkdir -p "${VCPKG_DEFAULT_BINARY_CACHE}"\n'
        "\t\tfi"
    )
    assert snippet_block in cert_txt

    blocking_build = tmp_path / "not-a-dir"
    blocking_build.write_text("file\n", encoding="utf-8")
    sk_root = tmp_path / "sk-root"
    sk_root.mkdir()
    script = "\n".join(
        [
            snippet_block.replace(
                "/build/vcpkg-cache", f"{blocking_build}/vcpkg-cache"
            ),
            'mkdir -p "${SK_ROOT}/triplets"',
            'printf "%s\\n" "${VCPKG_DEFAULT_BINARY_CACHE}"',
        ]
    )
    proc = subprocess.run(
        ["/bin/bash", "-euo", "pipefail", "-c", script],
        cwd=tmp_path,
        env={"PATH": os.environ.get("PATH", os.defpath), "SK_ROOT": str(sk_root)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == str(sk_root / "vcpkg-cache")
    assert (sk_root / "vcpkg-cache").is_dir()
    assert (sk_root / "triplets").is_dir()


def test_ubuntu_probes_e2_requires_zero_exit_status(tmp_path: Path) -> None:
    probes_sh = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    for name, body in (
        ("dpkg", "#!/bin/sh\necho amd64\n"),
        (
            "uname",
            '#!/bin/sh\nif [ "$1" = "-m" ]; then echo x86_64; else echo 6.14.0; fi\n',
        ),
        ("ldd", "#!/bin/sh\necho 'ldd (Ubuntu GLIBC 2.44) 2.44'\n"),
        ("timeout", '#!/bin/sh\nshift\nexec "$@"\n'),
        ("clang++-23", '#!/bin/sh\necho "Ubuntu clang version 23.1.6"\n'),
        (
            "clangd",
            "\n".join(
                [
                    "#!/bin/sh",
                    'if [ "$1" = "--version" ]; then echo "Ubuntu clangd version 23.1.6"; exit 0; fi',
                    'echo "include/c++/16"',
                    'echo "All checks completed, 0 errors"',
                    'exit "${TEST_CLANGD_EXIT:-1}"',
                    "",
                ]
            ),
        ),
    ):
        p = fake_bin / name
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)

    base_env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CLANGD": str(fake_bin / "clangd"),
        "CLANGXX": "clang++-23",
        "HOST_ARCH": "x86_64",
        "HOST_BINFMT_X86": "no",
    }

    proc_fail = subprocess.run(
        ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "E2"],
        cwd=tmp_path,
        env={**base_env, "TEST_CLANGD_EXIT": "1"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_fail.returncode == 1
    assert "E2    FAIL" in proc_fail.stdout, proc_fail.stdout
    assert "rc=1" in proc_fail.stdout, proc_fail.stdout

    proc_pass = subprocess.run(
        ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "E2"],
        cwd=tmp_path,
        env={**base_env, "TEST_CLANGD_EXIT": "0"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_pass.returncode == 0, proc_pass.stdout + proc_pass.stderr
    assert "E2    PASS" in proc_pass.stdout, proc_pass.stdout


def test_cpp_cert_build_pins_builder_and_platform_from_daemon(tmp_path: Path) -> None:
    def _run_build(
        *,
        target: str,
        host_arch: str,
        extra_env: dict[str, str] | None = None,
        uname_s: str = "Linux",
    ) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
        case_dir = tmp_path / f"{target}-{host_arch}-{len(list(tmp_path.iterdir()))}"
        case_dir.mkdir(parents=True)
        argv_jsonl = case_dir / "docker.argv.jsonl"
        fake_bin, log = _write_cert_docker_stub(
            case_dir,
            host_arch=host_arch,
            argv_jsonl=argv_jsonl,
            log_buildx_builder=True,
        )
        for name, body in (
            ("ssh", "#!/bin/sh\necho no\n"),
            ("curl", "#!/bin/sh\nexit 1\n"),
            (
                "uname",
                f'#!/bin/sh\nif [ "$1" = "-s" ]; then echo "{uname_s}"; else echo x86_64; fi\n',
            ),
        ):
            p = fake_bin / name
            p.write_text(body, encoding="utf-8")
            p.chmod(0o755)
        free_gib = case_dir / "free-gib"
        free_gib.write_text("1000", encoding="utf-8")
        env = {
            "PATH": f"{fake_bin}:{os.environ.get('PATH', os.defpath)}",
            "HOME": str(case_dir),
            "BUILDX_BUILDER": "bogus-builder",
            "DOTFILES_GATE_TEST_HOOKS": "1",
            "DOTFILES_MAC_BUILD_FREE_GIB_FILE": str(free_gib),
            "usage_target": target,
            "usage_build": "true",
        }
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            ["/bin/bash", str(CPP_CERT)],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return proc, log, argv_jsonl

    # 1. pc target (x86_64) -> --builder default --platform linux/amd64 with BUILDX_BUILDER unset
    proc_pc, log_pc, jsonl_pc = _run_build(target="pc", host_arch="x86_64")
    assert proc_pc.returncode == 0, proc_pc.stderr
    lines_pc = log_pc.read_text(encoding="utf-8").splitlines()
    idx_pc = next(i for i, line in enumerate(lines_pc) if "buildx build " in line)
    assert lines_pc[idx_pc + 1] == "BUILDX_BUILDER=<unset>"
    bcmd_pc = next(
        json.loads(line)
        for line in jsonl_pc.read_text(encoding="utf-8").splitlines()
        if "buildx" in line
    )
    assert (
        "--builder" in bcmd_pc and bcmd_pc[bcmd_pc.index("--builder") + 1] == "default"
    )
    assert (
        "--platform" in bcmd_pc
        and bcmd_pc[bcmd_pc.index("--platform") + 1] == "linux/amd64"
    )

    # 2. mac target (aarch64 on Darwin) -> --builder desktop-linux --platform linux/arm64
    proc_mac, log_mac, jsonl_mac = _run_build(
        target="mac", host_arch="aarch64", uname_s="Darwin"
    )
    assert proc_mac.returncode == 0, proc_mac.stderr
    lines_mac = log_mac.read_text(encoding="utf-8").splitlines()
    idx_mac = next(i for i, line in enumerate(lines_mac) if "buildx build " in line)
    assert lines_mac[idx_mac + 1] == "BUILDX_BUILDER=<unset>"
    bcmd_mac = next(
        json.loads(line)
        for line in jsonl_mac.read_text(encoding="utf-8").splitlines()
        if "buildx" in line
    )
    assert (
        "--builder" in bcmd_mac
        and bcmd_mac[bcmd_mac.index("--builder") + 1] == "desktop-linux"
    )
    assert (
        "--platform" in bcmd_mac
        and bcmd_mac[bcmd_mac.index("--platform") + 1] == "linux/arm64"
    )

    # 3. local target with DOCKER_CONTEXT=custom-ctx -> --builder custom-ctx --platform linux/amd64
    proc_loc, _log_loc, jsonl_loc = _run_build(
        target="local",
        host_arch="x86_64",
        extra_env={"DOCKER_CONTEXT": "custom-ctx"},
    )
    assert proc_loc.returncode == 0, proc_loc.stderr
    bcmd_loc = next(
        json.loads(line)
        for line in jsonl_loc.read_text(encoding="utf-8").splitlines()
        if "buildx" in line
    )
    assert (
        "--builder" in bcmd_loc
        and bcmd_loc[bcmd_loc.index("--builder") + 1] == "custom-ctx"
    )
    assert (
        "--platform" in bcmd_loc
        and bcmd_loc[bcmd_loc.index("--platform") + 1] == "linux/amd64"
    )

    # 4. Unsupported host architecture fails closed before invoking buildx build.
    proc_bad, log_bad, _jsonl_bad = _run_build(target="local", host_arch="riscv64")
    assert proc_bad.returncode == 1
    assert "unsupported Docker host architecture 'riscv64'" in proc_bad.stderr
    assert "buildx build" not in log_bad.read_text(encoding="utf-8")


def test_ubuntu_probes_t7_requires_zero_exit_status(tmp_path: Path) -> None:
    probes_sh = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    (probes_dir / "p.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    for name, body in (
        ("dpkg", "#!/bin/sh\necho amd64\n"),
        (
            "uname",
            '#!/bin/sh\nif [ "$1" = "-m" ]; then echo x86_64; else echo 6.14.0; fi\n',
        ),
        ("ldd", "#!/bin/sh\necho 'ldd (Ubuntu GLIBC 2.44) 2.44'\n"),
        (
            "clang++-23",
            "\n".join(
                [
                    "#!/bin/sh",
                    'out=""',
                    'prev=""',
                    'for a in "$@"; do',
                    '  if [ "$prev" = "-o" ]; then out="$a"; fi',
                    '  prev="$a"',
                    "done",
                    "cat > \"$out\" <<'EOF'",
                    "#!/bin/sh",
                    "touch xray-log.px.test",
                    'exit "${TEST_PX_EXIT:-1}"',
                    "EOF",
                    'chmod 755 "$out"',
                    "exit 0",
                    "",
                ]
            ),
        ),
    ):
        p = fake_bin / name
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)

    base_env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CLANGD": "/usr/bin/true",
        "CLANGXX": "clang++-23",
        "HOST_ARCH": "x86_64",
        "HOST_BINFMT_X86": "no",
    }

    proc_fail = subprocess.run(
        ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "T7"],
        cwd=tmp_path,
        env={**base_env, "TEST_PX_EXIT": "1"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_fail.returncode == 1
    assert "T7    FAIL" in proc_fail.stdout, proc_fail.stdout
    assert "rc=1" in proc_fail.stdout, proc_fail.stdout

    proc_pass = subprocess.run(
        ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "T7"],
        cwd=tmp_path,
        env={**base_env, "TEST_PX_EXIT": "0"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_pass.returncode == 0, proc_pass.stdout + proc_pass.stderr
    assert "T7    PASS" in proc_pass.stdout, proc_pass.stdout


def test_ubuntu_probes_t1_enforces_clang_format_werror(tmp_path: Path) -> None:
    probes_sh = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    assert (
        'timeout 60 clang-format-23 --dry-run --Werror "${PROBE}/dap.cpp" >/dev/null 2>&1'
        in probes_sh.read_text(encoding="utf-8")
    )
    dap_cpp = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "probes" / "dap.cpp"
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    (probes_dir / "dap.cpp").write_text(
        dap_cpp.read_text(encoding="utf-8"), encoding="utf-8"
    )

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    fmt_args = tmp_path / "fmt.args"
    for name, body in (
        ("dpkg", "#!/bin/sh\necho amd64\n"),
        (
            "uname",
            '#!/bin/sh\nif [ "$1" = "-m" ]; then echo x86_64; else echo 6.14.0; fi\n',
        ),
        ("ldd", "#!/bin/sh\necho 'ldd (Ubuntu GLIBC 2.44) 2.44'\n"),
        ("timeout", '#!/bin/sh\nshift\nexec "$@"\n'),
        ("clang-tidy-23", "#!/bin/sh\nexit 0\n"),
        (
            "clang-format-23",
            "\n".join(
                [
                    "#!/bin/sh",
                    f'printf "%s\\n" "$*" > "{fmt_args}"',
                    'case " $* " in *" --Werror "*) ;; *) exit 0 ;; esac',
                    'exit "${TEST_FMT_EXIT:-1}"',
                    "",
                ]
            ),
        ),
    ):
        p = fake_bin / name
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)

    base_env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CLANGD": "/usr/bin/true",
        "HOST_ARCH": "x86_64",
        "HOST_BINFMT_X86": "no",
    }

    proc_fail = subprocess.run(
        ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "T1"],
        cwd=tmp_path,
        env={**base_env, "TEST_FMT_EXIT": "1"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_fail.returncode == 1
    assert "T1    FAIL" in proc_fail.stdout, proc_fail.stdout
    assert "format exit 1" in proc_fail.stdout, proc_fail.stdout
    assert "--dry-run --Werror " in fmt_args.read_text(encoding="utf-8")

    proc_pass = subprocess.run(
        ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "T1"],
        cwd=tmp_path,
        env={**base_env, "TEST_FMT_EXIT": "0"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_pass.returncode == 0, proc_pass.stdout + proc_pass.stderr
    assert "T1    PASS" in proc_pass.stdout, proc_pass.stdout


def test_ubuntu_probes_san_fires_rejects_timeout_124(tmp_path: Path) -> None:
    probes_sh = REPO_ROOT / "docker" / "ubuntu" / "cpp-cert" / "ubuntu-probes.sh"
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    for src in ("san.cpp", "ubsan.cpp", "msan.cpp", "leak.cpp"):
        (probes_dir / src).write_text("int main() { return 0; }\n", encoding="utf-8")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    for name, body in (
        ("dpkg", "#!/bin/sh\necho amd64\n"),
        (
            "uname",
            '#!/bin/sh\nif [ "$1" = "-m" ]; then echo x86_64; else echo 6.14.0; fi\n',
        ),
        ("ldd", "#!/bin/sh\necho 'ldd (Ubuntu GLIBC 2.44) 2.44'\n"),
        ("timeout", '#!/bin/sh\nshift\nexec "$@"\n'),
        (
            "g++-16",
            "\n".join(
                [
                    "#!/bin/sh",
                    'out=""',
                    'prev=""',
                    'for a in "$@"; do',
                    '  if [ "$prev" = "-o" ]; then out="$a"; fi',
                    '  prev="$a"',
                    "done",
                    "cat > \"$out\" <<'EOF'",
                    "#!/bin/sh",
                    "echo 'heap-buffer-overflow'",
                    "echo 'data race'",
                    "echo 'signed integer overflow'",
                    "echo 'detected memory leaks'",
                    'exit "${TEST_SAN_EXIT:-124}"',
                    "EOF",
                    'chmod 755 "$out"',
                    "exit 0",
                    "",
                ]
            ),
        ),
    ):
        p = fake_bin / name
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)

    base_env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CLANGD": "/usr/bin/true",
        "GXX": "g++-16",
        "HOST_ARCH": "x86_64",
        "HOST_BINFMT_X86": "no",
    }

    proc_timeout = subprocess.run(
        ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "G4"],
        cwd=tmp_path,
        env={**base_env, "TEST_SAN_EXIT": "124"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_timeout.returncode == 1
    assert "G4    FAIL" in proc_timeout.stdout, proc_timeout.stdout
    assert "fired: none" in proc_timeout.stdout, proc_timeout.stdout

    for ok_rc in ("1", "0"):
        proc_ok = subprocess.run(
            ["/bin/bash", str(probes_sh), "--probes", str(probes_dir), "--only", "G4"],
            cwd=tmp_path,
            env={**base_env, "TEST_SAN_EXIT": ok_rc},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc_ok.returncode == 0, proc_ok.stdout + proc_ok.stderr
        assert "G4    PASS fired: asan tsan ubsan lsan" in proc_ok.stdout, (
            proc_ok.stdout
        )


def test_apt_snapshot_age_warns_only_past_seven_days(tmp_path: Path) -> None:
    doc = _load_doctor_checks()
    rel = "unix/home/.config/mise/assets/container/apt-snapshot.conf"
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    path.write_text('APT::Snapshot "20261120T000000Z";\n', encoding="utf-8")
    day = 86400
    base = 1795132800  # 2026-11-20T00:00:00Z
    assert doc.check_apt_snapshot_age(tmp_path, now=base + 7 * day)[0] == []
    warns, _ = doc.check_apt_snapshot_age(tmp_path, now=base + 8 * day + 1)
    assert len(warns) == 1 and "8 days old" in warns[0], warns
    path.write_text("nothing\n", encoding="utf-8")
    assert "no APT::Snapshot" in doc.check_apt_snapshot_age(tmp_path, now=base)[0][0]
    path.write_text('APT::Snapshot "20261320T000000Z";\n', encoding="utf-8")
    assert (
        "not a valid UTC stamp" in doc.check_apt_snapshot_age(tmp_path, now=base)[0][0]
    )
    path.write_text('APT::Snapshot "20261125T000000Z";\n', encoding="utf-8")
    assert "in the future" in doc.check_apt_snapshot_age(tmp_path, now=base)[0][0]


def _llvm_ldd_guard_script(root: Path) -> str:
    """Return the Dockerfile's LLVM ldd guard RUN body, retargeted at a scratch root."""
    text = (REPO_ROOT / "docker" / "ubuntu" / "Dockerfile").read_text(encoding="utf-8")
    marker = "# Verify every dynamic ELF binary and shared library"
    start = text.index(marker)
    run = text.index("RUN ", start)
    end = text.index("\n\n", run)
    body = text[run + len("RUN ") : end].replace("\\\n", " ")
    # Retarget /tmp/ first: the scratch root itself may live under /tmp/.
    return body.replace("/tmp/", f"{root}/").replace("/usr/lib/llvm-23", f"{root}/llvm")


def _run_llvm_ldd_guard(
    tmp_path: Path, *, elfs: dict[str, bytes], ldd_out: str
) -> subprocess.CompletedProcess[str]:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, script in {
        "ldconfig": "exit 0",
        "readelf": "echo '  DYNAMIC        0x0000'",
        "ldd": f"printf '%s\\n' {json.dumps(ldd_out)}",
    }.items():
        stub = stubs / name
        stub.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        stub.chmod(0o755)
    for rel, data in elfs.items():
        path = tmp_path / "llvm" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (tmp_path / "llvm" / "bin").mkdir(parents=True, exist_ok=True)
    (tmp_path / "llvm" / "lib").mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"}
    return subprocess.run(
        ["bash", "-o", "pipefail", "-c", _llvm_ldd_guard_script(tmp_path)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


_ELF = b"\x7fELF" + b"\0" * 16


def test_llvm_ldd_guard_passes_when_all_libraries_resolve(tmp_path: Path) -> None:
    proc = _run_llvm_ldd_guard(
        tmp_path,
        elfs={"bin/clang": _ELF, "lib/libLLVM.so.23": _ELF},
        ldd_out="\tlibc.so.6 => /lib/libc.so.6",
    )
    assert proc.returncode == 0, proc.stderr


def test_llvm_ldd_guard_fails_on_unresolved_library(tmp_path: Path) -> None:
    proc = _run_llvm_ldd_guard(
        tmp_path, elfs={"bin/lldb": _ELF}, ldd_out="\tlibncurses.so.6 => not found"
    )
    assert proc.returncode != 0
    assert "unresolved shared libraries in the LLVM tarball" in proc.stderr
    assert "libncurses.so.6" in proc.stderr


def test_llvm_ldd_guard_fails_when_no_dynamic_elf_found(tmp_path: Path) -> None:
    proc = _run_llvm_ldd_guard(
        tmp_path,
        elfs={"bin/notes.txt": b"text"},
        ldd_out="\tlibc.so.6 => /lib/libc.so.6",
    )
    assert proc.returncode != 0
    assert "no dynamic ELF files found" in proc.stderr


def test_cpp_cert_bad_target_exits_2() -> None:
    proc = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env={**os.environ, "usage_target": "bogus"},
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "invalid --target" in proc.stderr
