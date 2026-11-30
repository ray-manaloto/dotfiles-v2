"""Pin the review pipeline that built a replay's Batch requests.

The Batch request digest depends on the files under `.github/openai-review/`, so a
cache-only phase must rebuild requests from the revision that submitted them rather
than from the working tree. `batch.json` records `pipeline = {sha, digest}`; the
cache-only `run` wrapper calls `resolve` to materialise that revision with
`git show <sha>:<path>` and puts the result on PYTHONPATH in place of the working tree.
"""

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PIPELINE_DIR = ".github/openai-review"
# Files that feed request construction: prompts, schema, repo policy, and the Decisions code.
PIPELINE_FILES = (
    "findings.schema.json",
    "repo.json",
    "repo.schema.json",
    "repo_config.py",
    "review.py",
    "triage.py",
)
SHA = re.compile(r"[0-9a-f]{40}")
LEGACY_HINT = (
    "The replay cache predates pipeline pinning (batch.json has no 'pipeline'). "
    "Rerun the cache-only phase with --pipeline-revision <sha> naming the commit "
    "that built the Batch requests (a bisect found df86a0d as the last matching "
    "commit for the historical cache). The request digest verifies the choice and "
    "the pin is then recorded in batch.json. Only the review pipeline files are "
    "pinned, not the replay code in tasks/openai/replay."
)


def digest(directory):
    """Content hash of the pipeline files in directory."""
    outer = hashlib.sha256()
    for name in PIPELINE_FILES:
        path = Path(directory) / name
        if not path.is_file():
            raise RuntimeError(f"The review pipeline is missing {name}.")
        body = path.read_bytes()
        outer.update(f"{name}\0{len(body)}\0".encode("ascii") + body)
    return outer.hexdigest()


def git(root, *args):
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, check=False, timeout=60
    )
    if result.returncode:
        raise RuntimeError(f"git {args[0]} failed.")
    return result.stdout


def current(root):
    """The pin for the committed pipeline at HEAD; refuses an uncommitted pipeline."""
    root = Path(root)
    sha = git(root, "rev-parse", "HEAD").decode("ascii").strip()
    committed = hashlib.sha256()
    for name in PIPELINE_FILES:
        body = git(root, "show", f"{sha}:{PIPELINE_DIR}/{name}")
        committed.update(f"{name}\0{len(body)}\0".encode("ascii") + body)
    working = digest(root / PIPELINE_DIR)
    if committed.hexdigest() != working:
        raise RuntimeError(
            f"{PIPELINE_DIR} differs from HEAD. Commit the pipeline change before "
            "submitting so the replay can pin a reproducible revision."
        )
    return {"sha": sha, "digest": working}


def expand(root, revision):
    """Full sha of a revision given as 7 to 40 hex digits."""
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{7,40}", revision):
        raise RuntimeError("The pipeline revision must be 7 to 40 hex digits of a sha.")
    try:
        full = git(root, "rev-parse", "--verify", f"{revision}^{{commit}}")
    except RuntimeError:
        raise RuntimeError(
            f"Pipeline revision {revision} is unavailable in this checkout (shallow "
            f"or pruned clone). Run `git fetch --unshallow` or `git fetch origin {revision}`, "
            "then retry."
        ) from None
    return full.decode("ascii").strip()


def materialise(root, cache, sha, expected=None):
    """Write the pipeline files at sha under the cache; return that directory."""
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise RuntimeError("The pinned pipeline revision is not a 40-character sha.")
    try:
        git(root, "cat-file", "-e", f"{sha}^{{commit}}")
    except RuntimeError:
        raise RuntimeError(
            f"Pinned review pipeline revision {sha[:12]} is unavailable in this "
            "checkout (shallow or pruned clone). Run `git fetch --unshallow` or "
            f"`git fetch origin {sha}`, then retry."
        ) from None
    target = Path(cache) / "pipeline" / sha
    if expected is None or not valid(target, expected):
        parent = target.parent
        parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{sha[:12]}.", dir=parent))
        try:
            for name in PIPELINE_FILES:
                try:
                    body = git(root, "show", f"{sha}:{PIPELINE_DIR}/{name}")
                except RuntimeError:
                    raise RuntimeError(
                        f"Revision {sha[:12]} has no {PIPELINE_DIR}/{name}; it is not "
                        "a review pipeline revision."
                    ) from None
                (staging / name).write_bytes(body)
            if target.exists():
                # A partial or corrupt earlier materialisation: replace it.
                shutil.rmtree(target, ignore_errors=True)
            # If a concurrent run won the race, its result is verified below.
            with contextlib.suppress(OSError):
                os.replace(staging, target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    actual = digest(target)
    if expected is not None and actual != expected:
        raise RuntimeError(
            f"Revision {sha[:12]} pipeline content hash differs from the pin in "
            "batch.json; the cache and the pin are inconsistent."
        )
    return target


def valid(directory, expected):
    try:
        return digest(directory) == expected
    except RuntimeError:
        return False


def checked_pin(value):
    """A well-formed pipeline pin from batch.json, or a clear refusal."""
    if (
        not isinstance(value, dict)
        or not SHA.fullmatch(str(value.get("sha")))
        or not re.fullmatch(r"[0-9a-f]{64}", str(value.get("digest")))
    ):
        raise RuntimeError(
            "batch.json has a malformed 'pipeline' pin (need a 40-hex sha and a "
            "64-hex digest). Remove the field and use --pipeline-revision <sha> "
            "to re-pin a legacy cache."
        )
    return value


def resolve(root, cache, revision=None):
    """Directory of the pipeline a cache-only phase must import from."""
    receipt = Path(cache) / "batch.json"
    if not receipt.is_file():
        raise RuntimeError(
            "No batch.json in the replay cache; run the submit phase first."
        )
    data = json.loads(receipt.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError("batch.json is malformed.")
    pinned = data.get("pipeline")
    if pinned is None:
        if revision is None:
            raise RuntimeError(LEGACY_HINT)
        return materialise(root, cache, expand(root, revision))
    pinned = checked_pin(pinned)
    if revision is not None and expand(root, revision) != pinned["sha"]:
        raise RuntimeError(
            "--pipeline-revision conflicts with the pin recorded in batch.json."
        )
    return materialise(root, cache, pinned["sha"], pinned["digest"])


def adopt(cache, directory, sha):
    """Record the pin of a verified legacy cache in batch.json."""
    receipt = Path(cache) / "batch.json"
    data = json.loads(receipt.read_text(encoding="utf-8"))
    if "pipeline" in data:
        return
    data["pipeline"] = {"sha": sha, "digest": digest(directory)}
    temporary = receipt.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=True) + "\n", encoding="utf-8")
    os.replace(temporary, receipt)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--cache", required=True)
    parser.add_argument("--revision")
    args = parser.parse_args()
    try:
        sys.stdout.write(f"{resolve(args.root, args.cache, args.revision)}\n")
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.stderr.write(f"replay_failed: {exc}\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
