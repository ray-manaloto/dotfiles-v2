"""pr:reship (tasks/py/pr_reship.py): a finished, gated worktree head ships with no session or gate lane.

Red cases model 2026-12-06: wt/vm-rc at a head with Stage 1, Stage 2 and the local-gate receipt over PR #607's older
head is re-shippable; each missing precondition exits 2 and is named."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests"))
_SPEC = importlib.util.spec_from_file_location(
    "pr_reship", REPO / "tasks/py/pr_reship.py"
)
assert _SPEC is not None and _SPEC.loader is not None
pr_reship = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(pr_reship)
from tasks_py_loader import load_module  # noqa: E402
from test_stream_state import GIT_ENV, build_repo, git, runner_for  # noqa: E402

SCRIPT = REPO / "tasks/py/pr_reship.py"


@pytest.fixture
def repo(tmp_path: Path) -> dict:
    return build_repo(tmp_path)


def check(repo: dict, **kw) -> list[str]:
    reasons, _ = pr_reship.check(
        str(repo["wt"]), repo["main"], runner=runner_for(repo["prs"]), **kw
    )
    return reasons


def test_finished_head_over_stale_pr_is_reshippable(repo: dict) -> None:
    reasons, facts = pr_reship.check(
        str(repo["wt"]), repo["main"], runner=runner_for(repo["prs"])
    )
    assert reasons == []
    assert facts["pr"] == {"number": 607, "head": repo["pr_head"], "base": "main"}


@pytest.mark.parametrize(
    "pin",
    [
        None,
        '[env]\nPLAN_ID = "p"\n',
        "[tools]\nPLAN_ID='wrong'\n[env]\nPLAN_ID='p' # pin\n",
    ],
)
def test_reship_uses_original_evidence_but_binds_the_merged_head(
    repo, monkeypatch, pin
):
    main, wt = repo["main"], repo["wt"]
    with (repo["common"] / "info/exclude").open("a") as exclude:
        exclude.write("mise.local.toml\n")
    if pin:
        (wt / "mise.local.toml").write_text(pin)
    git(main, "update-ref", "refs/remotes/origin/wt/parent", "HEAD")
    (main / "notes.txt").write_text("independent\n")
    git(main, "add", "notes.txt")
    git(main, "commit", "-q", "-am", "main moved")
    git(main, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(wt, "merge", "-q", "-m", "merge main", "origin/main")
    monkeypatch.setenv("PLAN_ID", "different-caller")
    # agents:launch loads the same stream reader with stdlib Python 3.9.
    monkeypatch.setitem(sys.modules, "tomllib", None)
    missing = check(repo)
    assert len(missing) == 1 and "Stage 2" in missing[0]
    ledger = repo["common"] / "agy-code-review-receipt.json"
    data = json.loads(ledger.read_bytes())
    record = data["receipts"][repo["head"]]
    record["merged_verification"] = dict(
        record["verification"],
        tree_sha=git(wt, "rev-parse", "HEAD^{tree}"),
        commit_sha=git(wt, "rev-parse", "HEAD"),
    )
    ledger.write_text(json.dumps(data))
    reasons, facts = pr_reship.check(str(wt), main, runner=runner_for(repo["prs"]))
    assert reasons == []
    assert facts["head"] == git(wt, "rev-parse", "HEAD") != repo["head"]
    # The new notes file belongs to the PR against wt/parent, but not against main.
    for target in ("wt/parent", "origin/main", None):
        row = dict(repo["prs"][0], baseRefName=target)
        reasons, facts = pr_reship.check(str(wt), main, runner=runner_for([row]))
        assert reasons
        assert not facts["stage1"] and not facts["stage2"] and not facts["gate"]
    (wt / "g").write_text("uncommitted\n")
    dirty = check(repo)
    assert len(dirty) == 1 and "not clean" in dirty[0]
    (wt / "mise.local.toml").write_text('[env]\nPLAN_ID = "other"\n')
    (wt / "g").write_text("fixed\n")
    assert len(check(repo)) == 2
    (wt / "g").write_text("changed\n")
    git(wt, "commit", "-q", "-am", "unreviewed")
    assert len(check(repo)) == 3


def test_every_missing_precondition_is_named(repo: dict) -> None:
    (repo["common"] / "agy-code-review-receipt.json").unlink()
    Path(
        git(
            repo["wt"],
            "rev-parse",
            "--path-format=absolute",
            "--git-path",
            "dotfiles-local-gates-v2",
        )
    ).unlink()
    (repo["wt"] / "scratch").write_text("wip\n")
    reasons = check(repo)
    assert len(reasons) == 4
    assert [r.split(" ")[0:2] for r in reasons] == [
        ["the", "tree"],
        ["no", "Stage"],
        ["no", "Stage"],
        ["no", "local-gate"],
    ]


def test_not_a_fast_forward_over_the_pr_head(repo: dict) -> None:
    git(repo["wt"], "checkout", "-q", "-b", "side", "HEAD~2")
    (repo["wt"] / "h").write_text("other\n")
    git(repo["wt"], "add", "h")
    git(repo["wt"], "commit", "-q", "-m", "other line")
    repo["prs"][0]["headRefOid"] = git(repo["wt"], "rev-parse", "HEAD")
    git(repo["wt"], "checkout", "-q", "wt/vm-rc")
    assert any("does not contain PR #607 head" in r for r in check(repo))


def test_no_pr_needs_plan_pin_and_title(repo: dict) -> None:
    repo["prs"] = []
    reasons = check(repo)
    assert any("pins no PLAN_ID" in r for r in reasons)
    assert any("pass --title and --body-file" in r for r in reasons)
    (repo["wt"] / "mise.local.toml").write_text('[env]\nPLAN_ID = "p"\n')
    with (repo["common"] / "info/exclude").open("a") as fh:
        fh.write("mise.local.toml\n")
    assert check(repo, title="t", body_file="/b") == []


def test_main_checkout_and_non_wt_branch_refused(repo: dict, tmp_path: Path) -> None:
    assert "main checkout" in check({**repo, "wt": repo["main"]})[0]
    other = tmp_path / "other"
    git(repo["main"], "worktree", "add", "-q", "-b", "feature", str(other))
    assert "not a wt/* branch" in check({**repo, "wt": other})[0]
    assert "is not a worktree" in check({**repo, "wt": tmp_path})[0]


def test_gh_failure_refuses(repo: dict) -> None:
    repo["prs"] = None
    assert check(repo) == [
        "cannot list open PRs (`gh pr list` failed); retry when GitHub answers"
    ]


def test_ship_argv_skips_gates_and_takes_no_slot() -> None:
    argv = pr_reship.ship_argv(Path("/export"), "", "")
    assert argv == ["mise", "-C", "/export", "run", "pr:ship", "--skip-local-gates"]
    assert "gate:slot" not in argv


def test_ship_argv_keeps_an_open_pr_base_even_when_it_is_main() -> None:
    # pr:ship fills a missing base from .shipkit.toml, which may differ from the PR's target.
    argv = pr_reship.ship_argv(Path("/export"), "", "", "main")
    assert argv[-2:] == ["--base", "main"]


def _cli(
    repo: dict, tmp_path: Path, *args: str, trusted: str
) -> subprocess.CompletedProcess:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text("#!/bin/sh\ncat <<'EOF'\n" + json.dumps(repo["prs"]) + "\nEOF\n")
    gh.chmod(0o755)
    env = dict(
        GIT_ENV,
        PATH=f"{bin_dir}:/usr/bin:/bin",
        DOTFILES_TRUSTED_ROOT=trusted,
        DOTFILES_CALLER_DIR=str(repo["main"]),
    )
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), str(repo["wt"]), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_dry_run_and_direct_run_refusal(repo: dict, tmp_path: Path) -> None:
    proc = _cli(repo, tmp_path, "--dry-run", trusted=str(REPO))
    assert proc.returncode == 0, proc.stderr
    assert "fast-forward over PR #607" in proc.stdout
    assert "run pr:ship --skip-local-gates" in proc.stdout
    proc = _cli(repo, tmp_path, "--dry-run", trusted=str(tmp_path))
    assert proc.returncode == 2 and "dotfiles-sanctioned pr:reship" in proc.stderr


def test_reship_forwards_an_open_pr_target_with_exact_receipts(repo, tmp_path):
    repo["prs"][0]["baseRefName"] = "wt/parent"
    proc = _cli(repo, tmp_path, "--dry-run", trusted=str(REPO))
    assert proc.returncode == 0, proc.stderr
    assert "--base wt/parent" in proc.stdout
    del repo["prs"][0]["baseRefName"]
    proc = _cli(repo, tmp_path, "--dry-run", trusted=str(REPO))
    assert proc.returncode == 2 and "target" in proc.stderr


def test_reship_forwards_the_ai_left_out_of_the_review(repo, tmp_path):
    left_out = "--without=codex 'a reason'"  # as mise quotes the two values
    proc = _cli(repo, tmp_path, "--dry-run", left_out, trusted=str(REPO))
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.rstrip().endswith("--without codex 'a reason'")


@pytest.mark.parametrize("text", ["", "codex", "codex 'open", "gemini x", "claude x"])
def test_reship_refuses_what_ship_would_refuse(repo, tmp_path, text):
    proc = _cli(repo, tmp_path, "--dry-run", f"--without={text}", trusted=str(REPO))
    assert proc.returncode == 2 and "refused: --without" in proc.stderr
    assert "would run" not in proc.stdout and "Traceback" not in proc.stderr


def test_cli_exit_2_lists_reasons(repo: dict, tmp_path: Path) -> None:
    (repo["common"] / "agy-code-review-receipt.json").unlink()
    proc = _cli(repo, tmp_path, "--dry-run", trusted=str(REPO))
    assert proc.returncode == 2
    assert proc.stderr.count("pr:reship: refused:") == 2


def test_exec_env_hides_the_target_worktree_config(repo: dict) -> None:
    env = pr_reship.exec_env({"MISE_IGNORED_CONFIG_PATHS": "/caller"}, str(repo["wt"]))
    assert env["MISE_IGNORED_CONFIG_PATHS"] == f"/caller:{repo['wt']}"
    assert env["DOTFILES_CALLER_DIR"] == str(repo["wt"])
    (repo["wt"] / "mise.local.toml").write_text('[env]\nPLAN_ID = "p-1"\n')
    assert pr_reship.exec_env({}, str(repo["wt"]))["PLAN_ID"] == "p-1"


def test_missing_base_ref_refuses(repo: dict) -> None:
    git(repo["main"], "update-ref", "-d", "refs/remotes/origin/main")
    assert check(repo) == [
        "refs/remotes/origin/main is missing; run `git fetch origin main` first"
    ]


def test_reship_refusal_keeps_the_remote_private(repo: dict, tmp_path: Path) -> None:
    marker = "made" + "-up-credential"
    url = f"https://user:{marker}@example.invalid/o/r"
    git(repo["main"], "remote", "set-url", "origin", url)
    proc = _cli(repo, tmp_path, "--dry-run", trusted=str(REPO))
    assert proc.returncode == 2
    assert marker not in proc.stderr + proc.stdout
    assert "example.invalid" not in proc.stderr + proc.stdout
    assert "remote.origin.url" in proc.stderr


def test_failed_origin_lookup_omits_git_output(repo: dict) -> None:
    def runner(argv):
        if argv[-1] == "remote.origin.url":
            return 128, "private lookup output"
        return runner_for(repo["prs"])(argv)

    reasons, facts = pr_reship.check(str(repo["wt"]), repo["main"], runner=runner)
    assert not facts and len(reasons) == 1
    assert "cannot read remote.origin.url" in reasons[0]
    assert "private lookup output" not in reasons[0]


def test_missing_origin_is_named_not_blamed_on_github(repo: dict) -> None:
    git(repo["main"], "remote", "remove", "origin")
    assert check(repo) == [
        f"{repo['wt']} has no GitHub origin (remote.origin.url unset)"
    ]


def test_plan_pin_is_read_as_toml(repo: dict) -> None:
    pin = repo["wt"] / "mise.local.toml"
    pin.write_text("[env]\nPLAN_ID = 'single-quoted'  # task plan\n")
    assert pr_reship.plan_id(repo["wt"]) == "single-quoted"
    pin.write_text('[other]\nPLAN_ID = "not-env"\n')
    assert pr_reship.plan_id(repo["wt"]) == ""


def test_exec_env_never_inherits_the_callers_plan_id(repo: dict) -> None:
    env = pr_reship.exec_env(
        {"PLAN_ID": "caller-plan"}, str(repo["wt"])
    )  # target has no pin
    assert "PLAN_ID" not in env


def test_exec_env_binds_pr_ship_to_the_validated_head(repo: dict) -> None:
    env = pr_reship.exec_env(
        {"DOTFILES_RESHIP_HEAD": "stale"}, str(repo["wt"]), repo["head"]
    )
    assert env["DOTFILES_RESHIP_HEAD"] == repo["head"]


def test_plan_pin_with_invalid_utf8_is_unreadable(repo: dict) -> None:
    (repo["wt"] / "mise.local.toml").write_bytes(b"[env]\nPLAN_ID = '\xff\xfe'\n")
    assert pr_reship.plan_id(repo["wt"]) == ""


def test_a_prunable_target_is_named(repo: dict) -> None:
    import shutil

    shutil.rmtree(repo["wt"])
    assert check(repo) == [
        f"{repo['wt']} is prunable (its directory or .git file is gone); run `git worktree prune`"
    ]


def test_a_focused_gate_receipt_counts_for_its_exact_commit_and_target(
    repo: dict, monkeypatch
) -> None:
    monkeypatch.delenv("CI", raising=False)
    main, wt = repo["main"], repo["wt"]
    scope = load_module("pytest_scope")
    for name in (*scope.GUEST, scope.CI_PROOF):
        path = main / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n")
        git(main, "add", name)
    git(main, "commit", "-q", "-m", "tests")
    git(main, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(wt, "merge", "-q", "-m", "merge main", "origin/main")
    (wt / "g").write_text("focused\n")
    git(wt, "commit", "-q", "-am", "focused")
    head = git(wt, "rev-parse", "HEAD")

    def gate(target: str = "main") -> bool:
        row = dict(repo["prs"][0], baseRefName=target)
        return pr_reship.check(str(wt), main, runner=runner_for([row]))[1]["gate"]

    assert not gate()
    receipt = git(wt, "rev-parse", "--path-format=absolute", "--git-path", "x")
    stamp = scope.stamp(head, *scope.focus(wt, head, "main"))
    Path(receipt).with_name(scope.GATES_RECEIPT).write_text(stamp)
    assert gate()
    assert not gate("wt/parent")
    (wt / "g").write_text("later\n")
    git(wt, "commit", "-q", "-am", "later")
    assert not gate()
