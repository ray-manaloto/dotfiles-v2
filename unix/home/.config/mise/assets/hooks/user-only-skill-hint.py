"""Non-blocking Claude Code UserPromptSubmit hint: name user-only skills buried in a prompt.

A slash command for a `disable-model-invocation` skill (for example `/mattpocock-skills:retro`)
only runs when it leads the prompt the user typed. Inside a `/verify ...` list or a pasted
paragraph it arrives as plain text; the Skill tool then refuses it and the agent finds out only
at the end of the work. This hook spots such commands after the first word and tells the agent,
up front, to hand them back to the owner as standalone lines.

It only ever adds context: it never blocks, and it prints `{}` and exits 0 on any error.
Stdlib-only and Python 3.9 compatible (it may run under /usr/bin/python3).
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterable
from pathlib import Path

# Bundled Claude Code commands that only the user can start (not in any plugin cache).
BUNDLED_USER_ONLY = frozenset({"ship", "ship-local", "steward"})
MAX_PROMPT = 100_000
MAX_SKILL_BYTES = 8_192
# A slash command: start of prompt or whitespace/opening punctuation before, then
# `name` or `plugin:name`, then whitespace, closing punctuation or end.
COMMAND_RE = re.compile(
    # Each name part ends on a word character, so sentence punctuation (`/ship.`) is not swallowed.
    r"(?:(?<=^)|(?<=[\s(\[\"'`]))/([A-Za-z0-9](?:[\w.-]*\w)?(?::\w(?:[\w.-]*\w)?)?)"
    r"(?=$|[\s)\]\"'`,.;:!?])"
)
FRONTMATTER_FLAG_RE = re.compile(r"^disable-model-invocation:\s*true\s*$", re.MULTILINE)


def _is_user_only(skill_md: Path) -> bool:
    try:
        with skill_md.open(encoding="utf-8", errors="replace") as fh:
            head = fh.read(MAX_SKILL_BYTES)
    except OSError:
        return False
    if not head.startswith("---"):
        return False
    end = head.find("\n---", 3)
    frontmatter = head[3:end] if end != -1 else head
    return bool(FRONTMATTER_FLAG_RE.search(frontmatter))


def _plugin_install_paths(home: Path, plugin: str) -> list[Path]:
    try:
        data = json.loads(
            (home / ".claude/plugins/installed_plugins.json").read_text(
                encoding="utf-8"
            )
        )
    except (OSError, ValueError):
        return []
    plugins = data.get("plugins", {}) if isinstance(data, dict) else {}
    paths: list[Path] = []
    if not isinstance(plugins, dict):
        return paths
    for key, installs in plugins.items():
        if not isinstance(key, str) or key.split("@", 1)[0] != plugin:
            continue
        for rec in installs if isinstance(installs, list) else []:
            p = rec.get("installPath") if isinstance(rec, dict) else None
            if isinstance(p, str) and p and Path(p) not in paths:
                paths.append(Path(p))
    return paths


def _skill_files(home: Path, cwd: Path | None, name: str) -> Iterable[Path]:
    if ":" in name:
        plugin, skill = name.split(":", 1)
        for root in _plugin_install_paths(home, plugin):
            skills = root / "skills"
            if skills.is_dir():
                # Skills may be nested in category folders (skills/engineering/retro/).
                yield from skills.glob(f"**/{skill}/SKILL.md")
        return
    yield home / ".claude/skills" / name / "SKILL.md"
    if cwd is not None:
        yield cwd / ".claude/skills" / name / "SKILL.md"


def user_only_commands(prompt: str, home: Path, cwd: Path | None) -> list[str]:
    """Return the user-only slash commands in `prompt` that are not its leading word."""
    text = prompt[:MAX_PROMPT]
    found: list[str] = []
    cache: dict[str, bool] = {}
    lead = len(text) - len(text.lstrip())
    for m in COMMAND_RE.finditer(text):
        if m.start() == lead:
            continue  # the leading command is the one Claude Code actually runs
        name = m.group(1)
        if name in found:
            continue
        if name not in cache:
            cache[name] = name in BUNDLED_USER_ONLY or any(
                _is_user_only(p) for p in _skill_files(home, cwd, name) if p.is_file()
            )
        if cache[name]:
            found.append(name)
    return found


def render(names: list[str]) -> str:
    cmds = ", ".join(f"`/{n}`" for n in names)
    return (
        f"[user-only-skill-hint] This prompt contains user-only command(s) that will not run "
        f"from inside it: {cmds}. Only the user can start them. In your first reply, tell the "
        f"owner to send each one as its own message (for example `/{names[0]}` on a line by "
        f"itself), then do the rest of the request; leave those commands to the owner."
    )


def main() -> int:
    try:
        data = json.loads(sys.stdin.read() or "{}")
        prompt = data.get("prompt") if isinstance(data, dict) else None
        if not isinstance(prompt, str) or "/" not in prompt:
            sys.stdout.write("{}\n")
            return 0
        cwd_raw = data.get("cwd")
        cwd = Path(cwd_raw) if isinstance(cwd_raw, str) and cwd_raw else None
        names = user_only_commands(prompt, Path(os.path.expanduser("~")), cwd)
        if not names:
            sys.stdout.write("{}\n")
            return 0
        sys.stdout.write(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "UserPromptSubmit",
                        "additionalContext": render(names),
                    }
                }
            )
        )
    except Exception:  # a hint hook must never break the prompt
        sys.stdout.write("{}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
