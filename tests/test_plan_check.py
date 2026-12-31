"""Exercise the same worktree, plan and host contracts at Stop, compaction and ship."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_pr_ship_receipts import EMPTY_TABLE, PLAN, ROOT, Repo, seed_learn

HOME_FILES = ROOT / "unix/home"
LEARN = ".config/mise/assets/hooks/portable-learn-hook.py"
AGY = ".gemini/config/hooks/post-task-learn.py"
COMPACT = ".local/share/claude-mods/compact-rulings/hooks/precompact_rulings.py"
PRIVATE = "private-plan-text-do-not-emit"
BODY = f"# {PRIVATE}\n## Current Phase\nPhase 1\n### Phase 1\n- **Status:** in_progress\n{EMPTY_TABLE}"
TEMPLATE = "# Findings & Decisions\n## Research Findings\n-\n| Decision | Rationale |\n|---|---|\n"
POINTER = "See proof.md\n"
HOSTS = ("claude", "codex", "agy")


def sign(folder: Path, body: str = BODY) -> None:
    (folder / "task_plan.md").write_text(body)
    digest = hashlib.sha256(body.encode()).hexdigest()
    (folder / ".attestation").write_text(digest + "\n")


@pytest.fixture
def lane(tmp_path):
    repo = Repo(tmp_path)
    repo.env.update(AGY_LEARN_STATE_DIR=str(tmp_path / "learn"), PLAN_ID="inherited")
    for var in ("PLANNING_DISABLED", "PWF_PLAN_ROOT", "CLAUDE_CODE_ENTRYPOINT"):
        repo.env.pop(var, None)
    home = Path(repo.env["HOME"])
    hook = home / LEARN
    hook.parent.mkdir(parents=True)
    hook.symlink_to(HOME_FILES / LEARN)
    store = home / ".local/share/agy-pwf/current"
    pkg = store / ".agents/skills/planning-with-files"
    (pkg / "scripts").mkdir(parents=True)
    (pkg / "templates").mkdir()
    (pkg / "templates/findings.md").write_text(TEMPLATE)
    (store / ".agy-pwf-release.json").write_text(
        json.dumps({"skill_pkg_rel": str(pkg.relative_to(store))})
    )
    # Fake the upstream frame with a deliberately different limit. No preview text may escape.
    (pkg / "scripts/inject-plan.py").write_text(
        "from pathlib import Path\n"
        "data = Path('task_plan.md').read_bytes()\n"
        "flag = str(len(data.splitlines()) > 13).lower()\n"
        "print('===BEGIN-PWF-DATA kind=plan nonce=test bytes=1 sha256=x truncated=' + flag + '===')\n"
        "print(data.decode())\n"
    )
    (repo.work / "mise.local.toml").write_text(f'[env]\nPLAN_ID = "{PLAN}"\n')
    repo.commit(".mode", "autonomous\n")
    folder = repo.work / ".planning" / PLAN
    folder.mkdir(parents=True)
    (folder / ".mode").write_text("autonomous\n")
    sign(folder)
    (folder / "findings.md").write_text(TEMPLATE)
    (folder / "progress.md").write_text("## Session\n")
    seed_learn(repo.env, repo.work, timestamp_unix_ns=time.time_ns())
    return repo, folder, pkg


def fire(repo, host, event, *, raw=False, **extra):
    payload = {
        "cwd": str(repo.work),
        "session_id": "one",
        "hook_event_name": event,
        "stop_hook_active": False,
    }
    args = [
        LEARN,
        "--harness",
        host,
        "--event",
        {
            "Stop": "stop",
            "SessionStart": "session-start",
            "PreCompact": "precompact",
        }.get(event, event),
    ]
    if host == "agy":
        payload = {
            "cwd": str(repo.work),
            "hookEventName": event,
            "conversationId": "one",
            "rootConversationId": "one",
            "executionNum": 0,
            "continuationActive": False,
            "fullyIdle": True,
            "terminationReason": "NO_TOOL_CALL",
        }
        args = [AGY] + (["--session-start"] if event == "SessionStart" else [])
    elif host == "claude" and event == "PreCompact":
        args = [COMPACT]
    elif (
        host == "codex" and event == "SessionStart" and extra.get("source") == "compact"
    ):
        args = [COMPACT, "--codex-session-start"]
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(HOME_FILES / args[0]), *args[1:]],
        input=json.dumps({**payload, **extra}),
        env=repo.env,
        text=True,
        cwd=repo.work,
        capture_output=True,
        check=True,
        timeout=8,
    )
    assert PRIVATE not in result.stderr + result.stdout
    if raw:
        return result
    return json.loads(result.stdout)


@pytest.mark.parametrize("host", HOSTS)
def test_stop_is_bounded_and_a_clean_session_stops_immediately(lane, host):
    repo, folder, _ = lane
    fire(repo, host, "SessionStart")
    assert not fire(repo, host, "Stop")
    repo.commit("change.txt", "first")
    first = fire(repo, host, "Stop")
    assert first["decision"] == ("continue" if host == "agy" else "block")
    assert "findings.md" in first["reason"]
    repo.commit("change.txt", "second")
    assert not fire(repo, host, "Stop")  # same gap and files, even after another commit
    (folder / ".attestation").write_text("stale")
    (repo.work / "new.txt").write_text("work")
    loop = {"continuationActive": True} if host == "agy" else {"stop_hook_active": True}
    assert not fire(repo, host, "Stop", **loop)
    (folder / "findings.md").write_text(POINTER)
    sign(folder)
    assert not fire(repo, host, "Stop", **loop)
    fire(
        repo,
        host,
        "SessionStart",
        session_id="two",
        conversationId="two",
        rootConversationId="two",
    )
    repo.commit("change.txt", "third")
    assert not fire(
        repo,
        host,
        "Stop",
        session_id="two",
        conversationId="two",
        rootConversationId="two",
    )


@pytest.mark.parametrize("host", HOSTS)
def test_summary_is_advisory_and_does_not_use_the_stop_retry(lane, host):
    repo, _, _ = lane
    fire(repo, host, "SessionStart")
    (repo.work / "README.md").write_text("changed\n")
    event = "PreInvocation" if host == "agy" else "PreCompact"
    output = fire(repo, host, event, raw=True).stdout
    assert "findings.md" in output
    assert "decision" not in output
    if host == "agy":
        assert "injectSteps" in output
        assert fire(repo, host, event) == {}
    if host == "codex":
        assert "systemMessage" in json.loads(output)
        assert (
            "findings.md"
            in fire(repo, host, "SessionStart", source="compact")["hookSpecificOutput"][
                "additionalContext"
            ]
        )
    assert "findings.md" in fire(repo, host, "Stop")["reason"]


@pytest.mark.parametrize("host", HOSTS)
def test_inherited_work_and_other_sessions_are_not_our_work(lane, host):
    repo, folder, _ = lane
    (repo.work / "README.md").write_text("already dirty")
    fire(repo, host, "SessionStart")
    assert not fire(repo, host, "Stop")
    (repo.work / "README.md").write_text("a new edit in the same file")
    child = {"rootConversationId": "parent"} if host == "agy" else {"agent_id": "child"}
    assert not fire(repo, host, "Stop", **child)
    repo.env["PLANNING_DISABLED"] = "1"
    assert not fire(repo, host, "Stop")
    del repo.env["PLANNING_DISABLED"]
    assert "findings.md" in fire(repo, host, "Stop")["reason"]
    (folder / ".attestation").unlink()
    (folder / "progress.md").write_text("checkpoint\n" * 8)
    assert "attest-plan.sh --target " + PLAN in fire(repo, host, "Stop")["reason"]


def test_ship_lists_all_gaps_without_content_and_recovers(lane):
    repo, folder, _ = lane
    decision_file = folder / "decision-ids-demo.md"
    decision_file.write_text("D201-D203 first\nD204 next\nD205 more\n")
    requests = folder / "requests.md"
    requests.write_text(
        "Decision list (`decision-ids-demo.md`)\n| D201-D202 D204 | see D203 and D205 |\n"
    )
    (folder / "ledger-main.jsonl").write_text(
        json.dumps({"event": "error", "summary": PRIVATE}) + "\n"
    )
    plan = folder / "task_plan.md"
    plan.write_text(BODY + "extra detail\n" * 7)
    os.utime(plan, (10, 10))
    red = repo.gate()
    assert red.returncode == 1
    for part in (
        "findings.md",
        "Errors Encountered",
        "requests.md",
        "2 missing",
        "stale",
        "truncated",
        f"attest-plan.sh --target {PLAN}",
    ):
        assert part in red.stderr, red.stderr
    assert PRIVATE not in red.stderr + red.stdout
    requests.write_text(requests.read_text() + "| D203 D205 | handled |\n")
    sign(folder, BODY + f"| {PRIVATE} | resolved |\n")
    (folder / "findings.md").write_text(POINTER)
    green = repo.gate()
    assert green.returncode == 0, green.stderr


def test_explicit_progress_errors_count_and_prose_does_not(lane):
    repo, folder, _ = lane
    (folder / "findings.md").write_text(POINTER)
    (folder / "progress.md").write_text(
        "Tests check failures.\n### Errors\n| Error | Resolution |\n|----|----|\n"
    )
    assert repo.gate().returncode == 0
    (folder / "progress.md").write_text(
        "### Errors\n| Error | Resolution |\n|----|----|\n| failed | retried |\n"
    )
    assert "Errors Encountered" in repo.gate().stderr
    sign(folder, BODY + "| none | n/a |\n")
    assert repo.gate().returncode == 1
    sign(folder, BODY + "| retried | passed |\n")
    assert repo.gate().returncode == 0


@pytest.mark.parametrize("host", HOSTS)
def test_injector_failure_does_not_hold_the_session_but_prevents_ship(lane, host):
    repo, _, pkg = lane
    fire(repo, host, "SessionStart")
    (pkg / "scripts/inject-plan.py").write_text(f"raise ValueError('{PRIVATE}')\n")
    repo.commit("x", "new change")
    result = fire(repo, host, "Stop", raw=True)
    assert json.loads(result.stdout) == {}
    assert "plan check" in result.stderr.lower()
    red = repo.gate()
    assert red.returncode == 1 and "bootstrap:agy-pwf" in red.stderr
    assert PRIVATE not in red.stderr + red.stdout


@pytest.mark.parametrize(
    ("host", "command"),
    [
        ("claude", "/bin/claude --verbose --print=task"),
        ("codex", "/bin/codex --no-daemon exec task"),
        ("codex", "codex -p prepush -s read-only exec review --json"),
        ("codex", "codex --model example exec task"),
        ("agy", "agy -p task"),
    ],
)
def test_one_shot_does_not_inherit_an_interactive_baseline(
    lane, tmp_path, host, command
):
    repo, _, _ = lane
    fire(repo, host, "SessionStart")
    probe = tmp_path / "ps"
    probe.write_text(f"#!/bin/sh\necho '{command}'\n")
    probe.chmod(0o700)
    repo.env["PATH"] = str(tmp_path) + os.pathsep + repo.env["PATH"]
    fire(repo, host, "SessionStart")
    repo.commit("one-shot.txt", "change")
    assert not fire(repo, host, "Stop")


def test_agy_workspace_only_and_nonfinal_stop(lane):
    repo, _, _ = lane
    scope = {"workspacePaths": [str(repo.work)], "cwd": ""}
    fire(repo, "agy", "SessionStart", **scope)
    for field in (
        {"fullyIdle": False},
        {"terminationReason": "ERROR"},
        {"executionNum": 1},
    ):
        (repo.work / "new.txt").write_text(str(field))
        assert not fire(repo, "agy", "Stop", **scope, **field)
    assert fire(repo, "agy", "Stop", **scope)["decision"] == "continue"


def test_no_start_and_compaction_does_not_clear_work(lane):
    repo, _, _ = lane
    assert not fire(repo, "codex", "Stop")
    fire(repo, "codex", "SessionStart")
    repo.commit("new.txt", "changed")
    fire(repo, "codex", "SessionStart", source="compact")
    assert "findings.md" in fire(repo, "codex", "Stop")["reason"]


def test_resume_preserves_an_interrupted_turn(lane):
    repo, _, _ = lane
    fire(repo, "claude", "SessionStart")
    repo.commit("changed.txt", "work")
    fire(repo, "claude", "SessionStart", source="resume")
    assert "findings.md" in fire(repo, "claude", "Stop")["reason"]


def test_progress_can_accumulate_across_turns(lane):
    repo, folder, _ = lane
    progress = folder / "progress.md"
    initial = progress.read_text()
    fire(repo, "codex", "SessionStart")
    for n in (3, 4, 5):
        progress.write_text(initial + "result\n" * n)
        assert bool(fire(repo, "codex", "Stop").get("decision")) == (n == 5)


@pytest.mark.parametrize("heading", ["## Error Log", "## Errors", "### Errors  "])
def test_error_evidence_ignores_column_labels(lane, heading):
    repo, folder, _ = lane
    (folder / "findings.md").write_text(POINTER)
    log = folder / "progress.md"
    table = (
        heading + "\n| Timestamp | Error | Attempt | Resolution |\n|---|---|---|---|\n"
    )
    log.write_text(table + "| | | 1 | |\n")
    assert repo.gate().returncode == 0
    log.write_text(table + "| 12:30 | failed | 1 | retried |\n")
    body = BODY.replace("| Error |", "| Date |")
    sign(folder, body)
    assert "Errors Encountered" in repo.gate().stderr
    sign(folder, body + "| 12:30 | retry passed |\n")
    assert repo.gate().returncode == 0


def test_state_failure_is_private_and_nonblocking(lane, tmp_path):
    repo, _, _ = lane
    fire(repo, "claude", "SessionStart")
    (state,) = (tmp_path / "learn").glob("pwf-*")
    marker = tmp_path / "marker"
    marker.write_text(PRIVATE)
    state.unlink()
    state.symlink_to(marker)
    repo.commit("new.txt", "changed")
    result = fire(repo, "claude", "Stop", raw=True)
    assert not json.loads(result.stdout)
    assert "Plan check skipped" in result.stderr
    assert marker.read_text() == PRIVATE


def test_missing_phase_and_unreadable_ledger_fail_closed(lane):
    repo, folder, _ = lane
    sign(folder, "# Plan\n")
    assert "phase status" in repo.gate().stderr
    sign(folder)
    (folder / "findings.md").write_text(POINTER)
    (folder / "ledger-main.jsonl").write_text(PRIVATE)
    result = repo.gate()
    assert result.returncode == 1 and "Plan check failed" in result.stderr
    assert PRIVATE not in result.stderr + result.stdout


def test_untouched_template_variants_are_not_results(lane):
    repo, folder, pkg = lane
    analytics = (
        "# Findings & Decisions\n## Data Sources\n  Describe the sources here.\n"
    )
    (pkg / "templates/analytics_findings.md").write_text(analytics)
    quick = "# Findings & Decisions\n\n[Record constraints, decisions and sources.]\n"
    for starter in (quick, analytics, "", "  \n-\n"):
        (folder / "findings.md").write_text(starter)
        result = repo.gate()
        assert result.returncode == 1 and "findings.md" in result.stderr
    (folder / "findings.md").write_text(analytics + POINTER)
    assert repo.gate().returncode == 0


def test_lead_only_and_named_list_confined_to_local_files(lane, tmp_path):
    repo, folder, _ = lane
    repo.env.pop("DOTFILES_SCRATCH_ROOT", None)
    (folder / "findings.md").write_text(POINTER)
    outside = tmp_path / "decisions.md"
    outside.write_text("D202 " + PRIVATE)
    sign(folder, BODY + f"See the decision list (`{outside}`)\n")
    assert repo.gate().returncode == 0
    (folder / "requests.md").write_text("| D201 | row |\n")
    blocked = repo.gate()
    assert blocked.returncode == 1 and "decision list" in blocked.stderr
    assert PRIVATE not in blocked.stderr + blocked.stdout
    repo.env["DOTFILES_SCRATCH_ROOT"] = str(tmp_path)
    missing = repo.gate()
    assert missing.returncode == 1 and "1 missing" in missing.stderr
    assert PRIVATE not in missing.stderr + missing.stdout
    (folder / "requests.md").write_text("| D201 D202 | grouped row |\n")
    assert repo.gate().returncode == 0


def test_named_decisions_log_and_markdown_lists(lane):
    repo, folder, _ = lane
    (folder / "findings.md").write_text(POINTER)
    (folder / "decisions-log.md").write_text("- D202-204 next\n**D205** last\n")
    requests = folder / "requests.md"
    requests.write_text("See [log](decisions-log.md)\n| D202 | notes D203 |\n")
    assert "3 missing decisions" in repo.gate().stderr
    requests.write_text(requests.read_text() + "| D203-205 | addressed |\n")
    assert repo.gate().returncode == 0


def test_finished_rows_moved_to_requests_done_still_count(lane):
    repo, folder, _ = lane
    (folder / "findings.md").write_text(POINTER)
    (folder / "decisions-log.md").write_text("- D202-205 next\n")
    (folder / "requests.md").write_text("See [log](decisions-log.md)\n| D202 | open |")
    done = folder / "requests-done.md"
    done.write_text("| D203-204 | done, see D205 |\n")
    red = repo.gate()
    assert red.returncode == 1 and "1 missing decisions" in red.stderr
    done.write_text("| D203-204 | done |\n| D205-2 | part 2 |\n")
    assert repo.gate().returncode == 0
    done.unlink()
    done.symlink_to(folder / "gone.md")
    broken = repo.gate()
    assert broken.returncode == 1 and "Plan check failed" in broken.stderr
    fire(repo, "claude", "SessionStart")
    repo.commit("new.txt", "changed")
    stop = fire(repo, "claude", "Stop", raw=True)
    assert not json.loads(stop.stdout) and "Plan check skipped" in stop.stderr
