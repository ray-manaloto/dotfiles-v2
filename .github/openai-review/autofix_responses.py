"""Generate a KB candidate with the Responses API using the trusted prompt."""

import json
import re
import subprocess

from autofix import PROMPT_SEPARATOR, AutofixFailure, git, stage_diff
from review import (
    MAX_PATCH_BYTES,
    MODEL,
    OPENAI_ENDPOINT,
    SENSITIVE_TEXT,
    ReviewError,
    request_json,
    response_text,
)

MAX_FIX_OUTPUT_TOKENS = 12_000
# request_json's fixed HTTP error message; only the status code is taken from it.
HTTP_STATUS = re.compile(r"returned HTTP ([1-5][0-9]{2})\b")


def generate_patch(prompt, output, key, send=request_json, *, source, head):
    instructions, separator, data = prompt.read_text(encoding="utf-8").partition(
        PROMPT_SEPARATOR
    )
    if not key or not instructions or not separator or not data:
        raise AutofixFailure("missing-key")
    try:
        reply = send(
            OPENAI_ENDPOINT,
            key,
            body={
                "model": MODEL,
                "store": False,
                "reasoning": {"effort": "low"},
                "max_output_tokens": MAX_FIX_OUTPUT_TOKENS,
                "instructions": instructions,
                "input": data,
                "tools": [],
            },
        )
    except ReviewError as exc:
        status = HTTP_STATUS.search(str(exc))
        if status:
            raise AutofixFailure("http", int(status.group(1))) from None
        raise AutofixFailure("request") from None
    if not isinstance(reply, dict):
        raise AutofixFailure("not-completed")
    if reply.get("status") != "completed":
        details = reply.get("incomplete_details")
        reason = details.get("reason") if isinstance(details, dict) else None
        raise AutofixFailure(
            "truncated" if reason == "max_output_tokens" else "not-completed"
        )
    try:
        patch = response_text(reply, preserve_whitespace=True)
    except (ReviewError, AttributeError, KeyError, TypeError):
        # Also a malformed `completed` reply, such as a non-list `output`.
        raise AutofixFailure("empty-output") from None
    if patch.strip() == "No patch":
        return
    patch = patch.rstrip("\n") + "\n"
    if not patch.startswith("diff --git ") or len(patch.encode()) > MAX_PATCH_BYTES:
        raise AutofixFailure("not-a-diff")
    if SENSITIVE_TEXT.search(patch):
        raise AutofixFailure("sensitive")
    # The source is bare. Validate the index against the reviewed head before
    # uploading a candidate, without checking out or executing PR code.
    sources = json.loads(data)["sources"]
    git(source, "read-tree", head)
    try:
        stage_diff(source, patch.encode("utf-8"), set(sources), head=head)
    except subprocess.CalledProcessError:
        raise AutofixFailure("does-not-apply") from None
    except ValueError:
        raise AutofixFailure("rejected") from None
    output.write_text(patch, encoding="utf-8")
