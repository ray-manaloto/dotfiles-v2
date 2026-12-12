#!/usr/bin/env python3
"""Validate an OpenCode config file against the published V2 schema and optionally
check that a given provider/model entry exists.

Usage:
    validate_config.py [CONFIG_PATH] [--expect provider/model] [--refresh-schema]

CONFIG_PATH defaults to ~/.config/opencode/opencode.json, falling back to
~/.config/opencode/opencode.jsonc when only that file exists.
The OpenCode and models.dev schemas are vendored under references/schemas/ so a
run never touches the network; --refresh-schema is the explicit opt-in that
re-fetches them.
Exits 0 when the file is schema-valid (and the --expect entry exists), 1 when
it is invalid or the entry is missing, and 2 for a usage error, a missing
dependency, an unreadable or malformed config, or a missing/unfetchable schema.
Requires the jsonschema package in the running interpreter (e.g. a project venv,
`uv add --dev jsonschema`, or `pipx`).
"""

# ruff: noqa: T201 -- this standalone validator prints its verdict and schema errors.
import hashlib
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

SCHEMA_URL = "https://opencode.ai/config.json"
MODELS_DEV_SCHEMA_URL = "https://models.dev/model-schema.json"
SCHEMA_DIR = Path(__file__).resolve().parent.parent / "references" / "schemas"
SCHEMA_SOURCES = {
    SCHEMA_URL: SCHEMA_DIR / "opencode-config.schema.json",
    MODELS_DEV_SCHEMA_URL: SCHEMA_DIR / "models-dev-model-schema.json",
}
UA = {"User-Agent": "Mozilla/5.0"}


def fetch_json(url):
    req = urllib.request.Request(url, headers=UA)
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def _refs(value):
    """Every `$ref` string in a JSON document."""
    if isinstance(value, dict):
        for k, v in value.items():
            if k == "$ref" and isinstance(v, str):
                yield v
            else:
                yield from _refs(v)
    elif isinstance(value, list):
        for v in value:
            yield from _refs(v)


def _schema_identity_ok(url, doc):
    """A fetched document must be the schema asked for, not an empty or error JSON."""
    if not isinstance(doc, dict):
        return False
    if url == SCHEMA_URL:
        return doc.get("type") == "object" and {"properties", "$defs"} <= set(doc)
    if url == MODELS_DEV_SCHEMA_URL:
        return isinstance(doc.get("$defs"), dict) and "Model" in doc["$defs"]
    return False


def _reject_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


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
                # Keep a space so `[1/* c */2]` stays `[1 2]`, never `[12]`.
                out.append(" ")
                i = j + 2
                continue
        if c in "}]":
            # Drop a trailing comma only after a member or element (never inside strings).
            k = len(out) - 1
            while k >= 0 and out[k] in " \t\r\n":
                k -= 1
            if k >= 0 and out[k] == ",":
                j = k - 1
                while j >= 0 and out[j] in " \t\r\n":
                    j -= 1
                if j >= 0 and out[j] not in "{[,:":
                    del out[k]
        out.append(c)
        i += 1
    return json.loads("".join(out), parse_constant=_reject_constant)


def main():
    argv = sys.argv[1:]
    expect = None
    refresh = False
    positional = []
    i = 0
    while i < len(argv):
        if argv[i] == "--expect":
            if i + 1 >= len(argv):
                print("error: --expect requires a provider/model value")
                sys.exit(2)
            expect = argv[i + 1]
            provider_part, sep, model_part = expect.partition("/")
            if not (provider_part and sep and model_part.split("#")[0]):
                print("error: --expect requires a provider/model value")
                sys.exit(2)
            i += 2
            continue
        if argv[i] == "--refresh-schema":
            refresh = True
            i += 1
            continue
        if argv[i].startswith("-"):
            print(f"error: unknown option {argv[i]}")
            sys.exit(2)
        positional.append(argv[i])
        i += 1
    if len(positional) > 1:
        print("error: at most one CONFIG_PATH argument is accepted")
        sys.exit(2)

    if refresh:
        script = Path(__file__)
        if script.resolve() != script.absolute():
            print(
                "error: --refresh-schema through a deployed symlink would write the main "
                "checkout; run it from the worktree copy instead"
            )
            sys.exit(2)
        fetched = {}
        for url in SCHEMA_SOURCES:
            try:
                fetched[url] = fetch_json(url)
            except (urllib.error.URLError, OSError, ValueError) as exc:
                print(f"error: could not fetch {url}: {exc}")
                sys.exit(2)
            if not _schema_identity_ok(url, fetched[url]):
                print(
                    f"error: {url} did not return its expected schema; nothing written"
                )
                sys.exit(2)
        unknown = set()
        for document in fetched.values():
            unknown |= {
                ref.split("#")[0] for ref in _refs(document) if not ref.startswith("#")
            }
        unknown -= set(SCHEMA_SOURCES)
        if unknown:
            print(
                f"error: schema references unvendored {sorted(unknown)}; nothing written"
            )
            sys.exit(2)
        lock_name = (
            "opencode-add-model-refresh-"
            + hashlib.sha256(str(SCHEMA_DIR).encode()).hexdigest()[:12]
            + ".lock"
        )
        state_dir = (
            Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
            / "opencode-add-model"
        )
        state_dir.mkdir(parents=True, exist_ok=True)
        lock_path = state_dir / lock_name
        try:
            import fcntl
        except ImportError:  # Windows: refresh proceeds unlocked
            fcntl = None
        try:
            lock_fd = os.open(
                lock_path,
                os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
        except OSError as exc:
            print(f"error: cannot open refresh lock {lock_path}: {exc}")
            sys.exit(2)
        with os.fdopen(lock_fd, "w") as lock_file:
            # Serialize publication across concurrent refreshes of this checkout.
            if fcntl is not None:
                fcntl.flock(lock_file, fcntl.LOCK_EX)
            staged = {}
            for url, path in SCHEMA_SOURCES.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = None
                try:
                    fd, tmp_name = tempfile.mkstemp(
                        dir=path.parent, prefix=path.name + ".", suffix=".tmp"
                    )
                    tmp = Path(tmp_name)
                    with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                        tmp_file.write(json.dumps(fetched[url], indent=2) + "\n")
                except OSError as exc:
                    if tmp is not None:
                        tmp.unlink(missing_ok=True)
                    for leftover in staged.values():
                        leftover.unlink(missing_ok=True)
                    print(f"error: could not stage {path}: {exc}")
                    sys.exit(2)
                staged[path] = tmp
            try:
                backups = {p: (p.read_bytes() if p.exists() else None) for p in staged}
            except OSError as exc:
                for leftover in staged.values():
                    leftover.unlink(missing_ok=True)
                print(f"error: could not back up schemas: {exc}")
                sys.exit(2)
            published = []
            try:
                for path, tmp in staged.items():
                    os.replace(tmp, path)
                    published.append(path)
            except OSError as exc:
                # Publish as a pair: restore the previous set if the second write fails.
                for path in published:
                    before = backups[path]
                    if before is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.write_bytes(before)
                for tmp in staged.values():
                    tmp.unlink(missing_ok=True)
                print(f"error: could not publish schemas: {exc}")
                sys.exit(2)
        for path in staged:
            print(f"refreshed {path}")
        sys.exit(0)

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
            "missing dependency — install jsonschema into this interpreter "
            "(e.g. a project venv, `uv add --dev jsonschema`, or `pipx`)"
        )
        sys.exit(2)

    schema_path = SCHEMA_SOURCES[SCHEMA_URL]
    if not schema_path.exists():
        print(f"error: vendored schema missing at {schema_path}; run --refresh-schema")
        sys.exit(2)
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    def retrieve(uri):
        vendored = SCHEMA_SOURCES.get(uri)
        if vendored is None or not vendored.exists():
            print(
                f"error: no vendored schema for {uri}; add it and run --refresh-schema"
            )
            sys.exit(2)
        return Resource.from_contents(
            json.loads(vendored.read_text(encoding="utf-8")),
            default_specification=referencing.jsonschema.DRAFT202012,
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
        print(f"FOUND: {expect}")
    sys.exit(0)


if __name__ == "__main__":
    main()
