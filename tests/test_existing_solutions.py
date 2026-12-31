"""#1292: code needs a plan that compares existing solutions, at the edit and at the commit."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from test_dcg_hooks import _pwf_guard_command, _run_launcher
from test_worktree_issue_pwf import _clean_git_env, _git, _init_temp_git_repo

REPO = Path(__file__).resolve().parents[1]
CHECK = REPO / "unix/home/.config/mise/lib/existing_solutions.py"
GUARD = REPO / "unix/home/.gemini/config/hooks/agy-pwf-guard.py"
ASSETS = REPO / "unix/home/.config/mise/assets"
FIXTURES = REPO / "tests/fixtures/existing-solutions"
CASES = json.loads((FIXTURES / "cases.json").read_text())
SETTINGS = '{"version": 1, "line_limit": 50}'
BROKEN = "raise RuntimeError('broken')\n"
ISSUE_LINE = "# Task Plan: #1 Example\n"


def _run(*command: str | Path, cwd: Path, **env: str) -> subprocess.CompletedProcess:
    # The system Python, as in the hooks: 3.9 on macOS.
    return subprocess.run(
        ["/usr/bin/python3", "-I", "-B", *map(str, command)],
        cwd=cwd,
        env={**_clean_git_env(), **env},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize("name", CASES)
def test_plan_against_diff(name: str) -> None:
    case = CASES[name]
    extra = ["--settings", case["settings"]] if "settings" in case else []
    done = _run(
        CHECK, "--plan", case["plan"], "--diff", case["diff"], *extra, cwd=FIXTURES
    )
    out = json.loads(done.stdout)
    assert (done.returncode, out["needed"], [m["name"] for m in out["missing"]]) == (
        case["exit"],
        case["needed"],
        case["missing"],
    ), out
    assert out["version"] == 1
    assert bool(out["message"]) == bool(case["exit"])


@pytest.fixture
def linked(tmp_path: Path) -> Path:
    """A task worktree of a project that switched the check on, with a deployed guard under `home`."""
    env = _clean_git_env()
    main = _init_temp_git_repo(tmp_path, env)
    (main / "existing-solutions.json").write_text(SETTINGS)
    (main / ".gitignore").write_text(".planning/\nmise.local.toml\n")
    _git(main, "add", "existing-solutions.json", ".gitignore", env=env)
    _git(main, "commit", "-m", "settings", env=env)
    _git(main, "update-ref", "refs/remotes/origin/main", "HEAD", env=env)
    wt = tmp_path / "wt"
    _git(main, "worktree", "add", "-b", "wt/change", str(wt), "HEAD", env=env)
    (wt / "mise.local.toml").write_text('[env]\nPLAN_ID = "2026-12-31-demo"\n')
    _deploy(tmp_path / "home")
    _plan(wt, "no-section")
    return wt


def _deploy(home: Path) -> None:
    for source in (CHECK, GUARD):
        target = home / source.relative_to(REPO / "unix/home")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, target)


def _plan(wt: Path, name: str, plan_id: str = "2026-12-31-demo") -> None:
    path = wt / f".planning/{plan_id}/task_plan.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (FIXTURES / f"plans/{name}.txt").read_text()
    path.write_text(
        text.replace("## Phases\n", "### Phase 1: Work\n- **Status:** in_progress\n", 1)
    )


def _edit(wt: Path, *paths: str, harness: str = "claude") -> dict[str, Any]:
    """One edit through the launcher the harness really runs. Its answer, or {} when the edit just goes through."""
    if harness == "claude":
        payload = {"tool_name": "Edit", "tool_input": {"file_path": str(wt / paths[0])}}
    else:
        body = "".join(f"*** Update File: {p}\n@@\n+x\n" for p in paths)
        return _codex_patch(wt, body)
    return _answer(wt, harness, payload)


def _codex_patch(wt: Path, body: str) -> dict[str, Any]:
    patch = f"*** Begin Patch\n{body}*** End Patch\n"
    payload = {"tool_name": "apply_patch", "tool_input": {"command": patch}}
    return _answer(wt, "codex", payload)


def _answer(wt: Path, harness: str, payload: dict[str, Any]) -> dict[str, Any]:
    command = _pwf_guard_command(ASSETS / harness / "dcg-hooks.json")
    done = _run_launcher(
        command, wt.parent / "home", json.dumps({**payload, "cwd": str(wt)})
    )
    return json.loads(done.stdout).get("hookSpecificOutput", {})


def _agy_edit(wt: Path, path: str) -> dict[str, Any]:
    payload = {
        "cwd": str(wt),
        "toolCall": {"name": "edit_file", "args": {"Path": path}},
    }
    done = subprocess.run(
        ["/usr/bin/python3", "-I", "-B", wt.parent / f"home/{GUARD_IN_HOME}"],
        input=json.dumps(payload),
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return json.loads(done.stdout)


GUARD_IN_HOME = GUARD.relative_to(REPO / "unix/home").as_posix()
CHECK_IN_HOME = CHECK.relative_to(REPO / "unix/home").as_posix()


def _commit_check(wt: Path, home: Path | None = None) -> subprocess.CompletedProcess:
    return _run((home or wt.parent / "home") / GUARD_IN_HOME, "--check-commit", cwd=wt)


def _stage(wt: Path, path: str, text: str) -> None:
    (wt / path).parent.mkdir(parents=True, exist_ok=True)
    (wt / path).write_text(text)
    _git(wt, "add", path, env=_clean_git_env())


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_first_edit_waits_for_the_plan(linked: Path, harness: str) -> None:
    refused = _edit(linked, "app.py", harness=harness)
    assert refused["permissionDecision"] == "deny"
    reason = refused["permissionDecisionReason"]
    assert ".planning/2026-12-31-demo/task_plan.md" in reason
    assert "- Owner requests: ..." in reason
    assert "attest-plan.sh --target 2026-12-31-demo" in reason
    _plan(linked, "short")
    assert _edit(linked, "app.py", harness=harness) == {}
    assert _edit(linked, "new.py", harness=harness)["permissionDecision"] == "deny"
    _plan(linked, "full")
    assert _edit(linked, "new.py", harness=harness) == {}


def test_agy_edit_waits_for_the_plan(linked: Path) -> None:
    assert _agy_edit(linked, "app.py")["decision"] == "deny"
    _plan(linked, "short")
    assert _agy_edit(linked, "app.py") == {"decision": "allow"}


@pytest.mark.parametrize(
    "path",
    [
        ".planning/2026-12-31-demo/task_plan.md",
        "mise.local.toml",
        "docs/guide.md",
        "tests/test_app.py",
        "existing-solutions.json",
    ],
)
def test_never_refused(linked: Path, path: str) -> None:
    assert _edit(linked, path) == {}


def test_patch_with_one_new_script_is_refused(linked: Path) -> None:
    _plan(linked, "short")
    assert _edit(linked, "app.py", "docs/guide.md", harness="codex") == {}
    refused = _edit(linked, "app.py", "new.py", harness="codex")
    assert "new.py is a new script" in refused["permissionDecisionReason"]


def test_lines_written_through_the_shell_count(linked: Path) -> None:
    _plan(linked, "short")
    (linked / "app.py").write_text("x = 1\n" * 51)
    assert (
        "51 added lines" in _edit(linked, "app.py")["permissionDecisionReason"]
    )  # tracked, not staged
    _git(linked, "checkout", "--", "app.py", env=_clean_git_env())
    (linked / "other.py").write_text("x = 1\n")
    assert (
        "other.py is a new script"
        in _edit(linked, "app.py")["permissionDecisionReason"]
    )  # untracked


def test_what_never_becomes_part_of_the_change_does_not_count(linked: Path) -> None:
    env = _clean_git_env()
    with (linked / ".gitignore").open("a") as ignored:
        ignored.write(".cache/\n")
    assert _edit(linked, ".cache/probe.py") == {}
    assert _edit(linked, '.cache/a "quoted" name.py') == {}
    _init_temp_git_repo(linked / "clone", env)
    (linked / "links").mkdir()
    (linked / "links/docs").symlink_to("../docs")
    assert _edit(linked, "data.json") == {}


def test_moved_script_is_not_a_new_one(linked: Path) -> None:
    _plan(linked, "short")
    body = "*** Update File: app.py\n*** Move to: moved.py\n@@\n+x\n"
    assert _codex_patch(linked, body) == {}
    from_tests = "*** Update File: tests/x.py\n*** Move to: moved.py\n@@\n+x\n"
    assert _codex_patch(linked, from_tests)["permissionDecision"] == "deny"
    (linked / "app.py").rename(linked / "moved.py")
    index = _git(linked, "ls-files", "-s", env=_clean_git_env())
    assert _edit(linked, "moved.py") == {}
    assert _edit(linked, "data.json") == {}
    assert _git(linked, "ls-files", "-s", env=_clean_git_env()) == index


def test_executable_moved_out_of_tests_is_a_new_script(linked: Path) -> None:
    env = _clean_git_env()
    _stage(linked, "tests/helper", "#!/bin/sh\n")
    (linked / "tests/helper").chmod(0o755)
    _git(linked, "add", "tests/helper", env=env)
    _git(linked, "commit", "-qm", "helper", env=env)
    _git(linked, "update-ref", "refs/remotes/origin/main", "HEAD", env=env)
    (linked / "share").mkdir()
    _git(linked, "mv", "tests/helper", "share/helper", env=env)
    assert "share/helper is a new script" in _commit_check(linked).stderr


def test_upper_layer_answers_only_for_its_own_work(linked: Path) -> None:
    env = _clean_git_env()

    def commit(path: str, text: str) -> None:
        _stage(linked, path, text)
        _git(linked, "commit", "-qm", path, env=env)

    def publish(name: str) -> None:
        _git(linked, "update-ref", f"refs/remotes/origin/{name}", "HEAD", env=env)

    def follow(name: str) -> None:
        _git(linked, "config", "remote.origin.url", ".", env=env)
        fetch = "+refs/heads/*:refs/remotes/origin/*"
        _git(linked, "config", "remote.origin.fetch", fetch, env=env)
        _git(linked, "branch", f"--set-upstream-to=origin/{name}", env=env)

    commit("lower.py", "x = 1\n")
    publish("wt/change")
    follow(
        "wt/change"
    )  # as after `git push -u`: its own upload doesn't settle a branch
    assert _edit(linked, "data.json")["permissionDecision"] == "deny"
    _git(linked, "checkout", "-qb", "wt/upper", env=env)
    assert _edit(linked, "data.json")["permissionDecision"] == "deny"
    follow("wt/change")
    assert _edit(linked, "data.json") == {}
    commit("docs/guide.md", "text\n")
    _plan(linked, "short")
    _stage(linked, "lower.py", "x = 9\n")  # as many lines as the layer below added
    assert _commit_check(linked).returncode == 0
    _git(linked, "reset", "-q", "--hard", env=env)
    _plan(linked, "no-section")

    # The layer below moves on, then main does, and each is merged here.
    _git(linked, "checkout", "-q", "wt/change", env=env)
    commit("lower.py", "x = 2\n")
    commit("lower2.py", "x = 1\n")
    publish("wt/change")
    _git(linked, "checkout", "-qb", "main-next", "origin/main", env=env)
    commit("from_main.py", "x = 1\n")
    publish("main")
    _git(linked, "checkout", "-q", "wt/upper", env=env)
    for merged in ("origin/wt/change", "origin/main"):
        assert _edit(linked, "data.json") == {}
        _git(linked, "merge", "-q", "--no-commit", "--no-ff", merged, env=env)
        done = _commit_check(linked)
        assert done.returncode == 0, done.stderr
        _git(linked, "commit", "-qm", "merge", env=env)
    assert _edit(linked, "data.json") == {}

    _stage(linked, "upper.py", "x = 1\n")
    assert "upper.py is a new script" in _commit_check(linked).stderr


def test_workflow_moved_out_of_docs_counts_whole(linked: Path) -> None:
    env = _clean_git_env()
    _stage(linked, "docs/ci.yml", "jobs:\n  one:\n    runs-on: ubuntu\n")
    _git(linked, "commit", "-qm", "sample", env=env)
    _git(linked, "update-ref", "refs/remotes/origin/main", "HEAD", env=env)
    _plan(linked, "short")
    (linked / ".github/workflows").mkdir(parents=True)
    _git(linked, "mv", "docs/ci.yml", ".github/workflows/ci.yml", env=env)
    assert "ci.yml gets a new job" in _commit_check(linked).stderr


def test_commit_judges_the_staged_mode(linked: Path) -> None:
    env = _clean_git_env()
    _stage(linked, "tests/helper", "#!/bin/sh\n")
    _git(linked, "update-index", "--chmod=+x", "tests/helper", env=env)
    _git(linked, "commit", "-qm", "helper", env=env)
    _git(linked, "update-ref", "refs/remotes/origin/main", "HEAD", env=env)
    (linked / "share").mkdir()
    _git(linked, "mv", "tests/helper", "share/helper", env=env)
    (linked / "share/helper").chmod(0o644)
    assert "share/helper is a new script" in _commit_check(linked).stderr


def test_git_that_fails_is_no_missing_settings_file(linked: Path) -> None:
    head = _git(linked, "rev-parse", "origin/main^{tree}", env=_clean_git_env())
    tree = (head if isinstance(head, str) else head.stdout).strip()
    objects = linked.parent.rglob(f"objects/{tree[:2]}/{tree[2:]}")
    next(objects).rename(linked.parent / "lost-object")
    assert _edit(linked, "app.py")["permissionDecision"] == "deny"


def test_slow_check_says_so_and_never_passes_a_commit(linked: Path) -> None:
    home = linked.parent / "home"
    (home / CHECK_IN_HOME).write_text("import time\ntime.sleep(20)\n")
    guard = home / GUARD_IN_HOME
    text = guard.read_text()
    assert text.count("EDIT_SECONDS = 6") == text.count("COMMIT_SECONDS = 60") == 1
    text = text.replace("EDIT_SECONDS = 6", "EDIT_SECONDS = 1")
    guard.write_text(text.replace("COMMIT_SECONDS = 60", "COMMIT_SECONDS = 1"))
    assert "took too long" in _edit(linked, "app.py")["additionalContext"]
    _stage(linked, "app.py", "x = 2\n")
    done = _commit_check(linked)
    assert done.returncode == 1
    assert "took too long" in done.stderr


def test_limits_come_from_main_not_from_the_layer_below(linked: Path) -> None:
    env = _clean_git_env()
    _stage(linked, "existing-solutions.json", '{"version": 1, "scripts": []}')
    _git(linked, "commit", "-qm", "loose limits", env=env)
    _git(linked, "update-ref", "refs/remotes/origin/wt/lower", "HEAD", env=env)
    _git(linked, "config", "remote.origin.url", ".", env=env)
    fetch = "+refs/heads/*:refs/remotes/origin/*"
    _git(linked, "config", "remote.origin.fetch", fetch, env=env)
    _git(linked, "branch", "--set-upstream-to=origin/wt/lower", env=env)
    assert _edit(linked, "upper.py")["permissionDecision"] == "deny"


def test_settings_that_cannot_be_read_are_refused(linked: Path) -> None:
    (linked / "existing-solutions.json").chmod(0)
    assert _edit(linked, "app.py")["permissionDecision"] == "deny"


def test_lines_of_a_binary_file_count(linked: Path) -> None:
    _plan(linked, "short")
    _stage(linked, "app.py", "x = 1\0\n" + "x = 1\n" * 51)
    assert "the limit is 50" in _commit_check(linked).stderr


def test_script_written_again_is_not_a_new_one(linked: Path) -> None:
    _plan(linked, "short")
    (linked / "app.py").unlink()
    assert _edit(linked, "app.py") == {}


def test_executable_without_a_known_name_is_tooling(linked: Path) -> None:
    script = linked / "launch"
    _stage(linked, "launch", "#!/bin/sh\n")
    script.chmod(0o755)
    _git(linked, "add", "launch", env=_clean_git_env())
    _git(linked, "commit", "-qm", "script", env=_clean_git_env())
    _git(linked, "update-ref", "refs/remotes/origin/main", "HEAD", env=_clean_git_env())
    assert _edit(linked, "launch")["permissionDecision"] == "deny"


@pytest.mark.parametrize("path", ["-x.py", "--plan=x.py"])
def test_name_that_looks_like_an_option_is_still_checked(
    linked: Path, path: str
) -> None:
    assert _edit(linked, path)["permissionDecision"] == "deny"


def test_project_without_settings_gets_one_hint(linked: Path) -> None:
    env = _clean_git_env()
    first = _git(linked, "rev-list", "--max-parents=0", "HEAD", env=env).strip()
    _git(linked, "update-ref", "refs/remotes/origin/main", first, env=env)
    _git(linked, "rm", "-q", "--cached", "existing-solutions.json", env=env)
    (linked / "existing-solutions.json").unlink()
    _git(linked, "commit", "-qm", "as in a project that has none", env=env)
    hint = _edit(linked, "app.py")
    assert "permissionDecision" not in hint and "hint" in hint["additionalContext"]
    assert _agy_edit(linked, "app.py")["decision"] == "allow"
    (linked / "app.py").write_text("print('started')\n")
    assert _edit(linked, "app.py") == {}
    # A launcher from before this change would turn a hint into a refusal, so it must not get one.
    _git(linked, "checkout", "--", "app.py", env=env)
    payload = {"tool_name": "Edit", "tool_input": {"file_path": str(linked / "app.py")}}
    done = subprocess.run(
        [
            "/usr/bin/python3",
            linked.parent / f"home/{GUARD_IN_HOME}",
            "--harness",
            "claude",
        ],
        input=json.dumps(payload),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert json.loads(done.stdout) == {}


def test_plan_from_before_the_start_date_is_left_alone(linked: Path) -> None:
    env = _clean_git_env()
    _stage(
        linked,
        "existing-solutions.json",
        '{"version": 1, "plans_since": "2027-01-01"}',
    )
    _git(linked, "commit", "-qm", "date", env=env)
    assert _edit(linked, "app.py")["permissionDecision"] == "deny"  # not on main yet
    _git(linked, "update-ref", "refs/remotes/origin/main", "HEAD", env=env)
    assert _edit(linked, "app.py") == {}
    (linked / "mise.local.toml").write_text('[env]\nPLAN_ID = "2027-01-01-demo"\n')
    _plan(linked, "no-section", "2027-01-01-demo")
    assert _edit(linked, "app.py")["permissionDecision"] == "deny"


def test_branch_cannot_loosen_its_own_limit(linked: Path) -> None:
    _plan(linked, "short")
    _stage(linked, "existing-solutions.json", '{"version": 1, "line_limit": 999}')
    _stage(linked, "app.py", "x = 1\n" * 51)
    assert "the limit is 50" in _commit_check(linked).stderr


def test_commit_sees_what_is_staged(linked: Path) -> None:
    (linked / "app.py").write_text("x = 1\n")
    assert _commit_check(linked).returncode == 0  # nothing staged
    _git(linked, "add", "app.py", env=_clean_git_env())
    refused = _commit_check(linked)
    assert refused.returncode == 1 and "task_plan.md" in refused.stderr
    _plan(linked, "short")
    assert _commit_check(linked).returncode == 0
    (linked / ".planning/2026-12-31-demo/task_plan.md").unlink()
    assert "no active plan" in _commit_check(linked).stderr


def test_commit_of_a_merge_does_not_count_the_work_of_main(linked: Path) -> None:
    env = _clean_git_env()
    main = linked.parent / "demo-repo"
    _stage(main, "from_main.py", "x = 1\n" * 90)
    _git(main, "commit", "-qm", "main moves on", env=env)
    _git(main, "update-ref", "refs/remotes/origin/main", "HEAD", env=env)
    _stage(linked, "docs/guide.md", "# Changed\n")
    _git(linked, "commit", "-qm", "docs", env=env)
    _git(linked, "merge", "--no-commit", "--no-ff", "origin/main", env=env)
    done = _commit_check(linked)
    assert done.returncode == 0, done.stderr


def test_broken_check_warns_at_the_edit_and_can_be_repaired(linked: Path) -> None:
    """Broken on main: edits go on with a warning, and a commit passes with the repaired copy of the worktree."""
    home, repaired = linked.parent / "home", linked / "unix/home"
    (home / CHECK_IN_HOME).write_text(BROKEN)
    _plan(linked, "short")
    warned = _edit(linked, "app.py")
    assert "permissionDecision" not in warned and "NOT" in warned["additionalContext"]
    assert "NOT" in _agy_edit(linked, "app.py")["reason"]
    _stage(linked, "app.py", "x = 1\n")
    refused = _commit_check(linked)
    assert refused.returncode == 1 and "is broken" in refused.stderr
    _deploy(repaired)
    assert _commit_check(linked, repaired).returncode == 0


def test_codex_gets_no_hint(linked: Path) -> None:
    (linked.parent / "home" / CHECK_IN_HOME).write_text(BROKEN)
    assert _edit(linked, "app.py", harness="codex") == {}


HINT = {"hookEventName": "PreToolUse", "additionalContext": "a hint"}
DENY = {"hookEventName": "PreToolUse", "permissionDecision": "deny"}


@pytest.mark.parametrize(
    ("harness", "answer", "passes"),
    [
        ("claude", {"hookSpecificOutput": HINT}, True),
        ("codex", {"hookSpecificOutput": HINT}, False),
        (
            "claude",
            {"hookSpecificOutput": {**HINT, "permissionDecision": "allow"}},
            False,
        ),
        ("claude", {"hookSpecificOutput": {"additionalContext": "a hint"}}, False),
        ("claude", {"hookSpecificOutput": {**HINT, "updatedInput": {}}}, False),
        ("claude", {"hookSpecificOutput": {**HINT, **DENY}}, True),
    ],
)
def test_launcher_lets_only_a_plain_hint_or_a_refusal_through(
    tmp_path: Path, harness: str, answer: dict[str, Any], passes: bool
) -> None:
    hook = tmp_path / GUARD_IN_HOME
    hook.parent.mkdir(parents=True)
    hook.write_text(f"print({json.dumps(answer)!r})\n")
    command = _pwf_guard_command(ASSETS / harness / "dcg-hooks.json")
    out = json.loads(_run_launcher(command, tmp_path, "{}").stdout)
    if passes:
        assert out == answer
    else:
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_broken_plan_is_refused_not_warned_about(linked: Path) -> None:
    (linked / ".planning/2026-12-31-demo/task_plan.md").write_bytes(
        ISSUE_LINE.encode() + b"### Phase 1: Work\n- **Status:** in_progress\n\xff\n"
    )
    refused = _edit(linked, "app.py")
    assert refused["permissionDecision"] == "deny"
    assert "cannot be read" in refused["permissionDecisionReason"]
    _stage(linked, "app.py", "x = 1\n")
    assert _commit_check(linked).returncode == 1


def test_broken_settings_stop_everybody_but_the_repair(linked: Path) -> None:
    env = _clean_git_env()
    _plan(linked, "short")
    _stage(linked, "existing-solutions.json", '{"version": 1, "typo": 5}')
    assert "unknown key: typo" in _commit_check(linked).stderr  # never reaches main
    bad_byte = b'{"version": 1, "tooling": ["lib/\xff"]}'
    (linked / "existing-solutions.json").write_bytes(bad_byte)
    refused = _edit(linked, "app.py")["permissionDecisionReason"]
    assert "existing-solutions.json is not valid UTF-8" in refused
    _git(linked, "add", "existing-solutions.json", env=_clean_git_env())
    assert "not valid UTF-8" in _commit_check(linked).stderr
    _git(linked, "commit", "-qm", "broken settings", env=env)
    _git(linked, "update-ref", "refs/remotes/origin/main", "HEAD", env=env)
    assert _edit(linked, "app.py")["permissionDecision"] == "deny"
    assert _edit(linked, "existing-solutions.json") == {}
    for repaired in (SETTINGS, '{"version": 1, "line_limit": 9999}'):
        _stage(linked, "existing-solutions.json", repaired)
        _stage(linked, "app.py", "x = 1\n")
        assert _edit(linked, "app.py") == {}
        assert _commit_check(linked).returncode == 0
        _stage(linked, "app.py", "x = 1\n" * 51)
        refused = _commit_check(linked).stderr
        assert "the limit is 50" in refused
        assert "broken on main, so the built-in limits apply" in refused
