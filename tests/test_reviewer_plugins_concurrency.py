"""#1212: reviewer-plugins installs run in bounded concurrent chains, keep manifest log order, and stream progress."""

from __future__ import annotations

import importlib.util
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MISE = ROOT / "unix/home/.config/mise"

SPEC = {
    "marketplaces": {"slow": "o/slow", "fast": "o/fast", "other": "o/other"},
    "plugins": ["a@slow", "b@fast", "c@other", "d@slow", "e@present"],
}


def _lib():
    spec = importlib.util.spec_from_file_location(
        "reviewer_plugins_concurrency_under_test", MISE / "lib/reviewer_plugins.py"
    )
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Recorder:
    """A fake `_run`: the slow marketplace's add takes longest, and every call is timed."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.events: list[tuple[str, str]] = []
        self.active = 0
        self.peak = 0

    def __call__(
        self, argv: list[str], timeout: int = 180, env: dict[str, str] | None = None
    ) -> tuple[int, str]:
        target = argv[-1]
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.events.append(("start", target))
        time.sleep(0.3 if target == "o/slow" else 0.05)
        with self.lock:
            self.active -= 1
            self.events.append(("end", target))
        return 0, ""

    def end_index(self, target: str) -> int:
        return self.events.index(("end", target))

    def start_index(self, target: str) -> int:
        return self.events.index(("start", target))


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_concurrent_sync_keeps_manifest_order_and_marketplace_first(
    monkeypatch, tmp_path, harness
) -> None:
    lib = _lib()
    rec = Recorder()
    monkeypatch.setattr(lib, "_run", rec)
    monkeypatch.setattr(lib, "codex_marketplace_refs", lambda home: {})
    streamed: list[str] = []
    if harness == "claude":
        log = lib._sync_claude(
            SPEC, {}, "claude", (set(), {"present"}), progress=streamed.append
        )
        verb = "claude plugin install"
        mp_verb = "claude marketplace add"
    else:
        log = lib._sync_codex(
            SPEC,
            {},
            "codex",
            (set(), {"present"}, {}),
            home=tmp_path,
            progress=streamed.append,
        )
        verb = "codex plugin add"
        mp_verb = "codex marketplace add"
    # The log reads exactly as the serial sync wrote it: marketplaces, then plugins, in manifest order.
    assert log == [
        f"{mp_verb} o/slow: rc=0",
        f"{mp_verb} o/fast: rc=0",
        f"{mp_verb} o/other: rc=0",
        *[f"{verb} {pid}: rc=0" for pid in SPEC["plugins"]],
    ]
    if harness == "claude":
        # Concurrency: the fast chains finished while the slow marketplace was still cloning.
        assert rec.end_index("b@fast") < rec.end_index("o/slow")
    else:
        # Codex marketplace mutations run one at a time (one config.toml); the fast add waits for the slow one.
        assert rec.start_index("o/fast") > rec.end_index("o/slow")
    # Ordering: a plugin never starts before its own marketplace's add has finished.
    for pid, mp in (("a@slow", "o/slow"), ("d@slow", "o/slow"), ("b@fast", "o/fast")):
        assert rec.start_index(pid) > rec.end_index(mp)
    # Every line streamed once, as it finished (so the slow chain's lines come last).
    assert sorted(streamed) == sorted(log)
    if harness == "claude":
        assert streamed[-1].endswith("d@slow: rc=0")


def test_sync_jobs_bounds_concurrency(monkeypatch) -> None:
    lib = _lib()
    rec = Recorder()
    monkeypatch.setattr(lib, "_run", rec)
    spec = {
        "marketplaces": {f"m{i}": f"o/m{i}" for i in range(8)},
        "plugins": [f"p@m{i}" for i in range(8)],
    }
    monkeypatch.setenv(lib.SYNC_JOBS_ENV, "3")
    lib._sync_claude(spec, {}, "claude", (set(), set()))
    assert rec.peak == 3
    rec2 = Recorder()
    monkeypatch.setattr(lib, "_run", rec2)
    monkeypatch.setenv(lib.SYNC_JOBS_ENV, "1")
    lib._sync_claude(spec, {}, "claude", (set(), set()))
    assert rec2.peak == 1


@pytest.mark.parametrize(
    ("raw", "want"), [("", 6), ("4", 4), ("0", 1), ("999", 32), ("x", 6)]
)
def test_sync_jobs_env_override(monkeypatch, raw, want) -> None:
    lib = _lib()
    monkeypatch.setenv(lib.SYNC_JOBS_ENV, raw)
    assert lib.sync_jobs() == want


def test_main_streams_each_line_once(monkeypatch, capsys) -> None:
    lib = _lib()

    def fake_sync(manifest, home, *, plugins_only=False, progress):
        progress("claude plugin install a@m: rc=0")
        progress("claude plugin install a@m: rc=0")
        return [
            "claude plugin install a@m: rc=0",
            "claude plugin install a@m: rc=0",
            "repowise: guard ok",
        ]

    monkeypatch.setattr(lib, "sync", fake_sync)
    monkeypatch.setattr(lib, "load_manifest", lambda: {})
    monkeypatch.setattr(
        lib, "_platform", lambda home: {"os": "linux", "env": "container"}
    )
    assert lib.main(["sync"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "claude plugin install a@m: rc=0",
        "claude plugin install a@m: rc=0",
        "repowise: guard ok",
    ]


def test_claude_marketplace_add_raises_claudes_git_timeout(monkeypatch) -> None:
    """Side-by-side clones share the link; Claude's own 120 s git timeout must not cut a slow one short."""
    lib = _lib()
    seen: list[tuple[list[str], int, dict[str, str] | None]] = []
    monkeypatch.setattr(
        lib,
        "_run",
        lambda argv, timeout=180, env=None: (
            seen.append((argv, timeout, env)) or (0, "")
        ),
    )
    lib._sync_claude(SPEC, {}, "claude", (set(), {"present"}))
    adds = [
        (t, e) for argv, t, e in seen if argv[1:4] == ["plugin", "marketplace", "add"]
    ]
    assert adds and all(
        t == lib.MARKETPLACE_ADD_TIMEOUT_S
        and e
        == {
            "CLAUDE_CODE_PLUGIN_GIT_TIMEOUT_MS": str(
                lib.MARKETPLACE_ADD_TIMEOUT_S * 1000
            )
        }
        for t, e in adds
    )


def test_sync_repairs_serially_after_a_concurrent_pass(monkeypatch, tmp_path) -> None:
    """Concurrent CLI writers may lose an entry while exiting 0: sync re-reads the state and runs each harness
    once more with one CLI call at a time, so the final state matches a serial run."""
    lib = _lib()
    monkeypatch.delenv(lib.SYNC_JOBS_ENV, raising=False)
    monkeypatch.setattr(lib, "gate_errors", lambda spec: [])
    monkeypatch.setattr(lib, "_platform", lambda home: {})
    monkeypatch.setattr(
        lib, "_harness_bins", lambda manifest, home: {"claude": "claude"}
    )
    monkeypatch.setattr(lib, "sync_repowise_guard", lambda home: [])
    reads = iter(["first", "re-read"])
    monkeypatch.setattr(lib, "_read_states", lambda bins: {"claude": next(reads)})
    passes: list[tuple[object, int]] = []
    pass1 = ["claude plugin install lost@mp: rc=0"]

    def fake_sync(spec, host, binary, state, progress=None):
        passes.append((state, lib.sync_jobs()))
        if state == "re-read":
            return ["claude plugin install lost@mp: rc=0"]
        return pass1

    monkeypatch.setattr(lib, "_sync_claude", fake_sync)
    log = lib.sync({"claude": SPEC}, tmp_path)
    assert passes == [("first", lib.SYNC_JOBS), ("re-read", 1)]
    assert log == [*pass1, "claude plugin install lost@mp: rc=0"]
    assert lib.sync_jobs() == lib.SYNC_JOBS
    # A failed pass is reported as is and never retried (a Codex re-point would remove and roll back again);
    # a pass that did nothing has nothing to lose; serial runs (JOBS=1) make one pass.
    for first_lines, jobs in (
        ([f"{lib.FAIL}claude plugin install x@mp: rc=1"], ""),
        ([], ""),
        (["SKIP: codex plugin add x@r: needs a ChatGPT sign-in (codex login)"], ""),
        (list(pass1), "1"),
    ):
        if jobs:
            monkeypatch.setenv(lib.SYNC_JOBS_ENV, jobs)
        pass1[:] = first_lines
        reads = iter(["first"])
        passes.clear()
        lib.sync({"claude": SPEC}, tmp_path)
        assert [p[0] for p in passes] == ["first"]


def test_a_failed_add_is_retried_once_and_logs_each_attempt(monkeypatch) -> None:
    """#1212: one bounded retry, and the FAIL line carries rc, elapsed seconds and the error's first lines."""
    lib = _lib()
    monkeypatch.setattr(lib, "RETRY_DELAY_S", 0)
    outs = iter([(1, "fatal: clone timed out\nhint: x\nmore\nlast"), (0, "ok")])
    calls: list[list[str]] = []

    def run(argv, **_kw):
        calls.append(argv)
        return next(outs)

    monkeypatch.setattr(lib, "_run", run)
    rc, _out, line = lib._run_retried("claude marketplace add o/r", ["claude", "add"])
    assert rc == 0 and len(calls) == 2
    assert line.startswith(
        "claude marketplace add o/r: rc=0 (retried; attempt 1: rc=1 after "
    )
    assert "fatal: clone timed out | hint: x | more" in line and "last" not in line

    outs = iter([(1, "boom one"), (128, "boom two")])
    rc, _out, line = lib._run_retried(
        "claude plugin install p@m", ["claude", "install"]
    )
    assert rc == 128 and line.startswith(lib.FAIL)
    assert "attempt 1: rc=1 after" in line and "boom one" in line
    assert "attempt 2: rc=128 after" in line and "boom two" in line


def test_retry_if_false_stops_after_one_attempt(monkeypatch) -> None:
    lib = _lib()
    monkeypatch.setattr(lib, "RETRY_DELAY_S", 0)
    calls: list[list[str]] = []

    def run(argv, **_kw):
        calls.append(argv)
        return 1, "authentication required"

    monkeypatch.setattr(lib, "_run", run)
    rc, _out, line = lib._run_retried(
        "codex plugin add p@m",
        ["codex"],
        retry_if=lambda o: "authentication required" not in o,
    )
    assert rc == 1 and len(calls) == 1 and "attempt 2" not in line


def test_a_timed_out_attempt_is_not_retried(monkeypatch) -> None:
    lib = _lib()
    monkeypatch.setattr(lib, "RETRY_DELAY_S", 0)
    calls: list[list[str]] = []

    def run(argv, **_kw):
        calls.append(argv)
        return lib.TIMEOUT_RC, "timed out after 900 seconds"

    monkeypatch.setattr(lib, "_run", run)
    rc, _out, line = lib._run_retried("claude marketplace add o/r", ["claude"])
    assert rc == lib.TIMEOUT_RC and len(calls) == 1 and "attempt 2" not in line


def test_codex_marketplace_mutations_never_overlap(monkeypatch, tmp_path) -> None:
    """Re-points (remove, add, maybe rollback) of two marketplaces must not interleave in Codex's config.toml."""
    lib = _lib()
    monkeypatch.setenv("DOTFILES_REVIEWER_PLUGINS_JOBS", "6")
    active = 0
    peak = 0
    guard = threading.Lock()

    def run(argv, **_kw):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with guard:
            active -= 1
        return 0, "ok"

    monkeypatch.setattr(lib, "_run", run)
    monkeypatch.setattr(lib, "codex_marketplace_refs", lambda _home: {})
    monkeypatch.setattr(
        lib, "_marketplaces", lambda spec, host: {f"m{i}": f"o/r{i}" for i in range(6)}
    )
    log = lib._sync_codex(
        {"plugins": []}, {}, "codex", (set(), set(), {}), home=tmp_path
    )
    assert len(log) == 6 and all(line.endswith(": rc=0") for line in log)
    assert peak == 1
