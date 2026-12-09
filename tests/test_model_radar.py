"""Hermetic logic of the dynamic free-model radar (tasks/py/model_radar.py)."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from tasks_py_loader import load_module

radar = load_module("model_radar")

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "model_radar"
NOW = datetime(2026, 12, 9, 6, 0, tzinfo=UTC)
KNOWN = {
    "max_variants": ["opencode/subq-savant-1.4-free"],
    "retention": {"opencode/deepseek-v4.1-flash-free": "zero"},
    "aa_scores": {},
}


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _fake_run(argv, **_kwargs):
    return subprocess.CompletedProcess(
        argv, 0, stdout=_fixture("opencode-models.txt"), stderr=""
    )


def _merge(**overrides):
    kwargs = {
        "cli_rows": radar.parse_opencode_models(_fixture("opencode-models.txt")),
        "dev_models": radar.parse_models_dev(json.loads(_fixture("models-dev.json"))),
        "openrouter_rows": radar.parse_openrouter(
            json.loads(_fixture("openrouter.json"))
        ),
        "previous": {
            entry["id"]: entry
            for entry in json.loads(_fixture("roster-prev.json"))["models"]
        },
        "known": KNOWN,
        "now": NOW,
    }
    kwargs.update(overrides)
    return radar.merge_roster(**kwargs)


def _entry(model_id, rank, ctx=1_000_000, status="live"):
    return {
        "id": model_id,
        "provider": model_id.split("/", 1)[0],
        "ctx": ctx,
        "out": 131072,
        "max_variant": False,
        "retention": "unknown",
        "released_at": "2026-12-01",
        "status": status,
        "rank": rank,
        "notes": "test",
    }


def _write_roster(state: Path, models: list[dict]) -> None:
    state.mkdir(parents=True, exist_ok=True)
    roster = {
        "schema_version": 1,
        "generated_at": "2026-12-09T00:00:00Z",
        "source": "merged",
        "models": models,
    }
    (state / "roster.json").write_text(json.dumps(roster), encoding="utf-8")


def _args(argv: list[str]):
    return radar.build_parser().parse_args(argv)


# --- parsers and identity -----------------------------------------------------


def test_parse_opencode_models_filters_free_and_dedupes() -> None:
    rows = radar.parse_opencode_models(_fixture("opencode-models.txt"))
    assert [row["id"] for row in rows] == [
        "opencode/big-pickle",
        "opencode/deepseek-v4.1-flash-free",
        "opencode/muse-ember-1.1-free",
        "opencode/subq-savant-1.4-free",
    ]


def test_parse_models_dev_metadata_and_free_flag() -> None:
    parsed = radar.parse_models_dev(json.loads(_fixture("models-dev.json")))
    assert parsed["muse-ember-1.1-free"] == {
        "ctx": 1048576,
        "out": 270000,
        "released_at": "2026-12-08",
        "pricing_free": True,
        "name": "Muse Ember 1.1 Free",
    }
    assert parsed["paid-model"]["pricing_free"] is False
    assert radar.parse_models_dev({}) == {}


def test_parse_openrouter_free_text_only() -> None:
    rows = radar.parse_openrouter(json.loads(_fixture("openrouter.json")))
    ids = [row["id"] for row in rows]
    assert ids == ["meta/muse-ember-1.1:free", "meta/new-thing:free"]
    assert rows[0]["ctx"] == 1048576
    assert rows[0]["out"] == 524288
    assert rows[0]["released_at"] == "2026-12-08"


def test_normalize_key_across_routes() -> None:
    assert radar.normalize_key("opencode/muse-ember-1.1-free") == "muse-ember-1.1"
    assert radar.normalize_key("meta/muse-ember-1.1:free") == "muse-ember-1.1"
    assert radar.normalize_key("opencode/subq-savant-1.4-free") == ("subq-savant-1.4")


def test_family_key() -> None:
    assert radar.family_key("opencode/muse-ember-1.1-free") == "muse"
    assert radar.family_key("opencode/subq-savant-1.4-free") == "subq"
    assert radar.family_key("opencode/hy4-flash-free") == "hy4"


def test_extract_free_mentions() -> None:
    text = "Try muse-ember-1.1-free and subq-savant-1.4-free; also a-free."
    assert radar.extract_free_mentions(text) == [
        "a-free",
        "muse-ember-1.1-free",
        "subq-savant-1.4-free",
    ]
    assert radar.extract_free_mentions(None) == []


# --- probes -------------------------------------------------------------------


def test_probe_opencode_handles_missing_timeout_and_failure() -> None:
    def missing(_argv, **_kwargs):
        raise FileNotFoundError("opencode")

    def timeout(argv, **_kwargs):
        raise subprocess.TimeoutExpired(argv, 1)

    def failing(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")

    assert radar.probe_opencode("nope", run=missing) == (None, "missing")
    assert radar.probe_opencode("slow", run=timeout) == (None, "timeout")
    assert radar.probe_opencode("bad", run=failing) == (None, "exit-1")


def test_firecrawl_unreachable_falls_back_to_webfetch() -> None:
    scraped: list[str] = []

    def fetch(url: str, _timeout: float):
        if url.endswith("/health"):
            return None, "unreachable"
        if url == radar.DEFAULT_MODELS_DEV_URL:
            return "{}", "ok"
        return "muse-ember-1.1-free docs", "ok"

    def scrape(_base: str, url: str, _timeout: float):
        scraped.append(url)
        return "must not be used"

    probes = radar.collect_sources(
        offline=False,
        firecrawl_url="http://fc.invalid:3999",
        fetch=fetch,
        scrape=scrape,
        run=_fake_run,
    )
    routes = {(r["source"], r["route"]): r["outcome"] for r in probes["routes"]}
    assert routes[("firecrawl-local", "http://fc.invalid:3999")] == "unreachable"
    assert routes[("opencode-zen-docs", "webfetch")] == "ok"
    assert probes["zen_candidates"] == ["muse-ember-1.1-free"]
    assert scraped == []


def test_firecrawl_reachable_uses_local_scrape() -> None:
    scraped: list[tuple[str, str]] = []

    def fetch(url: str, _timeout: float):
        if url.endswith("/health"):
            return "ok", "ok"
        if url == radar.DEFAULT_MODELS_DEV_URL:
            return "{}", "ok"
        return "plain", "ok"

    def scrape(base: str, url: str, _timeout: float):
        scraped.append((base, url))
        return "# zen\nno free models here"

    probes = radar.collect_sources(
        offline=False,
        firecrawl_url="http://fc.test",
        fetch=fetch,
        scrape=scrape,
        run=_fake_run,
    )
    routes = {(r["source"], r["route"]): r["outcome"] for r in probes["routes"]}
    assert scraped == [("http://fc.test", radar.OPENCODE_ZEN_URL)]
    assert routes[("opencode-zen-docs", "firecrawl-local")] == "ok"


def test_offline_never_touches_network() -> None:
    def fetch(url: str, _timeout: float):
        raise AssertionError(f"network used offline: {url}")

    probes = radar.collect_sources(offline=True, fetch=fetch, run=_fake_run)
    assert probes["cli_rows"]
    assert {"source": "network", "route": "none", "outcome": "offline"} in (
        probes["routes"]
    )


def test_http_429_is_a_cooling_outcome() -> None:
    def fetch(url: str, _timeout: float):
        if url.endswith("/health"):
            return None, "unreachable"
        if url == radar.DEFAULT_MODELS_DEV_URL:
            return None, "cooling"
        return None, "cooling"

    probes = radar.collect_sources(
        offline=False,
        firecrawl_url="http://fc.invalid",
        fetch=fetch,
        run=_fake_run,
    )
    outcomes = [route["outcome"] for route in probes["routes"]]
    assert "cooling" in outcomes


# --- merge and rank -----------------------------------------------------------


def test_merge_statuses_sources_and_dedupes_routes() -> None:
    roster = _merge()
    by_id = {entry.id: entry for entry in roster.models}
    assert by_id["opencode/deepseek-v4.1-flash-free"].status == "live"
    assert by_id["opencode/retired-model-free"].status == "retired"
    assert by_id["opencode/catalog-only-free"].status == "new"
    merged = by_id["opencode/muse-ember-1.1-free"]
    assert "cli" in merged.notes
    assert "models-dev" in merged.notes
    assert "openrouter" in merged.notes
    assert by_id["openrouter/meta/new-thing:free"].status == "new"
    assert "opencode/paid-model" not in by_id
    assert "anthropic/claude-sonnet-5" not in by_id


def test_merge_retention_max_and_unknown() -> None:
    by_id = {entry.id: entry for entry in _merge().models}
    assert by_id["opencode/deepseek-v4.1-flash-free"].retention == "zero"
    assert by_id["opencode/muse-ember-1.1-free"].retention == "unknown"
    assert by_id["opencode/subq-savant-1.4-free"].max_variant is True
    assert by_id["opencode/muse-ember-1.1-free"].max_variant is False


def test_rank_orders_live_models_only_and_is_deterministic() -> None:
    roster = _merge()
    live = [entry for entry in roster.models if entry.status == "live"]
    assert sorted(entry.rank for entry in live) == list(range(1, len(live) + 1))
    assert (
        next(
            entry for entry in live if entry.id == "opencode/subq-savant-1.4-free"
        ).rank
        == 1
    )
    assert all(entry.rank == 0 for entry in roster.models if entry.status != "live")
    again = _merge()
    assert [(entry.id, entry.rank) for entry in roster.models] == [
        (entry.id, entry.rank) for entry in again.models
    ]


def test_score_weights_are_documented_and_monotonic() -> None:
    base = {"ctx": 1048576, "released_at": "2026-12-01"}
    neutral = radar.score_entry(base, None, NOW)
    assert radar.score_entry(base, 100.0, NOW) > neutral
    assert radar.score_entry(base, 0.0, NOW) < neutral
    assert radar.score_entry({**base, "ctx": 4194304}, None, NOW) > neutral
    assert radar.score_entry({**base, "released_at": "2025-01-01"}, None, NOW) < neutral
    assert radar.score_entry({"ctx": None, "released_at": None}, None, NOW) == 25.0


def test_load_known_models_filters_invalid_values(tmp_path: Path) -> None:
    path = tmp_path / "known.json"
    path.write_text(
        json.dumps(
            {
                "max_variants": ["a", 3],
                "retention": {"a": "bogus", "b": "zero"},
                "aa_scores": {"a": 88, "b": "x"},
            }
        ),
        encoding="utf-8",
    )
    assert radar.load_known_models(path) == {
        "max_variants": ["a"],
        "retention": {"b": "zero"},
        "aa_scores": {"a": 88.0},
    }


def test_diff_added_removed_updated() -> None:
    before = {"a": {"rank": 1, "ctx": 10}, "b": {"rank": 2, "ctx": 20}}
    after = {"b": {"rank": 2, "ctx": 30}, "c": {"rank": 3, "ctx": 40}}
    diff = radar.diff_snapshots(before, after)
    assert diff["added"] == ["c"]
    assert diff["removed"] == ["a"]
    assert diff["updated"] == [{"id": "b", "changes": {"ctx": {"from": 20, "to": 30}}}]


# --- state, JSON and commands --------------------------------------------------


def test_roster_json_round_trips_through_generated_schema() -> None:
    roster = _merge()
    text = radar._json_text(roster)
    parsed = radar.ModelRoster.model_validate_json(text)
    assert parsed.schema_version == 1
    assert parsed.models == roster.models


def test_atomic_write_leaves_no_temp_files(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "state.json"
    radar.atomic_write(target, '{"a": 1}\n')
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1}
    assert [path.name for path in target.parent.iterdir()] == ["state.json"]


def test_scan_offline_writes_valid_roster_and_history(tmp_path: Path) -> None:
    script = tmp_path / "opencode"
    script.write_text(
        "#!/bin/sh\ncat " + str(FIXTURES / "opencode-models.txt") + "\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    state = tmp_path / "state"
    args = _args(
        [
            "scan",
            "--offline",
            "--state-dir",
            str(state),
            "--opencode-bin",
            str(script),
        ]
    )
    assert radar.run_scan(args) == 0
    roster = json.loads((state / "roster.json").read_text(encoding="utf-8"))
    radar.ModelRoster.model_validate(roster)
    assert {entry["status"] for entry in roster["models"]} == {"live"}
    assert (state / "runs.jsonl").read_text(encoding="utf-8").strip()
    assert json.loads((state / "routes.json").read_text(encoding="utf-8"))


def test_scan_never_fails_when_the_cli_is_missing(tmp_path: Path) -> None:
    state = tmp_path / "state"
    args = _args(
        [
            "scan",
            "--offline",
            "--state-dir",
            str(state),
            "--opencode-bin",
            str(tmp_path / "missing-opencode"),
        ]
    )
    assert radar.run_scan(args) == 0
    roster = json.loads((state / "roster.json").read_text(encoding="utf-8"))
    radar.ModelRoster.model_validate(roster)
    assert roster["models"] == []


def _write_runs(state: Path, runs: list[dict]) -> None:
    state.mkdir(parents=True, exist_ok=True)
    (state / "runs.jsonl").write_text(
        "".join(json.dumps(run) + "\n" for run in runs), encoding="utf-8"
    )


def test_report_diffs_previous_run(tmp_path: Path, capsys) -> None:
    state = tmp_path / "state"
    _write_runs(
        state,
        [
            {
                "generated_at": "2026-12-05T00:00:00Z",
                "models": {"a": {"rank": 1, "ctx": 10, "status": "live"}},
            },
            {
                "generated_at": "2026-12-09T00:00:00Z",
                "models": {
                    "a": {"rank": 1, "ctx": 20, "status": "live"},
                    "b": {"rank": 2, "ctx": 30, "status": "new"},
                },
            },
        ],
    )
    assert radar.run_report(_args(["report", "--state-dir", str(state)])) == 0
    out = capsys.readouterr().out
    assert "vs previous run (2026-12-05T00:00:00Z)" in out
    assert "| added | b |" in out
    assert "ctx 10 -> 20" in out


def test_report_since_uses_the_last_run_on_or_before_the_date(
    tmp_path: Path, capsys
) -> None:
    state = tmp_path / "state"
    _write_runs(
        state,
        [
            {
                "generated_at": "2026-12-01T00:00:00Z",
                "models": {"a": {"rank": 1, "ctx": 10, "status": "live"}},
            },
            {
                "generated_at": "2026-12-05T00:00:00Z",
                "models": {"a": {"rank": 1, "ctx": 10, "status": "live"}},
            },
            {
                "generated_at": "2026-12-09T00:00:00Z",
                "models": {
                    "a": {"rank": 1, "ctx": 10, "status": "live"},
                    "b": {"rank": 2, "ctx": 30, "status": "new"},
                },
            },
        ],
    )
    assert (
        radar.run_report(
            _args(["report", "--since", "2026-12-02", "--state-dir", str(state)])
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "since 2026-12-02 (baseline 2026-12-01T00:00:00Z)" in out
    assert "| added | b |" in out


def test_pick_requires_a_roster(tmp_path: Path, capsys) -> None:
    state = tmp_path / "state"
    assert (
        radar.run_pick(_args(["pick", "--role", "builder", "--state-dir", str(state)]))
        == 1
    )
    assert "no roster" in capsys.readouterr().err


def test_pick_skips_cooling_models(tmp_path: Path, capsys) -> None:
    state = tmp_path / "state"
    _write_roster(
        state,
        [
            _entry("opencode/alpha-one-free", 1),
            _entry("opencode/beta-two-free", 2),
        ],
    )
    (state / "cooling.json").write_text(
        json.dumps({"opencode/alpha-one-free": "2999-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    assert (
        radar.run_pick(_args(["pick", "--role", "builder", "--state-dir", str(state)]))
        == 0
    )
    assert capsys.readouterr().out.strip() == "opencode/beta-two-free"


def test_watcher_requires_exclude_family(tmp_path: Path, capsys) -> None:
    state = tmp_path / "state"
    _write_roster(state, [_entry("opencode/muse-ember-1.1-free", 1)])
    assert (
        radar.run_pick(_args(["pick", "--role", "watcher", "--state-dir", str(state)]))
        == 2
    )
    assert "--exclude-family" in capsys.readouterr().err


def test_watcher_picks_a_cross_family_1m_model(tmp_path: Path, capsys) -> None:
    state = tmp_path / "state"
    _write_roster(
        state,
        [
            _entry("opencode/muse-ember-1.1-free", 1),
            _entry("opencode/alpha-one-free", 2),
            _entry("opencode/low-ctx-free", 3, ctx=200_000),
        ],
    )
    args = _args(
        [
            "pick",
            "--role",
            "watcher",
            "--exclude-family",
            "muse-ember-1.1-free",
            "--state-dir",
            str(state),
        ]
    )
    assert radar.run_pick(args) == 0
    assert capsys.readouterr().out.strip() == "opencode/alpha-one-free"


def test_watcher_refuses_when_only_the_watched_family_is_live(
    tmp_path: Path, capsys
) -> None:
    state = tmp_path / "state"
    _write_roster(
        state,
        [
            _entry("opencode/muse-ember-1.1-free", 1),
            _entry("opencode/muse-spark-1.3-free", 2),
        ],
    )
    args = _args(
        [
            "pick",
            "--role",
            "watcher",
            "--exclude-family",
            "muse-ember-1.1-free",
            "--state-dir",
            str(state),
        ]
    )
    assert radar.run_pick(args) == 0
    out = capsys.readouterr().out
    assert out.startswith("[U] watcher:")
    assert not (state / "pick-state.json").exists()


def test_watcher_rotates_across_calls_and_is_deterministic(
    tmp_path: Path, capsys
) -> None:
    state = tmp_path / "state"
    _write_roster(
        state,
        [
            _entry("opencode/muse-ember-1.1-free", 1),
            _entry("opencode/alpha-one-free", 2),
            _entry("opencode/beta-two-free", 3),
            _entry("opencode/alpha-two-free", 4),
        ],
    )
    args = _args(
        [
            "pick",
            "--role",
            "watcher",
            "--exclude-family",
            "muse-ember-1.1-free",
            "--state-dir",
            str(state),
        ]
    )
    picks = []
    for _ in range(3):
        assert radar.run_pick(args) == 0
        picks.append(capsys.readouterr().out.strip())
    assert picks == [
        "opencode/alpha-one-free",
        "opencode/beta-two-free",
        "opencode/alpha-one-free",
    ]
    # Same state, same next pick: the rotation is deterministic.
    saved = json.loads((state / "pick-state.json").read_text(encoding="utf-8"))
    assert saved["last-picked"]["watcher"] == "opencode/alpha-one-free"
