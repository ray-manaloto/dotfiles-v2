#!/usr/bin/env python3
# ruff: noqa: T201 -- this CLI prints the roster table, report and route receipts.
"""Dynamic free-model radar for the staffing policy.

Probes ``opencode models`` (the live free catalog), the models.dev catalog
(limits, pricing and release dates for the opencode provider) and bounded
announcement sources, merges them into a schema-validated roster, ranks live
free models with a documented score, diffs against the previous run and picks
one model per role.

Every probe failure is recorded as a route outcome (HTTP 429 is a cooling
skip) and never fails the command: the radar informs, it never blocks.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

_IMPL_ROOT = Path(__file__).resolve().parents[2]
_GENERATED_LIB = _IMPL_ROOT / "unix/home/.config/mise/lib"
if str(_GENERATED_LIB) not in sys.path:
    sys.path.insert(0, str(_GENERATED_LIB))

import orjson  # noqa: E402

from dotfiles_py.generated.model_roster_schema import (  # noqa: E402
    ModelEntry,
    ModelRoster,
)

# --- probe targets and bounds -------------------------------------------------

SCHEMA_VERSION = 1
DEFAULT_MODELS_DEV_URL = "https://models.dev/api.json"
DEFAULT_OPENROUTER_URL = "https://openrouter.ai/api/v1/models"
OPENCODE_ZEN_URL = "https://opencode.ai/docs/zen"
NVIDIA_NIM_URL = "https://integrate.api.nvidia.com/v1/models"
DEFAULT_FIRECRAWL_URL = "http://127.0.0.1:3002"
FIRECRAWL_PROBE_TIMEOUT = 2.0
FETCH_TIMEOUT = 10.0
OPENCODE_PROBE_TIMEOUT = 30
STATE_SUBDIR = "model-radar"
KNOWN_MODELS_PATH = Path("unix/home/.config/mise/assets/model-radar/known-models.json")
MAX_RUNS = 500
COOLING_HOURS = 1
USER_AGENT = "dotfiles-v2-model-radar/1"

# Documented ranking weights (docs/models-radar.md): context 50, measured AA
# score 30, recency 20. Unknown inputs take the documented neutral default.
CTX_CAP = 4_194_304
AA_NEUTRAL = 0.5
RECENCY_WINDOW_DAYS = 365
WATCHER_MIN_CTX = 1_000_000
ROLE_MIN_CTX = {
    "builder": 200_000,
    "reviewer": 200_000,
    "research": 1_000_000,
    "gate": 0,
    "watcher": WATCHER_MIN_CTX,
}
RETENTION_TIERS = frozenset({"zero", "improvement", "misuse", "unknown"})
FINGERPRINT_FIELDS = (
    "ctx",
    "out",
    "max_variant",
    "retention",
    "released_at",
    "status",
    "rank",
)


# --- small helpers ------------------------------------------------------------


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def state_dir(override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser()
    root = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(root) / STATE_SUBDIR


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as handle:
            tmp = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        raise


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return default


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value >= 0 else None
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _date_or_none(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else None


def _zero(value: Any) -> bool:
    """True only for an explicitly published zero price (missing is unknown)."""
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, str):
        try:
            return float(value) == 0
        except ValueError:
            return False
    return False


def normalize_key(raw: str) -> str:
    """Model identity across serving routes: no provider prefix, no free suffix."""
    name = raw.strip().lower()
    if name.startswith("opencode/"):
        name = name[len("opencode/") :]
    name = name.rsplit("/", 1)[-1]
    name = re.sub(r":free$", "", name)
    name = re.sub(r"-free$", "", name)
    return name


def family_key(model_id: str) -> str:
    """First hyphen/underscore/dot token of the model name (muse-ember-1.1 -> muse)."""
    name = model_id.split("/", 1)[-1].lower()
    return re.split(r"[-_.]", name)[0]


def _family_matches(model_id: str, family: str) -> bool:
    wanted = family.strip().lower()
    return family_key(model_id) == family_key(wanted) or wanted in model_id.lower()


# --- source parsers -----------------------------------------------------------


def parse_opencode_models(text: str) -> list[dict[str, str]]:
    """Free rows of ``opencode models`` (``-free`` ids plus the free big-pickle)."""
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in text.splitlines():
        candidate = line.strip()
        if not candidate or "/" not in candidate or " " in candidate:
            continue
        provider, _, model = candidate.partition("/")
        tail = model.rsplit("/", 1)[-1]
        if not (tail.endswith("-free") or tail == "big-pickle"):
            continue
        if candidate in seen:
            continue
        seen.add(candidate)
        rows.append({"id": candidate, "provider": provider, "model": model})
    return rows


def parse_models_dev(
    data: Any, provider: str = "opencode"
) -> dict[str, dict[str, Any]]:
    """Per-model metadata for *provider* in models.dev's api.json."""
    if not isinstance(data, dict):
        return {}
    provider_entry = data.get(provider)
    if not isinstance(provider_entry, dict):
        return {}
    models = provider_entry.get("models")
    if not isinstance(models, dict):
        return {}
    parsed: dict[str, dict[str, Any]] = {}
    for model_id, meta in models.items():
        if not isinstance(model_id, str) or not isinstance(meta, dict):
            continue
        cost = meta.get("cost")
        cost = cost if isinstance(cost, dict) else {}
        limit = meta.get("limit")
        limit = limit if isinstance(limit, dict) else {}
        parsed[model_id] = {
            "ctx": _int_or_none(limit.get("context")),
            "out": _int_or_none(limit.get("output")),
            "released_at": _date_or_none(meta.get("release_date")),
            "pricing_free": _zero(cost.get("input")) and _zero(cost.get("output")),
            "name": str(meta.get("name") or model_id),
        }
    return parsed


def parse_openrouter(data: Any) -> list[dict[str, Any]]:
    """Free text-output models announced by the OpenRouter models API."""
    if not isinstance(data, dict):
        return []
    rows: list[dict[str, Any]] = []
    for item in data.get("data") or []:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        pricing = item.get("pricing")
        pricing = pricing if isinstance(pricing, dict) else {}
        if not isinstance(model_id, str):
            continue
        if not (_zero(pricing.get("prompt")) and _zero(pricing.get("completion"))):
            continue
        architecture = item.get("architecture")
        architecture = architecture if isinstance(architecture, dict) else {}
        outputs = architecture.get("output_modalities")
        if isinstance(outputs, list) and "text" not in outputs:
            continue
        top = item.get("top_provider")
        top = top if isinstance(top, dict) else {}
        created = item.get("created")
        released = (
            datetime.fromtimestamp(created, UTC).date().isoformat()
            if isinstance(created, (int, float))
            else None
        )
        rows.append(
            {
                "id": model_id,
                "ctx": _int_or_none(
                    item.get("context_length") or top.get("context_length")
                ),
                "out": _int_or_none(top.get("max_completion_tokens")),
                "released_at": released,
            }
        )
    return rows


_FREE_MENTION = re.compile(r"(?<![\w.-])([a-z][a-z0-9]*(?:[.-][a-z0-9]+)*-free)\b")


def extract_free_mentions(text: str | None, limit: int = 40) -> list[str]:
    """Best-effort free model names mentioned in an announcement page."""
    if not text:
        return []
    found = sorted({match.group(1) for match in _FREE_MENTION.finditer(text.lower())})
    return [name for name in found if len(name) <= 64][:limit]


# --- probes -------------------------------------------------------------------


def probe_opencode(
    binary: str = "opencode", *, run: Any = subprocess.run
) -> tuple[list[dict[str, str]] | None, str]:
    try:
        proc = run(
            [binary, "models"],
            capture_output=True,
            text=True,
            timeout=OPENCODE_PROBE_TIMEOUT,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except OSError, subprocess.SubprocessError:
        return None, "missing"
    if proc.returncode != 0:
        return None, f"exit-{proc.returncode}"
    return parse_opencode_models(proc.stdout), "ok"


def fetch_text(url: str, timeout: float = FETCH_TIMEOUT) -> tuple[str | None, str]:
    """GET *url*; the outcome is ok, cooling (HTTP 429), http-<code> or a fault."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", "replace"), "ok"
    except urllib.error.HTTPError as exc:
        return None, "cooling" if exc.code == 429 else f"http-{exc.code}"
    except TimeoutError:
        return None, "timeout"
    except urllib.error.URLError, OSError:
        return None, "unreachable"


def firecrawl_base_url() -> str:
    return os.environ.get("FIRECRAWL_API_URL", DEFAULT_FIRECRAWL_URL).rstrip("/")


def firecrawl_health(
    base_url: str,
    *,
    fetch: Any = fetch_text,
    timeout: float = FIRECRAWL_PROBE_TIMEOUT,
) -> bool:
    _text, outcome = fetch(f"{base_url}/health", timeout)
    return outcome == "ok"


def firecrawl_scrape(
    base_url: str, url: str, timeout: float = FETCH_TIMEOUT
) -> str | None:
    payload = json.dumps({"url": url, "formats": ["markdown"]}).encode()
    request = urllib.request.Request(
        f"{base_url}/v1/scrape",
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
    except OSError, urllib.error.URLError, json.JSONDecodeError, ValueError:
        return None
    if not isinstance(data, dict):
        return None
    body = data.get("data")
    if isinstance(body, dict) and isinstance(body.get("markdown"), str):
        return body["markdown"]
    return None


def collect_sources(
    *,
    offline: bool,
    opencode_bin: str = "opencode",
    models_dev_url: str = DEFAULT_MODELS_DEV_URL,
    openrouter_url: str = DEFAULT_OPENROUTER_URL,
    zen_url: str = OPENCODE_ZEN_URL,
    nvidia_url: str = NVIDIA_NIM_URL,
    firecrawl_url: str | None = None,
    fetch: Any = fetch_text,
    scrape: Any = firecrawl_scrape,
    run: Any = subprocess.run,
) -> dict[str, Any]:
    """Probe every source once, recording each route outcome; never raises on failure."""
    routes: list[dict[str, str]] = []
    probes: dict[str, Any] = {
        "cli_rows": None,
        "dev_models": None,
        "openrouter_rows": None,
        "zen_candidates": None,
        "routes": routes,
    }

    rows, outcome = probe_opencode(opencode_bin, run=run)
    probes["cli_rows"] = rows
    routes.append({"source": "opencode-models", "route": "cli", "outcome": outcome})

    if offline:
        routes.append({"source": "network", "route": "none", "outcome": "offline"})
        return probes

    text, outcome = fetch(models_dev_url, FETCH_TIMEOUT)
    if text is not None:
        try:
            probes["dev_models"] = parse_models_dev(json.loads(text))
        except json.JSONDecodeError:
            outcome = "invalid-json"
    routes.append({"source": "models-dev", "route": "api.json", "outcome": outcome})
    routes.append(
        {
            "source": "models-dev-changelog",
            "route": "none",
            "outcome": "[U] no changelog endpoint; the roster diff covers changes",
        }
    )

    base = firecrawl_url or firecrawl_base_url()
    firecrawl_ok = firecrawl_health(base, fetch=fetch)
    routes.append(
        {
            "source": "firecrawl-local",
            "route": base,
            "outcome": "reachable" if firecrawl_ok else "unreachable",
        }
    )

    zen_text: str | None = None
    zen_route = "webfetch"
    zen_outcome = ""
    if firecrawl_ok:
        zen_text = scrape(base, zen_url, FETCH_TIMEOUT)
        if zen_text is not None:
            zen_route = "firecrawl-local"
            zen_outcome = "ok"
    if zen_text is None:
        zen_text, zen_outcome = fetch(zen_url, FETCH_TIMEOUT)
    probes["zen_candidates"] = (
        extract_free_mentions(zen_text) if zen_text is not None else None
    )
    routes.append(
        {"source": "opencode-zen-docs", "route": zen_route, "outcome": zen_outcome}
    )

    text, outcome = fetch(openrouter_url, FETCH_TIMEOUT)
    if text is not None:
        try:
            probes["openrouter_rows"] = parse_openrouter(json.loads(text))
        except json.JSONDecodeError:
            outcome = "invalid-json"
    routes.append({"source": "openrouter-models", "route": "api", "outcome": outcome})

    _text, outcome = fetch(nvidia_url, FETCH_TIMEOUT)
    if outcome == "http-401":
        outcome = "auth-required [U]"
    routes.append({"source": "nvidia-nim-catalog", "route": "api", "outcome": outcome})

    return probes


# --- known-models table -------------------------------------------------------


def load_known_models(path: Path | None = None) -> dict[str, Any]:
    data = read_json(path or (_IMPL_ROOT / KNOWN_MODELS_PATH), {})
    known: dict[str, Any] = {"max_variants": [], "retention": {}, "aa_scores": {}}
    if not isinstance(data, dict):
        return known
    variants = data.get("max_variants")
    if isinstance(variants, list):
        known["max_variants"] = [v for v in variants if isinstance(v, str)]
    retention = data.get("retention")
    if isinstance(retention, dict):
        known["retention"] = {
            key: value
            for key, value in retention.items()
            if isinstance(key, str) and value in RETENTION_TIERS
        }
    scores = data.get("aa_scores")
    if isinstance(scores, dict):
        known["aa_scores"] = {
            key: float(value)
            for key, value in scores.items()
            if isinstance(key, str)
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        }
    return known


def _known_lookup(table: dict[str, Any], model_id: str, base: str) -> Any:
    if model_id in table:
        return table[model_id]
    return table.get(base)


# --- merge and rank -----------------------------------------------------------


def score_entry(entry: dict[str, Any], aa_score: float | None, now: datetime) -> float:
    """Documented rank score: 50 context + 30 AA quality + 20 recency."""
    ctx = entry.get("ctx") or 0
    ctx_factor = min(ctx, CTX_CAP) / CTX_CAP
    aa_factor = aa_score / 100 if aa_score is not None else AA_NEUTRAL
    released = entry.get("released_at")
    if released:
        age_days = max(0, (now.date() - date.fromisoformat(released)).days)
        recency_factor = max(0.0, 1.0 - age_days / RECENCY_WINDOW_DAYS)
    else:
        recency_factor = AA_NEUTRAL
    return round(50.0 * ctx_factor + 30.0 * aa_factor + 20.0 * recency_factor, 3)


def merge_roster(
    *,
    cli_rows: list[dict[str, str]] | None,
    dev_models: dict[str, dict[str, Any]] | None,
    openrouter_rows: list[dict[str, Any]] | None,
    previous: dict[str, dict[str, Any]],
    known: dict[str, Any],
    now: datetime,
    cooling: dict[str, str] | None = None,
) -> ModelRoster:
    """Merge every source into one roster; previous entries become retired, not lost."""
    cooling = cooling or {}
    now_iso = iso_utc(now)
    seeds: dict[str, dict[str, Any]] = {}

    def seed(base: str) -> dict[str, Any]:
        return seeds.setdefault(
            base,
            {
                "sources": set(),
                "ids": {},
                "ctx": None,
                "out": None,
                "released_at": None,
                "live": False,
            },
        )

    def fill(target: dict[str, Any], field: str, value: Any) -> None:
        if target[field] is None and value is not None:
            target[field] = value

    for row in cli_rows or []:
        item = seed(normalize_key(row["model"]))
        item["sources"].add("cli")
        item["ids"].setdefault("cli", row["id"])
        item["live"] = True

    for model_id, meta in (dev_models or {}).items():
        if not meta.get("pricing_free"):
            continue
        item = seed(normalize_key(model_id))
        item["sources"].add("models-dev")
        item["ids"].setdefault("models-dev", f"opencode/{model_id}")
        fill(item, "ctx", meta.get("ctx"))
        fill(item, "out", meta.get("out"))
        fill(item, "released_at", meta.get("released_at"))

    for row in openrouter_rows or []:
        item = seed(normalize_key(row["id"]))
        item["sources"].add("openrouter")
        item["ids"].setdefault("openrouter", f"openrouter/{row['id']}")
        fill(item, "ctx", row.get("ctx"))
        fill(item, "out", row.get("out"))
        fill(item, "released_at", row.get("released_at"))

    previous_by_base: dict[str, dict[str, Any]] = {}
    for entry_id, entry in previous.items():
        base = normalize_key(entry_id)
        previous_by_base.setdefault(base, entry)
        item = seed(base)
        item["sources"].add("previous")
        item["ids"].setdefault("previous", entry_id)
        fill(item, "ctx", entry.get("ctx"))
        fill(item, "out", entry.get("out"))
        fill(item, "released_at", entry.get("released_at"))

    id_priority = ("cli", "models-dev", "previous", "openrouter")
    entries: list[dict[str, Any]] = []
    for base in sorted(seeds):
        item = seeds[base]
        model_id = next(
            item["ids"][source] for source in id_priority if source in item["ids"]
        )
        prior = previous.get(model_id) or previous_by_base.get(base)
        if item["live"]:
            status = "live"
        elif prior and prior.get("status") == "live":
            status = "retired"
        elif prior and prior.get("status") in {"new", "retired"}:
            status = prior["status"]
        else:
            status = "new"
        max_ids = known.get("max_variants") or []
        max_variant = model_id in max_ids or base in max_ids
        retention = _known_lookup(known.get("retention") or {}, model_id, base)
        if retention not in RETENTION_TIERS:
            retention = "unknown"
        cooling_active = model_id in cooling and cooling[model_id] > now_iso
        notes = [f"sources={'+'.join(sorted(item['sources']))}"]
        if item["ctx"] is None:
            notes.append("ctx=[U]")
        if item["released_at"] is None:
            notes.append("released=[U]")
        if retention == "unknown":
            notes.append("retention=[U]")
        if not max_variant:
            notes.append("max=[U]")
        if cooling_active:
            notes.append("cooling")
        entries.append(
            {
                "id": model_id,
                "provider": model_id.split("/", 1)[0],
                "ctx": item["ctx"],
                "out": item["out"],
                "max_variant": max_variant,
                "retention": retention,
                "released_at": item["released_at"],
                "status": status,
                "rank": 0,
                "notes": "; ".join(notes),
            }
        )

    aa_scores = known.get("aa_scores") or {}
    scored = sorted(
        (entry for entry in entries if entry["status"] == "live"),
        key=lambda entry: (
            -score_entry(
                entry,
                _known_lookup(aa_scores, entry["id"], normalize_key(entry["id"])),
                now,
            ),
            entry["id"],
        ),
    )
    ranks = {entry["id"]: index for index, entry in enumerate(scored, 1)}
    for entry in entries:
        entry["rank"] = ranks.get(entry["id"], 0)

    group = {"live": 0, "new": 1, "retired": 2}
    entries.sort(
        key=lambda entry: (
            group[entry["status"]],
            entry["rank"] or 10**9,
            entry["id"],
        )
    )

    if cli_rows is not None and dev_models is not None:
        source = "merged"
    elif cli_rows is not None:
        source = "cli"
    else:
        source = "models-dev"
    return ModelRoster(
        schema_version=SCHEMA_VERSION,
        generated_at=now_iso,
        source=source,
        models=[ModelEntry(**entry) for entry in entries],
    )


# --- diff and report ----------------------------------------------------------


def fingerprint(entry: Any) -> dict[str, Any]:
    def value(field: str) -> Any:
        return entry.get(field) if isinstance(entry, dict) else getattr(entry, field)

    return {field: value(field) for field in FINGERPRINT_FIELDS}


def diff_snapshots(
    before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    updated = []
    for model_id in sorted(set(before) & set(after)):
        old, new = before[model_id], after[model_id]
        changes = {
            field: {"from": old.get(field), "to": new.get(field)}
            for field in sorted(new)
            if old.get(field) != new.get(field)
        }
        if changes:
            updated.append({"id": model_id, "changes": changes})
    return {"added": added, "removed": removed, "updated": updated}


# --- state files --------------------------------------------------------------


def load_runs(directory: Path) -> list[dict[str, Any]]:
    try:
        lines = (directory / "runs.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    runs = []
    for line in lines:
        try:
            run = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(run, dict) and isinstance(run.get("models"), dict):
            runs.append(run)
    return runs


def append_run(directory: Path, snapshot: dict[str, Any]) -> None:
    runs = load_runs(directory)[-(MAX_RUNS - 1) :]
    runs.append(snapshot)
    atomic_write(
        directory / "runs.jsonl",
        "".join(json.dumps(run, sort_keys=True) + "\n" for run in runs),
    )


def load_cooling(directory: Path) -> dict[str, str]:
    data = read_json(directory / "cooling.json", {})
    if not isinstance(data, dict):
        return {}
    return {
        key: value
        for key, value in data.items()
        if isinstance(key, str) and isinstance(value, str)
    }


def active_cooling(cooling: dict[str, str], now_iso: str) -> dict[str, str]:
    return {key: value for key, value in cooling.items() if value > now_iso}


def load_pick_state(directory: Path) -> dict[str, Any]:
    data = read_json(directory / "pick-state.json", {})
    return data if isinstance(data, dict) else {}


# --- commands -----------------------------------------------------------------


def _json_text(roster: ModelRoster) -> str:
    return orjson.dumps(
        roster.model_dump(mode="json"), option=orjson.OPT_INDENT_2
    ).decode()


def _fmt(value: Any) -> str:
    return "[U]" if value is None else str(value)


def render_roster_table(
    roster: ModelRoster, routes: list[dict[str, str]] | None = None
) -> str:
    lines = [
        "| Rank | Model | Ctx | Out | Max | Retention | Released | Status | Notes |",
        "| ---: | --- | ---: | ---: | :---: | --- | --- | --- | --- |",
    ]
    for entry in roster.models:
        lines.append(
            f"| {entry.rank or '-'} | {entry.id} | {_fmt(entry.ctx)} | {_fmt(entry.out)} "
            f"| {'#max' if entry.max_variant else '[U]'} | {entry.retention} "
            f"| {_fmt(entry.released_at)} | {entry.status} | {entry.notes} |"
        )
    if routes:
        lines += [
            "",
            "| Source | Route | Outcome |",
            "| --- | --- | --- |",
            *(
                f"| {route['source']} | {route['route']} | {route['outcome']} |"
                for route in routes
            ),
        ]
    return "\n".join(lines)


def run_scan(args: argparse.Namespace) -> int:
    now = utc_now()
    directory = state_dir(args.state_dir)
    probes = collect_sources(
        offline=args.offline,
        opencode_bin=args.opencode_bin,
        models_dev_url=args.models_dev_url,
        openrouter_url=args.openrouter_url,
        zen_url=args.zen_url,
        nvidia_url=args.nvidia_url,
        firecrawl_url=args.firecrawl_url,
    )
    previous_doc = read_json(directory / "roster.json", {})
    previous: dict[str, dict[str, Any]] = {}
    if isinstance(previous_doc, dict) and isinstance(previous_doc.get("models"), list):
        previous = {
            entry["id"]: entry
            for entry in previous_doc["models"]
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
        }
    cooling = active_cooling(load_cooling(directory), iso_utc(now))
    roster = merge_roster(
        cli_rows=probes["cli_rows"],
        dev_models=probes["dev_models"],
        openrouter_rows=probes["openrouter_rows"],
        previous=previous,
        known=load_known_models(),
        now=now,
        cooling=cooling,
    )
    text = _json_text(roster)
    atomic_write(directory / "roster.json", text + "\n")
    append_run(
        directory,
        {
            "generated_at": roster.generated_at,
            "models": {entry.id: fingerprint(entry) for entry in roster.models},
        },
    )
    atomic_write(
        directory / "routes.json",
        orjson.dumps(probes["routes"], option=orjson.OPT_INDENT_2).decode() + "\n",
    )
    atomic_write(
        directory / "cooling.json",
        orjson.dumps(cooling, option=orjson.OPT_SORT_KEYS).decode() + "\n",
    )
    if args.json:
        print(text)
    else:
        print(render_roster_table(roster, probes["routes"]))
    return 0


def _render_diff(diff: dict[str, Any]) -> list[str]:
    lines = [
        "| Change | Model | Detail |",
        "| --- | --- | --- |",
    ]
    for model_id in diff["added"]:
        lines.append(f"| added | {model_id} | first seen |")
    for model_id in diff["removed"]:
        lines.append(f"| removed | {model_id} | no longer known |")
    for item in diff["updated"]:
        detail = "; ".join(
            f"{field} {change['from']} -> {change['to']}"
            for field, change in item["changes"].items()
        )
        lines.append(f"| updated | {item['id']} | {detail} |")
    if len(lines) == 2:
        lines.append("| none | - | no added, removed or updated models |")
    return lines


def run_report(args: argparse.Namespace) -> int:
    directory = state_dir(args.state_dir)
    runs = load_runs(directory)
    if not runs:
        print(
            f"models:report: no scan history under {directory}; "
            "run `mise run models:scan` first"
        )
        return 0
    current = runs[-1]
    if args.since:
        baseline = next(
            (
                run
                for run in reversed(runs[:-1])
                if str(run.get("generated_at", ""))[:10] <= args.since
            ),
            runs[0],
        )
        label = f"since {args.since} (baseline {baseline.get('generated_at')})"
    else:
        baseline = (
            runs[-2] if len(runs) > 1 else {"generated_at": "(none)", "models": {}}
        )
        label = f"vs previous run ({baseline.get('generated_at')})"
    diff = diff_snapshots(baseline["models"], current["models"])
    print(f"# Model radar report: {label}")
    print()
    print("\n".join(_render_diff(diff)))
    routes = read_json(directory / "routes.json", [])
    if isinstance(routes, list) and routes:
        print()
        print("| Source | Route | Outcome |")
        print("| --- | --- | --- |")
        for route in routes:
            if isinstance(route, dict):
                print(
                    f"| {route.get('source', '?')} | {route.get('route', '?')} "
                    f"| {route.get('outcome', '?')} |"
                )
    return 0


def _live_candidates(
    entries: list[dict[str, Any]],
    cooling: dict[str, str],
    *,
    min_ctx: int,
    family: str | None,
    exclude_family: str | None,
) -> list[dict[str, Any]]:
    candidates = []
    for entry in entries:
        model_id = entry.get("id")
        if not isinstance(model_id, str) or entry.get("status") != "live":
            continue
        if not entry.get("rank") or model_id in cooling:
            continue
        if (entry.get("ctx") or 0) < min_ctx:
            continue
        if family and not _family_matches(model_id, family):
            continue
        if exclude_family and _family_matches(model_id, exclude_family):
            continue
        candidates.append(entry)
    return sorted(candidates, key=lambda entry: entry["rank"])


def _pick_watcher(
    args: argparse.Namespace,
    directory: Path,
    entries: list[dict[str, Any]],
    cooling: dict[str, str],
) -> int:
    if not args.exclude_family:
        print(
            "models:pick: --role watcher requires --exclude-family <f>",
            file=sys.stderr,
        )
        return 2
    candidates = _live_candidates(
        entries,
        cooling,
        min_ctx=WATCHER_MIN_CTX,
        family=args.family,
        exclude_family=args.exclude_family,
    )
    if not candidates:
        print(
            f"[U] watcher: no live cross-family model with ctx >= {WATCHER_MIN_CTX} "
            f"(excluded {args.exclude_family})"
        )
        return 0
    families: dict[str, list[dict[str, Any]]] = {}
    for entry in candidates:
        families.setdefault(family_key(entry["id"]), []).append(entry)
    order = sorted(families, key=lambda name: families[name][0]["rank"])
    pick_state = load_pick_state(directory)
    last_picked = pick_state.get("last-picked")
    last = last_picked.get("watcher") if isinstance(last_picked, dict) else None
    start = 0
    if isinstance(last, str) and family_key(last) in order:
        start = (order.index(family_key(last)) + 1) % len(order)
    chosen = families[order[start]][0]
    if not isinstance(last_picked, dict):
        last_picked = {}
        pick_state["last-picked"] = last_picked
    last_picked["watcher"] = chosen["id"]
    atomic_write(
        directory / "pick-state.json",
        orjson.dumps(pick_state, option=orjson.OPT_INDENT_2).decode() + "\n",
    )
    print(chosen["id"])
    return 0


def run_pick(args: argparse.Namespace) -> int:
    directory = state_dir(args.state_dir)
    roster_doc = read_json(directory / "roster.json", None)
    if not isinstance(roster_doc, dict) or not isinstance(
        roster_doc.get("models"), list
    ):
        print(
            f"models:pick: no roster under {directory}; "
            "run `mise run models:scan` first",
            file=sys.stderr,
        )
        return 1
    entries = [entry for entry in roster_doc["models"] if isinstance(entry, dict)]
    cooling = active_cooling(load_cooling(directory), iso_utc(utc_now()))
    if args.role == "watcher":
        return _pick_watcher(args, directory, entries, cooling)
    candidates = _live_candidates(
        entries,
        cooling,
        min_ctx=ROLE_MIN_CTX[args.role],
        family=args.family,
        exclude_family=args.exclude_family,
    )
    if not candidates:
        print(
            f"[U] {args.role}: no live model with ctx >= {ROLE_MIN_CTX[args.role]}"
            f"{f' in family {args.family}' if args.family else ''}"
        )
        return 0
    print(candidates[0]["id"])
    return 0


# --- entrypoint ---------------------------------------------------------------


def _iso_date_arg(value: str) -> str:
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value}") from exc
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="model_radar.py",
        description="Dynamic free-model radar: scan, report and pick.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    scan = commands.add_parser("scan", help="probe sources, rank, write the roster")
    scan.add_argument("--json", action="store_true", help="print the roster JSON")
    scan.add_argument("--offline", action="store_true", help="skip network probes")
    scan.add_argument("--state-dir")
    scan.add_argument("--models-dev-url", default=DEFAULT_MODELS_DEV_URL)
    scan.add_argument("--openrouter-url", default=DEFAULT_OPENROUTER_URL)
    scan.add_argument("--zen-url", default=OPENCODE_ZEN_URL)
    scan.add_argument("--nvidia-url", default=NVIDIA_NIM_URL)
    scan.add_argument("--opencode-bin", default="opencode")
    scan.add_argument("--firecrawl-url")

    report = commands.add_parser("report", help="diff the latest run against earlier")
    report.add_argument("--since", type=_iso_date_arg)
    report.add_argument("--state-dir")

    pick = commands.add_parser("pick", help="print one model id for a role")
    pick.add_argument("--role", required=True, choices=sorted(ROLE_MIN_CTX))
    pick.add_argument("--family")
    pick.add_argument("--exclude-family")
    pick.add_argument("--state-dir")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "scan":
        return run_scan(args)
    if args.command == "report":
        return run_report(args)
    return run_pick(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
