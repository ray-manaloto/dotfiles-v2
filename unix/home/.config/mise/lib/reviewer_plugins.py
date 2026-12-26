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
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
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
# `_run` reports a timed-out CLI with this rc (GNU timeout's convention), never a generic 1.
TIMEOUT_RC = 124
# Why a remote Codex catalog could not be read: a missing ChatGPT sign-in, or a read that timed out.
# Codex 0.174 keeps the ~120 MB remote catalog for 3 h, then `plugin list` re-downloads all of it
# before answering; on a slow link (the Tart VM, ~230 KB/s) that can outlast the bound, and a killed
# read writes nothing, so a retry restarts the whole download from zero (G13).
SIGNIN, UNREACHABLE = "signin", "unreachable"
# Codex's own error when the catalog host cannot be reached, stops answering, cuts the body off or
# answers 5xx. `plugin list --json` has no error object and always exits 1 (Codex 0.180.0,
# RemotePluginCatalogError), so the text is all there is. A 4xx, a denied network policy or bad JSON
# is not an outage; the \S+ is the URL, so a status quoted inside a 4xx body does not count.
CODEX_TRANSPORT_ERROR = re.compile(
    r"error sending request for url"
    r"|installed plugin inventory fetch exceeded its overall time limit"
    r"|failed to send remote plugin catalog request to \S+: "
    r"(?:error decoding response body|request or response body error|route-aware request timed out)"
    r"|remote plugin catalog request to \S+ failed with status 5\d\d\b"
)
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


def sparse_args(folders: list[str]) -> list[str]:
    return [arg for folder in folders for arg in ("--sparse", folder)]


def codex_dir(home: Path) -> Path:
    """Like the codex binary, `$CODEX_HOME` wins over `home / ".codex"`."""
    return Path(os.environ.get("CODEX_HOME") or home / ".codex")


def codex_marketplace_refs(home: Path) -> dict[str, tuple[str, str, list[str]]] | None:
    """Live (raw source, ref, folders) per Codex marketplace (ref "" when unpinned, no folders when
    the whole repo is cloned); None when config.toml is unreadable. Compare with `repo_key(source)`
    so a fork at the same commit still counts as drift; keep the raw source so a rollback restores
    the exact transport (https or ssh).

    `codex plugin marketplace list --json` omits the ref, so read config.toml directly.
    """
    try:
        live = tomllib.loads(
            (codex_dir(home) / "config.toml").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):  # fmt: skip
        return None
    mps = live.get("marketplaces")
    if not isinstance(mps, dict):
        return {}
    return {
        str(name): (
            str(spec.get("source") or ""),
            str(spec.get("ref") or ""),
            [str(folder) for folder in spec.get("sparse_paths") or []],
        )
        for name, spec in mps.items()
        if isinstance(spec, dict)
    }


def codex_marketplace_differs(
    src: str, folders: list[str], live: tuple[str, str, list[str]]
) -> bool:
    """Whether a registration differs from the manifest. The commit and repo count only for a pinned
    source; the folders count for a pinned source and wherever the manifest names some."""
    base, want = split_ref(src)
    have_src, have_ref, have_folders = live
    if want and (have_ref != want or repo_key(have_src) != repo_key(base)):
        return True
    return bool(want or folders) and have_folders != folders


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
    errors = [
        f"sparse {name}: needs a declared marketplace and a list of repo folders"
        for name, folders in spec.get("sparse", {}).items()
        if name not in spec.get("marketplaces", {})
        or not isinstance(folders, list)
        or not folders
        or any(not isinstance(f, str) or not f or f[0] in "/-" for f in folders)
    ]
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
    argv: list[str], timeout: int = 180, cwd: Path | None = None
) -> tuple[int, str, bool]:
    """(rc, output, timed_out). `timed_out` is True only when WE killed the child (TimeoutExpired); a CLI
    that exits 124 by itself is an ordinary failure."""
    # At 90 kB/s Claude's 41 MB Repowise pack takes ~457 s and Codex's 66 MB plugin clone ~738 s.
    claude = Path(argv[0]).name == "claude"
    download = (claude and argv[1:4] == ["plugin", "marketplace", "add"]) or (
        argv[1:3] in (["plugin", "install"], ["plugin", "add"])
        and not Path(argv[-1]).is_absolute()
    )
    env = None
    if claude and download:
        env = dict(os.environ, CLAUDE_CODE_PLUGIN_GIT_TIMEOUT_MS="600000")
    try:
        proc = subprocess.run(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if download else subprocess.PIPE,
            text=True,
            timeout=MARKETPLACE_ADD_TIMEOUT_S if download else timeout,
            check=False,
            cwd=cwd,
        )
    except subprocess.TimeoutExpired as exc:
        return TIMEOUT_RC, str(exc), True
    except OSError as exc:
        return 1, str(exc), False
    if proc.returncode != 0:
        return proc.returncode, (proc.stderr or proc.stdout).strip(), False
    return proc.returncode, proc.stdout, False


def _run(
    argv: list[str], timeout: int = 180, cwd: Path | None = None
) -> tuple[int, str]:
    rc, out, _ = _run_checked(argv, timeout=timeout, cwd=cwd)
    return rc, out


def _opencode_unloaded(
    oc_bin: str, want: list[str], home: Path
) -> tuple[int, list[str]]:
    """(rc, declared plugins that OpenCode does not list).

    The service keeps a helper in the folder it is called from, so this asks from home, never from a worktree
    (#1397). It loads a folder's plugins after its first answer, so an early miss is asked again.
    """
    rc, missing = 0, want
    for attempt in range(OPENCODE_LIST_TRIES):
        if attempt:
            time.sleep(1)
        rc, out = _run([oc_bin, "plugin", "list"], timeout=60, cwd=home)
        rows = [line.split() for line in out.splitlines()]
        missing = [n for n in want if not any(_oc_row_matches(n, r) for r in rows)]
        if rc != 0 or not missing:
            break
    return rc, missing


FAIL = "FAIL: "
OPENCODE_LIST_TRIES = 6


def _result(label: str, rc: int, out: str) -> str:
    """Keep the original Git error, which Claude's SSH fallback can bury."""
    if rc == 0:
        return f"{label}: rc=0"
    message = f"{FAIL}{label}: rc={rc} {out.strip()}".rstrip()
    message = re.sub(
        r"(?i)(?<=://)[^/\s]+@|\?\S+|[\w.-]{1,253}\.ts\.net\b|"
        r"(?:authorization|password|token|secret(?:[_-]?(?:access[_-]?)?key)?|"
        r"api[_-]?key|cookie)[\"']?\s*[:=][^\r\n]*|"
        r"\b(?:bearer\s+|basic\s+|gh[pousr]_|github_pat_|sk-)\S+",
        "<redacted>",
        message.replace(str(Path.home()), "<home>"),
    )
    if __name__ == "__main__":
        sys.stdout.write(message + "\n")
        sys.stdout.flush()  # A later stall may end the build.
        return FAIL  # Keep the exit status without printing this failure twice.
    return message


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
            transport_error=CODEX_TRANSPORT_ERROR.search(out) is not None,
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
            # A remote catalog read that timed out or failed on the network or server is a degraded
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


def agy_state(agy: str) -> dict[str, bool]:
    """Enabled plugins; False for a copy from Claude (same rule as `agy_source` in native_health.jq)."""
    rows = _json([agy, "plugin", "list", "--json"])
    return {
        str(r.get("name")): r.get("source") != "claude-code"
        or r.get("name") == "skills"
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


def _sync_claude(spec: dict, host: dict, claude: str, state: Any) -> list[str]:
    plugins, mps = state
    log: list[str] = []
    for name, src in _marketplaces(spec, host).items():
        if name not in mps:
            rc, out = _run([claude, "plugin", "marketplace", "add", src])
            log.append(_result(f"claude marketplace add {src}", rc, out))
    for pid in spec.get("plugins", []):
        if pid not in plugins and _applies(spec, pid, host):
            rc, out = _run([claude, "plugin", "install", pid])
            log.append(_result(f"claude plugin install {pid}", rc, out))
    return log


def _sync_codex(
    spec: dict, host: dict, codex: str, state: Any, home: Path | None = None
) -> list[str]:
    installed, mps, blocked = state
    log: list[str] = []
    moved: set[str] = set()
    refs = codex_marketplace_refs(home or Path.home())
    for name, src in _marketplaces(spec, host).items():
        want = split_ref(src)[1]
        folders = spec.get("sparse", {}).get(name, [])
        if name in mps and not want and not folders:
            continue
        if name in mps and refs is None:
            # Never re-point (remove + re-clone) on a config it could not read: fail closed.
            log.append(
                f"{FAIL}codex marketplace {name}: cannot read codex config.toml ref"
            )
            continue
        live = (refs or {}).get(name, ("", "", []))
        old_src, old, old_folders = live
        if name in mps and not old_src:
            # Codex lists it but config.toml has no usable source: never remove what we could
            # not restore; report the mismatch instead.
            log.append(
                f"{FAIL}codex marketplace {name}: no source in codex config.toml; left untouched"
            )
            continue
        if name in mps and not codex_marketplace_differs(src, folders, live):
            continue
        if name in mps:
            # Codex refuses to re-add a marketplace at another ref or with other folders;
            # `marketplace remove` keeps the installed plugins, and the re-add re-points them.
            rc, out = _run([codex, "plugin", "marketplace", "remove", name])
            log.append(
                _result(
                    f"codex marketplace remove {name} "
                    f"(ref {old or 'unpinned'} -> {want or 'unpinned'}, "
                    f"folders {old_folders or 'all'} -> {folders or 'all'})",
                    rc,
                    out,
                )
            )
            if rc != 0:
                continue
        rc, out = _run(
            [codex, "plugin", "marketplace", "add", src, *sparse_args(folders)],
            timeout=MARKETPLACE_ADD_TIMEOUT_S,
        )
        log.append(_result(f"codex marketplace add {src}", rc, out))
        if rc == 0 and name in mps and want:
            # Install the pinned plugin version now, not at the next Codex start: the hook approval step
            # that follows every sync accepts only the version it finds installed.
            moved.add(name)
        if rc != 0 and name in mps:
            # Roll back to the exact previous registration (raw source, so a fork stays a fork
            # and ssh stays ssh) so installed plugins keep a marketplace.
            argv = [codex, "plugin", "marketplace", "add", old_src]
            if old:
                argv += ["--ref", old]
            argv += sparse_args(old_folders)
            prev = " ".join(argv[4:])
            rc2, out2 = _run(argv, timeout=MARKETPLACE_ADD_TIMEOUT_S)
            log.append(
                f"{FAIL}codex marketplace {name}: add failed; "
                + (
                    "rolled back to " + prev
                    if rc2 == 0
                    else f"rollback to {prev} failed: {out2}"
                )
            )
    unverified: dict[str, list[str]] = {}
    for pid in spec.get("plugins", []):
        mp = pid.rpartition("@")[2]
        if (pid not in installed or mp in moved) and _applies(spec, pid, host):
            if blocked.get(mp) == UNREACHABLE:
                # `plugin add` would re-download the same catalog and time out the same way.
                unverified.setdefault(mp, []).append(pid)
                continue
            rc, out = _run([codex, "plugin", "add", pid])
            if (
                rc != 0
                and pid.rpartition("@")[2] in CODEX_REMOTE_MARKETPLACES
                and "authentication required" in out
            ):
                # Remote catalog installs need a ChatGPT sign-in an unauthenticated host (CI image
                # build, fresh container) cannot have: report it, but it is not a sync failure.
                log.append(
                    f"SKIP: codex plugin add {pid}: needs a ChatGPT sign-in (codex login)"
                )
                continue
            log.append(_result(f"codex plugin add {pid}", rc, out))
    log += [
        f"SKIP: {_unreachable_note(mp)}; not installed or verified: {', '.join(pids)}"
        for mp, pids in unverified.items()
    ]
    return log


def _unreachable_note(mp: str) -> str:
    return (
        f"codex remote marketplace {mp} unreachable (catalog read timed out, could not "
        "connect or failed on the server; re-run when the link and server are up or the Codex catalog cache is fresh)"
    )


def _sync_agy(spec: dict, host: dict, agy: str, state: Any) -> list[str]:
    log: list[str] = []
    for name, target in spec.get("plugins", {}).items():
        if state.get(name) or not _applies(spec, name, host):
            continue
        # sync is reachable without doctor validation: a malformed target must FAIL with its
        # manifest error, never reach `agy plugin install <stringified dict>` (#271 F1).
        errs = agy_target_errors(name, target)
        if errs:
            log.extend(f"{FAIL}{err}" for err in errs)
            continue
        archive = agy_archive_spec(target)
        if archive:
            with tempfile.TemporaryDirectory(prefix="agy-plugin-") as tmp:
                rc, out = agy_install_archive(agy, *archive, Path(tmp))
            label = f"agy plugin install {name} (archive)"
        else:
            rc, out = _run([agy, "plugin", "install", str(target)])
            label = f"agy plugin install {target}"
        log.append(_result(label, rc, out))
        if rc == 0 and name in state:
            # agy keeps the claude-code record until an uninstall; the install above proved the source works.
            rc, out = _run([agy, "plugin", "uninstall", name])
            log.append(_result(f"agy plugin uninstall {name}", rc, out))
            if rc == 0:
                log += _sync_agy({"plugins": {name: target}}, host, agy, {})
    return log


def sync(manifest: dict, home: Path, *, plugins_only: bool = False) -> list[str]:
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
    syncers = {
        "claude": _sync_claude,
        "codex": lambda *a: _sync_codex(*a, home=home),
        "agy": _sync_agy,
    }
    jobs: list[Callable[[], list[str]]] = []
    for name, state in states.items():
        if isinstance(state, StateError):
            log.append(f"{FAIL}cannot read {name} plugin state: {state}")
            continue
        jobs.append(lambda n=name, st=state: syncers[n](manifest[n], host, bins[n], st))
    # Harnesses are independent; installs inside one harness stay sequential.
    with ThreadPoolExecutor(max_workers=max(1, len(jobs))) as pool:
        for lines in pool.map(lambda job: job(), jobs):
            log.extend(lines)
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
                f"agy plugin missing/disabled or imported from Claude: {n}"
                for n in spec.get("plugins", {})
                if not state.get(n) and _applies(spec, n, host)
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
            sparse = spec.get("sparse", {})
            managed = [
                m
                for m, src in src_of.items()
                if m in mps and (split_ref(src)[1] or m in sparse)
            ]
            refs = codex_marketplace_refs(home) if managed else {}
            if refs is None:
                errors.append(
                    "cannot read codex config.toml to verify marketplace refs and folders"
                )
                refs = {}
            for m in managed:
                live = refs.get(m, ("", "", []))
                have_src, have_ref, have_folders = live
                folders = sparse.get(m, [])
                if codex_marketplace_differs(src_of[m], folders, live):
                    errors.append(
                        f"codex marketplace {m} at {repo_key(have_src) or '?'}@{have_ref or 'unpinned'} "
                        f"folders {have_folders or 'all'}, want {src_of[m]} folders {folders or 'all'} "
                        "(run `mise run bootstrap:reviewer-plugins`)"
                    )
                    continue
                # Codex keeps the old plugin version without a warning when its folder moves upstream.
                # (When the catalog folder moves, it keeps the whole old clone and warns at every start.)
                clone = codex_dir(home) / ".tmp" / "marketplaces" / m
                errors += [
                    f"codex marketplace {m}: no folder {folder} in its clone; if it moved upstream, "
                    "fix codex.sparse in reviewer-plugins.json"
                    for folder in folders
                    if not (clone / folder).is_dir()
                ]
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
                    rc, missing = _opencode_unloaded(oc_bin, want, home)
                    if rc != 0:
                        errors.append(
                            f"{DEGRADED}opencode plugin list unavailable (rc={rc}); "
                            f"not verified: {', '.join(want)}"
                        )
                    else:
                        errors += [
                            f"opencode plugin not loaded: {name} (declared in "
                            "opencode.json but absent from `opencode plugin list`; "
                            "start opencode once so it installs the package, "
                            "then re-check)"
                            for name in missing
                        ]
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
        log = sync(manifest, home, plugins_only=args.plugins_only)
        _emit(log, "reviewer-plugins: up to date")
        changed = any(
            line.startswith(("codex marketplace ", "codex plugin add "))
            and line.endswith(": rc=0")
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
    sys.stdout.writelines(f"{line}\n" for line in lines or [empty] if line != FAIL)


if __name__ == "__main__":
    sys.exit(main())
