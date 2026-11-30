"""Headless Stage 1 reviewer: run read-only `claude -p` and keep the report it prints.

`mise run review:stage1` calls this. It exists because hand-rolled `claude -p` reviews kept
losing the report (learn proposals prop-52f05b2fa8d2, prop-45396b445695, prop-0d3d47833156,
prop-6dfc7641ae4d):

* `--output-format text` returns only the final message, and reviewers often end with a
  pointer ("I sent you the full report") instead of the report. Here the run uses
  `--output-format stream-json --verbose`, and every assistant text block is kept.
* A reviewer that can send messages or write files puts the report there instead of stdout.
  SendUserMessage, Bash, Edit, Write and the other writing or messaging tools are disallowed;
  the wrapper runs git itself and puts the commits and diff in the prompt (git diff/log/show
  can write files with `--output`, so the reviewer gets no Bash at all).
* `--allowedTools` and `--disallowedTools` take several values, so a prompt placed after them
  is parsed as a tool rule. The prompt goes over stdin, never argv (it also stays out of `ps`).

The run uses the Claude subscription: ANTHROPIC_API_KEY and ANTHROPIC_AUTH_TOKEN are removed
from the child environment, so it never bills API credits (D8, docs/api-credits.md).

The report is accepted only when the reviewer's output holds a fenced `json stage1-findings`
block for the requested head whose latest round is `--round`, and, for round 2 and later, that
keeps every earlier round of the existing report unchanged. Anything else fails, and the raw
output is kept next to the report for inspection. The block's finding rules are checked by the
guard's `--record`, not here.

Stdlib only. Exit codes: 0 report written, 2 bad input, 3 no usable report, 4 claude failed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

SCHEMA = "dotfiles-v2/stage1-findings/1"
BLOCK_RE = re.compile(
    r"^[ \t]*```[ \t]*json[ \t]+stage1-findings[ \t]*\n(.*?)^[ \t]*```[ \t]*$",
    re.MULTILINE | re.DOTALL,
)
SHA_RE = re.compile(r"[0-9a-f]{40}")
PLAN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# No Bash: even `git diff`/`git log`/`git show` can write files (`--output=<file>`). The wrapper
# runs git itself and puts the diff in the prompt; the reviewer only reads.
ALLOWED_TOOLS = ("Read", "Grep", "Glob")
DISALLOWED_TOOLS = (
    "SendUserMessage",
    "Bash",
    "Edit",
    "Write",
    "MultiEdit",
    "NotebookEdit",
    "Agent",
    "Task",
    "WebFetch",
    "WebSearch",
    "ExitPlanMode",
)
MAX_DIFF_CHARS = 400_000
SUBSCRIPTION_ONLY_UNSET = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
DEFAULT_GUARD = Path(
    os.environ.get("STAGE1_REVIEW_GUARD")
    or Path.home() / ".gemini/config/hooks/agy-code-review-guard.py"
)
MAX_STREAM_BYTES = 50_000_000


class Fail(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    if proc.returncode != 0:
        raise Fail(2, f"git {' '.join(args)} failed: {proc.stderr.strip()[:300]}")
    return proc.stdout.strip()


def resolve_commit(repo: Path, ref: str) -> str:
    sha = git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    if not SHA_RE.fullmatch(sha):
        raise Fail(2, f"{ref!r} does not name a commit")
    return sha


def read_text(path: Path, what: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Fail(2, f"cannot read {what} {path}: {exc}") from exc


def report_path(repo: Path, plan_id: str, out: str) -> Path:
    """The report must sit at <repo>/.planning/<PLAN_ID>/reviews/<file> (what --record accepts)."""
    if not PLAN_ID_RE.fullmatch(plan_id):
        raise Fail(
            2,
            "PLAN_ID is missing or malformed; run inside a worktree:new worktree or pass --plan-id",
        )
    # No symlinked directory between the repo and reviews/: resolve() would follow one and
    # move the allowed destination (and every report or stream write) outside the repo.
    step = repo
    for part in (".planning", plan_id, "reviews"):
        step = step / part
        if step.is_symlink():
            raise Fail(
                2, f"{step} is a symlink; the report directory must be a real directory"
            )
    reviews = step.resolve()
    if reviews != repo.resolve() / ".planning" / plan_id / "reviews":
        raise Fail(2, f"{step} does not resolve inside {repo}")
    raw = Path(out)
    given = raw if raw.is_absolute() else reviews / raw
    # Check the link before resolve(), which would follow it and hide it.
    if given.is_symlink():
        raise Fail(2, f"--out {given} is a symlink")
    path = given.resolve()
    if path.parent != reviews or not path.name or path.name.startswith("."):
        raise Fail(2, f"--out must be a file directly under {reviews}")
    if path.is_dir():
        raise Fail(2, f"--out {path} is a symlink or directory")
    return path


def extract_blocks(text: str) -> list[str]:
    return [m.group(1) for m in BLOCK_RE.finditer(text)]


def parse_block(body: str) -> dict[str, Any]:
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise Fail(3, f"the stage1-findings block is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise Fail(3, "the stage1-findings block is not a JSON object")
    return data


def read_existing(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    blocks = extract_blocks(read_text(path, "existing report"))
    if len(blocks) != 1:
        raise Fail(
            2, f"existing report {path} must hold exactly one stage1-findings block"
        )
    return parse_block(blocks[0])


def template(guard: Path, head: str, repo: Path) -> str:
    """The skeleton comes from the live guard at run time, so format changes follow automatically."""
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(guard),
            "--print-template",
            "--head",
            head,
            "--repo",
            str(repo),
        ],
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
        cwd=str(repo),
    )
    if proc.returncode != 0 or "stage1-findings" not in proc.stdout:
        raise Fail(
            2,
            f"{guard} --print-template failed: {(proc.stdout + proc.stderr).strip()[:300]}",
        )
    return proc.stdout


def build_prompt(
    *,
    head: str,
    base: str,
    round_no: int,
    skeleton: str,
    existing: str | None,
    extra: str,
    diff: str,
    log: str,
    checkout_is_head: bool,
) -> str:
    where = (
        "The working tree is at this commit, so Read/Grep/Glob show the reviewed code."
        if checkout_is_head
        else "The working tree is NOT at this commit; judge the code from the diff below, and "
        "treat files you Read as possibly newer."
    )
    parts = [
        f"You are an independent, read-only Stage 1 code reviewer. Review commit {head} against "
        f"base {base} (the merge base). You have Read, Grep and Glob only; the commits and diff "
        f"are below. {where} Apply ~/.agents/review-standards.md if it is readable. This is "
        f"review round {round_no}.",
        "Report real defects only (correctness, security, data loss, contract or doc drift), "
        "each with a severity of critical, high, medium, low or nit, a repo-relative `file` and, "
        "where you can, `lines`. Every new finding is `open`.",
        f"Commits ({base[:12]}..{head[:12]}):\n{log}",
        f"Diff:\n```diff\n{diff}\n```",
    ]
    if existing is not None:
        parts.append(
            "The report so far is below. Copy every earlier round into your block unchanged, then "
            f"add round {round_no}. In round {round_no}, re-check each earlier finding at this "
            "head and list it with the same id and severity: confirm it `fixed` (with the fixing "
            "commit `sha` on this branch and the `file`/`files` it touched) only when the code at "
            "this head shows the fix, otherwise keep it `open`; new findings are `open`.\n\n"
            + existing
        )
    if extra.strip():
        parts.append("Extra instructions from the author:\n" + extra.strip())
    parts.append(
        "OUTPUT CONTRACT. Your final reply is the only thing captured, as plain text. Print the "
        "whole report there: short prose, then exactly one fenced code block whose info string "
        f'is `json stage1-findings`, with "head": "{head}" and round {round_no} as its last '
        "round. Do not send it with a message tool, do not write files, and never reply with a "
        "pointer such as 'see above' or 'I sent the report'. Follow this skeleton exactly:\n\n"
        + skeleton
    )
    return "\n\n".join(parts)


def claude_argv(
    claude: str, model: str, effort: str | None, max_turns: int
) -> list[str]:
    argv = [
        claude,
        "-p",
        "--model",
        model,
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
        # An allowlist, not just a deny list: --tools limits the built-in set and
        # --strict-mcp-config (with no --mcp-config) loads no MCP servers, so tools the user
        # allows in settings (Artifact, SendMessage, Skill, mcp__*) never reach the reviewer.
        "--tools",
        ",".join(ALLOWED_TOOLS),
        "--strict-mcp-config",
        "--permission-mode",
        "default",
        "--max-turns",
        str(max_turns),
        "--allowedTools",
        ",".join(ALLOWED_TOOLS),
        "--disallowedTools",
        ",".join(DISALLOWED_TOOLS),
    ]
    if effort:
        argv[2:2] = ["--effort", effort]
    return argv


def child_env(parent: dict[str, str]) -> dict[str, str]:
    env = dict(parent)
    for name in SUBSCRIPTION_ONLY_UNSET:
        env.pop(name, None)
    return env


def assistant_text(stream: str) -> tuple[list[str], list[str], str | None, bool]:
    """Every assistant text block, tool names used, the result text, and whether it errored."""
    texts: list[str] = []
    tools: list[str] = []
    result: str | None = None
    is_error = False
    for line in stream.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            listed = event.get("tools")
            if isinstance(listed, list):
                tools.extend(f"init:{t}" for t in listed)
            if event.get("mcp_servers"):
                tools.append("init:mcp_servers")
        if kind == "assistant":
            message = event.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    texts.append(block["text"])
                elif block.get("type") == "tool_use":
                    tools.append(str(block.get("name")))
        elif kind == "result":
            if isinstance(event.get("result"), str):
                result = event["result"]
            is_error = bool(event.get("is_error")) or event.get("subtype") not in (
                None,
                "success",
            )
    return texts, tools, result, is_error


def pick_report(texts: list[str], result: str | None) -> tuple[str, str]:
    """The last text that holds exactly one block wins; returns (report text, block body)."""
    candidates = list(texts)
    if result is not None and result not in candidates:
        candidates.append(result)
    for text in reversed(candidates):
        blocks = extract_blocks(text)
        if len(blocks) == 1:
            return text, blocks[0]
        if len(blocks) > 1:
            raise Fail(
                3,
                "the reviewer printed more than one stage1-findings block in one message",
            )
    raise Fail(
        3,
        "the reviewer's output has no ```json stage1-findings block (a pointer-only reply such as "
        "'I sent you the report' is not a report)",
    )


def _has_placeholder(value: object) -> bool:
    """True when any string value is exactly the template's "TODO" (prose mentioning TODO is fine)."""
    if isinstance(value, str):
        return value.strip().upper() == "TODO"
    if isinstance(value, dict):
        return any(_has_placeholder(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_placeholder(v) for v in value)
    return False


def validate(
    data: dict[str, Any], head: str, round_no: int, existing: dict[str, Any] | None
) -> None:
    if data.get("schema") != SCHEMA:
        raise Fail(3, f"block schema is {data.get('schema')!r}, expected {SCHEMA!r}")
    if _has_placeholder(data):
        # --print-template marks values the reviewer must fill (e.g. research routes) as "TODO".
        raise Fail(3, "the block still holds TODO placeholders from the template")
    if data.get("head") != head:
        raise Fail(3, f"block head is {data.get('head')!r}, expected {head}")
    rounds = data.get("rounds")
    if (
        not isinstance(rounds, list)
        or not rounds
        or not all(isinstance(r, dict) for r in rounds)
    ):
        raise Fail(3, "block has no rounds")
    if rounds[-1].get("round") != round_no:
        raise Fail(
            3, f"block's last round is {rounds[-1].get('round')!r}, expected {round_no}"
        )
    if existing is not None:
        before = existing.get("rounds") or []
        if rounds[: len(before)] != before or len(rounds) != len(before) + 1:
            raise Fail(
                3,
                "the reviewer changed or dropped an earlier round of the existing report",
            )


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".stage1-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text if text.endswith("\n") else text + "\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def run(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    head = resolve_commit(repo, args.head)
    base_ref = args.base or "origin/main"
    base = git(repo, "merge-base", "--end-of-options", base_ref, head)
    if not SHA_RE.fullmatch(base):
        raise Fail(2, f"no merge base between {base_ref} and {head}")
    if args.round < 1:
        raise Fail(2, "--round must be at least 1")
    out = report_path(repo, args.plan_id or os.environ.get("PLAN_ID", ""), args.out)
    existing_data = read_existing(out)
    if args.round > 1 and existing_data is None:
        raise Fail(2, f"--round {args.round} needs the earlier rounds in {out}")
    if args.round == 1 and existing_data is not None:
        raise Fail(
            2,
            f"{out} already exists; pass --round N to add a round, or choose another --out",
        )
    if existing_data is not None:
        # Checked before claude runs, so a wrong --round never costs a review.
        prior = [
            r.get("round")
            for r in existing_data.get("rounds") or []
            if isinstance(r, dict)
        ]
        if prior and isinstance(prior[-1], int) and args.round <= prior[-1]:
            raise Fail(
                2,
                f"--round {args.round} must be greater than the existing last round {prior[-1]}",
            )
    if existing_data is not None and existing_data.get("head") != head:
        # A new round reviews the current head; earlier rounds stay as they were.
        existing_data = dict(existing_data, head=head)
    extra = (
        read_text(Path(args.prompt_file), "--prompt-file") if args.prompt_file else ""
    )
    skeleton = template(Path(args.guard), head, repo)
    existing_text = None
    if existing_data is not None:
        existing_text = (
            "```json stage1-findings\n" + json.dumps(existing_data, indent=2) + "\n```"
        )
    checkout_is_head = git(repo, "rev-parse", "HEAD") == head and not git(
        repo, "status", "--porcelain", "--untracked-files=no"
    )
    diff = git(
        repo, "diff", "--no-ext-diff", "--no-textconv", "--no-color", f"{base}...{head}"
    )
    if len(diff) > MAX_DIFF_CHARS and not checkout_is_head:
        # Without the full diff the reviewer reads files, which must then be the reviewed head.
        raise Fail(
            2,
            f"the diff is {len(diff)} chars (limit {MAX_DIFF_CHARS}) and the working tree is not "
            "a clean checkout of --head; check the head out cleanly, or review a smaller range",
        )
    if len(diff) > MAX_DIFF_CHARS:
        stat = git(
            repo, "diff", "--no-ext-diff", "--no-textconv", "--stat", f"{base}...{head}"
        )
        diff = (
            f"(diff is {len(diff)} chars, over the {MAX_DIFF_CHARS} limit; the stat is below. "
            "Read the changed files, or pass --prompt-file with a slice to review.)\n"
            + stat
        )
    # Each commit with the files it changed, so a reviewer confirming a fix can cite the commit
    # that touched the finding's file (the guard checks that binding).
    log = git(
        repo, "log", "--no-color", "--name-status", "--format=%H %s", f"{base}..{head}"
    )
    prompt = build_prompt(
        head=head,
        base=base,
        round_no=args.round,
        skeleton=skeleton,
        existing=existing_text,
        extra=extra,
        diff=diff,
        log=log,
        checkout_is_head=checkout_is_head,
    )
    argv = claude_argv(args.claude, args.model, args.effort, args.max_turns)
    if args.dry_run:
        plan = {
            "argv": argv,
            "cwd": str(repo),
            "out": str(out),
            "prompt_chars": len(prompt),
        }
        sys.stdout.write(json.dumps(plan) + "\n")
        return 0
    try:
        proc = subprocess.run(
            argv,
            input=prompt,
            capture_output=True,
            text=True,
            check=False,
            cwd=str(repo),
            env=child_env(dict(os.environ)),
            timeout=args.timeout,
        )
    except subprocess.TimeoutExpired as exc:
        partial = exc.stdout or ""
        if isinstance(partial, bytes):
            partial = partial.decode(errors="replace")
        raw_path = out.with_name(out.name + f".round{args.round}.stream.jsonl")
        write_atomic(raw_path, partial[-MAX_STREAM_BYTES:])
        raise Fail(
            4,
            f"claude -p timed out after {args.timeout}s; partial stream kept at {raw_path}",
        ) from exc
    except OSError as exc:
        raise Fail(4, f"could not run {args.claude}: {exc}") from exc
    # Keep the tail: the result event that carries the report comes last.
    stream = (proc.stdout or "")[-MAX_STREAM_BYTES:]
    raw_path = out.with_name(out.name + f".round{args.round}.stream.jsonl")
    texts, tools, result, is_error = assistant_text(stream)
    blocked = sorted({t for t in tools if t.removeprefix("init:") not in ALLOWED_TOOLS})
    try:
        if any(t.startswith("init:") for t in blocked):
            raise Fail(
                4,
                "the reviewer session had tools beyond Read/Grep/Glob; refusing its report",
            )
        if proc.returncode != 0 or is_error:
            raise Fail(
                4,
                f"claude -p failed (exit {proc.returncode}): {(proc.stderr or '').strip()[-300:]}",
            )
        report, body = pick_report(texts, result)
        data = parse_block(body)
        validate(data, head, args.round, existing_data)
    except Fail as exc:
        write_atomic(raw_path, stream)
        note = (
            f" (tools outside Read/Grep/Glob: {', '.join(blocked)})" if blocked else ""
        )
        raise Fail(exc.code, f"{exc}{note}; raw stream kept at {raw_path}") from exc
    write_atomic(out, report)
    sys.stdout.write(
        f"review:stage1: round {args.round} report for {head[:12]} written to {out}\n"
        "review:stage1: next: set each finding's disposition, then python3 -I -B "
        f"{args.guard} --record --review-report {out} --summary '...'\n"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=".")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument(
        "--base", default=None, help="diff base ref (default origin/main)"
    )
    parser.add_argument("--round", type=int, default=1)
    parser.add_argument("--out", default="stage1.md")
    parser.add_argument("--plan-id", default=None)
    parser.add_argument("--prompt-file", default=None)
    parser.add_argument("--model", default="opus")
    parser.add_argument("--effort", default=None)
    parser.add_argument("--max-turns", type=int, default=60)
    parser.add_argument("--timeout", type=int, default=1800)
    parser.add_argument("--claude", default="claude")
    parser.add_argument("--guard", default=str(DEFAULT_GUARD))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except Fail as exc:
        sys.stderr.write(f"review:stage1: {exc}\n")
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
