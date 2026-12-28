"""Resume quota-stopped Antigravity and Codex streams on a confirmed return (#1562)."""

import json
import re
import sys
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "unix/home/.config/mise/lib")
)
import agents_launch as launcher
from fleet.tab_health import CODEX_LIMIT, CODEX_MODEL_MENU

MIN_LEFT = 15  # At 7% the streams stopped again within minutes.
GROUPS = {
    "agy Gemini Models": ("Gemini ",),
    "agy Claude and GPT models": ("Claude ", "GPT-"),
}
RESUMABLE = {*GROUPS, "codex"}  # Claude Code manages its own wait. Esc cancels it.
UNAVAILABLE = (OSError, ValueError, LookupError, TypeError, AttributeError)
EMPTY = r">(?: Auto mode: edits & safe commands auto-approved \(shift\+tab to cycle\))?"
UPGRADE = r"You can upgrade to a higher Google AI Ultra plan to receive the highest rate limits\."
WHEN = r"(?:[A-Z][a-z]{2} \d+ at )?\d{1,2}:\d\d [AP]M"
MENU = re.compile(
    rf"(?m)^{EMPTY}\nAntigravity CLI +quota limit reached\nQuota limit reached +\(Google AI Ultra\)\n"
    rf"> Upgrade your plan\n{UPGRADE}\nAdd AI credits\nPurchase top-up credits in your browser\n"
    rf"Switch model\nContinue with another available model \(/model\)\nNot now\nWait until quota resets {WHEN}\n"
    r"Keyboard: ↑/↓ Navigate +enter Select +esc Close\Z"
)
MESSAGE = re.compile(
    rf"(?m)^⚠ You've reached your Google AI Ultra quota limit\. Resets {WHEN}\.\n"
    rf"(?:{UPGRADE}\nUpgrade your plan:\nhttps://antigravity\.google/\S+\nError ID: [\da-f-]+\n)?{EMPTY}\Z"
)
CODEX_NOTICE = re.compile(
    rf"{CODEX_LIMIT.pattern}\. Visit https://chatgpt\.com/settings/usage to purchase more credits or try again at "
    r"(?:[A-Z][a-z]{2} \d{1,2}(?:st|and|rd|th), \d{4} )?\d{1,2}:\d\d [AP]M\."
)
CODEX_MENU = re.compile(
    rf"(?m)^(?:▸ [^\n]+\n)?Approaching rate limits\n{CODEX_MODEL_MENU.pattern}\n"
    r"› 1\. Switch to (?P=model)(?: +Fast and affordable model for easier tasks\.)?\n"
    r"2\. Keep current model\n"
    r"(?:3\. Keep current model \(never show again\)(?: +Hide future rate limit reminders about switching models)?\n)?"
    r"enter select · esc back\Z"
)
# Codex only shows the shortcuts hint with an empty composer and no paste in progress.
CODEX_EMPTY = re.compile(
    r"(?m)^(?:\d+ background terminals? running · /ps to view · /stop to close\n)?"
    r"› Ask Codex to do anything\nGPT-\S+ [^\n]*· [^\n]+\n"
    r"(?:← for agents · )?\? for shortcuts(?:  +[^\n]+)?\Z"
)


def codex_stopped(tail: str) -> str:
    """The switch menu can appear before exhaustion. Require a limit notice right above it."""
    for ui, action in ((CODEX_MENU, "menu"), (CODEX_EMPTY, "prompt")):
        if match := ui.search(tail):
            # Only the notice wraps. Never join through a later turn or a draft.
            lines = tail[: match.start()].splitlines()
            if any(CODEX_NOTICE.fullmatch(" ".join(lines[-n:])) for n in (1, 2, 3)):
                return action
    return ""


def run(*args: str) -> str:
    code, text = launcher.run(args, timeout=15)
    if code:
        raise OSError(f"{args[0]} exited {code}")
    return text


def streams() -> list[dict]:
    # A later failed launch at the same address invalidates an earlier success.
    with (launcher.state_dir() / "launches.jsonl").open(encoding="utf-8") as log:
        latest = {row["terminal"]: row for row in map(json.loads, log)}
    tabs = json.loads(run("hc", "ls", "--json"))["terminals"]
    live = {t["address"] for t in tabs if t["state"] == "live"}
    rows = [
        r for tab, r in latest.items()
        if tab in live and re.fullmatch(r"(?:\w[\w.-]*/)?t[a-z0-9]+", tab)
        and r.get("verified") is True and r.get("harness") in ("agy", "codex")
        and launcher.SLUG.fullmatch(r["slug"])
    ]  # fmt: skip
    return sorted(rows, key=lambda r: "reviewer" not in r["slug"].split("-"))


def stopped(row: dict, groups: set[str]) -> str | None:
    """Return menu or prompt, an empty string to skip, or None for an unreadable frame."""
    if row["harness"] == "codex":
        if "codex" not in groups:
            return ""
        app, launched = "codex", launcher._is_launched_codex
    else:
        groups = groups.intersection(GROUPS)
        if not groups:
            return ""
        app, launched = "antigravity", launcher._is_launched_agy
    tab = row["terminal"]
    info = json.loads(run("hc", "get", tab, "--json"))
    status, fg = info["status"] or {}, info["foreground"] or {}
    if not (
        info["address"] == tab
        and info["state"] == "live"
        and status.get("app") == app
        and status["state"] in ("idle", "done", "working", "error")
        and fg.get("cwd") == row["worktree"]
        and Path(fg["cwd"]).is_absolute()
        and launched(fg.get("argv") or [])
        and fg["argv"][-1].endswith(launcher.FOOTER.format(**row))
    ):
        return ""
    lines = map(str.strip, run("hc", "read", tab, "--lines", "0").splitlines())
    tail = "\n".join(
        s for s in lines if s and not re.fullmatch(r"─+(?: ctx \d+% ─+)?", s)
    )
    if not tail or "[hc] incomplete:" in tail:
        return None
    if app == "codex":
        return codex_stopped(tail)
    body, _, bar = tail.rpartition("\n")
    bar = bar.removeprefix("[working] | ")
    # agy-statusline's q: is cached and may belong to another group.
    if not any(bar.startswith(GROUPS[g]) for g in groups) or not re.fullmatch(
        r"[\w ().-]+ \| ctx [\d.kM]+/~[\d.kM]+ \(\d+% · (?:~[\d.kM]+ left|-[\d.kM]+)\)"
        rf"(?: \| q:\d+%)?(?: \| swarm:\d+w/\d+i)?(?: \| plan:{re.escape(row['plan_id'])})?",
        bar,
    ):
        return ""
    return "menu" if MENU.search(body) else "prompt" if MESSAGE.search(body) else ""


def admitted(tab: str) -> bool:
    probe = [sys.executable, "-I", "-B", str(launcher.GATE_SLOT)]
    if "/" in tab:
        # As in lockstep_sync, locate the managed checkout on the remote host.
        probe = ["hc", "exec", "--on", tab.split("/")[0], "--", "sh", "-c",
                 'root=${DOTFILES_V2_ROOT:-$(git -C "$HOME/.config/mise" rev-parse --show-toplevel)} && '
                 'exec python3 -I -B "${root:?}/tasks/py/gate_slot.py" "$@"', "gate:slot"]  # fmt: skip
    code, out = launcher.run([*probe, "--status", "--json"], timeout=15)
    return code == 0 and json.loads(out)["admit"] is True


def wake(groups: set[str], dry_run: bool, sleep) -> bool:
    """False leaves the return pending for a fresh reading on the next watch tick."""
    try:
        rows = streams()
    except UNAVAILABLE as exc:
        sys.stderr.write(
            f"allowance-watch: launch log or hc ls: {type(exc).__name__}\n"
        )
        return False
    complete, delay = True, False
    for row in rows:
        label = f"{row['harness']}-resume: {row['slug']}"
        try:
            tab = row["terminal"]
            before = stopped(row, groups)
            if before is None:
                sys.stdout.write(f"{label} waiting for a complete screen\n")
                complete = False
                continue
            if not before:
                continue
            if delay:
                sleep(20)
                delay = False
            if not admitted(tab):
                sys.stdout.write(f"{label} held by gate:slot or probe unavailable\n")
                return False
            if stopped(row, groups) != before:
                complete = False
                continue
            if dry_run:
                action = "esc then " if before == "menu" else ""
                sys.stdout.write(f"{label} would {action}send continue at an empty prompt\n")  # fmt: skip
                continue
            if before == "menu":
                run("hc", "keys", tab, "esc")
                sleep(2)
                if stopped(row, groups) != "prompt":
                    complete = False
                    continue
            delay = True
            run("hc", "send", tab, "continue")
            sys.stdout.write(f"{label} sent continue\n")
        except UNAVAILABLE as exc:
            sys.stderr.write(f"{label} ({type(exc).__name__})\n")
            complete = False
    return complete
