#!/usr/bin/env python3
"""C++-ready scoreboard: four conditions per target from live probes (`mise run ready:table`).

For mac, pc, vm, ctr-pc, ctr-mac and every running proj-<repo> guest on pc it reports

* (a) cpp     C++26 readiness (a runtime host such as pc reads `n/a: runtime host`), read from a stored receipt and its age: `cpp:guest-accept` for a project guest (a repo
              with no /project/CMakePresets.json is exempt), `cpp:smoke` for mac, vm and ctr-pc (pc is a runtime host: `runtime_hosts` in the policy),
* (b) doctor  `mise doctor project` has no failure, `claude-permission-drift` passed and each guest passed `gh-pr-finish-auth`,
* (c) ship    an agent there can ship a PR through `dotfiles-sanctioned pr:ship` (launcher, mise, git,
              `git-hooks-effective`, the GitHub credential route, and for guests the G32-0 `guest-ship-route` check),
* (d) reach   a Claude remote-control session or a messaging route is registered for the target.

Read-only by default: no sync, no recreate, no build. `--refresh <target>` is the one exception: it runs
`cpp:guest-accept` in a proj-<repo> guest, or `cpp:smoke` in mac, vm or ctr-pc, (both build) and stores the receipt later
tables read. ctr-mac is held by the owner: it is
shown as `held` and never probed. mac, pc, vm and the guests are probed concurrently, each with its own buffered
log, and the exit status is 1 unless every cell is green.

`doctor` is the `cpp-ready-table` doctor row: it reads the stored snapshot and never probes (the row runs inside
`mise doctor project`, which `ready:table` itself runs).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import posixpath
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parents[2] / "unix/home/.config/mise/lib"))
import lockstep_sync as ls  # noqa: E402  (reused: target discovery, holds, docker engines, timestamps)

POLICY_PATH = "unix/home/.config/mise/assets/ready-table-policy.json"
GREEN = frozenset({"ok", "exempt"})
ALWAYS_HELD = {
    "ctr-mac": "held by the owner (per-merge Mac rebuild risk); read-only, never touched"
}
REQUIRED_TARGETS = ("mac", "pc", "vm", "ctr-pc", "ctr-mac")
CONDITIONS = ("cpp", "doctor", "ship", "reach")
CONTAINER_NAME = "dotfiles-v2"  # the singleton ctr-pc / ctr-mac guest
VM_NAME = "dotfiles-v2-macos"
PROBE_TIMEOUT_S = 420
LEASE_MAX_AGE_S = 2 * 3600  # the host rewrites the 1-hour App token every 30 minutes
DOCTOR_START, DOCTOR_END = "@@DOCTOR@@", "@@END@@"
FACT = re.compile(r"^@@p:([a-z_]+)=(.*)$")
VERDICT = re.compile(r"^cpp:(?:guest-accept|smoke): (PASS|FAIL) ([a-z-]+)")
READY_LINE = re.compile(r"^cpp:(?:guest-accept: \S+|smoke:) READY$")
SMOKE_TARGETS = (
    "mac",
    "vm",
    "ctr-pc",
)  # the Mac host, the VM and the singleton container: no /project (pc is a runtime host: ready-table-policy.json runtime_hosts)
HEX40 = re.compile(r"^[0-9a-f]{40}$")
# What decides a cpp:smoke verdict: the smoke scripts, the toolchain pins and their locks, and the receipt schema.
# A smoke receipt is keyed to a content hash over these (git blob/tree ids at HEAD), never to the whole-repo HEAD.
INPUT_PATHS = (
    "tasks/cpp",
    "docker/ubuntu/Dockerfile",
    "docker/ubuntu/llvm",  # the LLVM release (mise.toml) and its per-platform sha256 (mise.lock)
    "schemas/ready_table.schema.json",
    "unix/home/.config/mise/config.toml",
    "unix/home/.config/mise/config.container.toml",
    "unix/home/.config/mise/config.container-cpp.toml",
    "unix/home/.config/mise/config.linux.toml",
    "unix/home/.config/mise/config.macos.toml",
    "unix/home/.config/mise/config.vm.toml",
    "unix/home/.config/mise/conf.d",
    "unix/home/.config/mise/locks",
    "unix/home/.config/mise/mise.lock",
    "unix/home/.config/mise/mise.container.lock",
)
INPUT_PATHS_SH = " ".join(INPUT_PATHS)
# Shell form of `inputs_hash`, run inside a checkout: the same lines, hashed as a git blob.
INPUTS_SH = (
    "for p in "
    + INPUT_PATHS_SH
    + '; do o="$(git rev-parse "HEAD:$p" </dev/null 2>/dev/null)" || o=missing; '
    + 'printf \'%s %s\\n\' "$p" "$o"; done | git hash-object --stdin'
)

# One batched script per target (one connection each). Every command takes `</dev/null` so none can eat the
# script on stdin, and no value of the environment or of a credential is ever printed.
# Runs INSIDE the guest (its own /proc). It never prints raw argv: only processes whose argv[0] basename is
# `claude`, reduced to the remote-control flags and a sanitized --name value, then a closing `probe:ok` line.
ARGV_PY = r"""
import os, re
root = os.environ.get("ARGV_PROC", "/proc")
# Guests run with --pid host, so /proc lists the HOST's processes too. ARGV_SCOPE=cgroup keeps only processes in
# this exec's own cgroup (docker places an exec in its container's cgroup); no usable cgroup fails closed.
scope = None
if os.environ.get("ARGV_SCOPE") == "cgroup":
    try:
        with open(os.path.join(root, "self", "cgroup")) as fh:
            scope = fh.read().strip()
    except OSError:
        scope = ""
    if not scope or any(ln.rsplit(":", 1)[-1] == "/" for ln in scope.splitlines()):
        raise SystemExit(3)
ok = re.compile(r"[A-Za-z0-9._:-]{1,32}")
bad = re.compile(r"(?i)(gh[pousr]_|github_pat_|sk-|xox[a-z]-|akia|eyj|token|secret|bearer)")
def safe(v):
    return v if ok.fullmatch(v) and not bad.search(v) else "registered"
for d in os.listdir(root):
    if not d.isdigit():
        continue
    try:
        if scope is not None:
            with open(os.path.join(root, d, "cgroup")) as fh:
                if fh.read().strip() != scope:
                    continue
        with open(os.path.join(root, d, "cmdline"), "rb") as fh:
            argv = fh.read().decode("utf-8", "replace").split("\0")
    except OSError:
        continue
    if argv and argv[-1] == "":
        argv.pop()
    if not argv or os.path.basename(argv[0]) != "claude":
        continue
    out = []
    for i, t in enumerate(argv[1:], 1):
        if t == "--":
            break
        if t in ("--remote-control", "--rc") or (t == "remote-control" and i == 1):
            out.append(t)
        elif t.startswith(("--remote-control=", "--rc=")):
            out.append("--rc=" + safe(t.split("=", 1)[1]))
        elif t == "--name" and i + 1 < len(argv):
            out.append("--name=" + safe(argv[i + 1]))
        elif t.startswith("--name="):
            out.append("--name=" + safe(t[7:]))
    print(" ".join(["claude", *out]))
print("probe:ok")
"""
PROBE_SCRIPT = r"""
p() { printf '@@p:%s=%s\n' "$1" "$2"; }
if [ -x "$HOME/.local/bin/dotfiles-sanctioned" ]; then p launcher ok; else p launcher missing; fi
if [ -x /usr/local/bin/mise ] || [ -x "$HOME/.local/bin/mise" ]; then p mise ok; else p mise missing; fi
if command -v git >/dev/null 2>&1; then p git ok; else p git missing; fi
if [ "$GH_MODE" = lease ]; then
  lease=none
  for d in ${AGENT_SECRETS_DIR:-} /run/agent-secrets; do
    for f in "$d/gh-token.env" "$d/gh-token"; do
      if [ -f "$f" ] && [ ! -L "$f" ] && [ -s "$f" ]; then lease="$(( $(date +%s) - $(stat -c %Y "$f" </dev/null) ))"; break 2; fi
    done
  done
  p lease_age "$lease"
else
  if gh auth status </dev/null >/dev/null 2>&1; then p gh ok; else p gh unauthenticated; fi
fi
if [ -f /project/CMakePresets.json ]; then p presets yes; elif [ -d /project ]; then p presets no; else p presets unknown; fi
p project_head "$(git -C /project rev-parse HEAD </dev/null 2>/dev/null)"
if [ "$PS_MODE" = 1 ] && [ -r /proc/self/cmdline ] && command -v python3 >/dev/null 2>&1; then
  python3 -I -c "$ARGV_PY" </dev/null 2>/dev/null | sed -n 's/^\(claude.*\)$/@@p:ps=\1/p'
elif [ "$PS_MODE" = 1 ]; then
  ps -axo args= </dev/null 2>/dev/null | awk '{ n = split($1, a, "/"); if (a[n] != "claude") next; o = "claude"; for (i = 2; i <= NF; i++) { t = $i; if (t == "--") break; if (t == "--remote-control" || t == "--rc" || (t == "remote-control" && i == 2)) o = o " " t; else if (t == "--name" && i < NF) { v = $(i + 1); if (v !~ /^[A-Za-z0-9._:-]+$/ || length(v) > 32 || tolower(v) ~ /(gh[pousr]_|github_pat_|sk-|xox|akia|eyj|token|secret|bearer)/) v = "registered"; o = o " --name=" v } else if (t ~ /^--(remote-control|rc|name)=/) { split(t, kv, "="); v = kv[2]; if (v !~ /^[A-Za-z0-9._:-]+$/ || length(v) > 32 || tolower(v) ~ /(gh[pousr]_|github_pat_|sk-|xox|akia|eyj|token|secret|bearer)/) v = "registered"; o = o " " kv[1] "=" v } } print "@@p:ps=" o }'
fi
if cd "$DOCTOR_DIR" 2>/dev/null; then
  here="$(pwd -P)"
  top="$(git rev-parse --show-toplevel </dev/null 2>/dev/null)"
  if [ -n "$top" ] && [ "$(CDPATH='' cd -- "$top" 2>/dev/null && pwd -P)" = "$here" ]; then
    p dotfiles_head "$(git rev-parse HEAD </dev/null 2>/dev/null)"
    if git rev-parse --verify HEAD </dev/null >/dev/null 2>&1; then
      p dotfiles_inputs "$(%INPUTS_SH%)"
      dirty="$(git status --porcelain --untracked-files=all -- %INPUT_PATHS_SH% </dev/null 2>/dev/null)"
      status_rc="$?"
      if [ "$status_rc" != 0 ]; then
        p dotfiles_inputs_clean error
      elif [ -n "$dirty" ]; then
        p dotfiles_inputs_clean no
      else
        p dotfiles_inputs_clean yes
      fi
    fi
  fi
  json="$(mise doctor project -J </dev/null 2>/dev/null)"
  p doctor_rc "$?"
else
  p doctor_dir missing
  json=""
fi
echo @@DOCTOR@@
printf '%s\n' "$json"
echo @@END@@
""".replace("%INPUTS_SH%", INPUTS_SH).replace("%INPUT_PATHS_SH%", INPUT_PATHS_SH)


# ---------------------------------------------------------------------------------------------------- pure logic


def cell(state: str, detail: str, age: int | None = None) -> dict[str, Any]:
    return {"state": state, "detail": detail, "receipt_age_seconds": age}


def is_green(c: dict[str, Any]) -> bool:
    return c["state"] in GREEN


def parse_probe(text: str) -> tuple[dict[str, str], dict[str, Any] | None, list[str]]:
    """Facts, the doctor JSON (None when absent or unparsable) and the `claude` process lines of a probe."""
    facts: dict[str, str] = {}
    ps: list[str] = []
    for line in text.splitlines():
        m = FACT.match(line)
        if not m:
            continue
        if m.group(1) == "ps":
            ps.append(m.group(2))
        else:
            facts[m.group(1)] = m.group(2).strip()
    doctor = None
    if DOCTOR_START in text and DOCTOR_END in text:
        body = text.split(DOCTOR_START, 1)[1].split(DOCTOR_END, 1)[0]
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("checks"), list):
            doctor = parsed
    return facts, doctor, ps


def remote_control_sessions(lines: list[str]) -> list[str]:
    """Names of live `claude ... --remote-control` sessions in `pid args` (docker top) or `args` (ps) lines.

    Only the executable counts, so a wrapper that merely mentions claude (`docker exec ... claude ...`,
    `bash -lc "... claude ..."`) never makes a false green.
    """
    found: list[str] = []
    for line in lines:
        tokens = line.split()
        if tokens and tokens[0].isdigit():
            tokens = tokens[1:]
        if not tokens or tokens[0].rsplit("/", 1)[-1] != "claude":
            continue
        registered = False
        name = ""
        for i, tok in enumerate(tokens[1:], 1):
            if tok == "--":
                break
            if tok in ("--remote-control", "--rc") or (
                tok == "remote-control" and i == 1
            ):
                registered = True
            elif tok.startswith(("--remote-control=", "--rc=")):
                registered = True
                name = name or tok.split("=", 1)[1]
            elif tok == "--name" and i + 1 < len(tokens):
                name = tokens[i + 1]
            elif tok.startswith("--name="):
                name = tok.split("=", 1)[1]
        if registered:
            # Only flag values name a session; positional text may be a prompt or a token, never echo it.
            found.append(name if name and not name.startswith("-") else "registered")
    return found


def doctor_statuses(doctor: dict[str, Any]) -> dict[str, str]:
    return {
        c.get("name"): c.get("status") for c in doctor["checks"] if isinstance(c, dict)
    }


def doctor_cell(
    doctor: dict[str, Any] | None,
    probe_error: str,
    rc: str,
    *,
    require_lease: bool = False,
) -> dict[str, Any]:
    if rc != "0" and doctor is not None:
        return cell("fail", f"mise doctor project exited {rc}, not 0")
    if doctor is None:
        return cell(
            "error", probe_error or "mise doctor project printed no parseable JSON"
        )
    if doctor.get("errors"):
        return cell("fail", f"doctor reported errors: {str(doctor['errors'])[:160]}")
    checks = doctor_statuses(doctor)
    failed = sorted(n for n, s in checks.items() if s not in ("pass", "skipped"))
    if failed:
        return cell("fail", f"{len(failed)} failing: {', '.join(failed[:6])}")
    drift = checks.get("claude-permission-drift")
    if drift != "pass":
        return cell("fail", f"claude-permission-drift is {drift or 'absent'}, not pass")
    passed = sum(1 for s in checks.values() if s == "pass")
    detail = f"0 failed, {passed} passed, claude-permission-drift pass"
    if require_lease:
        auth = checks.get("gh-pr-finish-auth")
        if auth != "pass":
            return cell("fail", f"gh-pr-finish-auth is {auth or 'absent'}, not pass")
        detail += ", gh-pr-finish-auth pass (GitHub App lease)"
    return cell("ok", detail)


def ship_cell(
    kind: str,
    facts: dict[str, str],
    guest_route: tuple[str, str],
    doctor: dict[str, Any] | None,
) -> dict[str, Any]:
    """(c) The launcher, mise, git, managed hooks and credential route. Guests also need G32-0."""
    for key, why in (
        ("launcher", "~/.local/bin/dotfiles-sanctioned is missing"),
        ("mise", "no standalone mise (/usr/local/bin/mise or ~/.local/bin/mise)"),
        ("git", "git is not on PATH"),
    ):
        if facts.get(key) != "ok":
            return cell("fail", why)
    if doctor is None:
        return cell("error", "no doctor JSON to verify git-hooks-effective")
    hooks = doctor_statuses(doctor).get("git-hooks-effective")
    if hooks != "pass":
        return cell("fail", f"git-hooks-effective is {hooks or 'absent'}, not pass")
    guest = kind in ("container", "project")
    if guest:
        age = facts.get("lease_age", "none")
        if not age.isdigit():
            return cell(
                "fail", "no GitHub App lease file mounted (gh-token.env / gh-token)"
            )
        if int(age) > LEASE_MAX_AGE_S:
            return cell(
                "fail",
                f"GitHub App lease is {int(age) // 60} minutes old (host refreshes every 30)",
            )
        state, why = guest_route
        if state != "ok":
            return cell(state, why)
    elif facts.get("gh") != "ok":
        return cell("fail", "gh is not authenticated on this host")
    return cell(
        "ok",
        "launcher, mise, git, managed hk hooks and the credential route are present"
        + (", guest-ship-route passes" if guest else ""),
    )


def reach_cell(kind: str, sessions: list[str], hc_agents: int | None) -> dict[str, Any]:
    if kind == "host" and sessions:
        return cell("ok", "remote-control session: " + ", ".join(sorted(set(sessions))))
    if kind == "host" and hc_agents is not None:
        if hc_agents > 0:
            return cell(
                "ok",
                f"{hc_agents} live Claude tab(s) registered with herdr (SendMessage names)",
            )
        return cell("not_yet", "herdr lists no live Claude tab on this Mac")
    if kind in ("container", "project", "vm"):
        if sessions:
            return cell(
                "ok", "remote-control session: " + ", ".join(sorted(set(sessions)))
            )
        return cell(
            "not_yet",
            "no Claude remote-control session in the target (start one with "
            + ("vm:rc" if kind == "vm" else "container:rc")
            + ")",
        )
    return cell(
        "not_yet",
        "no registered session or messaging route (agents run in guests, not on this host)",
    )


def cpp_cell(
    kind: str,
    facts: dict[str, str],
    receipt: dict[str, Any] | None,
    now_ns: int,
    max_age_hours: int,
) -> dict[str, Any]:
    # A project guest is judged by cpp:guest-accept at its /project commit; a host, the VM and the singleton
    # container have no /project, so they are judged by cpp:smoke at the commit of their dotfiles-v2 checkout.
    if kind == "project":
        task, head_key, subject = "cpp:guest-accept", "project_head", "/project"
        presets = facts.get("presets", "unknown")
        if presets == "no":
            return cell("exempt", "no /project/CMakePresets.json (not a C++ repo)")
        if presets != "yes":
            return cell(
                "error", "could not tell whether /project has CMakePresets.json"
            )
    else:
        task, head_key, subject = (
            "cpp:smoke",
            "dotfiles_inputs",
            "the smoke inputs",
        )
        if not HEX40.match(facts.get(head_key, "")):
            return cell(
                "error",
                "could not hash the smoke inputs of the target's dotfiles-v2 checkout",
            )
        inputs_clean = facts.get("dotfiles_inputs_clean")
        if inputs_clean not in ("yes", "no"):
            return cell(
                "error",
                "could not check whether the target's smoke inputs are clean",
            )
    if receipt is None:
        return cell(
            "missing",
            f"no stored {task} receipt (run `ready:table --refresh <target>`)",
        )
    try:
        ok_shape = (
            HEX40.match(str(receipt["head"])) is not None
            and isinstance(receipt["steps"], list)
            and all(
                isinstance(x, dict) and "id" in x and isinstance(x.get("passed"), bool)
                for x in receipt["steps"]
            )
            and isinstance(receipt["ready"], bool)
            and isinstance(receipt["timestamp_unix_ns"], int)
        )
    except (KeyError, TypeError):
        ok_shape = False
    if not ok_shape:
        return cell(
            "error",
            "the stored receipt is corrupt; rerun `ready:table --refresh <target>`",
        )
    if int(receipt["timestamp_unix_ns"]) > now_ns + 60 * 1_000_000_000:
        return cell("stale", "the stored receipt is dated in the future")
    age = max(0, (now_ns - int(receipt["timestamp_unix_ns"])) // 1_000_000_000)
    if kind == "project":
        if receipt["head"] != facts.get(head_key):
            return cell(
                "stale",
                f"receipt is for {subject} {receipt['head'][:12]}, the target is at {facts.get(head_key, '?')[:12]}",
                age,
            )
    else:
        # cpp:smoke is keyed to the inputs that decide it, so a merge that touches none of them keeps the receipt
        # valid. It runs the caller's scripts, so the receipt is evidence for the target only when the caller's
        # inputs are the target's and its tasks/cpp is unedited.
        inputs = receipt.get("inputs_hash")
        script_inputs = receipt.get("script_inputs_hash")
        if not (
            isinstance(inputs, str)
            and HEX40.match(inputs)
            and isinstance(script_inputs, str)
            and HEX40.match(script_inputs)
        ):
            return cell(
                "stale",
                "receipt does not record the smoke inputs it ran on; rerun `ready:table --refresh <target>`",
                age,
            )
        if inputs != facts.get(head_key):
            return cell(
                "stale",
                f"smoke inputs changed since the receipt ({inputs[:12]} -> {facts.get(head_key, '?')[:12]})",
                age,
            )
        if facts.get("dotfiles_inputs_clean") == "no":
            return cell(
                "stale",
                "target's dotfiles-v2 checkout has uncommitted edits in its smoke inputs; commit or clean them and rerun `ready:table --refresh <target>`",
                age,
            )
        if script_inputs != inputs or receipt.get("script_clean") is not True:
            return cell(
                "stale",
                f"smoke ran scripts from inputs {script_inputs[:12]}"
                f"{'' if receipt.get('script_clean') is True else ' with local edits'}, not the target's {inputs[:12]}",
                age,
            )
    if age > max_age_hours * 3600:
        return cell(
            "stale", f"receipt is {age // 3600}h old (limit {max_age_hours}h)", age
        )
    failed = [s["id"] for s in receipt["steps"] if not s["passed"]]
    if not receipt["steps"]:
        return cell("fail", "the stored receipt records no steps", age)
    if not receipt["ready"] or failed:
        return cell(
            "fail",
            f"{task} NOT READY"
            + (
                f" (failed: {' '.join(failed)})" if failed else f" (rc {receipt['rc']})"
            ),
            age,
        )
    return cell(
        "ok",
        f"{task} READY ({len(receipt['steps'])} steps) {age // 60}m ago",
        age,
    )


def parse_accept_result(text: str) -> tuple[list[dict[str, Any]], bool, str]:
    """(steps, ready, tested sha) from guest-accept's result file; anything off-shape reads as not ready."""
    try:
        data = json.loads(text)
    except ValueError:
        return [], False, ""
    if not isinstance(data, dict) or not isinstance(data.get("steps"), list):
        return [], False, ""
    steps: list[dict[str, Any]] = []
    for item in data["steps"]:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not re.fullmatch(r"[a-z-]+", item["id"])
            or not isinstance(item.get("passed"), bool)
        ):
            return [], False, ""
        steps.append({"id": item["id"], "passed": item["passed"]})
    sha = data.get("tested_sha")
    ready = (
        data.get("ready") is True and bool(steps) and all(s["passed"] for s in steps)
    )
    return steps, ready, sha if isinstance(sha, str) else ""


def parse_guest_accept(text: str) -> tuple[list[dict[str, Any]], bool]:
    steps = [
        {"id": m.group(2), "passed": m.group(1) == "PASS"}
        for line in text.splitlines()
        if (m := VERDICT.match(line))
    ]
    return steps, any(READY_LINE.match(line) for line in text.splitlines())


MAX_PRESET_READS = 32


def first_configure_preset(
    presets_json: str,
    read: Callable[[str], str | None] | None = None,
) -> str | None:
    """First visible configure preset, following `include` the way `cmake --list-presets` does.

    `read(path)` returns an included file's text; include paths are relative to the including file and
    kept relative to the project root. Without `read`, includes are not followed. Each file is read once
    and at most MAX_PRESET_READS files are read, so cycles and diamonds end.
    """
    seen: set[str] = set()

    def walk(text: str, base: str) -> str | None:
        try:
            data = json.loads(text)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        presets = data.get("configurePresets")
        for preset in presets if isinstance(presets, list) else []:
            if (
                isinstance(preset, dict)
                and not preset.get("hidden")
                and re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9._-]*", str(preset.get("name", ""))
                )
            ):
                return str(preset["name"])
        includes = data.get("include")
        if read is None or not isinstance(includes, list):
            return None
        for inc in includes:
            if not isinstance(inc, str) or "\x00" in inc:
                continue
            path = posixpath.normpath(posixpath.join(base, inc))
            if path.startswith("/") or path == ".." or path.startswith("../"):
                continue  # an include outside the project is not followed
            if path in seen or len(seen) >= MAX_PRESET_READS:
                continue
            seen.add(path)
            body = read(path)
            if body is None:
                continue
            found = walk(body, posixpath.dirname(path))
            if found:
                return found
        return None

    return walk(presets_json, "")


def held_cells(reason: str) -> dict[str, dict[str, Any]]:
    return {c: cell("held", reason) for c in CONDITIONS}


def render(response: dict[str, Any]) -> str:
    rows = [
        (
            "TARGET",
            "KIND",
            "(a) cpp26",
            "(b) doctor",
            "(c) ship",
            "(d) reach",
            "READY",
            "(e) sync rollout/health",
        )
    ]
    for t in response["targets"]:
        cells = []
        for c in CONDITIONS:
            age = t[c]["receipt_age_seconds"]
            cells.append(
                t[c]["state"] + (f" ({age // 60}m)" if age is not None else "")
            )
        sync = t.get("sync")
        verdict = f"{sync['rollout']}/{sync['health']}" if sync else "-"
        rows.append(
            (t["target"], t["kind"], *cells, "yes" if t["ready"] else "no", verdict)
        )
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = [
        "  ".join(v.ljust(widths[i]) for i, v in enumerate(r)).rstrip() for r in rows
    ]
    reasons = [
        f"  {t['target']} {c}: {t[c]['state']} - {t[c]['detail']}"
        for t in response["targets"]
        for c in CONDITIONS
        if not is_green(t[c])
    ]
    # Sync verdicts are shown, not scored: a red health verdict never changes READY (only rollout blocks merges).
    reasons += [
        f"  {t['target']} sync {key}: {t['sync'][key]} in run {t['sync']['run_id']}"
        + (f" - {t['sync']['detail']}" if t["sync"].get("detail") else "")
        for t in response["targets"]
        if t.get("sync")
        for key in ("rollout", "health")
        if t["sync"][key] in ("failed", "not-run")
    ]
    s = response["summary"]
    lines += [
        "",
        f"{s['ready_targets']}/{s['targets']} targets ready, {s['red_cells']} red cell(s)",
    ]
    if reasons:
        lines += ["", "Why not green:", *reasons]
    return "\n".join(lines) + "\n"


def snapshot_findings(
    snap: dict[str, Any] | None, now_ns: int, max_age_hours: int
) -> list[str]:
    """Doctor-row lines for a stored snapshot; an empty list means every cell is green and the snapshot is fresh."""
    if snap is None:
        return ["no ready:table snapshot yet (run `mise run ready:table`)"]
    out: list[str] = []
    ts = snap.get("timestamp_unix_ns")
    if not isinstance(ts, int) or isinstance(ts, bool):
        return [
            "the stored snapshot is corrupt (no timestamp); rerun `mise run ready:table`"
        ]
    age = (now_ns - ts) // 1_000_000_000
    if age > max_age_hours * 3600:
        out.append(
            f"snapshot is {age // 3600}h old (limit {max_age_hours}h); rerun `mise run ready:table`"
        )
    elif age < -60:
        out.append("the stored snapshot is dated in the future")
    targets = snap.get("targets")
    if not isinstance(targets, list) or not all(isinstance(t, dict) for t in targets):
        return [
            *out,
            "the stored snapshot is corrupt (targets); rerun `mise run ready:table`",
        ]
    present = {t.get("target") for t in targets}
    out += [
        f"{r} is missing from the snapshot"
        for r in REQUIRED_TARGETS
        if r not in present
    ]
    if snap.get("errors"):
        out.append(f"the table run reported errors: {str(snap['errors'])[:160]}")
    for t in targets:
        for c in CONDITIONS:
            cl = t.get(c)
            cl = cl if isinstance(cl, dict) else {}
            if cl.get("state") not in GREEN:
                out.append(
                    f"{t.get('target')} {c} {cl.get('state')}: {cl.get('detail')}"
                )
    return out


# ------------------------------------------------------------------------------------------------------ I/O


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "dotfiles-v2" / "ready-table"


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load_policy(root: Path) -> dict[str, Any]:
    policy = read_json(root / POLICY_PATH)
    if policy is None or policy.get("doctor_mode") not in ("warn", "fail"):
        raise SystemExit(f"cpp-ready-table: {POLICY_PATH} is missing or invalid")
    for key in ("max_receipt_age_hours", "max_snapshot_age_hours"):
        if (
            not isinstance(policy.get(key), int)
            or isinstance(policy[key], bool)
            or policy[key] < 1
        ):
            raise SystemExit(
                f"cpp-ready-table: {POLICY_PATH} {key} must be a positive integer"
            )
    exempt = policy.get("runtime_hosts", {})
    if not isinstance(exempt, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v.strip()
        for k, v in exempt.items()
    ):
        raise SystemExit(
            f"cpp-ready-table: {POLICY_PATH} runtime_hosts must map targets to a reason"
        )
    return policy


def run(
    argv: list[str], stdin: str | None = None, timeout: int = PROBE_TIMEOUT_S
) -> tuple[int, str, str]:
    is_main = threading.current_thread() is threading.main_thread()
    prev_sigterm = signal.getsignal(signal.SIGTERM) if is_main else None
    proc: subprocess.Popen[str] | None = None
    spawning = False
    pending_sigterm = False
    installed = False

    def _kill_group(target: Any) -> None:
        if hasattr(target, "pid"):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(target.pid, signal.SIGKILL)

    def _finish_sigterm() -> None:
        old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            if proc is not None:
                _kill_group(proc)
                if hasattr(proc, "wait"):
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                        proc.wait(timeout=5)
        finally:
            if installed:
                signal.signal(signal.SIGTERM, prev_sigterm)
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
        if callable(prev_sigterm):
            prev_sigterm(signal.SIGTERM, None)
        sys.exit(143)

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        nonlocal pending_sigterm
        if spawning:
            pending_sigterm = True
            return
        _finish_sigterm()

    if is_main and prev_sigterm != signal.SIG_IGN:
        signal.signal(signal.SIGTERM, _on_sigterm)
        installed = True
    try:
        try:
            spawning = True
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
            spawning = False
            if pending_sigterm:
                _finish_sigterm()
            return 127, "", f"cannot start {argv[0]}: {exc}"
        finally:
            spawning = False
        if pending_sigterm:
            _finish_sigterm()
        try:
            out, err = proc.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.communicate(timeout=5)
            return 124, "", f"timed out after {timeout}s: {argv[0]}"
        return proc.returncode, out, err
    finally:
        if installed:
            signal.signal(signal.SIGTERM, prev_sigterm)


def transport(name: str, kind: str, root: Path) -> list[str]:
    """argv that reads a bash script on stdin inside the target (login shell, one connection)."""
    if name == "mac":
        return ["zsh", "-l", "-s"]
    if name == "pc":
        if ls.on_pc_host():
            # Already on pc: ssh would need the alias `pc`, which does not resolve there.
            return ["env", "-C", str(Path.home()), "bash", "-ls"]
        return [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=15",
            "pc",
            "bash -ls",
        ]
    if name == "vm":
        return ["tart", "exec", "-i", VM_NAME, "/bin/bash", "-ls"]
    container = CONTAINER_NAME if kind == "container" else name
    return [
        *ls.docker_target(name),
        "exec",
        "-i",
        "-u",
        "dev",
        "-w",
        "/workspace",
        container,
        "bash",
        "-ls",
    ]


def head_of_main(root: Path) -> str | None:
    return ls.git(root, "rev-parse", "origin/main")


def guest_route_state(root: Path, deep: bool) -> tuple[str, str]:
    """G32-0 `guest-ship-route`: is the deep check on origin/main, and (unless --no-deep) does it pass."""
    text = ls.git(root, "show", "origin/main:mise/doctor/mise.toml") or ""
    try:
        present = "guest-ship-route" in tomllib.loads(text).get("doctor", {}).get(
            "checks", {}
        )
    except tomllib.TOMLDecodeError:
        present = False
    if not present:
        return (
            "not_yet",
            "the guest-ship-route check (G32-0) is not on origin/main, so no guest has a verified ship route",
        )
    if not deep:
        return (
            "missing",
            "guest-ship-route is on origin/main; rerun without --no-deep to run `mise -C mise/doctor doctor project`",
        )
    rc, out, err = run(
        ["mise", "-C", str(root / "mise/doctor"), "doctor", "project", "-J"],
        timeout=900,
    )
    try:
        rows = {c["name"]: c for c in json.loads(out)["checks"]}
    except (ValueError, KeyError, TypeError):
        return (
            "error",
            f"deep doctor printed no parseable JSON (rc {rc}): {err.strip()[:120]}",
        )
    row = rows.get("guest-ship-route")
    if row is None:
        return "error", "deep doctor has no guest-ship-route row"
    if row.get("status") == "pass":
        return "ok", "guest-ship-route passes"
    return (
        "fail",
        f"guest-ship-route {row.get('status')}: {str(row.get('message'))[:140]}",
    )


class Probed:
    """One target's probe outcome (a plain class: DTOs belong in schemas/, this never leaves the process)."""

    def __init__(
        self, name: str, kind: str, cells: dict[str, dict[str, Any]], log: list[str]
    ) -> None:
        self.name = name
        self.kind = kind
        self.cells = cells
        self.log = log


def hc_claude_tabs() -> int | None:
    rc, out, _ = run(["hc", "ls", "--json"], timeout=30)
    if rc != 0:
        return None
    try:
        terms = json.loads(out).get("terminals", [])
    except (ValueError, AttributeError):
        return None
    return sum(
        1
        for t in terms
        if isinstance(t, dict)
        and t.get("agent") == "claude-code"
        and t.get("state") == "live"
    )


def kind_of(name: str) -> str:
    return {
        "mac": "host",
        "pc": "host",
        "vm": "vm",
        "ctr-pc": "container",
        "ctr-mac": "container",
    }.get(name, "project")


def effective_hold(name: str, held: dict[str, str]) -> str | None:
    """Reason a target must not be touched, or None. ctr-mac is held by the owner whatever the hold file says."""
    if name == "ctr-mac":
        return held.get("ctr-mac") or ALWAYS_HELD["ctr-mac"]
    if name in held:
        return held[name] or "lock-step hold"
    if kind_of(name) in ("project", "container") and "pc" in held:
        return f"pc is held ({held['pc'] or 'lock-step hold'})"
    return None


def doctor_dir(name: str, root: Path) -> str:
    """The target's dotfiles-v2 checkout, as a shell word."""
    return {
        "mac": shlex.quote(str(root)),
        "pc": "$HOME/dev/dotfiles-v2",
        "vm": "$HOME/dev/dotfiles-v2",
    }.get(name, "/workspace")


def probe_target(
    name: str, root: Path, policy: dict[str, Any], route: tuple[str, str], now_ns: int
) -> Probed:
    kind = kind_of(name)
    log: list[str] = []
    held, _src = ls.held_targets()
    reason = effective_hold(name, held)
    if reason is not None:
        log.append(f"held: {reason} (not probed)")
        return Probed(name, kind, held_cells(f"held: {reason}"), log)
    started = time.monotonic()
    guest = kind in ("container", "project")
    prelude = (
        f"GH_MODE={'lease' if guest else 'host'}\nPS_MODE={0 if guest else 1}\nARGV_PY={shlex.quote(ARGV_PY)}\n"
        f"DOCTOR_DIR={doctor_dir(name, root)}\n"
    )
    rc, out, err = run(transport(name, kind, root), prelude + PROBE_SCRIPT)
    facts, doctor, ps = parse_probe(out)
    log.append(f"probe rc={rc} {time.monotonic() - started:.1f}s facts={sorted(facts)}")
    if err.strip():
        log.append("stderr: " + err.strip()[-400:])
    probe_error = (
        f"probe could not run (rc {rc}): {err.strip()[-160:]}"
        if rc != 0 or not facts
        else ""
    )
    if probe_error:
        # A runtime host's n/a cells are policy, not probe results; its doctor cell still reports the failure.
        n_a = policy.get("runtime_hosts", {}).get(name)
        cells = {
            c: cell("exempt", n_a)
            if n_a and c in ("cpp", "ship", "reach")
            else cell("error", probe_error)
            for c in CONDITIONS
        }
        return Probed(name, kind, cells, log)
    sessions = remote_control_sessions(ps)
    hc_agents = None
    if kind in ("container", "project"):
        rc2, top, err2 = run(
            [
                *ls.docker_target(name),
                "exec",
                "-e",
                "ARGV_SCOPE=cgroup",
                CONTAINER_NAME if kind == "container" else name,
                "python3",
                "-I",
                "-c",
                ARGV_PY,
            ],
            timeout=60,
        )
        if rc2 != 0:
            log.append(f"argv probe failed: {err2.strip()[-200:]}")
            reach = cell(
                "error", f"argv probe failed (rc {rc2}): {err2.strip()[-120:]}"
            )
        elif "probe:ok" not in top.splitlines():
            # the guest script prints probe:ok last; anything else (no python3, no /proc) fails closed
            reach = cell(
                "error",
                "argv probe did not complete (python3 or /proc unusable in the guest)",
            )
        else:
            reach = reach_cell(kind, remote_control_sessions(top.splitlines()), None)
    else:
        if name == "mac":
            hc_agents = hc_claude_tabs()
            if hc_agents is None:
                log.append("hc ls --json failed")
        reach = reach_cell(kind, sessions, hc_agents)
    receipt = read_json(state_dir() / "receipts" / f"{name}.json")
    exempt_reason = policy.get("runtime_hosts", {}).get(name)
    cells = {
        "cpp": cell("exempt", exempt_reason)
        if exempt_reason
        else cpp_cell(kind, facts, receipt, now_ns, policy["max_receipt_age_hours"]),
        "doctor": cell(
            "error",
            "the target has no dotfiles-v2 checkout to run mise doctor project in",
        )
        if facts.get("doctor_dir") == "missing"
        else doctor_cell(
            doctor,
            f"mise doctor project gave no JSON (rc {facts.get('doctor_rc', '?')})",
            facts.get("doctor_rc", "?"),
            require_lease=kind in ("container", "project", "vm"),
        ),
        "ship": cell("exempt", exempt_reason)
        if exempt_reason
        else ship_cell(kind, facts, route, doctor),
        "reach": cell("exempt", exempt_reason) if exempt_reason else reach,
    }
    return Probed(name, kind, cells, log)


def runtime_ready_cell(name: str) -> dict[str, Any]:
    """PLACEHOLDER for the runtime-host `runtime ready` condition (not built, not a CONDITION yet).

    A runtime host (pc) is ready when its OS and drivers are current, Docker and the containers are
    healthy, and the self-hosted runners are online (owner 2026-12-06, D120). The probe waits on
    research into the update mechanism; until then this reports `not_yet` and nothing reads it.
    """
    return cell("not_yet", f"{name}: runtime-ready probe not built (D120 follow-up)")


def sync_verdicts(receipt: dict[str, Any] | None, name: str) -> dict[str, Any] | None:
    """This target's rollout and health verdicts in the last lock-step receipt (display only, never `ready`)."""
    targets = (receipt or {}).get("targets")
    res = targets.get(name) if isinstance(targets, dict) else None
    if not isinstance(res, dict):
        return None
    out: dict[str, Any] = {
        "rollout": str((res.get("rollout") or {}).get("status") or res.get("status")),
        "health": str(
            (res.get("health") or {}).get("status")
            or ("held" if res.get("status") == "held" else "unknown")
        ),
        "run_id": str((receipt or {}).get("run_id") or ""),
    }
    health = res.get("health") or {}
    failed = [
        *((res.get("rollout") or {}).get("failed_steps") or []),
        *(health.get("failed_checks") or health.get("failed_steps") or []),
    ]
    if failed:
        out["detail"] = ", ".join(str(x) for x in failed)
    return out


def build_response(
    probed: list[Probed], root: Path, errors: list[dict[str, Any]]
) -> dict[str, Any]:
    now = time.time_ns()
    last_sync = ls.read_json(ls.state_dir(False) / "last.json")
    targets: list[dict[str, Any]] = [
        {
            "target": p.name,
            "kind": p.kind,
            **p.cells,
            "ready": all(is_green(p.cells[c]) for c in CONDITIONS),
        }
        for p in probed
    ]
    for row in targets:
        verdicts = sync_verdicts(last_sync, row["target"])
        if verdicts:
            row["sync"] = verdicts
    red = sum(1 for t in targets for c in CONDITIONS if not is_green(t[c]))
    ready = sum(1 for t in targets if t["ready"])
    all_ready = bool(targets) and ready == len(targets) and not errors
    return {
        "version": 1,
        "timestamp": ls.ns_stamp(now),
        "timestamp_unix_ns": now,
        "main_sha": head_of_main(root),
        "targets": targets,
        "summary": {"targets": len(targets), "ready_targets": ready, "red_cells": red},
        "all_ready": all_ready,
        "errors": errors,
        "returns": [
            {
                "code": "RET_OK" if all_ready else "RET_PARTIAL",
                "message": f"{ready}/{len(targets)} targets ready",
            }
        ],
    }


def validate(response: dict[str, Any]) -> None:
    """Fail closed on a response the generated model would reject (needs the project venv)."""
    from dotfiles_py.generated.ready_table_schema import ReadyTableResponse

    ReadyTableResponse.model_validate(response)


def safe_result(future: Any, name: str) -> Probed:
    try:
        return future.result()
    except Exception as exc:
        why = f"probe crashed: {type(exc).__name__}: {str(exc)[:120]}"
        return Probed(
            name, kind_of(name), {c: cell("error", why) for c in CONDITIONS}, [why]
        )


def cmd_table(args: argparse.Namespace) -> int:
    root = Path(args.root)
    policy = load_policy(root)
    errors: list[dict[str, Any]] = []
    proj, proj_err = ls.discover_proj()
    if proj_err:
        errors.append({"code": "ERR_PRECONDITION_FAILED", "message": proj_err})
        sys.stderr.write(f"ready:table: {proj_err}\n")
    names = ["mac", "pc", "vm", "ctr-pc", "ctr-mac", *proj]
    if args.targets:
        wanted = [t.strip() for t in args.targets.split(",") if t.strip()]
        unknown = [t for t in wanted if t not in names]
        if unknown:
            sys.stderr.write(
                f"ready:table: unknown or not running target(s): {', '.join(unknown)}\n"
            )
            return 64
        names = [n for n in names if n in wanted]
    # Only guests carry the G32-0 cell; a host-only run skips the slow deep doctor.
    has_guest = any(kind_of(n) in ("container", "project") for n in names)
    route = guest_route_state(root, args.deep and has_guest)
    now = time.time_ns()
    with ThreadPoolExecutor(max_workers=max(1, len(names))) as pool:
        futures = [
            pool.submit(probe_target, n, root, policy, route, now) for n in names
        ]
        probed = [safe_result(f, n) for f, n in zip(futures, names, strict=True)]
    for p in probed:  # buffered per target, printed in table order
        for line in p.log:
            sys.stderr.write(f"[{p.name}] {line}\n")
    response = build_response(probed, root, errors)
    validate(response)
    if not args.targets and not args.no_save:
        write_json(state_dir() / "latest.json", response)
    sys.stdout.write(
        json.dumps(response, indent=2, sort_keys=True) + "\n"
        if args.json
        else render(response)
    )
    return 0 if response["all_ready"] else 1


def smoke_script(root: Path) -> str:
    """cpp:reflection and cpp:smoke as one stdin script: a target needs no checkout that already has them.

    Both are written to a scratch directory and the smoke runs from there with stdin closed, so nothing in it
    can read the rest of this script.
    """
    cpp = root / "tasks" / "cpp"

    def file_part(name: str, tag: str) -> str:
        body = (cpp / name).read_text(encoding="utf-8").rstrip("\n")
        return f"cat >\"${{d}}/{name}\" <<'{tag}'\n{body}\n{tag}\n"

    return (
        'd="$(mktemp -d)" && [ -n "${d}" ] && [ -d "${d}" ] || { echo "cpp:smoke: mktemp -d failed; nothing written" >&2; exit 1; }\n'
        + file_part("reflection", "CPP_SMOKE_REFLECTION_EOF")
        + file_part("smoke", "CPP_SMOKE_TASK_EOF")
        + 'if command -v timeout >/dev/null 2>&1; then CPP_SMOKE_REFLECTION="${d}/reflection" timeout -k 5 840 bash "${d}/smoke" </dev/null; else CPP_SMOKE_REFLECTION="${d}/reflection" bash "${d}/smoke" </dev/null; fi\n'
        + 'rc=$?\nrm -rf "${d}"\nexit "${rc}"\n'
    )


def inputs_hash(entries: list[tuple[str, str]]) -> str:
    """Git blob id of the `path id` lines `INPUTS_SH` prints, so Python and the target's shell agree."""
    body = "".join(f"{path} {oid}\n" for path, oid in entries).encode()
    return hashlib.sha1(
        b"blob %d\0" % len(body) + body, usedforsecurity=False
    ).hexdigest()


def caller_inputs_hash(root: Path) -> str:
    """`inputs_hash` of the smoke inputs of the checkout at `root` (HEAD), the Python twin of INPUTS_SH."""
    entries = []
    for path in INPUT_PATHS:
        out = subprocess.run(
            ["git", "-C", str(root), "rev-parse", f"HEAD:{path}"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        oid = out.stdout.strip()
        entries.append(
            (path, oid if out.returncode == 0 and HEX40.match(oid) else "missing")
        )
    return inputs_hash(entries)


def caller_scripts(root: Path) -> tuple[str, bool, str]:
    """HEAD of the checkout the smoke scripts come from, whether its smoke inputs match it (no edits or untracked files),
    and the content hash of its smoke inputs.

    `cpp_cell` reads a smoke receipt as evidence for the target only when the inputs hash equals the target's and
    tasks/cpp is clean.
    """
    git = ["git", "-C", str(root)]
    top = subprocess.run(
        [*git, "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    if (
        top.returncode != 0
        or not top.stdout.strip()
        or Path(top.stdout.strip()).resolve() != root.resolve()
    ):
        return "", False, ""
    rev = subprocess.run(
        [*git, "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    head = rev.stdout.strip() if rev.returncode == 0 else ""
    dirty = subprocess.run(
        [*git, "status", "--porcelain", "--untracked-files=all", "--", *INPUT_PATHS],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    clean = (
        dirty.returncode == 0 and not dirty.stdout.strip() and bool(HEX40.match(head))
    )
    return head, clean, caller_inputs_hash(root)


def target_head_and_inputs(
    name: str, root: Path, argv: list[str]
) -> tuple[str, str, bool]:
    """The target's dotfiles-v2 HEAD, smoke-inputs hash, and whether its smoke inputs are clean."""
    script = (
        f"cd {doctor_dir(name, root)} || exit 2\n"
        'here="$(pwd -P)" || exit 2\n'
        'top="$(git rev-parse --show-toplevel </dev/null 2>/dev/null)" || exit 2\n'
        '[ -n "$top" ] && [ "$(CDPATH=\'\' cd -- "$top" 2>/dev/null && pwd -P)" = "$here" ] || exit 2\n'
        'h="$(git rev-parse --verify HEAD </dev/null)" || exit 2\n'
        f'i="$({INPUTS_SH})" || exit 2\n'
        f'd="$(git status --porcelain --untracked-files=all -- {INPUT_PATHS_SH} </dev/null)" || exit 2\n'
        'if [ -n "$d" ]; then c=dirty; else c=clean; fi\n'
        'printf \'%s\\n%s\\n%s\\n\' "$h" "$i" "$c"\n'
    )
    rc, out, _ = run(argv, script, timeout=120)
    lines = out.split() if rc == 0 else []
    if (
        len(lines) < 3
        or lines[-1] not in ("clean", "dirty")
        or not (HEX40.match(lines[-3]) and HEX40.match(lines[-2]))
    ):
        return "", "", False
    return lines[-3], lines[-2], lines[-1] == "clean"


def cmd_refresh_if_changed(args: argparse.Namespace) -> int:
    """Refresh a smoke target's receipt only when it no longer covers the target's current smoke inputs.

    Run by the lock-step sync after it converges a target, so the table stays current with no human step.
    """
    name, root = args.refresh_if_changed, Path(args.root)
    if name not in SMOKE_TARGETS:
        sys.stderr.write(
            f"ready:table: --refresh-if-changed takes {', '.join(SMOKE_TARGETS)}\n"
        )
        return 64
    held, _ = ls.held_targets()
    reason = effective_hold(name, held)
    if reason is not None:
        sys.stdout.write(f"{name}: held ({reason}); receipt left alone\n")
        return 0
    with refresh_lock(name) as got:
        if not got:
            sys.stdout.write(f"{name}: another refresh is running; left to it\n")
            return 0
        _, target_inputs, target_clean = target_head_and_inputs(
            name, root, transport(name, kind_of(name), root)
        )
        if not HEX40.match(target_inputs):
            sys.stderr.write(f"ready:table: cannot hash the smoke inputs of {name}\n")
            return 2
        if not target_clean:
            sys.stdout.write(
                f"{name}: target checkout has local edits in its smoke inputs; "
                "refresh skipped (commit or clean them first)\n"
            )
            return 0
        script_head, script_clean, script_inputs = caller_scripts(root)
        if not (HEX40.match(script_head) and HEX40.match(script_inputs)):
            sys.stderr.write(
                f"ready:table: cannot read the caller HEAD and smoke inputs of {root}\n"
            )
            return 2
        if script_inputs != target_inputs or not script_clean:
            # A smoke run from this checkout would store a receipt the table reads as stale (the scripts that ran
            # are not the target's inputs), so rerunning it every sync would cost the smoke and gain nothing.
            sys.stdout.write(
                f"{name}: this checkout's smoke inputs are "
                f"{'edited' if not script_clean else "not the target's"}; "
                "refresh skipped (sync from the target's commit with a clean tree)\n"
            )
            return 0
        stored = read_json(state_dir() / "receipts" / f"{name}.json")
        max_age_hours = load_policy(root)["max_receipt_age_hours"]
        current = (
            cpp_cell(
                kind_of(name),
                {"dotfiles_inputs": target_inputs, "dotfiles_inputs_clean": "yes"},
                stored,
                time.time_ns(),
                max_age_hours,
            )["state"]
            == "ok"
        )
        if current:
            sys.stdout.write(
                f"{name}: smoke inputs unchanged ({target_inputs[:12]}); receipt kept\n"
            )
            return 0
        args.refresh = name
        return refresh_locked(args)


def cmd_refresh_smoke(name: str, root: Path) -> int:
    """Run cpp:smoke inside mac, vm or ctr-pc and store the receipt `cpp_cell` reads for them."""
    held, _ = ls.held_targets()
    reason = effective_hold(name, held)
    if reason is not None:
        sys.stderr.write(
            f"ready:table: {name} is held ({reason}); refusing to touch it\n"
        )
        return 2
    argv = transport(name, kind_of(name), root)
    head, target_inputs, target_clean = target_head_and_inputs(name, root, argv)
    if not (HEX40.match(head) and HEX40.match(target_inputs)):
        sys.stderr.write(
            f"ready:table: cannot read the HEAD and smoke inputs of {name}'s dotfiles-v2 checkout\n"
        )
        return 2
    if not target_clean:
        sys.stderr.write(
            f"ready:table: {name}'s dotfiles-v2 checkout has local edits in its smoke inputs; "
            "commit or clean them before refreshing\n"
        )
        return 2
    script_head, script_clean, script_inputs = caller_scripts(root)
    if not (HEX40.match(script_head) and HEX40.match(script_inputs)):
        sys.stderr.write(
            f"ready:table: cannot read the caller HEAD and smoke inputs of {root}\n"
        )
        return 2
    script_body = smoke_script(root)
    after_head, after_clean, after_inputs = caller_scripts(root)
    if (after_head, after_clean, after_inputs) != (
        script_head,
        script_clean,
        script_inputs,
    ):
        script_clean = False
    sys.stderr.write(f"ready:table: running cpp:smoke in {name}\n")
    rc, out, err = run(argv, script_body, timeout=900)
    sys.stderr.write(out + err)
    post_head, post_inputs, post_clean = target_head_and_inputs(name, root, argv)
    if not (HEX40.match(post_head) and HEX40.match(post_inputs)):
        sys.stderr.write(
            f"ready:table: cannot read the post-smoke HEAD and smoke inputs of {name}'s dotfiles-v2 checkout; discarding receipt\n"
        )
        return 2
    if not post_clean or post_inputs != target_inputs or post_head != head:
        sys.stderr.write(
            f"ready:table: {name}'s dotfiles-v2 checkout changed or became dirty during smoke; discarding receipt\n"
        )
        return 2
    steps, ready = parse_guest_accept(out + err)
    now = time.time_ns()
    receipt = {
        "version": 1,
        "target": name,
        "timestamp": ls.ns_stamp(now),
        "timestamp_unix_ns": now,
        "head": head,
        "steps": steps,
        "ready": ready and rc == 0,
        "rc": rc,
        "script_head": script_head,
        "script_clean": script_clean,
        "inputs_hash": target_inputs,
        "script_inputs_hash": script_inputs,
    }
    from dotfiles_py.generated.ready_table_schema import ReadyCppReceipt

    ReadyCppReceipt.model_validate(receipt)
    write_json(state_dir() / "receipts" / f"{name}.json", receipt)
    sys.stdout.write(
        f"{name}: receipt stored ({'READY' if receipt['ready'] else 'NOT READY'}, {len(steps)} steps, rc {rc})\n"
    )
    return 0 if receipt["ready"] else 1


@contextlib.contextmanager
def refresh_lock(target: str):
    """Hold the per-target refresh lock; yields False when another refresh of it is running."""
    import fcntl

    lock_dir = state_dir() / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9._-]", "_", str(target))
    with open(lock_dir / f"{name}.lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def cmd_refresh(args: argparse.Namespace) -> int:
    """One refresh per target at a time: overlapping runs could stamp a newer HEAD after a partial check."""
    with refresh_lock(args.refresh) as got:
        if not got:
            sys.stderr.write(
                f"ready:table: another --refresh of {args.refresh} is running; not starting a second\n"
            )
            return 2
        return refresh_locked(args)


def refresh_locked(args: argparse.Namespace) -> int:
    name = args.refresh
    root = Path(args.root)
    exempt_reason = load_policy(root).get("runtime_hosts", {}).get(name)
    if exempt_reason:
        sys.stderr.write(
            f"ready:table: {name} is a runtime host, nothing to refresh ({exempt_reason})\n"
        )
        return 2
    if name in SMOKE_TARGETS or name == "ctr-mac":
        return cmd_refresh_smoke(name, root)
    if not ls.is_proj(name):
        sys.stderr.write(
            "ready:table: --refresh takes mac, vm, ctr-pc or a proj-<repo> guest (pc is exempt)\n"
        )
        return 64
    held, _ = ls.held_targets()
    reason = effective_hold(name, held)
    if reason is not None:
        sys.stderr.write(
            f"ready:table: {name} is held ({reason}); refusing to touch it\n"
        )
        return 2
    running, err = ls.discover_proj()
    if err or name not in running:
        sys.stderr.write(
            f"ready:table: {name} is not a running guest on pc{': ' + err if err else ''}\n"
        )
        return 2
    docker = [*ls.docker_target(name), "exec", "-u", "dev", name]
    rc, head, _ = run(
        [*docker, "git", "-C", "/project", "rev-parse", "HEAD"], timeout=60
    )
    if rc != 0 or not HEX40.match(head.strip()):
        sys.stderr.write("ready:table: cannot read the guest's /project HEAD\n")
        return 2
    preset = args.preset
    if not preset:
        rc, text, _ = run([*docker, "cat", "/project/CMakePresets.json"], timeout=60)
        if rc != 0:
            sys.stderr.write(
                f"ready:table: {name} has no /project/CMakePresets.json (exempt; nothing to refresh)\n"
            )
            return 2

        def read_included(rel: str) -> str | None:
            rc_i, body, _ = run([*docker, "cat", f"/project/{rel}"], timeout=60)
            return body if rc_i == 0 else None

        preset = first_configure_preset(text, read_included)
        if not preset:
            sys.stderr.write(
                "ready:table: no visible configure preset; pass --preset\n"
            )
            return 2
    shipkit = args.shipkit or str(Path.home() / "dev/github/ray-manaloto/shipkit")
    cmd = [
        "mise",
        "-C",
        str(root),
        "run",
        "cpp:guest-accept",
        "--project",
        f"{ls.PROJ_OWNER}/{name.removeprefix('proj-')}",
        "--preset",
        preset,
        "--shipkit",
        shipkit,
    ]
    if not args.sync:
        cmd.append("--no-sync")
    # Steps, verdict and tested sha come back through a file in a private directory only this process and the
    # acceptance script can write; project check output (which reaches stdout) is never parsed for them.
    with tempfile.TemporaryDirectory(prefix="ready-accept-") as scratch:
        result_file = Path(scratch) / "result.json"
        cmd += ["--result-file", str(result_file)]
        sys.stderr.write(f"ready:table: running {' '.join(cmd[3:])}\n")
        rc, out, err = run(cmd, timeout=3600)
        try:
            result_text = result_file.read_text(encoding="utf-8")
        except OSError:
            result_text = ""
    sys.stderr.write(out + err)
    steps, ready, reported = parse_accept_result(result_text)
    # Stamp only the sha cpp:guest-accept itself reports it tested (it reads /project before and after its
    # checks and prints one only when they agree). Without one, or without a match on a --no-sync run, the
    # receipt keeps the pre-run sha and is never READY: a moved or unreported HEAD must not look checked.
    stamped = reported if HEX40.match(reported) else None
    if stamped is None or (not args.sync and stamped != head.strip()):
        sys.stderr.write(
            "ready:table: acceptance did not report a stable tested sha matching this run; storing a not-ready receipt\n"
        )
        ready = False
        head = head.strip()
    else:
        head = stamped
    now = time.time_ns()
    receipt = {
        "version": 1,
        "target": name,
        "timestamp": ls.ns_stamp(now),
        "timestamp_unix_ns": now,
        "head": head.strip(),
        "steps": steps,
        "ready": ready and rc == 0,
        "rc": rc,
    }
    from dotfiles_py.generated.ready_table_schema import ReadyCppReceipt

    ReadyCppReceipt.model_validate(receipt)
    write_json(state_dir() / "receipts" / f"{name}.json", receipt)
    sys.stdout.write(
        f"{name}: receipt stored ({'READY' if receipt['ready'] else 'NOT READY'}, {len(steps)} steps, rc {rc})\n"
    )
    return 0 if receipt["ready"] else 1


def cmd_doctor(args: argparse.Namespace) -> int:
    root = Path(args.root)
    policy = load_policy(root)
    override = policy.get("snapshot")
    if override:
        target = (root / override).resolve()
        snap = read_json(target) if target.is_relative_to(root.resolve()) else None
    else:
        if os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo" or os.environ.get("CI"):
            sys.stdout.write("cpp-ready-table: skipped (repo scope or CI)\n")
            return 0
        if not state_dir().parent.is_dir():
            sys.stdout.write(
                "cpp-ready-table: not applicable (this host keeps no dotfiles-v2 state)\n"
            )
            return 0
        snap = read_json(state_dir() / "latest.json")
    lines = snapshot_findings(snap, time.time_ns(), policy["max_snapshot_age_hours"])
    mode = policy["doctor_mode"]
    for line in lines:
        sys.stdout.write(
            f"{'FAIL' if mode == 'fail' else 'WARN'}  cpp-ready-table: {line}\n"
        )
    if not lines:
        sys.stdout.write("cpp-ready-table: every target is C++-ready\n")
    return 1 if lines and mode == "fail" else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    root = str(HERE.parents[2])
    t = sub.add_parser("table")
    t.add_argument("--root", default=root)
    t.add_argument("--json", action="store_true")
    t.add_argument("--targets", default="")
    t.add_argument("--deep", action=argparse.BooleanOptionalAction, default=True)
    t.add_argument("--no-save", action="store_true")
    refresh_group = t.add_mutually_exclusive_group()
    refresh_group.add_argument("--refresh", default="")
    refresh_group.add_argument("--refresh-if-changed", default="")
    t.add_argument("--preset", default="")
    t.add_argument("--shipkit", default="")
    t.add_argument("--sync", action="store_true")
    d = sub.add_parser("doctor")
    d.add_argument("--root", default=os.getcwd())
    args = parser.parse_args(argv)
    if args.cmd == "doctor":
        return cmd_doctor(args)
    if args.refresh_if_changed:
        return cmd_refresh_if_changed(args)
    return cmd_refresh(args) if args.refresh else cmd_table(args)


if __name__ == "__main__":
    sys.exit(main())
