"""allowance:watch: which readings count as a change, who hears of it, and that no message or event is lost (#1394)."""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from tasks_py_loader import load_module

import agents_launch

aw = load_module("allowance_watch")


def reading(answer: str, left: float, saved=0, expires_in: float | None = None) -> dict:
    expires = None
    if expires_in:
        expires = (datetime.now(UTC) + timedelta(hours=expires_in)).isoformat()
    return {
        "codex": {
            "answer": answer,
            "left": left,
            "weekly": {"codex · Weekly": left},
            "saved": saved,
            "expires": expires,
            "resets_at": None,
        }
    }


class Watch:
    """`check` on made-up readings; the state file lies in the test's own home."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.outcome = "sent"

    def send(self, text: str) -> str:
        self.sent.append(text)
        return self.outcome

    def __call__(self, *readings: dict, rc: int = 0) -> tuple[list[str], list[str]]:
        """One run: (changes in new events, messages sent). Every given reading must have been asked for."""
        todo, before, events = list(readings), len(self.sent), len(self.events())
        got = aw.check(
            read=lambda: todo.pop(0),
            sleep=lambda _: None,
            send=self.send,
            phone=lambda text: self.send(f"phone only: {text}"),
        )
        assert (got, todo) == (rc, [])
        told = [c for e in self.events()[events:] for c in e["data"]["changes"]]
        return told, self.sent[before:]

    @staticmethod
    def events() -> list[dict]:
        log = aw.event_source.events_dir() / "events.jsonl"
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []  # fmt: skip


@pytest.fixture
def watch(tmp_path, monkeypatch) -> Watch:
    monkeypatch.setenv("DOTFILES_AGENT_STREAMS_STATE", str(tmp_path))
    return Watch()


GEMINI = "agy Gemini Models"
BAR = "Gemini Neon (XHigh) | ctx 0/~508k (0% · ~508k left) | q:0%"
UPGRADE = "You can upgrade to a higher Google AI Ultra plan to receive the highest rate limits."
WARNING = f"""⚠ You've reached your Google AI Ultra quota limit. Resets 6:08 AM.
{UPGRADE}
Upgrade your plan:
https://antigravity.google/plans
Error ID: fa01-12
────────────────
>
────────────────
"""
PROMPT = WARNING + BAR
MENU = f"""{WARNING}Antigravity CLI  quota limit reached
Quota limit reached  (Google AI Ultra)
> Upgrade your plan
  {UPGRADE}
  Add AI credits
  Purchase top-up credits in your browser
  Switch model
  Continue with another available model (/model)
  Not now
  Wait until quota resets 6:08 AM
Keyboard: ↑/↓ Navigate  enter Select  esc Close
{BAR}"""
CODEX_LIMIT = """■ You\u2019ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits or try again at
6:08 AM."""
CODEX_MENU = """Approaching rate limits
Switch to gpt-6-luna for lower credit usage?
› 1. Switch to gpt-6-luna                   Fast and affordable model for easier tasks.
  2. Keep current model
  3. Keep current model (never show again)  Hide future rate limit reminders about switching models
enter select · esc back"""
CODEX_STOP = CODEX_LIMIT + "\n" + CODEX_MENU
CODEX_EMPTY = """› Ask Codex to do anything
GPT-6.2 High · /w · task · [default]
← for agents · ? for shortcuts          ∞ active · ⚠ 2 warnings · ctrl+o to view"""
CODEX_PROMPT = CODEX_LIMIT + "\n" + CODEX_EMPTY


@pytest.fixture
def replay(tmp_path, monkeypatch):
    actions, screens, records, live, gates = [], {}, [], {}, []

    def add(tab, *frames, slug="task", state="error", harness="agy", **overrides):
        row = dict(terminal=tab, worktree="/w", slug=slug, verified=True, harness=harness, plan_id="p")  # fmt: skip
        records.append(json.dumps(row | overrides))
        (tmp_path / "launches.jsonl").write_text("\n".join(records))
        screens[tab] = list(frames)
        prompt = agents_launch.FOOTER.format(**row)
        app, argv = {
            "agy": ("antigravity", ["agy", "-i", prompt]),
            "codex": ("codex", ["codex", "--no-daemon", prompt]),
            "claude": ("claude-code", ["claude", prompt]),
        }[harness]
        live[tab] = dict(
            address=tab, state="live", status=dict(app=app, state=state),
            foreground=dict(cwd="/w", argv=argv),
        )  # fmt: skip
        return live[tab]

    def run(args, timeout):
        if list(args[-2:]) == ["--status", "--json"]:
            gates.append(list(args[:4]))
            return int(bool(hold)), json.dumps({"admit": not hold})
        assert args[0] == "hc"
        _, cmd, tab, *rest = args
        if cmd == "ls":
            return 0, json.dumps({"terminals": list(live.values())})
        if cmd == "get":
            return 0, json.dumps(live[tab])
        if cmd == "read":
            assert rest == ["--lines", "0"]
            frames = screens[tab]
            return 0, frames.pop(0) if len(frames) > 1 else frames[0]
        actions.append((cmd, tab, *rest))
        return 0, ""

    monkeypatch.setattr(agents_launch, "run", run)
    hold = []
    return add, actions, hold, gates


def agy(left=30):
    return {GEMINI: reading("yes" if left else "no", left)["codex"]}


@pytest.mark.parametrize("frame", ["   \n\n", "[hc] incomplete: redraw\n" + PROMPT])
def test_blank_first_screen_retries_on_a_steady_reading(watch, replay, frame, capsys):
    add, actions, _, _ = replay
    add("t1", frame, PROMPT)
    watch(agy(0))
    assert watch(agy(), agy())[0] == ["is back"]
    assert "waiting for a complete screen" in capsys.readouterr().out
    assert not actions
    assert watch(agy()) == ([], [])
    assert actions == [("send", "t1", "continue")]
    assert watch(agy()) == ([], [])
    assert len(actions) == 1


def test_legacy_launch_does_not_block_a_verified_stream(watch, replay, tmp_path):
    add, actions, _, _ = replay
    add("t1", PROMPT)
    add("t2", PROMPT)
    log = tmp_path / "launches.jsonl"
    old, current = map(json.loads, log.read_text().splitlines())
    del old["harness"]
    log.write_text(json.dumps(old) + "\n" + json.dumps(current))
    watch(agy(0))
    watch(agy(), agy())
    assert actions == [("send", "t2", "continue")]


def test_mixed_return_keeps_priority_and_native_wait(watch, replay, capsys):
    add, actions, _, gates = replay
    add("t1", PROMPT)
    menu = CODEX_LIMIT + "\n▸ task running\n" + CODEX_MENU
    reviewer = dict(harness="codex", slug="reviewer-2", state="working")
    add("t2", menu, menu, menu, menu, CODEX_PROMPT, **reviewer)
    add("t3", "Continuing automatically · esc to cancel", harness="claude")

    def both(left=33):
        quotas = reading("yes" if left else "no", left)
        return agy(left) | quotas | {"claude": quotas["codex"]}

    watch(both(0))
    aw.check(both, lambda _: None, dry_run=True)
    assert "reviewer-2 would esc then send continue" in capsys.readouterr().out
    assert not actions and not watch.events()
    pauses = []
    aw.check(both, pauses.append, watch.send)
    assert actions == [
        ("keys", "t2", "esc"), ("send", "t2", "continue"), ("send", "t1", "continue"),
    ]  # fmt: skip
    assert pauses == [aw.CONFIRM_SECONDS, 2, 20] and len(gates) == 4
    assert watch(both()) == ([], []) and len(actions) == 3


def test_codex_requires_its_own_allowance_and_empty_composer(watch, replay):
    add, actions, hold, gates = replay
    notice = CODEX_LIMIT.replace("\u2019", "'").replace("\n", " Jan 2nd, 2000 ")
    jobs = "1 background terminal running · /ps to view · /stop to close"
    add("t1", f"{notice}\n{jobs}\n{CODEX_EMPTY}", harness="codex")
    add("t2", PROMPT)
    watch(agy(0) | reading("no", 0))
    watch(agy(), agy())
    assert actions == [("send", "t2", "continue")]
    actions.clear()
    watch(reading("yes", 7), reading("yes", 7))
    hold.append(True)
    assert watch(reading("yes", 15), reading("yes", 15))[0] == ["was refilled"]
    assert not actions and len(gates) == 2
    hold.clear()
    watch(reading("yes", 15))
    assert actions == [("send", "t1", "continue")]


def test_codex_rejects_stale_limits_drafts_and_unrelated_menus(watch, replay):
    add, actions, _, _ = replay
    draft = CODEX_PROMPT.replace("Ask Codex to do anything", "draft")
    for i, frame in enumerate(
        (
            CODEX_MENU,
            CODEX_STOP + "\nAllow once?",
            CODEX_STOP.replace("esc back", "esc cancel"),
            CODEX_STOP.replace("1. Switch to gpt-6-luna", "1. Switch to another"),
            CODEX_LIMIT + "\n• New turn\n" + CODEX_MENU,
            CODEX_EMPTY,
            draft,
            CODEX_PROMPT.rsplit("\n", 1)[0],
            CODEX_PROMPT + "\nRun this command?",
            CODEX_LIMIT + "\n› continue\n" + CODEX_EMPTY,
        )
    ):
        add(f"t{i}", frame, harness="codex")
    add("ta", CODEX_PROMPT, harness="codex")["foreground"]["argv"].remove("--no-daemon")
    add("tb", CODEX_PROMPT, harness="codex")["status"]["app"] = "antigravity"
    add("tc", CODEX_STOP, draft, harness="codex")
    add("td", CODEX_STOP, CODEX_STOP, draft, harness="codex")
    add("te", CODEX_STOP, harness="codex")
    add("tf", CODEX_PROMPT, harness="codex", verified=False)
    add("tg", CODEX_PROMPT, harness="codex")["foreground"]["argv"][-1] = "owner"
    watch(reading("no", 0))
    watch(reading("yes", 50), reading("yes", 50))
    assert actions == [("keys", "td", "esc"), ("keys", "te", "esc")]


def test_confirmed_return_wakes_reviewers_first(watch, replay):
    add, actions, _, gates = replay
    pauses = []
    add("t1", PROMPT + " | plan:p")
    busy = MENU.replace(BAR, "[working] | " + BAR)
    add("pc/t2", busy, busy, PROMPT, state="working", slug="guest-reviewer-3")
    watch(agy(0))
    aw.check(agy, pauses.append, watch.send)
    assert actions == [
        ("keys", "pc/t2", "esc"), ("send", "pc/t2", "continue"), ("send", "t1", "continue"),
    ]  # fmt: skip
    assert pauses == [aw.CONFIRM_SECONDS, 2, 20]
    assert len(gates) == 2 and gates[0] == ["hc", "exec", "--on", "pc"]


def test_only_the_live_menu_gets_esc_and_never_a_selection(watch, replay):
    add, actions, _, _ = replay
    draft = PROMPT.replace("\n>\n", "\n> unfinished\n")
    add("t1", MENU + "\nRun this command?\n> Yes")
    add("t2", MENU, draft)  # changed after admission, before esc
    add("t3", MENU, MENU, draft)
    add("t4", MENU)  # still open after esc
    add("t5", MENU.replace("\n>\n", "\n> draft\n"))
    add("t6", PROMPT.replace("Gemini", "Claude"))
    add("t7", PROMPT + " | plan:another")
    add("t8", MENU, state="blocked")
    add("t9", MENU, worktree="/other")
    add("ta", MENU)["foreground"]["argv"] = ["agy", "-i", "owner"]
    add("tb", MENU)
    add("tb", MENU, verified=False)
    add("tc", MENU, harness="codex")
    add("td", MENU, MENU, PROMPT + "\nPermission required")
    add("te", MENU)["status"] = None
    add("tf", MENU, terminal="tg")["name"] = "task"  # same name, no launch for tf
    add("th", MENU)["address"] = "ti"  # address changed after ls
    watch(agy(0))
    watch(agy(), agy())
    assert actions == [("keys", tab, "esc") for tab in ("t3", "t4", "td")]
    assert aw.load(aw.tell_owner.notices() / "allowance.json")["ais"][GEMINI]["resume"]


def test_dry_run_and_deferral_until_fresh_and_admitted(watch, replay, capsys):
    add, actions, hold, gates = replay
    add("t1", PROMPT)
    watch(agy(0))
    aw.check(agy, lambda _: None, dry_run=True)
    assert "would send continue" in capsys.readouterr().out
    assert watch(agy(7), agy(7))[0] == ["is back"]
    assert not actions and len(gates) == 1
    hold.append(True)
    held = agy(15) | reading("no", 0)
    watch(held, held)
    assert not actions and len(gates) == 2
    hold.clear()
    watch({}, rc=1)
    # Confirming a different AI caught agy running out again.
    watch(agy(15) | reading("yes", 50), agy(0) | reading("yes", 50))
    assert not actions
    add("t1", MENU, PROMPT, MENU, MENU, "", PROMPT)
    for _ in range(4):  # changed at admission, redrawing after Esc, resumed, steady
        watch(agy(15))
    assert actions == [("keys", "t1", "esc"), ("send", "t1", "continue")]


def test_the_fourteen_cases_of_the_draft(watch):
    quiet = ([], [])

    def twice(*args) -> list[dict]:
        return [reading(*args), reading(*args)]

    assert watch(reading("no", 0)) == quiet  # first look, already empty
    assert watch(reading("no", 0)) == quiet  # a restart: the state is on disk
    assert watch({}, rc=1) == quiet  # failed reading
    told, sent = watch(*twice("yes", 100))  # refill before the announced time
    assert told == ["is back"] and sent == ["codex is back: 100% left."]
    assert watch(reading("yes", 100)) == quiet  # unused week
    assert watch(reading("yes", 60)) == quiet
    assert watch(reading("yes", 62)) == quiet  # wobble
    assert watch(reading("yes", 100), reading("yes", 60)) == quiet  # one odd reading
    assert watch(*twice("yes", 100)) == (["was refilled"], [])  # no message
    assert watch(reading("unknown", 3)) == quiet
    told, sent = watch(*twice("no", 0))
    assert told == ["ran out"] and sent == ["codex ran out: 0% left."]
    told, sent = watch(*twice("no", 0, 1))
    assert told == ["got a saved reset"] and len(sent) == 1
    assert watch(*twice("unknown", 100, 1)) == (["was refilled"], [])
    assert watch(*twice("yes", 100, 1))[0] == ["is back"]


def test_a_slow_rise_and_a_missing_window_do_not_hide_a_refill(watch):
    watch(reading("yes", 50))
    for left in (54, 58):
        assert watch(reading("yes", left)) == ([], [])
    gap = reading("yes", 58)
    gap["codex"]["weekly"] = {}
    watch(gap)
    assert watch(reading("yes", 62), reading("yes", 62))[0] == ["was refilled"]


def test_a_refill_of_one_window_keeps_the_baseline_of_the_other(watch):
    def two(week: float, fable: float) -> dict:
        both = reading("yes", min(week, fable))
        both["codex"]["weekly"] = {"Weekly": week, "Weekly · Fable": fable}
        return both

    watch(two(20, 0))
    assert watch(two(25, 100), two(25, 100))[0] == ["was refilled"]
    assert watch(two(31, 100), two(31, 100))[0] == ["was refilled"]
    assert watch(two(31, 100)) == ([], [])


def test_a_failed_message_is_sent_again_until_the_phone_has_it(watch):
    watch(reading("yes", 50))
    watch.outcome = "not sent: x"
    assert len(watch(reading("no", 0), reading("no", 0))[1]) == 1
    # Also when that run has no reading, and together with the next message.
    text = "codex ran out: 0% left."
    assert watch({}, rc=1) == ([], [text])
    watch.outcome = "shown on the Mac"
    both = f"{text} codex is back: 90% left."
    assert watch(reading("yes", 90), reading("yes", 90))[1] == [both]
    watch.outcome = "sent"
    assert watch(reading("yes", 90))[1] == [f"phone only: {both}"]
    assert watch(reading("yes", 90)) == ([], [])


def test_a_message_that_is_cut_off_is_sent_again(watch, monkeypatch):
    watch(reading("yes", 50))
    with monkeypatch.context() as m, pytest.raises(SystemExit):
        m.setattr(watch, "send", lambda _: (_ for _ in ()).throw(SystemExit(143)))
        watch(reading("no", 0), reading("no", 0))
    assert watch(reading("no", 0)) == ([], ["codex ran out: 0% left."])


def test_a_dry_run_leaves_a_waiting_message_and_the_state_alone(watch):
    watch(reading("yes", 50))
    watch.outcome = "not sent: x"
    watch(reading("no", 0), reading("no", 0))
    path = aw.tell_owner.notices() / "allowance.json"
    before, events, sent = path.read_text(), watch.events(), list(watch.sent)
    aw.check(lambda: reading("yes", 90), lambda _: None, watch.send, watch.send, True)
    assert (path.read_text(), watch.events(), watch.sent) == (before, events, sent)


def test_a_run_that_dies_between_two_ais_repeats_no_stored_event(watch, monkeypatch):
    def both(answer: str, left: float) -> dict:
        one = reading(answer, left)["codex"]
        return {"codex": one, "claude": one}

    watch(both("yes", 50))
    emit = aw.event_source.emit

    def second_fails(etype, name, data):
        if name == "claude":
            raise OSError
        return emit(etype, name, data)

    with monkeypatch.context() as m, pytest.raises(OSError):
        m.setattr(aw.event_source, "emit", second_fails)
        watch(both("no", 0), both("no", 0))
    watch(both("no", 0), both("no", 0))
    assert [e["subject"] for e in watch.events()] == ["codex", "claude"]
    assert watch.sent == ["codex ran out: 0% left. claude ran out: 0% left."]


def test_an_expiring_saved_reset_is_told_once(watch):
    soon = reading("yes", 90, 1, expires_in=5)
    assert watch(reading("yes", 90, 1, expires_in=90)) == ([], [])
    told, sent = watch(soon, soon)
    assert told == ["has a saved reset that expires soon"] and "use the first by" in sent[0]  # fmt: skip
    # The same reset, its time moved by a minute; then another one.
    assert watch(reading("yes", 90, 1, expires_in=5.02)) == ([], [])
    later = reading("yes", 90, 1, expires_in=30)
    assert len(watch(later, later)[1]) == 1


def test_unknown_saved_resets_are_no_gift_and_name_the_place_to_look(watch):
    assert watch(reading("yes", 50, "unknown")) == ([], [])
    assert watch(reading("yes", 50, 1), reading("yes", 50, 1))[0] == [
        "got a saved reset"
    ]
    assert watch(reading("yes", 50, None)) == ([], [])
    assert watch(reading("yes", 50, 1)) == ([], [])
    empty = reading("no", 0, "unknown")
    assert "claude.ai/settings/usage" in watch(empty, empty)[1][0]


def test_read_skips_an_ai_without_numbers(monkeypatch):
    good = {
        "probe_ok": True, "age_seconds": 0, "percent_left": 40, "can_review": "yes", "group": "G", "saved_resets": "unknown",
        "saved_reset_expires_at": None, "resets_at": "t",
        "windows": [{"label": "G · Weekly", "remaining_percent": 40}, {"label": "G · 5-hour", "remaining_percent": 99}],
    }  # fmt: skip
    rows = [
        {"harness": "agy", "quota": good},
        {"harness": "codex", "quota": good | {"probe_ok": False}},
        {"harness": "claude", "quota": good | {"percent_left": None}},
        {"harness": "claude", "quota": good | {"age_seconds": 301}},  # saved numbers
        {"harness": "claude", "quota": good | {"age_seconds": None}},
        {"harness": "no", "quota": good | {"percent_left": None, "can_review": "no"}},
    ]
    done = aw.subprocess.CompletedProcess([], 0, json.dumps({"readings": rows}))
    monkeypatch.setattr(aw.subprocess, "run", lambda *_a, **_kw: done)
    found = aw.read()
    assert list(found) == ["agy G", "no G"]
    assert aw.describe("codex", ["ran out"], found["no G"] | {"resets_at": None}).startswith("codex ran out. Its")  # fmt: skip
    assert found["agy G"]["weekly"] == {"G · Weekly": 40}


@pytest.mark.parametrize("damage", ["", "{", "[]", '{"outbox": 1}', "\udcff", None])
def test_a_damaged_state_file_is_kept_and_the_run_fails(watch, damage):
    watch(reading("yes", 50))
    watch.outcome = "not sent: x"
    watch(reading("no", 0), reading("no", 0))
    path = aw.tell_owner.notices() / "allowance.json"
    if damage is None:  # cannot be read at all
        path.unlink()
        path.mkdir()
    else:
        path.write_text(damage, errors="surrogateescape")
        before = path.read_bytes()
    assert watch(rc=1) == ([], [])  # no reading was asked for
    assert path.is_dir() if damage is None else path.read_bytes() == before


def test_a_change_only_the_second_reading_shows_holds_back_no_other(watch):
    watch(reading("yes", 50, 0))
    told, sent = watch(reading("no", 0, 0), reading("no", 0, 1))
    assert told == ["ran out"] and len(sent) == 1
    # The saved reset is still news, once two readings show it; so are a refill and "is back".
    assert watch(reading("no", 0, 1), reading("yes", 90, 1))[0] == ["got a saved reset"]
    assert watch(reading("yes", 90, 1), reading("yes", 90, 1))[0] == ["is back"]
    watch(reading("yes", 20, 1))
    assert watch(reading("yes", 20, 2), reading("yes", 90, 2))[0] == ["got a saved reset"]  # fmt: skip
    assert watch(reading("yes", 90, 2), reading("yes", 90, 2))[0] == ["was refilled"]


def test_an_odd_second_reading_leaves_no_trace(watch):
    watch(reading("yes", 50, 0))
    told, sent = watch(reading("yes", 50, 1), reading("no", 0, 1))
    assert told == ["got a saved reset"]
    assert sent == ["codex got a saved reset: 50% left."]
    assert watch.events()[-1]["data"]["answer"] == "yes"
    assert watch(reading("yes", 50, 1)) == ([], [])  # nothing was refilled
    # The other way round: "ran out" is told without the saved reset that only the second reading shows.
    told, sent = watch(reading("no", 0, 1), reading("no", 0, 2, expires_in=90))
    assert told == ["ran out"] and sent == ["codex ran out: 0% left."]


def test_a_refill_is_told_once_when_the_second_reading_also_ran_out(watch):
    def two(answer: str, week: float) -> dict:
        both = reading(answer, 5)
        both["codex"]["weekly"] = {"Weekly": 50, "Weekly · Fable": week}
        return both

    watch(two("yes", 5))
    assert watch(two("yes", 100), two("no", 100))[0] == ["was refilled"]
    assert watch(two("no", 100), two("no", 100))[0] == ["ran out"]


def test_two_readings_that_contradict_each_other_count_for_nothing(watch):
    watch(reading("yes", 50))
    assert watch(reading("yes", 90), reading("no", 0)) == ([], [])
    assert watch(reading("yes", 50)) == ([], [])


def test_the_first_numbers_are_a_first_look(watch):
    count_only = reading("unknown", 0, 1)
    count_only["codex"] |= {"left": None, "weekly": {}}
    assert watch(count_only, rc=1) == ([], [])
    assert watch(reading("no", 0, 1)) == ([], [])


def test_a_saved_reset_counts_without_a_percentage(watch, monkeypatch):
    quota = {
        "probe_ok": True, "age_seconds": 0, "percent_left": None, "can_review": "unknown", "group": None, "saved_resets": 1,
        "saved_reset_expires_at": None, "resets_at": None, "windows": [],
    }  # fmt: skip
    done = aw.subprocess.CompletedProcess(
        [], 0, json.dumps({"readings": [{"harness": "codex", "quota": quota}]})
    )
    monkeypatch.setattr(aw.subprocess, "run", lambda *_a, **_kw: done)
    watch(reading("yes", 50, 0))
    path = aw.tell_owner.notices() / "allowance.json"
    before = json.loads(path.read_text())
    told, sent = watch(aw.read(), aw.read(), rc=1)
    assert told == ["got a saved reset"] and sent == ["codex got a saved reset."]
    # It is no reading of the allowance: the doctor row still notices that those are missing.
    after = json.loads(path.read_text())
    assert after["last"] == before["last"]
    assert after["ais"]["codex"]["seen"] == before["ais"]["codex"]["seen"]


def test_wait_ends_at_the_next_allowance_event(capsys):
    old = aw.event_source.emit(aw.EVENT_TYPE, "old", hooks=False)
    waiter = threading.Thread(target=aw.wait, args=(None, 0.01), daemon=True)
    waiter.start()
    time.sleep(0.2)
    aw.event_source.emit("dev.dotfiles-v2.main.changed", "other", hooks=False)
    time.sleep(0.1)
    assert waiter.is_alive()
    new = aw.event_source.emit(aw.EVENT_TYPE, "new", hooks=False)
    waiter.join(5)
    assert json.loads(capsys.readouterr().out)["id"] == new["id"]
    # An event between two waits is not lost.
    aw.wait(old["id"])
    assert json.loads(capsys.readouterr().out)["id"] == new["id"]
    with pytest.raises(SystemExit):
        aw.wait("no-such-id")
