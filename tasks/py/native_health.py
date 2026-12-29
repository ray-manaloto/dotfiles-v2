"""Run the tools' own health commands from native-health.json and judge each with a jq filter (#1409).

Prints names, statuses and exit codes, never the tools' output. A timeout, an exit code that the row does not
accept, empty or invalid output, a missing tool and a broken filter are findings, never a pass. Stdlib only: the
pc host runs it without the project venv; `--check-table` (hk) validates the table against its schema.
"""

import argparse
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "unix/home/.config/mise/lib")
)
from installed_tool import resolve_binary

ASSETS = Path("unix/home/.config/mise/assets")
TABLE = ASSETS / "native-health.json"
SCHEMA = Path("schemas/native_health.schema.json")
FILTERS = Path(__file__).resolve().parent
REPO = FILTERS.parents[1]
SHOWN_FINDINGS = 5
LISTING_TIMEOUT_S = 30
SIGNAL_CHECK_S = 1
LAUNCH_GRACE_S = 2
REAP_TIMEOUT_S = 1
# The command gave no verdict: that fails whatever the row's severity. An unexpected exit code is a verdict.
NO_VERDICT = re.compile(
    r"(.*: )?(missing-tool|timeout-.*|empty-output|invalid-json|unrecognised-output)"
)
RUNNING: set["Command"] = set()
STOP_SIGNAL = 0


def environment() -> str:
    if os.environ.get("container") == "docker" or Path("/.dockerenv").is_file():  # noqa: SIM112
        return "container"
    if (Path.home() / ".config/dotfiles-v2/vm-env.sh").is_file():
        return "vm"
    return "mac" if sys.platform == "darwin" else "pc"


class Command(subprocess.Popen[bytes]):
    """Expose the session leader to stop() as soon as Popen assigns its PID."""

    starting = True

    def __init__(self, argv: list[str], env: dict[str, str]) -> None:
        # Register before checking for a stop, so neither side can miss the other.
        RUNNING.add(self)
        try:
            if STOP_SIGNAL:
                raise SystemExit(128 + STOP_SIGNAL)
            super().__init__(
                argv,
                cwd=Path.home(),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self.starting = False
        finally:
            if self.starting:  # The launch failed.
                RUNNING.discard(self)
            if STOP_SIGNAL:
                stop(STOP_SIGNAL, None)

    def output(self, timeout: float) -> bytes:
        # A signal can arrive just before poll blocks. Python dispatches its
        # handler on the main thread only when that thread gets control back.
        if threading.current_thread() is not threading.main_thread():
            return self.communicate(timeout=timeout)[0]
        deadline = time.monotonic() + timeout
        while True:
            try:
                return self.communicate(timeout=min(timeout, SIGNAL_CHECK_S))[0]
            except subprocess.TimeoutExpired:
                # communicate resumes with the output it already collected.
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    raise


def run(argv: list[str], timeout: float) -> tuple[int | None, str, str]:
    """(exit code, stdout, failure). The whole process group ends with the time limit."""
    # The sanctioned launcher's PATH, which the land and the sync use, has no installer folders (#1413).
    argv = [resolve_binary(argv[0]) or argv[0], *argv[1:]]
    env = {"TERM": "xterm-256color"} | os.environ
    # Guests store agy's token in a file (D324); non-login doctor probes (docker/tart exec, launcher) do not source env.sh.
    if environment() in ("container", "vm"):
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    try:
        proc = Command(argv, env)
    except OSError:
        return None, "", "missing-tool"
    try:
        out = proc.output(timeout)
    except subprocess.TimeoutExpired:
        kill_group(proc.pid)
        proc.wait()
        return None, "", f"timeout-{timeout:g}s"
    finally:
        RUNNING.discard(proc)
    return proc.returncode, out.decode(errors="replace"), ""


def kill_group(pid: int) -> None:
    # macOS answers EPERM when only the ended leader is left in the group.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


def stop(signum: int, _frame: object) -> None:
    """Each command has a session of its own, so a stopped runner must end them itself."""
    global STOP_SIGNAL
    if not STOP_SIGNAL:
        # Only the first signal (on the main thread) arms the deadline. Neither
        # repeated requests nor a stalled worker can keep postponing exit.
        STOP_SIGNAL = signum
        signal.signal(signal.SIGALRM, stop)
        signal.alarm(LAUNCH_GRACE_S)
    commands = list(RUNNING)
    starting = any(proc.starting for proc in commands)
    # A launch can still be inside Popen, with or without a PID.
    pids = []
    for proc in commands:
        pid = getattr(proc, "pid", None)
        if pid is not None and pid > 0:
            kill_group(pid)
            pids.append(pid)
    if starting and signum != signal.SIGALRM:
        return  # The handler may have interrupted Popen itself. Never wait for it here.
    # Reap the leaders within one shared deadline. The handler can interrupt
    # Popen.wait() while it holds its own lock, so don't re-enter it.
    deadline = time.monotonic() + REAP_TIMEOUT_S
    for pid in pids:
        with contextlib.suppress(ChildProcessError):  # a worker may have reaped it
            while os.waitpid(pid, os.WNOHANG)[0] == 0 and time.monotonic() < deadline:
                time.sleep(0.01)
    os._exit(128 + STOP_SIGNAL)


def judge(expression: str, output: str, kind: str, repo: Path) -> tuple[list, str]:
    """(what the filter returned, failure)."""
    if not output.strip():
        return [], "empty-output"
    if kind == "json":
        try:
            json.loads(output)
        except ValueError:
            return [], "invalid-json"
    declared = repo / ASSETS / "reviewer-plugins.json"
    argv = ["jq", "-c", "-L", str(FILTERS), "--slurpfile", "declared", str(declared)]
    argv += ["-Rs"] if kind == "text" else []
    argv.append(f'include "native_health"; {expression}')
    try:
        proc = subprocess.run(
            argv, input=output, capture_output=True, text=True, timeout=20, check=False
        )
        result = json.loads(proc.stdout) if proc.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):  # fmt: skip
        result = None
    return (result, "") if isinstance(result, list) else ([], "unrecognised-output")


def probe(row: dict, repo: Path, path: str = "") -> tuple[int | None, list[str]]:
    """One command, judged: (exit code, findings)."""
    argv = [a.replace("{repo}", str(repo)).replace("{item}", path) for a in row["argv"]]
    code, findings = None, []
    for _ in range(1 + row.get("retries", 0)):
        code, out, failure = run(argv, row["timeout_s"])
        if not failure and code not in row["exit_codes"]:
            failure = f"exit-{code}"
        found, bad = (
            ([], failure)
            if failure
            else judge(row["verdict"], out, row["output"], repo)
        )
        findings = [bad] if bad else [str(f) for f in found]
        if not findings:
            break
    return code, findings


def check_row(row: dict, repo: Path, here: str = "") -> tuple[bool, str]:
    """(passed, printed line)."""
    started = time.monotonic()
    if "each" not in row:
        code, findings = probe(row, repo)
        note = f"exit {code}"
    else:
        items = list_items(row["each"], repo)
        note = f"{len(items)} items"
        findings = [] if items else ["no-items"]
        with ThreadPoolExecutor(4) as pool:
            for name, found in pool.map(
                lambda item: probe_item(row, repo, item), items
            ):
                findings += [f"{name}: {f}" for f in found]
    known = [
        (re.compile(k["finding"]), k)
        for k in row.get("known", [])
        if here in k.get("environments", [here])
    ]
    fresh, notes = [], {}
    for finding in findings:
        match = next((k for pattern, k in known if pattern.fullmatch(finding)), None)
        if match:
            notes.setdefault(match["issue"], []).append(finding)
        else:
            fresh.append(finding)
    failed = any(row["severity"] == "fail" or NO_VERDICT.fullmatch(f) for f in fresh)
    word = "FAIL" if failed else "WARN" if findings else "PASS"
    # One line per row: doctor:matrix shows only the lines that start with WARN.
    parts = [shown(fresh)] if fresh else []
    parts += [f"known {issue}: {shown(found)}" for issue, found in notes.items()]
    line = f"{word}  {row['id']} ({note}, {time.monotonic() - started:.1f}s)"
    return not failed, ": ".join([line, "; ".join(parts)] if parts else [line])


def list_items(each: dict, repo: Path) -> list[dict]:
    code, out, failure = run(each["argv"], LISTING_TIMEOUT_S)
    return [] if failure or code != 0 else judge(each["items"], out, "json", repo)[0]


def probe_item(row: dict, repo: Path, item: dict) -> tuple[str, list[str]]:
    if not item.get("path"):
        return item["name"], ["not-installed"]
    return item["name"], probe(row, repo, item["path"])[1]


def canary_line(row: dict, tree: Path) -> str:
    """What the row finds in the output recorded from a really broken input."""
    recorded = (tree / f"{row['id']}.out").read_text(encoding="utf-8")
    found, bad = judge(row["verdict"], recorded, row["output"], REPO)
    return f"{row['id']}: {bad or shown(found)}\n"


def shown(findings: list[str]) -> str:
    more = len(findings) - SHOWN_FINDINGS
    text = ", ".join(f[:120] for f in findings[:SHOWN_FINDINGS])
    return f"{text}, +{more} more" if more > 0 else text


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--row", help="run this row only, also in repo scope")
    parser.add_argument("--check-table", action="store_true")
    args = parser.parse_args()
    text = (REPO / TABLE).read_text(encoding="utf-8")
    if args.check_table:
        import jsonschema

        schema = json.loads((REPO / SCHEMA).read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator(schema).validate(json.loads(text))
        return 0
    if os.environ.get("DOTFILES_DOCTOR_CANARY") == "1":
        rows = json.loads(text)["rows"]
        sys.stderr.write("".join(canary_line(r, Path.cwd()) for r in rows))
        return 1
    if os.environ.get("CI") or (
        os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo" and not args.row
    ):
        sys.stdout.write(
            "SKIP  native-health: live tools are not checked in CI or repo scope\n"
        )
        return 0
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, stop)
    here = environment()
    rows = [r for r in json.loads(text)["rows"] if args.row in (None, r["id"])]
    if not rows:
        parser.error(f"no row {args.row}")
    active = [r for r in rows if here in r["environments"]]
    for row in rows:
        if row not in active:
            sys.stdout.write(f"----  {row['id']}: not here ({here})\n")
    failed = []
    with ThreadPoolExecutor(6) as pool:
        # Each row is printed when it ends, so an outer time limit cannot hide the others.
        jobs = {pool.submit(check_row, r, REPO, here): r["id"] for r in active}
        pending = set(jobs)
        while pending:
            # Let the main thread dispatch a stop that arrived just before the wait.
            done, pending = wait(
                pending, timeout=SIGNAL_CHECK_S, return_when=FIRST_COMPLETED
            )
            for job in done:
                passed, lines = job.result()
                sys.stdout.write(f"{lines}\n")
                sys.stdout.flush()
                if not passed:
                    failed.append(jobs[job])
    if failed:
        sys.stderr.write(f"native-health: failed: {', '.join(failed)}\n")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
