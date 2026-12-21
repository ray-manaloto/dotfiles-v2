"""Declarative user-scope harness plugins and existing reviewer integration checks.

Stdlib only. The manifest (assets/reviewer-plugins.json) is the single source of truth for:
  sync   - idempotently add marketplaces / install plugins via each harness CLI (user scope),
           and apply the Repowise rewrite guard.
  check  - report drift: missing plugins, Claude plugin MCPs not Connected, unguarded repos.
  guard  - ensure every Repowise-indexed repo turns off the auto-approved Bash rewrite hook.

OpenCode entries live directly in ~/.config/opencode/opencode.json (a managed dotfile); the
manifest lists them for repo and live checks.
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.request
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

MISE_DIR = Path(__file__).resolve().parent.parent
MANIFEST = MISE_DIR / "assets" / "reviewer-plugins.json"
# Codex remote marketplaces: usable on every host, never listed by `marketplace list`.
CODEX_REMOTE_MARKETPLACES = ("openai-curated-remote",)
# A Codex marketplace source may end in `@<40-hex commit>`; Codex stores it as `ref` in config.toml.
COMMIT_REF = re.compile(r"[0-9a-f]{40}")
# A pinned re-add clones the marketplace repo at that commit (repowise took ~97 s on 2026-11-30).
MARKETPLACE_ADD_TIMEOUT_S = 900
# Claude's own git timeout for a marketplace clone (default 120 s). Clones that run side by side share the link, so
# a slow one (repowise took 95 s alone) passed 120 s in a concurrent sync (#1212): give it the same bound as ours.
CLAUDE_GIT_TIMEOUT_ENV = "CLAUDE_CODE_PLUGIN_GIT_TIMEOUT_MS"
# `_run` reports a timed-out CLI with this rc (GNU timeout's convention), never a generic 1.
TIMEOUT_RC = 124
# Why a remote Codex catalog could not be read: a missing ChatGPT sign-in, or a read that timed out.
# Codex 0.174 keeps the ~120 MB remote catalog for 3 h, then `plugin list` re-downloads all of it
# before answering; on a slow link (the Tart VM, ~230 KB/s) that can outlast the bound, and a killed
# read writes nothing, so a retry restarts the whole download from zero (G13).
SIGNIN, UNREACHABLE = "signin", "unreachable"
# Codex's own HTTP client error when the catalog host cannot be reached or stops answering (its
# ~30 s request timeout, DNS, refused connection): seen on the VM behind an unresponsive link.
CODEX_TRANSPORT_ERROR = "error sending request for url"
# An advisory check line: reported, never a failure.
DEGRADED = "DEGRADED: "
# Bound on one remote catalog read. A stale-cache refetch took 137-149 s on 2026-12-04 (VM, host);
# the env override exists so an operator or a live proof can exercise the degraded path on demand.
REMOTE_LIST_TIMEOUT_ENV = "DOTFILES_CODEX_REMOTE_LIST_TIMEOUT_S"
REMOTE_LIST_TIMEOUT_S = 180
# An override above a day is a typo, and subprocess rejects timeouts near 10**12 s (OverflowError).
REMOTE_LIST_TIMEOUT_MAX_S = 86400


def remote_list_timeout() -> int:
    raw = os.environ.get(REMOTE_LIST_TIMEOUT_ENV, "")
    if not (raw.isascii() and raw.isdigit()):
        return REMOTE_LIST_TIMEOUT_S
    try:
        value = int(raw)
    except ValueError:  # beyond Python's int-from-str digit limit
        return REMOTE_LIST_TIMEOUT_S
    return value if 0 < value <= REMOTE_LIST_TIMEOUT_MAX_S else REMOTE_LIST_TIMEOUT_S


def split_ref(source: str) -> tuple[str, str]:
    """`owner/repo@<sha>` -> (`owner/repo`, sha); a source without a commit ref -> (source, "")."""
    base, sep, ref = source.rpartition("@")
    return (base, ref) if sep and COMMIT_REF.fullmatch(ref) else (source, "")


def repo_key(source: str) -> str:
    """Normalize `owner/repo`, an https or ssh GitHub URL, to `owner/repo` (lowercase, no .git)."""
    s = source.strip().rstrip("/").lower().removesuffix(".git")
    for prefix in ("https://github.com/", "git@github.com:"):
        s = s.removeprefix(prefix)
    return s


def codex_marketplace_refs(home: Path) -> dict[str, tuple[str, str]] | None:
    """Live (raw source, ref) per Codex marketplace (ref "" when unpinned); None when config.toml
    is unreadable. Compare with `repo_key(source)` so a fork at the same commit still counts as
    drift; keep the raw source so a rollback restores the exact transport (https or ssh).

    `codex plugin marketplace list --json` omits the ref, so read config.toml directly. Like the
    codex binary, `$CODEX_HOME` wins over `home / ".codex"`.
    """
    codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    try:
        live = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):  # fmt: skip
        return None
    mps = live.get("marketplaces")
    if not isinstance(mps, dict):
        return {}
    return {
        str(name): (str(spec.get("source") or ""), str(spec.get("ref") or ""))
        for name, spec in mps.items()
        if isinstance(spec, dict)
    }


GUARD_LINE = "Disables the auto-approved Bash rewrite (dotfiles-v2 repowise guard)."
GUARD_YAML = f"# {GUARD_LINE}\ndistill:\n  commands:\n    enabled: false\n"


def load_manifest(path: Path = MANIFEST) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


PLATFORMS = {
    "os": {"macos", "linux"},
    "arch": {"amd64", "arm64"},
    "env": {"host", "vm", "container"},
}


def gate_errors(spec: dict) -> list[str]:
    """Reject unknown gated items, dimensions, and values before syncing."""
    gates = spec.get("platforms", {})
    if not isinstance(gates, dict):
        return ["platforms must map declared plugin IDs to platform selectors"]
    errors = []
    for name, gate in gates.items():
        if (
            name not in spec.get("plugins", ())
            or not isinstance(gate, dict)
            or not gate
        ):
            errors.append(f"invalid platform gate for {name}")
            continue
        for key, values in gate.items():
            if (
                key not in PLATFORMS
                or not isinstance(values, list)
                or not values
                or any(
                    not isinstance(v, str) or v not in PLATFORMS[key] for v in values
                )
            ):
                errors.append(f"invalid {key} selector for {name}")
    return errors


def _platform(home: Path) -> dict[str, str]:
    system = {"darwin": "macos", "linux": "linux"}.get(sys.platform, sys.platform)
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)
    env = "host"
    # Docker runs in this repo set the lowercase container variable.
    in_container = os.environ.get("container") == "docker"  # noqa: SIM112
    if in_container or Path("/.dockerenv").is_file():
        env = "container"
    elif (home / ".config/dotfiles-v2/vm-env.sh").is_file():
        env = "vm"
    return {"os": system, "arch": arch, "env": env}


def _applies(spec: dict, name: str, host: dict[str, str]) -> bool:
    return all(
        host[key] in values
        for key, values in spec.get("platforms", {}).get(name, {}).items()
    )


def _oc_row_matches(name: str, toks: list[str]) -> bool:
    """One `opencode plugin list` row (ID VERSION SOURCE) vs a declared spec.

    The SOURCE column is authoritative for package identity: the ID column
    is opencode's display id (e.g. ``graphify.opencode`` for the
    ``graphify-opencode`` package) and must never satisfy a declaration on
    its own, or a foreign source at the same version would pass.

    - Pinned ``base@ver`` (an ``@`` after the first character, so a scoped
      ``@scope/pkg@1.0.0`` splits at the last ``@``): the VERSION column
      must equal ``ver`` AND SOURCE must be exactly ``base@ver`` or the
      bare ``base`` (an unversioned source column, version carried by the
      VERSION column). A stale cached row therefore cannot pass a pin.
    - Unpinned ``base``: SOURCE must be ``base`` or ``base@<any version>``.

    A row only counts as a listing row with >= 3 columns and a
    version-like second column (digit-led or ``local``), which keeps
    warning and header text from matching.
    """
    if len(toks) < 3 or not (toks[1][0].isdigit() or toks[1] == "local"):
        return False
    if "@" in name[1:]:
        base, _, ver = name.rpartition("@")
        return toks[1] == ver and toks[-1] in (name, base)
    return toks[-1] == name or toks[-1].startswith(name + "@")


def _marketplaces(spec: dict, host: dict[str, str]) -> dict[str, str]:
    """Gate a marketplace when every declared plugin using it is gated out."""
    marketplaces = {}
    for name, source in spec.get("marketplaces", {}).items():
        ids = [pid for pid in spec.get("plugins", []) if pid.partition("@")[2] == name]
        if not ids or any(_applies(spec, pid, host) for pid in ids):
            marketplaces[name] = source
    return marketplaces


def _run_checked(
    argv: list[str], timeout: int = 180, env: dict[str, str] | None = None
) -> tuple[int, str, bool]:
    """(rc, output, timed_out). `timed_out` is True only when WE killed the child (TimeoutExpired); a CLI
    that exits 124 by itself is an ordinary failure."""
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env={**os.environ, **env} if env else None,
        )
    except subprocess.TimeoutExpired as exc:
        return TIMEOUT_RC, str(exc), True
    except OSError as exc:
        return 1, str(exc), False
    if proc.returncode != 0:
        return proc.returncode, (proc.stderr or proc.stdout).strip(), False
    return proc.returncode, proc.stdout, False


def _run(
    argv: list[str], timeout: int = 180, env: dict[str, str] | None = None
) -> tuple[int, str]:
    rc, out, _ = _run_checked(argv, timeout=timeout, env=env)
    return rc, out


FAIL = "FAIL: "


def _result(label: str, rc: int, out: str) -> str:
    """One sync log line. Any non-zero rc (incl. negative: killed by a signal) is prefixed FAIL."""
    if rc == 0:
        return f"{label}: rc=0"
    tail = out.strip().splitlines()[-1][:200] if out.strip() else ""
    return f"{FAIL}{label}: rc={rc} {tail}".rstrip()


RETRY_DELAY_S = 10.0


def _head(out: str, lines: int = 3) -> str:
    """The first lines of a CLI's error output, joined on one line and bounded."""
    return " | ".join(
        ln.strip() for ln in out.strip().splitlines()[:lines] if ln.strip()
    )[:400]


def _run_retried(
    label: str,
    argv: list[str],
    timeout: int = 180,
    env: dict[str, str] | None = None,
    retry_if: Callable[[str], bool] = lambda _out: True,
) -> tuple[int, str, str]:
    """Run an add or install; a failure gets one bounded retry (#1212: a clone that failed under a busy
    network). Returns (rc, output, line): the log line names each failed attempt's rc, elapsed seconds and
    the first lines of its error output, so a failure is diagnosable from the log alone."""
    attempts: list[str] = []
    for n in (1, 2):
        start = time.monotonic()
        kwargs: dict[str, Any] = {}
        if timeout != 180:
            kwargs["timeout"] = timeout
        if env:
            kwargs["env"] = env
        rc, out = _run(argv, **kwargs)
        took = time.monotonic() - start
        if rc == 0:
            break
        attempts.append(f"attempt {n}: rc={rc} after {took:.1f}s: {_head(out)}")
        # A timed-out attempt is not retried: a second full timeout would double a hung clone's cost.
        if n == 2 or rc == TIMEOUT_RC or not retry_if(out):
            break
        time.sleep(RETRY_DELAY_S)
    if rc == 0:
        line = f"{label}: rc=0" + (f" (retried; {attempts[0]})" if attempts else "")
    else:
        line = f"{FAIL}{label}: rc={rc}; " + "; ".join(attempts)
    return rc, out, line


def sync_failed(log: list[str]) -> bool:
    return any(ln.startswith((FAIL, "MANUAL")) for ln in log)


class StateError(Exception):
    """A harness CLI state read failed. Never read it as "nothing installed"."""

    def __init__(
        self,
        message: str,
        auth_required: bool | None = None,
        *,
        timed_out: bool = False,
        transport_error: bool = False,
    ) -> None:
        super().__init__(message)
        self.timed_out = timed_out
        self.transport_error = transport_error
        # Classified from the full CLI output by the raiser, not the truncated excerpt in `message`.
        self.auth_required = (
            "authentication required" in message
            if auth_required is None
            else auth_required
        )


def _json(argv: list[str], timeout: int = 180) -> object:
    rc, out, timed_out = _run_checked(argv, timeout=timeout)
    label = " ".join(Path(argv[0]).name.split() + argv[1:3])
    if rc != 0:
        raise StateError(
            f"{label} failed: rc={rc} {out.strip()[-160:]}".rstrip(),
            auth_required="authentication required" in out,
            timed_out=timed_out,
            transport_error=CODEX_TRANSPORT_ERROR in out,
        )
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        raise StateError(f"{label} returned invalid JSON: {exc}") from exc


def _parallel(jobs: list[Callable[[], object]]) -> list[object]:
    """Run independent jobs concurrently; results keep job order, exceptions are returned."""

    def guarded(job: Callable[[], object]) -> object:
        try:
            return job()
        except StateError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=max(1, len(jobs))) as pool:
        return list(pool.map(guarded, jobs))


def _bin(name: str, home: Path) -> str | None:
    if name == "claude":
        local = home / ".local" / "bin" / "claude"
        if os.access(local, os.X_OK):
            return str(local)
    path = shutil.which(name)
    if path and _dead_mise_shim(path, name):
        return None
    return path


def _dead_mise_shim(path: str, name: str) -> bool:
    """A mise shim whose tool is no longer installed (e.g. left by another mise config).

    Shims are symlinks to the mise binary. `mise which` resolves without auto-installing.
    """
    target = os.path.realpath(path)
    if os.path.basename(target) != "mise" or name == "mise":
        return False
    rc, _ = _run([target, "which", name], timeout=30)
    return rc != 0


# --- live state readers -------------------------------------------------------------------


def claude_state(claude: str) -> tuple[set[str], set[str]]:
    """(installed+enabled user plugin ids, marketplace names)."""
    rows, mps = _parallel(
        [
            lambda: _json([claude, "plugin", "list", "--json"]),
            lambda: _json([claude, "plugin", "marketplace", "list", "--json"]),
        ]
    )
    for part in (rows, mps):
        if isinstance(part, StateError):
            raise part
    if not isinstance(rows, list) or not isinstance(mps, list):
        raise StateError("claude plugin/marketplace list did not return a JSON array")
    for row, key in [(r, "id") for r in rows] + [(m, "name") for m in mps]:
        if not isinstance(row, dict) or not (
            isinstance(row.get(key), str) and row[key]
        ):
            raise StateError(f"claude plugin list has a row without a string {key}")
    plugins = {
        r["id"]
        for r in rows
        if r.get("enabled") is not False and r.get("scope") in (None, "user")
    }
    names = {m["name"] for m in mps}
    return plugins, names


def claude_mcp_status(claude: str, name: str) -> str | None:
    """Status text from `claude mcp get` (e.g. '✔ Connected'), or None if not registered."""
    rc, out = _run([claude, "mcp", "get", name], timeout=60)
    if rc != 0:
        return None
    m = re.search(r"^\s*Status:\s*(.+?)\s*$", out, re.M)
    return m.group(1) if m else ""


# Total time all MCP status retries in one check() may spend (doctor timeout is 420s).
MCP_RETRY_BUDGET_S = 60.0


def claude_mcp_status_settled(
    claude: str,
    name: str,
    attempts: int = 3,
    delay: float = 5.0,
    sleep: Callable[[float], None] | None = None,
    deadline: float | None = None,
) -> str | None:
    """Re-read a non-Connected status so a brief reconnect ("Needs authentication") never reads as a sign-in task.

    Retries stop at `deadline` (a `time.monotonic()` value) so slow lookups across several
    servers stay inside the doctor timeout.
    """
    sleep = sleep or time.sleep
    status = claude_mcp_status(claude, name)
    for _ in range(attempts - 1):
        # None/"" = unregistered or `claude mcp get` failed/timed out: not transient, and
        # retrying a hung CLI would blow the doctor timeout. Only a reported status is re-read.
        if not status or is_connected(status):
            break
        if deadline is not None and time.monotonic() + delay >= deadline:
            break
        sleep(delay)
        status = claude_mcp_status(claude, name)
    return status


def is_connected(status: str | None) -> bool:
    return bool(status) and re.fullmatch(r"(?:✔\s*)?Connected", str(status)) is not None


def codex_state(codex: str) -> tuple[set[str], set[str], dict[str, str]]:
    """(installed plugin ids, marketplace names, unreadable remote marketplace -> SIGNIN/UNREACHABLE)."""
    data = _json([codex, "plugin", "marketplace", "list", "--json"])
    mps = data.get("marketplaces") if isinstance(data, dict) else None
    if not isinstance(mps, list):
        raise StateError("codex marketplace list did not return an object with a list")
    names = {str(m.get("name")) for m in mps if isinstance(m, dict)}
    installed: set[str] = set()
    blocked: dict[str, str] = {}
    # Remote marketplaces are absent from `marketplace list`, and the unfiltered `plugin list` omits
    # the desktop app's openai-curated, so query each marketplace by name, remote ones included.
    # The per-marketplace reads are independent, so they run concurrently.
    market_names = sorted(names | set(CODEX_REMOTE_MARKETPLACES))
    reads = _parallel(
        [
            (
                lambda mp=mp: _json(
                    [codex, "plugin", "list", "-m", mp, "--json"],
                    timeout=(
                        remote_list_timeout()
                        if mp in CODEX_REMOTE_MARKETPLACES
                        else 180
                    ),
                )
            )
            for mp in market_names
        ]
    )
    for mp, data in zip(market_names, reads, strict=True):
        if isinstance(data, StateError):
            # The remote catalog needs a ChatGPT sign-in; an unauthenticated host (CI image build,
            # fresh container) legitimately has nothing installed from it. Any other failure stays fatal.
            if mp in CODEX_REMOTE_MARKETPLACES and data.auth_required:
                blocked[mp] = SIGNIN
                continue
            # A remote catalog read that timed out, or that Codex could not send, is a degraded
            # result, not a fatal one: the local marketplaces were read, and only the remote
            # plugins go unverified (G13).
            if mp in CODEX_REMOTE_MARKETPLACES and (
                data.timed_out or data.transport_error
            ):
                blocked[mp] = UNREACHABLE
                continue
            raise data
        if not isinstance(data, dict) or not isinstance(data.get("installed"), list):
            raise StateError("codex plugin list did not return an object with a list")
        for p in data.get("installed") or []:
            if (
                isinstance(p, dict)
                and p.get("installed") is not False
                and p.get("enabled") is not False
            ):
                installed.add(
                    str(
                        p.get("pluginId")
                        or f"{p.get('name')}@{p.get('marketplaceName')}"
                    )
                )
    return installed, names, blocked


def agy_archive_spec(target: object) -> tuple[str, str] | None:
    """(https url, sha256) for an agy plugin declared as an archive object, else None."""
    if not isinstance(target, dict):
        return None
    url, digest = target.get("archive"), target.get("sha256")
    if (
        isinstance(url, str)
        and url.startswith("https://")
        and isinstance(digest, str)
        and re.fullmatch(r"[0-9a-f]{64}", digest)
    ):
        return url, digest
    return None


def agy_target_errors(name: str, target: object) -> list[str]:
    """Manifest rule: a name@marketplace id only resolves while agy is signed in.

    A signed-out host (pc) answers `unknown marketplace`, so agy plugins are declared as a GitHub
    URL or as a sha256-pinned archive that sync downloads and installs from a local directory.
    """
    if isinstance(target, str):
        if target.startswith("https://github.com/"):
            return []
        return [
            f"agy plugin {name}: {target!r} must be a GitHub URL or an archive object"
        ]
    if agy_archive_spec(target) is None:
        return [f"agy plugin {name}: archive needs an https url and a 64-hex sha256"]
    return []


def agy_install_archive(
    agy: str, url: str, digest: str, workdir: Path
) -> tuple[int, str]:
    """Download `url`, verify its sha256, extract it safely and `agy plugin install <dir>`."""
    try:
        with urllib.request.urlopen(url, timeout=60) as resp:  # https only
            blob = resp.read()
    except Exception as exc:  # any failure must not abort the sync loop
        return 1, f"download failed: {exc}"
    if hashlib.sha256(blob).hexdigest() != digest:
        return 1, "sha256 mismatch"
    archive = workdir / "plugin.zip"
    dest = workdir / "plugin"
    try:
        archive.write_bytes(blob)
        with zipfile.ZipFile(archive) as zf:
            root = dest.resolve()
            for member in zf.namelist():
                if not (root / member).resolve().is_relative_to(root):
                    return 1, f"unsafe archive member {member!r}"
            zf.extractall(dest)
    except Exception as exc:  # corrupt/unsupported archives raise many types
        return 1, f"extract failed: {exc}"
    return _run([agy, "plugin", "install", str(dest)])


def agy_state(agy: str) -> set[str]:
    rows = _json([agy, "plugin", "list", "--json"])
    return {
        str(r.get("name"))
        for r in (rows if isinstance(rows, list) else [])
        if isinstance(r, dict) and r.get("enabled") is not False
    }


# --- repowise guard -----------------------------------------------------------------------


def repowise_repos(roots: list[Path]) -> list[Path]:
    """Repos (depth <= 3 under each root) that contain a .repowise/ index directory."""
    found: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for depth in ("*", "*/*", "*/*/*"):
            for d in root.glob(f"{depth}/.repowise"):
                if d.is_dir():
                    found.append(d.parent)
    return sorted(set(found))


# Runs inside repowise's own interpreter so the decision uses repowise's exact config reader
# (_load_commands_config: same YAML parsing and on/off flag semantics as the live hook).
_REPOWISE_HELPER = """
import json, pathlib, sys
import yaml
from repowise.cli.rewrite_hook import _load_commands_config
mode, repo, header = sys.argv[1], sys.argv[2], sys.argv[3]
if mode == "set":
    cfg = pathlib.Path(repo, ".repowise", "config.yaml")
    data = yaml.safe_load(cfg.read_text(encoding="utf-8")) if cfg.exists() else {}
    if data is None:
        data = {}
    if not isinstance(data, dict):
        sys.exit(3)
    distill = data.get("distill") if isinstance(data.get("distill"), dict) else {}
    commands = distill.get("commands") if isinstance(distill.get("commands"), dict) else {}
    commands["enabled"] = False
    distill["commands"] = commands
    data["distill"] = distill
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(header + yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
enabled, _perm, _fam = _load_commands_config(repo)
sys.stdout.write(json.dumps({"rewrite_enabled": bool(enabled)}))
"""


def repowise_python(home: Path | None = None) -> str | None:
    """The interpreter of the installed repowise CLI (has yaml + repowise importable)."""
    exe = _bin("repowise", home or Path.home())
    if not exe:
        return None
    py = Path(os.path.realpath(exe)).parent / "python"
    return str(py) if os.access(py, os.X_OK) else None


def _helper(py: str, mode: str, repo: Path) -> bool | None:
    try:
        proc = subprocess.run(
            [py, "-I", "-c", _REPOWISE_HELPER, mode, str(repo), f"# {GUARD_LINE}\n"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return (
            not json.loads(proc.stdout)["rewrite_enabled"]
            if proc.returncode == 0
            else None
        )
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError):  # fmt: skip
        return None


def _guarded_fallback(text: str) -> bool:
    """Stdlib approximation when the repowise CLI is absent: any indent, quoted booleans, comments."""
    off = r"[\"']?(false|off|no|0)[\"']?\s*(#.*)?$"  # repowise parse_flag FALSY
    perm_off = (
        r"[\"']?(off|deny|disable|disabled|none|false)[\"']?\s*(#.*)?$"  # _OFF_VALUES
    )
    lines = [ln.rstrip("\r") for ln in text.splitlines()]
    in_distill = in_commands = False
    distill_indent = commands_indent = -1
    for ln in lines:
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        indent = len(ln) - len(ln.lstrip())
        key = ln.strip()
        if indent == 0:
            in_distill = key.startswith("distill:")
            in_commands = False
            if in_distill and re.search(r"enabled:\s*" + off, key, re.I):
                return True  # flow style: distill: {enabled: false}
            if in_distill and re.search(
                r"commands:\s*\{[^}]*enabled:\s*(false|off|no)", key, re.I
            ):
                return True
            continue
        if not in_distill:
            continue
        if distill_indent < 0:
            distill_indent = indent
        if indent == distill_indent:
            in_commands = key.startswith("commands:")
            commands_indent = -1
            if re.fullmatch(r"enabled:\s*" + off, key, re.I):
                return True
            continue
        if in_commands:
            if commands_indent < 0:
                commands_indent = indent
            if indent == commands_indent and (
                re.fullmatch(r"enabled:\s*" + off, key, re.I)
                or re.fullmatch(r"permission:\s*" + perm_off, key, re.I)
            ):
                return True
    return False


def guarded(repo: Path, py: str | None = None) -> bool:
    """True when repowise will NOT rewrite Bash commands in this repo."""
    py = py or repowise_python()
    if py:
        verdict = _helper(py, "check", repo)
        if verdict is not None:
            return verdict
    try:
        return _guarded_fallback(
            (repo / ".repowise" / "config.yaml").read_text(encoding="utf-8")
        )
    except OSError:
        return False


def apply_guard(repo: Path, py: str | None = None) -> str:
    cfg = repo / ".repowise" / "config.yaml"
    py = py or repowise_python()
    if guarded(repo, py):
        return f"ok: {repo}"
    if py and _helper(py, "set", repo) is True:
        return f"guarded: {repo}"
    text = cfg.read_text(encoding="utf-8") if cfg.exists() else ""
    if re.search(r"^distill\s*:", text, re.M) or text.strip() in ("{}", "---", "..."):
        return f"MANUAL: {cfg}: set distill.commands.enabled: false"
    sep = "" if text.endswith("\n") or not text else "\n"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(text + sep + GUARD_YAML, encoding="utf-8")
    return (
        f"guarded: {repo}"
        if guarded(repo, py)
        else f"MANUAL: {cfg}: guard not recognised"
    )


def default_roots(home: Path) -> list[Path]:
    return [home / "dev", home / ".codex" / "worktrees"]


# --- sync / check -------------------------------------------------------------------------


def _harness_bins(manifest: dict, home: Path) -> dict[str, str]:
    return {
        name: path
        for name in ("claude", "codex", "agy")
        if name in manifest and (path := _bin(name, home))
    }


def _read_states(bins: dict[str, str]) -> dict[str, Any]:
    """Every harness's live state (or its StateError), read concurrently."""
    readers = {"claude": claude_state, "codex": codex_state, "agy": agy_state}
    names = list(bins)
    results = _parallel([(lambda n=n: readers[n](bins[n])) for n in names])
    return dict(zip(names, results, strict=True))


# Bounded concurrency for one harness's installs (#1212). Each chain runs its steps in order (a marketplace add, then
# the plugins that need it); chains for different marketplaces are independent, so they run side by side.
SYNC_JOBS_ENV = "DOTFILES_REVIEWER_PLUGINS_JOBS"
SYNC_JOBS = 6
SYNC_JOBS_MAX = 32

Progress = Callable[[str], None]
Step = Callable[[], list[str]]


# Set for sync()'s serial repair pass (see there).
_serial = False


def sync_jobs() -> int:
    """Concurrent install chains per harness: SYNC_JOBS, or the env override clamped to 1..SYNC_JOBS_MAX."""
    if _serial:
        return 1
    raw = os.environ.get(SYNC_JOBS_ENV, "").strip()
    try:
        value = int(raw) if raw else SYNC_JOBS
    except ValueError:
        return SYNC_JOBS
    return min(max(value, 1), SYNC_JOBS_MAX)


def _run_chains(
    chains: list[list[Step]], progress: Progress | None
) -> list[list[list[str]]]:
    """Run chains concurrently (at most sync_jobs() at once); steps inside a chain run in order.

    Returns, per chain and per step, that step's log lines, so callers assemble the log in manifest order
    whatever order the steps finished in. Each finished step's lines also go to `progress` as they happen.
    """

    def run_chain(chain: list[Step]) -> list[list[str]]:
        out = []
        for step in chain:
            lines = step()
            if progress:
                for line in lines:
                    progress(line)
            out.append(lines)
        return out

    if len(chains) <= 1 or sync_jobs() == 1:
        return [run_chain(chain) for chain in chains]
    with ThreadPoolExecutor(max_workers=min(sync_jobs(), len(chains))) as pool:
        return list(pool.map(run_chain, chains))


def _chained(
    groups: dict[str, list[tuple[str, Step]]], progress: Progress | None
) -> dict[str, list[str]]:
    """Run each group's (key, step) pairs as one chain; return every key's log lines."""
    names = list(groups)
    results = _run_chains([[step for _, step in groups[n]] for n in names], progress)
    lines: dict[str, list[str]] = {}
    for name, per_step in zip(names, results, strict=True):
        for (key, _), step_lines in zip(groups[name], per_step, strict=True):
            lines[key] = step_lines
    return lines


def _sync_claude(
    spec: dict, host: dict, claude: str, state: Any, progress: Progress | None = None
) -> list[str]:
    plugins, mps = state
    groups: dict[str, list[tuple[str, Step]]] = {}
    mp_keys: list[str] = []
    for name, src in _marketplaces(spec, host).items():
        if name not in mps:

            def add(src: str = src) -> list[str]:
                return [
                    _run_retried(
                        f"claude marketplace add {src}",
                        [claude, "plugin", "marketplace", "add", src],
                        timeout=MARKETPLACE_ADD_TIMEOUT_S,
                        env={
                            CLAUDE_GIT_TIMEOUT_ENV: str(
                                MARKETPLACE_ADD_TIMEOUT_S * 1000
                            )
                        },
                    )[2]
                ]

            groups.setdefault(name, []).append((f"mp:{name}", add))
            mp_keys.append(f"mp:{name}")
    pid_keys: list[str] = []
    for pid in spec.get("plugins", []):
        if pid not in plugins and _applies(spec, pid, host):

            def install(pid: str = pid) -> list[str]:
                return [
                    _run_retried(
                        f"claude plugin install {pid}",
                        [claude, "plugin", "install", pid],
                    )[2]
                ]

            groups.setdefault(pid.rpartition("@")[2], []).append(
                (f"pid:{pid}", install)
            )
            pid_keys.append(f"pid:{pid}")
    lines = _chained(groups, progress)
    return [line for key in mp_keys + pid_keys for line in lines[key]]


# Codex keeps every marketplace in one config.toml, and a re-point is remove, add, maybe rollback. Two of those
# interleaved could drop or roll back the other's entry, so marketplace mutations run one at a time even when
# the chains run concurrently; plugin adds stay concurrent and the serial repair pass re-checks them.
_CODEX_MARKETPLACE_LOCK = threading.Lock()


def _codex_marketplace(
    codex: str,
    name: str,
    src: str,
    mps: set[str],
    refs: dict[str, tuple[str, str]] | None,
) -> list[str]:
    """Add, or re-point at its pinned ref, one Codex marketplace; returns its log lines."""
    with _CODEX_MARKETPLACE_LOCK:
        return _codex_marketplace_locked(codex, name, src, mps, refs)


def _codex_marketplace_locked(
    codex: str,
    name: str,
    src: str,
    mps: set[str],
    refs: dict[str, tuple[str, str]] | None,
) -> list[str]:
    log: list[str] = []
    base, want = split_ref(src)
    if name in mps and not want:
        return log
    if name in mps and refs is None:
        # Never re-point (remove + re-clone) on a config it could not read: fail closed.
        return [f"{FAIL}codex marketplace {name}: cannot read codex config.toml ref"]
    old_src, old = (refs or {}).get(name, ("", ""))
    if name in mps and not old_src:
        # Codex lists it but config.toml has no usable source: never remove what we could
        # not restore; report the mismatch instead.
        return [
            f"{FAIL}codex marketplace {name}: no source in codex config.toml; left untouched"
        ]
    if name in mps and repo_key(old_src) == repo_key(base) and old == want:
        return log
    if name in mps:
        # Codex refuses to re-add a marketplace at another ref; `marketplace remove` keeps the
        # installed plugins, and the re-add re-points them at the pinned commit.
        rc, out = _run([codex, "plugin", "marketplace", "remove", name])
        log.append(
            _result(
                f"codex marketplace remove {name} (ref {old or 'unpinned'} -> {want})",
                rc,
                out,
            )
        )
        if rc != 0:
            return log
    rc, out, line = _run_retried(
        f"codex marketplace add {src}",
        [codex, "plugin", "marketplace", "add", src],
        timeout=MARKETPLACE_ADD_TIMEOUT_S,
    )
    log.append(line)
    if rc != 0 and name in mps:
        # Roll back to the exact previous registration (raw source, so a fork stays a fork
        # and ssh stays ssh) so installed plugins keep a marketplace.
        argv = [codex, "plugin", "marketplace", "add", old_src]
        if old:
            argv += ["--ref", old]
        prev = f"{old_src} --ref {old}" if old else old_src
        rc2, out2 = _run(argv, timeout=MARKETPLACE_ADD_TIMEOUT_S)
        log.append(
            f"{FAIL}codex marketplace {name}: pinned add failed; "
            + (
                "rolled back to " + prev
                if rc2 == 0
                else f"rollback to {prev} failed: {out2}"
            )
        )
    return log


def _codex_plugin(codex: str, pid: str) -> list[str]:
    rc, out, line = _run_retried(
        f"codex plugin add {pid}",
        [codex, "plugin", "add", pid],
        # A sign-in gate does not clear on a retry.
        retry_if=lambda o: "authentication required" not in o,
    )
    if (
        rc != 0
        and pid.rpartition("@")[2] in CODEX_REMOTE_MARKETPLACES
        and "authentication required" in out
    ):
        # Remote catalog installs need a ChatGPT sign-in an unauthenticated host (CI image
        # build, fresh container) cannot have: report it, but it is not a sync failure.
        return [f"SKIP: codex plugin add {pid}: needs a ChatGPT sign-in (codex login)"]
    return [line]


def _sync_codex(
    spec: dict,
    host: dict,
    codex: str,
    state: Any,
    home: Path | None = None,
    progress: Progress | None = None,
) -> list[str]:
    installed, mps, blocked = state
    refs = codex_marketplace_refs(home or Path.home())
    groups: dict[str, list[tuple[str, Step]]] = {}
    mp_keys: list[str] = []
    for name, src in _marketplaces(spec, host).items():
        groups.setdefault(name, []).append(
            (
                f"mp:{name}",
                lambda name=name, src=src: _codex_marketplace(
                    codex, name, src, mps, refs
                ),
            )
        )
        mp_keys.append(f"mp:{name}")
    unverified: dict[str, list[str]] = {}
    pid_keys: list[str] = []
    for pid in spec.get("plugins", []):
        if pid not in installed and _applies(spec, pid, host):
            mp = pid.rpartition("@")[2]
            if blocked.get(mp) == UNREACHABLE:
                # `plugin add` would re-download the same catalog and time out the same way.
                unverified.setdefault(mp, []).append(pid)
                continue
            groups.setdefault(mp, []).append(
                (f"pid:{pid}", lambda pid=pid: _codex_plugin(codex, pid))
            )
            pid_keys.append(f"pid:{pid}")
    lines = _chained(groups, progress)
    log = [line for key in mp_keys + pid_keys for line in lines[key]]
    log += [
        f"SKIP: {_unreachable_note(mp)}; not installed or verified: {', '.join(pids)}"
        for mp, pids in unverified.items()
    ]
    return log


def _unreachable_note(mp: str) -> str:
    return (
        f"codex remote marketplace {mp} unreachable (catalog read timed out or could not "
        "connect; re-run when the link is up or the Codex catalog cache is fresh)"
    )


def _sync_agy(
    spec: dict, host: dict, agy: str, state: Any, progress: Progress | None = None
) -> list[str]:
    log: list[str] = []
    for name, target in spec.get("plugins", {}).items():
        if name in state or not _applies(spec, name, host):
            continue
        # sync is reachable without doctor validation: a malformed target must FAIL with its
        # manifest error, never reach `agy plugin install <stringified dict>` (#271 F1).
        errs = agy_target_errors(name, target)
        if errs:
            lines = [f"{FAIL}{err}" for err in errs]
        else:
            archive = agy_archive_spec(target)
            if archive:
                with tempfile.TemporaryDirectory(prefix="agy-plugin-") as tmp:
                    rc, out = agy_install_archive(agy, *archive, Path(tmp))
                label = f"agy plugin install {name} (archive)"
            else:
                rc, out = _run([agy, "plugin", "install", str(target)])
                label = f"agy plugin install {target}"
            lines = [_result(label, rc, out)]
        if progress:
            for line in lines:
                progress(line)
        log.extend(lines)
    return log


def _repair_serially(
    manifest: dict,
    host: dict[str, str],
    bins: dict[str, str],
    syncers: dict[str, Callable[..., list[str]]],
    progress: Progress | None,
) -> list[str]:
    """Re-read the plugin state and run each harness once more, one CLI call at a time.

    The harness CLIs rewrite shared files (~/.codex/config.toml, Claude's known_marketplaces.json and
    installed_plugins.json) and are not known to lock them, so a concurrent add can exit 0 yet be lost. Already
    installed entries are skipped, so this pass only re-runs what is missing and the final state matches a serial run.
    """
    global _serial
    _serial = True
    try:
        log: list[str] = []
        for name, state in _read_states(bins).items():
            if isinstance(state, StateError):
                log.append(f"{FAIL}cannot re-read {name} plugin state: {state}")
                continue
            log.extend(
                syncers[name](
                    manifest[name], host, bins[name], state, progress=progress
                )
            )
        return log
    finally:
        _serial = False


def sync(
    manifest: dict,
    home: Path,
    *,
    plugins_only: bool = False,
    progress: Progress | None = None,
) -> list[str]:
    log = [
        f"{FAIL}{harness}: {err}"
        for harness, spec in manifest.items()
        for err in gate_errors(spec)
    ]
    if log:
        return log
    host = _platform(home)
    bins = _harness_bins(manifest, home)
    states = _read_states(bins)
    syncers: dict[str, Callable[..., list[str]]] = {
        "claude": _sync_claude,
        "codex": lambda *a, progress=None: _sync_codex(
            *a, home=home, progress=progress
        ),
        "agy": _sync_agy,
    }
    jobs: list[Callable[[], list[str]]] = []
    names: list[str] = []
    for name, state in states.items():
        if isinstance(state, StateError):
            log.append(f"{FAIL}cannot read {name} plugin state: {state}")
            continue
        jobs.append(
            lambda n=name, st=state: syncers[n](
                manifest[n], host, bins[n], st, progress=progress
            )
        )
        names.append(name)
    # Harnesses are independent; inside one harness, marketplace chains run with bounded concurrency.
    acted: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, len(jobs))) as pool:
        for name, lines in zip(names, pool.map(lambda job: job(), jobs), strict=True):
            log.extend(lines)
            # Only a harness whose concurrent calls ran and succeeded can have lost one; a failure is reported as
            # is and never retried (a Codex re-point would remove and roll back again), and a SKIP-only pass
            # (offline, no sign-in) changed nothing.
            if not sync_failed(lines) and any(
                not ln.startswith("SKIP") for ln in lines
            ):
                acted.append(name)
    if sync_jobs() > 1 and acted:
        log.extend(
            _repair_serially(
                {n: manifest[n] for n in acted},
                host,
                {n: bins[n] for n in acted},
                syncers,
                progress,
            )
        )
    if plugins_only:
        return log
    log.extend(sync_repowise_guard(home))
    return log


def sync_repowise_guard(home: Path) -> list[str]:
    """Disable Repowise persistent telemetry and its auto-approved Bash rewrite hook."""
    log: list[str] = []
    repowise = _bin("repowise", home)
    if repowise and repowise_telemetry_enabled(home):
        # Persistent opt-out: Codex starts MCP servers with a cleared env, so DO_NOT_TRACK never reaches them.
        rc, out = _run(
            [repowise, "telemetry", "disable"],
        )
        log.append(_result("repowise telemetry disable", rc, out))
    for repo in repowise_repos(default_roots(home)):
        try:
            log.append(apply_guard(repo))
        except OSError as exc:
            log.append(f"{FAIL}repowise guard {repo}: {exc}")
    return log


def repowise_telemetry_enabled(home: Path) -> bool:
    """True unless repowise's persistent consent (~/.repowise/platform.json) is off.

    Read the file directly: `repowise telemetry status` is itself instrumented, and Codex starts MCP
    servers with a cleared env, so only the persisted opt-out covers every harness.
    """
    try:
        state = json.loads(
            (home / ".repowise" / "platform.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):  # fmt: skip
        return True
    return not (isinstance(state, dict) and state.get("telemetry_enabled") is False)


def mcp_connection_errors(manifest: dict, home: Path) -> list[str]:
    """Declared Claude plugin MCPs that are not Connected.

    Interactive host auth (`/mcp` -> Authenticate), so the doctor reports it as an advisory, never
    as a failure; `check()` still includes it by default for the manual CLI.
    """
    claude = _bin("claude", home)
    if not claude or "claude" not in manifest:
        return []
    spec = manifest["claude"]
    host = _platform(home)
    errors: list[str] = []
    retry_deadline = time.monotonic() + MCP_RETRY_BUDGET_S
    for name in spec.get("connected_mcps", []):
        plugin = name.partition(":")[2].partition(":")[0]
        if not any(
            p.partition("@")[0] == plugin and _applies(spec, p, host)
            for p in spec.get("plugins", [])
        ):
            continue
        status = claude_mcp_status_settled(claude, name, deadline=retry_deadline)
        if not is_connected(status):
            errors.append(
                f"claude MCP {name} not Connected (status: {status or 'missing'})"
            )
    return errors


def check(
    manifest: dict,
    home: Path,
    *,
    require_connected: bool = True,
    plugins_only: bool = False,
) -> list[str]:
    errors = [
        f"{harness}: {err}"
        for harness, spec in manifest.items()
        for err in gate_errors(spec)
    ]
    if errors:
        return errors
    host = _platform(home)
    bins = _harness_bins(manifest, home)
    states = _read_states(bins)
    for name in ("claude", "codex", "agy"):
        if name not in states:
            continue
        state = states[name]
        if isinstance(state, StateError):
            errors.append(f"cannot read {name} plugin state: {state}")
            continue
        spec = manifest[name]
        if name == "agy":
            errors += [
                f"agy plugin missing/disabled: {n}"
                for n in spec.get("plugins", {})
                if n not in state and _applies(spec, n, host)
            ]
            continue
        have, mps, *rest = state
        errors += [
            f"{name} marketplace missing: {m}"
            for m in _marketplaces(spec, host)
            if m not in mps
        ]
        missing = [
            p
            for p in spec.get("plugins", [])
            if p not in have and _applies(spec, p, host)
        ]
        if name == "codex":
            src_of = _marketplaces(spec, host)
            pinned = {
                m: want
                for m, src in src_of.items()
                if m in mps and (want := split_ref(src)[1])
            }
            refs = codex_marketplace_refs(home) if pinned else {}
            if refs is None:
                errors.append(
                    "cannot read codex config.toml to verify pinned marketplace refs"
                )
                refs = {}
            for m, want in pinned.items():
                have_src, have_ref = refs.get(m, ("", ""))
                have_repo = repo_key(have_src)
                want_repo = split_ref(src_of[m])[0]
                if have_ref != want or have_repo != repo_key(want_repo):
                    errors.append(
                        f"codex marketplace {m} at {have_repo or '?'}@{have_ref or 'unpinned'}, "
                        f"want {want_repo}@{want} "
                        "(run `mise run bootstrap:reviewer-plugins`)"
                    )
            # sync reports a remote install that needs a ChatGPT sign-in as a SKIP, so check must
            # not call the same plugin missing while that sign-in is the only thing absent.
            # codex_state already recorded which remote catalogs are blocked: no per-plugin re-query.
            blocked = rest[0] if rest else {}
            unverified = [
                p for p in missing if blocked.get(p.rpartition("@")[2]) == UNREACHABLE
            ]
            missing = [p for p in missing if p.rpartition("@")[2] not in blocked]
            errors += [
                f"{DEGRADED}{_unreachable_note(mp)}; not verified: "
                + ", ".join(p for p in unverified if p.rpartition("@")[2] == mp)
                for mp in sorted({p.rpartition("@")[2] for p in unverified})
            ]
        errors += [f"{name} plugin missing/disabled: {p}" for p in missing]
        if name == "claude" and require_connected and not plugins_only:
            errors += mcp_connection_errors(manifest, home)
    oc_bin = _bin("opencode", home)
    if oc_bin and "opencode" in manifest:
        spec = manifest["opencode"]
        config_dir = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
        try:
            config = json.loads(
                (config_dir / "opencode/opencode.json").read_text(encoding="utf-8")
            )
            if not isinstance(config, dict):
                raise ValueError
        except (OSError, ValueError):  # fmt: skip
            errors.append(
                "opencode: cannot read user opencode.json (run mise dot apply)"
            )
        else:
            plugins = config.get("plugins")
            plugins = plugins if isinstance(plugins, list) else []
            errors += [
                f"opencode plugin missing: {name} (run mise dot apply)"
                for name in spec.get("plugins", [])
                if name not in plugins and _applies(spec, name, host)
            ]
            mcp = config.get("mcp") or {}
            servers = mcp.get("servers") if isinstance(mcp, dict) else {}
            servers = servers if isinstance(servers, dict) else {}
            errors += [
                f"opencode MCP missing/disabled: {name} (run mise dot apply)"
                for name in spec.get("mcp_servers", [])
                if not isinstance(servers.get(name), dict)
                or servers[name].get("disabled") is True
            ]
            if not plugins_only:
                # Live-load probe (#718): the JSON string above also passes when the
                # declared npm package never installed or loaded, so the full
                # (Mac-host) path asks opencode itself. A fresh standalone server
                # omits npm plugins from its registry, hence plugins_only hosts
                # and guests keep the declaration check only. A failed probe is
                # advisory; a successful list missing a plugin is drift.
                # Only probe plugins the declaration check just passed, so a
                # missing-from-JSON plugin gets the one correct fix.
                want = [
                    name
                    for name in spec.get("plugins", [])
                    if _applies(spec, name, host) and name in plugins
                ]
                if want:
                    rc, out = _run([oc_bin, "plugin", "list"], timeout=60)
                    if rc != 0:
                        errors.append(
                            f"{DEGRADED}opencode plugin list unavailable (rc={rc}); "
                            f"not verified: {', '.join(want)}"
                        )
                    else:
                        rows = [line.split() for line in out.splitlines()]
                        for name in want:
                            loaded = any(_oc_row_matches(name, toks) for toks in rows)
                            if not loaded:
                                errors.append(
                                    f"opencode plugin not loaded: {name} (declared in "
                                    "opencode.json but absent from `opencode plugin list`; "
                                    "start opencode once so it installs the package, "
                                    "then re-check)"
                                )
    if plugins_only:
        return errors
    repowise = _bin("repowise", home)
    if repowise and repowise_telemetry_enabled(home):
        errors.append("repowise telemetry enabled (run `repowise telemetry disable`)")
    errors += [
        f"repowise rewrite not disabled: {r}/.repowise/config.yaml (run `mise run repowise:guard`)"
        for r in repowise_repos(default_roots(home))
        if not guarded(r)
    ]
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="reviewer_plugins")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sync").add_argument(
        "--plugins-only",
        action="store_true",
        help="skip Repowise telemetry and project writes",
    )
    sub.add_parser("check").add_argument(
        "--plugins-only",
        action="store_true",
        help="check installs without Claude OAuth or Repowise host checks",
    )
    sub.add_parser(
        "repowise-guard",
        help="disable Repowise telemetry and auto-approved Bash rewrite hooks",
    )
    g = sub.add_parser("guard")
    g.add_argument("repos", nargs="*", type=Path)
    g.add_argument(
        "--under", type=Path, help="also guard every indexed repo below this folder"
    )
    args = ap.parse_args(argv)
    home = Path.home()
    if args.cmd == "guard":
        repos = [p.resolve() for p in args.repos]
        if args.under:
            under = args.under.resolve()
            repos += [under, *repowise_repos([under])]
        repos = sorted(set(repos)) or repowise_repos(default_roots(home))
        out = [apply_guard(r) for r in repos if (r / ".repowise").is_dir()]
        _emit(out, "repowise: no indexed repos")
        return 1 if any(o.startswith("MANUAL") for o in out) else 0
    if args.cmd == "repowise-guard":
        log = sync_repowise_guard(home)
        _emit(log, "repowise-guard: up to date")
        return 1 if sync_failed(log) else 0
    manifest = load_manifest()
    if args.cmd == "sync":
        streamed: list[str] = []
        lock = threading.Lock()

        def progress(line: str) -> None:
            # One line per finished install as it happens (#1212); a long image build shows progress.
            with lock:
                streamed.append(line)
                sys.stdout.write(line + "\n")
                sys.stdout.flush()

        log = sync(manifest, home, plugins_only=args.plugins_only, progress=progress)
        # Print, in log order, only the lines not already streamed (state-read failures, Repowise guard,
        # skipped remote plugins); `log` itself is unchanged, so the exit status below reads all of it.
        pending = collections.Counter(streamed)
        remaining = []
        for line in log:
            if pending[line]:
                pending[line] -= 1
            else:
                remaining.append(line)
        if remaining or not streamed:
            _emit(remaining, "reviewer-plugins: up to date")
        changed = any(
            line.startswith(("codex marketplace ", "codex plugin add "))
            and (line.endswith(": rc=0") or ": rc=0 (retried; " in line)
            for line in log
        )
        host = _platform(home)
        if changed and host["os"] == "macos" and host["env"] == "host":
            restart = subprocess.run(
                ["mise", "run", "-q", "codex:restart-stale", "--plugin-changed"],
                check=False,
            )
            if restart.returncode:
                return restart.returncode
        return 1 if sync_failed(log) else 0
    errs = check(manifest, home, plugins_only=args.plugins_only)
    _emit(errs, "reviewer-plugins: applicable checks passed")
    return 1 if any(not is_advisory(e) for e in errs) else 0


def is_advisory(line: str) -> bool:
    """A check line that reports a degraded read, not drift."""
    return line.startswith(DEGRADED)


def _emit(lines: list[str], empty: str) -> None:
    sys.stdout.write(("\n".join(lines) or empty) + "\n")


if __name__ == "__main__":
    sys.exit(main())
