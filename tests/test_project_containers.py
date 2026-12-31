"""Project guests (D39): container:up --project naming and mounts, and the guest gh token wrapper."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import runpy
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from test_container_up_preflight import (
    CONTAINER_UP,
    REPO_ROOT,
    _function_source,
    _harness,
    _pending,
    _records,
    _write_executable,
)

from mise_config_files import global_config

GH_WRAPPER = REPO_ROOT / "unix/home/.config/agent-secrets/bin/gh"
CONTAINER_DOWN = REPO_ROOT / "tasks/container/down"
LAUNCHER = REPO_ROOT / "unix/home/.local/bin/dotfiles-sanctioned"
# Split so secret scanners never see a token-shaped literal.
FAKE_TOKEN = "ghs" + "_" + "not-a-real-one"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux guest doctor")
@pytest.mark.parametrize("mode", ["port", "state", "binds", "ignored"])
def test_guest_check_distinguishes_missing_from_empty_lists(tmp_path: Path, mode: str):
    assets = tmp_path / "docker/ubuntu"
    assets.mkdir(parents=True)
    for name in ("guest-state.jq", "guest-ports.jq"):
        (assets / name).symlink_to(REPO_ROOT / "docker/ubuntu" / name)
    _write_executable(tmp_path / "findmnt", '#!/bin/bash\necho "${@: -1}"\n')
    _write_executable(tmp_path / "mise", "#!/bin/bash\necho '[]'\n")
    script = (REPO_ROOT / "unix/home/.config/mise/lib/guest-state-check.sh").read_text()
    check = script.replace("/etc/dotfiles-v2-guest/env.sh", "./env.sh")
    cmd = ["bash", "-c", check, "_", mode]
    env = {"DOTFILES_V2_ROOT": ".", "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    ports = {"guest": "proj-x", "udp": 2345, "proxy": 3456}
    state = {"guest": "proj-x"}
    jq = "jq --arg guest proj-x --arg home /host -f guest-state.jq guest-state.json"
    (assets / "guest-state.json").write_text(json.dumps([state]))
    deployed = json.loads(subprocess.check_output(jq.split(), cwd=assets))["env"]
    directory = deployed["DOTFILES_GUEST_STATE_DIR"]
    (tmp_path / "env.sh").write_text(
        f"export DOTFILES_GUEST_NAME=proj-x DOTFILES_GUEST_STATE_DIR={directory}\n"
    )

    def probe():
        (assets / "guest-ports.json").write_text(json.dumps([ports]))
        (assets / "guest-state.json").write_text(json.dumps([state]))
        return subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True)

    assert probe().returncode == 0
    if mode == "port":
        ports["tcp"] = {"PORT": 1234}
    elif mode == "state":
        state["state_dirs"] = {"DATA": "db"}
    else:
        state["home_binds"] = ["store"]
    stale = probe()
    assert stale.returncode == 1 and b"container:project-up" in stale.stderr


@pytest.mark.skipif(sys.platform != "linux", reason="Linux guest doctor")
@pytest.mark.parametrize("name", ["dirs", "ignored", "port"])
def test_guest_state_checks_skip_only_in_the_push_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """The launcher drops the guest's variables: the hook's repo scope must skip, a full run must stay red (#1853)."""
    assets, home, state = (tmp_path / d for d in ("docker/ubuntu", "home", "state"))
    lib = home / ".config/mise/lib"
    for directory in (assets, lib, state / "db", tmp_path / "store"):
        directory.mkdir(parents=True)
    source = REPO_ROOT / "docker/ubuntu"
    (assets / "guest-ports.jq").symlink_to(source / "guest-ports.jq")
    renderer = (source / "guest-state.jq").read_text()
    (assets / "guest-state.jq").write_text(
        renderer.replace("/home/dev/.local/state/guest-state", str(state))
    )
    ports = {"guest": "proj-x", "udp": 2345, "proxy": 3456, "tcp": {"PORT": 1234}}
    entry = {"guest": "proj-x", "home_binds": ["store"], "state_dirs": {"DATA": "db"}}
    (assets / "guest-ports.json").write_text(json.dumps([ports]))
    (assets / "guest-state.json").write_text(json.dumps([entry]))
    render = ["jq", "--arg", "guest", "proj-x", "--arg", "home", str(tmp_path)]
    render += ["--argjson", "ports", json.dumps(ports)]
    render += ["-f", "guest-state.jq", "guest-state.json"]
    session = json.loads(subprocess.check_output(render, cwd=assets))["env"]
    env_file = tmp_path / "env.sh"
    env_file.write_text("".join(f"export {k}='{v}'\n" for k, v in session.items()))
    _write_executable(tmp_path / "findmnt", '#!/bin/bash\necho "${@: -1}"\n')
    _write_executable(
        tmp_path / "mise", '#!/bin/bash\necho "$MISE_IGNORED_CONFIG_PATHS"\n'
    )
    config = REPO_ROOT / "unix/home/.config/mise"
    etc = "/etc/dotfiles-v2-guest/env.sh"
    check = (config / "lib/guest-state-check.sh").read_text()
    for table in ("tcp", "tcp6"):  # no listeners: not this machine's socket tables
        (tmp_path / table).touch()
    check = check.replace(etc, str(env_file)).replace("/proc/net", str(tmp_path))
    (lib / "guest-state-check.sh").write_text(check)
    checks = global_config(config)["doctor"]["checks"]
    run = checks[f"guest-state-{name}"]["run"].replace(etc, str(env_file))

    for key, value in session.items():
        monkeypatch.setenv(key, value)
    build_env = runpy.run_path(str(LAUNCHER))["build_env"]
    hook = build_env(tmp_path / "export", "/x/mise", tmp_path / "worktree", home)
    assert not {"DOTFILES_GUEST_NAME", "DATA", "PORT"} & hook.keys()
    fixture = {
        "HOME": str(home),
        "DOTFILES_V2_ROOT": str(tmp_path),
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
    }

    def doctor(env: dict[str, str]) -> tuple[int, str]:
        proc = subprocess.run(
            ["sh", "-c", run], env=env | fixture, capture_output=True, text=True
        )
        return proc.returncode, proc.stdout + proc.stderr

    skip = "SKIP: live guest check (DOTFILES_DOCTOR_SCOPE=repo)\n"
    assert doctor(hook | {"DOTFILES_DOCTOR_SCOPE": "repo"}) == (0, skip)
    rc, out = doctor(hook)
    assert rc == 1 and "SKIP" not in out
    rc, out = doctor(session)
    assert rc == 0 and "SKIP" not in out, out


@pytest.mark.parametrize("stall", ["where", "list", "add", "start", "none"])
def test_guest_daemons_bounds_startup(tmp_path: Path, stall: str) -> None:
    for tool in ("mise", "pitchfork"):
        _write_executable(
            tmp_path / tool,
            '#!/bin/sh\necho "$*" >>calls\n'
            'if [ "$1" = start ]; then trap "" TERM; fi\n'
            'case " $* " in *" $STALL "*) sleep 3; echo overdue;; esac\n',
        )
    (tmp_path / "config").touch()
    proc = subprocess.run(
        [REPO_ROOT / "docker/ubuntu/guest-daemons", "1"],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "DOTFILES_GUEST_DAEMONS": "config|.|demo",
            "DOTFILES_GUEST_TOOLS": "demo",
            "STALL": stall,
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert ("start" if stall == "none" else stall) in (tmp_path / "calls").read_text()
    assert proc.returncode in ((0,) if stall == "none" else (124, 137)), proc.stderr
    assert "overdue" not in proc.stdout


@pytest.mark.parametrize("field", ["guest", "udp", "proxy"])
def test_guest_port_doctor_rejects_collisions(field: str) -> None:
    assets = REPO_ROOT / "docker/ubuntu"
    ledger = json.loads((assets / "guest-ports.json").read_text())
    ledger[1][field] = ledger[0][field]
    result = subprocess.run(
        ["jq", "-e", "--arg", "guest", "", "-f", str(assets / "guest-ports.jq")],
        input=json.dumps(ledger),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "conflicting Tailscale guest port reservations" in result.stderr


@pytest.mark.parametrize(
    "start", ["absent", "existing", "same", "detached", "moved", "locked", "partial"]
)
def test_failed_upgrade_restores_workspace_refs(tmp_path: Path, start: str) -> None:
    script = "\n".join(
        [
            "set -euo pipefail",
            'project_workspace_git() { git -c core.hooksPath=/dev/null "$@"; }',
            *map(
                _function_source,
                ["workspace_target_tip", "remember_workspace", "restore_workspace"],
            ),
            """
            git init -q -b original
            git config user.name fixture
            git config user.email fixture@example.invalid
            git commit -qm original --allow-empty
            before=$(git rev-parse HEAD)
            git checkout -qb upstream
            git commit -qm upgrade --allow-empty
            upgrade=$(git rev-parse HEAD)
            git checkout -q original
            ref=release
            case "$1" in
                existing) git branch release "$before" ;;
                same) git checkout -qb release ;;
                detached) git checkout -q --detach ;;
            esac
            old_head=$(git rev-parse --symbolic-full-name HEAD)
            workspace_sha=$upgrade
            remember_workspace fixture
            if [[ $1 == partial ]]; then
                touch partial-file
                if restore_workspace; then exit 1; fi
                [[ -f partial-file ]]
                exit
            fi
            if [[ $1 == locked ]]; then
                touch .git/index.lock
                if git checkout -q -B release "$upgrade"; then exit 1; fi
                restore_workspace
                [[ -f .git/index.lock && $(git rev-parse HEAD) == "$before" ]]
                exit
            fi
            git checkout -q -B release "$upgrade"
            if [[ $1 == moved ]]; then
                git commit -qm unexpected --allow-empty
                moved=$(git rev-parse HEAD)
                if restore_workspace; then exit 1; fi
                [[ $(git rev-parse refs/heads/release) == "$moved" ]]
            else
                restore_workspace
                [[ $(git rev-parse HEAD) == "$before" ]]
                [[ $(git rev-parse --symbolic-full-name HEAD) == "$old_head" ]]
                case "$1" in
                    existing|same) [[ $(git rev-parse refs/heads/release) == "$before" ]] ;;
                    *) if git show-ref --verify --quiet refs/heads/release; then exit 1; fi ;;
                esac
            fi
            """,
        ]
    )
    subprocess.run(
        ["bash", "-c", script, "fixture", start],
        cwd=tmp_path,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        check=True,
    )


def _run_up(env: dict[str, str], **usage: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash", str(CONTAINER_UP)],
        cwd=REPO_ROOT,
        env={**env, **{f"usage_{k}": v for k, v in usage.items()}},
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.mark.parametrize("task", ["up", "sync"])
def test_failed_branch_lookup_stops_before_docker(tmp_path: Path, task: str) -> None:
    env, log = _harness(tmp_path)
    tools = Path(env["PATH"].split(":", 1)[0])
    _write_executable(
        tools / "git",
        '#!/bin/sh\ncase "$*" in *"--abbrev-ref HEAD") echo main; exit 9 ;; esac\n'
        'exec /usr/bin/git "$@"\n',
    )
    env.pop("usage_ref", None)
    result = subprocess.run(
        ["bash", str(REPO_ROOT / "tasks/container" / task)],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "could not determine checkout branch" in result.stderr
    assert not log.exists() or not log.read_text()


def test_project_sync_refuses_foreign_guest_before_workspace_access(
    tmp_path: Path,
) -> None:
    env, log = _harness(tmp_path)
    tools = Path(env["PATH"].split(":", 1)[0])
    _write_executable(
        tools / "docker",
        '#!/bin/sh\nprintf "%s\\n" "$*" >>"$DOCKER_LOG"\n'
        'case "$*" in\n'
        '  "info --format "*) echo daemon ;;\n'
        f'  *".State.Status"*) echo "{"1" * 64}|sha256:{"2" * 64}|running" ;;\n'
        '  *"io.dotfiles-v2.project"*) echo ray-manaloto/other ;;\n'
        "  *) exit 99 ;;\nesac\n",
    )
    result = subprocess.run(
        ["bash", str(REPO_ROOT / "tasks/container/sync")],
        cwd=REPO_ROOT,
        env={**env, "usage_project": "ray-manaloto/Cpp-Core"},
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1
    assert "proj-cpp-core exists but is not labelled" in result.stderr
    assert "pause " not in log.read_text()
    assert " exec " not in log.read_text()


def test_a_sync_started_by_a_rebuild_locks_in_the_rebuilds_name(tmp_path: Path) -> None:
    env, _log = _harness(tmp_path)
    ssh_log = _with_ssh_log(env, tmp_path)
    tools = Path(env["PATH"].split(":", 1)[0])
    _write_executable(
        tools / "docker",
        '#!/bin/sh\ncase "$*" in "info --format "*) echo daemon ;; *) exit 99 ;; esac\n',
    )
    for task, extra in (
        ("container:sync", {}),
        ("container:up", {"DOTFILES_PROJECT_LOCK_TASK": "container:up"}),
    ):
        ssh_log.write_text("")
        subprocess.run(
            ["bash", str(REPO_ROOT / "tasks/container/sync")],
            cwd=REPO_ROOT,
            env={**env, **extra, "usage_project": "ray-manaloto/Cpp-Core"},
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )
        assert f"{task} pid " in ssh_log.read_text()


def _with_ssh_log(env: dict[str, str], tmp_path: Path) -> Path:
    ssh_log = tmp_path / "ssh.log"
    tools = Path(env["PATH"].split(":", 1)[0])
    _write_executable(
        tools / "ssh",
        """#!/bin/sh
printf '%s\\n' "$*" >>"$SSH_LOG"
case "$*" in
  *project-locks*) echo LOCKED; cat >/dev/null ;;
  *agents:register*) printf '%s' "$KEYS" ;;
  *'printf "%s" "$HOME"'*) printf '/tmp/pc-home' ;;
  *'--get dotfiles-v2.project'*) printf '%s\\n' "${CHECKOUT_OWNER:-<new>}" ;;
esac
exit 0
""",
    )
    env["SSH_LOG"] = str(ssh_log)
    return ssh_log


def _with_volume_stub(env: dict[str, str], volume_label: str = "") -> None:
    """Answer `volume inspect` / `volume create` ahead of the shared docker stub.

    With no label every project volume is absent and gets created; with a label every
    one already exists and carries it.
    """
    tools = Path(env["PATH"].split(":", 1)[0])
    (tools / "docker").rename(tools / "docker-harness")
    _write_executable(
        tools / "docker",
        """#!/bin/sh
case "$*" in
  *'volume inspect'*)
    for vol; do :; done
    if [ -n "${VOL_LABEL:-}" ]; then label="$VOL_LABEL"
    elif label="$(sed -n "s|^$vol ||p" "$VOL_CREATED" 2>/dev/null)" && [ -n "$label" ]; then :
    else exit 1; fi
    case "$*" in *'.Driver'*'.Options'*) printf '%s|%s|%s\\n' "${VOL_DRIVER:-local}" "${VOL_OPTIONS:-default}" "$label" ;; esac
    exit 0 ;;
  *'volume create'*)
    printf '%s\\t%s\\n' "${DOCKER_HOST:-desktop}" "$*" >>"$DOCKER_LOG"
    for vol; do :; done
    printf '%s %s\\n' "$vol" "${4#io.dotfiles-v2.project=}" >>"$VOL_CREATED"
    exit 0 ;;
esac
exec "${0%/*}/docker-harness" "$@"
""",
    )
    env["VOL_LABEL"] = volume_label
    env["VOL_CREATED"] = str(tools / "volumes-created")


def test_project_guest_gets_its_own_name_volumes_registration_and_tag(
    tmp_path: Path,
) -> None:
    env, log = _harness(tmp_path)
    ssh_log = _with_ssh_log(env, tmp_path)
    _with_volume_stub(env)
    result = _run_up(env, target="pc", project="ray-manaloto/Cpp-Core")

    # The docker stub stops at `run -d`, before any state changes.
    assert result.returncode != 0
    pc = [args for host, args in _records(log) if host == "ssh://pc"]
    build = next(args for args in pc if "buildx build" in args)
    launch = next(args for args in pc if args.startswith("create --init"))
    name = "proj-cpp-core"
    assert "-t dotfiles-v2:proj-cpp-core " in build
    assert f"--name {name} " in launch
    assert f"--hostname {name}-pc " in launch
    assert "-e container=docker" in launch
    assert "-e DOTFILES_TS_UDP_PORT=41702" in launch
    assert "-e DOTFILES_TS_PROXY_PORT=10552" in launch
    # D46: project guests get the same host-equivalent flags as dotfiles-v2 on pc.
    assert launch.startswith(
        "create --init -e container=docker --privileged"
        " --security-opt seccomp=unconfined --security-opt apparmor=unconfined"
        " --pid host --ipc host --network host --cgroupns host"
        " --ulimit memlock=-1 --ulimit nofile=1048576 --ulimit core=-1 --ulimit rtprio=99"
        " --mount type=bind,src=/sys/kernel/tracing,dst=/sys/kernel/tracing"
        " --mount type=bind,src=/sys/kernel/debug,dst=/sys/kernel/debug"
        " --mount type=bind,src=/sys/fs/bpf,dst=/sys/fs/bpf"
        " --mount type=bind,src=/sys/kernel/btf,dst=/sys/kernel/btf,readonly "
    ), launch

    def mount(suffix: str, destination: str) -> str:
        return (
            f"--mount type=volume,src={name}-{suffix},dst={destination},"
            "volume-driver=local,volume-opt=dotfiles-v2.require-existing=true"
        )

    assert mount("project", "/project") in launch
    # One spelling everywhere: the lease is gh-cpp-core, so the slug is lowercased.
    assert "--label io.dotfiles-v2.project=ray-manaloto/cpp-core" in launch
    created = [args for args in pc if "volume create" in args]
    for vol in (
        "workspace",
        "build",
        "board",
        "claude",
        "codex",
        "opencode",
        "zcode",
        "tailscale",
        "project",
        "agy",
    ):
        assert (
            f"volume create --label io.dotfiles-v2.project=ray-manaloto/cpp-core {name}-{vol}"
            in created
        )
    # Volumes and ownership are settled before the image build.
    assert pc.index(created[-1]) < pc.index(build)
    for vol, dst in (
        ("claude", "/home/dev/.claude"),
        ("codex", "/home/dev/.codex"),
        ("tailscale", "/home/dev/.local/state/tailscale"),
        ("build", "/build"),
    ):
        assert mount(vol, dst) in launch
    assert (
        mount("agy", "/home/dev/.gemini/antigravity-cli") + ",volume-nocopy" in launch
    )
    # D324 removed the #462 opt-out flag so project containers receive the host agy seed.
    assert "DOTFILES_AGY_GUEST_LOGIN" not in launch
    # The guest's dotfiles-v2 checkout is its own volume, filled by a throwaway container, never a
    # host checkout the guest could write.
    assert mount("workspace", "/workspace") in launch
    assert "/tmp/pc-home/dev/containers" not in launch
    # The candidate stub returns no ID. Fail before touching its workspace.
    assert not any(
        "run --rm" in a and mount("workspace", "/workspace") in a for a in pc
    )
    assert "dotfiles-v2-" not in launch.replace("dotfiles-v2:", "")
    ssh_calls = ssh_log.read_text(encoding="utf-8")
    assert f"agents:register '{name}' 'ray-manaloto/cpp-core'" in ssh_calls
    assert "dotfiles-v2.project" not in ssh_calls
    lock = ".local/state/dotfiles-v2/project-locks/fixture-daemon/proj-cpp-core"
    assert f"'{lock}'" in ssh_calls
    assert "dotfiles-v2/.git" not in ssh_calls
    state = Path(env["XDG_STATE_HOME"]) / "dotfiles-v2/inventory"
    assert not (state / f"buildx-{name}.metadata.json").exists()
    assert not list(state.glob(".buildx-pc.metadata.*"))
    assert not (state / "buildx-pc.metadata.json").exists()


def test_default_run_is_still_the_dotfiles_v2_container(tmp_path: Path) -> None:
    env, log = _harness(tmp_path)
    ssh_log = _with_ssh_log(env, tmp_path)
    result = _run_up(env, target="pc")

    assert result.returncode != 0
    pc = [args for host, args in _records(log) if host == "ssh://pc"]
    build = next(args for args in pc if "buildx build" in args)
    launch = next(args for args in pc if "run -d" in args)
    assert "-t dotfiles-v2:dev " in build
    assert "--name dotfiles-v2 " in launch
    assert "/project" not in launch
    assert "io.dotfiles-v2.project" not in launch
    assert (
        "agents:register 'dotfiles-v2' 'ray-manaloto/dotfiles-v2'"
        in ssh_log.read_text(encoding="utf-8")
    )
    assert "project-locks/fixture-daemon/dotfiles-v2.flock" in ssh_log.read_text()
    state = Path(env["XDG_STATE_HOME"]) / "dotfiles-v2/inventory"
    assert not (state / "buildx-pc.metadata.json").exists()


def test_project_candidate_with_unexpected_mounts_is_rejected(tmp_path: Path) -> None:
    env, log = _harness(tmp_path)
    _with_ssh_log(env, tmp_path)
    _with_volume_stub(env)
    tools = tmp_path / "bin"
    (tools / "docker").rename(tools / "docker-volumes")
    _write_executable(
        tools / "docker",
        """#!/bin/sh
case "$1 $2" in
  'create --init') printf '%064d\\n' 1; exit 0 ;;
  'container inspect') if [ "$4" = '{{json .Mounts}}' ]; then echo '[]'; exit 0; fi ;;
esac
exec "${0%/*}/docker-volumes" "$@"
""",
    )
    result = _run_up(env, target="pc", project="ray-manaloto/Cpp-Core")
    assert result.returncode and "unexpected persistent mounts" in result.stderr
    assert not any(
        "workspace-helper" in cmd or cmd.startswith("start ")
        for _, cmd in _records(log)
    )


@pytest.mark.parametrize(
    ("usage", "message"),
    [
        ({"target": "mac", "project": "ray-manaloto/r"}, "pc only"),
        ({"target": "all", "project": "ray-manaloto/r"}, "pc only"),
        ({"target": "pc", "project": "not-a-slug"}, "must be ray-manaloto/<repo>"),
        (
            {"target": "pc", "project": "ray-manaloto/r;x"},
            "must be ray-manaloto/<repo>",
        ),
        # The lease would mint a token for ray-manaloto/cpp-core: other owners are refused.
        (
            {"target": "pc", "project": "someone-else/cpp-core"},
            "must be ray-manaloto/<repo>",
        ),
        # foo_bar and foo.bar would share proj-foo-bar with foo-bar.
        (
            {"target": "pc", "project": "ray-manaloto/foo_bar"},
            "must be ray-manaloto/<repo>",
        ),
        (
            {"target": "pc", "project": "ray-manaloto/foo.bar"},
            "must be ray-manaloto/<repo>",
        ),
        ({"target": "pc", "project": "ray-manaloto/" + "x" * 60}, "too long"),
        (
            {"target": "pc", "project": "ray-manaloto/dotfiles-v2"},
            "is the dotfiles-v2 container",
        ),
    ],
)
def test_project_flag_is_validated_before_any_build(
    tmp_path: Path, usage: dict[str, str], message: str
) -> None:
    env, log = _harness(tmp_path)
    result = _run_up(env, **usage)
    assert result.returncode == 1
    assert message in result.stderr
    assert not log.exists() or not log.read_text(encoding="utf-8")


def test_container_down_refuses_without_yes_and_never_targets_dotfiles_v2(
    tmp_path: Path,
) -> None:
    base = {**os.environ, "PATH": f"{tmp_path}:{os.defpath}"}
    _write_executable(
        tmp_path / "docker", "#!/bin/sh\necho docker-called >&2\nexit 9\n"
    )
    _write_executable(
        tmp_path / "ssh",
        '#!/bin/sh\ncase "$*" in *project-locks*) echo LOCKED; cat >/dev/null; exit 0 ;; esac\necho ssh-called >&2\nexit 9\n',
    )
    no_yes = subprocess.run(
        ["/bin/bash", str(CONTAINER_DOWN)],
        env={**base, "usage_project": "ray-manaloto/r"},
        text=True,
        capture_output=True,
        check=False,
    )
    assert no_yes.returncode == 1
    assert "pass --yes" in no_yes.stderr
    assert "called" not in no_yes.stderr
    bad = subprocess.run(
        ["/bin/bash", str(CONTAINER_DOWN)],
        env={**base, "usage_project": "../x", "usage_yes": "true"},
        text=True,
        capture_output=True,
        check=False,
    )
    assert bad.returncode == 1
    assert "called" not in bad.stderr


def test_container_down_refuses_an_unlabelled_or_foreign_container(
    tmp_path: Path,
) -> None:
    for label, expect in (
        ("", "has no io.dotfiles-v2.project label"),
        ("ray-manaloto/other", "belongs to ray-manaloto/other"),
    ):
        _write_executable(
            tmp_path / "docker",
            f"""#!/bin/sh
case "$*" in
  info*) echo fixture-daemon ;;
  *'container ls'*) printf 'abc123\\n' ;;
  *'container inspect --format'*) printf '%s\\n' '{label or "<no value>"}' ;;
  *) echo docker-mutated >&2; exit 9 ;;
esac
""",
        )
        _write_executable(
            tmp_path / "ssh",
            '#!/bin/sh\ncase "$*" in *project-locks*) echo LOCKED; cat >/dev/null; exit 0 ;; esac\necho ssh-called >&2\nexit 9\n',
        )
        res = subprocess.run(
            ["/bin/bash", str(CONTAINER_DOWN)],
            env={
                **os.environ,
                "PATH": f"{tmp_path}:{os.defpath}",
                "usage_project": "ray-manaloto/r",
                "usage_yes": "true",
            },
            text=True,
            capture_output=True,
            check=False,
        )
        assert res.returncode == 1
        assert expect in res.stderr
        assert "mutated" not in res.stderr
        assert "ssh-called" not in res.stderr


def _install_test_gh(destination: Path, tmp_path: Path) -> None:
    # Namespace both default mounts so a guest running pytest cannot supply real credentials.
    source = GH_WRAPPER.read_text().replace(
        "/run/agent-secrets", str(tmp_path / "default-run")
    )
    source = source.replace(
        "/Volumes/My Shared Files/agent-secrets", str(tmp_path / "default-vm")
    )
    _write_executable(destination, source)


def _wrapper_env(tmp_path: Path, secrets: Path | None) -> tuple[dict[str, str], Path]:
    real = tmp_path / "real"
    real.mkdir()
    out = tmp_path / "seen"
    _write_executable(
        real / "gh",
        f"""#!/bin/sh
{{ printf 'token=%s\\n' "${{GH_TOKEN:-<unset>}}"; printf 'github=%s\\n' "${{GITHUB_TOKEN:-<unset>}}"; printf 'argv=%s\\n' "$*"; }} >"{out}"
""",
    )
    _write_executable(
        real / "mise",
        f'''#!/bin/sh
[ "$*" = "-C $HOME which --tool github-cli gh" ] || exit 1
printf '%s\\n' "{real}/gh"
''',
    )
    wrapper_dir = tmp_path / "wrap"
    wrapper_dir.mkdir()
    _install_test_gh(wrapper_dir / "gh", tmp_path)
    env = {
        "PATH": f"{wrapper_dir}:{wrapper_dir}/.:{real}:{os.defpath}",
        "HOME": str(tmp_path),
        "GITHUB_TOKEN": "stale" + "-value",
    }
    if secrets is not None:
        env["AGENT_SECRETS_DIR"] = str(secrets)
    return env, out


def _seen(out: Path) -> dict[str, str]:
    return dict(
        line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines()
    )


def test_guest_lease_doctor_checks_the_pinned_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = runpy.run_path(str(REPO_ROOT / "tasks/doctor/guest-gh-lease-readers"))[
        "PROBE"
    ]
    home = tmp_path / "unix/home"
    wrapper = home / ".config/agent-secrets/bin/gh"
    wrapper.parent.mkdir(parents=True)
    config = home / ".config/mise/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('"github:ray-manaloto/shipkit" = { version = "0.1.3" }\n')
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

    def inspect() -> str:
        return subprocess.check_output(
            ["sh", "-c", probe, "sh", str(tmp_path)],
            env={
                **os.environ,
                "HOME": str(home),
                "PATH": f"{wrapper.parent}:{os.defpath}",
            },
            text=True,
        ).split()[-1]

    def pin(*paths: Path) -> None:
        subprocess.run(["git", "add", *paths], cwd=tmp_path, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.org",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=/dev/null",
                "commit",
                "-qm",
                "fixture",
            ],
            cwd=tmp_path,
            check=True,
        )

    for filename, expected in [("gh-token", "raw-only"), ("gh-token.env", "keyed")]:
        wrapper.touch(mode=0o755)
        wrapper.write_text(f'_as_file="${{_as_dir}}/{filename}"\n')
        pin(wrapper, config)
        assert inspect() == expected
    # Run the Tart command locally with a disposable HOME and credential files.
    state = home / ".local/state/agent-secrets/dotfiles-v2-macos"
    state.mkdir(parents=True)
    (state / "repo").touch()
    (home / "dev").mkdir()
    (home / "dev/dotfiles-v2").symlink_to(tmp_path)
    creds = home / ".gemini/antigravity-cli"
    creds.mkdir(parents=True)
    for name in ("antigravity-oauth-token", ".agy-seed.sha256"):
        (creds / name).write_text("fixture")

    def snapshot():
        return {
            p.name: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino)
            for p in creds.iterdir()
        }

    before = snapshot()
    profile_dir = home / ".config/dotfiles-v2"
    profile_dir.mkdir()
    profile = profile_dir / "vm-env.sh"
    shutil.copyfile(REPO_ROOT / "unix/home/.config/mise/assets/vm/vm-env.sh", profile)
    (home / ".bash_profile").write_text(
        '[ -r "${HOME}/.config/dotfiles-v2/vm-env.sh" ] && . "${HOME}/.config/dotfiles-v2/vm-env.sh"\n'
    )
    (wrapper.parent.parent / "env.sh").write_text(
        f'echo seeded > "{creds}/antigravity-oauth-token"\n'
    )
    _write_executable(
        tmp_path / "tart",
        """#!/bin/sh
test "$1" = exec && test "$2" = dotfiles-v2-macos && test "$3" = /bin/sh && test "$4" = -c || exit 1
shift 2
exec "$@"
""",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.defpath}")
    doctor = runpy.run_path(str(REPO_ROOT / "tasks/doctor/guest-gh-lease-readers"))
    assert [reader for _, reader in doctor["inspect_host"]("mac")] == ["keyed"]
    profile.write_text("exit 0\n")
    assert [reader for _, reader in doctor["inspect_host"]("mac")] == ["unknown"]
    assert snapshot() == before

    config.write_text('"github:ray-manaloto/shipkit" = { version = "0.1.9" }\n')
    land = home / ".config/fnox/land"
    land.mkdir(parents=True)
    profiles = [land / name for name in ("guest-linux.toml", "guest-vm.toml")]
    for guest in profiles:
        guest.write_text(
            'import = ["guest-proxy.toml"]\nfile = "/fixture/gh-token.env"\n'
        )
    proxy = land / "guest-proxy.toml"
    rules = '[proxy]\negress = "strict"\n'
    proxy.write_text(rules)
    pin(config, *profiles, proxy)
    assert inspect() == "keyed"
    proxy.write_text("[proxy]\n")
    assert inspect() == "unknown"
    proxy.unlink()
    assert inspect() == "unknown"
    proxy.write_text(rules)
    assert inspect() == "keyed"

    wrapper.chmod(0o644)
    assert inspect() == "unknown"
    wrapper.chmod(0o755)
    wrapper.write_text("different from the pinned wrapper\n")
    assert inspect() == "unknown"


def test_lease_writer_rollout_and_rotation(tmp_path: Path) -> None:
    state = tmp_path / "state"
    guest = state / "proj-fixture"
    guest.mkdir(parents=True)
    (guest / "repo").write_text("ray-manaloto/fixture\n")
    (state / ".ray-manaloto-agents-bot-id").write_text("123\n")
    config = tmp_path / "agents.toml"
    config.touch()
    _write_executable(
        tmp_path / "fnox",
        """#!/bin/sh
case " $* " in
  *" lease create gh-fixture "*)
    printf "export GH_TOKEN='%s'\\n" "$FIXTURE_VALUE"
    exit "$FIXTURE_STATUS" ;;
  *" get CLAUDE_CODE_OAUTH_TOKEN "* | *" get AGY_OAUTH_TOKEN_JSON "*) echo fixture; exit "${FIXTURE_CLAUDE_STATUS:-0}" ;;
  *" get PRIVATE_PATTERNS_TXT "*) echo fixture-pattern; exit 0 ;;
  *) exit 1 ;;
esac
""",
    )
    env = {
        "PATH": f"{tmp_path}:{os.defpath}",
        "HOME": str(tmp_path),
        "AGENTS_FNOX_CONFIG": str(config),
        "usage_state": str(state),
        "usage_force": "true",
        "FIXTURE_VALUE": FAKE_TOKEN,
        "FIXTURE_STATUS": "0",
    }
    writer = REPO_ROOT / "unix/home/.config/mise/tasks/agents/secrets-write"
    lease = guest / "gh-token"
    subprocess.run([writer], env=env, check=True)
    assert lease.read_text() == FAKE_TOKEN
    keyed = guest / "gh-token.env"
    assert keyed.read_text() == f"GH_TOKEN={FAKE_TOKEN}\n"
    for path in (lease, keyed):
        assert path.stat().st_mode & 0o777 == 0o600
    select = {
        **env,
        "usage_only": guest.name,
        "usage_github_only": "true",
        "FIXTURE_CLAUDE_STATUS": "1",
    }
    rotated = FAKE_TOKEN + "-rotated"
    with lease.open() as original:
        subprocess.run([writer], env={**select, "FIXTURE_VALUE": rotated}, check=True)
        assert original.read() == FAKE_TOKEN
    assert lease.read_text() == rotated
    assert keyed.read_text() == f"GH_TOKEN={rotated}\n"
    for value, status in [("", "0"), ("partial", "1")]:
        result = subprocess.run(
            [writer],
            env={**select, "FIXTURE_VALUE": value, "FIXTURE_STATUS": status},
            capture_output=True,
            check=False,
        )
        assert result.returncode != 0
        assert lease.read_text() == rotated
        assert keyed.read_text() == f"GH_TOKEN={rotated}\n"

    # Terminate the writer immediately after the first real rename.
    real_mv = shutil.which("mv", path=os.defpath)
    assert real_mv
    _write_executable(
        tmp_path / "mv",
        f'''#!/bin/sh
"{real_mv}" "$@" || exit 1
case "$4" in */gh-token.env) kill -KILL "$WRITER_PID" ;; esac
''',
    )
    result = subprocess.run(
        ["bash", "-c", 'export WRITER_PID=$$; exec "$1"', "test", str(writer)],
        env=env,
        check=False,
    )
    assert result.returncode == -signal.SIGKILL
    assert lease.read_text() == rotated
    reader_env, seen = _wrapper_env(tmp_path, guest)
    # Exercise the legacy reader's no-trailing-newline read, then the real keyed wrapper.
    subprocess.run(
        [
            "sh",
            "-c",
            'IFS= read -r GH_TOKEN < "$1" || test -n "$GH_TOKEN"; export GH_TOKEN; exec "$2" api user',
            "legacy-reader",
            str(lease),
            str(tmp_path / "real/gh"),
        ],
        env=reader_env,
        check=True,
    )
    assert _seen(seen)["token"] == rotated
    subprocess.run(["gh", "api", "user"], env=reader_env, check=True)
    assert _seen(seen)["token"] == FAKE_TOKEN
    # Kill before the first rename; the next rotation must reclaim the private temp.
    _write_executable(tmp_path / "mv", '#!/bin/sh\nkill -KILL "$WRITER_PID"\n')
    result = subprocess.run(
        ["bash", "-c", 'export WRITER_PID=$$; exec "$1"', "test", str(writer)],
        env=env,
        check=False,
    )
    assert result.returncode == -signal.SIGKILL
    assert list(guest.glob(".gh-token.env.??????"))
    assert lease.read_text() == rotated
    assert keyed.read_text() == f"GH_TOKEN={FAKE_TOKEN}\n"
    (tmp_path / "mv").unlink()
    repaired = FAKE_TOKEN + "-repaired"
    subprocess.run(
        [writer],
        env={**env, "usage_force": "false", "FIXTURE_VALUE": repaired},
        check=True,
    )
    assert not list(guest.glob(".gh-token.env.??????"))
    assert lease.read_text() == repaired
    assert keyed.read_text() == f"GH_TOKEN={repaired}\n"

    # A different state root writing to the same output must respect its lock.
    second = tmp_path / "second-state" / guest.name
    second.mkdir(parents=True)
    (second / "repo").write_text("ray-manaloto/fixture\n")
    descriptor = os.open(guest, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        with subprocess.Popen(
            [writer],
            env={**select, "usage_state": str(second.parent), "usage_out": str(state)},
        ) as contender:
            try:
                with pytest.raises(subprocess.TimeoutExpired):
                    contender.wait(timeout=0.5)
                assert lease.read_text() == repaired
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            assert contender.wait(timeout=10) == 0
    finally:
        os.close(descriptor)

    later = state / "proj-later"
    later.mkdir()
    (later / "repo").write_text("ray-manaloto/fixture\n")
    descriptor = os.open(guest, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        result = subprocess.run(
            [writer],
            env={**env, "FIXTURE_VALUE": rotated},
            text=True,
            capture_output=True,
            timeout=12,
            check=False,
        )
        assert result.returncode == 1
        assert f"{guest.name}: skipped" in result.stderr
        assert "1 written, 1 failed" in result.stderr
        assert lease.read_text() == FAKE_TOKEN
        assert keyed.read_text() == f"GH_TOKEN={FAKE_TOKEN}\n"
        assert (later / "gh-token").read_text() == rotated
        assert (later / "gh-token.env").read_text() == f"GH_TOKEN={rotated}\n"
    finally:
        os.close(descriptor)


def test_lease_writer_lock_survives_a_long_lived_fnox_child(tmp_path: Path) -> None:
    """A daemon fnox starts on demand must not inherit the writer's lock fds 8/9 (pc outages 2026-12-06).

    fnox's on-demand `daemon serve` detaches with setsid and nulls stdio but keeps every other inherited fd.
    The fake fnox starts that child on every call, whatever its flags, so this proves the fd-closing layer;
    the argv log proves the writer also asks fnox not to use the daemon at all.
    """
    state = tmp_path / "state"
    guest = state / "proj-fixture"
    guest.mkdir(parents=True)
    (guest / "repo").write_text("ray-manaloto/fixture\n")
    (state / ".ray-manaloto-agents-bot-id").write_text("123\n")
    config = tmp_path / "agents.toml"
    config.touch()
    pids = tmp_path / "daemon.pids"
    argv_log = tmp_path / "fnox.argv"
    _write_executable(
        tmp_path / "fnox",
        """#!/bin/sh
printf '%s\\n' "$*" >>"$FIXTURE_ARGV"
sleep 300 </dev/null >/dev/null 2>&1 &
echo "$!" >>"$FIXTURE_PIDS"
case " $* " in
  *" lease create gh-fixture "*) printf "export GH_TOKEN='%s'\\n" "$FIXTURE_VALUE" ;;
  *" get CLAUDE_CODE_OAUTH_TOKEN "* | *" get AGY_OAUTH_TOKEN_JSON "*) echo fixture ;;
  *" get PRIVATE_PATTERNS_TXT "*) echo fixture-pattern ;;
  *) exit 1 ;;
esac
""",
    )
    env = {
        "PATH": f"{tmp_path}:{os.defpath}",
        "HOME": str(tmp_path),
        "AGENTS_FNOX_CONFIG": str(config),
        "usage_state": str(state),
        "usage_force": "true",
        "FIXTURE_VALUE": FAKE_TOKEN,
        "FIXTURE_ARGV": str(argv_log),
        "FIXTURE_PIDS": str(pids),
    }
    writer = REPO_ROOT / "unix/home/.config/mise/tasks/agents/secrets-write"
    try:
        subprocess.run([writer], env=env, check=True, timeout=30)
        assert lease_pids(pids), "the fake fnox started no long-lived child"
        rotated = FAKE_TOKEN + "-second"
        second = subprocess.Popen(
            [writer],
            env={**env, "FIXTURE_VALUE": rotated},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            _, err = second.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(second.pid, signal.SIGKILL)
            second.communicate()
            pytest.fail(
                "second writer blocked on the registration lock a leaked fnox child holds"
            )
        assert second.returncode == 0, err
        assert (guest / "gh-token").read_text() == rotated
        calls = argv_log.read_text().splitlines()
        assert calls and all("--no-daemon" in call.split() for call in calls), calls
    finally:
        for pid in lease_pids(pids):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def lease_pids(path: Path) -> list[int]:
    return [int(p) for p in path.read_text().split()] if path.exists() else []


@pytest.mark.parametrize("patterns_status", ["0", "1"])
def test_lease_writer_delivers_patterns_and_records_requested_permissions(
    tmp_path: Path, patterns_status: str
) -> None:
    """Every guest gets private-patterns (0600); each mint records the permissions it requested."""
    state = tmp_path / "state"
    guest = state / "proj-fixture"
    guest.mkdir(parents=True)
    (guest / "repo").write_text("ray-manaloto/fixture\n")
    (state / ".ray-manaloto-agents-bot-id").write_text("123\n")
    config = tmp_path / "agents.toml"
    config.write_text(
        '[leases.gh-fixture]\ntype = "github-app"\n'
        '[leases.gh-fixture.permissions]\ncontents = "write"\nissues = "read"\n'
    )
    _write_executable(
        tmp_path / "fnox",
        """#!/bin/sh
case " $* " in *" get "*) if [ -n "${PARTIAL:-}" ]; then echo "$PARTIAL"; exit 1; fi ;; esac
case " $* " in
  *" lease create gh-fixture "*) printf "export GH_TOKEN='%s'\\n" "$FIXTURE_VALUE" ;;
  *" get CLAUDE_CODE_OAUTH_TOKEN "* | *" get AGY_OAUTH_TOKEN_JSON "*) echo fixture ;;
  *" get PRIVATE_PATTERNS_TXT "*)
    [ "$FIXTURE_PATTERNS_STATUS" = 0 ] || exit 1
    printf 'fixture-one\\nfixture-two\\n' ;;
  *) exit 1 ;;
esac
""",
    )
    writer = REPO_ROOT / "unix/home/.config/mise/tasks/agents/secrets-write"
    # The writer runs under `mise run`, whose Python has tomllib; the system one may not.
    env = {
        "PATH": f"{tmp_path}:{Path(sys.executable).parent}:{os.defpath}",
        "HOME": str(tmp_path),
        "AGENTS_FNOX_CONFIG": str(config),
        "usage_state": str(state),
        "usage_force": "true",
        "FIXTURE_VALUE": FAKE_TOKEN,
        "FIXTURE_PATTERNS_STATUS": patterns_status,
    }
    result = subprocess.run(
        [writer], env=env, text=True, capture_output=True, check=False
    )
    sidecar = json.loads((guest / "gh-token.permissions.json").read_text())
    assert sidecar == {
        "lease": "gh-fixture",
        "source": "requested",
        "permissions": {"contents": "write", "issues": "read"},
    }
    assert FAKE_TOKEN not in result.stdout + result.stderr
    patterns = guest / "private-patterns"
    if patterns_status == "0":
        assert result.returncode == 0, result.stderr
        assert patterns.read_text() == "fixture-one\nfixture-two\n"
        assert patterns.stat().st_mode & 0o777 == 0o600
        assert "fixture-one" not in result.stdout + result.stderr
        user = subprocess.run(
            ["id", "-un"], text=True, capture_output=True, check=True
        ).stdout.strip()
        # privacy:scan in the guest refuses the serving host's own paths (#1115).
        assert (guest / "private-paths").read_text() == (
            f"{tmp_path}\n/Users/{user}/\n/home/{user}/\n"
        )
    else:
        # A missing value fails the guest's run, so the timer reports it.
        assert result.returncode == 1
        assert "proj-fixture: PRIVATE_PATTERNS_TXT unavailable" in result.stderr
        assert not patterns.exists()
        return
    # A nonempty prefix on stdout is not proof that the lookup completed.
    files = [patterns, guest / "claude-oauth-token", guest / "agy-oauth-token"]
    before = [p.read_bytes() for p in files]
    partial = "not" + "-complete"
    failed = subprocess.run(
        [writer], env={**env, "PARTIAL": partial}, text=True, capture_output=True
    )
    assert failed.returncode == 1
    assert partial not in failed.stdout + failed.stderr
    assert all(p.read_bytes() == old for p, old in zip(files, before, strict=True))
    # The --github-only rotation records its mint too.
    (guest / "gh-token.permissions.json").unlink()
    subprocess.run(
        [writer],
        env={**env, "usage_only": guest.name, "usage_github_only": "true"},
        check=True,
    )
    assert json.loads((guest / "gh-token.permissions.json").read_text()) == sidecar
    # Unregistering removes the new files along with the rest.
    subprocess.run(
        [writer],
        env={
            **env,
            "usage_only": guest.name,
            "usage_unregister": "ray-manaloto/fixture",
        },
        check=True,
    )
    assert not guest.exists()


def test_env_sh_links_the_delivered_patterns_once(tmp_path: Path) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "private-patterns").write_text("fixture-one\n")
    (secrets / "private-patterns").chmod(0o600)
    env_sh = REPO_ROOT / "unix/home/.config/agent-secrets/env.sh"
    copy = tmp_path / "env.sh"
    copy.write_text(
        env_sh.read_text(encoding="utf-8").replace(
            "for _as_dir in /run/agent-secrets",
            f"for _as_dir in {secrets} /run/agent-secrets",
            1,
        ),
        encoding="utf-8",
    )
    home = tmp_path / "home"
    home.mkdir()
    link = home / ".config/agents/private-patterns.txt"

    def source() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", "-c", f'. "{copy}"; test -z "${{_as_pp:-}}"'],
            env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
            text=True,
            capture_output=True,
            check=True,
        )

    source()
    assert os.readlink(link) == str(secrets / "private-patterns")
    assert link.read_text() == "fixture-one\n"
    # An existing file or link is never replaced (the owner's own file, or one placed on purpose).
    link.unlink()
    link.write_text("owner-file\n")
    source()
    assert not link.is_symlink() and link.read_text() == "owner-file\n"


def test_env_sh_agy_seed_migration(tmp_path: Path) -> None:
    """env.sh seeds agy under a lock, backs up unseeded logins, and moves unified files only on seed install."""
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    seed = secrets / "agy-oauth-token"
    seed.write_text("seed-v1\n")
    seed.chmod(0o600)
    env_sh = REPO_ROOT / "unix/home/.config/agent-secrets/env.sh"
    copy = tmp_path / "env.sh"
    copy.write_text(
        env_sh.read_text(encoding="utf-8").replace(
            "for _as_dir in /run/agent-secrets",
            f"for _as_dir in {secrets} /run/agent-secrets",
            1,
        ),
        encoding="utf-8",
    )
    home = tmp_path / "home"
    agy = home / ".gemini/antigravity-cli"
    agy.mkdir(parents=True)
    # Pre-D324 project guest: own unseeded token (no .agy-seed.sha256) plus unified files.
    (agy / "antigravity-oauth-token").write_text("guest-own\n")
    (agy / "antigravity-oauth-token-unified").write_text("unified-old\n")
    (agy / "antigravity-oauth-token-unified-session").write_text("1\n")

    def source(target_home: Path = home) -> str:
        res = subprocess.run(
            [
                "/bin/sh",
                "-c",
                f'. "{copy}"; printf "%s" "${{AGY_CLI_FORCE_FILE_TOKEN_STORAGE:-}}"',
            ],
            env={
                "HOME": str(target_home),
                "PATH": "/usr/bin:/bin",
                "DOTFILES_AGY_GUEST_LOGIN": "1",
            },
            text=True,
            capture_output=True,
            check=True,
        )
        return res.stdout

    assert source() == "1"
    assert (agy / "antigravity-oauth-token").read_text() == "seed-v1\n"
    assert (agy / "antigravity-oauth-token.pre-seed").read_text() == "guest-own\n"
    assert not (agy / "antigravity-oauth-token-unified-session").exists()
    assert not (agy / "antigravity-oauth-token-unified").exists()
    assert (
        agy / "antigravity-oauth-token-unified.pre-seed"
    ).read_text() == "unified-old\n"
    # Steady-state shell preserves a refreshed token AND leaves a manual unified login alone.
    (agy / "antigravity-oauth-token").write_text("refreshed\n")
    (agy / "antigravity-oauth-token-unified").write_text("manual-unified\n")
    (agy / "antigravity-oauth-token-unified-session").write_text("1\n")
    assert source() == "1"
    assert (agy / "antigravity-oauth-token").read_text() == "refreshed\n"
    assert (agy / "antigravity-oauth-token-unified").read_text() == "manual-unified\n"
    assert (agy / "antigravity-oauth-token-unified-session").exists()
    # A rotated seed replaces the token and moves unified files aside once more.
    seed.write_text("seed-v2\n")
    assert source() == "1"
    assert (agy / "antigravity-oauth-token").read_text() == "seed-v2\n"
    assert not (agy / "antigravity-oauth-token-unified").exists()
    assert not (agy / "antigravity-oauth-token-unified-session").exists()
    # If recording .agy-seed.sha256 fails, unified files are left untouched.
    bad_home = tmp_path / "bad-home"
    bad_agy = bad_home / ".gemini/antigravity-cli"
    (bad_agy / ".agy-seed.sha256").mkdir(parents=True)
    (bad_agy / "antigravity-oauth-token-unified").write_text("keep-unified\n")
    (bad_agy / "antigravity-oauth-token-unified-session").write_text("1\n")
    assert source(bad_home) == "1"
    assert (bad_agy / "antigravity-oauth-token-unified").read_text() == "keep-unified\n"
    assert (bad_agy / "antigravity-oauth-token-unified-session").exists()


def test_gh_wrapper_reads_the_token_file_at_each_call(tmp_path: Path) -> None:
    secrets = tmp_path / "agent-secrets"
    secrets.mkdir()
    (secrets / "gh-token.env").write_text("GH_TOKEN=" + FAKE_TOKEN, encoding="utf-8")
    env, out = _wrapper_env(tmp_path, secrets)

    subprocess.run(["gh", "api", "user"], env=env, check=True)
    seen = _seen(out)
    assert seen["token"] == FAKE_TOKEN
    assert seen["github"] == "<unset>"
    assert seen["argv"] == "api user"
    assert FAKE_TOKEN not in seen["argv"]

    # The host rotates the file; the next call uses the new token, not a cached one.
    replacement = secrets / "replacement"
    replacement.write_text(f"GH_TOKEN={FAKE_TOKEN}-rotated\n", encoding="utf-8")
    replacement.replace(secrets / "gh-token.env")
    subprocess.run(["gh", "auth", "git-credential", "get"], env=env, check=True)
    assert _seen(out)["token"] == FAKE_TOKEN + "-rotated"

    explicit = "explicit" + "-fixture"
    subprocess.run(["gh", "api", "user"], env={**env, "GH_TOKEN": explicit}, check=True)
    assert _seen(out)["token"] == FAKE_TOKEN + "-rotated"
    subprocess.run(
        ["gh", "api", "user"],
        env={**env, "GH_TOKEN": explicit, "DOTFILES_GH_TOKEN_OVERRIDE": "1"},
        check=True,
    )
    assert _seen(out)["token"] == explicit
    assert _seen(out)["github"] == "<unset>"


@pytest.mark.parametrize(
    "keyed", [None, "", "GH_TOKEN=bad value", "GH_TOKEN=first\nsecond"]
)
def test_new_gh_wrapper_falls_back_to_raw_lease(
    tmp_path: Path, keyed: str | None
) -> None:
    secrets = tmp_path / "agent-secrets"
    secrets.mkdir()
    if keyed is not None:
        (secrets / "gh-token.env").write_text(keyed)
    raw = secrets / "gh-token"
    raw.write_text(FAKE_TOKEN)
    env, out = _wrapper_env(tmp_path, secrets)
    for expected_warnings in (1, 0):
        result = subprocess.run(
            ["gh", "api", "user"], env=env, text=True, capture_output=True, check=True
        )
        assert (
            result.stderr.count("using the legacy raw GitHub lease")
            == expected_warnings
        )
        assert FAKE_TOKEN not in result.stderr
        assert _seen(out)["token"] == FAKE_TOKEN
    (secrets / "gh-token.env").write_text(f"GH_TOKEN={FAKE_TOKEN}-new\n")
    subprocess.run(["gh", "api", "user"], env=env, check=True)
    assert _seen(out)["token"] == FAKE_TOKEN + "-new"
    (secrets / "gh-token.env").unlink()
    raw.write_text("GH_TOKEN=malformed")
    out.unlink()
    result = subprocess.run(
        ["gh", "api", "user"], env=env, capture_output=True, check=False
    )
    assert result.returncode == 1
    assert not out.exists()


def test_gh_wrapper_without_a_token_file_is_plain_gh(tmp_path: Path) -> None:
    env, out = _wrapper_env(tmp_path, None)
    subprocess.run(["gh", "--version"], env=env, check=True)
    seen = _seen(out)
    assert seen["token"] == "<unset>"
    assert seen["github"] == "stale-value"
    assert seen["argv"] == "--version"


@pytest.mark.parametrize("has_token", [False, True])
def test_gh_wrapper_before_managed_cli_install(tmp_path: Path, has_token: bool) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    if has_token:
        (secrets / "gh-token.env").write_text("GH_TOKEN=" + FAKE_TOKEN)
    env, out = _wrapper_env(tmp_path, secrets if has_token else None)
    mise = tmp_path / "real/mise"
    _write_executable(mise, "#!/bin/sh\nexit 1\n")
    dispatch = tmp_path / ".local/share/mise/command-wrappers/bin"
    dispatch.mkdir(parents=True)
    (dispatch / "gh").symlink_to(mise)
    first = tmp_path / "first"
    first.mkdir()
    (first / "gh").write_text("unavailable: no executable permission\n")
    env["PATH"] = (
        f"{tmp_path}/wrap:{tmp_path}/wrap/.:{dispatch}:{first}:{tmp_path}/real"
    )
    res = subprocess.run(["gh", "--version"], env=env, timeout=5, check=False)
    if has_token:
        assert res.returncode == 127
        assert not out.exists()
    else:
        assert res.returncode == 0
        assert _seen(out) == {
            "token": "<unset>",
            "github": "stale-value",
            "argv": "--version",
        }


@pytest.mark.parametrize("content", ["", "\n", "GH_TOKEN=\n", "raw-value"])
def test_gh_wrapper_rejects_empty_mounted_token(tmp_path: Path, content: str) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "gh-token.env").write_text(content)
    env, out = _wrapper_env(tmp_path, secrets)
    res = subprocess.run(["gh", "--version"], env=env, capture_output=True, check=False)
    assert res.returncode == 1
    assert b"mounted gh-token.env" in res.stderr
    assert not out.exists()


@pytest.mark.parametrize("override", [False, True])
def test_vm_missing_mount_requires_explicit_override(
    tmp_path: Path, override: bool
) -> None:
    env, out = _wrapper_env(tmp_path, None)
    env.update(MISE_ENV="vm", GH_TOKEN="explicit" + "-fixture")
    if override:
        env["DOTFILES_GH_TOKEN_OVERRIDE"] = "1"
    res = subprocess.run(["gh", "--version"], env=env, capture_output=True, check=False)
    if override:
        assert res.returncode == 0
        assert _seen(out)["token"] == env["GH_TOKEN"]
        assert _seen(out)["github"] == "<unset>"
    else:
        assert res.returncode == 1
        assert b"missing VM lease mount" in res.stderr
        assert not out.exists()


@pytest.mark.parametrize(
    "guest",
    [
        {"MISE_ENV": "container"},
        {"MISE_ENV": "container,linux"},
        {"MISE_ENV": "linux,vm"},
        {"DOTFILES_GH_REQUIRE_LEASE": "1"},
    ],
)
def test_configured_guest_without_a_lease_never_uses_a_stored_login(
    tmp_path: Path, guest: dict[str, str]
) -> None:
    """No mount and no container=docker: a configured guest still refuses instead of running gh's own login."""
    env, out = _wrapper_env(tmp_path, None)
    env.update(guest)
    res = subprocess.run(
        ["gh", "auth", "token"], env=env, capture_output=True, check=False
    )
    assert res.returncode == 1
    assert b"guest GitHub lease unavailable" in res.stderr
    assert not out.exists(), "the real gh must not run with its stored login"


def test_gh_wrapper_fails_cleanly_when_no_real_gh(tmp_path: Path) -> None:
    wrapper_dir = tmp_path / "wrap"
    wrapper_dir.mkdir()
    _install_test_gh(wrapper_dir / "gh", tmp_path)
    res = subprocess.run(
        [str(wrapper_dir / "gh"), "--version"],
        env={"PATH": f"{wrapper_dir}:/nonexistent", "HOME": str(tmp_path)},
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert res.returncode == 127
    assert "no gh found" in res.stderr


def test_container_down_aborts_when_docker_cannot_answer(tmp_path: Path) -> None:
    """A Docker error is not "no container": nothing is unregistered or deleted."""
    _write_executable(
        tmp_path / "docker",
        "#!/bin/sh\necho 'Cannot connect to the Docker daemon' >&2\nexit 1\n",
    )
    _write_executable(
        tmp_path / "ssh",
        '#!/bin/sh\ncase "$*" in *project-locks*) echo LOCKED; cat >/dev/null; exit 0 ;; esac\necho ssh-called >&2\nexit 9\n',
    )
    res = subprocess.run(
        ["/bin/bash", str(CONTAINER_DOWN)],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.defpath}",
            "usage_project": "ray-manaloto/r",
            "usage_yes": "true",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 1
    assert "nothing changed" in res.stderr
    assert "ssh-called" not in res.stderr


def test_env_sh_moves_the_wrapper_ahead_of_shims_again(tmp_path: Path) -> None:
    """A nested VM shell re-runs vm-env.sh, which puts the shims first; env.sh must win again."""
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "gh-token.env").write_text("GH_TOKEN=" + FAKE_TOKEN, encoding="utf-8")
    wrapper = tmp_path / ".config/agent-secrets/bin"
    wrapper.mkdir(parents=True)
    (wrapper / "gh").write_bytes(GH_WRAPPER.read_bytes())
    (wrapper / "gh").chmod(0o755)
    env_sh = REPO_ROOT / "unix/home/.config/agent-secrets/env.sh"
    # env.sh scans fixed folders; point the first one at the fixture by rewriting a copy.
    text = env_sh.read_text(encoding="utf-8").replace(
        "for _as_dir in /run/agent-secrets",
        f"for _as_dir in {secrets} /run/agent-secrets",
        1,
    )
    copy = tmp_path / "env.sh"
    copy.write_text(text, encoding="utf-8")
    shims = "/opt/mise/shims"
    res = subprocess.run(
        [
            "/bin/sh",
            "-ec",
            f'. "{copy}"; test -z "${{CLAUDE_CODE_OAUTH_TOKEN:-}}"; printf %s "$PATH"',
        ],
        env={
            "HOME": str(tmp_path),
            "PATH": f"{shims}:{wrapper}:/usr/bin:/bin:{wrapper}",
            "CLAUDE_CODE_OAUTH_TOKEN": "stale" + "-fixture",
        },
        text=True,
        capture_output=True,
        check=True,
    )
    parts = res.stdout.split(":")
    assert parts[0] == str(wrapper)
    assert parts.count(str(wrapper)) == 1
    assert parts[1:] == [shims, "/usr/bin", "/bin"]


@pytest.mark.parametrize("login", [None, "", "mounted-fixture"])
def test_claude_launch_requires_the_current_guest_login(
    tmp_path: Path, login: str | None
) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    if login is not None:
        (secrets / "claude-oauth-token").write_text(login)
    launcher = tmp_path / "claude"
    _write_executable(
        launcher,
        GH_WRAPPER.with_name("claude")
        .read_text()
        .replace("/run/agent-secrets", str(secrets)),
    )
    native = tmp_path / ".local/bin/claude"
    native.parent.mkdir(parents=True)
    _write_executable(
        native,
        '#!/bin/sh\ntest "$CLAUDE_CODE_OAUTH_TOKEN" = mounted-fixture && test "$1" = probe\n',
    )
    proc = subprocess.run(
        [launcher, "probe"],
        env={
            "HOME": str(tmp_path),
            "PATH": os.defpath,
            "container": "docker",
            "CLAUDE_CODE_OAUTH_TOKEN": "stale-fixture",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == (0 if login else 1)
    if not login:
        assert "guest Claude login unavailable" in proc.stderr


def test_project_up_never_touches_a_foreign_container_or_volume(tmp_path: Path) -> None:
    # A same-named container whose label cannot be confirmed: nothing is built, removed or registered.
    env, log = _harness(tmp_path)
    ssh_log = _with_ssh_log(env, tmp_path)
    _with_volume_stub(env)
    res = _run_up(
        {**env, "SIMULATE_EXISTING": "true"},
        target="pc",
        project="ray-manaloto/cpp-core",
    )
    assert res.returncode != 0
    assert "could not inspect proj-cpp-core" in res.stderr
    records = [args for _, args in _records(log)]
    assert not any(
        "buildx build" in a or a.startswith("rm ") or "run -d" in a for a in records
    )
    assert "agents:register" not in ssh_log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("label", "driver", "options", "expected_error"),
    [
        ("ray-manaloto/other", "local", "default", "must be labelled"),
        ("ray-manaloto/cpp-core", "local", "configured", "must use the local driver"),
        ("ray-manaloto/cpp-core", "external", "default", "must use the local driver"),
    ],
)
def test_project_refuses_unexpected_volume(
    tmp_path: Path, label: str, driver: str, options: str, expected_error: str
) -> None:
    env, log = _harness(tmp_path)
    _with_ssh_log(env, tmp_path)
    _with_volume_stub(env, volume_label=label)
    res = _run_up(
        {**env, "VOL_DRIVER": driver, "VOL_OPTIONS": options},
        target="pc",
        project="ray-manaloto/cpp-core",
    )
    assert res.returncode != 0
    assert f"volume proj-cpp-core-workspace {expected_error}" in res.stderr
    assert not any("buildx build" in args for _, args in _records(log))


def test_container_down_volume_purge_refuses_before_contacting_host(
    tmp_path: Path,
) -> None:
    calls = tmp_path / "calls"
    for tool in ("ssh", "docker"):
        _write_executable(tmp_path / tool, f'#!/bin/sh\ntouch "{calls}"\nexit 9\n')
    res = subprocess.run(
        ["/bin/bash", str(CONTAINER_DOWN)],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.defpath}",
            "usage_project": "ray-manaloto/r",
            "usage_yes": "true",
            "usage_volumes": "true",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert not calls.exists()
    assert res.returncode == 1
    assert "guest and volumes retained" in res.stderr


def test_project_up_waits_for_no_one_when_the_project_lock_is_held(
    tmp_path: Path,
) -> None:
    env, log = _harness(tmp_path)
    ssh_log = _with_ssh_log(env, tmp_path)
    _with_volume_stub(env)
    tools = Path(env["PATH"].split(":", 1)[0])
    ssh = (tools / "ssh").read_text(encoding="utf-8")
    (tools / "ssh").write_text(
        ssh.replace(
            'case "$*" in\n', 'case "$*" in\n  *project-locks*) exit 1 ;;\n', 1
        ),
        encoding="utf-8",
    )
    res = _run_up(env, target="pc", project="ray-manaloto/cpp-core")
    assert res.returncode != 0
    assert (
        "could not acquire .local/state/dotfiles-v2/project-locks/fixture-daemon/proj-cpp-core"
        in res.stderr
    )
    assert "agents:register" not in ssh_log.read_text(encoding="utf-8")
    records = [args for _, args in _records(log)] if log.exists() else []
    assert not any("buildx build" in a or "volume create" in a for a in records)


def test_container_down_keeps_a_registration_for_another_repository(
    tmp_path: Path,
) -> None:
    ssh_log = tmp_path / "ssh.log"
    _write_executable(
        tmp_path / "docker",
        '#!/bin/sh\ncase "$1" in info) echo fixture-daemon ;; esac\n',
    )
    _write_executable(
        tmp_path / "ssh",
        f"""#!/bin/sh
printf '%s\\n' "$*" >>"{ssh_log}"
case "$*" in
*project-locks*) echo LOCKED; cat >/dev/null ;;
*agent-secrets/proj-r/repo*) printf 'ray-manaloto/other\\n' ;;
esac
""",
    )
    res = subprocess.run(
        ["/bin/bash", str(CONTAINER_DOWN)],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.defpath}",
            "usage_project": "ray-manaloto/r",
            "usage_yes": "true",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 1
    assert "registration left in place" in res.stderr
    assert "--unregister" not in ssh_log.read_text(encoding="utf-8")


def test_every_root_exec_in_container_up_uses_a_system_path() -> None:
    """Root must never resolve binaries through the image PATH, whose first folders dev can write."""
    import re

    root_user = re.compile(r"(?:\s-u\s*(?:0|root)\b|--user[= ](?:0|root)\b)")
    tasks = CONTAINER_UP.parent
    lines = [
        (path.name, line)
        for path in sorted(tasks.iterdir())
        if path.is_file()
        for line in path.read_text(encoding="utf-8").splitlines()
        if root_user.search(line)
    ]
    assert lines
    for name, line in lines:
        assert "-u 0 -e PATH=/usr/sbin:/usr/bin:/sbin:/bin " in line, (name, line)


@pytest.mark.parametrize("was_running", [False, True])
@pytest.mark.parametrize("outcome", ["success", "setup_failure", "stop_failure"])
def test_project_reuse_keeps_rollback_through_setup(
    tmp_path: Path, was_running: bool, outcome: str
) -> None:
    functions = (
        "up_pc",
        "check_candidate",
        "start_existing_container",
        "finish_project",
        "restart_stopped_guest",
        "restore_guest_env",
        "commit_guest_env",
        "stop_paused_guest",
        "restore_settled_guest",
        "release_pause",
    )
    script = "\n".join(
        [
            "set -euo pipefail",
            *map(_function_source, functions),
            """
            paused_guest_id=
            name=proj-fixture host=pc project_repo=fixture/project slug_repo=$project_repo
            root=$PWD inventory_state_dir=$PWD profile_tmp_dir=$(mktemp -d)
            previous_id= candidate_id= stopped_guest_id= reused_guest_id= workspace_before=
            built_sha= catch_up_due=false workspace_sha=built-from
            pc_docker=(docker_stub) build_args=(docker buildx build) project_mount_options=fixture
            ssh() { echo /fixture; }
            snapshot_container() { echo "guest-id|false|$WAS_RUNNING"; }
            guest_run_flags() { guest_flags=(); }
            take_project_lock() { :; }
            release_project_lock() { :; }
            catch_up_project() { echo "due=$catch_up_due built=$built_sha" >caught; }
            project_lock_quiesce() { :; }
            require_project_owner() { :; }
            ensure_project_volumes() { :; }
            require_unchanged_container() { :; }
            require_no_active_sessions() { :; }
            session_gate() { :; }
            clear_pending_recreate() { :; }
            require_persistent_mounts() { :; }
            apt_mirror_image() { echo scratch; }
            needs_recreate() { return 1; }
            read_build_image_id() { echo image; }
            require_build_platform() { :; }
            cleanup_build_metadata() { :; }
            remember_workspace() { workspace_before=original; }
            sync_project_workspace() { echo updated >workspace; }
            restore_workspace() {
                [[ $(cat state) == false ]] || return 1
                echo "$workspace_before" >workspace
                echo restore >>calls
            }
            ensure_tailscale_container() { :; }
            ensure_guest_services() { :; }
            guest_state_render() { echo '{"binds":[],"env":{},"mkdirs":[],"tools":[],"daemons":[]}'; }
            prepare_guest_state() { :; }
            publish_guest_env() { :; }
            run_phase2_bootstrap() { :; }
            ensure_project_checkout() { [[ $OUTCOME == success ]]; }
            finish_guest_setup() { :; }
            docker_stub() {
                case "$1" in
                    start) echo start >>calls; echo true >state ;;
                    stop)
                        echo stop >>calls
                        if [[ $OUTCOME == stop_failure && -f workspace ]]; then return 1; fi
                        echo false >state ;;
                    inspect) cat state ;;
                esac
            }
            echo "$WAS_RUNNING" >state
            up_pc
            """,
        ]
    )
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env={**os.environ, "OUTCOME": outcome, "WAS_RUNNING": str(was_running).lower()},
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == (outcome == "success"), result.stderr
    calls = (["stop"] if was_running else []) + ["start"]
    if outcome != "success":
        calls.append("stop")
    if outcome == "setup_failure":
        calls += ["restore", "start"] if was_running else ["restore"]
    assert (tmp_path / "calls").read_text().splitlines() == calls
    expected = "original" if outcome == "setup_failure" else "updated"
    assert (tmp_path / "workspace").read_text().strip() == expected
    # Only a finished run catches up, and it knows what it set the guest up from.
    if outcome == "success":
        assert (tmp_path / "caught").read_text().strip() == "due=true built=built-from"
    else:
        assert not (tmp_path / "caught").exists()


@pytest.mark.parametrize("failed_command", ["rename", "stop"])
def test_candidate_cleanup_restores_workspace_after_stop(
    tmp_path: Path, failed_command: str
) -> None:
    script = "\n".join(
        [
            "set -euo pipefail",
            _function_source("finish_project"),
            _function_source("restart_stopped_guest"),
            _function_source("restore_guest_env"),
            """
            name=proj-fixture candidate_id=candidate stopped_guest_id=original
            reused_guest_id= previous_id= workspace_before=prior
            profile_tmp_dir=$PWD/profile pc_docker=(docker_stub)
            docker_stub() { echo "$*" >>calls; [[ $1 != "$FAILED_COMMAND" ]]; }
            restore_workspace() { echo "$workspace_before" >workspace; echo restore >>calls; }
            release_project_lock() { :; }
            catch_up_project() { :; }
            project_lock_quiesce() { :; }
            cleanup_build_metadata() { :; }
            echo updated >workspace
            trap finish_project EXIT
            exit 1
            """,
        ]
    )
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env={**os.environ, "FAILED_COMMAND": failed_command},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    calls = ["stop candidate"]
    if failed_command == "rename":
        assert "could not archive stopped candidate candidate" in result.stderr
        calls += [
            "rename candidate proj-fixture-failed-candidate",
            "restore",
            "start original",
        ]
    assert (tmp_path / "calls").read_text().splitlines() == calls
    expected = "prior" if failed_command == "rename" else "updated"
    assert (tmp_path / "workspace").read_text().strip() == expected


@pytest.mark.parametrize("start_ok", [True, False])
def test_a_failed_project_recreate_restarts_the_stopped_old_guest(
    tmp_path: Path, start_ok: bool
) -> None:
    """Between the stop for the workspace check and the removal, any exit restarts the old guest."""
    from test_container_up_preflight import _function_source

    calls = tmp_path / "calls"
    _write_executable(
        tmp_path / "docker",
        """#!/bin/sh
printf '%s\\n' "$*" >>"$CALLS"
[ "$START_OK" = 1 ]
""",
    )
    script = "\n".join(
        [
            "set -euo pipefail",
            'name=proj-cpp-core; host=pc; export PATH="$TOOLS:$PATH"',
            (REPO_ROOT / "tasks/lib/pc-docker.sh").read_text(),
            _function_source("restart_stopped_guest"),
            _function_source("restore_guest_env"),
            'stopped_guest_id=""',
            "trap restart_stopped_guest EXIT",
            # A refusal or error after the stop: the function returns 1 and the run exits.
            "stopped_guest_id=old-id; f() { return 1; }; f || exit 1",
        ]
    )
    proc = subprocess.run(
        ["/bin/bash", "-c", script],
        env={
            **os.environ,
            "TOOLS": str(tmp_path),
            "CALLS": str(calls),
            "START_OK": "1" if start_ok else "0",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 1
    assert calls.read_text(encoding="utf-8").splitlines() == ["start old-id"]
    if not start_ok:
        assert "start it with: docker start old-id" in proc.stderr

    # The wiring: the project trap restarts it, the ID is recorded before `docker stop`, and it is
    # cleared only once the old guest has been removed.
    up = _function_source("up_pc")
    assert "trap finish_project EXIT" in up
    assert up.index('stopped_guest_id="${old_id}"') < up.index(
        'stop_paused_guest "${old_id}"'
    )
    removal = up.index('"${pc_docker[@]}" rm "${old_id}"')
    assert up.index('ensure_project_checkout "${pc_docker[@]}"') < removal


def _live_project_guest(
    env: dict[str, str], tmp_path: Path, **extra: str
) -> dict[str, str]:
    """An existing, running, correctly mounted and labelled guest for ray-manaloto/cpp-core."""
    _with_ssh_log(env, tmp_path)
    _with_volume_stub(env, "ray-manaloto/cpp-core")
    mounts = [
        {
            "Type": "volume",
            "Name": f"proj-cpp-core-{suffix}",
            "RW": True,
            "Destination": dst,
        }
        for suffix, dst in (
            ("board", "/home/dev/.config/board"),
            ("build", "/build"),
            ("claude", "/home/dev/.claude"),
            ("codex", "/home/dev/.codex"),
            ("opencode", "/home/dev/.local/share/opencode"),
            ("zcode", "/home/dev/.zcode"),
            ("tailscale", "/home/dev/.local/state/tailscale"),
            ("workspace", "/workspace"),
            ("project", "/project"),
            ("agy", "/home/dev/.gemini/antigravity-cli"),
        )
    ] + [
        {
            "Type": "bind",
            "Source": env["KEYS"],
            "Destination": "/run/agent-secrets",
            "RW": False,
        }
    ]
    return {
        **env,
        "SIMULATE_EXISTING": "true",
        "PROJECT_LABEL": "ray-manaloto/cpp-core",
        "FIXTURE_MOUNTS": json.dumps(mounts),
        **extra,
    }


_CANDIDATE_ID = "0" * 63 + "1"


def _with_replacement_that_starts(
    env: dict[str, str], fail: str = "", hostname: str = "proj-cpp-core-pc"
) -> None:
    """Let a project recreate run to the end: `create` yields a candidate that reads back as correct.

    The shared stub fails the replacement on purpose (empty `create`), so a recreate rolls back.
    `fail` names the one step to break instead: create, start or exec.
    """
    tools = Path(env["PATH"].split(":", 1)[0])
    (tools / "docker").rename(tools / "docker-replacement-base")
    hostconfig = json.dumps(
        {
            "Privileged": True,
            "Init": True,
            "SecurityOpt": ["seccomp=unconfined", "apparmor=unconfined"],
            "PidMode": "host",
            "IpcMode": "host",
            "NetworkMode": "host",
            "CgroupnsMode": "host",
            "ExtraHosts": ["proj-cpp-core-pc:127.0.1.1"],
            "Ulimits": [
                {"Name": "memlock", "Soft": -1, "Hard": -1},
                {"Name": "nofile", "Soft": 1048576, "Hard": 1048576},
                {"Name": "core", "Soft": -1, "Hard": -1},
                {"Name": "rtprio", "Soft": 99, "Hard": 99},
            ],
            "Mounts": [
                {"Type": "bind", "Source": src, "Target": src, "ReadOnly": ro}
                for src, ro in (
                    ("/sys/fs/bpf", False),
                    ("/sys/kernel/btf", True),
                    ("/sys/kernel/debug", False),
                    ("/sys/kernel/tracing", False),
                )
            ],
        }
    )
    config = json.dumps(
        {
            "Hostname": "proj-cpp-core-pc",
            "Env": [
                "MISE_ENV=container",
                "DOTFILES_TS_UDP_PORT=41702",
                "DOTFILES_TS_PROXY_PORT=10552",
            ],
        }
    )
    tailscale = json.dumps(
        {
            "BackendState": "Running",
            "Self": {"HostName": hostname, "Tags": ["tag:dev-env"]},
        }
    )
    _write_executable(
        tools / "docker",
        f"""#!/bin/sh
cand={_CANDIDATE_ID}
fail={fail or "none"}
log() {{ printf '%s\\t%s\\n' "${{DOCKER_HOST:-desktop}}" "$(printf '%s' "$*" | tr '\\n' ' ')" >>"$DOCKER_LOG"; }}
case "$1" in
  create)
    log "$@"
    [ "$fail" != create ] || {{ echo "replacement create failed" >&2; exit 1; }}
    echo "$cand"; exit 0 ;;
  start)
    if [ "$2" = "$cand" ]; then
      log "$@"
      [ "$fail" != start ] || {{ echo "replacement start failed" >&2; exit 1; }}
      exit 0
    fi ;;
  rm)
    # The old guest is removed once the replacement runs (the shared stub only knows `rm -f`).
    if [ "$2" = existing-container-id ]; then log "$@"; exit 0; fi ;;
  container)
    if [ "$2" = inspect ] && [ "$5" = "$cand" ]; then
      log "$@"
      case "$4" in
        '{{{{json .Mounts}}}}') printf '%s\\n' "$FIXTURE_MOUNTS" ;;
        '{{{{.Image}}}}') printf '%s\\n' "$PC_STANDARD_IMAGE_ID" ;;
        '{{{{json .HostConfig}}}}') printf '%s\\n' '{hostconfig}' ;;
        '{{{{json .Config}}}}') printf '%s\\n' '{config}' ;;
        '{{{{.HostConfig.PidMode}}}}') echo private ;;
        '{{{{.State.Running}}}}') echo true ;;
        *) exit 1 ;;
      esac
      exit 0
    fi ;;
  inspect)
    if [ "$4" = "$cand" ] || [ "$5" = "$cand" ]; then log "$@"; echo true; exit 0; fi ;;
esac
case " $* " in
  # The workspace helper's git reads: a clean checkout on main at one commit.
  *" git -c core.hooksPath=/dev/null "*)
    log "$@"
    case "$*" in
      *--symbolic-full-name*) echo refs/heads/main ;;
      *rev-parse*--verify*) printf '%s\\n' aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa ;;
    esac
    exit 0 ;;
  *" $cand "*tailscale\\ status*) log "$@"; printf '%s\\n' '{tailscale}'; exit 0 ;;
  *" $cand "*tailscale\\ debug\\ prefs*) log "$@"; echo '{{"RunSSH": true}}'; exit 0 ;;
  *" $cand "*) case "$1" in exec)
    log "$@"
    [ "$fail" != exec ] || {{ echo "replacement exec failed" >&2; exit 1; }}
    case "$fail $*" in
      "origin "*"git -C /project remote get-url origin"*|"trust "*host:trust*)
        echo "replacement $fail failed" >&2; exit 1 ;;
    esac
    exit 0 ;; esac ;;
esac
exec "${{0%/*}}/docker-replacement-base" "$@"
""",
    )


def test_codex_backup_does_not_relax_project_mounts(tmp_path: Path) -> None:
    env, log = _harness(tmp_path)
    guest = _live_project_guest(env, tmp_path)
    guest["FIXTURE_MOUNTS"] = json.dumps(
        [
            m
            for m in json.loads(guest["FIXTURE_MOUNTS"])
            if m["Destination"] != "/home/dev/.codex"
        ]
    )
    result = _run_up(
        guest,
        target="pc",
        project="ray-manaloto/cpp-core",
        codex_state_backed_up="true",
    )
    assert result.returncode and "unexpected persistent mounts" in result.stderr
    assert not any(a.startswith(("stop ", "create ", "rm ")) for _, a in _records(log))


@pytest.mark.parametrize("kind", ["ACTIVE_EXECS", "ACTIVE_SESSIONS"])
def test_project_recreate_defers_for_live_sessions_with_the_real_helpers(
    tmp_path: Path, kind: str
) -> None:
    # No helper is stubbed: the real session_gate reads the live guest, writes the pending record
    # under the project key and returns before the guest is stopped, removed or replaced.
    env, log = _harness(tmp_path)
    result = _run_up(
        _live_project_guest(env, tmp_path, **{kind: "true"}),
        target="pc",
        project="ray-manaloto/cpp-core",
    )

    assert result.returncode == 0, result.stderr
    assert "WARN recreate deferred: " in result.stderr
    records = [args for _, args in _records(log)]
    assert not any(
        a.startswith(("stop ", "rm ", "create ", "pause ")) or "run -d" in a
        for a in records
    ), records
    marker = (
        Path(env["XDG_STATE_HOME"])
        / "dotfiles-v2/lockstep/pending-recreate-proj-cpp-core.json"
    )
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["key"] == "proj-cpp-core"
    assert data["exec_sessions"] + data["ssh_logins"] > 0


@pytest.mark.parametrize("kind", ["EXEC_APPEARS_ON_PAUSE", "SSH_APPEARS_ON_PAUSE"])
def test_project_session_appearing_during_the_pause_unpauses_and_defers(
    tmp_path: Path, kind: str
) -> None:
    env, log = _harness(tmp_path)
    result = _run_up(
        _live_project_guest(env, tmp_path, **{kind: "true"}),
        target="pc",
        project="ray-manaloto/cpp-core",
    )

    assert result.returncode == 0, result.stderr
    assert "WARN recreate deferred: " in result.stderr
    records = [args for _, args in _records(log)]
    assert any(a.startswith("pause ") for a in records)
    assert any(a.startswith("unpause ") for a in records)
    assert not any(a.startswith(("stop ", "rm ", "create ")) for a in records)
    assert not Path(env["PAUSED_STATE"]).exists()


@pytest.mark.parametrize("step", ["create", "start", "exec", "origin", "trust"])
def test_project_recreate_whose_replacement_fails_is_not_success(
    tmp_path: Path, step: str
) -> None:
    env, log = _harness(tmp_path)
    guest = _live_project_guest(env, tmp_path)
    _with_replacement_that_starts(guest, step)
    marker = _pending(env, "proj-cpp-core")
    marker.parent.mkdir(parents=True)
    marker.write_text('{"since_unix":1}')
    result = _run_up(guest, target="pc", project="ray-manaloto/cpp-core")
    assert result.returncode != 0
    assert f"replacement {step} failed" in result.stderr
    assert marker.read_text() == '{"since_unix":1}'
    records = [args for _, args in _records(log)]
    if step == "origin":
        assert not any("run -q host:trust" in args for args in records)
    # The old guest is restarted and never removed.
    assert records[-1] == "start existing-container-id", records
    assert "rm existing-container-id" not in records


def test_a_crash_looping_project_guest_gets_its_restart_policy_back_when_kept(
    tmp_path: Path,
) -> None:
    # #1051: restarts are turned off to settle the loop; the project path keeps the stopped old guest
    # and restarts it when the replacement fails, so its policy must be back before that start.
    env, log = _harness(tmp_path)
    guest = _live_project_guest(env, tmp_path, RESTARTING="true")
    _with_replacement_that_starts(guest, "create")
    result = _run_up(guest, target="pc", project="ray-manaloto/cpp-core")
    assert result.returncode != 0
    records = [args for _, args in _records(log)]
    no = records.index("update --restart=no existing-container-id")
    back = records.index("update --restart=unless-stopped existing-container-id")
    assert no < back < len(records) - 1, records
    assert records[-1] == "start existing-container-id", records
    assert "rm existing-container-id" not in records


def test_project_idle_guest_is_paused_before_it_is_stopped(tmp_path: Path) -> None:
    env, log = _harness(tmp_path)
    guest = _live_project_guest(env, tmp_path)
    _with_replacement_that_starts(guest)
    result = _run_up(guest, target="pc", project="ray-manaloto/cpp-core")
    assert result.returncode == 0, result.stderr
    verbs = [args.split()[0] for _, args in _records(log) if args.split()]
    assert "pause" in verbs and "stop" in verbs
    assert verbs.index("pause") < verbs.index("stop")
    assert not Path(env["PAUSED_STATE"]).exists()


def test_first_project_launch_trusts_the_verified_checkout(tmp_path: Path) -> None:
    env, log = _harness(tmp_path)
    guest = _live_project_guest(env, tmp_path, SIMULATE_EXISTING="false")
    _with_replacement_that_starts(guest)
    result = _run_up(guest, target="pc", project="ray-manaloto/cpp-core")
    assert result.returncode == 0, result.stderr
    commands = "\n".join(cmd for _, cmd in _records(log) if cmd.startswith("exec "))
    clone = commands.index("git clone -q")
    verify = commands.index("git -C /project remote get-url origin")
    assert commands.index("mise -E container,linux bootstrap") < clone < verify
    assert verify < commands.index("run -q host:trust")


PROJECT_LOCK_DRIVER = """
source "$LIB"
host=pc name=proj-x
pc_docker=(bash -c 'echo daemon1' --)
case "$1" in
hold) take_project_lock && echo held && sleep 60 ;;
try) take_project_lock && { echo acquired; release_project_lock; } ;;
retain) take_project_lock && retain_project_lock && echo retained ;;
group) take_project_lock && trap 'release_project_lock && echo released' EXIT && trap 'sleep 1; exit 129' HUP && echo held && sleep 60 ;;
lost) take_project_lock && trap 'echo trapped; exit 143' TERM && { (sleep 2; kill -KILL "$project_lock_ssh_pid") & } && sleep 30 && echo finished ;;
esac
"""


@pytest.mark.skipif(
    shutil.which("flock") is None, reason="needs flock(1) (the pc guest runs it)"
)
def test_project_lock_ends_with_its_holder_and_never_robs_a_live_one(
    tmp_path: Path,
) -> None:
    """Kernel flock held by one ssh session: a live holder refuses, a SIGKILLed holder frees it, retain leaves a marker."""
    _write_executable(
        tmp_path / "ssh",
        '#!/bin/sh\nwhile [ "$1" = -o ]; do shift 2; done\nshift\nexec sh -c "$1"\n',
    )
    driver = tmp_path / "driver.sh"
    driver.write_text(PROJECT_LOCK_DRIVER, encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "LIB": str(REPO_ROOT / "tasks/lib/project-lock.sh"),
        "DOTFILES_PROJECT_LOCK_ROOT": str(tmp_path / "locks"),
        "TMPDIR": str(tmp_path),
    }

    def run(mode: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(driver), mode],
            env=env,
            text=True,
            capture_output=True,
            check=False,
            timeout=90,
        )

    holder = subprocess.Popen(
        ["bash", str(driver), "hold"],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "held"
        busy = run("try")
        assert busy.returncode != 0 and "a live run holds it" in busy.stderr
        holder.kill()  # SIGKILL: no trap runs, as when the real run is killed
        holder.wait()
        freed = run("try")
        for _ in range(20):
            if "acquired" in freed.stdout:
                break
            freed = run("try")
        assert "acquired" in freed.stdout, freed.stderr
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(holder.pid, signal.SIGKILL)
    # A signal to the whole process group (closed terminal, harness timeout) must not end the lock session before the
    # holder's own EXIT recovery releases it, or the release would find the session gone and leave the retained marker.
    grouped = subprocess.Popen(
        ["bash", str(driver), "group"],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert grouped.stdout is not None
        assert grouped.stdout.readline().strip() == "held"
        # Let the holder reach its foreground command, as a real run would be in one. Its HUP trap waits a second before
        # the EXIT release, so a session that the signal killed is certainly gone by then.
        time.sleep(1)
        os.killpg(grouped.pid, signal.SIGHUP)
        assert "released" in grouped.communicate(timeout=60)[0]
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(grouped.pid, signal.SIGKILL)
    assert not (tmp_path / "locks/daemon1/proj-x").is_symlink()
    # The session is lost while the holder blocks in a foreground command: the monitor stops it, its TERM trap runs.
    lost = run("lost")
    assert "trapped" in lost.stdout and "finished" not in lost.stdout, lost.stderr
    assert "was lost" in lost.stderr
    # A lost lock leaves the retained marker, so no other run starts until someone verifies the guest and clears it.
    marker = tmp_path / "locks/daemon1/proj-x"
    assert marker.is_symlink()
    assert "retained it on purpose" in run("try").stderr
    marker.unlink()
    kept = run("retain")
    for _ in range(
        20
    ):  # the lost session's remote shell frees the flock a moment after the holder ends
        if "retained" in kept.stdout:
            break
        kept = run("retain")
    assert "retained" in kept.stdout, kept.stderr
    again = run("try")
    assert again.returncode != 0 and "retained it on purpose" in again.stderr


def test_project_up_pins_to_the_export_commit_and_refuses_other_roots(
    tmp_path: Path,
) -> None:
    """project-up builds from the commit the launcher verified, so the trusted root must be a commit-named export."""
    sha = "a" * 40
    pinned = tmp_path / sha
    pinned.mkdir()
    task = REPO_ROOT / "tasks/container/project-up"

    def run(root: Path, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(task)],
            env={
                **os.environ,
                "usage_repo": "skills",
                "DOTFILES_TRUSTED_ROOT": str(root),
                **dict.fromkeys(extra, "true"),
            },
            text=True,
            capture_output=True,
            check=False,
        )

    dry = run(pinned, "usage_dry_run")
    assert dry.returncode == 0, dry.stderr
    assert f"would fetch {sha} from" in dry.stdout
    assert (
        f"-C {pinned} run container:up --host pc --project ray-manaloto/skills --ref main"
        in dry.stdout
    )
    bad = run(tmp_path, "usage_dry_run")
    assert bad.returncode == 2 and "not a commit-named trusted export" in bad.stderr


def _project_guest_mounts(extra_binds: list[list[Any]]) -> list[dict[str, Any]]:
    mounts: list[dict[str, Any]] = [
        {"Type": "volume", "Name": f"proj-kb-{s}", "Destination": d, "RW": True}
        for s, d in (
            ("board", "/home/dev/.config/board"),
            ("build", "/build"),
            ("claude", "/home/dev/.claude"),
            ("codex", "/home/dev/.codex"),
            ("opencode", "/home/dev/.local/share/opencode"),
            ("zcode", "/home/dev/.zcode"),
            ("tailscale", "/home/dev/.local/state/tailscale"),
            ("workspace", "/workspace"),
            ("project", "/project"),
            ("agy", "/home/dev/.gemini/antigravity-cli"),
        )
    ]
    mounts.append(
        {
            "Type": "bind",
            "Source": "/keys",
            "Destination": "/run/agent-secrets",
            "RW": False,
        }
    )
    mounts += [
        {"Type": "bind", "Source": s, "Destination": d, "RW": rw}
        for s, d, rw in extra_binds
    ]
    return mounts


@pytest.mark.parametrize(
    ("label", "accepted"),
    [(None, False), ("[]", False), ("retired", True), ("not json", False)],
)
def test_mount_preflight_accepts_a_retired_bind_only_from_the_applied_record(
    tmp_path: Path, label: str | None, accepted: bool
) -> None:
    """Retiring a guest-state bind: the old guest still mounts it, and only its creation record vouches for it."""
    kept = [
        "/h/.local/state/dotfiles-v2/guests/proj-kb/state",
        "/home/dev/.local/state/guest-state",
        True,
    ]
    retired = ["/h/dev/kb.noindex", "/h/dev/kb.noindex", True]
    labels: dict[str, str] = {}
    if label == "retired":
        labels["io.dotfiles-v2.guest-binds"] = json.dumps([kept, retired])
    elif label is not None:
        labels["io.dotfiles-v2.guest-binds"] = label
    (tmp_path / "mounts.json").write_text(
        json.dumps(_project_guest_mounts([kept, retired]))
    )
    (tmp_path / "labels.json").write_text(json.dumps(labels))
    script = "\n".join(
        [
            "set -euo pipefail",
            (REPO_ROOT / "tasks/lib/guest-state.sh").read_text(),
            _function_source("require_persistent_mounts"),
            f"""
            name=proj-kb project_repo=fixture/kb guest_id=abc
            guest_extra_mounts='{json.dumps([kept])}'
            docker_stub() {{
                case "$4" in
                    '{{{{json .Mounts}}}}') cat {tmp_path}/mounts.json ;;
                    '{{{{json .Config.Labels}}}}') cat {tmp_path}/labels.json ;;
                    *) exit 9 ;;
                esac
            }}
            require_persistent_mounts {REPO_ROOT}/docker/ubuntu /keys "" false docker_stub
            echo accepted
            """,
        ]
    )
    res = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=False
    )
    assert (res.returncode == 0) == accepted, res.stderr
    if not accepted:
        assert "unexpected persistent mounts" in res.stderr


@pytest.mark.parametrize(
    ("applied", "recreate"),
    [("desired", False), ("retired", True), (None, True)],
)
def test_needs_recreate_replaces_a_guest_whose_applied_binds_differ(
    tmp_path: Path, applied: str | None, recreate: bool
) -> None:
    """A guest that still carries a retired bind (desired binds a strict subset) is recreated."""
    from test_container_sync_fanout import _guest_inspect

    kept = ["/h/state", "/home/dev/.local/state/guest-state", True]
    retired = ["/h/dev/kb.noindex", "/h/dev/kb.noindex", True]
    hostconfig = _guest_inspect(pc=True)["HostConfig"]
    hostconfig["ExtraHosts"] = ["proj-kb-pc:127.0.1.1"]
    labels = {}
    if applied == "desired":
        labels["io.dotfiles-v2.guest-binds"] = json.dumps([kept])
    elif applied == "retired":
        labels["io.dotfiles-v2.guest-binds"] = json.dumps([kept, retired])
    env = [
        "MISE_ENV=container",
        "DOTFILES_TS_UDP_PORT=41700",
        "DOTFILES_TS_PROXY_PORT=10550",
        "DOTFILES_GUEST_NAME=proj-kb",
    ]
    (tmp_path / "hostconfig.json").write_text(json.dumps(hostconfig))
    (tmp_path / "config.json").write_text(
        json.dumps({"Hostname": "proj-kb-pc", "Env": env, "Labels": labels})
    )
    (tmp_path / "full.json").write_text(
        json.dumps(
            {
                "Config": {"Env": env},
                "Mounts": [
                    {"Type": "bind", "Source": s, "Destination": d, "RW": rw}
                    for s, d, rw in [kept, retired]
                ],
            }
        )
    )
    guest_state = {"binds": [kept], "env": {}, "mkdirs": [], "tools": [], "daemons": []}
    script = "\n".join(
        [
            (REPO_ROOT / "tasks/lib/guest-state.sh").read_text(),
            _function_source("needs_recreate"),
            f"""
            root={REPO_ROOT} guest_id=abc ts_udp_port=41700 ts_proxy_port=10550
            guest_state='{json.dumps(guest_state)}'
            docker_stub() {{
                case "$4" in
                    '{{{{.Image}}}}') echo sha256:want ;;
                    '{{{{json .HostConfig}}}}') cat {tmp_path}/hostconfig.json ;;
                    '{{{{json .Config}}}}') cat {tmp_path}/config.json ;;
                    '{{{{json .}}}}') cat {tmp_path}/full.json ;;
                    *) exit 9 ;;
                esac
            }}
            needs_recreate sha256:want proj-kb-pc false true docker_stub
            """,
        ]
    )
    res = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=False
    )
    assert res.returncode == (0 if recreate else 1), res.stderr


def _env_publish_script(tmp_path: Path, body: str) -> subprocess.CompletedProcess[str]:
    """publish/restore/commit_guest_env and finish_project with an ssh that runs the remote command locally.

    SSH_FAIL_AFTER=1 runs the remote command and then reports 255, as a connection lost after the remote mv does.
    The remote command runs under zsh when present: pc's login shell, whose nomatch option fails an unmatched glob.
    """
    remote_shell = shutil.which("zsh") or "bash"
    etc = tmp_path / "etc"
    etc.mkdir(exist_ok=True)
    guest_state = {
        "binds": [[str(etc), "/etc/dotfiles-v2-guest", False]],
        "env": {"QMD_PORT": "8181"},
        "mkdirs": [],
        "tools": [],
        "daemons": [],
    }
    script = "\n".join(
        [
            "set -euo pipefail",
            *map(
                _function_source,
                (
                    "publish_guest_env",
                    "restore_guest_env",
                    "commit_guest_env",
                    "restart_stopped_guest",
                    "finish_project",
                ),
            ),
            f"""
            guest_env_dir= guest_env_backup= name=proj-kb host=pc
            guest_state='{json.dumps(guest_state)}'
            ssh() {{ shift 3; {remote_shell} -c "$1"; local rc=$?; if [[ ${{SSH_FAIL_AFTER:-0}} == 1 ]]; then return 255; fi; return $rc; }}
            pc_docker=(docker_stub)
            docker_stub() {{ echo "$*" >>{tmp_path}/calls; }}
            release_pause() {{ :; }}
            project_lock_quiesce() {{ :; }}
            release_project_lock() {{ :; }}
            catch_up_project() {{ :; }}
            cleanup_build_metadata() {{ :; }}
            profile_tmp_dir={tmp_path}/profile
            previous_id= candidate_id= reused_guest_id= workspace_before= stopped_guest_id=
            {body}
            """,
        ]
    )
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=False
    )


def test_env_publish_rolls_back_after_an_ambiguous_ssh_failure(tmp_path: Path) -> None:
    """The remote mv ran, then ssh reported failure: the old guest still gets its own env file back."""
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/env.sh").write_text("old\n")
    res = _env_publish_script(
        tmp_path,
        "trap finish_project EXIT\nSSH_FAIL_AFTER=1 publish_guest_env pc || exit 1",
    )
    assert res.returncode == 1, res.stderr
    assert (tmp_path / "etc/env.sh").read_text() == "old\n"
    assert not list((tmp_path / "etc").glob("env.sh.prev*"))


def test_env_publish_never_applies_an_earlier_runs_backup(tmp_path: Path) -> None:
    """A backup an earlier run left never blocks a publish, and this run's rollback restores its own backup, not it."""
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/env.sh").write_text("current\n")
    (tmp_path / "etc/env.sh.prev.1.2").write_text("stale\n")
    res = _env_publish_script(
        tmp_path, "trap finish_project EXIT\npublish_guest_env pc\nexit 1"
    )
    assert res.returncode == 1, res.stderr
    assert (tmp_path / "etc/env.sh").read_text() == "current\n"
    assert not list((tmp_path / "etc").glob("env.sh.prev*"))


def test_env_publish_restores_an_already_stopped_old_guest(tmp_path: Path) -> None:
    """The old guest was stopped before the run (stopped_guest_id empty): a failed candidate still restores env.sh."""
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/env.sh").write_text("old\n")
    res = _env_publish_script(
        tmp_path,
        "trap finish_project EXIT\npublish_guest_env pc\n"
        '[[ $(cat "${guest_env_dir}/env.sh") == *QMD_PORT* ]]\nexit 1',
    )
    assert res.returncode == 1, res.stderr
    assert (tmp_path / "etc/env.sh").read_text() == "old\n"
    assert not (tmp_path / "calls").exists()  # nothing to restart


def test_env_publish_keeps_the_new_env_after_success(tmp_path: Path) -> None:
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/env.sh").write_text("old\n")
    res = _env_publish_script(
        tmp_path,
        "trap finish_project EXIT\npublish_guest_env pc\ncommit_guest_env\nexit 0",
    )
    assert res.returncode == 0, res.stderr
    assert "QMD_PORT='8181'" in (tmp_path / "etc/env.sh").read_text()
    assert not list((tmp_path / "etc").glob("env.sh.prev*"))
