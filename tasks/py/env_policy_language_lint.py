"""Flag agent-doc policy keyed to the environment an agent runs in (D103, built on D46).

An agent's environment (Mac host, pc, a container, the Tart VM) never changes which rule,
privilege, workflow, tool or review policy applies: containers and VMs exist for reproducible
environments only. Technical differences stay as mechanisms (a GitHub App lease, userspace
Tailscale, no Docker on the VM) with one owner and one check, worded without "host" or
"guest" as the reason a rule applies.

The check reads agent-facing text (AGENTS.md, CLAUDE.md, skills, review standards and docs)
and fails on these shapes:

- `host-only`, `guest-only`, `host-side`, `guest-side` as a qualifier;
- `in the guest` / `in a guest` followed by must, never, cannot or do not;
- `guest(s)` followed by must, never, cannot, may not, stops at, has no or have no;
- `off guests`, `keep ... off guests`;
- `on the Mac host` / `on the bare host` followed by a rule verb, and `never run ... on the host`;
- `containers`, `VM` or `pc` as the subject of must, never or cannot;
- a bold or list label that names an environment (`Guests ...:`, `macOS host:`) as the branch of a rule.

A regex lint is a ratchet, not a proof: it catches the common imperative shapes and the CI canary
keeps each one honest. Allow a reviewed mechanism with `env-policy: ok <reason>` on the line, or in an HTML comment
alone on the line directly above it (the reason is required). The decisions log quotes owners
verbatim and is not scanned.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

GLOBS = (
    "AGENTS.md",
    "CLAUDE.md",
    "unix/home/.agents/AGENTS.md",
    "unix/home/.agents/review-standards.md",
    "unix/home/.agents/skills/*/SKILL.md",
    "unix/home/.agents/skills/*/references/*.md",
    "unix/home/.claude/CLAUDE.md",
    "unix/home/.config/opencode/AGENTS.md",
    "unix/home/.gemini/config/rules/*.md",
    "docs/*.md",
    "docs/shipping/*.md",
)
SKIP = frozenset({"docs/decisions/decisions-log.md", "docs/test-inventory.md"})
ALLOW = re.compile(r"env-policy:\s*ok\s+\S.{7,}")
ALLOW_ABOVE = re.compile(r"^<!--\s*env-policy:\s*ok\s+\S.{7,}-->$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
VERB = (
    r"(?:must|mustn't|never|cannot|can't|may not|do not|don't|stops? at|has no|have no"
    r"|should not|not allowed|does not|doesn't|may only)"
)
SUBJ = r"(?:guests?|containers?|vms?|pc)"
HOST = r"(?:(?:bare|mac(?:os)?) hosts?|hosts?|mac)"
TICK = r"`?"
RULES = (
    ("qualifier", re.compile(r"\b(?:host|guest)[- ](?:only|side)\b", re.I)),
    ("only-on-env", re.compile(rf"\bon (?:the )?(?:{SUBJ}|{HOST}) only\b", re.I)),
    (
        "in-the-env",
        re.compile(
            rf"\b(?:in|inside|on|from) (?:the |a |each |every )?(?:{SUBJ}|{HOST})\b"
            rf"[^.\n]{{0,80}}\b{VERB}\b",
            re.I,
        ),
    ),
    (
        "env-verb",
        re.compile(
            rf"\b(?:{SUBJ}|{HOST})(?: agents?)?(?: and {SUBJ})?\s+{VERB}\b"
            rf"|\b{TICK}pc{TICK}\s+(?:must|never|cannot|may not|should not)\b",
            re.I,
        ),
    ),
    (
        "only-env",
        re.compile(
            rf"\bonly (?:the )?(?:{SUBJ}|{HOST})\b[^.\n]{{0,20}}\b(?:may|can|runs?|merges?)\b",
            re.I,
        ),
    ),
    ("off-env", re.compile(r"\boff (?:the )?guests?\b", re.I)),
    (
        "never-on-env",
        re.compile(
            rf"\b(?:never|do not|don't) (?:run|use|merge|push|edit|commit)\b[^.\n]{{0,60}}\b(?:on|in|inside|from) (?:the |a )?(?:{HOST}|{SUBJ})\b"
            r"|\bnever [^.\n]{0,40}\bon (?:the |a )?guests?\b",
            re.I,
        ),
    ),
    (
        "env-branch-label",
        re.compile(
            r"^\s*(?:[-*]|\d+\.)?\s*\*\*(?:guests?|hosts?|containers?|vms?|pc|(?:macos|mac|bare) hosts?)\b[^*]*\*\*:?",
            re.I,
        ),
    ),
)


def scan(path: Path, rel: str) -> list[str]:
    out: list[str] = []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    fence = ""
    for no, line in enumerate(lines, 1):
        opened = FENCE.match(line)
        if opened:
            marker = opened.group(1)
            if not fence:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = ""
            continue
        if fence:
            continue
        above = lines[no - 2].strip() if no > 1 else ""
        if ALLOW.search(line) or ALLOW_ABOVE.match(above):
            continue
        for name, rx in RULES:
            if rx.search(line):
                out.append(
                    f"env-policy-language: {rel}:{no}: {name}: {line.strip()[:140]}"
                )
                break
    return out


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path.cwd()
    seen: set[Path] = set()
    problems: list[str] = []
    for pattern in GLOBS:
        for path in sorted(root.glob(pattern)):
            rel = path.relative_to(root).as_posix()
            if path in seen or rel in SKIP or not path.is_file():
                continue
            seen.add(path)
            problems += scan(path, rel)
    for problem in problems:
        sys.stdout.write(problem + "\n")
    if problems:
        sys.stdout.write(
            "env-policy-language: state a rule once for every environment; keep a real technical "
            "difference as a mechanism and mark it `env-policy: ok <reason>` (D103).\n"
        )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
