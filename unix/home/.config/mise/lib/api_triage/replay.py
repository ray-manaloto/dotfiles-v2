"""Run the trusted advisory reviewer (review.py: Responses review + Decisions triage) locally (D10 pilot).

`mise run api:triage` calls this twice:

* `collect` runs review.run with no credentials. Its GitHub reads go through `gh api` and are
  recorded in order; the first OpenAI request stops the run. A PR the reviewer would decline (closed,
  moved, private, too large) stops here, before any reservation.
* `replay` runs review.run again inside the strict-egress api-review fnox proxy (api.openai.com only),
  under `api:run`. GitHub reads are served from the recording, in the same order, so the reviewed
  revision is exactly the collected one; any unrecorded GitHub request fails the run. OpenAI requests
  go to review.request_json. On success it reports the provider-metered cost to the ledger.

Stdlib only, like review.py. Exit codes: 0 ok, 2 bad input or error, 3 declined, 4 replay incomplete.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from pathlib import Path

GITHUB_API = "https://api.github.com/"
MAX_RECORD_BYTES = 8_000_000
# Ledger settlement multiplies the metered cost by this margin, so a price drift or rounding never
# under-counts. A run with any OpenAI response lacking token usage reports nothing (full budget).
SETTLE_MARGIN = 1.25


def say(text: str, *, err: bool = False) -> None:
    """User-facing task output (stdlib only, like review.py)."""
    (sys.stderr if err else sys.stdout).write(text + "\n")


class ReadyForModel(Exception):
    """Collection reached the first OpenAI request: every GitHub read the run needs is recorded."""


def load_review(pipeline: Path):
    sys.path.insert(0, str(pipeline))
    import review  # trusted pipeline directory, added above

    return review


def base_env(args: dict[str, str], out: Path) -> dict[str, str]:
    out.mkdir(parents=True, exist_ok=True)
    return {
        "GITHUB_REPOSITORY": args["repo"],
        "DEFAULT_BRANCH": "main",
        "PR_NUMBER": args["pr"],
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "REPO_PRIVATE": args["private"],
        "ALLOW_PRIVATE_DIFF": args["allow_private"],
        "REVIEW_PROVIDER": "openai",
        "GITHUB_TOKEN": "unused-gh-api-serves-github",
        "GITHUB_STEP_SUMMARY": str(out / "summary.md"),
        "GITHUB_OUTPUT": str(out / "outputs.txt"),
        "REVIEW_OUTPUT_DIR": str(out / "review"),
    }


def gh_get(url: str) -> object:
    path = url.removeprefix(GITHUB_API)
    proc = subprocess.run(
        ["gh", "api", "-H", "Accept: application/vnd.github+json", path],
        capture_output=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        raise SystemExit(
            f"api:triage: gh api {path.split('?')[0]} failed (exit {proc.returncode})"
        )
    if len(proc.stdout) > MAX_RECORD_BYTES:
        raise SystemExit("api:triage: a GitHub response exceeded the size limit")
    return json.loads(proc.stdout)


def declined(out: Path) -> str | None:
    outputs = out / "outputs.txt"
    if outputs.is_file():
        for line in outputs.read_text(encoding="utf-8").splitlines():
            if line.startswith("decline_note="):
                return line.removeprefix("decline_note=")
    return None


def collect(pipeline: Path, recording: Path, out: Path, args: dict[str, str]) -> int:
    review = load_review(pipeline)
    model_urls = {review.OPENAI_ENDPOINT, review.triage.ENDPOINT}
    log: list[list[object]] = []

    def send(url, token, *, body=None):
        if url in model_urls:
            raise ReadyForModel
        if not url.startswith(GITHUB_API) or body is not None:
            raise SystemExit(
                "api:triage: collection made an unexpected request; refusing"
            )
        result = gh_get(url)
        log.append([url, result])
        return result

    env = base_env(args, out)
    env["REVIEW_API_KEY"] = "collect-only-no-credential"
    try:
        review.run(env, send)
    except ReadyForModel:
        recording.write_text(json.dumps(log), encoding="utf-8")
        say(f"api:triage: collected {len(log)} GitHub responses; the review would run")
        return 0
    except review.ReviewError as exc:
        say(f"api:triage: {exc}", err=True)
        return 2
    note = declined(out) or "the reviewer returned without a model request"
    say(f"api:triage: PR #{args['pr']} {note}; nothing spent")
    return 3


def fully_metered(url: str, result: object, review) -> bool:
    """True only if every token count the price uses is a non-negative int (else review.metered prices it 0)."""
    usage = result.get("usage") if isinstance(result, dict) else None
    if not isinstance(usage, dict):
        return False
    # Responses bills output; Decisions bills uncached input only (docs/openai-pr-pipeline.md).
    fields = ["input_tokens"] + (
        ["output_tokens"] if url == review.OPENAI_ENDPOINT else []
    )
    if not all(type(usage.get(name)) is int and usage[name] >= 0 for name in fields):
        return False
    details = usage.get("input_tokens_details")
    cached = details.get("cached_tokens", 0) if isinstance(details, dict) else 0
    return type(cached) is int and cached >= 0


def replay(pipeline: Path, recording: Path, out: Path, args: dict[str, str]) -> int:
    review = load_review(pipeline)
    model_urls = {review.OPENAI_ENDPOINT, review.triage.ENDPOINT}
    log = json.loads(recording.read_text(encoding="utf-8"))
    key = os.environ.get("OPENAI_REVIEW_API_KEY", "")
    if not key:
        say(
            "api:triage: OPENAI_REVIEW_API_KEY is not set inside the proxy",
            err=True,
        )
        return 2
    calls = {"model": 0, "metered": 0}

    def send(url, token, *, body=None):
        if url in model_urls:
            calls["model"] += 1
            result = review.request_json(url, key, body=body)
            if fully_metered(url, result, review):
                calls["metered"] += 1
            return result
        if not log or log[0][0] != url or body is not None:
            raise review.ReviewError("Replay saw an unrecorded GitHub request.")
        return log.pop(0)[1]

    env = base_env(args, out)
    env["REVIEW_API_KEY"] = key
    try:
        review.run(env, send)
    except (review.ReviewError, review.triage.TriageError) as exc:
        say(f"api:triage: {exc}", err=True)
        return 2
    findings_path = out / "review" / "findings.json"
    if not findings_path.is_file():
        say(
            f"api:triage: no findings written ({declined(out) or 'unknown reason'})",
            err=True,
        )
        return 4
    result = json.loads(findings_path.read_text(encoding="utf-8"))
    cost = result.get("cost_usd")
    settle = os.environ.get("API_LEDGER_SETTLE_FILE")
    if (
        settle
        and calls["model"] > 0
        and calls["metered"] == calls["model"]
        and isinstance(cost, (int, float))
        and math.isfinite(cost)
        and cost >= 0
    ):
        Path(settle).write_text(
            json.dumps({"usd": round(cost * SETTLE_MARGIN + 1e-6, 6)}), encoding="utf-8"
        )
    # The passed/held counts come once, from `summarize` on the delivered file (tasks/api/triage).
    say(f"api:triage: metered ${cost} over {calls['model']} OpenAI request(s)")
    return 0


MAX_NAMED_SKIPPED = 5


def summarize(findings_path: Path) -> int:
    """Print what the review covered: passed and held findings, and files it skipped (bounded, untrusted data)."""
    try:
        data = json.loads(findings_path.read_text(encoding="utf-8"))
        findings, shadow = data.get("findings"), data.get("shadow", [])
        skipped = data.get("skipped", [])
        # Absent in artifacts written before the key existed.
        omitted = data.get("omitted", 0)
        if not all(isinstance(x, list) for x in (findings, shadow, skipped)):
            raise ValueError
        if type(omitted) is not int or omitted < 0:
            raise ValueError
    except (OSError, ValueError, AttributeError):
        say("api:triage: findings file is unreadable", err=True)
        return 2
    say(
        f"api:triage: {len(findings)} finding(s) passed triage, {len(shadow)} held, "
        f"{len(skipped)} file(s) not reviewed"
    )
    if omitted:
        say(f"api:triage:   {omitted} finding(s) omitted by the review cap")
    for entry in skipped[:MAX_NAMED_SKIPPED]:
        if isinstance(entry, dict):
            # Paths come from GitHub; keep one printable line each.
            path = "".join(c for c in str(entry.get("path", "?")) if c.isprintable())[
                :200
            ]
            reason = "".join(
                c for c in str(entry.get("reason", "?")) if c.isprintable()
            )[:40]
            say(f"api:triage:   not reviewed: {path} ({reason})")
    if len(skipped) > MAX_NAMED_SKIPPED:
        say(f"api:triage:   ... and {len(skipped) - MAX_NAMED_SKIPPED} more")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "summarize":
        return summarize(Path(argv[1]))
    if len(argv) != 8 or argv[0] not in {"collect", "replay"}:
        say(
            "usage: replay.py collect|replay PIPELINE RECORDING OUT_DIR REPO PR PRIVATE ALLOW_PRIVATE",
            err=True,
        )
        return 2
    mode, pipeline, recording, out, repo, pr, private, allow = argv
    args = {"repo": repo, "pr": pr, "private": private, "allow_private": allow}
    fn = collect if mode == "collect" else replay
    return fn(Path(pipeline), Path(recording), Path(out), args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
