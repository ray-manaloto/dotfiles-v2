"""Logic tests for tasks/py/ready_table.py (parsing, cell derivation, refresh, doctor row)."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "unix/home/.config/mise/lib"))
spec = importlib.util.spec_from_file_location(
    "ready_table", ROOT / "tasks/py/ready_table.py"
)
assert spec is not None and spec.loader is not None
rt = importlib.util.module_from_spec(spec)
sys.modules["ready_table"] = rt
spec.loader.exec_module(rt)

NOW = 2_000_000_000 * 1_000_000_000
HEAD = "a" * 40
INP = "1" * 40  # a smoke-inputs hash
INP2 = "2" * 40


def doctor(**statuses: str) -> dict:
    return {
        "errors": [],
        "checks": [
            {"name": k.replace("_", "-"), "status": v, "message": ""}
            for k, v in statuses.items()
        ],
    }


def receipt(**kw) -> dict:
    base = {
        "version": 1,
        "target": "proj-x",
        "timestamp": "t",
        "timestamp_unix_ns": NOW - 60 * 10**9,
        "head": HEAD,
        "steps": [{"id": "pin", "passed": True}],
        "ready": True,
        "rc": 0,
    }
    return {**base, **kw}


def smoke_receipt(**kw) -> dict:
    return receipt(
        **{
            "script_head": HEAD,
            "script_clean": True,
            "inputs_hash": INP,
            "script_inputs_hash": INP,
            **kw,
        }
    )


def test_remote_control_ignores_wrappers_and_other_executables():
    lines = [
        "11 /usr/local/bin/claude --remote-control --name build-tab",
        "12 docker exec -i x claude --remote-control --name wrapped",
        "13 bash -lc claude --remote-control quoted",
        "14 claude --resume abc",
        "claude --rc",
    ]
    assert rt.remote_control_sessions(lines) == ["build-tab", "registered"]


def test_remote_control_never_echoes_positional_prompt_text():
    lines = [
        "1 claude --remote-control sk-not-a-real-token-123",
        "2 claude --rc=named --name other",
        "3 claude --remote-control=eq-name",
    ]
    out = rt.remote_control_sessions(lines)
    assert "sk-not-a-real-token-123" not in out
    assert out == ["registered", "other", "eq-name"]


def test_parse_probe_reads_facts_doctor_and_ps():
    text = '@@p:launcher=ok\nnoise\n@@p:ps=claude --remote-control a\n@@DOCTOR@@\n{"errors":[],"checks":[]}\n@@END@@\n'
    facts, doc, ps = rt.parse_probe(text)
    assert (
        facts == {"launcher": "ok"}
        and doc == {"errors": [], "checks": []}
        and ps == ["claude --remote-control a"]
    )
    assert rt.parse_probe("@@DOCTOR@@\nnot json\n@@END@@")[1] is None


def test_doctor_cell_requires_zero_failures_and_permission_drift():
    ok = rt.doctor_cell(doctor(a="pass", claude_permission_drift="pass"), "", "0")
    assert ok["state"] == "ok"
    assert (
        rt.doctor_cell(doctor(a="fail", claude_permission_drift="pass"), "", "0")[
            "state"
        ]
        == "fail"
    )
    assert (
        "claude-permission-drift" in rt.doctor_cell(doctor(a="pass"), "", "0")["detail"]
    )
    assert rt.doctor_cell(None, "boom", "0")["state"] == "error"
    assert rt.doctor_cell({"errors": ["x"], "checks": []}, "", "0")["state"] == "fail"


GOOD = {"launcher": "ok", "mise": "ok", "git": "ok", "gh": "ok", "lease_age": "60"}


def test_ready_requires_authenticated_finish_in_guests():
    checks = doctor(claude_permission_drift="pass")
    for status in (None, "skipped", "fail", "pass"):
        if status:
            checks = doctor(claude_permission_drift="pass", gh_pr_finish_auth=status)
        result = rt.doctor_cell(checks, "", "0", require_lease=True)
        assert result["state"] == ("ok" if status == "pass" else "fail")
        assert "gh-pr-finish-auth" in result["detail"]


def test_ship_cell_host_and_guest_branches():
    checks = doctor(git_hooks_effective="pass")
    route = ("ok", "")
    host = rt.ship_cell("host", GOOD, route, checks)
    assert host["state"] == "ok"
    assert "git-hooks-effective" in host["detail"]
    assert (
        rt.ship_cell("host", {**GOOD, "gh": "unauthenticated"}, route, checks)["state"]
        == "fail"
    )
    assert (
        rt.ship_cell("host", {**GOOD, "launcher": "missing"}, route, checks)["state"]
        == "fail"
    )
    assert (
        rt.ship_cell("project", GOOD, ("not_yet", "G32-0"), checks)["state"]
        == "not_yet"
    )
    assert (
        rt.ship_cell("project", {**GOOD, "lease_age": "none"}, route, checks)["state"]
        == "fail"
    )
    assert (
        rt.ship_cell(
            "project", {**GOOD, "lease_age": str(rt.LEASE_MAX_AGE_S + 1)}, route, checks
        )["state"]
        == "fail"
    )
    assert rt.ship_cell("project", GOOD, route, checks)["state"] == "ok"


def test_ship_cell_requires_effective_hooks_even_with_working_credentials():
    for checks in (
        doctor(),
        doctor(git_hooks_effective="skipped"),
        doctor(git_hooks_effective="fail"),
    ):
        result = rt.ship_cell("project", GOOD, ("ok", ""), checks)
        assert result["state"] == "fail" and "git-hooks-effective" in result["detail"]
    assert rt.ship_cell("host", GOOD, ("ok", ""), None)["state"] == "error"


def test_reach_hint_names_the_launcher_for_the_target_kind():
    assert "vm:rc" in rt.reach_cell("vm", [], None)["detail"]
    assert "container:rc" in rt.reach_cell("project", [], None)["detail"]
    assert rt.reach_cell("vm", ["vm-claude"], None)["state"] == "ok"


def test_reach_cell():
    assert rt.reach_cell("project", ["a"], None)["state"] == "ok"
    assert rt.reach_cell("project", [], None)["state"] == "not_yet"
    assert rt.reach_cell("host", [], 2)["state"] == "ok"
    assert rt.reach_cell("host", [], 0)["state"] == "not_yet"
    assert rt.reach_cell("host", [], None)["state"] == "not_yet"


@pytest.mark.parametrize(
    ("kind", "facts", "rec", "state"),
    [
        ("host", {}, None, "error"),
        ("host", {"dotfiles_inputs": INP}, None, "error"),
        (
            "host",
            {"dotfiles_inputs": INP, "dotfiles_inputs_clean": "error"},
            smoke_receipt(),
            "error",
        ),
        (
            "host",
            {"dotfiles_inputs": INP, "dotfiles_inputs_clean": "yes"},
            None,
            "missing",
        ),
        (
            "vm",
            {"dotfiles_inputs": INP2, "dotfiles_inputs_clean": "yes"},
            smoke_receipt(),
            "stale",
        ),
        (
            "container",
            {"dotfiles_inputs": INP, "dotfiles_inputs_clean": "no"},
            smoke_receipt(),
            "stale",
        ),
        (
            "container",
            {"dotfiles_inputs": INP, "dotfiles_inputs_clean": "yes"},
            smoke_receipt(),
            "ok",
        ),
        # A different whole-repo HEAD no longer matters: only the smoke inputs decide it.
        (
            "container",
            {
                "dotfiles_inputs": INP,
                "dotfiles_inputs_clean": "yes",
                "dotfiles_head": "b" * 40,
            },
            smoke_receipt(head="c" * 40, script_head="d" * 40),
            "ok",
        ),
        # A receipt from before input hashing records nothing to compare: rerun.
        (
            "container",
            {"dotfiles_inputs": INP, "dotfiles_inputs_clean": "yes"},
            receipt(),
            "stale",
        ),
        # The smoke runs the caller's scripts: red unless the caller's inputs were the target's, tasks/cpp unedited.
        (
            "container",
            {"dotfiles_inputs": INP, "dotfiles_inputs_clean": "yes"},
            smoke_receipt(script_inputs_hash=INP2),
            "stale",
        ),
        (
            "container",
            {"dotfiles_inputs": INP, "dotfiles_inputs_clean": "yes"},
            smoke_receipt(script_clean=False),
            "stale",
        ),
        (
            "host",
            {"dotfiles_inputs": INP, "dotfiles_inputs_clean": "yes"},
            smoke_receipt(ready=False, steps=[{"id": "gcc", "passed": False}]),
            "fail",
        ),
        ("project", {"presets": "no"}, None, "exempt"),
        ("project", {"presets": "unknown"}, None, "error"),
        ("project", {"presets": "yes", "project_head": HEAD}, None, "missing"),
        ("project", {"presets": "yes", "project_head": "b" * 40}, receipt(), "stale"),
        (
            "project",
            {"presets": "yes", "project_head": HEAD},
            receipt(timestamp_unix_ns=NOW - 25 * 3600 * 10**9),
            "stale",
        ),
        (
            "project",
            {"presets": "yes", "project_head": HEAD},
            receipt(ready=False, steps=[{"id": "cert", "passed": False}]),
            "fail",
        ),
        ("project", {"presets": "yes", "project_head": HEAD}, receipt(), "ok"),
    ],
)
def test_cpp_cell(kind, facts, rec, state):
    assert rt.cpp_cell(kind, facts, rec, NOW, 24)["state"] == state


def test_parse_guest_accept_and_preset():
    out = "cpp:guest-accept: PASS pin ok\ncpp:guest-accept: FAIL cert nope\ncpp:guest-accept: p READY\n"
    steps, ready = rt.parse_guest_accept(out)
    assert (
        steps == [{"id": "pin", "passed": True}, {"id": "cert", "passed": False}]
        and ready
    )
    presets = json.dumps(
        {"configurePresets": [{"name": "hid", "hidden": True}, {"name": "dev-gcc"}]}
    )
    assert rt.first_configure_preset(presets) == "dev-gcc"
    assert rt.first_configure_preset("{") is None


def test_first_configure_preset_follows_includes():
    """cpp-core and shipkit keep their presets in an included file, as `cmake --list-presets` reads them."""
    files = {
        "cmake/presets/p.json": json.dumps(
            {
                "include": ["base.json"],
                "configurePresets": [{"name": "hid", "hidden": True}],
            }
        ),
        "cmake/presets/base.json": json.dumps({"configurePresets": [{"name": "dev"}]}),
    }
    seen: list[str] = []

    def read(path: str) -> str | None:
        seen.append(path)
        return files.get(path)

    top = json.dumps({"version": 10, "include": ["cmake/presets/p.json"]})
    assert rt.first_configure_preset(top, read) == "dev"
    assert seen == ["cmake/presets/p.json", "cmake/presets/base.json"]
    assert (
        rt.first_configure_preset(top) is None
    )  # no reader: includes are not followed
    # a cycle ends, and an include that leaves the project is never read
    loop = {"a.json": json.dumps({"include": ["a.json", "../x.json", "/etc/y"]})}
    seen.clear()
    assert rt.first_configure_preset(loop["a.json"], loop.get) is None
    assert "../x.json" not in seen and "/etc/y" not in seen
    # a diamond or self-include is read once per file, a NUL include is skipped, "..x.json" is in-project
    calls: list[str] = []
    wide = json.dumps({"include": ["a.json"] * 3 + ["b\u0000c.json", "..x.json"]})

    def counting(path: str) -> str | None:
        calls.append(path)
        return json.dumps({"include": ["a.json"] * 3}) if path == "a.json" else None

    assert rt.first_configure_preset(wide, counting) is None
    assert calls == ["a.json", "..x.json"]


def test_snapshot_findings_and_render():
    green = {"state": "ok", "detail": "", "receipt_age_seconds": None}
    red = {"state": "not_yet", "detail": "why", "receipt_age_seconds": None}
    snap = {
        "timestamp_unix_ns": NOW,
        "targets": [
            {
                "target": "mac",
                "cpp": green,
                "doctor": green,
                "ship": red,
                "reach": green,
            }
        ],
    }
    assert "mac ship not_yet: why" in rt.snapshot_findings(snap, NOW, 24)
    assert rt.snapshot_findings({**snap, "targets": []}, NOW + 25 * 3600 * 10**9, 24)[
        0
    ].startswith("snapshot is 25h old")
    assert "no ready:table snapshot" in rt.snapshot_findings(None, NOW, 24)[0]
    resp = {
        "targets": [
            {
                "target": "mac",
                "kind": "host",
                "cpp": green,
                "doctor": green,
                "ship": red,
                "reach": green,
                "ready": False,
            }
        ],
        "summary": {"targets": 1, "ready_targets": 0, "red_cells": 1},
    }
    text = rt.render(resp)
    assert (
        "mac" in text
        and "0/1 targets ready" in text
        and "mac ship: not_yet - why" in text
    )


def test_held_target_is_never_probed(monkeypatch):
    monkeypatch.setattr(rt.ls, "held_targets", lambda: ({"ctr-mac": "owner hold"}, "x"))
    monkeypatch.setattr(
        rt, "run", lambda *a, **k: pytest.fail("a held target must not be probed")
    )
    p = rt.probe_target("ctr-mac", ROOT, {"max_receipt_age_hours": 24}, ("ok", ""), NOW)
    assert {c["state"] for c in p.cells.values()} == {"held"}


def test_refresh_refuses_non_proj_and_held(monkeypatch, capsys):
    args = SimpleNamespace(
        refresh="not-a-target", root=str(ROOT), preset="", shipkit="", sync=False
    )
    assert rt.cmd_refresh(args) == 64
    monkeypatch.setattr(rt.ls, "held_targets", lambda: ({"proj-x": "hold"}, ""))
    assert rt.cmd_refresh(SimpleNamespace(**{**vars(args), "refresh": "proj-x"})) == 2
    assert "held" in capsys.readouterr().err


def test_refresh_stores_receipt_with_stubbed_accept(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(rt.ls, "held_targets", lambda: ({}, ""))
    monkeypatch.setattr(rt.ls, "discover_proj", lambda: (["proj-x"], ""))
    calls: list[list[str]] = []

    def fake_run(argv, stdin=None, timeout=0):
        calls.append(argv)
        if argv[-1] == "HEAD":
            return 0, HEAD + "\n", ""
        if argv[-1].endswith("CMakePresets.json"):
            return 0, json.dumps({"configurePresets": [{"name": "dev"}]}), ""
        write_sha_file(argv, HEAD)
        return 0, "cpp:guest-accept: PASS pin ok\ncpp:guest-accept: proj-x READY\n", ""

    monkeypatch.setattr(rt, "run", fake_run)
    args = SimpleNamespace(
        refresh="proj-x", root=str(ROOT), preset="", shipkit="/sk", sync=False
    )
    assert rt.cmd_refresh(args) == 0
    stored = json.loads(
        (tmp_path / "dotfiles-v2/ready-table/receipts/proj-x.json").read_text()
    )
    assert (
        stored["ready"]
        and stored["head"] == HEAD
        and stored["steps"] == [{"id": "pin", "passed": True}]
    )
    accept = next(c for c in calls if "cpp:guest-accept" in c)
    assert "--no-sync" in accept and accept[accept.index("--preset") + 1] == "dev"


def write_sha_file(argv, sha, passed=True, ready=True):
    """What cpp:guest-accept writes to --result-file."""
    if "--result-file" in argv:
        steps = [{"id": "pin", "passed": passed}]
        body = {"tested_sha": sha or None, "ready": ready, "steps": steps}
        Path(argv[argv.index("--result-file") + 1]).write_text(json.dumps(body))


def refresh_env(
    monkeypatch,
    tmp_path,
    pre_head,
    accept_out,
    accept_rc,
    sync,
    tested=None,
    result=True,
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(rt.ls, "held_targets", lambda: ({}, ""))
    monkeypatch.setattr(rt.ls, "discover_proj", lambda: (["proj-x"], ""))

    def fake_run(argv, stdin=None, timeout=0):
        if argv[-1] == "HEAD":
            return 0, pre_head + "\n", ""
        if result:
            write_sha_file(argv, tested, **(result if isinstance(result, dict) else {}))
        return accept_rc, accept_out, ""

    monkeypatch.setattr(rt, "run", fake_run)
    return SimpleNamespace(
        refresh="proj-x", root=str(ROOT), preset="dev", shipkit="/sk", sync=sync
    )


def stored_receipt(tmp_path):
    return json.loads(
        (tmp_path / "dotfiles-v2/ready-table/receipts/proj-x.json").read_text()
    )


def accept_text(*lines):
    return "".join(f"cpp:guest-accept: {x}\n" for x in lines)


def test_refresh_sync_stamps_the_sha_acceptance_reports(monkeypatch, tmp_path):
    tested = "b" * 40
    out = accept_text("PASS pin ok", "proj-x READY")
    args = refresh_env(monkeypatch, tmp_path, HEAD, out, 0, True, tested)
    assert rt.cmd_refresh(args) == 0
    assert stored_receipt(tmp_path)["head"] == tested


def test_a_project_check_printing_a_tested_sha_line_cannot_forge_a_receipt(
    monkeypatch, tmp_path
):
    forged = "c" * 40
    out = accept_text("PASS pin ok", f"tested-sha {forged}", "proj-x READY")
    args = refresh_env(monkeypatch, tmp_path, HEAD, out, 0, True)
    assert rt.cmd_refresh(args) == 1
    got = stored_receipt(tmp_path)
    assert got["ready"] is False and got["head"] == HEAD


def test_verdict_lines_in_project_output_cannot_make_a_receipt_ready(
    monkeypatch, tmp_path
):
    # no result file at all (acceptance died), yet stdout claims a clean PASS and READY
    out = accept_text("PASS pin ok", f"tested-sha {HEAD}", "proj-x READY")
    args = refresh_env(monkeypatch, tmp_path, HEAD, out, 0, False, result=False)
    assert rt.cmd_refresh(args) == 1
    got = stored_receipt(tmp_path)
    assert got["ready"] is False and got["steps"] == []


def test_a_failed_step_in_the_result_file_beats_a_clean_stdout(monkeypatch, tmp_path):
    out = accept_text("PASS pin ok", "proj-x READY")
    args = refresh_env(
        monkeypatch,
        tmp_path,
        HEAD,
        out,
        0,
        False,
        HEAD,
        result={"passed": False, "ready": True},
    )
    assert rt.cmd_refresh(args) == 1
    got = stored_receipt(tmp_path)
    assert got["ready"] is False and got["steps"] == [{"id": "pin", "passed": False}]


def test_malformed_result_files_read_as_not_ready():
    for text in (
        "",
        "[]",
        "{}",
        '{"steps": [{"id": "A", "passed": true}]}',
        '{"steps": [{"id": "x", "passed": "true"}], "ready": true}',
    ):
        assert rt.parse_accept_result(text)[1] is False


def test_refresh_sync_without_a_reported_sha_is_not_ready(monkeypatch, tmp_path):
    # a newer HEAD that merely held still must not be stamped: acceptance never said it tested it
    out = accept_text("PASS pin ok", "proj-x READY")
    args = refresh_env(monkeypatch, tmp_path, HEAD, out, 0, True)
    assert rt.cmd_refresh(args) == 1
    got = stored_receipt(tmp_path)
    assert got["head"] == HEAD and got["ready"] is False


def test_refresh_no_sync_with_a_different_tested_sha_is_stale(monkeypatch, tmp_path):
    after = "b" * 40
    out = accept_text("PASS pin ok", "proj-x READY")
    args = refresh_env(monkeypatch, tmp_path, HEAD, out, 0, False, after)
    assert rt.cmd_refresh(args) == 1
    got = stored_receipt(tmp_path)
    assert got["head"] == HEAD and got["ready"] is False
    facts = {"presets": "yes", "project_head": after}
    assert rt.cpp_cell("project", facts, got, NOW, 24 * 10**6)["state"] == "stale"


def test_failed_acceptance_overwrites_a_previous_ready_receipt(monkeypatch, tmp_path):
    out = accept_text("FAIL cert (exit 1)", "proj-x NOT READY (failed: cert)")
    args = refresh_env(monkeypatch, tmp_path, HEAD, out, 1, False)
    path = tmp_path / "dotfiles-v2/ready-table/receipts/proj-x.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"version": 1, "ready": True, "head": HEAD}))
    assert rt.cmd_refresh(args) == 1
    assert stored_receipt(tmp_path)["ready"] is False


def test_second_refresh_of_one_target_is_refused(monkeypatch, tmp_path):
    import fcntl

    args = refresh_env(monkeypatch, tmp_path, HEAD, "", 0, False)
    lock_dir = tmp_path / "dotfiles-v2/ready-table/locks"
    lock_dir.mkdir(parents=True)
    with open(lock_dir / "proj-x.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert rt.cmd_refresh(args) == 2


def test_wrong_shape_presets_give_no_preset_not_a_traceback():
    for text in ("[]", '"x"', "null", '{"configurePresets": {"a": 1}}', "{"):
        assert rt.first_configure_preset(text) is None
    assert rt.first_configure_preset('{"configurePresets":[{"name":"dev"}]}') == "dev"


def test_guest_argv_probe_never_prints_a_credential(tmp_path):
    import subprocess

    secret = "ghp_" + "NOTAREALTOKEN123"
    procs = {
        "11": ["claude", "--rc", "--name", "real-tab"],
        "12": ["curl", "-H", f"Authorization: Bearer {secret}", "https://x"],
        "13": ["claude", "-p", f"use {secret} and --rc", "--name", secret + " x"],
        "14": ["/usr/bin/claude", f"--remote-control={secret}"],
    }
    for pid, argv in procs.items():
        d = tmp_path / pid
        d.mkdir()
        (d / "cmdline").write_bytes("\0".join(argv).encode() + b"\0")
    done = subprocess.run(
        [sys.executable, "-I", "-c", rt.ARGV_PY],
        env={"ARGV_PROC": str(tmp_path)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert secret not in done.stdout and "curl" not in done.stdout
    assert done.stdout.splitlines()[-1] == "probe:ok"
    lines = done.stdout.splitlines()[:-1]
    assert sorted(rt.remote_control_sessions(lines)) == [
        "real-tab",
        "registered",
        "registered",
    ] or sorted(rt.remote_control_sessions(lines)) == ["real-tab", "registered"]


def test_guest_argv_probe_ignores_host_processes_outside_its_cgroup(tmp_path):
    import subprocess

    ctr, host = "0::/system.slice/docker-abc.scope", "0::/user.slice/session-1.scope"
    (tmp_path / "self").mkdir()
    (tmp_path / "self/cgroup").write_text(ctr + "\n")
    for pid, cg, argv in (
        ("21", ctr, ["claude", "--rc", "--name", "in-ctr"]),
        ("22", host, ["claude", "--rc", "--name", "on-host"]),
    ):
        d = tmp_path / pid
        d.mkdir()
        (d / "cgroup").write_text(cg + "\n")
        (d / "cmdline").write_bytes("\0".join(argv).encode() + b"\0")

    def probe(scope_env):
        return subprocess.run(
            [sys.executable, "-I", "-c", rt.ARGV_PY],
            env={"ARGV_PROC": str(tmp_path), **scope_env},
            capture_output=True,
            text=True,
        )

    done = probe({"ARGV_SCOPE": "cgroup"})
    assert rt.remote_control_sessions(done.stdout.splitlines()) == ["in-ctr"]
    assert "on-host" not in done.stdout
    # a root cgroup cannot separate guest from host: fail closed, no probe:ok
    (tmp_path / "self/cgroup").write_text("0::/\n")
    bad = probe({"ARGV_SCOPE": "cgroup"})
    assert bad.returncode != 0 and "probe:ok" not in bad.stdout
    # a cgroup v1 / hybrid root line is just as unusable
    (tmp_path / "self/cgroup").write_text("12:cpu:/\n0::/system.slice/x.scope\n")
    v1 = probe({"ARGV_SCOPE": "cgroup"})
    assert v1.returncode != 0 and "probe:ok" not in v1.stdout


def test_remote_control_subcommand_only_at_argv_position_one():
    assert rt.remote_control_sessions(["claude -p remote-control"]) == []
    assert rt.remote_control_sessions(["claude remote-control"]) == ["registered"]


def test_doctor_row_modes(tmp_path, monkeypatch):
    (tmp_path / "unix/home/.config/mise/assets").mkdir(parents=True)
    policy = tmp_path / "unix/home/.config/mise/assets/ready-table-policy.json"
    snap = {
        "timestamp_unix_ns": NOW + 10**18,
        "targets": [
            {
                "target": "pc",
                "cpp": {"state": "undefined", "detail": "d"},
                "doctor": {"state": "ok"},
                "ship": {"state": "ok"},
                "reach": {"state": "ok"},
            }
        ],
    }
    (tmp_path / "snap.json").write_text(json.dumps(snap))
    args = SimpleNamespace(root=str(tmp_path))
    for mode, rc in (("warn", 0), ("fail", 1)):
        policy.write_text(
            json.dumps(
                {
                    "doctor_mode": mode,
                    "max_receipt_age_hours": 24,
                    "max_snapshot_age_hours": 24,
                    "snapshot": "snap.json",
                }
            )
        )
        assert rt.cmd_doctor(args) == rc
    policy.write_text("{}")
    with pytest.raises(SystemExit):
        rt.cmd_doctor(args)


def test_ctr_mac_and_pc_guests_are_held_whatever_the_hold_file_says():
    assert rt.effective_hold("ctr-mac", {}) is not None
    assert rt.effective_hold("proj-x", {"pc": "maintenance"}) is not None
    assert rt.effective_hold("proj-x", {}) is None
    assert rt.effective_hold("mac", {}) is None


def test_missing_doctor_dir_is_an_error_not_a_green(monkeypatch):
    monkeypatch.setattr(rt.ls, "held_targets", lambda: ({}, ""))
    out = (
        "@@p:launcher=ok\n@@p:mise=ok\n@@p:git=ok\n@@p:gh=ok\n@@p:presets=unknown\n@@p:doctor_dir=missing\n"
        "@@DOCTOR@@\n\n@@END@@\n"
    )
    monkeypatch.setattr(rt, "run", lambda *a, **k: (0, out, ""))
    p = rt.probe_target("pc", ROOT, {"max_receipt_age_hours": 24}, ("ok", ""), NOW)
    assert p.cells["doctor"]["state"] == "error"


def test_nonzero_doctor_exit_is_red_whatever_the_json_says():
    good = doctor(a="pass", claude_permission_drift="pass")
    assert rt.doctor_cell(good, "", "0")["state"] == "ok"
    assert rt.doctor_cell(good, "", "1")["state"] == "fail"
    assert rt.doctor_cell(good, "", "?")["state"] == "fail"


def test_receipt_step_passed_must_be_bool_true():
    facts = {"presets": "yes", "project_head": HEAD}
    for bad in ("false", "true", 1, None):
        r = receipt(steps=[{"id": "pin", "passed": bad}])
        assert rt.cpp_cell("project", facts, r, NOW, 24)["state"] != "ok"
    r = receipt(steps=[{"id": "pin", "passed": False}])
    assert rt.cpp_cell("project", facts, r, NOW, 24)["state"] == "fail"


def test_corrupt_or_future_receipt_is_never_green():
    facts = {"presets": "yes", "project_head": HEAD}
    assert rt.cpp_cell("project", facts, {"head": HEAD}, NOW, 24)["state"] == "error"
    future = receipt(timestamp_unix_ns=NOW + 10**15)
    assert rt.cpp_cell("project", facts, future, NOW, 24)["state"] == "stale"
    assert rt.cpp_cell("project", facts, receipt(steps=[]), NOW, 24)["state"] == "fail"


def test_snapshot_findings_catch_empty_corrupt_and_errored_snapshots():
    ok = {"state": "ok", "detail": ""}
    row = lambda n: {"target": n, "cpp": ok, "doctor": ok, "ship": ok, "reach": ok}  # noqa: E731
    full = [row(n) for n in rt.REQUIRED_TARGETS]
    assert (
        rt.snapshot_findings({"timestamp_unix_ns": NOW, "targets": full}, NOW, 24) == []
    )
    assert rt.snapshot_findings({"timestamp_unix_ns": NOW, "targets": []}, NOW, 24)
    assert any(
        "errors" in f
        for f in rt.snapshot_findings(
            {"timestamp_unix_ns": NOW, "targets": full, "errors": [{"code": "x"}]},
            NOW,
            24,
        )
    )
    assert rt.snapshot_findings({"timestamp_unix_ns": NOW, "targets": "x"}, NOW, 24)
    assert rt.snapshot_findings({"timestamp_unix_ns": NOW, "targets": [1]}, NOW, 24)
    assert rt.snapshot_findings({"targets": full}, NOW, 24)


def test_run_kills_the_whole_process_group_on_timeout():
    rc, _, err = rt.run(["sh", "-c", "sleep 30 & sleep 30"], timeout=1)
    assert rc == 124 and "timed out" in err


def test_a_crashing_probe_becomes_error_cells():
    class Boom:
        def result(self):
            raise RuntimeError("boom")

    p = rt.safe_result(Boom(), "proj-x")
    assert {c["state"] for c in p.cells.values()} == {"error"}


def test_host_reach_accepts_a_remote_control_session():
    assert rt.reach_cell("host", ["a"], 0)["state"] == "ok"


def test_refresh_refuses_a_guest_on_a_held_pc(monkeypatch, capsys):
    monkeypatch.setattr(rt.ls, "held_targets", lambda: ({"pc": "maintenance"}, ""))
    monkeypatch.setattr(
        rt.ls, "discover_proj", lambda: pytest.fail("must not touch pc")
    )
    args = SimpleNamespace(
        refresh="proj-x", root=str(ROOT), preset="", shipkit="", sync=False
    )
    assert rt.cmd_refresh(args) == 2
    assert "held" in capsys.readouterr().err
    assert rt.effective_hold("ctr-pc", {"pc": "x"}) is not None


def test_refresh_smoke_stores_a_receipt_for_a_host(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(rt.ls, "held_targets", lambda: ({}, ""))
    sent: list[str | None] = []

    def fake_run(argv, stdin=None, timeout=0):
        sent.append(stdin)
        if stdin and "rev-parse --verify HEAD" in stdin:
            return 0, f"{HEAD}\n{INP}\nclean\n", ""
        return (
            0,
            "cpp:smoke: PASS reflection\ncpp:smoke: FAIL gcc\ncpp:smoke: NOT READY (failed: gcc)\n",
            "",
        )

    monkeypatch.setattr(rt, "run", fake_run)
    args = SimpleNamespace(
        refresh="vm", root=str(ROOT), preset="", shipkit="", sync=False
    )

    assert rt.cmd_refresh(args) == 1
    stored = json.loads(
        (tmp_path / "dotfiles-v2/ready-table/receipts/vm.json").read_text()
    )
    assert stored["head"] == HEAD and stored["ready"] is False
    # The caller's scripts are recorded apart from the target's head.
    assert re.fullmatch("[0-9a-f]{40}", stored["script_head"])
    assert stored["inputs_hash"] == INP
    assert re.fullmatch("[0-9a-f]{40}", stored["script_inputs_hash"])
    assert isinstance(stored["script_clean"], bool)
    assert stored["steps"] == [
        {"id": "reflection", "passed": True},
        {"id": "gcc", "passed": False},
    ]
    # The task text itself travels to the target, so it needs no checkout that already has it.
    assert any(x and "cpp:smoke" in x and "CPP_SMOKE_REFLECTION" in x for x in sent)

    # A target checkout with uncommitted smoke-input edits refuses to refresh before running smoke.
    monkeypatch.setattr(
        rt,
        "run",
        lambda *_a, **_kw: (0, f"{HEAD}\n{INP}\ndirty\n", ""),
    )
    assert rt.cmd_refresh(args) == 2


def test_repo_policy_exempts_the_minimal_pc_host(monkeypatch, capsys):
    policy = rt.load_policy(ROOT)
    assert policy["runtime_hosts"] == {"pc": "n/a: runtime host"}
    # No probe or build is needed to read an exempt cell, and refreshing it runs nothing.
    monkeypatch.setattr(rt.ls, "held_targets", lambda: ({}, ""))
    out = "@@p:launcher=ok\n@@p:doctor_dir=missing\n@@DOCTOR@@\n\n@@END@@\n"
    monkeypatch.setattr(rt, "run", lambda *a, **k: (0, out, ""))
    p = rt.probe_target("pc", ROOT, policy, ("ok", ""), NOW)
    for cond in ("cpp", "ship", "reach"):
        assert p.cells[cond]["state"] == "exempt"
        assert p.cells[cond]["detail"] == "n/a: runtime host"
    assert p.cells["doctor"]["state"] == "error"  # doctor (b) still applies

    def boom(*a, **k):
        raise AssertionError("an exempt target must not run anything")

    monkeypatch.setattr(rt, "run", boom)
    args = SimpleNamespace(
        refresh="pc", root=str(ROOT), preset="", shipkit="", sync=False
    )
    assert rt.cmd_refresh(args) == 2
    assert "runtime host" in capsys.readouterr().err


def test_runtime_host_keeps_n_a_cells_when_its_probe_fails(monkeypatch):
    monkeypatch.setattr(rt.ls, "held_targets", lambda: ({}, ""))
    monkeypatch.setattr(rt, "run", lambda *a, **k: (255, "", "unreachable"))
    p = rt.probe_target("pc", ROOT, rt.load_policy(ROOT), ("ok", ""), NOW)
    for cond in ("cpp", "ship", "reach"):
        assert p.cells[cond]["state"] == "exempt"
    assert p.cells["doctor"]["state"] == "error"


def test_load_policy_rejects_an_exemption_without_a_reason(tmp_path):
    path = tmp_path / rt.POLICY_PATH
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "doctor_mode": "warn",
                "max_receipt_age_hours": 24,
                "max_snapshot_age_hours": 24,
                "runtime_hosts": {"pc": ""},
            }
        )
    )
    with pytest.raises(SystemExit):
        rt.load_policy(tmp_path)


def test_smoke_script_aborts_before_any_write_when_mktemp_fails(tmp_path):
    import os
    import subprocess

    root = tmp_path / "root"
    (root / "tasks/cpp").mkdir(parents=True)
    sentinel = tmp_path / "smoke-ran"
    (root / "tasks/cpp/reflection").write_text("echo r\n")
    (root / "tasks/cpp/smoke").write_text(f'touch "{sentinel}"\n')
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "mktemp").write_text("#!/bin/sh\nexit 1\n")
    (fake / "mktemp").chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"}
    done = subprocess.run(
        ["bash", "-c", rt.smoke_script(root)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert done.returncode != 0 and not sentinel.exists()
    assert not (tmp_path / "reflection").exists() and not (tmp_path / "smoke").exists()


def test_refresh_smoke_refuses_the_held_mac_container(monkeypatch, capsys):
    monkeypatch.setattr(rt.ls, "held_targets", lambda: ({}, ""))
    args = SimpleNamespace(
        refresh="ctr-mac", root=str(ROOT), preset="", shipkit="", sync=False
    )

    assert rt.cmd_refresh(args) == 2
    assert "held" in capsys.readouterr().err


def _git_repo(tmp_path: Path, **edits: str) -> Path:
    repo = tmp_path / "repo"
    for path in rt.INPUT_PATHS:
        if path == "unix/home/.config/mise/conf.d":
            continue  # exercise missing conf.d first; test adds a fragment below
        target = repo / path
        if path == "tasks/cpp":
            target = target / "smoke"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{path}\n")
    for path, text in edits.items():
        (repo / path).write_text(text)
    for cmd in (
        ["init", "-q"],
        ["add", "-A"],
        ["-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "x"],
    ):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True)
    return repo


def test_inputs_hash_python_and_shell_forms_agree_and_ignore_unrelated_commits(
    tmp_path,
):
    repo = _git_repo(tmp_path)
    py = rt.caller_inputs_hash(repo)
    sh = subprocess.run(
        ["bash", "-c", rt.INPUTS_SH],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert py == sh and re.fullmatch("[0-9a-f]{40}", py)
    # A merge that touches none of the inputs keeps the hash; touching one changes it.
    (repo / "README.md").write_text("unrelated\n")
    (repo / "tasks/cpp/smoke").write_text("edited\n")
    for cmd in (["add", "README.md"],):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=a@b",
            "-c",
            "user.name=t",
            "-C",
            str(repo),
            "commit",
            "-qm",
            "docs",
        ],
        check=True,
    )
    assert rt.caller_inputs_hash(repo) == py
    subprocess.run(["git", "-C", str(repo), "add", "tasks/cpp/smoke"], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=a@b",
            "-c",
            "user.name=t",
            "-C",
            str(repo),
            "commit",
            "-qm",
            "smoke",
        ],
        check=True,
    )
    after_smoke = rt.caller_inputs_hash(repo)
    assert after_smoke != py
    # Adding a mise conf.d fragment also updates both Python and shell hashes.
    frag = repo / "unix/home/.config/mise/conf.d/cpp/mise.toml"
    frag.parent.mkdir(parents=True, exist_ok=True)
    frag.write_text("[tools]\n")
    subprocess.run(
        ["git", "-C", str(repo), "add", "unix/home/.config/mise/conf.d"], check=True
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=a@b",
            "-c",
            "user.name=t",
            "-C",
            str(repo),
            "commit",
            "-qm",
            "confd",
        ],
        check=True,
    )
    after_confd = rt.caller_inputs_hash(repo)
    sh2 = subprocess.run(
        ["bash", "-c", rt.INPUTS_SH],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert after_confd == sh2 and after_confd != after_smoke
    # Changing docker/ubuntu/Dockerfile also changes the hash so rebuilt ctr-pc images re-smoke.
    (repo / "docker/ubuntu/Dockerfile").write_text("FROM ubuntu:26.10\n")
    subprocess.run(
        ["git", "-C", str(repo), "add", "docker/ubuntu/Dockerfile"], check=True
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=a@b",
            "-c",
            "user.name=t",
            "-C",
            str(repo),
            "commit",
            "-qm",
            "dockerfile",
        ],
        check=True,
    )
    assert rt.caller_inputs_hash(repo) != after_confd


def test_caller_scripts_treats_untracked_inputs_as_dirty_even_with_git_config_no(
    tmp_path,
):
    repo = _git_repo(tmp_path)
    subprocess.run(
        ["git", "-C", str(repo), "config", "status.showUntrackedFiles", "no"],
        check=True,
    )
    assert rt.caller_scripts(repo)[1] is True
    (repo / "tasks/cpp/untracked").write_text("local only\n")
    assert rt.caller_scripts(repo)[1] is False


def _refresh_if_changed(
    monkeypatch, tmp_path, stored, target_inputs, caller, target_clean=True
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(rt.time, "time_ns", lambda: NOW)
    monkeypatch.setattr(rt.ls, "held_targets", lambda: ({}, ""))
    monkeypatch.setattr(rt, "caller_scripts", lambda root: (HEAD, True, caller))
    monkeypatch.setattr(
        rt, "target_head_and_inputs", lambda *a: (HEAD, target_inputs, target_clean)
    )
    if stored is not None:
        rt.write_json(rt.state_dir() / "receipts" / "vm.json", stored)
    refreshed = []
    monkeypatch.setattr(
        rt, "refresh_locked", lambda args: refreshed.append(args.refresh) or 0
    )
    args = SimpleNamespace(refresh_if_changed="vm", root=str(ROOT), refresh="")
    return rt.cmd_refresh_if_changed(args), refreshed


@pytest.mark.parametrize(
    ("stored", "target", "caller", "refreshes"),
    [
        (smoke_receipt(), INP, INP, False),  # nothing the smoke depends on changed
        (None, INP, INP, True),  # never refreshed
        (
            smoke_receipt(),
            INP2,
            INP2,
            True,
        ),  # a pin or smoke script changed on the target
        (smoke_receipt(inputs_hash=INP2, script_inputs_hash=INP2), INP, INP, True),
        # A checkout whose inputs are not the target's cannot produce a receipt that counts: skip, never loop.
        (smoke_receipt(), INP, INP2, False),
        (smoke_receipt(script_clean=False), INP, INP, True),
        (
            smoke_receipt(ready=False, steps=[{"id": "gcc", "passed": False}]),
            INP,
            INP,
            True,
        ),
        (receipt(), INP, INP, True),  # a pre-hash receipt
        # past max_receipt_age_hours or dated in the future or missing steps -> refreshes to match cpp_cell
        (smoke_receipt(timestamp_unix_ns=1), INP, INP, True),
        (smoke_receipt(timestamp_unix_ns=NOW + 120 * 10**9), INP, INP, True),
        (smoke_receipt(steps=[]), INP, INP, True),
    ],
)
def test_refresh_if_changed_only_runs_when_the_input_hash_changed(
    monkeypatch, tmp_path, stored, target, caller, refreshes
):
    rc, refreshed = _refresh_if_changed(monkeypatch, tmp_path, stored, target, caller)
    assert rc == 0
    assert refreshed == (["vm"] if refreshes else [])


def test_refresh_if_changed_leaves_held_and_non_smoke_targets_alone(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(rt.ls, "held_targets", lambda: ({"vm": "maintenance"}, ""))
    monkeypatch.setattr(
        rt,
        "target_head_and_inputs",
        lambda *a: pytest.fail("must not touch a held target"),
    )
    args = SimpleNamespace(refresh_if_changed="vm", root=str(ROOT), refresh="")
    assert rt.cmd_refresh_if_changed(args) == 0
    assert "held" in capsys.readouterr().out
    args.refresh_if_changed = "proj-x"
    assert rt.cmd_refresh_if_changed(args) == 64


def test_refresh_if_changed_skips_when_target_smoke_inputs_are_dirty(
    monkeypatch, tmp_path, capsys
):
    rc, refreshed = _refresh_if_changed(
        monkeypatch, tmp_path, smoke_receipt(), INP, INP, target_clean=False
    )
    assert rc == 0
    assert refreshed == []
    assert "local edits" in capsys.readouterr().out


def test_run_kills_child_process_group_on_sigterm_and_works_in_threads(tmp_path):
    import os
    import signal
    import threading
    import time

    # Worker threads (used by cmd_table's ThreadPoolExecutor) must not touch signal handlers.
    thread_rc: list[int] = []
    t = threading.Thread(target=lambda: thread_rc.append(rt.run(["true"])[0]))
    t.start()
    t.join(timeout=5)
    assert thread_rc == [0]

    # On the main thread, SIGTERM during run() kills the new-session child process group before exiting 143.
    pid_file = tmp_path / "child.pid"
    ready = tmp_path / "child.ready"
    prev = signal.getsignal(signal.SIGTERM)
    main_tid = threading.get_ident()
    timer: threading.Timer | None = None
    child_pid: int | None = None
    try:
        # Isolate from earlier tests in the same xdist worker that mutate process SIGTERM.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)

        def _send_term() -> None:
            deadline = time.monotonic() + 5.0
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            signal.pthread_kill(main_tid, signal.SIGTERM)

        timer = threading.Timer(0.05, _send_term)
        timer.start()
        with pytest.raises(SystemExit) as exc:
            rt.run(
                [
                    sys.executable,
                    "-c",
                    "import os, pathlib, signal, sys, time; "
                    "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                    "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); "
                    "pathlib.Path(sys.argv[2]).touch(); time.sleep(60)",
                    str(pid_file),
                    str(ready),
                ]
            )
        assert exc.value.code == 143
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
        child_pid = int(pid_file.read_text())
        with pytest.raises(ProcessLookupError):
            os.killpg(child_pid, 0)
    finally:
        if timer is not None:
            timer.join(timeout=5)
        if child_pid is not None:
            with contextlib.suppress(OSError):
                os.killpg(child_pid, signal.SIGKILL)
        signal.signal(signal.SIGTERM, prev)


def test_probe_script_fails_closed_when_doctor_dir_has_no_git_head(tmp_path):
    not_a_repo = tmp_path / "plain dir"
    not_a_repo.mkdir()
    script = (
        f"GH_MODE=host\nPS_MODE=0\nARGV_PY=''\nDOCTOR_DIR={shlex.quote(str(not_a_repo))}\n"
        + rt.PROBE_SCRIPT
    )
    res = subprocess.run(
        ["bash", "-s"], input=script, capture_output=True, text=True, check=False
    )
    assert res.returncode == 0
    assert "@@DOCTOR@@" in res.stdout
    facts, _, _ = rt.parse_probe(res.stdout)
    assert facts.get("doctor_dir") != "missing"
    assert facts.get("dotfiles_head", "") == ""
    assert facts.get("dotfiles_inputs", "") == ""
    assert facts.get("dotfiles_inputs_clean", "") == ""
    cell = rt.cpp_cell("host", facts, None, NOW, 24)
    assert cell["state"] == "error"

    repo = _git_repo(tmp_path / "clean")
    clean_script = (
        f"GH_MODE=host\nPS_MODE=0\nARGV_PY=''\nDOCTOR_DIR={shlex.quote(str(repo))}\n"
        + rt.PROBE_SCRIPT
    )
    clean_res = subprocess.run(
        ["bash", "-s"], input=clean_script, capture_output=True, text=True, check=False
    )
    assert clean_res.returncode == 0
    clean_facts, _, _ = rt.parse_probe(clean_res.stdout)
    assert clean_facts["dotfiles_inputs_clean"] == "yes"
    (repo / "docker/ubuntu/Dockerfile").write_text("edited locally\n")
    dirty_res = subprocess.run(
        ["bash", "-s"], input=clean_script, capture_output=True, text=True, check=False
    )
    assert dirty_res.returncode == 0
    dirty_facts, _, _ = rt.parse_probe(dirty_res.stdout)
    assert dirty_facts["dotfiles_inputs_clean"] == "no"
    stale_cell = rt.cpp_cell(
        "host",
        dirty_facts,
        smoke_receipt(
            inputs_hash=dirty_facts["dotfiles_inputs"],
            script_inputs_hash=dirty_facts["dotfiles_inputs"],
        ),
        NOW,
        24,
    )
    assert stale_cell["state"] == "stale"
    # target_head_and_inputs also distinguishes non-git, clean, and dirty target checkouts.
    assert rt.target_head_and_inputs("mac", not_a_repo, ["bash", "-s"]) == (
        "",
        "",
        False,
    )
    head, inp, clean = rt.target_head_and_inputs("mac", repo, ["bash", "-s"])
    assert head and inp == dirty_facts["dotfiles_inputs"] and clean is False
    (repo / "docker/ubuntu/Dockerfile").write_text("docker/ubuntu/Dockerfile\n")
    head2, inp2, clean2 = rt.target_head_and_inputs("mac", repo, ["bash", "-s"])
    assert head2 == head and inp2 == inp and clean2 is True


def test_probe_script_and_target_inputs_reject_enclosing_repo_but_accept_worktree(
    tmp_path,
):
    repo = _git_repo(tmp_path / "main-repo")
    nested = repo / "nested-plain"
    nested.mkdir()
    nested_script = (
        f"GH_MODE=host\nPS_MODE=0\nARGV_PY=''\nDOCTOR_DIR={shlex.quote(str(nested))}\n"
        + rt.PROBE_SCRIPT
    )
    res = subprocess.run(
        ["bash", "-s"], input=nested_script, capture_output=True, text=True, check=False
    )
    assert res.returncode == 0
    facts, _, _ = rt.parse_probe(res.stdout)
    assert facts.get("doctor_dir") != "missing"
    assert facts.get("dotfiles_head", "") == ""
    assert facts.get("dotfiles_inputs", "") == ""
    assert rt.cpp_cell("host", facts, None, NOW, 24)["state"] == "error"
    assert rt.target_head_and_inputs("mac", nested, ["bash", "-s"]) == ("", "", False)

    wt = tmp_path / "linked-wt"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "wt-probe", str(wt)],
        check=True,
    )
    wt_script = (
        f"GH_MODE=host\nPS_MODE=0\nARGV_PY=''\nDOCTOR_DIR={shlex.quote(str(wt))}\n"
        + rt.PROBE_SCRIPT
    )
    wt_res = subprocess.run(
        ["bash", "-s"], input=wt_script, capture_output=True, text=True, check=False
    )
    assert wt_res.returncode == 0
    wt_facts, _, _ = rt.parse_probe(wt_res.stdout)
    assert rt.HEX40.match(wt_facts.get("dotfiles_inputs", ""))
    assert wt_facts.get("dotfiles_inputs_clean") == "yes"
    wt_head, wt_inp, wt_clean = rt.target_head_and_inputs("mac", wt, ["bash", "-s"])
    assert wt_head and wt_inp == wt_facts["dotfiles_inputs"] and wt_clean is True


def test_main_rejects_conflicting_refresh_and_refresh_if_changed():
    with pytest.raises(SystemExit) as exc:
        rt.main(["table", "--refresh", "vm", "--refresh-if-changed", "mac"])
    assert exc.value.code == 2


def test_cmd_refresh_smoke_marks_script_dirty_when_caller_changes_during_read(
    monkeypatch, tmp_path
):
    root = tmp_path / "repo"
    (root / "tasks/cpp").mkdir(parents=True)
    (root / "tasks/cpp/reflection").write_text("echo refl\n")
    (root / "tasks/cpp/smoke").write_text("echo smoke\n")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(rt.ls, "held_targets", lambda: ({}, ""))
    monkeypatch.setattr(rt, "target_head_and_inputs", lambda *_a: (HEAD, INP, True))
    calls = iter([(HEAD, True, INP), (HEAD, False, INP)])
    monkeypatch.setattr(rt, "caller_scripts", lambda _root: next(calls))
    monkeypatch.setattr(
        rt,
        "run",
        lambda *_a, **_kw: (0, "cpp:smoke: PASS clang\ncpp:smoke: READY\n", ""),
    )
    rc = rt.cmd_refresh_smoke("mac", root)
    assert rc == 0
    stored = json.loads(
        (tmp_path / "state/dotfiles-v2/ready-table/receipts/mac.json").read_text()
    )
    assert stored["script_clean"] is False


def test_smoke_script_wraps_execution_in_timeout(tmp_path):
    import os

    root = tmp_path / "root"
    (root / "tasks/cpp").mkdir(parents=True)
    (root / "tasks/cpp/reflection").write_text("echo r\n")
    (root / "tasks/cpp/smoke").write_text("echo s\n")
    fake = tmp_path / "fakebin"
    fake.mkdir()
    seen = tmp_path / "timeout-args"
    timeout_bin = fake / "timeout"
    timeout_bin.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" > "{seen}"\nexit 42\n')
    timeout_bin.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"}
    done = subprocess.run(
        ["bash", "-c", rt.smoke_script(root)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 42
    recorded = seen.read_text().strip()
    assert recorded.startswith("-k 5 840 bash ") and recorded.endswith("/smoke")


def test_cmd_refresh_smoke_discards_receipt_when_target_changes_or_dirties_during_run(
    monkeypatch, tmp_path, capsys
):
    repo = _git_repo(tmp_path / "t", **{"tasks/cpp/reflection": "echo refl\n"})
    pre_head, pre_clean, pre_inputs = rt.caller_scripts(repo)
    assert pre_clean and rt.HEX40.match(pre_head) and rt.HEX40.match(pre_inputs)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(rt.ls, "held_targets", lambda: ({}, ""))
    receipt_path = tmp_path / "state/dotfiles-v2/ready-table/receipts/mac.json"
    sentinel = '{"sentinel": true}\n'
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(sentinel)

    other_head = "b" * 40 if pre_head != "b" * 40 else "c" * 40
    other_inputs = INP2 if pre_inputs != INP2 else INP
    cases = [
        ((0, f"{pre_head}\n{other_inputs}\nclean\n", ""), "changed or became dirty"),
        ((0, f"{pre_head}\n{pre_inputs}\ndirty\n", ""), "changed or became dirty"),
        ((0, f"{other_head}\n{pre_inputs}\nclean\n", ""), "changed or became dirty"),
        ((1, "", "ssh closed"), "cannot read the post-smoke HEAD"),
    ]
    for post_probe, expected_msg in cases:
        responses = iter(
            [
                (0, f"{pre_head}\n{pre_inputs}\nclean\n", ""),
                (0, "cpp:smoke: PASS clang\ncpp:smoke: READY\n", ""),
                post_probe,
            ]
        )
        monkeypatch.setattr(rt, "run", lambda *_a, _it=responses, **_kw: next(_it))
        assert rt.cmd_refresh_smoke("mac", repo) == 2
        assert expected_msg in capsys.readouterr().err
        assert receipt_path.read_text() == sentinel


def test_cmd_refresh_smoke_refuses_unreadable_caller_head_before_running_smoke(
    monkeypatch, tmp_path, capsys
):
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(rt.ls, "held_targets", lambda: ({}, ""))
    monkeypatch.setattr(rt, "target_head_and_inputs", lambda *_a: (HEAD, INP, True))
    called: list[object] = []
    monkeypatch.setattr(
        rt, "run", lambda *a, **kw: called.append((a, kw)) or (0, "", "")
    )
    assert rt.cmd_refresh_smoke("mac", plain) == 2
    assert called == []
    assert "cannot read the caller HEAD" in capsys.readouterr().err

    repo = _git_repo(tmp_path / "enclosing")
    nested = repo / "nested-subdir"
    nested.mkdir()
    assert rt.caller_scripts(nested) == ("", False, "")
    wt = tmp_path / "linked-wt"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "wt-caller", str(wt)],
        check=True,
    )
    wt_head, wt_clean, wt_inputs = rt.caller_scripts(wt)
    assert wt_clean and rt.HEX40.match(wt_head) and rt.HEX40.match(wt_inputs)

    for bad_root in (plain, nested):
        args = SimpleNamespace(refresh_if_changed="mac", root=str(bad_root), refresh="")
        assert rt.cmd_refresh_if_changed(args) == 2
        assert "cannot read the caller HEAD" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("mise_env", "local"),
    [("linux,pc", True), ("linux", False), ("container", False), ("mac,pcx", False)],
)
def test_pc_probes_run_locally_only_on_the_pc_host(
    monkeypatch: pytest.MonkeyPatch, mise_env: str, local: bool
) -> None:
    monkeypatch.setenv("MISE_ENV", mise_env)
    argv = rt.transport("pc", "host", ROOT)
    engine = rt.ls.docker_target("ctr-pc")
    assert ("ssh" not in argv) is local
    assert ("ssh://pc" not in engine) is local
    assert rt.ls.pc_docker() == engine


def test_sync_verdicts_are_shown_but_never_change_ready():
    receipt = {
        "run_id": "r9",
        "targets": {
            "proj-a": {
                "status": "ok",
                "rollout": {"status": "ok", "rc": 0, "failed_steps": []},
                "health": {
                    "status": "failed",
                    "rc": 1,
                    "failed_steps": ["mise doctor project"],
                    "failed_checks": ["host-hygiene"],
                },
            },
            "mac": {"status": "ok", "rc": 0},  # a receipt from before the split
        },
    }
    assert rt.sync_verdicts(receipt, "proj-a") == {
        "rollout": "ok",
        "health": "failed",
        "run_id": "r9",
        "detail": "host-hygiene",
    }
    assert rt.sync_verdicts(receipt, "mac")["health"] == "unknown"
    assert rt.sync_verdicts(receipt, "vm") is None
    green = {"state": "ok", "detail": "", "receipt_age_seconds": None}
    row = {
        "target": "proj-a",
        "kind": "project",
        **{c: green for c in rt.CONDITIONS},
        "ready": True,
        "sync": rt.sync_verdicts(receipt, "proj-a"),
    }
    text = rt.render(
        {
            "targets": [row],
            "summary": {"targets": 1, "ready_targets": 1, "red_cells": 0},
        }
    )
    assert "ok/failed" in text and "1/1 targets ready" in text
    assert "proj-a sync health: failed in run r9 - host-hygiene" in text
