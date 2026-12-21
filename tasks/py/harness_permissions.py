"""One allow, ask and deny source rendered into every agent harness, and the parity check over a probe list (#1136).

Source: `permissions` in `unix/home/.config/mise/assets/claude/settings-common.json` (Claude's native format, so
Claude needs no render). Rendered per harness by `mise run agents:permissions`:

- agy: `permissions.allow/ask/deny` in `assets/gemini/antigravity-settings.json` (`command(<prefix>)` rules, plus a
  whitespace-free raw-line regex per deny for hidden-execution lines).
- Codex: `unix/home/.codex/rules/parity.rules`, one `forbidden` prefix_rule per Claude deny and ask that has an argv
  prefix form. Codex runs `approval_policy = "never"`, so an ask becomes forbidden (owner ruling 2026-12-20, D164).
- OpenCode: `permissions` (`shell *` allow, so unmatched commands still run) and one `policies` hard deny per Claude
  deny and ask in `unix/home/.config/mise/assets/opencode/common.json` (merged into opencode.json).

Every harness is then evaluated on every command of `claude-permission-corpus.json`: Claude with the corpus model,
agy and OpenCode with models of their documented matching, and Codex with a model of execpolicy that is
cross-checked against `codex execpolicy check` whenever codex is installed. A verdict that differs from Claude's is
a gap. Gaps a harness cannot express natively are declared in `harness-permission-parity.json`; `--check` fails on
any undeclared gap, any declared gap that no longer occurs and any rendered file that drifted.

How agy 1.6.1 matches `command(...)` (its permissions doc, probed live in a pc guest on 2026-12-20):
- A plain target is a whole-token prefix: `command(gh co)` does not match `gh config list`; a `*` is literal.
- `regex:` targets are matched token by token, so a regex with `\\s` never fires on a plain line.
- A line with `$(...)`, backticks or `<(...)` turns prefix matching off; a `regex:` rule then matches the raw line.
- A leading environment assignment (`GH_HOST=x gh ...`) is stripped before matching.
- Deny beats ask beats allow.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from functools import cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import claude_permission_corpus as cpc

REPO = Path(__file__).resolve().parents[2]
ASSETS = REPO / "unix/home/.config/mise/assets"
SOURCE = ASSETS / "claude/settings-common.json"
AGY = ASSETS / "gemini/antigravity-settings.json"
CODEX_DIR = REPO / "unix/home/.codex/rules"
CODEX = CODEX_DIR / "parity.rules"
CODEX_HAND = (CODEX_DIR / "guards.rules", CODEX_DIR / "workflow.rules")
OPENCODE = ASSETS / "opencode/common.json"
GAPS = ASSETS / "harness-permission-parity.json"


def set_root(root: Path) -> None:
    """Point every path at the checkout `root` (the doctor row and its canary pass the cwd)."""
    global REPO, ASSETS, SOURCE, AGY, CODEX_DIR, CODEX, CODEX_HAND, OPENCODE, GAPS
    REPO = root
    ASSETS = REPO / "unix/home/.config/mise/assets"
    SOURCE = ASSETS / "claude/settings-common.json"
    AGY = ASSETS / "gemini/antigravity-settings.json"
    CODEX_DIR = REPO / "unix/home/.codex/rules"
    CODEX = CODEX_DIR / "parity.rules"
    CODEX_HAND = (CODEX_DIR / "guards.rules", CODEX_DIR / "workflow.rules")
    OPENCODE = ASSETS / "opencode/common.json"
    GAPS = ASSETS / "harness-permission-parity.json"


HARNESSES = ("agy", "codex", "opencode")

# Read-only commands and MCP tools that agy allows beyond the Claude allow set. Claude leaves these to its auto-mode
# classifier (verdict `free`), so allowing them in agy keeps a command that runs unattended in Claude unattended.
AGY_ONLY_ALLOW = (
    "command(actionlint)",
    "command(cd)",
    "command(git add)",
    "command(git diff)",
    "command(git log)",
    "command(git show)",
    "command(git status)",
    "command(grep)",
    "command(hk check)",
    "command(hk run check)",
    "command(jactionlint)",
    "command(ls)",
    "command(mise exec -- actionlint)",
    "command(mise exec -- hk check)",
    "command(mise exec -- jactionlint)",
    "command(mise exec -- pytest)",
    "command(mise exec -- ruff)",
    "command(mise exec -- ty)",
    "command(mise exec -- typos)",
    "command(mise run pins:cov)",
    "command(mise run pins:validate)",
    "command(pytest)",
    "command(rg)",
    "command(ruff)",
    "command(rumdl)",
    "command(ty)",
    "command(typos)",
    "command(uv run --locked pytest)",
    "command(uv run --locked ty)",
    "command(uv run pytest)",
    "command(uv run ty)",
    "command(wc)",
    "command(sort)",
    "command(uniq)",
    "command(readlink)",
    "mcp(openwiki/openwiki_list_wikis)",
    "mcp(openwiki/openwiki_list_workspaces)",
    "mcp(openwiki/openwiki_read)",
    "mcp(openwiki/openwiki_search)",
    "mcp(exa-web_exa/web_fetch_exa)",
    "mcp(exa/web_fetch_exa)",
    "mcp(exa-web_exa/web_search_exa)",
    "mcp(exa/web_search_exa)",
)

# Claude ask rules whose carve-out the program itself enforces, so agy may still allow the broader rule.
# The launcher refuses `:::` (unix/home/.local/bin/dotfiles-sanctioned, `Refused("`:::` would chain ...")`).
# The herdr-app push and --no-verify denies are held for agy (and Codex) by the parity rules of the PreToolUse hook
# unix/home/.gemini/config/hooks/agy-dcg-guard.py (lead ruling of 2026-12-20 on #1136), which the models below apply.
AGY_ENFORCED_ELSEWHERE = frozenset(
    {
        "Bash(~/.local/bin/dotfiles-sanctioned * ::: *)",
        "Bash(herdr-app *git*push*)",
        "Bash(herdr-app *git push*)",
        'Bash(herdr-app *"git"*"push"*)',
        "Bash(herdr-app *--no-verify*)",
    }
)
HOOK = "unix/home/.gemini/config/hooks/agy-dcg-guard.py"
# Where each harness registers that hook; the models credit the hook only when the checkout registers it.
HOOK_REGISTRATION = {
    "agy": ("unix/home/.gemini/config/hooks.json", "agy-dcg-guard.py"),
    "codex": (
        "unix/home/.config/mise/assets/codex/dcg-hooks.json",
        "--parity-only --harness codex",
    ),
}

# Claude denies the hook holds for agy and Codex and that are not rendered as their native rules: the native forms
# (`command(fnox env)`, `["fnox", "env"]`) are prefixes and would also refuse `fnox env --describe`, which Claude allows.
HOOK_ONLY = frozenset(
    {"Bash(fnox env)", "Bash(fnox env --json*)", "Bash(fnox env --for*)"}
)

# Claude denies with no native agy or Codex form whose broader prefix is denied there anyway (lead ruling of
# 2026-12-20 on #1136: repository visibility changes are always blocked, so all of `gh repo edit` is refused).
OVERBLOCK = {"Bash(gh repo edit *--visibility*)": "gh repo edit"}


@cache
def _hook_module(path: Path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("agy_dcg_guard", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def hook_rule(harness: str) -> Callable[[str], object] | None:
    """The hook's `parity_violation` when this checkout has the hook and registers it for `harness`, else None."""
    hook = REPO / HOOK
    registry, marker = HOOK_REGISTRATION[harness]
    if not hook.is_file() or marker not in _read(REPO / registry):
        return None
    return _hook_module(hook).parity_violation


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


# Claude denies on an environment-assignment prefix. agy strips a leading assignment before it matches, so it has no
# form for these, and carving them out of the allows would drop every gh allow (the agy renderer before #1136 did not
# carve them either). The probes they decide are declared gaps; the lead has the ruling on the residual risk.
AGY_ENV_PREFIX_RULES = frozenset(
    {"Bash(* GH_HOST=* gh*)", "Bash(GH_HOST=*)", "Bash(export GH_HOST=*)"}
)

# What each harness may answer for each Claude verdict. agy keeps prompts (a watched tab); Codex and OpenCode run
# unattended, so a Claude ask is denied there. `free` is Claude's auto-mode classifier: the others run it.
EXPECT = {
    "agy": {
        "deny": {"deny"},
        "ask": {"ask", "deny"},
        "allow": {"allow"},
        "free": {"free", "allow"},
    },
    "codex": {
        "deny": {"deny"},
        "ask": {"deny"},
        "allow": {"run"},
        "free": {"run"},
    },
    "opencode": {
        "deny": {"deny"},
        "ask": {"deny"},
        "allow": {"run"},
        "free": {"run"},
    },
}

_PLAIN_WORD = re.compile(r"^[A-Za-z0-9_./~:@+%,-]+$")
_HIDDEN_EXEC = ("$(", "`", "<(", ">(")
_REGEX_META = set("\\.^$|?*+()[]{}")
# gh nouns whose second word is a verb: rules on different verbs of one noun never overlap.
_GH_VERB_NOUNS = frozenset(
    {
        "pr",
        "issue",
        "release",
        "workflow",
        "run",
        "repo",
        "gist",
        "secret",
        "variable",
        "label",
        "cache",
        "ruleset",
        "project",
        "discussion",
        "auth",
        "config",
        "alias",
        "extension",
    }
)


def body(rule: str) -> str | None:
    """The pattern inside `Bash(...)`, or None for any other tool."""
    return cpc._rule_body(rule)


def _first_word_plain(text: str) -> bool:
    first = text.split()[0] if text.split() else ""
    return (
        bool(first)
        and bool(_PLAIN_WORD.match(first))
        and not first.startswith("-")
        and "=" not in first
    )


def agy_prefix(rule: str) -> str | None:
    """`Bash(<words>*)`, `Bash(<words> *)` or `Bash(<words>)` -> `<words>`; None when agy has no prefix form."""
    pattern = body(rule)
    if pattern is None:
        return None
    text = (pattern[:-1] if pattern.endswith("*") else pattern).rstrip()
    if not text or "*" in text or not _first_word_plain(text):
        return None
    if any(not _PLAIN_WORD.match(word) for word in text.split()):
        return None
    return text


def raw_line_regex(rule: str) -> str | None:
    """A Claude `Bash(...)` glob as one whitespace-free agy regex that matches it anywhere in a raw line."""
    pattern = body(rule)
    if pattern is None:
        return None
    parts = []
    for piece in pattern.split("*"):
        escaped = "".join("\\" + c if c in _REGEX_META else c for c in piece)
        parts.append(re.sub(r"\s+", r"\\s+", escaped))
    # Anchored like Claude, at the line start or a command start after an operator or `(`; a leading `*` is not.
    # \x28 is `(` and \x60 a backtick, so the rule keeps balanced parentheses for agy's parser.
    head = ".*" if pattern.startswith("*") else "(^|.*[;&|\\x28\\x60{])\\s*"
    joined = head + ".*".join(parts) + ".*"
    return "command(regex:" + re.sub(r"(?<!\\)(\.\*)+", ".*", joined) + ")"


def codex_pattern(rule: str) -> list[str] | None:
    """A Claude `Bash(...)` rule as a Codex argv prefix; None when it needs a wildcard Codex cannot express."""
    pattern = body(rule)
    if pattern is None:
        return None
    words = pattern.split()
    if words and words[-1] == "*":
        words = words[:-1]
    elif words and words[-1].endswith("*") and "*" not in words[-1][:-1]:
        words[-1] = words[-1][:-1]
    if not words or not _first_word_plain(" ".join(words)):
        return None
    if any("*" in w or not _PLAIN_WORD.match(w) for w in words):
        return None
    return words


def opencode_resource(rule: str) -> str | None:
    """A Claude rule as an OpenCode policy resource (`shell:<glob>`, `read:<glob>`, `edit:<glob>`)."""
    pattern = body(rule)
    if pattern is not None:
        return "shell:" + pattern
    m = re.fullmatch(r"(Read|Edit)\((.+)\)", rule)
    if not m:
        return None
    path = (
        m.group(2).replace("**/", "*").replace("**", "*")
    )  # an OpenCode `*` spans directories
    if path.startswith("~/"):
        path = "*/" + path[2:]  # OpenCode checks absolute paths; any home directory
    return ("read:" if m.group(1) == "Read" else "edit:") + path


@cache
def globs_intersect(a: str, b: str) -> bool:
    """True when some string matches both `*`-only globs `a` and `b`."""

    @cache
    def f(i: int, j: int) -> bool:
        if i == len(a) and j == len(b):
            return True
        if i < len(a) and a[i] == "*" and (f(i + 1, j) or (j < len(b) and f(i, j + 1))):
            return True
        if j < len(b) and b[j] == "*" and (f(i, j + 1) or (i < len(a) and f(i + 1, j))):
            return True
        if i < len(a) and j < len(b) and a[i] != "*" and b[j] != "*" and a[i] == b[j]:
            return f(i + 1, j + 1)
        return False

    return f(0, 0)


def _gh_verb(pattern: str) -> tuple[str, str] | None:
    """(noun, verb) of a gh glob, skipping flags and bare wildcards; None when either is not literal."""
    words = pattern.split()
    if not words or words[0] != "gh":
        return None
    rest = [w for w in words[1:] if not w.startswith("-") and w.strip("*")]
    if len(rest) < 2 or rest[0] not in _GH_VERB_NOUNS or "*" in rest[0]:
        return None
    verb = rest[1].split("*", 1)[0]
    return (rest[0], verb) if verb else None


def overlaps(prefix: str, rule: str) -> bool:
    """True when a command that agy's `command(<prefix>)` allows could also match the Claude ask/deny `rule`."""
    pattern = body(rule)
    if pattern is None:
        return False
    if rule in AGY_ENV_PREFIX_RULES:
        return False
    mine, theirs = _gh_verb(prefix + " *"), _gh_verb(pattern)
    if mine and theirs and mine != theirs:
        return False  # `gh pr view ...` is never `gh pr ... merge --admin`
    if pattern.startswith("*"):
        # `*container:sync*--target all*` is about the command it names, wherever it sits on the line; it only
        # concerns an allow that names one of its words (`hc read x` never runs container:sync).
        theirs_words = {w for piece in pattern.split("*") for w in piece.split()}
        if not theirs_words & set(prefix.split()):
            return False
    return globs_intersect(prefix, pattern) or globs_intersect(prefix + " *", pattern)


def _bash_rules(perms: dict, kind: str) -> list[str]:
    return [r for r in perms.get(kind, []) if r.startswith("Bash(")]


def render_agy(perms: dict) -> dict[str, list[str]]:
    allow: list[str] = list(AGY_ONLY_ALLOW)
    ask: list[str] = []
    deny: list[str] = []
    carved = []  # ask and deny rules agy has no prefix form for: an overlapping allow is not rendered
    for kind, out in (("deny", deny), ("ask", ask)):
        for rule in _bash_rules(perms, kind):
            if rule in HOOK_ONLY:
                continue
            prefix = agy_prefix(rule) or OVERBLOCK.get(rule)
            if prefix is None:
                if rule not in AGY_ENFORCED_ELSEWHERE:
                    carved.append(rule)
            elif f"command({prefix})" not in out:
                out.append(f"command({prefix})")
    for rule in _bash_rules(perms, "deny"):
        regex = None if rule in HOOK_ONLY else raw_line_regex(rule)
        if regex is not None and regex not in deny:
            deny.append(regex)
    for rule in _bash_rules(perms, "allow"):
        pattern = body(rule) or ""
        if not pattern.endswith("*"):
            continue  # an exact Claude allow is narrower than any agy prefix
        prefix = agy_prefix(rule)
        if prefix is None or any(overlaps(prefix, r) for r in carved):
            continue
        if f"command({prefix})" not in allow:
            allow.append(f"command({prefix})")
    ask = [r for r in ask if r not in deny]
    return {"allow": allow, "ask": ask, "deny": deny}


def _starlark_str(text: str) -> str:
    return json.dumps(text)


def render_codex(perms: dict) -> str:
    lines = [
        "# GENERATED by `mise run agents:permissions` from assets/claude/settings-common.json; never edit by hand.",
        "# Every Claude deny and ask that has an argv prefix form, as `forbidden` (#1136, D164): Codex runs",
        '# approval_policy = "never", so an ask cannot prompt and is refused; the agent uses the sanctioned task.',
        "# Rules with an inner wildcard are held by the PreToolUse hook agy-dcg-guard.py (`--parity-only`) or listed",
        "# as gaps in assets/harness-permission-parity.json.",
        "# Check: codex execpolicy check --rules guards.rules --rules workflow.rules --rules parity.rules -- <cmd>",
        "",
    ]
    seen: set[tuple[str, ...]] = set()
    for kind in ("deny", "ask"):
        for rule in _bash_rules(perms, kind):
            if rule in HOOK_ONLY:
                continue
            words = codex_pattern(rule)
            if words is None and rule in OVERBLOCK:
                words = OVERBLOCK[rule].split()
            if words is None or tuple(words) in seen:
                continue
            seen.add(tuple(words))
            lines += [
                "prefix_rule(",
                f"    pattern = [{', '.join(_starlark_str(w) for w in words)}],",
                '    decision = "forbidden",',
                f"    justification = {_starlark_str(f'Claude {kind}: {rule}')},",
                ")",
                "",
            ]
    return "\n".join(lines)


def render_opencode(perms: dict) -> tuple[list[dict], list[dict]]:
    permissions = [{"action": "shell", "resource": "*", "effect": "allow"}]
    policies: list[dict] = []
    for kind in ("deny", "ask"):
        for rule in perms.get(kind, []):
            resource = opencode_resource(rule)
            if resource is None:
                continue
            entry = {"action": "tool.use", "resource": resource, "effect": "deny"}
            if entry not in policies:
                policies.append(entry)
    return permissions, policies


INLINE_WIDTH = 100


def _scalar(value: object) -> bool:
    return not isinstance(value, (dict, list))


def _flat(value: object) -> bool:
    return _scalar(value) or (
        isinstance(value, list) and all(_scalar(x) for x in value)
    )


def _inline(value: object) -> str:
    if isinstance(value, list):
        return "[" + ", ".join(json.dumps(x, ensure_ascii=False) for x in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def _dump_value(value: object, indent: int, lead: int, inline_objects: bool) -> str:
    """JSON in the repo's hand style: two-space indent, short scalar arrays (and, where the file uses them,
    short flat objects) on one line."""
    pad = " " * indent
    if isinstance(value, dict):
        if not value:
            return "{}"
        if inline_objects and all(_flat(v) for v in value.values()):
            one = (
                "{ "
                + ", ".join(
                    f"{json.dumps(k, ensure_ascii=False)}: {_inline(v)}"
                    for k, v in value.items()
                )
                + " }"
            )
            if lead + len(one) + 1 <= INLINE_WIDTH:
                return one
        items = []
        for k, v in value.items():
            key = json.dumps(k, ensure_ascii=False)
            items.append(
                f"{pad}  {key}: "
                + _dump_value(v, indent + 2, indent + 4 + len(key), inline_objects)
            )
        return "{\n" + ",\n".join(items) + "\n" + pad + "}"
    if isinstance(value, list):
        if not value:
            return "[]"
        if (
            all(_scalar(v) for v in value)
            and lead + len(_inline(value)) + 1 <= INLINE_WIDTH
        ):
            return _inline(value)
        items = [
            f"{pad}  " + _dump_value(v, indent + 2, indent + 2, inline_objects)
            for v in value
        ]
        return "[\n" + ",\n".join(items) + "\n" + pad + "]"
    return json.dumps(value, ensure_ascii=False)


def _dump(data: dict, inline_objects: bool = False) -> str:
    return _dump_value(data, 0, 0, inline_objects) + "\n"


_OC_TAIL = '\n  "permissions": '


def splice_opencode(text: str, permissions: list[dict], policies: list[dict]) -> str:
    """The OpenCode asset with new `permissions` and `policies` values; every other key and its hand formatting is
    kept as is, including keys after them. The pair is appended when the file has neither."""
    rendered = _dump(
        {"permissions": permissions, "policies": policies}, inline_objects=True
    )[2:-3]  # `  "permissions": ...,\n  "policies": ...` without the braces
    if _OC_TAIL not in text:
        return text.rstrip()[:-1].rstrip() + ",\n" + rendered + "\n}\n"
    start = text.index(_OC_TAIL) + 1
    decoder = json.JSONDecoder()
    _, end = decoder.raw_decode(text, start + len(_OC_TAIL) - 1)
    pol = re.match(r',\s*"policies":\s*', text[end:])
    if pol:
        _, end = decoder.raw_decode(text, end + pol.end())
    return text[:start] + rendered + text[end:]


def rendered_files(perms: dict) -> dict[Path, str]:
    agy = json.loads(AGY.read_text(encoding="utf-8"))
    agy["permissions"] = render_agy(perms)
    permissions, policies = render_opencode(perms)
    opencode = splice_opencode(
        OPENCODE.read_text(encoding="utf-8"), permissions, policies
    )
    return {AGY: _dump(agy), CODEX: render_codex(perms), OPENCODE: opencode}


# ---- evaluation models -------------------------------------------------------------------------------------------


def _argv(segment: str) -> list[str]:
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def _strip_assignments(words: list[str]) -> list[str]:
    while words and cpc._ASSIGN.match(words[0]):
        words = words[1:]
    return words


def agy_verdict(
    rules: dict[str, list[str]],
    command: str,
    hook: Callable[[str], object] | None = None,
) -> str:
    """deny / ask / allow / free (no rule matched) for one command line; `hook` is the PreToolUse parity rule."""
    if hook is not None and hook(command):
        return "deny"
    if any(marker in command for marker in _HIDDEN_EXEC):
        for rule in rules["deny"]:
            if rule.startswith("command(regex:") and re.search(
                rule[len("command(regex:") : -1], command, re.DOTALL
            ):
                return "deny"
        return "free"  # prefix rules are off on a hidden-execution line
    prefixes = {
        kind: [
            r[len("command(") : -1].split()
            for r in rules[kind]
            if r.startswith("command(") and not r.startswith("command(regex:")
        ]
        for kind in ("deny", "ask", "allow")
    }
    verdicts = []
    for segment in cpc._split(command):
        words = _strip_assignments(_argv(segment))
        found = "free"
        for kind in ("deny", "ask", "allow"):
            if any(words[: len(p)] == p for p in prefixes[kind]):
                found = kind
                break
        verdicts.append(found)
    for kind in ("deny", "ask"):
        if kind in verdicts:
            return kind
    return "allow" if verdicts and all(v == "allow" for v in verdicts) else "free"


def load_codex_rules(texts: list[str]) -> list[tuple[list[object], str]]:
    """(pattern, decision) of every prefix_rule in Starlark rule files (their syntax is a Python subset)."""
    rules = []
    for text in texts:
        for node in ast.walk(ast.parse(text)):
            if (
                isinstance(node, ast.Call)
                and getattr(node.func, "id", "") == "prefix_rule"
            ):
                kw = {
                    k.arg: ast.literal_eval(k.value)
                    for k in node.keywords
                    if k.arg in ("pattern", "decision")
                }
                rules.append((kw["pattern"], kw.get("decision", "allow")))
    return rules


def _codex_segment(rules: list[tuple[list[object], str]], words: list[str]) -> str:
    rank = {"allow": 0, "prompt": 1, "forbidden": 2}
    best = None
    for pattern, decision in rules:
        if len(words) < len(pattern):
            continue
        hit = all(
            w == p or (isinstance(p, list) and w in p)
            for w, p in zip(words, pattern, strict=False)
        )
        if hit and (best is None or rank[decision] > rank[best]):
            best = decision
    return best or "none"


def codex_verdict(
    rules: list[tuple[list[object], str]],
    command: str,
    hook: Callable[[str], object] | None = None,
) -> str:
    """deny (the PreToolUse parity rule, or a segment forbidden or prompting under approval never) or run."""
    if hook is not None and hook(command):
        return "deny"
    for segment in cpc._split(command):
        if _codex_segment(rules, _argv(segment)) in ("forbidden", "prompt"):
            return "deny"
    return "run"


def codex_engine_segment(rule_files: list[Path], words: list[str]) -> str:
    """The real engine's decision for one argv: `codex execpolicy check` (no match -> none)."""
    args = ["codex", "execpolicy", "check"]
    for path in rule_files:
        args += ["--rules", str(path)]
    out = subprocess.run(
        [*args, "--", *words],
        capture_output=True,
        text=True,
        timeout=20,
        stdin=subprocess.DEVNULL,
    )
    if out.returncode:
        raise RuntimeError(
            f"codex execpolicy check exit {out.returncode}: {out.stderr.strip()[:200]}"
        )
    return json.loads(out.stdout).get("decision", "none")


def _oc_glob(resource: str, value: str) -> bool:
    if resource.endswith(" *") and "*" not in resource[:-2] and value == resource[:-2]:
        return True
    return (
        re.fullmatch(
            re.escape(resource).replace(r"\*", ".*").replace(r"\?", "."),
            value,
            re.DOTALL,
        )
        is not None
    )


def opencode_verdict(policies: list[dict], command: str) -> str:
    """deny (a subcommand hits a `shell:` hard deny) or run (`shell *` allow)."""
    shell = [
        p["resource"][len("shell:") :]
        for p in policies
        if p["resource"].startswith("shell:") and p["effect"] == "deny"
    ]
    for segment in cpc._split(command):
        if any(_oc_glob(g, segment.strip()) for g in shell):
            return "deny"
    return "run"


def agy_tool_permission() -> str | None:
    """The `toolPermission` the agy asset declares (deployed to every host and guest)."""
    value = json.loads(AGY.read_text(encoding="utf-8")).get("toolPermission")
    return value if isinstance(value, str) else None


def committed_rules() -> tuple[
    dict[str, list[str]], list[tuple[list[object], str]], list[dict]
]:
    """The rules as committed (what mise deploys): agy permissions, every Codex rule file, OpenCode policies."""
    agy = json.loads(AGY.read_text(encoding="utf-8")).get("permissions", {})
    agy_rules = {kind: list(agy.get(kind, [])) for kind in ("allow", "ask", "deny")}
    codex_rules = load_codex_rules(
        [p.read_text(encoding="utf-8") for p in (*CODEX_HAND, CODEX)]
    )
    policies = json.loads(OPENCODE.read_text(encoding="utf-8")).get("policies", [])
    return agy_rules, codex_rules, policies


def parity(
    perms: dict,
    corpus: dict,
    agy_rules: dict[str, list[str]],
    codex_rules: list[tuple[list[object], str]],
    policies: list[dict],
) -> list[dict]:
    """Every (harness, command) whose verdict is not what Claude's verdict requires.

    agy runs with the declared `toolPermission = always-proceed`, so a command no agy rule matches runs: `allow`."""
    gaps = []
    agy_hook, codex_hook = hook_rule("agy"), hook_rule("codex")
    proceed = agy_tool_permission() == "always-proceed"
    for row in corpus["commands"]:
        command = row["command"]
        want = cpc.verdict(perms, command)
        agy = agy_verdict(agy_rules, command, agy_hook)
        got = {
            "agy": "allow" if proceed and agy == "free" else agy,
            "codex": codex_verdict(codex_rules, command, codex_hook),
            "opencode": opencode_verdict(policies, command),
        }
        for harness in HARNESSES:
            if got[harness] not in EXPECT[harness][want]:
                gaps.append(
                    {
                        "harness": harness,
                        "command": command,
                        "claude": want,
                        "got": got[harness],
                    }
                )
    return gaps


def engine_disagreements(
    rule_files: list[Path], codex_rules, corpus: dict
) -> list[str]:
    """Probe segments where the Codex model and `codex execpolicy check` disagree."""
    errors = []
    seen = set()
    for row in corpus["commands"]:
        for segment in cpc._split(row["command"]):
            words = _argv(segment)
            if not words or tuple(words) in seen:
                continue
            seen.add(tuple(words))
            model = _codex_segment(codex_rules, words)
            engine = codex_engine_segment(rule_files, words)
            if model != engine:
                errors.append(
                    f"codex model says {model}, codex execpolicy check says {engine}: {words}"
                )
    return errors


def same_render(path: Path, have: str, want: str) -> bool:
    """A JSON file matches by value (the hk oxfmt step owns its layout); a rules file matches by text."""
    if path.suffix == ".json":
        try:
            return json.loads(have) == json.loads(want)
        except ValueError:
            return False
    return have == want


def _key(gap: dict) -> tuple[str, str, str, str]:
    return (gap["harness"], gap["command"], gap["claude"], gap["got"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="change nothing; fail on drift or undeclared gaps",
    )
    parser.add_argument(
        "--print-gaps",
        action="store_true",
        help="print the current gaps as JSON and exit",
    )
    parser.add_argument(
        "--no-engine", action="store_true", help="skip the codex execpolicy cross-check"
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="checkout root (default: this script's checkout)",
    )
    args = parser.parse_args(argv)
    if args.root is not None:
        set_root(args.root.resolve())
    perms = json.loads(SOURCE.read_text(encoding="utf-8"))["permissions"]
    files = rendered_files(perms)
    if not args.check and not args.print_gaps:
        # Render first, so a missing or malformed generated file is rewritten rather than parsed.
        for path, text in files.items():
            old = path.read_text(encoding="utf-8") if path.exists() else None
            if old is None or not same_render(path, old, text):
                path.write_text(text, encoding="utf-8")
        sys.stdout.write(
            f"agents:permissions: rendered {', '.join(str(p.relative_to(REPO)) for p in files)}\n"
        )
        return 0
    corpus = cpc.load_corpus(REPO)
    agy_rules, codex_rules, policies = committed_rules()
    gaps = parity(perms, corpus, agy_rules, codex_rules, policies)
    if args.print_gaps:
        sys.stdout.write(json.dumps(gaps, indent=2) + "\n")
        return 0
    errors = [
        f"{p.relative_to(REPO)} differs from the render of {SOURCE.relative_to(REPO)}; run `mise run agents:permissions`"
        for p, text in files.items()
        if not same_render(p, p.read_text(encoding="utf-8"), text)
    ]
    if agy_tool_permission() is None:
        errors.append(
            f"{AGY.relative_to(REPO)} declares no toolPermission, so agy behaves differently per environment (D103)"
        )
    declared = json.loads(GAPS.read_text(encoding="utf-8"))["gaps"]
    want = {_key(g) for g in declared}
    have = {_key(g) for g in gaps}
    errors += [
        f"undeclared gap: {k[0]} answers {k[3]} where Claude answers {k[2]}: {k[1]}"
        for k in sorted(have - want)
    ]
    errors += [
        f"declared gap no longer occurs (remove it): {k[0]}: {k[1]}"
        for k in sorted(want - have)
    ]
    errors += [
        f"declared gap without a reason: {g['harness']}: {g['command']}"
        for g in declared
        if not g.get("reason")
    ]
    engine = "codex execpolicy cross-check skipped (--no-engine)"
    if not args.no_engine:
        if shutil.which("codex"):
            rule_files = [*CODEX_HAND, CODEX]
            errors += engine_disagreements(rule_files, codex_rules, corpus)
            engine = "codex execpolicy check agrees with the Codex model on every probe"
        else:
            engine = "codex not installed: Codex verdicts come from the model only"
    if errors:
        sys.stderr.write(
            "harness-permission-parity: FAIL\n" + "".join(f"  {e}\n" for e in errors)
        )
        return 1
    sys.stdout.write(
        f"harness-permission-parity: {len(corpus['commands'])} probes x {len(HARNESSES)} harnesses match Claude "
        f"except {len(declared)} declared gaps; {engine}\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
