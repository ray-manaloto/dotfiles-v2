"""The red-sync merge gate (#939): the verdict, the lead-flag gate and the once-per-run notice."""

from __future__ import annotations

import json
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


@pytest.mark.parametrize("status", ["ok", "synced-unverified", "partial"])
def test_passing_statuses_pass(tmp_path, status):
    assert kind(seed(tmp_path, receipt("r1", status, 1, mac="ok"))) == "pass"


def test_failed_is_red_and_names_run_targets_rerun_and_revert(tmp_path):
    state = seed(tmp_path, receipt("r1", "failed", 1, mac="ok", ctr_pc="failed"))
    v = sr.verdict(state, False)
    text = sr.refusal(v)
    assert v["kind"] == "red" and v["targets"] == ["ctr_pc"]
    assert "run r1" in text and "sync:all --targets ctr_pc" in text
    assert "git revert -m 1" in text and "--red-sync-run r1" in text


BASE_OK = dict(mac="ok", pc="ok", **{"ctr-pc": "ok", "ctr-mac": "ok", "vm": "ok"})


@pytest.mark.parametrize(
    ("receipts", "expected"),
    [
        # a hold set after the failure, or a skipped run, never clears a red run
        ([receipt("r1", "failed", 1, pc="failed", mac="ok")], "red"),
        ([receipt("r1", "failed", 1, pc="failed"), receipt("r2", "skipped", 2)], "red"),
        # a run that held the target, or a re-run that passes it, is not red
        ([receipt("r1", "ok", 1, pc="held", mac="ok")], "pass"),
        (
            [receipt("r1", "failed", 1, pc="failed"), receipt("r2", "ok", 2, pc="ok")],
            "pass",
        ),
    ],
)
def test_red_and_green_scenarios(tmp_path, receipts, expected):
    assert kind(seed(tmp_path, *receipts)) == expected


def test_rerun_of_other_targets_does_not_clear_the_failed_one(tmp_path):
    state = seed(
        tmp_path,
        receipt("r1", "failed", 1, pc="failed", mac="ok"),
        receipt("r2", "ok", 2, mac="ok"),
    )
    v = sr.verdict(state, False)
    assert v["kind"] == "red" and v["targets"] == ["pc"] and v["run_id"] == "r1"


def test_a_project_guest_failure_is_cleared_only_by_that_guest(tmp_path):
    failed = receipt("r1", "failed", 1, **{"proj-x": "failed"})
    full = receipt("r2", "ok", 2, **BASE_OK)
    assert kind(seed(tmp_path, failed, full)) == "red"
    again = receipt("r3", "ok", 3, **{"proj-x": "ok"})
    assert kind(seed(tmp_path / "b", failed, full, again)) == "pass"


def test_a_dispatcher_failure_is_cleared_only_by_a_full_run(tmp_path):
    crashed = {**receipt("r1", "failed", 1), "error": "runner crashed"}
    assert kind(seed(tmp_path, crashed, receipt("r2", "ok", 2, mac="ok"))) == "red"
    assert (
        kind(seed(tmp_path / "b", crashed, receipt("r2", "ok", 2, **BASE_OK))) == "pass"
    )


def test_a_receipt_without_ref_is_damaged_state_not_absent(tmp_path):
    assert kind(seed(tmp_path, last="{}")) == "unreadable"


def test_a_corrupt_receipt_file_refuses_instead_of_being_skipped(tmp_path):
    state = seed(tmp_path, receipt("r1", "ok", 1, mac="ok"))
    (state / "receipts" / "r0.json").write_text("{")
    assert kind(state) == "unreadable"


def test_a_running_sync_refuses_whatever_the_last_receipt_says_and_no_flag_overrides(
    tmp_path,
):
    for last in (
        receipt("r1", "ok", 1, mac="ok"),
        receipt("r1", "failed", 1, pc="failed"),
    ):
        state = seed(tmp_path / last["status"], last)
        (state / "runner.json").write_text(json.dumps({"pid": 1, "sha": "c" * 40}))
        ok, line = sr.gate("r1", REASON, state, True)
        assert not ok and "running" in line and "c" * 12 in line


def test_non_main_receipts_are_ignored(tmp_path):
    state = seed(tmp_path, receipt("r1", "failed", 1, ref="wt/x", pc="failed"))
    assert kind(state) == "not-proven"


def test_no_state_or_no_receipt_is_printed_not_proven_never_silent(tmp_path):
    assert sr.verdict(tmp_path / "none", False)["kind"] == "not-proven"
    ok, line = sr.gate("", "", tmp_path / "none", False)
    assert ok and "NOT PROVEN" in line


@pytest.mark.parametrize(
    ("last", "older"),
    [
        ("not json", []),
        ("[]", []),
        (json.dumps({"ref": "main", "run_id": "r"}), []),
        # an unrecognised status in an older main receipt fails closed too
        (None, [receipt("r1", "weird", 1, mac="ok"), receipt("r2", "ok", 2, mac="ok")]),
        # a full archive with no default-target run in it cannot prove nothing older failed
        (
            None,
            [
                {**receipt(f"r{i}", "ok", i, mac="ok"), "explicit_targets": True}
                for i in range(1, 31)
            ],
        ),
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


def test_notice_goes_out_once_per_red_run(tmp_path):
    state = seed(tmp_path)
    sent: list[str] = []
    red = receipt("r1", "failed", 1, pc="failed", mac="ok")
    log = tmp_path / "pc.log"
    log.write_text("PASS a\nFAIL mise-lock-fresh: boom\n")
    red["targets"]["pc"]["log"] = str(log)
    assert sr.notify_red(red, state, lambda p: sent.append(p) or "sent") == "sent"
    assert (
        sr.notify_red(red, state, lambda p: sent.append(p) or "sent")
        == "already notified"
    )
    assert len(sent) == 1
    body = Path(sent[0]).read_text()
    assert "r1" in body and "pc (rc=1)" in body and "FAIL mise-lock-fresh" in body
    assert "sync:all --targets pc" in body
    # ok, held-only and non-main runs never page
    for quiet in (
        receipt("r2", "ok", 2),
        receipt("r3", "failed", 3, ref="wt/x", pc="failed"),
    ):
        assert sr.notify_red(quiet, state, lambda p: "sent") == "not red"


def test_a_notice_that_did_not_get_through_is_retried(tmp_path):
    state = seed(tmp_path)
    red = receipt("r1", "failed", 1, pc="failed")
    assert (
        sr.notify_red(red, state, lambda p: "not sent: no lead tab")
        == "not sent: no lead tab"
    )
    assert sr.notify_red(red, state, lambda p: "sent") == "sent"


def test_a_newer_failure_still_credits_its_ok_targets(tmp_path):
    state = seed(
        tmp_path,
        receipt("r1", "failed", 1, mac="failed"),
        receipt("r2", "failed", 2, mac="ok", **{"ctr-pc": "failed"}),
        receipt("r3", "ok", 3, **{"ctr-pc": "ok"}),
    )
    assert kind(state) == "pass"


def test_a_target_failure_does_not_hide_a_dispatcher_error(tmp_path):
    both = {**receipt("r1", "failed", 1, pc="failed"), "error": "discovery failed"}
    again = receipt("r2", "ok", 2, pc="ok")
    assert sr.verdict(seed(tmp_path, both, again), False)["targets"] == ["<dispatcher>"]


def test_a_receipt_that_cannot_be_ordered_is_unreadable(tmp_path):
    bad = {**receipt("r1", "failed", 1, pc="failed"), "finished_unix_ns": "soon"}
    assert kind(seed(tmp_path, bad)) == "unreadable"


def test_an_explicit_target_list_does_not_prove_discovery(tmp_path):
    crashed = {**receipt("r1", "failed", 1), "error": "discovery failed"}
    explicit = {**receipt("r2", "ok", 2, **BASE_OK), "explicit_targets": True}
    assert kind(seed(tmp_path, crashed, explicit)) == "red"


def test_a_failed_notice_write_releases_the_marker(tmp_path):
    state = seed(tmp_path)
    (state / "notified" / "r1.md").mkdir(
        parents=True
    )  # the notice file cannot be written
    out = sr.notify_red(
        receipt("r1", "failed", 1, pc="failed"), state, lambda p: "sent"
    )
    assert out.startswith("not sent") and not (state / "notified" / "r1.json").exists()
