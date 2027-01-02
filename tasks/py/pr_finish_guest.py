"""pr:finish --guest: read a task worktree that lives in a guest (VM or container) through the guest transport.

A task agent in a guest ships its PR to READY there, so the plan, the Stage 1/2 receipts, the review ledger and the
branch live in the guest's worktree and git dir. A lead in a project worktree reads those facts locally and merges
with the mounted App lease. A remote lead uses `pr:finish --guest <name>` and the declared transport (`vm:shell`
or `container:shell`). Both record the learn review where shipkit reads its ledger.

The transport runs trusted reads, post-merge cleanup and named mise tasks. Each script is bracketed
by nonce-marked sections, so login-shell noise is ignored and a missing end marker
(a truncated or failed transport) fails closed. Nothing is copied by hand and nothing is decided by a heuristic: the
worktree is the one entry of `git worktree list --porcelain` whose branch is the PR's head branch, in a checkout whose
origin is the repository, at exactly the READY sha.

Guest names are the lock-step target names (GLOSSARY.md) of the dotfiles-v2 guests: `vm`, `ctr-pc`, `ctr-mac`, plus the
project guest `proj-<repo>` of `ray-manaloto/<repo>` on pc (`container:up --project`), which ships that other repository.
A project guest is entered through the same `container:shell` task a human uses, which itself refuses a /project whose
origin is not that repository; `Guest` then refuses a `--repo` that is not the one the name designates.

Stdlib only; imported by pr_finish.py (which owns the refusal type, so this module raises GuestError).
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shlex
import subprocess
import tomllib
from pathlib import Path

PROJECT_GUEST = re.compile(r"proj-([a-z0-9][a-z0-9-]*)")
PROJECT_OWNER = "ray-manaloto"
PLAN_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
READ_TIMEOUT_S = 120.0
TASK_TIMEOUT_S = 1800.0
RECEIPTS_SCRIPT = Path(__file__).with_name("pr_ship_receipts.py")


class GuestError(Exception):
    """A guest read or task failed; pr:finish turns it into a refusal."""


def project_repo(name: str) -> str:
    """`ray-manaloto/<repo>` for a project guest name `proj-<repo>`, else ''. dotfiles-v2 itself is `ctr-pc`, never a project."""
    m = PROJECT_GUEST.fullmatch(name)
    if not m or m.group(1) == "dotfiles-v2":
        return ""
    return f"{PROJECT_OWNER}/{m.group(1)}"


def transport_args(name: str) -> list:
    """The `mise run` arguments of the transport task for one guest (cd into the project checkout, then the shell)."""
    if name == "vm":
        return ["-q", "vm:shell", "zsh -s"]
    if name == "ctr-pc":
        return [
            "-q",
            "container:shell",
            "--target",
            "pc",
            "-p",
            "dotfiles-v2",
            "bash -s",
        ]
    if name == "ctr-mac":
        return [
            "-q",
            "container:shell",
            "--target",
            "mac",
            "-p",
            "dotfiles-v2",
            "bash -s",
        ]
    if project_repo(name):
        return [
            "-q",
            "container:shell",
            "--target",
            "pc",
            "-p",
            project_repo(name),
            "bash -s",
        ]
    raise GuestError(
        f"unknown guest {name!r} (expected vm, ctr-pc, ctr-mac or proj-<repo>)"
    )


def repo_from_url(url: str) -> str:
    """`owner/name` (lowercase) from an https, scp-style or ssh GitHub remote URL, or ''."""
    m = re.fullmatch(
        r"(?:https://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)([^/\s]+/[^/\s]+?)(?:\.git)?/?",
        url.strip(),
    )
    return m.group(1).lower() if m else ""


def parse_worktrees(porcelain: str) -> list:
    """`git worktree list --porcelain` as a list of {worktree, HEAD, branch, ...} dicts."""
    entries: list = []
    cur: dict = {}
    for line in porcelain.splitlines():
        if not line.strip():
            if cur:
                entries.append(cur)
            cur = {}
            continue
        key, _, val = line.partition(" ")
        cur[key] = val
    if cur:
        entries.append(cur)
    return entries


def parse_sections(output: str, nonce: str) -> dict:
    """Sections between `@@<nonce>@@ <name>` markers; output before the first marker is ignored.

    The `end` marker is mandatory, so a transport that died halfway is an error, never a short read.
    """
    marker = re.compile(rf"^@@{re.escape(nonce)}@@ (\S+)$")
    sections: dict = {}
    name = None
    for line in output.splitlines():
        m = marker.match(line)
        if m:
            name = m.group(1)
            if name in sections:
                raise GuestError(f"guest output repeats section {name}")
            sections[name] = []
        elif name is not None:
            sections[name].append(line)
    if "end" not in sections:
        raise GuestError(
            "guest output is incomplete (no end marker); the transport failed or was cut short"
        )
    return {key: "\n".join(lines) for key, lines in sections.items()}


def local_plan_id(local_toml: str) -> str:
    """PLAN_ID from the worktree's mise.local.toml text. No environment fallback: the lead's own PLAN_ID is not the task's."""
    try:
        data = tomllib.loads(local_toml)
    except ValueError as exc:
        raise GuestError(
            f"cannot parse the guest worktree's mise.local.toml: {exc}"
        ) from None
    env = data.get("env")
    pinned = env.get("PLAN_ID") if isinstance(env, dict) else None
    if not isinstance(pinned, str) or not PLAN_ID.fullmatch(pinned):
        raise GuestError(
            "the guest worktree's mise.local.toml does not pin a valid PLAN_ID"
        )
    return pinned


class Guest:
    def __init__(
        self,
        name: str,
        trusted_root: Path,
        repo: str,
        runner=subprocess.run,
        *,
        local_root: Path | None = None,
    ) -> None:
        self.args = transport_args(name)  # validates the name
        self.name = name
        self.trusted_root = trusted_root
        self.local_root = local_root
        self.repo = repo.lower()
        if project_repo(name) and project_repo(name) != self.repo:
            raise GuestError(
                f"guest {name} is the project guest of {project_repo(name)}, not {self.repo}"
            )
        self.runner = runner
        self.path = ""  # the verified worktree's guest path, once its state is read
        self.sha = ""  # the READY sha it was verified at
        self.branch = ""  # and the branch it was verified on
        self.plan_id = ""

    # ------------------------------------------------------------------ transport

    def sh(self, body: str, timeout: float = READ_TIMEOUT_S) -> dict:
        """Run a POSIX shell body in the guest project checkout; return its sections.

        Every command in the body needs `</dev/null`: the shell reads this script from stdin.
        """
        nonce = secrets.token_hex(8)
        script = f'NONCE={nonce}\nsec() {{ printf "@@%s@@ %s\\n" "$NONCE" "$1"; }}\n{body}\nsec end\n'
        cmd = ["mise", "-C", str(self.trusted_root), "run", *self.args]
        env = dict(os.environ, MISE_YES="1")
        if self.local_root:
            cmd = ["sh", "-s"]
            env["MISE_TRUSTED_CONFIG_PATHS"] = str(self.local_root)
            # The launcher hides the caller. Project task discovery and post-merge land
            # select the verified worktree explicitly, as in the remote transport.
            if self.path and env.get("MISE_IGNORED_CONFIG_PATHS") == self.path:
                del env["MISE_IGNORED_CONFIG_PATHS"]
        try:
            proc = self.runner(
                cmd,
                cwd=self.local_root,
                input=script,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except subprocess.TimeoutExpired:
            raise GuestError(
                f"guest {self.name} did not answer within {timeout:g}s (a task started there may still be running; check before re-running)"
            ) from None
        except OSError as exc:
            raise GuestError(f"cannot start the {self.name} transport: {exc}") from None
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[-600:]
            raise GuestError(
                f"the {self.name} transport exited {proc.returncode}: {detail}"
            )
        return parse_sections(proc.stdout, nonce)

    # ------------------------------------------------------------------ reads (read-only)

    def discover(self, branch: str) -> dict | None:
        """The guest worktree whose branch is `branch`, or None when no such worktree exists.

        Refuses a project checkout that is not this repository, and more than one worktree on the branch.
        """
        ref = shlex.quote("refs/heads/" + branch)
        got = self.sh(
            "sec origin\ngit remote get-url origin </dev/null 2>&1\n"
            "sec worktrees\ngit worktree list --porcelain </dev/null 2>&1\n"
            f"sec branch\ngit show-ref --verify --quiet {ref} </dev/null; echo $?\n"
        )
        if repo_from_url(got["origin"]) != self.repo:
            raise GuestError(
                f"the {self.name} project checkout's origin is {repo_from_url(got['origin']) or 'not a recognized GitHub remote'}, not {self.repo}; refusing a foreign checkout"
            )
        found = [
            e
            for e in parse_worktrees(got["worktrees"])
            if e.get("branch") == f"refs/heads/{branch}"
        ]
        if len(found) > 1:
            raise GuestError(
                f"{self.name} has {len(found)} worktrees on {branch}; refusing to choose"
            )
        if not found:
            code = got["branch"].strip()
            if code == "0":
                raise GuestError(f"{branch} exists in {self.name} but has no worktree")
            if code != "1":
                raise GuestError(
                    f"the {self.name} ref lookup for {branch} failed (exit {code})"
                )
            return None
        path = found[0].get("worktree", "")
        if not path.startswith("/"):
            raise GuestError(
                f"{self.name} reported a non-absolute worktree path {path!r}"
            )
        return found[0]

    def _verify_head(self, sha: str) -> str:
        """Shell lines that mark whether the worktree is at the READY sha; every read checks the answer."""
        return (
            f"wt={shlex.quote(self.path)}\n"
            f'sec head\n[ "$(git -C "$wt" rev-parse HEAD </dev/null 2>&1)" = {shlex.quote(sha)} ] && echo ok || echo mismatch\n'
        )

    def _require_head(self, got: dict) -> None:
        if got.get("head", "").strip() != "ok":
            raise GuestError(
                f"the {self.name} worktree {self.path} is not at the READY sha; stale or foreign worktree"
            )

    def state(self, path: str, branch: str, sha: str) -> dict:
        """Dirtiness and the pinned PLAN_ID of the worktree at `path`, which must be at `sha` on `branch`."""
        self.path = path
        self.sha = sha
        self.branch = branch
        got = self.sh(
            self._verify_head(sha)
            + 'sec top\ngit -C "$wt" rev-parse --show-toplevel </dev/null 2>&1\n'
            'sec branch\ngit -C "$wt" rev-parse --abbrev-ref HEAD </dev/null 2>&1\n'
            'sec status\nGIT_OPTIONAL_LOCKS=0 git -C "$wt" status --porcelain </dev/null 2>&1 || echo STATUS_FAILED\n'
            'sec local\nif [ -f "$wt/mise.local.toml" ]; then cat "$wt/mise.local.toml" </dev/null; else echo "@@absent"; fi\n'
        )
        self._require_head(got)
        if got["top"].strip() != path or got["branch"].strip() != branch:
            raise GuestError(
                f"the {self.name} worktree at {path} is on {got['branch'].strip()!r} with top level {got['top'].strip()!r}, not {branch!r}"
            )
        if got["local"].strip() == "@@absent":
            raise GuestError(
                "the guest worktree has no mise.local.toml, so no PLAN_ID is pinned"
            )
        pin = local_plan_id(got["local"])
        if self.plan_id and pin != self.plan_id:
            raise GuestError("the guest worktree changed its pinned PLAN_ID")
        self.plan_id = pin
        return {"dirty": got["status"].strip(), "plan_id": self.plan_id}

    def facts(
        self, sha: str, plan_id: str, with_receipt: bool, base: str = "main"
    ) -> dict:
        """The plan bytes, tooling, ledger writability and (before the merge) the merge-receipt verdict."""
        plan = shlex.quote(f"{self.path}/.planning/{plan_id}/task_plan.md")
        body = (
            self._verify_head(sha)
            + f'sec plan\nif [ -f {plan} ]; then out="$(base64 < {plan})" && printf "%s\\n" "$out" || echo UNREADABLE; else echo MISSING; fi\n'
            + 'proj="$PWD"\nsec tasks\n(cd "$proj" && mise tasks ls --no-header </dev/null 2>&1)\n'
            + 'sec wtland\n(cd "$wt" && MISE_TRUSTED_CONFIG_PATHS="$proj:$wt" mise tasks ls --no-header </dev/null 2>/dev/null | grep -q "^pr:land ") && echo yes || echo no\n'
            + 'sec shipkit\n(cd "$proj" && mise which shipkit </dev/null >/dev/null 2>&1) && echo found || echo missing\n'
            + 'sec mainbranch\ngit -C "$proj" rev-parse --abbrev-ref HEAD </dev/null 2>&1\n'
            + 'sec maindirty\nGIT_OPTIONAL_LOCKS=0 git -C "$proj" status --porcelain --untracked-files=no </dev/null 2>&1 || echo STATUS_FAILED\n'
            + 'sec mainahead\ngit -C "$proj" merge-base --is-ancestor main refs/remotes/origin/main </dev/null >/dev/null 2>&1 && echo no || echo yes\n'
            + 'sec writable\nd="${XDG_STATE_HOME:-$HOME/.local/state}/agy-learn"\n'
            + 'if [ -d "$d" ]; then p="$d"; else p="$(dirname "$d")"; [ -d "$p" ] || p="$HOME"; fi\n'
            + '[ -w "$p" ] && { [ ! -e "$d/reviews.jsonl" ] || { [ -f "$d/reviews.jsonl" ] && [ -w "$d/reviews.jsonl" ]; }; } '
            + '&& { [ ! -e "$d/proposals.jsonl" ] || { [ -f "$d/proposals.jsonl" ] && [ -w "$d/proposals.jsonl" ]; }; } && echo yes || echo no\n'
            + f'sec noai\ncat "$(git -C "$wt" rev-parse --path-format=absolute --git-common-dir)/prepush-review/no-ai-"{shlex.quote(sha)}.json 2>/dev/null; echo\n'
            + 'sec ghauth\n(cd "$wt" && DOTFILES_CALLER_DIR="$wt" MISE_IGNORED_CONFIG_PATHS="$wt" MISE_TRUSTED_CONFIG_PATHS="$proj" '
            + 'mise -C "$proj" exec -- gh auth status </dev/null >/dev/null 2>&1) && echo yes || echo no\n'
        )
        if with_receipt:
            # The trusted script text is streamed as `-c`: the guest worktree never supplies the check that judges it.
            source = shlex.quote(RECEIPTS_SCRIPT.read_text(encoding="utf-8"))
            body += (
                f'sec receipt\nout="$(python3 -I -B -c {source} --repo "$wt" --merge-receipt {shlex.quote(sha)} --base {shlex.quote(base)} </dev/null 2>&1)"; rc=$?\n'
                'echo "$rc"\nprintf \'%s\\n\' "$out"\n'
            )
        got = self.sh(body)
        self._require_head(got)
        out: dict = {
            "plan": None,
            "tasks": {ln.split()[0] for ln in got["tasks"].splitlines() if ln.split()},
            "wt_land": got["wtland"].strip() == "yes",
            "shipkit": got["shipkit"].strip() == "found",
            "main_branch": got["mainbranch"].strip(),
            "main_dirty": got["maindirty"].strip(),
            "main_ahead": got["mainahead"].strip() == "yes",
            "gh_auth": got["ghauth"].strip() == "yes",
            "writable": got["writable"].strip() == "yes",
            "receipt": None,
            "no_ai": got["noai"].strip(),
        }
        if got["plan"].strip() == "UNREADABLE":
            raise GuestError("the guest plan file exists but cannot be read")
        if got["plan"].strip() != "MISSING":
            try:
                out["plan"] = base64.b64decode(got["plan"])
            except ValueError:
                raise GuestError("the guest plan file could not be read back") from None
        if with_receipt:
            rc, _, detail = got["receipt"].partition("\n")
            out["receipt"] = (
                ""
                if rc.strip() == "0"
                else (detail.strip() or f"merge receipt check exited {rc.strip()}")
            )
        return out

    def ledger_text(self, name: str) -> str:
        """A learn ledger file (`reviews.jsonl`, `proposals.jsonl`) of the guest, '' when it does not exist yet."""
        if name not in ("reviews.jsonl", "proposals.jsonl"):
            raise GuestError(f"unknown ledger file {name}")
        got = self.sh(
            f'sec ledger\nf="${{XDG_STATE_HOME:-$HOME/.local/state}}/agy-learn/{name}"\n'
            'if [ -f "$f" ]; then out="$(base64 < "$f")" && printf "%s\\n" "$out" || echo UNREADABLE; elif [ -e "$f" ]; then echo UNREADABLE; fi\n'
        )
        if got["ledger"].strip() == "UNREADABLE":
            raise GuestError(f"the guest ledger {name} exists but cannot be read")
        try:
            return base64.b64decode(got["ledger"]).decode("utf-8", "replace")
        except ValueError:
            raise GuestError(
                f"the guest ledger {name} could not be read back"
            ) from None

    def landed(self, branch: str, merge_sha: str, held: bool = False) -> bool:
        """A held checkout has the merge on fetched origin/main, not necessarily on local main."""
        ref = shlex.quote("refs/heads/" + branch)
        sha = shlex.quote(merge_sha)
        got = self.sh(
            f"sec ref\ngit show-ref --verify --quiet {ref} </dev/null; echo $?\n"
            f"sec main\nif git merge-base --is-ancestor {sha} main </dev/null 2>/dev/null; then echo yes\n"
            f"elif {str(held).lower()} && git merge-base --is-ancestor {sha} refs/remotes/origin/main </dev/null 2>/dev/null; then\n"
            '  if [ -n "${ZSH_VERSION-}" ]; then setopt nullglob; fi\n'
            f"  for d in .planning/saved-*-{sha}-*; do "
            'if [ -d "$d" ] && [ ! -L "$d" ]; then echo yes; break; fi; done\nfi\n'
        )
        if got["ref"].strip() not in ("0", "1"):
            raise GuestError(f"the {self.name} ref lookup for {branch} failed")
        return got["ref"].strip() == "1" and got["main"].strip() == "yes"

    def cleanup(self, action: str, **data):
        """Run the host's checks even when the guest is held at an older revision."""
        source = Path(__file__).with_name("pr_finish_cleanup.py").read_text()
        if action != "check":
            data["wt"] = self.path
        if action != "sessions":
            data["pin"] = self.plan_id
        if action == "prepare":
            data.update(sha=self.sha, branch=self.branch)
            if data["close"]:
                data["close"] = Path(__file__).with_name("plan_close.py").read_text()
        cmd = shlex.join(["python3", "-I", "-B", "-c", source, action])
        got = self.sh(
            f"sec cleanup\n{cmd} <<'GUEST_INPUT' || exit 1\n{json.dumps(data)}\nGUEST_INPUT\n"
        )
        return json.loads(got["cleanup"])

    # ------------------------------------------------------------------ pinned mise tasks

    def run_task(self, args: list, in_worktree: bool = True) -> str:
        """`mise run <args>` with the task definitions of the guest's project (main) checkout and the verified worktree as
        the task's directory, its mise configuration hidden from every nested `mise`, exactly as `dotfiles-sanctioned`
        pins them on the Mac; its output on success, GuestError otherwise."""
        if not self.path:
            raise GuestError("no verified guest worktree to run a task in")
        pin = (
            f"PLAN_ID={self.plan_id} SHIPKIT_PLAN_ID={self.plan_id} "
            if args[0] == "pr:land"
            else ""
        )
        if project_repo(self.name) and args[0] == "pr:land":
            # A project's task has no caller-directory setting, and `mise -C` would run it in the main checkout, where
            # `shipkit pr land` has no worktree to land. Run it as the project's own agents do, from the worktree with its
            # own task definitions: the owner has just merged exactly this reviewed sha.
            launch = f'{pin}MISE_TRUSTED_CONFIG_PATHS="$proj:$wt" mise run {shlex.join(args)} </dev/null 2>&1'
        else:
            launch = f'{pin}DOTFILES_CALLER_DIR="$dir" MISE_IGNORED_CONFIG_PATHS="$wt" MISE_TRUSTED_CONFIG_PATHS="$proj" mise -C "$proj" run {shlex.join(args)} </dev/null 2>&1'
        got = self.sh(
            f'wt={shlex.quote(self.path)}\nproj="$PWD"\nsec task\n'
            # The guest agent may still be working: a task runs only on the worktree exactly as it was verified.
            'head="$(git -C "$wt" rev-parse HEAD </dev/null 2>&1)"\n'
            'br="$(git -C "$wt" symbolic-ref --short -q HEAD </dev/null 2>&1)"\n'
            'st="$(GIT_OPTIONAL_LOCKS=0 git -C "$wt" status --porcelain </dev/null 2>&1)"; strc=$?\n'
            f'if [ "$head" != {shlex.quote(self.sha)} ] || [ "$br" != {shlex.quote(self.branch)} ] || [ "$strc" != 0 ] || [ -n "$st" ]; then\n'
            '  out="the worktree changed since it was verified at the READY sha and branch"; rc=97\nelse\n'
            # Only `pr:land` works on the worktree; the learn tasks take explicit paths and run from the guest's main
            # checkout, so a PR's own Python or tool pins never reach them.
            f"  dir={'$wt' if in_worktree else '$proj'}\n"
            f'  out="$(cd "$dir" && {launch})"; rc=$?\nfi\n'
            'echo "$rc"\nprintf \'%s\\n\' "$out"\n',
            timeout=TASK_TIMEOUT_S,
        )
        rc, _, out = got["task"].partition("\n")
        if rc.strip() != "0":
            detail = out.strip() if args[0] == "pr:land" else out.strip()[-600:]
            raise GuestError(
                f"`mise run {' '.join(args[:3])}` exited {rc.strip()} in {self.name}: {detail}"
            )
        return out
