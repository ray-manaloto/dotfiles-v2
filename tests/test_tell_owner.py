"""What counts as delivered, how an undelivered message is kept, and when a lasting state is reported (#1420)."""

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


def test_an_unsent_mark_lasts_until_delivery_or_the_end_of_the_trouble():
    def step(bad: str, outcome: str) -> tuple[str, bool]:
        got = to.report("k", bad, "text" if bad else "", lambda _: outcome)
        return got, (to.notices() / "k.unsent").exists()

    assert step("a", "not sent: x") == ("not sent: x", True)
    assert step("", "never called") == ("nothing new", False)  # over, never told
    assert step("a", "shown on the Mac") == ("shown on the Mac", True)
    assert step("a", "never called") == ("nothing new", True)
    assert step("b", "sent") == ("sent", False)


def test_a_send_that_is_cut_off_is_repeated():
    def killed(_: str) -> str:
        raise SystemExit(143)

    with pytest.raises(SystemExit):
        to.report("k", "a", "text", killed)
    assert (to.notices() / "k.unsent").exists()
    assert to.report("k", "a", "text", lambda _: "not sent: x") == "not sent: x"
    assert to.report("k", "a", "text", lambda _: "sent") == "sent"
    assert to.report("k", "a", "text", lambda _: "never") == "nothing new"
    # an undelivered "good again" leaves no mark: the trouble is over, the next good sync repeats it
    assert to.report("k", "", "good", lambda _: "not sent: x") == "not sent: x"
    assert not (to.notices() / "k.unsent").exists()
    assert to.report("k", "", "good", lambda _: "sent") == "sent"


def test_a_message_is_not_sent_when_its_mark_cannot_be_written(monkeypatch):
    (to.notices() / "k.told").mkdir()
    with pytest.raises(OSError):
        to.report("k", "a", "text", lambda _: pytest.fail("sent without a mark"))


def test_only_a_state_that_lasts_is_reported(monkeypatch):
    now, sent = [0.0], []
    monkeypatch.setattr(to.time, "time", lambda: now[0])
    monkeypatch.setattr(to, "report", lambda key, bad, text: sent.append(bad))

    def at(hours: float, bad: str) -> None:
        now[0] = 1e9 + hours * 3600
        to.report_lasting("k", bad, "text")

    for hour in range(6):
        at(hour, "a")
    at(6.5, "b")  # another state starts again
    at(8, "b")
    at(17, "b")  # and so does a gap while the machine slept
    assert not sent
    for hour in range(18, 25):
        at(hour, "b")
    at(25, "")
    assert sent == ["b", ""]
