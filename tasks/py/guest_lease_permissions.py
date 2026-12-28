"""Guest GitHub App lease permissions (retro 2026-12-06): every layer agrees, so a grant cannot be silently dropped.

GitHub mints an installation token with exactly the permissions a lease requests, or refuses (422) when the lease
asks for more than the installation grants. Three layers must therefore agree: the App registration, the
installation (accepted by an org owner), and the per-lease tables in unix/home/.config/fnox/agents.toml.

- `static` (mise doctor project, offline): every registered project has its own single-repository lease.
  Every `[leases.gh-*]` has the reference lease's app_id, installation_id
  and duration and the same permissions table, which grants at least REQUIRED (lead rulings 2026-12-06).
- `live` (mise run doctor:online, needs an org-owner gh login for the installation layer):
  (a) the declared set asks for no more than the installation grants (else every mint fails with 422);
  (b) the installation grants nothing the declared set omits (else the grant is silently dropped);
  (c) the App's permissions equal the installation's (else a Review request is pending);
  (d) each registered guest's gh-token.permissions.json (written by agents:secrets-write after a successful mint)
      equals the declared set, and the guest's own token reads each PROBES endpoint (HTTP 200).
Tokens are read from files and sent only in a request header; nothing here prints a token or a pattern.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

CONFIG_REL = "unix/home/.config/fnox/agents.toml"
PROJECTS_REL = "docker/ubuntu/guest-ports.json"
REFERENCE_LEASE = "gh-dotfiles-v2"
# Lead rulings 2026-12-06 and D151: guests write issues (comments), and read the Actions runs, check runs and commit statuses pr:ship waits on.
REQUIRED = {"issues": "write", "actions": "read", "checks": "read", "statuses": "read"}
# One real read per required capability, made with each guest's own token (path under repos/<owner>/<repo>/).
PROBES = {
    "issues": "issues?per_page=1",
    "actions": "actions/runs?per_page=1",
    "checks": "commits/HEAD/check-runs?per_page=1",
    "statuses": "commits/HEAD/status",
}
SAME_FIELDS = ("type", "app_id", "installation_id", "env_var", "duration")
APP_SLUG = "ray-manaloto-agents"
ORG = "ray-manaloto"
# GitHub always grants metadata:read with any repository permission; a lease need not request it.
IMPLICIT = {"metadata"}
LEVELS = {"read": 1, "write": 2, "admin": 3}
SIDECAR = "gh-token.permissions.json"
LABEL = "guest-lease-permissions"

Fetch = Callable[[str, str], int]
GhApi = Callable[[str], dict]


def load_leases(config: Path) -> tuple[dict[str, dict], list[str]]:
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return {}, [f"{LABEL}: cannot read {config.name} ({type(exc).__name__})"]
    leases = {
        name: spec
        for name, spec in (data.get("leases") or {}).items()
        if name.startswith("gh-") and isinstance(spec, dict)
    }
    if not leases:
        return {}, [f"{LABEL}: {config.name} has no [leases.gh-*] tables"]
    return leases, []


def check_projects(leases: dict[str, dict], registry: Path) -> list[str]:
    """Check the project onboarding registry independently of the lease declarations."""
    try:
        guests = json.loads(registry.read_text(encoding="utf-8"))
        if not isinstance(guests, list) or not guests:
            raise ValueError
        repos = [row["guest"].removeprefix("proj-") for row in guests]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return [f"{LABEL}: invalid {registry.name} ({type(exc).__name__})"]
    return [
        f'{LABEL}: {registry.name} requires [leases.gh-{repo}] with repositories = ["{repo}"]'
        for repo in repos
        if leases.get(f"gh-{repo}", {}).get("repositories") != [repo]
    ]


def check_static(leases: dict[str, dict]) -> list[str]:
    """Every lease matches the reference lease's fields and permissions; the reference grants REQUIRED."""
    ref = leases.get(REFERENCE_LEASE)
    if ref is None:
        return [f"{LABEL}: reference lease [leases.{REFERENCE_LEASE}] is missing"]
    ref_perms = ref.get("permissions")
    if not isinstance(ref_perms, dict):
        return [f"{LABEL}: [leases.{REFERENCE_LEASE}] has no permissions table"]
    errors: list[str] = []
    for key, want in REQUIRED.items():
        if ref_perms.get(key) != want:
            errors.append(
                f"{LABEL}: [leases.{REFERENCE_LEASE}.permissions] {key} = {ref_perms.get(key)!r} (expected {want!r})"
            )
    for name, spec in sorted(leases.items()):
        if name == REFERENCE_LEASE:
            continue
        for field in SAME_FIELDS:
            if spec.get(field) != ref.get(field):
                errors.append(
                    f"{LABEL}: [leases.{name}] {field} = {spec.get(field)!r} differs from "
                    f"[leases.{REFERENCE_LEASE}] {ref.get(field)!r}"
                )
        perms = spec.get("permissions")
        if not isinstance(perms, dict):
            errors.append(f"{LABEL}: [leases.{name}] has no permissions table")
            continue
        errors.extend(
            f"{LABEL}: [leases.{name}.permissions] {d}" for d in diff(ref_perms, perms)
        )
    return errors


def diff(want: dict, have: dict) -> list[str]:
    """Human-readable differences of `have` from `want`: missing, extra and changed keys."""
    out = [f"missing {k} = {want[k]!r}" for k in sorted(want.keys() - have.keys())]
    out += [f"extra {k} = {have[k]!r}" for k in sorted(have.keys() - want.keys())]
    out += [
        f"{k} = {have[k]!r} (expected {want[k]!r})"
        for k in sorted(want.keys() & have.keys())
        if want[k] != have[k]
    ]
    return out


def check_layers(
    declared: dict, installation: dict, app: dict | None, installation_id: str
) -> list[str]:
    """(a) declared <= installation, (b) installation <= declared (implicit keys aside), (c) App == installation."""
    errors: list[str] = []
    for key, level in sorted(declared.items()):
        granted = installation.get(key)
        if LEVELS.get(granted, 0) < LEVELS.get(level, 99):
            errors.append(
                f"{LABEL}: (a) leases request {key}={level} but the installation grants {granted or 'nothing'}; "
                "every mint fails with 422 until the App and installation grant it"
            )
    for key, level in sorted(installation.items()):
        if key in IMPLICIT:
            continue
        if key not in declared:
            errors.append(
                f"{LABEL}: (b) the installation grants {key}={level} but no lease requests it; "
                f"add it to every [leases.gh-*.permissions] table in {CONFIG_REL} or remove it from the App"
            )
        elif LEVELS.get(level, 0) > LEVELS.get(declared[key], 0):
            errors.append(
                f"{LABEL}: (b) the installation grants {key}={level} but the leases request {declared[key]}; "
                f"raise every [leases.gh-*.permissions] table in {CONFIG_REL} or lower it on the App"
            )
    if app is not None and app != installation:
        errors.append(
            f"{LABEL}: (c) App permissions differ from the installation ({'; '.join(diff(app, installation))}): "
            f"a Review request is pending; accept it at https://github.com/organizations/{ORG}/settings/installations/{installation_id}"
        )
    return errors


def check_guests(
    state: Path, declared: dict, fetch: Fetch
) -> tuple[list[str], list[str]]:
    """(d) Every registered guest's sidecar equals the declared set, and its own token reads each probe."""
    errors: list[str] = []
    passed: list[str] = []
    if not state.is_dir():
        return errors, passed
    # Dot entries are the writer's own (pending `.register.*` folders, caches), not registered guests.
    for reg in sorted(
        p
        for p in state.iterdir()
        if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")
    ):
        try:
            repo = (reg / "repo").read_text(encoding="utf-8").strip()
        except OSError:
            continue  # not a registration, or unregistered while this check ran
        lease = f"gh-{repo.split('/', 1)[-1]}"
        try:
            side = json.loads((reg / SIDECAR).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            errors.append(
                f"{LABEL}: (d) {reg.name}: no readable {SIDECAR} ({type(exc).__name__}); "
                f"run `mise run agents:secrets-write --only {reg.name} --force`"
            )
            continue
        if (
            not isinstance(side, dict)
            or side.get("lease") != lease
            or side.get("source") != "requested"
        ):
            errors.append(
                f"{LABEL}: (d) {reg.name}: {SIDECAR} does not describe lease {lease} (source requested)"
            )
            continue
        perms = side.get("permissions")
        if perms != declared:
            errors.append(
                f"{LABEL}: (d) {reg.name}: the last mint requested a different set "
                f"({'; '.join(diff(declared, perms if isinstance(perms, dict) else {}))}); "
                f"the host's agents.toml lags the repo, or rerun agents:secrets-write --only {reg.name} --force"
            )
            continue
        probes = [(k, p) for k, p in PROBES.items() if k in declared]
        if probes:
            try:
                token = (reg / "gh-token").read_text(encoding="utf-8").strip()
            except OSError as exc:
                errors.append(
                    f"{LABEL}: (d) {reg.name}: cannot read gh-token ({type(exc).__name__})"
                )
                continue
            failed = [
                f"{key} HTTP {code}"
                for key, path in probes
                if (code := fetch(f"https://api.github.com/repos/{repo}/{path}", token))
                != 200
            ]
            if failed:
                errors.append(
                    f"{LABEL}: (d) {reg.name}: its own token reads {repo} with {', '.join(failed)} (expected 200)"
                )
                continue
        passed.append(reg.name)
    return errors, passed


def http_status(url: str, token: str) -> int:
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (urllib.error.URLError, TimeoutError):
        return 0


def gh_api(path: str) -> dict:
    proc = subprocess.run(
        ["gh", "api", path], capture_output=True, text=True, timeout=30, check=False
    )
    if proc.returncode != 0:
        raise RuntimeError(
            (proc.stderr.strip().splitlines() or [f"gh exited {proc.returncode}"])[-1]
        )
    data = json.loads(proc.stdout)
    if not isinstance(data, dict):
        raise RuntimeError(f"gh api {path}: unexpected JSON")
    return data


def read_permissions(
    gh: GhApi,
    path: str,
    pick: Callable[[dict], object],
    notes: list[str],
    warning: str,
) -> dict | None:
    """One gh API read; an unreadable layer is a WARN note (None), never a crash or a silent pass."""
    try:
        perms = pick(gh(path))
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        notes.append(f"WARN {LABEL}: {warning} ({type(exc).__name__}: {exc})")
        return None
    if not isinstance(perms, dict):
        notes.append(f"WARN {LABEL}: {warning} (no permissions in {path})")
        return None
    return perms


def run_live(
    config: Path, state: Path, gh: GhApi = gh_api, fetch: Fetch = http_status
) -> int:
    leases, errors = load_leases(config)
    # The live half also holds the tables to the static rule: a drifted non-reference lease fails here
    # even while its guest still carries a token and sidecar from an earlier mint.
    errors = errors or check_static(leases)
    if errors:
        sys.stderr.write("\n".join(errors) + "\n")
        return 1
    ref = leases.get(REFERENCE_LEASE) or {}
    perms = ref.get("permissions")
    declared: dict = perms if isinstance(perms, dict) else {}
    installation_id = str(ref.get("installation_id", ""))
    notes: list[str] = []
    installation = read_permissions(
        gh,
        f"/orgs/{ORG}/installations",
        lambda d: next(
            (
                i.get("permissions")
                for i in d.get("installations") or []
                if str(i.get("id")) == installation_id
            ),
            None,
        ),
        notes,
        "installation permissions unreadable; layers (a)-(c) need an org-owner gh login",
    )
    if installation is not None:
        app = read_permissions(
            gh,
            f"/apps/{APP_SLUG}",
            lambda d: d.get("permissions"),
            notes,
            "App permissions unreadable; layer (c) not checked",
        )
        errors += check_layers(declared, installation, app, installation_id)
    guest_errors, passed = check_guests(state, declared, fetch)
    errors += guest_errors
    for note in notes:
        sys.stdout.write(note + "\n")
    if errors:
        sys.stderr.write("\n".join(errors) + "\n")
        return 1
    guests = (
        f"{len(passed)} registered guest(s) mint and read with their own tokens"
        if passed
        else "no registered guests here"
    )
    layers = (
        "lease tables agree; installation and App NOT verified (see WARN)"
        if notes
        else "lease tables, installation and App agree"
    )
    sys.stdout.write(f"{LABEL}: {layers}; {guests}\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser(
        "static", help="offline: every lease table agrees (mise doctor project)"
    )
    live = sub.add_parser(
        "live", help="online: tables, installation, App and guest mints agree"
    )
    live.add_argument(
        "--config",
        type=Path,
        help=f"agents.toml to check (default: <repo>/{CONFIG_REL})",
    )
    live.add_argument(
        "--state", type=Path, default=Path.home() / ".local/state/agent-secrets"
    )
    args = parser.parse_args(argv)
    if args.cmd == "static":
        leases, errors = load_leases(Path.cwd() / CONFIG_REL)
        errors = errors or check_static(leases)
        if not errors:
            errors = check_projects(leases, Path.cwd() / PROJECTS_REL)
        if errors:
            sys.stderr.write("\n".join(errors) + "\n")
            return 1
        minimum = ", ".join(f"{scope} {level}" for scope, level in REQUIRED.items())
        sys.stdout.write(
            f"{LABEL}: all registered projects covered, {len(leases)} guest leases "
            f"grant the same permissions, including {minimum}\n"
        )
        return 0
    config = args.config or Path(__file__).resolve().parents[2] / CONFIG_REL
    return run_live(config, args.state)


if __name__ == "__main__":
    raise SystemExit(main())
