"""Sanctioned read-only GitHub API reads for agents: `gh:read`.

Raw `gh api` is prompt-shaped for writes: the flag that makes it a POST
(`-X`, `--method`, `-f`, `-F`, `--field`, `--raw-field`, `--input`) can be
smuggled past command-text permission globs with shell quoting
(`"-""X"`), because globs match the raw command string while the shell
parses first. This task is the task-scoped allow (the D95 pattern, like
`gh:reply`): it validates the agent's argv AFTER shell parsing, pins
`--method GET`, and accepts only an endpoint under the pinned repository
plus `--jq`/`--template` values. Anything else exits 2. Run it through
`~/.local/bin/dotfiles-sanctioned gh:read`.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

PINNED_REPOSITORY = "ray-manaloto/dotfiles-v2"
GITHUB_HOST = "github.com"
REFUSED = 2

_ENDPOINT = re.compile(
    r"/?repos/ray-manaloto/dotfiles-v2"
    r"(?:/[A-Za-z0-9_.~%\-]+)*"
    r"(?:\?[A-Za-z0-9_.~%\-=&+]*)?"
)
_VALUE_FLAGS = {
    "--jq": "--jq",
    "-q": "--jq",
    "--template": "--template",
    "-t": "--template",
}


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


def _check_endpoint(token: str) -> None:
    core = token.split("?", 1)[0]
    if ".." in core.split("/") or not _ENDPOINT.fullmatch(token):
        raise Refused(f"endpoint {token!r} must be under repos/{PINNED_REPOSITORY}/")


def build_argv(argv: Sequence[str]) -> list[str]:
    """Validate post-shell-parsing argv; return the pinned GET argv or raise Refused."""
    endpoint: str | None = None
    extra: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in _VALUE_FLAGS:
            if i + 1 >= len(argv):
                raise Refused(f"{tok} needs a value")
            extra += [_VALUE_FLAGS[tok], argv[i + 1]]
            i += 2
            continue
        if tok.startswith("-"):
            raise Refused(
                f"flag {tok!r} is not allowed: gh:read pins --method GET and "
                "takes only --jq/--template values"
            )
        if endpoint is not None:
            raise Refused(f"unexpected extra argument {tok!r}")
        _check_endpoint(tok)
        endpoint = tok
        i += 1
    if endpoint is None:
        raise Refused(f"an endpoint under repos/{PINNED_REPOSITORY}/ is required")
    return [endpoint, "--method", "GET", *extra]


def main(argv: Sequence[str] | None = None) -> int:
    try:
        api_flags = build_argv(list(sys.argv[1:] if argv is None else argv))
    except Refused as exc:
        sys.stderr.write(f"gh:read: refused: {exc}\n")
        return REFUSED
    rp = _load_ref_publish()
    try:
        gh = rp._resolve_tool("gh")
        env = rp._tool_env(rp._sanitized_env(), gh)
    except rp.Refused as exc:
        sys.stderr.write(f"gh:read: refused: {exc}\n")
        return REFUSED
    proc = subprocess.run(
        [gh, "api", "--hostname", GITHUB_HOST, *api_flags],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        sys.stderr.write(
            f"gh:read: gh failed ({proc.returncode}): {proc.stderr.strip()[:300]}\n"
        )
        return 1
    sys.stdout.write(proc.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
