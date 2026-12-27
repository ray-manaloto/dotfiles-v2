"""Resume quota-stopped Antigravity streams on a confirmed allowance return (#1562)."""

import json
import re
import sys
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "unix/home/.config/mise/lib")
)
import agents_launch as launcher

MIN_LEFT = 15  # At 7% the streams stopped again within minutes.
GROUPS = {
    "agy Gemini Models": ("Gemini ",),
    "agy Claude and GPT models": ("Claude ", "GPT-"),
}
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
        and r["verified"] is True and r["harness"] == "agy"
        and launcher.SLUG.fullmatch(r["slug"])
    ]  # fmt: skip
    return sorted(rows, key=lambda r: "reviewer" not in r["slug"].split("-"))


def stopped(row: dict, groups: set[str]) -> str:
    """Check identity and the visible tail together. Even 'working' can have the menu."""
    tab = row["terminal"]
    info = json.loads(run("hc", "get", tab, "--json"))
    status, fg = info["status"] or {}, info["foreground"] or {}
    if not (
        info["address"] == tab
        and info["state"] == "live"
        and status.get("app") == "antigravity"
        and status["state"] in ("idle", "done", "working", "error")
        and fg.get("cwd") == row["worktree"]
        and Path(fg["cwd"]).is_absolute()
        and launcher._is_launched_agy(fg.get("argv") or [])
        and fg["argv"][-1].endswith(launcher.FOOTER.format(**row))
    ):
        return ""
    lines = map(str.strip, run("hc", "read", tab, "--lines", "0").splitlines())
    tail = "\n".join(
        s for s in lines if s and not re.fullmatch(r"─+(?: ctx \d+% ─+)?", s)
    )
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
        sys.stderr.write(f"agy-resume: launch log or hc ls: {type(exc).__name__}\n")
        return False
    complete, delay = True, False
    for row in rows:
        try:
            tab = row["terminal"]
            before = stopped(row, groups)
            if not before:
                continue
            if delay:
                sleep(20)
                delay = False
            if not admitted(tab):
                sys.stdout.write("agy-resume: held by gate:slot or probe unavailable\n")
                return False
            if stopped(row, groups) != before:
                complete = False
                continue
            if dry_run:
                action = "esc then " if before == "menu" else ""
                sys.stdout.write(f"agy-resume: {row['slug']} would {action}send continue at an empty prompt\n")  # fmt: skip
                continue
            if before == "menu":
                run("hc", "keys", tab, "esc")
                sleep(2)
                if stopped(row, groups) != "prompt":
                    complete = False
                    continue
            delay = True
            run("hc", "send", tab, "continue")
            sys.stdout.write(f"agy-resume: {row['slug']} sent continue\n")
        except UNAVAILABLE as exc:
            sys.stderr.write(f"agy-resume: {row['slug']} ({type(exc).__name__})\n")
            complete = False
    return complete
