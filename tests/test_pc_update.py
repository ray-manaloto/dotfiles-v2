"""Logic tests for tasks/py/pc_update.py (relevance classifier, first-seen seeding, doctor verdict, timestamps)."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOUR = 3600
NOW = 1_800_000_000


def _load():
    spec = importlib.util.spec_from_file_location(
        "pc_update", ROOT / "tasks/py/pc_update.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pu = _load()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("linux-omarchy", "kernel-firmware-driver"),
        ("linux-omarchy-headers", "kernel-firmware-driver"),
        ("linux-firmware-amdgpu", "kernel-firmware-driver"),
        ("amd-ucode", "kernel-firmware-driver"),
        ("nvidia-open-dkms", "kernel-firmware-driver"),
        ("mesa", "kernel-firmware-driver"),
        ("docker", "container-runtime"),
        ("runc", "container-runtime"),
        ("nvidia-container-toolkit", "container-runtime"),
        ("tailscale", "container-runtime"),
        ("mise-bin", "tooling"),
        ("pitchfork", "tooling"),
        ("omarchy", "omarchy"),
        ("omarchy-nvim", "omarchy"),
        ("firefox", None),
        ("linux-tools-extra", None),
        ("miseplus", None),
    ],
)
def test_classify(name, expected):
    assert pu.classify(name) == expected


def test_parse_updates_reads_checkupdates_lines_only():
    text = (
        "runc 1.5.0-1 -> 1.6.0-1\nnoise line\nlinux-omarchy 1:7.3.5-1 -> 1:7.3.6-11\n"
    )
    assert [(u["name"], u["new"]) for u in pu.parse_updates(text)] == [
        ("runc", "1.6.0-1"),
        ("linux-omarchy", "1:7.3.6-11"),
    ]


def test_parse_build_dates_reads_si_blocks():
    text = "Name            : runc\nBuild Date      : Sat Nov 28 10:00:00 2026\n\nName : docker\nBuild Date : Mon Nov 30 08:30:05 2026\n"
    dates = pu.parse_build_dates(text)
    assert set(dates) == {"runc", "docker"}
    assert dates["docker"] > dates["runc"]


def test_first_seen_is_kept_and_unseen_versions_start_at_the_build_date():
    items = [
        {"name": "runc", "new": "1.6.0-1"},
        {"name": "docker", "new": "29.1-1"},
        {"name": "mesa", "new": "26.0-1"},
    ]
    previous = {"runc=1.6.0-1": NOW - 5 * HOUR}
    seeded = pu.seed_first_seen(items, previous, {"docker": NOW - 300 * HOUR}, NOW)
    assert seeded["runc=1.6.0-1"] == NOW - 5 * HOUR
    assert seeded["docker=29.1-1"] == NOW - 300 * HOUR
    assert (
        seeded["mesa=26.0-1"] == NOW
    )  # no build date: first seen now, never in the future


def _state(**overrides):
    state = {
        "kind": "detect",
        "generated_epoch_s": NOW - HOUR,
        "relevant": [],
        "reboot": {
            "required": False,
            "pending_since_epoch_s": None,
            "kernel_mismatch": False,
        },
    }
    state.update(overrides)
    return state


def test_doctor_verdict_green_when_nothing_is_stale():
    fresh = [
        {
            "name": "runc",
            "class": "container-runtime",
            "first_seen_epoch_s": NOW - 20 * HOUR,
        }
    ]
    assert pu.evaluate_state(_state(relevant=fresh), NOW) == []


def test_doctor_verdict_red_past_one_window_plus_grace():
    stale = [
        {
            "name": "runc",
            "class": "container-runtime",
            "first_seen_epoch_s": NOW - 31 * HOUR,
        }
    ]
    [problem] = pu.evaluate_state(_state(relevant=stale), NOW)
    assert "runc" in problem and "31h" in problem


def test_doctor_verdict_boundary_is_thirty_hours():
    edge = [
        {
            "name": "runc",
            "class": "container-runtime",
            "first_seen_epoch_s": NOW - 30 * HOUR,
        }
    ]
    assert pu.evaluate_state(_state(relevant=edge), NOW) == []


def test_doctor_verdict_red_without_or_with_a_stale_detector():
    assert "never run" in pu.evaluate_state(None, NOW)[0]
    old = _state(generated_epoch_s=NOW - 4 * HOUR)
    assert "detector state is 4h old" in pu.evaluate_state(old, NOW)[0]


def test_doctor_verdict_reboot_owed_over_a_day():
    owed = {
        "required": True,
        "pending_since_epoch_s": NOW - 25 * HOUR,
        "kernel_mismatch": False,
    }
    [problem] = pu.evaluate_state(_state(reboot=owed), NOW)
    assert "reboot required for 25h" in problem
    recent = dict(owed, pending_since_epoch_s=NOW - 23 * HOUR)
    assert pu.evaluate_state(_state(reboot=recent), NOW) == []


def test_ts_ns_has_nine_digit_nanoseconds_and_an_offset():
    stamp = pu.ts_ns(1_800_000_000_000_000_007)
    assert re.fullmatch(r"\d{8}T\d{6}\.\d{9}[+-]\d{4}", stamp)
    assert ".000000007" in stamp


def test_version_order_puts_a_release_candidate_before_its_release():
    order = sorted(["v4.6.0", "v4.6.0rc2", "v4.5.9", "v4.6.0rc1"], key=pu.version_tuple)
    assert order == ["v4.5.9", "v4.6.0rc1", "v4.6.0rc2", "v4.6.0"]


def test_schema_has_the_two_documents_and_closed_error_codes():
    schema = json.loads(
        (ROOT / "schemas/pc_update.schema.json").read_text(encoding="utf-8")
    )
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    defs = schema["$defs"]
    assert {
        defs[r["$ref"].rsplit("/", 1)[1]]["properties"]["kind"]["const"]
        for r in schema["oneOf"]
    } == {
        "detect",
        "report",
    }
    emitted = set(
        re.findall(
            r'(?:fail\(\s*report,\s*|"code": )"([a-z-]+)"',
            (ROOT / "tasks/py/pc_update.py").read_text(),
        )
    )
    emitted = {c for c in emitted if not c.endswith("-")}
    emitted |= {"advisories-unavailable", "advisories-failed"}
    assert emitted <= set(defs["ErrorCode"]["enum"]), emitted - set(
        defs["ErrorCode"]["enum"]
    )
