"""Logic tests for tasks/py/ready_table.py (parsing, cell derivation, refresh, doctor row)."""

from __future__ import annotations

import importlib.util
import json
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


def test_remote_control_ignores_wrappers_and_other_executables():
    lines = [
        "11 /usr/local/bin/claude --remote-control build-tab",
        "12 docker exec -i x claude --remote-control wrapped",
        "13 bash -lc claude --remote-control quoted",
        "14 claude --resume abc",
        "claude --rc",
    ]
    assert rt.remote_control_sessions(lines) == ["build-tab", "(unnamed)"]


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
    ok = rt.doctor_cell(doctor(a="pass", claude_permission_drift="pass"), "")
    assert ok["state"] == "ok"
    assert (
        rt.doctor_cell(doctor(a="fail", claude_permission_drift="pass"), "")["state"]
        == "fail"
    )
    assert "claude-permission-drift" in rt.doctor_cell(doctor(a="pass"), "")["detail"]
    assert rt.doctor_cell(None, "boom")["state"] == "error"
    assert rt.doctor_cell({"errors": ["x"], "checks": []}, "")["state"] == "fail"


GOOD = {"launcher": "ok", "mise": "ok", "git": "ok", "gh": "ok", "lease_age": "60"}


def test_ship_cell_host_and_guest_branches():
    assert rt.ship_cell("host", GOOD, ("ok", ""))["state"] == "ok"
    assert (
        rt.ship_cell("host", {**GOOD, "gh": "unauthenticated"}, ("ok", ""))["state"]
        == "fail"
    )
    assert (
        rt.ship_cell("host", {**GOOD, "launcher": "missing"}, ("ok", ""))["state"]
        == "fail"
    )
    assert rt.ship_cell("project", GOOD, ("not_yet", "G32-0"))["state"] == "not_yet"
    assert (
        rt.ship_cell("project", {**GOOD, "lease_age": "none"}, ("ok", ""))["state"]
        == "fail"
    )
    assert (
        rt.ship_cell(
            "project", {**GOOD, "lease_age": str(rt.LEASE_MAX_AGE_S + 1)}, ("ok", "")
        )["state"]
        == "fail"
    )
    assert rt.ship_cell("project", GOOD, ("ok", ""))["state"] == "ok"


def test_reach_cell():
    assert rt.reach_cell("project", ["a"], None)["state"] == "ok"
    assert rt.reach_cell("project", [], None)["state"] == "not_yet"
    assert rt.reach_cell("host", [], 2)["state"] == "ok"
    assert rt.reach_cell("host", [], 0)["state"] == "not_yet"
    assert rt.reach_cell("host", [], None)["state"] == "not_yet"


@pytest.mark.parametrize(
    ("kind", "facts", "rec", "state"),
    [
        ("host", {}, None, "undefined"),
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
    assert rt.snapshot_findings(snap, NOW, 24) == ["mac ship not_yet: why"]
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
        refresh="mac", root=str(ROOT), preset="", shipkit="", sync=False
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
    accept = calls[-1]
    assert "--no-sync" in accept and accept[accept.index("--preset") + 1] == "dev"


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
