"""What runs in a guest besides its own services? container:up asks this before it replaces the guest.

Reads `docker top <guest> -eo pid,ppid,stat,args`, followed by a line with one dot, on stdin. Prints
`<SSH logins>|<other programs>|<names of the others>`; a program and everything it started count once. Exits 1 with the
reason when the list can't be trusted, and the guest then counts as in use.

Every program is work unless SERVICES names it below its own parent. Guests share the host's process list (#878), so a
program that outlived its `docker exec` has a parent outside the guest, like the services themselves.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter

# Name: (start of the command line, the service it must run below; "" means started from outside the guest).
SERVICES = {
    "ssh-monitor": (r"tailscaled be-child ssh-monitor", "main"),
    "herdr": (r"herdr-core serve", ""),
    "herdr-hold": (r"herdr-core hold --socket", "herdr"),  # holds the panes
    "pitchfork": (r"pitchfork supervisor run", ""),
    "pitchfork-log": (r"pitchfork log-sink", "pitchfork"),
    "qmd": (r"node \S*/@tobilu/qmd/\S+ mcp", "pitchfork"),  # local search of a project
    # Sessions inside the server show in no process list (#1138); what they start does.
    "opencode": (r"opencode serve --service", ""),
}
SSH_LOGIN = r"tailscaled be-child ssh --login-shell"


def starts_with(args: str, pattern: str) -> bool:
    return re.match(rf"(\S*/)?{pattern}(?![\w-])", args) is not None


def read_list(text: str) -> dict[int, tuple[int, str]]:
    """{pid: (parent, command line)} without finished processes."""
    if not text.endswith("\n.\n"):
        raise ValueError("the process list is empty or cut off")
    header, *lines = text.removesuffix("\n.\n").split("\n")
    if header.split() != ["PID", "PPID", "STAT", "COMMAND"]:
        raise ValueError("the process list has unexpected columns")
    found: dict[int, tuple[int, str]] = {}
    seen = set()
    for number, line in enumerate(lines, 2):
        parts = line.split(None, 3)
        if len(parts) != 4 or not (parts[0].isdecimal() and parts[1].isdecimal()):
            raise ValueError(f"unreadable line {number} in the process list")
        pid = int(parts[0])
        if pid in seen:
            raise ValueError(f"process {pid} is listed twice")
        seen.add(pid)
        # Zl: the main thread is done, other threads still run.
        if not parts[2].startswith("Z") or "l" in parts[2]:
            found[pid] = (int(parts[1]), parts[3])
    return found


def work(processes: dict[int, tuple[int, str]], main: int) -> tuple[int, list[str]]:
    """SSH logins, and the other programs that aren't services."""
    if main not in processes:
        raise ValueError(f"the main process {main} is not in the list")
    services = {main: "main"}
    while True:
        more = {
            pid: name
            for pid, (parent, args) in processes.items()
            if pid not in services
            for name, (pattern, below) in SERVICES.items()
            if starts_with(args, pattern)
            and (services.get(parent) == below if below else parent not in processes)
        }
        if not more:
            break
        services |= more
    logins, others = 0, []
    for pid, (parent, args) in processes.items():
        if pid in services or (parent in processes and parent not in services):
            continue
        if starts_with(args, SSH_LOGIN):
            logins += 1
            continue
        # The program's name only: command lines can hold secrets.
        name = re.sub(r"[^\w.+-]", "", args.split()[0].rsplit("/", 1)[-1])[:40]
        place = f"below {services[parent]}" if parent in services else "detached"
        others.append(f"{name} ({place})")
    return logins, others


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--main", type=int, required=True)
    options = parser.parse_args()
    # A command line can hold any byte.
    listing = sys.stdin.buffer.read().decode(errors="replace")
    try:
        processes = read_list(listing)
        logins, others = work(processes, options.main)
    except ValueError as exc:
        sys.stderr.write(f"guest_work: {exc}\n")
        return 1
    if any(starts_with(a, SERVICES["opencode"][0]) for _, a in processes.values()):
        sys.stderr.write("OpenCode's server runs; its sessions can't be seen\n")
    names = (
        f"{n} {name}" if n > 1 else name for name, n in sorted(Counter(others).items())
    )
    sys.stdout.write(f"{logins}|{len(others)}|{', '.join(names)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
