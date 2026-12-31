"""pc:apply-merged and `gha-slot build`: when they act, wait, give up for a while or keep the old image. No real host."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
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
    "mise": 'echo apply >>"${HOME}/calls"; [[ ! -e ${HOME}/hangs ]] || { kill -TERM "$PPID"; exit 143; }; '
    + SAY % ("apply", "apply"),
    "sudo": 'shift; case "$1" in *hw-notify) echo "$2 $3" >>"${HOME}/sent"; echo "${SAID:-}"; exit "${UNSENT:-0}" ;; jq) jq -r "$3" "${HOME}/live" ;; test) [[ $3 != *topic ]] || exit "${NO_TOPIC:-0}"; [[ -e ${HOME}/live ]] ;; '
    '*) echo build >>"${HOME}/calls"; ' + SAY % ("build", "build") + " ;; esac",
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
        base = {
            "HOME": str(self.home),
            "PATH": f"{self.home}/bin:{os.environ['PATH']}",
            "MISE_ENV": "linux,pc",
            "XDG_RUNTIME_DIR": str(self.home),
            "OMARCHY_UPDATE_LOCK_FD": "9",
            "PC_APPLY_MERGED_UPTIME": str(self.home / "uptime"),
        }
        done = subprocess.run(
            ["bash", str(TASK)], env=base | env, capture_output=True, check=False
        )
        calls = (self.home / "calls").read_text().split()
        return done.returncode, calls, (self.home / "sent").read_text()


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


def test_an_unreadable_slot_list_is_reported_and_a_missing_one_is_not(pc: Pc) -> None:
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


def test_a_run_that_was_ended_is_reported_unless_pc_shuts_down(pc: Pc) -> None:
    (pc.home / "hangs").touch()
    assert pc.run(SYSTEM="stopping") == (1, ["apply"], "")
    rc, calls, sent = pc.run()
    assert (rc, calls) == (1, ["apply"]) and "may have taken too long" in sent
    assert pc.run() == (1, [], "")


def test_it_stays_away_during_an_update_and_off_pc(pc: Pc) -> None:
    (pc.home / "uptime").write_text("90.00 100.00\n")
    assert pc.run() == (0, [], "")
    (pc.home / "uptime").write_text("601.00 100.00\n")
    assert pc.run(OMARCHY_UPDATE_LOCK_FD="", UPDATING="1") == (0, [], "")
    assert pc.run(MISE_ENV="container") == (0, [], "")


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
            "flock": "exit 0",
            "sha256sum": sha,
            "timeout": 'shift 2; exec "$@"',
        },
    )
    return tmp_path


def _build(slot: Path, *args: str, fail: str = "") -> int:
    return subprocess.run(
        ["bash", str(slot / "gha-slot"), "build", *args],
        env={
            "HOME": str(slot),
            "PATH": f"{slot}/bin:{os.environ['PATH']}",
            "GHA_RUNNER_CONFIG": str(slot / "etc/runner.json"),
            "FAIL": fail,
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


@pytest.mark.parametrize("fail", ["build", "test"])
def test_a_bad_image_is_never_used(slot: Path, fail: str) -> None:
    assert _build(slot, "--if-changed", fail=fail) == 1
    assert _tags(slot)["latest"] == "old"


@pytest.mark.parametrize(
    ("log", "kept"),
    [
        ("Job build completed with result: Succeeded", False),
        ("Job build completed with result: Failed", True),
        ("Runner listener exit with terminated error", True),
    ],
)
def test_the_old_image_stays_until_a_job_succeeded(
    slot: Path, log: str, kept: bool
) -> None:
    assert _build(slot) == 0
    (slot / "joblog").write_text(log + "\n")
    text = GHA_SLOT.read_text()
    start = text.index("drop_previous_image() {")
    body = text[start : text.index("\n}\n", start) + 3]
    subprocess.run(
        [
            "bash",
            "-c",
            f"set -euo pipefail; IMAGE=r:latest\n{body}drop_previous_image c",
        ],
        env={"HOME": str(slot), "PATH": f"{slot}/bin:{os.environ['PATH']}"},
        check=True,
    )
    assert ("previous" in _tags(slot)) is kept
