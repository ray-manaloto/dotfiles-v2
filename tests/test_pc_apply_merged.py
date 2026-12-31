"""pc:apply-merged and `gha-slot build`: when they act, wait, give up for a while or keep the old image. No real host."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "tasks/pc/apply-merged"
GHA_SLOT = ROOT / "unix/home/.config/mise/assets/pc/gha-slot"
STATE = ".local/state/dotfiles-v2/pc-apply-merged"

# `apply` holds what pc:apply-system prints and its exit code, `build` the same for gha-slot.
SAY = 'sed 1d "${HOME}/%s"; exit "$(head -1 "${HOME}/%s")"'
STUBS = {
    "systemctl": 'echo "${SYSTEM:-running}"',
    "mise": 'echo apply >>"${HOME}/calls"; echo "$*" >"${HOME}/args"; [[ ! -e ${HOME}/hangs ]] || { kill -TERM "$PPID"; exit 143; }; '
    + SAY % ("apply", "apply"),
    # A failure has to be on disk before it is sent, because a shutdown can cut the send off.
    "sudo": 'shift; case "$1" in *hw-notify) [[ $2 != high || ( -s $STATE/failed && -s $STATE/unsent ) ]] || echo "too early" >>"${HOME}/sent"; '
    'echo "$2 $3" >>"${HOME}/sent"; echo "${SAID:-}"; exit "${UNSENT:-0}" ;; '
    'jq) jq -r "$3" "${HOME}/live" ;; sha256sum) echo "sum-of-live $2" ;; '
    'test) [[ $3 != *topic ]] || exit "${NO_TOPIC:-0}"; [[ -z ${NO_SUDO:-} ]] || exit 1; if [[ $2 == ! ]]; then [[ ! -e ${HOME}/live ]]; else [[ -e ${HOME}/live ]]; fi ;; '
    '*) echo build >>"${HOME}/calls"; while [[ -e ${HOME}/builds ]]; do sleep 0.1; done; '
    + SAY % ("build", "build")
    + " ;; esac",
    "git": 'if [[ $3 == show ]]; then cat "${HOME}/declared-${4%%:*}"; else cat "${HOME}/head"; fi',
    "flock": 'exit "${UPDATING:-0}"',
}


def _stub(bindir: Path, stubs: dict[str, str]) -> None:
    bindir.mkdir(exist_ok=True)
    for name, body in stubs.items():
        (bindir / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
        (bindir / name).chmod(0o755)


class Pc:
    def __init__(self, home: Path) -> None:
        self.home = home
        _stub(home / "bin", STUBS)
        self.set("head", "commit-1")
        self.set("uptime", "700.12 9000.00")
        for name in ("live", "declared-commit-1", "declared-commit-2"):
            self.set(name, '{"slots": {"a": {}, "b": {}}}')
        self.set("apply", "0\nCHANGE update file:/etc/smartd.conf")
        self.set("build", "0\ngha-slot: local/gha-runner:latest is current")

    def set(self, name: str, text: str) -> None:
        (self.home / name).write_text(text + "\n")

    def run(self, **env: str) -> tuple[int, list[str], str]:
        for name in ("calls", "sent"):
            (self.home / name).write_text("")
        done = subprocess.run(
            ["bash", str(TASK)], env=self.env | env, capture_output=True, check=False
        )
        calls = (self.home / "calls").read_text().split()
        return done.returncode, calls, (self.home / "sent").read_text()

    @property
    def env(self) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "PATH": f"{self.home}/bin:{os.environ['PATH']}",
            "MISE_ENV": "linux,pc",
            "XDG_RUNTIME_DIR": str(self.home),
            "STATE": str(self.home / STATE),
            "OMARCHY_UPDATE_LOCK_FD": "9",
            "PC_APPLY_MERGED_UPTIME": str(self.home / "uptime"),
        }


@pytest.fixture
def pc(tmp_path: Path) -> Pc:
    return Pc(tmp_path)


def test_a_merge_is_applied_once_and_reported_once(pc: Pc) -> None:
    rc, calls, sent = pc.run()
    assert (rc, calls) == (0, ["apply", "build"])
    assert sent == "default pc applied merged updates: system files\n"
    assert pc.run() == (0, ["build"], "")
    pc.set("head", "commit-2")
    pc.set("apply", "0\npc:apply-system: nothing to apply")
    pc.set("build", "0\ngha-slot: built local/gha-runner:latest")
    rc, calls, sent = pc.run()
    assert (rc, calls) == (0, ["apply", "build"])
    assert sent == "default pc applied merged updates: the runner image\n"


@pytest.mark.parametrize("code", [4, 5, 75])
def test_a_busy_runner_means_next_time_without_a_message(pc: Pc, code: int) -> None:
    pc.set("apply", f"{code}\nslot busy")
    assert pc.run() == (0, ["apply"], "")
    pc.set("apply", "0\nCHANGE update file:/etc/smartd.conf")
    assert pc.run()[1] == ["apply", "build"]


@pytest.mark.parametrize(("part", "tried"), [("apply", 1), ("build", 2)])
def test_a_failure_is_reported_and_waits_before_the_next_try(
    pc: Pc, part: str, tried: int
) -> None:
    pc.set(part, "9\nsomething private")
    rc, calls, sent = pc.run()
    assert (rc, len(calls)) == (1, tried)
    assert sent.startswith("high pc could not apply a merged update: the ")
    assert "private" not in sent
    assert pc.run() == (1, [], "")  # still red, no second try, no second message
    failed = pc.home / STATE / "failed"
    os.utime(failed, (0, 0))
    assert pc.run()[1] != []
    pc.set("head", "commit-2")  # a repair is not held back
    pc.set(part, "0\nfine")
    assert pc.run()[0] == 0
    assert not failed.exists()


def test_a_slot_added_by_hand_is_not_deleted_but_a_retired_one_is(pc: Pc) -> None:
    pc.set("live", '{"slots": {"a": {}, "b": {}, "new": {}}}')
    assert pc.run() == (0, [], "")
    pc.set("live", '{"slots": {"a": {}, "b": {}}}')
    assert pc.run()[1] == ["apply", "build"]
    pc.set("head", "commit-2")
    pc.set("declared-commit-2", '{"slots": {"a": {}}}')
    assert pc.run()[1] == ["apply", "build"]


def test_declaring_a_slot_that_was_added_by_hand_ends_the_wait(pc: Pc) -> None:
    pc.run()
    pc.set("head", "commit-2")
    pc.set("live", '{"slots": {"a": {}, "b": {}, "new": {}}}')
    assert pc.run()[1] == []
    pc.set("declared-commit-2", '{"slots": {"a": {}, "b": {}, "new": {}}}')
    assert pc.run()[1] == ["apply", "build"]


def test_reverting_a_slot_whose_apply_failed_halfway_is_applied(pc: Pc) -> None:
    pc.run()
    pc.set("head", "commit-2")
    pc.set("declared-commit-2", '{"slots": {"a": {}, "b": {}, "new": {}}}')
    pc.set("apply", "9\nCHANGE update file:/etc/gha-runner/runner.json")
    assert pc.run()[0] == 1
    pc.set("live", '{"slots": {"a": {}, "b": {}, "new": {}}}')  # it was written
    pc.set("head", "commit-3")
    pc.set("declared-commit-3", '{"slots": {"a": {}, "b": {}}}')
    pc.set("apply", "5\nslot busy")
    assert pc.run()[1] == ["apply"]
    pc.set("apply", "0\nCHANGE update file:/etc/gha-runner/runner.json")
    assert pc.run()[1] == ["apply", "build"]


def test_the_apply_gets_what_was_checked(pc: Pc) -> None:
    pc.run()
    assert "--checked commit-1:sum-of-live\n" in (pc.home / "args").read_text()
    (pc.home / "live").unlink()
    pc.set("head", "commit-2")
    pc.run()
    assert "--checked commit-2:none\n" in (pc.home / "args").read_text()


def test_an_unreadable_slot_list_is_reported_and_a_missing_one_is_not(pc: Pc) -> None:
    rc, calls, sent = pc.run(NO_SUDO="1")
    assert (rc, calls) == (1, []) and "slots could not be read" in sent
    (pc.home / STATE / "failed").unlink()
    pc.set("live", "broken")
    rc, calls, sent = pc.run()
    assert (rc, calls) == (1, []) and "slots could not be read" in sent
    (pc.home / STATE / "failed").unlink()
    (pc.home / "live").unlink()
    assert pc.run()[1] == ["apply", "build"]


BY_HAND = "CHANGE update file:/etc/docker/daemon.json\nMANUAL file:/etc/h1"


@pytest.mark.parametrize("part", ["apply", "build"])
def test_what_needs_a_hand_is_told_although_a_step_failed(pc: Pc, part: str) -> None:
    pc.set("apply", ("9\n" if part == "apply" else "0\n") + BY_HAND)
    if part == "build":
        pc.set("build", "1\nno")
    rc, _, sent = pc.run()
    assert rc == 1 and "restart docker" in sent and "cooling units by hand" in sent


# hw-notify exits 0 when the send failed or no topic exists.
@pytest.mark.parametrize(
    "why", [{"SAID": "hw-notify: ntfy send failed"}, {"NO_TOPIC": "1"}, {"UNSENT": "1"}]
)
def test_a_message_that_was_not_sent_goes_out_later(
    pc: Pc, why: dict[str, str]
) -> None:
    pc.run(**why)
    assert pc.run()[2] == "default pc applied merged updates: system files\n"
    assert pc.run()[2] == ""
    pc.set("head", "commit-2")
    pc.set("apply", "9\n" + BY_HAND)
    first = pc.run(**why)[2]
    assert first.startswith("high ") and "restart docker" in first
    assert pc.run() == (1, [], first)  # told again, without a second try
    assert pc.run() == (1, [], "")


def test_a_failure_nobody_heard_of_is_told_when_it_is_over(pc: Pc) -> None:
    pc.set("build", "1\nno")
    pc.set("apply", "0\nnothing to apply")
    assert pc.run(UNSENT="1")[0] == 1
    os.utime(pc.home / STATE / "failed", (0, 0))
    pc.set("build", "0\ngha-slot: local/gha-runner:latest is current")
    assert "an earlier failure is over" in pc.run()[2]
    assert pc.run()[2] == ""


def test_files_applied_while_a_job_holds_the_user_units_are_reported(pc: Pc) -> None:
    pc.set("apply", "5\nCHANGE update file:/etc/x\nonly the user units wait")
    assert pc.run() == (0, ["apply"], "")
    pc.set("apply", "0\nnothing to apply")
    assert pc.run()[2] == "default pc applied merged updates: system files\n"


def test_a_run_that_was_ended_is_reported_unless_pc_shuts_down(pc: Pc) -> None:
    (pc.home / "hangs").touch()
    assert pc.run(SYSTEM="stopping") == (1, ["apply"], "")
    rc, calls, sent = pc.run()
    assert (rc, calls) == (1, ["apply"]) and "may have taken too long" in sent
    assert pc.run() == (1, [], "")


def test_the_time_limit_is_reported_while_the_image_still_builds(pc: Pc) -> None:
    pc.run()
    (pc.home / "builds").touch()
    (pc.home / "calls").write_text("")
    task = subprocess.Popen(["bash", str(TASK)], env=pc.env, stdout=subprocess.DEVNULL)
    try:
        while "build" not in (pc.home / "calls").read_text():
            assert task.poll() is None
            time.sleep(0.05)
        task.terminate()
        assert task.wait(timeout=20) == 1
        assert "may have taken too long" in (pc.home / "sent").read_text()
    finally:
        (pc.home / "builds").unlink()


def test_it_stays_away_during_an_update_and_off_pc(pc: Pc) -> None:
    (pc.home / "uptime").write_text("90.00 100.00\n")
    assert pc.run() == (0, [], "")
    (pc.home / "uptime").write_text("601.00 100.00\n")
    assert pc.run(OMARCHY_UPDATE_LOCK_FD="", UPDATING="75") == (0, [], "")
    assert pc.run(OMARCHY_UPDATE_LOCK_FD="", UPDATING="1") == (1, [], "")
    assert pc.run(MISE_ENV="container") == (0, [], "")


# Every way to say "next time": what makes it so, and the environment for it.
WAITS: dict[str, tuple[tuple[str, str] | None, dict[str, str]]] = {
    "just started": (("uptime", "90.00 100.00"), {}),
    "update runs": (None, {"OMARCHY_UPDATE_LOCK_FD": "", "UPDATING": "75"}),
    "last run at work": (None, {"INVOCATION_ID": "x"}),
    "slot by hand": (("live", '{"slots": {"a": {}, "new": {}}}'), {}),
    "no GitHub": (("apply", "4\nno answer"), {}),
    "busy": (("apply", "5\nslot busy"), {}),
    "moved": (("apply", "75\nmoved"), {}),
}


@pytest.mark.parametrize("newer", [False, True])
@pytest.mark.parametrize("why", WAITS)
def test_waiting_is_no_success_while_a_failure_is_open(
    pc: Pc, why: str, newer: bool
) -> None:
    change, env = WAITS[why]
    pc.set("apply", "9\nbroken")
    assert pc.run()[0] == 1
    os.utime(pc.home / STATE / "failed", (0, 0))
    if newer:
        pc.set("head", "commit-2")
    if change:
        pc.set(*change)
    rc, calls, sent = pc.run(**env)
    assert (rc, sent) == (1, "") and "build" not in calls
    (pc.home / STATE / "failed").unlink()
    assert pc.run(**env)[0] == 0


def test_waiting_for_a_day_is_a_failure_whatever_was_merged_meanwhile(pc: Pc) -> None:
    waiting = pc.home / STATE / "waiting"
    pc.set("apply", "5\nslot busy")
    assert pc.run()[0] == 0
    os.utime(waiting, (0, 0))
    pc.set("head", "commit-2")
    rc, _, sent = pc.run()
    assert rc == 1 and sent.startswith("high ") and "waited for a day" in sent
    assert pc.run() == (1, [], "")
    os.utime(pc.home / STATE / "failed", (0, 0))
    pc.set("apply", "0\nnothing to apply")
    assert pc.run()[0] == 0 and not waiting.exists()
    pc.set("uptime", "90.00 100.00")  # applied already, so nothing waits
    assert pc.run()[0] == 0 and not waiting.exists()


def test_a_slot_that_was_switched_off_is_in_the_message(pc: Pc) -> None:
    pc.set("apply", "0\nRETIRED gha-slot@b.service")
    assert "a removed runner slot is switched off" in pc.run()[2]


# Tags are files that hold an image id, and `labels/<id>` the label of an image.
DOCKER = """tag() { echo "${HOME}/tags/${1##*:}"; }
case "$1 $2" in
"image inspect")
	[[ $3 == -f ]] || { [[ -f $(tag "$3") ]]; exit; }
	id=$(cat "$(tag "$5")") || exit 1
	if [[ $4 == *Labels* ]]; then cat "${HOME}/labels/${id}"; else echo "${id}"; fi ;;
"build "*) [[ ${FAIL} != build ]] || exit 1; echo new >"$(tag "$5")"; echo "${3#*=}" >"${HOME}/labels/new" ;;
"run "*) [[ ${FAIL} != test ]] ;;
"tag "*) cp "$(tag "$2")" "$(tag "$3")" ;;
"inspect -f") echo new ;;
"logs "*) cat "${HOME}/joblog" ;;
"rmi "*) mv "$(tag "$2")" "${HOME}/gone" ;;
esac
"""


@pytest.fixture
def slot(tmp_path: Path) -> Path:
    for name in ("tags", "labels", "etc", "state"):
        (tmp_path / name).mkdir()
    (tmp_path / "etc/runner.json").write_text(json.dumps({"image": "r:latest"}))
    (tmp_path / "etc/Dockerfile").write_text("FROM x@sha256:1\n")
    (tmp_path / "tags/latest").write_text("old\n")
    (tmp_path / "labels/old").write_text("\n")
    script = GHA_SLOT.read_text()
    line = "STATE=/var/lib/gha-runner\n"
    assert line in script
    (tmp_path / "gha-slot").write_text(
        script.replace(line, f"STATE={tmp_path}/state\n")
    )
    sha = 'python3 -c "import hashlib,sys; print(hashlib.sha256(open(sys.argv[1], \'rb\').read()).hexdigest(), sys.argv[1])" "$1"'
    _stub(
        tmp_path / "bin",
        {
            "docker": DOCKER,
            "flock": '[[ ! -e "${HOME}/building" ]]',
            "sha256sum": sha,
            "timeout": '[[ $4 != "${HANGS:-}" ]] || exit 124; shift 2; exec "$@"',
        },
    )
    return tmp_path


def _build(slot: Path, *args: str, fail: str = "", hangs: str = "") -> int:
    return subprocess.run(
        ["bash", str(slot / "gha-slot"), "build", *args],
        env={
            "HOME": str(slot),
            "PATH": f"{slot}/bin:{os.environ['PATH']}",
            "GHA_RUNNER_CONFIG": str(slot / "etc/runner.json"),
            "FAIL": fail,
            "HANGS": hangs,
        },
        capture_output=True,
        check=False,
    ).returncode


def _tags(slot: Path) -> dict[str, str]:
    return {p.name: p.read_text().strip() for p in (slot / "tags").iterdir()}


def test_a_built_image_is_used_and_the_old_one_kept(slot: Path) -> None:
    assert _build(slot, "--if-changed") == 0
    assert _tags(slot) == {"latest": "new", "previous": "old"}
    digest = hashlib.sha256((slot / "etc/Dockerfile").read_bytes()).hexdigest()
    assert (slot / "labels/new").read_text().strip() == digest
    assert _build(slot, "--if-changed", fail="build") == 0  # current: no build


def test_an_image_that_never_ran_a_job_does_not_replace_the_kept_one(
    slot: Path,
) -> None:
    (slot / "tags/previous").write_text("proven\n")
    assert _build(slot, "--if-changed") == 0
    assert _tags(slot) == {"latest": "new", "previous": "proven"}


@pytest.mark.parametrize(("hangs", "rc"), [("image", 1), ("tag", 1), ("rmi", 0)])
def test_a_docker_call_that_hangs_ends(slot: Path, hangs: str, rc: int) -> None:
    assert _build(slot, "--if-changed", hangs=hangs) == rc
    assert _tags(slot)["latest"] == ("old" if rc else "new")


@pytest.mark.parametrize("fail", ["build", "test"])
def test_a_bad_image_is_never_used(slot: Path, fail: str) -> None:
    assert _build(slot, "--if-changed", fail=fail) == 1
    assert _tags(slot)["latest"] == "old"


def test_an_unreadable_dockerfile_is_never_current(slot: Path) -> None:
    (slot / "etc/Dockerfile").unlink()
    assert _build(slot, "--if-changed") == 1


GOOD = "Job build completed with result: Succeeded"


@pytest.mark.parametrize("by_hand", [False, True])
@pytest.mark.parametrize(
    ("log", "building", "kept"),
    [
        (GOOD, False, False),
        (GOOD, True, True),
        ("Job build completed with result: Failed", False, True),
        ("Runner listener exit with terminated error", False, True),
    ],
)
def test_the_old_image_stays_until_a_job_succeeded(
    slot: Path, log: str, building: bool, kept: bool, by_hand: bool
) -> None:
    if by_hand:  # tagged with `docker tag`, so without our label
        (slot / "tags/previous").write_text("old\n")
    assert _build(slot, "--if-changed") == 0
    assert _tags(slot) == {"latest": "new", "previous": "old"}
    if building:
        (slot / "building").touch()
    (slot / "joblog").write_text(log + "\n")
    text = GHA_SLOT.read_text()
    start = text.index("drop_previous_image() {")
    body = text[start : text.index("\n}\n", start) + 3]
    subprocess.run(
        [
            "bash",
            "-c",
            f"set -euo pipefail; IMAGE=r:latest STATE={slot}/state\n{body}drop_previous_image c",
        ],
        env={"HOME": str(slot), "PATH": f"{slot}/bin:{os.environ['PATH']}"},
        check=True,
    )
    assert ("previous" in _tags(slot)) is kept
