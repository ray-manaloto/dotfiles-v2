"""What counts as delivered, what is hidden from the public service, and when a lasting state is reported (#1420)."""

from __future__ import annotations

import pytest
from tasks_py_loader import load_module

to = load_module("tell_owner")


@pytest.mark.parametrize(
    ("pc", "platform", "mac_rc", "outcome"),
    [
        ((0, ""), "linux", 1, "sent"),
        ((0, "hw-notify: ntfy send failed\n"), "linux", 1, "not sent"),
        ((0, "hw-notify: ntfy send failed\n"), "darwin", 0, "shown on the Mac"),
        ((255, ""), "darwin", 0, "shown on the Mac"),  # pc unreachable
        ((255, ""), "darwin", 1, "not sent"),
    ],
)
def test_delivery_is_not_the_exit_code_alone(
    monkeypatch, pc, platform, mac_rc, outcome
):
    monkeypatch.setattr(to.sys, "platform", platform)
    monkeypatch.setattr(
        to, "run", lambda argv: (mac_rc, "") if "osascript" in argv[0] else pc
    )
    assert to.tell("x").startswith(outcome)


def test_private_values_never_leave(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(to, "run", lambda argv: seen.append(argv[-1]) or (0, ""))
    hidden = [
        "/home/" + "someone/x",
        "~/dev/x",
        "100.64" + ".1.2",
        "fd7a:115c:" + "a1e0::1",
        "box.tail1.ts" + ".net",
        "me@" + "example.org",
        "ghp_" + "a1" * 18,
    ]
    to.tell("vm: FAIL sync-red: " + " ".join(hidden) + " end")
    assert "vm: FAIL sync-red: " in seen[0] and " end" in seen[0]
    assert not [h for h in hidden if h in seen[0]]


def test_only_a_state_that_lasts_is_reported(monkeypatch):
    now, sent = [0.0], []
    monkeypatch.setattr(to.time, "time", lambda: now[0])
    monkeypatch.setattr(to, "report", lambda key, bad, text: sent.append(bad))
    for hours, bad in ((0, "a"), (5, "a"), (5.5, "b"), (11, "b")):
        now[0] = hours * 3600.0
        to.report_lasting("k", bad, "text")
    assert not sent
    now[0] = 12 * 3600.0
    to.report_lasting("k", "b", "text")
    to.report_lasting("k", "", "text")
    assert sent == ["b", ""]
