"""Red/green fixture for `ports:check`; the real ledger is guarded by the `port-ledger` doctor check."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from ports_ledger.cli import main


def _ledger(tmp_path: Path, location: str) -> list[str]:
    (tmp_path / "present.txt").write_text("x")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "present.txt"], check=True)
    entry = {
        "id": "one",
        "feature": "Feature one",
        "source": {"repo": "dotfiles", "path": "x"},
        "status": "ported",
        "location": location,
        "notes": "n",
    }
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"version": 1, "entries": [entry]}))
    return ["--repo", str(tmp_path), "--ledger", str(ledger)]


def test_ports_check_green_then_red(tmp_path: Path) -> None:
    assert main(_ledger(tmp_path, "present.txt")) == 0
    red = _ledger(tmp_path, "gone/away.py")
    assert main(red) == 1
    assert main([*red, "--warn-only"]) == 0


def _repo(tmp_path: Path, entries: list[dict], *, track: bool = True) -> list[str]:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "present.txt").write_text("x")
    (tmp_path / "pkg").mkdir(exist_ok=True)
    (tmp_path / "pkg" / "a.py").write_text("x")
    (tmp_path / "untracked.txt").write_text("x")
    subprocess.run(
        ["git", "-C", str(tmp_path), "add", "present.txt", "pkg/a.py"], check=True
    )
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"version": 1, "entries": entries}))
    return ["--repo", str(tmp_path), "--ledger", str(ledger)]


def _entry(**over: object) -> dict:
    base: dict = {
        "id": "one",
        "feature": "Feature one",
        "source": {"repo": "dotfiles", "path": "x"},
        "status": "ported",
        "location": "present.txt",
        "notes": "n",
    }
    base.update(over)
    return base


def test_tracked_file_and_directory_are_green_untracked_is_red(tmp_path: Path) -> None:
    ok = _repo(tmp_path, [_entry(location="present.txt,pkg")])
    assert main(ok) == 0
    (tmp_path / "ledger.json").write_text(
        json.dumps({"version": 1, "entries": [_entry(location="untracked.txt")]})
    )
    assert main(ok) == 1


def test_symlink_escaping_the_repository_is_red(tmp_path: Path) -> None:
    args = _repo(tmp_path, [_entry(location="link")])
    (tmp_path / "link").symlink_to("/")
    subprocess.run(["git", "-C", str(tmp_path), "add", "link"], check=True)
    assert main(args) == 1


def test_schema_conditionals_and_blank_values_are_red(tmp_path: Path) -> None:
    for entry in (
        _entry(location=None),
        _entry(status="pending", location=None, slug="  "),
        _entry(status="pending", location=None),
    ):
        args = _repo(tmp_path, [entry])
        assert main(args) == 1


def test_empty_entries_and_wire_type_violations_are_red(tmp_path: Path) -> None:
    args = _repo(tmp_path, [])
    assert main(args) == 1
    ledger = Path(args[3])
    for doc in (
        {"version": True, "entries": [_entry()]},
        {"$schema": None, "version": 1, "entries": [_entry()]},
        {"field_schema": "x", "version": 1, "entries": [_entry()]},
    ):
        ledger.write_text(json.dumps(doc))
        assert main(args) == 1


def test_non_git_directory_reports_one_io_failure(tmp_path: Path, capsys) -> None:
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"version": 1, "entries": [_entry()]}))
    assert main(["--repo", str(tmp_path), "--ledger", str(ledger), "--json"]) == 1
    resp = json.loads(capsys.readouterr().out)
    assert [e["code"] for e in resp["errors"]] == ["ERR_IO_FAILURE"]


def test_duplicate_ids_are_red(tmp_path: Path) -> None:
    assert main(_repo(tmp_path, [_entry(), _entry(feature="Other")])) == 1


def test_non_array_entries_is_red_not_a_crash(tmp_path: Path) -> None:
    args = _repo(tmp_path, [_entry()])
    Path(args[3]).write_text(json.dumps({"version": 1, "entries": 1}))
    assert main(args) == 1
    assert main([*args, "--warn-only"]) == 0


def test_directory_with_all_tracked_files_deleted_is_red(tmp_path: Path) -> None:
    args = _repo(tmp_path, [_entry(location="pkg")])
    assert main(args) == 0
    (tmp_path / "pkg" / "a.py").unlink()
    assert main(args) == 1
