"""Model of Claude Code Bash permission matching, checked against a fixed command corpus.

The managed Claude settings deny direct pushes (D93, amending #443). A deny such as `Bash(* push *)`
also blocked read-only commands that merely contain the word, for example
`gh run list --event push`, `git log --grep push` and `rg push`. The owner hit that three times, so
this module keeps it from returning:

- `unanchored_deny_errors`: a Bash deny that starts with `*` and names `push` is refused outright.
- `corpus_errors`: every row of `claude-permission-corpus.json` must get its recorded verdict from
  the model (read-only rows never denied, push forms always denied), and a generated matrix of
  anchored push forms (wrappers x global git options x arguments) must all be denied.
- `live_drift_errors`: the live `~/.claude/settings.json` must carry every managed allow, ask and deny rule.

The model follows what `claude -p` was observed to do (a headless real-engine probe, shipped separately,
re-checks it): compound commands split on `&&`, `||`, `;`, `|`, `&` and newlines (a redirection such as `2>&1` is not a
separator, and every `$()` or backtick body is split and matched as its own commands); each part is matched
raw and after leading `NAME=value` assignments and the wrappers `command`, `env`, `exec`, `nice`,
`time`, `timeout N`, `nohup` and `xargs` are stripped; an absolute executable path matches by basename; `*` matches
anything; a rule ending in ` *` whose only wildcard is that one also matches the bare command.
"""

from __future__ import annotations

import itertools
import json
import re
from pathlib import Path

CORPUS_PATH = "unix/home/.config/mise/assets/claude-permission-corpus.json"
VERDICTS = frozenset({"deny", "ask", "allow", "free"})

_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_WRAPPERS = frozenset(
    {"command", "env", "exec", "nice", "time", "timeout", "nohup", "xargs"}
)
_FALLBACK_OPS = re.compile(r"&&|\|\||;|\||&|\n")


def _match_paren(command: str, start: int) -> int:
    """Index of the `)` closing the `(` before `start`, honouring quotes and nesting; -1 when unbalanced."""
    depth, quote, i = 1, "", start
    while i < len(command):
        ch = command[i]
        if ch == "\\" and quote != "'" and i + 1 < len(command):
            i += 1
        elif quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _match_backtick(command: str, start: int) -> int:
    i = start
    while i < len(command):
        if command[i] == "\\":
            i += 1
        elif command[i] == "`":
            return i
        i += 1
    return -1


def _scan(command: str) -> tuple[list[str], list[str]] | None:
    """Tokenize into (top-level segments, nested substitution bodies); None when the quoting is unbalanced.

    Separators are `&&`, `||`, `;`, `|`, `&` and newline outside quotes and escapes. `&` that belongs to a
    redirection (`2>&1`, `>&2`, `<&3`, `&>file`) is not a separator. `$(...)`, `<(...)`, `>(...)` and backtick
    bodies stay inside their segment's raw text and are also returned as their own bodies (the caller recurses).
    """
    segments: list[str] = []
    bodies: list[str] = []
    current: list[str] = []
    quote = ""
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if ch == "\\" and quote != "'" and i + 1 < n:
            current.append(command[i : i + 2])
            i += 2
            continue
        if quote == "'":
            current.append(ch)
            if ch == "'":
                quote = ""
            i += 1
            continue
        opener = ""
        if ch == "$" and command[i + 1 : i + 2] == "(":
            opener = "$("
        elif ch in "<>" and command[i + 1 : i + 2] == "(" and not quote:
            opener = ch + "("
        if opener:
            end = _match_paren(command, i + 2)
            if end < 0:
                return None
            if not command.startswith(
                "((", i + 1
            ):  # `$((1+2))` is arithmetic, not a command
                bodies.append(command[i + 2 : end])
            current.append(command[i : end + 1])
            i = end + 1
            continue
        if ch == "`":
            end = _match_backtick(command, i + 1)
            if end < 0:
                return None
            bodies.append(command[i + 1 : end])
            current.append(command[i : end + 1])
            i = end + 1
            continue
        if quote:
            current.append(ch)
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
            current.append(ch)
        elif ch == "&" and (
            (command[i - 1 : i] in {">", "<"} and i > 0)
            or (command[i + 1 : i + 2] == ">" and command[i - 1 : i] != "&")
        ):
            current.append(ch)  # part of a redirection, not a separator
        elif ch in "&|;\n":
            segments.append("".join(current))
            current = []
        else:
            current.append(ch)
        i += 1
    if quote:
        return None
    segments.append("".join(current))
    return segments, bodies


def _split(command: str) -> list[str]:
    """Split a compound command into the simple commands the shell would run, raw text preserved.

    Recurses into every `$()` / backtick / process-substitution body as its own set of segments. When the
    quoting is unbalanced it also splits on every operator, which over-matches and so fails safe for a deny.
    """
    command = command.replace("\\\n", "")  # a backslash-newline joins lines
    scanned = _scan(command)
    if scanned is None:
        segments = _FALLBACK_OPS.split(command)
    else:
        segments = list(scanned[0])
        for body in scanned[1]:
            segments += _split(body)
    return [p for p in (_unparen(seg) for seg in segments) if p]


def _unparen(segment: str) -> str:
    """Drop subshell parentheses that are unbalanced within the segment, keeping `$(...)` text intact."""
    text = segment.strip()
    while text.startswith("(") and text.count("(") > text.count(")"):
        text = text[1:].lstrip()
    while text.endswith(")") and text.count(")") > text.count("("):
        text = text[:-1].rstrip()
    return text


def _words(sub: str) -> list[str]:
    """Whitespace-split `sub` outside quotes, escapes and substitutions, keeping each word's raw text."""
    words: list[str] = []
    current: list[str] = []
    quote = ""
    i = 0
    while i < len(sub):
        ch = sub[i]
        if ch == "\\" and quote != "'" and i + 1 < len(sub):
            current.append(sub[i : i + 2])
            i += 2
            continue
        if quote != "'":
            end = -1
            if sub.startswith(("$(", "<(", ">("), i) and not (quote and ch != "$"):
                end = _match_paren(sub, i + 2)
            elif ch == "`":
                end = _match_backtick(sub, i + 1)
            if end >= 0:
                current.append(sub[i : end + 1])
                i = end + 1
                continue
        if quote:
            if ch == quote:
                quote = ""
            current.append(ch)
        elif ch in "'\"":
            quote = ch
            current.append(ch)
        elif ch.isspace():
            if current:
                words.append("".join(current))
                current = []
        else:
            current.append(ch)
        i += 1
    if current:
        words.append("".join(current))
    return words


def _strip_wrappers(sub: str) -> str:
    tokens = _words(sub)
    while tokens:
        head = tokens[0]
        if _ASSIGN.match(head):
            tokens = tokens[1:]
        elif head in _WRAPPERS:
            tokens = tokens[1:]
            while tokens and (
                tokens[0].startswith("-")
                or _ASSIGN.match(tokens[0])
                or tokens[0].isdigit()
            ):
                unset = head == "env" and tokens[0] in {"-u", "--unset"}
                tokens = tokens[2:] if unset else tokens[1:]
        else:
            break
    if tokens and "/" in tokens[0]:
        tokens[0] = tokens[0].rsplit("/", 1)[-1]
    return " ".join(tokens)


def _rule_body(rule: str) -> str | None:
    if rule.startswith("Bash(") and rule.endswith(")"):
        return rule[5:-1]
    return None


def _glob_match(body: str, command: str) -> bool:
    bare_ok = body.endswith(" *") and "*" not in body[:-2]
    if bare_ok and command == body[:-2]:
        return True
    return (
        re.fullmatch(re.escape(body).replace(r"\*", ".*"), command, re.DOTALL)
        is not None
    )


def rule_matches(rule: str, command: str) -> bool:
    """True when a `Bash(...)` rule matches any part of a possibly compound command line."""
    body = _rule_body(rule)
    if body is None:
        return rule == "Bash"
    for sub in _split(command):
        if _glob_match(body, sub) or _glob_match(body, _strip_wrappers(sub)):
            return True
    return False


def verdict(permissions: dict, command: str) -> str:
    """The model's verdict for one command: deny, ask, allow or free (no rule matched)."""
    for kind in ("deny", "ask"):
        rules = permissions.get(kind)
        rules = rules if isinstance(rules, list) else []
        if any(isinstance(r, str) and rule_matches(r, command) for r in rules):
            return kind
    # The engine allows a compound command only when every segment is allowed (an allowed segment next to an
    # unmatched one still asks; measured with the real engine, see the corpus rows marked engine=refuse).
    allows = permissions.get("allow")
    allows = (
        [r for r in allows if isinstance(r, str)] if isinstance(allows, list) else []
    )
    segments = _split(command)
    if segments and all(any(rule_matches(r, sub) for r in allows) for sub in segments):
        return "allow"
    return "free"


def _matching(permissions: dict, kind: str, command: str) -> list[str]:
    rules = permissions.get(kind)
    rules = rules if isinstance(rules, list) else []
    return [r for r in rules if isinstance(r, str) and rule_matches(r, command)]


_WRAP_PREFIXES = (
    "",
    "HK=0 ",
    "env HK=0 ",
    "env -u FOO ",
    "command ",
    "exec ",
    "xargs ",
    "cd /x && ",
    "/usr/bin/",
    "FOO=1 ",
    "nice ",
)
_GLOBAL_OPTS = (
    "",
    "-C /x ",
    "-c a.b=c ",
    "--no-pager ",
    "-P ",
    "--git-dir=/x/.git ",
    "-C /x -c a.b=c ",
)
_ARGS = (
    "",
    " origin main",
    " --dry-run",
    " -u origin topic",
    " --force",
    " --delete origin topic",
    " --tags",
)


def push_matrix() -> list[str]:
    """Generated anchored push command lines; each must be denied."""
    lines = []
    for prefix, opts, args in itertools.product(_WRAP_PREFIXES, _GLOBAL_OPTS, _ARGS):
        lines.append(f"{prefix}git {opts}push{args}")
    return lines


def unanchored_deny_errors(label: str, permissions: dict) -> list[str]:
    """A Bash deny that opens with `*` and names push matches every read-only command containing the word."""
    errors = []
    deny = permissions.get("deny")
    for index, rule in enumerate(deny if isinstance(deny, list) else []):
        body = _rule_body(rule) if isinstance(rule, str) else None
        if body and body.startswith("*") and re.search(r"\bpush\b", body):
            errors.append(
                f"claude-permission-corpus: {label}: permissions.deny[{index}] {rule!r} opens with `*`, so it "
                "also blocks read-only commands such as `gh run list --event push`; anchor it on the command "
                f"(`git push`, `git -* push *`); fix with `${{EDITOR:-vi}} {label}`"
            )
    return errors


def classification_errors(
    label: str, settings: dict, check: str = "claude-permission-corpus"
) -> list[str]:
    """In auto mode even an allowed shell command must reach the classifier (D185)."""
    auto = settings.get("autoMode")
    if isinstance(auto, dict) and auto.get("classifyAllShell") is True:
        return []
    return [f"{check}: {label}: autoMode.classifyAllShell must be true (D185)"]


def permission_list_errors(
    label: str, permissions: dict, check: str = "claude-permission-corpus"
) -> list[str]:
    """Validate the rule lists and reject retired gh asks even without a matching corpus row."""
    errors = []
    for kind in ("allow", "ask", "deny"):
        if kind not in permissions:
            continue
        rules = permissions[kind]
        if not isinstance(rules, list):
            errors.append(
                f"{check}: {label}: permissions.{kind} must be a list of strings"
            )
            continue
        bad = [r for r in rules if not isinstance(r, str) or not r.strip()]
        if bad:
            errors.append(
                f"{check}: {label}: permissions.{kind} holds {len(bad)} entr"
                f"{'y' if len(bad) == 1 else 'ies'} that are not non-empty strings"
            )
        seen: set[str] = set()
        for rule in (r for r in rules if isinstance(r, str)):
            if rule in seen:
                errors.append(
                    f"{check}: {label}: permissions.{kind} repeats {rule!r}; keep one copy"
                )
            seen.add(rule)
        if kind == "ask" and any(re.match(r"Bash\(gh(?:\s|:|\))", r) for r in seen):
            errors.append(
                f"{check}: {label}: permissions.ask contains a retired gh rule (D185)"
            )
    return errors


def corpus_errors(label: str, permissions: dict, corpus: dict) -> list[str]:
    """Every corpus row gets its recorded verdict and every generated push form is denied."""
    errors = permission_list_errors(label, permissions)
    errors.extend(unanchored_deny_errors(label, permissions))
    fix = f"fix with `${{EDITOR:-vi}} {label}` or {CORPUS_PATH}"
    rows = corpus.get("commands")
    if not isinstance(rows, list) or not rows:
        return [
            f"claude-permission-corpus: {CORPUS_PATH}: `commands` is missing or empty"
        ]
    seen: set[str] = set()
    for index, row in enumerate(rows):
        command = row.get("command") if isinstance(row, dict) else None
        if isinstance(command, str):
            if command in seen:
                errors.append(
                    f"claude-permission-corpus: commands[{index}] repeats `{command}`; the probe keys results by command"
                )
            seen.add(command)
        expected = row.get("verdict") if isinstance(row, dict) else None
        if (
            not isinstance(command, str)
            or not isinstance(expected, str)
            or expected not in VERDICTS
        ):
            errors.append(
                f"claude-permission-corpus: commands[{index}] needs a string command and verdict in {sorted(VERDICTS)}"
            )
            continue
        got = verdict(permissions, command)
        # Older free samples permit a matching allow. A gh API sample marked free
        # must stay unmatched, even for a live rule added outside the managed list.
        if (
            expected == "free"
            and got == "allow"
            and not row.get("engine")
            and not command.startswith("gh api ")
        ):
            continue
        if got != expected:
            culprit = ""
            if got in {"deny", "ask"}:
                culprit = f" (matched by {_matching(permissions, got, command)[0]!r})"
            errors.append(
                f"claude-permission-corpus: {label}: `{command}` should be {expected} but is {got}{culprit}; {fix}"
            )
    for command in push_matrix():
        got = verdict(permissions, command)
        if got != "deny":
            errors.append(
                f"claude-permission-corpus: {label}: push form `{command}` is {got}, not denied; add an anchored "
                f"deny; {fix}"
            )
    return errors


def known_gaps(corpus: dict) -> list[dict]:
    gaps = corpus.get("known_gaps")
    return [g for g in gaps if isinstance(g, dict)] if isinstance(gaps, list) else []


def known_gap_errors(label: str, permissions: dict, corpus: dict) -> list[str]:
    """Known gaps document accepted limits; the recorded verdict must stay true, so a change is noticed."""
    errors = []
    for gap in known_gaps(corpus):
        command, expected = gap.get("command"), gap.get("verdict")
        if (
            not isinstance(command, str)
            or not isinstance(expected, str)
            or expected not in VERDICTS
        ):
            errors.append(
                "claude-permission-corpus: a known_gaps row needs a string command and verdict"
            )
            continue
        got = verdict(permissions, command)
        if got != expected and not (expected == "free" and got == "allow"):
            errors.append(
                f"claude-permission-corpus: {label}: known gap `{command}` is now {got} (recorded {expected}); "
                f"update known_gaps in {CORPUS_PATH}"
            )
    return errors


# The only agent publish paths (D93): every target's live settings must allow them outright.
SANCTIONED_ALLOWS = ("Bash(~/.local/bin/dotfiles-sanctioned *)",)
# Representative argument forms; each must receive an effective allow verdict under the live rules.
SANCTIONED_SAMPLES = (
    "~/.local/bin/dotfiles-sanctioned --slot pr:ship --body-file /tmp/body.md",
    "~/.local/bin/dotfiles-sanctioned pr:ship --title t --body-file /tmp/body.md",
    "~/.local/bin/dotfiles-sanctioned proof:publish --worktree /w --branch g17-proof",
    "~/.local/bin/dotfiles-sanctioned release:tag --repo shipkit --tag v1.0.0",
    "~/.local/bin/dotfiles-sanctioned gh:dispatch --workflow ci.yml",
    "~/.local/bin/dotfiles-sanctioned gh:reply --pr 5 --comment-id 9 --body-file /tmp/reply.md",
    "~/.local/bin/dotfiles-sanctioned gh:reply --issue 5 --body-file /tmp/reply.md",
    "~/.local/bin/dotfiles-sanctioned agents:launch fix-flake",
    "~/.local/bin/dotfiles-sanctioned pr:reship /w",
    "~/.local/bin/dotfiles-sanctioned container:project-up knowledge-base-v2",
    "~/.local/bin/dotfiles-sanctioned container:project-lead-tab knowledge-base-v2 --name kb-lead --space 1",
)

# Retired prompt-free forms: a live allow that still admits one resolves sanctioned tasks from the caller worktree.
RETIRED_SAMPLES = (
    "mise run pr:ship --title t",
    "mise run pr:finish --pr 1",
    "mise run proof:publish --worktree /w",
    "mise run release:tag --repo r --tag v1",
    "mise run gh:dispatch --workflow ci.yml",
    "mise run gh:reply --issue 5 --body-file /tmp/reply.md",
    "mise run gate:slot -- mise run pr:ship --title t",
    "mise run agents:launch fix-flake",
    "mise run pr:reship /w",
    "mise run container:project-up knowledge-base-v2",
    "mise run container:project-lead-tab knowledge-base-v2",
)


def live_drift_errors(
    live_label: str, live: dict, managed: dict, corpus: dict | None = None
) -> list[str]:
    """The live settings file must carry every managed permission rule (deny beats allow, so a stale deny hurts).

    With `corpus`, every corpus row (the whole read-only allow set, not only the publish samples), the generated
    push forms and the known gaps are re-evaluated against the live rules too.
    """
    errors = []
    found = live.get("permissions")
    live_perm: dict = found if isinstance(found, dict) else {}
    errors.extend(
        permission_list_errors(live_label, live_perm, "claude-permission-drift")
    )
    for kind in ("deny", "ask", "allow"):
        have = live_perm.get(kind)
        have = (
            {r for r in have if isinstance(r, str)} if isinstance(have, list) else set()
        )
        for rule in managed.get(kind, []):
            if rule not in have:
                errors.append(
                    f"claude-permission-corpus: {live_label}: permissions.{kind} lacks managed rule {rule!r}; "
                    "apply the managed settings on this host (`mise dotfiles apply`)"
                )
    errors.extend(
        f"claude-permission-drift: {live_label}: the sanctioned publish `{sample}` is not effectively "
        f"allowed (verdict {verdict(live_perm, sample)!r}; a missing allow or an overriding ask or deny). "
        "Apply the managed settings on this host (`mise dotfiles apply`)"
        for sample in SANCTIONED_SAMPLES
        if verdict(live_perm, sample) != "allow"
    )
    errors.extend(
        f"claude-permission-drift: {live_label}: the retired publish form `{sample}` is still allowed; remove the "
        "legacy per-task allow (or override it with ask or deny) so the launcher is the only prompt-free path. "
        "Apply the managed settings on this host (`mise dotfiles apply`)"
        for sample in RETIRED_SAMPLES
        if verdict(live_perm, sample) == "allow"
    )
    errors.extend(unanchored_deny_errors(live_label, live_perm))
    if corpus is not None:
        errors.extend(corpus_errors(live_label, live_perm, corpus))
        errors.extend(known_gap_errors(live_label, live_perm, corpus))
    return errors


def load_corpus(repo_root: Path) -> dict:
    return json.loads((repo_root / CORPUS_PATH).read_text(encoding="utf-8"))
