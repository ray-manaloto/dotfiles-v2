"""Pre-merge comparison of native project doctor on a PR and main (#1160)."""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lockstep_sync

REPO = "ray-manaloto/dotfiles-v2"
GUEST = Path(__file__).resolve().parents[1] / "lib/doctor-canary.sh"
DOCKER = lockstep_sync.pc_docker()
ROOTS = ("tasks/", "mise/", "unix/home/", "docker/", ".github/")
FILES = {
    "mise.toml",
    "mise.lock",
    ".miserc.toml",
    "hk.pkl",
    ".dockerignore",
    "pyproject.toml",
    "uv.lock",
    ".mode",
}
BAD = {"fail", "error"}
INACTIVE = {"skipped", "blocked"}


class NotProven(Exception):
    """Only fixed diagnostic text may appear in the PR comment."""


def invoke(argv, *, data=None, timeout=60, accepted=(0,)):
    # Guest output and gh diagnostics can contain local paths and credentials.
    try:
        proc = subprocess.run(
            argv,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NotProven(f"{Path(argv[0]).name} unavailable or timed out") from exc
    if proc.returncode not in accepted:
        raise NotProven(f"{Path(argv[0]).name} exited {proc.returncode}")
    return proc


def api(endpoint, *flags):
    result = invoke(
        ["gh", "api", "--hostname", "github.com", *flags, f"repos/{REPO}/{endpoint}"]
    )
    try:
        return json.loads(result.stdout)
    except ValueError as exc:
        raise NotProven("invalid GitHub response") from exc


def identity(pr, head):
    info = api(f"pulls/{pr}")
    try:
        base = info["base"]["sha"]
        count = info["changed_files"]
        if (
            info["state"] == "open"
            and info["number"] == int(pr)
            and info["base"]["ref"] == "main"
            and info["base"]["repo"]["full_name"] == REPO
            and info["head"]["repo"]["full_name"] == REPO
            and info["head"]["sha"] == head
            and re.fullmatch("[0-9a-f]{40}", base)
            and type(count) is int
            and count > 0
        ):
            return base, count
    except (KeyError, TypeError):
        pass
    raise NotProven("expected an open same-repository PR to main at the supplied head")


def in_scope(pr, count):
    pages = api(f"pulls/{pr}/files?per_page=100", "--paginate", "--slurp")
    try:
        files = [item for page in pages for item in page]
        paths = {item["filename"] for item in files}
        if len(paths) != count or len(files) != count:
            raise NotProven("incomplete PR file list")
        for item in files:
            if item["status"] == "renamed":
                paths.add(item["previous_filename"])
            elif item["status"] not in {
                "added",
                "removed",
                "modified",
                "copied",
                "changed",
                "unchanged",
            }:
                raise NotProven("unknown PR file status")
        if all(isinstance(path, str) and path for path in paths):
            return any(path in FILES or path.startswith(ROOTS) for path in paths)
    except (KeyError, TypeError):
        pass
    raise NotProven("invalid PR file list")


def rows(raw, rc):
    """Require actual doctor evidence. An empty or all-skipped report can exit zero."""
    try:
        doc = json.loads(raw)
        checks = doc["checks"]
        if doc["errors"] != [] or not isinstance(checks, list):
            raise NotProven("doctor configuration or report error")
        result = {}
        project_ran = False
        for check in checks:
            name, status = check["name"], check["status"]
            if not re.fullmatch("[a-zA-Z0-9_-]+", name) or name in result:
                raise NotProven("invalid or duplicate doctor row")
            if status not in BAD | INACTIVE | {"pass", "warn"}:
                raise NotProven("unknown doctor status")
            # A blocked dependent did not run. Its prerequisite can fail (rc 1)
            # or be skipped on this platform (rc 0).
            if status not in INACTIVE and check["source"].startswith(
                ("/workspace/mise/", "/workspace/mise.toml")
            ):
                project_ran = True
            result[name] = status
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise NotProven("unreadable doctor report") from exc
    if not project_ran or rc != int(any(s in BAD for s in result.values())):
        raise NotProven(
            "no project checks ran or doctor exit disagrees with its report"
        )
    return result


def require_pc():
    held, _ = lockstep_sync.held_targets()
    if "pc" in held or "ctr-pc" in held:
        raise NotProven("pc or ctr-pc is held")


def cleanup(label):
    """After --rm, reap a surviving container only by its exact per-run label and full ID."""
    query = [*DOCKER, "ps", "-aq", "--no-trunc", "--filter", f"label={label}"]
    remaining = invoke(query).stdout.strip()
    if not remaining:
        return
    if not re.fullmatch(rb"[a-f0-9]{64}", remaining):
        raise NotProven("unexpected container selection")
    # AutoRemove can win the race. The final query must still prove absence.
    invoke([*DOCKER, "rm", "--force", remaining.decode()], accepted=(0, 1))
    if invoke(query).stdout.strip():
        raise NotProven("container still present")


def measure(image, sha, base):
    # No mounts from a live guest. The daemon owns removal, even after disconnect.
    require_pc()
    nonce = secrets.token_hex(12)
    label = "dotfiles.doctor-canary=" + nonce
    failure = None
    try:
        # An empty client config prevents Docker injecting configured proxy credentials.
        with tempfile.TemporaryDirectory() as config:
            proc = invoke(
                [
                    *DOCKER,
                    "--config",
                    config,
                    "run",
                    "--name",
                    f"lp-canary-{sha[:12]}-{nonce}",
                    "--rm",
                    "--init",
                    "--pull=never",
                    "--label",
                    label,
                    "--tmpfs",
                    "/build:uid=1000,gid=1000,mode=0755",
                    "-i",
                    "-e",
                    "container=docker",
                    "-e",
                    "MISE_ENV=container",
                    "-w",
                    "/workspace",
                    "--entrypoint",
                    "/usr/bin/timeout",
                    image,
                    "-k",
                    "15",
                    "600",
                    "/bin/bash",
                    "-s",
                    "--",
                    sha,
                    base,
                ],
                data=GUEST.read_bytes(),
                timeout=720,
                accepted=(0, 1, 10, 11, 12),
            )
        if proc.returncode >= 10:
            stage = {
                10: "checkout",
                11: "bootstrap or deps",
                12: "checkout verification",
            }
            raise NotProven(f"{sha[:12]} failed during {stage[proc.returncode]}")
        return rows(proc.stdout, proc.returncode)
    except NotProven as exc:
        failure = exc
        raise
    finally:
        try:
            cleanup(label)
        except NotProven as exc:
            cause = f"{failure}. " if failure else ""
            raise NotProven(f"{cause}canary removal not confirmed ({exc})") from exc


def compare(head, base):
    require_pc()
    image = invoke(
        [*DOCKER, "image", "inspect", "--format", "{{.Id}}", "dotfiles-v2:dev"]
    ).stdout.strip()
    if not re.fullmatch(rb"sha256:[0-9a-f]{64}", image):
        raise NotProven("pc development image unavailable")
    baseline = measure(image.decode(), base, base)
    candidate = measure(image.decode(), head, base)
    failures = {n for n, s in candidate.items() if s in BAD}
    new = {n for n in failures if baseline.get(n) != candidate[n]}
    existing = failures - new
    detail = (
        f"Rows on main {len(baseline)}, on head {len(candidate)}. "
        f"New failures ({len(new)}) {', '.join(sorted(new)) or 'none'}. "
        f"Also failing on main ({len(existing)}) {', '.join(sorted(existing)) or 'none'}."
    )
    return ("BLOCK" if new else "PASS"), detail


def post(pr, body):
    with tempfile.NamedTemporaryFile(mode="w", dir="/tmp", encoding="utf-8") as f:
        f.write(body)
        f.flush()
        invoke(
            [
                str(Path.home() / ".local/bin/dotfiles-sanctioned"),
                "gh:reply",
                "--repo",
                REPO,
                "--issue",
                pr,
                "--body-file",
                f.name,
            ],
            # The trusted launcher may fetch main and prepare a new export first.
            timeout=900,
        )


def run(pr, head):
    if not re.fullmatch("[1-9][0-9]*", pr) or not re.fullmatch("[0-9a-f]{40}", head):
        raise NotProven("expected a PR number and full lowercase head SHA")
    base, count = identity(pr, head)
    try:
        relevant = in_scope(pr, count)
        if identity(pr, head) != (base, count):
            raise NotProven("PR changed during path selection")
        if not relevant:
            sys.stdout.write("doctor:canary skipped, no matching paths\n")
            return 0
        verdict, detail = compare(head, base)
    except NotProven as exc:
        verdict, detail = "NOT PROVEN", str(exc)
    if identity(pr, head) != (base, count):
        raise NotProven("main changed during the canary, rerun before merging")
    body = (
        f"**pc doctor canary — {verdict}**\n\n"
        f"Head `{head}` compared with main `{base}` using `mise doctor project --json`.\n\n"
        f"{detail}\n"
    )
    post(pr, body)
    if verdict == "PASS" and identity(pr, head) != (base, count):
        raise NotProven("main changed while publishing the result")
    sys.stdout.write(f"doctor:canary {verdict} at {head} vs {base} — {detail}\n")
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    try:
        sys.exit(run(*sys.argv[1:]))
    except NotProven as error:
        sys.stdout.write(f"doctor:canary NOT PROVEN — {error}\n")
        sys.exit(1)
    except OSError:
        sys.exit("doctor:canary NOT PROVEN — cannot read or prepare canary inputs")
