"""compact-rulings PreCompact hook: plan and worktree resolution, output shape (refs #711)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "unix/home/.local/share/claude-mods/compact-rulings/hooks/precompact_rulings.py"
)


def run_hook(
    payload: str, env_plan: str | None = None, *args: str
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "PLAN_ID"}
    if env_plan is not None:
        env["PLAN_ID"] = env_plan
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), *args],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def make_worktree(tmp_path: Path, plan_id: str, plan: str) -> Path:
    """A linked-worktree layout: `.git` is a file pointing at a gitdir holding HEAD."""
    gitdir = tmp_path / "main.git/worktrees/wt"
    gitdir.mkdir(parents=True)
    (gitdir / "HEAD").write_text("ref: refs/heads/wt/demo\n")
    top = tmp_path / "wt"
    (top / ".planning" / plan_id).mkdir(parents=True)
    (top / ".git").write_text(f"gitdir: {gitdir}\n")
    (top / "mise.local.toml").write_text(f'[env]\nPLAN_ID = "{plan_id}"\n')
    (top / ".planning" / plan_id / "task_plan.md").write_text(plan)
    return top


def test_worktree_plan_open_lines_and_subagent_tag(tmp_path: Path) -> None:
    plan = (
        "# Plan\n\n## Open requests\n"
        '- [ ] R-1 · 2026-12-19 · "Built-in default + compact_prompt" · #1004\n'
        "note under open requests\n\n### Phase 1\n- [x] done item\n- [ ] Ship PR #42\n"
    )
    top = make_worktree(tmp_path, "2026-12-19-demo", plan)
    (top / "sub").mkdir()
    payload = {
        "cwd": str(top / "sub"),
        "agent_id": "a1",
        "agent_type": "general-purpose",
    }
    proc = run_hook(json.dumps(payload))
    assert proc.returncode == 0
    out = proc.stdout
    assert out.startswith("Compaction instructions (dotfiles-v2 compact-rulings):")
    assert f"Checkout in this session: {top} (branch wt/demo)" in out
    assert "PLAN_ID=2026-12-19-demo" in out
    assert '- [ ] R-1 · 2026-12-19 · "Built-in default + compact_prompt" · #1004' in out
    assert "note under open requests" in out
    assert "- [ ] Ship PR #42" in out
    assert "done item" not in out
    assert "agent_type general-purpose, agent_id a1" in out


def test_traversal_plan_id_is_ignored_and_bad_input_still_exits_zero(
    tmp_path: Path,
) -> None:
    top = make_worktree(tmp_path, "real", "- [ ] only plan\n")
    (top / "mise.local.toml").unlink()
    proc = run_hook(json.dumps({"cwd": str(top)}), env_plan="../../etc")
    assert proc.returncode == 0
    assert "PLAN_ID=real" in proc.stdout  # falls through to the sole plan
    bad = run_hook("not json")
    assert bad.returncode == 0
    assert bad.stdout.startswith("Compaction instructions")


def test_output_stays_under_the_10000_character_cap(tmp_path: Path) -> None:
    plan = "".join(f"- [ ] item {i} " + "x" * 200 + "\n" for i in range(400))
    top = make_worktree(tmp_path, "big", plan)
    proc = run_hook(json.dumps({"cwd": str(top)}))
    assert proc.returncode == 0
    assert len(proc.stdout) < 10000
    assert "more open lines omitted" in proc.stdout
    assert proc.stdout.rstrip().endswith("task_plan.md]")


def test_hash_request_lines_stay_and_only_the_env_table_pin_counts(
    tmp_path: Path,
) -> None:
    plan = "## Open requests\n#711 owner: use option B\n- [ ] R-2 · later line\n"
    top = make_worktree(tmp_path, "new", plan)
    (top / ".planning/old").mkdir()
    (top / ".planning/old/task_plan.md").write_text("- [ ] stale plan\n")
    (top / "mise.local.toml").write_text(
        '[tools]\nPLAN_ID = "old"\n\n[env]\nPLAN_ID = "new"\n'
    )
    proc = run_hook(json.dumps({"cwd": str(top)}))
    assert proc.returncode == 0
    assert "PLAN_ID=new" in proc.stdout
    assert "#711 owner: use option B" in proc.stdout
    assert "- [ ] R-2 · later line" in proc.stdout
    assert "stale plan" not in proc.stdout


def test_worktree_pin_beats_inherited_env_plan_id(tmp_path: Path) -> None:
    """agy-pwf-guard order: the worktree's own pin wins, and a pin naming no plan resolves to none."""
    top = make_worktree(tmp_path, "pinned", "- [ ] pinned item\n")
    (top / ".planning/inherited").mkdir()
    (top / ".planning/inherited/task_plan.md").write_text("- [ ] inherited item\n")
    proc = run_hook(json.dumps({"cwd": str(top)}), env_plan="inherited")
    assert "PLAN_ID=pinned" in proc.stdout
    assert "inherited item" not in proc.stdout
    (top / "mise.local.toml").write_text('[env]\nPLAN_ID = "gone"\n')
    proc = run_hook(json.dumps({"cwd": str(top)}), env_plan="inherited")
    assert proc.returncode == 0
    assert "Active plan" not in proc.stdout


def test_codex_session_start_reinjects_only_after_compaction(tmp_path: Path) -> None:
    top = make_worktree(tmp_path, "demo", "## Open requests\n- [ ] R-5 · re-inject\n")
    compact = {"hook_event_name": "SessionStart", "source": "compact", "cwd": str(top)}
    proc = run_hook(json.dumps(compact), None, "--codex-session-start")
    assert proc.returncode == 0
    hso = json.loads(proc.stdout)["hookSpecificOutput"]
    assert hso["hookEventName"] == "SessionStart"
    ctx = hso["additionalContext"]
    assert ctx.startswith(
        "Context re-injected after compaction (dotfiles-v2 compact-rulings):"
    )
    assert "PLAN_ID=demo" in ctx
    assert "- [ ] R-5 · re-inject" in ctx
    for payload in (json.dumps({"source": "startup", "cwd": str(top)}), "not json"):
        other = run_hook(payload, None, "--codex-session-start")
        assert other.returncode == 0
        assert other.stdout.strip() == "{}"
    big = make_worktree(
        tmp_path / "b",
        "big",
        "".join(f"- [ ] item {i} " + "\u00e9" * 200 + "\n" for i in range(400)),
    )
    out = run_hook(
        json.dumps({**compact, "cwd": str(big)}), None, "--codex-session-start"
    ).stdout
    ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert (
        len(ctx.encode("utf-8")) <= 8000
    )  # Codex spills context past 2,500 tokens (~10,000 bytes)
    assert "more open lines omitted" in ctx
