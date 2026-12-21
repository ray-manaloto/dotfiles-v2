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
    assert "mise run sync:all`" in body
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


def test_a_failed_notice_write_releases_the_marker(tmp_path):
    state = seed(tmp_path)
    (state / "notified" / "r1.md").mkdir(
        parents=True
    )  # the notice file cannot be written
    out = sr.notify_red(
        receipt("r1", "failed", 1, pc="failed"), state, lambda p: "sent"
    )
    assert out.startswith("not sent") and not (state / "notified" / "r1.json").exists()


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
