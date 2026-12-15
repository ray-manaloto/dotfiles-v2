"""Persist a Herdr land before giving the remaining work to a surviving terminal."""

import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pr_finish
from lockstep_sync import write_json
from pr_ship_receipts import load_receipts


def landing_environment():
    host = os.environ.get("GH_HOST")
    if host and not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", host):
        raise ValueError("GH_HOST must contain only a hostname and optional port")
    keys = (
        "container",
        "MISE_ENV",
        "MISE_DATA_DIR",
        "MISE_CACHE_DIR",
        "CLAUDE_CONFIG_DIR",
        "NODE_EXTRA_CA_CERTS",
        "HOME",
        "USER",
        "LOGNAME",
        "PATH",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
        "XDG_DATA_HOME",
        "HC_SESSION",
        "HC_SOCKET",
        "HC_TERMINAL_ID",
        "HERDR_TERMINAL",
        "SHIPKIT_LAND_PARENT",
        "SHIPKIT_LAND_WORKTREE",
        "PLAN_ID",
        "DOTFILES_LOCKSTEP_HOLD",
        "GH_HOST",
        "SSH_AUTH_SOCK",
        "SSL_CERT_FILE",
        "NODE_EXTRA_CA_CERTS",
    )
    return {key: os.environ[key] for key in keys if key in os.environ}


def output(*argv, cwd=None):
    return subprocess.check_output(
        argv, cwd=cwd, text=True, stdin=subprocess.DEVNULL
    ).strip()


def git(root, *args):
    return output("git", "-C", root, *args)


def check_handoff_data(payload):
    if (
        re.search(r"://[^/?#\s]*@", payload)
        or subprocess.run(
            [
                "betterleaks",
                "stdin",
                "--no-banner",
                "--redact",
                "--ignore-gitleaks-allow",
            ],
            input=payload,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).returncode
    ):
        raise ValueError("refused unverified Herdr handoff data")


def number(raw):
    if not str(raw).isascii() or not str(raw).isdigit() or int(raw) < 1:
        raise ValueError("PR number must be positive")
    return int(raw)


def journal(pr):
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    folder = state / "dotfiles-v2/land"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder / f"{number(pr)}.json"


@contextlib.contextmanager
def claim(path, *, wait=False):
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def prepare(main, args):
    root = git(".", "rev-parse", "--show-toplevel")
    head = git(root, "rev-parse", "HEAD")
    branch = git(root, "symbolic-ref", "--short", "HEAD")
    if "--pr" in args:
        requested = number(args[args.index("--pr") + 1])
    else:
        matches = json.loads(
            output(
                "shipkit-land-gh",
                "pr",
                "list",
                "--state",
                "merged",
                "--head",
                branch,
                "--base",
                "main",
                "--json",
                "number,headRefOid",
                cwd=root,
            )
        )
        numbers = [
            number(row["number"]) for row in matches if row["headRefOid"] == head
        ]
        if len(numbers) != 1:
            raise ValueError("could not identify one merged PR for this worktree head")
        requested = numbers[0]
        args = [*args, "--pr", str(requested)]
    view = json.loads(
        output(
            "shipkit-land-gh",
            "pr",
            "view",
            str(requested),
            "--json",
            "number,state,headRefName,headRefOid,baseRefName,mergeCommit,commits",
            cwd=root,
        )
    )
    if (
        view["state"] != "MERGED"
        or view["headRefOid"] != head
        or view["headRefName"] != branch
        or not branch.startswith("wt/")
        or view["baseRefName"] != "main"
    ):
        raise ValueError("handoff requires the merged worktree head targeting main")
    plan = pr_finish.resolve_plan_id(root)
    if "--skip-learn-check" not in args and not pr_finish.review_satisfies_land(
        plan, branch[3:], pr_finish.first_commit_ns(view)
    ):
        raise ValueError("missing post-task-learn review before handoff")
    pr = number(view.get("number", requested))
    merge = view["mergeCommit"]["oid"]
    if not pr_finish.FULL_SHA.fullmatch(merge):
        raise ValueError("missing merge commit before handoff")
    path = journal(pr)
    with claim(path):
        record = {
            "pr": pr,
            "main": main,
            "root": root,
            "head": head,
            "merge": merge,
            "branch": branch,
            "plan": plan,
            "args": args,
            "lockstep_hold": os.environ.get("DOTFILES_LOCKSTEP_HOLD", ""),
            "status": "prepared",
            "report": True,
            "learn_verified": "--skip-learn-check" not in args,
            "review_receipt": load_receipts(
                Path(
                    git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
                )
            ).get(head),
            "log": str(path.with_suffix(".log")),
        }
        if path.exists():
            prior = json.loads(path.read_text())
            if any(
                prior[k] != record[k]
                for k in ("main", "root", "head", "merge", "branch")
            ):
                raise ValueError(f"conflicting existing land record {path}")
            if prior["status"] in {"prepared", "running"}:
                raise ValueError("a handoff already exists; use --resume from main")
            if prior["status"] == "success":
                return path
        check_handoff_data(json.dumps(record))
        write_json(path, record)
    return path


def notify(record, path):
    inventory = json.loads(output("hc", "ls", "--json"))
    tabs = inventory if isinstance(inventory, list) else inventory["terminals"]
    targets = [
        tab["address"]
        for tab in tabs
        if tab.get("where", "").split(" / ")[-1] == "dotfiles-v2-lead-claude"
        and tab.get("state") != "finished"
    ]
    if len(targets) != 1:
        raise ValueError("could not identify the lead terminal")
    # Exit 66: the lead is a Claude tab, so agent-send defers the file to agent-inbox
    # (the shepherd relays it with SendMessage) instead of typing into the terminal.
    sent = subprocess.run(
        ["agent-send", targets[0], "--file", path],
        check=False,
        timeout=90,
        stdin=subprocess.DEVNULL,
    )
    if sent.returncode == 66:
        sys.stderr.write("lead notice deferred to agent-inbox (Claude tab)\n")
    elif sent.returncode != 0:
        raise subprocess.CalledProcessError(sent.returncode, sent.args)


def finish(record, binary, log, path):
    main, root = Path(record["main"]), Path(record["root"])
    if Path(git(main, "rev-parse", "--show-toplevel")).resolve() != main.resolve():
        raise ValueError("main checkout identity changed")
    if root.exists():
        if (
            git(root, "rev-parse", "HEAD") != record["head"]
            or git(root, "symbolic-ref", "--short", "HEAD") != record["branch"]
            or Path(
                git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
            ).resolve()
            != Path(
                git(main, "rev-parse", "--path-format=absolute", "--git-common-dir")
            ).resolve()
        ):
            raise ValueError("worktree identity changed since initial land")
        final = json.loads(
            output(
                "shipkit-land-gh",
                "pr",
                "view",
                str(record["pr"]),
                "--json",
                "state,mergeCommit",
                cwd=main,
            )
        )
        if (
            final.get("state") != "MERGED"
            or (final.get("mergeCommit") or {}).get("oid") != record["merge"]
        ):
            raise ValueError("GitHub merge verification failed before retirement")
        subprocess.run(
            [binary, "pr", "land", *record["args"]],
            cwd=root,
            env=dict(
                os.environ, PLAN_ID=record["plan"], SHIPKIT_PLAN_ID=record["plan"]
            ),
            stdout=log,
            stderr=subprocess.STDOUT,
            check=True,
            stdin=subprocess.DEVNULL,
        )
    if root.exists() or git(main, "symbolic-ref", "--short", "HEAD") != "main":
        raise ValueError("worktree removal or main checkout verification failed")
    subprocess.run(
        ["git", "-C", main, "merge-base", "--is-ancestor", record["merge"], "HEAD"],
        check=True,
    )
    refs = git(main, "branch", "--list", record["branch"])
    if refs:
        if git(main, "rev-parse", "refs/heads/" + record["branch"]) != record["head"]:
            raise ValueError("refusing to remove a branch that changed after landing")
        subprocess.run(
            ["git", "-C", main, "branch", "-d", record["branch"]],
            stdout=log,
            stderr=subprocess.STDOUT,
            check=True,
        )
    if not record.get("sync_triggered"):
        subprocess.run(
            ["bash", main / "tasks/pr/land-after", main, "--sync-only"],
            cwd=main,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=True,
        )
        record["sync_triggered"] = True
        write_json(path, record)
    doctor = subprocess.run(
        ["bash", main / "tasks/pr/land-after", main, "--doctor-only"],
        cwd=main,
        stdout=log,
        stderr=subprocess.STDOUT,
        check=False,
    )
    subprocess.run(
        ["bash", main / "tasks/pr/land-dotfiles", "--check", main],
        cwd=main,
        stdout=log,
        stderr=subprocess.STDOUT,
        check=True,
    )
    print(
        f"Verified merge {record['merge']} on main at {git(main, 'rev-parse', 'HEAD')}",
        file=log,
    )
    doctor.check_returncode()


def work(path, binary, report):
    with claim(path):
        record = json.loads(path.read_text())
        if record.get("lockstep_hold"):
            os.environ.setdefault("DOTFILES_LOCKSTEP_HOLD", record["lockstep_hold"])
        if record["status"] == "success" and not record.get("notification_error"):
            return 0
        with path.with_suffix(".log").open("a", buffering=1) as log:
            # This process exits after the handoff. Capture inherited child diagnostics too.
            os.dup2(log.fileno(), sys.stderr.fileno())
            if record["status"] != "success":
                record["status"] = "running"
                write_json(path, record)
                print(f"Starting land #{record['pr']} from {Path.cwd()}", file=log)
                try:
                    finish(record, binary, log, path)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    print(f"Land failed: {exc}", file=log)
                    record.update(status="failed", error=str(exc))
                else:
                    record.pop("error", None)
                    record["status"] = "success"
            if report:
                record["notification_error"] = "pending"
            write_json(path, record)
            if report:
                try:
                    notify(record, path)
                    record.pop("notification_error", None)
                    write_json(path, record)
                except (
                    OSError,
                    KeyError,
                    ValueError,
                    subprocess.SubprocessError,
                ) as exc:
                    record["notification_error"] = str(exc)
                    print(f"Lead notification failed: {exc}", file=log)
                    write_json(path, record)
                    return 1
            return int(record["status"] != "success")


def main(mode, target, binary, *args):
    environment = landing_environment()
    os.environ.clear()
    os.environ.update(environment)
    os.umask(0o077)
    if mode == "resume":
        path = journal(target)
        record = json.loads(path.read_text())
        if (
            Path(record["main"]).resolve()
            != Path(git(".", "rev-parse", "--show-toplevel")).resolve()
        ):
            raise ValueError("resume from the original main checkout")
        return work(path, binary, bool(record.get("report")))
    if mode == "worker":
        return work(journal(target), binary, True)
    if mode != "start":
        raise ValueError("unknown landing mode")
    parent = os.environ.get("HC_TERMINAL_ID") or os.environ["HERDR_TERMINAL"]
    path = prepare(target, args)
    record = json.loads(path.read_text())
    sys.stdout.write(f"Land #{record['pr']} result {path}, log {record['log']}\n")
    sys.stdout.flush()
    env = [
        "env",
        f"SHIPKIT_LAND_PARENT={parent}",
        f"SHIPKIT_LAND_WORKTREE={record['root']}",
        f"PLAN_ID={record['plan']}",
        f"PATH={os.environ['PATH']}",
    ]
    for key in (
        "XDG_STATE_HOME",
        "XDG_CONFIG_HOME",
        "GH_HOST",
        "SSH_AUTH_SOCK",
        "DOTFILES_LOCKSTEP_HOLD",
    ):
        if os.environ.get(key):
            env.append(f"{key}={os.environ[key]}")
    command = [
        "hc",
        "run",
        "--outlive-parent",
        "--timeout",
        "3600",
        "--parent",
        parent,
        "--rm",
        "--no-notify",
        "--cwd",
        target,
        "--",
        *env,
        sys.executable,
        "-I",
        "-B",
        str(Path(__file__).resolve()),
        "worker",
        str(record["pr"]),
        binary,
    ]
    payload = "\n".join([*command, *(f"{k}={v}" for k, v in os.environ.items())])
    check_handoff_data(payload)
    with path.with_suffix(".log").open("a", buffering=1) as log:
        offset = log.tell()
        try:
            result = subprocess.run(
                command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT
            )
            rc = result.returncode
            message = f"Herdr worker exited before completing the handoff (rc {rc})"
        except OSError as exc:
            rc, message = 1, str(exc)
        # Herdr can check in while an outliving worker is still finishing.
        with claim(path, wait=True):
            current = json.loads(path.read_text())
            # Relay this attempt's doctor output when the caller survived the handoff.
            with path.with_suffix(".log").open(errors="replace") as trace:
                trace.seek(offset)
                for line in trace:
                    if line.startswith("pr:land: live doctor") or line.startswith(
                        "pr:land: ERROR:"
                    ):
                        sys.stdout.write(line)
                        sys.stdout.write(trace.read())
                        break
            if current["status"] in {"prepared", "running"}:
                current.update(
                    status="failed", error=message, notification_error="pending"
                )
                write_json(path, current)
                print(message, file=log)
                sys.stderr.write(message + "\n")
                notify(current, path)
                current.pop("notification_error")
                write_json(path, current)
                return rc or 1
            return int(
                current["status"] != "success"
                or bool(current.get("notification_error"))
            )


if __name__ == "__main__":
    try:
        sys.exit(main(*sys.argv[1:]))
    except (
        OSError,
        KeyError,
        ValueError,
        subprocess.SubprocessError,
        pr_finish.Fail,
    ) as exc:
        sys.exit(f"pr:land: {exc}")
