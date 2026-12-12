"""Zero-LLM tracker for upstream issues this repo works around (stdlib only).

Reads unix/home/.config/mise/assets/watched-issues.json (schemas/watched_issues.schema.json).
`python3 -I -B tasks/py/deps_watch.py [--write] [--json]` queries GitHub through `gh api`;
`stale_entries(repo_root)` is the offline view used by the `stale-workaround` doctor check.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ASSET = "unix/home/.config/mise/assets/watched-issues.json"
RELEASE_WINDOW = 30  # newest releases scanned for the fix


def _ver(text: str | None) -> tuple[int, ...] | None:
    m = re.search(r"\d+(?:\.\d+)*", text or "")
    return tuple(int(p) for p in m.group(0).split(".")) if m else None


def pinned_version(repo_root: Path, pin: dict[str, str] | None) -> str | None:
    if not pin:
        return None
    try:
        text = (repo_root / pin["path"]).read_text(encoding="utf-8")
        m = re.search(pin["regex"], text, re.MULTILINE)
    except (OSError, re.error):
        return None
    return m.group(1) if m and m.groups() else None


def load(repo_root: Path) -> dict[str, Any]:
    return json.loads((repo_root / ASSET).read_text(encoding="utf-8"))


def pin_has_fix(pinned: str | None, fixed_in: str | None) -> bool:
    p, f = _ver(pinned), _ver(fixed_in)
    if p is None or f is None:
        return False
    n = max(len(p), len(f))
    return p + (0,) * (n - len(p)) >= f + (0,) * (n - len(f))


def stale_entries(repo_root: Path) -> list[str]:
    """Offline: one message per entry whose workaround can be removed or whose files vanished."""
    out: list[str] = []
    for e in load(repo_root)["entries"]:
        ref = f"{e['upstream']['repo']}#{e['upstream']['number']}"
        for w in e["workarounds"]:
            if not (repo_root / w["path"]).exists():
                out.append(
                    f"{e['id']} ({ref}): workaround path {w['path']} no longer exists; update the entry"
                )
        pinned = pinned_version(repo_root, e.get("pin"))
        if e.get("pin") and pinned is None:
            out.append(
                f"{e['id']} ({ref}): pin {e['pin']['path']} no longer matches its regex; fix the entry"
            )
        elif e["state"] in ("shipped_in_release", "ready_to_apply") and not e.get(
            "pin"
        ):
            out.append(
                f"{e['id']} ({ref}): fix shipped in {e.get('fixed_in')} and the entry has no pin; check the release in use, then remove the workaround or add a pin"
            )
        verified = e.get("verified_pin")
        if e["state"] == "ready_to_apply":
            if pinned is None:
                pass  # unreadable pin already warned above; never recommend removal
            elif verified is not None and pinned == verified:
                paths = ", ".join(w["path"] for w in e["workarounds"])
                out.append(
                    f"{e['id']} ({ref}): pinned {pinned} was verified to contain the fix; remove the workaround in {paths}, then drop the entry"
                )
            else:
                seen = f"verified for {verified}" if verified else "never verified"
                out.append(
                    f"{e['id']} ({ref}): pin is {pinned} but the fix was {seen}; refresh needed, run `mise run deps:watch --write`"
                )
        elif e["state"] == "shipped_in_release" and pin_has_fix(
            pinned, e.get("fixed_in")
        ):
            out.append(
                f"{e['id']} ({ref}): pin {pinned} may carry the fix shipped in {e.get('fixed_in')}; refresh needed, run `mise run deps:watch --write`"
            )
    return out


def _gh(path: str) -> Any:
    r = subprocess.run(
        ["gh", "api", path], capture_output=True, text=True, timeout=60, check=False
    )
    if r.returncode != 0:
        raise RuntimeError(f"gh api {path}: {r.stderr.strip() or r.returncode}")
    return json.loads(r.stdout)


def _oldest_release_with(repo: str, sha: str) -> str | None:
    """Oldest recent non-prerelease tag whose history contains `sha` (compare tag...sha is behind/identical)."""
    found = None
    for rel in _gh(f"repos/{repo}/releases?per_page={RELEASE_WINDOW}"):
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = rel["tag_name"]
        status = _gh(f"repos/{repo}/compare/{tag}...{sha}")["status"]
        if status not in ("behind", "identical"):
            continue  # a release cut from another branch must not hide an older one that has the fix
        found = tag
    return found


def _pinned_contains(repo: str, sha: str, pinned: str) -> bool:
    """Ancestry proof: the pinned release tag is ahead of (or is) the fix's merge commit."""
    for tag in (f"v{pinned}", pinned):
        try:
            status = _gh(f"repos/{repo}/compare/{sha}...{tag}")["status"]
        except RuntimeError as exc:
            if "404" in str(exc) or "Not Found" in str(exc):
                continue  # tag spelled differently or missing
            raise  # rate limit, network or 5xx: fail the run, never persist a false state
        return status in ("ahead", "identical")
    return False


def evaluate(repo_root: Path, e: dict[str, Any]) -> tuple[str, str | None, str | None]:
    """Return (state, fixed_in, verified_pin)."""
    repo, num = e["upstream"]["repo"], e["upstream"]["number"]
    issue = _gh(f"repos/{repo}/issues/{num}")
    fix_num = e.get("fix_pr") or (num if issue.get("pull_request") else None)
    if fix_num is None:
        return (
            ("closed_unreleased" if issue["state"] == "closed" else "open"),
            None,
            None,
        )
    pr = _gh(f"repos/{repo}/pulls/{fix_num}")
    if not pr.get("merged"):
        return "open", None, None
    sha = pr["merge_commit_sha"]
    tag = _oldest_release_with(repo, sha)
    if tag is None:
        return "closed_unreleased", None, None
    pinned = pinned_version(repo_root, e.get("pin"))
    if pinned is not None and _pinned_contains(repo, sha, pinned):
        return "ready_to_apply", tag, pinned
    return "shipped_in_release", tag, None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="deps:watch")
    ap.add_argument(
        "--write", action="store_true", help="persist state/fixed_in into the asset"
    )
    ap.add_argument("--json", action="store_true", help="emit JSON rows")
    ap.add_argument("--repo", default=str(Path(__file__).resolve().parents[2]))
    args = ap.parse_args(argv)
    root = Path(args.repo)
    data = load(root)
    rows, failed = [], False
    for e in data["entries"]:
        try:
            state, tag, verified = evaluate(root, e)
        except (
            RuntimeError,
            OSError,
            subprocess.SubprocessError,
            KeyError,
            ValueError,
        ) as exc:
            sys.stderr.write(f"deps:watch: {e['id']}: {exc}\n")
            failed = True
            continue
        pinned = pinned_version(root, e.get("pin"))
        if e.get("pin") and pinned is None:
            sys.stderr.write(
                f"deps:watch: {e['id']}: pin {e['pin']['path']} unreadable\n"
            )
            failed = True
        rows.append(
            {
                "id": e["id"],
                "upstream": f"{e['upstream']['repo']}#{e['upstream']['number']}",
                "was": e["state"],
                "state": state,
                "fixed_in": tag,
                "verified_pin": verified,
                "pinned": pinned,
            }
        )
        e["state"], e["fixed_in"], e["verified_pin"] = state, tag, verified
    if args.json:
        sys.stdout.write(json.dumps(rows, indent=2) + "\n")
    else:
        for r in rows:
            chg = "" if r["was"] == r["state"] else f" (was {r['was']})"
            sys.stdout.write(
                f"{r['id']:34} {r['upstream']:32} {r['state']}{chg} fixed_in={r['fixed_in']} pinned={r['pinned']} verified={r['verified_pin']}\n"
            )
    if args.write and not failed:
        (root / ASSET).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
