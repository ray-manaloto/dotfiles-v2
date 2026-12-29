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
from subprocess import DEVNULL, PIPE, Popen, check_output, run

from fleet.core import FleetHost, resolve_target
from offload import core

IDLE_TIMEOUT = 60
MAX_TRANSFER_BYTES = 1 << 30
FRESH_SECONDS = 48 * 3600


def run_with_coverage(cmd, specs, **options):
    # Only relay declared source labels and known states, never raw Docker/SSH errors.
    proc = run(cmd, stderr=PIPE, **options)
    for line in (proc.stderr or b"").decode(errors="replace").splitlines():
        label, _, state = line.partition(": ")
        if label.removeprefix("plan source ") in specs and re.fullmatch(
            r"(optional )?(present|empty|missing|unreadable|git root refused)"
            r"( \(symlink refused\))?( \(size or link exclusions=[0-9]+\))?",
            state,
        ):
            sys.stderr.write(f"{line}\n")
    proc.check_returncode()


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
        image = query("inspect", "-f", "{{.Image}}", "dotfiles-v2")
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
        run_with_coverage(cmd, specs, input=src, stdout=age.stdin, timeout=900)
    if age.returncode:
        sys.exit("encryption failed")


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


def publish(tmp, directory, host, expected):
    stamp, _, sha = expected.partition("-")
    if not tmp.stat().st_size or core.sha256_file(tmp) != sha:
        sys.exit("checksum mismatch")
    link = directory / f"{host}-{date.fromisoformat(stamp):%Y%m%d}-{sha}.tar.zst.age"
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


def rotate(paths, rules, verified):
    today, kept = date.today(), set()
    for p in paths[1:]:
        stamp = date.fromisoformat(p.name.split("-")[1])
        month = (today.year - stamp.year) * 12 + today.month - stamp.month
        if (today - stamp).days < rules.days:
            continue
        if 0 < month <= rules.months and month not in kept:
            kept.add(month)
        elif digest(p) in verified and intact(p) and owned(p):
            (p.parent.parent / p.name).unlink()
            p.unlink()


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


def exchange(own, tmp, since, verified, specs):
    pc = resolve_target(FleetHost.PC, FleetHost.MAC)
    cmd = ["/usr/local/bin/mise", "run", "-qr", "backup:plans", "exchange"]
    with own.open("rb") as src, tmp.open("x+b") as reply:
        argv = pc.argv([*cmd, key(own), since, *verified])
        run_with_coverage(argv, specs, stdin=src, stdout=reply, timeout=1800)
        size = reply.seek(-73, 2)
        expected = reply.read().decode("ascii", errors="replace")
        reply.truncate(size)
        core._durable_sync(reply.fileno())
    return publish(tmp, own.parent, "pc", expected)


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
        files, current = {}, {}
        today = date.today().strftime("%Y%m%d")
        for side in ("mac", "pc"):
            paths = sorted(filter(owned, directory.glob(f"{side}-*.age")), reverse=True)
            files[side] = paths
            if paths and intact(paths[0]):
                age = time.time() - paths[0].stat().st_mtime
                lag = (date.today() - date.fromisoformat(key(paths[0])[:8])).days
                if lag == 0:
                    current[side] = paths[0]
                if mode == "check" and not (
                    0 <= age <= FRESH_SECONDS and 0 <= lag <= 2
                ):
                    sys.exit(f"WARN stale {side} plan backup (48h limit)")
            elif mode == "check":
                sys.exit(f"WARN no verified {side} plan backup")
        if mode == "check":
            if host == "mac":
                latest = {side: paths[:1] for side, paths in files.items()}
                recent = receipts(policy, rule, latest, max_age_seconds=FRESH_SECONDS)
                if len(recent) != len(latest):
                    sys.exit(
                        "WARN each plan origin needs a matching Drive receipt within 48h"
                    )
            return
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory) as scratch:
            tmp = Path(scratch) / "out"
            if host not in current:
                with tmp.open("xb") as dest:
                    pack(host, policy, dest)
                    core._durable_sync(dest.fileno())
                stamp = f"{today}-{core.sha256_file(tmp)}"
                current[host] = publish(tmp, directory, host, stamp)
            if host == "pc" and mode != "exchange":
                return
            synced = directory / "exchanged"
            if host == "mac" and synced.is_file(follow_symlinks=False):
                since = date.fromisoformat(synced.read_text()).strftime("%Y%m%d")
            own = current[host]
            for pending in reversed(files[host]):
                if since < key(pending)[:8] < today:
                    if intact(pending):
                        own = pending
                        break
                    sys.stderr.write(
                        f"WARN skipped damaged {host} plan {key(pending)[:8]}\n"
                    )
            tmp = Path(scratch) / "in"
            if host == "pc":
                with tmp.open("xb") as dest:
                    receive(dest)
                    dest.flush()
                    core._durable_sync(dest.fileno())
                peer = publish(tmp, directory, "mac", incoming)
                with own.open("rb") as src:
                    shutil.copyfileobj(src, sys.stdout.buffer)
                sys.stdout.buffer.write(key(own).encode())
            else:
                done = since == today and len(current) == 2 and mode == "scheduled"
                candidates = {"today": current.values()} if done else files
                verified = receipts(
                    policy,
                    rule,
                    candidates,
                    max_age_seconds=FRESH_SECONDS if done else None,
                )
                if done and len(verified) == 2:
                    return
                try:
                    peer = exchange(own, tmp, since, verified, policy.plans.pc)
                    day = Path(scratch) / "day"
                    day.write_text(min(key(own), key(peer))[:8])
                    day.replace(synced)
                finally:
                    drive()
            if min(key(own), key(peer))[:8] != today:
                return
            for paths in files.values():
                rotate(paths, policy.plans, verified)
