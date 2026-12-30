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
    with pytest.raises(SystemExit):
        to.report("k", "", "good", killed)
    # an undelivered "good again" leaves no mark: the trouble is over, the next good sync repeats it
    assert to.report("k", "", "good", lambda _: "not sent: x") == "not sent: x"
    assert not (to.notices() / "k.unsent").exists()
    assert to.report("k", "", "good", lambda _: "sent") == "sent"


def test_a_message_is_not_sent_when_its_mark_cannot_be_written():
    (to.notices() / "k.told").mkdir()
    with pytest.raises(OSError):
        to.report("k", "a", "text", lambda _: pytest.fail("sent without a mark"))


def test_an_hourly_check_that_stopped_ending_well_turns_the_row_red(monkeypatch):
    for name in ("DOTFILES_DOCTOR_SCOPE", "DOTFILES_DOCTOR_CANARY", "CI"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(to.lockstep_sync, "guest_signal", lambda: "")
    monkeypatch.setattr(to.lockstep_sync, "on_pc_host", lambda: True)
    monkeypatch.setattr(to, "run", lambda _: (0, ""))
    now = 1e9
    monkeypatch.setattr(to.time, "time", lambda: now)
    assert to.doctor() == 0  # never ended well yet: the count starts here
    now += 11 * 3600
    assert to.doctor() == 0
    now += 2 * 3600
    assert to.doctor() == 1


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


@pytest.mark.parametrize(("rc", "bad"), [(0, ""), (1, "wrong")])
def test_the_mac_reports_a_compose_service_that_stays_wrong(monkeypatch, rc, bad):
    seen = {}
    monkeypatch.setattr(to.lockstep_sync, "on_pc_host", lambda: False)
    monkeypatch.setattr(to, "run", lambda argv: (rc if argv[0] == "mise" else 0, ""))
    monkeypatch.setattr(
        to, "report_lasting", lambda key, bad, _: seen.update({key: bad})
    )
    to.hourly()
    assert seen == {"pc-down": "", "mac-compose": bad}


def _as_mac_host(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(to.sys, "platform", "darwin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for name in ("CI", "MISE_ENV", "container"):
        monkeypatch.delenv(name, raising=False)


def test_actions_audit_exit_alerts_once_recovers_silently_and_recurs(
    monkeypatch, tmp_path
):
    _as_mac_host(monkeypatch, tmp_path)
    sent: list[str] = []

    def fake_send(text: str) -> str:
        sent.append(text)
        return "sent"

    env_fail_1 = {
        "PITCHFORK_EXIT_REASON": "fail",
        "PITCHFORK_EXIT_CODE": "1",
        "PITCHFORK_DAEMON_ID": "global/../../evil",
    }
    assert to.actions_audit_exit(env_fail_1, send=fake_send) == 0
    assert sent == [to.ACTIONS_AUDIT_TEXT]
    assert (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.told").read_text(
        encoding="utf-8"
    ) == "failed"
    assert not (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.unsent").exists()
    assert sorted(p.name for p in to.notices().iterdir()) == [
        f"{to.ACTIONS_AUDIT_KEY}.told"
    ]

    # Failure again with another exit code stays deduplicated.
    assert (
        to.actions_audit_exit(
            {"PITCHFORK_EXIT_REASON": "fail", "PITCHFORK_EXIT_CODE": "2"},
            send=fake_send,
        )
        == 0
    )
    assert sent == [to.ACTIONS_AUDIT_TEXT]

    # Clean exit clears state silently without sending.
    assert (
        to.actions_audit_exit(
            {"PITCHFORK_EXIT_REASON": "exit", "PITCHFORK_EXIT_CODE": "0"},
            send=fake_send,
        )
        == 0
    )
    assert sent == [to.ACTIONS_AUDIT_TEXT]
    assert (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.told").read_text(
        encoding="utf-8"
    ) == ""
    assert not (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.unsent").exists()

    # Stale recovery callback is a quiet no-op.
    assert (
        to.actions_audit_exit(
            {"PITCHFORK_EXIT_REASON": "exit", "PITCHFORK_EXIT_CODE": "0"},
            send=fake_send,
        )
        == 0
    )
    assert sent == [to.ACTIONS_AUDIT_TEXT]

    # A new failure after recovery sends again.
    assert (
        to.actions_audit_exit(
            {"PITCHFORK_EXIT_REASON": "fail", "PITCHFORK_EXIT_CODE": "7"},
            send=fake_send,
        )
        == 0
    )
    assert sent == [to.ACTIONS_AUDIT_TEXT, to.ACTIONS_AUDIT_TEXT]


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("stop", "-1"),
        ("stop", "0"),
        ("stop", "143"),
        ("restart", "-1"),
        ("restart", "0"),
    ],
)
def test_actions_audit_exit_ignores_stop_and_restart_without_clearing_state(
    monkeypatch, tmp_path, reason, code
):
    _as_mac_host(monkeypatch, tmp_path)
    sent: list[str] = []
    assert (
        to.actions_audit_exit(
            {"PITCHFORK_EXIT_REASON": "fail", "PITCHFORK_EXIT_CODE": "1"},
            send=lambda text: (sent.append(text), "shown on the Mac")[1],
        )
        == 0
    )
    assert (
        to.actions_audit_exit(
            {"PITCHFORK_EXIT_REASON": reason, "PITCHFORK_EXIT_CODE": code},
            send=lambda _: pytest.fail("stop/restart must not send"),
        )
        == 0
    )
    assert (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.told").read_text(
        encoding="utf-8"
    ) == "failed"
    assert (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.unsent").is_file()


@pytest.mark.parametrize(
    "env",
    [
        {"PITCHFORK_EXIT_REASON": "fail", "PITCHFORK_EXIT_CODE": "-1"},
        {"PITCHFORK_EXIT_REASON": "fail", "PITCHFORK_EXIT_CODE": "0"},
        {"PITCHFORK_EXIT_REASON": "fail", "PITCHFORK_EXIT_CODE": "-2"},
        {"PITCHFORK_EXIT_REASON": "fail", "PITCHFORK_EXIT_CODE": "256"},
        {"PITCHFORK_EXIT_REASON": "fail", "PITCHFORK_EXIT_CODE": "not-a-number"},
        {"PITCHFORK_EXIT_REASON": "fail"},
        {"PITCHFORK_EXIT_REASON": "exit", "PITCHFORK_EXIT_CODE": "1"},
        {"PITCHFORK_EXIT_REASON": "exit", "PITCHFORK_EXIT_CODE": "-1"},
        {"PITCHFORK_EXIT_REASON": "exit"},
        {"PITCHFORK_EXIT_REASON": "stop", "PITCHFORK_EXIT_CODE": "bad"},
        {"PITCHFORK_EXIT_REASON": "stop"},
        {"PITCHFORK_EXIT_REASON": "unknown", "PITCHFORK_EXIT_CODE": "1"},
        {"PITCHFORK_EXIT_REASON": "FAIL", "PITCHFORK_EXIT_CODE": "1"},
        {"PITCHFORK_EXIT_CODE": "1"},
        {},
    ],
)
def test_actions_audit_exit_keeps_state_on_unknown_missing_or_contradictory_fields(
    monkeypatch, tmp_path, capsys, env
):
    _as_mac_host(monkeypatch, tmp_path)
    assert (
        to.actions_audit_exit(
            {"PITCHFORK_EXIT_REASON": "fail", "PITCHFORK_EXIT_CODE": "1"},
            send=lambda _: "shown on the Mac",
        )
        == 0
    )
    capsys.readouterr()

    rc = to.actions_audit_exit(
        env, send=lambda _: pytest.fail("invalid/unknown status must not send")
    )
    assert rc == 1
    assert "prior notice state kept" in capsys.readouterr().err
    assert (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.told").read_text(
        encoding="utf-8"
    ) == "failed"
    assert (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.unsent").is_file()


def test_actions_audit_exit_delivery_failures_mac_fallback_cutoff_and_doctor(
    monkeypatch, tmp_path
):
    _as_mac_host(monkeypatch, tmp_path)
    for name in ("DOTFILES_DOCTOR_SCOPE", "DOTFILES_DOCTOR_CANARY"):
        monkeypatch.delenv(name, raising=False)
    # Seed last.json and hourly.json so doctor() checks notices() cleanly without ssh.
    (to.lockstep_sync.state_dir(True) / "last.json").write_text("{}", encoding="utf-8")
    to.lockstep_sync.write_json(to.notices() / "hourly.json", {"last": to.time.time()})
    monkeypatch.setattr(to, "run", lambda _: (0, ""))

    fail_env = {"PITCHFORK_EXIT_REASON": "fail", "PITCHFORK_EXIT_CODE": "1"}
    ok_env = {"PITCHFORK_EXIT_REASON": "exit", "PITCHFORK_EXIT_CODE": "0"}

    # Total delivery failure keeps .unsent, returns 1, and retries on next failure.
    attempts: list[str] = []
    assert (
        to.actions_audit_exit(
            fail_env,
            send=lambda text: (attempts.append(text), "not sent: phone route failed")[
                1
            ],
        )
        == 1
    )
    assert (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.unsent").is_file()
    assert (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.told").read_text(
        encoding="utf-8"
    ) == ""
    assert to.doctor() == 1

    # Mac fallback suppresses duplicates while keeping .unsent visible to doctor().
    assert (
        to.actions_audit_exit(
            fail_env,
            send=lambda text: (attempts.append(text), "shown on the Mac")[1],
        )
        == 0
    )
    assert len(attempts) == 2
    assert (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.unsent").is_file()
    assert to.doctor() == 1
    assert (
        to.actions_audit_exit(
            {"PITCHFORK_EXIT_REASON": "fail", "PITCHFORK_EXIT_CODE": "3"},
            send=lambda _: pytest.fail("duplicate after Mac fallback must not send"),
        )
        == 0
    )
    assert (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.unsent").is_file()

    # Clean exit clears .unsent and restores doctor().
    assert to.actions_audit_exit(ok_env, send=lambda _: pytest.fail("no send")) == 0
    assert not (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.unsent").exists()
    assert to.doctor() == 0

    # Cut-off send leaves SENDING marker and retries on next failure.
    def cutoff(_: str) -> str:
        raise SystemExit(143)

    with pytest.raises(SystemExit):
        to.actions_audit_exit(fail_env, send=cutoff)
    assert (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.unsent").read_text(
        encoding="utf-8"
    ) == to.SENDING
    assert (
        to.actions_audit_exit(
            fail_env, send=lambda text: (attempts.append(text), "sent")[1]
        )
        == 0
    )
    assert len(attempts) == 3
    assert not (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.unsent").exists()


def test_actions_audit_exit_fails_without_sending_when_marker_unwritable(
    monkeypatch, tmp_path, capsys
):
    _as_mac_host(monkeypatch, tmp_path)
    (to.notices() / f"{to.ACTIONS_AUDIT_KEY}.told").mkdir()
    rc = to.actions_audit_exit(
        {"PITCHFORK_EXIT_REASON": "fail", "PITCHFORK_EXIT_CODE": "1"},
        send=lambda _: pytest.fail("must not send when marker cannot be written"),
    )
    assert rc == 1
    assert "cannot record actions-audit notice state" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("platform", "extra_env", "create_vm_marker"),
    [
        ("linux", {}, False),
        ("darwin", {"MISE_ENV": "macos,pc"}, False),
        ("darwin", {"container": "docker"}, False),
        ("darwin", {"MISE_ENV": "vm"}, False),
        ("darwin", {"CI": "true"}, False),
        ("darwin", {}, True),
    ],
)
def test_actions_audit_exit_skips_non_mac_host_environments(
    monkeypatch, tmp_path, platform, extra_env, create_vm_marker
):
    _as_mac_host(monkeypatch, tmp_path)
    monkeypatch.setattr(to.sys, "platform", platform)
    for key, value in extra_env.items():
        monkeypatch.setenv(key, value)
    if create_vm_marker:
        marker = tmp_path / ".config" / "dotfiles-v2" / "vm-env.sh"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("# vm\n", encoding="utf-8")

    rc = to.actions_audit_exit(
        {"PITCHFORK_EXIT_REASON": "fail", "PITCHFORK_EXIT_CODE": "1"},
        send=lambda _: pytest.fail("non-Mac host must never send"),
    )
    assert rc == 0
    assert not (tmp_path / "state").exists()


def test_main_dispatches_actions_audit_exit_without_touching_hourly_and_rejects_extra_args(
    monkeypatch, tmp_path, capsys
):
    _as_mac_host(monkeypatch, tmp_path)
    monkeypatch.setattr(
        to,
        "hourly",
        lambda: pytest.fail("hourly() must not run for --actions-audit-exit"),
    )
    sent: list[str] = []
    monkeypatch.setattr(to, "tell", lambda text: (sent.append(text), "sent")[1])
    monkeypatch.setenv("PITCHFORK_EXIT_REASON", "fail")
    monkeypatch.setenv("PITCHFORK_EXIT_CODE", "1")

    assert to.main(["--actions-audit-exit"]) == 0
    assert sent == [to.ACTIONS_AUDIT_TEXT]
    assert not (to.notices() / "hourly.json").exists()

    for bad_argv in (
        ["--actions-audit-exit", "extra"],
        ["--actions-audit-exit", "--doctor"],
        ["--actions-audit-exit", "--hourly"],
        ["--actions-audit-exit=1"],
    ):
        assert to.main(bad_argv) == 2
        assert "usage:" in capsys.readouterr().err
    assert sent == [to.ACTIONS_AUDIT_TEXT]
    assert not (to.notices() / "hourly.json").exists()
