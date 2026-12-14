"""Sanctioned workflow dispatch for agents: `gh:dispatch`.

The managed Claude permissions deny `gh workflow run` and `gh api` writes under `actions/workflows`. This task
is the task-scoped allow (D95 pattern): it dispatches only workflows named in gh-dispatch-allowlist.json, only
with the input keys and value patterns that entry lists, only on a ref matching the entry's ref_pattern, and
only in the pinned repository. gh is the mise-resolved absolute binary (the resolver ref_publish.py uses) with
a sanitised environment, and the API call names `--hostname github.com`. Anything else exits 2.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ALLOWLIST = REPO_ROOT / "unix/home/.config/mise/assets/gh-dispatch-allowlist.json"
PINNED_REPOSITORY = "ray-manaloto/dotfiles-v2"
WORKFLOW_FILE = re.compile(r"[a-z0-9][a-z0-9-]*\.yml")
INPUT_KEY = re.compile(r"[a-z][a-z0-9_]*")
GITHUB_HOST = "github.com"
API_VERSION = "2026-03-10"
REFUSED = 2


def _load_ref_publish():
    spec = importlib.util.spec_from_file_location(
        "ref_publish", Path(__file__).with_name("ref_publish.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Refused(Exception):
    """A request the task will not perform; the message names the rule."""


def _full(pattern: object, value: str, what: str) -> None:
    if not isinstance(pattern, str):
        raise Refused(f"allowlist {what} pattern is not a string")
    try:
        ok = re.fullmatch(pattern, value)
    except re.error as exc:
        raise Refused(f"allowlist {what} pattern is invalid: {exc}") from exc
    if not ok:
        raise Refused(f"{what} {value!r} does not match {pattern!r}")


def load_allowlist(path: Path = ALLOWLIST) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"cannot read {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise Refused(f"{path.name} must be a JSON object")
    if data.get("repository") != PINNED_REPOSITORY:
        raise Refused(f"{path.name}: repository must be {PINNED_REPOSITORY}")
    workflows = data.get("workflows")
    if not isinstance(workflows, dict) or not workflows:
        raise Refused(f"{path.name} has no workflows")
    for name, entry in workflows.items():
        if not (
            WORKFLOW_FILE.fullmatch(name)
            and isinstance(entry, dict)
            and set(entry) == {"ref_pattern", "inputs"}
            and isinstance(entry["inputs"], dict)
            and all(
                INPUT_KEY.fullmatch(k) and isinstance(v, dict) and set(v) == {"pattern"}
                for k, v in entry["inputs"].items()
            )
        ):
            raise Refused(f"{path.name}: malformed entry {name!r}")
    return workflows


def validate(
    workflows: dict, workflow: str, ref: str, fields: Sequence[str]
) -> dict[str, str]:
    """Return the validated inputs, or raise Refused."""
    entry = workflows.get(workflow)
    if entry is None:
        raise Refused(
            f"{workflow!r} is not in gh-dispatch-allowlist.json "
            f"(allowed: {', '.join(sorted(workflows))})"
        )
    _full(entry["ref_pattern"], ref, "--ref")
    inputs: dict[str, str] = {}
    for field in fields:
        key, sep, value = field.partition("=")
        if not sep:
            raise Refused(f"-f {field!r} must be key=value")
        if key in inputs:
            raise Refused(f"input {key!r} given more than once")
        rule = entry["inputs"].get(key)
        if rule is None:
            allowed = ", ".join(sorted(entry["inputs"])) or "none"
            raise Refused(f"{workflow} takes no input {key!r} (allowed: {allowed})")
        _full(rule["pattern"], value, f"input {key}")
        inputs[key] = value
    return inputs


def dispatch(
    workflow: str, ref: str, inputs: dict[str, str], *, gh: str, env: dict[str, str]
) -> subprocess.CompletedProcess:
    cmd = [
        gh,
        "api",
        "--hostname",
        GITHUB_HOST,
        "-X",
        "POST",
        "-H",
        f"X-GitHub-Api-Version: {API_VERSION}",
        f"repos/{PINNED_REPOSITORY}/actions/workflows/{workflow}/dispatches",
        "-f",
        f"ref={ref}",
    ]
    for key, value in inputs.items():
        cmd += ["-f", f"inputs[{key}]={value}"]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        env=env,
        stdin=subprocess.DEVNULL,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gh:dispatch", allow_abbrev=False)
    parser.add_argument("--workflow", required=True)
    parser.add_argument("--ref", default="main")
    parser.add_argument("-f", "--field", action="append", default=[])
    args = parser.parse_args(argv)  # argparse errors exit 2
    try:
        workflows = load_allowlist()
        inputs = validate(workflows, args.workflow, args.ref, args.field)
    except Refused as exc:
        sys.stderr.write(f"gh:dispatch: refused: {exc}\n")
        return REFUSED
    rp = _load_ref_publish()
    try:
        gh = rp._resolve_tool("gh", guest_lease=True)
        env = rp._tool_env(rp._sanitized_env(), gh)
    except rp.Refused as exc:
        sys.stderr.write(f"gh:dispatch: refused: {exc}\n")
        return REFUSED
    proc = dispatch(args.workflow, args.ref, inputs, gh=gh, env=env)
    if proc.returncode != 0:
        sys.stderr.write(
            f"gh:dispatch: gh failed ({proc.returncode}): {proc.stderr.strip()[:300]}\n"
        )
        return 1
    run_id = ""
    with contextlib.suppress(ValueError, AttributeError):
        run_id = str(json.loads(proc.stdout or "{}").get("workflow_run_id") or "")
    shown = " ".join(f"{k}={v}" for k, v in inputs.items())
    message = (
        f"dispatched {args.workflow} on {args.ref} in {PINNED_REPOSITORY}"
        + (f" ({shown})" if shown else "")
        + (
            f"; run {run_id}: https://github.com/{PINNED_REPOSITORY}/actions/runs/{run_id}"
            if run_id
            else ""
        )
    )
    sys.stdout.write(message + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
