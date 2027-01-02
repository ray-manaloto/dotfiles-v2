#!/usr/bin/env python3
"""Independent pre-push review: `pr:ship` runs this once before the push, and the AI with allowance left does the review (D230).

The rules are in docs/shipping/review-and-receipts.md (Pre-push review). The receipt is keyed to the exact tree and merge base. Its
`findings` holds only a blocker that still stops this tree, because the push guard refuses any P0/P1 there; every other finding is
in `open_findings`. Runs in the caller's own worktree and needs only git (an optional `.shipkit.toml` names the base). Stdlib only.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import runpy
import shlex
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, NoReturn

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "unix/home/.config/mise/lib")
)
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tasks.py import pr_ship_receipts as proof

import agent_allowance

TASKS = Path(__file__).resolve().parents[1]
GIT_TIMEOUT_S = 60
CODEX_TIMEOUT_S = 600
CODEX_PROFILE = "prepush"
PROFILES = TASKS.parent / "unix/home/.config/mise/assets/codex/profiles"
# Built-in /code-review. Keep CLAUDE_LEVEL equal to `review.level` in .claude/code-review/eval/config.yaml (doctor check
# review-md-eval), so the eval measures this exact reviewer.
CLAUDE_MODEL = "claude-opus-5-6"
CLAUDE_LEVEL = "high"
CLAUDE_TIMEOUT_S = 900
CLAUDE_PRIORITY = {"important": "P1", "pre_existing": "P2", "nit": "P3"}
# REVIEW.md: an Important finding whose summary starts with this mark stops the push. The severity field has no fourth level.
CLAUDE_BLOCKER = re.compile(r"\W*BLOCKER\b\W*:")
JSON_FENCE = re.compile(r"```json[ \t]*\n(.*?)\n[ \t]*```", re.S)
AUTHOR_MAIL = {"noreply@openai.com": "codex", "noreply@anthropic.com": "claude"}
WHO = "pr:review-prepush"
WITHHELD = "(text withheld: it may quote a secret; the receipt names the session log)"


class Unproven(Exception):
    """This review does not count; the message is public (it goes into the PR comment)."""


def need(ok: object, why: str) -> None:
    if not ok:
        raise Unproven(why)


def say(text: str, err: bool = False) -> None:
    print(text, file=sys.stderr if err else sys.stdout, flush=True)


def refuse(why: str) -> NoReturn:
    """3 is the one exit code that stops `pr:ship`; after any other it goes on to the push."""
    say(f"{WHO}: refused: {why}", err=True)
    sys.exit(3)


def git(root: Path, *args: str) -> str:
    code, out, _ = launch(["git", *args], root, GIT_TIMEOUT_S)
    return "" if code else out.strip()


def resolve_base(root: Path, explicit: str) -> str:
    """The one place the target branch is decided: --base, else `.shipkit.toml` [ship] base_branch (what shipkit uses), else main."""
    if explicit:
        return explicit
    config = root / ".shipkit.toml"
    try:
        text = config.read_text(encoding="utf-8")
    except FileNotFoundError:
        if not config.is_symlink():
            return "main"
        raise
    return configured_base(text)


def configured_base(text: str) -> str:
    base = proof.config_string(text, "ship", "base_branch", r"[A-Za-z0-9_./-]+")
    if base is None:
        raise ValueError("invalid .shipkit.toml base_branch")
    return base or "main"


def launch(
    args: list[str], root: Path, timeout: int, stdin: str = "", **env: str
) -> tuple[int, str, str]:
    """(exit code, stdout, stderr). Its whole process group ends with it, so a time limit leaves no billed child behind."""
    try:
        proc = subprocess.Popen(
            args,
            cwd=root,
            env={**os.environ, **env},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except FileNotFoundError:
        raise Unproven("not installed") from None
    with proc:
        try:
            out, err = proc.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise Unproven(f"timeout after {timeout}s") from None
        finally:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
    return proc.returncode, out, err


def failure(text: str, code: int) -> str:
    """A fixed, public reason for a failed run; the reviewer's own words stay out of the receipt."""
    low = text.lower()
    if re.search(r"not logged in|log ?in|sign.?in|unauthori[sz]ed|\b401\b", low):
        return "not signed in"
    if re.search(r"usage limit|quota|rate.?limit|429|credits|spend (cap|limit)", low):
        return "usage limit reached"
    return f"failed (exit {code})"


def withheld(text: str) -> bool:
    """Might this finding publish a secret? The reviewer may quote one that the push would have leaked. No scanner counts as yes."""
    config = ["--config", str(TASKS.parent / ".betterleaks.toml")]
    scan = runpy.run_path(str(TASKS / "py/betterleaks_cli.py"))["stdin_scan"]
    try:
        return launch([*scan(), *config], TASKS, 30, text)[0] != 0
    except (Unproven, OSError):
        return True


def public(root: Path, text: str) -> str:
    """Text for the PR: one line, no local paths, no secret."""
    text = " ".join(text.replace(f"{root}/", "").split())
    if withheld(text):
        return WITHHELD
    # Any home folder and tailnet name: a review in a guest may quote those of the Mac. Not this repository's unix/home/.
    private = r"(?:/Users|(?<!unix)/home)/[^/\s`'\"]+|[\w.-]+\.ts\.net\b"
    return re.sub(private, "~", text)


def finding(
    root: Path, priority: str, file: object, line: object, title: object
) -> dict:
    """One finding without local paths; the push guard refuses a receipt with an empty title or a negative line."""
    # an absolute path is dropped so a home directory never reaches a report
    path = re.sub(r"^/.*", "", str(file or "").strip().removeprefix(f"{root}/"))
    shown = public(root, path) if path else ""
    # A tracked path is no home folder, whatever its directories are called.
    if shown not in (path, WITHHELD) and git(root, "ls-files", "--", path) == path:
        shown = path
    return {
        "priority": priority,
        "file": shown,
        "line": line if type(line) is int and line >= 0 else 0,
        # Long enough for a whole finding with its fix; GitHub takes 65,536 characters per comment.
        "title": public(root, str(title or ""))[:2000] or "(no title)",
    }


def rows(text: str) -> list[dict]:
    # Not splitlines(): JSON may hold U+2028 and U+0085 unescaped, and those would split a record.
    return [json.loads(line) for line in text.split("\n") if line]


def need_patch(root: Path, merge_base: str, shown: list[str]) -> None:
    """The proof of reading: a command's output held the patch header of a file that this branch changed."""
    patch = git(root, "diff", "--no-ext-diff", "--no-textconv", merge_base, "HEAD")
    wanted = {x for x in patch.splitlines() if x.startswith("diff --git ")}
    seen = {x for text in shown for x in text.splitlines()}
    need(wanted & seen, "its log does not show that it read the diff")


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def need_codex_profile(root: Path, binary: str) -> str:
    """Our review settings apply here; returns their effort. No model call: Codex only prints what it would tell the model.

    Codex ignores a profile file that it cannot find, without a word, and would then review by the user's general settings.
    """
    import tomllib

    name = f"{CODEX_PROFILE}.config.toml"
    want = tomllib.loads((PROFILES / name).read_text(encoding="utf-8"))
    try:
        have = tomllib.loads((codex_home() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        have = None
    need(have == want, f"its settings ({name}) are missing or out of date here")
    shown = []
    for profile in ([], ["-p", CODEX_PROFILE]):
        args = [binary, *profile, "debug", "prompt-input"]
        code, out, _ = launch(args, root, GIT_TIMEOUT_S)
        need(not code, f"cannot show its settings (exit {code})")
        shown.append(out)
    said = json.dumps(want["developer_instructions"], ensure_ascii=False)
    need(said[1:-1] in shown[1], f"it does not apply {name}")
    # The run without the profile proves that this pattern still finds the list.
    before, after = (re.findall(r"\(file: [^()]*SKILL\.md\)", x) for x in shown)
    need(
        before,
        "no list of skills even without them, or in a new form, so nothing is proven",
    )
    need(not after, "it still gets the list of installed skills")
    return want["model_reasoning_effort"]


def run_codex(root: Path, base: str, merge_base: str, binary: str) -> tuple[list, dict]:
    effort = need_codex_profile(root, binary)
    # The user's config grants full access; a review must never write (#1274).
    args = [binary, "-p", CODEX_PROFILE, "-s", "read-only"]
    # On the command line too: a repository's own .codex/config.toml outranks the profile.
    args += ["exec", "review", "--json", "--effort", effort, "--base", base]
    code, out, err = launch(args, root, CODEX_TIMEOUT_S)
    events = rows(out)
    last = events[-1] if events else {}
    need(not code, failure(str(last.get("error") or err), code))
    threads = [e["thread_id"] for e in events if e["type"] == "thread.started"]
    need(
        last.get("type") == "turn.completed" and len(threads) == 1,
        "no completed review",
    )
    logs = list(codex_home().glob(f"sessions/*/*/*/*-{uuid.UUID(threads[0])}.jsonl"))
    need(len(logs) == 1, f"{len(logs)} session logs for this review")
    log = rows(logs[0].read_text(encoding="utf-8", errors="replace"))
    metas = [r["payload"] for r in log if r["type"] == "session_meta"]
    ids = [(m["id"], m["source"], Path(m["cwd"]).resolve()) for m in metas]
    need(ids == [(threads[0], "exec", root)], "its log belongs to another session")
    items = [r["payload"] for r in log if r["type"] == "event_msg"]
    items = [e for e in items if e["type"] == "item_completed"]
    exits = [e for e in items if e["item"]["type"] == "ExitedReviewMode"]
    need([e["thread_id"] for e in exits] == threads, "not exactly one verdict")
    verdict = exits[0]["item"]["review_output"]
    found = []
    for item in verdict["findings"]:
        level, where = item["priority"], item["code_location"]
        need(type(level) is int and level in range(4), "malformed finding")
        title = item["title"].removeprefix(f"[P{level}] ")
        line = where["line_range"]["start"]
        found.append(
            finding(root, f"P{level}", where["absolute_file_path"], line, title)
        )
    # An unreadable answer becomes a review without findings in Codex; its verdict is then neither of these.
    allowed = ["patch is correct", "patch is incorrect"][: 1 + bool(found)]
    need(verdict["overall_correctness"] in allowed, "no usable verdict")
    # Judge the output, not the exit code: a compound command returns the code of its last part. "declined" never ran.
    ran = [e["item"] for e in items if e["item"]["type"] == "CommandExecution"]
    ran = [c for c in ran if c["status"] in ("completed", "failed")]
    need_patch(root, merge_base, [c["aggregated_output"] for c in ran])
    return found, {"session": threads[0]}


def parse_claude_result(text: str, root: Path) -> list[dict] | None:
    """Findings from the review text, or None when it holds no findings list (prose alone is not a clean review).

    At level high the review ends with a ```json list of {file, line, summary, severity}, or prints `(none)`.
    """
    if text.strip() == "(none)":
        return []
    for block in reversed(JSON_FENCE.findall(text)):
        try:
            items = json.loads(block)
        except ValueError:
            continue
        if isinstance(items, list) and all(isinstance(item, dict) for item in items):
            found = []
            for item in items:
                severity, summary = str(item.get("severity")), str(item.get("summary"))
                # An unlisted severity is shown as P2.
                priority = CLAUDE_PRIORITY.get(severity, "P2")
                if priority == "P1" and CLAUDE_BLOCKER.match(summary):
                    priority = "P0"
                found.append(
                    finding(root, priority, item.get("file"), item.get("line"), summary)
                )
            return found
    return None


def run_claude(
    root: Path, base: str, merge_base: str, binary: str
) -> tuple[list, dict]:
    """`/review` is the built-in `/code-review` under a name that a user's skill cannot shadow. It follows origin's REVIEW.md."""
    # Project settings are loaded below, and pr:ship runs in other repositories too: their hooks and permissions must not apply.
    own = root / ".claude/settings.json"
    need(not own.exists(), "the repository has a .claude/settings.json")
    # The review runs as a subagent: pin its model too, over any user-level CLAUDE_CODE_SUBAGENT_MODEL.
    settings = json.dumps({"env": {"CLAUDE_CODE_SUBAGENT_MODEL": CLAUDE_MODEL}})
    prompt = f"/review {CLAUDE_LEVEL} {merge_base}..{git(root, 'rev-parse', 'HEAD')}"
    args = [binary, "-p", prompt, "--model", CLAUDE_MODEL, "--settings", settings]
    # Only `json` ends in the findings list: `stream-json` turns it into prose. The session log then shows what was read.
    session = str(uuid.uuid4())
    args += ["--output-format", "json", "--session-id", session]
    # Reading commands only: no edits, no MCP servers, and no code of the branch in the real home folder (#1274). Not the user's
    # settings either: their allow list would let the reviewer close a PR. Without "project" it would not follow REVIEW.md.
    args += ["--tools", "Bash,Read,Grep,Glob", "--strict-mcp-config"]
    args += ["--setting-sources", "project"]
    args += ["--permission-mode", "dontAsk"]
    code, text, err = launch(args, root, CLAUDE_TIMEOUT_S)
    out = json.loads(text) if text.strip() else {}
    ok = not code and out.get("type") == "result" and out.get("is_error") is False
    need(ok, failure(f"{err} {out.get('result')}", code))
    # Only the built-in review reports this; a skill or prompt run is not this review.
    need(out.get("local_command") == "review", "the built-in /code-review did not run")
    found = parse_claude_result(str(out.get("result") or ""), root)
    if found is None:
        raise Unproven("its text has no findings list")
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    logs = home.glob(f"projects/*/{session}/subagents/*.jsonl")
    log = [r for x in logs for r in rows(x.read_text("utf-8", errors="replace"))]
    said = [r["message"]["content"] for r in log if r["type"] == "user"]
    blocks = [b for c in said if isinstance(c, list) for b in c]
    ran = [b for b in blocks if b["type"] == "tool_result"]
    # The Read tool puts a number and a tab before each line.
    shown = [re.sub(r"(?m)^ *\d+\t", "", str(b.get("content"))) for b in ran]
    need_patch(root, merge_base, shown)
    # Only REVIEW.md defines a blocker, and the branch may have weakened its own copy.
    rules = git(root, "show", f"{base}:REVIEW.md")
    need(any(rules in x for x in shown), "it did not read REVIEW.md")
    keys = ("total_cost_usd", "duration_ms", "modelUsage")
    return found, {"session": session} | {k: out[k] for k in keys if k in out}


# In order of preference when nothing else decides. A new AI needs an entry here, its AUTHOR_MAIL and an `env:quota` reading.
REVIEWERS = {"codex": run_codex, "claude": run_claude}
# The switch of #1449: a P0 of these AIs is listed and stops nothing, until the comparison on old PRs has gone well.
ADVICE_ONLY = {"codex"}


def stops(found: dict) -> bool:
    """Is this finding a blocker?"""
    return found["priority"] == "P0" and found["ai"] not in ADVICE_ONLY


def authors(root: Path, merge_base: str) -> set[str]:
    """The AIs named in the commits' Co-Authored-By trailers. pr:ship's launcher drops every harness variable, so only these remain."""
    spec = "--format=%(trailers:key=Co-Authored-By,valueonly)"
    text = git(root, "log", "--no-merges", spec, f"{merge_base}..HEAD").lower()
    return {ai for mail, ai in AUTHOR_MAIL.items() if f"<{mail}>" in text}


def read_allowance(root: Path, *, live: bool = False) -> dict[str, tuple[str, str]]:
    """Keep a measured 'unknown' below the review minimum as 'low', distinct from an unreadable balance."""
    found = {}
    try:
        rows = agent_allowance.readings(
            TASKS,
            list(REVIEWERS),
            lambda cmd: launch(cmd, root, 20 if live else 90)[:2],
        )
        if live and sorted(r["harness"] for r in rows) != sorted(REVIEWERS):
            raise ValueError("missing or duplicate allowance reading")
        for row in rows:
            quota = row["quota"]
            if live and not (
                quota["probe_ok"] is True
                and quota["fresh"] is True
                and quota["reason"].strip()
            ):
                raise ValueError("no fresh allowance reading")
            until = f", resets {quota['resets_at']}" if quota.get("resets_at") else ""
            ai, verdict = row["harness"], quota["can_review"]
            if ai in found and found[ai][0] == "no":
                continue
            left = quota.get("percent_left") if quota.get("fresh") is True else None
            if verdict == "unknown" and type(left) in (int, float):
                reason = quota.get("reason") or "below the review minimum"
                found[ai] = ("low", f"{reason} (measured {left:g}%)")
            elif verdict in ("yes", "no"):
                found[ai] = (verdict, f"{quota['reason']}{until}")
    except (Unproven, OSError, ValueError, KeyError, TypeError):
        if live:
            raise
        say(f"{WHO}: env:quota gave no reading; every AI counts as unknown", err=True)
    unread = ("unknown", "its allowance could not be read")
    return {ai: found.get(ai, unread) for ai in REVIEWERS}


def queue(reading: dict[str, tuple[str, str]], wrote: set[str]) -> list[str]:
    """Who is asked, in order. Every "yes" comes before every "unknown"; within each, the author's own AI is last."""
    able = [ai for ai in REVIEWERS if reading[ai][0] != "no"]
    return sorted(able, key=lambda ai: (reading[ai][0] != "yes", ai in wrote))


def left_out(root: Path, text: str | None) -> dict[str, str]:
    """{ai: reason} of `--without <ai> <reason>`; mise hands on both values as one shell-quoted text."""
    if text is None:
        return {}
    with contextlib.suppress(ValueError):
        ai, why = shlex.split(text)
        if ai not in REVIEWERS:
            refuse(f"--without: unknown AI, it must be one of {', '.join(REVIEWERS)}")
        if not set(REVIEWERS) - ADVICE_ONLY - {ai}:
            refuse(
                f"--without {ai}: nobody could stop this push then, because the findings of the other AIs are "
                "only advice. Nothing was uploaded; the lead decides."
            )
        if why.strip():
            return {ai: public(root, why)}
    refuse("--without needs the name of one AI and a reason")


def review(
    root: Path, base_sha: str, merge_base: str, binaries: dict, without: dict
) -> dict:
    """Ask the AIs in turn until enough proven reviews are in. Returns the parts of the round that say what happened."""
    # Both names of a moved file, and none of them quoted.
    names = ("diff", "--name-only", "--no-renames", "-z", merge_base, "HEAD")
    paths = git(root, *names).split("\0")
    policy = runpy.run_path(str(TASKS / "py/mise_upgrade_policy.py"))
    risky = policy["risky"](paths)
    wanted = 2 if risky else 1
    wrote, reading = authors(root, merge_base), read_allowance(root)
    reading = reading | {ai: ("no", why) for ai, why in without.items()}
    passes: list[dict[str, Any]] = [
        {
            "ai": ai,
            "ok": False,
            "reason": f"{'left out' if ai in without else 'no allowance'} ({why})",
        }
        for ai, (verdict, why) in reading.items()
        if verdict == "no"
    ]
    found: list[dict] = []
    done = 0
    asked = queue(reading, wrote)
    # With --without, only the first slot can count an uncertain allowance.
    able = len(asked[:1]) + sum(reading[ai][0] == "yes" for ai in asked[1:])
    if without and able < wanted:
        asked = []  # the change stops below, so nobody is asked for nothing
    for ai in asked:
        if done == wanted:
            break
        if done and reading[ai][0] == "low":
            reason = public(root, reading[ai][1])
            passes.append({"ai": ai, "ok": False, "reason": reason})
            continue
        say(f"{WHO}: {ai} reviews ({reading[ai][1]})")
        entry: dict[str, Any] = {"ai": ai, "ok": False, "author": ai in wrote}
        t0 = time.monotonic()
        try:
            got, entry["usage"] = REVIEWERS[ai](
                root, base_sha, merge_base, binaries[ai]
            )
            entry["ok"] = True
            found += [f | {"ai": ai} for f in got]
            done += 1
        except Unproven as exc:
            entry["reason"] = str(exc)
        except (OSError, ValueError, LookupError, TypeError, AttributeError) as exc:
            entry["reason"] = f"unreadable output ({type(exc).__name__})"
        entry["seconds"] = round(time.monotonic() - t0)
        if not entry["ok"]:
            say(f"{WHO}: {ai} did not review: {entry['reason']}")
        passes.append(entry)
    missing = "; ".join(f"{p['ai']}: {p['reason']}" for p in passes if not p["ok"])
    if without and done < wanted:
        risk = f" It is risky because of {', '.join(risky)}." if risky else ""
        refuse(
            f"with --without, this change needs {wanted} review(s) by the other AIs, and they can't give them "
            f"({missing}).{risk} Nothing was uploaded; the lead decides."
        )
    return {
        "passes": passes,
        "authors": sorted(wrote),
        "wanted": wanted,
        "status": "reviewed" if done else "not_reviewed",
        "reason": missing,
        "findings": [],
        "open_findings": found,
    }


def level(found: dict) -> str:
    serious = found["priority"] == "P0" and not stops(found)
    return (
        "**[P0, serious, did not stop the push]**"
        if serious
        else f"[{found['priority']}]"
    )


def comment(
    rnd: dict | None, stopped: dict | None, head: str, rounds: list[dict]
) -> str:
    """The public text for one commit."""
    lines = [f"**Review before the push**, commit {head}", ""]
    if rnd is None:
        return "\n".join([*lines, "**Not reviewed:** the review step failed."])
    ok = rnd["status"] == "reviewed"
    lines += [] if ok else ["**Not reviewed.**", ""]
    for p in rnd["passes"]:
        own = ", the same AI that wrote it" if p.get("author") else ""
        said = f"reviewed{own}" if p["ok"] else f"did not review: {p['reason']}"
        lines.append(f"- {p['ai'].capitalize()} {said}.")
    if not rnd["passes"]:
        lines.append(f"- {rnd['reason']}")
    elif not rnd["authors"]:
        lines.append("- The commits name no AI as author, so none was put last.")
    if sum(p["ok"] for p in rnd["passes"]) < rnd.get("wanted", 0) == 2:
        lines.append("- Risky files changed, but no second AI could review them.")

    def listed(found: list[dict]) -> list[str]:
        return [
            f"- {level(f)} `{f['file'] or '?'}:{f['line']}` {f['title']} ({f['ai'].capitalize()})"
            + (f" Answered before: {f['answered']}" if "answered" in f else "")
            for f in found
        ]

    found = rnd["open_findings"]
    if stopped:
        held = [f for f in stopped["open_findings"] if stops(f)]
        held = [f for f in held if "answered" not in f]
        checked = "reviewed again above" if ok else "no AI could check the new version"
        fixed = f"the code changed since; {checked}"
        answer = stopped.get("answer") or ("none" if rnd is stopped else fixed)
        lines += ["", "**Blocker that stopped the push once:**", *listed(held)]
        lines.append(f"- Answer: {answer}")
        found = [f for f in found if rnd is not stopped or f not in held]
    # A later stop takes the place of an earlier one above; whoever merges still sees what was overruled.
    shown = [(f["file"], f["title"]) for f in found if ok and "answered" in f]
    earlier = [
        {**f, "answered": r["answer"]}
        for r in rounds
        if r["stopped"] and r.get("answer") and r is not stopped
        for f in r["open_findings"]
        if stops(f) and "answered" not in f
        if (f["file"], f["title"]) not in shown
    ]
    if earlier:
        lines += ["", "**Earlier blockers:**", *listed(earlier)]
    if ok:
        lines += ["", "**Findings:**", *(listed(found) or ["- none"])]
    elif found:
        lines += ["", "**Earlier findings before REVIEW.md changed:**", *listed(found)]
    return "\n".join(lines)


def post(root: Path, branch: str, head: str, body: str) -> int:
    """Write the PR comment of this commit, or update it when it is there. The `gh` is the one pr:ship resolved."""
    mark = f"<!-- pr-review:{head} -->"
    # Findings are model output: a zero-width space keeps an `@name` from notifying anybody.
    body = f"{mark}\n{body}\n".replace("@", "@\u200b")
    gh = os.environ.get("DOTFILES_DRAFT_GH") or "gh"
    where = [branch, "-R", git(root, "remote", "get-url", "origin")]

    def call(*args: str) -> str:
        return subprocess.run(
            [gh, *args],
            input=body,
            text=True,
            stdout=subprocess.PIPE,
            check=True,
            timeout=60,
        ).stdout

    try:
        view = json.loads(call("pr", "view", *where, "--json", "url,comments"))
        mine = [
            c["url"].rpartition("-")[2]
            for c in view["comments"]
            if c["viewerDidAuthor"] and c["body"].startswith(mark)
        ]
        if mine:
            repo = "/".join(view["url"].split("/")[3:5])
            api = f"repos/{repo}/issues/comments/{int(mine[0])}"
            call("api", "--method", "PATCH", api, "-F", "body=@-", "--silent")
        else:
            call("pr", "comment", *where, "--body-file", "-")
    except (OSError, subprocess.SubprocessError, ValueError, LookupError) as exc:
        say(
            f"{WHO}: could not write the review on the PR ({type(exc).__name__})",
            err=True,
        )
        return 1
    return 0


def validate_round(rnd: dict) -> None:
    """Check the record the writer can reuse and the Git hook can accept."""
    if type(rnd["stopped"]) is not bool or not isinstance(rnd["passes"], list):
        raise ValueError
    if rnd["stopped"] and not rnd["findings"] and not rnd.get("answer", "").strip():
        raise ValueError
    reviewed = False
    for entry in rnd["passes"]:
        if entry["ai"] not in REVIEWERS or type(entry["ok"]) is not bool:
            raise ValueError
        if entry["ok"]:
            uuid.UUID(entry["usage"]["session"])
            reviewed = True
    if reviewed != (rnd["status"] == "reviewed"):
        raise ValueError
    # Every finding and its disposition must still be readable.
    comment(rnd, rnd, "", [])


def load_rounds(path: Path, branch: str, guard: dict) -> list[dict]:
    """Earlier rounds. A damaged receipt, or one of the two-reviewer version, only costs a new review."""
    try:
        rounds = guard["read_prepush_rounds"](path, branch)
        rounds = [r for r in rounds if "passes" in r]
        for r in rounds:  # one that lacks a field fails here, not later
            guard["_prepush_blockers"](r)
            if r.get("partial") or not isinstance(r["recheck"], str):
                raise ValueError
            validate_round(r)
        return rounds
    except (
        OSError,
        ValueError,
        LookupError,
        TypeError,
        AttributeError,
        RecursionError,
    ):
        return []


def write_receipt(path: Path, branch: str, rounds: list[dict]) -> None:
    """Atomic: a temp file in the same directory, then rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    data = {"branch": branch, "rounds_unknown": False, "rounds": rounds}
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def report(rnd: dict, path: Path) -> int:
    """Say what happened; 3 when a blocker stops the push."""
    if rnd["status"] == "reviewed":
        names = " and ".join(p["ai"] for p in rnd["passes"] if p["ok"])
        say(f"{WHO}: reviewed by {names}, {len(rnd['open_findings'])} finding(s)")
    else:
        say(f"{WHO}: NOT REVIEWED: {rnd['reason']}")
    for f in rnd["open_findings"]:
        say(f"  {level(f)} {f['ai']}: {f['file']}:{f['line']} {f['title']}")
    say(f"{WHO}: receipt {path} (list every finding in your report)")
    if rnd["findings"]:
        say(
            f"{WHO}: STOPPED by {len(rnd['findings'])} blocker(s): fix and commit, or say why it is wrong with "
            "`pr:ship --blocker-answer '<why>'`. The review of a fix does not stop the push again, "
            "except on a detached HEAD.",
            err=True,
        )
        return 3
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", default=".")
    ap.add_argument(
        "--print-base", action="store_true", help="print the resolved PR base and exit"
    )
    ap.add_argument(
        "--base",
        default="",
        help="branch the PR targets (default: .shipkit.toml base_branch, else main)",
    )
    ap.add_argument(
        "--answer", default="", help="why the blocker of the last stop is wrong"
    )
    ap.add_argument(
        "--without", help="'<ai> <reason>', shell-quoted: do not ask this AI"
    )
    ap.add_argument(
        "--comment", metavar="SHA", help="only write the PR comment for this commit"
    )
    ap.add_argument(
        "--open-blocker",
        action="store_true",
        help="only exit 3 if a blocker is still open",
    )
    ap.add_argument(
        "--codex-settings",
        action="store_true",
        help="only check that the settings of the Codex review apply on this machine (no model call)",
    )
    for ai in REVIEWERS:
        ap.add_argument(f"--{ai}-bin", default=ai, help=f"{ai} executable (tests)")
    args = ap.parse_args(argv)
    root = Path(
        git(Path(args.repo), "rev-parse", "--show-toplevel") or args.repo
    ).resolve()
    if args.codex_settings:
        try:
            need_codex_profile(root, args.codex_bin)
        except Unproven as exc:
            say(f"{WHO}: codex cannot review here: {exc}", err=True)
            return 1
        say(f"{WHO}: the settings of the Codex review apply")
        return 0
    try:
        base = resolve_base(root, args.base)
    except (OSError, ValueError):
        say(f"{WHO}: cannot read .shipkit.toml [ship] base_branch", err=True)
        return 3
    if args.print_base:
        say(base)
        return 0
    spec = ("rev-parse", "--verify", "--quiet")
    base_sha = git(root, *spec, f"refs/remotes/origin/{base}^{{commit}}") or git(
        root, *spec, f"refs/heads/{base}^{{commit}}"
    )
    head = args.comment or git(root, "rev-parse", "HEAD")
    tree = git(root, "rev-parse", f"{head}^{{tree}}")
    branch = git(root, "branch", "--show-current") or "detached"
    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    digest = hashlib.sha256(branch.encode()).hexdigest()[:12]
    path = Path(common) / "prepush-review" / f"{digest}.json"
    rounds = []
    if path.is_file():
        guard = runpy.run_path(str(TASKS.parent / proof.GUARD_REL))
        rounds = load_rounds(path, branch, guard)
    merge_base = git(root, "merge-base", base_sha, head) if base_sha else ""
    key = f"{tree}:{merge_base or 'none'}"
    rnd = next((r for r in rounds[::-1] if r["key"] == key), None)
    if rnd is None and rounds and base == "main":
        # The same PR diff after a clean merge of main keeps its review.
        rnd = proof.prior_review(root, head, rounds, base) or rnd
    mine = rounds
    if branch == "detached":  # one receipt for all worktrees: only this history counts
        trees = git(root, "log", "--format=%T", f"{merge_base}..{head}").split()
        mine = [r for r in rounds if r["tree"] in trees]
    reviewed = [r for r in mine if r["status"] == "reviewed"]
    if args.comment:
        # main may have moved since the review, and the key with it.
        rnd = rnd or next((r for r in rounds[::-1] if r["tree"] == tree), None)
        halted = [
            r for r in rounds if rnd and r["stopped"] and r["key"] == rnd["recheck"]
        ]
        stopped = halted[-1] if halted else None
        with contextlib.suppress(FileNotFoundError):
            waived = json.loads((path.parent / f"no-ai-{head}.json").read_bytes())
            note = f"**Not reviewed** (`pr:ship --no-ai`, commit {head}): "
            note += public(root, waived["reason"])
            if rnd and rnd["open_findings"]:  # found before the owner waived it
                note += "\n\n" + comment(rnd, stopped, head, rounds)
            return post(root, branch, head, note)
        return post(root, branch, head, comment(rnd, stopped, head, rounds))
    # Open: found in this tree (the merge base may have moved) or by the last review, and not answered.
    last = reviewed[-1] if reviewed else None
    same = [r for r in rounds if r["tree"] == tree]
    held = next((r for r in (rnd, *same, last) if r and r["findings"]), None)
    if args.open_blocker:
        return report(held, path) if held else 0
    without = left_out(root, args.without)
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        say(
            f"{WHO}: tracked files have uncommitted changes; commit them first (the review must see the tree being pushed)",
            err=True,
        )
        return 3
    rules = git(root, *spec, f"{base_sha}:REVIEW.md")
    previous = rnd
    if (
        rnd
        and not rnd["findings"]
        and (rnd["status"] != "reviewed" or rnd.get("rules") != rules)
    ):
        rnd = None
    answer = public(root, args.answer) if args.answer.strip() else ""
    # Without an open one, the answer of the last stop can still be corrected: it is public.
    target = held or (last if last and last["stopped"] else None)
    if target and answer:
        target.update(answer=answer, findings=[])
        write_receipt(path, branch, rounds)
    elif held and held["tree"] == tree:
        rnd = held
    elif answer:
        say(f"{WHO}: no blocker to answer", err=True)
    if rnd is None:
        rnd = {"key": key, "tree": tree, "base": base_sha, "stopped": False}
        rnd["rules"] = rules
        # The tree of the last stop. It is carried on, because the review after it may never have reached the PR.
        rnd["recheck"] = reviewed[-1]["recheck"] if reviewed else ""
        why = "" if merge_base else f"cannot resolve base {base!r}"
        if merge_base and not git(root, "diff", "--name-only", merge_base, "HEAD"):
            why = "nothing to review (no change against the base)"
        if why:
            rnd.update(status="not_reviewed", reason=why, passes=[], authors=[])
            rnd.update(findings=[], open_findings=[])
        else:
            binaries = {ai: getattr(args, f"{ai}_bin") for ai in REVIEWERS}
            rnd.update(review(root, base_sha, merge_base, binaries, without))
        # Which blocker it is: not its line, which moves with every edit. One in other words stops once more.
        known = {
            (f["priority"], f["file"], f["title"]): f.get("answered") or r["answer"]
            for r in mine
            if r.get("answer")
            for f in r["open_findings"]
            if f["title"] != WITHHELD
        }
        blockers = []
        for f in (f for f in rnd["open_findings"] if stops(f)):
            if answer := known.get((f["priority"], f["file"], f["title"])):
                f["answered"] = answer
            else:
                blockers.append(f)
        # The review of a fix does not stop the push again, except on a detached HEAD.
        if blockers and (branch == "detached" or not (last and last["findings"])):
            rnd.update(stopped=True, findings=blockers, recheck=key)
        # An unsuccessful refresh must say why, without losing the prior review or
        # presenting its findings as new blockers under the updated rules.
        if previous and rnd["status"] != "reviewed":
            rnd["open_findings"] = previous["open_findings"]
        rounds = [
            r
            for r in rounds
            if r["key"] != key
            or r.get("answer")
            or (rnd["status"] != "reviewed" and r["status"] == "reviewed")
        ] + [rnd]
        try:
            write_receipt(path, branch, rounds)
        except OSError:
            if not rnd["findings"]:  # a blocker stops without its receipt too
                raise
    return report(rnd, path)


if __name__ == "__main__":
    # pr:ship stops this script with SIGTERM when it ends early. Exit through Python so launch() kills the reviewer it is
    # waiting on; the default handler would leave that billed process running.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    sys.exit(main())
