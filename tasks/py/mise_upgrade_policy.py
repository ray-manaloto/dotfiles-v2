"""Which `[upgrade_prs]` groups the mise-upgrade workflow runs on each schedule, and which pull requests it auto-merges.

The groups themselves live in the root mise.toml. This file is the one place that says when each runs and whether
its pull request may merge itself; the workflow reads it, and the `upgrade-prs-groups` doctor check fails when a
group in mise.toml is missing here or listed twice. Stdlib only: the workflow runs it before any tool is installed.

  mise_upgrade_policy.py groups <scheduled|monthly|dispatch> HEADS [GLOB]   print `--group` arguments, one per line;
                                                           HEADS lists the open pull requests, one per line
  mise_upgrade_policy.py apt-age DAYS                      exit 1 when APT::Snapshot is older than DAYS days
  mise_upgrade_policy.py automerge BRANCH DIFF COMPARE HEAD COUNT < PR_BODY   print `arm` or `hold: <reason>`
  mise_upgrade_policy.py apt-capture COMPARE HEAD COUNT           check paths before a mirror digest exists
  mise_upgrade_policy.py check MISE_TOML [WORKFLOW]               exit 1 when the lists, mise.toml and the workflow disagree
  mise_upgrade_policy.py rebase-ticked < PR_BODY_AND_COMMENTS          exit 0 when a rebase box in it is ticked
"""

# ruff: noqa: T201 -- a CLI that prints its answer.

import fnmatch
import json
import re
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path

BRANCH_PREFIX = "mise/upgrade-"
ROOT = Path(__file__).resolve().parents[2]

# Runs on every scheduled run: hourly, or every MISE_UPGRADE_EVERY_HOURS hours (the workflow's gate job).
# A group's pull request arms only when it is not in NO_AUTOMERGE and changes nothing but VERSION_FILES and CI pins.
SCHEDULED = [
    "tools",
    "ollama",
    "mise",
    "python",
    "npm",
    "actions",
    "docker",
    "llvm",
    "gha-runner",
    "images",
    "macos-images",
    "apm-catalog",
    "apt",
]
# The Ubuntu packages may move once in this many days, counted from the snapshot date on main (owner, D287: "make it
# configurable, default to daily"). To change it, change this number; above 12 the workflow's 14-day check turns red.
APT_EVERY_DAYS = 1
# Runs on the 1st: every codex-marketplaces bump re-prompts Codex hook approval for the whole plugin.
MONTHLY = ["codex-marketplaces"]
# Never scheduled: the owner dispatches the workflow with the group name (docs/deps/upgrade-prs.md).
HELD = ["held-hk", "held-agentsview", "held-hk-config", "held-herdr-mods", "llvm-major"]

# Opened and kept current, merged by a person after the proof the reason names. Ported from the Renovate rules
# that set `automerge: false` (.github/renovate.json5 before the migration).
NO_AUTOMERGE = {
    "ollama": "pinned only on pc; CI never installs it, so the pc proves it",
    "macos-images": "Tart VM image and macOS GitHub runner bumps need live verification on the Mac and workflow",
    "llvm": "the toolchain of every C++ guest; merge after the image build and cpp:cert",
    "codex-marketplaces": "third-party HEAD code that runs Codex hooks; every bump needs hook re-approval",
    "held-hk": "knowledge-base-v2 and cpp-core: their hk-pin-match must follow in lockstep",
    "held-agentsview": "the pc hub rebuilds its embeddings; owner go-ahead",
    "held-hk-config": "policy repository: every consumer follows it",
    "held-herdr-mods": "changes the panels on the owner's Herdr window; owner go-ahead",
    "llvm-major": "a new LLVM major renames /usr/lib/llvm-<major> in the image and every C++ guest; a person "
    "moves the paths with the request",
}

# D198 (owner, 2026-12-21): permissions and harness settings, guards and hooks, secrets, PR workflow and CI files,
# and the machine sync wait for a person's yes. So a pull request may merge itself only when every changed path is one
# of these version pins and lockfiles, or when it only moves pins in CI files (CI_PIN_LINES); any other path, a new one
# included, holds it. `*` also matches `/`. Left out on purpose: Dockerfiles (they build the CI runner and the guest that
# runs the gates) and apm.yml (any other line in it can add a plugin; its catalog tag is in CI_PIN_LINES).
VERSION_FILES = [
    "unix/home/.config/mise/config.toml",
    "unix/home/.config/mise/config.*.toml",
    "unix/home/.config/mise/mise.lock",
    "unix/home/.config/mise/mise.*.lock",
    "unix/home/.config/mise/locks/*",
    "tasks/doctor/.deps/package.json",
    "tasks/doctor/.deps/bun.lock",
    "uv.lock",
]

# D411 (owner, 2026-12-27) narrows D198 for exactly one case: a pull request that changes nothing but pins in CI files,
# the bot's own for mise included. In these files a line may change when only its version, commit or digest moves. A
# pattern is a whole line, and everything outside its groups (the action or tool, the indent) must stay as it was.
# `min_version` is a floor, not a pin, so it is left out. A Dockerfile is no CI file: only its mise image pin counts, so
# the docker and gha-runner groups still wait.
_V = r"(?P<version>v?\d+(?:\.\d+)+)"
_COMMIT_PIN = r"(?P<pin>[0-9a-f]{40})"
_DIGEST_PIN = r"(?P<pin>[0-9a-f]{64})"
_MISE_IMAGE_LINES = [
    rf"FROM ghcr\.io/jdx/mise:{_V}@sha256:{_DIGEST_PIN} AS mise",
    rf"ARG MISE_VERSION={_V}@sha256:{_DIGEST_PIN}",
]
CI_PIN_LINES = {
    ".github/workflows/*.yml": [
        rf" +(?:- )?uses: [\w.-]+/[\w./-]+@{_COMMIT_PIN} # {_V}",
        rf" +version: {_V}",
    ],
    ".github/workflows/actions.lock": [
        rf" +(?:- )?'[\w.-]+/[\w./-]+@{_COMMIT_PIN}':?",
        rf" +ref: '{_V}'",
        rf" +commit: 'sha1-{_COMMIT_PIN}'",
    ],
    "docker/ubuntu/Dockerfile": _MISE_IMAGE_LINES,
    "docker/apt-mirror/Dockerfile": _MISE_IMAGE_LINES,
    "unix/home/.config/mise/assets/pc/gha-runner.Dockerfile": _MISE_IMAGE_LINES,
    # D441 (owner, 2026-12-28): no CI file, but the same rule. The skills repository releases a plugin update only after
    # an AI or a person read it, so moving to its next release needs no second yes.
    "unix/home/.config/mise/assets/apm/apm.yml": [
        rf" +- ray-manaloto/skills/catalog#{_V}"
    ],
}

# The other exception to VERSION_FILES (owner, D287): an `apt` pull request also changes the snapshot date and the
# Dockerfile, and merges itself when every changed line is an Ubuntu pin, that date or the mirror digest.
APT_DOCKERFILE = "docker/ubuntu/Dockerfile"
APT_SNAPSHOT = "unix/home/.config/mise/assets/container/apt-snapshot.conf"
APT_FILES = [
    "unix/home/.config/mise/config.container.toml",
    "unix/home/.config/mise/config.container-cpp.toml",
    APT_SNAPSHOT,
    APT_DOCKERFILE,
]
_APT_LINE = re.compile(
    r'"apt:[^"]+" = (?:"[^"]+"|\{ version = "[^"]+", os = "linux/(?:x64|arm64)" \})'
    r'|APT::Snapshot "\d{8}T\d{6}Z";'
    r"|ARG APT_MIRROR_IMAGE=ghcr\.io/ray-manaloto/dotfiles-v2-apt-mirror:\d{8}T\d{6}Z@sha256:[0-9a-f]{64}"
)

# `pr:ship` asks a second AI only for these (tasks/py/prepush_review.py). The five D198 groups, in this order: permissions and
# harness settings; guards and hooks; secrets; the PR workflow and CI files; the machine sync. Docs and tests are left out. A
# pull request that merges itself still goes by VERSION_FILES above, where an unlisted path waits.
RISKY_FILES = [
    "unix/home/.config/mise/assets/claude*",
    "unix/home/.config/mise/assets/codex/*",
    "unix/home/.config/mise/assets/gemini/*",
    "unix/home/.config/mise/assets/hermes/*",
    "unix/home/.config/mise/assets/opencode/*",
    "unix/home/.config/mise/assets/harness-config.json",
    "unix/home/.config/mise/assets/mcp-policy.json",
    ".claude/settings*",
    "unix/home/.config/mise/assets/*allowlist.json",
    "tasks/agy/permissions",
    "tasks/py/guest_lease_permissions.py",
    "hk.pkl",
    "unix/home/.codex/rules/*",
    "unix/home/.config/dcg/*",
    "unix/home/*hook*",
    "unix/home/.config/mise/config.toml",
    "unix/home/.config/mise/conf.d/dotfiles.toml",  # Git and harness hooks
    "unix/home/.config/mise/config.macos.toml",
    "unix/home/.config/mise/tasks/host/trust",
    "unix/home/.local/bin/dotfiles-sanctioned",
    ".betterleaks.toml",
    "fnox.toml",
    "unix/home/.config/agent-secrets/*",
    "unix/home/.config/fnox/*",
    "unix/home/.config/mise/*secret*",
    ".github/*",
    ".shipkit.toml",
    "REVIEW.md",
    "libexec/*",
    "tasks/ci/*",
    "tasks/gate/*",
    "tasks/pr/*",
    "tasks/py/gate_slot.py",
    "tasks/py/mise_upgrade_policy.py",
    "tasks/py/pr*",
    "tasks/py/*leak*",
    "tasks/*sync*",
    "tasks/pc/apply-system",
]

_ROW = re.compile(r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|", re.M)


def snapshot_days(root=ROOT):
    """The age of APT::Snapshot in days."""
    text = (root / APT_SNAPSHOT).read_text(encoding="utf-8")
    match = re.search(r'^APT::Snapshot "(\d{8}T\d{6})Z";$', text, re.M)
    if not match:
        raise ValueError(f"{APT_SNAPSHOT} has no APT::Snapshot line")
    stamp = datetime.strptime(match.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
    return (datetime.now(UTC) - stamp).total_seconds() / 86400


def apt_waits(schedule, heads):
    """Why the apt group does not run now, or None. An open pull request keeps its date and its mirror."""
    if f"{BRANCH_PREFIX}apt" in heads.split():
        return "its pull request is open (tick its rebase box to redo it)"
    if schedule == "scheduled" and snapshot_days() < APT_EVERY_DAYS:
        return f"APT::Snapshot is younger than {APT_EVERY_DAYS} days"
    return None


def schedule_groups(schedule, pattern=None):
    if schedule == "scheduled":
        names = SCHEDULED
    elif schedule == "monthly":
        names = MONTHLY
    elif schedule == "dispatch":
        names = SCHEDULED + MONTHLY + HELD if pattern else SCHEDULED + MONTHLY
    else:
        raise ValueError(f"unknown schedule {schedule!r}")
    if pattern:
        names = [name for name in names if fnmatch.fnmatchcase(name, pattern)]
        if not names:
            raise ValueError(f"{pattern!r} matches no group")
    return names


def _major(version):
    """The first number of a version: a change there is Renovate's update type "major" (0.14 -> 0.15 is not)."""
    numbers = re.findall(r"\d+", version.split("+")[0])
    return int(numbers[0]) if numbers else None


_COMMIT = re.compile(r"[0-9a-f]{7,40}")


def tool_majors(body):
    """(name, from, to) rows whose major version changes, from both tables of a mise upgrade body.

    `| Tool | From | To |` lists the tools and `| Dependency | From | To | File |` the provider packages (docker
    images, actions, custom providers). Commit pins have no major and are skipped.
    """
    found = []
    for header in ("| Tool | From | To |", "| Dependency | From | To |"):
        for section in body.split(header)[1:]:
            table = section.split("\n\n", 1)[0]
            for name, old, new in _ROW.findall(table):
                if name.startswith("---") or old == "-":
                    continue
                if _COMMIT.fullmatch(old) and _COMMIT.fullmatch(new):
                    continue
                if _major(old) != _major(new):
                    found.append((name, old, new))
    return found


def lock_majors(diff):
    """(package, from, to) for each uv.lock package whose major version moves in a unified diff.

    The uv-lock provider refreshes uv.lock as a whole and lists no packages in the pull request body, so the diff is
    the only record of a major update there (pyproject.toml keeps lower bounds only).
    """
    found, name, old, in_lock = [], None, None, False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_lock, name, old = line.endswith("/uv.lock"), None, None
            continue
        if not in_lock or line.startswith(("+++", "---")):
            continue
        match = re.match(r'^[ +-]name = "([^"]+)"$', line)
        if match:
            name, old = match.group(1), None
            continue
        match = re.match(r'^([+-])version = "([^"]+)"$', line)
        if match and name:
            if match.group(1) == "-":
                old = match.group(2)
            elif old is not None:
                if _major(old) != _major(match.group(2)):
                    found.append((name, old, match.group(2)))
                old = None
    return found


REBASE_MARKER = "<!-- mise rebase -->"


def rebase_ticked(body):
    """Whether a ticked rebase box is in the text (mise upgrade_pr.rs `rebase_ticked`; a comment since 2026.12.16)."""
    return any(
        line.strip().startswith(("- [x] ", "- [X] ")) and REBASE_MARKER in line
        for line in body.splitlines()
    )


def needs_yes(paths):
    """The changed paths that are not a version pin or lockfile (VERSION_FILES)."""
    return [
        path
        for path in paths
        if not any(fnmatch.fnmatchcase(path, pattern) for pattern in VERSION_FILES)
    ]


def _split_pins(path, line):
    """(the line without its pins, its version or None, its pin or None) for a pin line of a CI file, else None."""
    for glob, patterns in CI_PIN_LINES.items():
        if not fnmatch.fnmatchcase(path, glob):
            continue
        for pattern in patterns:
            if match := re.fullmatch(pattern, line, re.ASCII):
                rest = line
                spans = [
                    match.span(name) for name, text in match.groupdict().items() if text
                ]
                for start, end in sorted(spans, reverse=True):
                    rest = f"{rest[:start]}\0{rest[end:]}"
                found = match.groupdict()
                return rest, found.get("version"), found.get("pin")
    return None


def _numbers(version):
    """A version in comparable form: v5.7 and 5.7.0 are equal."""
    return tuple(map(int, re.sub(r"(\.0+)+$", "", version.lstrip("v")).split(".")))


def ci_pin_moves(path, diff):
    """The (from, to) versions of a CI file in which only pins moved (D411), or None when it changes anything else.

    Other code under the same version is no update: each version has to rise, and a new commit or digest counts only
    when one run of changed lines shows it next to such a version.
    Split at "\\n" only: `splitlines` would also cut at other characters and take what follows them for context.
    """
    header = f"a/{path} b/{path}\n"
    sections = [
        part[len(header) :].split("\n")
        for part in re.split(r"^diff --git ", diff, flags=re.MULTILINE)
        if part.startswith(header)
    ]
    if len(sections) != 1:
        return None
    moves, removed, added, in_hunk = [], [], [], False
    pins, updated = set(), set()
    for line in [*sections[0], "@@ end"]:
        if in_hunk and line.startswith("-"):
            removed.append(line[1:])
        elif in_hunk and line.startswith("+"):
            added.append(line[1:])
        elif line.startswith("@@") or (in_hunk and line[:1] in ("", " ")):
            # The end of a run of changed lines: each removed line needs its own new line, in the same order.
            if len(removed) != len(added):
                return None
            run_moves, run_pins = [], set()
            for before, after in zip(removed, added, strict=True):
                old, new = _split_pins(path, before), _split_pins(path, after)
                if old is None or new is None or old[0] != new[0]:
                    return None
                if new[1]:
                    if _numbers(new[1]) <= _numbers(old[1]):
                        return None
                    run_moves.append((old[1], new[1]))
                if new[2]:
                    run_pins.add(new[2])
            pins |= run_pins
            if run_moves:
                moves += run_moves
                updated |= run_pins
            removed, added, in_hunk = [], [], True
        elif not re.fullmatch(
            r"index [0-9a-f]+\.\.[0-9a-f]+ 100644|--- a/.+|\+\+\+ b/.+", line
        ):
            return None  # a new, deleted, renamed or binary file, or another file mode
    return moves if moves and pins <= updated else None


def _pin_major(old, new):
    """Whether the major version moves. A release named after its year (mise 2026.12 -> 2027.1) has none."""
    return _major(old) != _major(new) and min(_major(old), _major(new)) < 2000


def risky(paths):
    """The changed paths in one of the five D198 groups (RISKY_FILES)."""
    return [p for p in paths if any(fnmatch.fnmatchcase(p, x) for x in RISKY_FILES)]


def compare_paths(comparison, head, count):
    """Use the whole main...head comparison, including the old side of each rename."""
    files = comparison.get("files") if isinstance(comparison, dict) else None
    # GitHub caps this response at 300 files. Even below the cap, require the PR's own count.
    if not isinstance(files, list) or len(files) >= 300 or str(len(files)) != count:
        raise ValueError("incomplete list of changed files")
    commits = comparison.get("commits")
    if not (
        isinstance(commits, list)
        and commits
        and isinstance(commits[-1], dict)
        and commits[-1].get("sha") == head
    ):
        raise ValueError("comparison does not end at the selected head")
    paths = []
    for file in files:
        if not isinstance(file, dict) or file.get("status") not in (
            "added",
            "removed",
            "modified",
            "renamed",
            "copied",
            "changed",
        ):
            raise ValueError("invalid changed file")
        paths.append(file.get("filename"))
        if file["status"] in ("renamed", "copied") or "previous_filename" in file:
            paths.append(file.get("previous_filename"))
    if not all(isinstance(path, str) and path and path.isprintable() for path in paths):
        raise ValueError("invalid or missing path in comparison")
    if len({file["filename"] for file in files}) != len(files):
        raise ValueError("duplicate file in comparison")
    return paths


def apt_path_hold(paths, *, capture=False):
    """Capture needs a nonempty set of apt paths. Only the later merge requires the digest."""
    if not paths:
        return "hold: the list of changed files is empty"
    held = [path for path in paths if path not in APT_FILES]
    if held:
        return f"hold: needs a person's yes (D198): {', '.join(held[:3])}"
    # Only the digest writer changes the Dockerfile, after both images were built.
    if capture and APT_DOCKERFILE in paths:
        return "hold: the Dockerfile changed before mirror publication"
    return None


def apt_verdict(diff, paths):
    """`arm` only for a diff that changes nothing but Ubuntu pins, the snapshot date and the mirror digest."""
    if hold := apt_path_hold(paths):
        return hold
    if APT_DOCKERFILE not in paths:
        return "hold: waits for the digest of its apt mirror"
    in_hunk, seen = False, False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith(("+", "-")):
            seen = True
            if not _APT_LINE.fullmatch(line[1:]):
                return f"hold: not an apt pin, snapshot or mirror line: {line[:80]}"
    return "arm" if seen else "hold: the diff has no changed line"


def automerge(branch, body, diff, paths):
    if not branch.startswith(BRANCH_PREFIX):
        return f"hold: {branch} is not a mise upgrade branch"
    group, _, split = branch[len(BRANCH_PREFIX) :].partition("--")
    if split:
        return f"hold: {split} is a breaking update (its own pull request)"
    if group not in SCHEDULED + MONTHLY + HELD:
        return f"hold: {group} is not a known group"
    if group in NO_AUTOMERGE:
        return f"hold: {NO_AUTOMERGE[group]}"
    if not paths:
        return "hold: the list of changed files is empty"
    if group == "apt":
        return apt_verdict(diff, paths)
    moves = {path: ci_pin_moves(path, diff) for path in needs_yes(paths)}
    # CI pins next to any other file are not the case of D411: then every one of these paths waits.
    mixed = len(moves) < len(paths)
    held = [path for path, moved in moves.items() if mixed or moved is None]
    if held:
        more = f" and {len(held) - 3} more" if len(held) > 3 else ""
        return f"hold: needs a person's yes (D198): {', '.join(held[:3])}{more}"
    # The description lists no versions of the mise group, so the lines themselves say whether a major moves.
    majors = {
        f"{path} {old} -> {new}"
        for path, moved in moves.items()
        for old, new in moved
        if _pin_major(old, new)
    }
    if majors:
        return f"hold: major update {', '.join(sorted(majors)[:3])}"
    majors = tool_majors(body)
    if majors:
        return "hold: major tool update " + ", ".join(
            f"{n} {a} -> {b}" for n, a, b in majors
        )
    majors = lock_majors(diff)
    if majors:
        return "hold: major uv.lock update " + ", ".join(
            f"{n} {a} -> {b}" for n, a, b in majors
        )
    return "arm"


def check(mise_toml, workflow=None):
    with open(mise_toml, "rb") as handle:
        config = tomllib.load(handle)
    groups = config.get("upgrade_prs", {}).get("groups", {})
    declared = list(groups)
    listed = SCHEDULED + MONTHLY + HELD
    # A custom provider no group names never runs: its pins would go stale unnoticed.
    providers = [
        name
        for name, dep in config.get("deps", {}).items()
        if isinstance(dep, dict) and "upgrade" in dep
    ]
    problems = [
        f"{name}: in mise.toml but in no schedule list"
        for name in declared
        if name not in listed
    ]
    problems += [
        f"{name}: listed but not a group in mise.toml"
        for name in listed
        if name not in declared
    ]
    problems += [
        f"{name}: listed {listed.count(name)} times"
        for name in set(listed)
        if listed.count(name) > 1
    ]
    problems += [
        f"{name}: NO_AUTOMERGE names no listed group"
        for name in NO_AUTOMERGE
        if name not in listed
    ]
    problems += [
        f"{name}: held but auto-merged" for name in HELD if name not in NO_AUTOMERGE
    ]
    problems += [
        f"deps.{name}: custom provider in no upgrade group"
        for name in providers
        if not any(isinstance(g, dict) and name in g for g in groups.values())
    ]
    if "codex-marketplaces" in groups:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        try:
            from deps_upgrade_providers import MARKETPLACES, marketplace_pin_errors
        finally:
            sys.path.pop(0)
        group = groups["codex-marketplaces"]
        provider = config.get("deps", {}).get("codex-marketplaces", {})
        files = provider.get("upgrade", {}).get("files", [])
        if (
            group.get("codex-marketplaces") != ["*"]
            or not isinstance(files, list)
            or MARKETPLACES not in files
        ):
            problems.append(
                "codex-marketplaces: include every marketplace pin and its source file"
            )
        if (
            "codex-marketplaces" not in MONTHLY
            or "codex-marketplaces" not in NO_AUTOMERGE
        ):
            problems.append(
                "codex-marketplaces: keep monthly updates and manual approval"
            )
        problems.extend(marketplace_pin_errors(Path(mise_toml).parent))
    if workflow is not None:
        with open(workflow, encoding="utf-8") as handle:
            text = handle.read()
        for call in (
            "mise_upgrade_policy.py groups",
            "mise_upgrade_policy.py automerge",
        ):
            if call not in text:
                problems.append(f"{workflow} does not call {call}")
    return sorted(problems)


def main(argv):
    try:
        if argv[:1] == ["groups"] and len(argv) in (3, 4):
            names = schedule_groups(argv[1], argv[3] if len(argv) == 4 else None)
            if "apt" in names:
                waits = apt_waits(argv[1], Path(argv[2]).read_text(encoding="utf-8"))
                if waits:
                    print(f"apt does not run: {waits}", file=sys.stderr)
                    names = [name for name in names if name != "apt"]
            for name in names:
                print(f"--group={name}")
            return 0
        if argv[:1] == ["apt-age"] and len(argv) == 2:
            return 1 if snapshot_days() > int(argv[1]) else 0
        if (argv[:1] == ["automerge"] and len(argv) == 6) or (
            argv[:1] == ["apt-capture"] and len(argv) == 4
        ):
            path, head, count = argv[-3:]
            capture = argv[0] == "apt-capture"
            body = "" if capture else sys.stdin.read()
            try:
                with open(path, encoding="utf-8") as handle:
                    paths = compare_paths(json.load(handle), head, count)
            except (OSError, ValueError) as exc:
                if capture:
                    raise
                print(f"hold: cannot verify changed files: {exc}")
                return 0
            if capture:
                print(apt_path_hold(paths, capture=True) or "capture")
                return 0
            # newline="": keep a carriage return in a changed line, so that the line is no pin line.
            with open(argv[2], encoding="utf-8", newline="") as handle:
                diff = handle.read()
            print(automerge(argv[1], body, diff, paths))
            return 0
        if argv == ["rebase-ticked"]:
            return 0 if rebase_ticked(sys.stdin.read()) else 1
        if argv[:1] == ["check"] and len(argv) in (2, 3):
            problems = check(*argv[1:])
            for problem in problems:
                print(f"upgrade-prs-groups: {problem}", file=sys.stderr)
            return 1 if problems else 0
    except (ValueError, OSError, tomllib.TOMLDecodeError) as exc:
        print(f"mise_upgrade_policy: {exc}", file=sys.stderr)
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
