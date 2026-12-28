#!/usr/bin/env python3
"""Count warnings in the Image Build jobs of a CI run against a reviewed allowlist.

Image Build jobs on main must stay warning-clean: a warning that nobody reads hides the next real
one. A line counts when it is a workflow annotation (`##[warning]`, `[warning]`, `::warning::`) or a
tool warning (`WARNING:`, `warning:`), and is acceptable only when it matches a reviewed entry in
`ci-warning-allowlist.json` (benign upstream noise with a reason). Exit 1 on anything else.

    mise run ci:warnings                    # latest completed main push run
    mise run ci:warnings --run 47449310057
    mise run ci:warnings --log job.log      # offline: a `gh run view --job <id> --log` capture
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ALLOWLIST = Path("unix/home/.config/mise/assets/ci-warning-allowlist.json")
JOB_PREFIX = "Image Build ("
TIMEOUT_SECONDS = 180

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\^\[\[[0-9;]*[A-Za-z]")
# `gh run view --log` rows: <job>\t<step>\t<timestamp> <text>
_ROW = re.compile(r"^[^\t]*\t[^\t]*\t\d{4}-\d\d-\d\dT[\d:.]+Z ?(.*)$")
# BuildKit plain progress prefix: `#28 13.58 `
_BUILDKIT = re.compile(r"^#\d+ (?:\d+\.\d+ )?")
_WARNING = re.compile(
    # `::warning::msg` and the property form `::warning file=app.py,line=10::msg`.
    r"##\[warning\]|^\[warning\]|::warning(?:\s[^\n]*?)?::|\bwarning:|^WARN:|^\d+ warnings? found",
    re.I,
)


# A row of a JSON dump: `"key": value`
_JSON_ROW = re.compile(r'^"[^"]+":\s')
_BUILD_REF = re.compile(r'"buildx\.build\.ref": "[^"/\s]+/[^"/\s]+/[^"/\s]+",?')


def _log_text(raw: str) -> str:
    """Strip the GitHub log envelope, keeping BuildKit progress distinct from action output."""
    row = _ROW.match(raw.rstrip("\n"))
    return _ANSI.sub("", row.group(1) if row else raw).strip()


def message(raw: str) -> str | None:
    """The log text of one row, or None for a blank row."""
    return _BUILDKIT.sub("", _log_text(raw)) or None


def warnings_in(lines: list[str]) -> list[str]:
    found = []
    for raw in lines:
        text = message(raw)
        if not text or text.startswith("echo ") or _JSON_ROW.match(text):
            # `echo "::warning::..."` is a step's own script text, and a `"key": value` row is a
            # row of a JSON dump (the push event payload and build metadata the build step prints, whose
            # commit messages quote the very words searched for); only a step's output is a warning.
            continue
        if _WARNING.search(text):
            found.append(text)
    return found


def image_built(lines: list[str]) -> bool:
    """Require a digest, or result metadata for an explicitly cache-only build."""
    cache_only = in_metadata = False
    for raw in lines:
        text = _log_text(raw)
        if text.startswith('"containerimage.digest"'):
            return True
        if text.startswith("outputs: "):
            cache_only = text == "outputs: type=cacheonly"
        # The action can print a Reference even on failure. Buildx only writes
        # the metadata file after a successful build.
        if text.startswith("##[group]") or text == "##[endgroup]":
            in_metadata = text == "##[group]Metadata"
        if cache_only and in_metadata and _BUILD_REF.fullmatch(text):
            return True
    return False


def load_allowlist(root: Path) -> list[tuple[re.Pattern[str], str]]:
    entries = json.loads((root / ALLOWLIST).read_text(encoding="utf-8"))["entries"]
    for entry in entries:
        if not entry.get("reason") or not entry.get("pattern"):
            raise ValueError(f"{ALLOWLIST}: every entry needs a pattern and a reason")
        if not re.fullmatch(r"\d{4}-\d\d-\d\d", str(entry.get("added", ""))):
            raise ValueError(
                f"{ALLOWLIST}: every entry needs an `added` date (YYYY-MM-DD)"
            )
    return [(re.compile(e["pattern"]), e["reason"]) for e in entries]


def classify(
    texts: list[str], allow: list[tuple[re.Pattern[str], str]]
) -> tuple[dict[str, int], dict[str, int]]:
    """(allowed reason -> count, unexpected message -> count)."""
    allowed: dict[str, int] = {}
    bad: dict[str, int] = {}
    for text in texts:
        reason = next((why for pat, why in allow if pat.search(text)), None)
        if reason is not None:
            allowed[reason] = allowed.get(reason, 0) + 1
        else:
            bad[text] = bad.get(text, 0) + 1
    return allowed, bad


def gh(*args: str) -> str:
    try:
        done = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"gh {' '.join(args[:3])} failed: {exc}") from exc
    return done.stdout


def run_logs(run: str | None) -> dict[str, list[str]]:
    """Job name -> log lines for every Image Build job of *run* (default: latest main push run)."""
    if run is None:
        listed = json.loads(
            gh(
                "run",
                "list",
                "--workflow",
                "ci.yml",
                "--branch",
                "main",
                "--event",
                "push",
                "--status",
                "completed",
                "--limit",
                "1",
                "--json",
                "databaseId",
            )
        )
        if not listed:
            raise RuntimeError("no completed main push run of ci.yml found")
        run = str(listed[0]["databaseId"])
    jobs = json.loads(gh("run", "view", run, "--json", "jobs"))["jobs"]
    wanted = [
        j
        for j in jobs
        if j["name"].startswith(JOB_PREFIX) and j.get("conclusion") != "skipped"
    ]
    if not wanted:
        raise RuntimeError(f"run {run} ran no '{JOB_PREFIX}...' build job")
    return {
        f"{j['name']} [{j['databaseId']}]": gh(
            "run", "view", run, "--job", str(j["databaseId"]), "--log"
        ).splitlines()
        for j in wanted
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--run", help="workflow run id (default: latest completed main push run)"
    )
    parser.add_argument(
        "--log", action="append", default=[], help="offline job log file (repeatable)"
    )
    parser.add_argument(
        "--root", default=".", help="repository root holding the allowlist"
    )
    args = parser.parse_args(argv)
    try:
        allow = load_allowlist(Path(args.root))
        logs = (
            {
                p: Path(p).read_text(encoding="utf-8", errors="replace").splitlines()
                for p in args.log
            }
            if args.log
            else run_logs(args.run)
        )
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        sys.stderr.write(f"ci-warnings: {exc}\n")
        return 2
    failed = False
    for job, lines in logs.items():
        if not image_built(lines):
            sys.stderr.write(
                f"ci-warnings: {job} has no finished image build; nothing was checked\n"
            )
            return 2
        allowed, bad = classify(warnings_in(lines), allow)
        sys.stdout.write(
            f"{job}: {sum(bad.values())} unexpected, {sum(allowed.values())} allowlisted\n"
        )
        for reason, count in allowed.items():
            sys.stdout.write(f"  allowed x{count}: {reason}\n")
        for text, count in bad.items():
            failed = True
            sys.stdout.write(f"  UNEXPECTED x{count}: {text[:200]}\n")
    if failed:
        sys.stderr.write(
            "ci-warnings: fix the cause, or add a reviewed entry with a reason to "
            f"{ALLOWLIST} (benign upstream noise only)\n"
        )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
