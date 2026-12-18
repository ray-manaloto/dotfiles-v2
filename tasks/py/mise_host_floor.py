"""Stdlib-only guard that keeps a host's mise binary at or above the checkout's `min_version` (#1004 B3).

A merged `min_version` bump makes every mise call fail on a host whose binary is older, and the agent
command guard then fails closed, so nothing can repair it. `ensure` runs BEFORE the step that makes a new
floor live (the fast-forward in pr:land, the dotfiles apply in the Mac lock-step target): it reads the
incoming floor from a git ref, moves the binary forward while the old config still lets mise run, and
stops with the exact command for a human when it cannot. `check` is the live doctor row: the running
binary must equal the pin. When the binary is below the floor, `mise doctor project` cannot run at all,
so `check` is a drift detector, never the protection; `ensure` is the protection.
"""

# ruff: noqa: T201 -- this bootstrap helper writes its diagnostics to the terminal.

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import deps_bulk_floor

FLOOR_FILES = ("mise.toml", "unix/home/.config/mise/config.toml")
_VERSION_OUT = re.compile(r"^(\d+(?:\.\d+){1,3})(?:\s|$)")
_PREFIX = "mise-host-floor"


def _env():
    return {k: v for k, v in os.environ.items() if k != "MISE_CONFIG_FILE"}


def _run(cmd, cwd, timeout):
    return subprocess.run(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=_env(),
        timeout=timeout,
        check=False,
    )


def floors_from_texts(texts):
    """Return {path: min_version} for each text that declares one."""
    found = {}
    for rel, text in texts.items():
        match = deps_bulk_floor._FLOOR.search(text)
        if match is not None:
            found[rel] = match.group(1)
        elif re.search(r"^\s*min_version\b", text, re.M):
            # A form the plain-string regex cannot read (table or single quotes) must not read as "no floor".
            raise RuntimeError(f"cannot parse the min_version in {rel}")
    return found


def texts_from_git(repo, ref):
    """Return (commit, texts): the floor files present at the commit `ref` resolves to; an unknown ref or an unreadable file is an error (fail closed)."""
    try:
        verify = _run(
            [
                "git",
                "-C",
                str(repo),
                "rev-parse",
                "--verify",
                "--quiet",
                f"{ref}^{{commit}}",
            ],
            "/",
            30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"cannot run git: {exc}") from exc
    commit = verify.stdout.strip()
    if verify.returncode != 0 or not commit:
        raise RuntimeError(f"cannot resolve {ref} in {repo}")
    # Every later lookup names this commit, never the mutable ref, so a ref that moves mid-read cannot mix two trees.
    texts = {}
    for rel in FLOOR_FILES:
        try:
            listed = _run(
                ["git", "-C", str(repo), "ls-tree", "--name-only", commit, "--", rel],
                "/",
                30,
            )
            shown = None
            if listed.returncode == 0 and listed.stdout.strip():
                shown = _run(
                    ["git", "-C", str(repo), "show", f"{commit}:{rel}"], "/", 30
                )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"cannot run git: {exc}") from exc
        if listed.returncode != 0 or (shown is not None and shown.returncode != 0):
            raise RuntimeError(f"cannot read {rel} at {commit}")
        if shown is not None:  # a file absent at the ref declares no floor
            texts[rel] = shown.stdout
    return commit, texts


def texts_from_dir(root):
    texts = {}
    for rel in FLOOR_FILES:
        try:
            texts[rel] = (Path(root) / rel).read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimeError(f"cannot read {rel} in {root}") from exc
    return texts


def running_version(executable):
    """The version a mise binary reports. A non-zero exit or an unexpected line is an error."""
    try:
        result = _run([str(executable), "--version"], "/", 30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"cannot run {executable} --version: {exc}") from exc
    if result.returncode != 0:
        tail = (result.stderr or result.stdout).strip()[-200:]
        raise RuntimeError(
            f"{executable} --version failed (rc {result.returncode}): {tail}"
        )
    match = _VERSION_OUT.match(result.stdout.strip())
    if match is None:
        raise RuntimeError(f"cannot parse the version from {executable} --version")
    return match.group(1)


def _older(running, required):
    return deps_bulk_floor._version(running) < deps_bulk_floor._version(required)


def _fetch(repo, ref):
    """Refresh origin/<branch> so the incoming floor is read from the merged tip; False when it fails."""
    if not ref.startswith("origin/"):
        return True
    branch = ref.removeprefix("origin/")
    try:
        result = _run(
            [
                "git",
                "-C",
                str(repo),
                "fetch",
                "--quiet",
                "origin",
                f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
            ],
            "/",
            120,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _replaceable(executable):
    """self-update swaps the binary in place, so the user needs write access to its real directory."""
    return os.access(os.path.dirname(os.path.realpath(executable)), os.W_OK)


def ensure(repo, ref, fetch=False):
    """Return 0 when the binary meets the floor at `ref` (after moving it forward if needed), else 1."""
    if fetch and not _fetch(repo, ref):
        # A stale origin/main could miss the new floor, and the land needs the network anyway.
        print(
            f"{_PREFIX}: STOP: could not fetch {ref}; nothing was changed",
            file=sys.stderr,
        )
        return 1
    try:
        commit, texts = texts_from_git(repo, ref)
        floors = floors_from_texts(texts)
    except RuntimeError as exc:
        print(f"{_PREFIX}: STOP: {exc}; nothing was changed", file=sys.stderr)
        return 1
    at = f"{ref} ({commit[:12]})"
    if not floors:
        print(f"{_PREFIX}: {at} declares no min_version; nothing to do")
        return 0
    required = max(floors.values(), key=deps_bulk_floor._version)
    selected = shutil.which("mise")
    if selected is None:
        print(
            f"{_PREFIX}: STOP: mise is not on PATH; nothing was changed",
            file=sys.stderr,
        )
        return 1
    try:
        running = running_version(selected)
    except RuntimeError as exc:
        print(f"{_PREFIX}: STOP: {exc}; nothing was changed", file=sys.stderr)
        return 1
    if not _older(running, required):
        print(f"{_PREFIX}: mise {running} meets min_version {required} at {at}")
        return 0
    command = f"{selected} self-update {required} --yes"
    print(
        f"{_PREFIX}: mise {running} is below the incoming min_version {required} at {at}; "
        "moving the binary forward first",
        file=sys.stderr,
    )
    try:
        executable = deps_bulk_floor.standalone_mise_path()
    except RuntimeError as exc:
        print(
            f"{_PREFIX}: STOP: {exc}. Nothing was changed. A human runs: {command}",
            file=sys.stderr,
        )
        return 1
    command = f"{executable} self-update {required} --yes"
    if not _replaceable(executable):
        print(
            f"{_PREFIX}: STOP: {executable} is not writable by this user (a system install). Nothing was changed. "
            f"Reinstall the pinned version through this environment's bootstrap (pc:up, vm:up or container:up), "
            f"or a user with write access runs: {command}",
            file=sys.stderr,
        )
        return 1
    try:
        update = _run([str(executable), "self-update", required, "--yes"], "/", 600)
    except (OSError, subprocess.SubprocessError) as exc:
        print(
            f"{_PREFIX}: STOP: self-update did not run ({exc}). A human runs: {command}",
            file=sys.stderr,
        )
        return 1
    if update.returncode != 0:
        tail = (update.stderr or update.stdout).strip()[-300:]
        print(
            f"{_PREFIX}: STOP: self-update failed (rc {update.returncode}): {tail}\n"
            f"Nothing else was changed. A human runs: {command}",
            file=sys.stderr,
        )
        return 1
    try:
        now = running_version(executable)
    except RuntimeError as exc:
        print(f"{_PREFIX}: STOP: {exc}. A human runs: {command}", file=sys.stderr)
        return 1
    if _older(now, required):
        print(
            f"{_PREFIX}: STOP: mise is still {now} after self-update. A human runs: {command}",
            file=sys.stderr,
        )
        return 1
    print(f"{_PREFIX}: moved mise {running} -> {now} (min_version {required} at {at})")
    return 0


def check(repo):
    """Doctor row: the running binary equals the checkout's pin. Skips on CI and in repo scope."""
    off_host = os.environ.get("CI") or os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo"
    if off_host and not os.environ.get(
        "DOTFILES_DOCTOR_CANARY"
    ):  # the canary runner must see the real verdict
        print(
            f"SKIP: {_PREFIX} is a live-host check (CI or DOTFILES_DOCTOR_SCOPE=repo)"
        )
        return 0
    try:
        floors = floors_from_texts(texts_from_dir(repo))
    except RuntimeError as exc:
        print(f"{_PREFIX}: {exc}", file=sys.stderr)
        return 1
    if set(floors) != set(FLOOR_FILES) or len(set(floors.values())) != 1:
        print(
            f"{_PREFIX}: min_version is missing or differs between {', '.join(FLOOR_FILES)}: {floors}",
            file=sys.stderr,
        )
        return 1
    pin = next(iter(floors.values()))
    selected = shutil.which("mise")
    if selected is None:
        print(f"{_PREFIX}: mise is not on PATH", file=sys.stderr)
        return 1
    try:
        running = running_version(selected)
    except RuntimeError as exc:
        print(f"{_PREFIX}: {exc}", file=sys.stderr)
        return 1
    if running == pin:
        print(f"{_PREFIX}: mise {running} equals the pin")
        return 0
    if _older(running, pin):
        print(
            f"{_PREFIX}: mise {running} is below the pin {pin}; every mise call is refused until it moves forward. "
            f"Run: {selected} self-update {pin} --yes",
            file=sys.stderr,
        )
    else:
        print(
            f"{_PREFIX}: mise {running} is ahead of the pin {pin}; never downgrade the binary, "
            "move the pin forward in every pin site (a Renovate or deps:bulk PR)",
            file=sys.stderr,
        )
    return 1


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    one = sub.add_parser(
        "ensure", help="move the binary to the incoming floor, or stop"
    )
    one.add_argument("--repo", required=True)
    one.add_argument("--ref", required=True)
    one.add_argument("--fetch", action="store_true")
    two = sub.add_parser("check", help="doctor row: running binary equals the pin")
    two.add_argument("--repo", default=".")
    args = parser.parse_args(argv)
    if args.cmd == "ensure":
        return ensure(os.path.abspath(args.repo), args.ref, args.fetch)
    return check(os.path.abspath(args.repo))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
