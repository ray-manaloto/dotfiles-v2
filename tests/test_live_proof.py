"""Live-proof gate logic: scope, verdicts, receipt binding, owner override (#897). No environment is contacted."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from tasks_py_loader import load_module

ci = load_module("ci_changes")
lp = load_module("live_proof")
oa = load_module("owner_acceptance")

CHECK = "unix/home/.config/mise/conf.d/doctor-x.toml"


def sh(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(root: Path, files: dict[str, str], msg: str) -> str:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
        sh(root, "add", rel)
    sh(root, "-c", "user.email=a@b.c", "-c", "user.name=t", "commit", "-q", "-m", msg)
    return sh(root, "rev-parse", "HEAD")


def check_toml(body: str) -> str:
    return f'[doctor.checks.alpha]\ndescription = "d"\nrun = "{body}"\n'


@pytest.fixture
def repo(tmp_path: Path):
    sh(tmp_path, "init", "-q", "-b", "main")
    base = commit(tmp_path, {CHECK: check_toml("true"), "docs/a.md": "a\n"}, "base")
    return tmp_path, base


# ---- scope: the classifier's third output ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("paths", "tier"),
    [
        (["docs/x.md", "README.md"], "none"),
        (["tests/test_x.py"], "none"),
        (["mise/conf.d/doctor-host.toml"], "items"),
        (["unix/home/.config/mise/tasks/bootstrap/agy-pwf"], "items"),
        (["tasks/container/sync"], "items"),
        (["docker/ubuntu/Dockerfile"], "items"),
        (["unix/home/.config/mise/config.toml"], "full"),
        (["unix/home/.config/mise/conf.d/roots.toml"], "full"),
        (["unix/home/.config/mise/conf.d/doctor-host.toml"], "items"),
        (["mise.toml"], "full"),
        (["docs/x.md", "unix/home/.config/mise/config.container.toml"], "full"),
        ([], "items"),  # no diff to judge: the cheap proof, never none
    ],
)
def test_live_proof_tier(paths, tier):
    assert ci.live_proof_tier(paths) == tier


def test_classify_emits_live_proof_beside_docs_only_and_image():
    got = ci.classify(["unix/home/.config/mise/conf.d/doctor-host.toml"])
    assert got["live_proof"] is True and got["live_proof_tier"] == "items"
    assert ci.classify(["README.md"])["live_proof"] is False


def test_renamed_scoped_path_is_not_missed(repo):
    # `git diff --no-renames` reports a rename as delete + add, so moving a scoped file into docs/ still counts.
    root, base = repo
    sh(root, "mv", CHECK, "docs/moved.toml")
    head = commit(root, {}, "rename")
    assert (
        lp.make_plan(root, head, base)["tier"] == "items"
    )  # a removed check: nothing to run, so the whole doctor


# ---- declarations ----------------------------------------------------------------------------------------------


def test_parse_declaration_forms():
    assert lp.parse_declaration("# live-proof: check args=--check\n") == {
        "mode": "check",
        "args": "--check",
    }
    assert (
        lp.parse_declaration("# live-proof: scratch-home inputs=.a,.b\n")["inputs"]
        == ".a,.b"
    )
    assert lp.parse_declaration("# live-proof: none installs a CLI\n")["mode"] == "none"
    assert lp.parse_declaration("echo hi\n")["mode"] == "none"
    assert (
        lp.parse_declaration("# live-proof: check args='--x\n")["mode"] == "none"
    )  # unparsable: no mode


def test_task_declaration_comes_from_the_engine_tree_not_the_head(
    repo, tmp_path, monkeypatch
):
    root, _base = repo
    name = "agy-pwf"
    engine = (
        tmp_path / "engine" / lp.G / "tasks/bootstrap"
    )  # a fixture engine tree, not the real one
    engine.mkdir(parents=True)
    (engine / name).write_text("# live-proof: scratch-home inputs=.x\n")
    monkeypatch.setattr(lp, "ENGINE_ROOT", tmp_path / "engine")
    head = commit(
        root,
        {f"{lp.G}tasks/bootstrap/{name}": "# live-proof: none rewritten by the PR\n"},
        "weaken",
    )
    assert lp.task_declaration(root, head, name)["mode"] == "scratch-home"
    # a task the engine has never seen falls back to what the head declares
    new = commit(
        root,
        {f"{lp.G}tasks/bootstrap/zz-new": "# live-proof: check args=--check\n"},
        "new",
    )
    assert lp.task_declaration(root, new, "zz-new")["mode"] == "check"


# ---- verdicts --------------------------------------------------------------------------------------------------


def item(head, base):
    return {"head": {"rc": head}, "base": {"rc": base}}


def test_judge_is_baseline_relative():
    assert lp.judge_item(item("1", "0")) == "NEW-FAILURE"
    assert lp.judge_item(item("1", "absent")) == "NEW-FAILURE"
    assert lp.judge_item(item("1", "1")) == "pre-existing-failure"
    assert lp.judge_item(item("0", "1")) == "ok"
    assert lp.judge_item(item("absent", "0")) == "n/a"
    assert lp.judge_item(item("nomode", "nomode")) == "no-check-mode"


def test_doctor_rows_are_baseline_relative():
    rows = {
        "head": {"a": "fail", "b": "fail", "c": "pass"},
        "base": {"a": "fail", "b": "pass"},
    }
    assert lp.judge_doctor(rows) == {"a": "pre-existing-failure", "b": "NEW-FAILURE"}


def test_verdict_priority():
    new, bad = {"status": "NEW-FAILURE"}, {"status": "unreachable"}
    held, ok = {"status": "held"}, {"status": "ok"}
    assert lp.verdict_of({"a": ok, "b": held}) == "PASS"  # a held target never blocks
    assert lp.verdict_of({"a": ok, "b": bad}) == "NOT-PROVEN"
    assert lp.verdict_of({"a": new, "b": bad}) == "BLOCK"


def test_truncated_output_is_not_proven():
    plan = {"checks": ["alpha"], "tasks": {}, "check_scopes": {"alpha": "global"}}
    lines = "LP|head|check|alpha|0|1|\nLP|base|check|alpha|0|1|\n"
    parsed, problem = lp.parse_output(lines, "pc", plan, False)
    assert problem  # no LP-END: a dropped connection can never read as complete
    parsed, problem = lp.parse_output(lines + "LP-END|2\n", "pc", plan, False)
    assert problem is None and parsed["items"]["check:alpha"]["head"]["rc"] == "0"
    _, problem = lp.parse_output(
        "LP|head|check|alpha|0|1|\nLP-END|1\n", "pc", plan, False
    )
    assert problem and "alpha" in problem  # the base result is missing


def test_hold_env_var_is_ignored(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))  # no hold file here
    monkeypatch.setenv("DOTFILES_LOCKSTEP_HOLD", "pc,vm")
    assert (
        lp.held_targets()[0] == {}
    )  # an env var is not owner state: it can never mark a target held


# ---- receipt binding and the gate ------------------------------------------------------------------------------


def record(root, head, base, envs, tier="items", **extra):
    common = lp.common_dir(root)
    rec = {
        "tier": tier,
        "base_sha": base,
        "partial": False,
        "guests": [],
        "tasks": [],
        "environments": envs,
        "verdict": lp.verdict_of(envs),
        **extra,
    }
    entry = {
        "commit_sha": head,
        "tree_sha": sh(root, "rev-parse", f"{head}^{{tree}}"),
        "runs": {tier: rec},
    }
    path = common / lp.RECEIPT_FILENAME
    book = lp.load_entries(path, "receipts")
    book[head] = entry
    lp.write_entries(path, "receipts", book)


GREEN = {n: {"status": "ok"} for n in ("mac", "pc", "vm", "ctr-pc", "ctr-mac")}


@pytest.fixture
def changed(repo):
    root, base = repo
    head = commit(root, {CHECK: check_toml("false")}, "change the check body")
    return root, base, head


def test_gate_needs_a_receipt_for_the_exact_head(changed):
    root, base, head = changed
    assert any(
        "no live-proof receipt" in p for p in lp.gate_problems(root, head, base, "ship")
    )
    record(root, head, base, GREEN)
    assert lp.gate_problems(root, head, base, "ship") == []
    later = commit(
        root, {"docs/b.md": "b\n", CHECK: check_toml("echo later")}, "new commit"
    )
    assert lp.gate_problems(root, later, base, "ship")  # stale after a new commit


def test_receipt_copied_from_another_sha_is_refused(changed):
    root, base, head = changed
    other = commit(root, {CHECK: check_toml("echo other")}, "other")
    record(root, head, base, GREEN)
    book = lp.load_entries(lp.common_dir(root) / lp.RECEIPT_FILENAME, "receipts")
    book[other] = book[head]  # keyed by the other sha, but it still names `head`
    lp.write_entries(lp.common_dir(root) / lp.RECEIPT_FILENAME, "receipts", book)
    assert any(
        "no live-proof receipt" in p
        for p in lp.gate_problems(root, other, base, "ship")
    )


def test_docs_only_change_needs_no_receipt(repo):
    root, base = repo
    head = commit(root, {"docs/z.md": "z\n"}, "docs")
    assert lp.gate_problems(root, head, base, "ship") == []


def test_new_failure_blocks_and_cannot_be_accepted(changed):
    root, base, head = changed
    record(root, head, base, {**GREEN, "pc": {"status": "NEW-FAILURE"}})
    got = lp.gate_problems(
        root, head, base, "merge", {"pc", "vm"}
    )  # even an accepted target blocks on a new failure
    assert any("NEW failure" in p for p in got)


def test_unreachable_target_blocks_until_the_owner_accepts_it(changed):
    root, base, head = changed
    record(
        root, head, base, {**GREEN, "vm": {"status": "unreachable", "reason": "down"}}
    )
    assert any(
        "vm: not proven" in p for p in lp.gate_problems(root, head, base, "ship")
    )
    assert lp.gate_problems(root, head, base, "ship", {"vm"}) == []
    assert any(
        "vm: not proven" in p
        for p in lp.gate_problems(root, head, base, "ship", {"pc"})
    )  # only the named target is accepted


def test_held_target_is_listed_and_never_blocks(changed):
    root, base, head = changed
    record(
        root, head, base, {**GREEN, "ctr-mac": {"status": "held", "reason": "owner"}}
    )
    assert lp.gate_problems(root, head, base, "ship") == []


def test_partial_or_incomplete_receipts_are_refused(changed):
    root, base, head = changed
    record(root, head, base, GREEN, partial=True)
    assert lp.gate_problems(root, head, base, "ship")
    record(root, head, base, {k: v for k, v in GREEN.items() if k != "pc"})
    assert any(
        "no entry for pc" in p for p in lp.gate_problems(root, head, base, "ship")
    )


def test_config_change_needs_the_full_tier_too(repo):
    root, base = repo
    head = commit(root, {f"{lp.G}config.toml": "[tools]\n"}, "pin")
    record(root, head, base, GREEN, tier="items")
    assert any(
        "full-tier live proof is missing" in p
        for p in lp.gate_problems(root, head, base, "ship")
    )


# ---- owner acceptance (shared with pr:finish's override of open review findings) ------------------------------

SHA = "a" * 40


def comment(login, body, kind="User"):
    return {"id": 1, "user": {"login": login, "type": kind}, "body": body}


def test_owner_acceptance_needs_a_human_admin_and_the_exact_sha_and_kind():
    line = f"OWNER-ACCEPT live-proof {SHA} targets=vm,pc down for maintenance"
    admin = lambda login: login == "owner"  # noqa: E731
    got = oa.accepted([comment("owner", line)], "live-proof", SHA, admin)
    assert got and got[0]["targets"] == ["vm", "pc"] and got[0]["login"] == "owner"
    assert not oa.accepted(
        [comment("lead", line)], "live-proof", SHA, admin
    )  # not an admin
    assert not oa.accepted(
        [comment("owner", line, kind="Bot")], "live-proof", SHA, admin
    )  # a bot never counts
    assert not oa.accepted(
        [comment("owner", line)], "live-proof", "b" * 40, admin
    )  # another head
    assert not oa.accepted(
        [comment("owner", line)], "openai-findings", SHA, admin
    )  # another kind
    assert not oa.accepted(
        [comment("owner", f"OWNER-ACCEPT live-proof {SHA[:12]}")],
        "live-proof",
        SHA,
        admin,
    )


def test_owner_acceptance_for_a_pr_that_does_not_exist_yet_is_empty():
    assert oa.lookup("o/r", None, "live-proof", SHA) == []


def test_a_new_task_declaring_no_check_mode_needs_an_owner_acceptance(repo, tmp_path):
    root, base = repo
    head = commit(
        root,
        {"unix/home/.config/mise/tasks/bootstrap/zz-new": "# live-proof: none x\n"},
        "new task",
    )
    plan = lp.make_plan(root, head, base)
    assert plan["new_undeclared"] == ["zz-new"]
    record(root, head, base, GREEN)
    assert any("zz-new" in p for p in lp.gate_problems(root, head, base, "ship"))
    assert lp.gate_problems(root, head, base, "ship", {"task:zz-new"}) == []


def test_a_script_change_no_check_body_covers_escalates_to_the_full_doctor(repo):
    root, base = repo
    head = commit(root, {"unix/home/.config/mise/lib/helper.sh": "echo x\n"}, "lib")
    plan = lp.make_plan(root, head, base)
    assert plan["tier"] == "full" and not plan["nothing_runnable"]


def test_acceptance_target_can_name_a_task():
    sha = "a" * 40
    got = oa.parse(f"OWNER-ACCEPT live-proof {sha} targets=task:zz-new,pc because")
    assert got and got[0]["targets"] == ["task:zz-new", "pc"]


def test_a_nested_bootstrap_task_cannot_be_proven_so_it_needs_acceptance(repo):
    root, base = repo
    head = commit(
        root,
        {
            "unix/home/.config/mise/tasks/bootstrap/sub/x": "# live-proof: check args=--check\n"
        },
        "nested task",
    )
    assert lp.make_plan(root, head, base)["new_undeclared"] == ["x"]


def test_the_engine_own_files_do_not_force_the_full_doctor(repo):
    root, base = repo
    head = commit(
        root,
        {"tasks/py/live_proof.py": "x = 1\n", CHECK: check_toml("echo e")},
        "engine",
    )
    assert lp.make_plan(root, head, base)["tier"] == "items"


def test_a_changed_check_that_is_red_on_the_head_blocks_even_when_the_base_was_red():
    item = {"head": {"rc": "2"}, "base": {"rc": "1"}}
    assert lp.judge_item(item) == "pre-existing-failure"
    assert lp.judge_item(item, changed=True) == "NEW-FAILURE"


def test_a_hold_that_is_gone_invalidates_a_held_record(changed, monkeypatch):
    root, base, head = changed
    record(root, head, base, {**GREEN, "pc": {"status": "held", "reason": "owner"}})
    monkeypatch.setattr(lp, "currently_held", lambda name: name != "pc")
    assert any("hold is gone" in p for p in lp.gate_problems(root, head, base, "ship"))
    monkeypatch.setattr(lp, "currently_held", lambda name: True)
    assert lp.gate_problems(root, head, base, "ship") == []


def test_no_resolvable_base_means_the_empty_tree_so_everything_counts(repo):
    root, _base = repo
    head = sh(root, "rev-parse", "HEAD")
    assert lp.resolve_base(root, head, "no-such-branch") == lp.EMPTY_TREE
    assert lp.make_plan(root, head, lp.EMPTY_TREE)["tier"] != "none"


# ---- review round 3 (#897): five blocking defects --------------------------------------------------------------


def test_an_acceptance_posted_through_an_app_never_counts():
    sha = "b" * 40
    line = f"OWNER-ACCEPT live-proof {sha} targets=vm"
    human = {"id": 1, "user": {"login": "o", "type": "User"}, "body": line}
    via_app = {**human, "id": 2, "performed_via_github_app": {"slug": "agent"}}
    got = oa.accepted([via_app, human], "live-proof", sha, lambda _l: True)
    assert [g["comment_id"] for g in got] == [1]


@pytest.mark.parametrize(
    ("url", "applies"),
    [
        ("https://github.com/ray-manaloto/dotfiles-v2.git", True),
        ("git@github.com:ray-manaloto/dotfiles-v2.git", True),
        ("https://github.com/ray-manaloto/cpp-core", False),
        ("", False),
    ],
)
def test_the_gate_applies_to_dotfiles_v2_by_origin_remote_not_by_files(
    tmp_path, url, applies
):
    sh(tmp_path, "init", "-q", "-b", "main")
    commit(tmp_path, {"mise.toml": "x\n"}, "base")
    if url:
        sh(tmp_path, "remote", "add", "origin", url)
    assert lp.applies(tmp_path) is applies


def test_gate_in_another_repo_is_not_applicable_even_with_scoped_files(
    tmp_path, capsys
):
    sh(tmp_path, "init", "-q", "-b", "main")
    commit(tmp_path, {"README.md": "a\n"}, "base")
    sh(
        tmp_path,
        "remote",
        "add",
        "origin",
        "https://github.com/ray-manaloto/cpp-core.git",
    )
    commit(tmp_path, {"mise.toml": "changed\n"}, "config only")
    rc = lp.main(["gate", "--repo", str(tmp_path), "--at", "ship"])
    assert rc == 0 and "not applicable" in capsys.readouterr().out


def test_end_marker_zero_is_a_completed_run_not_a_dropped_connection():
    plan = {"checks": [], "tasks": {}, "check_scopes": {}}
    parsed, problem = lp.parse_output("LP-END|0\n", "pc", plan, False)
    assert problem is None and parsed["items"] == {}
    _, dropped = lp.parse_output("", "pc", plan, False)
    assert dropped


def test_a_head_failure_parsed_before_the_connection_dropped_stays_a_failure():
    plan = {"checks": ["a"], "tasks": {}, "check_scopes": {"a": "global"}}
    out = "LP|head|check|a|1|0|boom\n"  # no base rows, no end marker
    parsed, problem = lp.parse_output(out, "pc", plan, False)
    assert problem
    assert lp.partial_failures(parsed) == {"check:a": "NEW-FAILURE"}
    ok = "LP|head|check|a|0|0|\n"
    assert lp.partial_failures(lp.parse_output(ok, "pc", plan, False)[0]) == {}


def test_the_mac_transport_refuses_when_the_runner_is_not_the_mac_host(monkeypatch):
    monkeypatch.setattr(lp, "is_mac_host", lambda: False)
    res = lp.run_env("mac", {"checks": [], "tasks": {}, "check_scopes": {}}, {}, False)
    assert res["status"] == "unreachable" and "not the Mac host" in res["reason"]


def test_rows_printed_before_a_timeout_are_kept_when_asked():
    rc, out, _ = lp.rt.run(
        ["bash", "-c", "echo LP-row; sleep 30"], timeout=1, keep_output=True
    )
    assert rc == 124 and "LP-row" in out
    assert lp.rt.run(["bash", "-c", "echo x; sleep 30"], timeout=1)[1] == ""


def test_the_destination_repository_the_caller_names_decides_applicability(tmp_path):
    sh(tmp_path, "init", "-q", "-b", "main")
    commit(tmp_path, {"mise.toml": "x\n"}, "base")
    sh(tmp_path, "remote", "add", "origin", "https://github.com/someone/fork.git")
    assert lp.applies(tmp_path) is False
    assert lp.applies(tmp_path, "ray-manaloto/dotfiles-v2") is True


def test_truncated_rows_and_summary_only_entries_do_not_crash():
    plan = {"checks": ["a"], "tasks": {}, "check_scopes": {"a": "global"}}
    out = "LP|head|check|a|1|0|boom\nLP|base|check\nLPJ|hea"
    parsed, problem = lp.parse_output(out, "pc", plan, False)
    assert problem and lp.partial_failures(parsed) == {"check:a": "NEW-FAILURE"}
    record = {
        "tier": "items",
        "base_sha": "a" * 40,
        "verdict": "BLOCK",
        "environments": {
            "pc": {
                "status": "NEW-FAILURE",
                "items": {"check:a": {"judged": "NEW-FAILURE"}},
            }
        },
    }
    assert "check:a=NEW-FAILURE" in lp.render(record)


def test_a_truncated_doctor_payload_is_no_result_not_a_crash():
    import base64
    import gzip

    blob = base64.b64encode(
        gzip.compress(b'{"checks": [{"name": "a", "status": "pass"}]}')[:12]
    ).decode()
    plan = {"checks": [], "tasks": {}, "check_scopes": {}}
    _, problem = lp.parse_output(f"LPJ|head|{blob}\n", "pc", plan, True)
    assert problem


def _hung_gh_gate(changed, tmp_path, env_extra):
    """Run the real `gate` CLI in a blocked repo (no receipt) with a gh that never returns."""
    root, base, head = changed
    sh(
        root,
        "remote",
        "add",
        "origin",
        "https://github.com/ray-manaloto/dotfiles-v2.git",
    )
    fake = tmp_path / "fakebin"
    fake.mkdir()
    gh = fake / "gh"
    gh.write_text("#!/bin/sh\nexec sleep 600\n")
    gh.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}", **env_extra}
    started = time.monotonic()
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(lp.HERE),
            "gate",
            "--repo",
            str(root),
            "--head",
            head,
            "--base",
            base,
            "--at",
            "ship",
        ],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    return proc, time.monotonic() - started


def test_a_gh_that_never_returns_is_a_named_gate_failure_within_the_gh_bound(
    changed, tmp_path
):
    proc, took = _hung_gh_gate(
        changed,
        tmp_path,
        {"LIVE_PROOF_GH_TIMEOUT_S": "2", "LIVE_PROOF_GATE_DEADLINE_S": "40"},
    )
    assert proc.returncode == 1 and took < 30
    assert (
        "gate failure: `gh api" in proc.stderr
        and "did not finish within 2s" in proc.stderr
    )
    assert "no live-proof receipt" in proc.stderr  # still blocked, never "proceed"


def test_the_gate_as_a_whole_has_a_deadline_named_in_the_failure(changed, tmp_path):
    proc, took = _hung_gh_gate(
        changed,
        tmp_path,
        {"LIVE_PROOF_GH_TIMEOUT_S": "300", "LIVE_PROOF_GATE_DEADLINE_S": "3"},
    )
    assert proc.returncode == 1 and took < 30
    assert "the gate itself exceeded its 3s deadline" in proc.stderr


def test_the_gate_never_shells_out_to_gh_repo_view():
    assert '"repo", "view"' not in lp.HERE.read_text()


def test_a_newer_full_run_supersedes_an_older_red_items_run(changed, monkeypatch):
    import types

    root, base, head = changed
    args = types.SimpleNamespace(envs="", serial=False, no_receipt=False)
    red = {"verdict": "BLOCK", "environments": {}}
    green = {"verdict": "PASS", "environments": {}}
    monkeypatch.setattr(lp, "run_proof", lambda *a, **k: red)
    lp.do_run(root, head, base, "items", args)
    monkeypatch.setattr(lp, "run_proof", lambda *a, **k: green)
    lp.do_run(root, head, base, "full", args)
    book = lp.load_entries(lp.common_dir(root) / lp.RECEIPT_FILENAME, "receipts")
    assert book[head]["runs"]["items"]["verdict"] == "PASS"


def test_a_red_full_run_never_clears_an_older_red_items_run(changed, monkeypatch):
    import types

    root, base, head = changed
    args = types.SimpleNamespace(envs="", serial=False, no_receipt=False)
    monkeypatch.setattr(lp, "run_proof", lambda *a, **k: {"verdict": "BLOCK", "n": 1})
    lp.do_run(root, head, base, "items", args)
    monkeypatch.setattr(
        lp, "run_proof", lambda *a, **k: {"verdict": "NOT-PROVEN", "n": 2}
    )
    lp.do_run(root, head, base, "full", args)
    book = lp.load_entries(lp.common_dir(root) / lp.RECEIPT_FILENAME, "receipts")
    assert book[head]["runs"]["items"]["n"] == 1


def test_a_failed_git_archive_refuses_the_export(tmp_path):
    sh(tmp_path, "init", "-q", "-b", "main")
    commit(tmp_path, {"a": "1\n"}, "base")
    with pytest.raises(lp.Refused, match="git archive"):
        lp.build_export(tmp_path, "0" * 40, [], None)
