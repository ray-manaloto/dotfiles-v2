"""Live-proof gate logic: scope, verdicts, receipt binding, owner override (#897). No environment is contacted."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from tasks_py_loader import load_module

ci = load_module("ci_changes")
lp = load_module("live_proof")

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
    assert lp.make_plan(root, head, base)["tier"] == "items"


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


# altitude-ok: tests the engine-wins decision of our own code; it reads one real declaration only as input
def test_task_declaration_comes_from_the_engine_tree_not_the_head(repo):
    root, _base = repo
    name = "agy-pwf"  # declared check-mode in the engine's own tree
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
    lp.write_entries(
        lp.common_dir(root) / lp.ACCEPT_FILENAME,
        "acceptances",
        {head: {"targets": ["pc"], "reason": "x" * 30}},
    )
    assert any("NEW failure" in p for p in lp.gate_problems(root, head, base, "merge"))


def test_unreachable_target_blocks_until_the_owner_accepts_it(changed):
    root, base, head = changed
    record(
        root, head, base, {**GREEN, "vm": {"status": "unreachable", "reason": "down"}}
    )
    assert any(
        "vm: not proven" in p for p in lp.gate_problems(root, head, base, "ship")
    )
    lp.write_entries(
        lp.common_dir(root) / lp.ACCEPT_FILENAME,
        "acceptances",
        {head: {"targets": ["vm"], "reason": "x" * 30}},
    )
    assert lp.gate_problems(root, head, base, "ship") == []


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


# ---- owner override --------------------------------------------------------------------------------------------


def accept_args(root, head, **kw):
    import argparse

    return argparse.Namespace(
        repo=str(root),
        head=head,
        target=kw.get("target", "vm"),
        reason=kw.get("reason", "r" * 30),
    )


def test_accept_refuses_without_a_terminal(changed):
    root, base, head = changed
    record(
        root, head, base, {**GREEN, "vm": {"status": "unreachable", "reason": "down"}}
    )
    with pytest.raises(lp.Refused, match="owner terminal only"):
        lp.cmd_accept(
            accept_args(root, head)
        )  # pytest's stdin is not a tty: the same refusal an agent gets


def test_accept_refuses_a_short_reason(changed):
    root, _base, head = changed
    with pytest.raises(lp.Refused, match="at least"):
        lp.cmd_accept(accept_args(root, head, reason="too short"))


def test_accept_refuses_a_new_failure_even_on_a_terminal(changed, monkeypatch):
    root, base, head = changed
    record(
        root,
        head,
        base,
        {**GREEN, "vm": {"status": "unreachable"}, "pc": {"status": "NEW-FAILURE"}},
    )
    monkeypatch.setattr(lp.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(lp.sys.stderr, "isatty", lambda: True)
    with pytest.raises(lp.Refused, match="never be accepted"):
        lp.cmd_accept(accept_args(root, head))
    assert json.loads(
        (lp.common_dir(root) / lp.RECEIPT_FILENAME).read_text()
    )  # untouched, no acceptance written
    assert not (lp.common_dir(root) / lp.ACCEPT_FILENAME).exists()
