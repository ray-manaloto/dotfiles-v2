"""pc:update detector and orchestrator. Stdlib only; runs on pc (shipped by tasks/pc/update).

Owner decisions D121-D125 (docs/decisions/decisions-log.md): pc only needs the latest drivers and updates so its
containers and GitHub self-hosted runners run optimally; the update is automatic in a nightly window with a report
afterwards; the host drains first and reboots only when required.

Subcommands (every one prints one JSON document that matches schemas/pc_update.schema.json):

* detect: sync a temporary pacman database, classify the pending updates against the relevant set, add the
  arch-audit advisories, the newest Omarchy tag and the newest actions/runner release, and write
  ~/.local/state/dotfiles-v2/pc-update/detect.json (the file the `pc-updates-current` doctor row reads).
* plan: non-mutating. Print what a run would do right now (busy slots, containers, busy guests).
* run: lock, drain the gha-slot runners, stop the containers, `omarchy update -y`, reboot only when required and only
  when pc can unlock its disk without a person (`restart_held`); otherwise the report says the restart is held.
  `--dry-run` takes the same lock and runs the same preflight, detector and checks, but stops nothing, updates
  nothing and reboots nothing: it reports which slots are idle or busy, which containers it would stop and which of
  those are busy. `--scheduled` defers while a guest is busy; a run by hand names the busy guests and stops them.
* resume: after the reboot, bring the host back, run the verification commands and write the report.

The update itself is always `omarchy update -y`; this module never calls pacman to change the system.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request

SCHEMA_VERSION = 1
OMARCHY_PATH = "/usr/share/omarchy"
STATE_DIR = os.path.expanduser("~/.local/state/dotfiles-v2/pc-update")
OMARCHY_STATE = os.path.expanduser("~/.local/state/omarchy")
MODULES_DIR = "/usr/lib/modules"
NOTIFY = "/usr/local/sbin/hw-notify"
RUNNER_DOCKERFILE = "/etc/gha-runner/Dockerfile"

# Nightly window 02:00-05:30 local; a pending relevant update is stale one window plus a grace period after it appeared.
WINDOW_SECONDS = 24 * 3600
GRACE_SECONDS = 6 * 3600
REBOOT_MAX_AGE_SECONDS = 24 * 3600
DETECT_STALE_SECONDS = 3 * 3600  # the detector runs hourly
DEFAULT_DRAIN_CAP_MINUTES = 30
UPDATE_TIMEOUT_SECONDS = 3 * 3600
REBOOT_WAIT_SECONDS = 15 * 60
FAILURE_BACKOFF_SECONDS = 20 * 3600
STALE_RUN_SECONDS = 4 * 3600
FIRMWARE_UPDATE_TIMEOUT_SECONDS = 600

# Exit codes (the pc:apply-system convention): 3 refused, 5 busy, 75 another update holds the lock.
EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_BUSY, EXIT_LOCKED = 0, 1, 3, 5, 75
FWUPD_EXIT_NOTHING_TO_DO = 2

# D400 ("All but mainboard and SSD"): allow unattended firmware installs strictly by fwupd plugin name or
# device GUID, never by display name. System Firmware (uefi_capsule), SSD/NVMe (nvme, ata, scsi) and every
# unknown plugin stay report-only ("waits for your yes").
FIRMWARE_ALLOW_PLUGINS = frozenset(
    {
        "uefi_dbx",
        "uefi_db",
        "uefi_kek",
        # Wireless receiver plugins in fwupd 2.1.10 (unifying was superseded by logitech_hidpp).
        "logitech_hidpp",
        "unifying",
        "pixart_rf",
        "corsair",
        "steelseries",
        "lenovo_accessory",
        "nordic_hid",
    }
)
FIRMWARE_ALLOW_GUIDS: frozenset[str] = frozenset()
FWUPD_DEVICE_ID = re.compile(r"^[0-9a-f]{40}$")
FWUPD_UPDATE_STATES = {
    0: "unknown",
    1: "pending",
    2: "success",
    3: "failed",
    4: "needs-reboot",
    5: "failed-transient",
}

# Relevant set, in the owner's words: kernel, firmware and drivers; the container runtime; the tailscale, mise
# and jdx tooling; Omarchy. Security advisories are added by the arch-audit pass.
CLASS_RULES = (
    (
        "container-runtime",
        re.compile(
            r"^(docker|docker-compose|docker-buildx|containerd|runc|crun|"
            r"(lib)?nvidia-container-toolkit|libnvidia-container.*|tailscale)$"
        ),
    ),
    (
        "kernel-firmware-driver",
        re.compile(
            r"^(linux(-omarchy|-lts|-zen|-hardened)?(-headers)?|linux-firmware(-.+)?|.+-ucode|"
            r"(lib32-)?nvidia(-.+)?|(lib32-)?mesa|(lib32-)?vulkan-.+|libdrm|xf86-video-.+|.+-dkms|"
            r"amdgpu.*|rocm-.+|hip-.+)$"
        ),
    ),
    ("tooling", re.compile(r"^(mise(-bin)?|hk|pitchfork|usage|fnox|aube)$")),
    ("omarchy", re.compile(r"^omarchy(-.+)?$")),
)
UPDATE_LINE = re.compile(r"^(?P<name>\S+) (?P<old>\S+) -> (?P<new>\S+)$")


def agent_process(names: str) -> re.Pattern:
    """Match a harness command. The idle check and owner check cover different processes."""
    return re.compile(rf"(^|/)({names})(\.[mc]?js|-cli)?(\s|$)")


# The five harnesses a guest supports (tasks/container/guest-smoke). zcode runs as `node .../zcode.js`, its child
# `zcode.cjs`, and `zcode-cli`. `opencode serve --service` is a shared server that stays after its clients are gone; a
# client is its own process. `codex app-server` counts: it keeps an active turn running after its client has closed.
AGENT_PROCESS = agent_process(
    r"claude|codex( app-server)?|agy|opencode(?! serve --service)|zcode"
)
SSH_LOGIN = "tailscaled be-child ssh --login-shell"
SLOT_UNIT = re.compile(r"^gha-slot@[a-z0-9_-]+\.service$")
ACTIVE_STATES = {"active", "activating", "reloading", "deactivating"}
CONTAINER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def classify(name: str) -> str | None:
    """Return the relevance class of a pending package name, or None when it is not relevant."""
    for label, pattern in CLASS_RULES:
        if pattern.fullmatch(name):
            return label
    return None


def ts_ns(now_ns: int | None = None) -> str:
    """YYYYmmddTHHMMSS.NNNNNNNNN+HHMM with a 9-digit zero-padded nanosecond field."""
    n = time.time_ns() if now_ns is None else now_ns
    moment = datetime.datetime.fromtimestamp(n // 10**9).astimezone()
    return f"{moment:%Y%m%dT%H%M%S}.{n % 10**9:09d}{moment:%z}"


def sh(argv, timeout=60, env=None, pass_fds=(), stdin_null=True):
    """Run argv; return (returncode, stdout). A missing binary or a timeout returns (127 | 124, message)."""
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL if stdin_null else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            pass_fds=pass_fds,
            check=False,
        )
    except FileNotFoundError as exc:
        return 127, str(exc)
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s: {' '.join(argv[:3])}"
    return proc.returncode, proc.stdout + (proc.stderr if proc.returncode else "")


def read_json(path: str):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def write_json(path: str, document) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------------------------- detector


def parse_updates(text: str) -> list[dict]:
    items = []
    for line in text.splitlines():
        match = UPDATE_LINE.match(line.strip())
        if match:
            items.append(match.groupdict())
    return items


def parse_build_dates(text: str) -> dict:
    """`pacman -Si` (LC_ALL=C) blocks to {name: epoch seconds of the repository Build Date}."""
    dates, name = {}, None
    for line in text.splitlines():
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if key == "Name":
            name = value
        elif key == "Build Date" and name:
            try:
                parsed = datetime.datetime.strptime(
                    " ".join(value.split()), "%a %b %d %H:%M:%S %Y"
                )
                dates[name] = int(parsed.timestamp())
            except ValueError:
                pass
    return dates


def _first_seen_key(item: dict) -> str:
    if item.get("device_id"):
        return f"fw:{item['device_id']}={item['new']}"
    return f"{item['name']}={item['new']}"


def seed_first_seen(
    items: list[dict], previous: dict, build_dates: dict, now_s: int
) -> dict:
    """Keep the first time each pending version was seen. A version never seen before starts at the repository build
    date (the update is at least that old), so a host that was never checked is not rated as freshly pending."""
    first_seen = {}
    for item in items:
        key = _first_seen_key(item)
        seen = previous.get(key)
        if not isinstance(seen, int):
            seen = min(now_s, build_dates.get(item["name"], now_s))
        first_seen[key] = seen
    return first_seen


def firmware_policy(plugin: str | None, guids: list[str] | tuple[str, ...]) -> str:
    """D400 allowlist by fwupd plugin or device GUID only; display name is never consulted."""
    if isinstance(plugin, str) and plugin in FIRMWARE_ALLOW_PLUGINS:
        return "auto"
    if FIRMWARE_ALLOW_GUIDS and any(
        isinstance(g, str) and g.lower() in FIRMWARE_ALLOW_GUIDS for g in guids
    ):
        return "auto"
    return "manual"


def firmware_attempt_key(device_id: str, version: str) -> str:
    return f"{device_id}={version}"


def load_firmware_attempts() -> dict | None:
    """Read firmware-attempts.json: {} when absent, None when present but unreadable (fail closed)."""
    path = os.path.join(STATE_DIR, "firmware-attempts.json")
    if not os.path.lexists(path):
        return {}
    doc = read_json(path)
    if not isinstance(doc, dict) or not isinstance(doc.get("attempts"), dict):
        return None
    if not all(
        isinstance(k, str) and isinstance(v, dict) for k, v in doc["attempts"].items()
    ):
        return None
    return dict(doc["attempts"])


def save_firmware_attempts(attempts: dict) -> None:
    write_json(
        os.path.join(STATE_DIR, "firmware-attempts.json"),
        {"schema_version": SCHEMA_VERSION, "attempts": attempts},
    )


def parse_firmware_upgrades(document, attempts: dict | None = None) -> list[dict]:
    """Parse `fwupdmgr get-upgrades --json` payload into normalized pending firmware devices.

    Raises ValueError on malformed structure so callers fail closed instead of treating errors as empty.
    """
    if not isinstance(document, dict) or not isinstance(document.get("Devices"), list):
        raise ValueError("fwupdmgr get-upgrades JSON missing Devices list")
    seen_attempts = attempts if isinstance(attempts, dict) else {}
    devices: list[dict] = []
    for raw in document["Devices"]:
        if not isinstance(raw, dict):
            raise ValueError("fwupdmgr get-upgrades JSON has non-object device")
        releases = raw.get("Releases")
        # fwupdmgr update selects the first release. Skipping a malformed entry
        # would charge the attempt to a different version, or hide the update.
        if (
            not isinstance(releases, list)
            or not releases
            or not isinstance(releases[0], dict)
            or not isinstance(releases[0].get("Version"), str)
            or not releases[0]["Version"].strip()
        ):
            raise ValueError("fwupdmgr get-upgrades JSON missing a valid first release")
        device_id = raw.get("DeviceId")
        if not isinstance(device_id, str) or not device_id.strip():
            raise ValueError("fwupdmgr get-upgrades JSON device missing DeviceId")
        plugin = raw.get("Plugin") if isinstance(raw.get("Plugin"), str) else ""
        raw_guids = raw.get("Guid")
        guids = (
            [g for g in raw_guids if isinstance(g, str)]
            if isinstance(raw_guids, list)
            else []
        )
        raw_flags = raw.get("Flags")
        flags = (
            [f for f in raw_flags if isinstance(f, str)]
            if isinstance(raw_flags, list)
            else []
        )
        raw_problems = raw.get("Problems")
        problems = (
            [p for p in raw_problems if isinstance(p, str)]
            if isinstance(raw_problems, list)
            else []
        )
        if "needs-shutdown" in flags and "needs-shutdown" not in problems:
            problems.append("needs-shutdown")
        name = (
            raw.get("Name").strip()
            if isinstance(raw.get("Name"), str) and raw["Name"].strip()
            else device_id
        )
        old = str(raw.get("Version") or "")
        new = releases[0]["Version"].strip()
        devices.append(
            {
                "device_id": device_id,
                "name": name,
                "plugin": plugin,
                "guids": guids,
                "old": old,
                "new": new,
                "policy": firmware_policy(plugin, guids),
                "needs_reboot": "needs-reboot" in flags,
                "updatable": "updatable" in flags and not problems,
                "problems": problems,
                "attempted": firmware_attempt_key(device_id, new) in seen_attempts,
            }
        )
    return devices


def _update_state_name(raw_state) -> str:
    if isinstance(raw_state, int) and not isinstance(raw_state, bool):
        return FWUPD_UPDATE_STATES.get(raw_state, "unknown")
    if isinstance(raw_state, str) and raw_state in FWUPD_UPDATE_STATES.values():
        return raw_state
    return "unknown"


def parse_firmware_history(document) -> list[dict]:
    """Parse `fwupdmgr get-history --json` payload into normalized history entries."""
    if not isinstance(document, dict) or not isinstance(document.get("Devices"), list):
        raise ValueError("fwupdmgr get-history JSON missing Devices list")
    entries: list[dict] = []
    for raw in document["Devices"]:
        if not isinstance(raw, dict):
            raise ValueError("fwupdmgr get-history JSON has non-object device")
        releases = raw.get("Releases") if isinstance(raw.get("Releases"), list) else []
        rel = releases[0] if releases and isinstance(releases[0], dict) else {}
        modified = raw.get("Modified")
        if not isinstance(modified, int) or isinstance(modified, bool):
            created = raw.get("Created")
            modified = (
                created
                if isinstance(created, int) and not isinstance(created, bool)
                else None
            )
        entries.append(
            {
                "device_id": str(raw.get("DeviceId") or ""),
                "name": str(raw.get("Name") or raw.get("DeviceId") or ""),
                "plugin": str(raw.get("Plugin") or ""),
                "version_old": str(raw.get("Version") or ""),
                "version_new": str(rel.get("Version") or ""),
                "update_state": _update_state_name(raw.get("UpdateState", 0)),
                "update_error": str(raw.get("UpdateError") or ""),
                "modified_epoch_s": modified,
            }
        )
    return entries


def detect_firmware(attempts: dict | None = None) -> tuple[dict, list[dict]]:
    """Refresh LVFS metadata (respecting fwupd's refresh interval) and read `fwupdmgr get-upgrades --json`.

    A failed refresh or failed upgrade read is always recorded as an error, never treated as "nothing pending".
    """
    errors: list[dict] = []
    rc, out = sh(
        ["sudo", "-n", "fwupdmgr", "refresh", "--no-remote-check", "--json"],
        timeout=180,
    )
    if rc not in (0, FWUPD_EXIT_NOTHING_TO_DO):
        errors.append(
            {
                "code": "firmware-refresh-failed",
                "detail": (out.strip() or f"exit {rc}")[:200],
            }
        )
    rc, out = sh(["fwupdmgr", "get-upgrades", "--json"], timeout=60)
    if rc != 0:
        detail = (out.strip() or f"exit {rc}")[:200]
        errors.append({"code": "firmware-detect-failed", "detail": detail})
        return {"status": "failed", "detail": detail, "devices": []}, errors
    try:
        devices = parse_firmware_upgrades(json.loads(out), attempts)
    except (ValueError, TypeError) as exc:
        detail = str(exc)[:200]
        errors.append({"code": "firmware-detect-failed", "detail": detail})
        return {"status": "failed", "detail": detail, "devices": []}, errors
    return (
        {
            "status": "ok",
            "detail": f"{len(devices)} device(s) with firmware upgrade",
            "devices": devices,
        },
        errors,
    )


def firmware_reboot_needed() -> bool | None:
    """True when fwupd has a staged update waiting for reboot, False on exit 2, None when fwupdmgr fails."""
    rc, _ = sh(["fwupdmgr", "check-reboot-needed", "--json"], timeout=30)
    if rc == 0:
        return True
    if rc == FWUPD_EXIT_NOTHING_TO_DO:
        return False
    return None


def kernel_owned(release: str) -> bool | None:
    """True while an installed package owns this kernel's modules; None when pacman cannot tell."""
    path = os.path.join(MODULES_DIR, release, "modules.builtin")
    rc, out = sh(["env", "LC_ALL=C", "pacman", "-Qo", path], timeout=15)
    return True if rc == 0 else False if "No package owns" in out else None


def kernel_mismatch() -> bool | None:
    """Omarchy's own test (omarchy-update-restart): no package owns the running kernel any more. Its folder alone
    proves nothing, because kernel-modules-hook keeps a copy of it until the next boot. None: cannot tell."""
    owned = kernel_owned(os.uname().release)
    return None if owned is None else not owned


# As root: the one boot image is for the installed kernel ($1), and the key inside it opens the disk ($2). The key exists
# only in a private memory mount that disappears with this shell: TMPDIR too, because lsinitcpio first copies the whole
# image there. passphrase-only: a LUKS token must not open the disk instead of the key. Limine hands the options of its
# own entry to the image, and the image uses those inside it only without them or under Secure Boot (systemd-stub,
# settle_command_line): every line must unlock this disk with the default key file. limine.conf is read the way Limine
# 12.11.3 does (common/lib/config.c, common/menu.c); a form pc does not use is a no. Prints the reason for a no.
RESTART_PROOF = r"""
no() { echo "$1"; exit 1; }
set -- "$1" "$2" /boot/EFI/Linux/*.efi
[ $# -eq 3 ] && [ -f "$3" ] || no "not exactly one boot image"
info=$(bootctl kernel-inspect "$3")
version=$(echo "$info" | sed -n 's/^ *Version: *//p')
[ "$version" = "$1" ] || no "the boot image has kernel ${version:-unknown}, installed is $1"
image=$(echo "$info" | sed -n 's/^ *Cmdline: *//p')
[ "$(find /boot -iname limine.conf)" = /boot/limine.conf ] || no "not exactly one limine.conf"
vars=$(ls /sys/firmware/efi/efivars) || no "the boot variables cannot be read"
case $vars in
  *Loader*OneShot-* | *BootNext-*) no "the next start has its own entry or timeout" ;;
  *LoaderInfo-*) ;; # Limine always sets it: without it the folder is not mounted
  *) no "the boot variables cannot be read" ;;
esac
tr -d '\000' </boot/limine.conf | cmp -s - /boot/limine.conf || no "limine.conf is damaged"
# Prints the path of the entry that starts by default, then the start options of every entry.
conf=$(awk '
  function no(why) { print "limine.conf: " why; bad = 1; exit 1 }
  { gsub(/\r/, ""); gsub(/^[ \t]+|[ \t]+$/, "") }
  /[$][{]/ { no("macros") }
  /^\// {
    match($0, /^\/+/)
    if (RLENGTH > depth + 1) no("an entry without a parent")
    if (mine && RLENGTH > depth) no("the default entry is a folder")
    depth = RLENGTH
    shown[depth] = depth == 1 || (shown[depth - 1] && open[depth - 1])
    open[depth] = substr($0, depth + 1, 1) == "+"
    mine = shown[depth] && ++row == global["default_entry"]
    next
  }
  match($0, /^[A-Za-z_]+:/) {
    key = tolower(substr($0, 1, RLENGTH - 1)); value = substr($0, RLENGTH + 1); sub(/^[ \t]+/, "", value)
    if (!depth && key in global) no("two lines " key ":")
    if (!depth) global[key] = value
    else if (key ~ /^if_/ || (key == "protocol" && value != "efi")) no("an entry that Limine may hide")
    else if (key ~ /^(kernel_)?cmdline$/) options = options "\n" value
    else if (mine && key == "protocol") efi = 1
    else if (mine && key ~ /path$/) { paths++; if (key == "path") path = value }
  }
  END {
    if (bad) exit 1
    if (global["default_entry"] !~ /^[0-9]+$/ || "remember_last_entry" in global) no("the default entry is not a fixed number")
    if (global["timeout"] !~ /^[0-9][0-9]?$/) no("no timeout that starts the default entry")
    if (paths != 1 || !efi) no("the default entry has not exactly one path and a protocol")
    print path options
  }' /boot/limine.conf) || no "${conf:-limine.conf cannot be read}"
limine=$(printf '%s\n' "$conf" | sed 1d)
[ -n "$image" ] && [ -n "$limine" ] || no "the start options cannot be read"
set -f
# Limine waits for a key when the checksum after # is not the one of the image.
path="boot():/EFI/Linux/${3##*/}"
start=$(printf '%s\n' "$conf" | sed q)
sum=$(b2sum <"$3") || no "the checksum of the boot image cannot be computed"
[ "$start" = "$path" ] || [ "$start" = "$path#${sum%% *}" ] ||
  no "the default entry does not start this boot image, or its checksum is old"
printf '%s\n' "$image" "$limine" | while read -r line; do
  disk= root=
  # Limine cuts a longer line. The image reads quoted words as one and nothing after a word that starts with #.
  case $line in *[\"\']* | \#* | *[[:space:]]\#*) no "the start options have quotes or a comment" ;; esac
  [ ${#line} -lt 4000 ] || no "the start options are too long"
  for word in $line; do
    case $word in
      cryptkey=*) no "the start options take the key from somewhere else (cryptkey=)" ;;
      cryptdevice=*) disk="$disk ${word#cryptdevice=}" ;;
      root=*) root="$root ${word#root=}" ;;
    esac
  done
  case ${disk# } in "" | *" "*) no "the start options do not name exactly one disk (cryptdevice=)" ;; esac
  disk=${disk# } name=${disk#*:}
  [ "$root" = " /dev/mapper/${name%%:*}" ] || no "the start options unlock the disk under another name than root="
  disk=${disk%%:*}
  case $disk in *=*) disk=$(findfs "$disk" 2>/dev/null) ;; esac
  [ -n "$disk" ] && [ "$(readlink -f "$disk")" = "$(readlink -f "$2")" ] || no "the start options unlock another disk"
done || exit 1
mount -t tmpfs -o mode=0700 none /mnt && cd /mnt || no "no private memory mount"
TMPDIR=/mnt lsinitcpio -x --cpio "$3" >/dev/null 2>&1 || no "the boot image cannot be read"
[ -f hooks/encrypt ] || no "the boot image has no encrypt hook"
[ -f crypto_keyfile.bin ] || no "the boot image has no disk key"
cryptsetup open --test-passphrase --token-type passphrase-only --key-file crypto_keyfile.bin "$2" >/dev/null 2>&1 ||
  no "the key in the boot image does not open the disk"
"""


def restart_held() -> str:
    """Why pc must not restart alone, or "" when it can unlock its disk without a person. Anything unknown is a no."""
    try:
        releases = os.listdir(MODULES_DIR)
    except OSError as exc:
        return f"cannot list the kernels: {exc}"
    owned = {release: kernel_owned(release) for release in releases}
    installed = [release for release, state in owned.items() if state]
    if None in owned.values() or len(installed) != 1:
        return "cannot tell which kernel is installed"
    rc, out = sh(["findmnt", "-nvo", "SOURCE", "/"], timeout=15)
    if rc == 0:
        rc, out = sh(["lsblk", "-snro", "PATH,FSTYPE", out.strip()], timeout=15)
    disks = [x.split()[0] for x in out.splitlines() if x.endswith(" crypto_LUKS")]
    if rc != 0 or len(disks) != 1:
        return "cannot tell which disk needs the key"
    # `timeout` runs as root too: this user may not kill sudo.
    root = ["sudo", "-n", "timeout", "-k", "5", "50", "unshare", "-m", "sh", "-c"]
    rc, out = sh([*root, RESTART_PROOF, "sh", installed[0], disks[0]], timeout=90)
    return "" if rc == 0 else (out.strip().splitlines() or [f"exit {rc}"])[-1][:200]


def reboot_state(now_s: int, previous: dict | None = None) -> dict:
    """Omarchy's marker, a replaced kernel, or a staged fwupd update. `since` is the earliest evidence; kernel
    mismatch and firmware reboot have no marker file, so their start times carry over from the previous detector run.
    `held` says why a required restart must wait for a person."""
    marker = os.path.join(OMARCHY_STATE, "reboot-required")
    marker_since = int(os.stat(marker).st_mtime) if os.path.isfile(marker) else None
    mismatch = kernel_mismatch()
    carried = (previous or {}).get("mismatch_since_epoch_s")
    mismatch_since = (
        carried if isinstance(carried, int) else now_s if mismatch else None
    )
    if mismatch is False:
        mismatch_since = None
    # Unknown keeps the start time but is not "needed".
    kernel_since = mismatch_since if mismatch else None
    fw_reboot = firmware_reboot_needed()
    fw_carried = (previous or {}).get("firmware_since_epoch_s")
    fw_since = (
        fw_carried if isinstance(fw_carried, int) else now_s if fw_reboot else None
    )
    if fw_reboot is False:
        fw_since = None
    fw_start = fw_since if fw_reboot else None
    starts = [t for t in (marker_since, kernel_since, fw_start) if t is not None]
    return {
        "marker": marker_since is not None,
        "kernel_mismatch": mismatch,
        "mismatch_since_epoch_s": mismatch_since,
        "firmware_reboot": fw_reboot,
        "firmware_since_epoch_s": fw_since,
        "pending_since_epoch_s": min(starts) if starts else None,
        "required": bool(starts),
        "held": restart_held() if starts else "",
    }


def reboot_reason(reboot: dict) -> str:
    """`marker`, `kernel mismatch` and/or `firmware update`, and why the restart is held."""
    if not reboot["required"]:
        unknowns = []
        if reboot.get("kernel_mismatch") is None:
            unknowns.append("kernel unknown")
        if "firmware_reboot" in reboot and reboot["firmware_reboot"] is None:
            unknowns.append("firmware reboot unknown")
        return "; ".join(unknowns)
    reasons = []
    if reboot.get("marker"):
        reasons.append("marker")
    if reboot.get("kernel_mismatch"):
        reasons.append("kernel mismatch")
    if reboot.get("firmware_reboot"):
        reasons.append("firmware update")
    reason = ", ".join(reasons) or "kernel mismatch"
    return f"{reason}; {held}" if (held := held_text(reboot)) else reason


def held_text(reboot: dict) -> str:
    return f"restart needed, held: {reboot['held']}" if reboot.get("held") else ""


def advisories() -> dict:
    """Vulnerable installed packages that already have a fix (arch-audit -u)."""
    rc, out = sh(["arch-audit", "--upgradable"], timeout=60)
    if rc == 127:
        return {
            "status": "unavailable",
            "items": [],
            "detail": "arch-audit is not installed",
        }
    if rc not in (0, 1):
        return {"status": "failed", "items": [], "detail": out.strip()[:200]}
    items = [line.strip() for line in out.splitlines() if line.strip()]
    return {"status": "ok", "items": items, "detail": f"{len(items)} advisory line(s)"}


def http_json(url: str):
    request = urllib.request.Request(url, headers={"User-Agent": "dotfiles-pc-update"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)


def version_tuple(text: str) -> tuple:
    """Order 4.6.0rc1 before 4.6.0 and 4.6.0rc2 after rc1; non-numeric junk sorts first."""
    match = re.match(r"^v?(\d+(?:\.\d+)*)(?:[-.]?(rc|beta|alpha)\.?(\d+))?", text)
    if not match:
        return ((-1,), 0, 0)
    core = tuple(int(p) for p in match.group(1).split("."))
    rank = {None: 3, "rc": 2, "beta": 1, "alpha": 0}[match.group(2)]
    return (core, rank, int(match.group(3) or 0))


def omarchy_tags() -> dict:
    """Leading indicator only: a tag newer than the installed package is not installable until Arch carries it."""
    rc, out = sh(["pacman", "-Q", "omarchy"], timeout=15)
    installed = out.split()[1] if rc == 0 and len(out.split()) > 1 else None
    rc, out = sh(
        ["git", "ls-remote", "--tags", "--refs", "https://github.com/omacom/omarchy"],
        timeout=30,
    )
    if rc != 0:
        return {
            "status": "failed",
            "installed": installed,
            "latest": None,
            "newer": False,
        }
    tags = [
        line.split("refs/tags/")[-1]
        for line in out.splitlines()
        if "refs/tags/" in line
    ]
    latest = max(tags, key=version_tuple) if tags else None
    newer = bool(
        latest
        and installed
        and version_tuple(latest) > version_tuple(installed.split("-")[0])
    )
    return {"status": "ok", "installed": installed, "latest": latest, "newer": newer}


def runner_release() -> dict:
    pinned = None
    try:
        with open(RUNNER_DOCKERFILE, encoding="utf-8") as handle:
            found = re.search(r"^ARG RUNNER_VERSION=(\S+)", handle.read(), re.M)
        pinned = found.group(1) if found else None
        latest = http_json(
            "https://api.github.com/repos/actions/runner/releases/latest"
        )["tag_name"].lstrip("v")
    except (OSError, ValueError, KeyError) as exc:
        return {
            "status": "failed",
            "pinned": pinned,
            "latest": None,
            "newer": False,
            "detail": str(exc)[:120],
        }
    newer = bool(pinned and version_tuple(latest) > version_tuple(pinned))
    return {"status": "ok", "pinned": pinned, "latest": latest, "newer": newer}


def detect(now_s: int | None = None) -> dict:
    now_s = int(time.time()) if now_s is None else now_s
    errors, items, build_dates = [], [], {}
    with tempfile.TemporaryDirectory(prefix="pc-update-") as directory:
        env = {**os.environ, "CHECKUPDATES_DB": f"{directory}/db", "LC_ALL": "C"}
        try:
            proc = subprocess.run(
                ["checkupdates"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=180,
                env=env,
                check=False,
            )
            if proc.returncode == 0:
                items = parse_updates(proc.stdout)
            elif proc.returncode != 2:
                errors.append(
                    {"code": "checkupdates-failed", "detail": proc.stderr.strip()[:200]}
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append({"code": "checkupdates-failed", "detail": str(exc)[:200]})
        wanted = [i["name"] for i in items if classify(i["name"])]
        if wanted:
            rc, out = sh(
                ["pacman", "--dbpath", f"{directory}/db", "-Si", *wanted],
                timeout=60,
                env=env,
            )
            if rc == 0:
                build_dates = parse_build_dates(out)
            else:
                errors.append(
                    {"code": "build-date-failed", "detail": out.strip()[:200]}
                )
    previous_doc = read_json(os.path.join(STATE_DIR, "detect.json")) or {}
    previous = previous_doc.get("first_seen", {})
    if not isinstance(previous, dict):
        previous = {}
    relevant = [
        {**i, "class": classify(i["name"])} for i in items if classify(i["name"])
    ]
    audit = advisories()
    if audit["status"] in ("unavailable", "failed"):
        errors.append(
            {"code": "advisories-" + audit["status"], "detail": audit["detail"]}
        )
    adv_items = [
        {
            "name": line.split()[1] if len(line.split()) > 1 else line,
            "old": "-",
            "new": "fix",
            "class": "security-advisory",
        }
        for line in audit["items"]
    ]
    if any(e["code"] == "checkupdates-failed" for e in errors) and isinstance(
        previous_doc.get("relevant"), list
    ):
        # The source failed: keep what was known instead of reporting an empty, healthy-looking list.
        relevant = [
            r
            for r in previous_doc["relevant"]
            if r.get("class") not in ("security-advisory", "firmware")
        ]
    attempts = load_firmware_attempts()
    if attempts is None:
        errors.append(
            {
                "code": "firmware-attempts-unreadable",
                "detail": "firmware-attempts.json cannot be read",
            }
        )
    fw_state, fw_errors = detect_firmware(attempts)
    errors.extend(fw_errors)
    fw_items = [
        {
            "name": d["name"],
            "old": d["old"],
            "new": d["new"],
            "class": "firmware",
            "device_id": d["device_id"],
            "plugin": d["plugin"],
            "policy": d["policy"],
            "attempted": d["attempted"],
            "updatable": d["updatable"],
        }
        for d in fw_state["devices"]
    ]
    if any(e["code"] == "firmware-detect-failed" for e in fw_errors):
        if isinstance(previous_doc.get("relevant"), list):
            fw_items = [
                r for r in previous_doc["relevant"] if r.get("class") == "firmware"
            ]
        prev_fw = previous_doc.get("firmware")
        if isinstance(prev_fw, dict) and isinstance(prev_fw.get("devices"), list):
            fw_state["devices"] = prev_fw["devices"]
    # Only the very first run has no history: it dates a pending version by its build date. Afterwards a version
    # is as old as the first run that saw it, so the doctor never rates an update older than the host knew.
    seed_dates = build_dates if not previous_doc else {}
    all_relevant = relevant + adv_items + fw_items
    first_seen = seed_first_seen(all_relevant, previous, seed_dates, now_s)
    for item in all_relevant:
        item["first_seen_epoch_s"] = first_seen.get(_first_seen_key(item), now_s)
    document = {
        "schema_version": SCHEMA_VERSION,
        "kind": "detect",
        "generated_at": ts_ns(),
        "generated_epoch_s": now_s,
        "total_pending": len(items) + len(fw_items),
        "relevant": all_relevant,
        "first_seen": first_seen,
        "advisories": audit,
        "firmware": fw_state,
        "omarchy_tag": omarchy_tags(),
        "runner_release": runner_release(),
        "reboot": reboot_state(now_s, previous_doc.get("reboot")),
        "deferral": previous_doc.get("deferral"),
        "errors": errors,
        "returns": [],
    }
    write_json(os.path.join(STATE_DIR, "detect.json"), document)
    return document


def record_deferral(state: dict, detail: str) -> None:
    """Keep why a scheduled run deferred where the doctor row reads it; the hourly detector carries it over. "" when a
    run got past the busy guests."""
    now_s = int(time.time())
    state["deferral"] = {"epoch_s": now_s, "detail": detail} if detail else None
    write_json(os.path.join(STATE_DIR, "detect.json"), state)


def evaluate_state(state, now_s: int, running: bool = False) -> list[str]:
    """Doctor logic: every reason the pc is not current. An empty list is green. A held restart does not count while a
    run verifies itself: it reads this, and a good update must not end as failed for it."""
    if not isinstance(state, dict) or state.get("kind") != "detect":
        return [
            "no detector state: the pc-update detector has never run (apply it with `mise run pc:apply-system --apply`)"
        ]
    problems = []
    age = now_s - int(state.get("generated_epoch_s", 0))
    if age > DETECT_STALE_SECONDS:
        problems.append(
            f"detector state is {age // 3600}h old (hourly detector is not running)"
        )
    broken = sorted(
        {
            e.get("code", "")
            for e in state.get("errors", [])
            if e.get("code")
            in (
                "checkupdates-failed",
                "build-date-failed",
                "firmware-refresh-failed",
                "firmware-detect-failed",
                "firmware-attempts-unreadable",
            )
        }
    )
    if broken:
        problems.append(
            f"detector source failed ({', '.join(broken)}): pending updates cannot be seen"
        )
    limit = WINDOW_SECONDS + GRACE_SECONDS
    stale = [
        r
        for r in state.get("relevant", [])
        if now_s - int(r.get("first_seen_epoch_s", 0)) > limit
        and not (
            running
            and r.get("class") == "firmware"
            and (
                r.get("policy") == "manual"
                or r.get("attempted")
                or r.get("updatable") is False
            )
        )
    ]
    if stale:
        stale_manual = [
            r
            for r in stale
            if r.get("class") == "firmware" and r.get("policy") == "manual"
        ]
        stale_other = [r for r in stale if r not in stale_manual]
        if stale_other:
            oldest = (
                max(now_s - int(r.get("first_seen_epoch_s", 0)) for r in stale_other)
                // 3600
            )
            names = ", ".join(sorted({r["name"] for r in stale_other})[:6])
            problems.append(
                f"{len(stale_other)} relevant update(s) pending past one window plus grace (oldest {oldest}h): {names}"
            )
        if stale_manual:
            oldest = (
                max(now_s - int(r.get("first_seen_epoch_s", 0)) for r in stale_manual)
                // 3600
            )
            names = ", ".join(sorted({r["name"] for r in stale_manual})[:6])
            problems.append(
                f"{len(stale_manual)} firmware update(s) waits for your yes (oldest {oldest}h): {names}"
            )
    reboot = state.get("reboot", {})
    since = reboot.get("pending_since_epoch_s")
    if (
        reboot.get("required")
        and since is not None
        and now_s - int(since) > REBOOT_MAX_AGE_SECONDS
        and not (running and reboot.get("held"))
    ):
        hours = (now_s - int(since)) // 3600
        problems.append(
            f"{held_text(reboot)} (for {hours}h)"
            if held_text(reboot)
            else f"reboot required for {hours}h (marker, replaced kernel or firmware older than 24h)"
        )
    if "kernel_mismatch" in reboot and reboot["kernel_mismatch"] is None:
        problems.append("pacman cannot tell whether the running kernel was replaced")
    if "firmware_reboot" in reboot and reboot["firmware_reboot"] is None:
        problems.append("fwupdmgr cannot tell whether a firmware update needs a reboot")
    deferral = state.get("deferral")
    if problems and deferral and now_s - deferral["epoch_s"] <= limit:
        hours = (now_s - deferral["epoch_s"]) // 3600
        problems.append(f"last nightly run deferred {hours}h ago: {deferral['detail']}")
    return problems


# ---------------------------------------------------------------------------------------------- run phases


def slot_units() -> list[str] | None:
    rc, out = sh(
        ["systemctl", "list-units", "--plain", "--no-legend", "--all", "gha-slot@*"],
        timeout=30,
    )
    if rc != 0:
        return None
    units = []
    for line in out.splitlines():
        fields = line.split()
        if (
            len(fields) > 3
            and SLOT_UNIT.match(fields[0])
            and fields[2] in ACTIVE_STATES
        ):
            units.append(fields[0])
    return units


def runner_containers() -> list[str] | None:
    rc, out = sh(["docker", "ps", "--format", "{{.Names}}"], timeout=30)
    return None if rc != 0 else [n for n in out.split() if n.startswith("pc-x86-")]


def slot_busy(unit: str, containers: list[str]) -> bool | None:
    """True when a Runner.Worker runs in the slot's job container, None when the state cannot be told."""
    slot = unit[len("gha-slot@") : -len(".service")]
    prefix = f"pc-x86-{slot}-"
    mine = [
        c
        for c in containers
        if c.startswith(prefix) and re.fullmatch(r"\d{14}", c[len(prefix) :])
    ]
    for container in mine:
        rc, _ = sh(
            ["docker", "exec", container, "pgrep", "-f", "Runner.Worker"], timeout=20
        )
        if rc == 0:
            return True
        if rc not in (1,):
            return None
    return False


def guest_names() -> list[str] | None:
    """Every running container except the runners' job containers; None when docker cannot list them."""
    rc, out = sh(["docker", "ps", "--format", "{{.Names}}"], timeout=30)
    if rc != 0:
        return None
    return [
        n
        for n in out.split()
        if CONTAINER_NAME.fullmatch(n) and not n.startswith("pc-x86-")
    ]


def exec_sessions(name: str) -> int | None:
    """Exec sessions in a guest without Docker's own health check, which is one while it runs (#1480). None when the
    guest cannot be read; an exec that cannot be read counts as a session."""
    rc, out = sh(
        [
            "docker",
            "container",
            "inspect",
            "--format",
            "[{{json .ExecIDs}},{{json .Config.Healthcheck}},{{json .Config.Shell}}]",
            name,
        ],
        timeout=20,
    )
    if rc != 0:
        return None
    try:
        execs, health, shell = json.loads(out)
        test = (health or {}).get("Test") or []
    except (ValueError, TypeError, AttributeError):
        return None
    check = test[1:]
    if test[:1] == ["CMD-SHELL"]:
        check = [*(shell or ["/bin/sh", "-c"]), *check]
    count = 0
    for exec_id in execs or []:
        rc, out = sh(
            [
                "curl",
                "-sS",
                "--unix-socket",
                "/var/run/docker.sock",
                f"http://localhost/exec/{exec_id}/json",
            ],
            timeout=20,
        )
        try:
            seen = json.loads(out) if rc == 0 else {}
            if seen.get("ExitCode") is not None or str(
                seen.get("message", "")
            ).startswith("No such exec instance"):
                continue  # it ended after the list was read
            command = [
                seen["ProcessConfig"]["entrypoint"],
                *(seen["ProcessConfig"]["arguments"] or []),
            ]
        except (ValueError, TypeError, KeyError, AttributeError):
            command = None
        if command is None or command != check:
            count += 1
    return count


def live_agent_containers(names: list[str] | None) -> list[dict]:
    """The busy guests and why: an exec session, a Tailscale SSH login or an agent process. A guest that cannot be
    read is busy too, and so is everything when docker cannot list the guests (None). Docker's own
    health check is not a session (exec_sessions)."""
    if names is None:
        return [{"container": "every guest", "agents": ["unreadable"]}]
    found = []
    for name in names:
        execs = exec_sessions(name)
        # docker top rejects a column list without pid ("Couldn't find PID field in ps output").
        top_rc, top = sh(["docker", "top", name, "-eo", "pid,etimes,args"], timeout=20)
        if execs is None or top_rc != 0:
            found.append({"container": name, "agents": ["unreadable"]})
            continue
        ages: dict[str, int] = {}  # the oldest process of each kind, in seconds
        for fields in (line.split(None, 2) for line in top.splitlines()[1:]):
            args = fields[2] if len(fields) == 3 else ""
            agent = AGENT_PROCESS.search(args)
            kind = "ssh session" if SSH_LOGIN in args else agent and agent.group(2)
            if kind:
                ages[kind] = max(ages.get(kind, 0), int(fields[1]))
        why = [f"{kind} {age_text(age)}" for kind, age in ages.items()]
        if execs:
            why.append("exec session")  # docker gives no age for it
        if why:
            found.append({"container": name, "agents": sorted(why)})
    return found


def age_text(seconds: int) -> str:
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h" if seconds < 48 * 3600 else f"{seconds // 86400}d"


def busy_text(guests: list[dict]) -> str:
    return (
        "; ".join(f"{g['container']} ({', '.join(g['agents'])})" for g in guests)
        or "none"
    )


def step(report: dict, name: str, status: str, detail: str = "") -> None:
    report["steps"].append(
        {"name": name, "status": status, "detail": detail[:400], "at": ts_ns()}
    )
    sys.stderr.write(f"pc:update {status:7} {name}{': ' + detail if detail else ''}\n")


def new_firmware_report() -> dict:
    return {"attempted": [], "skipped": [], "manual": [], "history": []}


def new_report(mode: str, run_id: str) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "report",
        "run_id": run_id,
        "mode": mode,
        "started_at": ts_ns(),
        "finished_at": None,
        "outcome": "running",
        "steps": [],
        "drained_units": [],
        "stopped_containers": [],
        "live_agent_containers": [],
        "firmware": new_firmware_report(),
        "reboot": {"required": False, "performed": False, "reason": ""},
        "verification": {},
        "errors": [],
        "returns": [],
    }


def ret(report: dict, code: str, detail: str = "") -> None:
    report["returns"].append({"code": code, "detail": detail[:300]})


def fail(report: dict, code: str, detail: str) -> None:
    report["errors"].append({"code": code, "detail": detail[:300]})
    step(report, code, "failed", detail)


def preflight(report: dict, mode: str) -> bool:
    ok = True
    if (
        not os.path.isfile("/usr/bin/omarchy-update")
        or os.path.realpath(OMARCHY_PATH) != OMARCHY_PATH
    ):
        fail(
            report,
            "omarchy-missing",
            f"/usr/bin/omarchy-update or OMARCHY_PATH={OMARCHY_PATH} is not usable",
        )
        ok = False
    rc, _ = sh(["sudo", "-n", "true"], timeout=15)
    if rc != 0:
        fail(
            report,
            "sudo-unavailable",
            "sudo -n true failed; the unattended window cannot run",
        )
        ok = False
    if "OMARCHY_UPDATE_LOCK_FD" not in os.environ and mode == "run":
        fail(
            report,
            "lock-not-held",
            "run only under `omarchy-update-lock run` (tasks/pc/update wraps it)",
        )
        ok = False
    if ok:
        step(report, "preflight", "ok", f"OMARCHY_PATH={OMARCHY_PATH}, sudo -n ok")
    return ok


def drain(report: dict, cap_s: int, stop: bool) -> bool:
    """Stop idle slots at once; poll busy ones for Runner.Worker until the cap, stopping each the moment it is idle.
    At cap expiry nothing is killed: the caller restores the slots it stopped and reports (exit 5)."""
    units = slot_units()
    if units is None:
        fail(
            report,
            "slot-inventory-failed",
            "systemctl could not list the gha-slot units",
        )
        return False
    deadline = time.monotonic() + cap_s
    remaining = list(units)
    while remaining:
        containers = runner_containers()
        if containers is None:
            fail(report, "docker-unavailable", "docker ps failed while draining")
            return False
        for unit in list(remaining):
            busy = slot_busy(unit, containers)
            if busy is False and (not stop or stop_unit(report, unit)):
                remaining.remove(unit)
            elif busy is None:
                fail(
                    report,
                    "slot-state-unknown",
                    f"{unit}: Runner.Worker state cannot be told",
                )
                return False
        if remaining:
            if time.monotonic() >= deadline:
                fail(
                    report,
                    "drain-cap",
                    f"{', '.join(remaining)} still run a job after {cap_s // 60} min",
                )
                return False
            time.sleep(3)
    step(report, "drain", "ok" if stop else "would", f"{len(units)} slot(s) idle")
    return True


def stop_unit(report: dict, unit: str) -> bool:
    containers = runner_containers() or []
    if slot_busy(unit, containers) is not False:
        return False  # a job arrived between the check and the stop: keep polling
    # Recorded first: a stop that times out half way still leaves the unit for restore().
    report["drained_units"].append(unit)
    rc, out = sh(["sudo", "-n", "systemctl", "stop", unit], timeout=500)
    if rc != 0:
        fail(report, "slot-stop-failed", f"{unit}: {out.strip()[:200]}")
        return False
    return True


def container_unit(name: str) -> str | None:
    """The systemd unit that owns a container: `<name>.service`, loaded, whose ExecStart starts that very
    container (`docker start [-a] <name>` or `docker run ... --name <name>`). None for every other container.
    OSError when systemd cannot be asked: ownership is then unknown, never "unmanaged"."""
    unit = f"{name}.service"
    rc, out = sh(
        ["systemctl", "show", "-p", "LoadState", "-p", "ExecStart", "--", unit],
        timeout=20,
    )
    if rc != 0:
        raise OSError(f"systemctl show {unit} failed: {out.strip()[:150]}")
    if "LoadState=loaded" not in out.splitlines():
        return None
    pattern = (
        rf"docker (?:start (?:-a )?|run [^;]*?--name[= ]){re.escape(name)}(?=[\s;]|$)"
    )
    return unit if re.search(pattern, out) else None


def unit_active(unit: str) -> bool:
    return sh(["systemctl", "is-active", "--quiet", "--", unit], timeout=20)[0] == 0


def container_running(name: str) -> bool | None:
    """True or False as docker says; a removed container (`--rm`) is not running. None when the state
    cannot be read, which callers must not take as stopped."""
    rc, out = sh(["docker", "inspect", "-f", "{{.State.Running}}", name], timeout=20)
    if rc == 0:
        return out.strip() == "true"
    return False if re.search(r"no such (container|object)", out.lower()) else None


def wait_running(name: str, seconds: int = 60) -> bool:
    """A Type=simple unit reports started before docker has started the container: wait for it."""
    deadline = time.monotonic() + seconds
    while True:
        if container_running(name) is True:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(2)


def stop_containers(report: dict, dry_run: bool, hold: bool = False) -> bool:
    """`hold` (a scheduled run) stops nothing and returns False while a guest is busy; a run by hand only names it."""
    listed = guest_names()
    if listed is None and not hold:
        fail(report, "docker-unavailable", "docker ps failed")
        return False
    names = listed or []
    busy = live_agent_containers(listed)
    report["live_agent_containers"] = busy
    if dry_run:
        report["stopped_containers"] = []
        step(
            report,
            "containers",
            "would",
            f"busy guests: {busy_text(busy)}; stop {len(names)} ({', '.join(names) or 'none'})",
        )
        return True
    if busy:
        step(
            report,
            "busy-guests",
            "skipped" if hold else "ok",
            f"{'nothing stopped' if hold else 'stopping them anyway'}: {busy_text(busy)}",
        )
        if hold:
            return False  # nothing was stopped and nothing failed: the caller defers
    for name in names:
        # Recorded first: a stop that fails half way still leaves the name for restore().
        report["stopped_containers"].append(name)
        try:
            unit = container_unit(name)
        except OSError as exc:
            fail(report, "container-stop-failed", f"{name}: {exc}")
            return False
        if unit and unit_active(unit):
            # A unit-managed container stops through its unit (ExecStop runs docker stop), so the unit
            # is not left active-then-exited and neither restarts it mid-window nor stays inactive after.
            rc, out = sh(["sudo", "-n", "systemctl", "stop", unit], timeout=120)
            if rc == 0 and container_running(name) is not False:
                # systemctl stop succeeds even when ExecStop failed: stop the container itself.
                rc, out = sh(["docker", "stop", "-t", "30", name], timeout=90)
        else:
            rc, out = sh(["docker", "stop", "-t", "30", name], timeout=90)
        if rc != 0:
            fail(report, "container-stop-failed", f"{name}: {out.strip()[:200]}")
            return False
    step(report, "containers", "ok", f"stopped {len(names)}; {len(busy)} were busy")
    return True


def restore(report: dict) -> bool:
    """Start what this run stopped. Units and containers are restored by name, never by pattern."""
    restored = True
    for unit in report["drained_units"]:
        rc, out = sh(["sudo", "-n", "systemctl", "start", unit], timeout=120)
        step(
            report,
            f"start {unit}",
            "ok" if rc == 0 else "failed",
            "" if rc == 0 else out.strip()[:200],
        )
        if rc != 0:
            restored = False
            fail(report, "restore-failed", f"{unit}: {out.strip()[:200]}")
    for name in report["stopped_containers"]:
        try:
            unit = container_unit(name)
        except OSError as exc:
            restored = False
            fail(report, "restore-failed", f"{name}: {exc}")
            continue
        if unit:
            # Brought back through its unit: `docker start` cannot recreate a --rm container, and a
            # directly started container leaves the declared unit inactive (drift).
            if unit_active(unit) and container_running(name) is True:
                continue
            rc, out = sh(["sudo", "-n", "systemctl", "start", unit], timeout=120)
            if rc == 0 and not (wait_running(name) and unit_active(unit)):
                rc, out = 1, f"{unit} started but it or its container is not running"
        else:
            if container_running(name) is True:
                continue
            rc, out = sh(["docker", "start", name], timeout=60)
        step(
            report,
            f"start {name}",
            "ok" if rc == 0 else "failed",
            "" if rc == 0 else out.strip()[:200],
        )
        if rc != 0:
            restored = False
            fail(report, "restore-failed", f"{name}: {out.strip()[:200]}")
    return restored


TRIM_TIMEOUT_SECONDS = 20 * 60


def trim_caches(report: dict) -> None:
    """Cap the BuildKit cache before `omarchy update` takes its snapshot (#869, owner ruling 2026-12-20).

    Runners are drained and containers stopped, so no build races the prune. `host:reclaim --scheduled --cap-now`
    stays caches-only and prunes only a cache over the registry cap. Never fatal: the update runs either way.
    Drop this step once the `pc-containerd-subvolume` doctor row is green (omarchy #23872 keeps Docker out of
    the root snapshots).
    """
    rc, out = sh(
        [
            "mise",
            "-C",
            os.path.expanduser("~"),
            "run",
            "-q",
            "host:reclaim",
            "--scheduled",
            "--cap-now",
        ],
        timeout=TRIM_TIMEOUT_SECONDS,
        env={**os.environ, "MISE_YES": "1"},
    )
    tail = " | ".join(out.strip().splitlines()[-2:])
    step(report, "trim-caches", "ok" if rc == 0 else "failed", f"rc={rc} {tail}"[:300])


@contextlib.contextmanager
def signals_noted():
    """SIGTERM and SIGHUP are only noted in the yielded list while the block runs."""
    pending: list[int] = []
    old = {
        sig: signal.signal(sig, lambda signum, frame: pending.append(signum))
        for sig in (signal.SIGTERM, signal.SIGHUP)
    }
    try:
        yield pending
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def run_update(report: dict) -> bool:
    fd = int(os.environ["OMARCHY_UPDATE_LOCK_FD"])
    env = {
        **os.environ,
        "OMARCHY_PATH": OMARCHY_PATH,
        "OMARCHY_UPDATE_UNATTENDED": "1",
        "MISE_YES": "1",
    }
    # A termination signal must not make subprocess.run SIGKILL the update half way through a pacman
    # transaction: note it, let the update finish, then raise once the child has exited.
    with signals_noted() as pending:
        rc, out = sh(
            ["omarchy-update", "-y"],
            timeout=UPDATE_TIMEOUT_SECONDS,
            env=env,
            pass_fds=(fd,),
        )
    if pending:
        step(report, "omarchy-update", "ok" if rc == 0 else "failed", f"rc={rc}")
        raise SystemExit(128 + pending[0])
    tail = " | ".join(out.strip().splitlines()[-3:])
    step(report, "omarchy-update", "ok" if rc == 0 else "failed", f"rc={rc} {tail}")
    if rc != 0:
        report["errors"].append(
            {"code": "update-failed", "detail": f"rc={rc} {tail}"[:300]}
        )
    return rc == 0


def notify(report: dict, text: str) -> None:
    priority = "high" if report["outcome"] != "ok" else "default"
    rc, out = sh(["sudo", "-n", NOTIFY, priority, text], timeout=30)
    if rc != 0:
        report["errors"].append({"code": "notify-failed", "detail": out.strip()[:200]})


def verification(report: dict, checkout: str) -> None:
    """pc:doctor and the pc ready table, the same commands the owner reads."""
    commands = {
        "pc-doctor": ["mise", "-C", checkout, "run", "pc:doctor"],
        "ready-table": [
            "mise",
            "-C",
            checkout,
            "run",
            "ready:table",
            "--targets",
            "pc",
            "--no-save",
        ],
    }
    # Closing the descriptor releases the verification marker even on an interrupted run.
    with open(os.path.join(STATE_DIR, "verifying.lock"), "a") as lock:
        # The doctor briefly takes a shared lock. Still run both checks if the marker stays busy.
        deadline = time.monotonic() + 1
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    step(
                        report,
                        "verification-lock",
                        "failed",
                        "timed out waiting for verifying.lock",
                    )
                    break
                time.sleep(min(0.05, remaining))
        for name, argv in commands.items():
            rc, out = sh(argv, timeout=900, env={**os.environ, "MISE_YES": "1"})
            report["verification"][name] = {
                "exit": rc,
                "tail": " | ".join(out.strip().splitlines()[-4:])[:400],
            }
            step(report, name, "ok" if rc == 0 else "failed", f"exit {rc}")


def failed_verification_note(report: dict) -> str:
    """Names the verification commands that failed, so the owner's notice says what to look at."""
    names = [n for n, v in report["verification"].items() if v["exit"]]
    return f" (verification failed: {', '.join(names)})" if names else ""


def update_status(report: dict) -> str | None:
    """Status of the omarchy-update step; None when the run stopped before the step was recorded."""
    steps = {s["name"]: s["status"] for s in report.get("steps", [])}
    return steps.get("omarchy-update")


def pause_note(last) -> str:
    """What to tell the owner while scheduled runs are paused, else "". `last` is last-report.json: {} when there is
    none, None when it cannot be read, which pauses. Every update replaces the only snapshot (#1102)."""
    if isinstance(last, dict):
        status = update_status(last)
        codes = [e["code"] for e in last.get("errors", [])]
        cut_off = status is None and "update-failed" in codes
        if last.get("outcome") != "failed" or not (status == "failed" or cut_off):
            return ""
    return (
        "Nightly updates are paused. The next update replaces the only snapshot: check pc, roll back first if it is "
        "broken, then start one by hand: `mise run pc:update`"
    )


def last_report() -> dict | None:
    path = os.path.join(STATE_DIR, "last-report.json")
    return read_json(path) if os.path.lexists(path) else {}


def finish(report: dict, outcome: str, text: str, state_path: str, send: bool) -> int:
    report["outcome"] = outcome
    # A refusal or deferral changed nothing. While paused only a run that did the update step replaces the report.
    last = last_report()
    keep = outcome in ("refused", "deferred") or (
        pause_note(last) and update_status(report) not in ("ok", "failed")
    )
    if note := pause_note(last if keep else report):
        text = f"{text}. {note}"
    report["finished_at"] = ts_ns()
    ret(
        report,
        {
            "ok": "updated",
            "busy": "aborted",
            "refused": "refused",
            "deferred": "deferred",
        }.get(outcome, "failed"),
        text,
    )
    path = os.path.join(STATE_DIR, "reports", f"{report['run_id']}.json")
    write_json(path, report)
    if not keep:
        write_json(os.path.join(STATE_DIR, "last-report.json"), report)
    if os.path.exists(state_path):
        if any(e.get("code") == "restore-failed" for e in report["errors"]):
            # Workloads are still stopped: keep the record so the next resume retries the restore.
            kept = read_json(state_path)
            if isinstance(kept, dict):
                kept["phase"] = "draining"
                # The record on disk predates the drain: carry what this run stopped, and its update step.
                for key in ("drained_units", "stopped_containers", "steps"):
                    kept["report"][key] = list(report[key])
                write_json(state_path, kept)
        else:
            os.unlink(state_path)
    if send:
        notify(report, text)
        write_json(path, report)
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return {
        "ok": EXIT_OK,
        "deferred": EXIT_OK,
        "busy": EXIT_BUSY,
        "refused": EXIT_REFUSED,
    }.get(outcome, EXIT_FAILED)


def refresh_detect(report: dict) -> None:
    """Re-read the pending list after the update so verification and the doctor see the new state."""
    try:
        state = detect()
        step(report, "detect", "ok", f"{len(state['relevant'])} relevant pending")
    except Exception as exc:  # the report must still finish
        step(report, "detect", "failed", str(exc)[:200])


def recent_failure(now_s: float) -> bool:
    """A scheduled run does not retry for 20 hours after a failed one: every try interrupts runners and containers.
    After a failed or cut-off update it never retries: only a run by hand does."""
    path = os.path.join(STATE_DIR, "last-report.json")
    last = last_report()
    if pause_note(last):
        return True
    if not last or last.get("outcome") != "failed":
        return False
    try:
        return now_s - os.stat(path).st_mtime < FAILURE_BACKOFF_SECONDS
    except OSError:
        return False


def checkout_dir() -> str:
    return os.path.expanduser("~/dev/dotfiles-v2")


def firmware_read_failure(state: dict) -> dict | None:
    """A cached list is useful to the doctor, but cannot authorize an install."""
    for error in state.get("errors", []):
        if error.get("code") in ("firmware-refresh-failed", "firmware-detect-failed"):
            return error
    fw = state.get("firmware") or {}
    if fw.get("status") == "failed":
        return {
            "code": "firmware-detect-failed",
            "detail": fw.get("detail") or "fwupdmgr get-upgrades failed",
        }
    return None


def firmware_plan_detail(state: dict, attempts: dict | None) -> str:
    """Human summary of pending firmware for --plan and --dry-run."""
    fw = state.get("firmware") or {}
    devices = fw.get("devices") or []
    if failure := firmware_read_failure(state):
        return f"fwupd read failed: {failure['detail']}"
    if not devices:
        return "none pending"
    auto, manual, skipped = [], [], []
    for dev in devices:
        label = (
            f"{dev['name']} ({dev['plugin'] or 'unknown'} {dev['old']}->{dev['new']})"
        )
        if dev.get("policy") != "auto":
            manual.append(label)
        elif not dev.get("updatable"):
            why = ", ".join(dev.get("problems") or []) or "not updatable"
            skipped.append(f"{label} [{why}]")
        elif attempts is None:
            skipped.append(f"{label} [attempts unreadable]")
        elif firmware_attempt_key(dev["device_id"], dev["new"]) in attempts:
            skipped.append(f"{label} [already attempted]")
        else:
            auto.append(label)
    parts = []
    if auto:
        parts.append(f"install: {', '.join(auto)}")
    if skipped:
        parts.append(f"skip: {', '.join(skipped)}")
    if manual:
        parts.append(f"waits for your yes: {', '.join(manual)}")
    return "; ".join(parts)


def run_firmware_updates(report: dict, state: dict) -> None:
    """Install allowlisted firmware after packages and before the restart decision (D400).

    One attempt per device and version (recorded before running fwupdmgr). Never uses --force, --allow-older or
    --allow-reinstall. A failure records firmware-update-failed (making the report red) without pausing packages.
    """
    fw_report = report.setdefault("firmware", new_firmware_report())
    fw = state.get("firmware") or {}
    if failure := firmware_read_failure(state):
        fail(report, failure["code"], failure["detail"])
        return
    devices = fw.get("devices") or []
    if not devices:
        step(report, "firmware", "skipped", "nothing pending")
        return
    auto_devices = [d for d in devices if d.get("policy") == "auto"]
    for dev in devices:
        if dev.get("policy") != "auto":
            fw_report["manual"].append(
                {
                    "device_id": dev["device_id"],
                    "name": dev["name"],
                    "plugin": dev["plugin"],
                    "old": dev["old"],
                    "new": dev["new"],
                    "reason": "waits for your yes",
                }
            )
    if fw_report["manual"]:
        names = ", ".join(
            f"{m['name']} ({m['plugin'] or 'unknown'} {m['old']}->{m['new']})"
            for m in fw_report["manual"]
        )
        step(report, "firmware-manual", "skipped", f"waits for your yes: {names}")
    if not auto_devices:
        return
    attempts = load_firmware_attempts()
    if attempts is None:
        fail(
            report,
            "firmware-attempts-unreadable",
            "firmware-attempts.json cannot be read; refusing to retry firmware installs",
        )
        return
    for dev in auto_devices:
        device_id, new = dev["device_id"], dev["new"]
        key = firmware_attempt_key(device_id, new)
        if not dev.get("updatable"):
            reason = ", ".join(dev.get("problems") or []) or "not updatable"
            fw_report["skipped"].append(
                {
                    "device_id": device_id,
                    "name": dev["name"],
                    "plugin": dev["plugin"],
                    "old": dev["old"],
                    "new": new,
                    "reason": reason,
                }
            )
            step(
                report,
                "firmware-update",
                "skipped",
                f"{dev['name']} ({dev['plugin']}) {new}: {reason}",
            )
            continue
        if key in attempts:
            prev_run = attempts[key].get("run_id", "earlier")
            fw_report["skipped"].append(
                {
                    "device_id": device_id,
                    "name": dev["name"],
                    "plugin": dev["plugin"],
                    "old": dev["old"],
                    "new": new,
                    "reason": f"already attempted in {prev_run}",
                }
            )
            step(
                report,
                "firmware-update",
                "skipped",
                f"{dev['name']} ({dev['plugin']}) {new}: already attempted in {prev_run}",
            )
            continue
        if not FWUPD_DEVICE_ID.fullmatch(device_id):
            fail(
                report,
                "firmware-update-failed",
                f"{dev['name']} ({dev['plugin']}): invalid fwupd device id",
            )
            continue
        started_s = int(time.time())
        attempts[key] = {
            "device_id": device_id,
            "old": dev["old"],
            "version": new,
            "plugin": dev["plugin"],
            "name": dev["name"],
            "run_id": report["run_id"],
            "started_epoch_s": started_s,
            "attempted_at": ts_ns(),
            "outcome": "attempted",
        }
        # Persisted before invoking fwupdmgr so a crash or power cut never causes a retry loop.
        save_firmware_attempts(attempts)
        argv = [
            "sudo",
            "-n",
            "fwupdmgr",
            "update",
            "--no-reboot-check",
            "--no-metadata-check",
            "--assume-yes",
            "--json",
            "--",
            device_id,
        ]
        with signals_noted() as pending:
            rc, out = sh(argv, timeout=FIRMWARE_UPDATE_TIMEOUT_SECONDS)
        if rc == 0:
            status = "staged" if dev.get("needs_reboot") else "ok"
            attempts[key]["outcome"] = status
            save_firmware_attempts(attempts)
            step(
                report,
                "firmware-update",
                "ok",
                f"{dev['name']} ({dev['plugin']}) {dev['old']}->{new}: {status}",
            )
        elif rc == FWUPD_EXIT_NOTHING_TO_DO:
            status = "skipped"
            attempts[key]["outcome"] = "skipped"
            save_firmware_attempts(attempts)
            step(
                report,
                "firmware-update",
                "skipped",
                f"{dev['name']} ({dev['plugin']}) {new}: nothing to do",
            )
        else:
            status = "failed"
            attempts[key]["outcome"] = "failed"
            save_firmware_attempts(attempts)
            tail = " | ".join(out.strip().splitlines()[-3:])
            fail(
                report,
                "firmware-update-failed",
                f"{dev['name']} ({dev['plugin']}) {dev['old']}->{new}: rc={rc} {tail}"[
                    :300
                ],
            )
        fw_report["attempted"].append(
            {
                "device_id": device_id,
                "name": dev["name"],
                "plugin": dev["plugin"],
                "old": dev["old"],
                "new": new,
                "needs_reboot": bool(dev.get("needs_reboot")),
                "started_epoch_s": started_s,
                "exit_code": rc,
                "status": status,
            }
        )
        if pending:
            raise SystemExit(128 + pending[0])


def verify_firmware_history(
    report: dict, only_live: bool = False, include_prior_staged: bool = False
) -> None:
    """Read `fwupdmgr get-history --json` and record outcomes into `report['firmware']['history']`.

    Verifies this run's attempted devices (live-only while a reboot is held) and, after a reboot, any
    previously staged entries recorded in `firmware-attempts.json`. Failed or missing results emit
    `firmware-update-failed` (report red, packages not paused).
    """
    fw_report = report.setdefault("firmware", new_firmware_report())
    attempted = fw_report.get("attempted") or []
    targets: list[dict] = [
        {
            "device_id": str(a["device_id"]),
            "name": str(a["name"]),
            "plugin": str(a["plugin"]),
            "old": str(a["old"]),
            "new": str(a["new"]),
            "started_epoch_s": int(a.get("started_epoch_s") or 0),
        }
        for a in attempted
        if (
            (a.get("status") == "ok" and not a.get("needs_reboot"))
            if only_live
            else a.get("status") in ("staged", "ok")
        )
    ]
    attempts = load_firmware_attempts()
    if include_prior_staged:
        if attempts is None:
            if not any(
                e.get("code") == "firmware-attempts-unreadable"
                for e in report.get("errors", [])
            ):
                fail(
                    report,
                    "firmware-attempts-unreadable",
                    "firmware-attempts.json cannot be read after reboot",
                )
        else:
            seen_keys = {
                firmware_attempt_key(t["device_id"], t["new"]) for t in targets
            }
            for key, entry in attempts.items():
                if entry.get("outcome") != "staged" or key in seen_keys:
                    continue
                device_id = str(entry.get("device_id") or "")
                version = str(entry.get("version") or "")
                if not device_id or not version:
                    continue
                targets.append(
                    {
                        "device_id": device_id,
                        "name": str(entry.get("name") or device_id),
                        "plugin": str(entry.get("plugin") or ""),
                        "old": str(entry.get("old") or ""),
                        "new": version,
                        "started_epoch_s": int(entry.get("started_epoch_s") or 0),
                    }
                )
                seen_keys.add(key)
    if not targets:
        return
    rc, out = sh(["fwupdmgr", "get-history", "--json"], timeout=60)
    if rc == FWUPD_EXIT_NOTHING_TO_DO:
        entries: list[dict] = []
    elif rc != 0:
        fail(
            report,
            "firmware-history-failed",
            f"fwupdmgr get-history failed (rc={rc}): {out.strip()[:200]}",
        )
        return
    else:
        try:
            entries = parse_firmware_history(json.loads(out))
        except (ValueError, TypeError) as exc:
            fail(
                report,
                "firmware-history-failed",
                f"fwupdmgr get-history unreadable: {exc}"[:300],
            )
            return
    attempts_changed = False
    for att in targets:
        recent = [
            e
            for e in entries
            if e["device_id"] == att["device_id"]
            and e["version_new"] == att["new"]
            and e["modified_epoch_s"] is not None
            and e["modified_epoch_s"] >= att["started_epoch_s"] - 60
        ]
        key = firmware_attempt_key(att["device_id"], att["new"])
        if not recent:
            fw_report["history"].append(
                {
                    "device_id": att["device_id"],
                    "name": att["name"],
                    "plugin": att["plugin"],
                    "version_old": att["old"],
                    "version_new": att["new"],
                    "update_state": "missing",
                    "update_error": "not recorded in fwupd history",
                    "modified_epoch_s": None,
                }
            )
            fail(
                report,
                "firmware-update-failed",
                f"{att['name']} ({att['plugin']}) {att['new']}: not found in fwupd history",
            )
            if attempts is not None and key in attempts:
                attempts[key]["outcome"] = "failed"
                attempts_changed = True
            continue
        chosen = max(recent, key=lambda e: e["modified_epoch_s"] or -1)
        fw_report["history"].append(chosen)
        if chosen["update_state"] == "success":
            step(
                report,
                "firmware-history",
                "ok",
                f"{att['name']} ({att['plugin']}) -> {att['new']}: success",
            )
            if attempts is not None and key in attempts:
                attempts[key]["outcome"] = "ok"
                attempts_changed = True
        else:
            detail = (
                f"{att['name']} ({att['plugin']}) {att['new']}: "
                f"{chosen['update_state']}"
            )
            if chosen["update_error"]:
                detail += f" ({chosen['update_error']})"
            fail(report, "firmware-update-failed", detail[:300])
            if attempts is not None and key in attempts:
                attempts[key]["outcome"] = "failed"
                attempts_changed = True
    if attempts is not None and attempts_changed:
        save_firmware_attempts(attempts)


def firmware_note(report: dict) -> str:
    """Short firmware summary appended to the owner's notice when firmware acted or waits for approval."""
    fw = report.get("firmware") or {}
    parts = []
    manual = fw.get("manual") or []
    if manual:
        names = ", ".join(m["name"] for m in manual[:4])
        parts.append(f"firmware waits for your yes: {names}")
    history = fw.get("history") or []
    ok_hist = [h["name"] for h in history if h.get("update_state") == "success"]
    bad_hist = [h["name"] for h in history if h.get("update_state") != "success"]
    if ok_hist:
        parts.append(f"firmware ok: {', '.join(ok_hist[:4])}")
    if bad_hist:
        parts.append(f"firmware failed: {', '.join(bad_hist[:4])}")
    return f" ({'; '.join(parts)})" if parts else ""


def cmd_plan(args) -> int:
    report = new_report("plan", time.strftime("%Y%m%dT%H%M%S"))
    state = detect()
    attempts = load_firmware_attempts()
    units = slot_units()
    containers = runner_containers() or []
    busy = [u for u in (units or []) if slot_busy(u, containers) is not False]
    listed = guest_names()
    names = listed or []
    guests = live_agent_containers(listed)
    report["live_agent_containers"] = guests
    report["stopped_containers"] = names
    report["drained_units"] = list(units or [])
    reboot = state["reboot"]
    report["reboot"] = {
        "required": reboot["required"],
        "performed": False,
        "reason": reboot_reason(reboot),
    }
    step(
        report,
        "pending",
        "ok",
        f"{state['total_pending']} pending, {len(state['relevant'])} relevant",
    )
    step(
        report,
        "drain",
        "would",
        f"stop {len(units or [])} slot(s); busy now: {', '.join(busy) or 'none'}",
    )
    step(
        report,
        "containers",
        "would",
        f"stop {len(names)}; busy guests: {busy_text(guests)}",
    )
    step(report, "omarchy-update", "would", "omarchy update -y (not run by a plan)")
    step(report, "firmware", "would", firmware_plan_detail(state, attempts))
    step(
        report,
        "reboot",
        "would",
        f"needed now: {'yes' if reboot['required'] else 'no'}; may pc restart alone: "
        f"{'no, ' + alone if (alone := restart_held()) else 'yes'}; both are checked again after the update",
    )
    report["outcome"] = "ok"
    report["finished_at"] = ts_ns()
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return EXIT_OK


def _run_mutating(args, report, state, state_path, mode, reboot_owed) -> int:
    write_json(
        state_path,
        {
            "phase": "draining",
            "run_id": report["run_id"],
            "mode": mode,
            "report": report,
            "since": int(time.time()),
        },
    )
    if not drain(report, args.drain_cap_minutes * 60, stop=True):
        restore(report)
        capped = bool(report["errors"]) and report["errors"][-1]["code"] == "drain-cap"
        return finish(
            report,
            "busy" if capped else "failed",
            "pc update aborted: runners did not drain; slots restored"
            if capped
            else "pc update failed while draining; slots restored",
            state_path,
            True,
        )
    if not stop_containers(report, False, hold=args.scheduled):
        restored = restore(report)
        if args.scheduled and (guests := report["live_agent_containers"]):
            if restored:
                text = f"pc update deferred: {busy_text(guests)}"
                record_deferral(state, f"busy guests: {busy_text(guests)}")
                return finish(report, "deferred", text, state_path, False)
            text = "pc update held by a busy guest, but the runners did not all start again"
            return finish(report, "failed", text, state_path, True)
        return finish(
            report,
            "failed",
            "pc update aborted: containers did not stop; everything restored",
            state_path,
            True,
        )
    record_deferral(state, "")
    pkg_relevant = [r for r in state["relevant"] if r.get("class") != "firmware"]
    if pkg_relevant or (not args.scheduled and not reboot_owed):
        trim_caches(report)
        updated = run_update(report)
    else:
        step(
            report,
            "omarchy-update",
            "skipped",
            "nothing package-relevant pending; installing firmware only"
            if (state.get("firmware") or {}).get("status") == "ok"
            and (state.get("firmware") or {}).get("devices")
            else "nothing pending; only a reboot is owed",
        )
        updated = True
    if updated:
        run_firmware_updates(report, state)
    else:
        step(report, "firmware", "skipped", "skipped because omarchy-update failed")
    reboot = reboot_state(int(time.time()), state["reboot"])
    report["reboot"] = {
        "required": reboot["required"],
        "performed": False,
        "reason": reboot_reason(reboot),
    }
    held = held_text(reboot)
    if held:
        step(report, "reboot", "skipped", held)
    if updated and reboot["required"] and not held:
        with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as handle:
            boot_id = handle.read().strip()
        # The state file says the reboot happened (resume reads it); the live report only says so once
        # systemctl accepted the command, so a crash before that still restores.
        saved = json.loads(json.dumps(report))
        saved["reboot"]["performed"] = True
        saved["steps"].append(
            {
                "name": "reboot",
                "status": "ok",
                "detail": "rebooting; pc-update-resume finishes the run",
                "at": ts_ns(),
            }
        )
        write_json(
            state_path,
            {
                "phase": "rebooting",
                "run_id": report["run_id"],
                "mode": mode,
                "boot_id": boot_id,
                "report": saved,
                "since": int(time.time()),
            },
        )
        # The restart itself sends SIGTERM to this run: note it, so that an accepted reboot is not recorded as a
        # failed run (#1354). The signal can also end systemctl after systemd accepted the reboot: ask systemd then.
        with signals_noted():
            rc, out = sh(["sudo", "-n", "systemctl", "reboot"], timeout=60)
            if rc != 0:
                manager = sh(["systemctl", "is-system-running"], timeout=20)[1]
                rc = 0 if manager.startswith("stopping") else rc
            report["reboot"]["performed"] = rc == 0
        if rc != 0:
            fail(report, "reboot-failed", out.strip()[:200])
            restore(report)
            return finish(
                report, "failed", "pc update: reboot command failed", state_path, True
            )
        return EXIT_OK
    # When a reboot is held, staged updates genuinely await the next reboot; otherwise verify every attempt now.
    verify_firmware_history(report, only_live=bool(held))
    restored = restore(report)
    refresh_detect(report)
    verification(report, checkout_dir())
    ok = (
        restored
        and updated
        and not report["errors"]
        and not any(v["exit"] for v in report["verification"].values())
    )
    return finish(
        report,
        "ok" if ok else "failed",
        f"pc update {'ok' if ok else 'FAILED'}: {len(report['steps'])} steps"
        f"{failed_verification_note(report)}{firmware_note(report)}"
        f"{'. ' + held if held else ''}",
        state_path,
        True,
    )


def cmd_run(args) -> int:
    mode = "dry-run" if args.dry_run else "run"
    report = new_report(mode, time.strftime("%Y%m%dT%H%M%S"))
    state_path = os.path.join(STATE_DIR, "run.json")
    if not preflight(report, "run"):
        return finish(
            report,
            "refused",
            "pc update refused at preflight",
            "",  # keep a dead run's run.json: the next run that is not refused recovers it and records the pause
            send=not args.dry_run,
        )
    prior = read_json(state_path)
    if isinstance(prior, dict) and not args.dry_run:
        # This run holds Omarchy's lock, so no other run is alive: a leftover run.json is a dead run. Only a
        # reboot that was just issued is still in flight.
        in_flight = (
            prior.get("phase") == "rebooting"
            and read_boot_id() == prior.get("boot_id")
            and time.time() - float(prior.get("since", 0)) < REBOOT_WAIT_SECONDS
        )
        if in_flight:
            fail(report, "reboot-pending", "a reboot was just issued; refusing")
            return finish(
                report, "refused", "pc update refused: a reboot is pending", "", False
            )
        return cmd_resume(args)
    state = detect()
    attempts = load_firmware_attempts()
    pkg_relevant = [r for r in state["relevant"] if r.get("class") != "firmware"]
    fw = state.get("firmware") or {}
    fw_failure = firmware_read_failure(state)
    fw_devices = (fw.get("devices") or []) if not fw_failure else []
    fw_auto = [
        d for d in fw_devices if d.get("policy") == "auto" and d.get("updatable")
    ]
    fw_actionable = (
        fw_auto
        if attempts is None
        else [
            d
            for d in fw_auto
            if firmware_attempt_key(d["device_id"], d["new"]) not in attempts
        ]
    )
    # A held restart is not owed yet: otherwise every scheduled run of the night would stop the containers for it.
    held = held_text(state["reboot"])
    reboot_owed = state["reboot"]["required"] and not held
    firmware_only = args.scheduled and not pkg_relevant and not reboot_owed
    if firmware_only and not fw_actionable and not fw_failure:
        parts = ["nothing relevant is pending"]
        manual_fw = [d["name"] for d in fw_devices if d.get("policy") != "auto"]
        if manual_fw:
            parts.append(f"firmware waits for your yes: {', '.join(manual_fw[:4])}")
        if held:
            parts.append(held)
        step(report, "scheduled", "skipped", "; ".join(parts))
        ret(report, "nothing-relevant")
        report["outcome"] = "ok"
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
        return EXIT_OK
    if args.scheduled and recent_failure(time.time()):
        step(report, "scheduled", "skipped", "backing off after a failed run")
        report["outcome"] = "deferred"
        ret(report, "deferred", "backoff")
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
        return EXIT_OK
    if firmware_only and not args.dry_run and (fw_failure or attempts is None):
        failure = fw_failure or {
            "code": "firmware-attempts-unreadable",
            "detail": "firmware-attempts.json cannot be read",
        }
        fail(report, failure["code"], failure["detail"])
        return finish(
            report, "failed", f"pc update FAILED: {failure['code']}", "", True
        )
    if args.scheduled:
        containers = runner_containers() or []
        busy = [
            u for u in (slot_units() or []) if slot_busy(u, containers) is not False
        ]
        guests = live_agent_containers(guest_names())
        report["live_agent_containers"] = guests
        if busy or guests:
            why = f"runner job active on: {', '.join(busy) or 'none'}; busy guests: {busy_text(guests)}"
            step(report, "scheduled", "skipped", f"{why}; retried at the next slot")
            if not args.dry_run:
                record_deferral(state, why)
            report["outcome"] = "deferred"
            ret(
                report,
                "deferred",
                ", ".join(busy + [g["container"] for g in guests]),
            )
            sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
            return EXIT_OK
    if args.dry_run:
        busy = [
            u
            for u in (slot_units() or [])
            if slot_busy(u, runner_containers() or []) is not False
        ]
        step(
            report,
            "drain",
            "would",
            f"stop {len(slot_units() or [])} slot(s); busy now: {', '.join(busy) or 'none'}"
            f" (a real run waits up to {args.drain_cap_minutes} min)",
        )
        stop_containers(report, True)
        step(
            report,
            "trim-caches",
            "would",
            "host:reclaim --scheduled --cap-now before the update; skipped by --dry-run",
        )
        step(
            report, "omarchy-update", "would", "omarchy update -y; skipped by --dry-run"
        )
        step(
            report,
            "firmware",
            "would",
            f"{firmware_plan_detail(state, attempts)}; skipped by --dry-run",
        )
        step(
            report,
            "reboot",
            "would",
            f"needed now: {reboot_reason(state['reboot']) or 'no'}; skipped by --dry-run",
        )
        ret(report, "dry-run")
        report["outcome"] = "ok"
        report["finished_at"] = ts_ns()
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
        return EXIT_OK

    def on_term(signum, frame):
        raise SystemExit(128 + signum)

    saved = {
        sig: signal.signal(sig, on_term) for sig in (signal.SIGTERM, signal.SIGHUP)
    }
    try:
        return _run_mutating(args, report, state, state_path, mode, reboot_owed)
    except (
        BaseException
    ) as exc:  # SystemExit from a signal included: never leave slots stopped
        if report["reboot"]["performed"]:
            raise  # the host is going down; resume restores after the boot
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        fail(report, "update-failed", f"interrupted: {exc!r}")
        restore(report)
        return finish(
            report,
            "failed",
            "pc update failed unexpectedly; restored",
            state_path,
            True,
        )
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)


def read_boot_id() -> str:
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def wait_docker(report: dict, quiet: bool = False) -> bool:
    """After a boot Docker needs a moment: restoring containers before it answers loses them."""
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        if sh(["docker", "info"], timeout=20)[0] == 0:
            return True
        time.sleep(5)
    if not quiet:
        fail(report, "docker-unavailable", "docker did not answer within 5 minutes")
    return False


def cmd_resume(args) -> int:
    state_path = os.path.join(STATE_DIR, "run.json")
    state = read_json(state_path)
    if isinstance(state, dict) and state.get("phase") == "draining":
        # A run that died before the reboot step (power loss, kill -9): put back what it stopped.
        report = state["report"]
        report.setdefault("firmware", new_firmware_report())
        fail(report, "update-failed", "a previous run stopped without finishing")
        wait_docker(report)
        restore(report)
        return finish(
            report, "failed", "pc update: recovered an unfinished run", state_path, True
        )
    if not isinstance(state, dict) or state.get("phase") != "rebooting":
        report = new_report("run", time.strftime("%Y%m%dT%H%M%S"))
        step(report, "resume", "skipped", "nothing to resume")
        ret(report, "nothing-relevant")
        report["outcome"] = "ok"
        report["finished_at"] = ts_ns()
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
        return EXIT_OK
    report = state["report"]
    report.setdefault("firmware", new_firmware_report())
    boot_id = read_boot_id()
    if boot_id == state.get("boot_id"):
        if time.time() - state.get("since", 0) > REBOOT_WAIT_SECONDS:
            fail(report, "reboot-missing", "the host did not reboot within 15 minutes")
            restore(report)
            return finish(
                report,
                "failed",
                "pc update: the reboot never happened; slots restored",
                state_path,
                True,
            )
        return EXIT_OK
    docker_up = wait_docker(report, quiet=True)
    if os.path.isfile(os.path.join(OMARCHY_STATE, "reboot-required")):
        sh(["omarchy-state", "clear", "reboot-required"], timeout=15)
    if docker_up:
        step(report, "boot", "ok", "new boot id; docker answers")
    else:
        fail(report, "docker-unavailable", "docker did not answer within 5 minutes")
    restore(report)
    after = reboot_state(int(time.time()))
    if (
        after["required"]
        or after["kernel_mismatch"] is None
        or ("firmware_reboot" in after and after["firmware_reboot"] is None)
    ):
        # A failure waits 20 hours: without it pc would restart again every 30 minutes for the same reason.
        fail(
            report,
            "reboot-ineffective",
            f"pc restarted, but: {reboot_reason(after)}",
        )
    verify_firmware_history(report, include_prior_staged=True)
    refresh_detect(report)
    verification(report, checkout_dir())
    ok = not report["errors"] and not any(
        v["exit"] for v in report["verification"].values()
    )
    return finish(
        report,
        "ok" if ok else "failed",
        f"pc update {'ok' if ok else 'FAILED'} after reboot"
        f"{failed_verification_note(report)}{firmware_note(report)}",
        state_path,
        True,
    )


def cmd_detect(args) -> int:
    document = detect()
    sys.stdout.write(json.dumps(document, indent=2, sort_keys=True) + "\n")
    return EXIT_OK


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="pc_update", description=__doc__.split("\n")[0]
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("detect")
    sub.add_parser("plan")
    sub.add_parser("resume")
    run = sub.add_parser("run")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--scheduled", action="store_true")
    run.add_argument("--drain-cap-minutes", type=int, default=DEFAULT_DRAIN_CAP_MINUTES)
    args = parser.parse_args(argv)
    return {
        "detect": cmd_detect,
        "plan": cmd_plan,
        "run": cmd_run,
        "resume": cmd_resume,
    }[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
