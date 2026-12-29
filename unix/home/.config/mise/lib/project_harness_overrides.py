"""Fail when a project's harness config contradicts the dotfiles-v2 global baseline.

Owner ruling (2026-12-02): project-level harness overrides "must fail if the configuration is
not correct". Run from any project root (the global `[doctor.checks.project-harness-overrides]`
check does) or point `--root` at one. Stdlib only; every finding is one line that names the file
and the rule, never a secret value.

Scanned (fixed root-level paths, never a recursive walk):
  Claude    .claude/settings.json, .claude/settings.local.json, .mcp.json
  Codex     .codex/config.toml (checked whether or not Codex trusts the project)
  agy       .gemini/config/mcp_config.json, .agents/{plugins,skills,rules,agents}.json
  OpenCode  opencode.json, opencode.jsonc, .opencode/opencode.json{,c}

"Incorrect" means one of:
  parse     invalid JSON/TOML, or a key this check reads has the wrong type
  mcp       an enabled MCP server whose decision in assets/mcp-policy.json is not `keep`
            (deny/cli/skill, or unlisted: the policy asks every server to be recorded).
            Owner scope ("warn in clones, fail in yours"): when every git remote (fetch and
            push, stored and effective) is a github.com URL of an owner outside
            PROJECT_HARNESS_OWNED_OWNERS (comma list, default ray-manaloto), unlisted and deny
            decisions only WARN (printed as `WARN ...`, exit 0). No remote, any owned or
            unclassifiable remote, a non-root directory, or a failed git lookup stays strict.
            cli/skill decisions and every other rule fail in all checkouts.
  plugin    an enabled plugin with a deny, cli or skill policy decision, or a disabled plugin
            required by the global manifest (assets/reviewer-plugins.json). Unlisted plugins pass.
  pin       a version/commit pin on a plugin, marketplace or the harness update channel
            (harnesses and plugins stay always-latest)
  safety    a project value that wins over the global and weakens it: disableAllHooks,
            disableClaudeAiConnectors=false, an `allow` rule the global lists under `ask`/`deny`,
            Codex desktop import sync switched on
  secret    a literal credential in the file (token shapes, or a secret-named key holding a
            literal instead of an env reference)

Keys Claude ignores in project files (`permissions.defaultMode` auto/bypassPermissions) are not
flagged: they have no effect. Project `.claude/settings.local.json` is checked like the shared
file except for the secret rule, which applies to it only when git tracks the file.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

try:  # Python >= 3.11; older interpreters fail closed only when a TOML file is present.
    import tomllib
except ImportError:  # pragma: no cover - exercised only on old interpreters
    tomllib = None  # type: ignore[assignment]

PREFIX = "project-harness"
# In another owner's checkout only these policy decisions warn; cli/skill still fail.
WARN_DECISIONS = frozenset({"unlisted", "deny"})
LIB_DIR = Path(__file__).resolve().parent
ASSETS = LIB_DIR.parent / "assets"
POLICY_PATH = ASSETS / "mcp-policy.json"
SETTINGS_COMMON = ASSETS / "claude/settings-common.json"
MANIFEST_PATH = ASSETS / "reviewer-plugins.json"

POLICY_HARNESSES = {"agy", "claude", "codex", "hermes", "opencode", "zcode"}

_TOKEN_SHAPES = (
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{24,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\btskey-[A-Za-z0-9-]{16,}"),
    re.compile(r"\bdp\.(?:st|sa|pt|ct|scim|audit)\.[A-Za-z0-9_.-]{16,}"),
    re.compile(r"\bBearer\s+(?!\$|\{|<)[A-Za-z0-9._~+/=-]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"://[^/\s:@$]+:(?!\$|\{)[^/\s@$]{3,}@"),
    re.compile(
        r"[?&](api[_-]?key|access[_-]?token|token|secret|passw(or)?d|key)=(?!\$|\{|<)[^&\s]{8,}",
        re.I,
    ),
)
_SECRET_KEY = re.compile(
    r"(token|secret([_-]?(access[_-]?)?key)?|passw(or)?d|(^|[_-])pass|(api|access)[_-]?key"
    r"|authorization|credentials?|private[_-]?key)s?([_-]?(value|\d+))?$",
    re.I,
)
# Keys that name an env var or a helper command rather than hold the credential.
_SECRET_KEY_SAFE = re.compile(
    r"(env|env_var|var|helper|file|path|budget|url|cmd|command|(max|num)_?tokens)s?$",
    re.I,
)
_ENV_REF = re.compile(
    r"\$\{?[A-Za-z_]|\$\(|\{(env|file):|^env:|^fnox-placeholder|^<.*>$|^\*+$"
)


class ToolingError(Exception):
    """The interpreter cannot read a file the project is entitled to have."""


class Findings:
    def __init__(self, owned: bool = True) -> None:
        self.lines: list[str] = []
        self.warnings: list[str] = []
        self.owned = (
            owned  # False: another owner's checkout, so MCP policy findings warn
        )

    def add(self, rel: str, rule: str, detail: str, warn: bool = False) -> None:
        detail = redact(detail)  # last line of defence for every diagnostic
        text = f"{PREFIX}: {rel}: {rule}: {detail}; fix with `${{EDITOR:-vi}} {rel}`"
        (self.warnings if warn else self.lines).append(text)


# --------------------------------------------------------------------------- baseline


def load_baseline() -> tuple[
    dict[tuple[str, str, str], str], dict[str, Any], dict[str, Any]
]:
    """Return (policy rules, settings-common, reviewer manifest). Raise OSError/ValueError."""
    rules: dict[tuple[str, str, str], str] = {}
    for entry in json.loads(POLICY_PATH.read_text(encoding="utf-8"))["entries"]:
        for harness in entry["harnesses"]:
            if harness not in POLICY_HARNESSES or entry["kind"] not in {
                "server",
                "plugin",
            }:
                raise ValueError("invalid mcp-policy entry")
            rules[(harness, entry["kind"], entry["name"])] = entry["decision"]
    common = json.loads(SETTINGS_COMMON.read_text(encoding="utf-8"))
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    if not isinstance(common, dict) or not isinstance(manifest, dict) or not rules:
        raise ValueError("invalid baseline")
    return rules, common, manifest


# --------------------------------------------------------------------------- parsing


def _scan_outside_strings(text: str, keep) -> str:
    """Copy text, letting `keep(text, i)` return how many chars to skip (0 = copy one char)."""
    out: list[str] = []
    i, n, in_str = 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
            continue
        skip = keep(text, i)
        if skip:
            out.append(re.sub(r"[^\r\n]", " ", text[i : i + skip]))
            i += skip
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _comment_len(text: str, i: int) -> int:
    if text.startswith("//", i):
        end = text.find("\n", i)
        return (len(text) if end < 0 else end) - i
    if text.startswith("/*", i):
        end = text.find("*/", i + 2)
        if end < 0:
            raise ValueError("unterminated block comment")
        return end + 2 - i
    return 0


def _trailing_comma_len(text: str, i: int) -> int:
    if text[i] != ",":
        return 0
    j = i + 1
    while j < len(text) and text[j].isspace():
        j += 1
    return 1 if j < len(text) and text[j] in "}]" else 0


def strip_jsonc(text: str) -> str:
    """Drop // and /* */ comments and trailing commas outside strings (OpenCode accepts JSONC)."""
    return _scan_outside_strings(
        _scan_outside_strings(text, _comment_len), _trailing_comma_len
    )


def load_file(path: Path, kind: str) -> Any:
    raw = path.read_text(encoding="utf-8")
    if kind == "toml":
        if tomllib is None:
            raise ToolingError("TOML needs Python >= 3.11; run via mise")
        return tomllib.loads(raw)
    if kind == "jsonc":
        raw = strip_jsonc(raw)
    return json.loads(raw)


def redact(text: str) -> str:
    """Replace credential-shaped substrings so a pasted secret never reaches output."""
    for pat in _TOKEN_SHAPES:
        text = pat.sub("<redacted>", text)
    return re.sub(r"//[^/\s]*@", "//<redacted>@", text)


def _credential_shaped(text: str) -> bool:
    return (
        any(pat.search(text) for pat in _TOKEN_SHAPES)
        or bool(re.search(r"//[^/\s]*@", text))
        or bool(re.search(r"[\w-]+:[^\s@/]+@", text))
    )


def _safe_name(name: Any) -> str:
    """Withhold anything credential-shaped so a pasted secret never reaches a diagnostic."""
    text = str(name)
    return "<redacted>" if _credential_shaped(text) else text


def _opt(data: dict, key: str, default: Any) -> Any:
    """Default only an absent or null key; keep wrong-typed values for validation."""
    value = data.get(key)
    return default if value is None else value


def tracked_by_git(root: Path, rel: str) -> bool:
    """True when git tracks `rel`, or when that cannot be decided (scan, never skip)."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--error-unmatch", "--", rel],
            capture_output=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as _exc:
        return True
    if proc.returncode == 0:
        return True
    # rc 1 is "not in the index"; "not a git repository" also cannot be tracked.
    return not (proc.returncode == 1 or b"not a git repository" in proc.stderr)


# --------------------------------------------------------------------------- shared rules


def walk_strings(node: Any, path: str = "", key: str = ""):
    """Yield (path, nearest-dict-key, value) for every string leaf."""
    if isinstance(node, dict):
        for name, value in node.items():
            segment = (
                name
                if name
                in {"mcpServers", "mcp_servers", "env", "headers", "args", "url"}
                else "<key>"
            )
            yield from walk_strings(
                value, f"{path}.{segment}" if path else segment, str(name)
            )
    elif isinstance(node, list):
        flag = ""
        for index, value in enumerate(node):
            if isinstance(value, str) and value.startswith("-") and "=" not in value:
                flag = value
                yield from walk_strings(value, f"{path}[{index}]", key)
                continue
            yield from walk_strings(value, f"{path}[{index}]", flag or key)
            flag = ""
    elif isinstance(node, str):
        inline = re.match(r"^--?([A-Za-z][\w-]*)=(.+)$", node, re.S)
        if inline:
            key, node = inline.group(1), inline.group(2)
        header = re.match(r"^([A-Za-z][\w-]*):\s+(\S.*)$", node, re.S)
        if header and not inline:
            key, node = header.group(1), header.group(2)
        assign = re.match(r"^([A-Za-z_]\w*)=(.+)$", node, re.S)
        if assign:
            key, node = assign.group(1), assign.group(2)
        yield path, key, node


def scan_secrets(data: Any, rel: str, out: Findings) -> None:
    for path, leaf, value in walk_strings(data):
        leaf = leaf.lstrip("-")
        min_len = 4 if re.search(r"passw(or)?d", leaf, re.I) else 8
        key_hit = bool(
            _SECRET_KEY.search(leaf)
            and not _SECRET_KEY_SAFE.search(leaf)
            and len(value) >= min_len
            and not _ENV_REF.search(value)
            and not value.startswith(("/", "~", "./", "-"))
            and (" " not in value or re.search(r"authorization", leaf, re.I))
        )
        shape_hit = any(
            p.search(value) for p in _TOKEN_SHAPES
        ) and not value.startswith("fnox-placeholder")
        if key_hit or shape_hit:
            # Name the location only; the value stays out of the report.
            out.add(
                rel,
                "secret",
                f"literal credential at `{path}`; reference an env var instead",
            )


def expect(out: Findings, rel: str, value: Any, kind: type, where: str) -> bool:
    if value is None or isinstance(value, kind):
        return True
    out.add(rel, "parse", f"`{where}` must be {kind.__name__}")
    return False


def tables_only(out: Findings, rel: str, servers: dict, where: str) -> None:
    """A server definition that is not a table is a parse failure in every checkout."""
    for spec in servers.values():
        if not isinstance(spec, dict):
            out.add(rel, "parse", f"`{where}.<key>` must be a table or object")
            continue
        for flag in ("enabled", "disabled"):
            if flag in spec and not isinstance(spec[flag], bool):
                out.add(rel, "parse", f"`{where}.<key>.{flag}` must be a boolean")


def decision(
    rules: dict[tuple[str, str, str], str], harness: str, kind: str, name: str
) -> str:
    return rules.get((harness, kind, name), "unlisted")


def check_servers(
    out: Findings,
    rel: str,
    rules: dict[tuple[str, str, str], str],
    harness: str,
    names: list[str],
) -> None:
    for index, name in enumerate(sorted(set(names)), 1):
        verdict = decision(rules, harness, "server", name)
        if verdict != "keep":
            warn = not out.owned and verdict in WARN_DECISIONS
            note = ""
            shown = repr(_safe_name(name))
            if verdict == "unlisted":
                shown = f"#{index} (name withheld; see the file)"
            if warn:
                note = "; warning only because this checkout belongs to another owner"
                if verdict == "deny":
                    note += " (the dotfiles-v2 policy denies this server)"
            out.add(
                rel,
                "mcp",
                f"{harness} server {shown} has decision {verdict} in mcp-policy.json; "
                f"remove it or record an approved decision there{note}",
                warn=warn,
            )


def check_plugins(
    out: Findings,
    rel: str,
    rules: dict[tuple[str, str, str], str],
    manifest: dict[str, Any],
    harness: str,
    states: dict[str, bool],
) -> None:
    required = set(manifest.get(harness, {}).get("plugins", []) or [])
    for name, enabled in sorted(states.items()):
        if enabled:
            verdict = decision(rules, harness, "plugin", name)
            if verdict in {"deny", "cli", "skill"}:
                out.add(
                    rel,
                    "plugin",
                    f"{harness} plugin {_safe_name(name)!r} has decision {verdict} in mcp-policy.json",
                )
        elif name in required:
            out.add(
                rel,
                "plugin",
                f"{harness} plugin {_safe_name(name)!r} is required by the global manifest "
                "(reviewer-plugins.json) but disabled here",
            )


# --------------------------------------------------------------------------- Claude


def _norm_rule(rule: str) -> str:
    """Collapse whitespace and treat the legacy `:*` prefix form as ` *`."""
    return " ".join(rule.replace(":*", " *").split())


def _bash_patterns(rule: str) -> tuple[str, ...]:
    if rule == "Bash":
        return ("*",)
    if not (rule.startswith("Bash(") and rule.endswith(")")):
        return ()
    body = " ".join(rule[5:-1].split())
    if body.endswith(":*"):
        # Claude's legacy prefix form takes the prefix literally.
        prefix = body[:-2]
        if "*" not in prefix:
            return prefix, prefix + " *"
    if body.endswith(" *") and "*" not in body[:-2]:
        return body[:-2], body
    return (body,)


def _star_patterns_overlap(left: str, right: str) -> bool:
    """Walk both patterns together. A star can end or consume the other's next literal."""
    pending = [(0, 0)]
    seen = set()
    while pending:
        i, j = pending.pop()
        if (i, j) in seen:
            continue
        seen.add((i, j))
        a, b = left[i : i + 1], right[j : j + 1]
        if not a and not b:
            return True
        if a == "*":
            pending.append((i + 1, j))
        if b == "*":
            pending.append((i, j + 1))
        if a and b and (a == b or "*" in (a, b)) and (a, b) != ("*", "*"):
            pending.append((i + int(a != "*"), j + int(b != "*")))
    return False


def _rules_overlap(allow: str, gated: str) -> bool:
    left, right = _bash_patterns(allow), _bash_patterns(gated)
    if left or right:
        return any(_star_patterns_overlap(a, b) for a in left for b in right)
    return fnmatch.fnmatchcase(gated, _norm_rule(allow)) or fnmatch.fnmatchcase(
        _norm_rule(allow), gated
    )


def check_claude_settings(
    out: Findings,
    rel: str,
    data: Any,
    common: dict[str, Any],
    rules: dict[tuple[str, str, str], str],
    manifest: dict[str, Any],
) -> None:
    if not isinstance(data, dict):
        out.add(rel, "parse", "top level must be a JSON object")
        return
    plugins = data.get("enabledPlugins")
    if expect(out, rel, plugins, dict, "enabledPlugins") and plugins:
        states = {k: v for k, v in plugins.items() if isinstance(v, bool)}
        if len(states) != len(plugins):
            out.add(rel, "parse", "`enabledPlugins` values must be booleans")
        check_plugins(out, rel, rules, manifest, "claude", states)
    names = data.get("enabledMcpjsonServers")
    if expect(out, rel, names, list, "enabledMcpjsonServers") and names:
        if all(isinstance(n, str) for n in names):
            check_servers(out, rel, rules, "claude", names)
        else:
            out.add(rel, "parse", "`enabledMcpjsonServers` must list strings")
    shared = not rel.endswith("settings.local.json")  # local files are per-user consent
    if shared and data.get("enableAllProjectMcpServers") is True:
        out.add(
            rel,
            "mcp",
            "`enableAllProjectMcpServers` auto-approves every server in .mcp.json",
        )
    if data.get("disableAllHooks") is True:
        out.add(rel, "safety", "`disableAllHooks` turns off the global safety hooks")
    if data.get("disableClaudeAiConnectors") is False and common.get(
        "disableClaudeAiConnectors"
    ):
        out.add(
            rel,
            "safety",
            "`disableClaudeAiConnectors` must stay true (owner ruling D4)",
        )
    channel = data.get("autoUpdatesChannel")
    if channel is not None and channel != common.get("autoUpdatesChannel", "latest"):
        out.add(rel, "pin", "`autoUpdatesChannel` must be 'latest'")
    env = data.get("env")
    if expect(out, rel, env, dict, "env") and env:
        for var in ("DISABLE_AUTOUPDATER", "DISABLE_UPDATES", "DISABLE_AUTO_UPDATE"):
            if str(env.get(var, "")).lower() in {"1", "true", "yes"}:
                out.add(rel, "pin", f"`env.{var}` freezes the harness version")
    markets = data.get("extraKnownMarketplaces")
    if expect(out, rel, markets, dict, "extraKnownMarketplaces") and markets:
        for spec in markets.values():
            if not isinstance(spec, dict):
                out.add(
                    rel, "parse", "`extraKnownMarketplaces.<key>` must be an object"
                )
                continue
            source = spec.get("source")
            pinned = isinstance(source, dict) and any(
                source.get(k) for k in ("ref", "sha")
            )
            if pinned or spec.get("autoUpdate") is False:
                out.add(
                    rel,
                    "pin",
                    "marketplace <key> is pinned or has autoUpdate off",
                )
    perms = data.get("permissions")
    if (
        shared
        and expect(out, rel, perms, dict, "permissions")
        and isinstance(perms, dict)
    ):
        allow = perms.get("allow")
        if expect(out, rel, allow, list, "permissions.allow") and allow:
            baseline = common.get("permissions", {})
            gated = set(baseline.get("ask", [])) | set(baseline.get("deny", []))
            gated_raw = {g for g in gated if isinstance(g, str)}
            for rule in allow:
                if isinstance(rule, str) and (
                    rule in {"*", "Bash", "Bash(*)", "Bash(**)"}
                    or any(_rules_overlap(rule, g) for g in gated_raw)
                ):
                    out.add(
                        rel,
                        "safety",
                        f"`permissions.allow` loosens a rule the global gates: {_safe_name(rule)!r}",
                    )


def check_mcp_json(
    out: Findings, rel: str, data: Any, rules: dict[tuple[str, str, str], str]
) -> None:
    if not isinstance(data, dict):
        out.add(rel, "parse", "top level must be a JSON object")
        return
    servers = _opt(data, "mcpServers", {})
    if not expect(out, rel, servers, dict, "mcpServers"):
        return
    active = []
    tables_only(out, rel, servers, "mcpServers")
    for name, spec in servers.items():
        if isinstance(spec, dict) and spec.get("disabled") is not True:
            active.append(name)
    check_servers(out, rel, rules, "claude", active)


# --------------------------------------------------------------------------- Codex


_COMMIT_PIN = re.compile(r"@[0-9a-fA-F]{7,40}$|@v?\d+\.\d+(\.\d+)?")


def check_codex(
    out: Findings,
    rel: str,
    data: Any,
    rules: dict[tuple[str, str, str], str],
    manifest: dict[str, Any],
) -> None:
    if not isinstance(data, dict):
        out.add(rel, "parse", "top level must be a TOML table")
        return
    servers = _opt(data, "mcp_servers", {})
    if expect(out, rel, servers, dict, "mcp_servers"):
        tables_only(out, rel, servers, "mcp_servers")
        active = [
            n
            for n, s in servers.items()
            if isinstance(s, dict) and s.get("enabled") is not False
        ]
        check_servers(out, rel, rules, "codex", active)
    plugins = _opt(data, "plugins", {})
    if expect(out, rel, plugins, dict, "plugins"):
        states = {
            n: not (isinstance(s, dict) and s.get("enabled") is False)
            for n, s in plugins.items()
            if isinstance(s, dict)
        }
        check_plugins(out, rel, rules, manifest, "codex", states)
    markets = _opt(data, "marketplaces", {})
    if expect(out, rel, markets, dict, "marketplaces"):
        for spec in markets.values():
            if not isinstance(spec, dict):
                continue
            source = str(spec.get("source", ""))
            if spec.get("ref") or _COMMIT_PIN.search(source):
                out.add(
                    rel,
                    "pin",
                    "marketplace <key> is pinned (ref or @version in source)",
                )
    desktop = data.get("desktop", {})
    if isinstance(desktop, dict):
        types = desktop.get("external-agent-import-sync-item-types", {})
        on = desktop.get("external-agent-import-sync-enabled") is True or (
            isinstance(types, dict) and any(v is True for v in types.values())
        )
        if on:
            out.add(
                rel,
                "safety",
                "Codex desktop import sync must stay off (owner decision 2026-11-26)",
            )


# --------------------------------------------------------------------------- agy / OpenCode


def check_agy_mcp(
    out: Findings, rel: str, data: Any, rules: dict[tuple[str, str, str], str]
) -> None:
    if not isinstance(data, dict):
        out.add(rel, "parse", "top level must be a JSON object")
        return
    servers = _opt(data, "mcpServers", {})
    if expect(out, rel, servers, dict, "mcpServers"):
        tables_only(out, rel, servers, "mcpServers")
        active = [
            n
            for n, s in servers.items()
            if isinstance(s, dict) and s.get("disabled") is not True
        ]
        check_servers(out, rel, rules, "agy", active)


def check_agy_declarative(out: Findings, rel: str, data: Any) -> None:
    if not isinstance(data, (list, dict)):
        out.add(rel, "parse", "declarative path file must be a JSON array or object")


def check_opencode(
    out: Findings, rel: str, data: Any, rules: dict[tuple[str, str, str], str]
) -> None:
    if not isinstance(data, dict):
        out.add(rel, "parse", "top level must be a JSON object")
        return
    mcp = _opt(data, "mcp", {})
    if expect(out, rel, mcp, dict, "mcp"):
        servers = dict(mcp)
        if "timeout" in servers:
            timeout = servers.pop("timeout")
            if not isinstance(timeout, dict) or any(
                key not in {"startup", "catalog", "execution"}
                or type(value) is not int
                or not 0 < value <= 2**53 - 1
                for key, value in timeout.items()
            ):
                out.add(rel, "parse", "invalid mcp.timeout")
        nested = servers.get("servers")
        if isinstance(nested, dict) and not {"type", "command", "url"} & set(nested):
            del servers["servers"]
            if servers.keys() & nested.keys():
                out.add(
                    rel,
                    "parse",
                    "`mcp.<key>` is defined both directly and under `mcp.servers`",
                )
            servers = {**nested, **servers}
        tables_only(out, rel, servers, "mcp")
        active = [
            n
            for n, spec in servers.items()
            if isinstance(spec, dict)
            and spec.get("disabled") is not True
            and spec.get("enabled") is not False
        ]
        check_servers(out, rel, rules, "opencode", active)
    for key in ("plugins", "plugin"):
        plugins = _opt(data, key, [])
        if not expect(out, rel, plugins, list, key):
            continue
        for spec in plugins:
            if isinstance(spec, (list, tuple)) and spec:
                spec = spec[0]
            if isinstance(spec, dict):
                spec = spec.get("package")
            name = spec
            if not isinstance(name, str):
                continue
            if _credential_shaped(name):
                out.add(
                    rel,
                    "secret",
                    f"literal credential in a `{key}` entry; use a bare package name",
                )
                continue
            package, sep, version = name.rpartition("@")
            if not (sep and package):
                package, version = name, ""
            if version and version != "latest":
                out.add(
                    rel,
                    "pin",
                    f"opencode plugin {_safe_name(package)!r} is version-pinned; use the bare name or @latest",
                )
            verdict = decision(rules, "opencode", "plugin", package)
            if verdict in {"deny", "cli", "skill"}:
                out.add(
                    rel,
                    "plugin",
                    f"opencode plugin {_safe_name(package)!r} has decision {verdict}",
                )
    if data.get("autoupdate") is False or data.get("update") == "disable":
        out.add(rel, "pin", "OpenCode auto-update must stay on (always-latest ruling)")


# --------------------------------------------------------------------------- driver


# (relative path, format, handler key, secret scan mode: always | tracked | never)
FILES: list[tuple[str, str, str, str]] = [
    (".claude/settings.json", "json", "claude", "always"),
    (".claude/settings.local.json", "json", "claude", "tracked"),
    (".mcp.json", "json", "mcp-json", "always"),
    (".codex/config.toml", "toml", "codex", "always"),
    (".gemini/config/mcp_config.json", "json", "agy-mcp", "always"),
    (".agents/plugins.json", "json", "agy-decl", "never"),
    (".agents/skills.json", "json", "agy-decl", "never"),
    (".agents/rules.json", "json", "agy-decl", "never"),
    (".agents/agents.json", "json", "agy-decl", "never"),
    ("opencode.json", "json", "opencode", "always"),
    ("opencode.jsonc", "jsonc", "opencode", "always"),
    (".opencode/opencode.json", "json", "opencode", "always"),
    (".opencode/opencode.jsonc", "jsonc", "opencode", "always"),
]


OWNERS_ENV = "PROJECT_HARNESS_OWNED_OWNERS"
DEFAULT_OWNERS = ("ray-manaloto",)
_OWNER_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
TRUSTED_HOSTS = frozenset({"github.com", "www.github.com", "ssh.github.com"})


def owned_owners() -> set[str] | None:
    """GitHub owners that get the strict MCP rule; None when the env setting is invalid."""
    raw = os.environ.get(OWNERS_ENV)
    if raw is None:
        return {o.lower() for o in DEFAULT_OWNERS}
    names = [o.strip() for o in raw.split(",")]
    if not all(_OWNER_NAME.match(n) for n in names):
        return None
    return {n.lower() for n in names}


_REMOTE = re.compile(
    r"^(?:(?P<scheme>[a-z][a-z0-9+.-]*)://(?:[^/@]*@)?(?P<host>[^/:@]+)(?::\d+)?/"
    r"|(?:[^/@:]+@)?(?P<shost>[^/:@]+):/?)"
    r"(?P<owner>[^/]+)/(?P<repo>[A-Za-z0-9._-]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)


def remote_owner(url: str) -> str | None:
    """Owner of a GitHub https/ssh/scp remote; None when unparsable, untrusted or odd."""
    match = _REMOTE.match(url.strip())
    if not match:
        return None
    scheme = (match.group("scheme") or "ssh").lower()
    host = (match.group("host") or match.group("shost") or "").lower()
    owner = match.group("owner")
    port = re.search(r"://[^/]*:(\d+)/", url.strip())
    if port and not (len(port.group(1)) <= 5 and 0 < int(port.group(1)) < 65536):
        return None
    if match.group("repo") in {".", ".."} or any(c.isspace() for c in url.strip()):
        return None
    if scheme not in {"https", "http", "ssh", "git"} or host not in TRUSTED_HOSTS:
        return None
    return owner.lower() if _OWNER_NAME.match(owner) else None


def _git_lines(root: Path, *args: str, ok: tuple[int, ...] = (0,)) -> list[str] | None:
    """Output lines of a git command, or None when it failed (never raises)."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as _exc:
        return None
    return proc.stdout.splitlines() if proc.returncode in ok else None


def is_owned(root: Path, owners: set[str] | None = None) -> bool:
    """False only when every remote URL is a GitHub URL of a non-listed owner.

    Strict (owned) when there is no remote, when any remote URL, fetch or push, stored or
    effective, is the owner's or cannot be classified, when git fails, or when the
    directory is not itself the git top level (it would inherit an ancestor's remote)."""
    owners = owned_owners() if owners is None else owners
    if not owners:
        return True
    top = _git_lines(root, "rev-parse", "--show-toplevel")
    if top is None:
        return True  # not a repository (or git failed): no remote evidence
    if not top or os.path.realpath(top[0]) != os.path.realpath(root):
        return True
    verbose = _git_lines(root, "remote", "-v")
    # `git config --get-regexp` exits 1 when nothing matches, which is a valid answer.
    stored = _git_lines(
        root, "config", "--get-regexp", r"^remote\..*\.(push)?url$", ok=(0, 1)
    )
    if verbose is None or stored is None:
        return True
    records = [ln.split() for ln in verbose] + [ln.split(None, 1) for ln in stored]
    if any(len(parts) < 2 for parts in records):
        return True
    urls = [parts[1] for parts in records]
    # `remote -v` shows one URL per direction; `get-url --all` lists every effective one.
    names = _git_lines(root, "remote")
    if names is None:
        return True
    for name in names:
        for extra in (("--all",), ("--push", "--all")):
            more = _git_lines(root, "remote", "get-url", *extra, name)
            if more is None or any(not u.strip() or u != u.strip() for u in more):
                return True
            urls += more
    if not urls:
        return True
    return any(
        (remote_owner(u) or "") in owners or remote_owner(u) is None for u in urls
    )


def check_project(root: Path) -> tuple[list[str], list[str], list[str]]:
    """Return (findings, scanned relative paths, warnings)."""
    owners = owned_owners()
    out = Findings(owned=is_owned(root, owners))
    if owners is None:
        out.add(
            "-",
            "environment",
            f"{OWNERS_ENV} holds no valid GitHub owner names; unset it or list owners",
        )
    present = [spec for spec in FILES if (root / spec[0]).is_file()]
    real_root = os.path.realpath(root)
    if not present:
        return [], [], []
    try:
        rules, common, manifest = load_baseline()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return (
            [
                f"{PREFIX}: cannot read the dotfiles-v2 baseline under {ASSETS} "
                f"({type(exc).__name__}); run `mise dot apply`"
            ],
            [],
            [],
        )
    scanned: list[str] = []
    for rel, kind, handler, secret_mode in present:
        scanned.append(rel)
        target = os.path.realpath(root / rel)
        if os.path.commonpath([real_root, target]) != real_root:
            out.add(rel, "safety", "harness file is a symlink that leaves the project")
            continue
        try:
            data = load_file(root / rel, kind)
        except ToolingError as exc:
            out.add(rel, "environment", str(exc))
            continue
        except OSError as exc:
            out.add(rel, "parse", f"cannot read ({type(exc).__name__})")
            continue
        except (ValueError, RecursionError) as exc:  # decode errors are ValueErrors
            out.add(rel, "parse", f"cannot parse ({type(exc).__name__})")
            continue
        try:
            if handler == "claude":
                check_claude_settings(out, rel, data, common, rules, manifest)
            elif handler == "mcp-json":
                check_mcp_json(out, rel, data, rules)
            elif handler == "codex":
                check_codex(out, rel, data, rules, manifest)
            elif handler == "agy-mcp":
                check_agy_mcp(out, rel, data, rules)
            elif handler == "agy-decl":
                check_agy_declarative(out, rel, data)
            elif handler == "opencode":
                check_opencode(out, rel, data, rules)
        except (AttributeError, TypeError, KeyError, RecursionError) as exc:
            out.add(rel, "parse", f"unexpected structure ({type(exc).__name__})")
        if secret_mode == "always" or (
            secret_mode == "tracked" and tracked_by_git(root, rel)
        ):
            try:
                scan_secrets(data, rel, out)
            except RecursionError as exc:
                out.add(rel, "parse", f"unexpected structure ({type(exc).__name__})")
    return out.lines, scanned, out.warnings


def project_root(start: Path) -> Path:
    try:
        top = subprocess.run(
            ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as _exc:
        top = ""
    return Path(top) if top else start


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="project root (default: git toplevel of cwd)",
    )
    args = parser.parse_args(argv)
    cwd = Path.cwd()
    roots = [args.root.resolve()] if args.root else [project_root(cwd)]
    if not args.root and cwd.resolve() != roots[0].resolve():
        roots.append(cwd)
    if not args.root:
        # $HOME holds the global dotfiles, which are the baseline, not a project override.
        home = Path.home().resolve()
        roots = [r for r in roots if r.resolve() != home]
    findings: list[str] = []
    scanned: list[str] = []
    warnings: list[str] = []
    for root in roots:
        lines, seen, warned = check_project(root)
        findings += lines
        scanned += seen
        warnings += warned
    if warnings:
        # Another owner's checkout: report, but do not fail.
        sys.stdout.write("\n".join(f"WARN {w}" for w in warnings) + "\n")
    if findings:
        sys.stderr.write("\n".join(findings) + "\n")
        return 1
    if scanned and warnings:
        sys.stdout.write(
            f"{PREFIX}: {', '.join(scanned)} have warnings above (another owner's checkout); no failures\n"
        )
    elif scanned:
        sys.stdout.write(
            f"{PREFIX}: {', '.join(scanned)} agree with the dotfiles-v2 global baseline\n"
        )
    else:
        sys.stdout.write(f"{PREFIX}: no project-level harness config to check\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
