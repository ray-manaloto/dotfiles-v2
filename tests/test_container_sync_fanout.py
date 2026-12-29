"""`container:sync --target all` fans out through `mise run -j 2 ... :::`, not hand-rolled shell children.

The real task script runs inside a throwaway mise project with fake `ssh`, `docker` and `uname`
on PATH (no real containers). Each fake `docker exec` waits for the sibling target to start, so a
sequential implementation fails the handshake instead of passing by accident.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

_ANSI = re.compile(r"\x1b\[[0-9;]*m")  # CI=true makes mise color its labels

REPO = Path(__file__).resolve().parents[1]
SYNC = REPO / "tasks/container/sync"
FANOUT_LIB = REPO / "unix/home/.config/mise/lib/fanout/report.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("mise") is None or shutil.which("jq") is None,
    reason="needs mise and jq",
)

FAKE_DOCKER = """#!/bin/bash
# DOCKER_HOST set => pc, otherwise mac (`docker --context desktop-linux`).
case " $* " in
  *" container inspect "*)
    case " $* " in
      *" {{.Id}} "*) printf "%s\n" "fake-container-id-1"; exit 0 ;;
      *'(eq .Destination "/build")'*) cat "$FAKE_DIR/build-volume" 2>/dev/null || echo dotfiles-v2-build; exit 0 ;;
    esac
    [ -z "$FAKE_REQUIRE_ID" ] || case " $* " in *" fake-container-id-1"*) ;; *) exit 1 ;; esac
    if [ -n "${DOCKER_HOST:-}" ]; then cat "$FAKE_DIR/hostconfig-pc.json"; else cat "$FAKE_DIR/hostconfig-mac.json"; fi
    exit $? ;;
  *" exec "*) ;;
  *) exit 0 ;;
esac
t=mac
[ -n "${DOCKER_HOST:-}" ] && t=pc
other=pc
[ "$t" = pc ] && other=mac
# The floor preflight (`exec -i`) feeds the selected revision's mise config on stdin; read it like the guest does.
case " $* " in *" exec -i "*) cat >/dev/null ;; esac
echo "$*" | head -n1 >> "$FAKE_DIR/exec-$t"
echo $$ > "$FAKE_DIR/pid-$t"
: > "$FAKE_DIR/started-$t"
for _ in $(seq 1 100); do
	[ -e "$FAKE_DIR/started-$other" ] && break
	sleep 0.05
done
[ -e "$FAKE_DIR/started-$other" ] || { echo "no sibling started ($t)" >&2; exit 99; }
echo "stdout-$t"
echo "stderr-$t" >&2
if [ -e "$FAKE_DIR/hang" ]; then
	: > "$FAKE_DIR/hanging-$t"
	sleep 30
fi
rc_file="$FAKE_DIR/rc-$t"
[ -e "$rc_file" ] && exit "$(cat "$rc_file")"
exit 0
"""

FAKE_SSH = """#!/bin/bash
echo "$*" >> "$FAKE_DIR/ssh"
export HOME="$FAKE_DIR/pc-home"
if [[ -n ${DROP_PHASE:-} && "$4" == *"'$DROP_PHASE'" && ! -e "$FAKE_DIR/dropped" ]]; then
	touch "$FAKE_DIR/dropped"
	if [[ $DROP_PHASE == apply || ${LOSE_REPLY:-} == 1 ]]; then
		/bin/bash -c "$4" || exit 99
		echo "client_loop: send disconnect: Broken pipe" >&2
		exit 255
	fi
	echo "partial response"
	echo "kex_exchange_identification: Connection reset by peer" >&2
	exit 255
fi
exec /bin/bash -c "$4"
"""

FAKE_UNAME = """#!/bin/bash
if [ "$1" = -s ]; then
	[ -e "$FAKE_DIR/not-darwin" ] && echo Linux || echo Darwin
	exit 0
fi
for u in /usr/bin/uname /bin/uname; do [ -x "$u" ] && exec "$u" "$@"; done
exit 1
"""

STUB_SYNC_CLIENTS = """#!/usr/bin/env bash
#MISE description="stub"
#USAGE flag "--target <t>"
#USAGE flag "--host <h>"
exit 0
"""


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
        },
    )


def _exe(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o755)


def _guest_inspect(*, pc: bool) -> dict[str, Any]:
    """A running D46 guest as docker inspect records it (probed on pc and mac)."""
    binds = [
        {"Type": "bind", "Source": src, "Target": src, **extra}
        for src, extra in (
            ("/sys/kernel/tracing", {}),
            ("/sys/kernel/debug", {}),
            ("/sys/fs/bpf", {}),
            ("/sys/kernel/btf", {"ReadOnly": True}),
        )
    ]
    return {
        "Config": {"Labels": {}, "Hostname": "dotfiles-v2-test"},
        "HostConfig": {
            "ExtraHosts": ["dotfiles-v2-test:127.0.1.1"],
            "Runtime": "runc",
            "Privileged": True,
            "Init": True,
            "SecurityOpt": [
                "seccomp=unconfined",
                "apparmor=unconfined",
                "label=disable",
            ],
            "CapAdd": None,
            "CapDrop": None,
            "PidMode": "host",
            "IpcMode": "host",
            "NetworkMode": "host",
            "CgroupnsMode": "host",
            "Mounts": binds if pc else [],
            "Ulimits": [
                {"Name": name, "Soft": limit, "Hard": limit}
                for name, limit in (
                    ("core", -1),
                    ("memlock", -1),
                    ("nofile", 1048576),
                    ("rtprio", 99),
                )
            ],
        },
    }


class Rig:
    def __init__(self, tmp: Path, home: Path) -> None:
        self.dir = tmp / "fake"
        self.dir.mkdir()
        proj = tmp / "proj"
        proj.mkdir()
        (proj / "mise.toml").write_text("")
        _exe(proj / "mise-tasks/container/sync", SYNC.read_text())
        _exe(proj / "mise-tasks/hub/sync-clients", STUB_SYNC_CLIENTS)
        lib = proj / "unix/home/.config/mise/lib/fanout/report.sh"
        lib.parent.mkdir(parents=True)
        lib.write_text(FANOUT_LIB.read_text())
        policy_dir = proj / "docker/ubuntu"
        policy_dir.mkdir(parents=True)
        shutil.copyfile(
            REPO / "docker/ubuntu/host-equivalent.jq", policy_dir / "host-equivalent.jq"
        )
        for dependency in map(
            Path,
            (
                "tasks/lib/container-mise-rollback.sh",
                "tasks/lib/project-workspace.sh",
                "tasks/lib/shared-checkout.sh",
                "tasks/lib/guest-state.sh",
                "docker/ubuntu/guest-state.jq",
                "docker/ubuntu/guest-state.json",
                "docker/ubuntu/guest-ports.jq",
                "docker/ubuntu/guest-ports.json",
            ),
        ):
            (proj / dependency.parent).mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO / dependency, proj / dependency)
        for target in ("pc", "mac"):
            (self.dir / f"hostconfig-{target}.json").write_text(
                json.dumps(_guest_inspect(pc=target == "pc"))
            )
        _git("init", "-q", "-b", "main", cwd=proj)
        # mac leaf fetches/checks out inside $HOME/dev/containers/dotfiles-v2
        origin = tmp / "origin.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True
        )
        seed = tmp / "seed"
        seed.mkdir()
        _git("init", "-q", "-b", "main", cwd=seed)
        (seed / "f").write_text("x")
        self.seed = seed
        (seed / "docker/ubuntu").mkdir(parents=True)
        shutil.copyfile(
            policy_dir / "host-equivalent.jq", seed / "docker/ubuntu/host-equivalent.jq"
        )
        # The floor preflight reads the selected revision's mise config before the checkout moves (#1051).
        (seed / "unix/home/.config/mise").mkdir(parents=True)
        (seed / "unix/home/.config/mise/config.toml").write_text(
            'min_version = "2026.1.1"\n'
        )
        _git(
            "add",
            "f",
            "docker/ubuntu/host-equivalent.jq",
            "unix/home/.config/mise/config.toml",
            cwd=seed,
        )
        _git(
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-qm",
            "i",
            cwd=seed,
        )
        _git("push", "-q", str(origin), "main", cwd=seed)
        clone_parent = home / "dev/containers"
        clone_parent.mkdir(parents=True)
        subprocess.run(
            ["git", "clone", "-q", str(origin), str(clone_parent / "dotfiles-v2")],
            check=True,
            env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"},
        )
        shutil.copytree(clone_parent, self.dir / "pc-home/dev/containers")
        bin_dir = tmp / "bin"
        _exe(bin_dir / "docker", FAKE_DOCKER)
        _exe(bin_dir / "ssh", FAKE_SSH)
        _exe(bin_dir / "uname", FAKE_UNAME)
        self.proj = proj
        self.env = {
            **os.environ,
            "HOME": str(home),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_DIR": str(self.dir),
            "FAKE_REQUIRE_ID": "1",
            "MISE_TRUSTED_CONFIG_PATHS": str(proj),
            "MISE_YES": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }

    def popen(self, *extra: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [
                "mise",
                "-C",
                str(self.proj),
                "run",
                "container:sync",
                "--target",
                "all",
                "--ref",
                "main",
                *extra,
            ],
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )

    def run(self, *extra: str, target: str = "all") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "mise",
                "-C",
                str(self.proj),
                "run",
                "container:sync",
                "--target",
                target,
                "--ref",
                "main",
                *extra,
            ],
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    home = Path(os.environ["HOME"])
    return Rig(tmp_path, home)


def _combined(r: subprocess.CompletedProcess[str]) -> str:
    return r.stdout + r.stderr


@pytest.mark.parametrize("target", ["mac", "pc"])
@pytest.mark.parametrize("case", ["current", "destination", "shadow", "shadow-pin"])
def test_sync_private_refs(rig: Rig, target: str, case: str) -> None:
    home = Path(rig.env["HOME"]) if target == "mac" else rig.dir / "pc-home"
    repo = home / "dev/containers/dotfiles-v2"
    (rig.dir / ("started-pc" if target == "mac" else "started-mac")).touch()

    def resolve(ref: str) -> bytes:
        return subprocess.check_output(["git", "-C", repo, "rev-parse", ref]).strip()

    before = resolve("HEAD")
    if case != "destination":
        _git("checkout", "--detach", cwd=repo)
    author = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    _git(*author, "commit", "--allow-empty", "-qm", "private", cwd=repo)
    private = resolve("HEAD")
    if case.startswith("shadow"):
        _git("tag", "origin/main", cwd=repo)
    if case != "current":
        _git("checkout", "--detach", before.decode(), cwd=repo)
    args = ["--sha", private.decode()] if case == "shadow-pin" else []
    result = rig.run(*args, target=target)
    assert (result.returncode == 0) == (case == "shadow"), _combined(result)
    assert resolve("HEAD") == (private if case == "current" else before)
    assert resolve("refs/heads/main") == (private if case == "destination" else before)


@pytest.mark.parametrize("inspect_ok,expected_rc", [(True, 5), (False, 1)])
def test_policy_drift_requests_recreation_only_after_inspect_succeeds(
    rig: Rig, inspect_ok: bool, expected_rc: int
) -> None:
    config = rig.dir / "hostconfig-pc.json"
    if inspect_ok:
        hostconfig = json.loads(config.read_text())
        # Today's pre-D46 guests: unprivileged under a pinned profile.
        hostconfig["HostConfig"]["Privileged"] = False
        hostconfig["HostConfig"]["SecurityOpt"] = ["seccomp={}"]
        config.write_text(json.dumps(hostconfig))
    else:
        config.unlink()
    r = rig.run(target="pc")
    assert r.returncode == expected_rc, _combined(r)
    assert ("container:up --target pc" in r.stderr) == inspect_ok
    assert not (rig.dir / "exec-pc").exists()


@pytest.mark.parametrize("volume", ["", "other-build"])
def test_build_volume_drift_requests_recreation(rig: Rig, volume: str) -> None:
    """The sccache store must be the guest's own writable build volume."""
    (rig.dir / "build-volume").write_text(volume + "\n")
    r = rig.run(target="pc")
    assert r.returncode == 5, _combined(r)
    assert "not the writable dotfiles-v2-build volume" in r.stderr
    assert "container:up --target pc" in r.stderr
    assert not (rig.dir / "exec-pc").exists()


def test_sync_detects_namespace_drift_and_rejects_a_bad_reference(rig: Rig) -> None:
    inspect_path = rig.dir / "hostconfig-pc.json"
    container = json.loads(inspect_path.read_text())
    container["HostConfig"]["IpcMode"] = "private"
    inspect_path.write_text(json.dumps(container))
    drift = rig.run(target="pc")
    assert drift.returncode == 5 and "container:up --target pc" in drift.stderr
    # A working-tree policy that differs from the selected revision is refused.
    (rig.proj / "docker/ubuntu/host-equivalent.jq").write_text("def x: true;\n")
    invalid = rig.run(target="pc")
    assert invalid.returncode == 1 and "container:up" not in invalid.stderr
    assert "different guest runtime policy" in invalid.stderr
    assert not (rig.dir / "exec-pc").exists()


@pytest.mark.parametrize("target", ["pc", "mac"])
def test_sync_validates_selected_revision_before_checkout(
    rig: Rig, target: str
) -> None:
    accepted = subprocess.check_output(
        ["git", "-C", rig.seed, "rev-parse", "HEAD"], text=True
    ).strip()
    (rig.seed / "docker/ubuntu/host-equivalent.jq").write_text("def x: true;\n")
    _git("add", "docker/ubuntu/host-equivalent.jq", cwd=rig.seed)
    _git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-qm",
        "different policy",
        cwd=rig.seed,
    )
    _git("push", "-q", str(rig.seed.parent / "origin.git"), "main", cwd=rig.seed)
    rejected = rig.run(target=target)
    assert (
        rejected.returncode == 1 and "different guest runtime policy" in rejected.stderr
    )
    assert not (rig.dir / f"exec-{target}").exists()
    dest_home = Path(rig.env["HOME"]) if target == "mac" else rig.dir / "pc-home"
    checkout = dest_home / "dev/containers/dotfiles-v2"
    assert (
        subprocess.check_output(
            ["git", "-C", checkout, "rev-parse", "HEAD"], text=True
        ).strip()
        == accepted
    )
    unknown = rig.run("--sha", "f" * 40, target=target)
    assert unknown.returncode == 3 and "not on origin/main" in unknown.stderr
    (rig.dir / ("started-mac" if target == "pc" else "started-pc")).touch()
    pinned = rig.run("--sha", accepted, target=target)
    assert pinned.returncode == 0, _combined(pinned)


@pytest.mark.parametrize(
    ("phase", "lose_reply", "retry"),
    [
        ("resolve", False, True),
        ("resolve", True, False),
        ("show", True, True),
        ("apply", True, False),
    ],
)
def test_ssh_retry_never_repeats_checkout(
    rig: Rig, phase: str, lose_reply: bool, retry: bool
) -> None:
    (rig.dir / "started-mac").touch()
    rig.env["DROP_PHASE"] = phase
    rig.env["LOSE_REPLY"] = str(int(lose_reply))
    result = rig.run(target="pc")
    assert (result.returncode == 0) == retry, _combined(result)
    assert (
        "Broken pipe" if lose_reply else "Connection reset by peer"
    ) in result.stderr
    calls = (rig.dir / "ssh").read_text().splitlines()
    assert sum(line.endswith(f"'{phase}'") for line in calls) == (2 if retry else 1)
    assert "partial response" not in _combined(result)


@pytest.mark.parametrize("target", ["pc", "mac"])
def test_failed_policy_read_is_not_a_content_mismatch(rig: Rig, target: str) -> None:
    git = shutil.which("git")
    assert git
    _exe(
        rig.seed.parent / "bin/git",
        f"""#!/bin/bash
case " $* " in
  *" rev-parse --verify "*":docker/ubuntu/host-equivalent.jq "*)
    echo "fatal: unable to read object" >&2
    exit 128 ;;
esac
exec "{git}" "$@"
""",
    )
    result = rig.run(target=target)
    assert result.returncode == 1
    assert "fatal: unable to read object" in result.stderr
    assert "could not read" in result.stderr and "host-equivalent.jq" in result.stderr
    assert "rc=128" in result.stderr
    assert "different" not in result.stderr
    assert not (rig.dir / f"exec-{target}").exists()


@pytest.mark.parametrize("target", ["pc", "mac"])
def test_ancestry_timeout_is_not_a_bad_pin(rig: Rig, target: str) -> None:
    timeout = shutil.which("timeout")
    assert timeout
    _exe(
        rig.seed.parent / "bin/timeout",
        f"""#!/bin/bash
case " $* " in
  *" 30 git -C "*" merge-base --is-ancestor "*) exit 124 ;;
esac
exec "{timeout}" "$@"
""",
    )
    valid = subprocess.check_output(
        ["git", "-C", rig.seed, "rev-parse", "HEAD"], text=True
    ).strip()
    result = rig.run("--sha", valid, target=target)
    assert result.returncode == 1 and "ancestry check timed out" in result.stderr
    assert "not on origin" not in result.stderr
    assert not (rig.dir / f"exec-{target}").exists()


@pytest.mark.parametrize("target", ["pc", "mac"])
@pytest.mark.parametrize("rc", [5, 1], ids=["floor", "packages"])
def test_a_failed_preflight_leaves_the_checkout_unmoved(
    rig: Rig, target: str, rc: int
) -> None:
    # #1051: moving /workspace before the guest mise floor check left a newer floor under an older guest.
    dest_home = Path(rig.env["HOME"]) if target == "mac" else rig.dir / "pc-home"
    checkout = dest_home / "dev/containers/dotfiles-v2"
    before = subprocess.check_output(
        ["git", "-C", checkout, "rev-parse", "HEAD"], text=True
    ).strip()
    (rig.seed / "f").write_text("newer floor")
    _git("add", "f", cwd=rig.seed)
    _git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-qm",
        "newer",
        cwd=rig.seed,
    )
    _git("push", "-q", str(rig.seed.parent / "origin.git"), "main", cwd=rig.seed)
    (rig.dir / ("started-mac" if target == "pc" else "started-pc")).touch()
    (rig.dir / f"rc-{target}").write_text(str(rc))
    r = rig.run(target=target)
    assert r.returncode == rc, _combined(r)
    assert "/workspace was not moved" in r.stderr
    execs = (rig.dir / f"exec-{target}").read_text().splitlines()
    assert len(execs) == 1 and " exec -i " in f" {execs[0]}"
    after = subprocess.check_output(
        ["git", "-C", checkout, "rev-parse", "HEAD"], text=True
    ).strip()
    assert after == before


def test_all_runs_both_targets_concurrently_with_native_grouped_output(
    rig: Rig,
) -> None:
    r = rig.run("--host", "pc")
    assert r.returncode == 0, _combined(r)
    out = _combined(r)
    # native keep-order labels every leaf line; the hand-rolled version printed unlabeled logs
    assert "[container:sync --target pc" in out
    assert "[container:sync --target mac" in out
    pc_idx = [
        i
        for i, ln in enumerate(out.splitlines())
        if "--target pc" in ln and "stdout-pc" in ln
    ]
    mac_idx = [
        i
        for i, ln in enumerate(out.splitlines())
        if "--target mac" in ln and "stdout-mac" in ln
    ]
    assert pc_idx and mac_idx
    assert "=== container:sync [pc] (rc=0) ===" in out.splitlines()
    assert "=== container:sync [mac] (rc=0) ===" in out.splitlines()
    # no recursion: per target exactly the floor preflight (exec -i, before the checkout moves) then one main phase
    for t in ("pc", "mac"):
        execs = (rig.dir / f"exec-{t}").read_text().splitlines()
        assert [" exec -i " in f" {e}" for e in execs] == [True, False], execs


def test_each_targets_output_stays_grouped_in_label_order(rig: Rig) -> None:
    p = rig.popen()
    merged, _ = p.communicate(timeout=120)
    assert p.returncode == 0, merged
    lines = [
        ln
        for ln in _ANSI.sub("", merged).splitlines()
        if ln.startswith("[container:sync --target")
        and ("stdout-" in ln or "stderr-" in ln)
    ]
    labels = [ln.split("]", 1)[0].lstrip("[") for ln in lines]
    labels = [" ".join(lab.split()[:3]) for lab in labels]
    collapsed = [lab for i, lab in enumerate(labels) if i == 0 or lab != labels[i - 1]]
    assert collapsed == ["container:sync --target pc", "container:sync --target mac"], (
        labels
    )


def test_one_failing_target_still_runs_the_other_and_exits_nonzero(rig: Rig) -> None:
    (rig.dir / "rc-pc").write_text("7")
    r = rig.run()
    assert r.returncode == 1, _combined(r)
    out = _combined(r)
    assert "=== container:sync [pc] (rc=7) ===" in out.splitlines()
    assert "=== container:sync [mac] (rc=0) ===" in out.splitlines()
    assert "container:sync: failed (pc=7, mac=0)" in r.stderr
    assert (rig.dir / "exec-mac").exists()


def test_two_failing_siblings_report_each_code(rig: Rig) -> None:
    (rig.dir / "rc-pc").write_text("7")
    (rig.dir / "rc-mac").write_text("3")
    r = rig.run()
    assert r.returncode == 1
    out = _combined(r)
    assert "=== container:sync [pc] (rc=7) ===" in out.splitlines()
    assert "=== container:sync [mac] (rc=3) ===" in out.splitlines()
    assert "container:sync: failed (pc=7, mac=3)" in r.stderr


def test_unavailable_target_fails_closed_while_sibling_runs(rig: Rig) -> None:
    (rig.dir / "not-darwin").write_text("")
    (rig.dir / "started-mac").write_text(
        ""
    )  # mac never reaches docker; release the pc handshake
    r = rig.run()
    assert r.returncode == 1, _combined(r)
    out = _combined(r)
    assert "=== container:sync [pc] (rc=0) ===" in out.splitlines()
    assert "=== container:sync [mac] (rc=1) ===" in out.splitlines()
    assert "must run on macOS" in out


def _mise_clobbering_report(tmp_path: Path, after: str) -> None:
    """A `mise` wrapper that runs the real one, then damages the --report-file it was given."""
    real = shutil.which("mise")
    assert real
    _exe(
        tmp_path / "bin/mise",
        '#!/bin/bash\nrf=""\nprev=""\nfor a in "$@"; do\n'
        '  [ "$prev" = --report-file ] && rf="$a"\n  prev="$a"\ndone\n'
        f'{real} "$@"; rc=$?\n[ -n "$rf" ] && {{ {after}; }}\nexit $rc\n',
    )


def test_missing_report_fails_closed(rig: Rig, tmp_path: Path) -> None:
    _mise_clobbering_report(tmp_path, 'rm -f "$rf"')
    r = rig.run()
    assert r.returncode == 1, _combined(r)
    assert "missing or unparsable mise run report" in r.stderr
    assert "=== container:sync [pc] (rc=1) ===" in r.stdout.splitlines()


def test_unparsable_report_fails_closed(rig: Rig, tmp_path: Path) -> None:
    _mise_clobbering_report(tmp_path, 'echo "{not json" > "$rf"')
    r = rig.run()
    assert r.returncode == 1, _combined(r)
    assert "missing or unparsable mise run report" in r.stderr
    assert "=== container:sync [mac] (rc=1) ===" in r.stdout.splitlines()


def test_sigint_stops_both_children_and_exits_nonzero(rig: Rig) -> None:
    (rig.dir / "hang").write_text("")
    p = rig.popen()
    try:
        deadline = time.time() + 30
        while time.time() < deadline and not all(
            (rig.dir / f"hanging-{t}").exists() for t in ("pc", "mac")
        ):
            time.sleep(0.1)
        assert all((rig.dir / f"hanging-{t}").exists() for t in ("pc", "mac")), (
            "children never started"
        )
        os.killpg(p.pid, signal.SIGINT)
        out, _ = p.communicate(timeout=60)
        assert p.returncode not in (0, None), out
        assert "failed (pc=1, mac=1)" in out, out
        time.sleep(0.5)
        for t in ("pc", "mac"):
            pid = int((rig.dir / f"pid-{t}").read_text())
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)


def test_single_target_is_unchanged_and_never_dispatches(rig: Rig) -> None:
    # a lone target has no sibling, so the handshake would fail; give it one
    (rig.dir / "started-mac").write_text("")
    r = subprocess.run(
        [
            "mise",
            "-C",
            str(rig.proj),
            "run",
            "container:sync",
            "--target",
            "pc",
            "--ref",
            "main",
        ],
        env=rig.env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert r.returncode == 0, _combined(r)
    assert "=== container:sync" not in _combined(r)
    assert "[container:sync --target" not in _combined(r)
    assert (rig.dir / "exec-pc").exists()
    assert not (rig.dir / "exec-mac").exists()


def test_host_and_ref_are_forwarded_to_the_leaves(rig: Rig) -> None:
    r = rig.run("--host", "pcbox")
    assert r.returncode == 0, _combined(r)
    ssh_log = (rig.dir / "ssh").read_text()
    assert "pcbox" in ssh_log
    assert "bash -se -- 'main'" in ssh_log


def test_mise_rc_nonzero_with_clean_report_still_fails_and_says_why(
    rig: Rig, tmp_path: Path
) -> None:
    _mise_clobbering_report(tmp_path, "exit 5")
    r = rig.run()
    assert r.returncode == 1, _combined(r)
    assert "exited 5 although both leaves report passed" in r.stderr


def test_host_with_unsafe_characters_is_rejected(rig: Rig) -> None:
    r = rig.run("--host", "pc --target mac")
    assert r.returncode == 1, _combined(r)
    assert "invalid ssh host" in r.stderr
    assert not (rig.dir / "exec-pc").exists()


@pytest.mark.parametrize("pc", [True, False])
def test_sync_accepts_a_host_equivalent_guest_and_rejects_the_other_targets_binds(
    pc: bool,
) -> None:
    def check(record: dict[str, object], is_pc: bool) -> str:
        return subprocess.run(
            [
                "jq",
                "-L",
                str(REPO / "docker/ubuntu"),
                "-r",
                "--argjson",
                "is_pc",
                json.dumps(is_pc),
                'include "host-equivalent"; matches_development_container($is_pc)',
            ],
            input=json.dumps(record),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    assert check(_guest_inspect(pc=pc), pc) == "true"
    assert check(_guest_inspect(pc=pc), not pc) == "false"


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("HostConfig", "UTSMode", "host"),
        ("HostConfig", "ReadonlyRootfs", True),
        ("HostConfig", "PidsLimit", 100),
        ("HostConfig", "Memory", 1 << 30),
        ("HostConfig", "NanoCpus", 2_000_000_000),
        ("HostConfig", "CpusetCpus", "0-3"),
        ("HostConfig", "CgroupParent", "/custom"),
        ("HostConfig", "Sysctls", {"net.core.somaxconn": "1024"}),
        ("HostConfig", "Tmpfs", {"/run": ""}),
        ("HostConfig", "Runtime", "runsc"),
        ("HostConfig", "Binds", ["/sys:/sys"]),
        ("HostConfig", "Binds", ["/sys/kernel/debug:/sys/kernel/debug"]),
        ("HostConfig", "ExtraHosts", []),
        ("Config", "Hostname", "other-name"),
    ],
)
def test_runtime_predicate_rejects_drift_from_the_launch_defaults(
    section: str, key: str, value: object
) -> None:
    record = _guest_inspect(pc=True)
    record[section][key] = value
    out = subprocess.run(
        [
            "jq",
            "-L",
            str(REPO / "docker/ubuntu"),
            "-r",
            'include "host-equivalent"; matches_development_container(true)',
        ],
        input=json.dumps(record),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert out == "false", (key, value)


def test_runtime_predicate_rejects_an_exact_sys_mount() -> None:
    record = _guest_inspect(pc=True)
    record["HostConfig"]["Mounts"].append(
        {"Type": "bind", "Source": "/sys", "Target": "/sys"}
    )
    out = subprocess.run(
        [
            "jq",
            "-L",
            str(REPO / "docker/ubuntu"),
            "-r",
            'include "host-equivalent"; matches_development_container(true)',
        ],
        input=json.dumps(record),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert out == "false"


def test_profile_check_and_bootstrap_use_one_resolved_container_id(rig: Rig) -> None:
    # The fake refuses a HostConfig inspect by name (FAKE_REQUIRE_ID), so the check
    # must use the resolved ID, and the exec must target that same ID.
    rig.run(target="pc")  # the fake exec waits for a sibling, so only the call matters
    assert "fake-container-id-1" in (rig.dir / "exec-pc").read_text()
