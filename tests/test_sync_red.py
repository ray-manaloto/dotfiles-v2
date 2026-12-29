"""The red-sync merge gate (#939): the verdict, the lead-flag gate and the owner notice."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from tasks_py_loader import load_module

sr = load_module("sync_red")
REASON = "this merge is the fix for the red run"


def receipt(
    run_id: str, status: str, ns: int, ref: str = "main", **targets: str
) -> dict:
    return {
        "run_id": run_id,
        "sha": "a" * 40,
        "ref": ref,
        "status": status,
        "finished_unix_ns": ns,
        "targets": {n: {"status": s, "rc": 1} for n, s in targets.items()},
    }


def seed(tmp_path: Path, *receipts: dict, last: dict | str | None = None) -> Path:
    state = tmp_path / "lockstep"
    (state / "receipts").mkdir(parents=True)
    for r in receipts:
        (state / "receipts" / f"{r['run_id']}.json").write_text(json.dumps(r))
    newest = last if last is not None else (receipts[-1] if receipts else None)
    if isinstance(newest, str):
        (state / "last.json").write_text(newest)
    elif newest:
        (state / "last.json").write_text(json.dumps(newest))
    return state


def kind(state: Path, running=False) -> str:
    return sr.verdict(state, running)["kind"]


BASE_OK = dict(mac="ok", pc="ok", **{"ctr-pc": "ok", "ctr-mac": "ok", "vm": "ok"})


@pytest.fixture(autouse=True)
def main_tip(monkeypatch):
    monkeypatch.setattr(sr.sync_watch, "remote_sha", lambda root, ref: "a" * 40)


@pytest.mark.parametrize("status", ["synced-unverified", "partial"])
def test_incomplete_sync_supersedes_green(tmp_path, status):
    state = seed(
        tmp_path, receipt("r1", "ok", 1, **BASE_OK), receipt("r2", status, 2, **BASE_OK)
    )
    assert not sr.gate("", "", state, False)[0]


def test_only_the_full_remote_head_matches(tmp_path, monkeypatch):
    state = seed(tmp_path, receipt("r1", "ok", 1, **BASE_OK))
    assert sr.gate("", "", state, False)[0]
    monkeypatch.setattr(sr.sync_watch, "remote_sha", lambda root, ref: "a" * 39 + "b")
    assert not sr.gate("", "", state, False)[0]

    def unavailable(root, ref):
        raise RuntimeError("offline")

    monkeypatch.setattr(sr.sync_watch, "remote_sha", unavailable)
    assert kind(state) == "unreadable"


def test_failed_is_red_and_names_run_targets_rerun_and_revert(tmp_path):
    state = seed(tmp_path, receipt("r1", "failed", 1, mac="ok", ctr_pc="failed"))
    v = sr.verdict(state, False)
    text = sr.refusal(v)
    assert v["kind"] == "red" and v["targets"] == ["ctr_pc"]
    assert "run r1" in text and "mise run sync:all`" in text
    assert "git revert -m 1" in text and "--red-sync-run r1" in text


@pytest.mark.parametrize(
    ("latest", "expected"),
    [
        (receipt("r2", "skipped", 2), "red"),
        ({**receipt("r2", "ok", 2, pc="ok"), "explicit_targets": True}, "red"),
        (receipt("r2", "ok", 2, **BASE_OK), "pass"),
        (receipt("r2", "ok", 2, pc="ok"), "not-proven"),
        (receipt("r2", "ok", 2, **BASE_OK, **{"proj-x": "failed"}), "not-proven"),
    ],
)
def test_only_a_full_green_run_clears_a_failure(tmp_path, latest, expected):
    failed = receipt("r1", "failed", 1, pc="failed")
    assert kind(seed(tmp_path, failed, latest)) == expected


def test_held_targets_are_visible_on_green_and_override(tmp_path):
    held = {**BASE_OK, "ctr-mac": "held"}
    green = receipt("r1", "ok", 1, **held)
    red = receipt("r2", "failed", 2, **{**held, "pc": "failed"})
    for args, row in [(("", ""), green), (("r2", REASON), red)]:
        allowed, line = sr.gate(*args, seed(tmp_path / row["run_id"], row), False)
        assert allowed and "held: ctr-mac" in line


def test_a_receipt_without_ref_is_damaged_state_not_absent(tmp_path):
    assert kind(seed(tmp_path, last="{}")) == "unreadable"


def test_a_corrupt_receipt_file_refuses_instead_of_being_skipped(tmp_path):
    state = seed(tmp_path, receipt("r1", "ok", 1, mac="ok"))
    (state / "receipts" / "r0.json").write_text("{")
    assert kind(state) == "unreadable"


def _running_state(tmp_path, last):
    state = seed(tmp_path, last)
    (state / "runner.json").write_text(json.dumps({"pid": 1, "sha": "c" * 40}))
    return state


def _during_health() -> dict:
    sha = "a" * 40
    targets = {**BASE_OK, "vm": "held", "proj-alpha": "ok"}
    row = receipt(f"1-{sha[:12]}", "ok", 2, **targets)
    row.update(started_unix_ns=1, held=["vm"])
    row["ci_gate"] = f"verified: merge_group ci run 1 concluded success at {sha[:12]}"
    for target in row["targets"].values():
        if target["status"] == "ok":
            target.update(rc=0, rollout={"status": "ok", "rc": 0, "failed_steps": []})
    return {
        "pid": os.getpid(),
        "sha": sha,
        "run_id": row["run_id"],
        "targets": list(targets),
        "rollout": row,
    }


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "missing",
        "project",
        "absent-verdict",
        "failed-step",
        "failed-code",
        "corrupt-history",
        "red",
        "old",
        "targeted",
        "other-run",
        "other-ref",
        "discovery-error",
        "unverified",
        "switched",
    ],
)
def test_active_rollout_must_prove_this_run_and_the_live_main(
    tmp_path, monkeypatch, case
):
    state = seed(tmp_path, receipt("prior", "ok", 0, **BASE_OK))
    meta = _during_health()
    row = meta["rollout"]
    if case == "missing":
        del row["targets"]["pc"]
    elif case == "project":
        del row["targets"]["proj-alpha"]
    elif case == "absent-verdict":
        del row["targets"]["proj-alpha"]["rollout"]
    elif case == "failed-step":
        row["targets"]["pc"]["rollout"]["failed_steps"] = ["pc:sync"]
    elif case == "failed-code":
        row["targets"]["pc"]["rollout"]["rc"] = 1
    elif case == "corrupt-history":
        (state / "last.json").write_text("{")
    elif case == "red":
        row["status"] = "failed"
        row["targets"]["pc"].update(status="failed", rollout={"status": "failed"})
    elif case == "old":
        monkeypatch.setattr(sr.sync_watch, "remote_sha", lambda *_: "a" * 39 + "b")
    elif case == "targeted":
        row["explicit_targets"] = True
    elif case == "other-run":
        meta["run_id"] = "different"
    elif case == "other-ref":
        row["ref"] = "other"
    elif case == "discovery-error":
        row["error"] = "could not list guests"
    elif case == "unverified":
        row["synced_sha"] = "c" * 40
    elif case == "switched":

        def new_runner(*_):
            (state / "runner.json").write_text(json.dumps({"sha": row["sha"]}))
            return row["sha"]

        monkeypatch.setattr(sr.sync_watch, "remote_sha", new_runner)
    (state / "runner.json").write_text(json.dumps(meta))
    allowed, detail = sr.gate("", "", state, True)
    assert allowed is (case == "ok"), detail
    if allowed:
        assert row["run_id"] in detail and "held: vm" in detail
    if case == "red":
        assert row["run_id"] in detail and "pc" in detail


@pytest.mark.parametrize(
    ("run", "jobs", "allowed"),
    [
        ({"status": "completed", "conclusion": "success"}, [], True),
        ({"status": "completed", "conclusion": "failure"}, ["export"], True),
        ({"status": "in_progress", "conclusion": None}, [], False),
        ({"status": "in_progress", "conclusion": None}, ["export"], False),
        ({"status": "in_progress", "conclusion": None}, None, False),
        ({}, [], False),
        (None, [], False),
    ],
    ids=[
        "green",
        "export-failed",
        "going",
        "going-export-failed",
        "jobs-unreadable",
        "not-visible",
        "unreadable",
    ],
)
def test_a_live_rollout_waits_for_health_while_the_push_run_can_still_fail(
    tmp_path, monkeypatch, run, jobs, allowed
):
    ls = sr.lockstep_sync
    sha = "a" * 40
    rows = [{"name": n, "conclusion": "success"} for n in ls.CI_IMAGE_GATE_OTHER_NEEDS]
    if jobs:
        rows.append({"name": ls.CI_EXPORT_JOB_NAMES[0], "conclusion": "failure"})
    listed = [{"id": 7, "head_sha": sha, **run}] if run else []

    def gh(root, path):
        if "/jobs" in path:
            return None if jobs is None else {"jobs": rows}
        return None if run is None else {"workflow_runs": listed}

    monkeypatch.setattr(ls, "_gh_json", gh)
    blocking, warnings = ls.push_run_report(tmp_path, sha, "main")
    assert not blocking
    meta = _during_health()
    gate = meta["rollout"]["ci_gate"]
    meta["rollout"]["ci_gate"] = " ".join([gate, *warnings])
    state = seed(tmp_path)
    (state / "runner.json").write_text(json.dumps(meta))
    ok, line = sr.gate("", "", state, True)
    assert ok is allowed, line
    assert allowed or "push CI was not proven" in line

    # The finished receipt keeps the owner's ruling (D155): these are warnings, not blockers.
    (state / "last.json").write_text(json.dumps(meta["rollout"]))
    assert sr.gate("", "", state, False)[0]


@pytest.mark.parametrize(
    ("gate", "allowed"),
    [
        ("verified: ci run 5 concluded success at " + "a" * 12, True),
        ("verified: ci run 5 concluded success at " + "b" * 12, False),
        ("not-checked (manual run)", False),
        ("bypassed (DOTFILES_LOCKSTEP_REQUIRE_CI=0): main CI was NOT checked", False),
        (None, False),
    ],
    ids=["push-run", "other-commit", "by-hand", "bypassed", "missing"],
)
def test_a_live_rollout_needs_a_ci_result_for_this_commit(tmp_path, gate, allowed):
    meta = _during_health()
    meta["rollout"]["ci_gate"] = gate
    state = seed(tmp_path)
    (state / "runner.json").write_text(json.dumps(meta))
    ok, line = sr.gate("", "", state, True)
    assert ok is allowed, line
    assert allowed or "push CI was not proven" in line

    # A finished run passes without it, as before.
    (state / "last.json").write_text(json.dumps(meta["rollout"]))
    assert sr.gate("", "", state, False)[0]


@pytest.mark.parametrize("read", [1, 2])
def test_a_run_that_ends_red_during_the_read_hides_an_older_success(
    tmp_path, monkeypatch, read
):
    state = seed(tmp_path, receipt("prior", "ok", 0, **BASE_OK))
    meta = _during_health()
    (state / "runner.json").write_text(json.dumps(meta))
    red = {**meta["rollout"], "status": "failed", "error": "shared push job failed"}
    active, reads, latest = [True], [], sr._latest

    def ends_after_the_read(path):
        row = latest(path)
        reads.append(row)
        if len(reads) == read:
            (state / "last.json").write_text(json.dumps(red))
            active[0] = False
        return row

    monkeypatch.setattr(sr, "_latest", ends_after_the_read)
    monkeypatch.setattr(sr.lockstep_sync, "runner_active", lambda: active[0])
    v = sr.verdict(state)
    assert (v["kind"], v.get("run_id")) == ("red", red["run_id"])


def test_only_the_doctor_can_warn_on_a_missing_live_verdict(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(sr.lockstep_sync, "guest_signal", lambda: "")
    monkeypatch.setattr(sr.lockstep_sync, "pc_without_history", lambda: False)
    monkeypatch.setattr(sr.lockstep_sync, "runner_active", lambda: True)
    assert sr.main([]) == 1
    assert sr.main(["--doctor"]) == 0
    meta = _during_health()
    sr.lockstep_sync.write_json(sr.lockstep_sync.runner_meta_path(), meta)
    assert sr.main([]) == 0
    meta["rollout"]["explicit_targets"] = True
    sr.lockstep_sync.write_json(sr.lockstep_sync.runner_meta_path(), meta)
    assert sr.main([]) == 1


def test_a_running_sync_refuses_without_the_override_whatever_the_last_receipt_says(
    tmp_path,
):
    for last in (
        receipt("r1", "ok", 1, mac="ok"),
        receipt("r1", "failed", 1, pc="failed"),
    ):
        state = _running_state(tmp_path / last["status"], last)
        flags = ("", "r1") if last["status"] == "ok" else ("",)
        for flag in flags:  # a red verdict plus the override is the new test below
            ok, line = sr.gate(flag, REASON if flag else "", state, True)
            assert not ok and "running" in line and "c" * 12 in line


def test_the_override_passes_a_running_sync_only_for_the_red_run_it_names(tmp_path):
    state = _running_state(tmp_path, receipt("r1", "failed", 1, pc="failed"))
    ok, line = sr.gate("r1", REASON, state, True)
    assert (
        ok and line.startswith("RED-SYNC OVERRIDE") and "running at " + "c" * 12 in line
    )
    assert REASON in line
    ok, line = sr.gate("r0", REASON, state, True)
    assert not ok and "is not the red run" in line
    ok, line = sr.gate("r1", "too short", state, True)
    assert not ok and "--red-sync-reason needs" in line


@pytest.mark.parametrize("prior", [None, "ok", "failed"])
def test_an_active_red_rollout_cannot_supply_the_override_id(tmp_path, prior):
    state = seed(tmp_path)
    if prior:
        last = receipt("finished", prior, 0, **{**BASE_OK, "pc": prior})
        (state / "last.json").write_text(json.dumps(last))
    meta = _during_health()
    live = meta["rollout"]
    live.update(status="failed", error="shared push job failed")
    (state / "runner.json").write_text(json.dumps(meta))

    allowed, detail = sr.gate("", "", state, True)
    assert not allowed and live["run_id"] in detail and "--red-sync-run" not in detail
    assert not sr.gate(live["run_id"], REASON, state, True)[0]
    assert sr.gate("finished", REASON, state, True)[0] is (prior == "failed")

    # The runner can still hold the lock for advisory work after publication.
    (state / "last.json").write_text(json.dumps(live))
    assert sr.gate(live["run_id"], REASON, state, True)[0]


def test_the_override_does_not_pass_a_running_sync_after_a_green_verdict_or_no_receipt(
    tmp_path,
):
    for name, last in (
        ("green", receipt("r1", "ok", 1, mac="ok")),
        ("partial", receipt("r1", "partial", 1, mac="ok")),
    ):
        state = _running_state(tmp_path / name, last)
        ok, line = sr.gate("r1", REASON, state, True)
        assert not ok and "running" in line
    corrupt = _running_state(
        tmp_path / "corrupt", receipt("r1", "failed", 1, pc="failed")
    )
    (corrupt / "receipts" / "zz.json").write_text("{not json")
    ok, line = sr.gate("r1", REASON, corrupt, True)
    assert not ok and "running" in line
    empty = tmp_path / "none"
    (empty / "receipts").mkdir(parents=True)
    (empty / "runner.json").write_text(json.dumps({"pid": 1, "sha": "c" * 40}))
    ok, line = sr.gate("r1", REASON, empty, True)
    assert not ok and "running" in line


def test_non_main_receipts_are_ignored(tmp_path):
    state = seed(tmp_path, receipt("r1", "failed", 1, ref="wt/x", pc="failed"))
    assert kind(state) == "not-proven"


def test_no_state_or_no_receipt_is_printed_not_proven_never_silent(tmp_path):
    assert sr.verdict(tmp_path / "none", False)["kind"] == "not-proven"
    ok, line = sr.gate("", "", tmp_path / "none", False)
    assert not ok and "NOT PROVEN" in line


@pytest.mark.parametrize(
    ("last", "older"),
    [
        ("not json", []),
        ("[]", []),
        (json.dumps({"ref": "main", "run_id": "r"}), []),
        # an unrecognised status in an older main receipt fails closed too
        (None, [receipt("r1", "weird", 1, mac="ok"), receipt("r2", "ok", 2, mac="ok")]),
    ],
)
def test_unreadable_or_status_less_receipt_refuses(tmp_path, last, older):
    state = seed(tmp_path, *older, last=last)
    assert kind(state) == "unreadable"
    assert sr.gate("", "", state, False)[0] is False


def test_lead_flag_needs_the_current_red_run_and_a_real_reason(tmp_path):
    state = seed(tmp_path, receipt("r1", "failed", 1, pc="failed"))
    assert sr.gate("", "", state, False)[0] is False
    assert sr.gate("other", REASON, state, False)[0] is False
    assert sr.gate("r1", "too short", state, False)[0] is False
    ok, line = sr.gate("r1", REASON, state, False)
    assert ok and "RED-SYNC OVERRIDE" in line and "r1" in line and REASON in line


def test_the_owner_hears_the_second_failure_of_a_commit_once_and_the_recovery(tmp_path):
    red = receipt("r1", "failed", 1, pc="failed", mac="ok")
    log = tmp_path / "pc.log"
    log.write_text(
        "FAIL /some/path x\nFAIL mise-lock-fresh: boom token\nFAIL later: x\n"
    )
    rollout = {"status": "failed", "rc": 1, "failed_steps": ["pc:sync"]}
    red["targets"]["pc"].update(log=str(log), rollout=rollout)
    state = seed(tmp_path, red)
    sent: list[str] = []

    def send(text: str) -> str:
        sent.append(text)
        return "sent"

    green = receipt("r9", "ok", 9, **BASE_OK)
    assert sr.notify_red(red, state, send) == "first failure"
    assert sr.notify_red(green, state, send) == "nothing new"  # nobody was told
    seed_more = state / "receipts" / "r2.json"
    seed_more.write_text(json.dumps({**red, "run_id": "r2"}))
    assert sr.notify_red(red, state, lambda _: "not sent: x") == "not sent: x"
    assert sr.notify_red(red, state, send) == "sent"  # the undelivered one is retried
    assert sr.notify_red(red, state, send) == "nothing new"
    assert sent[0].endswith(
        "pc: step pc:sync rc=1, first FAIL in the log: mise-lock-fresh"
    )
    for quiet in (
        {**green, "explicit_targets": True},
        receipt("r3", "failed", 3, ref="wt/x", pc="failed"),
    ):
        assert sr.notify_red(quiet, state, send) == "not red"
    assert sr.notify_red(green, state, send) == "sent" and "good again" in sent[1]
    assert sr.notify_red(green, state, send) == "nothing new" and len(sent) == 2


def test_failures_before_a_good_sync_do_not_count(tmp_path):
    """A crash before the commit is known records sha "unknown", so two of them can be unrelated."""
    crash = {**receipt("r3", "failed", 3), "sha": "unknown", "error": "x"}
    old = {**crash, "run_id": "r1", "finished_unix_ns": 1}
    state = seed(tmp_path, old, receipt("r2", "ok", 2, **BASE_OK), crash)
    assert sr.notify_red(crash, state, lambda _: "sent") == "first failure"
    again = {**crash, "run_id": "r4", "finished_unix_ns": 4}
    (state / "receipts" / "r4.json").write_text(json.dumps(again))
    assert sr.notify_red(again, state, lambda _: "sent") == "sent"


def test_a_newer_failure_replaces_the_old_red_run(tmp_path):
    both = {**receipt("r2", "failed", 2, pc="failed"), "error": "discovery failed"}
    state = seed(tmp_path, receipt("r1", "failed", 1, mac="failed"), both)
    assert sr.verdict(state, False)["targets"] == ["pc", "<dispatcher>"]
    assert not sr.gate("r1", REASON, state, False)[0]


def test_a_receipt_that_cannot_be_ordered_is_unreadable(tmp_path):
    bad = {**receipt("r1", "failed", 1, pc="failed"), "finished_unix_ns": "soon"}
    assert kind(seed(tmp_path, bad)) == "unreadable"


def test_an_explicit_target_list_does_not_prove_discovery(tmp_path):
    crashed = {**receipt("r1", "failed", 1), "error": "discovery failed"}
    explicit = {**receipt("r2", "ok", 2, **BASE_OK), "explicit_targets": True}
    assert kind(seed(tmp_path, crashed, explicit)) == "red"


def test_only_the_rollout_verdict_gates_a_merge(tmp_path):
    """A health-red target (doctor failing in a busy guest) never blocks; a rollout-red one does."""
    green = receipt("r1", "ok", 1, **BASE_OK)
    green["targets"]["mac"].update(
        rc=0,
        rollout={"status": "ok", "rc": 0, "failed_steps": []},
        health={"status": "failed", "rc": 1, "failed_steps": ["env:doctor"]},
    )
    assert sr.gate("", "", seed(tmp_path / "a", green), False)[0]
    red = receipt("r2", "failed", 2, **BASE_OK)
    red["targets"]["vm"]["rollout"] = {
        "status": "failed",
        "rc": 1,
        "failed_steps": ["rollout-verify"],
    }
    red["targets"]["vm"]["status"] = "failed"
    v = sr.verdict(seed(tmp_path / "b", red), False)
    assert v["kind"] == "red" and v["targets"] == ["vm"]


def test_a_rollout_that_disagrees_with_status_is_never_proof(tmp_path):
    """A hand-edited or partial result whose nested rollout says ok under a failed status fails closed."""
    r = receipt("r3", "failed", 3, **BASE_OK)
    r["targets"]["mac"].update(
        status="failed", rollout={"status": "ok", "rc": 0, "failed_steps": []}
    )
    assert sr.failed_targets(r) == ["mac"]


def test_a_malformed_rollout_is_never_proof() -> None:
    for bad in (None, "ok", []):
        r = receipt("r4", "ok", 4, **BASE_OK)
        r["targets"]["mac"]["rollout"] = bad
        assert sr.failed_targets(r) == ["mac"]
