"""Fresh-VM disk check and base-image extras cleanup (guest /usr/bin/python3, 3.9+)."""

import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Literal lines written by cirruslabs/macos-image-templates (templates/xcode.pkr.hcl).
BASE_LINES = {
    b"export PATH=$PATH:$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator",
    b"export PATH=$HOME/flutter:$HOME/flutter/bin/:$HOME/flutter/bin/cache/dart-sdk/bin:$PATH",
}
EXTRAS = ("flutter", "android-sdk", ".rbenv")
MIN_RECOVERY_BYTES = 5_368_672_256
# Allow 6 decimal GB for ISC, Recovery and GPT overhead (matches Cirrus xcode.pkr.hcl).
OVERHEAD_BYTES = 6_000_000_000


class CapacityPendingError(RuntimeError):
    """Physical disk is resized; waiting for tart-guest-daemon APFS expansion."""


def verify(disks, data, gb):
    """Verify disk size, intact trailing Recovery partition, and expanded Data container."""
    if len(disks) != 1:
        raise SystemExit("expected one physical disk")
    disk = disks[0]
    parts = disk["Partitions"]
    if [p["Content"] for p in parts] != [
        "Apple_APFS_ISC",
        "Apple_APFS",
        "Apple_APFS_Recovery",
    ] or parts[2]["Size"] < MIN_RECOVERY_BYTES:
        raise SystemExit("unexpected layout or missing full Recovery partition")
    if data["MountPoint"] != "/System/Volumes/Data" or data["APFSPhysicalStores"] != [
        {"APFSPhysicalStore": parts[1]["DeviceIdentifier"]}
    ]:
        raise SystemExit("Data is not on the expected physical store")
    target = gb * 1_000_000_000
    if disk["Size"] < target:
        raise SystemExit(
            f"physical disk ({disk['Size']} B) smaller than requested {gb} GB"
        )
    if data["APFSContainerSize"] < target - OVERHEAD_BYTES:
        raise CapacityPendingError(
            f"Data APFS container ({data['APFSContainerSize']} B) has not expanded for {gb} GB; "
            "preserve Recovery and inspect /tmp/tart-guest-daemon.log"
        )


def wait_for_capacity(
    read_state, gb, timeout=120, interval=2, sleep=time.sleep, monotonic=time.monotonic
):
    """Wait for tart-guest-daemon to expand APFS after first boot (Cirrus PR #388)."""
    deadline = monotonic() + timeout
    while True:
        disks, data = read_state()
        try:
            verify(disks, data, gb)
            return
        except CapacityPendingError as exc:
            if monotonic() >= deadline:
                raise SystemExit(str(exc)) from None
            sleep(interval)


def prepare(home):
    """Remove undeclared base-image toolchains and their two PATH lines from shell profiles."""
    extras = [home / name for name in EXTRAS]
    for path in extras:
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise SystemExit(
                f"refusing to remove {path.name} outside a clean base clone"
            )

    zprofile = home / ".zprofile"
    edits = {}
    for path in (zprofile, home / ".profile"):
        if path.is_symlink():
            if (
                path.name == ".profile"
                and zprofile.is_file()
                and not zprofile.is_symlink()
                and path.resolve() == zprofile.resolve()
            ):
                continue
            raise SystemExit(f"unexpected symlink at {path.name}")
        if not path.exists():
            continue
        if not path.is_file():
            raise SystemExit(f"unexpected non-file at {path.name}")
        old = path.read_bytes()
        new = b"".join(
            line
            for line in old.splitlines(True)
            if line.rstrip(b"\r\n") not in BASE_LINES
        )
        if new != old:
            edits[path] = new

    for path, content in edits.items():
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=home, delete=False) as output:
                tmp = output.name
                output.write(content)
            shutil.copymode(path, tmp)
            os.replace(tmp, path)
            tmp = None
        finally:
            if tmp is not None:
                os.unlink(tmp)

    for path in extras:
        if path.exists():
            shutil.rmtree(path)


def diskutil(*args):
    return plistlib.loads(subprocess.check_output(["/usr/sbin/diskutil", *args]))


def _read_guest_state():
    return (
        diskutil("list", "-plist", "physical")["AllDisksAndPartitions"],
        diskutil("info", "-plist", "/System/Volumes/Data"),
    )


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: vm_provision.py <disk-gb>")
    if (
        subprocess.check_output(
            ["/usr/sbin/sysctl", "-n", "kern.hv_vmm_present"]
        ).strip()
        != b"1"
    ):
        raise SystemExit("expected a macOS guest")
    wait_for_capacity(_read_guest_state, int(sys.argv[1]))
    prepare(Path.home())
