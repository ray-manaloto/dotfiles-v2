"""Does the plan compare existing solutions, as far as this change needs it? (#1292, D184)

Reads the plan and the diff against the merge base, prints one JSON object and exits 0 (fine), 1 (refused) or
2 (cannot judge, which callers also refuse). Any other output means the check itself broke. No network, no model.
It judges form and minimum only; whether the research is good is for whoever reads the plan.
Runs on the system Python 3.9 inside the edit hook, so standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

VERSION = 1
SETTINGS_FILE = "existing-solutions.json"
# Used when the base commit has no settings file, and for a key the file leaves out. In a pattern `*` also matches `/`.
BUILT_IN: dict[str, Any] = {
    "version": VERSION,
    "line_limit": 50,
    "plans_since": "",
    "excluded": [
        "*.md",
        "*.txt",
        "*.lock",
        "docs/*",
        "*/docs/*",
        "tests/*",
        "*/tests/*",
        "*/fixtures/*",
        "*/generated/*",
    ],
    "scripts": [
        "*.py",
        "*.sh",
        "*.bash",
        "*.js",
        "*.mjs",
        "*.ts",
        "scripts/*",
        "*.service",
        "*.timer",
    ],
    "tooling": [
        ".github/workflows/*",
        "*Dockerfile*",
        "*mise*.toml",
        "*hk.pkl",
        "*pitchfork*.toml",
        "*compose*.y*ml",
        "*hooks*.json",
    ],
}
HEADING = "Existing solutions"
FULL = {
    1: "Own tools",
    2: "Ready-made solutions",
    3: "Owner requests and earlier work",
    4: "Verdict",
    5: "Left to build",
}
SHORT = ("Small change", "Owner requests", "Release notes", "Earlier work")
SKELETON = {
    "short": f"## {HEADING}\n\n" + "\n".join(f"- {name}: ..." for name in SHORT),
    "full": f"""## {HEADING}

1. Own tools (what mise, hk and the tools involved can already do; version in use, page or release note read): ...
2. Ready-made solutions (at least two links, or "Searched" and what was searched): ...
3. Owner requests and earlier work
   - Owner requests: ...
   - Earlier work: ...
4. Verdict ("taken" or "not taken" for each one, and why): ...
5. Left to build: ...""",
}

# A job, task, hook step or service that starts inside an existing file. These are the formats of GitHub, mise and hk.
DEFINITIONS = (
    ("*.github/workflows/*", re.compile(r"\s+(runs-on:|uses:\s*\S+\.ya?ml\b)")),
    ("*compose*.y*ml", re.compile(r"\s+(image|build):")),
    ("*hooks*.json", re.compile(r'.*"command"\s*:')),
    (
        "*.toml",
        re.compile(
            r"\s*\[+(tasks|hooks|daemons|bootstrap\.[\w.]*(services|units|agents|hooks|compose))"
            r'\.("[^"]*"|[^.\]"]+)\]'
            r'|\s*(\[hook "|(enter|leave|cd|preinstall|postinstall)\s*=)'
        ),
    ),
    (
        "*.pkl",
        re.compile(
            r"((?!//).)*\bnew\s+(Step|Group)\b"
            r'|\s*\["[^"]+"\]\s*(\{|=\s*\(|=\s*(?!true\b|false\b|null\b)[A-Za-z_]\w*(\.|\s*$))'
        ),
    ),
)
# The hints of the printed form. They hold the very words that an answer is searched for.
HINTS = re.compile(
    "|".join(
        r"\s+".join([re.escape(word) for word in hint.split()])
        for hint in re.findall(r"\(.*?\)", SKELETON["full"])
    )
)
LINK = re.compile(r"https?://[^\s)>\]`]+")
VERSION_NUMBER = re.compile(r"\d+\.\d+")
SEARCHED = re.compile(r"\bsearched\b[^\w\n]*\w+", re.IGNORECASE)
REFERENCE = re.compile(r"#\d+|\bD\d+\b|\bwt/\w|\b[0-9a-f]{9,40}\b|https?://")
VERDICT = re.compile(r"\b(taken?|adopt\w*|reject\w*)\b", re.IGNORECASE)
NOT_APPLICABLE = re.compile(r"\bnot applicable\b|\bn/a\b", re.IGNORECASE)
OWN_SCRIPT = re.compile(
    r"\bown\s+(script|code|tool|check|hook|job|task)\b", re.IGNORECASE
)
PLACEHOLDER = re.compile(r"(^|:)\W*(TODO|TBD)\b|:\s*\.\.\.\s*$", re.MULTILINE)


class Unjudgeable(Exception):
    """The input cannot be read, so there is no verdict. Not a bug in this program."""


def new_change(path: str, new: bool = False, executable: bool = False) -> dict:
    """One file of a diff. `was` is its old path if it moved, `chmod` that it became executable."""
    return {
        "path": path,
        "was": "",
        "new": new,
        "executable": executable,
        "chmod": False,
        "link": False,
        "added": [],
        "removed": [],
        "whole": [],
    }


def matches(path: str, patterns: list[str]) -> bool:
    return any(fnmatchcase(path, pattern) for pattern in patterns)


def read_settings(text: str) -> dict[str, Any]:
    # What stands here for a byte that isn't UTF-8, read from a file or from git.
    if re.search("[\ufffd\udc80-\udcff]", text):
        raise Unjudgeable(f"{SETTINGS_FILE} is not valid UTF-8")
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise Unjudgeable(f"{SETTINGS_FILE} is not valid JSON") from exc
    if not isinstance(data, dict):
        raise Unjudgeable(f"{SETTINGS_FILE} must be an object")
    data.pop("$schema", None)
    if unknown := sorted(set(data) - set(BUILT_IN)):
        raise Unjudgeable(f"{SETTINGS_FILE} has an unknown key: {', '.join(unknown)}")
    if data.get("version") != VERSION:
        raise Unjudgeable(f"{SETTINGS_FILE} needs version {VERSION}")
    for key, value in data.items():
        sample = BUILT_IN[key]
        if type(value) is not type(sample) or (
            isinstance(value, list) and not all(isinstance(v, str) for v in value)
        ):
            raise Unjudgeable(f"{SETTINGS_FILE}: wrong type for {key}")
    since = data.get("plans_since", "")
    if data.get("line_limit", 0) < 0 or not re.fullmatch(
        r"(\d{4}-(0\d|1[0-2])-[0-3]\d)?", since
    ):
        raise Unjudgeable(f"{SETTINGS_FILE}: bad line_limit or plans_since")
    return {**BUILT_IN, **data}


def parse_diff(text: str) -> list[dict]:
    """Files of a `git diff` text. Hunk lengths are counted, so a content line can't pass for a header."""
    changes: list[dict] = []
    change = new_change("")
    old_left = new_left = 0
    for line in text.removesuffix("\n").split("\n") if text else []:
        if old_left > 0 or new_left > 0:
            mark = line[:1]
            if mark == "+":
                change["added"].append(line[1:])
                new_left -= 1
            elif mark == "-":
                change["removed"].append(line[1:])
                old_left -= 1
            elif mark != "\\":
                old_left -= 1
                new_left -= 1
        elif line.startswith("diff --git "):
            names = line[len("diff --git ") :]
            # Both halves name the same file here; a rename corrects it below.
            change = new_change(names[: (len(names) - 1) // 2].strip('"')[2:])
            changes.append(change)
        elif line.startswith("rename from "):
            change["was"] = line[len("rename from ") :].strip('"')
        elif line.startswith("rename to "):
            change["path"] = line[len("rename to ") :].strip('"')
        elif line.startswith(("index ", "new file mode ", "new mode ")):
            mode = line.rsplit(" ", 1)[-1]
            if line.startswith("new file mode "):
                change["new"] = True
            if mode == "100755":
                change["executable"] = True
                change["chmod"] = line.startswith("new mode ")
            elif mode in ("120000", "160000"):  # a link, or another repository
                change["link"] = True
        elif hunk := re.match(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line):
            old_left, new_left = (int(n) if n else 1 for n in hunk.groups())
    if old_left > 0 or new_left > 0:
        raise Unjudgeable("the diff ends in the middle of a change")
    return changes


def git(
    repo: Path, *args: str, stdin: str = "", env: dict[str, str] | None = None
) -> str | None:
    """Output of a git command, or None when git refuses it."""
    done = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotepath=off", *args],
        input=stdin.encode("utf-8", "surrogateescape"),
        capture_output=True,
        env=env,
        check=False,
    )
    return None if done.returncode else done.stdout.decode("utf-8", "surrogateescape")


def is_ancestor(repo: Path, older: str, newer: str) -> bool:
    return git(repo, "merge-base", "--is-ancestor", older, newer) is not None


def merge_base(repo: Path, wanted: str) -> str:
    for ref in [wanted] if wanted else ["origin/HEAD", "origin/main", "origin/master"]:
        base = git(repo, "merge-base", "HEAD", ref)
        if base:
            # While a merge of main is being committed, main's own changes are not this branch's work.
            merging = git(repo, "merge-base", "MERGE_HEAD", ref)
            if merging and is_ancestor(repo, base.strip(), merging.strip()):
                base = merging
            return base.strip()
    raise Unjudgeable("found no main branch to compare with")


def layer_base(repo: Path) -> str:
    """Where a branch in a stack left the layer below, or "". Git keeps that layer as the branch's upstream."""
    branch = git(repo, "symbolic-ref", "-q", "--short", "HEAD") or ""
    below = (git(repo, "rev-parse", "--abbrev-ref", "@{upstream}") or "").strip()
    if not below.startswith("origin/wt/") or below == f"origin/{branch.strip()}":
        return ""
    return merge_base(repo, below)


def branch_changes(
    repo: Path, base: str, staged: bool, limits: dict[str, Any]
) -> list[dict]:
    names: list[str] = []
    if not staged:
        listed = git(repo, "ls-files", "--others", "--exclude-standard", "-z")
        if listed is None:
            raise Unjudgeable("git could not list the new files")
        known = [*limits["scripts"], *limits["tooling"]]
        names = [
            name
            for name in listed.split("\0")
            # A name that ends in a slash is another repository inside this one.
            if name
            and not name.endswith("/")
            and (matches(name, known) or is_executable(repo / name))
        ]
    changes = changes_since(repo, base, staged, names)
    if below := layer_base(repo):
        # Own work differs from main and from the layer below. The smaller difference is this branch's part.
        layer = {c["path"]: c for c in changes_since(repo, below, staged, names)}
        changes = [
            min(layer[change["path"]], change, key=lambda c: len(c["added"]))
            for change in changes
            if change["path"] in layer
        ]
    return changes


def changes_since(repo: Path, base: str, staged: bool, names: list[str]) -> list[dict]:
    """What differs from `base`, with the untracked files in `names`."""
    diff = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "-aU0"]
    diff += ["--src-prefix=a/", "--dst-prefix=b/", *(["--cached"] if staged else [])]
    with index_with(repo, names) as env:
        text = git(repo, *diff, "-M", base, "--", env=env)
        changes = parse_diff(text or "")
        whole = text
        if any(change["was"] for change in changes):
            whole = git(repo, *diff, "--no-renames", base, "--", env=env)
    if text is None or whole is None:
        raise Unjudgeable("git could not show the diff")
    unmoved = {change["path"]: change for change in parse_diff(whole)}
    for change in changes:
        if change["was"]:
            # Git shows neither the mode nor the lines of a file that only moved. Without the move it shows both.
            here = unmoved.get(change["path"], change)
            change.update(executable=here["executable"], link=here["link"])
            change["whole"] = here["added"]
    return changes


@contextmanager
def index_with(repo: Path, names: list[str]) -> Generator[dict[str, str] | None]:
    """A copy of the index that knows these untracked files too, so git recognises a moved one."""
    if not names:
        yield None
        return
    index = git(repo, "rev-parse", "--git-path", "index")
    if index is None:
        raise Unjudgeable("git could not find its index")
    with tempfile.TemporaryDirectory() as scratch:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index")}
        try:
            shutil.copyfile(repo / index.rstrip("\n"), env["GIT_INDEX_FILE"])
        except OSError as exc:
            raise Unjudgeable("git's index cannot be copied") from exc
        add = ["--literal-pathspecs", "add", "--intent-to-add"]
        add += ["--pathspec-from-file=-", "--pathspec-file-nul"]
        if git(repo, *add, stdin="\0".join(names), env=env) is None:
            raise Unjudgeable("git could not take in the new files")
        yield env


def is_executable(path: Path) -> bool:
    """A regular file with the x bit. Not a folder, nor a link to one."""
    try:
        mode = path.lstat().st_mode
    except OSError:
        return False
    return stat.S_ISREG(mode) and bool(mode & 0o100)


def judge_need(
    changes: list[dict], targets: list[dict], limits: dict[str, Any]
) -> tuple[str, str, bool]:
    """`none`, `short` or `full`, why, and whether something new begins. A target is a file that an edit is about to touch."""
    total = 0
    tooling = ""
    for change in [*changes, *targets]:
        path = change["path"]
        if change["link"] or matches(path, limits["excluded"]):
            continue
        script = matches(path, limits["scripts"])
        added = change["added"]
        new = change["new"] or (change["chmod"] and not script)
        if was := change["was"]:
            # It moved. If its old place or name didn't count as a script, nobody has judged it yet.
            ran = change["executable"] and not change["chmod"]
            known = matches(was, limits["scripts"]) or ran
            excluded = matches(was, limits["excluded"])
            new = not known or excluded
            if excluded or not (known or matches(was, limits["tooling"])):
                added = change["whole"] or added
        if new and (script or change["executable"]):
            return "full", f"{path} is a new script", True
        if not (script or change["executable"] or matches(path, limits["tooling"])):
            continue
        for pattern, definition in DEFINITIONS:
            if fnmatchcase(path, pattern):
                before = sum(1 for line in change["removed"] if definition.match(line))
                after = sum(1 for line in added if definition.match(line))
                if after > before:
                    return "full", f"{path} gets a new job, task, step or service", True
        tooling = path
        total += len(added)
    if total > limits["line_limit"]:
        limit = limits["line_limit"]
        return "full", f"{total} added lines of tooling, the limit is {limit}", False
    if tooling:
        return "short", f"{tooling} is tooling, {total} added lines so far", False
    return "none", "no tooling is changed", False


def section_of(plan: str) -> str | None:
    """Text under the heading, without comments and fenced blocks. None when there is no such heading."""
    lines: list[str] = []
    found = inside = False
    fence = ""
    for line in re.sub(r"<!--.*?-->", "", plan, flags=re.DOTALL).splitlines():
        mark = re.match(r" {0,3}(`{3,}|~{3,})", line)
        if mark and (not fence or mark[1].startswith(fence)):
            fence = "" if fence else mark[1]
            continue
        if fence:
            continue
        if re.match(r"#{1,2}\s", line):
            inside = line.lstrip("#").strip().casefold() == HEADING.casefold()
            if inside and found:
                raise Unjudgeable(f"the plan has the heading '## {HEADING}' twice")
            found = found or inside
        elif inside:
            lines.append(line)
    return "\n".join(lines) if found else None


def labelled(text: str, name: str) -> str | None:
    """What follows `name:` up to the next bullet or label."""
    found = re.search(
        rf"^[ \t]*(?:[-*]\s+)?\**{name}\**:\**[ \t]*(.*(?:\n(?![ \t]*(?:[-*]\s|\**(?:{'|'.join(SHORT)})\**:)).+)*)",
        text,
        re.MULTILINE | re.IGNORECASE,
    )
    return found[1].strip() if found else None


def common_problem(text: str, name: str = "") -> str:
    """What makes any answer invalid, whichever point it stands under."""
    if not re.search(r"\w", text):
        return "is empty, the answer goes on the same line"
    if PLACEHOLDER.search(text):
        return "still has a placeholder"
    for line in text.splitlines():
        if skipped := NOT_APPLICABLE.search(line):
            if OWN_SCRIPT.search(line):
                return "names our own script as the reason to skip it"
            reason = line[: skipped.start()] + line[skipped.end() :]
            if len(re.findall(r"\w{2,}", reason.split(":", 1)[-1])) < 3:
                return "says 'not applicable' without a reason"
    # These two only describe the change; elsewhere it stands for research that was left out.
    describes = name in ("Small change", "Verdict")
    if not describes and len(text) < 100 and OWN_SCRIPT.search(text):
        return "names our own script as the reason to skip it"
    return ""


def reference_problem(text: str | None) -> str:
    if text is None:
        return "is missing"
    if problem := common_problem(text):
        return problem
    if not (
        REFERENCE.search(text) or SEARCHED.search(text) or NOT_APPLICABLE.search(text)
    ):
        return "needs an issue, a decision, a branch or 'Searched:'"
    return ""


def without_title(text: str, name: str) -> str:
    """The answer alone, or the printed form would pass by its own words."""
    text = HINTS.sub("", text)
    return re.sub(rf"^\W*{re.escape(name)}\W*", "", text, flags=re.IGNORECASE)


def full_problems(points: dict[int, str], new_thing: bool) -> list[dict[str, Any]]:
    missing: list[dict[str, Any]] = []

    def add(point: int, name: str, problem: str) -> None:
        if problem:
            missing.append({"point": point, "name": name, "problem": problem})

    for number, name in FULL.items():
        text = points.get(number)
        if text is None:
            add(number, name, "is missing")
            continue
        text = without_title(text, name)
        if number == 5:
            filled = re.search(r"\w", text) and not PLACEHOLDER.search(text)
            add(5, name, "" if filled else "is empty")
            continue
        if problem := common_problem(text, name):
            add(number, name, problem)
            continue
        links = {link.rstrip(".,;:") for link in LINK.findall(text)}
        if number == 1 and (new_thing or not NOT_APPLICABLE.match(text)):
            if not VERSION_NUMBER.search(text):
                add(1, name, "names no version in use")
            if not links and (new_thing or not re.search(r"\bdocs?/", text)):
                add(1, name, "links no page or release note")
            if new_thing and not re.search(r"\bmise\b", text):
                add(1, name, "says nothing about what mise can do")
        elif number == 2 and len(links) < 2 and not SEARCHED.search(text):
            add(2, name, "needs two links, or 'Searched:' and what was searched")
        elif number == 3:
            for label in ("Owner requests", "Earlier work"):
                add(3, label, reference_problem(labelled(text, label)))
        elif number == 4 and not VERDICT.search(text):
            add(4, name, "says 'taken' or 'not taken' about nothing")
    return missing


def judge_plan(plan: str, need: str, why: str, new_thing: bool) -> list[dict[str, Any]]:
    section = section_of(plan)
    if section is None:
        return [
            {
                "point": 0,
                "name": HEADING,
                "problem": f"the plan has no section '## {HEADING}'",
            }
        ]
    parts = re.split(r"^ {0,2}([1-9])[.)][ \t]+", section, flags=re.MULTILINE)
    points: dict[int, str] = {}
    for index in range(1, len(parts), 2):
        number, text = parts[index : index + 2]
        if int(number) in points:
            raise Unjudgeable(f"point {number} stands twice under '## {HEADING}'")
        points[int(number)] = text
    if points:
        return full_problems(points, new_thing)
    if need == "full":
        return [
            {
                "point": 0,
                "name": HEADING,
                "problem": f"needs the five numbered points: {why}",
            }
        ]
    missing: list[dict[str, Any]] = []
    for name in SHORT:
        text = labelled(section, name)
        problem = (
            reference_problem(text)
            if name in ("Owner requests", "Earlier work")
            else "is missing"
            if text is None
            else common_problem(text, name)
        )
        if problem:
            missing.append({"point": 0, "name": name, "problem": problem})
    return missing


def message_for(result: dict[str, Any], plan: Path | None) -> str:
    """The sentence an agent reads: which file, what is missing, how to sign the plan again."""
    if not result["missing"]:
        return ""
    where = (
        f".planning/{plan.parent.name}/{plan.name}" if plan else "the plan (none found)"
    )
    found = "; ".join(
        f"{m['point'] or ''} {m['name']}: {m['problem']}".strip()
        for m in result["missing"]
    )
    lines = [f"Compare existing solutions first ({result['why']}). In {where}: {found}"]
    if any(m["name"] == HEADING for m in result["missing"]):
        lines.append(f"\n{SKELETON[result['needed']]}\n")
    if plan:
        lines.append(
            "Then sign the plan again: sh ~/.local/share/agy-pwf/current/.agents/skills/planning-with-files/scripts/"
            f"attest-plan.sh --target {plan.parent.name}"
        )
    return "\n".join(lines)


def load_limits(args: argparse.Namespace, result: dict[str, Any]) -> tuple[str, dict]:
    """The merge base and the limits that stood there, so a branch can't loosen its own."""
    if args.diff:
        text = None
        if args.settings:
            text = args.settings.read_text("utf-8", errors="replace")
        result["configured"] = text is not None
        return "", read_settings(text) if text is not None else BUILT_IN
    # Until git has answered: a project that has the file wants a refusal when git fails, not silence.
    result["configured"] = (args.repo / SETTINGS_FILE).is_file()
    base = merge_base(args.repo, args.base)
    listed = git(args.repo, "ls-tree", "--full-tree", base, "--", SETTINGS_FILE)
    text = git(args.repo, "show", f"{base}:{SETTINGS_FILE}") if listed else None
    if listed is None or (listed and text is None):
        raise Unjudgeable(f"git could not read {SETTINGS_FILE} in the base commit")
    result["configured"] = text is not None
    # The branch's own copy is read as well: a broken one must never reach main, where it would stop everybody.
    mine = None
    if args.staged:
        mine = git(args.repo, "show", f":{SETTINGS_FILE}")
    elif (args.repo / SETTINGS_FILE).is_file():
        mine = (args.repo / SETTINGS_FILE).read_text("utf-8", errors="replace")
    if mine is not None:
        read_settings(mine)
    if text is None:
        return base, BUILT_IN
    try:
        return base, read_settings(text)
    except Unjudgeable:
        if mine is None:
            raise
        # This branch repairs it. Its own limits would be a way around the check, so the built-in ones apply.
        result["note"] = f"{SETTINGS_FILE} is broken on main"
        return base, BUILT_IN


def judge(args: argparse.Namespace, result: dict[str, Any]) -> None:
    if args.target == [SETTINGS_FILE]:
        result["why"] = (
            "the settings file itself stays editable, or nobody could repair it"
        )
        return
    base, limits = load_limits(args, result)
    note = result.pop("note", "")
    if args.diff:
        changes = parse_diff(args.diff.read_text(encoding="utf-8", errors="replace"))
    else:
        changes = branch_changes(args.repo, base, args.staged, limits)
    result["started"] = judge_need(changes, [], limits)[0] != "none"
    # What git ignores never becomes part of the change.
    ignored = ""
    if args.target:
        asked = "\0".join(args.target)
        ignored = git(args.repo, "check-ignore", "-z", "--stdin", stdin=asked) or ""
    names = [
        name
        for name in args.target
        if name not in ignored.split("\0") and not matches(name, limits["excluded"])
    ]
    if args.target and not names:
        result["why"] = "docs, tests, generated, lock and ignored files never count"
        return
    targets = []
    for name in names:
        was = args.moves.get(name, "")
        path = args.repo / (was or name)
        new = (
            not path.exists()
            and git(args.repo, "cat-file", "-e", f"{base}:{name}") is None
        )
        target = new_change(name, new, is_executable(path))
        targets.append({**target, "was": was})
    need, why, new_thing = judge_need(changes, targets, limits)
    if not result["configured"]:
        note = f"no {SETTINGS_FILE} in the base commit"
    if note:
        why += f"; {note}, so the built-in limits apply"
    result["why"] = why
    if need == "none":
        return
    plan_id = args.plan.parent.name if args.plan else ""
    if re.match(r"\d{4}-\d\d-\d\d", plan_id) and plan_id[:10] < limits["plans_since"]:
        result["why"] = f"the plan is older than {limits['plans_since']}"
        return
    result["needed"] = need
    if args.plan is None:
        result["missing"] = [
            {"point": 0, "name": "plan", "problem": "this worktree has no active plan"}
        ]
        return
    try:
        plan = args.plan.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Unjudgeable("the plan cannot be read as UTF-8 text") from exc
    result["missing"] = judge_plan(plan, need, why, new_thing)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, help="the task_plan.md to judge")
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--base", default="", help="branch to compare with")
    parser.add_argument("--staged", action="store_true", help="judge what is staged")
    parser.add_argument(
        "--target", action="append", default=[], help="file about to be edited"
    )
    parser.add_argument(
        "--moves", type=json.loads, default={}, help="JSON, new path to old path"
    )
    parser.add_argument("--diff", type=Path, help="read the diff from a file instead")
    parser.add_argument("--settings", type=Path, help="limits to use with --diff")
    args = parser.parse_args()
    result: dict[str, Any] = {
        "version": VERSION,
        "needed": "none",
        "why": "",
        "missing": [],
        "configured": False,
        "started": False,
    }
    try:
        judge(args, result)
        code = 1 if result["missing"] else 0
    except (OSError, Unjudgeable) as exc:
        code = 2
        result["why"] = "the check cannot judge this"
        result["missing"] = [{"point": 0, "name": "input", "problem": str(exc)}]
    result["message"] = message_for(result, args.plan)
    sys.stdout.write(json.dumps(result) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
