"""Build EGM reprioritization briefs from live state and optionally run them."""

# ruff: noqa: T201 -- this task prints briefs and critic summaries.

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sweep_families

SCHEMA = "dotfiles-v2/sweep-reprioritize/1"
HARNESS_PATHS = (
    "unix/home/.agents",
    "unix/home/.claude",
    "unix/home/.codex",
    "unix/home/.gemini",
    "unix/home/.config/mise/assets",
)
DESIGN_MODEL = "opencode/subq-savant-1.4-free#max"
READINESS_MODEL = "opencode/muse-ember-1.1-free#max"
HARDWARE_LANES = (
    "pc: amd64 Ubuntu containers and self-hosted runners; no compiler pin on the host (D120).",
    "mac: arm64 container through the desktop-linux Docker context.",
    "vm: arm64 Tart macOS guest; cannot run Docker (kern.hv_support=0).",
    "Shared gates serialize through gate:slot; never start two full suites at once.",
)
ISSUE_REPOS = (
    "ray-manaloto/dotfiles-v2",
    "ray-manaloto/knowledge-base-v2",
    "ray-manaloto/shipkit",
    "ray-manaloto/hk-config",
    "ray-manaloto/renovate-config",
    "ray-manaloto/toolchains",
    "ray-manaloto/skills",
)
ISSUE_FETCH_LIMIT = 200
ISSUE_RENDER_LIMIT = 50
RATE_LIMIT = re.compile(r"\b429\b|rate.?limit|too many requests", re.I)
MODEL_MISSING = re.compile(
    r"unknown model|model[^\n]*(not found|missing|unknown)|invalid model", re.I
)
STATUS_LINE = re.compile(
    r"^\s*(?:-\s+)?(?:\*\*Status:\*\*\s+in_progress|\[in_progress\])"
)
LAYER_TITLES = (
    ("Mission anchor", "mission_anchor"),
    ("Open PRs", "open_prs"),
    ("Open issue backlog", "open_issues"),
    ("Worktrees", "worktrees"),
    ("Running pieces (task_plan.md)", "running_pieces"),
    ("Hardware lane constraints", "hardware_lanes"),
)
CRITICS = {
    "design": {
        "title": "egm-design (hostile)",
        "model": DESIGN_MODEL,
        "persona": "You are the EGM design critic in hostile mode.",
        "asks": [
            "Attack the current sequencing and scope; assume the plan is wrong "
            "until the evidence says otherwise.",
            "Name every ordering assumption that could break, and what breaks it.",
            "Flag work that should not be built at all, and hidden coupling "
            "between families.",
            "Flag open issues now superseded by in-flight or landed work "
            "(duplicate-work risk) and expected features no stream covers "
            "(lost-work risk).",
            "Decide keep / reorder / add / drop for each item you rank.",
        ],
    },
    "readiness": {
        "title": "egm-implementation-readiness",
        "model": READINESS_MODEL,
        "persona": "You are the EGM implementation-readiness critic.",
        "asks": [
            "Decide whether the next piece can actually start now: blockers, "
            "missing preconditions, credential scope, lane capacity.",
            "Name what must be true before dispatch, and the cheapest check for each.",
            "Flag work with no testable acceptance or no owner decision behind it.",
            "Disposition every open issue in the backlog: keep / "
            "close-superseded / needs-work, each with evidence.",
            "Decide keep / reorder / add / drop for each item you rank.",
        ],
    },
}


def which(name: str) -> str | None:
    """Locate an executable (a seam for tests)."""
    return shutil.which(name)


def run(argv, cwd, timeout, input=None):
    """Run a child process read-only (a seam for tests)."""
    return subprocess.run(
        argv,
        cwd=cwd,
        timeout=timeout,
        input=input,
        capture_output=True,
        text=True,
        check=False,
    )


def now_utc():
    """Current UTC time (a seam for tests)."""
    return datetime.now(UTC)


def unique_report_path(reviews_dir: Path, moment=None, pid=None, suffix_ns=None):
    """Per-invocation unique report path: ``reprioritize-<UTCts>-<pid>-<ns>.md``."""
    moment = moment or now_utc()
    pid = os.getpid() if pid is None else pid
    suffix_ns = time.time_ns() if suffix_ns is None else suffix_ns
    stamp = moment.strftime("%Y%m%dT%H%M%SZ")
    return reviews_dir / f"reprioritize-{stamp}-{pid}-{suffix_ns}.md"


def tail(text: str, limit: int = 1200) -> str:
    """Keep the last lines of a diagnostic, bounded."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return "..." + text[-limit:]


def git_trees(repo: Path) -> dict:
    """Stamp the five harness trees from the committed HEAD."""
    trees = {}
    for path in HARNESS_PATHS:
        try:
            proc = run(["git", "ls-tree", "HEAD", "--", path], cwd=repo, timeout=20)
        except OSError, subprocess.SubprocessError:
            trees[path] = "unavailable"
            continue
        if proc.returncode != 0:
            trees[path] = "unavailable"
        else:
            trees[path] = proc.stdout.strip() or "missing"
    return trees


def opencode_version() -> str:
    """Read the active OpenCode CLI version."""
    executable = which("opencode")
    if not executable:
        return "unavailable"
    try:
        proc = run([executable, "--version"], cwd=Path("/"), timeout=20)
    except OSError, subprocess.SubprocessError:
        return "unavailable"
    lines = (proc.stdout or "").strip().splitlines()
    if proc.returncode == 0 and lines:
        return lines[0].strip()
    return "unavailable"


def plugin_entries(data) -> list:
    """Normalize a plugin-list JSON payload into a list of dicts."""
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("plugins", "installed", "items"):
            if isinstance(data.get(key), list):
                return [item for item in data[key] if isinstance(item, dict)]
        return [item for item in data.values() if isinstance(item, dict)]
    return []


def egm_revision(override: str | None = None) -> str:
    """Read the installed EGM plugin revision, or report it unavailable."""
    if override:
        return override
    if os.environ.get("EGM_REV"):
        return os.environ["EGM_REV"]
    for command in ("claude", "codex", "agy"):
        executable = which(command)
        if not executable:
            continue
        try:
            proc = run(
                [executable, "plugin", "list", "--json"], cwd=Path("/"), timeout=15
            )
        except OSError, subprocess.SubprocessError:
            continue
        if proc.returncode != 0:
            continue
        try:
            data = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError:
            continue
        for entry in plugin_entries(data):
            label = str(
                entry.get("name") or entry.get("id") or entry.get("plugin") or ""
            ).lower()
            if "egm" not in label:
                continue
            version = entry.get("version") or entry.get("id") or "egm"
            revision = str(entry.get("gitCommitSha") or "")[:12]
            suffix = f"@{revision}" if revision else ""
            return f"{command}:{version}{suffix}"
    return "unavailable"


def harness_rev(repo: Path, egm_rev: str) -> tuple:
    """Short sha over the harness trees, the OpenCode version and egm_rev."""
    parts = {
        "trees": git_trees(repo),
        "opencode": opencode_version(),
        "egm_rev": egm_rev,
    }
    digest = hashlib.sha256(
        json.dumps(parts, sort_keys=True).encode("utf-8")
    ).hexdigest()[:12]
    return digest, parts


def open_prs(repo: Path) -> list:
    """List open PRs, or a [U] note when gh cannot answer."""
    executable = which("gh")
    if not executable:
        return ["[U] gh is not on PATH: open PRs unknown"]
    argv = [
        executable,
        "pr",
        "list",
        "--json",
        "number,title,headRefName,isDraft,updatedAt",
        "--limit",
        "50",
    ]
    try:
        proc = run(argv, cwd=repo, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"[U] gh pr list failed: {exc}"]
    if proc.returncode != 0:
        return [f"[U] gh pr list failed: {tail(proc.stderr or proc.stdout)}"]
    if not (proc.stdout or "").strip():
        return ["[U] gh pr list returned no output"]
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return ["[U] gh pr list returned non-JSON output"]
    if not data:
        return ["[V] no open PRs"]
    lines = []
    for item in data:
        draft = "draft" if item.get("isDraft") else "ready"
        lines.append(
            f"#{item.get('number')} {item.get('title')} "
            f"({item.get('headRefName')}, {draft}, updated {item.get('updatedAt')})"
        )
    return lines


def issue_age(updated_at, now=None) -> str:
    """Compact age (``<days>d``) of an ISO-8601 updatedAt, or ``?``."""
    try:
        parsed = datetime.fromisoformat(str(updated_at).replace("Z", "+00:00"))
    except ValueError:
        return "?"
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    current = now or now_utc()
    return f"{max(0, (current - parsed).days)}d"


def _cell(value) -> str:
    """One Markdown table cell: pipes escaped, whitespace collapsed."""
    return " ".join(str(value).replace("|", "/").split())


def _label_names(item: dict) -> str:
    """Join gh issue labels (dicts or strings) into one compact cell."""
    names = []
    for label in item.get("labels") or []:
        if isinstance(label, dict):
            names.append(_cell(label.get("name") or ""))
        else:
            names.append(_cell(label))
    names = [name for name in names if name]
    return ", ".join(names) if names else "-"


def issue_row(repo_name: str, item: dict, now=None) -> str:
    """Render one open issue as a compact backlog table row."""
    return (
        f"| {repo_name}#{item.get('number')} | {_cell(item.get('title') or '')} "
        f"| {_label_names(item)} | {issue_age(item.get('updatedAt'), now)} |"
    )


def open_issues(repo: Path, repos=ISSUE_REPOS, now=None) -> list:
    """Open issue backlog table across the pinned repos, degrading per repo.

    An unreachable repo (gh missing, non-zero exit, non-JSON output) becomes
    a ``[U]`` row; gathering never raises and never blocks the brief.
    """
    executable = which("gh")
    if not executable:
        return [
            "[U] gh is not on PATH: open issue backlog unknown for " + ", ".join(repos)
        ]
    lines = ["| Issue | Title | Labels | Age |", "| --- | --- | --- | --- |"]
    answered = False
    for repo_name in repos:
        argv = [
            executable,
            "issue",
            "list",
            "-R",
            repo_name,
            "--state",
            "open",
            "--json",
            "number,title,labels,updatedAt",
            "--limit",
            str(ISSUE_FETCH_LIMIT),
        ]
        try:
            proc = run(argv, cwd=repo, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            lines.append(f"[U] {repo_name}: gh issue list failed: {exc}")
            continue
        if proc.returncode != 0:
            lines.append(
                f"[U] {repo_name}: gh issue list failed: "
                f"{tail(proc.stderr or proc.stdout)}"
            )
            continue
        if not (proc.stdout or "").strip():
            lines.append(f"[U] {repo_name}: gh issue list returned no output")
            continue
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            lines.append(f"[U] {repo_name}: gh issue list returned non-JSON output")
            continue
        if not isinstance(data, list):
            lines.append(f"[U] {repo_name}: gh issue list returned non-list output")
            continue
        answered = True
        for item in data[:ISSUE_RENDER_LIMIT]:
            if isinstance(item, dict):
                lines.append(issue_row(repo_name, item, now))
        if len(data) > ISSUE_RENDER_LIMIT:
            lines.append(
                f"[U] {repo_name}: showing first {ISSUE_RENDER_LIMIT} of "
                f"{len(data)} open issues"
            )
    if answered and len(lines) == 2:
        lines.append("[V] no open issues in the checked repos")
    return lines


def worktrees(repo: Path) -> list:
    """List git worktrees, or a [U] note when git cannot answer."""
    try:
        proc = run(["git", "worktree", "list", "--porcelain"], cwd=repo, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"[U] git worktree list failed: {exc}"]
    if proc.returncode != 0:
        return [f"[U] git worktree list failed: {tail(proc.stderr)}"]
    entries = []
    current = {}
    for line in [*proc.stdout.splitlines(), ""]:
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value
    if not entries:
        return ["[V] no worktrees"]
    lines = []
    for entry in entries:
        branch = entry.get("branch", "(detached)").removeprefix("refs/heads/")
        lines.append(
            f"{entry.get('worktree', '?')} [{branch}] {entry.get('HEAD', '')[:12]}"
        )
    return lines


def running_pieces(plan_path: Path) -> list:
    """List phases marked in_progress in a planning-with-files task plan."""
    if not plan_path.is_file():
        return [f"[U] {plan_path.name} not found: running pieces unknown"]
    try:
        lines = plan_path.read_text(encoding="utf-8").splitlines()
    except OSError, UnicodeDecodeError:
        return [f"[U] {plan_path.name} unreadable: running pieces unknown"]
    pieces = []
    current = None
    for line in lines:
        heading = re.match(r"^###\s+(.+)$", line)
        if heading:
            current = heading.group(1).strip()
        if current and STATUS_LINE.match(line) and current not in pieces:
            pieces.append(current)
    if not pieces:
        return ["[V] no phase marked in_progress"]
    return pieces


def mission_anchor(repo: Path, timeout: int, enabled: bool) -> list:
    """Summarize the ready:table --deep mission anchor, read-only."""
    if not enabled:
        return ["[U] mission anchor skipped (--no-anchor)"]
    executable = which("mise")
    if not executable:
        return ["[U] mission anchor unknown: mise is not on PATH"]
    argv = [executable, "run", "ready:table", "--deep", "--no-save"]
    try:
        proc = run(argv, cwd=repo, timeout=timeout)
    except subprocess.TimeoutExpired:
        return [
            f"[U] mission anchor unknown: ready:table --deep timed out after {timeout}s"
        ]
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"[U] mission anchor unknown: {exc}"]
    if proc.returncode == 0:
        return ["[V] mission anchor green: ready:table --deep exited 0"]
    return [
        f"[U] mission anchor NOT green: ready:table --deep exited "
        f"{proc.returncode}; run `mise run ready:table --deep`"
    ]


def gather_state(repo: Path, plan_id: str, anchor_timeout: int, anchor: bool) -> dict:
    """Read every live-state layer once, degrading each to a [U] note."""
    plan_path = repo / ".planning" / plan_id / "task_plan.md" if plan_id else None
    return {
        "mission_anchor": mission_anchor(repo, anchor_timeout, anchor),
        "open_prs": open_prs(repo),
        "open_issues": open_issues(repo),
        "worktrees": worktrees(repo),
        "running_pieces": running_pieces(plan_path)
        if plan_path
        else ["[U] plan id unknown: running pieces unknown"],
        "hardware_lanes": list(HARDWARE_LANES),
    }


def bullets(items: list) -> list:
    """Prefix every state line with a bullet."""
    return [f"- {item}" for item in items]


def rendered_lines(items: list) -> list:
    """Render state lines: Markdown tables as-is, everything else bulleted."""
    if any(line.startswith("|") for line in items):
        return items
    return bullets(items)


def render_brief(
    critic_key: str, critic: dict, state: dict, harness: str, plan_id: str
) -> str:
    """Render one critic brief from the gathered state."""
    lines = [
        f"# EGM reprioritization brief: {critic['title']}",
        "",
        f"harness_rev: {harness}",
        f"Plan id: {plan_id or '<PLAN_ID>'}",
        f"Model pin: {critic['model']}",
        f"Critic key: {critic_key}",
        "",
    ]
    for title, key in LAYER_TITLES:
        lines += [f"## {title}" if title == "Mission anchor" else f"### {title}"]
        lines += rendered_lines(state[key])
        lines.append("")
    lines += [
        "## Your role",
        "",
        f"{critic['persona']} Read-only: this brief is your input; do not edit "
        "files or run mutating commands.",
        "",
        *[f"- {ask}" for ask in critic["asks"]],
        "",
        "## Required output",
        "",
        "- Ranked reprioritization table: rank | item | why now | evidence tag",
        "- One-line verdict per item: keep / reorder / add / drop, with the "
        "trigger that justifies it",
        "- Per open issue in the backlog: keep / close-superseded / needs-work, "
        "with evidence (in-flight PR, landed commit, or stream gap)",
        "- Flag issues now superseded by in-flight or landed work "
        "(duplicate-work risk)",
        "- Flag expected features that no current stream covers (lost-work risk)",
        "- Open questions the lead must settle before dispatch",
        "- Tag every statement [V] (verified in this brief's state), [S] "
        "(single-source claim), or [U] (runtime check still needed).",
        "- End with one `Research checked:` line naming every route you used and "
        "its status; a route you could not run is reported, never silently skipped.",
        "",
    ]
    return "\n".join(lines)


def research_line(state: dict) -> str:
    """The report's honest Research checked line for the gathering routes."""
    gh_failed = any(line.startswith("[U] gh") for line in state["open_prs"])
    github = (
        "failed (gh unavailable)"
        if gh_failed
        else "used (gh pr list; gh issue list per repo, [U] rows where unreachable)"
    )
    return (
        "Research checked: local used (git worktree list, task_plan.md, repo "
        f"pins); github {github}; history not-applicable (no session-history "
        "query in this run); openwiki not-applicable; ctx7 not-applicable; "
        "exa not-applicable; firecrawl not-applicable; last30days not-applicable"
    )


def classify_failure(text: str, code: int) -> str:
    """Name a headless failure so a skip is actionable."""
    if RATE_LIMIT.search(text):
        return "rate-limited (429; free-tier daily limit)"
    if MODEL_MISSING.search(text):
        return "model missing or unknown"
    return f"opencode run exited {code}"


def run_critic(
    critic_key: str, critic: dict, brief: str, repo: Path, timeout: int
) -> dict:
    """Run one critic headless; never raise, record a skip instead."""
    result = {
        "critic": critic_key,
        "title": critic["title"],
        "model": critic["model"],
        "status": "skipped",
        "reason": "",
        "output": "",
    }
    executable = which("opencode")
    if not executable:
        result["reason"] = "opencode not on PATH"
        return result
    with tempfile.NamedTemporaryFile(
        "w", suffix=".md", prefix="sweep-brief-", delete=False
    ) as handle:
        handle.write(brief)
        brief_path = handle.name
    try:
        argv = [
            executable,
            "run",
            "--standalone",
            "--archived",
            "--model",
            critic["model"],
            "--title",
            f"EGM reprioritization: {critic['title']}",
            "--file",
            brief_path,
            "Review the attached reprioritization brief and produce the "
            "required output.",
        ]
        try:
            proc = run(argv, cwd=repo, timeout=timeout)
        except subprocess.TimeoutExpired:
            result["reason"] = f"timeout after {timeout}s"
            return result
        except (OSError, subprocess.SubprocessError) as exc:
            result["reason"] = str(exc)
            return result
    finally:
        Path(brief_path).unlink(missing_ok=True)
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    if proc.returncode != 0:
        result["reason"] = classify_failure(combined, proc.returncode)
        result["output"] = tail(combined, 2000)
        return result
    output = (proc.stdout or "").strip()
    if not output:
        result["reason"] = "opencode run returned no output"
        result["output"] = tail(combined, 2000)
        return result
    result["status"] = "completed"
    result["output"] = output
    return result


def render_report(harness: str, plan_id: str, state: dict, results: list) -> str:
    """Render the combined reprioritization report."""
    lines = [
        "# EGM reprioritization run",
        "",
        f"harness_rev: {harness}",
        f"Plan id: {plan_id}",
        f"Generated: {now_utc().isoformat(timespec='seconds')}",
        "",
        research_line(state),
        "",
        "## Live state",
        "",
    ]
    for title, key in LAYER_TITLES:
        lines += [f"### {title}", *rendered_lines(state[key]), ""]
    for result in results:
        lines += [
            f"## Critic: {result['title']} [{result['model']}]",
            "",
            f"Status: {result['status']}"
            + (f" ({result['reason']})" if result["reason"] else ""),
            "",
        ]
        if result["output"]:
            lines += [result["output"], ""]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    """CLI entry point: briefs by default, --run executes the critics."""
    parser = argparse.ArgumentParser(prog="sweep:reprioritize")
    parser.add_argument(
        "--repo", default=os.environ.get("MISE_ORIGINAL_CWD") or os.getcwd()
    )
    parser.add_argument("--plan-id", default=os.environ.get("PLAN_ID", ""))
    parser.add_argument("--run", action="store_true")
    parser.add_argument(
        "--critics", choices=("both", "design", "readiness"), default="both"
    )
    parser.add_argument("--model-design", default=DESIGN_MODEL)
    parser.add_argument("--model-readiness", default=READINESS_MODEL)
    parser.add_argument("--timeout-sec", type=int, default=900)
    parser.add_argument("--anchor-timeout-sec", type=int, default=120)
    parser.add_argument("--no-anchor", action="store_true")
    parser.add_argument("--egm-rev", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"sweep:reprioritize: not a directory: {repo}", file=sys.stderr)
        return 2
    if args.run and not args.plan_id:
        print(
            "sweep:reprioritize: --run needs --plan-id or PLAN_ID",
            file=sys.stderr,
        )
        return 2
    if args.plan_id and not sweep_families.valid_segment(args.plan_id):
        print(
            f"sweep:reprioritize: invalid plan id {args.plan_id!r}",
            file=sys.stderr,
        )
        return 2

    harness, parts = harness_rev(repo, egm_revision(args.egm_rev))
    state = gather_state(
        repo, args.plan_id, args.anchor_timeout_sec, not args.no_anchor
    )
    keys = ("design", "readiness") if args.critics == "both" else (args.critics,)
    critics = {key: dict(CRITICS[key]) for key in keys}
    if "design" in critics:
        critics["design"]["model"] = args.model_design
    if "readiness" in critics:
        critics["readiness"]["model"] = args.model_readiness
    briefs = {
        key: render_brief(key, critics[key], state, harness, args.plan_id)
        for key in keys
    }

    if not args.run:
        if args.json:
            print(
                json.dumps(
                    {
                        "schema": SCHEMA,
                        "plan_id": args.plan_id,
                        "harness_rev": harness,
                        "stamp": parts,
                        "state": state,
                        "briefs": briefs,
                    },
                    indent=2,
                )
            )
        else:
            separator = "\n" + ("=" * 78) + "\n"
            print(separator.join(briefs[key] for key in keys))
        return 0

    results = [
        run_critic(key, critics[key], briefs[key], repo, args.timeout_sec)
        for key in keys
    ]
    report = render_report(harness, args.plan_id, state, results)
    reviews = repo / ".planning" / args.plan_id / "reviews"
    reviews.mkdir(parents=True, exist_ok=True)
    path = unique_report_path(reviews)
    path.write_text(report, encoding="utf-8")

    if args.json:
        print(
            json.dumps(
                {
                    "schema": SCHEMA,
                    "harness_rev": harness,
                    "report": str(path),
                    "critics": results,
                },
                indent=2,
            )
        )
    else:
        for result in results:
            summary = (
                "completed"
                if result["status"] == "completed"
                else f"skipped ({result['reason']})"
            )
            print(f"sweep:reprioritize {result['title']}: {summary}")
        print(f"sweep:reprioritize: report written to {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
