"""Logic of the two verification-altitude hk helpers (doctor_canaries, altitude_lint)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "tasks/py" / f"{name}.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


canaries = _load("doctor_canaries")
lint = _load("altitude_lint")


def _repo(
    tmp_path: Path, checks: dict[str, str], covered: dict[str, int], uncovered: str = ""
) -> Path:
    """A fake repo: `checks` name -> run command; `covered` name -> exit code its fixture script returns."""
    lines = []
    for name, run in checks.items():
        lines.append(f"[doctor.checks.{name}]\nrun = '''{run}'''\n")
    (tmp_path / "mise.toml").write_text("\n".join(lines))
    fx = tmp_path / "tests/fixtures/doctor-canaries"
    for name in covered:
        (fx / name / "tree").mkdir(parents=True)
        (fx / name / "expect.txt").write_text("boom\n")
    fx.mkdir(parents=True, exist_ok=True)
    (fx / "uncovered.txt").write_text(uncovered)
    return tmp_path


def test_canary_must_fail_with_expected_text(tmp_path: Path) -> None:
    failing = "python3 -c \"import sys; print('boom'); sys.exit(1)\""
    passing = "python3 -c 'print(1)'"
    silent = "python3 -c 'import sys; sys.exit(1)'"
    repo = _repo(
        tmp_path, {"a": failing, "b": passing, "c": silent}, {"a": 1, "b": 0, "c": 1}
    )
    fx = repo / "tests/fixtures/doctor-canaries"
    assert canaries.run_canary(repo, "a", failing, fx / "a") is None
    assert "cannot fail" in (canaries.run_canary(repo, "b", passing, fx / "b") or "")
    assert "expected text" in (canaries.run_canary(repo, "c", silent, fx / "c") or "")


def test_uncovered_ratchet_lists_only_comments_and_names(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path, {"a": "true"}, {}, uncovered="# why\nfoo  # trailing\n\nbar\n"
    )
    assert canaries.uncovered_names(repo) == {"foo", "bar"}
    assert set(canaries.registered_checks(repo)) == {"a"}


def test_altitude_lint_flags_added_config_reader_only() -> None:
    src = (
        "ROOT = 1\n"
        "def test_reads(): ROOT / 'hk.pkl'\n"
        "def test_isolated(tmp_path): ROOT / 'hk.pkl'\n"
        "# altitude-ok: input to our parser\n"
        "def test_allowed(): ROOT / 'hk.pkl'\n"
        "def test_plain(): assert 1\n"
    )
    out = lint.findings("t.py", src, None)
    assert len(out) == 1 and "t.py:2" in out[0] and "test_reads" in out[0]
    assert lint.findings("t.py", src, {99}) == []


def test_baseline_names_parse_and_missing_baseline(tmp_path: Path) -> None:
    assert canaries.parse_names("# c\nfoo # t\n\nbar\n") == {"foo", "bar"}
    assert canaries.baseline_names(tmp_path) is None


def test_main_checks_is_none_without_origin_main(tmp_path: Path) -> None:
    assert canaries.main_checks(tmp_path) is None
    assert canaries.checks_from(
        {"doctor": {"checks": {"a": {"run": "x"}, "b": 1}}}
    ) == {"a": "x"}
