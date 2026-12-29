"""D20 lock-step sync: fan-out, fail-closed aggregation, up detection, hold switch, coalescing, doctor.

Every target task is a fake `mise` on PATH that records its calls; nothing real is synced. The fake
sync tasks wait for their siblings to start (handshake), so a sequential dispatcher fails the test.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import select
import subprocess
import sys
import threading
import time
import types
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest

from dotfiles_py.generated.lockstep_receipt_schema import LockstepReceipt

REPO = Path(__file__).resolve().parents[1]
LOCKSTEP = REPO / "tasks/py/lockstep_sync.py"

FAKE_MISE = """#!/bin/bash
# fake mise: `-C DIR run TASK ARGS...` or `-C DIR dot status`; records every call.
echo "$*" >> "$FAKE_DIR/calls"
wait_line() {  # FIFO [read options]: wait for a line from the test without starting programs.
  # Only the test keeps the FIFO open for writing, so the read ends at once when the test or pytest is gone.
  exec 3<>"$1" 4<"$1" 3>&-
  shift
  read -r "$@" _ <&4
}
if [ "$3" = dot ]; then
  if [ "$4" = apply ]; then
    [ -e "$FAKE_DIR/dot-apply-noop" ] || rm -f "$FAKE_DIR/dot-status.json"
    exit 0
  fi
  cat "$FAKE_DIR/dot-status.json" 2>/dev/null || echo '{"files":[{"target":"~/.a","state":"applied"}],"edits":[]}'
  exit 0
fi
task="$4"; shift 4
if [ "$task" = gate:slot ]; then
  printf '%s\\n' "$@" > "$FAKE_DIR/gate_argv"
  [ -e "$FAKE_DIR/gate-refuse" ] && exit 75
  while [ "$1" != -- ]; do shift; done; shift
  exec "$@"
fi
key=""
case "$task" in
  pc:sync|pc:up) key=pc ;;
  vm:sync|vm:up) key=vm ;;
  container:sync|container:up)
    if [ "$1" = --target ]; then key="ctr-$2"; elif [ "$1" = --project ]; then key="proj-${2#*/}"; fi ;;
  env:doctor)
    if [ -e "$FAKE_DIR/drift-$2" ] && (set -C && : >"$FAKE_DIR/drifted-$2") 2>/dev/null; then
      echo "FAIL  $2  drift: checkout is main@abc1234, origin/main is def5678; run it"
      exit 1
    fi
    if [ -e "$FAKE_DIR/env-doctor-out-$2" ]; then cat "$FAKE_DIR/env-doctor-out-$2"; exit 1; fi
    exit 0 ;;
  *) exit 0 ;;
esac
if [ "$task" = container:up ]; then
  [ "$BUILDX_GIT_CHECK_DIRTY" = 1 ] || exit 97
  if [ "$key" = ctr-mac ] && [ -e "$FAKE_DIR/model-mac-up" ] && [ -n "$DOTFILES_LOCKSTEP_BUILD_METADATA" ]; then
    # container:up's Mac path: reuse a proven image (retry-image) or build, copy this attempt's metadata, maybe defer.
    inv="$XDG_STATE_HOME/dotfiles-v2/inventory/buildx-mac.metadata.json"
    reuse=$(python3 -I -B "$FAKE_LOCKSTEP" retry-image --root "$FAKE_ROOT" --metadata "$DOTFILES_LOCKSTEP_BUILD_METADATA")
    if [ -n "$reuse" ]; then echo reuse >> "$FAKE_DIR/mac-builds"; else echo build >> "$FAKE_DIR/mac-builds"; cp "$inv" "$DOTFILES_LOCKSTEP_BUILD_METADATA"; fi
    if [ -e "$FAKE_DIR/defer-mac" ]; then
      rm -f "$inv"  # a deferred swap returns before the inventory metadata is written
      printf '{"key":"mac","since_unix":1,"exec_sessions":1,"ssh_logins":0}' > "$XDG_STATE_HOME/dotfiles-v2/lockstep/pending-recreate-mac.json"
    fi
    exit 0
  fi
  if [ "$key" = ctr-mac ] && [ -e "$FAKE_DIR/failed-mac-up" ]; then
    cp "$XDG_STATE_HOME/dotfiles-v2/inventory/buildx-mac.metadata.json" "$DOTFILES_LOCKSTEP_BUILD_METADATA"
    exit 17
  fi
fi
case "$task" in *:up) exit 0 ;; esac
printf '%s\n' "$$" > "$FAKE_DIR/pid-tmp-$key" && mv -f "$FAKE_DIR/pid-tmp-$key" "$FAKE_DIR/started-$key"
if [ -n "$FAKE_HANDSHAKE" ]; then
  # The last sibling to start releases them all (1<> never blocks, even when the test is gone).
  set -- "$FAKE_DIR"/started-*
  [ $# -ge "$FAKE_HANDSHAKE" ] && printf '\\n%.0s' "$@" 1<> "$FAKE_DIR/handshake"
  wait_line "$FAKE_DIR/handshake" -t 30 || { echo "no siblings started ($key)" >&2; exit 99; }
fi
if [ -e "$FAKE_DIR/block" ]; then
  wait_line "$FAKE_DIR/block" || { echo "the test is gone ($key)" >&2; exit 98; }
fi
[ -e "$FAKE_DIR/advanced" ] && [ -e "$FAKE_DIR/rc-after-$key" ] && exit "$(cat "$FAKE_DIR/rc-after-$key")"
if [ -e "$FAKE_DIR/advance" ] && (set -C && : >"$FAKE_DIR/advanced") 2>/dev/null; then
  tip=$(cat "$FAKE_DIR/advance")
  printf 'update HEAD %s\\nupdate refs/remotes/origin/main %s\\n' "$tip" "$tip" |
    git -C "$FAKE_ROOT" update-ref --stdin || exit 1
fi
if [ -e "$FAKE_DIR/floor-$key" ]; then rm "$FAKE_DIR/floor-$key"; exit 5; fi
[ -e "$FAKE_DIR/rc-$key" ] && exit "$(cat "$FAKE_DIR/rc-$key")"
exit 0
"""


FAKE_GH = """#!/bin/bash
# fake gh: the ci.yml push-run lookup only. State from $FAKE_DIR/ci-<sha> or ci-state (default success).
echo "gh $*" >> "$FAKE_DIR/gh_calls"
case "$*" in
  *"/jobs"*)  # push run jobs: one "Name|conclusion" per line in $FAKE_DIR/jobs (default none)
    printf '{"jobs":['
    n=0
    while IFS='|' read -r name concl; do
      [ -n "$name" ] || continue
      [ "$n" -gt 0 ] && printf ','
      printf '{"name":"%s","conclusion":"%s"}' "$name" "$concl"
      n=$((n+1))
    done < "$FAKE_DIR/jobs" 2>/dev/null
    echo ']}'
    exit 0 ;;
  *"event=merge_group"*)  # merge queue run: $FAKE_DIR/mg-<sha> or mg-state (default none)
    sha=$(printf '%s' "$*" | sed -n 's/.*head_sha=\\([0-9a-f]*\\).*/\\1/p')
    mst=$(cat "$FAKE_DIR/mg-$sha" 2>/dev/null || cat "$FAKE_DIR/mg-state" 2>/dev/null || echo none)
    mrun() { echo "{\\"workflow_runs\\":[{\\"id\\":9,\\"head_sha\\":\\"$2\\",\\"status\\":\\"completed\\",\\"conclusion\\":\\"$1\\"}]}"; }
    case "$mst" in
      success) mrun success "$sha" ;;
      failure|cancelled) mrun "$mst" "$sha" ;;
      othersha) mrun success "0000000000000000000000000000000000000000" ;;
      none) echo '{"workflow_runs":[]}' ;;
      *) exit 1 ;;
    esac
    exit 0 ;;
esac
sha=$(printf '%s' "$*" | sed -n 's/.*head_sha=\\([0-9a-f]*\\).*/\\1/p')
st=$(cat "$FAKE_DIR/ci-$sha" 2>/dev/null || cat "$FAKE_DIR/ci-state" 2>/dev/null || echo success)
run() { echo "{\\"workflow_runs\\":[{\\"id\\":5,\\"head_sha\\":\\"$sha\\",\\"status\\":\\"$1\\",\\"conclusion\\":$2}]}"; }
case "$st" in
  success) run completed '"success"' ;;
  red) run completed '"failure"' ;;
  cancelled) run completed '"cancelled"' ;;
  running) run in_progress null ;;
  none) echo '{"workflow_runs":[]}' ;;
  *) exit 1 ;;
esac
"""


def git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.check_output(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        env=env,
        text=True,
    ).strip()


class Env:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.root = tmp / "root"
        self.fake = tmp / "fake"
        self.state = tmp / "state"
        self.home = tmp / "home"
        self.fifos: dict[str, int] = {}
        bindir = tmp / "bin"
        for d in (self.root, self.fake, self.home, bindir):
            d.mkdir()
        mise = bindir / "mise"
        mise.write_text(FAKE_MISE, encoding="utf-8")
        mise.chmod(0o755)
        for name, body in {
            "docker": 'case "$*" in *" ps "*) printf "%s" "$FAKE_PROJ" | tr "," "\\n" ;; *" exec "*) echo "$*" >> "$FAKE_DIR/docker_exec"; case "$*" in *rollout_verify*) exit "${FAKE_VERIFY_RC:-0}" ;; *doctor:explain*) echo "shell: sh -c"; echo "FAIL  explained: the check output"; exit 1 ;; *"doctor project"*) if [ -n "$FAKE_DOCTOR_HOLD" ]; then touch "$FAKE_DIR/inflight-$$"; ls "$FAKE_DIR" | grep -c "^inflight-" >> "$FAKE_DIR/doctor-concurrency"; sleep "$FAKE_DOCTOR_HOLD"; rm -f "$FAKE_DIR/inflight-$$"; fi; [ -n "$FAKE_DOCTOR_JSON" ] && cat "$FAKE_DOCTOR_JSON" ;; esac; exit "${FAKE_EXEC_RC:-0}" ;; *"container inspect"*) echo "${FAKE_RUNNING:-true}|${FAKE_CONTAINER_IMAGE:-${FAKE_IMAGE:-sha256:'
            + "1" * 64
            + '}}|false" ;; *"image rm"*) exit "${FAKE_RM_RC:-0}" ;; *"image inspect"*) echo "${FAKE_IMAGE:-sha256:'
            + "1" * 64
            + '}" ;; *"buildx prune"*) exit "${FAKE_PRUNE_RC:-0}" ;; esac',
            "ssh": 'echo "hostname pc"',
            "tart": 'echo "$*" >> "$FAKE_DIR/tart_exec"; exit "${FAKE_VERIFY_RC:-0}"',
            "curl": "exit 1",
        }.items():
            executable = bindir / name
            executable.write_text("#!/bin/sh\n" + body + "\n")
            executable.chmod(0o755)
        gh = bindir / "gh"
        gh.write_text(FAKE_GH, encoding="utf-8")
        gh.chmod(0o755)
        plugins = self.root / "unix/home/.config/mise/lib/reviewer_plugins.py"
        plugins.parent.mkdir(parents=True)
        plugins.write_text(
            "import os, pathlib\npathlib.Path(os.environ['FAKE_DIR'], 'plugins').touch()\n",
            encoding="utf-8",
        )
        # Run the real Mac mirror helper from the fake main checkout.
        for rel in (
            "lib/claude_mirrors.py",
            "lib/plugin_manifest.py",
            "assets/claude/builtin-commands.txt",
        ):
            dest = plugins.parent.parent / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((REPO / dest.relative_to(self.root)).read_bytes())
        (self.root / "docker/ubuntu").mkdir(parents=True)
        # The mac leaf runs the real land-dotfiles helper against a scratch HOME linked into this fake main.
        prune = self.root / "unix/home/.config/mise/tasks/host/prune"
        prune.parent.mkdir(parents=True)
        prune.write_text("exit 0\n")
        helper = self.root / "tasks/pr/land-dotfiles"
        helper.parent.mkdir(parents=True)
        helper.write_bytes((REPO / "tasks/pr/land-dotfiles").read_bytes())
        (self.home / ".config").mkdir()
        (self.home / ".config/mise").symlink_to(self.root / "unix/home/.config/mise")
        self.set_pin("2026.12.0")
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
            "XDG_STATE_HOME": str(self.state),
            "FAKE_DIR": str(self.fake),
            "FAKE_ROOT": str(self.root),
            "FAKE_LOCKSTEP": str(LOCKSTEP),
            "DOTFILES_GATE_SLOTS_DIR": str(tmp / "no-slots"),
            "DOTFILES_LOCKSTEP_CI_POLL": "0.1",
            "DOTFILES_LOCKSTEP_CI_TIMEOUT": "30",
        }
        # `container` is the guest signal: a gate run inside a guest must still exercise the lead-host paths.
        for var in (
            "DOTFILES_LOCKSTEP_HOLD",
            "DOTFILES_DOCTOR_SCOPE",
            "CI",
            "container",
        ):
            self.env.pop(var, None)

    def fifo(self, name: str) -> None:
        """A FIFO that the fakes wait on. It stays open here: a line waits for a late reader, and our end is theirs."""
        os.mkfifo(self.fake / name)
        self.fifos[name] = os.open(self.fake / name, os.O_RDWR)

    def unblock(self) -> None:
        """Let the fake syncs that wait on `block` go on; the spare lines let later ones pass."""
        os.write(self.fifos["block"], b"\n" * 64)

    def set_pin(self, version: str) -> None:
        (self.root / "docker/ubuntu/Dockerfile").write_text(
            f"FROM ghcr.io/jdx/mise:{version}@sha256:abc AS mise\n", encoding="utf-8"
        )
        if not (self.root / ".git").exists():
            git(self.root, "init", "-q", "-b", "main")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", f"pin {version}")
        git(self.root, "update-ref", "refs/remotes/origin/main", "HEAD")

    def record_build(self) -> None:
        inventory = self.state / "dotfiles-v2/inventory"
        inventory.mkdir(parents=True, exist_ok=True)
        args = {
            "vcs:revision": git(self.root, "rev-parse", "HEAD"),
            "vcs:localdir:context": ".",
            "vcs:localdir:dockerfile": "docker/ubuntu",
        }
        invocation = {
            "configSource": {"entryPoint": "Dockerfile"},
            "parameters": {"root": {"request": {"args": args}}},
        }
        for target in ("mac", "pc"):
            (inventory / f"buildx-{target}.metadata.json").write_text(
                json.dumps(
                    {
                        "containerimage.digest": "sha256:" + "1" * 64,
                        "buildx.build.provenance": {"invocation": invocation},
                    }
                )
            )

    def run(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        env = {**self.env, **extra}
        return subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(LOCKSTEP),
                *args,
                "--root",
                str(self.root),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )

    def calls(self) -> list[str]:
        path = self.fake / "calls"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def last(self, name: str = "last") -> dict:
        return json.loads(
            (self.state / "dotfiles-v2/lockstep" / f"{name}.json").read_text(
                encoding="utf-8"
            )
        )

    def idle(self, timeout: float = 60.0) -> None:
        """Wait until no runner holds the lock and nothing is dirty."""
        lock = self.state / "dotfiles-v2/lockstep/runner.lock"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if lock.exists():
                fd = os.open(lock, os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if not any(
                        (lock.parent / n).exists() for n in ("dirty", "dirty.claimed")
                    ):
                        return
                except BlockingIOError:
                    pass
                finally:
                    os.close(fd)
            time.sleep(0.1)
        raise AssertionError("runner never went idle")


@pytest.fixture
def lk(tmp_path: Path) -> Generator[Env]:
    env = Env(tmp_path)
    yield env
    for fd in env.fifos.values():
        os.close(fd)


def test_fans_out_concurrently_and_writes_a_valid_receipt(lk: Env) -> None:
    # pc, ctr-pc, ctr-mac and vm each wait for the other three: only a concurrent dispatcher passes.
    lk.fifo("handshake")
    proc = lk.run("run", FAKE_HANDSHAKE="4")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    receipt = lk.last()
    LockstepReceipt.model_validate(receipt)
    assert receipt["status"] == "ok"
    assert {t: r["status"] for t, r in receipt["targets"].items()} == dict.fromkeys(
        ("mac", "pc", "ctr-pc", "ctr-mac", "vm"), "ok"
    )
    assert receipt["sha"] == git(lk.root, "rev-parse", "origin/main")
    assert lk.last("last-success")["run_id"] == receipt["run_id"]
    calls = lk.calls()
    for token in (
        "env:doctor --target pc-host",
        "env:doctor --target vm",
        "dot status",
        "run host:trust",
    ):
        assert any(token in c for c in calls), token
    assert (lk.fake / "plugins").exists()
    assert "=== sync:all [pc] ok" in proc.stdout  # per-target buffered output
    assert not any(" pc:up" in c for c in calls)  # pin unchanged: no up


@pytest.mark.parametrize(
    "change,rebuild",
    [
        ("README.md", False),
        ("payload", True),
        ("docker/ubuntu/Dockerfile", True),
        ("docker/ubuntu/guest-ports.json", True),
        ("docker/ubuntu/guest-ports.jq", True),
        (".dockerignore", True),
        ("assets/local.json.lock", True),
    ],
)
def test_skip_only_unchanged_image_inputs(lk: Env, change: str, rebuild: bool) -> None:
    recipe = lk.root / "docker/ubuntu/Dockerfile"
    recipe.write_text(
        recipe.read_text() + "COPY payload /workspace/\nCOPY assets/ /assets/\n"
    )
    (lk.root / "payload").write_text("before")
    (lk.root / "assets").mkdir()
    (lk.root / "assets/tracked").touch()
    (lk.root / ".gitignore").write_text("*.json.lock\n")
    git(
        lk.root,
        "add",
        "docker/ubuntu/Dockerfile",
        "payload",
        "assets/tracked",
        ".gitignore",
    )
    git(lk.root, "commit", "-qm", "build inputs")
    lk.record_build()
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert lk.run("run", "--targets", "ctr-mac,ctr-pc").returncode == 0
    assert all(result["up_ran"] for result in lk.last()["targets"].values())
    with (lk.root / change).open("a") as out:
        out.write("# change\n")
    if not change.endswith(".json.lock"):
        git(lk.root, "add", change)
        git(lk.root, "commit", "-qm", "new revision")
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert lk.run("run", "--targets", "ctr-mac,ctr-pc").returncode == 0
    for result in lk.last()["targets"].values():
        assert result["up_ran"] is rebuild
        labels = [step["name"] for step in result["steps"]]
        assert "container:sync" in labels
        assert any("build skipped" in label for label in labels) is (not rebuild)


@pytest.mark.parametrize(
    "instruction,change,rebuild",
    [
        ("ONBUILD COPY", "NOTES.md", True),
        ("ONBUILD COPY", "notes/2026.md", True),
        ("ONBUILD COPY", "README.md", True),
        ("COPY", "README.md", False),
    ],
)
def test_an_inherited_input_refuses_the_build_skip(
    lk: Env, instruction: str, change: str, rebuild: bool
) -> None:
    """#466: a prior build can cover unrelated docs only when the inputs are known."""
    recipe = lk.root / "docker/ubuntu/Dockerfile"
    recipe.write_text(
        recipe.read_text() + "FROM scratch AS base\n"
        f"{instruction} NOTES.md /notes.md\n{instruction} notes /notes\nFROM base\n"
    )
    (lk.root / "NOTES.md").write_text("before")
    (lk.root / "notes").mkdir()
    (lk.root / "notes/2026.md").write_text("before")
    git(lk.root, "add", "docker/ubuntu/Dockerfile", "NOTES.md", "notes/2026.md")
    git(lk.root, "commit", "-qm", "inherited inputs")
    # The old reader recorded builds for ONBUILD recipes. The new one cannot prove
    # their inputs, so running it here would leave no prior record to check.
    lk.record_build()
    state = lk.state / "dotfiles-v2"
    (state / "lockstep").mkdir()
    sha = git(lk.root, "rev-parse", "HEAD")
    for target in ("mac", "pc"):
        metadata = json.loads(
            (state / f"inventory/buildx-{target}.metadata.json").read_text()
        )
        record = {
            "git_check_dirty": True,
            "sha": sha,
            "target": f"ctr-{target}",
            "image_id": metadata["containerimage.digest"],
            "metadata": metadata,
            "up_failed": False,
        }
        (state / f"lockstep/build-ctr-{target}.json").write_text(json.dumps(record))

    with (lk.root / change).open("a") as out:
        out.write("# change\n")
    git(lk.root, "add", change)
    git(lk.root, "commit", "-qm", "new revision")
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert lk.run("run", "--targets", "ctr-mac,ctr-pc").returncode == 0
    targets = lk.last()["targets"]
    assert set(targets) == {"ctr-mac", "ctr-pc"}
    for result in targets.values():
        assert result["up_ran"] is rebuild
        labels = [step["name"] for step in result["steps"]]
        assert "container:sync" in labels
        assert any("build skipped" in label for label in labels) is (not rebuild)


@pytest.mark.parametrize(
    "mirror_arg,rebuild",
    [
        ("pinned", False),  # the recipe's own digest-pinned apt mirror (G26)
        (
            "scratch",
            False,
        ),  # no package access: the same pinned packages from the snapshot
        ("ghcr.io/x/other@sha256:" + "c" * 64, True),  # any other mirror is a new input
    ],
)
def test_apt_mirror_build_arg_reuse(lk: Env, mirror_arg: str, rebuild: bool) -> None:
    pinned = (
        "ghcr.io/ray-manaloto/dotfiles-v2-apt-mirror:20261201T192657Z@sha256:"
        + "b" * 64
    )
    recipe = lk.root / "docker/ubuntu/Dockerfile"
    recipe.write_text(
        f"ARG APT_MIRROR_IMAGE={pinned}\n"
        + recipe.read_text()
        + "FROM ${APT_MIRROR_IMAGE} AS apt-mirror\n"
        "FROM mise AS build\n"
        "RUN --mount=type=bind,from=apt-mirror,target=/mirror true\n"
    )
    git(lk.root, "add", "docker/ubuntu/Dockerfile")
    git(lk.root, "commit", "-qm", "mirror recipe")
    lk.record_build()
    for target in ("pc",):
        path = lk.state / f"dotfiles-v2/inventory/buildx-{target}.metadata.json"
        meta = json.loads(path.read_text())
        meta["buildx.build.provenance"]["invocation"]["parameters"]["root"]["request"][
            "args"
        ]["build-arg:APT_MIRROR_IMAGE"] = (
            pinned if mirror_arg == "pinned" else mirror_arg
        )
        path.write_text(json.dumps(meta))
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert lk.run("run", "--targets", "ctr-pc").returncode == 0
    assert lk.last()["targets"]["ctr-pc"]["up_ran"]
    with (lk.root / "README.md").open("a") as out:
        out.write("# change\n")
    git(lk.root, "add", "README.md")
    git(lk.root, "commit", "-qm", "docs only")
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert lk.run("run", "--targets", "ctr-pc").returncode == 0
    assert lk.last()["targets"]["ctr-pc"]["up_ran"] is rebuild


@pytest.mark.parametrize("target,key", [("ctr-pc", "pc"), ("ctr-mac", "mac")])
@pytest.mark.parametrize("pending", [False, True])
def test_a_pending_recreate_forces_up_despite_unchanged_image_inputs(
    lk: Env, target: str, key: str, pending: bool
) -> None:
    lk.record_build()
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert lk.run("run", "--targets", target).returncode == 0
    assert lk.last()["targets"][target]["up_ran"]
    # Only README changes: the image inputs are identical, so a plain run skips the build...
    with (lk.root / "README.md").open("a") as out:
        out.write("# change\n")
    git(lk.root, "add", "README.md")
    git(lk.root, "commit", "-qm", "docs only")
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    if pending:
        # ...unless container:up deferred a recreate for live sessions: it must retry up.
        record = lk.state / f"dotfiles-v2/lockstep/pending-recreate-{key}.json"
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps({"key": key, "since_unix": 1}), encoding="utf-8")
    assert lk.run("run", "--targets", target).returncode == 0
    result = lk.last()["targets"][target]
    labels = [step["name"] for step in result["steps"]]
    assert result["up_ran"] is pending
    assert any("build skipped" in label for label in labels) is (not pending)


def test_classic_image_store_matches_build_config_digest(lk: Env) -> None:
    lk.record_build()
    path = lk.state / "dotfiles-v2/inventory/buildx-mac.metadata.json"
    meta = json.loads(path.read_text())
    meta["containerimage.config.digest"] = meta["containerimage.digest"]
    meta["containerimage.digest"] = "sha256:" + "2" * 64
    path.write_text(json.dumps(meta))
    assert lk.run("run", "--targets", "ctr-mac").returncode == 0
    assert lk.last()["targets"]["ctr-mac"]["up_ran"]
    assert lk.run("run", "--targets", "ctr-mac").returncode == 0
    assert not lk.last()["targets"]["ctr-mac"]["up_ran"]


def test_failed_mac_up_can_retry_deployment_with_the_built_image(lk: Env) -> None:
    lk.record_build()
    (lk.fake / "failed-mac-up").touch()
    assert lk.run("run", "--targets", "ctr-mac", FAKE_RUNNING="false").returncode == 1
    record = lk.last("build-ctr-mac")
    assert record["up_failed"] and lk.last()["targets"]["ctr-mac"]["rc"] == 17
    metadata = lk.tmp / "retry.json"
    retry = lk.run("retry-image", "--metadata", str(metadata), FAKE_RUNNING="false")
    assert retry.stdout.strip() == record["image_id"]
    assert json.loads(metadata.read_text()) == record["metadata"]
    assert (
        lk.run(
            "retry-image", "--metadata", str(metadata), FAKE_IMAGE="sha256:" + "2" * 64
        ).stdout
        == ""
    )


def test_non_main_sync_only_does_not_build(lk: Env) -> None:
    git(lk.root, "update-ref", "refs/remotes/origin/topic", "HEAD")
    assert (
        lk.run("run", "--ref", "topic", "--targets", "ctr-mac,ctr-pc").returncode == 0
    )
    for result in lk.last()["targets"].values():
        assert not result["up_ran"]
        assert [s["name"] for s in result["steps"]] == [
            "container:sync",
            "rollout-verify",
            "env:doctor",
        ]


def test_dirty_build_revision_cannot_authorize_reuse_after_restore(lk: Env) -> None:
    lk.record_build()
    recipe = lk.root / "docker/ubuntu/Dockerfile"
    original = recipe.read_bytes()
    recipe.write_bytes(original + b"ENV DRIFT=true\n")
    path = lk.state / "dotfiles-v2/inventory/buildx-pc.metadata.json"
    meta = json.loads(path.read_text())
    args = meta["buildx.build.provenance"]["invocation"]["parameters"]["root"][
        "request"
    ]["args"]
    args["vcs:revision"] += "-dirty"
    path.write_text(json.dumps(meta))
    recipe.write_bytes(original)
    for _ in range(2):
        assert lk.run("run", "--targets", "ctr-pc").returncode == 0
        assert lk.last()["targets"]["ctr-pc"]["up_ran"]
        assert not (lk.state / "dotfiles-v2/lockstep/build-ctr-pc.json").exists()


@pytest.mark.parametrize("case", ["manual-drift", "stopped", "dirty-context"])
def test_lockstep_build_record_requires_own_image_and_running_container(
    lk: Env, case: str
) -> None:
    lk.record_build()
    assert lk.run("run", "--targets", "ctr-pc").returncode == 0
    assert lk.last()["targets"]["ctr-pc"]["up_ran"]
    if case == "manual-drift":
        replacement = "sha256:" + "2" * 64
        path = lk.state / "dotfiles-v2/inventory/buildx-pc.metadata.json"
        meta = json.loads(path.read_text())
        meta["containerimage.digest"] = replacement
        path.write_text(json.dumps(meta))
        env = {"FAKE_IMAGE": replacement}
    elif case == "stopped":
        env = {"FAKE_RUNNING": "false"}
    else:
        with (lk.root / "docker/ubuntu/Dockerfile").open("a") as file:
            file.write("ENV CHANGED=true\n")
        env = {}
    assert lk.run("run", "--targets", "ctr-pc", **env).returncode == 0
    assert lk.last()["targets"]["ctr-pc"]["up_ran"]


def test_mac_cleanup_failure_still_syncs_and_verifies(lk: Env) -> None:
    # Image housekeeping is health: it shows red but never fails the rollout (or blocks a merge).
    assert lk.run("run", "--targets", "ctr-mac", FAKE_PRUNE_RC="9").returncode == 0
    result = lk.last()["targets"]["ctr-mac"]
    assert (result["status"], result["rc"]) == ("ok", 0)
    assert result["rollout"] == {"status": "ok", "rc": 0, "failed_steps": []}
    assert result["health"]["status"] == "failed"
    assert result["health"]["failed_steps"] == ["image housekeeping"]
    assert [(r["check"], r["message"]) for r in result["health"]["reasons"]] == [
        ("image housekeeping", "prune build cache: exit 9")
    ]
    assert [(step["name"], step["rc"]) for step in result["steps"]] == [
        ("up", 0),
        ("prune build cache", 9),
        ("container:sync", 0),
        ("rollout-verify", 0),
        ("env:doctor", 0),
    ]


def test_one_failed_target_fails_closed_but_the_rest_finish(lk: Env) -> None:
    (lk.fake / "rc-vm").write_text("3")
    proc = lk.run("run")
    assert proc.returncode == 1, proc.stdout
    receipt = lk.last()
    LockstepReceipt.model_validate(receipt)
    assert receipt["status"] == "failed"
    assert receipt["targets"]["vm"]["status"] == "failed"
    assert receipt["targets"]["vm"]["rc"] == 3
    assert receipt["targets"]["pc"]["status"] == "ok"
    assert not any(
        "env:doctor --target vm" in c for c in lk.calls()
    )  # no verify after a failed sync
    assert not (lk.state / "dotfiles-v2/lockstep/last-success.json").exists()
    doctor = lk.run("doctor")
    assert (
        doctor.returncode == 1
    )  # no all-target success yet: fails, still lists the failed target
    assert f"for sha {receipt['sha'][:12]} failed on vm" in doctor.stdout


def _declare_missing_dotfile(lk: Env) -> None:
    status = {
        "files": [
            {"target": "~/.local/bin/shipkit-land-gh", "state": "missing"},
            {"target": "~/.config/fnox/land/guest-vm.toml", "state": "differs"},
        ],
        "edits": [],
    }
    (lk.fake / "dot-status.json").write_text(json.dumps(status), encoding="utf-8")


def test_mac_sync_applies_newly_declared_dotfiles(lk: Env) -> None:
    _declare_missing_dotfile(lk)
    assert lk.run("run", "--targets", "mac").returncode == 0
    assert any(" dot apply" in c for c in lk.calls())
    assert not (lk.fake / "dot-status.json").exists()
    assert lk.last()["targets"]["mac"]["status"] == "ok"


def test_mac_sync_fails_while_a_declared_dotfile_is_still_missing(lk: Env) -> None:
    _declare_missing_dotfile(lk)
    (lk.fake / "dot-apply-noop").touch()
    proc = lk.run("run", "--targets", "mac")
    assert proc.returncode == 1
    result = lk.last()["targets"]["mac"]
    assert result["status"] != "ok" and result["rc"] != 0


def test_a_refused_mirror_step_names_its_reason_and_the_steps_it_skipped(
    lk: Env,
) -> None:
    shared = lk.home / ".agents/skills"
    (shared / "usage").mkdir(parents=True)
    (shared / "usage/SKILL.md").touch()
    target = lk.home / ".claude/skills"
    target.mkdir(parents=True)
    (target / "usage").symlink_to("../../.agents/skills/usage")
    (shared / "jdx-usage").symlink_to(target / "usage")
    assert lk.run("run", "--targets", "mac").returncode == 1
    assert (shared / "jdx-usage/SKILL.md").is_file()
    assert not (target / "jdx-usage").exists()
    receipt = lk.last()
    LockstepReceipt.model_validate(receipt)
    result = receipt["targets"]["mac"]
    assert result["rollout"] == {
        "status": "failed",
        "rc": 1,
        "failed_steps": ["claude-mirrors"],
        "reason": "Claude skills: shared skill jdx-usage resolves through skills/usage; "
        "refusing to remove it",
        "not_run": [
            "skills",
            "apm-plugins",
            "zsh-completions",
            "pitchfork-supervisor",
            "codex-hook-trust",
        ],
    }
    assert result["steps"][-1]["name"] == "claude-mirrors"
    log = Path(result["log"]).read_text(encoding="utf-8")
    skipped = "not run: " + ", ".join(result["rollout"]["not_run"])
    assert skipped in log
    status = lk.run("status").stdout
    assert result["rollout"]["reason"] in status
    assert skipped in status
    assert not any("host:pitchfork-refresh" in c for c in lk.calls())


@pytest.mark.parametrize(
    "output",
    [
        "",
        "{}",
        '{"add": "skills/new", "remove": []}',
        '{"add": [], "remove": ["/elsewhere"]}',
        '{"add": ["skills/.."], "remove": []}',
    ],
)
def test_mac_mirror_step_requires_a_change_report(tmp_path: Path, output: str) -> None:
    mirror = tmp_path / "mirror.py"
    mirror.write_text(f"import sys\nsys.stdout.write({output!r})\n")
    result = {}
    with (tmp_path / "log").open("w") as log:
        assert (
            _load_lockstep().run_mirrors(
                [sys.executable, "-I", "-B", str(mirror)], log, tmp_path, result
            )
            == 1
        )
    assert "no valid add/remove report" in result["reason"]


def test_mac_sync_reports_legacy_root_replacement(lk: Env) -> None:
    shared = lk.home / ".agents/skills/example"
    shared.mkdir(parents=True)
    (shared / "SKILL.md").touch()
    target = lk.home / ".claude/skills"
    target.parent.mkdir()
    target.symlink_to("../.agents/skills")
    assert lk.run("run", "--targets", "mac").returncode == 0
    assert not target.is_symlink() and (target / "example").samefile(shared)
    assert lk.last()["targets"]["mac"]["rollout"]["claude_mirrors"] == {
        "add": ["skills/example"],
        "remove": ["skills"],
    }


def test_mac_sync_reconciles_a_stale_mirror_with_the_real_helper(lk: Env) -> None:
    """#1283: stale usage plus a new skill. Check the actual plan twice."""
    helper = lk.root / "unix/home/.config/mise/lib/claude_mirrors.py"
    for name in ("foo", "new", "usage"):
        (lk.home / ".agents/skills" / name).mkdir(parents=True)
        (lk.home / ".agents/skills" / name / "SKILL.md").touch()
    target = lk.home / ".claude/skills"
    target.mkdir(parents=True)
    (target / "personal").mkdir()
    (target / "personal/SKILL.md").write_text("mine")
    (target / "custom").symlink_to("../personal-target")
    for name in ("foo", "usage"):
        (target / name).symlink_to(f"../../.agents/skills/{name}")

    def rows() -> list[int]:
        # claude-skill-shadow runs shadow. skills-6harness-parity calls reconcile in check mode.
        return [
            subprocess.run(
                [sys.executable, "-I", "-B", str(helper), mode],
                env={"HOME": str(lk.home)},
                capture_output=True,
                timeout=30,
            ).returncode
            for mode in ("shadow", "check")
        ]

    assert rows() == [1, 1]
    assert lk.run("run", "--targets", "mac").returncode == 0
    assert rows() == [0, 0]
    assert sorted(p.name for p in target.iterdir()) == [
        "custom",
        "foo",
        "new",
        "personal",
    ]
    assert (target / "personal/SKILL.md").read_text() == "mine"
    assert os.readlink(target / "custom") == "../personal-target"
    receipt = lk.last()
    LockstepReceipt.model_validate(receipt)
    result = receipt["targets"]["mac"]
    steps = [s["name"] for s in result["steps"]]
    assert steps[steps.index("dotfiles") : steps.index("codex-hook-trust") + 1] == [
        "dotfiles",
        "claude-mirrors",
        "skills",
        "apm-plugins",
        "zsh-completions",
        "pitchfork-supervisor",
        "codex-hook-trust",
    ]
    assert result["rollout"]["claude_mirrors"] == {
        "add": ["skills/new"],
        "remove": ["skills/usage"],
    }
    log = Path(result["log"]).read_text(encoding="utf-8")
    assert '{"add": ["skills/new"], "remove": ["skills/usage"]}' in log
    assert "keeping personal Claude directory skills/personal" in log
    links = {p.name: p.lstat().st_ino for p in target.iterdir()}
    assert lk.run("run", "--targets", "mac").returncode == 0
    assert {p.name: p.lstat().st_ino for p in target.iterdir()} == links
    assert lk.last()["targets"]["mac"]["rollout"]["claude_mirrors"] == {
        "add": [],
        "remove": [],
    }


def test_lost_leaf_is_a_failure(lk: Env) -> None:
    (lk.root / "unix/home/.config/mise/lib/reviewer_plugins.py").write_text(
        "raise SystemExit(7)\n"
    )
    proc = lk.run("run")
    assert proc.returncode == 1
    assert lk.last()["targets"]["mac"]["rc"] == 7


def test_up_runs_first_when_the_pin_changed_and_after_a_floor_exit(lk: Env) -> None:
    assert lk.run("run").returncode == 0
    lk.set_pin("2026.12.1")
    (lk.fake / "calls").unlink()
    assert lk.run("run").returncode == 0
    pc = [c for c in lk.calls() if c.endswith(("pc:up", "pc:sync"))]
    assert [c.split()[-1] for c in pc] == ["pc:up", "pc:sync"]
    assert any("container:up --target mac" in c for c in lk.calls())
    assert lk.last()["targets"]["pc"]["up_ran"] is True
    # Same pin again: no up. A guest below the floor exits 5: up once, then the sync is retried.
    lk.record_build()
    assert lk.run("run", "--targets", "ctr-pc").returncode == 0
    (lk.fake / "calls").unlink()
    (lk.fake / "floor-vm").write_text("")
    (lk.fake / "floor-ctr-pc").write_text(
        ""
    )  # The same exit means container policy drift.
    assert lk.run("run").returncode == 0
    vm = [c.split()[3] for c in lk.calls() if " vm:" in c]
    assert vm == ["vm:sync", "vm:up", "vm:sync"]
    ctr = [
        c.split()[3] for c in lk.calls() if "container:" in c and "--target pc " in c
    ]
    assert ctr == ["container:sync", "container:up", "container:sync"]


@pytest.mark.parametrize("how", ["file", "env", "file-json", "pc-only"])
def test_hold_switch_holds_pc_and_everything_else_proceeds(lk: Env, how: str) -> None:
    extra: dict[str, str] = {}
    if how == "pc-only":
        assert (
            lk.run("hold", "--on", "--targets", "pc", "--reason", "work").returncode
            == 0
        )
    elif how == "env":
        extra["DOTFILES_LOCKSTEP_HOLD"] = "1"
    else:
        hold = lk.state / "dotfiles-v2/lockstep/hold"
        hold.parent.mkdir(parents=True)
        hold.write_text(
            ""
            if how == "file"
            else json.dumps({"targets": ["pc", "ctr-pc"], "reason": "wave-1b"})
        )
    proc = lk.run("run", **extra)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    receipt = lk.last()
    LockstepReceipt.model_validate(receipt)
    assert receipt["status"] == "ok"  # held targets never block ok; `held` names them
    assert receipt["held"] == ["ctr-pc", "pc"]
    if how == "pc-only":
        assert receipt["targets"]["ctr-pc"]["reason"] == "work"
        assert not (lk.fake / "started-ctr-pc").exists()
    assert receipt["targets"]["pc"]["status"] == "held"
    assert (
        receipt["targets"]["ctr-pc"]["status"] == "held"
    )  # it drives docker on the pc host
    assert all(
        receipt["targets"][t]["status"] == "ok" for t in ("mac", "ctr-mac", "vm")
    )
    assert not any("pc:sync" in c or "pc:up" in c or "pc-host" in c for c in lk.calls())
    assert "held: ctr-pc, pc" in proc.stdout
    assert (
        lk.last("last-success")["run_id"] == receipt["run_id"]
    )  # held-aware: it advances
    assert "held: ctr-pc, pc" in lk.run("status", **extra).stdout
    assert "HELD" in lk.run("doctor", **extra).stdout


def test_pc_hold_skips_floor_repair_for_guest_only_selection(tmp_path, monkeypatch):
    ls = _load_lockstep()
    monkeypatch.setenv("DOTFILES_LOCKSTEP_HOLD", "pc")
    monkeypatch.setattr(
        ls, "run_floor_repair", lambda *a, **kw: pytest.fail("floor repair")
    )
    held, _ = ls.held_targets()
    assert not ls.repair_floor_before_targets(["ctr-pc", "proj-alpha"], held, tmp_path)


def test_container_hold_keeps_its_own_reason_and_does_not_hold_pc(monkeypatch):
    ls = _load_lockstep()
    ls.write_json(ls.state_dir() / "hold", {"targets": ["ctr-pc"], "reason": "guest"})
    monkeypatch.delenv("DOTFILES_LOCKSTEP_HOLD", raising=False)
    assert ls.held_targets()[0] == {"ctr-pc": "guest"}
    monkeypatch.setenv("DOTFILES_LOCKSTEP_HOLD", "pc")
    assert ls.held_targets()[0]["ctr-pc"] == "guest"


def test_hold_task_roundtrip(lk: Env) -> None:
    assert "not held" in lk.run("hold").stdout
    assert lk.run("hold", "--on", "--reason", "hub work").returncode == 0
    assert "HELD" in lk.run("hold").stdout
    assert lk.run("hold", "--on", "--targets", "bogus").returncode == 2
    assert lk.run("hold", "--off").returncode == 0
    lk.idle()  # clearing a hold starts one catch-up run
    assert "not held" in lk.run("hold").stdout


def test_clearing_a_hold_syncs_the_targets_that_were_held(lk: Env) -> None:
    assert lk.run("hold", "--on").returncode == 0
    assert lk.run("run").returncode == 0  # ok, with pc and ctr-pc held
    assert lk.last("last-success")["held"] == ["ctr-pc", "pc"]
    assert not any("pc:sync" in c for c in lk.calls())
    assert lk.run("hold", "--off").returncode == 0
    lk.idle()
    assert any("pc:sync" in c for c in lk.calls())
    assert "held" not in lk.last()


def test_three_rapid_triggers_run_exactly_two_syncs(lk: Env) -> None:
    lk.fifo("block")
    first = lk.run("trigger", "--sha", "a")
    assert "started in the background" in first.stdout, first.stdout + first.stderr
    deadline = time.monotonic() + 30
    while not (lk.fake / "started-pc").exists():  # sync #1 is running and blocked
        assert time.monotonic() < deadline
        time.sleep(0.05)
    second = lk.run("trigger", "--sha", "b")
    third = lk.run("trigger", "--sha", "c")
    assert "unless the last sync already covers that sha" in second.stdout
    assert "unless the last sync already covers that sha" in third.stdout
    lk.unblock()
    lk.idle()
    receipts = sorted((lk.state / "dotfiles-v2/lockstep/receipts").glob("*.json"))
    assert len(receipts) == 2
    assert sum(c.split(" --sha")[0].endswith("pc:sync") for c in lk.calls()) == 2
    assert all(json.loads(p.read_text())["trigger"] == "land" for p in receipts)
    assert lk.last()["gate"].startswith("ungated")


@pytest.mark.parametrize("status, count", [("ok", 1), ("failed", 2)])
def test_repeat_trigger_for_same_sha_retries_only_after_failure(
    lk: Env, status: str, count: int
) -> None:
    sha = git(lk.root, "rev-parse", "origin/main")
    state = lk.state / "dotfiles-v2/lockstep"
    if status == "failed":
        (lk.fake / "rc-pc").write_text("3")
    lk.fifo("block")
    try:
        assert "started in the background" in lk.run("trigger", "--sha", sha).stdout
        _wait_for(lk.fake / "started-pc")
        assert lk.run("trigger", "--sha", sha).returncode == 0
        assert (state / "dirty").exists()  # The running sync can still fail.
    finally:
        lk.unblock()
    lk.idle()
    receipts = [json.loads(p.read_text()) for p in (state / "receipts").glob("*.json")]
    assert len(receipts) == count
    assert all(r["sha"] == sha and r["status"] == status for r in receipts)


def _deferral(key: str, updated: int | str) -> str:
    return json.dumps(
        {
            "key": key,
            "since_unix": 1,
            "updated_unix": updated,
            "exec_sessions": 1,
            "ssh_logins": 0,
            "image": "dev",
        }
    )


@pytest.mark.parametrize(
    "case", ["plain", "force", "recreate", "deferred", "stale", "offline"]
)
def test_repeat_skips_only_if_no_work_is_pending(lk: Env, case: str) -> None:
    first = latest = git(lk.root, "rev-parse", "origin/main")
    state = lk.state / "dotfiles-v2/lockstep"
    lk.env["DOTFILES_LOCKSTEP_CI_TIMEOUT"] = "0"
    lk.fifo("block")
    try:
        assert lk.run("trigger", "--sha", first).returncode == 0
        _wait_for(lk.fake / "started-pc")
        if case == "force":
            assert lk.run("trigger", "--sha", "").returncode == 0
        elif case == "recreate":
            (state / "pending-recreate-mac.json").write_text('{"key":"mac"}')
        elif case == "deferred":
            _wait_for(lk.fake / "started-ctr-pc")
            (state / "pending-recreate-pc.json").write_text(
                _deferral("pc", int(time.time()))
            )
        elif case in {"stale", "offline"}:
            origin = lk.tmp / "origin"
            if case == "stale":
                git(lk.tmp, "clone", "-q", str(lk.root), str(origin))
                git(origin, "commit", "-q", "--allow-empty", "-m", "new main")
                latest = git(origin, "rev-parse", "HEAD")
            git(lk.root, "remote", "add", "origin", str(origin))
        assert lk.run("trigger", "--sha", first).returncode == 0
        assert git(lk.root, "rev-parse", "origin/main") == first
    finally:
        lk.unblock()
    lk.idle()
    receipts = [
        json.loads(p.read_text()) for p in sorted((state / "receipts").glob("*.json"))
    ]
    assert receipts[0]["status"] == "ok"
    assert len(receipts) == (1 if case in {"plain", "deferred"} else 2)
    if case == "deferred":
        assert (state / "pending-recreate-pc.json").exists()
    if case == "offline":
        assert receipts[-1]["status"] == "skipped"  # Normal CI gate could not fetch.
    else:
        assert receipts[-1]["status"] == "ok" and receipts[-1]["sha"] == latest


def _repeat_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, up_ran: bool):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    mod = _load_lockstep()
    state = mod.state_dir()
    sha = "a" * 40
    target = {
        "status": "ok",
        "up_ran": up_ran,
        "started_unix_ns": 10_250_000_000,
        "finished_unix_ns": 12_750_000_000,
    }
    targets = dict.fromkeys(mod.TARGETS, target)
    last = mod.make_receipt("run", sha, "main", "land", 10_100_000_000, targets, "slot")
    last["ci_gate"] = f"verified: ci run 1 concluded success at {sha[:12]}"
    last["finished_unix_ns"] = 12_800_000_000
    for name in ("last.json", "last-success.json"):
        mod.write_json(state / name, last)
    path = state / "pending-recreate-mac.json"
    return mod, path, sha


@pytest.mark.parametrize(
    "updated,mtime,up_ran,covered",
    [
        (10, 10_500_000_000, True, True),  # date +%s truncates the first second
        (10, 10_500_000_000, False, False),  # no container:up for this guest
        (9, 10_500_000_000, True, False),  # stale update, even if the file was touched
        (13, 13_000_000_000, True, False),  # same since_unix, newer update
        (12, 12_900_000_000, True, False),  # rewritten after finish in the same second
        ("10", 10_500_000_000, True, False),  # malformed marker
    ],
)
def test_repeat_requires_a_deferral_seen_by_the_container_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    updated: int | str,
    mtime: int,
    up_ran: bool,
    covered: bool,
) -> None:
    mod, path, sha = _repeat_state(tmp_path, monkeypatch, up_ran)
    path.write_text(_deferral("mac", updated))
    os.utime(path, ns=(mtime, mtime))
    assert mod._covered_by_last_sync({"ref": "main", "sha": sha}, sha) is covered


def test_repeat_refuses_a_marker_replaced_during_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod, path, sha = _repeat_state(tmp_path, monkeypatch, up_ran=True)
    path.write_text(_deferral("mac", 10))
    os.utime(path, ns=(10_500_000_000, 10_500_000_000))
    # Another container:up replaces the marker after the receipt, still in second 12.
    replacement = path.with_suffix(".tmp")
    replacement.write_text(_deferral("mac", 12))
    os.utime(replacement, ns=(12_900_000_000, 12_900_000_000))
    read_json = mod.read_json

    def replace_before_read(source: Path):
        if source == path:
            replacement.replace(path)
        return read_json(source)

    monkeypatch.setattr(mod, "read_json", replace_before_read)
    assert not mod._covered_by_last_sync({"ref": "main", "sha": sha}, sha)


@pytest.mark.parametrize("case", ["same", "newer", "held"])
def test_watch_during_sync_repeats_only_for_newer_sha_or_held_targets(
    lk: Env, case: str
) -> None:
    # Give the real watcher a local origin and the real trigger in the fake checkout.
    origin = lk.tmp / "origin"
    git(lk.tmp, "clone", "-q", str(lk.root), str(origin))
    git(lk.root, "remote", "add", "origin", str(origin))
    state = lk.state / "dotfiles-v2/lockstep"
    first = git(lk.root, "rev-parse", "HEAD")
    if case == "held":
        lk.env["DOTFILES_LOCKSTEP_HOLD"] = "1"
    scripts = lk.root / "tasks/py"
    scripts.symlink_to(LOCKSTEP.parent)
    lk.fifo("block")
    try:
        assert lk.run("trigger", "--sha", first).returncode == 0
        _wait_for(lk.fake / "started-vm")
        if case == "newer":
            git(origin, "commit", "-q", "--allow-empty", "-m", "next land")
        watched = git(origin, "rev-parse", "HEAD")
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(LOCKSTEP.with_name("sync_watch.py")),
                "--root",
                str(lk.root),
            ],
            env={**lk.env, "DOTFILES_EVENT_HOOKS_DIR": str(lk.tmp / "hooks")},
            check=True,
            timeout=30,
        )
        assert json.loads((state / "dirty").read_text())["sha"] == watched
    finally:
        scripts.unlink()  # Leave the checkout clean for the next fast-forward.
        lk.unblock()
    lk.idle()
    receipts = [
        json.loads(p.read_text()) for p in sorted((state / "receipts").glob("*.json"))
    ]
    assert [r["sha"] for r in receipts] == (
        [first] if case == "same" else [first, watched]
    )
    assert all(r["status"] == "ok" for r in receipts)
    assert bool(receipts[0].get("held")) == (case == "held")


def test_two_lands_that_move_main_during_one_running_sync_end_at_the_latest_main(
    lk: Env,
) -> None:
    """The lead-override merge lands while a sync runs (sync_red.gate): pr:land fast-forwards main, then triggers."""
    lk.fifo("block")
    assert "started in the background" in lk.run("trigger", "--sha", "a").stdout
    deadline = time.monotonic() + 30
    while not (lk.fake / "started-pc").exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    for msg in ("land one", "land two"):
        git(lk.root, "commit", "-q", "--allow-empty", "-m", msg)
        git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
        out = lk.run("trigger", "--sha", git(lk.root, "rev-parse", "HEAD")).stdout
        assert "unless the last sync already covers that sha" in out
    latest = git(lk.root, "rev-parse", "origin/main")
    lk.unblock()
    lk.idle()
    lock = lk.state / "dotfiles-v2/lockstep"
    assert lk.last()["sha"] == latest and lk.last()["status"] == "ok"
    assert not (lock / "dirty").exists() and not (lock / "dirty.claimed").exists()
    receipts = sorted((lock / "receipts").glob("*.json"))
    assert json.loads(receipts[-1].read_text())["sha"] == latest
    assert len(receipts) <= 3  # the in-flight run plus one more, never one per land


def test_doctor_fails_when_the_last_sync_is_behind(lk: Env) -> None:
    assert (
        "not applicable" in lk.run("doctor").stdout
    )  # a host that never ran sync:all stays quiet
    assert lk.run("hold", "--off").returncode == 0  # creates the state dir
    assert "no successful all-target" in lk.run("doctor").stderr
    assert lk.run("run").returncode == 0
    assert "is current" in lk.run("doctor").stdout
    for n in range(4):
        git(lk.root, "commit", "-q", "--allow-empty", "-m", f"merge {n}")
        git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert (r := lk.run("doctor")).returncode == 1 and "4 merges behind" in r.stderr
    assert "skipped" in lk.run("doctor", DOTFILES_DOCTOR_SCOPE="repo").stdout


def _wait_for(path: Path, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < deadline, path
        time.sleep(0.05)


def test_red_main_ci_skips_the_sync_loudly(lk: Env) -> None:
    (lk.fake / "ci-state").write_text("red")
    first = lk.run("trigger", "--sha", "a")
    assert "started in the background" in first.stdout
    lk.idle()
    receipt = lk.last()
    LockstepReceipt.model_validate(receipt)
    assert receipt["status"] == "skipped"
    assert "main CI red at" in receipt["skipped"]
    assert receipt["sha"] == git(lk.root, "rev-parse", "origin/main")
    assert not any(" pc:sync" in c or "dot status" in c for c in lk.calls())
    assert not (lk.state / "dotfiles-v2/lockstep/last-success.json").exists()
    assert "SKIPPED: main CI red" in lk.run("doctor").stdout
    assert "event=push" in (lk.fake / "gh_calls").read_text()


def test_running_ci_is_waited_for_then_synced(lk: Env) -> None:
    (lk.fake / "ci-state").write_text("running")
    lk.run("trigger", "--sha", "a")
    time.sleep(1.0)
    assert not lk.calls()  # still waiting: nothing synced while CI runs
    (lk.fake / "ci-state").write_text("success")
    lk.idle()
    assert lk.last()["status"] == "ok"
    assert sum(c.split(" --sha")[0].endswith("pc:sync") for c in lk.calls()) == 1


def test_cancelled_ci_waits_for_the_newer_sha(lk: Env) -> None:
    old = git(lk.root, "rev-parse", "origin/main")
    (lk.fake / "ci-state").write_text("cancelled")  # the superseded run
    lk.run("trigger", "--sha", "a")
    time.sleep(0.6)
    assert not lk.calls()  # a cancelled run is never synced
    git(lk.root, "commit", "-q", "--allow-empty", "-m", "newer merge")
    new = git(lk.root, "rev-parse", "HEAD")
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    (lk.fake / f"ci-{new}").write_text("success")
    lk.idle()
    receipt = lk.last()
    assert receipt["status"] == "ok" and receipt["sha"] == new != old
    assert sum(c.split(" --sha")[0].endswith("pc:sync") for c in lk.calls()) == 1


def test_ci_wait_times_out_with_a_skipped_receipt(lk: Env) -> None:
    for state, reason in (("running", "not green"), ("error", "not green")):
        (lk.fake / "ci-state").write_text(state)
        lk.run("trigger", "--sha", "a", DOTFILES_LOCKSTEP_CI_TIMEOUT="0.5")
        lk.idle()
        receipt = lk.last()
        assert receipt["status"] == "skipped" and reason in receipt["skipped"]
    assert not lk.calls()


def test_receipt_records_how_main_ci_was_handled(lk: Env) -> None:
    (lk.fake / "ci-state").write_text("red")
    lk.run(
        "trigger", "--sha", "a", DOTFILES_LOCKSTEP_REQUIRE_CI="0"
    )  # bypass: red CI is not consulted
    lk.idle()
    receipt = lk.last()
    assert receipt["status"] == "ok" and receipt["ci_gate"].startswith("bypassed")
    assert not (lk.fake / "gh_calls").exists()
    (lk.fake / "ci-state").write_text("success")
    lk.run("trigger", "--sha", "b")
    lk.idle()
    assert lk.last()["ci_gate"].startswith("verified")
    assert lk.run("run").returncode == 0
    assert lk.last()["ci_gate"].startswith("not-checked")


@pytest.mark.parametrize("prior", ["manual", "bypassed"])
def test_repeat_requires_ci_after_unchecked_success(lk: Env, prior: str) -> None:
    sha = git(lk.root, "rev-parse", "origin/main")

    def retry(state: str) -> None:
        (lk.fake / "ci-state").write_text(state)
        proc = lk.run("trigger", "--sha", sha)
        assert proc.returncode == 0, proc.stderr
        lk.idle()

    if prior == "manual":
        assert lk.run("run", DOTFILES_LOCKSTEP_HOLD="vm").returncode == 0
    else:
        lk.env["DOTFILES_LOCKSTEP_REQUIRE_CI"] = "0"
        retry("red")
    first = lk.last("last-success")
    assert first["sha"] == sha and prior in first["ci_gate"]
    assert not (lk.fake / "gh_calls").exists()

    # A watcher retry must not keep the merge gate busy while CI is pending.
    lk.env.update(DOTFILES_LOCKSTEP_REQUIRE_CI="1", DOTFILES_LOCKSTEP_CI_TIMEOUT="1")
    for checks, state in enumerate(("running", "cancelled", "unreadable"), 1):
        retry(state)
        assert lk.last() == first
        assert (lk.fake / "gh_calls").read_text().count("event=push") == checks

    pending = lk.state / "dotfiles-v2/lockstep/pending-recreate-mac.json"
    pending.write_text('{"key":"mac"}')
    retry("running")
    assert lk.last() == first
    pending.unlink()
    retry("red")
    assert lk.last()["status"] == "skipped"
    retry("running")
    assert "main CI red" in lk.last()["skipped"]
    assert lk.run("run", "--targets", "mac").returncode == 0
    retry("running")
    assert lk.last()["explicit_targets"]
    assert _syncs(lk) == 1

    for _ in range(2):
        retry("success")
        assert _syncs(lk) == 2


def test_legacy_success_needs_at_most_one_verified_rollout(lk: Env) -> None:
    assert lk.run("run").returncode == 0
    old = lk.last()
    del old["ci_gate"]
    for name in ("last", "last-success"):
        (lk.state / f"dotfiles-v2/lockstep/{name}.json").write_text(json.dumps(old))
    for required, count in (("0", 1), ("1", 2), ("1", 2)):
        proc = lk.run(
            "trigger", "--sha", old["sha"], DOTFILES_LOCKSTEP_REQUIRE_CI=required
        )
        assert proc.returncode == 0, proc.stderr
        lk.idle()
        assert _syncs(lk) == count
    assert lk.last("last-success")["ci_gate"].startswith("verified: ci run ")


def _syncs(lk: Env) -> int:
    return sum(c.split(" --sha")[0].endswith("pc:sync") for c in lk.calls())


def test_a_green_merge_queue_run_starts_the_sync_without_the_push_run(lk: Env) -> None:
    (lk.fake / "mg-state").write_text("success")
    (lk.fake / "ci-state").write_text("running")  # main's push run is still going
    lk.run("trigger", "--sha", "a")
    lk.idle()
    receipt = lk.last()
    assert receipt["status"] == "ok" and _syncs(lk) == 1
    assert "merge_group ci run 9" in receipt["ci_gate"]
    assert "WARNING" in receipt["ci_gate"] and "not finished" in receipt["ci_gate"]
    assert "WARNING" in lk.run("status").stdout
    assert lk.run("trigger", "--sha", receipt["sha"]).returncode == 0
    lk.idle()
    assert lk.last()["run_id"] == receipt["run_id"]


def test_a_failed_image_cache_export_on_the_push_run_only_warns(lk: Env) -> None:
    (lk.fake / "mg-state").write_text("success")
    (lk.fake / "ci-state").write_text("red")
    (lk.fake / "jobs").write_text(
        "Changes|success\nCompose Config|success\nImage Build (linux/amd64)|failure\nImage Build|failure\n"
    )
    lk.run("trigger", "--sha", "a")
    lk.idle()
    receipt = lk.last()
    assert receipt["status"] == "ok" and _syncs(lk) == 1
    assert "Image Build (linux/amd64) failure" in receipt["ci_gate"]
    assert (
        "  WARNING: main push CI job Image Build (linux/amd64)"
        in lk.run("status").stdout
    )


def test_a_failed_shared_job_on_the_push_run_still_fails_the_sync(lk: Env) -> None:
    (lk.fake / "mg-state").write_text("success")
    (lk.fake / "ci-state").write_text("red")
    (lk.fake / "jobs").write_text(
        "Lint, Gates, and Tests|failure\nImage Build|success\n"
    )
    lk.run("trigger", "--sha", "a")
    lk.idle()
    receipt = lk.last()
    assert (
        receipt["status"] == "skipped"
        and "Lint, Gates, and Tests failure" in receipt["skipped"]
    )
    assert not lk.calls()


def test_a_failed_push_run_with_no_named_job_still_fails_the_sync(lk: Env) -> None:
    (lk.fake / "mg-state").write_text("success")
    (lk.fake / "ci-state").write_text("red")
    lk.run("trigger", "--sha", "a")
    lk.idle()
    assert lk.last()["status"] == "skipped" and not lk.calls()


def test_the_verdict_rereads_the_push_run_and_fails_on_a_shared_job(lk: Env) -> None:
    sha = git(lk.root, "rev-parse", "origin/main")
    (lk.fake / "ci-state").write_text("red")
    (lk.fake / "jobs").write_text("Bootstrap Convergence|failure\n")
    proc = lk.run(
        "run",
        "--sha",
        sha,
        "--ci-gate",
        "verified: merge_group ci run 9 concluded success",
    )
    assert proc.returncode != 0
    assert (
        lk.last()["status"] == "failed"
        and "Bootstrap Convergence failure" in lk.last()["error"]
    )


@pytest.mark.parametrize("mg", ["failure", "cancelled", "othersha", "none", "error"])
def test_a_merge_queue_run_that_is_not_green_for_this_sha_waits_for_the_push_run(
    lk: Env, mg: str
) -> None:
    (lk.fake / "mg-state").write_text(mg)
    (lk.fake / "ci-state").write_text("running")
    lk.run("trigger", "--sha", "a", DOTFILES_LOCKSTEP_CI_TIMEOUT="0.5")
    lk.idle()
    receipt = lk.last()
    assert receipt["status"] == "skipped" and "not green" in receipt["skipped"]
    assert not lk.calls()


def test_without_a_merge_queue_run_a_green_push_run_still_syncs(lk: Env) -> None:
    (lk.fake / "mg-state").write_text("none")
    lk.run("trigger", "--sha", "a")
    lk.idle()
    assert lk.last()["status"] == "ok" and "merge_group" not in lk.last()["ci_gate"]


SHA = "a" * 40
EXPORT_LEG = "Image Build (linux/amd64)"
_FAILED, _GOING = ("completed", "failure"), ("in_progress", None)
# (case, push run (status, conclusion) or None for an unreadable list, jobs or None for unreadable, blocks?, text)
PUSH_RUN_CASES = [
    (
        "shared job cancelled",
        ("completed", "cancelled"),
        {"Lint, Gates, and Tests": "cancelled"},
        True,
        "Lint, Gates, and Tests cancelled",
    ),
    (
        "shared job startup_failure",
        _FAILED,
        {"Bootstrap Convergence": "startup_failure"},
        True,
        "Bootstrap Convergence startup_failure",
    ),
    (
        "unknown conclusion",
        _FAILED,
        {"Changes": "action_required"},
        True,
        "Changes action_required",
    ),
    (
        "health job is shared",
        _FAILED,
        {"Image Build Health": "failure"},
        True,
        "Image Build Health failure",
    ),
    (
        "aggregate fails alone",
        _FAILED,
        {"Image Build": "failure", EXPORT_LEG: "success"},
        True,
        "Image Build failure",
    ),
    (
        "prefix lookalike",
        _FAILED,
        {"Image Build (linux/riscv64)": "failure"},
        True,
        "riscv64",
    ),
    (
        "leak scan is not advisory",
        _FAILED,
        {"Image Cache Leak Scan (image-amd64)": "failure"},
        True,
        "Leak Scan",
    ),
    (
        "run startup_failure, no job",
        ("completed", "startup_failure"),
        {},
        True,
        "no failed job named",
    ),
    ("failed run, jobs unreadable", _FAILED, None, True, "jobs unreadable"),
    (
        "export leg cancelled",
        ("completed", "cancelled"),
        {
            EXPORT_LEG: "cancelled",
            "Image Build": "cancelled",
            "Changes": "success",
            "Compose Config": "success",
        },
        False,
        "follows the image cache export",
    ),
    (
        "export leg failed, aggregate follows",
        _FAILED,
        {
            EXPORT_LEG: "failure",
            "Image Build": "failure",
            "Changes": "success",
            "Compose Config": "success",
        },
        False,
        "image cache export, advisory",
    ),
    (
        "aggregate fails with an export leg but its classifier was skipped",
        _FAILED,
        {
            EXPORT_LEG: "failure",
            "Image Build": "failure",
            "Changes": "skipped",
            "Compose Config": "success",
        },
        True,
        "Image Build failure",
    ),
    ("run list unreadable", None, {}, False, "unreadable"),
    ("unfinished run, jobs unreadable", _GOING, None, False, "jobs unreadable"),
    (
        "shared job still going",
        _GOING,
        {"Lint, Gates, and Tests": None, EXPORT_LEG: None},
        False,
        "Lint, Gates, and Tests; Image Build (linux/amd64) still going and not seen",
    ),
    (
        "unfinished run with a failed shared job",
        _GOING,
        {"Changes": "failure", EXPORT_LEG: None},
        True,
        "Changes failure",
    ),
]


@pytest.mark.parametrize(
    ("run", "jobs", "blocks", "text"),
    [c[1:] for c in PUSH_RUN_CASES],
    ids=[c[0] for c in PUSH_RUN_CASES],
)
def test_push_run_report_blocks_or_warns_and_is_never_silent(
    monkeypatch: pytest.MonkeyPatch,
    run: tuple | None,
    jobs: dict | None,
    blocks: bool,
    text: str,
) -> None:
    mod = _load_lockstep()

    def fake(_root: Path, query: str) -> dict | None:
        if "/jobs" in query:
            if jobs is None:
                return None
            return {"jobs": [{"name": n, "conclusion": c} for n, c in jobs.items()]}
        if run is None:
            return None
        return {
            "workflow_runs": [
                {"id": 5, "head_sha": SHA, "status": run[0], "conclusion": run[1]}
            ]
        }

    monkeypatch.setattr(mod, "_gh_json", fake)
    blocking, warnings = mod.push_run_report(Path("."), SHA, "main")
    assert bool(blocking) is blocks
    assert text in "; ".join(blocking if blocks else warnings)
    assert blocks or all(w.startswith("WARNING: ") for w in warnings)
    assert (
        blocking or warnings
    )  # a push run that is not a finished success always says so


def test_the_export_job_names_block_on_a_ref_other_than_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_lockstep()
    run = {"id": 5, "head_sha": SHA, "status": "completed", "conclusion": "failure"}
    jobs = [
        {"name": EXPORT_LEG, "conclusion": "failure"},
        {"name": "Image Build", "conclusion": "failure"},
        {"name": "Changes", "conclusion": "success"},
        {"name": "Compose Config", "conclusion": "success"},
    ]
    monkeypatch.setattr(
        mod,
        "_gh_json",
        lambda _r, q: {"jobs": jobs} if "/jobs" in q else {"workflow_runs": [run]},
    )
    assert mod.push_run_report(Path("."), SHA, "main")[0] == []
    blocking, _ = mod.push_run_report(Path("."), SHA, "release")
    assert blocking == [f"{EXPORT_LEG} failure", "Image Build failure"]


def test_a_merge_queue_run_without_a_usable_id_never_satisfies_the_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_lockstep()
    row = {"head_sha": SHA, "status": "completed", "conclusion": "success"}
    for bad_id in (None, "x", 0):
        monkeypatch.setattr(
            mod, "_gh_json", lambda *_, i=bad_id: {"workflow_runs": [{**row, "id": i}]}
        )
        assert mod.merge_group_success(Path("."), SHA) == ""
    monkeypatch.setattr(
        mod, "_gh_json", lambda *_: {"workflow_runs": [{**row, "id": 7}, "junk"]}
    )
    assert mod.merge_group_success(Path("."), SHA) == "7"


def test_run_refuses_a_sha_that_is_no_longer_the_tip(lk: Env) -> None:
    old = git(lk.root, "rev-parse", "origin/main")
    git(lk.root, "commit", "-q", "--allow-empty", "-m", "newer")
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    proc = lk.run("run", "--sha", old)
    assert proc.returncode == 76 and "moved" in proc.stderr
    assert not lk.calls()
    assert not (lk.state / "dotfiles-v2/lockstep/last.json").exists()
    assert (
        lk.run("run", "--sha", git(lk.root, "rev-parse", "origin/main")).returncode == 0
    )


def test_a_land_during_the_ci_wait_regates_the_newest_sha(lk: Env) -> None:
    (lk.fake / "ci-state").write_text("running")
    lk.run("trigger", "--sha", "a")
    time.sleep(0.5)
    git(lk.root, "commit", "-q", "--allow-empty", "-m", "newer")
    new = git(lk.root, "rev-parse", "HEAD")
    (lk.fake / f"ci-{new}").write_text("success")
    # pr:land marks dirty first, then the ref moves: the waiting runner must drop the old wait.
    lk.run("trigger", "--sha", new)
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    lk.idle()
    assert lk.last()["sha"] == new and lk.last()["status"] == "ok"
    assert sum(c.split(" --sha")[0].endswith("pc:sync") for c in lk.calls()) == 1


def test_subset_and_empty_runs_never_count_as_the_last_all_target_sync(lk: Env) -> None:
    assert lk.run("run", "--targets", "mac").returncode == 0
    assert lk.last()["status"] == "ok"
    assert not (lk.state / "dotfiles-v2/lockstep/last-success.json").exists()
    assert lk.run("run", "--targets", ",").returncode == 2


def test_malformed_hold_files_hold_pc_and_never_crash(lk: Env) -> None:
    hold = lk.state / "dotfiles-v2/lockstep/hold"
    hold.parent.mkdir(parents=True)
    hold.write_text(json.dumps({"targets": None, "reason": "x"}))
    assert lk.run("hold").stdout.count("pc") >= 1
    hold.unlink()
    hold.mkdir()  # unreadable as a file
    assert "HELD" in lk.run("hold").stdout
    assert lk.run("doctor").returncode == 1


def test_doctor_flags_a_pending_marker_without_a_runner(lk: Env) -> None:
    state = lk.state / "dotfiles-v2/lockstep"
    state.mkdir(parents=True)
    (state / "dirty").write_text("1 x")
    assert "no runner is alive" in lk.run("doctor").stdout


def test_a_runner_crash_is_recorded_not_silent(lk: Env) -> None:
    proc = lk.run("trigger", "--sha", "a", DOTFILES_LOCKSTEP_CI_POLL="not-a-float")
    assert "started in the background" in proc.stdout
    lk.idle()
    receipt = lk.last()
    assert receipt["status"] == "failed" and "runner crashed" in receipt["error"]


def test_the_sync_runs_under_gate_slot_with_argv_elements(lk: Env) -> None:
    (lk.root / "tasks/gate").mkdir(parents=True)
    (lk.root / "tasks/gate/slot").write_text("#!/bin/sh\n")
    lk.run("trigger", "--sha", "a")
    lk.idle()
    receipt = lk.last()
    assert receipt["status"] == "ok" and receipt["gate"] == "slot"
    argv = (lk.fake / "gate_argv").read_text().split("\n")
    assert argv[:3] == [
        "--label",
        "lockstep-sync",
        "--",
    ]  # task args reach gate:slot as separate elements
    assert argv[-6:-1] == ["container:up", "--target", "mac", "--ref", "main"]
    assert (
        f"DOTFILES_LOCKSTEP_EXPECTED_SHA={git(lk.root, 'rev-parse', 'origin/main')}"
        in argv
    )
    assert sum("run gate:slot" in call for call in lk.calls()) == 1


def test_a_refused_gate_is_a_loud_failed_receipt(lk: Env) -> None:
    (lk.root / "tasks/gate").mkdir(parents=True)
    (lk.root / "tasks/gate/slot").write_text("#!/bin/sh\n")
    (lk.fake / "gate-refuse").write_text("")
    lk.run("trigger", "--sha", "a")
    lk.idle()
    receipt = lk.last()
    assert receipt["status"] == "failed" and receipt["targets"]["ctr-mac"]["rc"] == 75
    assert all(
        target["status"] == "ok"
        for name, target in receipt["targets"].items()
        if name != "ctr-mac"
    )


def test_a_mise_pin_bump_triggers_up_for_the_vm(lk: Env) -> None:
    dockerfile = lk.root / "docker/ubuntu/Dockerfile"
    dockerfile.parent.mkdir(parents=True, exist_ok=True)
    dockerfile.write_text("FROM ghcr.io/jdx/mise:2026.1.1@sha256:a AS mise\n")
    git(lk.root, "add", "docker/ubuntu/Dockerfile")
    git(lk.root, "commit", "-q", "-m", "image")
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert lk.run("run").returncode == 0
    dockerfile.write_text("FROM ghcr.io/jdx/mise:2026.1.2@sha256:b AS mise\n")
    git(lk.root, "commit", "-q", "-a", "-m", "bump")
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    before = len(lk.calls())
    assert lk.run("run").returncode == 0
    assert any("vm:up" in c for c in lk.calls()[before:])


def test_an_unpushed_mac_checkout_head_fails_the_mac_target_but_is_never_regated(
    lk: Env,
) -> None:
    verified = git(lk.root, "rev-parse", "origin/main")
    git(
        lk.root,
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--allow-empty",
        "-qm",
        "local only",
    )
    local = git(lk.root, "rev-parse", "HEAD")
    assert local != verified
    # The Mac renders from its main checkout, whose HEAD holds a commit origin lacks: it cannot fast-forward (#1073),
    # so the mac target fails with the reason, the other targets still sync, and the checkout is left as it was.
    proc = lk.run("run", "--sha", verified)
    assert proc.returncode == 1
    receipt = lk.last()
    assert receipt["status"] == "failed"
    assert "has commits origin/main lacks" in receipt["targets"]["mac"]["error"]
    assert receipt["targets"]["pc"]["status"] == "ok"
    assert git(lk.root, "rev-parse", "HEAD") == local
    assert not (
        lk.state / "dotfiles-v2/lockstep/dirty"
    ).exists()  # no endless resync loop


def test_main_moving_during_the_run_is_recorded_as_synced_unverified(lk: Env) -> None:
    verified = git(lk.root, "rev-parse", "origin/main")
    # Prepare the commit before fan-out so advancing the refs never needs the worktree index.
    landed = git(
        lk.root, "commit-tree", "HEAD^{tree}", "-p", verified, "-m", "landed-mid-run"
    )
    (lk.fake / "advance").write_text(landed)
    lock = lk.state / "dotfiles-v2/lockstep/runner.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert _run_with_lock_fd(lk, fd, "--sha", verified).returncode == 0
    finally:
        os.close(fd)
    receipt = lk.last()
    tip = git(lk.root, "rev-parse", "origin/main")
    assert tip == landed
    assert receipt["status"] == "synced-unverified"
    assert receipt["sha"] == verified and receipt["synced_sha"] == tip
    LockstepReceipt.model_validate(receipt)
    assert (
        lk.state / "dotfiles-v2/lockstep/dirty"
    ).exists()  # the runner will CI-gate the newer tip
    assert not (lk.state / "dotfiles-v2/lockstep/last-success.json").exists()


def test_a_non_finite_step_timeout_falls_back_to_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("lockstep_sync_under_test", LOCKSTEP)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seen: list[float | None] = []

    class FakeProc:
        pid = 1

        def wait(self, timeout: float | None = None) -> int:
            seen.append(timeout)
            return 0

    monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **k: FakeProc())
    monkeypatch.setenv("DOTFILES_LOCKSTEP_STEP_TIMEOUT", "inf")
    with (tmp_path / "log").open("w") as log:
        assert mod.run_step(["true"], log, tmp_path) == 0
    assert seen and seen[0] == float(mod.STEP_TIMEOUT_S)


@pytest.mark.parametrize(
    ("shape", "cleaned"),
    [("cleans-up", True), ("ignores-term", False), ("leader-exits-first", True)],
    ids=["cleans-up", "ignores-term", "leader-exits-first"],
)
def test_a_stopped_step_gets_sigterm_before_sigkill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str, cleaned: bool
) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("lockstep_sync_under_test", LOCKSTEP)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    marker = tmp_path / "cleaned-up"
    # The loops end with pytest: a killed run must not leave them behind.
    loop = f"while kill -0 {os.getpid()} 2>/dev/null; do sleep 0.1; done"
    if shape == "cleans-up":
        script = f"trap 'touch {marker}; exit 143' TERM; {loop}"
    elif shape == "ignores-term":
        script = f"trap '' TERM; {loop}"
    else:
        # The leader exits at once; a group member (like the refresh under `mise run`) cleans up for a while longer.
        script = (
            f"bash -c \"trap 'sleep 1; touch {marker}; exit 143' TERM; {loop}\" & "
            f"trap 'exit 143' TERM; {loop}"
        )
    monkeypatch.setenv("DOTFILES_LOCKSTEP_STEP_TIMEOUT", "1")
    monkeypatch.setattr(mod, "STEP_STOP_GRACE_S", 5)
    with (tmp_path / "log").open("w") as log:
        assert mod.run_step(["bash", "-c", script], log, tmp_path) == 124
    # A step that traps TERM runs its cleanup, even in a group member that outlives the leader; one that ignores TERM
    # is still killed after the grace period.
    assert marker.exists() is cleaned


def test_a_cancelled_target_kills_its_step_before_the_parent_deadline(
    tmp_path: Path,
) -> None:
    # The runner cancels a target with SIGTERM and SIGKILLs the target's group after _stop_timeout_s. The step runs in
    # its own session, so a target killed mid-grace would orphan it: the target must kill the step itself, in time.
    import signal
    import subprocess
    import sys
    import time

    pidfile = tmp_path / "step.pid"
    target = tmp_path / "target.py"
    target.write_text(
        "import importlib.util, sys\n"
        "from pathlib import Path\n"
        f"spec = importlib.util.spec_from_file_location('ls_cancel', {str(LOCKSTEP)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        f"script = \"echo $$ > {pidfile}; trap '' TERM; while kill -0 {os.getpid()} 2>/dev/null; do sleep 0.1; done\"\n"
        f"with open({str(tmp_path / 'log')!r}, 'w') as log:\n"
        f"    mod.run_step(['bash', '-c', script], log, Path({str(tmp_path)!r}))\n"
    )
    stop_timeout = 6.0
    env = {**os.environ, "DOTFILES_LOCKSTEP_STOP_TIMEOUT": str(stop_timeout)}
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", str(target)], env=env, start_new_session=True
    )
    step = 0
    try:
        deadline = time.monotonic() + 20
        while not (pidfile.exists() and pidfile.read_text().strip()):
            assert time.monotonic() < deadline, "the step never started"
            time.sleep(0.05)
        step = int(pidfile.read_text())
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            rc = proc.wait(timeout=stop_timeout)
        except subprocess.TimeoutExpired:
            rc = None
        gone = False
        for _ in range(20):
            try:
                os.kill(step, 0)
            except ProcessLookupError:
                gone = True
                break
            time.sleep(0.05)
    finally:
        # Never leave the target or its TERM-ignoring step behind, whatever failed.
        for pgid in (proc.pid, step):
            if pgid > 0:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(pgid, signal.SIGKILL)
        proc.wait()
    assert rc == 143, "the target outlived the parent's stop deadline"
    assert gone, "the cancelled target left its step running"


def _load_lockstep():
    import importlib.util

    spec = importlib.util.spec_from_file_location("lockstep_sync_pin", LOCKSTEP)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_recover_claim_never_overwrites_a_newer_dirty_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    mod = _load_lockstep()
    state = mod.state_dir()
    state.mkdir(parents=True, exist_ok=True)
    mod.claimed_path().write_text("old\n")
    mod.recover_claim()  # nothing newer: the claimed marker is restored
    assert mod.dirty_path().read_text() == "old\n" and not mod.claimed_path().exists()
    mod.claimed_path().write_text("stale\n")
    mod.dirty_path().write_text("newer\n")
    mod.recover_claim()  # a newer trigger wrote dirty: it is left untouched
    assert mod.dirty_path().read_text() == "newer\n"
    assert not mod.claimed_path().exists()  # the stale claim is dropped


def test_leaves_receive_the_verified_sha(lk: Env) -> None:
    verified = git(lk.root, "rev-parse", "origin/main")
    assert lk.run("run", "--sha", verified).returncode == 0
    calls = lk.calls()
    for task in (
        "pc:sync",
        "container:sync --target pc",
        "container:sync --target mac",
        "vm:sync",
    ):
        assert any(task in c and f"--sha {verified}" in c for c in calls), (task, calls)
    before = len(calls)
    assert lk.run("run").returncode == 0
    for call in lk.calls()[before:]:
        if "container:sync" in call:
            assert f"--sha {verified}" in call
        elif "sync" in call:
            assert "--sha" not in call


PIN_SNIPPET = r"""
set -euo pipefail
src=$(awk '/^if \[\[ -d "\$checkout\/.git" \]\]; then$/{p=1} p{print} /^else$/{exit}' "$PC_SYNC")
checkout="$CHECKOUT"
eval "${src%else}fi"
"""


def _pin_env(tmp_path: Path) -> tuple[Path, str, str, str]:
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    shas = []
    for i in range(3):
        git(
            origin,
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            f"c{i}",
        )
        shas.append(git(origin, "rev-parse", "HEAD"))
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "-b", "main", str(origin), str(clone)], check=True
    )
    git(clone, "reset", "-q", "--hard", shas[0])
    return clone, shas[0], shas[1], shas[2]


def _pc_pin(clone: Path, sha: str) -> subprocess.CompletedProcess[str]:
    script = tmp = clone.parent / "pin.sh"
    script.write_text(PIN_SNIPPET, encoding="utf-8")
    env = {
        **os.environ,
        "PC_SYNC": str(REPO / "tasks/pc/sync"),
        "CHECKOUT": str(clone),
        "SYNC_SHA": sha,
    }
    return subprocess.run(
        ["bash", str(tmp)], env=env, capture_output=True, text=True, check=False
    )


def test_pc_sync_lands_on_the_exact_sha_even_when_origin_moved_ahead(
    tmp_path: Path,
) -> None:
    clone, _c0, c1, c2 = _pin_env(tmp_path)
    res = _pc_pin(clone, c1)
    assert res.returncode == 0, res.stderr
    assert git(clone, "rev-parse", "HEAD") == c1 != c2  # origin/main is at c2


def test_pc_sync_fails_closed_on_an_unknown_sha(tmp_path: Path) -> None:
    clone, c0, _c1, _c2 = _pin_env(tmp_path)
    res = _pc_pin(clone, "f" * 40)
    assert res.returncode == 3 and "not on origin/main" in res.stderr
    assert git(clone, "rev-parse", "HEAD") == c0


def test_pc_sync_stays_put_when_a_prior_up_already_passed_the_pin(
    tmp_path: Path,
) -> None:
    clone, _c0, c1, c2 = _pin_env(tmp_path)
    git(clone, "fetch", "-q", "origin")
    git(clone, "reset", "-q", "--hard", c2)
    res = _pc_pin(clone, c1)  # HEAD (c2) contains the pin: no rewind, no failure
    assert res.returncode == 0, res.stderr
    assert git(clone, "rev-parse", "HEAD") == c2


def test_pc_sync_refuses_a_checkout_with_unpushed_commits_past_the_pin(
    tmp_path: Path,
) -> None:
    clone, _c0, c1, c2 = _pin_env(tmp_path)
    git(clone, "fetch", "-q", "origin")
    git(clone, "reset", "-q", "--hard", c2)
    git(
        clone,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "local",
    )
    local = git(clone, "rev-parse", "HEAD")
    res = _pc_pin(
        clone, c1
    )  # HEAD holds a commit that is not on origin/main: never verified
    assert res.returncode == 3 and "not an ancestor" in res.stderr
    assert git(clone, "rev-parse", "HEAD") == local


def _slice(path: str, start: str, end: str) -> str:
    """The shipped script text from the first line starting `start` to the next line equal to `end`."""
    lines = (REPO / path).read_text(encoding="utf-8").splitlines()
    i = next(n for n, line in enumerate(lines) if line.startswith(start))
    j = next(n for n in range(i + 1, len(lines)) if lines[n] == end)
    return "\n".join(lines[i : j + 1]) + "\n"


def _bash(tmp_path: Path, body: str, **env: str) -> subprocess.CompletedProcess[str]:
    script = tmp_path / f"probe{len(list(tmp_path.glob('probe*.sh')))}.sh"
    script.write_text("set -euo pipefail\n" + body, encoding="utf-8")
    return subprocess.run(
        ["bash", str(script)],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
    )


def _vm_guest(
    tmp_path: Path, clone: Path, sha: str
) -> subprocess.CompletedProcess[str]:
    text = (REPO / "tasks/vm/sync").read_text(encoding="utf-8")
    start = text.index('target="origin/${REF}"')
    end_marker = 'checkout -q --no-overwrite-ignore -B "${REF}" "${target}"'
    end = text.index(end_marker, start) + len(end_marker)
    return _bash(
        tmp_path,
        text[start:end] + "\n",
        co=str(clone),
        REF="main",
        SYNC_SHA=sha,
        ALLOW_REWIND="false",
    )


def test_vm_sync_guest_pins_to_the_exact_sha(tmp_path: Path) -> None:
    clone, _c0, c1, c2 = _pin_env(tmp_path)
    assert _vm_guest(tmp_path, clone, c1).returncode == 0
    assert git(clone, "rev-parse", "HEAD") == c1 != c2


def test_vm_sync_guest_fails_closed_on_an_unknown_sha(tmp_path: Path) -> None:
    clone, c0, _c1, _c2 = _pin_env(tmp_path)
    res = _vm_guest(tmp_path, clone, "f" * 40)
    assert res.returncode == 3 and "not on origin/main" in res.stderr
    assert git(clone, "rev-parse", "HEAD") == c0


def test_vm_sync_guest_stays_put_on_a_pushed_head_past_the_pin(tmp_path: Path) -> None:
    clone, _c0, c1, c2 = _pin_env(tmp_path)
    git(clone, "reset", "-q", "--hard", c2)
    assert _vm_guest(tmp_path, clone, c1).returncode == 0
    assert git(clone, "rev-parse", "HEAD") == c2


def test_vm_sync_guest_refuses_unpushed_commits_past_the_pin(tmp_path: Path) -> None:
    clone, _c0, c1, c2 = _pin_env(tmp_path)
    git(clone, "reset", "-q", "--hard", c2)
    git(
        clone,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "local",
    )
    local = git(clone, "rev-parse", "HEAD")
    res = _vm_guest(tmp_path, clone, c1)
    assert res.returncode == 3 and "not contained" in res.stderr
    assert git(clone, "rev-parse", "HEAD") == local


def test_pc_sync_fresh_clone_is_pinned_or_fails_closed(tmp_path: Path) -> None:
    clone, _c0, c1, _c2 = _pin_env(tmp_path)
    origin = tmp_path / "origin"
    body = (
        _slice("tasks/pc/sync", "else", "fi")
        .replace("else\n", "", 1)
        .rsplit("fi\n", 1)[0]
    )
    fresh = tmp_path / "fresh"
    env = {"HOME": str(tmp_path / "home"), "repo": str(origin), "checkout": str(fresh)}
    res = _bash(tmp_path, body, SYNC_SHA=c1, **env)
    assert res.returncode == 0, res.stderr
    assert git(fresh, "rev-parse", "HEAD") == c1
    other = tmp_path / "fresh2"
    env["checkout"] = str(other)
    res = _bash(tmp_path, body, SYNC_SHA="f" * 40, **env)
    assert res.returncode == 3 and "not on origin/main" in res.stderr
    del clone


def test_a_malformed_sha_is_rejected_before_any_remote_call(tmp_path: Path) -> None:
    for task, extra in (
        ("tasks/pc/sync", {}),
        ("tasks/container/sync", {"usage_target": "pc"}),
    ):
        res = subprocess.run(
            ["bash", str(REPO / task)],
            env={**os.environ, "usage_sha": "XYZ", "PATH": "/usr/bin:/bin", **extra},
            cwd=REPO,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 64 and "invalid --sha" in res.stderr, (
            task,
            res.stderr,
        )


def test_mac_sync_fails_when_home_mise_config_is_not_the_main_checkout(
    lk: Env, tmp_path: Path
) -> None:
    """A strict leaf never reads a skipped dotfile check as in sync."""
    other = tmp_path / "other-config"
    other.mkdir()
    link = lk.home / ".config/mise"
    link.unlink()
    link.symlink_to(other)
    assert lk.run("run", "--targets", "mac").returncode == 1
    assert not any(" dot apply" in c for c in lk.calls())


def test_mac_sync_from_a_worktree_verifies_the_main_checkout(
    lk: Env, tmp_path: Path
) -> None:
    wt = tmp_path / "wt"
    git(lk.root, "worktree", "add", "-q", "-b", "wt/x", str(wt))
    (wt / "unix/home/.config/mise/lib/claude_mirrors.py").write_text(
        "raise SystemExit(7)\n"
    )
    _declare_missing_dotfile(lk)
    env = {**lk.env}
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(LOCKSTEP),
            "run",
            "--targets",
            "mac",
            "--root",
            str(wt),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert any(" dot apply" in c for c in lk.calls())


def test_mac_sync_fails_on_a_declared_dotfile_whose_source_is_missing(lk: Env) -> None:
    status = {
        "files": [{"target": "~/.zshenv", "state": "source_missing"}],
        "edits": [],
    }
    (lk.fake / "dot-status.json").write_text(json.dumps(status), encoding="utf-8")
    (lk.fake / "dot-apply-noop").touch()
    assert lk.run("run", "--targets", "mac").returncode == 1


# status reads time.time() in the task process, so the age tests call it in-process with a fixed
# clock: a subprocess run against the real clock drifts across a minute boundary.
FIXED_NOW = 1_800_000_000


def _status_lines(
    lk: Env,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    age_s: int,
    exec_sessions: int,
    ssh_logins: int = 0,
) -> list[str]:
    pending = lk.state / f"dotfiles-v2/lockstep/pending-recreate-{key}.json"
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text(
        json.dumps(
            {
                "key": key,
                "since_unix": FIXED_NOW - age_s,
                "exec_sessions": exec_sessions,
                "ssh_logins": ssh_logins,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(lk.state))
    mod = _load_lockstep()
    # Only this module sees the fixed clock; the shared time module is left alone.
    monkeypatch.setattr(
        mod,
        "time",
        types.SimpleNamespace(time=lambda: float(FIXED_NOW), time_ns=time.time_ns),
    )
    return [x for x in mod.warn_lines(lk.root) if f"{key} pending" in x]


def test_status_reports_a_deferred_recreate_with_its_age(
    lk: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    (line,) = _status_lines(lk, monkeypatch, "pc", 7500, 2, 1)
    assert "recreate deferred: pc pending 2h05m (3 live sessions" in line


def test_status_lists_a_deferred_project_recreate_with_a_manual_hint(
    lk: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Lock-step does not retry project guests (accepted), so status must say who does.
    (line,) = _status_lines(lk, monkeypatch, "proj-cpp-core", 300, 1)
    assert "recreate deferred: proj-cpp-core pending 5m" in line
    assert "lock-step does not retry project guests" in line
    assert "container:up --project <owner>/<repo>" in line
    assert "lock-step run retries it" not in line


@pytest.mark.parametrize(
    ("answer", "expect"),
    [
        (
            "true 5925 restarting",
            "held ctr-mac is CRASH-LOOPING (status restarting, RestartCount 5925)",
        ),
        (None, "held ctr-mac: could not read"),
        ("false 0 running", None),
    ],
)
def test_status_flags_a_held_guest_that_is_crash_looping(
    monkeypatch: pytest.MonkeyPatch, answer: str | None, expect: str | None
) -> None:
    # #1051: a hold skipped ctr-mac while its guest crash-looped for three days; status must say so.
    mod = _load_lockstep()
    probed: list[list[str]] = []
    monkeypatch.setattr(mod, "probe", lambda argv: probed.append(argv) or answer)
    lines = mod.held_crash_loop_lines({"ctr-mac": "hold file", "pc": "hold file"})
    assert len(probed) == 1 and probed[0][-1] == "dotfiles-v2"
    assert "--context" in probed[0] and "desktop-linux" in probed[0]
    if expect is None:
        assert lines == []
    else:
        (line,) = lines
        assert expect in line
        if "CRASH-LOOPING" in line:
            # The logs command names the same Docker target as the probe, not the local default context.
            assert "docker --context desktop-linux logs dotfiles-v2" in line
    assert mod.held_crash_loop_lines({}) == [] and len(probed) == 1


def test_status_tolerates_a_malformed_pending_recreate(lk: Env) -> None:
    pending = lk.state / "dotfiles-v2/lockstep/pending-recreate-mac.json"
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text(
        '{"since_unix": "soon", "exec_sessions": null}', encoding="utf-8"
    )
    result = lk.run("doctor")
    assert result.returncode == 1
    assert "recreate deferred: mac pending" in result.stdout + lk.run("status").stdout


def _proj_calls(lk: Env) -> list[str]:
    return [c for c in lk.calls() if "container:sync --project" in c]


def test_running_proj_guests_are_synced_in_place_concurrently(lk: Env) -> None:
    # pc, ctr-pc, ctr-mac, vm and both guests wait for each other: only a concurrent dispatcher passes.
    lk.fifo("handshake")
    proc = lk.run(
        "run", FAKE_HANDSHAKE="6", FAKE_PROJ="proj-alpha,proj-beta-2,not-proj"
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    receipt = lk.last()
    LockstepReceipt.model_validate(receipt)
    assert receipt["status"] == "ok"
    assert set(receipt["targets"]) == {
        "mac", "pc", "ctr-pc", "ctr-mac", "vm", "proj-alpha", "proj-beta-2"
    }  # fmt: skip
    syncs = _proj_calls(lk)
    assert len(syncs) == 2
    assert any(
        "--project ray-manaloto/alpha --target pc --ref main" in c for c in syncs
    )
    assert not any("container:up --project" in c for c in lk.calls())  # never recreated
    exec_calls = (lk.fake / "docker_exec").read_text(encoding="utf-8")
    assert "exec -w /workspace proj-alpha mise doctor project" in exec_calls
    assert lk.last("last-success")["run_id"] == receipt["run_id"]


def test_one_failing_proj_guest_does_not_block_the_others(lk: Env) -> None:
    (lk.fake / "rc-proj-alpha").write_text("9")
    proc = lk.run("run", FAKE_PROJ="proj-alpha,proj-beta")
    assert proc.returncode == 1, proc.stdout
    receipt = lk.last()
    LockstepReceipt.model_validate(receipt)
    assert receipt["status"] == "failed"
    assert receipt["targets"]["proj-alpha"]["status"] == "failed"
    assert receipt["targets"]["proj-alpha"]["rc"] == 9
    assert receipt["targets"]["proj-beta"]["status"] == "ok"
    assert receipt["targets"]["vm"]["status"] == "ok"
    assert (
        "=== sync:all [proj-alpha] failed" in proc.stdout
    )  # per-target buffered output
    assert not (lk.state / "dotfiles-v2/lockstep/last-success.json").exists()


def test_explicit_fixed_targets_cannot_clear_a_failed_project(lk: Env) -> None:
    (lk.fake / "rc-proj-alpha").write_text("9")
    assert lk.run("run", FAKE_PROJ="proj-alpha").returncode == 1
    assert lk.last()["targets"]["proj-alpha"]["status"] == "failed"
    assert lk.run("run", "--targets", "mac,pc,ctr-pc,ctr-mac,vm").returncode == 0
    assert lk.last()["status"] == "ok" and lk.last()["explicit_targets"]
    assert not (lk.state / "dotfiles-v2/lockstep/last-success.json").exists()


def test_proj_discovery_failure_fails_closed_but_the_rest_still_sync(lk: Env) -> None:
    # `docker ps` over ssh failing is not "no guests": the receipt says so and the run is failed.
    bindir = Path(lk.env["PATH"].split(os.pathsep)[0])
    docker = bindir / "docker"
    docker.write_text('#!/bin/sh\ncase "$*" in *" ps "*) exit 1 ;; esac\n')
    proc = lk.run("run")
    assert proc.returncode == 1, proc.stdout
    receipt = lk.last()
    assert receipt["status"] == "failed"
    assert "proj-*" in receipt["error"]
    assert receipt["targets"]["vm"]["status"] == "ok"


def test_pc_hold_holds_proj_guests_and_skips_discovery(lk: Env) -> None:
    (lk.state / "dotfiles-v2/lockstep").mkdir(parents=True)
    proc = lk.run("run", DOTFILES_LOCKSTEP_HOLD="1", FAKE_PROJ="proj-alpha")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not _proj_calls(lk)
    explicit = lk.run("run", "--targets", "proj-alpha,mac", DOTFILES_LOCKSTEP_HOLD="1")
    assert explicit.returncode == 0
    receipt = lk.last()
    assert receipt["targets"]["proj-alpha"]["status"] == "held"
    assert receipt["held"] == ["proj-alpha"]


def test_unknown_target_names_are_rejected(lk: Env) -> None:
    assert lk.run("run", "--targets", "proj-").returncode == 2
    assert lk.run("run", "--targets", "projx").returncode == 2


def test_status_names_the_held_targets_and_last_success_advances(lk: Env) -> None:
    (lk.state / "dotfiles-v2/lockstep").mkdir(parents=True)
    (lk.state / "dotfiles-v2/lockstep/hold").write_text(
        json.dumps({"targets": ["ctr-mac"], "reason": "mac docker down"})
    )
    assert lk.run("run").returncode == 0
    receipt = lk.last()
    assert receipt["status"] == "ok" and receipt["held"] == ["ctr-mac"]
    status = lk.run("status").stdout
    assert "held: ctr-mac" in status
    assert lk.last("last-success")["run_id"] == receipt["run_id"]


def test_a_drift_only_failure_is_retried_once_at_the_re_resolved_tip(lk: Env) -> None:
    git(lk.root, "commit", "-q", "--allow-empty", "-m", "landed mid-sync")
    new = git(lk.root, "rev-parse", "HEAD")
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD~1")
    (lk.fake / "advance").write_text(new)  # the first pc sync moves origin/main
    (lk.fake / "drift-pc-host").write_text("")
    proc = lk.run("run", "--targets", "pc")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    receipt = lk.last()
    assert receipt["targets"]["pc"]["status"] == "ok"
    assert receipt["targets"]["pc"]["retried"].startswith("drift:")
    syncs = [c for c in lk.calls() if c.endswith("pc:sync") or " pc:sync" in c]
    assert len(syncs) == 2  # exactly one retry
    assert list((lk.state / "dotfiles-v2/lockstep/runs").glob("*/pc.first.log"))


def test_a_drift_retry_that_fails_rollout_keeps_the_first_rollout(lk: Env) -> None:
    """Drift is health-only: a retry that fails rollout never turns a rollout-green target red."""
    git(lk.root, "commit", "-q", "--allow-empty", "-m", "landed mid-sync")
    new = git(lk.root, "rev-parse", "HEAD")
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD~1")
    (lk.fake / "advance").write_text(new)
    (lk.fake / "drift-pc-host").write_text("")
    (lk.fake / "rc-after-pc").write_text("3")  # only the retry's pc:sync fails
    proc = lk.run("run", "--targets", "pc")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    pc = lk.last()["targets"]["pc"]
    assert pc["status"] == "ok" and pc["rollout"]["status"] == "ok"
    assert (
        "the retry failed rollout" in pc["retried"]
        and "kept the first attempt" in pc["retried"]
    )
    assert pc["log"].endswith("pc.first.log")
    assert sum(" pc:sync" in c for c in lk.calls()) == 2


def test_a_real_failure_is_never_retried(lk: Env) -> None:
    (lk.fake / "rc-pc").write_text("3")
    assert lk.run("run", "--targets", "pc").returncode == 1
    assert sum(" pc:sync" in c for c in lk.calls()) == 1


def test_a_real_failure_next_to_a_drift_failure_retries_only_the_drift_one(
    lk: Env,
) -> None:
    git(lk.root, "commit", "-q", "--allow-empty", "-m", "landed mid-sync")
    new = git(lk.root, "rev-parse", "HEAD")
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD~1")
    (lk.fake / "advance").write_text(new)
    (lk.fake / "drift-pc-host").write_text("")
    (lk.fake / "rc-vm").write_text("3")
    assert lk.run("run", "--targets", "pc,vm").returncode == 1
    receipt = lk.last()
    assert (
        receipt["targets"]["pc"]["status"] == "ok"
        and "retried" in receipt["targets"]["pc"]
    )
    assert receipt["targets"]["vm"]["status"] == "failed"
    assert "retried" not in receipt["targets"]["vm"]
    assert sum(" vm:sync" in c for c in lk.calls()) == 1


# --- #649: ctr-mac dockerignore exclusion and deferred-swap build recording (no RUNTIME_SYNCED) ---

NARROWED_RECIPE = (
    "COPY unix/home/.config/mise/config.container.toml /tmp/phase1/\n"
    "COPY --chown=1000:1000 unix/home/.config/mise/tasks/bootstrap/ /tmp/phase1b/tasks/bootstrap/\n"
)
NARROWED_DOCKERIGNORE = (
    "*\n!docker/ubuntu/Dockerfile\n!unix/home/.config/mise/**\n"
    "**/__pycache__\n**/__pycache__/**\n**/*.pyc\n**/.DS_Store\n"
)


def _seed_narrowed(lk: Env) -> None:
    mise_dir = lk.root / "unix/home/.config/mise"
    (mise_dir / "tasks/bootstrap").mkdir(parents=True, exist_ok=True)
    (mise_dir / "tasks/bootstrap/skills").write_text("#!/bin/sh\n", encoding="utf-8")
    (mise_dir / "tasks/demo").write_text("#!/bin/sh\n", encoding="utf-8")
    (mise_dir / "config.container.toml").write_text("[tools]\n", encoding="utf-8")
    recipe = lk.root / "docker/ubuntu/Dockerfile"
    recipe.write_text(
        recipe.read_text(encoding="utf-8") + NARROWED_RECIPE, encoding="utf-8"
    )
    (lk.root / ".dockerignore").write_text(NARROWED_DOCKERIGNORE, encoding="utf-8")
    (lk.root / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    git(lk.root, "add", "-A")
    git(lk.root, "commit", "-qm", "narrowed inputs")
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    lk.record_build()


def _commit_file_change(lk: Env, rel: str) -> None:
    path = lk.root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as out:
        out.write("# change\n")
    git(lk.root, "add", rel)
    git(lk.root, "commit", "-qm", f"change {rel}")
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")


@pytest.mark.parametrize(
    ("change", "mac_rebuild"),
    [
        ("unix/home/.config/mise/tasks/demo", False),
        ("unix/home/.config/mise/config.container.toml", True),
        ("unix/home/.config/mise/tasks/bootstrap/skills", True),
        ("docker/ubuntu/Dockerfile", True),
        (".dockerignore", True),
        ("tasks/container/up", True),
    ],
)
def test_ctr_mac_dockerignored_files_do_not_block_skip_and_ctr_pc_is_unchanged(
    lk: Env, change: str, mac_rebuild: bool
) -> None:
    _seed_narrowed(lk)
    assert lk.run("run", "--targets", "ctr-mac,ctr-pc").returncode == 0
    assert all(r["up_ran"] for r in lk.last()["targets"].values())
    # Dockerignored build junk inside a copied directory must not block the ctr-mac skip,
    # whereas ctr-pc keeps the unmodified ignored-file check.
    pyc = (
        lk.root / "unix/home/.config/mise/tasks/bootstrap/__pycache__/x.cpython-315.pyc"
    )
    pyc.parent.mkdir(parents=True)
    pyc.write_bytes(b"\0")
    _commit_file_change(lk, change)
    assert lk.run("run", "--targets", "ctr-mac,ctr-pc").returncode == 0
    targets = lk.last()["targets"]
    mac = targets["ctr-mac"]
    assert mac["up_ran"] is mac_rebuild, change
    labels = [s["name"] for s in mac["steps"]]
    assert "container:sync" in labels
    assert any("build skipped" in label for label in labels) is (not mac_rebuild)
    if not mac_rebuild:
        log = Path(mac["log"]).read_text(encoding="utf-8")
        assert "build skipped: build inputs unchanged" in log
    # ctr-pc keeps the un-filtered --ignored check: __pycache__ forces a rebuild regardless of change.
    assert targets["ctr-pc"]["up_ran"] is True


def test_ctr_mac_unlisted_gitignored_file_still_forces_a_build(lk: Env) -> None:
    _seed_narrowed(lk)
    assert lk.run("run", "--targets", "ctr-mac").returncode == 0
    assert lk.run("run", "--targets", "ctr-mac").returncode == 0
    assert not lk.last()["targets"]["ctr-mac"]["up_ran"]
    # Ignored by git but not dockerignored, inside a build input: it enters the context, so no skip.
    (lk.root / "unix/home/.config/mise/tasks/bootstrap/x.orig").write_text(
        "x", encoding="utf-8"
    )
    (lk.root / ".git/info/exclude").write_text("*.orig\n", encoding="utf-8")
    assert lk.run("run", "--targets", "ctr-mac").returncode == 0
    assert lk.last()["targets"]["ctr-mac"]["up_ran"]


def test_ctr_mac_deferred_swap_records_build_and_reuses_without_rebuilding(
    lk: Env,
) -> None:
    _seed_narrowed(lk)
    new_image = "sha256:" + "2" * 64
    meta_path = lk.state / "dotfiles-v2/inventory/buildx-mac.metadata.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["containerimage.digest"] = new_image
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    (lk.fake / "model-mac-up").touch()
    (lk.fake / "defer-mac").touch()
    old_guest = {"FAKE_IMAGE": new_image, "FAKE_CONTAINER_IMAGE": "sha256:" + "1" * 64}
    # Seed build: built, but live sessions defer the swap (#519); the old guest keeps running.
    assert lk.run("run", "--targets", "ctr-mac", **old_guest).returncode == 0
    seed = lk.last()["targets"]["ctr-mac"]
    assert seed["up_ran"]
    assert "remove superseded image" not in [s["name"] for s in seed["steps"]]
    record = lk.last("build-ctr-mac")
    assert record["deferred"] is True and record["image_id"] == new_image
    assert (lk.fake / "mac-builds").read_text(encoding="utf-8").split() == ["build"]
    # Next merge touches only a non-input task: deferred swap retries with recorded image, no build.
    _commit_file_change(lk, "unix/home/.config/mise/tasks/demo")
    assert lk.run("run", "--targets", "ctr-mac", **old_guest).returncode == 0
    assert (lk.fake / "mac-builds").read_text(encoding="utf-8").split() == [
        "build",
        "reuse",
    ]
    labels = [s["name"] for s in lk.last()["targets"]["ctr-mac"]["steps"]]
    assert "container:sync" in labels
    # Sessions ended and the guest was swapped: the next non-input merge skips the build entirely.
    (lk.fake / "defer-mac").unlink()
    (lk.state / "dotfiles-v2/lockstep/pending-recreate-mac.json").unlink()
    _commit_file_change(lk, "unix/home/.config/mise/tasks/demo")
    assert lk.run("run", "--targets", "ctr-mac", FAKE_IMAGE=new_image).returncode == 0
    mac = lk.last()["targets"]["ctr-mac"]
    assert not mac["up_ran"]
    assert [s["name"] for s in mac["steps"]][1:] == [
        "container:sync",
        "rollout-verify",
        "env:doctor",
    ]
    assert (lk.fake / "mac-builds").read_text(encoding="utf-8").split() == [
        "build",
        "reuse",
    ]


def test_ctr_mac_dockerignore_handles_leading_slash_and_ignores_all_wildcards(
    lk: Env,
) -> None:
    _seed_narrowed(lk)
    (lk.root / ".dockerignore").write_text(
        "*\n!docker/ubuntu/Dockerfile\n!unix/home/.config/mise/**\n"
        "/unix/home/.config/mise/tasks/bootstrap/*.pyc\n**/__pycache__/**\n**/*\n",
        encoding="utf-8",
    )
    (lk.root / ".gitignore").write_text(
        "__pycache__/\n*.pyc\n*.orig\n", encoding="utf-8"
    )
    git(lk.root, "add", ".dockerignore", ".gitignore")
    git(lk.root, "commit", "-qm", "leading slash and wildcard dockerignore")
    git(lk.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    lk.record_build()

    assert lk.run("run", "--targets", "ctr-mac").returncode == 0
    # Leading `/` must normalize cleanly (no git exit 128), and `**/*` must NOT skip real files.
    (lk.root / "unix/home/.config/mise/tasks/bootstrap/x.orig").write_text(
        "x", encoding="utf-8"
    )
    assert lk.run("run", "--targets", "ctr-mac").returncode == 0
    assert lk.last()["targets"]["ctr-mac"]["up_ran"] is True

    # Removing x.orig and adding the `/unix/.../*.pyc` file allows the skip cleanly.
    (lk.root / "unix/home/.config/mise/tasks/bootstrap/x.orig").unlink()
    (lk.root / "unix/home/.config/mise/tasks/bootstrap/x.pyc").write_bytes(b"\0")
    _commit_file_change(lk, "unix/home/.config/mise/tasks/demo")
    assert lk.run("run", "--targets", "ctr-mac").returncode == 0
    assert lk.last()["targets"]["ctr-mac"]["up_ran"] is False


@contextmanager
def _held_lock(lock: Path) -> Generator[None]:
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _run_with_lock_fd(
    lk: Env, lock_fd: int, *extra: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(LOCKSTEP),
            "run",
            *extra,
            "--root",
            str(lk.root),
            "--lock-fd",
            str(lock_fd),
        ],
        env=lk.env,
        capture_output=True,
        text=True,
        pass_fds=(lock_fd,),
        check=False,
    )


def _popen_run(lk: Env, *extra: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            str(LOCKSTEP),
            "run",
            *extra,
            "--root",
            str(lk.root),
        ],
        env=lk.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


@pytest.mark.parametrize("command", [("hold", "--off"), ("trigger",)])
def test_worktree_cannot_replace_a_pending_main_sync(
    lk: Env, tmp_path: Path, command: tuple[str, ...]
) -> None:
    linked = tmp_path / "linked"
    git(lk.root, "worktree", "add", "-q", "--detach", str(linked))
    assert lk.run("hold", "--on", "--targets", "vm").returncode == 0
    state = lk.state / "dotfiles-v2/lockstep"
    with _held_lock(state / "runner.lock"):
        assert (
            lk.run("trigger", "--sha", git(lk.root, "rev-parse", "HEAD")).returncode
            == 0
        )
        pending = (state / "dirty").read_bytes()
        hold = (state / "hold").read_bytes()
        lk.root = linked
        refused = lk.run(*command)
    assert refused.returncode == 2 and "main checkout" in refused.stderr
    assert (state / "hold").read_bytes() == hold
    assert (state / "dirty").read_bytes() == pending


def test_foreground_run_refuses_when_runner_lock_held(lk: Env) -> None:
    assert lk.run("run").returncode == 0
    prior_run_id = lk.last()["run_id"]
    calls_before = len(lk.calls())
    state = lk.state / "dotfiles-v2/lockstep"
    (state / "runner.json").write_text(
        json.dumps(
            {
                "pid": 4242,
                "sha": "deadbeef1234567890",
                "started": "20261207T190000.000000000-0600",
                "trigger": "land",
            }
        ),
        encoding="utf-8",
    )
    with _held_lock(state / "runner.lock"):
        refused = lk.run("run")
    assert refused.returncode == 75
    for token in (
        "4242",
        "deadbeef1234",
        "20261207T190000",
        "land",
        "--status",
        "--trigger",
        "--wait",
    ):
        assert token in refused.stderr, refused.stderr
    assert len(lk.calls()) == calls_before
    assert lk.last()["run_id"] == prior_run_id
    assert lk.run("run").returncode == 0


def test_forged_lock_fd_refused(lk: Env) -> None:
    state = lk.state / "dotfiles-v2/lockstep"
    state.mkdir(parents=True, exist_ok=True)
    decoy_fd = os.open(lk.tmp / "decoy.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(decoy_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        wrong_file = _run_with_lock_fd(lk, decoy_fd)
    finally:
        os.close(decoy_fd)
    assert wrong_file.returncode == 2 and "invalid --lock-fd" in wrong_file.stderr
    lock = state / "runner.lock"
    unlocked_fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        unlocked = _run_with_lock_fd(lk, unlocked_fd)
    finally:
        os.close(unlocked_fd)
    assert unlocked.returncode == 2 and "invalid --lock-fd" in unlocked.stderr
    holder_fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    second_fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        wrong_desc = _run_with_lock_fd(lk, second_fd)
    finally:
        os.close(second_fd)
        os.close(holder_fd)
    assert wrong_desc.returncode == 75
    assert not lk.calls()


def test_runner_spawned_run_succeeds_while_foreign_run_refuses(lk: Env) -> None:
    lk.fifo("block")
    try:
        assert "started in the background" in lk.run("trigger", "--sha", "abc").stdout
        _wait_for(lk.fake / "started-pc")
        foreign = subprocess.run(
            [sys.executable, "-I", "-B", str(LOCKSTEP), "run", "--root", str(lk.root)],
            env=lk.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        assert foreign.returncode == 75 and "--status" in foreign.stderr
    finally:
        lk.unblock()
    lk.idle()
    assert lk.last()["status"] == "ok" and lk.last()["trigger"] == "land"


def test_trigger_during_foreground_run_produces_followup_sync(lk: Env) -> None:
    lk.fifo("block")
    fg = _popen_run(lk)
    try:
        _wait_for(lk.fake / "started-pc")
        trig = lk.run("trigger", "--sha", "newland")
        assert trig.returncode == 0 and "a lock-step sync is running" in trig.stdout
        assert (lk.state / "dotfiles-v2/lockstep/dirty").exists()
        lk.unblock()
        out, err = fg.communicate(timeout=30)
        assert fg.returncode == 0, out + err
    finally:
        if fg.poll() is None:
            lk.unblock()
            fg.kill()
            fg.wait(timeout=10)
    lk.idle()
    receipts = sorted((lk.state / "dotfiles-v2/lockstep/receipts").glob("*.json"))
    assert [json.loads(p.read_text(encoding="utf-8"))["trigger"] for p in receipts] == [
        "manual",
        "land",
    ]


def test_foreground_run_wait_blocks_until_lock_released(lk: Env) -> None:
    lock = lk.state / "dotfiles-v2/lockstep/runner.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd: int | None = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    waiter: subprocess.Popen[str] | None = None
    seen_err = ""

    def release_lock() -> None:
        nonlocal fd
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            fd = None

    try:
        assert fd is not None
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        waiter = _popen_run(lk, "--wait")
        assert waiter.stderr is not None
        deadline = time.monotonic() + 15.0
        while "waiting for active lock-step sync" not in seen_err:
            remaining = deadline - time.monotonic()
            assert remaining > 0, f"timed out waiting for diagnostic; got {seen_err!r}"
            if select.select([waiter.stderr], [], [], min(0.5, remaining))[0]:
                line = waiter.stderr.readline()
                if not line:
                    break
                seen_err += line
        assert "waiting for active lock-step sync" in seen_err and waiter.poll() is None
        release_lock()
        out, rest_err = waiter.communicate(timeout=30)
        assert waiter.returncode == 0, out + seen_err + rest_err
        assert lk.last()["status"] == "ok"
    finally:
        release_lock()
        if waiter is not None and waiter.poll() is None:
            waiter.terminate()
            try:
                waiter.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                waiter.kill()
                waiter.communicate(timeout=5)


def test_status_prints_running_line_only_while_lock_held(lk: Env) -> None:
    assert lk.run("run").returncode == 0
    assert "RUNNING:" not in lk.run("status").stdout
    state = lk.state / "dotfiles-v2/lockstep"
    (state / "runner.json").write_text(
        json.dumps(
            {
                "pid": 99999,
                "sha": "cafe1234567890",
                "started": "20261207T191122.000000000-0600",
                "trigger": "manual",
            }
        ),
        encoding="utf-8",
    )
    with _held_lock(state / "runner.lock"):
        live = lk.run("status").stdout
    assert "RUNNING:" in live
    for token in ("99999", "cafe12345678", "20261207T191122", "manual"):
        assert token in live
    (state / "runner.json").unlink()
    assert "RUNNING:" not in lk.run("status").stdout


def test_sigterm_to_runner_cleans_runner_json_and_stops_child(lk: Env) -> None:
    import signal

    lk.fifo("block")
    try:
        assert "started in the background" in lk.run("trigger", "--sha", "abc").stdout
        _wait_for(lk.fake / "started-pc")
        meta = lk.state / "dotfiles-v2/lockstep/runner.json"
        _wait_for(meta)
        child_pid = int(json.loads(meta.read_text(encoding="utf-8"))["pid"])
        runner_pid = int(
            subprocess.check_output(
                ["ps", "-o", "ppid=", "-p", str(child_pid)], text=True
            ).strip()
        )
        os.kill(runner_pid, signal.SIGTERM)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                with _held_lock(lk.state / "dotfiles-v2/lockstep/runner.lock"):
                    break
            except BlockingIOError:
                time.sleep(0.05)
        else:
            raise AssertionError("runner.lock stayed held after SIGTERM to cmd_runner")
        assert not meta.exists()
    finally:
        lk.unblock()


def test_stop_leaf_groups_waits_escalates_and_reaps_stubborn_group(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = _load_lockstep()
    monkeypatch.setenv("DOTFILES_LOCKSTEP_STOP_TIMEOUT", "0.3")
    ready = tmp_path / "leaf.ready"
    leaf = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import pathlib, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "pathlib.Path(sys.argv[1]).touch(); time.sleep(60)",
            str(ready),
        ],
        start_new_session=True,
    )
    try:
        _wait_for(ready)
        mod._stop_leaf_groups([leaf])
        assert leaf.poll() is not None
        with pytest.raises(ProcessLookupError):
            os.killpg(leaf.pid, 0)
    finally:
        if leaf.poll() is None:
            leaf.kill()
            leaf.wait(timeout=5)


def test_release_run_lock_retries_past_transient_shared_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    mod = _load_lockstep()
    lock = mod.state_dir() / "runner.lock"
    owned_fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(owned_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    dirty_calls = 0
    probe_timer: threading.Timer | None = None
    probe_fd: int | None = None

    def release_probe() -> None:
        nonlocal probe_fd
        if probe_fd is not None:
            fcntl.flock(probe_fd, fcntl.LOCK_UN)
            os.close(probe_fd)
            probe_fd = None

    def fake_read_dirty() -> str | None:
        nonlocal dirty_calls, probe_timer, probe_fd
        dirty_calls += 1
        if dirty_calls == 1:
            return None
        if dirty_calls == 2:
            probe_fd = os.open(lock, os.O_RDWR)
            fcntl.flock(probe_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            probe_timer = threading.Timer(0.08, release_probe)
            probe_timer.start()
        return "dirty\n"

    spawned: list[tuple[Path, str]] = []
    monkeypatch.setattr(mod, "read_dirty", fake_read_dirty)
    monkeypatch.setattr(
        mod,
        "_spawn_runner_with_fd",
        lambda root, ref, _fd, **_kw: spawned.append((root, ref)) or True,
    )
    try:
        mod._release_run_lock(owned_fd, tmp_path / "root", "main")
    finally:
        if probe_timer is not None:
            probe_timer.join(timeout=5)
        release_probe()
    assert spawned == [(tmp_path / "root", "main")] and dirty_calls >= 3


def test_stop_leaf_groups_stops_surviving_descendants_after_leader_exits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import signal

    mod = _load_lockstep()
    monkeypatch.setenv("DOTFILES_LOCKSTEP_STOP_TIMEOUT", "0.3")
    r_fd, w_fd = os.pipe()
    pid_file = tmp_path / "desc.pid"
    try:
        try:
            leader = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import os, pathlib, subprocess, sys\n"
                    "c = subprocess.Popen([sys.executable, '-c', 'import os, signal, sys, time; "
                    'signal.signal(signal.SIGTERM, signal.SIG_IGN); os.write(int(sys.argv[1]), b"R"); time.sleep(60)\', '
                    "sys.argv[1]], pass_fds=(int(sys.argv[1]),))\n"
                    "pathlib.Path(sys.argv[2]).write_text(str(c.pid))\n",
                    str(w_fd),
                    str(pid_file),
                ],
                pass_fds=(w_fd,),
                start_new_session=True,
            )
        finally:
            os.close(w_fd)
        assert leader.wait(timeout=5) == 0 and leader.poll() == 0
        assert select.select([r_fd], [], [], 5.0)[0] and os.read(r_fd, 1) == b"R"
        os.killpg(leader.pid, 0)
        mod._stop_leaf_groups([leader])
        assert select.select([r_fd], [], [], 1.0)[0] and os.read(r_fd, 1) == b""
    finally:
        os.close(r_fd)
        if pid_file.exists():
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(pid_file.read_text(encoding="utf-8")), signal.SIGKILL)


def test_sigterm_during_collect_stops_active_leaf_before_releasing_lock(
    lk: Env,
) -> None:
    import signal

    lk.fifo("block")
    fg = _popen_run(lk, "--targets", "pc")
    leaf_pid: int | None = None
    try:
        started = lk.fake / "started-pc"
        _wait_for(started)
        leaf_pid = int(started.read_text(encoding="utf-8").strip())
        time.sleep(0.15)
        os.kill(leaf_pid, 0)
        fg.send_signal(signal.SIGTERM)
        fg.communicate(timeout=15)
        assert fg.returncode == 143
        with _held_lock(lk.state / "dotfiles-v2/lockstep/runner.lock"):
            pass
        with pytest.raises(ProcessLookupError):
            os.kill(leaf_pid, 0)
    finally:
        lk.unblock()
        if fg.poll() is None:
            fg.kill()
            fg.communicate(timeout=5)
        if leaf_pid is not None:
            with contextlib.suppress(OSError):
                os.kill(leaf_pid, signal.SIGKILL)


def test_stop_leaf_groups_defers_rather_than_drops_sigterm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import signal

    mod = _load_lockstep()
    monkeypatch.setenv("DOTFILES_LOCKSTEP_STOP_TIMEOUT", "0.3")
    ready = tmp_path / "leaf.ready"
    leaf = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import pathlib, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "pathlib.Path(sys.argv[1]).touch(); time.sleep(60)",
            str(ready),
        ],
        start_new_session=True,
    )
    events: list[tuple[int, int | None]] = []
    main_tid = threading.get_ident()
    prev = signal.getsignal(signal.SIGTERM)
    timer: threading.Timer | None = None
    try:
        _wait_for(ready)
        signal.signal(
            signal.SIGTERM, lambda signum, _frame: events.append((signum, leaf.poll()))
        )
        timer = threading.Timer(
            0.08, lambda: signal.pthread_kill(main_tid, signal.SIGTERM)
        )
        timer.start()
        mod._stop_leaf_groups([leaf])
        deadline = time.monotonic() + 1.0
        while not events and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(events) == 1
        assert events[0][0] == signal.SIGTERM
        assert events[0][1] is not None
    finally:
        if timer is not None:
            timer.join(timeout=5)
        signal.signal(signal.SIGTERM, prev)
        if leaf.poll() is None:
            leaf.kill()
            leaf.wait(timeout=5)


def test_run_once_shutdown_timeout_tracks_stop_timeout_and_blocks_sigterm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import signal

    mod = _load_lockstep()
    monkeypatch.setenv("DOTFILES_LOCKSTEP_REQUIRE_CI", "0")
    monkeypatch.setenv("DOTFILES_LOCKSTEP_STOP_TIMEOUT", "25")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    waits: list[float | None] = []
    masks: list[set[int]] = []
    terminated = False
    killed = False

    class FakeProc:
        def poll(self) -> int | None:
            return None if not terminated else 143

        def terminate(self) -> None:
            nonlocal terminated
            terminated = True

        def kill(self) -> None:
            nonlocal killed
            killed = True

        def wait(self, timeout: float | None = None) -> int:
            waits.append(timeout)
            if timeout is None:
                raise SystemExit(143)
            masks.append(signal.pthread_sigmask(signal.SIG_BLOCK, set()))
            return 143

    monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **kw: FakeProc())
    with pytest.raises(SystemExit) as exc:
        mod.run_once(tmp_path, "main")
    assert exc.value.code == 143
    assert terminated and not killed
    assert waits == [None, mod._child_stop_timeout_s()]
    assert waits[1] is not None and waits[1] >= 57.0
    assert signal.SIGTERM in masks[0]
    assert signal.SIGTERM not in signal.pthread_sigmask(signal.SIG_BLOCK, set())


def test_sync_refreshes_ready_receipts_of_synced_smoke_targets_only(tmp_path):
    launched: list[list[str]] = []

    class Fake:
        returncode = 0

        def __init__(self, argv, **_):
            launched.append(argv)

        def communicate(self, timeout=None):
            return "vm: smoke inputs unchanged (111111111111); receipt kept\n", ""

    results = {
        "mac": {"status": "ok"},
        "vm": {"status": "failed"},
        "ctr-pc": {"status": "held"},
        "pc": {"status": "ok"},
        "proj-x": {"status": "ok"},
    }
    import importlib.util

    spec = importlib.util.spec_from_file_location("lockstep_sync_refresh", LOCKSTEP)
    assert spec and spec.loader
    ls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ls)
    (tmp_path / ".venv/bin").mkdir(parents=True)
    (tmp_path / ".venv/bin/python").write_text("")
    (tmp_path / ".venv/bin/python").chmod(0o755)
    outcome = ls.refresh_ready_receipts(tmp_path, results, launch=Fake)
    assert outcome == {"mac": "rc 0"}
    assert len(launched) == 1
    assert launched[0][-2:] == ["--refresh-if-changed", "mac"]
    assert launched[0][3].endswith("tasks/py/ready_table.py")


def test_sync_ready_refresh_survives_a_failed_launch_and_needs_the_venv(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("lockstep_sync_refresh2", LOCKSTEP)
    assert spec and spec.loader
    ls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ls)

    def boom(*a, **k):
        raise FileNotFoundError("no python")

    results = {"mac": {"status": "ok"}}
    # without a repo venv the child would die on the pydantic import after the smoke ran: do not start it
    assert ls.refresh_ready_receipts(tmp_path, results, launch=boom) == {}
    (tmp_path / ".venv/bin").mkdir(parents=True)
    (tmp_path / ".venv/bin/python").write_text("")
    (tmp_path / ".venv/bin/python").chmod(0o755)
    out = ls.refresh_ready_receipts(tmp_path, results, launch=boom)
    assert out == {"mac": "not started (FileNotFoundError)"}


def test_sync_ready_refresh_skips_early_without_synced_smoke_targets(
    monkeypatch, tmp_path
):
    import importlib.util

    spec = importlib.util.spec_from_file_location("lockstep_sync_refresh3", LOCKSTEP)
    assert spec and spec.loader
    ls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ls)

    monkeypatch.setattr(
        ls, "venv_python", lambda _root: pytest.fail("must not probe venv")
    )
    out = ls.refresh_ready_receipts(
        tmp_path,
        {"pc": {"status": "ok"}, "vm": {"status": "held"}, "mac": {"status": "failed"}},
        launch=lambda *a, **kw: pytest.fail("must not launch"),
    )
    assert out == {}


def _init_repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    main_repo = tmp_path / "main-repo"
    main_repo.mkdir()
    subprocess.run(["git", "init", "-q", str(main_repo)], check=True)
    (main_repo / "README").write_text("hi\n")
    subprocess.run(["git", "-C", str(main_repo), "add", "README"], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=a@b",
            "-c",
            "user.name=t",
            "-C",
            str(main_repo),
            "commit",
            "-qm",
            "init",
        ],
        check=True,
    )
    worktree = tmp_path / "linked-wt"
    subprocess.run(
        [
            "git",
            "-C",
            str(main_repo),
            "worktree",
            "add",
            "-q",
            "-b",
            "wt-branch",
            str(worktree),
        ],
        check=True,
    )
    return main_repo, worktree


def test_venv_python_skips_non_executable_local_and_uses_shared_worktree_venv(
    tmp_path: Path,
):
    import importlib.util

    spec = importlib.util.spec_from_file_location("lockstep_sync_venv", LOCKSTEP)
    assert spec and spec.loader
    ls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ls)

    main_repo, worktree = _init_repo_with_worktree(tmp_path)
    local_py = worktree / ".venv/bin/python"
    local_py.parent.mkdir(parents=True)
    local_py.write_text("")
    local_py.chmod(0o644)

    shared_py = main_repo / ".venv/bin/python"
    shared_py.parent.mkdir(parents=True)
    shared_py.write_text("")
    shared_py.chmod(0o755)

    resolved = ls.venv_python(worktree)
    assert resolved is not None and resolved.resolve() == shared_py.resolve()

    shared_py.chmod(0o644)
    assert ls.venv_python(worktree) is None


def test_refresh_ready_receipts_uses_main_checkout_for_mac_when_started_from_worktree(
    tmp_path: Path,
):
    import importlib.util

    spec = importlib.util.spec_from_file_location("lockstep_sync_wt_mac", LOCKSTEP)
    assert spec and spec.loader
    ls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ls)

    main_repo, worktree = _init_repo_with_worktree(tmp_path)
    shared_py = main_repo / ".venv/bin/python"
    shared_py.parent.mkdir(parents=True)
    shared_py.write_text("")
    shared_py.chmod(0o755)

    launched: list[list[str]] = []

    class Fake:
        returncode = 0

        def __init__(self, argv, **_):
            launched.append(argv)

        def communicate(self, timeout=None):
            return f"{launched[-1][-1]}: ok\n", ""

    out = ls.refresh_ready_receipts(
        worktree,
        {"mac": {"status": "ok"}, "vm": {"status": "ok"}},
        launch=Fake,
    )
    assert out == {"mac": "rc 0", "vm": "rc 0"}
    by_target = {argv[-1]: argv[argv.index("--root") + 1] for argv in launched}
    assert Path(by_target["mac"]).resolve() == main_repo.resolve()
    assert Path(by_target["vm"]).resolve() == worktree.resolve()

    launched.clear()
    assert ls.refresh_ready_receipts(
        main_repo, {"mac": {"status": "ok"}}, launch=Fake
    ) == {"mac": "rc 0"}
    assert (
        Path(launched[0][launched[0].index("--root") + 1]).resolve()
        == main_repo.resolve()
    )

    nested = main_repo / "nested"
    nested.mkdir()
    launched.clear()
    assert ls.refresh_ready_receipts(
        nested, {"mac": {"status": "ok"}}, launch=Fake
    ) == {"mac": "rc 0"}
    assert (
        Path(launched[0][launched[0].index("--root") + 1]).resolve() == nested.resolve()
    )

    bare_dotgit = tmp_path / "bare-host/.git"
    bare_dotgit.parent.mkdir()
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(main_repo), str(bare_dotgit)], check=True
    )
    bare_wt = tmp_path / "bare-wt"
    subprocess.run(
        [
            "git",
            "-C",
            str(bare_dotgit),
            "worktree",
            "add",
            "-q",
            "-b",
            "bw",
            str(bare_wt),
        ],
        check=True,
    )
    bare_py = bare_wt / ".venv/bin/python"
    bare_py.parent.mkdir(parents=True)
    bare_py.write_text("")
    bare_py.chmod(0o755)
    launched.clear()
    assert ls.refresh_ready_receipts(
        bare_wt, {"mac": {"status": "ok"}}, launch=Fake
    ) == {"mac": "rc 0"}
    assert (
        Path(launched[0][launched[0].index("--root") + 1]).resolve()
        == bare_wt.resolve()
    )


@pytest.mark.parametrize(
    ("wanted", "held", "calls"),
    [
        (["mac", "pc"], {}, [True]),  # the mac target runs: the binary may move
        (["pc", "vm"], {}, [False]),  # no mac target: check only
        (["mac", "pc"], {"mac": "held"}, [False]),  # held mac: never update, still stop
        (["mac"], {"mac": "held"}, []),  # nothing will run: no check
        (["proj-x"], {"pc": "held"}, []),  # a proj target is held with pc
    ],
)
def test_the_floor_is_checked_when_any_target_runs_and_updated_only_with_the_mac(
    monkeypatch, tmp_path, wanted, held, calls
):
    import importlib.util

    spec = importlib.util.spec_from_file_location("lockstep_sync_floor", LOCKSTEP)
    assert spec and spec.loader
    ls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ls)
    seen = []
    monkeypatch.setattr(
        ls,
        "run_floor_repair",
        lambda _repo, update=True, ref="HEAD": seen.append(update) or (1, "x"),
    )
    err = ls.repair_floor_before_targets(wanted, held, tmp_path)
    assert seen == calls
    assert bool(err) == bool(calls)


def _doctor_report(lk: Env, failed: list[str]) -> str:
    report = lk.tmp / "doctor.json"
    checks = [{"name": "fine", "status": "pass"}] + [
        {"name": n, "status": "fail", "message": "Command exited with exit status: 1"}
        for n in failed
    ]
    report.write_text(json.dumps({"errors": [], "checks": checks}), encoding="utf-8")
    return str(report)


def test_a_red_guest_doctor_is_health_only_and_its_checks_are_rerun_into_the_log(
    lk: Env,
) -> None:
    proc = lk.run(
        "run",
        FAKE_PROJ="proj-alpha",
        FAKE_EXEC_RC="1",
        FAKE_DOCTOR_JSON=_doctor_report(lk, ["host-hygiene"]),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr  # health never fails the run
    receipt = lk.last()
    LockstepReceipt.model_validate(receipt)
    assert receipt["status"] == "ok"
    alpha = receipt["targets"]["proj-alpha"]
    assert alpha["rollout"] == {"status": "ok", "rc": 0, "failed_steps": []}
    assert alpha["health"] == {
        "status": "failed",
        "rc": 1,
        "failed_steps": ["mise doctor project"],
        "failed_checks": ["host-hygiene"],
        "reasons": [
            {
                "check": "host-hygiene",
                "message": "Command exited with exit status: 1; second run: FAIL  explained: the check output",
                "at": alpha["health"]["reasons"][0]["at"],
            }
        ],
    }
    log = Path(alpha["log"]).read_text(encoding="utf-8")
    assert "failed checks: host-hygiene" in log
    # #946: the failing check's own output reaches the log, prefixed so it never reads as a doctor FAIL row.
    assert "rerun| FAIL  explained: the check output" in log
    assert "doctor:explain host-hygiene" in (lk.fake / "docker_exec").read_text()
    assert not [ln for ln in log.splitlines() if ln.startswith("FAIL ")]
    assert "proj-alpha  rollout=ok health=FAILED (host-hygiene)" in proc.stdout
    status = lk.run("status")
    assert "rollout=ok health=FAILED (host-hygiene)" in status.stdout
    assert (
        "      host-hygiene: Command exited with exit status: 1; second run: FAIL  explained: the check output\n"
        in status.stdout
    )


def test_a_red_env_doctor_names_its_failed_rows(lk: Env) -> None:
    """#1233: env:doctor targets name the doctor rows that failed inside the step, not only `env:doctor`."""
    # The 5a704a8 sync's shapes: pc-host wraps pc:doctor (indented rows), pc-ctr prints mise doctor text.
    (lk.fake / "env-doctor-out-pc-host").write_text(
        "PASS  pc-host  drift: checkout is main@5a704a8 (origin/main), clean\n"
        "FAIL  pc-host  pc:doctor failed; failure and trailing lines follow\n"
        "        FAIL  bootstrap-status: pc resources differ: file:/etc/smartd.conf (update)\n"
        "        FAIL  bootstrap-plan: pc resources differ: file:/etc/smartd.conf (update)\n"
        "        FAIL  mise-shim: a has no installed tool\n"
        "        FAIL  mise-shim: b has no installed tool\n"
        "              official linux 1 -> 2\n"
        "        FAIL  pc:doctor (pc)\n"
        "FAIL  pc-host  reviewer plugins: x is missing\n",
        encoding="utf-8",
    )
    (lk.fake / "env-doctor-out-pc-ctr").write_text(
        "PASS mise-lock-integrity: fine\n"
        "FAIL mise-prune-health: mise prune is unblocked\n"
        "  Command exited with exit status: 1\n"
        "ERROR git-index-locks: timed out after 30s\n"
        "FAIL  pc      mise doctor project failed\n",
        encoding="utf-8",
    )
    (lk.fake / "env-doctor-out-vm").write_text(
        "FAIL  vm      mise doctor project failed\n", encoding="utf-8"
    )
    proc = lk.run("run", "--targets", "pc,ctr-pc,vm")
    assert proc.returncode == 0, proc.stdout + proc.stderr  # health never fails the run
    targets = lk.last()["targets"]
    assert targets["pc"]["health"]["failed_checks"] == [
        "bootstrap-status",
        "bootstrap-plan",
        "mise-shim",
        "pc-host: reviewer plugins: x is missing",
    ]
    # pc:doctor rows carry their message themselves and have no doctor:explain.
    drift = "pc resources differ: file:/etc/smartd.conf (update)"
    assert [(r["check"], r["message"]) for r in targets["pc"]["health"]["reasons"]] == [
        ("bootstrap-status", drift),
        ("bootstrap-plan", drift),
        ("mise-shim", "a has no installed tool; b has no installed tool"),
        ("pc-host", "reviewer plugins: x is missing"),
    ]
    assert targets["ctr-pc"]["health"]["failed_checks"] == [
        "mise-prune-health",
        "git-index-locks",
    ]
    # No nested row in the output: the wrapper row itself is the name, never a bare `env:doctor`.
    assert targets["vm"]["health"]["failed_checks"] == [
        "vm: mise doctor project failed"
    ]
    assert "health=FAILED (mise-prune-health, git-index-locks)" in proc.stdout
    log = Path(targets["ctr-pc"]["log"]).read_text(encoding="utf-8")
    assert "env:doctor failed; failed rows: mise-prune-health, git-index-locks" in log
    # #1654: a container's checks get a second run too, and the reason names a time limit as such.
    # The fixture's pc has no fleet registry, so its image housekeeping fails as well.
    reasons = [
        (r["check"], r["message"]) for r in targets["ctr-pc"]["health"]["reasons"]
    ]
    housekeeping, why = reasons.pop()
    assert housekeeping == "image housekeeping"
    assert why.startswith("prune build cache: ") and "sync:all: " not in why
    # No leading slash: the reason is cut at 300, and a long temp folder (macOS) pushes the full path past that.
    assert "unix/home/.config/mise/assets/fleet-registry.json" in why
    assert reasons == [
        (
            "mise-prune-health",
            "Command exited with exit status: 1; second run: FAIL  explained: the check output",
        ),
        (
            "git-index-locks",
            "timed out after 30s; second run: FAIL  explained: the check output",
        ),
    ]


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        (
            "echo 'shell: sh -c'; echo; echo cause; echo more; exit 3",
            "second run: cause",
        ),
        ("echo 'shell: sh -c'; echo cause", "passed on a second run"),
        (
            "echo 'shell: sh -c'; echo '[doctor:explain] ERROR task failed'; exit 3",
            "second run: exit 3",
        ),
        # native-health's shape, and mise's header of a nested task.
        (
            "echo 'shell: sh -c'; echo '----  a: not here'; echo 'PASS  b: 1'; echo 'FAIL  c: old'; exit 1",
            "second run: FAIL  c: old",
        ),
        (
            "echo 'shell: sh -c'; echo '[gh:login-check] $ gh auth'; echo cause; exit 1",
            "second run: cause",
        ),
        (
            "echo 'shell: sh -c'; echo stuck; sleep 9",
            "second run timed out after 2s: stuck",
        ),
        # uv's shape (uv-env-integrity), and a Python check that crashes.
        (
            "echo 'shell: sh -c'; echo 'Resolved 83 packages'; echo 'error: outdated'; exit 1",
            "second run: error: outdated",
        ),
        (
            "echo 'shell: sh -c'; echo start; python3 -c '{}[1]'; echo '[x] ERROR task failed'; exit 1",
            "second run: KeyError: 1",
        ),
        (
            "echo 'shell: sh -c'; echo 'Checked 9 packages in 1ms'; echo 'Found 2 incompatibilities'; exit 1",
            "second run: Found 2 incompatibilities",
        ),
        # The time limit in the target, and a nested one that the check only reports.
        (
            "echo 'shell: sh -c'; echo stuck; echo '[x] ERROR sh exited with non-zero status: killed by SIGTERM'; "
            "echo 'mise ERROR mise run timed out after 9s'; echo 'mise ERROR Version: 1'; exit 1",
            "second run timed out after 9s: stuck",
        ),
        (
            "echo 'doctor:explain x (from y)'; echo 'mise ERROR mise run timed out after 9s'; exit 1",
            "no second run: timed out after 9s",
        ),
        (
            "echo 'shell: sh -c'; echo 'FAIL  nested'; echo 'mise ERROR mise run timed out after 9s'; echo end; exit 1",
            "second run: FAIL  nested",
        ),
        (
            "echo 'doctor:explain x (from y)'; echo 'mise WARN old'; python3 -c '{}[1]'; exit 1",
            "no second run: KeyError: 1",
        ),
        (
            "echo 'shell: sh -c'; echo stuck; exit 124",
            "second run timed out (exit 124): stuck",
        ),
        (
            "echo 'shell: sh -c'; echo big; exit 137",
            "second run timed out or was killed (exit 137): big",
        ),
        # The check itself never ran.
        (
            "echo \"doctor:explain: unknown check 'x'\"; echo other-check; exit 2",
            "no second run: doctor:explain: unknown check 'x'",
        ),
    ],
)
def test_a_second_run_is_summed_up_in_one_line(tmp_path: Path, script, reason) -> None:
    import importlib.util
    import io

    spec = importlib.util.spec_from_file_location("lockstep_sync_reason", LOCKSTEP)
    assert spec and spec.loader
    ls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ls)
    log = io.StringIO()
    timeout = 2 if "sleep" in script else 20
    ls.rerun_check(["bash", "-c", script], log, tmp_path, timeout=timeout)
    assert ls.rerun_reason(log.getvalue()) == reason


@pytest.mark.parametrize(
    ("said", "reason"),
    [
        # host/prune on the Mac reports its errors as SKIP rows below its MODE line.
        (
            "MODE: APPLY (x)\nSKIP  staging-dir prune: lsof failed",
            "exit 1: SKIP  staging-dir prune: lsof failed",
        ),
        # Python writes its buffered output after the traceback.
        (
            "Traceback (most recent call last):\n  File x\n    failed = 1\nOSError: no\nKEEP  a",
            "exit 1: OSError: no",
        ),
        ("note: a ignored\ncheck: b is old", "exit 1: check: b is old"),
        ("WARNING x: restart\n{\nx UNTRUSTED: y", "exit 1: x UNTRUSTED: y"),
        (
            "$ mise run x\nssh: refused\nFAIL  pc:doctor (pc)\n[x] ERROR task failed",
            "exit 1: ssh: refused",
        ),
        (
            "half\nsync:all: step timed out and was killed",
            "step timed out and was killed",
        ),
        ("PASS  a: fine\n[x] $ run\n[x] ERROR task failed", "exit 1"),
    ],
)
def test_a_failed_health_step_is_summed_up_in_one_line(said: str, reason: str) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("lockstep_sync_step", LOCKSTEP)
    assert spec and spec.loader
    ls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ls)
    assert ls.step_reason(said, 1) == reason


def test_the_receipt_gets_no_private_detail(monkeypatch) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("lockstep_sync_redact", LOCKSTEP)
    assert spec and spec.loader
    ls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ls)
    monkeypatch.setenv("HOME", "/srv/ann-lee")
    word = "a1" * 18
    shapes = (
        "gh" + "p_",
        "tskey" + "-auth-",
        "dp" + ".st.",
        "dp" + ".pt.",
        "AI" + "za",
    )
    for shape in shapes:
        assert ls.redact(f"x {shape}{word} y") == "x <redacted> y"
    # D524: an address that holds `@`, `?` or `#` can hold a secret anywhere after `://`, so all of it goes.
    for said in (
        f"https://{word}@host/r",
        f"https://u:p@{word}'@host/r",
        f"https://u:p@ss/{word}@host/r",
        f"https://u:ab/{word}@host/r",
        f"https://host:8080/r?user=ann@example.com&sig={word}",
        "https://u:" + "pw@host/cb?email=a@b.com&co" + f"de={word}",
        f"https://u:a/b?{word}@host/r",
        f"https://u:a#{word}@host/r",
        f"https://host/r?sig={word}",
        f"https://host/r#access_token={word}",
        f"https://u:a@b@{word}@host",
        f"see <https://u:x/{word}@host/r>, then go on",
        f"'postgres://u:{word}/x@db/n'",
    ):
        assert word not in ls.redact(said), said
    # D528: the address rule runs last, or it takes `Bearer` or `Basic` with the address and the token stays.
    bearer, basic = "Bear" + "er ", "Bas" + "ic "
    for said in (
        '{"u":"https://h/@s/p","h":"Authorization:' + bearer + word + '"}',
        "https://h/@s/p,Authorization:" + bearer + word,
        "https://h/@s/p,Authorization:" + basic + word,
        "https://h/r?x=1,Authorization:" + bearer + word,
    ):
        assert word not in ls.redact(said), said
    for said, kept in {
        f"get https://host/r?token={word}&b=1 failed": "get https://<redacted> failed",
        "https://host.example/@scope/pkg": "https://<redacted>",
        "https://github.com/o/r/pull/12 failed": "https://github.com/o/r/pull/12 failed",
        "https://host:8080/healthz: 503": "https://host:8080/healthz: 503",
        "/srv/ann-lee/a /srv/ann-lee-2 /Users/bob/a /home/bob": "~/a ~-2 ~/a ~",
        "/x/-srv-ann-lee/a /x/-Users-bob/a -home-bob": "/x/-~/a /x/-~/a -~",
        "/x/unix/home/.config/a": "/x/unix/home/.config/a",
        "on tail1"
        + ".ts"
        + ".net, 100."
        + "64.1.2": "on <tailnet-host>, <tailnet-host>",
        "Command exited with exit status: 1": "Command exited with exit status: 1",
    }.items():
        assert ls.redact(said) == kept
    # Whatever breaks the redactor, the reason is withheld and the rollout's result survives.
    monkeypatch.setitem(sys.modules, "project_harness_overrides", None)
    assert ls.redact("/home/bob").startswith("reason withheld: ")


def test_a_health_failure_that_names_no_check_keeps_its_reason(lk: Env) -> None:
    """#1654: also a row of env:doctor itself, a step without any row and a doctor without a report say why, and no
    home folder or token of any machine reaches the receipt."""
    shapes = ("gh" + "p_", "tskey" + "-auth-", "dp" + ".st.", "dp" + ".pt.")
    tokens = " ".join(shape + "a1" * 18 for shape in shapes)
    state = (
        "Tailscale state='Stopped' host='' in /Users/someone/.local/state " + "x" * 60
    )
    (lk.fake / "env-doctor-out-vm").write_text(f"FAIL  vm      {state}\n")
    with (lk.fake / "env-doctor-out-vm").open("a") as out:
        out.write("{'errors': ['x']}\nFAIL  vm      guest verification failed\n")
    (lk.fake / "env-doctor-out-pc-ctr").write_text(
        f"N/A   pc      not here\nerror: /home/someone/a refused {tokens} https://{'a1' * 9}@x/-Users-b-c\n"
    )
    (lk.fake / "env-doctor-out-mac-ctr").write_text(
        "PASS  mac     drift: none\n"
        "mise ERROR cannot read /home/dev/x on tail1" + ".ts" + ".net\n"
        "FAIL  mac     mise doctor project failed\n"
    )
    broken = lk.tmp / "broken.json"
    broken.write_text("error: no config in /home/dev/y\n")
    proc = lk.run(
        "run",
        "--targets",
        "ctr-pc,ctr-mac,vm,proj-alpha",
        FAKE_EXEC_RC="1",
        FAKE_DOCTOR_JSON=str(broken),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    receipt = lk.last()
    LockstepReceipt.model_validate(receipt)
    assert {
        name: [
            (r["check"], r["message"])
            for r in target["health"]["reasons"]
            if r["check"] != "image housekeeping"
        ]
        for name, target in receipt["targets"].items()
    } == {
        "vm": [
            ("vm", state.replace("/Users/someone", "~")),
            ("vm", "guest verification failed; {'errors': ['x']}"),
        ],
        "ctr-pc": [
            (
                "env:doctor",
                "exit 1: error: ~/a refused <redacted> <redacted> <redacted> <redacted> https://<redacted>",
            )
        ],
        "ctr-mac": [
            (
                "mac",
                "mise doctor project failed; mise ERROR cannot read ~/x on <tailnet-host>",
            ),
        ],
        "proj-alpha": [
            (
                "mise doctor project",
                "no readable JSON report; exit 1: error: no config in ~/y",
            )
        ],
    }
    assert "      vm: Tailscale state='Stopped'" in lk.run("status").stdout


@pytest.mark.parametrize("target", ["ctr-pc", "ctr-mac", "proj-alpha", "vm"])
def test_a_second_run_is_limited_inside_the_guest(
    tmp_path: Path, monkeypatch, target: str
) -> None:
    """Killing the local client leaves the command running in the guest, so the limit travels with it. Fake clients
    run it here: the guest's `mise` gets the limit, below `timeout`, in the environment of the guest's doctor."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("lockstep_sync_limit", LOCKSTEP)
    assert spec and spec.loader
    ls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ls)
    home = tmp_path / "home"
    guest_bin = home / ".local/share/mise/shims"
    for folder in (guest_bin, home / "dev/dotfiles-v2", tmp_path / "bin"):
        folder.mkdir(parents=True)
    for path, body in {
        guest_bin / "mise": 'echo "$(ps -o comm= -p $PPID)|$MISE_ENV|$*"',
        tmp_path
        / "bin/docker": 'while [ "$1" != exec ]; do shift; done; shift 4; exec "$@"',
        tmp_path / "bin/tart": 'shift 2; exec "$@"',
    }.items():
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MISE_ENV", "image")
    path = [str(tmp_path / "bin"), os.environ["PATH"]]
    if target != "vm":  # the VM's command has to find its shims by itself
        path.insert(0, str(guest_bin))
    monkeypatch.setenv("PATH", ":".join(path))
    argv = ls.target_plan(target, REPO, "main")["explain"]("some-check", 7)
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    parent, mise_env, args = proc.stdout.strip().split("|")
    assert parent.endswith("timeout"), proc.stderr
    assert args == "run -q --timeout 7s doctor:explain some-check"
    assert mise_env == ("vm" if target == "vm" else "image")


def test_a_doctor_that_fails_without_a_failed_check_keeps_its_errors(lk: Env) -> None:
    report = lk.tmp / "errors.json"
    checks = [{"name": "fine", "status": "pass"}]
    report.write_text(json.dumps({"errors": ["no lockfile"], "checks": checks}))
    proc = lk.run(
        "run",
        "--targets",
        "proj-alpha",
        FAKE_EXEC_RC="1",
        FAKE_DOCTOR_JSON=str(report),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    (reason,) = lk.last()["targets"]["proj-alpha"]["health"]["reasons"]
    assert (reason["check"], reason["message"]) == (
        "mise doctor project",
        "exit 1: no lockfile",
    )


def test_a_failed_rollout_verify_fails_the_rollout_and_skips_health(lk: Env) -> None:
    proc = lk.run("run", "--targets", "ctr-pc", FAKE_VERIFY_RC="1")
    assert proc.returncode == 1
    result = lk.last()["targets"]["ctr-pc"]
    assert result["status"] == "failed"
    assert result["rollout"] == {
        "status": "failed",
        "rc": 1,
        "failed_steps": ["rollout-verify"],
    }
    assert result["health"]["status"] == "not-run"
    verify = (lk.fake / "docker_exec").read_text(encoding="utf-8")
    sha = git(lk.root, "rev-parse", "origin/main")
    assert (
        f"exec -w /workspace dotfiles-v2 python3 -I -B tasks/py/rollout_verify.py "
        f"--root /workspace --sha {sha}" in verify
    )


def test_vm_rollout_verify_runs_in_the_guest_with_the_resolved_sha(lk: Env) -> None:
    assert lk.run("run", "--targets", "vm").returncode == 0
    call = (lk.fake / "tart_exec").read_text(encoding="utf-8")
    assert call.startswith("exec dotfiles-v2-macos /bin/bash -lc ")
    assert git(lk.root, "rev-parse", "origin/main") in call


def test_at_most_two_guest_doctors_run_at_once(lk: Env) -> None:
    proc = lk.run(
        "run",
        "--targets",
        "proj-a,proj-b,proj-c,proj-d",
        FAKE_DOCTOR_HOLD="1",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    counts = [
        int(n)
        for n in (lk.fake / "doctor-concurrency").read_text().split()
        if n.strip()
    ]
    assert len(counts) == 4 and max(counts) <= 2, counts
    assert "waiting for a guest doctor slot" in proc.stdout


def test_a_timed_out_rerun_kills_its_whole_process_group(tmp_path: Path) -> None:
    """A hung `doctor:explain` re-run is killed with every child it started, not only the direct child."""
    import importlib.util
    import io

    spec = importlib.util.spec_from_file_location("lockstep_sync_rerun", LOCKSTEP)
    assert spec and spec.loader
    ls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ls)
    pidfile = tmp_path / "child.pid"
    log = io.StringIO()
    t0 = time.monotonic()
    rc = ls.rerun_check(
        ["bash", "-c", f"sleep 60 & echo $! > {pidfile}; wait"],
        log,
        tmp_path,
        timeout=1,
    )
    assert rc == 124 and time.monotonic() - t0 < 20
    assert "rerun| timed out after 1s" in log.getvalue()
    child = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        # A killed child that its new parent has not reaped yet is a zombie: it is dead.
        stat = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(child)], capture_output=True, text=True
        ).stdout
        if stat.strip().startswith("Z"):
            break
        time.sleep(0.05)
    else:
        raise AssertionError("the re-run's background child survived the timeout")


def test_a_rerun_whose_detached_child_keeps_stdout_open_does_not_hang(
    tmp_path: Path,
) -> None:
    """The re-run reads a temp file, not a pipe, so a descendant in its own session cannot hold the leaf."""
    import importlib.util
    import io

    spec = importlib.util.spec_from_file_location(
        "lockstep_sync_rerun_detached", LOCKSTEP
    )
    assert spec and spec.loader
    ls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ls)
    log = io.StringIO()
    script = (
        "import subprocess, sys; "
        "subprocess.Popen(['sleep', '30'], start_new_session=True); "
        "print('FAIL  the real cause'); sys.exit(1)"
    )
    t0 = time.monotonic()
    rc = ls.rerun_check([sys.executable, "-c", script], log, tmp_path, timeout=20)
    assert rc == 1 and time.monotonic() - t0 < 10
    assert "rerun| FAIL  the real cause" in log.getvalue()
