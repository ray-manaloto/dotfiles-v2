"""Check the JUnit results of one CI run against pytest's independent inventory."""

from __future__ import annotations

import math
import re
import sys
from pathlib import Path
from xml.etree import ElementTree

# Ubuntu can legitimately skip these specific cases. A newly missing tool or
# a changed skip condition needs review before local coverage can be dropped.
SKIPS = {
    "test_api_agent.py::test_sandbox_confines_files_and_network": "the sandbox is macOS only",
    "test_api_agent.py::test_git_after_the_run_gives_a_script_of_the_repository_no_power": "the sandbox is macOS only",
    "test_api_agent.py::test_a_paid_run_keeps_its_answer_when_its_changes_cannot_be_listed": "the sandbox is macOS only",
    "test_api_agent.py::test_venv_runs_but_private_ignored_files_stay_closed[self]": "the sandbox is macOS only",
    "test_api_agent.py::test_venv_runs_but_private_ignored_files_stay_closed[parent]": "the sandbox is macOS only",
    "test_api_agent.py::test_checks_status_only_with_filters_off_in_the_sandbox[False]": "the sandbox is macOS only",
    "test_api_agent.py::test_checks_status_only_with_filters_off_in_the_sandbox[True]": "the sandbox is macOS only",
    "test_gemini_legacy_skills.py::test_cleanup_warns_on_symlink_loop_without_changes[root-macos-system]": "requires macOS system Python",
    "test_gemini_legacy_skills.py::test_cleanup_warns_on_symlink_loop_without_changes[entry-macos-system]": "requires macOS system Python",
    "test_gemini_legacy_skills.py::test_cleanup_warns_on_symlink_loop_without_changes[wrapper-macos-system]": "requires macOS system Python",
    "test_disk_watch.py::test_real_counters_read_this_process": "libproc is macOS only",
    "test_lock_reaper.py::test_kern_procargs_reads_exact_argv": "KERN_PROCARGS2 is macOS only",
    "test_disk_retention.py::test_macos_dates_an_entry_by_its_move_into_the_trash": "getattrlist(2) is a macOS call",
    "test_disk_retention.py::test_a_run_that_may_not_list_the_mac_trash_still_moves_and_deletes_nothing": "macOS Trash",
    "test_disk_retention.py::test_the_mac_row_turns_red_only_after_three_days_without_a_purge": "macOS Trash",
    "test_disk_retention.py::test_only_that_one_refusal_counts_as_not_listable": "macOS Trash",
    "test_disk_retention.py::test_nothing_is_moved_through_a_linked_mac_trash": "macOS Trash",
    "test_disk_retention.py::test_a_purge_runs_at_most_once_in_twenty_hours_and_skips_a_busy_trash": "macOS Trash",
    "test_disk_retention.py::test_a_purge_out_of_time_keeps_the_entry_and_is_not_counted": "macOS Trash",
    "test_disk_retention.py::test_a_purge_keeps_only_the_entry_whose_move_waits_for_its_second_look": "macOS Trash",
    "test_pc_host.py::test_pc_overlay_and_zsh": "zsh not installed (e.g. CI runner)",
    "test_zsh_path_dedupe.py::test_mise_activate_does_not_leave_duplicate_path_entries": "zsh not installed",
    "test_zsh_path_dedupe.py::test_dedupe_hook_ahead_of_mise_hook_leaves_duplicates": "zsh not installed",
    "test_zsh_path_dedupe.py::test_container_profile_path_entries[zsh]": "zsh not installed",
    "test_zsh_path_dedupe.py::test_container_profile_path_entries[zsh-as-sh]": "zsh not installed",
    "test_agentsview_ops.py::test_maintenance_mirrors_apply_without_gio_fails_closed": "gio is installed here; the missing-gio branch needs a host without it",
    "test_apt_sources_probe.py::test_probe_cache_defaults_to_port_80_without_a_port": "binding port 80 needs privileges this runner does not have",
    "test_host_equivalent_guests.py::test_r9_r10_fail_closed_without_findmnt_or_an_explicit_target[None-env0]": "this host ships findmnt in /usr/bin or /bin",
}


def inventory(path: Path) -> dict[tuple[str, str], str]:
    """Match pytest's JUnit classname/name pair without splitting parameter IDs."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or not re.match(rf"^{len(lines) - 2} tests? collected\b", lines[-1]):
        raise ValueError("missing, filtered or incomplete pytest collection")
    expected = {}
    for node in lines[:-2]:
        file, _, test = node.partition("::")
        names, bracket, params = test.partition("[")
        *classes, name = names.split("::")
        module = file.removesuffix(".py").replace("/", ".")
        key = ".".join([module, *classes]), name + bracket + params
        if not name or key in expected:
            raise ValueError(f"invalid or ambiguous collected test: {node}")
        expected[key] = node
    if not expected or lines[-2]:
        raise ValueError("expected a nonempty pytest collection")
    return expected


def check_skip(node: str, reason: str) -> None:
    test = node.removeprefix("tests/")
    if SKIPS.get(test) == reason:
        sys.stdout.write(f"Skipped {node}: {reason}\n")
        return
    raise ValueError(f"unexpected pytest skip: {node}: {reason}")


def newest(reports: Path, proof: str) -> dict[str, str]:
    """Map the collection and each shard to the proof ID of its newest report.

    A restart of the failed jobs keeps the reports of the jobs that had passed, so
    they carry an earlier attempt of the same commit and run.
    """
    run, _, current = proof.rpartition("-")
    name = re.compile(
        rf"pytest-{re.escape(run)}-([1-9][0-9]*)-(collection|[1-9][0-9]*)"
    )
    attempts: dict[str, int] = {}
    for path in reports.iterdir():
        match = name.fullmatch(path.name)
        if not match or int(match[1]) > int(current):
            raise ValueError(f"foreign report for {proof}: {path.name}")
        attempts[match[2]] = max(attempts.get(match[2], 0), int(match[1]))
    wanted = {"collection", *map(str, range(1, len(attempts)))}
    if attempts.keys() != wanted:
        raise ValueError(
            f"missing collection or shard report, found {sorted(attempts)}"
        )
    return {job: f"{run}-{attempt}" for job, attempt in attempts.items()}


def verify(reports: Path, proof: str) -> None:
    proofs = newest(reports, proof)
    collection = f"pytest-{proofs.pop('collection')}-collection"
    expected = inventory(reports / collection / "collection.txt")
    count = len(expected)
    # Each suite records strategy.job-total independently. Even if a missing
    # runner had no unique tests, its absence changes the denominator here.
    total = len(proofs)
    for index, source in sorted(proofs.items()):
        report = f"{source}-{index}"
        root = ElementTree.parse(reports / f"pytest-{report}" / "pytest.xml").getroot()
        if root.tag != "testsuites" or len(root) != 1 or root[0].tag != "testsuite":
            raise ValueError("expected one JUnit suite per shard")
        suite = root[0]
        cases = suite.findall("testcase")
        skips = suite.findall("testcase/skipped")
        if (
            suite.get("name") != f"{report}/{total}"
            or not cases
            or suite.get("tests") != str(len(cases))
            or suite.get("skipped") != str(len(skips))
            or suite.get("failures") != "0"
            or suite.get("errors") != "0"
            or suite.findall(".//error")
            or suite.findall(".//failure")
        ):
            raise ValueError(
                f"wrong identity or incomplete results for shard {index}/{total}"
            )
        for case in cases:
            key = case.attrib["classname"], case.attrib["name"]
            node = expected.pop(key, None)
            if not node:
                raise ValueError(f"duplicate or unexpected pytest result: {key}")
            duration = float(case.attrib["time"])
            if not math.isfinite(duration) or duration < 0:
                raise ValueError(f"invalid pytest duration: {node}")
            for skip in case.findall("skipped"):
                if skip.get("type") != "pytest.skip":
                    raise ValueError(f"unexpected skip type: {node}")
                check_skip(node, skip.attrib["message"])
    if expected:
        raise ValueError(
            f"missing {len(expected)} tests, including {next(iter(expected.values()))}"
        )
    sys.stdout.write(f"Verified {count} unique tests over {total} shards for {proof}\n")


if __name__ == "__main__":
    verify(Path(sys.argv[1]), sys.argv[2])
