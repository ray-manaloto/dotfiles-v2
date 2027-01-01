"""Find own work that is on no GitHub branch or does not move, on every machine (#1825)."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import partial
from pathlib import Path

from pydantic import TypeAdapter

from dotfiles_py.generated.common.envelope_schema import CommonReturnCode, ReturnEntry
from dotfiles_py.generated.fleet_stuck_schema import (
    StuckCase,
    StuckCopy,
    StuckKind,
    StuckRecord,
    StuckReport,
)
from dotfiles_py.time_ns import now_ns_pair
from fleet import core, stuck_read

RECORDS = Path.home() / ".local/state/dotfiles-v2/fleet-stuck/records"
REGISTRY = Path(__file__).resolve().parents[6] / "docker/ubuntu/guest-ports.json"
_SOURCE = Path(stuck_read.__file__).read_text()
_GUEST = re.compile(r"dotfiles-v2|proj-[a-z0-9][a-z0-9-]*")
_IN_MAIN = {"base", "no-commits", "merged", "squash-merged"}
_PRS = """pullRequests(states: OPEN, first: 100) { pageInfo { hasNextPage } nodes {
  number headRefName headRefOid isDraft isCrossRepository
  commits(last: 1) { nodes { commit { committedDate statusCheckRollup { state } } } } } }"""
# Lists open and merged pull requests only, never closed ones.
_IN_PR = """
fragment F on Commit { committedDate
  associatedPullRequests(first: 100) { nodes { number state } } }"""

type Place = tuple[str, core.Target, list[str]]


def candidates(entries: Iterable[dict]) -> list[dict]:
    """Work that main lacks. "Pushed" may rest on an old fetch, so GitHub is asked as well."""
    return [
        e
        for e in entries
        if e["status"] not in _IN_MAIN
        and (e["status"], e["branch"]) != ("behind", "main")
        and e["age_days"] >= 1
    ]


def committed_at(commit: dict) -> datetime:
    when = core.parse_rfc3339(commit["committedDate"])
    if when is None:
        raise ValueError("Invalid commit date")
    return when


def classify(
    project: str,
    copies: list[tuple[str, dict]],
    prs: list[dict],
    on_github: dict[str, dict],
    records: dict[tuple[str, str], StuckRecord],
    now_ns: int,
) -> list[StuckCase]:
    """One case per project, branch and commit. *copies* are candidates with their place.

    *on_github* has every commit that GitHub knows, with its time and the open and merged
    pull requests that contain it. GitHub also knows commits of closed ones and deleted
    branches.
    """
    cases: dict[tuple[str | None, str], StuckCase] = {}

    def waiting(head: str) -> str | None:
        record = records.get((project, head))
        if record is None or (
            record.until_unix_ns is not None and record.until_unix_ns <= now_ns
        ):
            return None
        return record.reason

    own = [p for p in prs if not p["isCrossRepository"]]
    by_branch = {p["headRefName"]: p for p in own}
    copies_of: dict[str, list[str]] = {}
    for place, entry in copies:
        branch, head = entry["branch"], entry["head"]
        commit = on_github.get(head)
        inside = commit["associatedPullRequests"]["nodes"] if commit else []
        pr = by_branch.get(branch)
        # Ancestry cannot order the two: after a rebase or an amend neither contains the other.
        if (
            pr
            and commit
            and committed_at(commit) < committed_at(pr["commits"]["nodes"][0]["commit"])
        ):
            pr = None  # An old copy, which the pull request has replaced.
        # In a stack only the upper pull request may have the newer commit of the lower one.
        elsewhere = pr is not None and all(
            p["state"] == "OPEN" and p["number"] != pr["number"] for p in inside
        )
        if inside and not elsewhere:
            copies_of.setdefault(head, []).append(place)
            continue
        if known := cases.get((branch, head)):
            known.places.append(place)
            continue
        if inside:
            kind = StuckKind.PR_BEHIND
            detail = f"newer commits are only in #{inside[0]['number']}"
        elif commit:
            kind, detail = StuckKind.NO_PR, "in no open pull request"
        else:
            kind = StuckKind.UNPUBLISHED
            # shipkit counts against what this checkout knows of GitHub.
            detail = (
                f"{entry['local_only']} commit(s) that GitHub lacked at the last fetch there"
                if entry["local_only"]
                else "some commit(s) that GitHub lacks"
            )
        age = entry["age_days"]
        last = (
            "on a machine that does not answer now"
            if age is None
            else f"last one {age:.0f} day(s) old"
        )
        cases[branch, head] = StuckCase(
            kind=StuckKind.PR_BEHIND if pr else kind,
            project=project,
            branch=branch,
            head=head,
            detail=f"{detail}, {last}",
            places=[place],
            pr=pr["number"] if pr else None,
            waiting=waiting(head),
        )
    # A decision about the newer copy says nothing about the pull request itself.
    behind = {case.pr for case in cases.values() if case.waiting is None}
    for pr in own:
        commit = pr["commits"]["nodes"][0]["commit"]
        days = (now_ns / 10**9 - committed_at(commit).timestamp()) / 86400
        green = (commit["statusCheckRollup"] or {}).get("state") == "SUCCESS"
        if pr["number"] in behind or pr["isDraft"] or not green or days < 1:
            continue
        head = pr["headRefOid"]
        cases[pr["headRefName"], head] = StuckCase(
            kind=StuckKind.PR_IDLE,
            project=project,
            branch=pr["headRefName"],
            head=head,
            detail=f"green and unmerged, last commit {days:.0f} day(s) old",
            places=copies_of.get(head, []),
            pr=pr["number"],
            waiting=waiting(head),
        )
    return list(cases.values())


def github(project: str, heads: list[str]) -> tuple[list[dict], dict[str, dict]]:
    """Open pull requests, and *on_github* for classify(). Needs no fetch."""
    prs: list[dict] = []
    present: dict[str, dict] = {}
    for start in range(0, max(len(heads), 1), 100):
        part = heads[start : start + 100]
        fields = " ".join(
            f'c{i}: object(oid: "{h}") {{ ...F }}' for i, h in enumerate(part)
        )
        query = (
            f'{{ repository(owner: "ray-manaloto", name: "{project}") '
            f"{{ isArchived {'' if start else _PRS} {fields} }} }}"
            + (_IN_PR if part else "")
        )
        rc, out, _ = core.default_runner(
            ["gh", "api", "graphql", "-f", f"query={query}"], 60
        )
        if rc:
            raise OSError("GitHub query failed")
        repo = json.loads(out)["data"]["repository"]
        if repo["isArchived"]:
            # Nobody can finish work there.
            merged = {"nodes": [{"number": 0, "state": "MERGED"}]}
            return [], {h: {"associatedPullRequests": merged} for h in heads}
        if not start:
            if repo["pullRequests"]["pageInfo"]["hasNextPage"]:
                raise ValueError("More than 100 open pull requests")
            prs = repo["pullRequests"]["nodes"]
        for i, head in enumerate(part):
            if found := repo[f"c{i}"]:
                present[head] = found
    return prs, present


def machines(unknown: list[str]) -> list[Place]:
    """The Mac reaches every host and guest. A stopped guest still holds its work."""
    mac = core.FleetHost.MAC
    places: list[Place] = []
    for host in (mac, core.FleetHost.PC, core.FleetHost.VM):
        target = core.resolve_target(host, mac)
        places.append((host.value, target, []))
        if host is core.FleetHost.VM:
            continue
        try:
            rows = core.docker_json(target, core.default_runner, ["ps", "--all"])
        except (RuntimeError, ValueError):
            unknown.append(f"{host.value} guests")
            continue
        for name in sorted(str(row.get("Names")) for row in rows):
            if _GUEST.fullmatch(name):
                prefix = [*target.docker(), "exec", "--user", "dev", name]
                places.append((f"{host.value}/{name}", target, prefix))
    return places


def read_machine(place: Place, active: list[str]) -> tuple[str, list[dict] | None]:
    name, target, prefix = place
    argv = [*prefix, "/usr/bin/python3", "-I", "-B", "-c", _SOURCE, *active]
    rc, out, _ = core.default_runner(target.argv(argv), 420)
    try:
        return name, json.loads(out) if rc == 0 else None
    except ValueError:
        return name, None


def silent(place: str, unknown: list[str]) -> bool:
    """Did the machine, checkout or a folder above it not answer?"""
    return any(
        place == source
        or place.startswith(f"{source}/" if ":" in source else f"{source}:")
        or (
            source.endswith(" guests")
            and place.startswith(source.removesuffix(" guests") + "/")
        )
        for source in unknown
    )


def load_records(directory: Path) -> dict[tuple[str, str], StuckRecord]:
    adapter = TypeAdapter(list[StuckRecord])
    return {
        (row.project, row.head): row
        for file in sorted(directory.glob("*.json"))
        for row in adapter.validate_json(file.read_bytes())
    }


def report(known: Iterable[StuckCopy] = ()) -> StuckReport:
    """A *known* copy still counts while its machine does not answer."""
    unknown: list[str] = []
    active = [
        row["guest"].removeprefix("proj-") for row in json.loads(REGISTRY.read_bytes())
    ]
    records = load_records(RECORDS)
    copies: dict[str, list[tuple[str, dict]]] = {project: [] for project in active}
    listed = set()
    with ThreadPoolExecutor(6) as pool:
        read = partial(read_machine, active=active)
        for name, repos in pool.map(read, machines(unknown)):
            listed.add(name)
            if not repos:  # No checkout at all is as suspicious as a failed read.
                unknown.append(name)
                continue
            for repo in repos:
                place = f"{name}:{repo['path']}"
                if repo["entries"] is None:
                    unknown.append(place)
                else:
                    copies[repo["project"]] += [
                        (place, entry) for entry in candidates(repo["entries"])
                    ]
    for copy in known:
        machine = copy.place.split(":")[0]
        if machine not in listed and not silent(copy.place, unknown):
            # A removed guest leaves its volume behind. Only a final decision gives it up.
            record = records.get((copy.project, copy.head))
            if record and record.until_unix_ns is None:
                continue
            unknown.append(machine)
        if silent(copy.place, unknown) and copy.project in copies:
            entry = {"local_only": 0, "age_days": None}
            entry = {"branch": copy.branch, "head": copy.head, **entry}
            copies[copy.project].append((copy.place, entry))
    stamp, now_ns = now_ns_pair()

    def judge(project: str) -> list[StuckCase] | None:
        found = copies[project]
        try:
            prs, present = github(project, sorted({e["head"] for _, e in found}))
            merged = {
                head
                for head, commit in present.items()
                for pr in commit["associatedPullRequests"]["nodes"]
                if pr["state"] == "MERGED"
            }
            copies[project] = [c for c in found if c[1]["head"] not in merged]
            return classify(project, found, prs, present, records, now_ns)
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            return None

    cases = []
    with ThreadPoolExecutor(4) as pool:
        for project, judged in zip(active, pool.map(judge, active), strict=True):
            if judged is None:
                unknown.append(f"GitHub {project}")
            cases += judged or []
    code = CommonReturnCode.RET_PARTIAL if unknown else CommonReturnCode.RET_OK
    return StuckReport(
        timestamp=stamp,
        timestamp_unix_ns=now_ns,
        cases=cases,
        copies=[
            StuckCopy(project=project, place=place, branch=e["branch"], head=e["head"])
            for project, found in copies.items()
            for place, e in found
        ],
        unknown=unknown,
        errors=[],
        returns=[ReturnEntry(code=code)],
    )


def main(scheduled: bool = False, check: bool = False) -> int:
    """Exit 1 for flagged work, 2 when nothing is flagged but a source is unknown."""
    if core.detect_local_host(core.default_runner) is not core.FleetHost.MAC:
        sys.stdout.write("SKIP: fleet:stuck runs on the Mac, which reaches the rest\n")
        return 0
    from fleet import stuck_deliver

    if scheduled or check:
        return stuck_deliver.check() if check else stuck_deliver.scheduled()
    result = report(stuck_deliver.load(stuck_deliver.STATE).copies)
    sys.stdout.write(result.model_dump_json(exclude={"copies"}) + "\n")
    if any(case.waiting is None for case in result.cases):
        return 1
    return 2 if result.unknown else 0
