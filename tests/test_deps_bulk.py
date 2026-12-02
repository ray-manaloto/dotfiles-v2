"""Bulk gate isolation and command-line safety through the orchestration entry point."""

import subprocess
from types import SimpleNamespace

import pytest
from tasks_py_loader import load_module

bulk = load_module("deps_bulk")


def test_failed_bump_restores_only_its_files(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    pin = tmp_path / "shared pin"
    pin.write_text("base\n")
    subprocess.run(["git", "add", "--", pin.name], cwd=tmp_path, check=True)
    sidecar = tmp_path / "unix/home/.config/mise/locks/example/new.lock"

    def apply(root, row):
        with pin.open("a") as f:
            f.write(row["name"] + "\n")
        if row["name"] in ("broken", "partial"):
            sidecar.parent.mkdir(parents=True, exist_ok=True)
            sidecar.write_text("invalid")
        if row["name"] == "partial":
            raise ValueError("asset unavailable")

    def gate(root):
        if sidecar.exists():
            raise subprocess.CalledProcessError(
                1, ["mise", "run", "gate:slot", "--", "hk", "check", "--all"]
            )

    monkeypatch.setattr(bulk, "gates", gate)
    monkeypatch.setattr(bulk.fixups, "apply", lambda *args: [])
    rows = [dict(name=n, source="test") for n in ("good", "broken", "partial", "later")]
    bulk.apply_group(
        tmp_path, rows, {"test": SimpleNamespace(apply=apply)}, lambda: None
    )
    assert [r["status"] for r in rows] == ["applied", "dropped", "dropped", "applied"]
    assert rows[1]["reason"] == "hk check --all exited 1"
    assert rows[2]["reason"] == "asset unavailable"
    assert pin.read_text() == "base\ngood\nlater\n"
    assert not sidecar.exists()
    assert (
        bulk.command(tmp_path, "git", "show", ":shared pin", capture=True)
        == pin.read_bytes()
    )


def test_command_resolves_mise_config_from_command_worktree(tmp_path, monkeypatch):
    captured = {}

    def run(*args, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(stdout=b"ok")

    monkeypatch.setenv("MISE_CONFIG_DIR", "/stale/source/config")
    monkeypatch.setattr(bulk.subprocess, "run", run)
    assert (
        bulk.command(tmp_path, "mise", "run", "doctor:project", capture=True) == b"ok"
    )
    assert captured["cwd"] == tmp_path
    assert "MISE_CONFIG_DIR" not in captured["env"]


def test_pr_body_handles_missing_release_url(tmp_path):
    tools = tmp_path / "unix/home/.config/mise/assets/release-review-tools.json"
    tools.parent.mkdir(parents=True)
    tools.write_text('{"tools": []}\n')
    body = bulk.pr_body(
        tmp_path,
        [
            {
                "name": "apt:curl",
                "old": "8.5.0",
                "new": "8.6.0",
                "url": None,
                "status": "applied",
            }
        ],
    )
    assert "apt:curl 8.5.0 → 8.6.0 (release link unavailable)" in body


def test_pr_body_lists_each_applied_ubuntu_pin(tmp_path):
    tools = tmp_path / "unix/home/.config/mise/assets/release-review-tools.json"
    tools.parent.mkdir(parents=True)
    tools.write_text('{"tools": []}\n')
    members = [
        dict(name=name, old="1.0", new="1.1", url=f"https://packages.ubuntu.com/{name}")
        for name in ("curl", "git")
    ]
    body = bulk.pr_body(
        tmp_path, [dict(name="apt:ubuntu", status="applied", members=members)]
    )
    for member in members:
        assert f"{member['name']} 1.0 → 1.1 (<{member['url']}>)" in body


@pytest.mark.parametrize(
    "args", [["--ship"], ["--apply", "--dry-run"], ["--apply", "--only", ","]]
)
def test_conflicting_modes_exit_before_discovery(args):
    with pytest.raises(SystemExit) as error:
        bulk.main(args)
    assert error.value.code == 2


def test_default_dry_run_writes_summary_without_creating_branch(tmp_path, monkeypatch):
    monkeypatch.setattr(bulk, "command", lambda *a, **kw: b"abc123")
    candidate = dict(
        name="toy", source="fixture", old="1.0.0", new="1.0.1", location="lock", url=""
    )
    monkeypatch.setattr(bulk.mise_tools, "discover", lambda root: [candidate])
    monkeypatch.setattr(bulk.other_sources, "discover", lambda root: [])
    monkeypatch.setattr(bulk.pins, "discover", lambda root: [])
    monkeypatch.setattr(
        bulk.policy,
        "plan",
        lambda root, rows, *args: [dict(rows[0], status="selected", reason="")],
    )
    monkeypatch.setattr(
        bulk, "new_worktree", lambda *a: pytest.fail("created branch during dry-run")
    )
    args = SimpleNamespace(
        apply=False, only=[], exclude=[], include_majors=False, include_held=False
    )
    assert bulk.execute(tmp_path, args) == 0
    assert len(list(tmp_path.glob(".planning/deps-bulk/*/summary.json"))) == 1


def test_mise_floor_refusal_precedes_worktree_and_all_bumps(tmp_path, monkeypatch):
    selected = [
        dict(name="ollama", source="mise-tool"),
        dict(name="mise", source="renovate-regex", new="2026.12.1"),
    ]

    def refuse(root, rows):
        assert rows[0]["name"] == "mise"
        raise RuntimeError("Run `mise self-update 2026.12.1` before deps:bulk.")

    monkeypatch.setattr(bulk.fixups, "preflight", refuse)
    monkeypatch.setattr(
        bulk, "new_worktree", lambda *a: pytest.fail("created a branch")
    )
    monkeypatch.setattr(bulk, "apply_group", lambda *a: pytest.fail("applied a bump"))
    with pytest.raises(RuntimeError, match=r"mise self-update 2026\.12\.1"):
        bulk.apply_selected(
            tmp_path, None, "base", selected, selected, {}, tmp_path, None, ""
        )
