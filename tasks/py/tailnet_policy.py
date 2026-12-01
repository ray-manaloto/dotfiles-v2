#!/usr/bin/env python3
"""Check or apply the dotfiles-v2 rules in the live Tailscale tailnet policy file.

The policy is HuJSON (comments, trailing commas). Edits are minimal text insertions so the owner's
comments and layout survive; nothing is round-tripped through a JSON serializer. Apply follows the
same contract as tailscale/gitops-pusher: POST /acl/validate first, then POST /acl with
`If-Match: "<etag>"` from the read, so a concurrent console edit is never overwritten (HTTP 412).

Only the inserted lines are ever printed; the rest of the policy (emails, hosts, IPs) is not.
The API key comes from TAILSCALE_API_KEY (injected by `#MISE secrets` in tasks/tailnet/policy)
and is never printed.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

API = "https://api.tailscale.com/api/v2/tailnet/-"
# The dev-env guests (pc/mac containers, Tart VM) reach the board on the pc host. Narrowest rule:
# one tag pair, TCP 443 only. The test asserts 443 is open and SSH (22) is not.
REQUIRED_GRANT = {"src": ["tag:dev-env"], "dst": ["tag:pc-x86"], "ip": ["tcp:443"]}
REQUIRED_TEST = {
    "src": "tag:dev-env",
    "accept": ["tag:pc-x86:443"],
    "deny": ["tag:pc-x86:22"],
}
# GitHub-hosted CI runners join as ephemeral `tag:ci` nodes (tailscale/github-action, OIDC) only to
# probe and use the pc apt cache (acu-trial on tcp:3142). Never `*`: the tag may reach nothing else.
CI_APT_CACHE_GRANT = {"src": ["tag:ci"], "dst": ["tag:pc-x86"], "ip": ["tcp:3142"]}
CI_APT_CACHE_TEST = {
    "src": "tag:ci",
    "accept": ["tag:pc-x86:3142"],
    "deny": ["tag:pc-x86:22", "tag:pc-x86:443"],
}
# tag:ci must be owned or Tailscale rejects the grant ("tag not found"). Insert-only: an existing
# owner list is never rewritten.
TAG_OWNER_TAG = "tag:ci"
TAG_OWNER_VALUE = ["autogroup:admin"]
# Extensible: append another (section, rule) here, e.g. a future client -> pc tcp:443 /otel path.
REQUIRED_RULES = (
    ("grants", REQUIRED_GRANT),
    ("grants", CI_APT_CACHE_GRANT),
    ("tests", REQUIRED_TEST),
    ("tests", CI_APT_CACHE_TEST),
)
EXIT_OK, EXIT_MISSING, EXIT_ERROR = 0, 1, 2


class PolicyError(RuntimeError):
    """A policy read, validation or write failed; the message is safe to print."""


def _scan(text: str):
    """Yield (index, char, in_string, depth) for structural chars outside strings and comments."""
    i, depth, n = 0, 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            yield i, c, True, depth
            i = j + 1
            continue
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                raise PolicyError("unterminated /* comment in policy")
            i = j + 2
            continue
        if c in "{[":
            depth += 1
            yield i, c, False, depth
        elif c in "}]":
            yield i, c, False, depth
            depth -= 1
        elif c in ",:":
            yield i, c, False, depth
        i += 1


def to_json(text: str) -> dict:
    """Parse HuJSON by dropping comments and trailing commas (string contents are kept)."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i : j + 1])
            i = j + 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                raise PolicyError("unterminated /* comment in policy")
            i = j + 2
        else:
            out.append(c)
            i += 1
    stripped = "".join(out)
    # Drop a comma whose next non-space char closes an object or array (outside strings).
    cleaned: list[str] = []
    k, m = 0, len(stripped)
    while k < m:
        c = stripped[k]
        if c == '"':
            j = k + 1
            while j < m and stripped[j] != '"':
                j += 2 if stripped[j] == "\\" else 1
            cleaned.append(stripped[k : j + 1])
            k = j + 1
            continue
        if c == ",":
            j = k + 1
            while j < m and stripped[j] in " \t\r\n":
                j += 1
            if j < m and stripped[j] in "}]":
                k += 1
                continue
        cleaned.append(c)
        k += 1
    try:
        data = json.loads("".join(cleaned))
    except json.JSONDecodeError as exc:
        raise PolicyError(
            f"policy is not valid HuJSON: {exc.msg} (line {exc.lineno})"
        ) from None
    if not isinstance(data, dict):
        raise PolicyError("policy top level is not an object")
    return data


def _norm(value):
    if isinstance(value, list):
        return sorted(_norm(v) for v in value)
    return value


def _same(entry, required: dict) -> bool:
    """True when entry has exactly the required keys and values (lists compared as sets)."""
    return (
        isinstance(entry, dict)
        and set(entry) == set(required)
        and all(_norm(entry[k]) == _norm(v) for k, v in required.items())
    )


def present(policy: dict, section: str, required: dict) -> bool:
    entries = policy.get(section)
    return isinstance(entries, list) and any(_same(e, required) for e in entries)


def _top_level_key(text: str, key: str, opener: str = "[") -> int | None:
    """Index just after the `opener` that opens top-level `key`'s value, or None if absent."""
    events = list(_scan(text))
    needle = json.dumps(key)
    for pos, (i, _c, is_str, depth) in enumerate(events):
        if not (is_str and depth == 1 and text.startswith(needle, i)):
            continue
        rest = events[pos + 1 : pos + 3]
        if not rest or rest[0][1] != ":":
            continue  # a string value that happens to equal the key name, not the key
        if len(rest) == 2 and rest[1][1] == opener:
            return rest[1][0] + 1
        kind = "an array" if opener == "[" else "an object"
        raise PolicyError(f"top-level {key!r} is not {kind}")
    return None


def _render(obj: dict, indent: str) -> str:
    body = ", ".join(f"{json.dumps(k)}: {json.dumps(v)}" for k, v in obj.items())
    return f"{indent}{{ {body} }},"


def insert(text: str, section: str, required: dict) -> str:
    """Return text with `required` added to top-level `section`, creating the section if needed."""
    at = _top_level_key(text, section)
    if at is not None:
        block = f"\n{_render(required, chr(9) * 2)}"
    else:
        opens = [i for i, c, s, d in _scan(text) if c == "{" and d == 1 and not s]
        if not opens:
            raise PolicyError("policy has no top-level object")
        at = opens[0] + 1
        block = f"\n\t{json.dumps(section)}: [\n{_render(required, chr(9) * 2)}\n\t],"
    # Keep the inserted lines on their own: if the bracket's line continues, break it after them.
    eol = text.find("\n", at)
    rest = text[at:] if eol < 0 else text[at:eol]
    if rest.strip():
        block += "\n"
    return f"{text[:at]}{block}{text[at:]}"


def has_tag_owner(policy: dict) -> bool:
    owners = policy.get("tagOwners")
    return isinstance(owners, dict) and TAG_OWNER_TAG in owners


def _tag_owner_line() -> str:
    return f"{json.dumps(TAG_OWNER_TAG)}: {json.dumps(TAG_OWNER_VALUE)},"


def insert_tag_owner(text: str) -> str:
    """Return text with the `tag:ci` owner added to top-level `tagOwners` (created if absent)."""
    at = _top_level_key(text, "tagOwners", "{")
    if at is not None:
        block = f"\n{chr(9) * 2}{_tag_owner_line()}"
    else:
        opens = [i for i, c, s, d in _scan(text) if c == "{" and d == 1 and not s]
        if not opens:
            raise PolicyError("policy has no top-level object")
        at = opens[0] + 1
        block = f'\n\t"tagOwners": {{\n{chr(9) * 2}{_tag_owner_line()}\n\t}},'
    eol = text.find("\n", at)
    rest = text[at:] if eol < 0 else text[at:eol]
    if rest.strip():
        block += "\n"
    return f"{text[:at]}{block}{text[at:]}"


def plan(text: str) -> tuple[str, list[str]]:
    """Return (new_text, missing_sections) after adding every missing required rule."""
    policy = to_json(text)
    new, missing = text, []
    if not has_tag_owner(policy):
        new = insert_tag_owner(new)
        missing.append("tagOwners")
    for section, required in REQUIRED_RULES:
        if not present(policy, section, required):
            new = insert(new, section, required)
            if section not in missing:
                missing.append(section)
    if missing:
        after = to_json(new)
        if not has_tag_owner(after):
            raise PolicyError("internal: tagOwners rule still absent after insert")
        for section, required in REQUIRED_RULES:
            if not present(after, section, required):
                raise PolicyError(f"internal: {section} rule still absent after insert")
    return new, missing


def added_lines(old: str, new: str) -> list[str]:
    """The inserted rule lines (zero-context diff); existing policy text is never shown.

    When an insertion splits an existing line (a compact one-line policy), the diff also carries
    that line; it is replaced by a count so emails, hosts and IPs never reach the terminal.
    """
    ours = (
        {_render(r, "").strip() for _s, r in REQUIRED_RULES}
        | {f"{json.dumps(s)}: [" for s in ("grants", "tests")}
        | {_tag_owner_line(), '"tagOwners": {', "},"}
        | {"],"}
    )
    shown: list[str] = []
    hidden = 0
    diff = difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0)
    for ln in diff:
        if ln.startswith(("+++", "---")):
            continue
        if ln.startswith("@@") or (ln.startswith("+") and ln[1:].strip() in ours):
            shown.append(ln)
        elif ln.startswith(("+", "-")):
            hidden += 1
    if hidden:
        shown.append(
            f"  ({hidden} existing line(s) re-wrapped around the insertion; not shown)"
        )
    return shown


def _request(
    method: str, path: str, *, body: bytes | None = None, headers: dict | None = None
):
    key = os.environ.get("TAILSCALE_API_KEY", "")
    if not key:
        raise PolicyError(
            "TAILSCALE_API_KEY is unset; run via `mise run tailnet:policy`"
        )
    req = urllib.request.Request(f"{API}{path}", data=body, method=method)
    req.add_header("Authorization", f"Bearer {key}")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()
    except urllib.error.URLError as exc:
        raise PolicyError(f"Tailscale API unreachable: {exc.reason}") from None


def _safe(text: str, limit: int = 400) -> str:
    """Printable, single-line, length-capped text (no terminal escapes from API bodies)."""
    clean = "".join(ch if ch.isprintable() else " " for ch in text)
    return clean if len(clean) <= limit else f"{clean[:limit]}…"


def _api_message(raw: bytes) -> str:
    try:
        data = json.loads(raw or b"{}")
    except json.JSONDecodeError, UnicodeDecodeError:
        return _safe(f"(non-JSON body, {len(raw)} bytes)")
    if not isinstance(data, dict):
        return _safe(f"(unexpected JSON {type(data).__name__} body)")
    msg = str(data.get("message") or "")
    extra = data.get("data")
    return _safe(f"{msg} {json.dumps(extra)}".strip() if extra else msg)


def fetch() -> tuple[str, str]:
    status, headers, raw = _request(
        "GET", "/acl", headers={"Accept": "application/hujson"}
    )
    if status != 200:
        raise PolicyError(f"GET policy failed: HTTP {status} {_api_message(raw)}")
    etag = next((v for k, v in headers.items() if k.lower() == "etag"), "")
    if not etag:
        raise PolicyError("GET policy returned no ETag; refusing to edit without one")
    try:
        return raw.decode("utf-8"), etag
    except UnicodeDecodeError:
        raise PolicyError("GET policy returned non-UTF-8 text") from None


def validate(text: str) -> None:
    status, _h, raw = _request(
        "POST",
        "/acl/validate",
        body=text.encode(),
        headers={"Content-Type": "application/hujson"},
    )
    msg = _api_message(raw)
    if status != 200 or msg:
        raise PolicyError(f"Tailscale rejected the new policy: HTTP {status} {msg}")


def save(text: str, etag: str) -> None:
    quoted = etag if etag.startswith(('"', 'W/"')) else f'"{etag}"'
    status, _h, raw = _request(
        "POST",
        "/acl",
        body=text.encode(),
        headers={"Content-Type": "application/hujson", "If-Match": quoted},
    )
    if status == 412:
        raise PolicyError("policy changed since it was read (HTTP 412); re-run --check")
    if status != 200:
        raise PolicyError(f"POST policy failed: HTTP {status} {_api_message(raw)}")


def _stamp() -> str:
    now = datetime.now().astimezone()
    return f"{now:%Y%m%dT%H%M%S}.{now.microsecond * 1000:09d}{now:%z}"


def backup(text: str) -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    d = base / "dotfiles-v2" / "tailnet-policy"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = d / f"policy-{_stamp()}.hujson"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def _out(line: str) -> None:
    sys.stdout.write(f"{line}\n")


def run(apply: bool) -> int:
    text, etag = fetch()
    new, missing = plan(text)
    for section in ("tagOwners", "grants", "tests"):
        _out(
            f"tailnet-policy: {section} rule {'missing' if section in missing else 'present'}"
        )
    if not missing:
        _out("tailnet-policy: OK, nothing to change")
        return EXIT_OK
    _out("tailnet-policy: planned change (added lines only):")
    for line in added_lines(text, new):
        _out(f"  {line}")
    validate(new)
    _out("tailnet-policy: Tailscale /acl/validate accepted the planned policy")
    if not apply:
        _out(
            "tailnet-policy: not applied (read-only --check); run with --apply to save"
        )
        return EXIT_MISSING
    path = backup(text)
    _out(
        f"tailnet-policy: backed up current policy to {path.name} (0600, XDG state dir)"
    )
    save(new, etag)
    after, _etag = fetch()
    if plan(after)[1]:
        raise PolicyError("saved, but a re-read does not show the rules")
    _out("tailnet-policy: applied and re-read OK")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="tailnet:policy", description=__doc__.splitlines()[0]
    )
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--check",
        action="store_true",
        help="read-only: report and show the planned diff",
    )
    mode.add_argument(
        "--apply", action="store_true", help="validate, back up, and save the change"
    )
    args = ap.parse_args(argv)
    try:
        return run(apply=args.apply)
    except PolicyError as exc:
        sys.stderr.write(f"tailnet-policy: ERROR {exc}\n")
        return EXIT_ERROR
    except Exception as exc:  # map every crash to EXIT_ERROR, never EXIT_MISSING
        sys.stderr.write(
            f"tailnet-policy: ERROR unexpected {type(exc).__name__}: {_safe(str(exc), 200)}\n"
        )
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
