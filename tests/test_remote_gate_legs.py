"""Remote gate legs (tasks/py/remote_gate_legs.py + local_gate_receipt.py remote): decisions, fail-closed paths.

The guest is a fake `run` that models ssh/scp/git; no network. Each red case is one reason a gate must not pass."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
from pathlib import Path

import pytest
from tasks_py_loader import load_module

legs = load_module("remote_gate_legs")
receipt_mod = load_module("local_gate_receipt")
scope_mod = load_module("pytest_scope")

HEAD = "a" * 40
PLAN_OK = {
    "steps": [
        {"name": "ruff", "status": "included", "reasons": []},
        *(
            {
                "name": name,
                "status": "skipped",
                "reasons": [{"kind": "env_exclude"}],
            }
            for name in legs.MAC_ONLY_STEPS
        ),
        {"name": "pytest", "status": "skipped", "reasons": [{"kind": "no_files"}]},
    ]
}
JUNIT_OK = (
    "<testsuites><testsuite>"
    "<testcase classname='hk.check' name='pytest'/>"
    "</testsuite></testsuites>"
)
JUNIT_BAD = (
    "<testsuites><testsuite>"
    "<testcase classname='hk.check' name='pytest'><failure/></testcase>"
    "</testsuite></testsuites>"
)


def write_results(
    root: Path, *, result: dict | None = None, plan: object = PLAN_OK, **files: str
) -> Path:
    results = root / "results"
    results.mkdir(parents=True)
    fields = {
        "head": HEAD,
        "prep_rc": "0",
        "hk_rc": "0",
        "doctor_rc": "0",
        "clean": "1",
        "baseline": "1",
        "pytest_receipt": HEAD,
        "prep_secs": "3",
        "hk_secs": "200",
        "doctor_secs": "9",
    }
    fields.update(result or {})
    (results / "result.txt").write_text(
        "".join(f"{k}={v}\n" for k, v in fields.items())
    )
    (results / "plan.json").write_text(json.dumps(plan))
    (results / "exclude.json").write_text(files.pop("exclude", "[]"))
    (results / "skip_hooks.json").write_text(files.pop("skip_hooks", "[]"))
    (results / "hk.xml").write_text(files.pop("hk_xml", JUNIT_OK))
    (results / "doctor.log").write_text(
        files.pop(
            "doctor",
            "PASS dev-root-literals: x\n130 passed, 0 failed, 4 skipped\n",
        )
    )
    return results


def test_all_legs_passing_qualify_the_head(tmp_path: Path) -> None:
    results = write_results(tmp_path)
    assert legs.evaluate(results, HEAD) == []
    assert legs.timings(results) == "prep 3s, hk 200s, doctor 9s"


@pytest.mark.parametrize(
    ("kwargs", "needle"),
    [
        ({"result": {"prep_rc": "1"}}, "prep failed"),
        ({"result": {"head": "b" * 40}}, "not " + HEAD),
        ({"result": {"hk_rc": "1"}}, "hk check exited 1"),
        ({"result": {"doctor_rc": "1"}}, "doctor exited 1"),
        ({"result": {"clean": "0"}}, "checkout changed"),
        ({"result": {"baseline": "0"}}, "no origin/main merge base"),
        ({"doctor": "130 passed, 0 failed\n"}, "did not pass dev-root-literals"),
        ({"result": {"pytest_receipt": ""}}, "pytest did not qualify"),
        ({"hk_xml": JUNIT_BAD}, "passing pytest step"),
        ({"doctor": "no summary here\n"}, "doctor summary"),
        ({"doctor": "129 passed, 1 failed, 4 skipped\n"}, "doctor summary"),
        ({"exclude": '["tests/**"]'}, "filters files"),
        ({"skip_hooks": '["check"]'}, "skips the check hook"),
    ],
)
def test_each_failed_leg_is_a_named_reason(
    tmp_path: Path, kwargs: dict, needle: str
) -> None:
    reasons = legs.evaluate(write_results(tmp_path, **kwargs), HEAD)
    assert reasons
    assert any(needle in reason for reason in reasons), reasons


def test_exactly_the_host_steps_may_be_excluded(tmp_path: Path) -> None:
    extra = {
        "steps": [
            *PLAN_OK["steps"],
            {"name": "ty", "status": "skipped", "reasons": [{"kind": "cli_exclude"}]},
        ]
    }
    reasons = legs.evaluate(write_results(tmp_path / "a", plan=extra), HEAD)
    assert any("'ty'" in reason for reason in reasons)
    none = {"steps": [{"name": "ruff", "status": "included", "reasons": []}]}
    reasons = legs.evaluate(write_results(tmp_path / "b", plan=none), HEAD)
    assert any("expected exactly" in reason for reason in reasons)


def test_missing_results_fail_closed(tmp_path: Path) -> None:
    empty = tmp_path / "results"
    empty.mkdir()
    assert "missing remote result.txt" in legs.evaluate(empty, HEAD)[0]
    results = write_results(tmp_path / "x")
    (results / "plan.json").write_text("{not json")
    assert any("plan unusable" in r for r in legs.evaluate(results, HEAD))


def test_guest_must_come_from_the_environment() -> None:
    with pytest.raises(legs.RemoteLegsError, match="DOTFILES_GATE_REMOTE_GUEST"):
        legs.guest_from_env({})
    assert legs.guest_from_env({legs.GUEST_ENV: " dev@box "}) == "dev@box"


class FakeGuest:
    """ssh/scp/git calls modelled: records them and can fail a chosen one."""

    def __init__(self, results: Path | None, fail: str = "") -> None:
        self.results = results
        self.fail = fail
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        self.calls.append(argv)
        joined = " ".join(argv)
        rc, out, err = 0, "", ""
        if self.fail and self.fail in joined:
            rc, err = 255, "ssh: Could not resolve hostname"
        elif argv[0] == "ssh" and "mktemp" in joined:
            out = ".cache/gate-remote.AbCd1234\n"
        elif argv[0] == "ssh" and " prepare " in f" {joined} ":
            out = "range\n"
        elif argv[:2] == ["git", "rev-parse"]:
            out = "b" * 40 + "\n"
        elif argv[:2] == ["git", "merge-base"]:
            out = "c" * 40 + "\n"
        elif argv[:3] == ["git", "bundle", "list-heads"]:
            out = f"{HEAD} HEAD\n"
        elif argv[0] == "scp" and argv[2:4] == ["-o", "BatchMode=yes"] and "-r" in argv:
            if self.results is None:
                rc, err = 1, "scp: no such file"
            else:
                dest = Path(argv[-1])
                dest.mkdir()
                for item in self.results.iterdir():
                    (dest / item.name).write_bytes(item.read_bytes())
        return subprocess.CompletedProcess(argv, rc, out, err)

    def guest_subcommands(self) -> list[str]:
        return [
            c[c.index("--") + 1]
            for c in self.calls
            if c[0] == "ssh"
            and "--" in c
            and c[c.index("--") + 1] in {"prepare", "run", "clean"}
        ]


def test_unreachable_guest_fails_closed_without_touching_anything(
    tmp_path: Path,
) -> None:
    guest = FakeGuest(None, fail="mktemp")
    with pytest.raises(legs.RemoteLegsError, match="cannot start a scratch"):
        legs.run_remote_legs(
            tmp_path, HEAD, "dev@nowhere", tmp_path, run=guest, out=lambda _: None
        )
    assert guest.guest_subcommands() == []


def test_success_cleans_the_scratch_and_failure_keeps_it(tmp_path: Path) -> None:
    ok = write_results(tmp_path / "ok")
    guest = FakeGuest(ok)
    work = tmp_path / "w1"
    work.mkdir()
    reasons, scratch = legs.run_remote_legs(
        tmp_path, HEAD, "dev@box", work, run=guest, out=lambda _: None
    )
    assert (reasons, scratch) == ([], "")
    assert guest.guest_subcommands() == ["prepare", "run", "clean"]

    bad = write_results(tmp_path / "bad", result={"hk_rc": "1"})
    guest = FakeGuest(bad)
    work = tmp_path / "w2"
    work.mkdir()
    reasons, scratch = legs.run_remote_legs(
        tmp_path, HEAD, "dev@box", work, run=guest, out=lambda _: None
    )
    assert reasons and scratch == ".cache/gate-remote.AbCd1234"
    assert guest.guest_subcommands() == ["prepare", "run"]


def test_missing_download_is_a_failed_gate(tmp_path: Path) -> None:
    guest = FakeGuest(None)
    work = tmp_path / "w"
    work.mkdir()
    with pytest.raises(legs.RemoteLegsError, match=r"results download .* failed"):
        legs.run_remote_legs(
            tmp_path, HEAD, "dev@box", work, run=guest, out=lambda _: None
        )


def test_concurrent_runs_get_distinct_workdirs(tmp_path: Path) -> None:
    one = legs.make_workdir(tmp_path, HEAD)
    two = legs.make_workdir(tmp_path, HEAD)
    assert one != two and one.is_dir() and two.is_dir()


@pytest.fixture
def receipt_env(tmp_path: Path, monkeypatch):
    receipt = tmp_path / "dotfiles-local-gates-v2"
    monkeypatch.delenv("CI", raising=False)
    # Never release the lane of a gate that runs this suite.
    monkeypatch.delenv("DOTFILES_GATE_HELD", raising=False)
    monkeypatch.delenv("DOTFILES_GATE_KEEP_LANE", raising=False)
    monkeypatch.setattr(receipt_mod, "in_guest", lambda: False)
    monkeypatch.setattr(receipt_mod, "clean_head", lambda root: HEAD)
    monkeypatch.setattr(receipt_mod, "gate_input_environment", lambda root: {})
    monkeypatch.setattr(receipt_mod, "run_host_steps", lambda env, root, tmp: None)
    monkeypatch.setattr(
        receipt_mod, "run_macos_host_tests", lambda env, root, tmp: None
    )
    monkeypatch.setattr(legs, "probe_guest", lambda guest, run=None: None)
    monkeypatch.setattr(receipt_mod, "remote_legs", lambda: legs)
    monkeypatch.setattr(legs, "guest_from_env", lambda env=None: "dev@box")
    return receipt


def test_receipt_written_only_when_every_remote_leg_passed(
    receipt_env, monkeypatch
) -> None:
    monkeypatch.setattr(legs, "run_remote_legs", lambda *a, **k: ([], ""))
    assert receipt_mod.run_remote_gates(receipt_env, Path.cwd()) == 0
    assert receipt_env.read_text() == HEAD + "\n"


FOCUS = scope_mod.stamp(HEAD, "c" * 40, ["tests/test_offload.py"])


@pytest.mark.parametrize(
    ("result", "focus", "needle"),
    [
        ({"pytest_receipt": "", "pytest_focused": FOCUS.strip()}, FOCUS, ""),
        ({"pytest_receipt": HEAD, "pytest_focused": ""}, FOCUS, ""),
        ({"pytest_receipt": "", "pytest_focused": ""}, FOCUS, "remote focused pytest"),
        (
            {"pytest_receipt": "", "pytest_focused": f"{HEAD} {'c' * 40} {'0' * 64}"},
            FOCUS,
            "remote focused pytest",
        ),
        (
            {"pytest_receipt": "", "pytest_focused": FOCUS.strip()},
            "",
            "remote full pytest",
        ),
    ],
)
def test_the_guest_must_prove_the_run_that_was_asked_for(
    tmp_path: Path, result: dict, focus: str, needle: str
) -> None:
    reasons = legs.evaluate(write_results(tmp_path, result=result), HEAD, focus)
    assert bool(reasons) == bool(needle)
    assert needle in "".join(reasons)


def test_a_focused_run_reaches_the_guest_and_writes_only_its_own_receipt(
    receipt_env, monkeypatch, tmp_path: Path
) -> None:
    guest = FakeGuest(
        write_results(
            tmp_path / "guest",
            result={"pytest_receipt": "", "pytest_focused": FOCUS.strip()},
        )
    )
    real = legs.run_remote_legs
    monkeypatch.setattr(
        legs, "run_remote_legs", lambda *a, **k: real(*a, run=guest, **k)
    )
    monkeypatch.setattr(receipt_mod, "plan_focus", lambda head, root: FOCUS)
    assert receipt_mod.run_remote_gates(receipt_env, Path.cwd()) == 0
    ran = next(c for c in guest.calls if c[0] == "ssh" and "run" in c)
    assert ran[-1] == "c" * 40
    assert not receipt_env.exists()
    focused = receipt_env.with_name(scope_mod.GATES_RECEIPT)
    assert focused.read_text() == FOCUS


@pytest.mark.parametrize("keep", [False, True])
def test_inherited_lane_freed_for_the_remote_wait_unless_kept(
    receipt_env, monkeypatch, tmp_path: Path, keep: bool
) -> None:
    """A standalone run frees its gate lane before the remote legs; under pr:ship the lane stays for the push."""
    slots = tmp_path / "slots"
    slots.mkdir()
    lock = slots / "s7.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    monkeypatch.setenv("DOTFILES_GATE_SLOTS_DIR", str(slots))
    monkeypatch.setenv("DOTFILES_GATE_HELD", f"s7:{fd}")
    if keep:
        monkeypatch.setenv("DOTFILES_GATE_KEEP_LANE", "1")
    seen = []

    def legs_run(*a, **k):
        probe = os.open(lock, os.O_RDONLY)
        try:
            fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
            seen.append("free")
        except BlockingIOError:
            seen.append("busy")
        finally:
            os.close(probe)
        return [], ""

    monkeypatch.setattr(legs, "run_remote_legs", legs_run)
    try:
        assert receipt_mod.run_remote_gates(receipt_env, Path.cwd()) == 0
    finally:
        os.close(fd)
    assert seen == ["busy" if keep else "free"]


def test_failed_remote_leg_writes_no_receipt(receipt_env, monkeypatch) -> None:
    monkeypatch.setattr(
        legs,
        "run_remote_legs",
        lambda *a, **k: (["remote hk check exited 1"], ".cache/x"),
    )
    with pytest.raises(SystemExit) as exc:
        receipt_mod.run_remote_gates(receipt_env, Path.cwd())
    assert "remote hk check exited 1" in str(exc.value)
    assert not receipt_env.exists()


def test_guest_error_writes_no_receipt_and_names_local_flag(
    receipt_env, monkeypatch
) -> None:
    def boom(*a, **k):
        raise legs.RemoteLegsError("ssh to dev@box failed")

    monkeypatch.setattr(legs, "run_remote_legs", boom)
    with pytest.raises(SystemExit) as exc:
        receipt_mod.run_remote_gates(receipt_env, Path.cwd())
    assert "--local" in str(exc.value) and not receipt_env.exists()


def test_head_moving_during_the_legs_writes_no_receipt(
    receipt_env, monkeypatch
) -> None:
    heads = iter([HEAD, "d" * 40])
    monkeypatch.setattr(receipt_mod, "clean_head", lambda root: next(heads))
    monkeypatch.setattr(legs, "run_remote_legs", lambda *a, **k: ([], ""))
    with pytest.raises(SystemExit, match="changed during"):
        receipt_mod.run_remote_gates(receipt_env, Path.cwd())
    assert not receipt_env.exists()


def test_existing_receipt_is_reused_without_touching_the_guest(
    receipt_env, monkeypatch
) -> None:
    receipt_env.write_text(HEAD + "\n")

    def never(*a, **k):
        raise AssertionError("guest must not be contacted")

    monkeypatch.setattr(legs, "run_remote_legs", never)
    assert receipt_mod.run_remote_gates(receipt_env, Path.cwd()) == 0


def test_option_looking_or_spaced_guest_is_refused() -> None:
    for bad in ("-oProxyCommand=x", "dev@box -p 1"):
        with pytest.raises(legs.RemoteLegsError, match="plain ssh target"):
            legs.guest_from_env({legs.GUEST_ENV: bad})


def test_failed_hk_plan_command_is_a_reason(tmp_path: Path) -> None:
    results = write_results(tmp_path, result={"plan_rc": "2"})
    assert any("plan command exited 2" in r for r in legs.evaluate(results, HEAD))


def test_scp_timeout_is_a_named_failure_with_the_kept_scratch(tmp_path: Path) -> None:
    class Hanging(FakeGuest):
        def __call__(self, argv, **kwargs):
            if argv[0] == "scp":
                raise subprocess.TimeoutExpired(argv, 600)
            return super().__call__(argv, **kwargs)

    work = tmp_path / "w"
    work.mkdir()
    with pytest.raises(legs.RemoteLegsError) as exc:
        legs.run_remote_legs(
            tmp_path, HEAD, "dev@box", work, run=Hanging(None), out=lambda _: None
        )
    assert "bundle transfer failed" in str(exc.value)
    assert "dev@box:.cache/gate-remote.AbCd1234" in str(exc.value)
    assert not (work / "head.bundle").exists()


def test_failed_cleanup_after_passing_legs_still_passes(tmp_path: Path) -> None:
    class CleanFails(FakeGuest):
        def __call__(self, argv, **kwargs):
            if argv[0] == "ssh" and "clean" in argv:
                return subprocess.CompletedProcess(argv, 255, "", "ssh: dropped")
            return super().__call__(argv, **kwargs)

    work = tmp_path / "w"
    work.mkdir()
    lines: list[str] = []
    reasons, scratch = legs.run_remote_legs(
        tmp_path,
        HEAD,
        "dev@box",
        work,
        run=CleanFails(write_results(tmp_path / "ok")),
        out=lines.append,
    )
    assert (reasons, scratch) == ([], "")
    assert any("not removed" in line for line in lines)


def test_every_doctor_summary_line_must_be_clean() -> None:
    assert legs.doctor_summary_error("0", "130 passed, 0 failed\n") == ""
    twice = "130 passed, 0 failed\n10 passed, 2 failed\n"
    assert legs.doctor_summary_error("0", twice)


def test_malformed_plan_records_are_a_named_failure() -> None:
    for plan in ({"steps": [None]}, {"steps": [{"name": "x", "reasons": [None]}]}):
        with pytest.raises(legs.RemoteLegsError, match="malformed step"):
            legs.excluded_steps(plan)


def test_failed_bundle_list_heads_is_not_reported_as_head_moved(tmp_path: Path) -> None:
    class ListHeadsFails(FakeGuest):
        def __call__(self, argv, **kwargs):
            if argv[:3] == ["git", "bundle", "list-heads"]:
                return subprocess.CompletedProcess(argv, 128, "", "fatal: bad bundle")
            return super().__call__(argv, **kwargs)

    work = tmp_path / "w"
    work.mkdir()
    with pytest.raises(legs.RemoteLegsError, match="list-heads failed"):
        legs.run_remote_legs(
            tmp_path,
            HEAD,
            "dev@box",
            work,
            run=ListHeadsFails(None),
            out=lambda _: None,
        )


def test_host_judging_steps_stay_local() -> None:
    assert {
        "private-paths",
        "codex-hooks-live",
        "plugin-load-health",
        "no-core-worktree",
        "pwf-worktree-plan",
        "codex-catalog-warmer",
        "project-harness-overrides",
    } == set(legs.MAC_ONLY_STEPS)


def test_probe_reports_an_unreachable_guest_in_bounded_time() -> None:
    seen: list[dict] = []

    def down(argv, **kwargs):
        seen.append(kwargs)
        return subprocess.CompletedProcess(argv, 255, "", "ssh: timed out")

    with pytest.raises(legs.RemoteLegsError, match="not reachable within 5s"):
        legs.probe_guest("dev@box", run=down)
    assert seen[0]["timeout"] <= 10

    def hangs(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 8)

    with pytest.raises(legs.RemoteLegsError, match="not reachable within 5s"):
        legs.probe_guest("dev@box", run=hangs)


def test_unreachable_guest_names_the_local_path_and_writes_no_receipt(
    receipt_env, monkeypatch
) -> None:
    def down(guest, run=None):
        raise legs.RemoteLegsError("guest dev@box not reachable within 5s")

    monkeypatch.setattr(legs, "probe_guest", down)
    with pytest.raises(SystemExit) as exc:
        receipt_mod.run_remote_gates(receipt_env, Path.cwd())
    text = str(exc.value)
    assert "pr:ship-gates --local" in text and "gate:slot" in text
    assert "DOTFILES_GATE_LOCAL=1" in text and "nothing fell back" in text
    assert not receipt_env.exists()


def _fake_pytest(xml: str, collected: int = 1, returncode: int = 0):
    """uv run pytest: --collect-only lists ids, the real run writes the junit file."""

    def run(argv, **kwargs):
        if "--collect-only" in argv:
            ids = "".join(f"tests/t.py::test_{i}\n" for i in range(collected))
            return subprocess.CompletedProcess(argv, 0, ids, "")
        Path(argv[argv.index("--junitxml") + 1]).write_text(xml)
        return subprocess.CompletedProcess(argv, returncode, "1 passed\n", "")

    return run


def _suite(*cases: str) -> str:
    return f"<testsuites><testsuite>{''.join(cases)}</testsuite></testsuites>"


def test_macos_subset_is_skipped_off_darwin(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(receipt_mod.sys, "platform", "linux")

    def never(*a, **k):
        raise AssertionError("must not run pytest off darwin")

    monkeypatch.setattr(receipt_mod.subprocess, "run", never)
    receipt_mod.run_macos_host_tests({}, tmp_path, tmp_path)


@pytest.mark.parametrize(
    ("xml", "collected", "returncode"),
    [
        (_suite(), 0, 0),
        (_suite("<testcase name='a'><skipped message='no'/></testcase>"), 1, 0),
        (
            _suite(
                "<testcase name='a'><skipped message='could not reach the Linux fixture'/></testcase>"
            ),
            1,
            0,
        ),
        (_suite("<testcase name='a'><failure/></testcase>"), 1, 0),
        (_suite("<testcase name='a'/>"), 2, 0),
        (_suite("<testcase name='a'/>"), 1, 1),
    ],
)
def test_macos_subset_needs_every_collected_case_to_run_and_pass(
    tmp_path: Path, monkeypatch, xml: str, collected: int, returncode: int
) -> None:
    monkeypatch.setattr(receipt_mod.sys, "platform", "darwin")
    monkeypatch.setattr(
        receipt_mod.subprocess, "run", _fake_pytest(xml, collected, returncode)
    )
    with pytest.raises(SystemExit):
        receipt_mod.run_macos_host_tests({}, tmp_path, tmp_path)


def test_macos_subset_floor_is_the_collected_count(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(receipt_mod.sys, "platform", "darwin")
    ok = _suite(
        "<testcase name='a'/>" * 3,
        "<testcase name='h'><skipped message='x needs herdr-app y'/></testcase>",
        "<testcase name='l'><skipped message='exercise the installed Linux launcher on pc'/></testcase>",
    )
    monkeypatch.setattr(receipt_mod.subprocess, "run", _fake_pytest(ok, 5))
    receipt_mod.run_macos_host_tests({}, tmp_path, tmp_path)
