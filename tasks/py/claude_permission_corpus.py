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

The model follows what `claude -p` was observed to do (`tasks/doctor/claude-permission-probe` re-checks it
against the real engine): compound commands split on `&&`, `||`, `;`, `|`, `&` and newlines; each part is matched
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

_SPLIT = re.compile(r"\s*(?:&&|\|\||;|\||&|\n)\s*")
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=\S*$")
_WRAPPERS = frozenset(
    {"command", "env", "exec", "nice", "time", "timeout", "nohup", "xargs"}
)


def _split(command: str) -> list[str]:
    parts = (p.strip().strip("()").strip() for p in _SPLIT.split(command))
    return [p for p in parts if p]


def _strip_wrappers(sub: str) -> str:
    tokens = sub.split()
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


def corpus_errors(label: str, permissions: dict, corpus: dict) -> list[str]:
    """Every corpus row gets its recorded verdict and every generated push form is denied."""
    errors = unanchored_deny_errors(label, permissions)
    fix = f"fix with `${{EDITOR:-vi}} {label}` or {CORPUS_PATH}"
    rows = corpus.get("commands")
    if not isinstance(rows, list) or not rows:
        return [
            f"claude-permission-corpus: {CORPUS_PATH}: `commands` is missing or empty"
        ]
    for index, row in enumerate(rows):
        command = row.get("command") if isinstance(row, dict) else None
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
        if expected == "free" and got in {"allow", "free"} and not row.get("engine"):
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
SANCTIONED_ALLOWS = (
    "Bash(mise run pr:ship *)",
    "Bash(mise run proof:publish *)",
    "Bash(mise run release:tag *)",
)


def live_drift_errors(live_label: str, live: dict, managed: dict) -> list[str]:
    """The live settings file must carry every managed permission rule (deny beats allow, so a stale deny hurts)."""
    errors = []
    found = live.get("permissions")
    live_perm: dict = found if isinstance(found, dict) else {}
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
    allowed = live_perm.get("allow")
    allowed = (
        {r for r in allowed if isinstance(r, str)}
        if isinstance(allowed, list)
        else set()
    )
    errors.extend(
        f"claude-permission-drift: {live_label}: lacks sanctioned allow {rule!r}; without it every "
        "publish asks the owner to approve it. Apply the managed settings on this host (`mise dotfiles apply`)"
        for rule in SANCTIONED_ALLOWS
        if rule not in allowed
    )
    errors.extend(unanchored_deny_errors(live_label, live_perm))
    return errors


def load_corpus(repo_root: Path) -> dict:
    return json.loads((repo_root / CORPUS_PATH).read_text(encoding="utf-8"))
