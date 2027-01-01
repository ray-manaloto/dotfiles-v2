"""pr:finish --guest: the guest reader's parsing and refusals, and the whole flow against a fake transport.

The fake transport is a stub `mise` that answers `vm:shell` by running the piped script with `sh -s` inside a real
"guest" repository (the fixture's main checkout plus its `wt/fixture` worktree), so every guest read in the product
code runs for real; only `gh` and `mise` are stubs. The Mac side is a clone of the guest's main on `main`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from tasks_py_loader import load_module
from test_pr_finish import (
    NO_NEW,
    env_for,
    git,
    make_fx,
    pf,
    queue_facts,
    seed_review_receipt,
)

gm = load_module("pr_finish_guest")


# ------------------------------------------------------------------ pure parsing


@pytest.mark.parametrize(
    ("url", "repo"),
    [
        ("https://github.com/Ray-Manaloto/dotfiles-v2.git", "ray-manaloto/dotfiles-v2"),
        ("https://github.com/o/r", "o/r"),
        ("git@github.com:o/r.git", "o/r"),
        ("ssh://git@github.com/o/r.git", "o/r"),
        ("https://example.com/o/r.git", ""),
        ("https://github.com/o/r/extra.git", ""),
        ("fatal: No such remote 'origin'", ""),
    ],
)
def test_repo_from_url(url, repo):
    assert gm.repo_from_url(url) == repo


def test_sections_ignore_noise_and_require_the_end_marker():
    ok = "login banner\n@@n@@ a\nx\n@@n@@ b\n\n@@n@@ end\n"
    assert gm.parse_sections(ok, "n") == {"a": "x", "b": "", "end": ""}
    for bad in ("@@n@@ a\nx\n", "@@n@@ a\n@@n@@ a\n@@n@@ end\n", "@@other@@ end\n"):
        with pytest.raises(gm.GuestError):
            gm.parse_sections(bad, "n")


def test_worktree_porcelain_and_plan_id(tmp_path):
    text = (
        "worktree /a\nHEAD 1\nbranch refs/heads/main\n\nworktree /b\nHEAD 2\ndetached\n"
    )
    assert [e.get("branch") for e in gm.parse_worktrees(text)] == [
        "refs/heads/main",
        None,
    ]
    local = tmp_path / "mise.local.toml"
    for pin in ("2026-x", "_plan.1"):
        text = f'[env]\nPLAN_ID = "{pin}"\n'
        local.write_text(text)
        assert gm.local_plan_id(text) == pf.resolve_plan_id(str(tmp_path)) == pin
    for bad in (
        "",
        "[env]\n",
        '[env]\nPLAN_ID = "../x"\n',
        '[env]\nPLAN_ID = " 2026-x"\n',
        '[env]\nPLAN_ID = "2026-x "\n',
        '[env]\nPLAN_ID = "2026-x\\n"\n',
        'env = "2026-x"\n',
        "not toml [",
    ):
        local.write_text(bad)
        with pytest.raises(pf.Fail):
            pf.resolve_plan_id(str(tmp_path))
        with pytest.raises(gm.GuestError):
            gm.local_plan_id(bad)


def test_transport_names_follow_the_lockstep_targets():
    assert gm.transport_args("vm")[1] == "vm:shell"
    assert gm.transport_args("ctr-mac")[:5] == [
        "-q",
        "container:shell",
        "--target",
        "mac",
        "-p",
    ]
    # a project guest is entered through the project container of exactly the repository its name designates
    assert gm.transport_args("proj-knowledge-base-v2")[2:] == [
        "--target",
        "pc",
        "-p",
        "ray-manaloto/knowledge-base-v2",
        "bash -s",
    ]
    with pytest.raises(gm.GuestError, match="project guest of ray-manaloto/skills"):
        gm.Guest("proj-skills", Path("/x"), "ray-manaloto/shipkit")
    for bad in (
        "pc",
        "mac",
        "proj-dotfiles-v2",
        "proj-",
        "proj-X",
        "proj-a;b",
        "vm; x",
        "",
    ):
        with pytest.raises(gm.GuestError):
            gm.transport_args(bad)


# ------------------------------------------------------------------ the flow against a fake transport


def red_doctor(check: str) -> str:
    return f"echo 'FAIL {check}: x'; echo '{pf.LAND_ONLY_DOCTOR_RED}' >&2; exit 1;"


def guest_fx(tmp_path: Path):
    f = make_fx(tmp_path)
    guest_main = f.main
    git(guest_main, "update-ref", "refs/remotes/origin/main", "HEAD")
    (f.wt / "mise.local.toml").write_text('[env]\nPLAN_ID = "PID"\n')
    mac = tmp_path / "mac"
    subprocess.run(["git", "clone", "-q", str(guest_main), str(mac)], check=True)
    (mac / "tasks/pr").mkdir(parents=True)
    (mac / "tasks/pr/land-after").write_text(
        f'#!/bin/sh\necho "land-after $*" >> "{f.calls}"\n'
        f'[ ! -e "{f.fx}/red-host" ] || {{ {red_doctor("host-red")} }}\n'
    )
    (mac / "tasks/pr/land-dotfiles").write_text(
        f'#!/bin/sh\necho "land-dotfiles $*" >> "{f.calls}"\n'
    )
    (mac / ".git/info/exclude").write_text("tasks/\n")
    # origin is the repository's URL; a git wrapper redirects only the fetch to the guest's main checkout
    git(mac, "remote", "set-url", "origin", "https://github.com/o/r.git")
    real_git = shutil.which("git")
    wrapper = Path(f.bin / "git")
    wrapper.write_text(
        f'#!/bin/sh\ncase " $* " in *" fetch "*) exec {real_git} -c url.{guest_main}.insteadOf=https://github.com/o/r.git "$@" ;; esac\nexec {real_git} "$@"\n'
    )
    wrapper.chmod(0o755)
    gh = Path(f.bin / "gh")
    gh.write_text(
        gh.read_text().replace(
            '"repo view"*)',
            f'"auth status"*) [ ! -e "{f.fx}/no-gh-auth" ] || exit 1 ;;\n  "repo view"*)',
            1,
        )
    )
    stub = Path(f.bin / "mise")
    stub.write_text(
        f"""#!/bin/sh
echo "mise $*" >> '{f.calls}'
case "$*" in
  *vm:shell*)
    [ ! -e '{f.fx}/transport-fail' ] || {{ echo "tart: VM is not running" >&2; exit 1; }}
    cd '{guest_main}' && exec sh -s ;;
  *"exec -- gh auth status"*) [ ! -e '{f.fx}/no-gh-auth' ] || exit 1 ;;
  "tasks ls"*)
    for t in pr:land learn:record-review learn:propose learn:mark; do
      [ -e '{f.fx}'/"no-$t" ] || echo "$t  a task"
    done ;;
  "which shipkit") [ ! -e '{f.fx}/no-shipkit' ] || exit 1; echo /bin/shipkit ;;
  *learn:propose*) echo '{{"proposal_id": "prop-fixture1"}}' ;;
  *learn:record-review*)
    echo "env ignored=$MISE_IGNORED_CONFIG_PATHS caller=$DOTFILES_CALLER_DIR" >> '{f.calls}'
    [ ! -e '{f.fx}/dirty-after-record' ] || echo late > '{f.wt}/late.txt'
    [ ! -e '{f.fx}/switch-after-record' ] || git -C '{f.wt}' checkout -q -b other
    mkdir -p "$XDG_STATE_HOME/agy-learn"
    echo '{{"plan_id": "PID", "worktree_slug": "fixture", "outcome": "no_new_proposals", "timestamp_unix_ns": 4102444800000000000}}' >> "$XDG_STATE_HOME/agy-learn/reviews.jsonl" ;;
  *pr:land*)
    git -C '{guest_main}' worktree remove --force "$PWD" && git -C '{guest_main}' branch -D wt/fixture >/dev/null
    [ ! -e '{f.fx}/red-guest' ] || {{ {red_doctor("guest-red")} }} ;;
esac
"""
    )
    stub.chmod(0o755)
    return f, mac


def guest_finish(f, mac, *extra, sha="", env=None):
    argv = ["--guest", "vm", *extra]
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(Path(__file__).resolve().parents[1] / "tasks/py/pr_finish.py"),
            "--pr",
            "9",
            "--sha",
            sha or f.sha,
            *argv,
        ],
        cwd=mac,
        env=env or env_for(f, PLAN_ID="LEAD-OWN"),
        capture_output=True,
        text=True,
    )


def test_guest_finish_checks_receipts_against_the_stack_parent(tmp_path):
    f, mac = guest_fx(tmp_path)
    (f.wt / "work.py").write_text("reviewed = True\n")
    git(f.wt, "add", "work.py")
    git(f.wt, "commit", "-qm", "reviewed change")
    source = git(f.wt, "rev-parse", "HEAD")
    seed_review_receipt(f.main, f.wt, source)
    (f.main / "notes.txt").write_text("main advanced\n")
    git(f.main, "add", "notes.txt")
    git(f.main, "commit", "-qm", "main moved")
    for ref in ("main", "wt/parent"):
        git(f.main, "update-ref", f"refs/remotes/origin/{ref}", "HEAD")
    git(f.wt, "merge", "-qm", "merge main", "origin/main")
    f.sha = git(f.wt, "rev-parse", "HEAD")
    (f.fx / "main-shipkit.toml").write_text('[ship]\nrequired_checks = ["CI"]\n')
    view = json.loads((f.fx / "view.json").read_text())
    for base in ("main", "wt/parent"):
        f.put("view.json", dict(view, baseRefName=base, headRefOid=f.sha))
        f.put(
            "premerge.json",
            {"state": "open", "base": {"ref": base}, "head": {"sha": f.sha}},
        )
        result = guest_finish(f, mac, *NO_NEW, "--dry-run", "--base", base)
        assert result.returncode == 0, result.stderr
        assert ("record Stage 1" in result.stdout + result.stderr) == (base != "main")
    assert "gh pr merge" not in f.log()


def test_guest_dry_run_reads_the_guest_and_changes_nothing(tmp_path):
    f, mac = guest_fx(tmp_path)
    r = guest_finish(f, mac, *NO_NEW, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "would run in guest vm: mise run learn:record-review" in r.stdout
    assert "--plan-id PID" in r.stdout  # the guest's pin, never the lead's PLAN_ID
    assert "would run in guest vm: mise run pr:land --pr 9" in r.stdout
    assert f"git -C {mac} -c core.hooksPath=/dev/null merge --ff-only" in r.stdout
    log = f.log()
    assert "pr merge" not in log and "learn:record-review" not in log.replace(
        "vm:shell", ""
    )
    assert not (f.state / "agy-learn/reviews.jsonl").exists()
    assert (f.wt / ".planning/PID/task_plan.md").exists()


def test_watcher_excludes_guest_finish_on_the_shared_checkout(tmp_path):
    f, mac = guest_fx(tmp_path)
    with pf.land_claim(mac, 42, watcher=True):
        result = guest_finish(f, mac, *NO_NEW)
    assert result.returncode == 12 and "already claimed main" in result.stderr
    assert not f.log() and f.wt.exists()


def local_project(tmp_path, monkeypatch):
    f, _ = guest_fx(tmp_path)
    repo = "ray-manaloto/skills"
    git(f.main, "remote", "set-url", "origin", f"https://github.com/{repo}.git")
    f.put("repo.json", {"nameWithOwner": repo, "isPrivate": True})
    registration = tmp_path / "repo"
    registration.write_text(repo + "\n")
    monkeypatch.setattr(pf, "PROJECT_ROOT", f.main)
    monkeypatch.setattr(pf, "PROJECT_REGISTRATION", registration)
    monkeypatch.chdir(f.wt)
    env = env_for(f)
    for name in ("PATH", "PLAN_ID", "HK", "XDG_STATE_HOME", "PR_FINISH_RETRY_DELAY_S"):
        monkeypatch.setenv(name, env[name])
    monkeypatch.setenv("MISE_IGNORED_CONFIG_PATHS", str(f.wt))
    return f


def test_local_project_finishes_with_project_checks_and_land(tmp_path, monkeypatch):
    f = local_project(tmp_path, monkeypatch)
    # A dotfiles handoff with the same PR number belongs to a different repo.
    journal = f.state / "dotfiles-v2/land/9.json"
    journal.parent.mkdir(parents=True)
    journal.write_text('{"pr": 9, "status": "running"}')
    gh = f.bin / "gh"
    gh.write_text(
        gh.read_text().replace(
            '  "pr checks"*)',
            '  "pr checks"*--required) echo "no required checks reported" >&2; exit 1 ;;\n  "pr checks"*)',
        )
    )
    (f.fx / "main-shipkit.toml").write_text('[ship]\nrequired_checks = ["CI"]\n')
    assert pf.main(["--pr", "9", "--sha", f.sha, *NO_NEW]) == 0
    assert journal.read_text() == '{"pr": 9, "status": "running"}'
    log = f.log()
    assert "container:shell" not in log and "land-dotfiles" not in log
    assert "contents/.shipkit.toml?ref=main" in log
    assert (
        log.index("gh pr merge 9")
        < log.index("run learn:record-review")
        < log.index("mise run pr:land")
    )
    assert not f.wt.exists()


def test_local_project_binds_registration_and_caller(tmp_path, monkeypatch, capsys):
    f = local_project(tmp_path, monkeypatch)
    args = ["--pr", "9", "--sha", f.sha, *NO_NEW]
    assert pf.main([*args, "--repo", "ray-manaloto/other"]) == 1
    assert "not --repo" in capsys.readouterr().err
    git(
        f.main,
        "remote",
        "set-url",
        "origin",
        "https://github.com/ray-manaloto/other.git",
    )
    assert pf.main(args) == 1
    assert "refusing a foreign checkout" in capsys.readouterr().err
    git(
        f.main,
        "remote",
        "set-url",
        "origin",
        "https://github.com/ray-manaloto/skills.git",
    )
    monkeypatch.chdir(f.main)
    assert pf.main(args) == 1
    assert "worktree" in capsys.readouterr().err
    pf.PROJECT_REGISTRATION.write_text("ray-manaloto/dotfiles-v2\n")
    assert pf.main(args) == 1
    assert "invalid project App lease registration" in capsys.readouterr().err
    pf.PROJECT_REGISTRATION.unlink()
    assert pf.main(args) == 1
    assert (
        "missing or invalid project App lease registration" in capsys.readouterr().err
    )
    assert "pr merge" not in f.log()


def test_guest_real_run_merges_then_records_and_lands_in_the_guest_then_the_main_checkout(
    tmp_path,
):
    f, mac = guest_fx(tmp_path)
    r = guest_finish(f, mac, *NO_NEW)
    assert r.returncode == 0, r.stdout + r.stderr
    log = f.log()
    order = [
        log.index(m)
        for m in (
            "gh pr merge 9",
            f"mise -C {f.main} run learn:record-review",
            f"mise -C {f.main} run pr:land",
            "land-dotfiles --apply",
            "land-after",
        )
    ]
    assert order == sorted(order), log
    assert "mise run learn" not in log, (
        "guest tasks resolve from the guest's main checkout, not the PR worktree"
    )
    assert f"env ignored={f.wt} caller={f.main}" in log, (
        "the worktree's mise config is hidden"
    )
    assert not f.wt.exists(), "the guest worktree is removed by the guest land"
    assert f"main checkout on main at {f.sha}" in r.stdout


def test_a_red_doctor_in_the_guest_and_on_the_host_are_both_listed(tmp_path):
    f, mac = guest_fx(tmp_path)
    for name in ("red-guest", "red-host"):
        (f.fx / name).write_text("")
    r = guest_finish(f, mac, *NO_NEW)
    assert r.returncode == pf.EXIT_CHECKS_RED, r.stdout + r.stderr
    row = json.loads(r.stdout.splitlines()[-1].removeprefix(pf.RESULT_PREFIX))
    assert [(c["check"], c["where"]) for c in row["live_checks"]] == [
        ("guest-red", "vm"),
        ("host-red", "host"),
    ]
    assert not f.wt.exists() and f"main checkout on main at {f.sha}" in r.stdout


@pytest.mark.parametrize(
    ("setup", "needle"),
    [
        ("wrong-sha", "not at the READY sha"),
        ("dirty", "worktree is not clean"),
        ("no-worktree", "exists in vm but has no worktree"),
        ("foreign-origin", "refusing a foreign checkout"),
        ("transport-down", "transport exited 1"),
        ("no-land-task", "has no mise task pr:land"),
        ("no-shipkit", "has no shipkit"),
        ("no-receipt", "record Stage 1"),
        ("no-pin", "no PLAN_ID is pinned"),
        ("mac-not-main", "is on feature, not main"),
        ("guest-main-off-main", "main checkout is on 'feature'"),
        ("unreadable-plan", "exists but cannot be read"),
        ("foreign-mac-checkout", "is not a checkout of o/r"),
        ("guest-main-ahead", "has commits its origin/main lacks"),
        ("no-gh-auth", "cannot authenticate gh"),
        ("ledger-is-a-directory", "exists but cannot be read"),
        ("ledger-not-appendable", "learn state dir is not writable"),
    ],
)
def test_guest_refusals_happen_before_the_merge(tmp_path, setup, needle):
    if setup in ("unreadable-plan", "ledger-not-appendable") and os.geteuid() == 0:
        pytest.skip("root ignores file modes, so chmod cannot deny access")
    f, mac = guest_fx(tmp_path)
    sha = f.sha
    if setup == "wrong-sha":
        sha = "0" * 40
    elif setup == "dirty":
        (f.wt / "tracked").write_text("x")
    elif setup == "no-worktree":
        git(f.main, "worktree", "remove", "--force", str(f.wt))
    elif setup == "foreign-origin":
        git(f.main, "remote", "set-url", "origin", "https://github.com/o/other.git")
    elif setup == "transport-down":
        (f.fx / "transport-fail").write_text("")
    elif setup == "no-land-task":
        (f.fx / "no-pr:land").write_text("")
    elif setup == "no-shipkit":
        (f.fx / "no-shipkit").write_text("")
    elif setup == "no-receipt":
        (f.main / ".git/agy-code-review-receipt.json").write_text('{"receipts": {}}')
    elif setup == "no-pin":
        (f.wt / "mise.local.toml").unlink()
    elif setup == "mac-not-main":
        git(mac, "checkout", "-q", "-b", "feature")
    elif setup == "guest-main-off-main":
        git(f.main, "checkout", "-q", "-b", "feature")
    elif setup == "no-gh-auth":
        (f.fx / "no-gh-auth").write_text("")
    elif setup == "ledger-is-a-directory":
        (f.state / "agy-learn/reviews.jsonl").mkdir(parents=True)
    elif setup == "guest-main-ahead":
        git(f.main, "commit", "-q", "--allow-empty", "-m", "unpublished")
    elif setup == "ledger-not-appendable":
        ledger = f.state / "agy-learn"
        ledger.mkdir(parents=True)
        (ledger / "reviews.jsonl").write_text("")
        (ledger / "reviews.jsonl").chmod(0o444)
    elif setup == "unreadable-plan":
        (f.wt / ".planning/PID/task_plan.md").chmod(0)
    elif setup == "foreign-mac-checkout":
        git(mac, "config", "remote.origin.url", "https://github.com/o/elsewhere.git")
        merged = {"state": "MERGED", "merged": True, "mergeCommit": {"oid": "c" * 40}}
        f.put("graphql.json", queue_facts(headRefOid=sha, **merged))
    if setup == "dirty":
        subprocess.run(["git", "-C", str(f.wt), "add", "-N", "tracked"], check=True)
    r = guest_finish(f, mac, *NO_NEW, sha=sha)
    assert r.returncode == 1, r.stdout + r.stderr
    assert needle in r.stderr, r.stderr
    assert "pr merge" not in f.log()
    assert "learn:record-review" not in f.log().replace("vm:shell", "")


def test_guest_dry_run_turns_a_dirty_worktree_into_a_warning_but_not_a_wrong_sha(
    tmp_path,
):
    f, mac = guest_fx(tmp_path)
    (f.wt / "tracked").write_text("x")
    subprocess.run(["git", "-C", str(f.wt), "add", "-N", "tracked"], check=True)
    ok = guest_finish(f, mac, *NO_NEW, "--dry-run")
    assert ok.returncode == 0, ok.stderr
    assert (
        "WARNING (a real run would refuse): the guest worktree is not clean"
        in ok.stdout
    )
    bad = guest_finish(f, mac, *NO_NEW, "--dry-run", sha="1" * 40)
    assert bad.returncode == 1


def test_resume_after_the_guest_landed_only_finishes_the_main_checkout(tmp_path):
    f, mac = guest_fx(tmp_path)
    (f.fx / "merged").write_text("")
    git(f.main, "worktree", "remove", "--force", str(f.wt))
    git(f.main, "branch", "-D", "wt/fixture")
    r = guest_finish(f, mac, *NO_NEW)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "already landed in guest vm" in r.stdout
    log = f.log()
    assert (
        "learn:record-review" not in log.replace("vm:shell", "")
        and "pr merge" not in log
    )
    assert "land-after" in log


def test_a_vanished_worktree_without_a_landed_merge_is_refused(tmp_path):
    f, mac = guest_fx(tmp_path)
    (f.fx / "merged").write_text("")
    git(f.main, "worktree", "remove", "--force", str(f.wt))
    git(f.main, "branch", "-D", "wt/fixture")
    # the merge commit the PR names is not on the guest's main
    view = json.loads((f.fx / "view_merged.json").read_text())
    view["mergeCommit"] = {"oid": "a" * 40}
    (f.fx / "view_merged.json").write_text(json.dumps(view))
    r = guest_finish(f, mac, *NO_NEW)
    assert (
        r.returncode == pf.EXIT_LATER_STEP
        and "has no worktree on wt/fixture" in r.stderr
    )
    assert "land-after" not in f.log()


def test_foreign_origin_refusal_does_not_echo_credentials(tmp_path):
    f, mac = guest_fx(tmp_path)
    git(
        f.main,
        "remote",
        "set-url",
        "origin",
        "https://user:" + "tok" + "en@example.com/o/r.git",
    )
    r = guest_finish(f, mac, *NO_NEW)
    assert r.returncode == 1 and "refusing a foreign checkout" in r.stderr
    assert "tok" + "en" not in r.stderr and "user:" not in r.stderr


def test_unpublished_commits_on_the_mac_main_stop_before_the_merge(tmp_path):
    f, mac = guest_fx(tmp_path)
    git(mac, "commit", "-q", "--allow-empty", "-m", "unpublished")
    r = guest_finish(f, mac, *NO_NEW)
    assert r.returncode == 1 and "has commits origin/main lacks" in r.stderr
    assert "pr merge" not in f.log() and "land-after" not in f.log()


def test_a_worktree_that_changes_after_the_merge_is_not_landed(tmp_path):
    f, mac = guest_fx(tmp_path)
    (f.fx / "dirty-after-record").write_text("")
    r = guest_finish(f, mac, *NO_NEW)
    assert (
        r.returncode == pf.EXIT_LATER_STEP
        and "changed since it was verified" in r.stderr
    )
    assert "run pr:land" not in f.log() and f.wt.exists()


def test_a_worktree_switched_to_another_branch_after_the_merge_is_not_landed(tmp_path):
    f, mac = guest_fx(tmp_path)
    (f.fx / "switch-after-record").write_text("")
    r = guest_finish(f, mac, *NO_NEW)
    assert (
        r.returncode == pf.EXIT_LATER_STEP
        and "changed since it was verified" in r.stderr
    )
    assert "run pr:land" not in f.log()


def test_no_required_checks_fallback_is_for_project_guests_only(monkeypatch):
    from types import SimpleNamespace

    calls = []

    def fake_gh_json(argv):
        calls.append(argv)
        if "--required" in argv:
            raise pf.Fail("`gh pr checks 1` exited 1: no required checks reported")
        return [{"name": "hk", "bucket": bucket, "state": state}]

    monkeypatch.setattr(pf, "gh_json", fake_gh_json)
    monkeypatch.setattr(pf, "run", lambda argv: '[ship]\nrequired_checks = ["hk"]\n')
    view = {"headRefOid": "a" * 40, "state": "OPEN", "mergeable": "MERGEABLE"}
    base = dict(pr=1, sha="a" * 40, base="main", dry_run=True)
    bucket, state = "pass", "SUCCESS"
    merged, _ = pf.check_pr(SimpleNamespace(**base, guest="proj-skills"), view, "o/r")
    assert merged is False and "--required" not in calls[-1]
    bucket, state = "skipping", "SKIPPED"
    with pytest.raises(pf.Fail, match="required checks not passing"):
        pf.check_pr(SimpleNamespace(**base, guest="proj-skills"), view, "o/r")
    monkeypatch.setattr(pf, "run", lambda argv: '[ship]\nrequired_checks = ["other"]\n')
    with pytest.raises(pf.Fail, match="missing required checks: other"):
        pf.check_pr(SimpleNamespace(**base, guest="proj-skills"), view, "o/r")
    for guest in ("ctr-pc", ""):
        with pytest.raises(pf.Fail, match="no required checks reported"):
            pf.check_pr(SimpleNamespace(**base, guest=guest), view, "o/r")


def test_project_land_runs_from_the_worktree_not_the_main_checkout():
    seen = []

    def runner(argv, input, **kw):
        seen.append(input)
        nonce = input.split("NONCE=")[1].split()[0]
        out = f"@@{nonce}@@ task\n0\nlanded\n@@{nonce}@@ end\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    for name, repo, in_proj in (
        ("proj-skills", "ray-manaloto/skills", False),
        ("ctr-pc", "ray-manaloto/dotfiles-v2", True),
    ):
        guest = gm.Guest(name, Path("/x"), repo, runner=runner)
        guest.path, guest.sha, guest.branch, guest.plan_id = "/w", "a" * 40, "wt/b", "P"
        guest.run_task(["pr:land", "--pr", "7"])
        assert ('mise -C "$proj" run pr:land' in seen[-1]) is in_proj
