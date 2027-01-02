"""D46 part 2: host-equivalent development guest flags, mounts, probes and pc doctor."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from tasks_py_loader import load_module

REPO_ROOT = Path(__file__).resolve().parents[1]
FLAGS_LIB = REPO_ROOT / "tasks/lib/guest-run-flags.sh"
CPP_CERT = REPO_ROOT / "tasks/cpp/cert"
PROBES = REPO_ROOT / "docker/ubuntu/cpp-cert"

MAC_FLAGS = [
    "--init",
    "-e",
    "container=docker",
    "--privileged",
    "--security-opt",
    "seccomp=unconfined",
    "--security-opt",
    "apparmor=unconfined",
    "--pid",
    "host",
    "--ipc",
    "host",
    "--network",
    "host",
    "--cgroupns",
    "host",
    "--ulimit",
    "memlock=-1",
    "--ulimit",
    "nofile=1048576",
    "--ulimit",
    "core=-1",
    "--ulimit",
    "rtprio=99",
]
PC_FLAGS = [
    *MAC_FLAGS,
    "--mount",
    "type=bind,src=/sys/kernel/tracing,dst=/sys/kernel/tracing",
    "--mount",
    "type=bind,src=/sys/kernel/debug,dst=/sys/kernel/debug",
    "--mount",
    "type=bind,src=/sys/fs/bpf,dst=/sys/fs/bpf",
    "--mount",
    "type=bind,src=/sys/kernel/btf,dst=/sys/kernel/btf,readonly",
]


def _flags(target: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "bash",
            "-c",
            'set -euo pipefail; source "$1"; guest_run_flags "$2"; printf "%s\\n" "${guest_flags[@]}"',
            "bash",
            str(FLAGS_LIB),
            target,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("target", "expected"),
    [("pc", PC_FLAGS), ("mac", MAC_FLAGS), ("local", MAC_FLAGS)],
)
def test_guest_run_flags_are_exact_per_target(target: str, expected: list[str]) -> None:
    result = _flags(target)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == expected


def test_guest_run_flags_maps_the_hostname_in_etc_hosts() -> None:
    result = subprocess.run(
        [
            "bash",
            "-c",
            'set -euo pipefail; source "$1"; guest_run_flags mac g1; printf "%s\\n" "${guest_flags[@]}"',
            "bash",
            str(FLAGS_LIB),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        *MAC_FLAGS,
        "--hostname",
        "g1",
        "--add-host",
        "g1:127.0.1.1",
    ]


def test_guest_run_flags_rejects_an_unknown_target() -> None:
    result = _flags("vm")
    assert result.returncode == 1
    assert "unknown target 'vm'" in result.stderr


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


@pytest.mark.parametrize(
    ("target", "expected"), [("pc", PC_FLAGS), ("local", MAC_FLAGS)]
)
def test_cpp_cert_launches_throwaway_guests_with_production_flags(
    tmp_path: Path, target: str, expected: list[str]
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "docker.argv"
    # One NUL-separated argv per line; `run -d` fails so nothing past launch runs.
    _write_exe(
        bin_dir / "docker",
        """#!/bin/bash
printf '%s\\0' "$@" >>"$DOCKER_ARGV"; printf '\\n' >>"$DOCKER_ARGV"
case "$1 ${2:-}" in
  'info -f') case "$3" in *NCPU*) echo 4 ;; *) echo x86_64 ;; esac ;;
  'run -d') exit 42 ;;
esac
exit 0
""",
    )
    _write_exe(bin_dir / "ssh", "#!/bin/sh\necho no\n")
    result = subprocess.run(
        ["/bin/bash", str(CPP_CERT)],
        cwd=REPO_ROOT,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "DOCKER_ARGV": str(log),
            "usage_target": target,
            "usage_image": "fixture:image",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode != 0
    runs = [
        line.split("\0")[:-1]
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.startswith("run\0-d\0")
    ]
    assert len(runs) == 1, runs
    argv = runs[0]
    assert argv[:3] == ["run", "-d", "--rm"]
    assert argv[3 : 3 + len(expected)] == expected
    host = f"cpp-cert-{target}"
    rest = argv[3 + len(expected) :]
    assert rest[:4] == ["--hostname", host, "--add-host", f"{host}:127.0.1.1"]
    assert "--cap-add" not in argv
    assert argv[-3:] == ["fixture:image", "sleep", "infinity"]


def test_persistent_mounts_ignore_kernel_fs_binds_only() -> None:
    def check(mounts: list[dict[str, Any]]) -> bool:
        return (
            subprocess.run(
                [
                    "jq",
                    "-e",
                    "--arg",
                    "name",
                    "dotfiles-v2",
                    "--arg",
                    "keys",
                    "/keys",
                    "--arg",
                    "workspace",
                    "/ws",
                    "--argjson",
                    "project",
                    "false",
                    "-f",
                    str(REPO_ROOT / "docker/ubuntu/persistent-mounts.jq"),
                ],
                input=json.dumps(mounts),
                capture_output=True,
                text=True,
                check=False,
            ).returncode
            == 0
        )

    def volume(suffix: str, dst: str) -> dict[str, Any]:
        return {
            "Type": "volume",
            "Name": f"dotfiles-v2-{suffix}",
            "Destination": dst,
            "RW": True,
        }

    base = [
        volume("board", "/home/dev/.config/board"),
        volume("build", "/build"),
        volume("claude", "/home/dev/.claude"),
        volume("codex", "/home/dev/.codex"),
        volume("opencode", "/home/dev/.local/share/opencode"),
        volume("zcode", "/home/dev/.zcode"),
        volume("tailscale", "/home/dev/.local/state/tailscale"),
        {
            "Type": "bind",
            "Source": "/keys",
            "Destination": "/run/agent-secrets",
            "RW": False,
        },
        {"Type": "bind", "Source": "/ws", "Destination": "/workspace", "RW": True},
    ]
    kernel = [
        {"Type": "bind", "Source": p, "Destination": p, "RW": p != "/sys/kernel/btf"}
        for p in (
            "/sys/kernel/tracing",
            "/sys/kernel/debug",
            "/sys/fs/bpf",
            "/sys/kernel/btf",
        )
    ]
    assert check(base)
    assert check(base + kernel)
    # Anything else is still unexpected persistent state.
    assert not check(
        [*base, {"Type": "volume", "Name": "x", "Destination": "/sys/x", "RW": True}]
    )
    assert not check(
        [
            *base,
            {"Type": "bind", "Source": "/etc", "Destination": "/host-etc", "RW": True},
        ]
    )
    for extra in (
        {
            "Type": "bind",
            "Source": "/sys/class",
            "Destination": "/sys/class",
            "RW": True,
        },
        {
            "Type": "bind",
            "Source": "/sys/kernel",
            "Destination": "/sys/kernel",
            "RW": True,
        },
        {"Type": "bind", "Source": "/tmp", "Destination": "/sys/fs/bpf", "RW": True},
    ):
        assert not check([*base, extra]), extra


def _probe(
    tmp_path: Path,
    ids: str,
    tools: dict[str, str],
    target: str = "pc",
    env: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in tools.items():
        _write_exe(bin_dir / name, body)
    report = tmp_path / "results.json"
    subprocess.run(
        [
            "bash",
            str(PROBES / "ubuntu-probes.sh"),
            "--probes",
            str(PROBES / "probes"),
            "--only",
            ids,
            "--json-out",
            str(report),
        ],
        env={
            **os.environ,
            "CERT_TARGET": target,
            **(env or {}),
            "PATH": f"{bin_dir}{os.pathsep}{(env or {}).get('PATH', os.environ['PATH'])}",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return json.loads(report.read_text())["checks"]


MOUNTED = {"findmnt": "#!/bin/sh\nexit 0\n"}
SUDO_OK = {
    "sudo": r"""#!/bin/bash
[ "$1" = -n ] || exit 1
shift
case "$1 $*" in
  "ls "*"/sys/kernel/debug"*) echo tracing; exit 0 ;;
  "test "*"/sys/fs/bpf"*) exit 0 ;;
esac
exec "$@"
"""
}


# findmnt that reports one filesystem type as not mounted (exit 1).
def _findmnt_without(fstype: str) -> dict[str, str]:
    return {
        "findmnt": f'#!/bin/bash\n[[ " $* " == *" -t {fstype} "* ]] && exit 1\nexit 0\n'
    }


SUDO_DENIED = {"sudo": "#!/bin/sh\necho 'sudo: a password is required' >&2\nexit 1\n"}


def test_r9_r10_require_passwordless_sudo(tmp_path: Path) -> None:
    checks = _probe(tmp_path, "R9,R10", {**MOUNTED, **SUDO_DENIED})
    assert [(c["id"], c["status"]) for c in checks] == [("R9", "FAIL"), ("R10", "FAIL")]
    assert all("passwordless sudo unavailable" in c["evidence"] for c in checks)


# bpftrace: only the exact tracepoint program, scoped to its own child, prints the marker.
BPFTRACE_OK = {
    "bpftrace": """#!/bin/bash
[[ $* == *"tracepoint:sched:sched_process_exec /pid == cpid/"* && $* == *"-c /usr/bin/true"* ]] &&
  echo cert-bpf-ok
""",
}
# perf record: insist on a system-wide, filtered exec tracepoint for an executable
# script child, then run it; perf script: replay the matching sample from that file.
PERF_OK = {
    "perf": r"""#!/bin/bash
case "$1" in
  record)
    for a; do [[ $a == */perf-child ]] && child=$a; [[ $prev == -o ]] && out=$a; prev=$a; done
    [[ $* == *" -a "* && $* == *"-e sched:sched_process_exec"* ]] || exit 4
    [[ $* == *"--filter filename == \"$child\""* ]] || exit 5
    # The child must be an executable script, not a link to a multicall binary.
    [[ -x $child && ! -L $child && $(head -n1 "$child") == "#!/bin/sh" ]] || exit 3
    "$child" && echo "$child" >"$out" ;;
  script)
    [[ $2 == -i && $* == *"-F event,trace"* ]] || exit 6
    echo "sched:sched_process_exec: filename=$(cat "$3") pid=1" ;;
esac
""",
}


def test_r9_r10_pass_through_sudo_with_tracepoint_output(tmp_path: Path) -> None:
    btf = tmp_path / "vmlinux"
    btf.write_text("")
    checks = _probe(
        tmp_path,
        "R9,R10",
        {**MOUNTED, **SUDO_OK, **BPFTRACE_OK, **PERF_OK},
        env={"CERT_BTF_VMLINUX": str(btf)},
    )
    assert [(c["id"], c["status"]) for c in checks] == [
        ("R9", "PASS"),
        ("R10", "PASS"),
    ], checks
    assert "sudo bpftrace attached" in checks[0]["evidence"]
    assert "sudo perf record -a" in checks[1]["evidence"]


@pytest.mark.parametrize(
    ("tools", "btf", "fragment"),
    [
        ({"findmnt": "#!/bin/sh\nexit 1\n"}, True, "tracefs is not mounted"),
        (MOUNTED, False, "kernel BTF unavailable"),
        ({**MOUNTED, "bpftrace": "#!/bin/sh\nexit 0\n"}, True, "bpftrace:"),
        (_findmnt_without("debugfs"), True, "debugfs at /sys/kernel/debug"),
        (_findmnt_without("bpf"), True, "bpffs at /sys/fs/bpf"),
        (
            {"findmnt": "#!/bin/sh\necho 'findmnt: boom' >&2\nexit 2\n"},
            True,
            "findmnt exited 2",
        ),
    ],
)
def test_r9_fails_without_tracefs_btf_or_a_tracepoint_hit(
    tmp_path: Path, tools: dict[str, str], btf: bool, fragment: str
) -> None:
    vmlinux = tmp_path / "vmlinux"
    if btf:
        vmlinux.write_text("")
    checks = _probe(
        tmp_path,
        "R9",
        {**SUDO_OK, **tools},
        env={"CERT_BTF_VMLINUX": str(vmlinux)},
    )
    assert checks[0]["status"] == "FAIL"
    assert fragment in checks[0]["evidence"]


def test_r10_fails_when_the_sample_is_not_the_probe_child(tmp_path: Path) -> None:
    # perf record and script both succeed, but the recorded exec is someone else's:
    # only the probe's filename check can turn this into FAIL.
    foreign = PERF_OK["perf"].replace('"$child" && echo "$child"', 'echo "/elsewhere"')
    checks = _probe(tmp_path, "R10", {**MOUNTED, **SUDO_OK, "perf": foreign})
    assert checks[0]["status"] == "FAIL"
    assert "filename=/elsewhere" in checks[0]["evidence"]


def _uname_release(release: str) -> str:
    return f'#!/bin/sh\n[ "$1" = -r ] && {{ echo {release}; exit 0; }}\nexec /usr/bin/uname "$@"\n'


@pytest.mark.parametrize(
    ("findmnt", "env"),
    [
        # findmnt missing from PATH: a broken probe, never an absent mount.
        (None, {"PATH": "/usr/bin:/bin"}),
        # No explicit target: a pc guest run by hand must not hide a missing bind.
        ("#!/bin/sh\nexit 1\n", {"CERT_TARGET": ""}),
    ],
)
def test_r9_r10_fail_closed_without_findmnt_or_an_explicit_target(
    tmp_path: Path, findmnt: str | None, env: dict[str, str]
) -> None:
    # LinuxKit would select Docker Desktop before the probe checks the mount.
    tools = {**SUDO_OK, "uname": _uname_release("6.8.0-generic")}
    if findmnt is not None:
        tools["findmnt"] = findmnt
    elif Path("/usr/bin/findmnt").exists() or Path("/bin/findmnt").exists():
        pytest.skip("this host ships findmnt in /usr/bin or /bin")
    checks = _probe(tmp_path, "R9,R10", tools, target="local", env=env)
    assert [c["status"] for c in checks] == ["FAIL", "FAIL"], checks
    assert all("tracefs at /sys/kernel/tracing" in c["evidence"] for c in checks)


@pytest.mark.parametrize(
    ("release", "reason"),
    [("6.8.0-generic", "pc tracefs bind"), ("6.8.0-linuxkit", "Docker Desktop")],
)
def test_r9_r10_unsupported_on_a_local_guest_without_tracefs(
    tmp_path: Path, release: str, reason: str
) -> None:
    checks = _probe(
        tmp_path,
        "R9,R10",
        {**SUDO_OK, "findmnt": "#!/bin/sh\nexit 1\n", "uname": _uname_release(release)},
        target="local",
    )
    assert [(c["id"], c["status"]) for c in checks] == [("R9", "N/A"), ("R10", "N/A")]
    assert all("unsupported-on-target" in c["evidence"] for c in checks)
    assert all(reason in c["evidence"] for c in checks)


def test_r8_failure_reports_the_seccomp_mode(tmp_path: Path) -> None:
    tools = {
        "rr": "#!/bin/sh\necho 'tracer communication failed' >&2\nexit 1\n",
        # R8 runs on x86_64 only; present this host as one.
        "uname": '#!/bin/sh\n[ "$1" = -m ] && { echo x86_64; exit 0; }\nexec /usr/bin/uname "$@"\n',
    }
    checks = _probe(tmp_path, "R8", tools)
    assert checks[0]["status"] == "FAIL"
    assert "Seccomp:" in checks[0]["evidence"]


@pytest.mark.parametrize(
    ("rows", "ok", "fragment"),
    [
        (
            [
                ("/dotfiles-v2", "true"),
                ("/proj-cpp-core", "true"),
                ("/proj-cpp-core-candidate-aB3dE9", "true"),
                ("/dotfiles-v2-cpp-cert-pc-12-34", "true"),
                ("/pc-hub-board", "false"),
            ],
            True,
            "4 D46 development guests allowed",
        ),
        (
            [("/pc-hub-board", "true")],
            False,
            "non-guest containers use --privileged: pc-hub-board",
        ),
        ([("/dotfiles-v2-evil", "true")], False, "dotfiles-v2-evil"),
        ([("/xproj-a", "true")], False, "xproj-a"),
    ],
)
def test_pc_doctor_allows_only_development_guests_to_run_privileged(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[tuple[str, str]],
    ok: bool,
    fragment: str,
) -> None:
    doctor = load_module("pc_stack_doctor")
    ids = [f"{i:064x}" for i in range(len(rows))]

    def fake_run(*argv: str, **_: Any) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ("docker", "ps"):
            out = "\n".join(ids)
        else:
            out = "\n".join(
                f"{cid} {name} {flag}"
                for cid, (name, flag) in zip(ids, rows, strict=True)
            )
        return subprocess.CompletedProcess(argv, 0, out + "\n", "")

    monkeypatch.setattr(doctor, "run", fake_run)
    if ok:
        assert fragment in doctor.privileged()
    else:
        with pytest.raises(ValueError, match=fragment.replace("--", r"\-\-")):
            doctor.privileged()


def test_pc_doctor_privileged_tolerates_ephemeral_container_exit_between_ps_and_inspect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doctor = load_module("pc_stack_doctor")
    id_keep, id_gone = f"{1:064x}", f"{2:064x}"
    ps_calls = 0

    def fake_run(
        *argv: str, accepted: tuple[int, ...] = (0,), **_: Any
    ) -> subprocess.CompletedProcess[str]:
        nonlocal ps_calls
        if argv[:2] == ("docker", "ps"):
            ps_calls += 1
            out = f"{id_keep}\n{id_gone}\n" if ps_calls == 1 else f"{id_keep}\n"
            return subprocess.CompletedProcess(argv, 0, out, "")
        if 1 not in accepted:
            raise ValueError("docker inspect --type exited 1")
        return subprocess.CompletedProcess(
            argv, 1, f"{id_keep} /dotfiles-v2 true\n", ""
        )

    monkeypatch.setattr(doctor, "run", fake_run)
    assert (
        doctor.privileged()
        == "1 running containers checked for --privileged (1 D46 development guests allowed)"
    )


def test_pc_doctor_privileged_fails_closed_when_missing_container_is_still_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doctor = load_module("pc_stack_doctor")
    id_keep, id_missing = f"{1:064x}", f"{2:064x}"

    def fake_run(
        *argv: str, accepted: tuple[int, ...] = (0,), **_: Any
    ) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ("docker", "ps"):
            return subprocess.CompletedProcess(
                argv, 0, f"{id_keep}\n{id_missing}\n", ""
            )
        if 1 not in accepted:
            raise ValueError("docker inspect --type exited 1")
        return subprocess.CompletedProcess(
            argv, 1, f"{id_keep} /dotfiles-v2 true\n", ""
        )

    monkeypatch.setattr(doctor, "run", fake_run)
    with pytest.raises(
        ValueError,
        match="could not determine the --privileged flag for every running container",
    ):
        doctor.privileged()


def test_pc_doctor_privileged_tolerates_all_containers_vanishing_before_inspect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doctor = load_module("pc_stack_doctor")
    id_gone = f"{1:064x}"
    ps_calls = 0

    def fake_run(
        *argv: str, accepted: tuple[int, ...] = (0,), **_: Any
    ) -> subprocess.CompletedProcess[str]:
        nonlocal ps_calls
        if argv[:2] == ("docker", "ps"):
            ps_calls += 1
            return subprocess.CompletedProcess(
                argv, 0, f"{id_gone}\n" if ps_calls == 1 else "", ""
            )
        if 1 not in accepted:
            raise ValueError("docker inspect --type exited 1")
        return subprocess.CompletedProcess(argv, 1, "", "")

    monkeypatch.setattr(doctor, "run", fake_run)
    assert (
        doctor.privileged()
        == "0 running containers checked for --privileged (0 D46 development guests allowed)"
    )


def test_pc_doctor_privileged_still_flags_nonguest_when_sibling_vanishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doctor = load_module("pc_stack_doctor")
    id_bad, id_gone = f"{1:064x}", f"{2:064x}"
    ps_calls = 0

    def fake_run(
        *argv: str, accepted: tuple[int, ...] = (0,), **_: Any
    ) -> subprocess.CompletedProcess[str]:
        nonlocal ps_calls
        if argv[:2] == ("docker", "ps"):
            ps_calls += 1
            out = f"{id_bad}\n{id_gone}\n" if ps_calls == 1 else f"{id_bad}\n"
            return subprocess.CompletedProcess(argv, 0, out, "")
        if 1 not in accepted:
            raise ValueError("docker inspect --type exited 1")
        return subprocess.CompletedProcess(
            argv, 1, f"{id_bad} /pc-hub-board true\n", ""
        )

    monkeypatch.setattr(doctor, "run", fake_run)
    with pytest.raises(
        ValueError,
        match=r"non-guest containers use \-\-privileged: pc-hub-board",
    ):
        doctor.privileged()


@pytest.mark.parametrize("bad_name", ["", "dotfiles-v2", "/"])
def test_pc_doctor_privileged_rejects_malformed_container_names(
    monkeypatch: pytest.MonkeyPatch, bad_name: str
) -> None:
    doctor = load_module("pc_stack_doctor")
    cid = f"{1:064x}"

    def fake_run(
        *argv: str, accepted: tuple[int, ...] = (0,), **_: Any
    ) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ("docker", "ps"):
            return subprocess.CompletedProcess(argv, 0, f"{cid}\n", "")
        return subprocess.CompletedProcess(argv, 0, f"{cid} {bad_name} false\n", "")

    monkeypatch.setattr(doctor, "run", fake_run)
    with pytest.raises(
        ValueError,
        match="could not determine the --privileged flag for every running container",
    ):
        doctor.privileged()


def _needs_recreate(tmp_path: Path, hostconfig: dict[str, Any], env: list[str]) -> int:
    """Run container:up's needs_recreate against a stub inspect; 1 = reuse, 0 = recreate."""
    up = (REPO_ROOT / "tasks/container/up").read_text()
    start = up.index("needs_recreate() {")
    body = up[start : up.index("\n}\n", start) + 3]
    fake = tmp_path / "fake-docker"
    (tmp_path / "hostconfig.json").write_text(json.dumps(hostconfig))
    (tmp_path / "config.json").write_text(
        json.dumps({"Hostname": "dotfiles-v2-pc", "Env": env})
    )
    _write_exe(
        fake,
        "#!/bin/bash\n"
        'case "$4" in\n'
        "  '{{.Image}}') echo sha256:want ;;\n"
        f"  '{{{{json .HostConfig}}}}') cat {tmp_path}/hostconfig.json ;;\n"
        f"  '{{{{json .Config}}}}') cat {tmp_path}/config.json ;;\n"
        "  *) exit 9 ;;\n"
        "esac\n",
    )
    script = (
        f"root={REPO_ROOT}\nguest_id=abc\nts_udp_port=41700\nts_proxy_port=10550\n"
        f". {REPO_ROOT}/tasks/lib/guest-state.sh\n{body}\n"
        f"needs_recreate sha256:want dotfiles-v2-pc false true {fake}\n"
    )
    return subprocess.run(["bash", "-c", script], check=False).returncode


def test_needs_recreate_reuses_only_an_exact_guest(tmp_path: Path) -> None:

    from test_container_sync_fanout import _guest_inspect

    good = _guest_inspect(pc=True)["HostConfig"]
    good["ExtraHosts"] = ["dotfiles-v2-pc:127.0.1.1"]
    env = [
        "MISE_ENV=container",
        "DOTFILES_TS_UDP_PORT=41700",
        "DOTFILES_TS_PROXY_PORT=10550",
    ]
    assert _needs_recreate(tmp_path, good, env) == 1
    assert _needs_recreate(tmp_path, {**good, "ExtraHosts": []}, env) == 0
    assert _needs_recreate(tmp_path, {**good, "Privileged": False}, env) == 0
    assert (
        _needs_recreate(tmp_path, good, [*env[:2], "DOTFILES_TS_PROXY_PORT=1055"]) == 0
    )
