"""Launch one queued agent stream as a herdr tab, and audit how live agent tabs were launched.

`~/.local/bin/dotfiles-sanctioned agents:launch <slug>` (docs/agent-streams.md) runs this module from the pinned
export of origin/main; the caller's checkout is data only. It refuses (exit 2, one line per reason) unless:

- it runs through dotfiles-sanctioned (DOTFILES_TRUSTED_ROOT is this module's own pinned export);
- the slug is queued in the committed roster (ROSTER_REL: `queue.json`, `prompts/<slug>.md`) read from that export,
  never from the caller's checkout or a local file, so only a merged PR can queue a stream; its prompt names its
  handoff and the handoff is a committed repository file;
- a `wt/<slug>` worktree of the caller's repository exists and pins a PLAN_ID in its mise.local.toml;
- no live tab is already named <slug> or sits in that worktree;
- the gate slots have a free lane, and resource-bound admission on the gate_slot host signals (load, PSI
  cpu/memory, macOS memory pressure and CPU availability, disk use) allows one more tab, above a safety
  floor of one tab (see resource_admission); the old Mac tab count is a soft warning, not a cap;
- the managed Claude `permissions.defaultMode` is an allowed mode (never bypassPermissions or dontAsk) and the live
  ~/.claude/settings.json carries the same mode;
- no other worktree of the caller's repository has been `finished-unshipped` (lib/stream_state.py) for over an hour
  without a live session: finished work re-ships first (`dotfiles-sanctioned pr:reship <worktree>`). `--reason`
  overrides this one refusal and is written to the launch record.

It then opens the selected harness (`claude --name <slug> --permission-mode <mode> <prompt>`, `agy -i <prompt>`, or
`codex --no-daemon <prompt>`) in a new tab whose folder is the worktree,
waits until the tab's `foreground.cwd` is the worktree and the foreground command matches, and appends one record to
`launches.jsonl` under the local state directory. It never changes its caller's working directory: every command runs
as a subprocess.

`audit` is the doctor row `agent-tabs-launched-right`: it reads `foreground.cwd` (top-level `cwd` in `hc get --json`
is the folder a tab was opened in, not where it is now) and `foreground.argv`.

Stdlib only and 3.9-compatible: the sanctioned launcher's fixed PATH may resolve the system python3.
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stream_state

EX_REFUSED = 2
EX_FAILED = 1
SLUG = re.compile(
    r"[a-z0-9][a-z0-9_-]{0,62}"
)  # always fullmatch: `$` would accept a trailing newline
PLAN_PIN = re.compile(r'^\s*PLAN_ID\s*=\s*"([^"]+)"\s*$', re.MULTILINE)
ALLOWED_MODES = ("auto", "default", "acceptEdits", "plan")
REFUSED_MODES = ("bypassPermissions", "dontAsk")
SKIP_FLAGS = ("--dangerously-skip-permissions", "--allow-dangerously-skip-permissions")
AGENT_APPS = ("claude-code", "codex", "antigravity", "opencode")
# Resource-bound tab admission (replaces the hard Mac agent-tab cap): one more tab is admitted while host
# headroom allows, judged on the gate_slot signal set. These thresholds mirror gate_slot.py's defaults
# (PSI_CPU_MAX gate_slot.py:70, PSI_MEM_MAX :71, MEM_LEVEL_MAX :72, CPU-available minimum :351) and the
# fleet registry disk_fail_percent gate_slot.py reads (:253-267; 95 in fleet-registry.json). A parity
# test in tests/test_agents_launch.py pins them to gate_slot's constants, so gate_slot stays the owner.
PSI_CPU_MAX = 90.0
PSI_MEM_MAX = 25.0
MEM_LEVEL_MAX = 4.0
CPU_AVAILABLE_MIN = 8.0
DISK_FAIL_PERCENT = 95
# One Herdr space per repository: `--repo <name>` opens the session as a tab in the space named <name>.
OWNER = "ray-manaloto"
REPO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
TARGETS = ("host", "container")
REPO_PROMPT_MAX = 4000
CONTAINER_REPO = re.compile(
    r"[a-z0-9][a-z0-9-]*"
)  # container:shell's project-guest name pattern
CONTAINER_VERIFY_FACTOR = 3.0
HARNESSES = ("auto", "agy", "claude", "codex")
CONCRETE_HARNESSES = ("agy", "claude", "codex")
AGENT_TO_HARNESS = {
    "antigravity": "agy",
    "claude-code": "claude",
    "codex": "codex",
}
TEMPLATE_ARG_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,31}")
TEMPLATE_ARG_VALUE = re.compile(r"[A-Za-z0-9._:/-]+")
TEMPLATE_ARG_MAX_LEN = 256
TEMPLATE_PLACEHOLDER = re.compile(r"\{\{([A-Z][A-Z0-9_]{0,31})\}\}")
ANY_PLACEHOLDER = re.compile(r"\{\{([^}]*)\}\}")
LOAD_FACTOR = 2.0
# The old hard cap's value, kept warn-only: at/above this many busy agent tabs the launcher warns (naming
# the counted tabs) but never refuses for the count alone.
SOFT_WARN_AGENT_TABS = 5
# The lead and the shepherd coordinate from the main checkout by design; every other agent tab works in a worktree.
COORDINATOR_TABS = (
    "dotfiles-v2-lead-claude",
    "agent-shepherd",
    "lead-agy",
    "shepherd-agy",
)
# Only the owner's repositories: an agent cannot point the launcher at a repository it made itself.
ORIGIN = re.compile(
    r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)ray-manaloto/[A-Za-z0-9._-]+?(?:\.git)?/?$"
)
# Session configuration: launched agents load these from the folder. They must equal the main checkout's HEAD
# (reviewed, merged content), with no untracked or git-ignored file (.claude/settings.local.json is ignored) and no
# index flag hiding an edit, so a launch never carries settings, hooks, skills or MCP servers nobody reviewed.
PROTECTED_PATHS = (
    ".claude",
    ".mcp.json",
    "CLAUDE.md",
    "CLAUDE.local.md",
    ".agents",
    ".gemini",
    ".codex",
    "AGENTS.md",
    "AGENTS.override.md",
    "GEMINI.md",
)
# Every config file mise loads from the worktree root (cwd and its ancestors only; never subdirectories): mise.toml,
# mise.local.toml, mise.<env>[.local].toml, .mise*.toml, mise/, .mise/, .config/mise*.toml, .config/mise/ (config,
# config.local, conf.d/) and .tool-versions. None may be untracked or git-ignored except the worktree:new pin below.
MISE_CONFIG_SPECS = (
    ":(glob)mise*.toml",
    ":(glob).mise*.toml",
    "mise",
    ".mise",
    ":(glob).config/mise*.toml",
    ".config/mise",
    ".tool-versions",
)
PLAN_PIN_FILE = "mise.local.toml"
# worktree:new writes PLAN_ID (and optional --issue GITHUB_ISSUE) into git-ignored mise.local.toml; anything else is refused.
LOCAL_TOML_LINE = re.compile(
    r'\s*(#.*|\[env\]|PLAN_ID\s*=\s*"[^"]+"|GITHUB_ISSUE\s*=\s*"[1-9][0-9]*")?\s*'
)
REPO = Path(__file__).resolve().parents[5]
MANAGED_SETTINGS = REPO / "unix/home/.config/mise/assets/claude/settings-common.json"
GATE_SLOT = REPO / "tasks/py/gate_slot.py"
VERIFY_SECONDS = 60.0
VERIFY_POLL = 2.0
LOCK_WAIT_SECONDS = 180.0
# The committed roster (owner ruling 2026-12-06, "Close with a real fix"): queueing a stream is a merged PR.
ROSTER_REL = "unix/home/.config/mise/assets/agent-streams"
FOOTER = (
    "Your worktree is this folder ({worktree}, branch wt/{slug}); skip worktree:new."
)
MARKER = "Your worktree is this folder"

Runner = Callable[[Sequence[str]], tuple[int, str]]


def run(argv: Sequence[str], timeout: float = 60.0) -> tuple[int, str]:
    """Run a command (never through a shell, never changing our cwd); return (exit code, stdout)."""
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)
    return proc.returncode, proc.stdout


def state_dir() -> Path:
    """Launch log and lock (never trust input). DOTFILES_AGENT_STREAMS_STATE is a test override: dotfiles-sanctioned
    drops it, so real launches always use the default."""
    raw = os.environ.get("DOTFILES_AGENT_STREAMS_STATE", "")
    return (
        Path(raw).expanduser()
        if raw
        else Path.home() / ".local/state/dotfiles-v2/agent-streams"
    )


def _json(text: str) -> object:
    try:
        return json.loads(text)
    except ValueError:
        return None


def _real(path: str) -> str:
    return os.path.realpath(os.path.expanduser(path)) if path else ""


def _inside(path: str, root: str) -> bool:
    path, root = _real(path), _real(root)
    return bool(path and root) and (
        path == root or path.startswith(root.rstrip("/") + "/")
    )


def tab_name(where: object) -> str:
    """`where` in `hc ls --json` is "<space> / <tab>"."""
    text = where if isinstance(where, str) else ""
    return text.split(" / ", 1)[1] if " / " in text else text


def local_terminals(hc_ls: object) -> list[dict]:
    """Live terminals on this machine (a remote one is addressed `<machine>/<id>`)."""
    rows = hc_ls.get("terminals") if isinstance(hc_ls, dict) else None
    return [
        t
        for t in (rows if isinstance(rows, list) else [])
        if isinstance(t, dict)
        and t.get("state") == "live"
        and "/" not in str(t.get("address") or "")
    ]


def busy_agent_tabs(terminals: Sequence[dict]) -> list[str]:
    """Busy agent tabs for admission: every local agent terminal whose status is not "done". The count
    feeds the safety floor and the soft-warn count in resource_admission; it is never a hard cap."""
    return [
        f"{tab_name(t.get('where'))} ({t.get('address')}, {t.get('status')})"
        for t in terminals
        if t.get("agent") in AGENT_APPS and t.get("status") != "done"
    ]


def parse_gate_status(text: str) -> tuple[bool, str]:
    """(admits work, reason) from `gate_slot.py --status`; anything unrecognised fails closed."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    head = lines[0] if lines else ""
    admission = re.search(r"; admission: ([^;)]*)", head)
    if not head.startswith("slots dir: ") or not admission:
        return False, f"gate:slot --status output not recognised: {head[:120]!r}"
    lanes = [ln for ln in lines[1:] if re.match(r"^s\d+: ", ln)]
    if not lanes:
        return False, "gate:slot --status listed no lanes"
    if admission.group(1).strip() != "open":
        return (
            False,
            f"gate slots do not admit work (admission: {admission.group(1).strip()})",
        )
    if not any(ln.split(": ", 1)[1].startswith("free") for ln in lanes):
        return False, f"no free gate slot ({'; '.join(lanes)})"
    return True, "open"


def _gate_admission(text: str) -> str:
    """The `admission: ...` token of the first `gate:slot --status` line ("open", a pressure reason, or
    "DISK FULL"); empty when the line has none."""
    head = text.splitlines()[0] if text.splitlines() else ""
    match = re.search(r"; admission: ([^;)]*)", head)
    return match.group(1).strip() if match else ""


def parse_gate_signals(text: str) -> dict:
    """Host signals from the first `gate:slot --status` line: the describe() segment (gate_slot.py:313-329)
    plus the disk segment of status() (gate_slot.py:772). Tokens a platform does not publish stay absent,
    mirroring gate_slot's None handling in blocked_reason (gate_slot.py:332-355)."""
    head = text.splitlines()[0] if text.splitlines() else ""
    signals: dict[str, float] = {}
    for key, pattern in (
        ("load", r"\bload (\d+(?:\.\d+)?)"),
        ("cpu_available", r"cpu idle\+nice (\d+(?:\.\d+)?)%"),
        ("psi_cpu", r"cpu-psi (\d+(?:\.\d+)?)%"),
        ("psi_mem", r"mem-psi (\d+(?:\.\d+)?)%"),
        ("mem_level", r"mem-pressure-level (\d+(?:\.\d+)?)"),
        ("disk_percent", r"; disk \S+ (\d+(?:\.\d+)?)% used"),
    ):
        match = re.search(pattern, head)
        if match:
            signals[key] = float(match.group(1))
    return signals


def resource_admission(
    busy_count: int,
    *,
    load: float | None,
    cores: int,
    signals: dict | None = None,
    busy_tabs: Sequence[str] = (),
    gate_pressure_reason: str = "",
    soft_warn_tabs: int = SOFT_WARN_AGENT_TABS,
) -> tuple[list[str], list[str]]:
    """(refusals, warnings) for launching one more agent tab under current host pressure.

    Utilization-bound: refuses, naming the metric, when a gate_slot signal crosses its threshold
    (psi_mem, macOS mem_level, psi_cpu, macOS cpu_available, disk use, or load over LOAD_FACTOR x
    cores). Signals are absent (None) on platforms that do not publish them and then never refuse,
    exactly as in gate_slot.blocked_reason. `gate_pressure_reason` is gate:slot's own admission-closed
    reason: when no parsed metric names the pressure (for example a DOTFILES_GATE_* threshold
    override), it is the refusal at busy_count >= 1.

    Safety floor: with no busy agent tab yet, pressure refusals become warnings, so at least one stream
    can always start. A full disk is the exception: it refuses at any count (gate_slot.py:22-25, the
    2026-12-02 disk-full incident; a lead grant never waives it there either). At/above
    soft_warn_tabs busy tabs (0 disables) the count warns and lists the counted tabs, but never
    refuses for the count alone."""
    sig = signals or {}

    def _num(key: str) -> float | None:
        value = sig.get(key)
        return (
            float(value)
            if isinstance(value, (int, float)) and not isinstance(value, bool)
            else None
        )

    pressure: list[str] = []
    psi_mem = _num("psi_mem")
    if psi_mem is not None and psi_mem >= PSI_MEM_MAX:
        pressure.append(
            f"memory pressure mem-psi {psi_mem:.1f}% >= {PSI_MEM_MAX:g}% (gate_slot threshold)"
        )
    mem_level = _num("mem_level")
    if mem_level is not None and mem_level >= MEM_LEVEL_MAX:
        pressure.append(
            f"macOS memory pressure level {int(mem_level)} >= {MEM_LEVEL_MAX:g} (4 = critical)"
        )
    psi_cpu = _num("psi_cpu")
    if psi_cpu is not None and psi_cpu >= PSI_CPU_MAX:
        pressure.append(
            f"cpu pressure psi-cpu {psi_cpu:.1f}% >= {PSI_CPU_MAX:g}% (gate_slot threshold)"
        )
    cpu_available = _num("cpu_available")
    if cpu_available is not None and cpu_available < CPU_AVAILABLE_MIN:
        pressure.append(
            f"macOS CPU idle+nice {cpu_available:.1f}% < {CPU_AVAILABLE_MIN:g}% (gate_slot threshold)"
        )
    if load is None:
        pressure.append("load average unavailable")
    elif load > LOAD_FACTOR * cores:
        pressure.append(f"load {load:.1f} exceeds {LOAD_FACTOR:g}x {cores} cores")
    disk_percent = _num("disk_percent")
    disk_full = ""
    if disk_percent is not None and disk_percent >= DISK_FAIL_PERCENT:
        disk_full = (
            f"disk {disk_percent:.0f}% used >= {DISK_FAIL_PERCENT}% (fleet fail threshold); "
            "not launching on a full disk"
        )
    elif "DISK FULL" in gate_pressure_reason:
        disk_full = gate_pressure_reason

    refusals: list[str] = []
    warnings: list[str] = []
    if disk_full:
        refusals.append(disk_full)
    elif pressure or gate_pressure_reason:
        named = pressure or [gate_pressure_reason]
        if busy_count <= 0:
            warnings.extend(
                f"resource pressure, but the safety floor admits the first tab: {reason}"
                for reason in named
            )
        else:
            refusals.extend(named)
    if soft_warn_tabs > 0 and busy_count >= soft_warn_tabs:
        warnings.append(
            f"{busy_count} busy agent tabs at/above the soft-warn count {soft_warn_tabs} "
            f"(warn-only, not a cap); counted: {', '.join(busy_tabs)}"
        )
    return refusals, warnings


def managed_mode(settings: Path = MANAGED_SETTINGS) -> str:
    data = _json(settings.read_text(encoding="utf-8")) if settings.is_file() else None
    perms = data.get("permissions") if isinstance(data, dict) else None
    mode = perms.get("defaultMode") if isinstance(perms, dict) else None
    return mode if isinstance(mode, str) else ""


def live_settings_path() -> Path:
    return Path.home() / ".claude/settings.json"


def mode_refusals(managed: str, live: str) -> list[str]:
    if managed in REFUSED_MODES or managed not in ALLOWED_MODES:
        return [
            f"managed permissions.defaultMode {managed or '(unset)'!r} is not an allowed launch mode "
            f"({', '.join(ALLOWED_MODES)}; {', '.join(REFUSED_MODES)} are always refused)"
        ]
    if live != managed:
        return [
            f"live ~/.claude/settings.json defaultMode {live or '(unset)'!r} differs from the managed {managed!r}; "
            "apply the managed settings (`mise dotfiles apply`) first"
        ]
    return []


def worktree_for(porcelain: str, slug: str) -> tuple[str, str]:
    """(worktree path, main checkout) for branch wt/<slug> from `git worktree list --porcelain`."""
    main, found = "", ""
    for block in porcelain.strip().split("\n\n"):
        fields = dict(
            [*line.split(" ", 1), ""][:2] for line in block.splitlines() if line
        )
        main = main or fields.get("worktree", "")
        if fields.get("branch") == f"refs/heads/wt/{slug}":
            found = fields.get("worktree", "")
    return found, main


def _valid_template_value(value: object, pattern: str | None = None) -> str:
    """Return an error message if `value` fails the strict template argument allowlist, else empty string."""
    if not isinstance(value, str) or not value:
        return "value must be a non-empty string"
    if len(value) > TEMPLATE_ARG_MAX_LEN:
        return f"value exceeds {TEMPLATE_ARG_MAX_LEN} characters"
    if not TEMPLATE_ARG_VALUE.fullmatch(value):
        return f"value {value!r} must match {TEMPLATE_ARG_VALUE.pattern}"
    path = Path(value)
    if path.is_absolute() or ".." in path.parts:
        return f"value {value!r} must be relative without path traversal"
    if pattern is not None and not re.fullmatch(pattern, value):
        return f"value {value!r} does not match template pattern {pattern!r}"
    return ""


def _validate_template_entry(entry: dict, slug: str, prompt_text: str) -> list[str]:
    reasons: list[str] = []
    if "harness" in entry:
        pinned = entry.get("harness")
        if not isinstance(pinned, str) or pinned not in CONCRETE_HARNESSES:
            reasons.append(
                f"queue entry for {slug} has unknown harness {pinned!r} "
                f"(expected {', '.join(CONCRETE_HARNESSES)})"
            )
    tpl = entry.get("template")
    if "template" in entry and not isinstance(tpl, bool):
        reasons.append(f"queue entry for {slug} field 'template' must be a boolean")
        return reasons
    if tpl is not True:
        if "args" in entry:
            reasons.append(
                f"queue entry for {slug} declares args without template: true"
            )
        return reasons
    args_spec = entry.get("args")
    if not isinstance(args_spec, dict) or not args_spec:
        reasons.append(
            f"template queue entry for {slug} must declare a non-empty args map"
        )
        return reasons
    declared: set[str] = set()
    for key, spec in args_spec.items():
        if not isinstance(key, str) or not TEMPLATE_ARG_KEY.fullmatch(key):
            reasons.append(
                f"queue entry for {slug} has invalid arg key {key!r} "
                f"(must match {TEMPLATE_ARG_KEY.pattern})"
            )
            continue
        if not isinstance(spec, dict) or not set(spec).issubset({"default", "pattern"}):
            reasons.append(
                f"queue entry for {slug} arg {key} spec must be a map of optional default/pattern"
            )
            continue
        declared.add(key)
        pat: str | None = None
        if "pattern" in spec:
            raw_pat = spec["pattern"]
            if not isinstance(raw_pat, str) or not raw_pat:
                reasons.append(
                    f"queue entry for {slug} arg {key} pattern must be a non-empty string"
                )
            else:
                try:
                    re.compile(raw_pat)
                    pat = raw_pat
                except re.error as exc:
                    reasons.append(
                        f"queue entry for {slug} arg {key} has invalid pattern {raw_pat!r}: {exc}"
                    )
        if "default" in spec:
            err = _valid_template_value(spec["default"], pat)
            if err:
                reasons.append(f"queue entry for {slug} arg {key} default: {err}")
    if prompt_text.strip():
        for match in ANY_PLACEHOLDER.finditer(prompt_text):
            pname = match.group(1)
            if not TEMPLATE_ARG_KEY.fullmatch(pname) or pname not in declared:
                reasons.append(
                    f"prompt {ROSTER_REL}/prompts/{slug}.md uses undeclared placeholder {{{{{pname}}}}}"
                )
    return reasons


def roster_entry(repo_root: Path, slug: str) -> tuple[dict | None, list[str]]:
    """The committed queue entry for `slug` and the reasons it cannot launch: queued in ROSTER_REL/queue.json, a
    non-empty prompts/<slug>.md that names its handoff, and a handoff that is a repository-relative committed file."""
    roster = repo_root / ROSTER_REL
    queue_file = roster / "queue.json"
    queue = (
        _json(queue_file.read_text(encoding="utf-8")) if queue_file.is_file() else None
    )
    entries = queue.get("queued") if isinstance(queue, dict) else None
    entry = next(
        (
            e
            for e in (entries if isinstance(entries, list) else [])
            if isinstance(e, dict) and e.get("slug") == slug
        ),
        None,
    )
    if entry is None:
        return None, [
            f"{slug} is not queued in the committed roster {ROSTER_REL}/queue.json (queue it with a PR)"
        ]
    reasons = []
    handoff = entry.get("handoff") if isinstance(entry.get("handoff"), str) else ""
    rel = Path(handoff)
    if (
        not handoff
        or rel.is_absolute()
        or ".." in rel.parts
        or not (repo_root / rel).is_file()
    ):
        reasons.append(
            f"queue entry for {slug} names no committed repository handoff file ({handoff or 'none'})"
        )
    prompt = roster / "prompts" / f"{slug}.md"
    text = prompt.read_text(encoding="utf-8") if prompt.is_file() else ""
    if not text.strip():
        reasons.append(f"prompt {ROSTER_REL}/prompts/{slug}.md is missing or empty")
    elif handoff and handoff not in text:
        reasons.append(
            f"prompt {ROSTER_REL}/prompts/{slug}.md does not name its handoff {handoff}"
        )
    reasons.extend(_validate_template_entry(entry, slug, text))
    return (entry if not reasons else None), reasons


def roster_errors(repo_root: Path) -> list[str]:
    """Every committed queue entry must be launchable as far as the repository goes (doctor row)."""
    queue_file = repo_root / ROSTER_REL / "queue.json"
    queue = (
        _json(queue_file.read_text(encoding="utf-8")) if queue_file.is_file() else None
    )
    entries = queue.get("queued") if isinstance(queue, dict) else None
    if not isinstance(entries, list):
        return [f"{ROSTER_REL}/queue.json is missing or has no queued list"]
    errors = []
    for e in entries:
        slug = e.get("slug") if isinstance(e, dict) else None
        if not isinstance(slug, str) or not SLUG.fullmatch(slug):
            errors.append(f"{ROSTER_REL}/queue.json: bad entry {e!r}")
            continue
        errors.extend(roster_entry(repo_root, slug)[1])
    return errors


class Plan:
    def __init__(self, slug: str) -> None:
        self.slug = slug
        self.reasons: list[str] = []
        self.worktree = ""
        self.plan_id = ""
        self.prompt = Path()
        self.prompt_sha = ""
        self.prompt_text = ""
        self.handoff = ""
        self.mode = ""
        self.harness = "claude"
        self.template = False
        self.args: dict[str, str] = {}
        self.space = ""
        self.repo = ""
        self.target = "host"
        self.checkout = ""
        self.resume = False
        self.replace = False
        self.guest_pids: list[int] = []
        self.folder = ""
        self.reason = ""
        self.finished: list[str] = []
        self.busy_tabs: list[str] = []
        self.warnings: list[str] = []

    def refuse(self, reason: str) -> None:
        self.reasons.append(reason)


def _resolve_template_args(plan: Plan, entry: dict, raw_args: Sequence[str]) -> None:
    if entry.get("template") is not True:
        if raw_args:
            plan.refuse(
                f"{plan.slug} is not a template stream and accepts no --arg flags"
            )
        return
    plan.template = True
    raw_spec = entry.get("args")
    args_spec = raw_spec if isinstance(raw_spec, dict) else {}
    provided: dict[str, str] = {}
    for item in raw_args:
        if "=" not in item:
            plan.refuse(f"--arg {item!r} must use KEY=VALUE form")
            continue
        key, val = item.split("=", 1)
        if not TEMPLATE_ARG_KEY.fullmatch(key):
            plan.refuse(f"--arg key {key!r} must match {TEMPLATE_ARG_KEY.pattern}")
            continue
        if key not in args_spec:
            plan.refuse(f"--arg key {key!r} is not declared by template {plan.slug}")
            continue
        if key in provided:
            plan.refuse(f"duplicate --arg key {key!r}")
            continue
        spec = args_spec[key] if isinstance(args_spec[key], dict) else {}
        pat = spec.get("pattern") if isinstance(spec.get("pattern"), str) else None
        err = _valid_template_value(val, pat)
        if err:
            plan.refuse(f"--arg {key}: {err}")
            continue
        provided[key] = val
    resolved: dict[str, str] = {}
    for key, spec in args_spec.items():
        if key in provided:
            resolved[key] = provided[key]
        elif isinstance(spec, dict) and "default" in spec:
            pat = spec.get("pattern") if isinstance(spec.get("pattern"), str) else None
            err = _valid_template_value(spec["default"], pat)
            if err:
                plan.refuse(f"template arg {key} default: {err}")
            else:
                resolved[key] = str(spec["default"])
        else:
            plan.refuse(f"template {plan.slug} requires --arg {key}=VALUE")
    if len(resolved) == len(args_spec):
        plan.args = resolved
        rendered = TEMPLATE_PLACEHOLDER.sub(
            lambda m: resolved.get(m.group(1), m.group(0)), plan.prompt_text
        )
        plan.prompt_text = rendered
        plan.prompt_sha = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        if plan.handoff and plan.handoff not in plan.prompt_text:
            plan.refuse(
                f"rendered prompt for {plan.slug} no longer names its handoff {plan.handoff}"
            )


def _caller_agent(runner: Runner, terminals: Sequence[dict]) -> str:
    me = os.environ.get("HC_TERMINAL_ID", "")
    if not me:
        return ""
    for t in terminals:
        if str(t.get("address") or "") == me:
            agent = t.get("agent")
            if isinstance(agent, str) and agent:
                return agent
    code, out = runner(["hc", "get", me, "--json"])
    detail = _json(out) if code == 0 else None
    status = detail.get("status") if isinstance(detail, dict) else None
    app = status.get("app") if isinstance(status, dict) else None
    return app if isinstance(app, str) else ""


def repos_path(*parts: str) -> Path | None:
    """A path under the declared repos root (DOTFILES_REPOS_ROOT); None when the root is not declared."""
    root = os.environ.get("DOTFILES_REPOS_ROOT", "").strip()
    return Path(root, OWNER, *parts) if root else None


def _origin_refusal(runner: Runner, path: str) -> str:
    code, origin = runner(["git", "-C", path, "config", "--get", "remote.origin.url"])
    if code != 0 or not ORIGIN.match(origin.strip()):
        return f"{path} has origin {origin.strip() or '(none)'}; only github.com/{OWNER} repositories launch"
    return ""


def repo_space(runner: Runner, repo: str) -> tuple[str, str]:
    """(space id, error) of the local herdr space named `repo`; both empty when none exists yet."""
    code, out = runner(["herdr-app", "ls"])
    data = _json(out) if code == 0 else None
    spaces = data.get("spaces") if isinstance(data, dict) else None
    if not isinstance(spaces, list):
        return "", "`herdr-app ls` failed or has no spaces list; herdr must be running"
    ids = [
        str(s.get("id"))
        for s in spaces
        if isinstance(s, dict) and s.get("name") == repo and not s.get("machine")
    ]
    if len(ids) > 1:
        return (
            "",
            f"{len(ids)} herdr spaces are named {repo}; keep one (1:1 space to repository)",
        )
    return (ids[0] if ids else ""), ""


def check(
    slug: str,
    *,
    caller: Path,
    space: str = "",
    runner: Runner = run,
    repo_root: Path = REPO,
    managed_settings: Path = MANAGED_SETTINGS,
    live_settings: Path | None = None,
    load: float | None = None,
    cores: int | None = None,
    signals: dict | None = None,
    soft_warn_tabs: int = SOFT_WARN_AGENT_TABS,
    reason: str = "",
    now_ns: int | None = None,
    harness: str = "auto",
    template_args: Sequence[str] = (),
    resume: bool = False,
    replace: bool = False,
    repo: str = "",
    target: str = "host",
    prompt: str = "",
) -> Plan:
    """Evaluate every precondition; the plan carries all refusal reasons, not only the first."""
    plan = Plan(slug)
    plan.reason = reason.strip()
    if harness not in HARNESSES:
        plan.refuse(f"--harness {harness!r} must be one of {', '.join(HARNESSES)}")
    if not SLUG.fullmatch(slug):
        plan.refuse(f"slug {slug!r} must match {SLUG.pattern}")
        return plan
    entry: dict | None = None
    if repo:
        # Repository mode: the session belongs to another repository, so the dotfiles roster does not apply; the
        # prompt is given at launch and its sha256 goes into the launch record.
        plan.repo, plan.target, plan.prompt_text = repo, target, prompt.strip()
        plan.prompt_sha = hashlib.sha256(plan.prompt_text.encode("utf-8")).hexdigest()
        checkout = repos_path(repo) if REPO_NAME.fullmatch(repo) else None
        if target == "container" and not CONTAINER_REPO.fullmatch(repo):
            plan.refuse(
                f"--repo {repo!r} cannot be a project guest (container:shell takes lowercase letters, digits and '-')"
            )
        if target not in TARGETS:
            plan.refuse(f"--target {target!r} must be one of {', '.join(TARGETS)}")
        plan.resume, plan.replace = resume, replace
        if (resume or replace) and target != "container":
            plan.refuse("--resume and --replace apply to --target container only")
        if not plan.prompt_text and not resume:
            plan.refuse("--repo needs a non-empty --prompt (or --resume)")
        elif plan.prompt_text.startswith("-"):
            plan.refuse(
                "--prompt must not start with '-' (container:rc would read it as a flag)"
            )
        elif len(plan.prompt_text) > REPO_PROMPT_MAX:
            plan.refuse(f"--prompt exceeds {REPO_PROMPT_MAX} characters")
        if template_args:
            plan.refuse("--arg applies to roster template streams, not --repo sessions")
        if space:
            plan.refuse(
                "--space cannot be combined with --repo (the space is the repository's)"
            )
        if checkout is None:
            plan.refuse(
                f"--repo {repo!r} is invalid or DOTFILES_REPOS_ROOT is not declared"
            )
        elif not (checkout / ".git").exists():
            plan.refuse(f"{checkout} is not a checkout of {OWNER}/{repo}")
        else:
            plan.checkout = str(checkout)
            caller = checkout
        if plan.reasons:
            return plan
        if harness in ("agy", "codex") and target == "container":
            plan.refuse(
                "--target container runs Claude (container:rc); --harness must be auto or claude"
            )
    else:
        entry, reasons = roster_entry(repo_root, slug)
        plan.reasons.extend(reasons)
    if entry is not None:
        plan.prompt = repo_root / ROSTER_REL / "prompts" / f"{slug}.md"
        plan.prompt_text = plan.prompt.read_text(encoding="utf-8")
        plan.prompt_sha = hashlib.sha256(plan.prompt_text.encode("utf-8")).hexdigest()
        plan.handoff = str(entry.get("handoff"))
        _resolve_template_args(plan, entry, template_args)
    elif (
        template_args
        and not repo
        and not any("is not a template" in r for r in plan.reasons)
    ):
        if any("is not queued" in r for r in plan.reasons):
            pass
        else:
            plan.refuse(f"{slug} cannot accept --arg while roster entry is invalid")

    # Worktree: wt/<slug> of the caller's repository, PLAN_ID pinned.
    code, porcelain = runner(
        ["git", "-C", str(caller), "worktree", "list", "--porcelain"]
    )
    worktree, main = (
        worktree_for(porcelain, slug)
        if code == 0 and plan.target == "host"
        else ("", "")
    )
    if plan.target == "container":
        # The session runs in the project container, so there is no host worktree: the tab opens in the checkout.
        plan.folder = plan.checkout
        origin_refusal = _origin_refusal(runner, plan.checkout) if plan.checkout else ""
        if origin_refusal:
            plan.refuse(origin_refusal)
    elif code != 0:
        plan.refuse(f"{caller} is not in a git repository (git worktree list failed)")
    elif not worktree:
        plan.refuse(
            f"no worktree on branch wt/{slug}; create it with `mise run worktree:new {slug}`"
        )
    elif _real(worktree) == _real(main):
        plan.refuse(
            f"wt/{slug} is checked out in the main checkout {main}, not a worktree"
        )
    else:
        plan.worktree = plan.folder = worktree
        origin_refusal = _origin_refusal(runner, worktree)
        if origin_refusal:
            plan.refuse(origin_refusal)
        handoff = [plan.handoff] if plan.handoff else []
        plan.reasons.extend(session_config_refusals(runner, worktree, main, handoff))
        local = Path(worktree) / "mise.local.toml"
        pin = (
            PLAN_PIN.search(local.read_text(encoding="utf-8"))
            if local.is_file()
            else None
        )
        if not pin:
            plan.refuse(f"{local} pins no PLAN_ID; worktree:new pins it")
        elif not all(
            LOCAL_TOML_LINE.fullmatch(line)
            for line in local.read_text(encoding="utf-8").splitlines()
        ):
            plan.refuse(
                f"{local} holds more than the [env] PLAN_ID pin (and optional GITHUB_ISSUE) that worktree:new writes"
            )
        else:
            plan.plan_id = pin.group(1)

    # Live tabs: no duplicate, busy count for admission, space.
    code, out = runner(["hc", "ls", "--json"])
    listing = _json(out) if code == 0 else None
    terminals = local_terminals(listing)
    rows = listing.get("terminals") if isinstance(listing, dict) else None
    if not isinstance(rows, list):
        plan.refuse(
            "`hc ls --json` failed or has no terminals list; herdr must be running"
        )
    elif any(
        not isinstance(t, dict) or not t.get("address") or not t.get("state")
        for t in rows
    ):
        plan.refuse(
            "`hc ls --json` has a row without address or state; cannot count tabs safely"
        )
    else:
        if any(tab_name(t.get("where")) == slug for t in terminals):
            plan.refuse(f"a live tab is already named {slug}")
        tabs: list[tuple[str, str]] = []
        for t in terminals:
            cwd = _foreground_cwd(runner, str(t.get("address")))
            tabs.append((tab_name(t.get("where")), cwd))
            if not plan.worktree:
                continue
            if not cwd:
                plan.refuse(
                    f"cannot read foreground.cwd of {t.get('address')} (`hc get` failed)"
                )
            elif _inside(cwd, plan.worktree):
                plan.refuse(
                    f"{tab_name(t.get('where'))} ({t.get('address')}) already sits in {plan.worktree} "
                    f"(foreground.cwd {cwd})"
                )
        finished_refusal(plan, runner, caller, tabs, now_ns)
        plan.busy_tabs = busy_agent_tabs(terminals)
    if plan.target == "container" and plan.checkout:
        # A container session survives its terminal: the guest process list is the duplicate check (a session
        # name must match exactly, because project guests share one process list).
        pids, why = guest_sessions(runner, plan.repo, slug)
        plan.guest_pids = pids
        if why:
            plan.refuse(why)
        elif pids and not plan.replace:
            plan.refuse(
                f"a Claude session named {slug} already runs in proj-{plan.repo} (pid {', '.join(map(str, pids))}); "
                "pass --replace to end it (verified by its own session name) and start the new one"
            )
    if repo:
        # 1:1 space to repository: reuse the space named after the repo, else launch() creates it.
        plan.space, space_error = repo_space(runner, repo)
        if space_error:
            plan.refuse(space_error)
    else:
        plan.space = space or _caller_space(runner)
        if not plan.space:
            plan.refuse(
                "no herdr space: run from a herdr tab (HC_TERMINAL_ID) or pass --space <id>"
            )

    # Capacity: a free gate lane (WIP) plus resource-bound admission on the gate_slot signals. A
    # pressure-only admission closure goes to resource_admission (so the safety floor can apply);
    # no free lane, unrecognised status, and a failed --status stay hard refusals here.
    code, out = runner([sys.executable, "-I", "-B", str(GATE_SLOT), "--status"])
    gate_signals = parse_gate_signals(out) if code == 0 else {}
    ok, why = (
        parse_gate_status(out)
        if code == 0
        else (False, f"gate:slot --status exited {code}")
    )
    gate_pressure_reason = ""
    if not ok:
        if "do not admit work" in why:
            gate_pressure_reason = why
        else:
            plan.refuse(why)
    if load is None and signals and isinstance(signals.get("load"), (int, float)):
        load = float(signals["load"])
    if load is None:
        try:
            # DOTFILES_GATE_LOAD is gate_slot.py's test stub (dotfiles-sanctioned drops it on real launches).
            stub = os.environ.get("DOTFILES_GATE_LOAD", "")
            load = float(stub) if stub else os.getloadavg()[0]
        except OSError:  # one class per clause: ruff's py314 target would drop tuple parentheses (3.9 SyntaxError)
            load = None
        except ValueError:
            load = None
    cores = cores or os.cpu_count() or 1
    effective_signals = dict(gate_signals)
    if signals:
        effective_signals.update(signals)
    refusals, warnings = resource_admission(
        len(plan.busy_tabs),
        load=load,
        cores=cores,
        signals=effective_signals,
        busy_tabs=plan.busy_tabs,
        gate_pressure_reason=gate_pressure_reason,
        soft_warn_tabs=soft_warn_tabs,
    )
    for reason in refusals:
        plan.refuse(reason)
    plan.warnings.extend(warnings)

    # Resolve harness: explicit concrete flag > entry-pinned harness > calling tab > claude default.
    if harness in CONCRETE_HARNESSES:
        plan.harness = harness
    elif (
        entry is not None
        and isinstance(entry.get("harness"), str)
        and entry["harness"] in CONCRETE_HARNESSES
    ):
        plan.harness = entry["harness"]
    else:
        caller_app = _caller_agent(runner, terminals) if isinstance(rows, list) else ""
        plan.harness = AGENT_TO_HARNESS.get(caller_app, "claude")
    if plan.target == "container":
        plan.harness = "claude"

    # Mode: Claude launches require managed defaultMode matched by live settings.
    if plan.harness == "claude":
        plan.mode = managed_mode(managed_settings)
        live_path = live_settings or live_settings_path()
        plan.reasons.extend(mode_refusals(plan.mode, managed_mode(live_path)))
    return plan


def session_config_refusals(
    runner: Runner, worktree: str, main: str, handoff: Sequence[str] = ()
) -> list[str]:
    """Refusals when the worktree's session configuration (PROTECTED_PATHS) or the stream's handoff, which the new
    session reads from the worktree, is not the main checkout's HEAD."""
    names = ", ".join((*PROTECTED_PATHS, *handoff))
    code, base = runner(["git", "-C", main, "rev-parse", "--verify", "HEAD"])
    if code != 0 or not base.strip():
        return [f"cannot read the main checkout's HEAD in {main}"]
    reasons = []
    code, _ = runner(
        [
            "git",
            "-C",
            worktree,
            "diff",
            "--quiet",
            base.strip(),
            "--",
            *PROTECTED_PATHS,
            *handoff,
        ]
    )
    if code != 0:
        reasons.append(
            f"{worktree}: {names} differ from the main checkout's HEAD (committed or not); launch before editing them, and fast-forward the main checkout if origin moved"
        )
    code, out = runner(
        [
            "git",
            "-C",
            worktree,
            "ls-files",
            "--others",
            "--",
            *PROTECTED_PATHS,
            *MISE_CONFIG_SPECS,
            *handoff,
        ]
    )
    extra = [f for f in out.splitlines() if f and f != PLAN_PIN_FILE]
    if code != 0 or extra:
        reasons.append(
            f"{worktree}: untracked or git-ignored session or mise config files: "
            f"{' '.join(extra[:5]) or 'git ls-files failed'} (only {PLAN_PIN_FILE} with the PLAN_ID pin is allowed)"
        )
    code, flags = runner(
        ["git", "-C", worktree, "ls-files", "-v", "--", *PROTECTED_PATHS, *handoff]
    )
    hidden = (
        [ln[2:] for ln in flags.splitlines() if ln[:1].islower() or ln[:1] == "S"]
        if code == 0
        else ["?"]
    )
    if hidden:
        reasons.append(
            f"{worktree}: assume-unchanged or skip-worktree hides edits under {names}: {' '.join(hidden[:5])}"
        )
    return reasons


def _foreground_cwd(runner: Runner, address: str) -> str:
    """The tab's live directory (`foreground.cwd`); empty when unreadable. Never the top-level `cwd`, which is the
    folder the tab was opened in."""
    code, out = runner(["hc", "get", address, "--json"])
    detail = _json(out) if code == 0 else None
    fg = detail.get("foreground") if isinstance(detail, dict) else None
    cwd = fg.get("cwd") if isinstance(fg, dict) else None
    return cwd if isinstance(cwd, str) else ""


def _foreground_argv(runner: Runner, address: str) -> list[str]:
    code, out = runner(["hc", "get", address, "--json"])
    info = _json(out) if code == 0 else None
    fg = info.get("foreground") if isinstance(info, dict) else None
    argv = fg.get("argv") if isinstance(fg, dict) else None
    return [str(a) for a in argv] if isinstance(argv, list) else []


def _is_launched_claude(argv: Sequence[str], slug: str) -> bool:
    """The foreground process is the Claude this launcher started: a claude executable carrying --name <slug>."""
    named = any(
        a == "--name" and i + 1 < len(argv) and argv[i + 1] == slug
        for i, a in enumerate(argv)
    )
    return named and any(Path(a).name == "claude" for a in argv[:2])


def _is_launched_agy(argv: Sequence[str]) -> bool:
    """Foreground process is interactive `agy -i <prompt>` (never `-p`/`--print`/`--prompt`/`acp` per D18)."""
    items = [str(a) for a in argv]
    if not any(Path(a).name == "agy" for a in items[:2]):
        return False
    has_interactive = False
    skip_next = False
    for idx, item in enumerate(items):
        if idx == 0 or (idx == 1 and Path(items[0]).name != "agy"):
            continue
        if skip_next:
            skip_next = False
            continue
        if item in ("-i", "--prompt-interactive"):
            has_interactive = True
            skip_next = True
            continue
        if item.startswith("--prompt-interactive="):
            has_interactive = True
            continue
        if item in ("-p", "--print", "--prompt", "acp") or item.startswith(
            ("--print=", "--prompt=")
        ):
            return False
    return has_interactive


def _is_launched_codex(argv: Sequence[str]) -> bool:
    """Foreground process is watched `codex --no-daemon`."""
    items = [str(a) for a in argv]
    if not any(Path(a).name == "codex" for a in items[:2]):
        return False
    start = 1 if Path(items[0]).name == "codex" else 2
    return any(a == "--no-daemon" for a in items[start:])


def _is_launched_agent(plan: Plan, argv: Sequence[str]) -> tuple[bool, str]:
    if plan.harness == "agy":
        if _is_launched_agy(argv):
            return True, ""
        return (
            False,
            f"foreground process {' '.join(argv[:3]) or '(unknown)'} is not agy -i",
        )
    if plan.harness == "codex":
        if _is_launched_codex(argv):
            return True, ""
        return (
            False,
            f"foreground process {' '.join(argv[:3]) or '(unknown)'} is not codex --no-daemon",
        )
    if _is_launched_claude(argv, plan.slug):
        return True, ""
    return (
        False,
        f"foreground process {' '.join(argv[:3]) or '(unknown)'} is not claude --name {plan.slug}",
    )


def _caller_space(runner: Runner) -> str:
    me = os.environ.get("HC_TERMINAL_ID", "")
    if not me:
        return ""
    code, out = runner(["hc", "get", me, "--json"])
    detail = _json(out) if code == 0 else None
    labels = detail.get("labels") if isinstance(detail, dict) else None
    space = labels.get("herdr.space") if isinstance(labels, dict) else None
    return space if isinstance(space, str) else ""


def agent_argv(plan: Plan) -> list[str]:
    if plan.target == "container":
        # container:rc needs a TTY, so it is the tab's own argv; mise loads it from the pinned export this module runs
        # from (REPO), never from the editable checkout.
        return [
            "mise", "-C", str(REPO), "run", "container:rc",
            "--project", project_arg(plan.repo), "--name", plan.slug,
            *(["--resume"] if plan.resume else []), *([plan.prompt_text] if plan.prompt_text else []),
        ]  # fmt: skip
    prompt = (
        plan.prompt_text.rstrip()
        + "\n\n"
        + FOOTER.format(worktree=plan.worktree, slug=plan.slug)
    )
    if plan.harness == "agy":
        return ["agy", "-i", prompt]
    if plan.harness == "codex":
        return ["codex", "--no-daemon", prompt]
    return ["claude", "--name", plan.slug, "--permission-mode", plan.mode, prompt]


claude_argv = agent_argv


def tab_new_argv(plan: Plan) -> list[str]:
    return [
        "herdr-app", "do", "tab.new",
        "--space", plan.space,
        "--name", plan.slug,
        "--folder", plan.folder or plan.worktree,
        "--focus", "false",
        "--argv", json.dumps(agent_argv(plan)),
    ]  # fmt: skip


def project_arg(repo: str) -> str:
    """The `-p/--project` selector of container:rc and container:shell: bare for dotfiles-v2, owner/repo otherwise."""
    return repo if repo == "dotfiles-v2" else f"{OWNER}/{repo}"


def guest_shell(repo: str, command: str) -> list[str]:
    # container:shell is a dotfiles-v2 task and the caller's directory is another repo's checkout, so it runs from
    # the pinned export (REPO), never from the editable checkout.
    return [
        "mise", "-C", str(REPO), "run", "-q", "container:shell", "--target", "pc", "--host", "pc",
        "-p", project_arg(repo), command,
    ]  # fmt: skip


def kill_command(pid: int, name: str) -> str:
    """Guest command that signals `pid` only while its own args still name the session (guards against pid reuse);
    `name` is a validated slug, so it is safe to embed."""
    return (
        f"tr '\\0' ' ' < /proc/{int(pid)}/cmdline | grep -Eq ' --name {name} --remote-control {name}( |$)' "
        f"&& kill -TERM {int(pid)}"
    )


def session_pids(ps_output: str, name: str) -> list[int]:
    """Pids of `claude` processes whose own args name the session `name` (`--name <name> --remote-control <name>`).
    Project guests share one process list, so a match always includes the name, never just `claude`."""
    pids = []
    for line in ps_output.splitlines():
        tokens = line.split()
        if (
            len(tokens) < 6
            or not tokens[0].isdigit()
            or Path(tokens[1]).name != "claude"
        ):
            continue
        args = tokens[2:]
        if "--" in args:  # the free-form prompt follows `--`; its words are not flags
            args = args[: args.index("--")]
        named = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--name"]
        remote = [
            args[i + 1] for i in range(len(args) - 1) if args[i] == "--remote-control"
        ]
        if named == [name] and remote == [name]:
            pids.append(int(tokens[0]))
    return pids


def guest_sessions(runner: Runner, repo: str, name: str) -> tuple[list[int], str]:
    code, out = runner(guest_shell(repo, "ps -eo pid=,args="))
    if code != 0:
        return (
            [],
            f"cannot read the processes of proj-{repo} (container:shell exited {code}); is the guest up?",
        )
    return session_pids(out, name), ""


def end_guest_session(plan: Plan, runner: Runner, wait: float = 30.0) -> str:
    """End the old guest session by its verified pid (kill -TERM, never a name pattern) and wait for it to exit;
    empty on success, else why a second session must not start."""
    pids, why = guest_sessions(runner, plan.repo, plan.slug)
    for pid in pids:
        # A failed kill means the process already exited or is no longer that session; the re-read below decides.
        runner(guest_shell(plan.repo, kill_command(pid, plan.slug)))
    deadline = time.monotonic() + wait
    while not why:
        pids, why = guest_sessions(runner, plan.repo, plan.slug)
        if not pids and not why:
            return ""
        if time.monotonic() >= deadline:
            return f"session {plan.slug} (pid {', '.join(map(str, pids))}) still runs {wait:g}s after kill -TERM"
        time.sleep(VERIFY_POLL)
    return why


def space_new_argv(plan: Plan) -> list[str]:
    """Create the repository's space (its default shell tab included); the agent tab is added with tab.new."""
    return [
        "herdr-app", "do", "space.new",
        "--name", plan.repo,
        "--folder", plan.checkout,
        "--focus", "false",
    ]  # fmt: skip


def window_owned(runner: Runner, terminal: str, space: str) -> str:
    """Empty when `terminal` belongs to the window in `space` (no parent, so it outlives the caller), else why not."""
    code, out = runner(["hc", "get", terminal, "--json"])
    detail = _json(out) if code == 0 else None
    if not isinstance(detail, dict):
        return f"cannot read {terminal} (`hc get` failed)"
    labels = _dict(detail.get("labels"))
    if detail.get("parent"):
        return f"{terminal} is a child of {detail['parent']}"
    if labels.get("herdr.space") != space:
        return f"{terminal} is in space {labels.get('herdr.space') or '(none)'}, not {space}"
    return ""


def _stamp() -> str:
    ns = time.time_ns()
    local = datetime.datetime.fromtimestamp(ns // 1_000_000_000).astimezone()
    return f"{local.strftime('%Y%m%dT%H%M%S')}.{ns % 1_000_000_000:09d}{local.strftime('%z')}"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""


def verify(
    plan: Plan, terminal: str, runner: Runner, deadline: float
) -> tuple[bool, str]:
    """Wait until the new tab is verifiably the session: a host tab runs the harness in the worktree (foreground.cwd)
    and shows the pointer; a container tab has a claude process of that exact name in the guest."""
    container = plan.target == "container"
    last = "no reading yet"
    while True:
        if container:
            # Positive evidence: the guest runs a claude process carrying this exact session name (mise's own
            # echo of the command line, or a wrapper shell, never counts).
            pids, why = guest_sessions(runner, plan.repo, plan.slug)
            if pids:
                return (
                    True,
                    f"{terminal} runs {plan.slug} in proj-{plan.repo} (pid {pids[0]})",
                )
            last = why or f"no claude session named {plan.slug} in proj-{plan.repo} yet"
        else:
            cwd = _foreground_cwd(runner, terminal)
            argv = _foreground_argv(runner, terminal)
            matched, mismatch = _is_launched_agent(plan, argv)
            if not (cwd and _real(cwd) == _real(plan.worktree)):
                last = f"foreground.cwd {cwd or '(unknown)'} is not {plan.worktree}"
            elif not matched:
                last = mismatch
            else:
                code, screen = runner(["hc", "read", terminal])
                if code == 0 and MARKER in screen:
                    return True, f"{terminal} runs in {cwd} and shows the prompt"
                last = f"foreground.cwd {cwd}; prompt not on screen yet"
        if time.monotonic() >= deadline:
            return False, last
        time.sleep(VERIFY_POLL)


def finished_refusal(
    plan: Plan,
    runner: Runner,
    caller: Path,
    tabs: Sequence[tuple[str, str]],
    now_ns: int | None,
) -> None:
    """Refuse a new slug while another worktree has waited finished-unshipped for over an hour (re-ship first).
    `--reason` overrides it; the waiting worktrees still go to the launch record."""
    facts, error = stream_state.collect(runner, caller)
    if error:
        plan.finished = [f"unknown: {error}"]
        if not plan.reason:
            plan.refuse(
                f"cannot tell whether finished work waits ({error}); retry when it reads, or pass "
                '--reason "<why>" to launch anyway'
            )
        return
    now = time.time_ns() if now_ns is None else now_ns
    waiting = [
        stream_state.describe(f)
        for f in stream_state.finished_waiting(facts, tabs, now, exclude=plan.slug)
    ]
    plan.finished = waiting
    if waiting and not plan.reason:
        plan.refuse(
            f"finished-unshipped worktree(s) waiting over {stream_state.FINISHED_WAIT_SECONDS // 3600} h; re-ship "
            "them first (`~/.local/bin/dotfiles-sanctioned pr:reship <worktree>`, adding --title and --body-file "
            'when it has no open PR) or pass --reason "<why>": ' + "; ".join(waiting)
        )


def launch(
    plan: Plan, runner: Runner = run, verify_seconds: float = VERIFY_SECONDS
) -> int:
    settings = live_settings_path()
    before = _sha(settings) if plan.harness == "claude" else ""
    if plan.repo and not plan.space:
        plan.space, why = repo_space(
            runner, plan.repo
        )  # re-read: another launch may have created it
        if why:
            sys.stderr.write(f"agents:launch: not started: {why}\n")
            return EX_FAILED
    if plan.guest_pids:
        ended = end_guest_session(plan, runner)
        if ended:
            sys.stderr.write(f"agents:launch: not started: {ended}\n")
            return EX_FAILED
    if plan.repo and not plan.space:
        code, out = runner(space_new_argv(plan))
        made = _json(out) if code == 0 else None
        space = made.get("space") if isinstance(made, dict) else None
        plan.space = str((space.get("id") if isinstance(space, dict) else space) or "")
        if not plan.space:
            sys.stderr.write(
                f"agents:launch: herdr-app space.new failed (exit {code}): {out.strip()[:300]}\n"
            )
            return EX_FAILED
    code, out = runner(tab_new_argv(plan))
    created = _json(out) if code == 0 else None
    terminal = str(created.get("terminal") or "") if isinstance(created, dict) else ""
    tab = str(created.get("tab") or "") if isinstance(created, dict) else ""
    if not terminal:
        sys.stderr.write(
            f"agents:launch: herdr-app tab.new failed (exit {code}): {out.strip()[:300]}\n"
        )
        ok, detail = False, "tab.new failed"
    else:
        seconds = verify_seconds * (
            CONTAINER_VERIFY_FACTOR if plan.target == "container" else 1
        )
        ok, detail = verify(plan, terminal, runner, time.monotonic() + seconds)
        orphaned = (
            window_owned(runner, terminal, plan.space) if ok and plan.repo else ""
        )
        if orphaned:
            ok, detail = False, orphaned
    settings_unchanged: bool | None = (
        (_sha(settings) == before) if plan.harness == "claude" else None
    )
    record = {
        "time": _stamp(),
        "slug": plan.slug,
        "harness": plan.harness,
        "template": plan.template,
        "args": plan.args,
        "terminal": terminal,
        "tab": tab,
        "space": plan.space,
        "session_name": plan.slug,
        "mode": plan.mode,
        "worktree": plan.worktree,
        "repo": plan.repo,
        "target": plan.target,
        "plan_id": plan.plan_id,
        "prompt": str(plan.prompt),
        "prompt_sha256": plan.prompt_sha,
        "verified": ok,
        "detail": detail,
        "settings_unchanged": settings_unchanged,
        "reason": plan.reason,
        "finished_unshipped": plan.finished,
        "busy_agent_tabs": plan.busy_tabs,
        "admission_warnings": plan.warnings,
    }
    log = state_dir() / "launches.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
    if settings_unchanged is False:
        sys.stderr.write(
            "agents:launch: ~/.claude/settings.json changed during the launch; check it for drift\n"
        )
    if not ok:
        sys.stderr.write(
            f"agents:launch: launch of {plan.slug} not verified: {detail}"
            + (
                f"; inspect tab {terminal} (`hc read {terminal}`) and close it before relaunching"
                if terminal
                else ""
            )
            + "\n"
        )
        return EX_FAILED
    detail_tail = f", mode {plan.mode}" if plan.mode else ""
    confirm = "; confirm it in ListAgents" if plan.harness == "claude" else ""
    sys.stdout.write(
        f"agents:launch: launched {plan.slug} ({plan.harness}) as {plan.slug} ({terminal}) in {plan.folder or plan.worktree}"
        f"{detail_tail}{confirm}. Logged to {log}\n"
    )
    return 0


# --- doctor row agent-tabs-launched-right -------------------------------------------------------------------------


def _git_branch(cwd: str) -> tuple[str, str]:
    """(branch, top level) of the checkout at `cwd`; empty strings when it is not one."""
    if not cwd or not os.path.isdir(cwd):
        return "", ""
    code, out = run(
        ["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD", "--show-toplevel"],
        timeout=15,
    )
    parts = out.split("\n") if code == 0 else []
    return (parts[0].strip(), parts[1].strip()) if len(parts) >= 2 else ("", "")


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else []


def argv_mode(argv: Sequence[str]) -> str:
    """The permission mode an argv asks for: a skip flag, `--permission-mode X` / `=X`, or empty."""
    items = [str(a) for a in argv]
    for flag in SKIP_FLAGS:
        if flag in items:
            return flag
    for i, item in enumerate(items):
        if item == "--permission-mode" and i + 1 < len(items):
            return items[i + 1]
        if item.startswith("--permission-mode="):
            return item.split("=", 1)[1]
    return ""


def audit(
    terminals: Sequence[dict],
    detail: Callable[[str], dict],
    branch: Callable[[str], tuple[str, str]] = _git_branch,
) -> list[str]:
    """Warnings for live local tabs: agents outside a wt/ worktree, Claude without --name or in a refused mode,
    and non-agent panes whose foreground.cwd sits inside a wt/ worktree."""
    warnings = []
    for t in terminals:
        address = str(t.get("address"))
        name = tab_name(t.get("where"))
        info = _dict(detail(address))
        fg = _dict(info.get("foreground"))
        cwd = str(fg.get("cwd") or "")
        pid = fg.get("pid")
        label = f"{name} ({address}, pid {pid})"
        on_branch, top = branch(cwd)
        if t.get("agent") in AGENT_APPS:
            if name not in COORDINATOR_TABS and not on_branch.startswith("wt/"):
                warnings.append(
                    f"{label}: foreground.cwd {cwd or '(unknown)'} is not a wt/ worktree "
                    f"(branch {on_branch or 'none'}); launch with `dotfiles-sanctioned agents:launch <slug>`"
                )
            if t.get("agent") == "claude-code":
                argv = _list(info.get("argv"))
                fg_argv = _list(fg.get("argv"))
                if "--name" not in argv and "--name" not in fg_argv:
                    warnings.append(
                        f"{label}: Claude was started without --name (ListAgents name differs)"
                    )
                mode = argv_mode(fg_argv or argv)
                if mode in SKIP_FLAGS or mode in REFUSED_MODES:
                    warnings.append(f"{label}: Claude runs in refused mode {mode}")
            elif t.get("agent") == "antigravity":
                argv = _list(info.get("argv"))
                fg_argv = _list(fg.get("argv"))
                mode = argv_mode(fg_argv or argv)
                if mode in SKIP_FLAGS:
                    warnings.append(f"{label}: Antigravity runs in refused mode {mode}")
        elif on_branch.startswith("wt/"):
            warnings.append(
                f"{label}: non-agent pane occupies worktree {top} (foreground.cwd {cwd}); pr:land will refuse it"
            )
    return warnings


def audit_live() -> tuple[list[str], str]:
    code, out = run(["hc", "ls", "--json"], timeout=30)
    data = _json(out) if code == 0 else None
    if not isinstance(data, dict):
        return [], "agent-tabs-launched-right skipped (hc unavailable)"
    terminals = local_terminals(data)

    def detail(address: str) -> dict:
        c, o = run(["hc", "get", address, "--json"], timeout=30)
        d = _json(o) if c == 0 else None
        return d if isinstance(d, dict) else {}

    warnings = [f"agent-tabs-launched-right: {w}" for w in audit(terminals, detail)]
    return warnings, f"{len(terminals)} live local tabs checked"


def live_tabs(runner: Runner = run) -> list[tuple[str, str]] | None:
    """(tab name, foreground.cwd) of every live local tab, or None when herdr cannot be read (stream_state input)."""
    code, out = runner(["hc", "ls", "--json"])
    data = _json(out) if code == 0 else None
    if not isinstance(data, dict) or not isinstance(data.get("terminals"), list):
        return None
    tabs = [
        (tab_name(t.get("where")), _foreground_cwd(runner, str(t.get("address"))))
        for t in local_terminals(data)
    ]
    # A tab whose foreground.cwd cannot be read may sit in any worktree: the state is unknown, not "no tab".
    return None if any(not cwd for _, cwd in tabs) else tabs


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agents:launch")
    parser.add_argument("slug")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--space", default="")
    parser.add_argument(
        "--repo",
        default="",
        help=f"repository name under {OWNER}: open the session as a tab in the herdr space named after it (created if missing)",
    )
    parser.add_argument(
        "--target",
        default="host",
        choices=TARGETS,
        help="--repo only: a wt/<slug> worktree on this host, or the project container",
    )
    parser.add_argument(
        "--prompt", default="", help="--repo only: the session's first prompt"
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="--target container only: continue the guest session's conversation (container:rc --resume)",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="--target container only: end a still-running guest session of that name first",
    )
    parser.add_argument(
        "--harness",
        default="auto",
        choices=HARNESSES,
        help="agent harness to launch (auto, agy, claude, codex)",
    )
    parser.add_argument(
        "--arg",
        action="append",
        default=[],
        dest="template_args",
        help="template placeholder substitution KEY=VALUE (repeatable; template streams only)",
    )
    parser.add_argument(
        "--reason",
        default="",
        help="launch although finished-unshipped worktrees wait; logged to launches.jsonl",
    )
    args = parser.parse_args(argv)
    if not args.repo and (
        args.prompt or args.target != "host" or args.resume or args.replace
    ):
        parser.error(
            "--prompt, --target, --resume and --replace apply only with --repo"
        )
    caller = Path(os.environ.get("DOTFILES_CALLER_DIR") or os.getcwd())
    trusted = os.environ.get("DOTFILES_TRUSTED_ROOT", "")
    if not trusted or _real(trusted) != _real(str(REPO)):
        sys.stderr.write(
            "agents:launch: refused: run it as `~/.local/bin/dotfiles-sanctioned agents:launch <slug>`; the roster is "
            f"read only from the pinned origin/main export (this copy is {REPO})\n"
        )
        return EX_REFUSED
    roster = state_dir()
    roster.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Serialise launches from the checks through verification, so two callers cannot both pass admission
    # or the duplicate check. The lock is released when this process exits.
    lock = (roster / ".launch.lock").open("a")
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                sys.stderr.write(
                    f"agents:launch: refused: another launch held {roster / '.launch.lock'} for {LOCK_WAIT_SECONDS:g}s\n"
                )
                return EX_REFUSED
            time.sleep(1)
    plan = check(
        args.slug,
        caller=caller,
        space=args.space,
        reason=args.reason,
        harness=args.harness,
        template_args=args.template_args,
        repo=args.repo,
        target=args.target,
        prompt=args.prompt,
        resume=args.resume,
        replace=args.replace,
    )
    if plan.reasons:
        sys.stderr.writelines(f"agents:launch: refused: {r}\n" for r in plan.reasons)
        return EX_REFUSED
    if plan.finished:
        sys.stdout.write(
            f"agents:launch: --reason {plan.reason!r} overrides waiting finished-unshipped work: "
            + "; ".join(plan.finished)
            + "\n"
        )
    for warning in plan.warnings:
        sys.stdout.write(f"agents:launch: warning: {warning}\n")
    if args.dry_run:
        sys.stdout.write("agents:launch: dry run, all preconditions hold; would run:\n")
        if plan.repo and not plan.space:
            sys.stdout.write(json.dumps(space_new_argv(plan)) + "\n")
        sys.stdout.write(json.dumps(tab_new_argv(plan)) + "\n")
        return 0
    return launch(plan)


if __name__ == "__main__":
    raise SystemExit(main())
