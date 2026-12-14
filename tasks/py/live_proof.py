#!/usr/bin/env python3
"""Live-proof gate: a PR cannot be READY or merged until its changes ran on every environment that executes them.

`pr:live-proof` (`run`) exports the head and the merge base with `git archive` into a mktemp dir under /tmp INSIDE each
environment (the Mac host, pc, the VM, the dotfiles containers, every proj-* guest), runs the head's changed doctor-check
bodies and check-mode bootstrap tasks there against the export's own global mise config, does the same for the base, and
judges baseline-relative: a failure that is new on the head blocks, one already on the base is listed. A config change
(tool pins, env, settings) also runs the whole `mise doctor project` per environment. Nothing is synced, no project lock
is taken, no guest changes branch, and the scratch dir is removed (and verified removed on a second connection).

The receipt is bound to the head sha (git common dir, beside the review receipts). `gate` (run by `pr:ship` before it can
report READY and by `pr:finish` at merge) recomputes the scope from the diff and refuses a missing, stale, partial or
red receipt. A target held in the lock-step hold file is listed and never blocks; an unreachable target blocks only when
the changed files execute on it; only an owner acceptance (tasks/py/owner_acceptance.py: a PR comment by a human admin naming
the head and the target) can accept a not-proven target, and nothing can accept a new failure. Python 3.11+ (ready_table imports tomllib); the environments need bash, tar, base64.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures as cf
import gzip
import io
import json
import os
import re
import secrets
import shlex
import signal
import subprocess
import sys
import tarfile
import time
import tomllib
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parents[2] / "unix/home/.config/mise/lib"))
import ci_changes  # noqa: E402
import gh_reply  # noqa: E402  (the pinned repository name: one source)
import owner_acceptance  # noqa: E402
import ready_table as rt  # noqa: E402  (reused: transports' names, holds, run())

ls = rt.ls  # lockstep_sync: TARGETS, discover_proj, held_targets, ns_stamp, state_dir
ENGINE_ROOT = HERE.parents[2]
G = "unix/home/.config/mise/"
RECEIPT_FILENAME = "live-proof-receipt.json"
REMOTE_SCRIPT = HERE.parents[1] / "lib/live-proof-remote.sh"
STATIC_ENVS = ("mac", "pc", "vm", "ctr-pc", "ctr-mac")
HOST_ONLY = frozenset(
    STATIC_ENVS
)  # carry a dotfiles-v2 checkout, so the repo-level doctor checks run there
ENV_TIMEOUT_S = 900
SUBPROCESS_TIMEOUT_S = (
    120  # every helper command the gate starts (git, sysctl, gh) is bounded
)
ARCHIVE_TIMEOUT_S = 300
GATE_DEADLINE_S = (
    600  # the whole `gate` command; LIVE_PROOF_GATE_DEADLINE_S overrides (tests)
)
MIN_REASON = 20
DECL_RE = re.compile(r"^#\s*live-proof:\s*(.+?)\s*$", re.MULTILINE)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
OK_STATUSES = frozenset(
    {"pass", "skipped"}
)  # ready_table.doctor_cell reads every other status as red


class Refused(Exception):
    pass


class GateTimeout(Refused):
    """A command the gate started, or the gate itself, ran out of time: a failure of the gate, never a pass."""


def bounded(
    cmd: list[str], timeout: int = SUBPROCESS_TIMEOUT_S, **kw: Any
) -> subprocess.CompletedProcess:
    """subprocess.run with stdin from /dev/null and a deadline; a timeout names the command."""
    try:
        return subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            capture_output=True,
            **kw,
        )
    except subprocess.TimeoutExpired:
        raise GateTimeout(
            f"gate failure: `{' '.join(cmd[:4])}` did not finish within {timeout}s"
        ) from None


def git(root: Path, *args: str, check: bool = True) -> str:
    proc = bounded(["git", "-C", str(root), *args], text=True)
    if check and proc.returncode:
        raise Refused(f"git {' '.join(args[:3])} failed: {proc.stderr.strip()[:200]}")
    return proc.stdout


def exists_at(root: Path, ref: str, path: str) -> bool:
    return (
        bounded(["git", "-C", str(root), "cat-file", "-e", f"{ref}:{path}"]).returncode
        == 0
    )


# ---- scope ------------------------------------------------------------------------------------------------------


def env_classes(path: str) -> set[str]:
    """Environment classes that execute `path` (the file name decides; a miss widens, never narrows)."""
    everything = {*STATIC_ENVS, "proj"}
    containers = {"ctr-pc", "ctr-mac", "proj"}
    if path.endswith("config.container.toml") or path.startswith("docker/ubuntu/"):
        return containers
    if path.endswith("config.macos.toml") or path.startswith("tasks/vm/"):
        return {"mac", "vm"}
    if path.endswith("config.linux.toml"):
        return {"pc", *containers}
    if path.startswith("tasks/pc/"):
        return {"pc"}
    if path.startswith("tasks/container/"):
        return containers
    if path.startswith("mise/"):  # repo-level checks run in a dotfiles-v2 checkout only
        return set(STATIC_ENVS)
    return everything


def check_bodies(root: Path, ref: str) -> dict[str, tuple[str, str, str]]:
    """{check name: (run body, "global" | "repo", the whole spec as JSON)} for every doctor check declared at `ref`, in any
    toml file under the global conf.d or the repo-level mise config."""
    out: dict[str, tuple[str, str, str]] = {}
    for kind, prefix in (("global", G + "conf.d/"), ("repo", "mise/")):
        names = git(
            root, "ls-tree", "-r", "--name-only", ref, "--", prefix
        ).splitlines()
        for n in names:
            if not n.endswith(".toml"):
                continue
            try:
                data = tomllib.loads(git(root, "show", f"{ref}:{n}"))
            except tomllib.TOMLDecodeError as exc:
                raise Refused(f"{n} at {ref[:8]} does not parse: {exc}") from None
            for name, spec in data.get("doctor", {}).get("checks", {}).items():
                run = spec.get("run") if isinstance(spec, dict) else None
                if isinstance(run, str):
                    out[name] = (run, kind, json.dumps(spec, sort_keys=True))
    return out


def doctor_file_is_checks_only(root: Path, ref: str, path: str) -> bool:
    """False when a doctor-*.toml also carries tools, env or settings: that is a config change, whatever the file name."""
    try:
        data = tomllib.loads(git(root, "show", f"{ref}:{path}"))
    except (Refused, tomllib.TOMLDecodeError):
        return False
    return set(data) <= {"doctor"}


def parse_declaration(text: str) -> dict[str, Any]:
    """`# live-proof: check args="--check"` | `scratch-home inputs=a,b` | `none <reason>`; anything else is no mode."""
    m = DECL_RE.search(text)
    if not m:
        return {"mode": "none", "reason": "no `# live-proof:` declaration"}
    try:
        words = shlex.split(m.group(1))
    except ValueError:
        return {"mode": "none", "reason": "unparsable declaration"}
    mode = words[0] if words else "none"
    kv = dict(w.split("=", 1) for w in words[1:] if "=" in w)
    if mode == "check":
        return {"mode": "check", "args": kv.get("args", "")}
    if mode == "scratch-home":
        return {"mode": "scratch-home", "inputs": kv.get("inputs", "")}
    return {"mode": "none", "reason": " ".join(w for w in words[1:] if "=" not in w)}


def task_declaration(root: Path, head: str, name: str) -> dict[str, Any]:
    """The engine's own tree declares each task's mode (a PR cannot declare its own task away); a task the engine
    does not know yet falls back to the head's declaration."""
    own = ENGINE_ROOT / G / "tasks/bootstrap" / name
    if own.is_file():
        return parse_declaration(own.read_text(encoding="utf-8", errors="replace"))
    if exists_at(root, head, f"{G}tasks/bootstrap/{name}"):
        return parse_declaration(git(root, "show", f"{head}:{G}tasks/bootstrap/{name}"))
    return {"mode": "none", "reason": "not declared"}


def is_new_task(name: str) -> bool:
    """True for a bootstrap task the engine's own tree does not know: its declaration is the PR's own word."""
    return not (ENGINE_ROOT / G / "tasks/bootstrap" / name).is_file()


# the engine's own files are proven by running the engine: they never force the whole doctor
ENGINE_SELF = frozenset(
    {
        "tasks/py/live_proof.py",
        "tasks/py/owner_acceptance.py",
        "tasks/py/lockstep_sync.py",
        "tasks/lib/live-proof-remote.sh",
    }
)


def make_plan(root: Path, head: str, base: str) -> dict[str, Any]:
    """What this change needs: tier, changed items, the environment classes that execute them."""
    paths = [
        p
        for p in git(
            root, "diff", "--name-only", "--no-renames", "-z", base, head
        ).split("\0")
        if p
    ]
    tier = (
        "none" if not paths else ci_changes.live_proof_tier(paths)
    )  # an empty diff changes nothing
    if tier == "items" and any(
        p.endswith(".toml")
        and os.path.basename(p).startswith("doctor-")
        and p.startswith((G + "conf.d/", "mise/"))
        and exists_at(root, head, p)
        and not doctor_file_is_checks_only(root, head, p)
        for p in paths
    ):
        tier = "full"
    live = [
        p
        for p in paths
        if p.startswith(ci_changes.LIVE_PROOF_PREFIXES)
        or p in ci_changes.LIVE_PROOF_FILES
    ]
    head_checks, base_checks = check_bodies(root, head), check_bodies(root, base)
    changed_checks = sorted(
        n for n, v in head_checks.items() if base_checks.get(n) != v
    )
    tasks: dict[str, dict[str, Any]] = {}
    nested: list[str] = []
    for p in live:
        if p.startswith(G + "tasks/bootstrap/") and exists_at(root, head, p):
            if "/" in p[len(G + "tasks/bootstrap/") :]:
                nested.append(
                    p
                )  # the remote runs top-level tasks only: a nested one cannot be proven
                continue
            tasks[Path(p).name] = task_declaration(root, head, Path(p).name)
    classes: set[str] = set()
    for p in live:
        classes |= env_classes(p)
    for n in changed_checks:
        classes |= (
            {"proj", *STATIC_ENVS}
            if head_checks[n][1] == "global"
            else set(STATIC_ENVS)
        )
    runnable_tasks = {n: d for n, d in tasks.items() if d["mode"] != "none"}
    # a new (or renamed) task that declares "none" cannot be checked by anyone: the owner has to accept it
    new_undeclared = sorted(
        {n for n, d in tasks.items() if d["mode"] == "none" and is_new_task(n)}
        | {Path(p).name for p in nested}
    )
    other_live = [
        p
        for p in live
        if p not in ENGINE_SELF
        and not (p.endswith(".toml") and os.path.basename(p).startswith("doctor-"))
        and not p.startswith(G + "tasks/bootstrap/")
    ]
    if tier == "items" and other_live:
        tier = "full"  # a script, lib or config the checks read changed: only the whole doctor sees its effect
    return {
        "tier": tier,
        "paths": paths,
        "live_paths": live,
        "classes": sorted(classes),
        "checks": changed_checks,
        "check_scopes": {n: head_checks[n][1] for n in changed_checks},
        "tasks": runnable_tasks,
        "no_check_mode": sorted(n for n in tasks if n not in runnable_tasks),
        "new_undeclared": new_undeclared,
        "nothing_runnable": not changed_checks
        and not runnable_tasks
        and tier != "full",
    }


# ---- exports ----------------------------------------------------------------------------------------------------


def _check_members(root: Path, ref: str, check_names: list[str]):
    bodies = check_bodies(root, ref)
    for n in check_names:
        if n in bodies:
            data = bodies[n][0].encode()
            info = tarfile.TarInfo(f".lp/check.{n}.sh")
            info.size, info.mode, info.mtime = len(data), 0o644, int(time.time())
            yield info, data


def build_export(
    root: Path,
    ref: str,
    check_names: list[str],
    only: list[str] | None = None,
    delete: list[str] | None = None,
) -> str:
    """base64 tar.gz: `git archive ref` plus one `.lp/check.<n>.sh` body per check. Checks read files all over the repo
    (hooks, hk.pkl, docs), so the head export is the whole checkout. The base export is only a delta (`only` = the paths
    that differ from the head, `delete` = paths the head has and the base does not), which the remote overlays on a copy
    of the head: the payload stays one checkout, not two, which is what a guest transport can carry."""
    cmd = [
        "git",
        "--literal-pathspecs",
        "-C",
        str(root),
        "archive",
        "--format=tar",
        ref,
        "--",
    ]
    raw = b""
    if only is None or only:
        arch = bounded(
            [*cmd, *(only if only is not None else ["."])], ARCHIVE_TIMEOUT_S
        )
        if arch.returncode:
            raise Refused(
                f"git archive of {ref[:8]} failed: {arch.stderr.decode(errors='replace').strip()[:200]}"
            )
        raw = arch.stdout
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as out:
        if raw:
            with tarfile.open(fileobj=io.BytesIO(raw)) as src:
                for member in src:
                    out.addfile(
                        member, src.extractfile(member) if member.isfile() else None
                    )
        for info, data in _check_members(root, ref, check_names):
            out.addfile(info, io.BytesIO(data))
        if delete is not None:
            data = "\n".join(delete).encode()
            info = tarfile.TarInfo(".lp/deleted")
            info.size, info.mode, info.mtime = len(data), 0o644, int(time.time())
            out.addfile(info, io.BytesIO(data))
    return base64.b64encode(buf.getvalue()).decode()


def _overlay(delta: tuple[list[str], list[str]]) -> tuple[list[str], list[str]]:
    """(paths to archive, paths the remote removes from the copied head first): every touched path is removed before
    the overlay, so an archive member can never be written through a symlink the head left in its place."""
    only, delete = delta
    return only, [*delete, *only]


def base_delta(
    root: Path, head: str, base: str, check_names: list[str]
) -> tuple[list[str], list[str]]:
    """(paths whose base version must be overlaid, paths to remove) to turn the head checkout into the base checkout."""
    changed = [
        p
        for p in git(
            root, "diff", "--name-only", "--no-renames", "-z", base, head
        ).split("\0")
        if p
    ]
    only = [p for p in changed if exists_at(root, base, p)]
    delete = [p for p in changed if not exists_at(root, base, p)]
    head_bodies, base_bodies = check_bodies(root, head), check_bodies(root, base)
    delete += [
        f".lp/check.{n}.sh"
        for n in check_names
        if n in head_bodies and n not in base_bodies
    ]
    return only, delete


# ---- environments -----------------------------------------------------------------------------------------------


def currently_held(name: str) -> bool:
    """True when `name` is held right now (the hold file, plus the always-held container)."""
    held, _ = held_targets()
    return bool(rt.effective_hold(name, held))


def held_targets() -> tuple[dict[str, str], dict[str, Any]]:
    """The lock-step hold file only: an env var is not owner state, so DOTFILES_LOCKSTEP_HOLD is ignored here."""
    scrubbed = {
        k: os.environ.pop(k)
        for k in (
            "DOTFILES_LOCKSTEP_HOLD",
            "XDG_STATE_HOME",
        )  # neither is owner state: the hold is under the real home
        if k in os.environ
    }
    try:
        held, _ = ls.held_targets()
        obj = ls.read_json(ls.state_dir(False) / "hold")
    finally:
        os.environ.update(scrubbed)
    meta: dict[str, Any] = {}
    if obj:
        meta = {k: obj.get(k) for k in ("owner", "since", "reason") if obj.get(k)}
    return held, meta


def is_mac_host() -> bool:
    """True only on the physical Mac: Darwin and not a virtual machine (the tart guest is Darwin too)."""
    if sys.platform != "darwin":
        return False
    try:
        proc = bounded(["sysctl", "-n", "kern.hv_vmm_present"], 10, text=True)
    except GateTimeout:
        return False  # cannot prove it is the physical Mac: the transport refuses
    return proc.returncode == 0 and proc.stdout.strip() == "0"


def transport(name: str) -> list[str]:
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "pc"]
    if name == "mac":
        return ["bash", "-s"]
    if name == "pc":
        return [*ssh, "bash -s"]
    if name == "vm":
        return ["tart", "exec", "-i", rt.VM_NAME, "bash", "-s"]
    container = rt.CONTAINER_NAME if rt.kind_of(name) == "container" else name
    return [
        *ls.docker_target(name),
        "exec",
        "-i",
        "-u",
        "dev",
        "-e",
        "container=docker",
        container,
        "bash",
        "-s",
    ]


def environments(plan: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """Every environment this plan needs (static ones, plus the discovered proj-* guests) and any discovery error."""
    names = [e for e in STATIC_ENVS if e in plan["classes"]]
    problem: dict[str, Any] = {}
    if "proj" in plan["classes"]:
        guests, err = ls.discover_proj()
        names += guests
        if err:
            problem = {"status": "unreachable", "reason": err, "executes": True}
    return names, problem


def script_for(
    env: str, plan: dict[str, Any], run_id: str, exports: dict[str, str], full: bool
) -> str:
    specs = "\n".join(
        f"{n}|{d['mode']}|{d.get('args', '')}|{d.get('inputs', '')}"
        for n, d in sorted(plan["tasks"].items())
    )
    checks = [n for n in plan["checks"] if env_runs_check(env, plan, n)]
    prelude = {
        "LP_RUN": run_id,
        "LP_CONTAINER": "1" if rt.kind_of(env) in ("container", "project") else "0",
        "LP_CHECKS": " ".join(checks),
        "LP_TASKS": specs,
        "LP_FULL": "1" if full else "0",
        "LP_FULL_CWD": "empty" if rt.kind_of(env) == "project" else "repo",
    }
    text = REMOTE_SCRIPT.read_text(encoding="utf-8")
    head = "".join(f"{k}={shlex.quote(v)}\n" for k, v in prelude.items())
    body = text.replace("@HEAD_B64@", exports["head"]).replace(
        "@BASE_B64@", exports["base"]
    )
    return head + body


def env_runs_check(env: str, plan: dict[str, Any], name: str) -> bool:
    return plan["check_scopes"].get(name) == "global" or env in HOST_ONLY


def parse_output(
    out: str, env: str, plan: dict[str, Any], full: bool
) -> tuple[dict[str, Any], str | None]:
    """({"kind:name": {ref: {rc, secs, msg}}, "doctor": {ref: {name: status}}}, incomplete-reason or None)."""
    items: dict[str, dict[str, Any]] = {}
    doctor: dict[str, dict[str, str]] = {}
    lines = 0
    end: int | None = (
        None  # None: no end marker at all; 0 is a completed run with no item rows
    )
    for line in out.splitlines():
        if line.startswith("LP-END|"):
            end = int(line[7:]) if line[7:].isdigit() else -1
            continue
        if line.startswith("LPJ|"):
            lines += 1
            parts = line.split("|", 2)
            if len(parts) < 3:
                continue  # a row cut short by a timeout: the end-marker check marks the output incomplete
            _, ref, blob = parts
            try:
                rows = json.loads(gzip.decompress(base64.b64decode(blob)))["checks"]
                got = {r["name"]: str(r.get("status")) for r in rows}
                if got:  # an empty or unparsable result is "no doctor result", never "no failures"
                    doctor[ref] = got
            except (ValueError, KeyError, OSError, TypeError, EOFError):
                pass  # a truncated payload is "no doctor result", never a crash
            continue
        if line.startswith("LP|"):
            lines += 1
            fields = [*line.split("|", 6), ""][:7]
            if len(fields) < 7 or not fields[2] or not fields[3]:
                continue  # a row cut short by a timeout
            _, ref, kind, name, rc, secs, msg = fields
            items.setdefault(f"{kind}:{name}", {})[ref] = {
                "rc": rc,
                "secs": secs,
                "msg": msg.strip(),
            }
    if end is None or end != lines:
        return {
            "items": items,
            "doctor": doctor,
        }, "output ended before the end marker (connection dropped or script killed)"
    want = {f"check:{n}" for n in plan["checks"] if env_runs_check(env, plan, n)} | {
        f"task:{n}" for n in plan["tasks"]
    }
    missing = sorted(k for k in want if set(items.get(k, {})) != {"head", "base"})
    if missing:
        return {"items": items, "doctor": doctor}, f"no result for {', '.join(missing)}"
    if full and set(doctor) != {"head", "base"}:
        return {
            "items": items,
            "doctor": doctor,
        }, "the doctor run printed no parseable JSON on both refs"
    return {"items": items, "doctor": doctor}, None


def judge_item(item: dict[str, Any], changed: bool = False) -> str:
    """`changed`: the item's own body changed in this PR, so a red head is the PR's own doing, whatever the base did."""
    h, b = item.get("head", {}), item.get("base", {})
    if h.get("rc") in (None, "absent"):
        return "n/a"
    if h["rc"] == "0":
        return "ok"
    if h["rc"] == "nomode":
        return "no-check-mode"
    return (
        "pre-existing-failure"
        if not changed and b.get("rc") not in (None, "absent", "0", "nomode")
        else "NEW-FAILURE"
    )


def judge_doctor(doctor: dict[str, dict[str, str]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for name, status in doctor.get("head", {}).items():
        if status in OK_STATUSES:
            continue
        out[name] = (
            "pre-existing-failure"
            if doctor.get("base", {}).get(name, "pass") not in OK_STATUSES
            else "NEW-FAILURE"
        )
    return out


def env_status(items: dict[str, str], doctor_bad: dict[str, str]) -> str:
    verdicts = [*items.values(), *doctor_bad.values()]
    if "NEW-FAILURE" in verdicts:
        return "NEW-FAILURE"
    return "pre-existing-failure" if "pre-existing-failure" in verdicts else "ok"


def cleanup_script(run_id: str) -> str:
    """Runs on a second connection: removes any scratch dir of this run and exits non-zero unless it is gone."""
    return (
        f'for d in /tmp/lpg.{run_id}.??????; do [ -d "$d" ] || continue; printf "leftover %s\\n" "$d"; rm -r -- "$d"; '
        f'[ ! -e "$d" ] || {{ printf "leftover-FAILED %s\\n" "$d"; exit 3; }}; done\n'
    )


def partial_failures(parsed: dict[str, Any]) -> dict[str, str]:
    """Head failures present in output that ended early: {item: "NEW-FAILURE"}. The base may not have run yet, so a red
    head item counts unless the base was parsed and red too; a red head doctor row counts the same way."""
    out = {
        k: judge_item(v, changed=k.startswith("check:"))
        for k, v in parsed["items"].items()
        if "head" in v and not k.startswith("doctor-run:")
    }
    out = {k: v for k, v in out.items() if v == "NEW-FAILURE"}
    doctor = parsed["doctor"]
    if "head" in doctor:
        for name, v in judge_doctor(doctor).items():
            if v == "NEW-FAILURE":
                out[f"doctor:{name}"] = v
    return out


def run_env(
    env: str, plan: dict[str, Any], exports: dict[str, str], full: bool
) -> dict[str, Any]:
    t_start = time.monotonic()
    if env == "mac" and not is_mac_host():
        return {
            "env": env,
            "status": "unreachable",
            "reason": "the runner is not the Mac host (a local shell would record its own results as Mac evidence)",
            "seconds": 0.0,
        }
    argv = transport(env)
    run_ids: list[str] = []
    # one retry when the transport itself failed before anything ran (tart exec flakes under load)
    for _attempt in range(3):
        run_id = secrets.token_hex(6)
        run_ids.append(run_id)
        rc, out, err = rt.run(
            argv,
            stdin=script_for(env, plan, run_id, exports, full),
            timeout=ENV_TIMEOUT_S,
            keep_output=True,
        )
        parsed, problem = parse_output(out, env, plan, full)
        if rc != 0 and not parsed["items"] and not parsed["doctor"]:
            problem = (err.strip().splitlines() or ["no output"])[-1][:200]
            continue
        break
    leftovers, crc = 0, 0
    for rid in run_ids:  # second connection: confirm (and if a killed run left one, remove) every scratch dir of this run
        c, cout, _ = rt.run(argv, stdin=cleanup_script(rid), timeout=60)
        crc = crc or c
        leftovers += cout.count("leftover ")
    res: dict[str, Any] = {
        "env": env,
        "transport": argv[0],
        "rc": rc,
        "cleanup_ok": crc == 0,
        "leftovers_removed": leftovers,
    }
    if crc != 0:
        res["cleanup_error"] = "could not verify the scratch dir was removed"
    if problem:
        seen = partial_failures(parsed)
        if seen:  # a failure already parsed is evidence, whatever the transport did afterwards
            res.update(
                status="NEW-FAILURE",
                reason=f"{problem}; failures parsed before it: {', '.join(sorted(seen))}",
                items={k: {"judged": v} for k, v in seen.items()},
                seconds=round(time.monotonic() - t_start, 1),
            )
        else:
            res.update(
                status="unreachable",
                reason=problem,
                seconds=round(time.monotonic() - t_start, 1),
            )
        return res
    # the doctor run's own exit code is non-zero whenever any check fails: its per-check rows are judged instead
    judged = {
        k: judge_item(v, changed=k.startswith("check:"))
        for k, v in parsed["items"].items()
        if not k.startswith("doctor-run:")
    }
    bad = judge_doctor(parsed["doctor"]) if full else {}
    res.update(
        status=env_status(judged, bad),
        items={k: {"judged": judged[k], **parsed["items"][k]} for k in judged},
        doctor_failures=bad,
    )
    res["seconds"] = round(time.monotonic() - t_start, 1)
    return res


# ---- run / receipt ----------------------------------------------------------------------------------------------


def common_dir(root: Path) -> Path:
    return Path(
        git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    )


def load_entries(path: Path, key: str) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    got = raw.get(key) if isinstance(raw, dict) else None
    return (
        {k: v for k, v in got.items() if isinstance(v, dict)}
        if isinstance(got, dict)
        else {}
    )


def write_entries(path: Path, key: str, entries: dict[str, dict[str, Any]]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(
        json.dumps({key: entries}, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.replace(tmp, path)


def run_proof(
    root: Path, head: str, base: str, tier: str, only: list[str] | None, serial: bool
) -> dict[str, Any]:
    t0 = time.monotonic()
    plan = make_plan(root, head, base)
    full = tier == "full"
    record: dict[str, Any] = {
        "tier": tier,
        "base_sha": base,
        "recorded_at": ls.ns_stamp(),
        "recorded_at_unix_ns": time.time_ns(),
        "scope": {
            k: plan[k] for k in ("live_paths", "classes", "checks", "no_check_mode")
        },
        "tasks": sorted(plan["tasks"]),
        "partial": bool(only),
        "environments": {},
    }
    if plan["tier"] == "none":
        record.update(verdict="NO-PROOF-NEEDED", reason="no scoped path changed")
        return record
    names, discovery = environments(plan)
    record["guests"] = [n for n in names if n not in STATIC_ENVS]
    record["not_applicable"] = sorted(set(STATIC_ENVS) - set(plan["classes"]))
    if only:
        names = [n for n in names if n in only]
    held, hold_meta = held_targets()
    record["hold"] = hold_meta
    runnable: list[str] = []
    for n in names:
        reason = rt.effective_hold(n, held)
        if reason:
            record["environments"][n] = {"status": "held", "reason": reason}
        else:
            runnable.append(n)
    if discovery and not only:
        record["environments"]["proj-*"] = discovery
    if plan["nothing_runnable"] and not full:
        record["verdict"] = "PASS"
        record["reason"] = (
            "no changed doctor check body and no check-mode bootstrap task: nothing runnable; the changed paths are listed"
        )
        record["wall_seconds"] = round(time.monotonic() - t0, 1)
        return record
    exports = {
        "head": build_export(root, head, plan["checks"]),
        "base": build_export(
            root,
            base,
            plan["checks"],
            *_overlay(base_delta(root, head, base, plan["checks"])),
        ),
    }
    results: dict[str, dict[str, Any]] = {}
    if serial or len(runnable) < 2:
        results = {n: run_env(n, plan, exports, full) for n in runnable}
    else:
        with cf.ThreadPoolExecutor(max_workers=len(runnable)) as pool:
            futures = {
                n: pool.submit(run_env, n, plan, exports, full) for n in runnable
            }
            results = {n: f.result() for n, f in futures.items()}
    record["environments"].update(results)
    record["verdict"] = verdict_of(record["environments"])
    record["wall_seconds"] = round(time.monotonic() - t0, 1)
    record["mode"] = "serial" if serial else "parallel"
    return record


def verdict_of(envs: dict[str, dict[str, Any]]) -> str:
    sts = [e["status"] for e in envs.values()]
    if "NEW-FAILURE" in sts:
        return "BLOCK"
    if "unreachable" in sts:
        return "NOT-PROVEN"
    return "PASS"


def render(record: dict[str, Any]) -> str:
    rows = [
        f"live proof {record['tier']} base={record['base_sha'][:8]} verdict={record['verdict']}"
    ]
    if record.get("reason"):
        rows.append(f"  {record['reason']}")
    for name, e in sorted(record["environments"].items()):
        detail = e.get("reason", "")
        for k, v in (e.get("items") or {}).items():
            if v["judged"] not in ("ok", "n/a"):
                detail += (
                    f" {k}={v['judged']} {(v.get('head') or {}).get('msg', '')[:100]}"
                )
        bad = e.get("doctor_failures") or {}
        new = sorted(k for k, v in bad.items() if v == "NEW-FAILURE")
        old = sorted(k for k, v in bad.items() if v != "NEW-FAILURE")
        if new:
            detail += " doctor NEW: " + ", ".join(new)
        if old:
            detail += f" doctor pre-existing: {len(old)} ({', '.join(old[:4])}{', ...' if len(old) > 4 else ''})"
        if e.get("leftovers_removed"):
            detail += f" (removed {e['leftovers_removed']} leftover scratch dir)"
        rows.append(
            f"  {name:24} {e['status']:20} {e.get('seconds', ''):>5} {detail.strip()}"
        )
    if record.get("scope", {}).get("no_check_mode"):
        rows.append(
            "  no check mode (not run): " + ", ".join(record["scope"]["no_check_mode"])
        )
    if "wall_seconds" in record:
        rows.append(f"  wall {record['wall_seconds']}s ({record.get('mode', 'n/a')})")
    return "\n".join(rows)


# ---- gate -------------------------------------------------------------------------------------------------------


def gate_problems(
    root: Path, head: str, base: str, at: str, accepted: set[str] | None = None
) -> list[str]:
    """Why `head` may not be reported READY / merged ('' list = it may). Recomputes everything from the diff."""
    plan = make_plan(root, head, base)
    if plan["tier"] == "none":
        return []
    common = common_dir(root)
    entry = load_entries(common / RECEIPT_FILENAME, "receipts").get(head)
    cmd = f"pr:live-proof --head {head}"
    if not entry or entry.get("commit_sha") != head:
        return [
            f"no live-proof receipt for {head[:12]}: run `{cmd}` (a receipt binds one exact head; any new commit needs a new one)"
        ]
    tree = git(root, "rev-parse", f"{head}^{{tree}}").strip()
    if entry.get("tree_sha") != tree:
        return [
            f"the live-proof receipt for {head[:12]} was recorded for a different tree: rerun `{cmd}`"
        ]
    needed = ["items", "full"] if plan["tier"] == "full" else ["items"]
    problems: list[str] = []
    ok_accept = accepted or set()
    for n in plan["new_undeclared"]:
        if f"task:{n}" not in ok_accept:
            problems.append(
                f"task {n} is new and declares no check mode: nothing can prove it; the owner comments `OWNER-ACCEPT live-proof {head} targets=task:{n}` on the PR"
            )
    classes = set(plan["classes"])
    for tier in needed:
        rec = (entry.get("runs") or {}).get(tier)
        if not rec:
            problems.append(
                f"the {tier}-tier live proof is missing for {head[:12]}: run `{cmd}`"
            )
            continue
        if rec.get("partial") or rec.get("base_sha") != base:
            problems.append(
                f"the {tier}-tier receipt is partial or was run against another base: rerun `{cmd}`"
            )
            continue
        envs = rec.get("environments", {})
        if (
            plan["nothing_runnable"]
            and tier == "items"
            and rec.get("verdict") == "PASS"
        ):
            continue
        for name in STATIC_ENVS:
            if name in classes and name not in envs:
                problems.append(
                    f"the {tier}-tier receipt has no entry for {name}: rerun `{cmd}`"
                )
        if "proj" in classes and "guests" not in rec:
            problems.append(
                f"the {tier}-tier receipt has no proj-* discovery result: rerun `{cmd}`"
            )
        for name, e in sorted(envs.items()):
            if e.get("status") == "held" and not currently_held(name):
                problems.append(
                    f"{name}: recorded as held, but the hold is gone: rerun `{cmd}`"
                )
            if e.get("cleanup_ok") is False:
                problems.append(
                    f"{name}: the scratch dir could not be verified removed ({tier} tier): clean it up and rerun `{cmd}`"
                )
            if e.get("status") == "NEW-FAILURE":
                problems.append(
                    f"{name}: NEW failure on the head ({tier} tier); fix it, nothing can accept it"
                )
            elif e.get("status") == "unreachable" and name not in ok_accept:
                problems.append(
                    f"{name}: not proven ({e.get('reason', '')[:120]}); bring it up and rerun, or the owner comments `OWNER-ACCEPT live-proof {head} targets={name}` on the PR"
                )
    return problems


EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def resolve_base(root: Path, head: str, base: str) -> str:
    if SHA_RE.match(base):
        return git(root, "merge-base", base, head).strip()
    # a branch name: the fetched remote ref, then a local ref, then main (a wider diff, so never a weaker proof)
    for ref in (
        f"refs/remotes/origin/{base}",
        f"refs/heads/{base}",
        "refs/remotes/origin/main",
    ):
        try:
            return git(root, "merge-base", ref, head).strip()
        except GateTimeout:
            raise
        except Refused:
            continue
    # no base at all (a repo with no main): the empty tree, so every path counts as changed (more proof, never less)
    return EMPTY_TREE


# ---- commands ---------------------------------------------------------------------------------------------------


def resolve(root: Path, args: argparse.Namespace) -> tuple[str, str]:
    head = git(root, "rev-parse", args.head or "HEAD").strip()
    return head, resolve_base(root, head, args.base or "main")


def do_run(
    root: Path, head: str, base: str, tier: str, args: argparse.Namespace
) -> dict[str, Any]:
    only = [e for e in (args.envs or "").split(",") if e]
    record = run_proof(root, head, base, tier, only or None, args.serial)
    if not args.no_receipt and record["verdict"] != "NO-PROOF-NEEDED":
        path = common_dir(root) / RECEIPT_FILENAME
        book = load_entries(path, "receipts")
        entry = book.get(head) or {}
        entry.update(
            commit_sha=head, tree_sha=git(root, "rev-parse", f"{head}^{{tree}}").strip()
        )
        entry.setdefault("runs", {})[tier] = record
        if tier == "full":  # the full tier includes the cheap one
            if (
                record["verdict"] == "PASS"
            ):  # only a clean full run supersedes an older, red items run
                entry["runs"]["items"] = record
            else:
                entry["runs"].setdefault("items", record)
        book[head] = entry
        write_entries(path, "receipts", book)
    return record


def cmd_run(args: argparse.Namespace) -> int:
    root = Path(git(Path(args.repo), "rev-parse", "--show-toplevel").strip())
    head, base = resolve(root, args)
    tier = (
        "full"
        if (args.full or make_plan(root, head, base)["tier"] == "full")
        else "items"
    )
    record = do_run(root, head, base, tier, args)
    sys.stdout.write(
        (json.dumps(record, indent=1) if args.json else render(record)) + "\n"
    )
    return 0 if record["verdict"] in ("PASS", "NO-PROOF-NEEDED") else 1


def owner_accepted_targets(root: Path, head: str, slug: str = "") -> set[str]:
    """Targets an owner accepted for `head` on its open PR (comments by human admins only); empty when unreadable.
    The repository is the caller's `--slug` or the origin remote; no `gh repo view` (it can recurse through the
    pr-draft shim and never returns)."""
    repo = slug or origin_repo(root)
    if not repo:
        return set()
    found = owner_acceptance.lookup(
        repo,
        owner_acceptance.pr_for_sha(repo, head),
        owner_acceptance.KIND_LIVE_PROOF,
        head,
    )
    return {t for rec in found for t in rec["targets"]}


def origin_repo(root: Path) -> str:
    """owner/name of the origin remote (https, ssh or scp form), "" when there is none."""
    url = git(root, "remote", "get-url", "origin", check=False).strip()
    m = re.search(r"[:/]([^/:]+/[^/:]+?)(?:\.git)?/?$", url)
    return m.group(1) if m else ""


def applies(root: Path, slug: str = "") -> bool:
    """The gate is dotfiles-v2's own. Identity is the repository the caller names (`pr:finish --repo`, the PR's
    destination) or else the origin remote; never which files exist in the checkout."""
    return (slug or origin_repo(root)).lower() == gh_reply.PINNED_REPOSITORY.lower()


def arm_deadline(seconds: int) -> None:
    def expired(_signum: int, _frame: Any) -> None:
        # a hard stop: an exception would unwind through the worker pool, which waits for stalled transports
        sys.stderr.write(
            f"live-proof: gate failure: the gate itself exceeded its {seconds}s deadline\n"
        )
        sys.stderr.flush()
        os._exit(1)

    signal.signal(signal.SIGALRM, expired)
    signal.alarm(seconds)


def cmd_gate(args: argparse.Namespace) -> int:
    arm_deadline(int(os.environ.get("LIVE_PROOF_GATE_DEADLINE_S", GATE_DEADLINE_S)))
    root = Path(git(Path(args.repo), "rev-parse", "--show-toplevel").strip())
    if not applies(root, args.slug):
        sys.stdout.write(
            f"live-proof: not applicable ({args.slug or origin_repo(root) or 'no origin remote'} is not {gh_reply.PINNED_REPOSITORY})\n"
        )
        return 0
    head, base = resolve(root, args)
    if args.at == "merge" and make_plan(root, head, base)["tier"] != "none":
        args.full = args.no_receipt = args.serial = False
        args.envs = ""
        args.json = False
        record = do_run(
            root, head, base, "items", args
        )  # "again at merge": the cheap tier runs afresh on the exact sha
        sys.stdout.write("live proof re-run at merge:\n" + render(record) + "\n")
    problems = gate_problems(root, head, base, args.at)
    if problems:  # only a blocked gate needs the GitHub lookup for an owner acceptance
        problems = gate_problems(
            root, head, base, args.at, owner_accepted_targets(root, head, args.slug)
        )
    for p in problems:
        sys.stderr.write(f"live-proof: {p}\n")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "gate"):
        p = sub.add_parser(name)
        p.add_argument("--repo", default=".")
        p.add_argument("--head", default="")
        p.add_argument("--base", default="")
    sub.choices["run"].add_argument(
        "--full", action="store_true", help="also run the whole doctor per environment"
    )
    sub.choices["run"].add_argument("--serial", action="store_true")
    sub.choices["run"].add_argument(
        "--envs",
        default="",
        help="debug: restrict to these environments (receipt marked partial)",
    )
    sub.choices["run"].add_argument("--json", action="store_true")
    sub.choices["run"].add_argument(
        "--no-receipt", action="store_true", help="replays: record nothing"
    )
    sub.choices["gate"].add_argument("--at", choices=("ship", "merge"), required=True)
    sub.choices["gate"].add_argument(
        "--slug", default="", help="owner/name of the PR's destination repository"
    )
    args = ap.parse_args(argv)
    try:
        return {"run": cmd_run, "gate": cmd_gate}[args.cmd](args)
    except Refused as exc:
        sys.stderr.write(f"live-proof: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
