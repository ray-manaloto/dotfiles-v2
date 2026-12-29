"""Run the real checker for each declared pc system file (config.pc.toml [bootstrap.files]) before merge (#888).

usage: pc_system_files.py [changed file ...]; no asset among the arguments means every file.
A checker that cannot run here prints NOT CHECKED with the file name. With PC_FILES_REQUIRE_ALL=1 (the CI lint job)
that is a failure, and dockerd is also started once in a private network namespace.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

CONFIG = Path("unix/home/.config/mise/config.pc.toml")
STRICT = os.environ.get("PC_FILES_REQUIRE_ALL") == "1"
UNIT_DIR = "/etc/systemd/system/"
SNAPPER_DIR = "/etc/snapper/configs/"
# What pc provides outside this repository. A unit that names anything else fails, so a typo is not mistaken for a
# program that is only missing on this machine.
PC_PROGRAMS = (
    "/bin/sh",
    "/usr/bin/curl",
    "/usr/bin/docker",
    "/usr/bin/grep",
    "/usr/bin/ip6tables",
    "/usr/bin/ip6tables-restore",
    "/usr/bin/iptables",
    "/usr/bin/iptables-restore",
    "/usr/bin/modprobe",
    "/usr/bin/python3",  # local-python-ok: a path on pc, named by rr-zen.service
    "/usr/bin/systemctl",
    "/usr/bin/test",
    "/usr/local/sbin/hw-heartbeat",  # private notification helper, restored by hand
)
PC_UNITS = (
    "basic.target",
    "docker.service",
    "multi-user.target",
    "network-online.target",
    "shutdown.target",
    "sysinit.target",
    "systemd-modules-load.service",
    "systemd-sysctl.service",
    "tailscale-online.target",
    "timers.target",
)
UNIT_REFS = (
    r"(?m)^(?:After|Before|Conflicts|OnFailure|OnSuccess|PartOf|RequiredBy|Requires|Unit|Upholds|WantedBy|Wants)"
    r"=(.*)$"
)
# Chains ufw creates before it loads before.rules and after.rules.
UFW_CHAINS = "ufw-logging-deny ufw-logging-allow ufw-skip-to-policy-input ufw-user-input ufw-user-forward"
FIREWALL_PROBE = (
    "*mangle\n-A INPUT -m conntrack --ctstate NEW -j DROP\nCOMMIT\n"
    "*filter\n-A INPUT -m limit --limit 3/min -j LOG\n"
    "-A INPUT -m addrtype --dst-type LOCAL -j RETURN\nCOMMIT\n"
)
# Checked by another hk step on every change to the file.
OTHER_STEPS = {
    "/etc/gha-runner/Dockerfile": "hadolint",
    "/etc/gha-runner/runner.json": "pc-runner-config",
}
DOCKERD_START = """
d=$1; f=$2
dockerd --config-file "$f" --data-root "$d/data" --exec-root "$d/exec" --pidfile "$d/pid" -H "unix://$d/sock" \
  --containerd-namespace pc-files --containerd-plugins-namespace pc-files-plugins >"$d/log" 2>&1 &
p=$!; i=0
while [ $i -lt 40 ] && kill -0 $p 2>/dev/null && ! grep -q 'API listen on' "$d/log"; do sleep 0.5; i=$((i+1)); done
rc=0; grep -q 'API listen on' "$d/log" || { rc=1; tail -n 2 "$d/log"; }
kill $p 2>/dev/null; i=0
while [ $i -lt 20 ] && kill -0 $p 2>/dev/null; do sleep 0.25; i=$((i+1)); done
exit $rc  # this shell is process 1 of the namespace: a dockerd that ignored the signal dies with it
"""


class NotChecked(Exception):
    """The checker cannot run on this machine."""


def run(*argv, stdin=""):
    done = subprocess.run(
        argv, input=stdin, capture_output=True, text=True, timeout=60, check=False
    )
    return done.returncode, (done.stdout + done.stderr).strip()


def need(tool):
    path = shutil.which(tool)
    if not path:
        raise NotChecked(f"{tool} is not installed here")
    return path


def as_root():
    """Prefix for a root command: only as root already, or with the CI runner's passwordless sudo."""
    if os.geteuid() == 0:
        return []
    if STRICT and run("sudo", "-n", "true")[0] == 0:
        return ["sudo", "-n"]
    return None


def put(path, text, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)


def check_unit(source, dest, declared):
    need("systemd-analyze")
    # The root holds only the stubs and the declared files, never this machine's units: what a runner or a container
    # happens to have installed cannot change the result.
    with tempfile.TemporaryDirectory() as root:
        for program in PC_PROGRAMS:
            put(Path(root + program), "#!/bin/sh\n", 0o755)
        for unit in PC_UNITS:
            service = "[Service]\nExecStart=/usr/bin/test\n"
            put(
                Path(root + UNIT_DIR + unit),
                "[Unit]\nDescription=stub\nDefaultDependencies=no\n"
                + (service if unit.endswith(".service") else ""),
            )
        for target, (path, mode) in declared.items():
            if target.startswith((UNIT_DIR, "/usr/local/sbin/")):
                put(Path(root + target), path.read_text(), int(mode, 8))
        name = Path(dest).name
        code, output = run(
            "systemd-analyze", "verify", "--man=no", f"--root={root}", name
        )
        faults = [output.replace(root, "")] if code or output else []
        # systemd ignores an unknown unit in these keys, and a timer whose service is missing.
        text = source.read_text()
        refs = " ".join(re.findall(UNIT_REFS, text)).split()
        if name.endswith(".timer") and "\nUnit=" not in text:
            refs.append(name.removesuffix(".timer") + ".service")
        faults += [
            f"names unknown unit {ref}"
            for ref in refs
            if not os.path.lexists(root + UNIT_DIR + ref)
        ]
    if faults:
        faults.append(
            "(a program or unit that pc really provides belongs in PC_PROGRAMS or PC_UNITS)"
        )
        raise ValueError("\n".join(faults))
    return "systemd-analyze verify"


def check_firewall(source, dest, _declared):
    family = "ip6tables" if Path(dest).name.startswith("fence6") else "iptables"
    restore = shutil.which(f"{family}-nft-restore") or need(f"{family}-restore")
    need("unshare")
    root = as_root()
    # Always a new, empty network namespace: the rules never reach this machine's firewall.
    space = (
        ["unshare", "--map-root-user", "--net"]
        if root is None
        else [*root, "unshare", "--net"]
    )
    script = (
        f'for c in {UFW_CHAINS}; do "$1" -N "$c" || exit 9; done; exec "$2" --noflush'
    )
    load = [*space, "sh", "-c", script, "sh", restore.removesuffix("-restore"), restore]
    tool = Path(restore).name
    code, output = run(*load, stdin=FIREWALL_PROBE)
    if code:
        reason = output.splitlines()[0] if output else f"exit {code}"
        raise NotChecked(f"{tool} cannot load rules here: {reason}")
    code, output = run(*load, stdin=source.read_text())
    if code:
        raise ValueError(output)
    return f"{tool} in an empty network namespace"


def check_dockerd(source, _dest, _declared):
    code, output = run(need("dockerd"), "--validate", "--config-file", str(source))
    if code:
        raise ValueError(output)
    if not STRICT:
        return "dockerd --validate (top-level names only; CI also starts dockerd)"
    root = as_root()
    if root is None:
        raise NotChecked("dockerd needs root to start")
    # Private namespaces: the start leaves no process, mount or firewall rule behind.
    space = ["unshare", "--net", "--mount", "--pid", "--fork", "--mount-proc"]
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        start = [*space, "sh", "-c", DOCKERD_START, "sh", tmp]
        code, output = run(*root, *start, str(source.resolve()))
        run(*root, "find", tmp, "-mindepth", "1", "-delete")
    if code:
        raise ValueError(f"dockerd does not start with this file:\n{output}")
    return "dockerd --validate and an isolated start (dockerd ignores a misspelled nested key)"


def check_smartd(source, _dest, _declared):
    code, output = run(need("smartd"), "-d", "-q", "onecheck", "-c", str(source))
    # Exit 16 with a failed open() only says that pc's drive is not in this machine.
    absent = code == 16 and "open() failed" in output
    if " parsed." not in output or (code and not absent):
        raise ValueError(output)
    return "smartd -q onecheck"


def check_sysctl(source, _dest, _declared):
    if sys.platform != "linux":
        raise NotChecked("this sysctl has no --dry-run and no Linux keys")
    code, output = run(need("sysctl"), "--dry-run", f"--load={source}")
    errors = [line for line in output.splitlines() if line.startswith("sysctl:")]
    unknown = [line for line in errors if "cannot stat" in line]
    if unknown and errors == unknown and not STRICT:
        raise NotChecked(f"this kernel lacks a key: {unknown[0]}")
    if code or errors:
        raise ValueError(output)
    return "sysctl --dry-run (syntax and keys, not values)"


def check_env(source, dest, _declared):
    value = r"[A-Za-z0-9_./:,-]*"
    if dest == "/etc/disk-health.conf":
        value = r"[0-9]+"
    elif dest.startswith(SNAPPER_DIR):
        # snapper 0.10.6 itself accepts an unclosed quote, an unknown key and any value.
        value = r'"[^"\\$`]*"'
    for line in source.read_text().splitlines():
        if line and not re.fullmatch(rf"#.*|[A-Z][A-Z0-9_]*={value}", line):
            raise ValueError(f"not a line of the form KEY={value}: {line}")
    return "KEY=value lines (the vendor has no checker for keys or values)"


def check_cpupower(source, _dest, _declared):
    # FREQ would override MAX_FREQ. Keep all other frequency and policy settings unset.
    if not re.fullmatch(r"MAX_FREQ=[1-9][0-9]*\n?", source.read_text()):
        raise ValueError("expected only MAX_FREQ in kHz")
    return "MAX_FREQ in kHz"


def check_module(source, _dest, _declared):
    for line in source.read_text().splitlines():
        if line and not re.fullmatch(r"#.*|[A-Za-z0-9_-]+", line):
            raise ValueError(f"not a module name: {line}")
    return "module name syntax (only pc's kernel can tell that the module exists)"


def check_python(source, dest, _declared):
    compile(source.read_text(), dest, "exec")
    return "python compile"


def checker(source, dest, mode):
    if dest in OTHER_STEPS:
        return OTHER_STEPS[dest]
    if dest.startswith(UNIT_DIR):
        return check_unit
    if dest.endswith(".rules"):
        return check_firewall
    if dest == "/etc/docker/daemon.json":
        return check_dockerd
    if dest == "/etc/smartd.conf":
        return check_smartd
    if dest.startswith("/etc/sysctl.d/"):
        return check_sysctl
    if dest.startswith("/etc/modules-load.d/"):
        return check_module
    if dest == "/etc/default/cpupower-service.conf":
        return check_cpupower
    if dest.endswith((".env", "/disk-health.conf")) or dest.startswith(SNAPPER_DIR):
        return check_env
    if dest.endswith(".py"):
        return check_python
    # hk's shellcheck step reads only files with a shell shebang.
    shebang = source.read_bytes().split(b"\n", 1)[0]
    if mode in {"0755", "0555"} and re.fullmatch(rb"#!.*[/ ](sh|bash)( .*)?", shebang):
        return "shellcheck"
    return None


def main(arguments):
    os.environ["PATH"] += ":/usr/sbin:/sbin"
    os.environ["LC_ALL"] = "C"
    files = tomllib.loads(CONFIG.read_text())["bootstrap"]["files"]
    declared = {
        dest: (CONFIG.parent / entry["source"], entry.get("mode", "0644"))
        for dest, entry in files.items()
        if "source" in entry
    }
    changed = {Path(name) for name in arguments}
    everything = not changed or bool(changed - {path for path, _ in declared.values()})
    failed = False
    for dest, entry in files.items():
        if dest not in declared and entry.get("state") != "absent":
            failed = True
            sys.stderr.write(
                f"FAIL {dest}: declared without a source file, so no checker can read it\n"
            )
    for dest, (source, mode) in declared.items():
        if not everything and source not in changed:
            continue
        try:
            source.stat()
            check = checker(source, dest, mode)
            if check is None:
                raise ValueError("no checker is declared for this destination")
            how = (
                f"hk step {check}"
                if isinstance(check, str)
                else check(source, dest, declared)
            )
        except NotChecked as reason:
            failed |= STRICT
            sys.stderr.write(f"NOT CHECKED {source.name} -> {dest}: {reason}\n")
        except (ValueError, SyntaxError, OSError, subprocess.TimeoutExpired) as fault:
            failed = True
            sys.stderr.write(f"FAIL {source.name} -> {dest}: {fault}\n")
        else:
            sys.stdout.write(f"ok {source.name} -> {dest}: {how}\n")
    return failed


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
