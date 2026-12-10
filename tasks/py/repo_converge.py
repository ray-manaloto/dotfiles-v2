"""Repository-settings convergence over `gh api`: `repo:converge`.

Reads the desired end state from unix/home/.config/mise/assets/repo-settings.json
(schemas/repo_settings.schema.json), reads live state per repo, prints a plan
(dry-run is the default), and writes ONLY `safe`-class entries when --apply is
given. Owner / org / ruleset / follow-up entries are reported, never written:
--rulesets prints their explicit plan but still writes nothing (ruleset
redesign, strict checks, Actions pinning, CODEOWNERS requirement and merge
queue are owner-held; see docs/repo-settings-checklist.md).

Run via the `repo:converge` mise task (`uv run … python -B
tasks/py/repo_converge.py [--dry-run|--apply] [--repo KEY ...] [--rulesets]
[--json] [--asset PATH]`). The gh runner is injectable so tests
drive drift / no-drift / apply / partial-permission fixtures without network.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ASSET = REPO_ROOT / "unix/home/.config/mise/assets/repo-settings.json"
NS = 1_000_000_000

# Closed safe-write set: setting id -> live-read kind. Anything else is never
# written by this task, whatever the asset says.
SAFE_SETTINGS = {
    "secret_scanning": "security_analysis",
    "secret_scanning_push_protection": "security_analysis",
    "secret_scanning_validity_checks": "security_analysis",
    "secret_scanning_non_provider_patterns": "security_analysis",
    "dependabot_security_updates": "automated_security_fixes",
    "dependabot_alerts": "vulnerability_alerts",
    "private_vulnerability_reporting": "private_vulnerability_reporting",
    "delete_branch_on_merge": "repo_field",
    "allow_update_branch": "repo_field",
    "topics": "topics",
}
APPLY_CLASSES = {"safe", "owner", "ruleset", "follow-up"}
SCOPES = {"repo", "org", "owner"}
VISIBILITIES = {"any", "public", "private"}
REPO_VISIBILITIES = {"public", "private"}
PROFILES = {"A", "B", "C"}
RISKS = {"low", "medium", "high"}
REPO_KEY = re.compile(r"[a-z0-9][a-z0-9-]*")
# Repo-object fields we can report drift for without ever writing (owner class).
READABLE_REPO_FIELDS = {
    "allow_auto_merge": ["allow_auto_merge"],
    "has_wiki": ["has_wiki"],
    "has_projects": ["has_projects"],
    "merge_methods": [
        "allow_merge_commit",
        "allow_squash_merge",
        "allow_rebase_merge",
    ],
}


class Refused(Exception):
    """The asset or arguments ask for something this task will not do."""


class GhError(Exception):
    """A gh read/write failed for one repo+setting (recorded, run continues)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class Runner(Protocol):
    def run(self, argv: list[str], input_text: str | None = None) -> Any: ...


class RealRunner:
    """gh resolved from PATH (the mise-pinned binary under `mise run`)."""

    def __init__(self, gh: str | None = None) -> None:
        self.gh = gh or shutil.which("gh") or "gh"

    def run(self, argv: list[str], input_text: str | None = None) -> Any:
        argv = [self.gh if i == 0 else a for i, a in enumerate(argv)]
        argv[0] = self.gh
        return subprocess.run(
            argv,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=120,
            stdin=None if input_text is not None else subprocess.DEVNULL,
        )


def stamp(ns: int) -> str:
    seconds, fraction = divmod(ns, NS)
    moment = datetime.fromtimestamp(seconds, tz=UTC).astimezone()
    return f"{moment:%Y%m%dT%H%M%S}.{fraction:09d}{moment:%z}"


def _validate_asset_with_generated_model(data: dict[str, Any]) -> None:
    """Validate against schemas/repo_settings.schema.json's generated model.

    Best-effort import (standalone python3 has no venv deps); the manual
    closed-enum/name checks in load_asset always run, so a malformed asset
    is a named Refused either way, never a bare KeyError.
    """
    lib = REPO_ROOT / "unix/home/.config/mise/lib"
    if str(lib) not in sys.path:
        with contextlib.suppress(ValueError):
            sys.path.insert(0, str(lib))
    try:
        from dotfiles_py.generated.repo_settings_schema import RepoSettingsDocument
    except Exception:
        return
    try:
        RepoSettingsDocument.model_validate(data)
    except Exception as exc:  # pydantic ValidationError, named in the message
        raise Refused(
            f"repo-settings asset fails repo_settings.schema.json: {exc}"
        ) from exc


def load_asset(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"cannot read repo-settings asset {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("owner") != "ray-manaloto":
        raise Refused("repo-settings asset must be an object owned by ray-manaloto")
    owner = data["owner"]
    repos = data.get("repositories")
    entries = data.get("entries")
    if not isinstance(repos, list) or not repos or not isinstance(entries, list):
        raise Refused("repo-settings asset needs non-empty repositories and entries")
    keys: set[str] = set()
    for idx, repo in enumerate(repos):
        where = f"repositories[{idx}]"
        if not isinstance(repo, dict):
            raise Refused(f"{where}: not an object")
        for field in ("key", "name", "visibility", "profile"):
            if field not in repo:
                raise Refused(
                    f"{where} (key={repo.get('key')!r}): missing field {field!r}"
                )
        key = repo["key"]
        if not isinstance(key, str) or not REPO_KEY.fullmatch(key):
            raise Refused(f"{where}: malformed repo key {key!r}")
        if key in keys:
            raise Refused(f"{where}: duplicate repo key {key!r}")
        keys.add(key)
        if repo["visibility"] not in REPO_VISIBILITIES:
            raise Refused(
                f"{where} ({key}): visibility must be one of "
                f"{sorted(REPO_VISIBILITIES)}, got {repo['visibility']!r}"
            )
        if repo["profile"] not in PROFILES:
            raise Refused(
                f"{where} ({key}): profile must be one of {sorted(PROFILES)}, "
                f"got {repo['profile']!r}"
            )
        # Wrong-repo guard (fail closed): name is used verbatim in API paths,
        # so it must be exactly "<owner>/<key>" — single segment, under the
        # asset owner, and consistent with the same source list's key. A typo
        # or a copied other-org entry refuses the batch, naming the entry.
        name = repo["name"]
        expected = f"{owner}/{key}"
        if not isinstance(name, str) or name != expected:
            raise Refused(
                f"{where} ({key}): repository name {name!r} must be exactly "
                f"{expected!r} (owner/key from this asset's source list); "
                "refusing to read or write outside it"
            )
    for idx, entry in enumerate(entries):
        where = f"entries[{idx}]"
        if not isinstance(entry, dict):
            raise Refused(f"{where}: not an object")
        entry_id = entry.get("id", where)
        needed = {
            "id",
            "setting",
            "api",
            "value",
            "scope_note",
            "applies_to",
            "risk",
            "apply_class",
            "source",
        }
        if not needed <= set(entry):
            raise Refused(
                f"entry {entry_id!r} missing fields: {sorted(needed - set(entry))}"
            )
        where = f"entry {entry_id!r}"
        if entry["apply_class"] not in APPLY_CLASSES:
            raise Refused(
                f"{where}: unknown apply_class {entry['apply_class']!r} "
                f"(allowed: {sorted(APPLY_CLASSES)}); refusing to guess"
            )
        if entry["risk"] not in RISKS:
            raise Refused(
                f"{where}: unknown risk {entry['risk']!r} (allowed: {sorted(RISKS)})"
            )
        applies = entry["applies_to"]
        if not isinstance(applies, dict) or not {
            "scope",
            "visibility",
            "repo_keys",
        } <= set(applies):
            raise Refused(f"{where}: applies_to needs scope, visibility and repo_keys")
        if applies["scope"] not in SCOPES:
            raise Refused(
                f"{where}: unknown scope {applies['scope']!r} (allowed: {sorted(SCOPES)})"
            )
        if applies["visibility"] not in VISIBILITIES:
            raise Refused(
                f"{where}: unknown visibility {applies['visibility']!r} "
                f"(allowed: {sorted(VISIBILITIES)})"
            )
        if not isinstance(applies["repo_keys"], list):
            raise Refused(f"{where}: applies_to.repo_keys must be a list")
        if entry["apply_class"] == "safe" and entry["setting"] not in SAFE_SETTINGS:
            raise Refused(
                f"{where}: safe apply_class but setting "
                f"{entry['setting']!r} is not in the closed safe set {sorted(SAFE_SETTINGS)}"
            )
        for key in applies["repo_keys"]:
            if key not in keys:
                raise Refused(f"{where} names unknown repo key {key!r}")
    _validate_asset_with_generated_model(data)
    return data


def _matches(entry: dict[str, Any], repo: dict[str, Any]) -> bool:
    applies = entry["applies_to"]
    keys = applies.get("repo_keys") or []
    if keys and repo["key"] not in keys:
        return False
    vis = applies.get("visibility", "any")
    return vis == "any" or vis == repo["visibility"]


def _visibility_skip(entry: dict[str, Any], repo: dict[str, Any]) -> bool:
    applies = entry["applies_to"]
    keys = applies.get("repo_keys") or []
    if keys and repo["key"] not in keys:
        return False
    vis = applies.get("visibility", "any")
    return vis != "any" and vis != repo["visibility"]


class GhClient:
    """Thin gh-api reader/writer; one cached GET /repos/{name} per repo."""

    def __init__(self, runner: Runner) -> None:
        self.runner = runner
        self._repo_cache: dict[str, dict[str, Any]] = {}

    def _call(self, argv: list[str], input_text: str | None = None) -> Any:
        return self.runner.run(argv, input_text=input_text)

    def repo(self, name: str) -> dict[str, Any]:
        if name not in self._repo_cache:
            result = self._call(["gh", "api", f"repos/{name}"])
            if result.returncode != 0:
                raise GhError(f"GET repos/{name} failed: {_err_text(result)}")
            try:
                self._repo_cache[name] = json.loads(result.stdout or "{}")
            except ValueError as exc:
                raise GhError(f"GET repos/{name} returned invalid JSON: {exc}") from exc
        return self._repo_cache[name]

    def invalidate(self, name: str) -> None:
        self._repo_cache.pop(name, None)

    def topics(self, name: str) -> list[str]:
        result = self._call(["gh", "api", f"repos/{name}/topics"])
        if result.returncode != 0:
            raise GhError(f"GET repos/{name}/topics failed: {_err_text(result)}")
        try:
            data = json.loads(result.stdout or "{}")
        except ValueError as exc:
            raise GhError(
                f"GET repos/{name}/topics returned invalid JSON: {exc}"
            ) from exc
        return list(data.get("names") or [])

    def endpoint_json(self, name: str, suffix: str) -> dict[str, Any]:
        result = self._call(["gh", "api", f"repos/{name}/{suffix}"])
        if result.returncode != 0:
            raise GhError(f"GET repos/{name}/{suffix} failed: {_err_text(result)}")
        if not (result.stdout or "").strip():
            # Fail closed: these endpoints always return JSON on success, so an
            # empty 200 body is "could not decide", never enabled:true. (Only
            # /vulnerability-alerts has 204-empty semantics — see alerts_state.)
            raise GhError(
                f"GET repos/{name}/{suffix} returned an empty body; "
                "could not decide live state"
            )
        try:
            return json.loads(result.stdout)
        except ValueError as exc:
            raise GhError(f"GET repos/{name}/{suffix} invalid JSON: {exc}") from exc

    def alerts_state(self, name: str) -> dict[str, bool]:
        """Dependabot alerts: 204 = enabled, documented 404 = disabled (a value).

        A 404 here means the feature is off (fresh repo / never enabled), so
        --apply can send the enabling PUT. Any other failure (403, 5xx) stays
        an error row — it must not be read as permission to write.
        """
        result = self._call(["gh", "api", f"repos/{name}/vulnerability-alerts"])
        if result.returncode == 0:
            return {"enabled": True}
        text = f"{result.stderr or ''} {result.stdout or ''}"
        if "404" in text:
            return {"enabled": False}
        raise GhError(
            f"GET repos/{name}/vulnerability-alerts failed: {_err_text(result)}"
        )

    def write_safe(self, name: str, setting: str, desired: Any) -> None:
        kind = SAFE_SETTINGS[setting]
        if kind == "security_analysis":
            argv = [
                "gh",
                "api",
                "-X",
                "PATCH",
                f"repos/{name}",
                "-f",
                f"security_and_analysis[{setting}][status]=enabled",
            ]
        elif kind == "automated_security_fixes":
            argv = ["gh", "api", "-X", "PUT", f"repos/{name}/automated-security-fixes"]
        elif kind == "vulnerability_alerts":
            argv = ["gh", "api", "-X", "PUT", f"repos/{name}/vulnerability-alerts"]
        elif kind == "private_vulnerability_reporting":
            argv = [
                "gh",
                "api",
                "-X",
                "PUT",
                f"repos/{name}/private-vulnerability-reporting",
            ]
        elif kind == "repo_field":
            value = "true" if desired else "false"
            argv = [
                "gh",
                "api",
                "-X",
                "PATCH",
                f"repos/{name}",
                "-F",
                f"{setting}={value}",
            ]
        elif kind == "topics":
            argv = ["gh", "api", "-X", "PUT", f"repos/{name}/topics", "--input", "-"]
            result = self._call(argv, input_text=json.dumps({"names": list(desired)}))
            if result.returncode != 0:
                raise GhError(f"PUT repos/{name}/topics failed: {_err_text(result)}")
            return
        else:  # pragma: no cover - closed set above
            raise Refused(f"unhandled safe setting kind {kind!r}")
        result = self._call(argv)
        if result.returncode != 0:
            raise GhError(
                f"{' '.join(argv[1:4])} for {name} failed: {_err_text(result)}"
            )


def _err_text(result: Any) -> str:
    text = (
        (getattr(result, "stderr", "") or "") + (getattr(result, "stdout", "") or "")
    ).strip()
    return text.splitlines()[0][:300] if text else f"exit {result.returncode}"


def _read_current(client: GhClient, repo: dict[str, Any], entry: dict[str, Any]) -> Any:
    """Live value for safe + readable-owner settings; None for the rest."""
    setting = entry["setting"]
    name = repo["name"]
    if setting in SAFE_SETTINGS:
        kind = SAFE_SETTINGS[setting]
        if kind == "security_analysis":
            analysis = client.repo(name).get("security_and_analysis") or {}
            sub = analysis.get(setting) or {}
            return {"status": sub.get("status")}
        if kind == "automated_security_fixes":
            data = client.endpoint_json(name, "automated-security-fixes")
            return {"enabled": bool(data.get("enabled"))}
        if kind == "vulnerability_alerts":
            return client.alerts_state(name)
        if kind == "private_vulnerability_reporting":
            data = client.endpoint_json(name, "private-vulnerability-reporting")
            return {"enabled": bool(data.get("enabled"))}
        if kind == "repo_field":
            return client.repo(name).get(setting)
        if kind == "topics":
            return client.topics(name)
    if setting in READABLE_REPO_FIELDS:
        data = client.repo(name)
        fields = READABLE_REPO_FIELDS[setting]
        if len(fields) == 1:
            return data.get(fields[0])
        return {field: data.get(field) for field in fields}
    return None


def _in_sync(desired: Any, current: Any, setting: str) -> bool:
    if setting == "topics":
        return sorted(current or []) == sorted(desired or [])
    return desired == current


def _result(
    repo_key: str, entry: dict[str, Any], status: str, current: Any, message: str
) -> dict[str, Any]:
    return {
        "repo": repo_key,
        "setting": entry["setting"],
        "apply_class": entry["apply_class"],
        "status": status,
        "desired": entry["value"],
        "current": current,
        "message": message,
    }


def converge(
    asset: dict[str, Any],
    client: GhClient,
    *,
    apply: bool,
    repo_filter: list[str] | None,
    rulesets: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    wanted = set(repo_filter or [])
    repos = [r for r in asset["repositories"] if not wanted or r["key"] in wanted]

    def record_error(repo_key: str, entry: dict[str, Any], exc: GhError) -> None:
        errors.append(
            {
                "code": "ERR_SUBPROCESS_FAILED",
                "message": f"{repo_key} {entry['setting']}: {exc.message}",
                "detail": {"repo": repo_key, "setting": entry["setting"]},
            }
        )

    for entry in asset["entries"]:
        scope = entry["applies_to"]["scope"]
        if scope in ("org", "owner"):
            if wanted:
                continue
            plan_note = entry["api"] if rulesets else ""
            results.append(
                _result(
                    "org",
                    entry,
                    "skipped-org",
                    None,
                    f"org/owner-held, never written by this task. {plan_note}".strip(),
                )
            )
            continue
        for repo in repos:
            if _visibility_skip(entry, repo):
                results.append(
                    _result(
                        repo["key"],
                        entry,
                        "skipped-visibility",
                        None,
                        f"applies to {entry['applies_to']['visibility']} repos only; "
                        f"{repo['key']} is {repo['visibility']}",
                    )
                )
                continue
            if not _matches(entry, repo):
                continue
            apply_class = entry["apply_class"]
            if apply_class in ("ruleset", "follow-up"):
                status = (
                    "skipped-ruleset"
                    if apply_class == "ruleset"
                    else "skipped-follow-up"
                )
                note = (
                    f"explicit ruleset plan (never written here): {entry['api']}"
                    if status == "skipped-ruleset" and rulesets
                    else entry.get("scope_note", "")
                )
                results.append(_result(repo["key"], entry, status, None, note))
                continue
            try:
                current = _read_current(client, repo, entry)
            except GhError as exc:
                record_error(repo["key"], entry, exc)
                results.append(_result(repo["key"], entry, "error", None, exc.message))
                continue
            if current is None and entry["setting"] not in SAFE_SETTINGS:
                results.append(
                    _result(
                        repo["key"],
                        entry,
                        "skipped-owner",
                        None,
                        entry.get("scope_note", ""),
                    )
                )
                continue
            in_sync = _in_sync(entry["value"], current, entry["setting"])
            if apply_class == "owner":
                note = (
                    "in-sync (owner-held, not written)"
                    if in_sync
                    else "drift (owner-held, not written)"
                )
                results.append(
                    _result(repo["key"], entry, "skipped-owner", current, note)
                )
                continue
            # safe class
            if in_sync:
                results.append(_result(repo["key"], entry, "in-sync", current, ""))
            elif not apply:
                results.append(
                    _result(
                        repo["key"],
                        entry,
                        "drift",
                        current,
                        "desired value differs (dry-run)",
                    )
                )
            else:
                try:
                    client.write_safe(repo["name"], entry["setting"], entry["value"])
                    # Verify-after-write: some PATCHes return 200 without taking
                    # effect (live-verified 2026-12-08 for secret-scanning
                    # subfields); a still-drifting value is a failure, not applied.
                    client.invalidate(repo["name"])
                    verified = _read_current(client, repo, entry)
                except GhError as exc:
                    record_error(repo["key"], entry, exc)
                    results.append(
                        _result(
                            repo["key"], entry, "apply-failed", current, exc.message
                        )
                    )
                else:
                    if _in_sync(entry["value"], verified, entry["setting"]):
                        results.append(
                            _result(
                                repo["key"],
                                entry,
                                "applied",
                                verified,
                                "safe write verified live",
                            )
                        )
                    else:
                        message = (
                            f"write accepted but live value is still "
                            f"{json.dumps(verified, sort_keys=True)} "
                            f"(desired {json.dumps(entry['value'], sort_keys=True)}); "
                            "setting is not effective via this API as documented"
                        )
                        record_error(repo["key"], entry, GhError(message))
                        results.append(
                            _result(
                                repo["key"], entry, "apply-failed", verified, message
                            )
                        )
    return results, errors


def _validate_with_generated_model(payload: dict[str, Any]) -> None:
    """Validate against the generated model when importable (best-effort)."""
    lib = REPO_ROOT / "unix/home/.config/mise/lib"
    if str(lib) not in sys.path:
        with contextlib.suppress(ValueError):
            sys.path.insert(0, str(lib))
    try:
        from dotfiles_py.generated.repo_converge_schema import RepoConvergeResponse
    except Exception:
        return
    RepoConvergeResponse.model_validate(payload)


def build_payload(
    asset: dict[str, Any],
    client: GhClient,
    *,
    apply: bool,
    repo_filter: Any,
    rulesets: bool,
) -> dict[str, Any]:
    results, errors = converge(
        asset, client, apply=apply, repo_filter=repo_filter, rulesets=rulesets
    )
    failed = any(r["status"] in ("error", "apply-failed") for r in results)
    if failed:
        code = "RET_PARTIAL"
    elif apply:
        code = "RET_OK"
    else:
        code = "RET_DRY_RUN"
    ns = time.time_ns()
    payload: dict[str, Any] = {
        "timestamp": stamp(ns),
        "timestamp_unix_ns": ns,
        "mode": "apply" if apply else "dry-run",
        "rulesets_planned": bool(rulesets),
        "results": results,
        "errors": errors,
        "returns": [{"code": code, "message": None, "detail": None}],
    }
    _validate_with_generated_model(payload)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--dry-run", action="store_true", help="default: print plan, write nothing"
    )
    group.add_argument(
        "--apply", action="store_true", help="write safe-class entries only"
    )
    parser.add_argument(
        "--repo", action="append", default=[], help="repo key filter (repeatable)"
    )
    parser.add_argument(
        "--rulesets",
        action="store_true",
        help="print explicit ruleset plan; never writes rulesets",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit schema-valid JSON (repo_converge.schema.json)",
    )
    parser.add_argument(
        "--asset", default=str(DEFAULT_ASSET), help="path to repo-settings.json"
    )
    args = parser.parse_args(argv)

    repo_filter: list[str] = []
    for chunk in args.repo:
        repo_filter.extend(p.strip() for p in chunk.split(",") if p.strip())

    try:
        asset = load_asset(Path(args.asset))
        if repo_filter:
            known = {r["key"] for r in asset["repositories"]}
            unknown = [k for k in repo_filter if k not in known]
            if unknown:
                raise Refused(
                    f"unknown --repo key(s): {', '.join(unknown)} (known: {', '.join(sorted(known))})"
                )
        payload = build_payload(
            asset,
            GhClient(RealRunner()),
            apply=bool(args.apply),
            repo_filter=repo_filter,
            rulesets=bool(args.rulesets),
        )
    except Refused as exc:
        sys.stderr.write(f"repo:converge: refused: {exc}\n")
        return 2

    if args.json:
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    else:
        for item in payload["results"]:
            sys.stdout.write(
                f"{item['repo']}\t{item['setting']}\t{item['status']}\t"
                f"current={json.dumps(item['current'], sort_keys=True)}\t"
                f"desired={json.dumps(item['desired'], sort_keys=True)}\n"
            )
        counts: dict[str, int] = {}
        for item in payload["results"]:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
        sys.stdout.write(
            "summary " + ", ".join(f"{k}={counts[k]}" for k in sorted(counts)) + "\n"
        )
        for err in payload["errors"]:
            sys.stdout.write(f"error {err['message']}\n")
    return 1 if payload["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
