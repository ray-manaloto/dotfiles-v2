"""Generate a KB candidate with the Responses API using the trusted prompt."""

import json

from autofix import PROMPT_SEPARATOR, git, stage_diff
from review import (
    MAX_PATCH_BYTES,
    MODEL,
    OPENAI_ENDPOINT,
    SENSITIVE_TEXT,
    request_json,
    response_text,
)

MAX_FIX_OUTPUT_TOKENS = 12_000


def generate_patch(prompt, output, key, send=request_json, *, source, head):
    instructions, separator, data = prompt.read_text(encoding="utf-8").partition(
        PROMPT_SEPARATOR
    )
    if not key or not instructions or not separator or not data:
        raise ValueError("Autofix requires a key and a prepared prompt.")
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
    patch = response_text(reply, preserve_whitespace=True)
    if patch.strip() == "No patch":
        return
    patch = patch.rstrip("\n") + "\n"
    if not patch.startswith("diff --git ") or len(patch.encode()) > MAX_PATCH_BYTES:
        raise ValueError("Autofix response must be a bounded Git diff.")
    if SENSITIVE_TEXT.search(patch):
        raise ValueError("Autofix patch contains potentially sensitive text.")
    # The source is bare. Validate the index against the reviewed head before
    # uploading a candidate, without checking out or executing PR code.
    sources = json.loads(data)["sources"]
    git(source, "read-tree", head)
    stage_diff(source, patch.encode("utf-8"), set(sources), head=head)
    output.write_text(patch, encoding="utf-8")
