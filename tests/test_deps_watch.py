"""deps_watch version comparison and offline stale detection."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "deps_watch", _REPO / "tasks/py/deps_watch.py"
)
assert _spec is not None and _spec.loader is not None
dw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dw)


@pytest.mark.parametrize(
    ("pinned", "fixed_in", "expected"),
    [
        ("0.48.0", "v0.49.0", False),
        ("0.49.0", "v0.49.0", True),
        ("0.49", "v0.49.0", True),
        ("2026.11.16", "v2026.11.17", False),
        (None, "v1.0.0", False),
        ("1.0.0", None, False),
    ],
)
def test_pin_has_fix(pinned: str | None, fixed_in: str | None, expected: bool) -> None:
    assert dw.pin_has_fix(pinned, fixed_in) is expected


@pytest.mark.parametrize(
    ("state", "pin_text", "verified", "expect"),
    [
        ("shipped_in_release", "v = 0.48.0", None, []),
        ("shipped_in_release", "v = 0.49.1", None, ["refresh needed"]),
        ("shipped_in_release", "no version here", None, ["no longer matches"]),
        ("ready_to_apply", "v = 0.49.0", "0.49.0", ["remove the workaround"]),
        ("ready_to_apply", "v = 0.48.0", "0.49.0", ["refresh needed"]),  # downgraded
        ("ready_to_apply", "v = 0.50.0", "0.49.0", ["refresh needed"]),  # not proven
        ("ready_to_apply", "v = 0.49.0", None, ["refresh needed"]),
        ("ready_to_apply", "no version here", "0.49.0", ["no longer matches"]),
        ("open", "v = 0.48.0", None, []),
    ],
)
def test_stale_entries(
    tmp_path: Path, state: str, pin_text: str, verified: str | None, expect: list[str]
) -> None:
    (tmp_path / "pin.txt").write_text(pin_text)
    (tmp_path / "wa.sh").write_text("")
    asset = tmp_path / dw.ASSET
    asset.parent.mkdir(parents=True)
    entry = {
        "id": "x",
        "upstream": {"repo": "o/r", "number": 1},
        "state": state,
        "fixed_in": "v0.49.0",
        "verified_pin": verified,
        "pin": {"path": "pin.txt", "regex": r"v = ([0-9.]+)"},
        "workarounds": [{"path": "wa.sh", "note": "n"}],
    }
    asset.write_text(json.dumps({"entries": [entry]}))
    warns = dw.stale_entries(tmp_path)
    assert len(warns) == len(expect)
    for warn, needle in zip(warns, expect, strict=True):
        assert needle in warn
    if "remove the workaround" not in expect:
        assert not any("remove the workaround" in w for w in warns)


@pytest.mark.parametrize(
    ("responses", "expected"),
    [
        ({"v0.49.0": "ahead"}, True),
        ({"v0.49.0": "identical"}, True),
        ({"v0.49.0": "behind"}, False),
        ({"v0.49.0": "diverged"}, False),
        ({"v0.49.0": None, "0.49.0": "ahead"}, True),  # v-tag 404 then bare tag
        ({"v0.49.0": None, "0.49.0": None}, False),
        ({"v0.49.0": RuntimeError("HTTP 502")}, RuntimeError),
    ],
)
def test_pinned_contains(
    monkeypatch: pytest.MonkeyPatch, responses: dict, expected: object
) -> None:
    def fake_gh(path: str) -> dict[str, str]:
        r = responses[path.rsplit("...", 1)[1]]
        if r is None:
            raise RuntimeError("gh api: gh: Not Found (HTTP 404)")
        if isinstance(r, Exception):
            raise r
        return {"status": r}

    monkeypatch.setattr(dw, "_gh", fake_gh)
    if expected is RuntimeError:
        with pytest.raises(RuntimeError):
            dw._pinned_contains("o/r", "abc", "0.49.0")
    else:
        assert dw._pinned_contains("o/r", "abc", "0.49.0") is expected


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        (
            {"v3": "behind", "v2": "behind", "v1": "ahead"},
            "v2",
        ),  # normal: fix in v2, v3
        (
            {"v3": "ahead", "v2": "behind", "v1": "ahead"},
            "v2",
        ),  # newest lacks fix, older has it
        ({"v3": "ahead", "v2": "ahead", "v1": "ahead"}, None),  # none contain it
        ({"v3": "ahead", "v2": "identical", "v1": "ahead"}, "v2"),
    ],
)
def test_oldest_release_with(
    monkeypatch: pytest.MonkeyPatch, statuses: dict, expected: str | None
) -> None:
    def fake_gh(path: str) -> object:
        if "/releases" in path:
            return [{"tag_name": t} for t in statuses]
        return {"status": statuses[path.split("/compare/")[1].split("...")[0]]}

    monkeypatch.setattr(dw, "_gh", fake_gh)
    assert dw._oldest_release_with("o/r", "abc") == expected


def test_empty_registry_is_valid_and_handled(tmp_path: Path) -> None:
    """Dropping the last entry after its workaround is removed must leave a valid registry."""
    import sys

    root = Path(__file__).resolve().parents[1]
    asset = tmp_path / dw.ASSET
    asset.parent.mkdir(parents=True)
    asset.write_text(json.dumps({"$schema": "x", "entries": []}))

    sys.path.insert(0, str(root / "unix/home/.config/mise/lib"))
    try:
        from dotfiles_py.generated.watched_issues_schema import WatchedIssues

        assert WatchedIssues.model_validate_json(asset.read_text()).entries == []
    finally:
        sys.path.remove(str(root / "unix/home/.config/mise/lib"))

    assert dw.stale_entries(tmp_path) == []
    assert dw.main(["--repo", str(tmp_path)]) == 0

    spec = importlib.util.spec_from_file_location(
        "doctor_checks", root / "tasks/py/doctor_checks.py"
    )
    assert spec is not None
    assert spec.loader is not None
    dc = importlib.util.module_from_spec(spec)
    sys.modules["doctor_checks"] = dc
    spec.loader.exec_module(dc)
    (tmp_path / "tasks/py").mkdir(parents=True)
    (tmp_path / "tasks/py/deps_watch.py").write_text(
        (root / "tasks/py/deps_watch.py").read_text()
    )
    assert dc.check_stale_workaround(tmp_path)[0] == []
