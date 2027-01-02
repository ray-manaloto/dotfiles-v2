"""pr:reship: push a finished, already-gated worktree head to READY with no agent session and no gate lane.

`~/.local/bin/dotfiles-sanctioned pr:reship <worktree>` (docs/shipping/reship.md) is for a head whose Stage 1 and
Stage 2 receipts and local-gate receipt are all at HEAD: the work is done, only the push and the READY wait remain.
It checks, and on any failure exits 2 naming every missing precondition:

- the path is a linked worktree (not the main checkout) of the caller's repository, on a `wt/*` branch that has an
  open PR or pins a PLAN_ID in its mise.local.toml;
- the tree is clean;
- Stage 1 and Stage 2 receipts are recorded for HEAD (the shared receipt store in the git common dir);
- the local-gate receipt (`hk check --all` + repo doctor, written by pr:ship-gates) is at HEAD;
- HEAD contains the open PR's head (a fast-forward push; never a force push);
- with no open PR, --title and --body-file are given.

Then it runs pr:ship's push and READY path from the trusted export with `--skip-local-gates` (`mise -C <export> run
pr:ship`, working directory the worktree): the receipt gates and the pre-push receipt checks still run, the gates
are not rerun, and no gate:slot lane is taken.
"""

from __future__ import annotations

import argparse
import os
import shlex
import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "unix/home/.config/mise/lib"))
import stream_state as ss  # noqa: E402

EX_REFUSED = 2


def plan_id(worktree: Path) -> str:
    """`[env].PLAN_ID` of the worktree's git-ignored mise.local.toml (as pr_ship_receipts.worktree_plan_id reads it)."""
    try:
        data = tomllib.loads((worktree / "mise.local.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return ""
    env = data.get("env")
    pin = env.get("PLAN_ID") if isinstance(env, dict) else None
    return pin.strip() if isinstance(pin, str) else ""


def check(
    worktree: str,
    caller: Path,
    *,
    title: str = "",
    body_file: str = "",
    runner: ss.Runner = ss.run,
) -> tuple[list[str], dict]:
    """(every missing precondition, the worktree facts)."""
    reasons: list[str] = []
    target = os.path.realpath(os.path.expanduser(worktree))
    code, porcelain = runner(
        ["git", "-C", str(caller), "worktree", "list", "--porcelain"]
    )
    if code != 0:
        return [f"{caller} is not in a git repository (git worktree list failed)"], {}
    match = [
        w for w in ss.worktrees(porcelain) if os.path.realpath(w["path"]) == target
    ]
    if not match:
        return [f"{worktree} is not a worktree of the repository at {caller}"], {}
    wt = match[0]
    if wt["prunable"]:
        return [
            f"{worktree} is prunable (its directory or .git file is gone); run `git worktree prune`"
        ], {}
    if wt["main"]:
        return [
            f"{worktree} is the main checkout; pr:reship ships only a wt/* worktree"
        ], {}
    if not wt["branch"].startswith("wt/"):
        return [
            f"{worktree} is on {wt['branch'] or 'a detached HEAD'}, not a wt/* branch"
        ], {}
    code, origin = runner(
        ["git", "-C", wt["path"], "config", "--get", "remote.origin.url"]
    )
    if code == 1 or (code == 0 and not origin.strip()):
        return [f"{wt['path']} has no GitHub origin (remote.origin.url unset)"], {}
    if code != 0:
        return [f"cannot read remote.origin.url in {wt['path']}"], {}
    if not ss.GH_REPO.search(origin.strip()):
        return [
            f"Set remote.origin.url in {wt['path']} to the repository's GitHub URL"
        ], {}
    prs = ss.open_prs(runner, origin)
    if prs is None:
        return [
            "cannot list open PRs (`gh pr list` failed); retry when GitHub answers"
        ], {}
    code, common = runner(
        [
            "git",
            "-C",
            wt["path"],
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        ]
    )
    receipts = ss.load_receipts(Path(common.strip())) if code == 0 else None
    if receipts is None:
        return [
            f"cannot read the review receipts ({ss.RECEIPT_FILENAME} in the git common dir)"
        ], {}
    if (
        runner(
            ["git", "-C", wt["path"], "rev-parse", "--verify", "--quiet", ss.BASE_REF]
        )[0]
        != 0
    ):
        return [f"{ss.BASE_REF} is missing; run `git fetch origin main` first"], {}
    facts = ss.worktree_facts(runner, wt, receipts, prs, origin.strip())
    if facts["error"]:
        return [f"cannot read {wt['path']}: {facts['error']}"], facts
    head, pr = facts["head"][:8], facts["pr"]
    if not pr and not plan_id(Path(wt["path"])):
        reasons.append(
            f"{wt['branch']} has no open PR and {wt['path']}/mise.local.toml pins no PLAN_ID"
        )
    if not facts["clean"]:
        reasons.append(
            f"the tree is not clean (`git -C {wt['path']} status` lists changes); commit or drop them"
        )
    if not facts["stage1"]:
        reasons.append(
            f"no Stage 1 receipt at HEAD {head}; record it: agy-code-review-guard.py --record --review-report <stage1.md>"
        )
    if not facts["stage2"]:
        reasons.append(
            f"no Stage 2 receipt at HEAD {head}; record it: agy-code-review-guard.py --verify --run ... --proof ..."
        )
    if not facts["gate"]:
        reasons.append(
            f"no local-gate receipt at HEAD {head}; run `mise run gate:slot -- mise run pr:ship-gates` in the worktree"
        )
    if facts["on_base"]:
        reasons.append(
            f"HEAD {head} is already on origin/main or merged; nothing to ship"
        )
    if pr:
        if not pr["base"] or pr["base"].startswith("-"):
            reasons.append(f"cannot determine the target branch for PR #{pr['number']}")
        if (
            runner(
                [
                    "git",
                    "-C",
                    wt["path"],
                    "merge-base",
                    "--is-ancestor",
                    pr["head"],
                    facts["head"] or "HEAD",
                ]
            )[0]
            != 0
        ):
            reasons.append(
                f"HEAD {head} does not contain PR #{pr['number']} head {pr['head'][:8]} (not a fast-forward; "
                "merge the PR head or `git fetch` it first)"
            )
    elif not (title and body_file):
        reasons.append(
            f"{wt['branch']} has no open PR; pass --title and --body-file to open one"
        )
    return reasons, facts


def ship_argv(
    trusted: Path,
    title: str,
    body_file: str,
    base: str = "",
    without: str | None = None,
) -> list[str]:
    argv = ["mise", "-C", str(trusted), "run", "pr:ship", "--skip-local-gates"]
    if base:  # an open PR's own target, main included; else pr:ship resolves it
        argv += ["--base", base]
    if title:
        argv += ["--title", title]
    if body_file:
        argv += ["--body-file", os.path.realpath(body_file)]
    if without is not None:  # mise hands on both values as one shell-quoted text
        argv += ["--without", *shlex.split(without)]
    return argv


def exec_env(base: dict, worktree: str, head: str = "") -> dict:
    """The environment pr:ship runs with in `worktree` (split out for tests).

    PLAN_ID comes only from the target's own pin, never from the caller's environment, and DOTFILES_RESHIP_HEAD binds
    pr:ship to the sha these checks validated (tasks/pr/ship refuses before shipkit when HEAD differs)."""
    env = dict(base, DOTFILES_CALLER_DIR=worktree)
    env.pop("PLAN_ID", None)
    env.pop("DOTFILES_RESHIP_HEAD", None)
    if head:
        env["DOTFILES_RESHIP_HEAD"] = head
    hidden = [p for p in env.get("MISE_IGNORED_CONFIG_PATHS", "").split(":") if p]
    if not REPO.resolve().is_relative_to(Path(worktree).resolve()):
        hidden += [worktree, os.path.realpath(worktree)]
    if hidden:
        env["MISE_IGNORED_CONFIG_PATHS"] = ":".join(dict.fromkeys(hidden))
    pinned = plan_id(Path(worktree))
    if pinned:
        env["PLAN_ID"] = pinned
    return env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pr:reship")
    parser.add_argument("worktree")
    parser.add_argument("--title", default="")
    parser.add_argument("--body-file", default="")
    parser.add_argument("--without")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    trusted = os.environ.get("DOTFILES_TRUSTED_ROOT", "")
    if not trusted or os.path.realpath(trusted) != os.path.realpath(REPO):
        sys.stderr.write(
            "pr:reship: refused: run it as `~/.local/bin/dotfiles-sanctioned pr:reship <worktree>` "
            f"(this copy is {REPO})\n"
        )
        return EX_REFUSED
    caller = Path(os.environ.get("DOTFILES_CALLER_DIR") or os.getcwd())
    reasons, facts = check(
        args.worktree, caller, title=args.title, body_file=args.body_file
    )
    if reasons:
        sys.stderr.writelines(f"pr:reship: refused: {r}\n" for r in reasons)
        return EX_REFUSED
    if args.without is not None:  # what pr:ship would refuse, also in a dry run
        sys.path.insert(0, str(REPO))
        from tasks.py import prepush_review

        try:
            prepush_review.left_out(REPO, args.without)
        except SystemExit:
            return EX_REFUSED
    pr = facts["pr"]
    base = pr["base"] if pr else ""
    command = ship_argv(REPO, args.title, args.body_file, base, args.without)
    sys.stdout.write(
        f"pr:reship: {facts['branch']} at {facts['head'][:8]} is finished (Stage 1, Stage 2 and local gates at HEAD"
        + (
            f"; fast-forward over PR #{pr['number']} head {pr['head'][:8]}"
            if pr
            else "; no PR yet"
        )
        + ")\n"
    )
    if args.dry_run:
        sys.stdout.write(
            "pr:reship: dry run; would run in "
            + facts["path"]
            + ": "
            + shlex.join(command)
            + "\n"
        )
        return 0
    sys.stdout.flush()
    # dotfiles-sanctioned hides only the caller's mise config (MISE_IGNORED_CONFIG_PATHS); pr:ship now runs in the
    # target worktree, so exec_env hides that one too, or its mise.toml could shadow the export's tasks and hooks.
    env = exec_env(dict(os.environ), facts["path"], facts["head"])
    # pr:ship captures HEAD itself and skips the gates; refuse if HEAD moved after the checks above.
    code, now = ss.run(["git", "-C", facts["path"], "rev-parse", "HEAD"])
    if code != 0 or now.strip() != facts["head"]:
        sys.stderr.write(
            f"pr:reship: refused: HEAD moved from {facts['head'][:8]} during the checks; run it again\n"
        )
        return EX_REFUSED
    os.chdir(facts["path"])
    os.execvpe(command[0], command, env)
    return 1  # pragma: no cover - execvpe does not return


if __name__ == "__main__":
    raise SystemExit(main())
