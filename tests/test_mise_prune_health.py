"""Unit tests for the mise-prune-health doctor check: receipt scan and decision logic."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from tasks_py_loader import load_module

DOC = load_module("doctor_checks")


def _receipt(installs: Path, tool: str, version: str, target: str) -> Path:
    folder = installs / tool / version / ".mise-uv"
    folder.mkdir(parents=True)
    receipt = folder / "python.json"
    receipt.write_text(json.dumps([target, "core:python:3.15.3:x"]), encoding="utf-8")
    return receipt


def _python(installs: Path, version: str) -> str:
    exe = installs / "python" / version / "bin" / "python"
    exe.parent.mkdir(parents=True)
    exe.write_text("", encoding="utf-8")
    return str(exe)


def test_stale_receipts_scan(tmp_path: Path) -> None:
    installs = tmp_path / "installs"
    good_target = _python(installs, "3.15.3")
    good = _receipt(installs, "pipx-cpplint", "2.0.2~uv~good", good_target)
    missing = _receipt(
        installs, "pipx-cpplint", "2.0.2~uv~missing", str(tmp_path / "gone" / "bin")
    )
    old_layout = _receipt(
        installs,
        "pypi-gersemi",
        "0.29.2~uv~old",
        good_target.replace("python/3.15.3", "python-j4xtymrb"),
    )
    unreadable = installs / "pypi-gcovr" / "8.8~uv~bad" / ".mise-uv" / "python.json"
    unreadable.parent.mkdir(parents=True)
    unreadable.write_text("not json", encoding="utf-8")
    # An alias symlink repeats its target's receipt; the scan reports the target once.
    (installs / "pypi-gersemi" / "latest").symlink_to(
        installs / "pypi-gersemi" / "0.29.2~uv~old"
    )

    stale = DOC.stale_python_receipts(installs)

    assert len(stale) == 3  # the alias receipt is reported once, not repeated
    receipts = {path for path, _target in stale}
    assert receipts == {missing, old_layout, unreadable}
    assert good not in receipts
    assert dict(stale)[unreadable] == "<unreadable>"


def test_receipt_scan_treats_any_non_list_shape_as_unreadable(tmp_path: Path) -> None:
    """A stale receipt holding valid JSON that is not a nonempty list (e.g. `{}` or `[]`) is
    unreadable, never a crash: every shape is reported against its own path and the scan goes on."""
    installs = tmp_path / "installs"
    shapes = [
        ("1.0~uv~object", "{}"),
        ("1.1~uv~empty", "[]"),
        ("1.2~uv~scalar", "123"),
        ("1.3~uv~string", '"not-a-path-list"'),
        ("1.4~uv~dict0", '{"0": "x"}'),
    ]
    receipts = []
    for version, payload in shapes:
        receipt = installs / "pipx-cpplint" / version / ".mise-uv" / "python.json"
        receipt.parent.mkdir(parents=True)
        receipt.write_text(payload, encoding="utf-8")
        receipts.append(receipt)

    stale = DOC.stale_python_receipts(installs)

    assert dict(stale) == {receipt: "<unreadable>" for receipt in receipts}


def test_a_folder_the_scan_cannot_read_fails_the_check(
    tmp_path: Path, monkeypatch
) -> None:
    """Path.glob skips an unreadable folder, so without its own test the check would pass."""
    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(DOC, "_live_host_skipped", lambda: False)
    assert DOC.check_mise_prune_health(tmp_path)[0] == []  # no installs yet
    tool = tmp_path / "installs" / "pipx-cpplint"
    tool.mkdir(parents=True)
    for folder in (tool, tool.parent):
        folder.chmod(0)
        try:
            errors, _msg = DOC.check_mise_prune_health(tmp_path)
        finally:
            folder.chmod(0o755)
        assert len(errors) == 1 and f"cannot read {folder}," in errors[0]


def test_receipt_repairs_groups_variants_by_tool_and_version(tmp_path: Path) -> None:
    installs = tmp_path / "installs"
    stale = [
        (_receipt(installs, "pipx-cpplint", "2.0.2~uv~aa", "/x"), "/x"),
        (_receipt(installs, "pipx-cpplint", "2.0.2~uv~bb", "/x"), "/x"),
        (_receipt(installs, "pypi-gersemi", "0.29.2~uv~cc", "/x"), "/x"),
    ]
    assert DOC.receipt_repairs(stale) == [
        ("pipx:cpplint", "2.0.2"),
        ("pypi:gersemi", "0.29.2"),
    ]


def test_health_fails_on_stale_receipts_and_names_the_repair(tmp_path: Path) -> None:
    stale = [
        (_receipt(tmp_path / "installs", "pipx-cpplint", "2.0.2~uv~aa", "/x"), "/x")
    ]
    errors, _msg = DOC.mise_prune_health(stale)
    assert any(
        "mise uninstall --all --yes pipx:cpplint@2.0.2 && mise install pipx:cpplint@2.0.2"
        in error
        for error in errors
    )
    assert DOC.mise_prune_health([])[0] == []


def test_health_names_unrepairable_receipts_even_when_others_are_repairable(
    tmp_path: Path,
) -> None:
    """A Python-tool receipt gets no repair group, but must never vanish when another receipt does."""
    installs = tmp_path / "installs"
    repairable = _receipt(installs, "pipx-cpplint", "2.0.2~uv~aa", "/gone")
    python_receipt = _receipt(installs, "python", "3.15.3~uv~bb", "/gone")
    errors, _msg = DOC.mise_prune_health(
        [(repairable, "/gone"), (python_receipt, "/gone")]
    )
    text = "\n".join(errors)
    assert "pipx:cpplint@2.0.2" in text
    assert str(python_receipt) in text


def test_health_reports_stale_python_receipt_without_a_repair_group(
    tmp_path: Path,
) -> None:
    """A stale receipt the repair grouping cannot name still fails the check (never a silent pass)."""
    installs = tmp_path / "installs"
    stale = [(_receipt(installs, "python", "3.15.3~uv~aa", "/x"), "/x")]
    assert DOC.receipt_repairs(stale) == []
    errors, _msg = DOC.mise_prune_health(stale)
    assert errors and "stale uv receipt(s)" in errors[0]


def test_installs_root_follows_mise_precedence(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path / "data"))
    assert DOC.mise_installs_dir() == tmp_path / "data" / "installs"
    monkeypatch.delenv("MISE_DATA_DIR")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert DOC.mise_installs_dir() == tmp_path / "xdg" / "mise" / "installs"
    monkeypatch.delenv("XDG_DATA_HOME")
    assert DOC.mise_installs_dir() == (
        Path.home() / ".local" / "share" / "mise" / "installs"
    )


def test_receipt_spelled_through_a_symlinked_data_dir_is_not_stale(
    tmp_path: Path,
) -> None:
    """#1233: a guest's ~/.local/share/mise -> /opt/mise; a receipt naming the Python through the link
    names a valid install (mise prunes fine), while a link to a Python outside installs/python stays stale."""
    real = tmp_path / "opt-mise"
    installs = real / "installs"
    _python(installs, "3.13.18")
    alias = tmp_path / "home-share-mise"
    alias.symlink_to(real)
    via_link = str(alias / "installs" / "python" / "3.13.18" / "bin" / "python")
    outside = tmp_path / "elsewhere" / "bin" / "python"
    outside.parent.mkdir(parents=True)
    outside.write_text("", encoding="utf-8")
    ok = _receipt(installs, "pypi-kaggle", "2.2.5~uv~link", via_link)
    bad = _receipt(installs, "pypi-modal", "1.7.1~uv~out", str(outside))

    stale = DOC.stale_python_receipts(installs)

    assert {path for path, _target in stale} == {bad}
    assert ok not in dict(stale)
