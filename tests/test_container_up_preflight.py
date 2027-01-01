"""Focused non-live proofs for container:up's image and recreation boundaries."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTAINER_UP = REPO_ROOT / "tasks/container/up"
PC_IMAGE_ID = "sha256:" + "a" * 64
MAC_IMAGE_ID = "sha256:" + "b" * 64
OLD_IMAGE_ID = "sha256:" + "c" * 64
PC_STANDARD_IMAGE_ID = "sha256:" + "d" * 64
# D46 host-equivalent guest flags, in launch order (tasks/lib/guest-run-flags.sh).
MAC_GUEST_FLAGS = (
    "--init -e container=docker --privileged"
    " --security-opt seccomp=unconfined --security-opt apparmor=unconfined"
    " --pid host --ipc host --network host --cgroupns host"
    " --ulimit memlock=-1 --ulimit nofile=1048576 --ulimit core=-1 --ulimit rtprio=99"
)
PC_GUEST_FLAGS = (
    MAC_GUEST_FLAGS
    + " --mount type=bind,src=/sys/kernel/tracing,dst=/sys/kernel/tracing"
    " --mount type=bind,src=/sys/kernel/debug,dst=/sys/kernel/debug"
    " --mount type=bind,src=/sys/fs/bpf,dst=/sys/fs/bpf"
    " --mount type=bind,src=/sys/kernel/btf,dst=/sys/kernel/btf,readonly"
)


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _harness(
    tmp_path: Path, *, preflight_fails: bool = False
) -> tuple[dict[str, str], Path]:
    tools = tmp_path / "bin"
    tools.mkdir()
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "claude-oauth-token").write_text("fixture", encoding="utf-8")
    log = tmp_path / "docker.log"
    builder_log = tmp_path / "builder.log"
    tag_state = tmp_path / "tag-state"
    cuda_build_done = tmp_path / "cuda-build-done"
    cuda_run_done = tmp_path / "cuda-run-done"
    standard_snapshot_done = tmp_path / "standard-snapshot-done"
    singleton_state = tmp_path / "singleton-state"

    _write_executable(
        tools / "docker",
        """#!/bin/sh
# One log line is one critical section: printf flushes a line over the stdio buffer size (1 KiB)
# in several write calls, and the concurrent mac and pc daemons would interleave them.
log_line() {
  tries=0
  until (set -C && : >"$DOCKER_LOG.lock") 2>/dev/null; do
    tries=$((tries + 1))
    [ "$tries" -lt 100000 ] || { echo 'fake docker: stale docker.log lock' >&2; exit 97; }
  done
  printf '%s\\t%s\\n' "$1" "$2" >>"$DOCKER_LOG"
  rm -f "$DOCKER_LOG.lock"
}
log_line "${DOCKER_HOST:-desktop}" "$*"
if [ "${1:-}" = --context ] && [ "${2:-}" = desktop-linux ]; then shift 2; fi
[ -z "${DOCKER_CONTEXT:-}" ] || exit 98
if [ "${1:-}" = info ]; then echo fixture-daemon; exit 0; fi
if [ "${1:-} ${2:-}" = "image ls" ]; then
  [ "${IMAGE_LS_FAIL:-false}" != true ] || exit 1
  [ "${TAG_EXISTS:-false}" != true ] || echo "$OLD_IMAGE_ID"
  exit 0
fi
if [ "${1:-} ${3:-} ${4:-}" = "inspect {{.Image}} $OLD_CONTAINER_ID" ]; then echo "$OLD_IMAGE_ID"; exit 0; fi
if [ "${1:-}" = tag ]; then [ "${TAG_FAIL:-false}" != true ] || exit 1; exit 0; fi
# Without force Docker refuses to remove an image that a container was started from.
if [ "${1:-} ${2:-}" = "image rm" ]; then [ "${IMAGE_RM_FAIL:-false}" != true ] || exit 1; exit 0; fi
if [ "${1:-} ${2:-}" = "image inspect" ] && [ "$4" = '{{.Os}}/{{.Architecture}}' ]; then
  platform=linux/arm64
  [ -z "${DOCKER_HOST:-}" ] || platform=linux/amd64
  echo "${IMAGE_PLATFORM-$platform}"
  exit "${INSPECT_IMAGE_RC:-0}"
fi
case " $* " in
  *' buildx build '*)
  metadata= iidfile= image_id=
  [ -n "${DOCKER_HOST:-}" ] && image_id="$PC_STANDARD_IMAGE_ID" || image_id="$MAC_IMAGE_ID"
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --metadata-file) shift; metadata="$1" ;;
      --iidfile) shift; iidfile="$1" ;;
      --target) shift; [ "$1" = pc-cuda ] && image_id="$PC_IMAGE_ID" ;;
    esac
    shift
  done
  # Without -t Docker names the image after its own ID.
  printf '{"image.name":"%s"}\\n' "${BUILT_NAME:-moby-dangling@$image_id}" >"$metadata"
  printf '%s\\n' "$image_id" >"$iidfile"
  if [ "${BUILD_ORDER_MODE:-false}" = true ] && [ -n "${DOCKER_HOST:-}" ]; then
    if [ "$image_id" = "$PC_STANDARD_IMAGE_ID" ]; then
      marker="$CUDA_BUILD_DONE"
      [ "${RACE_MODE:-false}" != true ] || marker="$CUDA_RUN_DONE"
      i=0
      while [ ! -e "$marker" ] && [ "$i" -lt 300 ]; do sleep 0.05; i=$((i + 1)); done
      [ -e "$marker" ] || exit 91
    fi
  fi
  printf '%s\\n' "$image_id" >"$TAG_STATE"
  log_line "${DOCKER_HOST:-desktop}" "BUILD_DONE $image_id"
  printf '%s\\t%s\\n' "${DOCKER_HOST:-desktop}" "${BUILDX_BUILDER:-unset}" >>"$BUILDX_LOG"
  [ "$image_id" != "$PC_IMAGE_ID" ] || : >"$CUDA_BUILD_DONE"
  exit 0
  ;;
esac
if [ "${SIMULATE_EXISTING:-false}" = true ] && [ ! -f "$SINGLETON_STATE" ]; then
  printf '%s|false|true|%s\\n' "$OLD_CONTAINER_ID" "$OLD_IMAGE_ID" >"$SINGLETON_STATE"
fi
if [ "${1:-}" = container ] && [ "${2:-}" = ls ]; then
  if [ "${SIMULATE_EXISTING:-false}" = true ] && [ -f "$SINGLETON_STATE" ]; then
    IFS='|' read -r singleton_id singleton_cuda singleton_running singleton_image <"$SINGLETON_STATE"
    [ "$singleton_id" = none ] || printf '%s\\n' "$singleton_id"
  fi
  exit 0
fi
if [ "${1:-}" = container ] && [ "${2:-}" = inspect ]; then
  if [ "${ACTIVE_EXECS:-false}" = true ] && [ "${4:-}" = '{{len .ExecIDs}}' ]; then printf '2\\n'; exit 0; fi
  if [ "${SIMULATE_EXISTING:-false}" = true ] && [ -f "$SINGLETON_STATE" ]; then
    IFS='|' read -r singleton_id singleton_cuda singleton_running singleton_image <"$SINGLETON_STATE"
    if [ "$singleton_id" != none ]; then
      case "${4:-}" in
        '{{json .Mounts}}') printf '%s\\n' "$FIXTURE_MOUNTS"; exit 0 ;;
        '{{.Image}}') printf '%s\\n' "$singleton_image"; exit 0 ;;
        '{{.Id}}') printf '%s\\n' "$singleton_id"; exit 0 ;;
        '{{len .ExecIDs}}')
          [ -z "${BAD_EXECS:-}" ] || { echo "$BAD_EXECS"; exit 0; }
          [ "${EXECIDS_FAIL:-false}" = true ] && exit 1
          if [ -e "$PAUSED_STATE" ]; then
            [ "${PAUSED_QUERY_FAIL:-false}" = true ] && exit 1
            [ "${EXEC_APPEARS_ON_PAUSE:-false}" = true ] && { printf '1\\n'; exit 0; }
          fi
          printf '0\\n'; exit 0 ;;
        '{{index .Config.Labels "io.dotfiles-v2.cuda"}}') printf '%s\\n' "$singleton_cuda"; exit 0 ;;
        '{{.State.Pid}}') [ "${MAINPID_FAIL:-false}" = true ] && exit 1; printf '1\\n'; exit 0 ;;
        '{{.State.Paused}}') [ "${ALREADY_PAUSED:-false}" = true ] && printf 'true\\n' || echo "${PAUSE_READ:-false}"; exit 0 ;;
        # Restart backoff as sampled on pc: Running=true, Restarting=true, Pid 0, and docker top/exec/pause refused.
        # After `update --restart=no` Docker runs the one scheduled restart, then the guest stays exited (also
        # observed on pc); RESTART_COMES_UP models a guest that comes up and stays up instead.
        '{{.State.Restarting}}|{{.State.Running}}|{{.State.Pid}}|{{len .ExecIDs}}')
          if [ "${RESTARTING:-false}" != true ]; then printf 'false|true|4242|0\\n'
          elif [ ! -e "$RESTART_UPDATED" ]; then printf 'true|true|%s|%s\\n' "${RESTART_PID:-0}" "${RESTART_EXECS:-0}"
          elif [ "${DIE_MID_SETTLE:-false}" = true ]; then
            # container:up is killed (TERM) while it polls with restarts off: signal its top-level shell
            # (command substitutions are forked copies with the same argv).
            p=$PPID top=
            for _ in 1 2 3 4; do
              case "$(ps -o args= -p "$p" 2>/dev/null)" in *tasks/container/up*) top=$p ;; esac
              p=$(ps -o ppid= -p "$p" 2>/dev/null | tr -d ' '); [ -n "$p" ] || break
            done
            [ -n "$top" ] && kill -TERM "$top" && : >"$TERM_SENT"
            printf 'true|true|0|0\\n'
          elif [ "${RESTART_NEVER_SETTLES:-false}" = true ]; then printf 'true|true|0|0\\n'
          elif [ "${RESTART_COMES_UP:-false}" = true ]; then printf 'false|true|4242|0\\n'
          else printf 'false|false|0|0\\n'; fi
          exit 0 ;;
        '{{.HostConfig.RestartPolicy.Name}}|{{.HostConfig.RestartPolicy.MaximumRetryCount}}')
          printf '%s\\n' "${RESTART_POLICY:-unless-stopped|0}"; exit 0 ;;
        # The name alone, as the first settle version read it (keeps red runs on that version comparable).
        '{{.HostConfig.RestartPolicy.Name}}') p="${RESTART_POLICY:-unless-stopped|0}"; printf '%s\\n' "${p%%|*}"; exit 0 ;;
        '{{.State.Running}}')
          [ -z "${EMPTY_RUNNING:-}" ] || [ ! -e "$TAG_STATE" ] || [ ! -f "$DOCKER_LOG.checked" ] || exit 0
          [ ! -e "$TAG_STATE" ] || touch "$DOCKER_LOG.checked"
          # A guest settled down with restarts off reads as stopped from then on.
          if [ "${RESTARTING:-false}" = true ] && [ -e "$RESTART_UPDATED" ] && [ "${RESTART_COMES_UP:-false}" != true ]; then
            printf 'false\\n'; exit 0
          fi
          printf '%s\\n' "$singleton_running"
          # The snapshot is complete only after its last read.
          if [ -n "${DOCKER_HOST:-}" ] && [ "${RACE_ROLE:-}" = standard ]; then : >"$STANDARD_SNAPSHOT_DONE"; fi
          exit 0 ;;
        '{{range .Mounts}}{{if and .RW (eq .Type "volume") (eq .Destination "/home/dev/.codex")}}{{.Name}}{{end}}{{end}}') printf '%s\\n' "${CODEX_VOLUME-dotfiles-v2-codex}"; exit 0 ;;
        '{{json .HostConfig}}') printf '{}\\n'; exit 0 ;;
        '{{index .Config.Labels "io.dotfiles-v2.project"}}') [ -n "${PROJECT_LABEL+x}" ] || exit 1; printf '%s\\n' "$PROJECT_LABEL"; exit 0 ;;
      esac
    fi
  fi
  exit 1
fi
if [ "${1:-}" = update ]; then
  case " $* " in *' --restart=no '*)
    : >"$RESTART_UPDATED"
    # The daemon applied the change but the client reports a failure (e.g. the ssh transport dropped).
    [ "${UPDATE_NO_APPLIES_THEN_FAILS:-false}" != true ] || exit 1 ;;
  esac
  exit 0
fi
if [ "${1:-}" = top ] || [ "${1:-}" = pause ]; then
  if [ "${RESTARTING:-false}" = true ] && { [ ! -e "$RESTART_UPDATED" ] || [ "${RESTART_COMES_UP:-false}" != true ]; }; then
    echo "Error response from daemon: Container ${3:-${2:-}} is restarting, wait until the container is running" >&2; exit 1
  fi
fi
if [ "${1:-}" = top ]; then
  [ -z "${BAD_TOP:-}" ] || { echo "$BAD_TOP"; exit 0; }
  # Like Docker, a ps column list without pid is an error.
  case "$*" in *pid*) ;; *) echo "Error response from daemon: Couldn't find PID field in ps output" >&2; exit 1 ;; esac
  # An idle guest as sampled on pc; 900 is the runtime outside the guest.
  printf 'PID PPID STAT COMMAND\\n1 900 Ssl tailscaled --tun=userspace-networking\\n'
  printf '3 900 Sl /opt/mise/installs/pitchfork/2.41.0/pitchfork supervisor run\\n5 900 Ssl herdr-core serve\\n6 5 Ssl herdr-core hold --socket x\\n'
  [ "${DETACHED_AGENT:-false}" != true ] || printf '20 900 Sl agy -i task\\n21 20 Sl node mcp\\n'
  [ "${HERDR_PANE:-false}" != true ] || printf '22 6 Ss /bin/zsh -l\\n23 22 Sl claude\\n'
  [ "${BELOW_SERVICE:-false}" != true ] || printf '24 3 Sl claude\\n'
  if [ -e "$PAUSED_STATE" ] && [ "${AGENT_APPEARS_ON_PAUSE:-false}" = true ]; then printf '25 900 Sl agy\\n'; fi
  if [ "${ACTIVE_SESSIONS:-false}" = true ] || { [ -e "$PAUSED_STATE" ] && [ "${SSH_APPEARS_ON_PAUSE:-false}" = true ]; }; then
    printf '2 1 Ss tailscaled be-child ssh --login-shell=/bin/bash\\n'
  fi
  exit 0
fi
if [ "${1:-}" = stop ] && [ -z "${BUILD_ORDER_MODE:-}" ]; then rm -f "$PAUSED_STATE"; exit 0; fi
if [ "${1:-}" = pause ]; then
  [ "${PAUSE_FAIL:-false}" = true ] && exit 1
  # The daemon applied the pause but the client saw an error (dropped ssh, timeout).
  [ "${PAUSE_APPLIED_BUT_ERRORS:-false}" = true ] && { : >"$PAUSED_STATE"; exit 1; }
  [ ! -e "$PAUSED_STATE" ] || exit 1
  : >"$PAUSED_STATE"; exit 0
fi
if [ "${1:-}" = unpause ]; then
  [ "${UNPAUSE_FAIL:-false}" != true ] || exit 1
  [ -e "$PAUSED_STATE" ] || exit 1
  rm -f "$PAUSED_STATE"; exit 0
fi
if [ "${1:-}" = rm ] && [ "${RM_FAIL:-false}" = true ]; then
  echo "Error response from daemon: removal failed" >&2; exit 1
fi
if [ "${1:-}" = stop ]; then
  # Simulate one concurrent replacement taking the old guest down. Exactly one
  # caller can claim an ID because a noclobber create is atomic: no lock, sleep or retry.
  [ -f "$SINGLETON_STATE" ] || exit 1
  IFS='|' read -r rm_id _ <"$SINGLETON_STATE"
  [ "$rm_id" = "${2:-}" ] || exit 1
  (set -C && : >"${SINGLETON_STATE}.claimed.${rm_id}") 2>/dev/null || exit 1
  tmp_state="${SINGLETON_STATE}.tmp.$$"
  printf 'none|false|false|\\n' >"$tmp_state"
  mv -f "$tmp_state" "$SINGLETON_STATE"
  rm -f "$PAUSED_STATE"
  exit 0
fi
if [ "${1:-}" = run ] && [ "${2:-}" = --rm ]; then
  [ -z "${DOCKER_DEFAULT_PLATFORM:-}" ] || exit 98
  [ "${PREFLIGHT_FAIL:-false}" = true ] && exit 42
  exit 0
fi
if [ "${1:-}" = create ] || { [ "${1:-}" = run ] && [ "${2:-}" = -d ]; }; then
  if [ "${SIMULATE_EXISTING:-false}" = true ] && [ "${RACE_MODE:-false}" = true ]; then
    for image_id; do :; done
    cuda=false
    case " $* " in *' --gpus '*) cuda=true ;; esac
    tmp_state="${SINGLETON_STATE}.tmp.$$"
    printf 'created-%s|%s|true|%s\\n' "$image_id" "$cuda" "$image_id" >"$tmp_state"
    mv -f "$tmp_state" "$SINGLETON_STATE"
    : >"$CUDA_RUN_DONE"
  fi
  exit 17
fi
exit 0
""",
    )
    _write_executable(
        tools / "ssh",
        """#!/bin/sh
case "$*" in
  *project-locks*) echo "${LOCK_REPLY:-LOCKED}"; cat >/dev/null ;;
  *agents:register*) printf '%s' "$KEYS" ;;
  *'printf "%s" "$HOME"'*) printf '/tmp/pc-home' ;;
  *'test -s'*) exit 0 ;;
  *'bash -se -- '*) exec /bin/bash -c "$4" ;;
  *symbolic-ref*) printf 'dddddddddddddddddddddddddddddddddddddddd|main' ;;
  *FETCH_HEAD*) echo eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee ;;
esac
exit 0
""",
    )
    _write_executable(tools / "mise", '#!/bin/sh\nprintf %s "$KEYS"\n')
    _write_executable(tools / "uname", '#!/bin/sh\nprintf "Darwin\\n"\n')

    real_git = "/usr/bin/git"
    _write_executable(
        tools / "git",
        f"""#!/bin/sh
if [ "${{1:-}}" = -C ] && {{ [ "$2" = "$HOME/dev/containers/dotfiles-v2" ] || [ "$2" = /tmp/pc-home/dev/containers/dotfiles-v2 ]; }}; then
  case "$*" in *'checkout -q'*) printf 'git %s\\n' "$*" >>"$CHECKOUT_LOG" ;; esac
  case "$*" in
    *'checkout -q -B'*dddddddd*) exit 0 ;;
    *'checkout -q -B'*) [ "${{CHECKOUT_FAIL:-false}}" != true ] || exit 128 ;;
    *'rev-list -1 HEAD --not '*) [ "$7" = {"e" * 40} ] || echo {"e" * 40} ;; # guest at fetched tip
    *rev-parse*FETCH_HEAD*) echo {"e" * 40} ;;
    *'rev-parse -q --verify HEAD'*) echo {"d" * 40} ;;
    *symbolic-ref*) echo main ;;
  esac
  exit 0
fi
exec {real_git} "$@"
""",
    )
    local_repo = tmp_path / "dev/containers/dotfiles-v2/.git"
    local_repo.mkdir(parents=True)

    env = {
        **os.environ,
        "PATH": f"{tools}:{os.defpath}",
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "DOCKER_LOG": str(log),
        "BUILDX_LOG": str(builder_log),
        "TAG_STATE": str(tag_state),
        "CUDA_BUILD_DONE": str(cuda_build_done),
        "CUDA_RUN_DONE": str(cuda_run_done),
        "STANDARD_SNAPSHOT_DONE": str(standard_snapshot_done),
        "SINGLETON_STATE": str(singleton_state),
        "PAUSED_STATE": str(tmp_path / "paused-state"),
        "RESTART_UPDATED": str(tmp_path / "restart-updated"),
        "CHECKOUT_LOG": str(tmp_path / "checkout.log"),
        "TERM_SENT": str(tmp_path / "term-sent"),
        "DOTFILES_RESTART_SETTLE_TRIES": "2",
        "KEYS": str(keys),
        "PC_IMAGE_ID": PC_IMAGE_ID,
        "PC_STANDARD_IMAGE_ID": PC_STANDARD_IMAGE_ID,
        "MAC_IMAGE_ID": MAC_IMAGE_ID,
        "OLD_IMAGE_ID": OLD_IMAGE_ID,
        "OLD_CONTAINER_ID": "existing-container-id",
        "usage_allow_drift": "true",
        "BUILDX_BUILDER": "caller-selected",
        "FIXTURE_MOUNTS": json.dumps(
            [
                {
                    "Type": "volume",
                    "Name": f"dotfiles-v2-{suffix}",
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
                )
            ]
            + [
                {
                    "Type": "bind",
                    "Source": str(keys),
                    "Destination": "/run/agent-secrets",
                    "RW": False,
                },
                {
                    "Type": "bind",
                    "Source": "/tmp/pc-home/dev/containers/dotfiles-v2",
                    "Destination": "/workspace",
                    "RW": True,
                },
            ]
        ),
    }
    env.pop("DOCKER_HOST", None)
    env["DOCKER_CONTEXT"] = "caller-selected"
    # The Mac build runs under tasks/py/mac_build_guard.py (#649); stub its free-space reading.
    free_gib = tmp_path / "free-gib"
    free_gib.write_text("1000", encoding="utf-8")
    env["DOTFILES_GATE_TEST_HOOKS"] = "1"
    env["DOTFILES_MAC_BUILD_FREE_GIB_FILE"] = str(free_gib)
    if preflight_fails:
        env["PREFLIGHT_FAIL"] = "true"
    return env, log


def _run(
    target: str, env: dict[str, str], cwd: Path = REPO_ROOT
) -> subprocess.CompletedProcess[str]:
    if target == "mac":
        env = {
            **env,
            "FIXTURE_MOUNTS": env["FIXTURE_MOUNTS"].replace(
                "/tmp/pc-home", env["HOME"]
            ),
        }
    return subprocess.run(
        ["/bin/bash", str(CONTAINER_UP)],
        cwd=cwd,
        env={**env, "usage_target": target},
        text=True,
        capture_output=True,
        check=False,
    )


def _records(log: Path) -> list[tuple[str, str]]:
    records = []
    for line in log.read_text(encoding="utf-8").splitlines():
        daemon, command = line.split("\t", 1)
        records.append((daemon, command))
    return records


@pytest.mark.parametrize(
    ("target", "drift", "build"),
    [
        ("mac", "", True),
        ("pc", "", False),
        ("mac", "source", False),
        ("mac", "mode", False),
        ("mac", "volume", False),
        ("mac", "extra", False),
    ],
)
def test_desktop_inspect_mounts_before_build(tmp_path, target, drift, build):
    env, log = _harness(tmp_path)
    # Captured from desktop-linux inspect; only the private host home was replaced.
    mounts = json.loads((REPO_ROOT / "tests/fixtures/desktop-mounts.json").read_text())
    for mount in mounts:
        if mount["Destination"] == "/workspace":
            workspace = (
                tmp_path / "dev/containers/dotfiles-v2"
                if target == "mac"
                else Path("/tmp/pc-home/dev/containers/dotfiles-v2")
            )
            mount["Source"] = "/host_mnt" + str(workspace)
            if drift == "source":
                mount["Source"] += "-other"
        if mount["Destination"] == "/run/agent-secrets":
            mount["Source"] = "/host_mnt" + env["KEYS"]
            mount["RW"] = drift == "mode"
        if drift == "volume" and mount["Type"] == "volume":
            mount["Name"] += "-other"
    if drift == "extra":
        mounts.append(mounts[0])
    env.update(SIMULATE_EXISTING="true", FIXTURE_MOUNTS=json.dumps(mounts))
    proc = _run(target, env)
    commands = [command for _, command in _records(log)]
    assert any("buildx build" in c for c in commands) is build
    if not build:
        assert proc.returncode and "unexpected persistent mounts" in proc.stderr
        assert not any("rm -f" in c for c in commands)


@pytest.mark.parametrize("target", ["pc", "mac"])
@pytest.mark.parametrize(
    "case", ["unconfirmed", "missing", "same-image", "foreign", "readonly", "extra"]
)
def test_only_an_acknowledged_missing_codex_mount_can_migrate(
    tmp_path: Path, target: str, case: str
) -> None:
    env, log = _harness(tmp_path)
    mounts = json.loads(env["FIXTURE_MOUNTS"])
    codex = next(m for m in mounts if m["Destination"] == "/home/dev/.codex")
    if case == "foreign":
        codex["Name"] = "foreign-codex"
    elif case == "readonly":
        codex["RW"] = False
    else:
        mounts.remove(codex)
        env["CODEX_VOLUME"] = ""
    if case == "extra":
        mounts.append(mounts[0])
    if case == "same-image":
        env["OLD_IMAGE_ID"] = PC_STANDARD_IMAGE_ID if target == "pc" else MAC_IMAGE_ID
    env.update(SIMULATE_EXISTING="true", FIXTURE_MOUNTS=json.dumps(mounts))
    if case != "unconfirmed":
        env["usage_codex_state_backed_up"] = "true"
    migrate = case == "missing" and target == "pc"
    if migrate:
        from test_project_containers import _with_replacement_that_starts

        _with_replacement_that_starts(env, hostname="dotfiles-v2-pc")
    result = _run(target, env)
    assert (result.returncode == 0) == migrate, result.stderr
    if case in {"missing", "same-image"}:
        commands = [command for _, command in _records(log)]
        assert any(
            "create " in c and "dotfiles-v2-codex:/home/dev/.codex" in c
            for c in commands
        )
        # Other fake daemons refuse the replacement launch and must restore the old guest.
        if migrate:
            # The old image goes only after the container that used it.
            assert commands[-1].endswith(f"image rm moby-dangling@{OLD_IMAGE_ID}")
            assert commands[-2].endswith("rm existing-container-id")
        else:
            assert commands[-1].endswith("start existing-container-id")
    else:
        assert not {"pause", "stop", "create", "rm"}.intersection(_verbs(log))
        assert "unexpected persistent mounts" in result.stderr


@pytest.mark.parametrize("moved", [False, True])
def test_queued_mac_build_refuses_a_moved_checkout(tmp_path: Path, moved: bool) -> None:
    env, log = _harness(tmp_path)
    repo = tmp_path / "checkout"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=repo, env=env, text=True
        ).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    for path in (
        "docker/ubuntu/Dockerfile",
        "docker/ubuntu/apt-mirror-image.sh",
        "docker/ubuntu/guest-ports.jq",
        "docker/ubuntu/guest-ports.json",
        "docker/ubuntu/guest-state.jq",
        "docker/ubuntu/guest-state.json",
        "tasks/lib/apt-cache.sh",
        "tasks/lib/guest-state.sh",
        "tasks/lib/guest-run-flags.sh",
        "tasks/lib/pc-docker.sh",
        "tasks/lib/project-lock.sh",
        "tasks/lib/project-workspace.sh",
        "tasks/lib/shared-checkout.sh",
        "tasks/py/gate_slot.py",
        "tasks/py/mac_build_guard.py",
    ):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_bytes((REPO_ROOT / path).read_bytes())
        git("add", path)
    git("commit", "-qm", "selected")
    env["DOTFILES_LOCKSTEP_EXPECTED_SHA"] = git("rev-parse", "HEAD")
    git("remote", "add", "origin", str(repo))
    if moved:
        git("commit", "-qm", "next", "--allow-empty")
    env["usage_allow_drift"] = "false"
    log.touch()
    result = _run("mac", env, repo)
    assert ("checkout moved after lockstep selected" in result.stderr) is moved
    assert any("buildx build" in cmd for _, cmd in _records(log)) is not moved
    if moved:
        assert result.returncode != 0
    pin = env["DOTFILES_LOCKSTEP_EXPECTED_SHA"]
    assert moved or Path(env["CHECKOUT_LOG"]).read_text().endswith(pin + "\n")


def test_target_all_preflights_both_daemons_with_private_policy_and_built_ids(
    tmp_path: Path,
) -> None:
    env, log = _harness(tmp_path)
    result = _run("all", {**env, "usage_cuda": "true"})

    # The run stubs stop at container creation, before any host/container state changes.
    assert result.returncode != 0
    records = _records(log)
    pc = [args for host, args in records if host == "ssh://pc"]
    mac = [args for host, args in records if host == "desktop"]
    pc_build = next(args for args in pc if "buildx build" in args)
    mac_build = next(args for args in mac if "buildx build" in args)
    for build in (pc_build, mac_build):
        args = build.split()
        assert "--output=type=docker,compression=zstd" in args
        assert "--sbom=false" in args
        assert "--provenance=mode=max" in args
        assert "--metadata-file" in args
    assert "--builder default" in pc_build
    assert "--platform linux/amd64" in pc_build
    assert pc_build.count("--platform") == 1
    assert "--platform linux/arm64" in mac_build
    assert "--target pc-cuda" in pc_build
    pc_iid = pc_build.split("--iidfile ", 1)[1].split()[0]
    mac_iid = mac_build.split("--iidfile ", 1)[1].split()[0]
    assert pc_iid != mac_iid
    state = Path(env["XDG_STATE_HOME"]) / "dotfiles-v2/inventory"
    assert not list(state.glob(".buildx-*.metadata.*"))

    pc_preflight = next(args for args in pc if "run --rm" in args)
    mac_preflight = next(args for args in mac if "run --rm" in args)
    pc_launch = next(args for args in pc if "run -d" in args)
    mac_launch = next(args for args in mac if "run -d" in args)
    assert "-v dotfiles-v2-build:/build" in pc_launch
    assert "-v dotfiles-v2-build:/build" in mac_launch
    # D46: the exact host-equivalent flag block, kernel-fs binds on pc only.
    for command, image_id, flags in (
        (pc_preflight, PC_IMAGE_ID, PC_GUEST_FLAGS),
        (pc_launch, PC_IMAGE_ID, PC_GUEST_FLAGS),
        (mac_preflight, MAC_IMAGE_ID, MAC_GUEST_FLAGS),
        (mac_launch, MAC_IMAGE_ID, MAC_GUEST_FLAGS),
    ):
        assert image_id in command
        assert f" {flags} " in command, command
        assert command.count("--privileged") == 1
        assert "--cap-add" not in command
        assert "seccomp=/" not in command
    assert "/sys/kernel" not in mac_preflight + mac_launch
    # Launched guests resolve their own name; the preflight sets no hostname.
    for command, host in (
        (pc_launch, "dotfiles-v2-pc"),
        (mac_launch, "dotfiles-v2-mac"),
    ):
        assert f" --hostname {host} --add-host {host}:127.0.1.1 " in command, command
    for command in (pc_preflight, mac_preflight):
        assert "--hostname" not in command and "--add-host" not in command
    assert '--gpus device=0,"capabilities=compute,utility"' in pc_preflight
    assert "nvidia-smi -L" in pc_preflight
    assert "--gpus" not in mac_preflight
    assert "/usr/bin/true" in mac_preflight
    builder_records = Path(env["BUILDX_LOG"]).read_text(encoding="utf-8").splitlines()
    assert "ssh://pc\tunset" in builder_records
    assert "desktop\tunset" in builder_records
    assert "--builder desktop-linux" in mac_build


@pytest.mark.parametrize(
    ("target", "platform", "image"),
    [
        ("pc", "linux/amd64", PC_STANDARD_IMAGE_ID),
        ("mac", "linux/arm64", MAC_IMAGE_ID),
    ],
)
@pytest.mark.parametrize("fault", ["", "wrong", "inspect"])
def test_standard_build_checks_the_native_image_before_preflight(
    tmp_path: Path, target: str, platform: str, image: str, fault: str
) -> None:
    env, log = _harness(tmp_path)
    env.update(SIMULATE_EXISTING="true", DOCKER_DEFAULT_PLATFORM="linux/s390x")
    if fault == "wrong":
        env["IMAGE_PLATFORM"] = "linux/s390x"
    if fault == "inspect":
        env["INSPECT_IMAGE_RC"] = "1"
    result = _run(target, env)
    commands = [command for _, command in _records(log)]
    build = next(c for c in commands if "buildx build" in c)
    assert f"--platform {platform}" in build and build.count("--platform") == 1
    assert any("image inspect" in c and c.endswith(image) for c in commands)
    if fault:
        assert result.returncode != 0
        assert not {"run", "pause", "stop", "create", "rm"}.intersection(_verbs(log))
    else:
        assert "create" in _verbs(log), result.stderr


@pytest.mark.parametrize("target", ["pc", "mac"])
def test_failed_policy_preflight_keeps_existing_container(
    tmp_path: Path, target: str
) -> None:
    env, log = _harness(tmp_path, preflight_fails=True)
    result = _run(target, {**env, "SIMULATE_EXISTING": "true"})

    assert result.returncode != 0
    commands = [args for _, args in _records(log)]
    assert any("run --rm" in command for command in commands)
    assert not any("rm -f" in command or "run -d" in command for command in commands)
    assert sum("run --rm" in command for command in commands) == 1
    state = Path(env["XDG_STATE_HOME"]) / "dotfiles-v2/inventory"
    assert not list(state.glob(f".buildx-{target}.metadata.*"))


@pytest.mark.parametrize("target", ["pc", "mac"])
def test_failed_launch_restores_the_existing_container(
    tmp_path: Path, target: str
) -> None:
    env, log = _harness(tmp_path)
    result = _run(target, {**env, "SIMULATE_EXISTING": "true"})

    assert (
        result.returncode != 0
    )  # launch stub stops before a live container is created.
    records = _records(log)
    commands = [args for _, args in records]
    preflight_index = next(i for i, args in enumerate(commands) if "run --rm" in args)
    assert "rm" not in _verbs(log)
    assert preflight_index < _verbs(log).index("stop") < _verbs(log).index("create")
    assert commands[-1].endswith("start existing-container-id")


# What keeps a guest: the number in the marker and the words in the message.
LIVE = {
    "ACTIVE_SESSIONS": ("ssh_logins", "1 SSH logins"),
    "ACTIVE_EXECS": ("exec_sessions", "2 exec sessions"),
    "DETACHED_AGENT": (
        "other_programs",
        "1 programs with those of exec sessions: agy (detached)",
    ),
    "HERDR_PANE": (
        "other_programs",
        "1 programs with those of exec sessions: zsh (below herdr-hold)",
    ),
    "BELOW_SERVICE": (
        "other_programs",
        "1 programs with those of exec sessions: claude (below pitchfork)",
    ),
}


def _pending(env: dict[str, str], key: str) -> Path:
    return (
        Path(env["XDG_STATE_HOME"])
        / f"dotfiles-v2/lockstep/pending-recreate-{key}.json"
    )


@pytest.mark.parametrize("target", ["pc", "mac"])
@pytest.mark.parametrize("allow", [False, True])
@pytest.mark.parametrize("kind", LIVE)
def test_recreate_defers_for_a_guest_with_live_sessions(
    tmp_path: Path, target: str, allow: bool, kind: str
) -> None:
    env, log = _harness(tmp_path)
    # A bare docker exec shows only in .ExecIDs; everything else only in docker top.
    extra = {"SIMULATE_EXISTING": "true", kind: "true"}
    if allow:
        extra["usage_allow_active_sessions"] = "true"
    result = _run(target, {**env, **extra})

    stopped = "stop" in _verbs(log)
    marker = _pending(env, target)
    if allow:
        assert stopped
        assert not marker.exists()
    else:
        assert result.returncode == 0
        assert "WARN recreate deferred: " in result.stderr
        assert not stopped
        data = json.loads(marker.read_text(encoding="utf-8"))
        assert data["key"] == target
        assert data[LIVE[kind][0]] > 0
        assert LIVE[kind][1] in result.stderr


BUILT = {"pc": PC_STANDARD_IMAGE_ID, "mac": MAC_IMAGE_ID}


def _image_steps(log: Path) -> list[str]:
    """The steps that decide whether the old image survives, in order."""
    steps = []
    for _, args in _records(log):
        args = args.removeprefix("--context desktop-linux ")
        if "buildx build" in args:
            # #1937: with containerd's image store a build with a name drops the image that had it, even one in use.
            assert not {"-t", "--tag"}.intersection(args.split())
            steps.append("build")
        elif args.startswith("tag "):
            steps.append(args)
        elif args.startswith("image rm"):
            # Never with force, and never by ID alone: that deletes an image somebody named by hand as well.
            assert args.startswith("image rm moby-dangling@sha256:")
            steps.append(f"drop {args.split('@')[1]}")
        elif args == "rm existing-container-id":
            steps.append("remove old container")
    return steps


@pytest.mark.parametrize("target", ["pc", "mac"])
@pytest.mark.parametrize("in_use", [False, True])
def test_the_tag_moves_after_the_build_and_the_old_image_goes_without_force(
    tmp_path: Path, target: str, in_use: bool
) -> None:
    env, log = _harness(tmp_path)
    extra = {"SIMULATE_EXISTING": "true", "TAG_EXISTS": "true"}
    if in_use:
        extra |= {"ACTIVE_SESSIONS": "true", "IMAGE_RM_FAIL": "true"}
    result = _run(target, {**env, **extra})
    assert _image_steps(log)[:3] == [
        "build",
        f"tag {BUILT[target]} dotfiles-v2:dev",
        f"drop {OLD_IMAGE_ID}",
    ], result.stderr
    assert "WARN Docker named" not in result.stderr
    if in_use:
        assert result.returncode == 0, result.stderr
        assert "recreate deferred" in result.stderr


@pytest.mark.parametrize("target", ["pc", "mac"])
@pytest.mark.parametrize("unreadable", [False, True])
def test_no_image_goes_when_the_tag_had_none_or_cannot_be_read(
    tmp_path: Path, target: str, unreadable: bool
) -> None:
    env, log = _harness(tmp_path)
    env |= {"SIMULATE_EXISTING": "true", "IMAGE_LS_FAIL": str(unreadable).lower()}
    result = _run(target, env)
    assert _image_steps(log) == [
        "build",
        f"tag {BUILT[target]} dotfiles-v2:dev",
    ], result.stderr
    assert "create" in _verbs(log), result.stderr


@pytest.mark.parametrize("target", ["pc", "mac"])
def test_a_build_that_cannot_be_tagged_changes_nothing(
    tmp_path: Path, target: str
) -> None:
    env, log = _harness(tmp_path)
    extra = {"SIMULATE_EXISTING": "true", "TAG_EXISTS": "true", "TAG_FAIL": "true"}
    result = _run(target, {**env, **extra})
    assert result.returncode != 0
    assert "could not tag the built image" in result.stderr
    assert _image_steps(log) == ["build", f"tag {BUILT[target]} dotfiles-v2:dev"]
    assert not {"pause", "stop", "create", "rm"}.intersection(_verbs(log))


@pytest.mark.parametrize("target", ["pc", "mac"])
def test_another_placeholder_than_expected_is_reported(
    tmp_path: Path, target: str
) -> None:
    # Docker's own name for an untagged image isn't documented. If it changes, old images stay and somebody must know.
    env, log = _harness(tmp_path)
    extra = {"SIMULATE_EXISTING": "true", "BUILT_NAME": "moby-untagged@sha256:1"}
    result = _run(target, {**env, **extra})
    assert "WARN Docker named the untagged build moby-untagged@sha256:1" in (
        result.stderr
    )
    assert _image_steps(log)[1] == f"tag {BUILT[target]} dotfiles-v2:dev"
    assert "create" in _verbs(log), result.stderr


# Keeps the names and the container's image in a file, like the containerd store (moby 29.10 daemon/containerd
# image_tag.go, soft_delete.go and image_delete.go): an image is there as long as a name points to it. A named build
# takes the name from the old image, `docker tag` leaves that one untagged, and an image in use can't lose its last name.
IMAGE_STORE = """#!/usr/bin/python3
import json, os, sys
args = sys.argv[1:]
if args[:2] == ["--context", "desktop-linux"]:
    args = args[2:]
path = os.environ["IMAGE_STORE"]
store = json.load(open(path))
names = store["names"]
def done(code=0, out=""):
    json.dump(store, open(path, "w"))
    sys.stdout.write(out)
    sys.exit(code)
def untagged(image):
    return "moby-dangling@" + image
if args[:2] == ["image", "ls"]:
    done(0, names[args[-1]] + "\\n" if args[-1] in names else "")
if args[0] == "tag":
    image, name = names.get(args[1], args[1]), args[2]
    if image not in names.values():
        done(1)
    old = names.get(name)
    if old != image:
        if old and list(names.values()).count(old) == 1:
            names[untagged(old)] = old
        names[name] = image
        names.pop(untagged(image), None)
    done()
if args[:2] == ["image", "rm"]:
    ref = args[-1]
    image = names.get(ref, ref)
    of_image = [n for n in names if names[n] == image]
    going = [ref] if ref in names else of_image
    tagged = [n for n in of_image if n != untagged(image)]
    # By ID alone an image with a single name goes together with that name.
    if not going or (ref not in names and len(tagged) > 1):
        done(1)
    if image == store["container"] and len(going) == len(of_image):
        done(1)
    for n in going:
        del names[n]
    done()
if args[0] == "inspect" and "{{.Image}}" in args:
    if os.environ.get("IMAGE_UNREADABLE"):
        done(1)
    done(0, store["container"] + "\\n")
if args[:2] == ["rm", "existing-container-id"]:
    store["container"] = names["dotfiles-v2:dev"]
if args[:2] == ["buildx", "build"]:
    new = os.environ["PC_STANDARD_IMAGE_ID" if os.environ.get("DOCKER_HOST") else "MAC_IMAGE_ID"]
    names["dotfiles-v2:dev" if "-t" in args else untagged(new)] = new
json.dump(store, open(path, "w"))
os.execv(__file__ + "-without-images", [__file__, *args])
"""
NEXT, LAST = "sha256:" + "8" * 64, "sha256:" + "9" * 64


def _build(target: str, image: str) -> dict[str, str]:
    """The next run builds this image."""
    built = "MAC_IMAGE_ID" if target == "mac" else "PC_STANDARD_IMAGE_ID"
    return {built: image, "DOTFILES_LOCKSTEP_BUILD_METADATA": ""}


def _with_images(
    tmp_path: Path, target: str = "mac"
) -> tuple[dict[str, str], Path, dict[str, str]]:
    """A guest on image A whose replacement by image B is put off: both images are there, A untagged."""
    from test_project_containers import _with_replacement_that_starts

    env, _ = _harness(tmp_path)
    _with_replacement_that_starts(env, hostname=f"dotfiles-v2-{target}")
    tools, store = tmp_path / "bin", tmp_path / "images.json"
    (tools / "docker").rename(tools / "docker-without-images")
    _write_executable(tools / "docker", IMAGE_STORE)
    # The lock-step sync names the finished image B, so a later Mac run doesn't build.
    _write_executable(
        tools / "python3",
        """#!/bin/sh
case " $* " in *' retry-image '*) for file; do :; done; echo '{}' >"$file"; echo "$MAC_IMAGE_ID"; exit 0 ;; esac
exec /usr/bin/python3 "$@"
""",
    )
    # A clean checkout at origin/main.
    (tools / "git").rename(tools / "git-base")
    _write_executable(
        tools / "git",
        f"""#!/bin/sh
case "$*" in
  "-C {REPO_ROOT} status "*|"-C {REPO_ROOT} --git-dir="*" fetch "*) exit 0 ;;
  "--git-dir="*"rev-parse FETCH_HEAD"*) exec "$0-base" -C {REPO_ROOT} rev-parse HEAD ;;
esac
exec "$0-base" "$@"
""",
    )
    store.write_text(
        json.dumps(
            {"names": {"dotfiles-v2:dev": OLD_IMAGE_ID}, "container": OLD_IMAGE_ID}
        )
    )
    env |= {"IMAGE_STORE": str(store), "SIMULATE_EXISTING": "true"}
    put_off = _run(target, {**env, "ACTIVE_SESSIONS": "true"})
    assert "recreate deferred" in put_off.stderr, put_off.stderr
    names = {
        "dotfiles-v2:dev": BUILT[target],
        f"moby-dangling@{OLD_IMAGE_ID}": OLD_IMAGE_ID,
    }
    assert json.loads(store.read_text()) == {"names": names, "container": OLD_IMAGE_ID}
    if target == "mac":
        env |= {
            "usage_allow_drift": "false",
            "usage_ref": "main",
            "DOTFILES_LOCKSTEP_BUILD_METADATA": str(tmp_path / "metadata.json"),
        }
    return env, store, names


def _finished(result: subprocess.CompletedProcess[str], store: Path) -> dict[str, str]:
    """The names after a run that replaced the container with the tag's image."""
    assert result.returncode == 0, result.stderr
    after = json.loads(store.read_text())
    assert after["container"] == after["names"]["dotfiles-v2:dev"]
    return after["names"]


def test_a_postponed_mac_replacement_leaves_no_image_behind(tmp_path: Path) -> None:
    # #1937: the later run replaces the container without a build.
    env, store, _ = _with_images(tmp_path)
    assert _finished(_run("mac", env), store) == {"dotfiles-v2:dev": MAC_IMAGE_ID}
    # The next build, with the container on image B.
    (tmp_path / "singleton-state").write_text(
        f"existing-container-id|false|true|{MAC_IMAGE_ID}\n"
    )
    result = _run("mac", env | _build("mac", LAST))
    assert _finished(result, store) == {"dotfiles-v2:dev": LAST}


@pytest.mark.parametrize(
    ("target", "last"), [("mac", None), ("mac", LAST), ("pc", NEXT), ("pc", LAST)]
)
def test_two_postponed_replacements_leave_no_image_behind(
    tmp_path: Path, target: str, last: str | None
) -> None:
    # The last run uses the second image without a build (Mac), builds the same one again, or builds another.
    env, store, names = _with_images(tmp_path, target)
    again = env | _build(target, NEXT)
    result = _run(target, again | {"ACTIVE_SESSIONS": "true"})
    assert "recreate deferred" in result.stderr, result.stderr
    # Image B is gone, the container still has image A.
    assert json.loads(store.read_text())["names"] == names | {"dotfiles-v2:dev": NEXT}
    final = again | _build(target, last) if last else env | {"MAC_IMAGE_ID": NEXT}
    assert _finished(_run(target, final), store) == {"dotfiles-v2:dev": last or NEXT}


@pytest.mark.parametrize("target", ["pc", "mac"])
def test_images_named_by_hand_stay(tmp_path: Path, target: str) -> None:
    # One is the container's image, the other the one the tag had before this build.
    env, store, names = _with_images(tmp_path, target)
    by_hand = {"mine:old": OLD_IMAGE_ID, "mine:new": BUILT[target]}
    del names[f"moby-dangling@{OLD_IMAGE_ID}"]
    store.write_text(json.dumps({"names": names | by_hand, "container": OLD_IMAGE_ID}))
    result = _run(target, env | _build(target, LAST))
    assert _finished(result, store) == by_hand | {"dotfiles-v2:dev": LAST}


@pytest.mark.parametrize("target", ["pc", "mac"])
def test_the_replaced_image_stays_when_it_cannot_be_read(
    tmp_path: Path, target: str
) -> None:
    env, store, names = _with_images(tmp_path, target)
    result = _run(
        target, env | _build(target, BUILT[target]) | {"IMAGE_UNREADABLE": "true"}
    )
    assert _finished(result, store) == names


def test_a_pending_recreate_completes_on_a_later_idle_run(tmp_path: Path) -> None:
    env, log = _harness(tmp_path)
    deferred = _run(
        "pc", {**env, "SIMULATE_EXISTING": "true", "ACTIVE_SESSIONS": "true"}
    )
    assert deferred.returncode == 0
    marker = _pending(env, "pc")
    first = json.loads(marker.read_text(encoding="utf-8"))["since_unix"]
    assert not any("rm -f" in args for _, args in _records(log))

    # Still busy: the deferral keeps its original start so the status age keeps growing.
    again = _run("pc", {**env, "SIMULATE_EXISTING": "true", "ACTIVE_SESSIONS": "true"})
    assert again.returncode == 0
    assert json.loads(marker.read_text(encoding="utf-8"))["since_unix"] == first

    # The launch still fails. An idle check cannot settle a pending replacement.
    assert _run("pc", {**env, "SIMULATE_EXISTING": "true"}).returncode
    assert json.loads(marker.read_text())["since_unix"] == first

    from test_project_containers import _with_replacement_that_starts

    _with_replacement_that_starts(env, hostname="dotfiles-v2-pc")
    result = _run("pc", {**env, "SIMULATE_EXISTING": "true"})
    assert result.returncode == 0, result.stderr
    assert _verbs(log)[-6:] == [
        "inspect",
        "rename",
        "rename",
        "inspect",
        "rm",
        "image",
    ]
    assert not marker.exists()


@pytest.mark.parametrize("bad", ["BAD_EXECS", "BAD_TOP", "EMPTY_RUNNING", "PAUSE_READ"])
def test_unreadable_sessions_preserve_guest(tmp_path: Path, bad: str) -> None:
    env, log = _harness(tmp_path)
    result = _run("pc", {**env, "SIMULATE_EXISTING": "true", bad: "unknown"})
    assert not {"rm", "stop", "create"}.intersection(_verbs(log))
    assert result.returncode and "docker" in result.stderr


@pytest.mark.parametrize("query", ["EXECIDS_FAIL", "MAINPID_FAIL", "BAD_TOP"])
def test_recreate_fails_closed_when_the_session_query_fails(
    tmp_path: Path, query: str
) -> None:
    env, log = _harness(tmp_path)
    result = _run("pc", {**env, "SIMULATE_EXISTING": "true", query: "true"})

    assert result.returncode != 0
    assert "live sessions cannot be ruled out" in result.stderr
    assert "WARN" in result.stderr
    assert not any("rm -f" in args for _, args in _records(log))
    assert not _pending(env, "pc").exists()


@pytest.mark.parametrize("target", ["pc", "mac"])
def test_a_crash_looping_guest_with_no_sessions_is_replaced(
    tmp_path: Path, target: str
) -> None:
    # #1051: a guest in restart backoff reports Running=true and the daemon refuses `docker top`.
    # With restarts turned off it stays down (no process, no exec), so nothing can be lost and the
    # recreate proceeds. Restarts are stopped before anything is removed.
    env, log = _harness(tmp_path)
    result = _run(target, {**env, "SIMULATE_EXISTING": "true", "RESTARTING": "true"})

    commands = [args for _, args in _records(log)]
    assert any("stop existing-container-id" in args for args in commands), result.stderr
    # The mac daemon's lines carry a leading `--context desktop-linux`.
    verbs = [a.removeprefix("--context desktop-linux ") for a in commands]
    update = next(i for i, a in enumerate(verbs) if a.startswith("update --restart=no"))
    assert update < next(i for i, a in enumerate(verbs) if a.startswith("stop "))
    assert not any(a.startswith(("top ", "pause ")) for a in verbs)
    assert "stayed down" in result.stderr
    assert "cannot be ruled out" not in result.stderr
    assert not _pending(env, target).exists()


def test_a_crash_looping_guest_that_comes_back_up_goes_through_the_session_checks(
    tmp_path: Path,
) -> None:
    # The P1 race: the guest recovers between the read and the removal. It now comes up and stays up,
    # so its restart policy is restored and the normal pause-and-count gate finds the session.
    env, log = _harness(tmp_path)
    result = _run(
        "pc",
        {
            **env,
            "SIMULATE_EXISTING": "true",
            "RESTARTING": "true",
            "RESTART_COMES_UP": "true",
            "ACTIVE_EXECS": "true",
        },
    )

    commands = [args for _, args in _records(log)]
    assert result.returncode == 0, result.stderr
    assert "WARN recreate deferred: " in result.stderr
    assert not any("rm -f" in args for args in commands)
    assert any(a.startswith("update --restart=unless-stopped") for a in commands)


def test_a_guest_that_keeps_restarting_with_restarts_off_refuses(
    tmp_path: Path,
) -> None:
    env, log = _harness(tmp_path)
    result = _run(
        "pc",
        {
            **env,
            "SIMULATE_EXISTING": "true",
            "RESTARTING": "true",
            "RESTART_NEVER_SETTLES": "true",
        },
    )

    commands = [args for _, args in _records(log)]
    assert result.returncode != 0
    assert "still restarting" in result.stderr
    assert not any("rm -f" in args for args in commands)
    assert any(a.startswith("update --restart=unless-stopped") for a in commands)


@pytest.mark.parametrize(
    "extra", [{"RESTART_EXECS": "1"}, {"RESTART_PID": "77"}], ids=["exec", "pid"]
)
def test_a_restarting_guest_that_reports_a_session_still_refuses(
    tmp_path: Path, extra: dict[str, str]
) -> None:
    env, log = _harness(tmp_path)
    result = _run(
        "pc", {**env, "SIMULATE_EXISTING": "true", "RESTARTING": "true", **extra}
    )

    assert result.returncode != 0
    assert "cannot be ruled out" in result.stderr
    assert not any("rm -f" in args for _, args in _records(log))


@pytest.mark.parametrize("target", ["pc", "mac"])
def test_a_failed_checkout_keeps_the_old_guest(tmp_path: Path, target: str) -> None:
    # #1051: the guest checkout moves only after every gate passed and before the old guest is
    # removed, so a checkout that fails (local changes, branch checked out elsewhere) keeps it.
    env, log = _harness(tmp_path)
    result = _run(target, {**env, "SIMULATE_EXISTING": "true", "CHECKOUT_FAIL": "true"})

    assert result.returncode != 0
    assert "kept the existing" in result.stderr
    assert "d" * 40 in Path(env["CHECKOUT_LOG"]).read_text()  # Lost reply.
    assert not any("rm -f" in args for _, args in _records(log))


@pytest.mark.parametrize(
    ("policy", "spec"),
    [("unless-stopped|0", "unless-stopped"), ("on-failure|5", "on-failure:5")],
)
@pytest.mark.parametrize("target", ["pc", "mac"])
def test_a_kept_crash_looping_guest_gets_its_exact_policy_back_and_runs_again(
    tmp_path: Path, target: str, policy: str, spec: str
) -> None:
    # Restarts were turned off to settle the guest; when it is then not removed (here the checkout
    # fails), its exact policy comes back (on-failure keeps its retry limit) and it is started again,
    # since it was running (in restart backoff) when found.
    env, log = _harness(tmp_path)
    result = _run(
        target,
        {
            **env,
            "SIMULATE_EXISTING": "true",
            "RESTARTING": "true",
            "CHECKOUT_FAIL": "true",
            "RESTART_POLICY": policy,
        },
    )

    verbs = [a.removeprefix("--context desktop-linux ") for _, a in _records(log)]
    assert result.returncode != 0
    assert not any(a.startswith("rm ") for a in verbs)
    no = verbs.index("update --restart=no existing-container-id")
    back = verbs.index(f"update --restart={spec} existing-container-id")
    start = verbs.index("start existing-container-id")
    assert no < back < start, (verbs, result.stderr)


def test_an_update_that_applies_then_reports_failure_still_restores_the_policy(
    tmp_path: Path,
) -> None:
    # Over an ssh DOCKER_HOST the daemon can apply `--restart=no` and the client still exit 1; the record
    # stays armed, so the guest never keeps `no`.
    env, log = _harness(tmp_path)
    result = _run(
        "pc",
        {
            **env,
            "SIMULATE_EXISTING": "true",
            "RESTARTING": "true",
            "UPDATE_NO_APPLIES_THEN_FAILS": "true",
            "RESTART_POLICY": "on-failure|5",
        },
    )

    verbs = [a for _, a in _records(log)]
    assert result.returncode != 0
    assert not any(a.startswith("rm ") for a in verbs)
    no = verbs.index("update --restart=no existing-container-id")
    back = verbs.index("update --restart=on-failure:5 existing-container-id")
    assert no < back, (verbs, result.stderr)
    # It finished its scheduled restart and stopped: started again, before the record is cleared.
    assert back < verbs.index("start existing-container-id"), verbs


def test_a_run_killed_while_settling_restores_the_restart_policy(
    tmp_path: Path,
) -> None:
    # The restore is armed before restarts go off, so a TERM during the polling loop (EXIT trap)
    # still gives the guest its policy back and starts it again.
    env, log = _harness(tmp_path)
    result = _run(
        "pc",
        {
            **env,
            "SIMULATE_EXISTING": "true",
            "RESTARTING": "true",
            "DIE_MID_SETTLE": "true",
            "RESTART_POLICY": "on-failure|5",
        },
    )

    verbs = [a for _, a in _records(log)]
    assert result.returncode != 0
    assert not any(a.startswith("rm ") for a in verbs)
    no = verbs.index("update --restart=no existing-container-id")
    back = verbs.index("update --restart=on-failure:5 existing-container-id")
    assert no < back, (verbs, result.stderr)
    # TERM was delivered and the run ended through it, not through the settle timeout.
    assert Path(env["TERM_SENT"]).exists(), result.stderr
    assert "still restarting" not in result.stderr


@pytest.mark.parametrize("target", ["pc", "mac"])
def test_a_failed_replacement_puts_the_checkout_back_before_the_old_guest_resumes(
    tmp_path: Path, target: str
) -> None:
    # The checkout moves before launch. When launch fails the old guest is kept, so
    # its checkout goes back to the branch and commit it had.
    env, _log = _harness(tmp_path)
    result = _run(target, {**env, "SIMULATE_EXISTING": "true"})

    assert result.returncode != 0
    moves = Path(env["CHECKOUT_LOG"]).read_text(encoding="utf-8").splitlines()
    assert len(moves) == 2, (moves, result.stderr)
    assert "d" * 40 not in moves[0], moves
    assert moves[1].endswith(f"checkout -q -B main --no-overwrite-ignore {'d' * 40}")


def test_overlapping_pc_builds_keep_each_invocations_image_id(tmp_path: Path) -> None:
    env, log = _harness(tmp_path)
    standard = subprocess.Popen(
        ["/bin/bash", str(CONTAINER_UP)],
        cwd=REPO_ROOT,
        env={
            **env,
            "usage_target": "pc",
            "SIMULATE_EXISTING": "true",
            "BUILD_ORDER_MODE": "true",
            "RACE_ROLE": "standard",
        },
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    # Both invocations must snapshot the original container, so hold the CUDA run
    # until the standard run has finished its snapshot.
    deadline = time.monotonic() + 10
    while (
        not Path(env["STANDARD_SNAPSHOT_DONE"]).exists() and time.monotonic() < deadline
    ):
        time.sleep(0.01)
    assert Path(env["STANDARD_SNAPSHOT_DONE"]).exists()
    cuda = subprocess.Popen(
        ["/bin/bash", str(CONTAINER_UP)],
        cwd=REPO_ROOT,
        env={
            **env,
            "usage_target": "pc",
            "usage_cuda": "true",
            "SIMULATE_EXISTING": "true",
            "BUILD_ORDER_MODE": "true",
        },
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    standard_out, standard_err = standard.communicate(timeout=30)
    cuda_out, cuda_err = cuda.communicate(timeout=30)
    assert standard.returncode != 0, (standard_out, standard_err)
    assert cuda.returncode != 0, (cuda_out, cuda_err)

    records = [args for host, args in _records(log) if host == "ssh://pc"]
    builds = [args for args in records if "buildx build" in args]
    assert len(builds) == 2
    standard_build = next(args for args in builds if "--target pc-cuda" not in args)
    cuda_build = next(args for args in builds if "--target pc-cuda" in args)
    assert [args for args in records if args.startswith("tag ")] == [
        f"tag {PC_IMAGE_ID} dotfiles-v2:dev",
        f"tag {PC_STANDARD_IMAGE_ID} dotfiles-v2:dev",
    ]
    standard_iid = standard_build.split("--iidfile ", 1)[1].split()[0]
    cuda_iid = cuda_build.split("--iidfile ", 1)[1].split()[0]
    assert standard_iid != cuda_iid
    build_completions = [args for args in records if "BUILD_DONE" in args]
    assert build_completions == [
        f"BUILD_DONE {PC_IMAGE_ID}",
        f"BUILD_DONE {PC_STANDARD_IMAGE_ID}",
    ]
    assert (
        Path(env["TAG_STATE"]).read_text(encoding="utf-8").strip()
        == PC_STANDARD_IMAGE_ID
    )
    builder_records = Path(env["BUILDX_LOG"]).read_text(encoding="utf-8").splitlines()
    assert builder_records.count("ssh://pc\tunset") == 2

    standard_runs = [a for a in records if a.startswith(("run --rm", "create "))]
    # A stale caller can now fail at ID-bound inspection before preflight.
    preflight_images = {
        args.split()[-2]
        for args in standard_runs
        if "run --rm" in args and "--gpus" not in args
    }
    assert preflight_images <= {PC_STANDARD_IMAGE_ID}
    assert any("run --rm" in args for args in standard_runs)
    # The singleton snapshot lets exactly one overlapping invocation replace the
    # container; the other refuses. The winner launches its own build's image.
    launches = [args for args in standard_runs if args.startswith("create ")]
    assert len(launches) == 1
    assert PC_IMAGE_ID in launches[0] or PC_STANDARD_IMAGE_ID in launches[0]


def test_overlapping_flagless_pc_up_aborts_when_cuda_replaces_its_snapshot(
    tmp_path: Path,
) -> None:
    env, log = _harness(tmp_path)
    standard = subprocess.Popen(
        ["/bin/bash", str(CONTAINER_UP)],
        cwd=REPO_ROOT,
        env={
            **env,
            "usage_target": "pc",
            "SIMULATE_EXISTING": "true",
            "BUILD_ORDER_MODE": "true",
            "RACE_MODE": "true",
            "RACE_ROLE": "standard",
        },
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + 10
    while (
        not Path(env["STANDARD_SNAPSHOT_DONE"]).exists() and time.monotonic() < deadline
    ):
        time.sleep(0.01)
    assert Path(env["STANDARD_SNAPSHOT_DONE"]).exists(), (
        "flagless invocation did not snapshot the original singleton"
    )

    cuda = subprocess.Popen(
        ["/bin/bash", str(CONTAINER_UP)],
        cwd=REPO_ROOT,
        env={
            **env,
            "usage_target": "pc",
            "usage_cuda": "true",
            "SIMULATE_EXISTING": "true",
            "BUILD_ORDER_MODE": "true",
            "RACE_MODE": "true",
        },
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    standard_out, standard_err = standard.communicate(timeout=30)
    cuda_out, cuda_err = cuda.communicate(timeout=30)
    assert standard.returncode != 0, (standard_out, standard_err)
    assert cuda.returncode != 0, (cuda_out, cuda_err)
    assert "changed during this build" in standard_err

    records = [args for host, args in _records(log) if host == "ssh://pc"]
    assert sum(args.startswith("stop ") for args in records) == 1
    assert sum(args.startswith("create ") for args in records) == 1
    assert (
        Path(env["SINGLETON_STATE"])
        .read_text(encoding="utf-8")
        .startswith(f"created-{PC_IMAGE_ID}|true|true|{PC_IMAGE_ID}")
    )


def _function_source(name: str) -> str:
    lines = (
        CONTAINER_UP.read_text()
        + (REPO_ROOT / "tasks/lib/project-workspace.sh").read_text()
    ).splitlines()
    start = lines.index(f"{name}() {{")
    end = next(i for i in range(start, len(lines)) if lines[i] == "}")
    return "\n".join(lines[start : end + 1])


@pytest.mark.parametrize("replaced", [False, True])
def test_reuse_starts_the_checked_container_id_or_refuses(
    tmp_path: Path, replaced: bool
) -> None:
    docker = tmp_path / "docker"
    _write_executable(
        docker,
        """#!/bin/sh
printf '%s\\n' "$*" >>"$CALLS"
case "$*" in
  *'container ls'*) [ "$REPLACED" = 1 ] && printf 'replacement-id\\n' || printf 'checked-id\\n' ;;
  *'{{.Id}}'*) [ "$REPLACED" = 1 ] && printf 'replacement-id\\n' || printf 'checked-id\\n' ;;
  *'io.dotfiles-v2.cuda'*) printf 'false\\n' ;;
  *'{{.State.Running}}'*) printf 'true\\n' ;;
esac
""",
    )
    calls = tmp_path / "calls"
    script = "\n".join(
        [
            "set -euo pipefail",
            'name=dotfiles-v2; export PATH="$TOOLS:$PATH"',
            _function_source("snapshot_container"),
            _function_source("require_unchanged_container"),
            _function_source("start_existing_container"),
            'start_existing_container "checked-id|false|true" docker',
        ]
    )
    proc = subprocess.run(
        ["/bin/bash", "-c", script],
        env={
            **os.environ,
            "TOOLS": str(tmp_path),
            "CALLS": str(calls),
            "REPLACED": "1" if replaced else "0",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    recorded = calls.read_text(encoding="utf-8")
    if replaced:
        assert proc.returncode != 0
        assert "changed during this build" in proc.stderr
        assert "start" not in recorded
    else:
        assert proc.returncode == 0, proc.stderr
        assert "start checked-id" in recorded


def _verbs(log: Path) -> list[str]:
    verbs = []
    for _, args in _records(log):
        words = args.split()
        if words[:2] == ["--context", "desktop-linux"]:
            words = words[2:]
        if words:
            verbs.append(words[0])
    return verbs


def test_idle_guest_is_paused_while_it_is_rechecked_then_stopped(
    tmp_path: Path,
) -> None:
    # The session count is a snapshot; pausing blocks docker exec and tailscaled so a
    # session cannot start between the final count and the removal.
    env, log = _harness(tmp_path)
    _run("pc", {**env, "SIMULATE_EXISTING": "true"})
    verbs = _verbs(log)
    assert "pause" in verbs and "unpause" not in verbs
    # The sessions are read after the image build, which can take half an hour, and again under the pause.
    records = [args for _, args in _records(log)]
    built = next(i for i, a in enumerate(records) if a.startswith("BUILD_DONE"))
    reads = [i for i, verb in enumerate(verbs) if verb == "top"]
    assert built < reads[0] < verbs.index("pause") < reads[1] < verbs.index("stop")
    assert not Path(env["PAUSED_STATE"]).exists()


@pytest.mark.parametrize("target", ["pc", "mac"])
@pytest.mark.parametrize(
    "kind", ["EXEC_APPEARS_ON_PAUSE", "SSH_APPEARS_ON_PAUSE", "AGENT_APPEARS_ON_PAUSE"]
)
def test_a_session_appearing_during_the_pause_unpauses_and_defers(
    tmp_path: Path, target: str, kind: str
) -> None:
    env, log = _harness(tmp_path)
    result = _run(target, {**env, "SIMULATE_EXISTING": "true", kind: "true"})

    assert result.returncode == 0
    assert "WARN recreate deferred: " in result.stderr
    assert not any("rm -f" in args for _, args in _records(log))
    verbs = _verbs(log)
    assert verbs.count("pause") == 1 and verbs.count("unpause") == 1
    assert not Path(env["PAUSED_STATE"]).exists()
    assert _pending(env, target).exists()


def test_an_error_during_the_pause_unpauses_and_never_removes(tmp_path: Path) -> None:
    env, log = _harness(tmp_path)
    result = _run(
        "pc", {**env, "SIMULATE_EXISTING": "true", "PAUSED_QUERY_FAIL": "true"}
    )

    assert result.returncode != 0
    assert "live sessions cannot be ruled out" in result.stderr
    assert not any("rm -f" in args for _, args in _records(log))
    assert "unpause" in _verbs(log)
    assert not Path(env["PAUSED_STATE"]).exists()
    assert not _pending(env, "pc").exists()


def test_a_guest_that_cannot_be_paused_is_never_removed(tmp_path: Path) -> None:
    env, log = _harness(tmp_path)
    result = _run("pc", {**env, "SIMULATE_EXISTING": "true", "PAUSE_FAIL": "true"})

    assert result.returncode != 0
    assert "could not pause" in result.stderr
    assert not any("rm -f" in args for _, args in _records(log))


def test_a_failure_after_the_pause_unpauses_the_guest(tmp_path: Path) -> None:
    # The Codex volume check runs after the pause and can refuse; the guest must not stay frozen.
    env, log = _harness(tmp_path)
    result = _run(
        "pc", {**env, "SIMULATE_EXISTING": "true", "CODEX_VOLUME": "unrelated-volume"}
    )

    assert result.returncode != 0
    assert not any("rm -f" in args for _, args in _records(log))
    assert "pause" in _verbs(log)
    assert not Path(env["PAUSED_STATE"]).exists()


def test_a_pause_the_daemon_applied_but_reported_as_failed_is_still_thawed(
    tmp_path: Path,
) -> None:
    env, log = _harness(tmp_path)
    result = _run(
        "pc", {**env, "SIMULATE_EXISTING": "true", "PAUSE_APPLIED_BUT_ERRORS": "true"}
    )

    assert result.returncode != 0
    assert "could not pause" in result.stderr
    assert not any("rm -f" in args for _, args in _records(log))
    assert "unpause" in _verbs(log)
    assert not Path(env["PAUSED_STATE"]).exists()


def test_a_guest_left_paused_by_an_earlier_run_is_refused_with_a_hint(
    tmp_path: Path,
) -> None:
    env, log = _harness(tmp_path)
    result = _run("pc", {**env, "SIMULATE_EXISTING": "true", "ALREADY_PAUSED": "true"})

    assert result.returncode != 0
    assert "already paused" in result.stderr
    assert "docker unpause" in result.stderr
    assert not any("rm -f" in args for _, args in _records(log))


@pytest.mark.parametrize("target", ["pc", "mac"])
def test_contending_up_never_unpauses_a_peer(tmp_path: Path, target: str) -> None:
    env, log = _harness(tmp_path)
    env.update(SIMULATE_EXISTING="true", LOCK_REPLY="BUSY peer")
    paused = Path(env["PAUSED_STATE"])
    paused.touch()
    with (tmp_path / "dev/containers/dotfiles-v2.flock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = _run(target, env)
    assert result.returncode and paused.exists() and "unpause" not in _verbs(log)


def test_failed_deferral_is_not_success(tmp_path: Path) -> None:
    env, _ = _harness(tmp_path)
    _write_executable(tmp_path / "bin/mv", "#!/bin/sh\nexit 2\n")
    env.update(SIMULATE_EXISTING="true", ACTIVE_EXECS="true")
    result = _run("pc", env)
    assert result.returncode and "cannot save deferral" in result.stderr
    assert "recreate deferred" not in result.stderr


def test_a_failed_unpause_still_records_the_deferral(tmp_path: Path) -> None:
    env, log = _harness(tmp_path)
    result = _run(
        "pc",
        {
            **env,
            "SIMULATE_EXISTING": "true",
            "EXEC_APPEARS_ON_PAUSE": "true",
            "UNPAUSE_FAIL": "true",
        },
    )

    assert result.returncode and "could not unpause" in result.stderr
    assert _pending(env, "pc").exists()
    assert not any("rm -f" in args for _, args in _records(log))


def test_a_pause_that_cannot_be_thawed_keeps_the_guest_tracked_for_the_exit_trap(
    tmp_path: Path,
) -> None:
    env, log = _harness(tmp_path)
    result = _run(
        "pc",
        {
            **env,
            "SIMULATE_EXISTING": "true",
            "PAUSE_APPLIED_BUT_ERRORS": "true",
            "UNPAUSE_FAIL": "true",
        },
    )

    assert result.returncode != 0
    assert "run: docker unpause" in result.stderr
    # Two tries in the failure path and two more in the EXIT trap.
    assert _verbs(log).count("unpause") >= 4
    assert not any("rm -f" in args for _, args in _records(log))


def test_mac_build_disk_guard_refuses_at_39_gib_and_leaves_pc_unchanged(
    tmp_path: Path,
) -> None:
    env, log = _harness(tmp_path)
    Path(env["DOTFILES_MAC_BUILD_FREE_GIB_FILE"]).write_text("39", encoding="utf-8")

    mac_proc = _run("mac", env)
    assert mac_proc.returncode == 73
    assert "below the 40 GiB needed to start" in mac_proc.stderr
    mac_cmds = [cmd for host, cmd in _records(log) if host == "desktop"]
    assert not any("buildx build" in cmd for cmd in mac_cmds)

    pc_proc = _run("pc", env)
    assert "below the 40 GiB needed to start" not in pc_proc.stderr
    pc_cmds = [cmd for host, cmd in _records(log) if host == "ssh://pc"]
    assert any("buildx build" in cmd for cmd in pc_cmds)
