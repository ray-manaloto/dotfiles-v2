"""Stuck work: what is flagged, what waits, and what stays unknown (#1825)."""

import json
import os
import subprocess
from datetime import UTC, datetime

import pytest

from dotfiles_py.generated.fleet_stuck_schema import StuckRecord, StuckRun
from fleet import stuck, stuck_deliver, stuck_read

NOW = int(datetime(2026, 12, 30, 18, tzinfo=UTC).timestamp()) * 10**9
PR_HEAD, MAC_HEAD, OTHER = "a" * 40, "b" * 40, "c" * 40


def entry(**changes):
    return {
        "branch": "wt/nightly",
        "head": MAC_HEAD,
        "status": "local-only",
        "local_only": 5,
        "age_days": 9.8,
    } | changes


def pull(**changes):
    commit = {
        "committedDate": "2026-12-19T14:39:49Z",
        "statusCheckRollup": {"state": "SUCCESS"},
    }
    return {
        "number": 1031,
        "headRefName": "wt/nightly",
        "headRefOid": PR_HEAD,
        "isDraft": False,
        "isCrossRepository": False,
        "commits": {"nodes": [{"commit": commit}]},
    } | changes


def known(*prs, date="2026-12-20T09:00:00Z"):
    """A commit on GitHub, newer than the pull request's unless *date* says otherwise."""
    nodes = [{"number": number, "state": state} for number, state in prs]
    return {"committedDate": date, "associatedPullRequests": {"nodes": nodes}}


def classify(copies, prs=(), present=(), records=()):
    decided = {(r.project, r.head): r for r in records}
    return stuck.classify("demo", copies, list(prs), dict(present), decided, NOW)


def test_newer_copy_of_an_open_pull_request_is_flagged():
    """#1031 on 30 December: green on GitHub since the 19th, five commits only on the Mac."""
    copies = [("mac:/repo", e) for e in stuck.candidates([entry()])]
    (case,) = classify(copies, [pull()])
    assert (case.kind, case.pr, case.head) == ("PR-BEHIND", 1031, MAC_HEAD)
    assert case.waiting is None
    assert "5 commit(s)" in case.detail


def test_newer_commit_that_only_another_pull_request_has():
    """The lower pull request of a stack still shows its old version as green."""
    copies = [("mac:/repo", entry())]
    upper, own = (1032, "OPEN"), (1031, "OPEN")
    (case,) = classify(copies, [pull()], present={MAC_HEAD: known(upper)})
    assert (case.kind, case.pr) == ("PR-BEHIND", 1031)
    assert "#1032" in case.detail
    # After a rebase of the lower one, the upper one still has the old version.
    replaced = known(upper, date="2026-12-18T09:00:00Z")
    for settled in (known(upper, own), known((1032, "MERGED")), replaced):
        (case,) = classify(copies, [pull()], present={MAC_HEAD: settled})
        assert case.kind == "PR-IDLE"


def test_finished_or_fresh_branches_are_no_candidates():
    behind = entry(branch="main", status="behind", local_only=0)
    rows = [entry(status="squash-merged"), entry(age_days=0.5), behind]
    assert stuck.candidates(rows) == []


def test_unpublished_work_is_one_case_per_commit():
    copies = [("mac:/repo", entry()), ("pc:/repo", entry())]
    (case,) = classify(copies)
    assert (case.kind, case.places) == ("UNPUBLISHED", ["mac:/repo", "pc:/repo"])
    # A pull request has the commit although this checkout never fetched it.
    assert classify(copies, present={MAC_HEAD: known((1031, "OPEN"))}) == []
    # A stranger's fork can use the same branch name.
    (case,) = classify(copies, [pull(isCrossRepository=True, isDraft=True)])
    assert (case.kind, case.pr) == ("UNPUBLISHED", None)


def test_a_pushed_commit_without_a_pull_request_is_flagged():
    """An old fetch still says "pushed" after GitHub deleted the branch."""
    copies = [
        ("mac:/repo", e)
        for e in stuck.candidates([entry(status="pushed", local_only=0)])
    ]
    assert classify(copies, present={MAC_HEAD: known()})[0].kind == "NO-PR"
    # After a force-push the machine has the old version, not a newer one.
    replaced = known(date="2026-12-18T09:00:00Z")
    cases = classify(copies, [pull()], present={MAC_HEAD: replaced})
    assert [(c.kind, c.pr) for c in cases] == [("NO-PR", None), ("PR-IDLE", 1031)]
    # Somebody uploaded the newer version as a backup, under another name.
    (case,) = classify(copies, [pull()], present={MAC_HEAD: known()})
    assert (case.kind, case.pr) == ("PR-BEHIND", 1031)
    (case,) = classify(copies)
    assert (case.kind, case.detail[:4]) == ("UNPUBLISHED", "some")


def test_green_pull_request_that_nobody_merges():
    (case,) = classify([], [pull()])
    assert (case.kind, case.places) == ("PR-IDLE", [])
    red = {"committedDate": "2026-12-19T14:39:49Z", "statusCheckRollup": None}
    assert classify([], [pull(isDraft=True)]) == []
    assert classify([], [pull(isCrossRepository=True)]) == []
    copies = [(p, entry(head=PR_HEAD)) for p in ("mac:/repo", "pc:/repo")]
    present = {PR_HEAD: known((1031, "OPEN"), date="2026-12-19T14:39:49Z")}
    (case,) = classify(copies, [pull()], present=present)
    assert (case.kind, case.places) == ("PR-IDLE", ["mac:/repo", "pc:/repo"])
    assert classify([], [pull(commits={"nodes": [{"commit": red}]})]) == []


def test_a_record_covers_one_commit_until_its_time():
    def waiting(**changes):
        fields = {"project": "demo", "head": MAC_HEAD, "reason": "stopped"} | changes
        copies = [("mac:/repo", entry())]
        return classify(copies, records=[StuckRecord(**fields)])[0].waiting

    assert waiting() == waiting(until_unix_ns=NOW + 1) == "stopped"
    assert waiting(until_unix_ns=NOW) is None
    assert waiting(head=OTHER) is None
    # The settled copy does not settle the pull request on GitHub.
    record = StuckRecord(project="demo", head=MAC_HEAD, reason="dropped")
    cases = classify([("mac:/repo", entry())], [pull()], records=[record])
    assert [(c.kind, c.waiting) for c in cases] == [
        ("PR-BEHIND", "dropped"),
        ("PR-IDLE", None),
    ]


def test_unreadable_sources_are_unknown(monkeypatch, tmp_path):
    rows = [{"path": "/broken", "project": "shipkit", "entries": None}]
    answers = {"mac": rows, "vm": None, "pc": []}
    monkeypatch.setattr(stuck, "machines", lambda unknown: list(answers))
    monkeypatch.setattr(
        stuck, "read_machine", lambda name, active: (name, answers[name])
    )
    monkeypatch.setattr(stuck, "RECORDS", tmp_path / "none")
    monkeypatch.setattr(stuck, "REGISTRY", tmp_path / "guests.json")
    stuck.REGISTRY.write_text('[{"guest": "proj-shipkit"}, {"guest": "proj-skills"}]')

    def github(project, heads):
        if project == "skills":
            raise OSError
        return [], {}

    monkeypatch.setattr(stuck, "github", github)
    result = stuck.report()
    assert result.unknown == ["mac:/broken", "vm", "pc", "GitHub skills"]
    assert result.returns[0].code == "RET_PARTIAL"


@pytest.mark.parametrize(
    ("source", "is_silent"),
    [
        ("pc/proj-demo", True),
        ("pc/proj-demo:/workspace/demo", True),
        ("pc/proj-demo:/workspace", True),
        ("pc guests", True),
        ("pc/proj-demo:/work", False),
        ("pc", False),
        ("mac guests", False),
        ("GitHub demo", False),
    ],
)
def test_which_unknown_source_covers_a_copy(source, is_silent):
    assert stuck.silent("pc/proj-demo:/workspace/demo", [source]) is is_silent


def test_copies_on_a_silent_machine_still_count(monkeypatch, tmp_path):
    empty = {"path": "/repo", "project": "demo", "entries": []}
    answers = {"mac": [empty], "guest": [empty | {"entries": [entry()]}]}
    present, memory = {}, []
    monkeypatch.setattr(stuck, "machines", lambda unknown: list(answers))
    monkeypatch.setattr(
        stuck, "read_machine", lambda name, active: (name, answers[name])
    )
    monkeypatch.setattr(stuck, "github", lambda project, heads: ([pull()], present))
    monkeypatch.setattr(stuck, "RECORDS", tmp_path)
    monkeypatch.setattr(stuck, "REGISTRY", tmp_path / "guests")
    stuck.REGISTRY.write_text('[{"guest": "proj-demo"}]')

    def found():
        """Each run knows only what the one before has kept."""
        result = stuck.report(memory)
        memory[:] = result.copies
        return [(c.kind, c.places, c.waiting) for c in result.cases]

    behind = [("PR-BEHIND", ["guest:/repo"], None)]
    idle = [("PR-IDLE", [], None)]
    assert found() == behind
    answers["guest"] = None
    # The old version on GitHub must not look ready to merge.
    assert found() == found() == behind
    # GitHub's answer counts for this copy too, but only while it holds.
    present[MAC_HEAD] = known((1031, "OPEN"))
    assert found() == idle
    present.clear()
    assert found() == behind
    # So does a decision, until its time is over.
    record = {"project": "demo", "head": MAC_HEAD, "reason": "dropped"}
    (tmp_path / "a.json").write_text(json.dumps([record]))
    assert found()[0] == ("PR-BEHIND", ["guest:/repo"], "dropped")
    (tmp_path / "a.json").write_text(json.dumps([record | {"until_unix_ns": 1}]))
    assert found() == behind
    # The machine answers and the copy is gone, also for the next silence.
    answers["guest"] = [empty]
    assert found() == idle
    answers["guest"] = None
    assert found() == idle


def test_a_removed_guest_still_holds_its_work_until_it_is_settled(
    monkeypatch, tmp_path, capsys
):
    """container:down keeps the volume with the checkout."""
    present, state = {}, tmp_path / "run.json"
    monkeypatch.setattr(stuck, "machines", lambda unknown: [])
    monkeypatch.setattr(stuck, "github", lambda project, heads: ([pull()], present))
    monkeypatch.setattr(stuck, "RECORDS", tmp_path / "records")
    monkeypatch.setattr(stuck, "REGISTRY", tmp_path / "guests")
    monkeypatch.setattr(stuck_deliver, "STATE", state)
    monkeypatch.setattr(
        stuck.core, "detect_local_host", lambda _: stuck.core.FleetHost.MAC
    )
    stuck.REGISTRY.write_text('[{"guest": "proj-demo"}]')
    place = "pc/proj-demo:/repo"
    copy = {"project": "demo", "place": place, "branch": "wt/nightly", "head": MAC_HEAD}
    run = StuckRun.model_validate({"timestamp_unix_ns": 1, "copies": [copy]})
    state.write_text(run.model_dump_json())
    # The report for a person knows the copy too, and does not change the state.
    assert stuck.main() == 1
    shown = json.loads(capsys.readouterr().out)
    assert [(c["kind"], c["places"]) for c in shown["cases"]] == [
        ("PR-BEHIND", [place])
    ]
    assert shown["unknown"] == ["pc/proj-demo"]
    assert state.read_text() == run.model_dump_json()
    # Work that is given up for good needs no guest any more, and merged work neither.
    record = {"project": "demo", "head": MAC_HEAD, "reason": "dropped"}
    stuck.RECORDS.mkdir()
    for until, unknown in ((NOW * 2, ["pc/proj-demo"]), (None, [])):
        decided = json.dumps([record | {"until_unix_ns": until}])
        (stuck.RECORDS / "a.json").write_text(decided)
        assert stuck.report(run.copies).unknown == unknown
    (stuck.RECORDS / "a.json").unlink()
    present[MAC_HEAD] = known((1031, "MERGED"))
    result = stuck.report(run.copies)
    assert (result.copies, stuck.report(result.copies).unknown) == ([], [])


def test_reader_audits_only_our_main_checkouts(tmp_path, monkeypatch):
    def git(*args):
        subprocess.run(["git", *args], check=True, capture_output=True)

    ours, foreign = tmp_path / "group/ours", tmp_path / "foreign"
    for path, owner in ((ours, "ray-manaloto"), (foreign, "someone")):
        git("init", "-q", str(path))
        git("-C", str(path), "remote", "add", "origin", f"git@github.com:{owner}/x.git")
    (tmp_path / "linked").mkdir()
    (tmp_path / "linked/.git").write_text("gitdir: elsewhere\n")
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache/.git").touch()
    git("init", "-q", f"--separate-git-dir={tmp_path}/.store", str(tmp_path / "apart"))
    git("-C", str(ours), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "commit", "-q", "--allow-empty", "-m", "x")  # fmt: skip
    git("-C", str(ours), "worktree", "add", "-q", str(tmp_path / "worktree"))
    (tmp_path / "leftover/.git").mkdir(parents=True)
    closed = tmp_path / "closed"
    closed.mkdir(mode=0)
    found = set(stuck_read.checkouts(str(tmp_path)))
    assert found == {str(ours), str(foreign), str(closed), str(tmp_path / "apart")}
    assert stuck_read.audit(str(closed), ["x"])["entries"] is None
    closed.rmdir()
    # Its Git directory cannot be reached, so nobody knows what it holds.
    (tmp_path / "vault").mkdir()
    (tmp_path / ".store").rename(tmp_path / "vault/store")
    (tmp_path / "apart/.git").write_text(f"gitdir: {tmp_path}/vault/store\n")
    (tmp_path / "vault").chmod(0)
    assert stuck_read.separate(str(tmp_path / "apart"))
    (tmp_path / "vault").chmod(0o700)

    tool = tmp_path / "bin/shipkit"
    tool.parent.mkdir()
    payload = json.dumps({"ok": True, "data": {"entries": [entry(dirty=True)]}})
    tool.write_text(f"#!/bin/sh\necho '{payload}'\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}:/usr/bin:/bin")
    assert stuck_read.audit(str(foreign), ["x"]) is None
    assert stuck_read.audit(str(ours), ["y"]) is None
    with monkeypatch.context() as other_user:
        other_user.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
        # A CI runner trusts every folder in its own git settings.
        other_user.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        other_user.setenv("GIT_CONFIG_NOSYSTEM", "1")
        assert stuck_read.audit(str(ours), ["x"])["entries"] is None
    assert stuck_read.audit(str(ours), ["x"])["entries"] == [entry()]
    tool.write_text(
        "#!/bin/sh\necho '" + payload.replace("local_only", "renamed") + "'\n"
    )
    assert stuck_read.audit(str(ours), ["x"])["entries"] is None
    tool.write_text("#!/bin/sh\nexit 1\n")
    assert stuck_read.audit(str(ours), ["x"])["entries"] is None
