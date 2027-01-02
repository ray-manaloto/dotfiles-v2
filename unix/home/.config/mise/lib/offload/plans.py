"""Publish only complete, verified archives. Private hard links identify task files."""

import os
import re
import select
import shutil
import sys
import tempfile
import time
from datetime import date
from pathlib import Path
from subprocess import DEVNULL, PIPE, CalledProcessError, Popen, check_output, run

from fleet.core import FleetHost, resolve_target
from offload import core

IDLE_TIMEOUT = 60
MAX_TRANSFER_BYTES = 1 << 30
FRESH_SECONDS = 48 * 3600


def run_with_coverage(cmd, specs, **options):
    # Only relay declared source labels and known states, never raw Docker/SSH errors.
    proc = run(cmd, stderr=PIPE, **options)
    lost = []
    for line in (proc.stderr or b"").decode(errors="replace").splitlines():
        label, _, state = line.partition(": ")
        if re.fullmatch(r"WARN damaged plan copies set aside: [0-9]+", line):
            sys.stderr.write(f"{line}\n")
        if label.removeprefix("plan source ") in specs and re.fullmatch(
            r"(optional )?(present|empty|missing|unreadable|git root refused)"
            r"( \(symlink refused\))?( \(left out:( [a-z-]+=[0-9]+)+\))?",
            state,
        ):
            sys.stderr.write(f"{line}\n")
            if " new-" in state and not state.startswith("optional"):
                lost.append(line)
    proc.check_returncode()
    return lost


def pack(host, policy, dest):
    cmd = [sys.executable]
    if host == "pc":
        docker = resolve_target(FleetHost.PC, FleetHost.PC).docker()

        def query(*args):
            cmd = [*docker, *args]
            return check_output(cmd, text=True, timeout=30, stderr=DEVNULL).strip()

        volumes = query("volume", "ls", "-qf", "label=io.dotfiles-v2.project")
        if len(volumes) > 64_000:
            sys.exit("too many project volumes for one Docker command")
        try:
            # Docker can delete the image that a running guest was started from.
            image = query("image", "inspect", "-f", "{{.Id}}", "dotfiles-v2:dev")
        except CalledProcessError:
            sys.exit("no image dotfiles-v2:dev for the plan backup")
        query("volume", "inspect", "-f", "{{.Name}}", "dotfiles-v2-build")
        cmd = [*docker, "run", "-i", "--rm", "--pull=never"]
        cmd += ["--log-driver=none"]
        cmd += ["--network=none", "--read-only", "-u", "1000", "-e", "container=docker"]
        cmd += ["--entrypoint", "/opt/mise/installs/python/latest/bin/python"]
        for name in ["dotfiles-v2-build", *volumes.split()]:
            if name.endswith("-build"):
                cmd.extend(("-v", f"{name}:/plans/{name}:ro"))
        cmd.append(image)
    src = Path(__file__).with_name("pack.py").read_bytes()
    cmd += ["-I", "-B", "-", host, policy.plans.model_dump_json()]
    args = core.age_command(policy)
    with Popen(args, stdin=PIPE, stdout=dest, stderr=DEVNULL) as age:
        specs = (
            policy.plans.pc
            if host == "pc"
            else policy.plans.mac + policy.plans.mac_optional
        )
        lost = run_with_coverage(cmd, specs, input=src, stdout=age.stdin, timeout=900)
    if age.returncode:
        sys.exit("encryption failed")
    return lost


def owned(p):
    f = p.parent.parent / p.name
    return f.is_file(follow_symlinks=False) and not p.is_symlink() and p.samefile(f)


def key(p):
    return p.name.split("-", 1)[1].removesuffix(".tar.zst.age")


def digest(p):
    return key(p)[-64:]


def intact(p):
    try:
        return core.sha256_file(p) == digest(p)
    except OSError:
        return False


def report_aside(directory):
    if count := len(list(directory.glob("damaged-*"))):
        sys.stderr.write(f"WARN damaged plan copies set aside: {count}\n")


def loss_list(p):
    return p.with_name(f"left-out-{p.name}")


def publish(tmp, directory, host, expected, lost=()):
    stamp, _, sha = expected.partition("-")
    if not tmp.stat().st_size or core.sha256_file(tmp) != sha:
        sys.exit("checksum mismatch")
    link = directory / f"{host}-{date.fromisoformat(stamp):%Y%m%d}-{sha}.tar.zst.age"
    if link.is_file(follow_symlinks=False) and owned(link) and not intact(link):
        # Keep the damaged copy under one name that nothing takes for an archive.
        (directory.parent / link.name).unlink()
        link.rename(directory / f"damaged-{time.time_ns()}-{link.name}")
        report_aside(directory)
    # Each copy has its own list, and the list is there first.
    record(directory, link.name, lost)
    # An interrupted publish can leave only the private link.
    if not link.is_file(follow_symlinks=False) or core.sha256_file(link) != sha:
        link.hardlink_to(tmp)
    if not owned(link):
        (directory.parent / link.name).hardlink_to(link)
    return link


def drive(check=False):
    args = ["offload:run", "--apply", "--rule", "plans"]
    if check:
        args = ["offload:quota", "--refresh"]
    cmd = ["mise", "-C", str(Path.home()), "run", "-q", *args, "--json"]
    code, out, err = core.default_offload_runner(cmd, 80 if check else 1800)
    if code:
        expired = r"invalid_grant|expired|revoked|invalid_token|unauthorized"
        if re.search(expired, out + err, re.I):
            sys.exit("WARN Google Drive sign-in expired or revoked. Renew on Mac.")
        sys.exit("WARN Google Drive unavailable. Check sign-in, network and quota.")


def usable(host, p):
    # Only the receiver on pc limits the size.
    return intact(p) and (host == "pc" or p.stat().st_size <= MAX_TRANSFER_BYTES)


def rotate(paths, rules, verified):
    today, kept = date.today(), set()
    # A damaged or replaced copy never takes the place of a good one.
    for p in [p for p in paths if intact(p) and owned(p)][1:]:
        stamp = date.fromisoformat(p.name.split("-")[1])
        month = (today.year - stamp.year) * 12 + today.month - stamp.month
        if (today - stamp).days < rules.days:
            continue
        if 0 < month <= rules.months and month not in kept:
            kept.add(month)
        elif digest(p) in verified:
            (p.parent.parent / p.name).unlink()
            p.unlink()
            loss_list(p).unlink(missing_ok=True)


def receipts(policy, rule, files, *, max_age_seconds=None):
    log = core._load_upload_receipts(
        core.state_dir() / "uploads.jsonl",
        strict=False,
        max_age_seconds=max_age_seconds,
    )
    prefix = f"{policy.remote_name}:{policy.remote_root}/{rule.remote_prefix}/"
    return tuple(
        digest(p)
        for paths in files.values()
        for p in paths
        if log.get((prefix + p.name, digest(p))) == digest(p) and intact(p)
    )[-512:]  # Bound the SSH command. Leave excess copies for a later run.


def record(directory, side, lines):
    text = "".join(f"{s}\n" for s in dict.fromkeys(lines or ()))
    tmp = directory / f".left-out-{side}"
    tmp.write_text(text)
    tmp.replace(directory / f"left-out-{side}")


def exchange(own, tmp, since, verified, specs):
    # Stays until an exchange succeeds, so a failed one turns the check red.
    record(own.parent, "exchange", [f"no completed exchange with pc since {since}"])
    pc = resolve_target(FleetHost.PC, FleetHost.MAC)
    cmd = ["/usr/local/bin/mise", "run", "-qr", "backup:plans", "exchange"]
    with own.open("rb") as src, tmp.open("x+b") as reply:
        argv = pc.argv([*cmd, key(own), since, *verified])
        lost = run_with_coverage(argv, specs, stdin=src, stdout=reply, timeout=1800)
        size = reply.seek(-73, 2)
        expected = reply.read().decode("ascii", errors="replace")
        reply.truncate(size)
        core._durable_sync(reply.fileno())
    peer = publish(tmp, own.parent, "pc", expected, lost)
    record(own.parent, "exchange", ())
    return peer


def receive(dest):
    remaining = MAX_TRANSFER_BYTES
    fd = sys.stdin.fileno()
    while True:
        if not select.select([fd], [], [], IDLE_TIMEOUT)[0]:
            sys.exit("stalled plan transfer")
        data = os.read(fd, min(1024 * 1024, remaining + 1))
        if not data:
            return
        remaining -= len(data)
        if remaining < 0:
            sys.exit("oversized plan transfer")
        dest.write(data)


def main(mode="run", incoming="", since="00000000", *verified):
    host = core.detect_offload_host(core.default_offload_runner)
    if not host and mode in ("scheduled", "check"):
        return
    if not host or mode not in ("run", "check", "scheduled", "exchange"):
        sys.exit("requires a fleet host and valid mode")
    if mode == "exchange" and sys.stdin.isatty():
        sys.exit("refusing terminal input")
    policy = core.load_policy()
    if policy.plans is None:
        sys.exit("missing plan backup policy")
    rule = next(r for r in policy.rules if r.id == "plans")
    directory = Path.home() / rule.source_dir / ".owned"
    if directory.resolve() != directory:
        sys.exit("unsafe archive path")
    if mode == "check" and host == "mac":
        drive(check=True)
    with core.acquire_run_lock(core.state_dir() / "plans.lock"):
        files, newest, current, same_day = {}, {}, {}, []
        today = date.today().strftime("%Y%m%d")

        def settle(day):
            # Before the upload: a damaged old copy makes that fail every time.
            if day == today:
                for paths in files.values():
                    rotate(paths, policy.plans, verified)

        for side in ("mac", "pc"):
            paths = sorted(filter(owned, directory.glob(f"{side}-*.age")), reverse=True)
            files[side] = paths
            # A damaged copy can have an intact one from the same day next to it.
            last = [p for p in paths if key(p)[:8] == key(paths[0])[:8]]
            if good := next(filter(intact, last), None):
                newest[side] = good
                same_day += filter(intact, last)
                # The name holds the capture day. The file time is only its arrival.
                lag = (date.today() - date.fromisoformat(key(good)[:8])).days
                if lag == 0:
                    current[side] = good
                if mode == "check" and lag not in (0, 1):
                    sys.exit(f"WARN stale {side} plan backup (48h limit)")
            elif mode == "check":
                sys.exit(f"WARN no verified {side} plan backup")
        if mode == "check":
            report_aside(directory)
            if host == "mac":
                latest = {"latest": newest.values()}
                try:
                    recent = receipts(
                        policy, rule, latest, max_age_seconds=FRESH_SECONDS
                    )
                except ValueError:
                    sys.exit("WARN unreadable Drive upload receipts")
                if len(recent) != len(newest):
                    sys.exit(
                        "WARN each plan origin needs a matching Drive receipt within 48h"
                    )
            lists = [directory / "left-out-exchange", *map(loss_list, same_day)]
            if lost := "".join(p.read_text() for p in lists if p.is_file()):
                sys.exit(f"WARN incomplete plan backup\n{lost}")
            return
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory) as scratch:
            tmp = Path(scratch) / "out"
            if host not in current:
                with tmp.open("xb") as dest:
                    lost = pack(host, policy, dest)
                    core._durable_sync(dest.fileno())
                stamp = f"{today}-{core.sha256_file(tmp)}"
                current[host] = publish(tmp, directory, host, stamp, lost)
            if host == "pc" and mode != "exchange":
                return
            synced = directory / "exchanged"
            if host == "mac" and synced.is_file(follow_symlinks=False):
                since = date.fromisoformat(synced.read_text()).strftime("%Y%m%d")
            waiting = [p for p in reversed(files[host]) if since < key(p)[:8] < today]
            own = None
            for p in [*waiting, current[host]]:
                if usable(host, p):
                    own = p
                    break
                sys.stderr.write(
                    f"WARN skipped damaged or oversized {host} plan {key(p)[:8]}\n"
                )
            sent = key(own)[:8] if own else today
            if own is None:
                # Repeat an older copy, so that the other machine's copies still arrive.
                own = next((p for p in files[host] if usable(host, p)), current[host])
            tmp = Path(scratch) / "in"
            if host == "pc":
                with tmp.open("xb") as dest:
                    receive(dest)
                    dest.flush()
                    core._durable_sync(dest.fileno())
                peer = publish(tmp, directory, "mac", incoming)
                # The Mac's check is the one that runs every day.
                if (lost := loss_list(own)).is_file():
                    sys.stderr.write(lost.read_text())
                with own.open("rb") as src:
                    shutil.copyfileobj(src, sys.stdout.buffer)
                sys.stdout.buffer.write(key(own).encode())
                settle(min(sent, key(peer)[:8]))
            else:
                done = since == today and len(current) == 2 and mode == "scheduled"
                failed = directory / "left-out-exchange"
                done = done and not (failed.is_file() and failed.read_text())
                candidates = {"today": current.values()} if done else files
                age = FRESH_SECONDS if done else None
                try:
                    verified = receipts(policy, rule, candidates, max_age_seconds=age)
                except ValueError:
                    # Still exchange. Without receipts nothing old is removed.
                    sys.stderr.write("WARN unreadable Drive upload receipts\n")
                    verified = ()
                if done and len(verified) == 2:
                    return
                try:
                    peer = exchange(own, tmp, since, verified, policy.plans.pc)
                    reached = min(sent, key(peer)[:8])
                    day = Path(scratch) / "day"
                    day.write_text(reached)
                    day.replace(synced)
                    settle(reached)
                finally:
                    drive()
