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
import contextlib
import functools
import hashlib
import json
import os
import platform
import re
import shutil
import stat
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
# Codex keeps the ~360 MB (357-359 MB as of 2026-12-27; grew from ~120 MB in 0.174) remote catalog
# for 3 h, then `plugin list` re-downloads all of it before answering; on a slow or busy link (the
# Tart VM at ~230 KB/s, or concurrent pc containers) that outlasts the 180 s bound, and a killed
# read writes nothing, so a retry restarts the whole download from zero (G13, #1302).
# When every declared remote plugin has a valid local install receipt beside an existing version
# folder, `codex_state` uses those records instead of calling `codex plugin list -m <mp>`; scheduled
# `maintenance:daily` (`codex:remote-plugins-check`) runs the full remote check with `--force-remote`.
SIGNIN, UNREACHABLE, LOCAL_RECORD = "signin", "unreachable", "local-record"
REMOTE_INSTALL_RECORD = ".codex-remote-plugin-install.json"
REMOTE_INSTALL_SCHEMA_VERSION = 1
MAX_REMOTE_INSTALL_RECORD_BYTES = 16 * 1024
MAX_REMOTE_PLUGIN_ID_BYTES = 1024
PLUGIN_SEGMENT = re.compile(r"[A-Za-z0-9._+-]+")
# Reuse an unreachable verdict across steps of the same sync (container:up -> container:sync ->
# env:doctor / mise doctor project) so a failed 180 s catalog read is not repeated back to back.
REMOTE_UNREACHABLE_TTL_S = 900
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
# Advisory check lines: reported with the pass, never a failure.
DEGRADED = "DEGRADED: "
INFO = "INFO: "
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


CODEX_RECEIPT = ".codex-marketplace-install.json"
CODEX_CATALOGS = (
    ".agents/plugins/marketplace.json",
    ".agents/plugins/api_marketplace.json",
    ".claude-plugin/marketplace.json",
    ".cursor-plugin/marketplace.json",
)
# Codex writes these into the installed copy, from the commands of a plugin that brings none of them itself.
CODEX_COMMAND_SKILLS = ".codex-plugin/migrated-command-skills/"
CODEX_MANIFESTS = (
    ".codex-plugin/plugin.json",
    ".claude-plugin/plugin.json",
    ".cursor-plugin/plugin.json",
)


def _codex_clone(home: Path, marketplace: str) -> Path:
    return codex_dir(home) / ".tmp" / "marketplaces" / marketplace


def codex_clone_commit(clone: Path) -> str:
    """The commit a pinned clone has checked out (Codex detaches HEAD), "" when it can't be read."""
    try:
        head = (clone / ".git" / "HEAD").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):  # fmt: skip
        return ""
    return head if COMMIT_REF.fullmatch(head) else ""


def _codex_clone_off_pin(clone: Path, want: str) -> str:
    """The commit of a clone that isn't proven to be at *want* ("unknown" when unreadable), else ""."""
    if not want or not clone.is_dir():
        return ""  # a missing clone is reported with the plugin that needs it
    at = codex_clone_commit(clone)
    return "" if at == want else at[:12] or "unknown"


def _codex_receipt(root: Path) -> tuple[str, str]:
    """(source, revision) of Codex's install receipt in *root*; OSError or ValueError when it can't be read."""
    data = json.loads((root / CODEX_RECEIPT).read_text(encoding="utf-8"))
    try:
        return str(data["source"]), str(data["revision"]).lower()
    except (KeyError, TypeError) as exc:  # fmt: skip
        raise ValueError("unusable install receipt") from exc


def _codex_receipt_missing(clone: Path, want: str) -> bool:
    try:
        return _codex_receipt(clone)[1] != want
    except (OSError, ValueError):  # fmt: skip
        return True


def _codex_plugin_files(root: Path) -> dict[str, tuple[bool, str]]:
    """Path -> (executable, SHA-256) of what Codex copies: no links, no Git data, no receipt, no bytecode.

    `plugins_update.surface` does this for updates; the image build copies this file alone.
    """
    files: dict[str, tuple[bool, str]] = {}

    def fail(err: OSError) -> None:
        raise err

    for folder, dirs, names in os.walk(root, onerror=fail):
        at_root = Path(folder) == root
        dirs[:] = [
            d for d in dirs if d != "__pycache__" and not (at_root and d == ".git")
        ]
        for name in names:
            path = Path(folder) / name
            if name.endswith(".pyc") or (at_root and name in (".git", CODEX_RECEIPT)):
                continue
            mode = path.lstat().st_mode
            if stat.S_ISREG(mode):
                files[path.relative_to(root).as_posix()] = (
                    bool(mode & 0o111),
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                )
    return files


def _codex_plugin_source(clone: Path, name: str) -> Path | None:
    """The plugin's folder in its marketplace clone; None when the catalog names another repository.

    Raises ValueError when the clone has no usable entry for it.
    """
    catalog = next((clone / c for c in CODEX_CATALOGS if (clone / c).is_file()), None)
    data = json.loads(catalog.read_text(encoding="utf-8")) if catalog else None
    plugins = data.get("plugins") if isinstance(data, dict) else None
    for entry in plugins if isinstance(plugins, list) else []:
        if not isinstance(entry, dict) or entry.get("name") != name:
            continue
        source = entry.get("source")
        if isinstance(source, dict):
            if source.get("source") != "local":
                return None
            source = source.get("path")
        if isinstance(source, str):
            folder = (clone / source).resolve()
            if folder.is_relative_to(clone.resolve()) and folder.is_dir():
                return folder
        raise ValueError(f"{name} has no usable folder in the marketplace clone")
    raise ValueError(f"{name} is not in the catalog of the marketplace clone")


_SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-((?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)


def compare_codex_versions(left: str, right: str) -> int:
    """Codex's `compare_plugin_versions`: semver order when both names are semver, else plain name order.

    https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core-plugin-common/src/installed.rs#L45-L50
    """

    def key(name: str) -> tuple[Any, ...] | None:
        found = _SEMVER.fullmatch(name)
        if found is None:
            return None
        pre = [
            (0, int(part), "") if part.isdigit() else (1, 0, part)
            for part in (found[4] or "").split(".")
            if part
        ]
        return int(found[1]), int(found[2]), int(found[3]), not pre, pre, name

    ours, theirs = key(left), key(right)
    if ours is None or theirs is None:
        return (left > right) - (left < right)
    return (ours > theirs) - (ours < theirs)


def _codex_copy_in_use(copies: list[Path]) -> Path:
    """The version folder that Codex uses: `local`, else the highest; `codex:plugin-update` keeps older ones."""
    by_version = functools.cmp_to_key(compare_codex_versions)
    return max(copies, key=lambda d: (d.name == "local", by_version(d.name)))


def codex_install_drift(pid: str, src: str, home: Path) -> str:
    """Why the installed copy of *pid* is not at the commit that *src* pins, "" when it is (#1916).

    Codex writes the receipt into the root of a marketplace clone, and only when it upgrades the clone itself.
    So a plugin from a subfolder never has one, and one from the root lacks it right after `marketplace add`.
    Those are compared with the clone, file by file, which stays quiet after a reinstall.
    """
    base, want = split_ref(src)
    name, _, marketplace = pid.rpartition("@")
    clone = _codex_clone(home, marketplace)
    try:
        cache = codex_dir(home) / "plugins" / "cache" / marketplace / name
        copies = [d for d in sorted(cache.glob("*")) if d.is_dir()]
        if not copies:
            return "no installed copy in the Codex plugin cache"
        copy = _codex_copy_in_use(copies)
        if (copy / CODEX_RECEIPT).exists():
            try:
                have_src, have = _codex_receipt(copy)
            except ValueError:
                return f"unreadable install receipt, pinned {want[:12]}"
            if have != want:
                return f"installed at {have[:12]}, pinned {want[:12]}"
            if repo_key(have_src) != repo_key(base):
                return f"installed from another repository than {base}"
            return ""
        source = _codex_plugin_source(clone, name)
        if source is None:
            # The pin covers the catalog, not a plugin from another repository.
            return ""
        ours, theirs = _codex_plugin_files(copy), _codex_plugin_files(source)
        if not theirs.keys() & set(CODEX_MANIFESTS):
            # Codex generates a manifest in the copy when the plugin brings none.
            ours.pop(CODEX_MANIFESTS[0], None)
        if not any(f.startswith(CODEX_COMMAND_SKILLS) for f in theirs):
            ours = {
                f: v for f, v in ours.items() if not f.startswith(CODEX_COMMAND_SKILLS)
            }
        differ = sorted(
            f for f in ours.keys() | theirs.keys() if ours.get(f) != theirs.get(f)
        )
        if differ:
            more = f" and {len(differ) - 1} more" if len(differ) > 1 else ""
            return (
                f"installed copy differs from pinned {want[:12]} in {differ[0]}{more}"
            )
    except (OSError, ValueError) as exc:  # fmt: skip
        why = str(exc) if type(exc) is ValueError else type(exc).__name__
        return f"cannot compare the installed copy with pinned {want[:12]}: {why}"
    return ""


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


def _redacted(text: str) -> str:
    """*text* without credentials, private host names and the home path."""
    return re.sub(
        r"(?i)(?<=://)[^/\s]+@|\?\S+|[\w.-]{1,253}\.ts\.net\b|"
        r"(?:authorization|password|token|secret(?:[_-]?(?:access[_-]?)?key)?|"
        r"api[_-]?key|cookie)[\"']?\s*[:=][^\r\n]*|"
        r"\b(?:bearer\s+|basic\s+|gh[pousr]_|github_pat_|sk-)\S+",
        "<redacted>",
        text.strip().replace(str(Path.home()), "<home>"),
    )


def _result(label: str, rc: int, out: str) -> str:
    """Keep the original Git error, which Claude's SSH fallback can bury."""
    if rc == 0:
        return f"{label}: rc=0"
    message = _redacted(f"{FAIL}{label}: rc={rc} {out.strip()}")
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
    if not jobs:
        return []

    def guarded(job: Callable[[], object]) -> object:
        try:
            return job()
        except StateError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        return list(pool.map(guarded, jobs))


def _bin(name: str, home: Path) -> str | None:
    if name in ("claude", "codex", "agy"):
        local = home / ".local" / "bin" / name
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


def _valid_segment(value: str) -> bool:
    return (
        bool(value)
        and not value.startswith(".")
        and bool(PLUGIN_SEGMENT.fullmatch(value))
    )


def _codex_disabled_plugins(codex_home: Path) -> set[str] | None:
    """Plugin IDs explicitly disabled in config.toml, or None if config.toml cannot be trusted."""
    cfg = codex_home / "config.toml"
    try:
        live = tomllib.loads(cfg.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):  # fmt: skip
        return None
    plugins = live.get("plugins")
    if plugins is None:
        return set()
    if not isinstance(plugins, dict) or not all(
        isinstance(entry, dict) for entry in plugins.values()
    ):
        return None
    return {str(pid) for pid, entry in plugins.items() if entry.get("enabled") is False}


def _has_valid_local_remote_record(codex_home: Path, pid: str) -> bool:
    """True when `pid` has a valid Codex remote install receipt beside an existing version folder.

    Matches Codex 0.180.0 `codex-rs/core-plugin-common/src/installed.rs`: regular non-symlink
    JSON file <= 16 KiB with integer `schema_version == 1` and non-blank `remote_plugin_id`
    <= 1024 UTF-8 bytes, beside a non-symlink version subdirectory.
    """
    name, sep, mp = pid.partition("@")
    if not sep or mp not in CODEX_REMOTE_MARKETPLACES:
        return False
    if not (_valid_segment(name) and _valid_segment(mp)):
        return False
    base = codex_home / "plugins" / "cache" / mp / name
    try:
        if base.is_symlink() or not base.is_dir():
            return False
        has_version = any(
            entry.is_dir(follow_symlinks=False) and _valid_segment(entry.name)
            for entry in os.scandir(base)
        )
    except OSError:
        return False
    if not has_version:
        return False
    record = base / REMOTE_INSTALL_RECORD
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os.open(record, flags)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(MAX_REMOTE_INSTALL_RECORD_BYTES + 1)
    except OSError:
        return False
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_REMOTE_INSTALL_RECORD_BYTES:
        return False
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):  # fmt: skip
        return False
    if not isinstance(data, dict):
        return False
    if (
        type(data.get("schema_version")) is not int
        or data["schema_version"] != REMOTE_INSTALL_SCHEMA_VERSION
    ):
        return False
    rid = data.get("remote_plugin_id")
    if not isinstance(rid, str):
        return False
    rid = rid.strip()
    return bool(rid) and len(rid.encode("utf-8")) <= MAX_REMOTE_PLUGIN_ID_BYTES


def _unreachable_marker(home: Path) -> Path:
    return (
        home
        / ".local"
        / "state"
        / "dotfiles-v2"
        / "reviewer-plugins"
        / "remote-unreachable.json"
    )


def _catalog_newer_than(codex_home: Path, stamp: float) -> bool:
    cache_dir = codex_home / "cache" / "remote_plugin_catalog"
    try:
        for entry in os.scandir(cache_dir):
            if (
                entry.name.endswith(".json")
                and entry.is_file(follow_symlinks=False)
                and entry.stat(follow_symlinks=False).st_mtime > stamp
            ):
                return True
    except OSError:
        return False
    return False


def _recently_unreachable(home: Path, codex_home: Path, mp: str, timeout: int) -> bool:
    path = _unreachable_marker(home)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # fmt: skip
        return False
    entry = data.get(mp) if isinstance(data, dict) else None
    if not isinstance(entry, dict):
        return False
    at = entry.get("at")
    recorded_timeout = entry.get("timeout")
    if (
        not isinstance(at, (int, float))
        or isinstance(at, bool)
        or type(recorded_timeout) is not int
        or entry.get("codex_home") != os.path.abspath(codex_home)
    ):
        return False
    age = time.time() - float(at)
    if not (0 <= age < REMOTE_UNREACHABLE_TTL_S):
        return False
    if timeout > recorded_timeout:
        return False
    return not _catalog_newer_than(codex_home, float(at))


def _write_unreachable_file(path: Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        fd, tmp = tempfile.mkstemp(prefix=".unreachable-", dir=path.parent)
        try:
            os.chmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = -1
                json.dump(data, handle)
            os.replace(tmp, path)
        except BaseException:
            if fd >= 0:
                os.close(fd)
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    except OSError:
        pass


def _record_unreachable(home: Path, codex_home: Path, mp: str, timeout: int) -> None:
    path = _unreachable_marker(home)
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
        data = existing if isinstance(existing, dict) else {}
    except (OSError, ValueError):  # fmt: skip
        data = {}
    data[mp] = {
        "at": time.time(),
        "codex_home": os.path.abspath(codex_home),
        "timeout": int(timeout),
    }
    _write_unreachable_file(path, data)


def _clear_unreachable(home: Path, mp: str) -> None:
    path = _unreachable_marker(home)
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # fmt: skip
        return
    if not isinstance(existing, dict) or mp not in existing:
        return
    existing.pop(mp, None)
    if existing:
        _write_unreachable_file(path, existing)
    else:
        with contextlib.suppress(OSError):
            path.unlink()


def _declared_remote_codex(
    manifest: dict | None, host: dict[str, str] | None
) -> dict[str, set[str]] | None:
    if manifest is None or host is None:
        return None
    spec = manifest.get("codex")
    if not isinstance(spec, dict):
        return {}
    by_mp: dict[str, set[str]] = {}
    for pid in spec.get("plugins", []):
        mp = str(pid).rpartition("@")[2]
        if mp in CODEX_REMOTE_MARKETPLACES and _applies(spec, str(pid), host):
            by_mp.setdefault(mp, set()).add(str(pid))
    return by_mp


def codex_state(
    codex: str,
    *,
    home: Path | None = None,
    declared_remote: dict[str, set[str]] | None = None,
    force_remote: bool = False,
) -> tuple[set[str], set[str], dict[str, str]]:
    """(installed plugin ids, marketplace names, remote marketplace status: SIGNIN/UNREACHABLE/LOCAL_RECORD)."""
    data = _json([codex, "plugin", "marketplace", "list", "--json"])
    mps = data.get("marketplaces") if isinstance(data, dict) else None
    if not isinstance(mps, list):
        raise StateError("codex marketplace list did not return an object with a list")
    names = {str(m.get("name")) for m in mps if isinstance(m, dict)}
    installed: set[str] = set()
    blocked: dict[str, str] = {}
    remote_timeout = remote_list_timeout()
    resolved_home = home or Path.home()
    codex_home = codex_dir(resolved_home)
    remote_to_query: set[str] = set()
    if declared_remote is None or force_remote:
        remote_to_query.update(CODEX_REMOTE_MARKETPLACES)
    else:
        disabled = _codex_disabled_plugins(codex_home)
        for mp in CODEX_REMOTE_MARKETPLACES:
            want = declared_remote.get(mp, set())
            if not want:
                continue
            if disabled is not None and all(
                pid not in disabled and _has_valid_local_remote_record(codex_home, pid)
                for pid in want
            ):
                installed.update(want)
                blocked[mp] = LOCAL_RECORD
            elif home is not None and _recently_unreachable(
                home, codex_home, mp, remote_timeout
            ):
                blocked[mp] = UNREACHABLE
            else:
                remote_to_query.add(mp)
    # Remote marketplaces are absent from `marketplace list`, and the unfiltered `plugin list` omits
    # the desktop app's openai-curated, so query each needed marketplace by name.
    # The per-marketplace reads are independent, so they run concurrently.
    market_names = sorted((names - set(blocked)) | remote_to_query)
    reads = _parallel(
        [
            (
                lambda mp=mp: _json(
                    [codex, "plugin", "list", "-m", mp, "--json"],
                    timeout=(
                        remote_timeout if mp in CODEX_REMOTE_MARKETPLACES else 180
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
                if home is not None:
                    _clear_unreachable(home, mp)
                continue
            # A remote catalog read that timed out or failed on the network or server is a degraded
            # result, not a fatal one: the local marketplaces were read, and only the remote
            # plugins go unverified (G13).
            if mp in CODEX_REMOTE_MARKETPLACES and (
                data.timed_out or data.transport_error
            ):
                blocked[mp] = UNREACHABLE
                if home is not None:
                    _record_unreachable(home, codex_home, mp, remote_timeout)
                continue
            raise data
        if not isinstance(data, dict) or not isinstance(data.get("installed"), list):
            raise StateError("codex plugin list did not return an object with a list")
        if mp in CODEX_REMOTE_MARKETPLACES and home is not None:
            _clear_unreachable(home, mp)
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


def _read_states(
    bins: dict[str, str],
    *,
    manifest: dict | None = None,
    home: Path | None = None,
    host: dict[str, str] | None = None,
    force_remote: bool = False,
) -> dict[str, Any]:
    """Every harness's live state (or its StateError), read concurrently."""
    declared_remote = _declared_remote_codex(manifest, host)

    def read_codex(exe: str) -> Any:
        return codex_state(
            exe,
            home=home,
            declared_remote=declared_remote,
            force_remote=force_remote,
        )

    readers = {"claude": claude_state, "codex": read_codex, "agy": agy_state}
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
    not_at_pin: set[str] = set()
    home = home or Path.home()
    refs = codex_marketplace_refs(home)
    for name, src in _marketplaces(spec, host).items():
        want = split_ref(src)[1]
        folders = spec.get("sparse", {}).get(name, [])
        if name in mps and not want and not folders:
            continue
        if name in mps and refs is None:
            # Never re-point (remove + re-clone) on a config it could not read: fail closed.
            not_at_pin.add(name)
            log.append(
                f"{FAIL}codex marketplace {name}: cannot read codex config.toml ref"
            )
            continue
        live = (refs or {}).get(name, ("", "", []))
        old_src, old, old_folders = live
        if name in mps and not old_src:
            # Codex lists it but config.toml has no usable source: never remove what we could
            # not restore; report the mismatch instead.
            not_at_pin.add(name)
            log.append(
                f"{FAIL}codex marketplace {name}: no source in codex config.toml; left untouched"
            )
            continue
        # A clone that isn't at its registered pin would install its old commit again at every `plugin add`.
        off_pin = _codex_clone_off_pin(_codex_clone(home, name), want)
        if (
            name in mps
            and not off_pin
            and not codex_marketplace_differs(src, folders, live)
        ):
            continue
        if name in mps:
            # Codex refuses to re-add a marketplace at another ref or with other folders;
            # `marketplace remove` keeps the installed plugins, and the re-add re-points them.
            rc, out = _run([codex, "plugin", "marketplace", "remove", name])
            log.append(
                _result(
                    f"codex marketplace remove {name} "
                    f"(ref {off_pin or old or 'unpinned'} -> {want or 'unpinned'}, "
                    f"folders {old_folders or 'all'} -> {folders or 'all'})",
                    rc,
                    out,
                )
            )
            if rc != 0:
                not_at_pin.add(name)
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
        if rc != 0:
            not_at_pin.add(name)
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
    for name, src in _marketplaces(spec, host).items():
        want = split_ref(src)[1]
        clone = _codex_clone(home, name)
        if not want or name in not_at_pin or not clone.is_dir():
            continue
        if _codex_receipt_missing(clone, want):
            # `marketplace add` writes no receipt. Without one, the next Codex start clones the marketplace again and
            # installs its plugins again, which voids the hook approval that follows this sync (#1916).
            rc, out = _run([codex, "plugin", "marketplace", "upgrade", name])
            label = f"codex marketplace upgrade {name}"
            missing = _codex_receipt_missing(clone, want)
            if missing or rc:
                effect = (
                    "no receipt, so Codex tries again at its next start, which can void hook approvals until the next sync"
                    if missing
                    else "the receipt is written, but Codex reported an error"
                )
                log.append(
                    f"{DEGRADED}{label}: rc={rc}; {effect}: {_redacted(out)}".rstrip(
                        ": "
                    )
                )
            else:
                log.append(_result(label, 0, out))
    unverified: dict[str, list[str]] = {}
    drift = {
        pid: why
        for pid, why in _codex_drift(spec, host, installed, home).items()
        # From a clone that isn't at the pin, `plugin add` would only install the old commit again.
        if pid.rpartition("@")[2] not in not_at_pin
    }
    for pid in spec.get("plugins", []):
        mp = pid.rpartition("@")[2]
        if (pid not in installed or mp in moved or pid in drift) and _applies(
            spec, pid, host
        ):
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
            why = f" ({drift[pid]})" if pid in drift else ""
            log.append(_result(f"codex plugin add {pid}{why}", rc, out))
    log += [
        f"SKIP: {_unreachable_note(mp)}; not installed or verified: {', '.join(pids)}"
        for mp, pids in unverified.items()
    ]
    log += _local_record_notes(spec, host, blocked)
    return log


def _codex_drift(
    spec: dict, host: dict[str, str], installed: set[str], home: Path
) -> dict[str, str]:
    """Installed plugins of pinned marketplaces that are not at the pin -> why."""
    sources = _marketplaces(spec, host)
    return {
        pid: why
        for pid in spec.get("plugins", [])
        if pid in installed
        and _applies(spec, pid, host)
        and split_ref(src := sources.get(pid.rpartition("@")[2], ""))[1]
        and (why := codex_install_drift(pid, src, home))
    }


def _local_record_notes(
    spec: dict, host: dict[str, str], blocked: dict[str, str]
) -> list[str]:
    notes: list[str] = []
    for mp in sorted(m for m, reason in blocked.items() if reason == LOCAL_RECORD):
        pids = sorted(
            str(pid)
            for pid in spec.get("plugins", [])
            if str(pid).rpartition("@")[2] == mp and _applies(spec, str(pid), host)
        )
        if pids:
            notes.append(
                f"{INFO}codex remote marketplace {mp}: verified from local install records "
                f"({', '.join(pids)}); remote catalog not queried"
            )
    return notes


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


def sync(
    manifest: dict,
    home: Path,
    *,
    plugins_only: bool = False,
    force_remote: bool = False,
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
    states = _read_states(
        bins, manifest=manifest, home=home, host=host, force_remote=force_remote
    )
    if (
        force_remote
        and "codex" not in states
        and _declared_remote_codex(manifest, host)
    ):
        log.append(
            f"{FAIL}codex CLI not found (required for --force-remote remote plugin check)"
        )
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
    force_remote: bool = False,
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
    states = _read_states(
        bins, manifest=manifest, home=home, host=host, force_remote=force_remote
    )
    if (
        force_remote
        and "codex" not in states
        and _declared_remote_codex(manifest, host)
    ):
        errors.append(
            "codex CLI not found (required for --force-remote remote plugin check)"
        )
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
            behind = set()
            for m in managed:
                live = refs.get(m, ("", "", []))
                have_src, have_ref, have_folders = live
                folders = sparse.get(m, [])
                want = split_ref(src_of[m])[1]
                clone = _codex_clone(home, m)
                off_pin = _codex_clone_off_pin(clone, want)
                if codex_marketplace_differs(src_of[m], folders, live):
                    behind.add(m)
                    errors.append(
                        f"codex marketplace {m} at {repo_key(have_src) or '?'}@{have_ref or 'unpinned'} "
                        f"folders {have_folders or 'all'}, want {src_of[m]} folders {folders or 'all'} "
                        "(run `mise run bootstrap:reviewer-plugins`)"
                    )
                    continue
                if off_pin:
                    behind.add(m)
                    errors.append(
                        f"codex marketplace {m}: clone at {off_pin}, pinned {want[:12]} "
                        "(run `mise run bootstrap:reviewer-plugins`)"
                    )
                    continue
                # Codex keeps the old plugin version without a warning when its folder moves upstream.
                # (When the catalog folder moves, it keeps the whole old clone and warns at every start.)
                errors += [
                    f"codex marketplace {m}: no folder {folder} in its clone; if it moved upstream, "
                    "fix codex.sparse in reviewer-plugins.json"
                    for folder in folders
                    if not (clone / folder).is_dir()
                ]
            # The marketplace says what Codex would install, not what it did install.
            errors += [
                f"codex plugin {pid}: {why} (run `mise run bootstrap:reviewer-plugins`)"
                for pid, why in _codex_drift(spec, host, have, home).items()
                if pid.rpartition("@")[2] not in behind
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
            errors += _local_record_notes(spec, host, blocked)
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
    sync_p = sub.add_parser("sync")
    sync_p.add_argument(
        "--plugins-only",
        action="store_true",
        help="skip Repowise telemetry and project writes",
    )
    sync_p.add_argument(
        "--force-remote",
        action="store_true",
        help="query remote Codex catalogs instead of using local install records",
    )
    check_p = sub.add_parser("check")
    check_p.add_argument(
        "--plugins-only",
        action="store_true",
        help="check installs without Claude OAuth or Repowise host checks",
    )
    check_p.add_argument(
        "--force-remote",
        action="store_true",
        help="query remote Codex catalogs instead of using local install records",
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
        log = sync(
            manifest,
            home,
            plugins_only=args.plugins_only,
            force_remote=args.force_remote,
        )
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
    errs = check(
        manifest,
        home,
        plugins_only=args.plugins_only,
        force_remote=args.force_remote,
    )
    _emit(errs, "reviewer-plugins: applicable checks passed")
    return (
        1
        if any(
            not is_advisory(e) or (args.force_remote and e.startswith(DEGRADED))
            for e in errs
        )
        else 0
    )


def is_advisory(line: str) -> bool:
    """A check line that reports a degraded read or local-record note, not drift."""
    return line.startswith((DEGRADED, INFO))


def _emit(lines: list[str], empty: str) -> None:
    sys.stdout.writelines(f"{line}\n" for line in lines or [empty] if line != FAIL)


if __name__ == "__main__":
    sys.exit(main())
