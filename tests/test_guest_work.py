"""guest_work.py decides whether container:up may replace a guest: everything but a named service is work."""

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tasks/py/guest_work.py"
# An idle guest as sampled on pc. 900 is the runtime, outside the guest: guests share the host's process list (#878).
IDLE = """\
PID PPID STAT COMMAND
10 900 Ssl /usr/local/libexec/dotfiles-v2/tailscaled --tun=userspace-networking
11 10 Ssl /usr/local/libexec/dotfiles-v2/tailscaled be-child ssh-monitor --uid=1000
20 900 Ssl /home/dev/.local/bin/herdr-core serve
21 20 Ssl /home/dev/.local/bin/herdr-core hold --socket /home/dev/x.sock
30 900 Sl /opt/mise/installs/pitchfork/2.41.0/pitchfork supervisor run
31 30 Sl /opt/mise/installs/pitchfork/2.41.0/pitchfork log-sink --daemon-id project/qmd-hub
32 30 Ssl node /opt/x/node_modules/@tobilu/qmd/dist/cli.js mcp
"""


def _count(
    extra: str = "", listing: str = IDLE, end: str = ".\n"
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), "--main", "10"],
        input=listing + extra + end,
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("extra", "expect"),
    [
        ("", "0|0|"),
        ("50 900 Z [node] <defunct>\n", "0|0|"),  # finished, only not collected yet
        ("50 900 Zl [build] <defunct>\n", "0|1|build (detached)"),
        ("50 900 Sl agy -i task\n51 50 Sl node mcp\n", "0|1|agy (detached)"),
        ("50 21 Ss /bin/zsh -l\n51 50 Sl claude\n", "0|1|zsh (below herdr-hold)"),
        ("50 10 Sl agy -i task\n", "0|1|agy (below main)"),
        # The gap of #1120: programs below a service were never looked at.
        ("50 30 Sl claude\n51 50 S bash\n", "0|1|claude (below pitchfork)"),
        # Nobody can see from outside whether OpenCode's server is in the middle of an answer.
        (
            "50 900 Ssl /x/opencode serve --service\n51 50 R make\n",
            "0|1|opencode (detached)",
        ),
        # Each service runs once: a second copy was started by somebody, with everything below it.
        (
            "50 900 Ssl /tmp/herdr-core serve\n51 50 Ss herdr-core hold --socket x\n",
            "0|1|herdr-core (detached)",
        ),
        ("50 900 Sl /tmp/pitchfork supervisor run\n", "0|1|pitchfork (detached)"),
        # Pitchfork starts one log writer for each daemon.
        ("50 30 Sl /x/pitchfork log-sink --daemon-id other\n", "0|0|"),
        ("50 32 S bash\n", "0|1|bash (below qmd)"),
        (
            "50 30 R node /x/@tobilu/qmd/dist/cli.js embed\n",
            "0|1|node (below pitchfork)",
        ),
        # A service counts as one only below its own parent, and its name must be the program.
        ("50 900 Sl node /x/@tobilu/qmd/dist/cli.js mcp\n", "0|1|node (detached)"),
        (
            "50 900 Ss bash\n51 50 Sl /x/pitchfork supervisor run\n",
            "0|1|bash (detached)",
        ),
        ("50 900 Sl agy -i explain herdr-core serve\n", "0|1|agy (detached)"),
        ("50 900 Sl /x/herdr-core serve-other\n", "0|1|herdr-core (detached)"),
        (
            "50 10 Ss tailscaled be-child ssh --login-shell=/bin/bash\n51 50 Ss -bash\n",
            "1|0|",
        ),
        (
            "50 900 R make\n60 900 R ctest\n70 900 R make\n",
            "0|3|ctest (detached), 2 make (detached)",
        ),
    ],
)
def test_everything_but_a_named_service_is_work(extra: str, expect: str) -> None:
    result = _count(extra)
    assert (result.returncode, result.stdout.strip()) == (0, expect), result.stderr


def test_odd_characters_in_a_command_line_do_not_make_the_list_unreadable() -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), "--main", "10"],
        input=IDLE.encode() + "50 900 S make a\x0cb\u2028c ".encode() + b"\xff\n.\n",
        capture_output=True,
        check=False,
    )
    assert result.stdout == b"0|1|make (detached)\n", result.stderr


def test_only_program_names_are_printed() -> None:
    result = _count("50 900 Sl /home/dev/bin/agy --key " + "not" + "-a-real-one\n")
    assert result.stdout == "0|1|agy (detached)\n"


@pytest.mark.parametrize(
    ("listing", "end", "why"),
    [
        ("", "", "cut off"),
        (IDLE, "", "cut off"),
        (IDLE[:-9], ".\n", "cut off"),
        ("PID PPID STAT COMMAND\n", ".\n", "main process 10 is not in the list"),
        (IDLE.replace("PPID ", "", 1), ".\n", "unexpected columns"),
        (IDLE + "50 900\n", ".\n", "unreadable line"),
        (IDLE + "x 900 S make\n", ".\n", "unreadable line"),
        (IDLE + "20 900 S make\n", ".\n", "listed twice"),
        (IDLE.replace("10 900 Ssl", "10 900 Z"), ".\n", "not in the list"),
    ],
)
def test_a_list_that_cannot_be_trusted_is_refused_with_the_reason(
    listing: str, end: str, why: str
) -> None:
    result = _count(listing=listing, end=end)
    assert result.returncode == 1 and not result.stdout
    assert why in result.stderr
