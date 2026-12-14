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
the changed files execute on it; only `accept` (a human terminal, per head, with a reason) can accept a not-proven target
and nothing can accept a new failure. Python 3.11+ (ready_table imports tomllib); the environments need bash, tar, base64.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures as cf
import getpass
import gzip
import io
import json
import os
import re
import secrets
import shlex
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
import ready_table as rt  # noqa: E402  (reused: transports' names, holds, run())

ls = rt.ls  # lockstep_sync: TARGETS, discover_proj, held_targets, ns_stamp, state_dir
ENGINE_ROOT = HERE.parents[2]
G = "unix/home/.config/mise/"
RECEIPT_FILENAME = "live-proof-receipt.json"
ACCEPT_FILENAME = "live-proof-acceptance.json"
REMOTE_SCRIPT = HERE.parents[1] / "lib/live-proof-remote.sh"
EXPORT_PATHS = (G.rstrip("/"), "mise", "tasks", "mise.toml")
STATIC_ENVS = ("mac", "pc", "vm", "ctr-pc", "ctr-mac")
HOST_ONLY = frozenset(
    STATIC_ENVS
)  # carry a dotfiles-v2 checkout, so the repo-level doctor checks run there
ENV_TIMEOUT_S = 900
MIN_REASON = 20
DECL_RE = re.compile(r"^#\s*live-proof:\s*(.+?)\s*$", re.MULTILINE)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
FAILING = frozenset({"fail", "error"})


class Refused(Exception):
    pass


def git(root: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    if check and proc.returncode:
        raise Refused(f"git {' '.join(args[:3])} failed: {proc.stderr.strip()[:200]}")
    return proc.stdout


def exists_at(root: Path, ref: str, path: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(root), "cat-file", "-e", f"{ref}:{path}"],
            capture_output=True,
        ).returncode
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


def check_bodies(root: Path, ref: str) -> dict[str, tuple[str, str]]:
    """{check name: (run body, "global" | "repo")} for every doctor check declared at `ref`."""
    out: dict[str, tuple[str, str]] = {}
    for kind, prefix, accepts in (
        ("global", G + "conf.d/", lambda n: "/doctor-" in n),
        ("repo", "mise/", lambda n: "/doctor-" in n or n.endswith("/doctor/mise.toml")),
    ):
        names = git(
            root, "ls-tree", "-r", "--name-only", ref, "--", prefix
        ).splitlines()
        for n in names:
            if not n.endswith(".toml") or not accepts(n):
                continue
            try:
                data = tomllib.loads(git(root, "show", f"{ref}:{n}"))
            except tomllib.TOMLDecodeError as exc:
                raise Refused(f"{n} at {ref[:8]} does not parse: {exc}") from None
            for name, spec in data.get("doctor", {}).get("checks", {}).items():
                run = spec.get("run") if isinstance(spec, dict) else None
                if isinstance(run, str):
                    out[name] = (run, kind)
    return out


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


def make_plan(root: Path, head: str, base: str) -> dict[str, Any]:
    """What this change needs: tier, changed items, the environment classes that execute them."""
    paths = [
        p
        for p in git(
            root, "diff", "--name-only", "--no-renames", "-z", base, head
        ).split("\0")
        if p
    ]
    tier = "items" if not paths else ci_changes.live_proof_tier(paths)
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
    for p in live:
        if p.startswith(G + "tasks/bootstrap/") and exists_at(root, head, p):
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
    return {
        "tier": tier,
        "paths": paths,
        "live_paths": live,
        "classes": sorted(classes),
        "checks": changed_checks,
        "check_scopes": {n: head_checks[n][1] for n in changed_checks},
        "tasks": runnable_tasks,
        "no_check_mode": sorted(n for n in tasks if n not in runnable_tasks),
        "nothing_runnable": not changed_checks
        and not runnable_tasks
        and tier != "full",
    }


# ---- exports ----------------------------------------------------------------------------------------------------


def build_export(root: Path, ref: str, check_names: list[str], whole: bool) -> str:
    """base64 tar.gz: `git archive ref` plus one `.lp/check.<n>.sh` body per check. The items tier needs only the config
    tree, tasks and repo mise config; the full doctor reads the whole checkout, so a partial export would fail on both refs."""
    have = ["."] if whole else [p for p in EXPORT_PATHS if exists_at(root, ref, p)]
    raw = subprocess.run(
        ["git", "-C", str(root), "archive", "--format=tar", ref, "--", *have],
        capture_output=True,
        check=True,
    ).stdout
    bodies = check_bodies(root, ref)
    buf = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(raw)) as src,
        tarfile.open(fileobj=buf, mode="w:gz") as out,
    ):
        for member in src:
            out.addfile(member, src.extractfile(member) if member.isfile() else None)
        for n in check_names:
            if n in bodies:
                data = bodies[n][0].encode()
                info = tarfile.TarInfo(f".lp/check.{n}.sh")
                info.size, info.mode, info.mtime = len(data), 0o644, int(time.time())
                out.addfile(info, io.BytesIO(data))
    return base64.b64encode(buf.getvalue()).decode()


# ---- environments -----------------------------------------------------------------------------------------------


def held_targets() -> tuple[dict[str, str], dict[str, Any]]:
    """The lock-step hold file only: an env var is not owner state, so DOTFILES_LOCKSTEP_HOLD is ignored here."""
    saved = os.environ.pop("DOTFILES_LOCKSTEP_HOLD", None)
    try:
        held, _ = ls.held_targets()
    finally:
        if saved is not None:
            os.environ["DOTFILES_LOCKSTEP_HOLD"] = saved
    meta: dict[str, Any] = {}
    obj = ls.read_json(ls.state_dir(False) / "hold")
    if obj:
        meta = {k: obj.get(k) for k in ("owner", "since", "reason") if obj.get(k)}
    return held, meta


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
    lines = end = 0
    for line in out.splitlines():
        if line.startswith("LP-END|"):
            end = int(line.split("|", 1)[1] or -1) if line[7:].isdigit() else -1
            continue
        if line.startswith("LPJ|"):
            lines += 1
            _, ref, blob = line.split("|", 2)
            try:
                rows = json.loads(gzip.decompress(base64.b64decode(blob)))["checks"]
                doctor[ref] = {r["name"]: str(r.get("status")) for r in rows}
            except (ValueError, KeyError, OSError, TypeError):
                doctor[ref] = {}
            continue
        if line.startswith("LP|"):
            lines += 1
            _, ref, kind, name, rc, secs, msg = [*line.split("|", 6), ""][:7]
            items.setdefault(f"{kind}:{name}", {})[ref] = {
                "rc": rc,
                "secs": secs,
                "msg": msg.strip(),
            }
    if not end or end != lines:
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


def judge_item(item: dict[str, Any]) -> str:
    h, b = item.get("head", {}), item.get("base", {})
    if h.get("rc") in (None, "absent"):
        return "n/a"
    if h["rc"] == "0":
        return "ok"
    if h["rc"] == "nomode":
        return "no-check-mode"
    return (
        "pre-existing-failure"
        if b.get("rc") not in (None, "absent", "0", "nomode")
        else "NEW-FAILURE"
    )


def judge_doctor(doctor: dict[str, dict[str, str]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for name, status in doctor.get("head", {}).items():
        if status not in FAILING:
            continue
        out[name] = (
            "pre-existing-failure"
            if doctor.get("base", {}).get(name) in FAILING
            else "NEW-FAILURE"
        )
    return out


def env_status(items: dict[str, str], doctor_bad: dict[str, str]) -> str:
    verdicts = [*items.values(), *doctor_bad.values()]
    if "NEW-FAILURE" in verdicts:
        return "NEW-FAILURE"
    return "pre-existing-failure" if "pre-existing-failure" in verdicts else "ok"


def cleanup_script(run_id: str) -> str:
    return f'for d in /tmp/lpg.{run_id}.??????; do [ -d "$d" ] && printf "leftover %s\\n" "$d" && rm -r -- "$d"; done; true\n'


def run_env(
    env: str, plan: dict[str, Any], exports: dict[str, str], full: bool
) -> dict[str, Any]:
    t_start = time.monotonic()
    run_id = secrets.token_hex(6)
    argv = transport(env)
    rc, out, err = rt.run(
        argv, stdin=script_for(env, plan, run_id, exports, full), timeout=ENV_TIMEOUT_S
    )
    parsed, problem = parse_output(out, env, plan, full)
    if rc != 0 and not parsed["items"] and not parsed["doctor"]:
        problem = (err.strip().splitlines() or ["no output"])[-1][:200]
    crc, cout, _ = rt.run(argv, stdin=cleanup_script(run_id), timeout=60)
    leftovers = cout.count("leftover ")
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
        res.update(
            status="unreachable",
            reason=problem,
            seconds=round(time.monotonic() - t_start, 1),
        )
        return res
    # the doctor run's own exit code is non-zero whenever any check fails: its per-check rows are judged instead
    judged = {
        k: judge_item(v)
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
        "head": build_export(root, head, plan["checks"], full),
        "base": build_export(root, base, plan["checks"], full),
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
                detail += f" {k}={v['judged']} {v['head'].get('msg', '')[:100]}"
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


def accepted_targets(common: Path, head: str) -> set[str]:
    return set(
        load_entries(common / ACCEPT_FILENAME, "acceptances")
        .get(head, {})
        .get("targets", [])
    )


def gate_problems(root: Path, head: str, base: str, at: str) -> list[str]:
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
    ok_accept = accepted_targets(common, head)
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
            if e.get("status") == "NEW-FAILURE":
                problems.append(
                    f"{name}: NEW failure on the head ({tier} tier); fix it, nothing can accept it"
                )
            elif e.get("status") == "unreachable" and name not in ok_accept:
                problems.append(
                    f"{name}: not proven ({e.get('reason', '')[:120]}); bring it up and rerun, or the owner runs `pr:live-proof-accept`"
                )
    return problems


def resolve_base(root: Path, head: str, base: str) -> str:
    ref = base if SHA_RE.match(base) else f"refs/remotes/origin/{base}"
    return git(root, "merge-base", ref, head).strip()


# ---- accept (owner) ---------------------------------------------------------------------------------------------


def cmd_accept(args: argparse.Namespace) -> int:
    root = Path(git(Path(args.repo), "rev-parse", "--show-toplevel").strip())
    head = git(root, "rev-parse", args.head).strip()
    targets = [t for t in args.target.split(",") if t]
    reason = args.reason.strip()
    if len(reason) < MIN_REASON:
        raise Refused(f"--reason needs at least {MIN_REASON} characters")
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise Refused(
            "owner terminal only: run this in an interactive terminal, not from an agent or a script"
        )
    common = common_dir(root)
    entry = load_entries(common / RECEIPT_FILENAME, "receipts").get(head)
    if not entry:
        raise Refused(f"no live-proof receipt for {head[:12]}")
    runs = entry.get("runs") or {}
    for tier, rec in runs.items():
        for name, e in rec.get("environments", {}).items():
            if e.get("status") == "NEW-FAILURE":
                raise Refused(
                    f"{name} has a NEW failure in the {tier} proof: a new failure can never be accepted"
                )
    for t in targets:
        states = {
            rec.get("environments", {}).get(t, {}).get("status")
            for rec in runs.values()
        }
        if "unreachable" not in states:
            raise Refused(
                f"{t} is not a not-proven target in the receipt for {head[:12]}; only those can be accepted"
            )
    sys.stderr.write(
        f"Accepting {', '.join(targets)} as not proven for {head[:12]}.\nReason: {reason}\nType the first 8 characters of the head to confirm: "
    )
    sys.stderr.flush()
    if sys.stdin.readline().strip() != head[:8]:
        raise Refused("confirmation did not match; nothing recorded")
    book = load_entries(common / ACCEPT_FILENAME, "acceptances")
    prior = set(book.get(head, {}).get("targets", []))
    book[head] = {
        "commit_sha": head,
        "targets": sorted(prior | set(targets)),
        "reason": reason,
        "by": getpass.getuser(),
        "tty": os.ttyname(0) if sys.stdin.isatty() else "",
        "recorded_at": ls.ns_stamp(),
    }
    write_entries(common / ACCEPT_FILENAME, "acceptances", book)
    sys.stdout.write(f"recorded acceptance of {','.join(targets)} for {head[:12]}\n")
    return 0


# ---- commands ---------------------------------------------------------------------------------------------------


def resolve(root: Path, args: argparse.Namespace) -> tuple[str, str]:
    head = git(root, "rev-parse", args.head or "HEAD").strip()
    return head, resolve_base(root, args.base or "main", head)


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


def cmd_gate(args: argparse.Namespace) -> int:
    root = Path(git(Path(args.repo), "rev-parse", "--show-toplevel").strip())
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
    for p in problems:
        sys.stderr.write(f"live-proof: {p}\n")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "gate", "accept"):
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
    sub.choices["accept"].add_argument(
        "--target", required=True, help="comma list of not-proven environments"
    )
    sub.choices["accept"].add_argument("--reason", required=True)
    args = ap.parse_args(argv)
    try:
        return {"run": cmd_run, "gate": cmd_gate, "accept": cmd_accept}[args.cmd](args)
    except Refused as exc:
        sys.stderr.write(f"live-proof: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
