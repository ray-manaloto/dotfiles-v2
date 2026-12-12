#!/usr/bin/env python3
"""Validate an OpenCode config file against the published V2 schema and optionally
check that a given provider/model entry exists.

Usage:
    validate_config.py [CONFIG_PATH] [--expect provider/model]

CONFIG_PATH defaults to ~/.config/opencode/opencode.json, falling back to
~/.config/opencode/opencode.jsonc when only that file exists.
Exits 0 when the file is schema-valid (and the --expect entry exists), 1 when
it is invalid or the entry is missing, and 2 for a usage error, a missing
dependency, an unreadable or malformed config, or a schema that cannot be
fetched.
Requires the jsonschema and referencing packages in the running interpreter
(e.g. a project venv, `uv add --dev jsonschema referencing`, or `pipx`).
"""

# ruff: noqa: T201 -- this standalone validator prints its verdict and schema errors.
import json
import os
import sys
import urllib.error
import urllib.request

SCHEMA_URL = "https://opencode.ai/config.json"
UA = {"User-Agent": "Mozilla/5.0"}
CREDENTIAL_WORDS = ("key", "token", "secret", "auth", "password", "credential")


def redact(value):
    """Replace credential-bearing values at every nesting level."""
    if isinstance(value, dict):
        redacted = {}
        for k, v in value.items():
            if k.lower() == "headers" or any(w in k.lower() for w in CREDENTIAL_WORDS):
                redacted[k] = "<redacted>"
            else:
                redacted[k] = redact(v)
        return redacted
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def fetch_json(url):
    req = urllib.request.Request(url, headers=UA)
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def parse_jsonc(text):
    """Parse JSONC: strip // and /* */ comments and trailing commas, outside strings only."""
    out = []
    i, n = 0, len(text)
    in_str = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                ends = [p for p in (text.find("\n", i), text.find("\r", i)) if p != -1]
                i = min(ends) if ends else n
                continue
            if nxt == "*":
                j = text.find("*/", i + 2)
                if j == -1:
                    raise ValueError("unterminated block comment")
                i = j + 2
                continue
        if c in "}]":
            # Drop a trailing comma before the closer (never inside strings).
            k = len(out) - 1
            while k >= 0 and out[k] in " \t\r\n":
                k -= 1
            if k >= 0 and out[k] == ",":
                del out[k]
        out.append(c)
        i += 1
    return json.loads("".join(out))


def main():
    argv = sys.argv[1:]
    expect = None
    positional = []
    i = 0
    while i < len(argv):
        if argv[i] == "--expect":
            if i + 1 >= len(argv):
                print("error: --expect requires a provider/model value")
                sys.exit(2)
            expect = argv[i + 1]
            i += 2
            continue
        positional.append(argv[i])
        i += 1
    config_path = (
        positional[0]
        if positional
        else os.path.expanduser("~/.config/opencode/opencode.json")
    )
    if not positional and not os.path.exists(config_path):
        config_path = os.path.expanduser("~/.config/opencode/opencode.jsonc")

    try:
        import referencing.jsonschema
        from jsonschema import Draft202012Validator
        from referencing import Registry, Resource
    except ImportError:
        print(
            "missing dependency — install jsonschema and referencing into this interpreter "
            "(e.g. a project venv, `uv add --dev jsonschema referencing`, or `pipx`)"
        )
        sys.exit(2)

    try:
        schema = fetch_json(SCHEMA_URL)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"error: could not fetch {SCHEMA_URL}: {exc}")
        sys.exit(2)

    def retrieve(uri):
        try:
            contents = fetch_json(uri)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"error: could not fetch {uri}: {exc}")
            sys.exit(2)
        return Resource.from_contents(
            contents, default_specification=referencing.jsonschema.DRAFT202012
        )

    validator = Draft202012Validator(schema, registry=Registry(retrieve=retrieve))
    try:
        with open(config_path, encoding="utf-8") as f:
            cfg = parse_jsonc(f.read())
    except OSError as exc:
        print(f"error: cannot read {config_path}: {exc}")
        sys.exit(2)
    except ValueError as exc:
        print(f"error: {config_path} is not valid JSON/JSONC: {exc}")
        sys.exit(2)

    errors = sorted(validator.iter_errors(cfg), key=lambda e: list(e.absolute_path))
    if errors:
        print(f"INVALID: {len(errors)} schema error(s) in {config_path}")
        for e in errors[:20]:
            msg = "/".join(map(str, e.absolute_path))
            # Never echo the instance: error messages can embed a literal secret.
            try:
                expected = json.dumps(e.validator_value)[:80]
            except TypeError:
                expected = str(e.validator_value)[:80]
            print(f" - /{msg} -> {e.validator} failed (expected {expected})")
        sys.exit(1)
    print(f"VALID: {config_path} conforms to {SCHEMA_URL}")

    if expect:
        provider, _, model = expect.partition("/")
        model = model.split("#")[0]  # a selector variant is not part of the model ID
        entry = cfg.get("providers", {}).get(provider, {}).get("models", {}).get(model)
        if entry is None:
            entry = (
                cfg.get("provider", {}).get(provider, {}).get("models", {}).get(model)
            )
        if entry is None:
            print(
                f"MISSING: no model entry for '{expect}' under providers (or deprecated provider)"
            )
            sys.exit(1)
        # Never echo credential-bearing values (apiKey, headers, tokens).
        print(f"FOUND: {expect} -> {json.dumps(redact(entry))[:400]}")
    sys.exit(0)


if __name__ == "__main__":
    main()
