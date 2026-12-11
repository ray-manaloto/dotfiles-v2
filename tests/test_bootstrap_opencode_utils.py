"""bootstrap:herdr-mods and bootstrap:session-takeover deploy the opencode-utils-owned
artifacts as managed copies: sync, honest read-only --check, and skip-without-checkout."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MISE_TASKS_DIR = ROOT / "unix" / "home" / ".config" / "mise" / "tasks"
HERDR_MODS_TASK = MISE_TASKS_DIR / "bootstrap" / "herdr-mods"
SESSION_TAKEOVER_TASK = MISE_TASKS_DIR / "bootstrap" / "session-takeover"

OWNED_MODS = ("pr-flow", "hft-repair-status", "usage-limits")
LOCAL_MODS = ("env-stats", "env-board-controls", "disk-stats")
SESSION_TAKEOVER_FILES = (
    "index.ts",
    "agentsview.ts",
    "census.ts",
    "enumerate.ts",
    "template.ts",
    "tools.ts",
)

requires_rsync = pytest.mark.skipif(
    shutil.which("rsync") is None,
    reason="bootstrap:herdr-mods sync needs rsync on PATH",
)


def _make_stub(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(f"#!/usr/bin/env bash\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def _probe_env(tmp_path: Path, home: Path, **extra: str) -> dict[str, str]:
    """Env where the macOS-host gate passes on any platform and herdr-app calls are logged."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    _make_stub(bin_dir, "uname", "echo Darwin\n")
    _make_stub(
        bin_dir,
        "herdr-app",
        'printf "%s\\n" "$*" >> "$HOME/herdr-app-calls.log"\necho "check passed: $1"\n',
    )
    # Keep the rsync requires_rsync checks sees on PATH inside the subprocess too.
    dirs = [str(bin_dir), str(Path(sys.executable).parent)]
    rsync = shutil.which("rsync")
    if rsync:
        dirs.append(str(Path(rsync).parent))
    dirs += ["/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    return {
        "HOME": str(home),
        "PATH": ":".join(dict.fromkeys(dirs)),
        **extra,
    }


def _run(task: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(task)], env=env, capture_output=True, text=True, check=False
    )


def _write_owned_mod(root: Path, name: str) -> None:
    mod = root / "tools" / "herdr-mods" / "mods" / name
    (mod / "lib").mkdir(parents=True)
    (mod / "test").mkdir()
    (mod / "generated" / "lib").mkdir(parents=True)
    (mod / "main.js").write_text(f"// {name} main\n", encoding="utf-8")
    (mod / "mod.json").write_text('{"place":"none"}\n', encoding="utf-8")
    (mod / "lib" / "kit.js").write_text("// stale kit copy\n", encoding="utf-8")
    (mod / "lib" / "ui-kit.js").write_text("// stale ui-kit copy\n", encoding="utf-8")
    (mod / "test" / "upstream.mjs").write_text("// upstream test\n", encoding="utf-8")
    (mod / "generated" / "herdr.d.ts").write_text("// generated\n", encoding="utf-8")
    (mod / "generated" / "lib" / "gpui-kit.d.ts").write_text(
        "// generated\n", encoding="utf-8"
    )


def _write_kit(root: Path) -> None:
    kit = root / "tools" / "herdr-mods" / "kit"
    kit.mkdir(parents=True)
    (kit / "lib-kit.js").write_text("export const K = 1;\n", encoding="utf-8")
    (kit / "ui-kit.js").write_text("export const U = 1;\n", encoding="utf-8")


def _write_local_mods(herdr_home: Path) -> None:
    mods = herdr_home / "mods"
    for name in ("env-stats", "env-board-controls"):
        (mods / name).mkdir(parents=True)
        (mods / name / "main.js").write_text("// local\n", encoding="utf-8")
    (mods / "disk-stats").mkdir(parents=True)
    for file in ("main.js", "mod.json", "data.js"):
        (mods / "disk-stats" / file).write_text("// local\n", encoding="utf-8")


def _write_main_layout(herdr_home: Path) -> None:
    layouts = herdr_home / "layouts"
    layouts.mkdir(parents=True)
    (layouts / "main.json").write_text(
        json.dumps(
            {
                "id": "root",
                "type": "column",
                "children": [
                    {
                        "id": "status",
                        "type": "block",
                        "size": {"px": 28},
                        "content": {"mod": "workspace-status"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


def _herdr_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    home = tmp_path / "home"
    herdr_home = home / ".config" / "herdr-app"
    _write_local_mods(herdr_home)
    _write_main_layout(herdr_home)
    src = tmp_path / "opencode-utils"
    for name in OWNED_MODS:
        _write_owned_mod(src, name)
    _write_kit(src)
    return home, herdr_home, src


@requires_rsync
def test_herdr_mods_bootstrap_syncs_owned_mods_and_kit(tmp_path: Path) -> None:
    home, herdr_home, src = _herdr_fixture(tmp_path)
    live_ul = herdr_home / "mods" / "usage-limits"
    (live_ul / "generated").mkdir(parents=True)
    (live_ul / "generated" / "herdr.d.ts").write_text(
        "// app-written\n", encoding="utf-8"
    )
    (live_ul / "stale-upstream.js").write_text(
        "// old upstream clone\n", encoding="utf-8"
    )

    res = _run(HERDR_MODS_TASK, _probe_env(tmp_path, home, HERDR_MODS_SRC=str(src)))
    assert res.returncode == 0, res.stderr

    for name in OWNED_MODS:
        deployed = herdr_home / "mods" / name
        assert (deployed / "main.js").is_file()
        assert not (deployed / "test").exists()
        if name != "usage-limits":
            assert not (deployed / "generated").exists()
        assert (deployed / "lib" / "kit.js").read_text(
            encoding="utf-8"
        ) == "export const K = 1;\n"
        assert (deployed / "lib" / "ui-kit.js").read_text(
            encoding="utf-8"
        ) == "export const U = 1;\n"
    # The app-written generated/ surface survives --delete; stale upstream files do not.
    assert (live_ul / "generated" / "herdr.d.ts").read_text(
        encoding="utf-8"
    ) == "// app-written\n"
    assert not (live_ul / "stale-upstream.js").exists()

    stats = json.loads(
        (herdr_home / "layouts" / "main-stats.json").read_text(encoding="utf-8")
    )
    assert stats["children"][0]["id"] == "status-row"
    assert stats["children"][0]["children"][1]["content"]["mod"] == "usage-limits"

    calls = (home / "herdr-app-calls.log").read_text(encoding="utf-8").splitlines()
    checked = {
        Path(line.split()[-1]).name for line in calls if line.startswith("check ")
    }
    assert set(OWNED_MODS) | set(LOCAL_MODS) <= checked


@requires_rsync
def test_herdr_mods_check_is_read_only_and_honest(tmp_path: Path) -> None:
    home, herdr_home, src = _herdr_fixture(tmp_path)
    env = _probe_env(tmp_path, home, HERDR_MODS_SRC=str(src))
    assert _run(HERDR_MODS_TASK, env).returncode == 0

    check_env = {**env, "usage_check": "true"}
    ok = _run(HERDR_MODS_TASK, check_env)
    assert ok.returncode == 0, ok.stderr

    # mtime-only changes are not drift: the comparison is checksum-based.
    touched = herdr_home / "mods" / "pr-flow" / "main.js"
    touched.touch()
    assert _run(HERDR_MODS_TASK, check_env).returncode == 0

    drifted = herdr_home / "mods" / "usage-limits" / "main.js"
    drifted.write_text("// drift\n", encoding="utf-8")
    bad = _run(HERDR_MODS_TASK, check_env)
    assert bad.returncode != 0
    assert "usage-limits differs" in bad.stderr
    assert drifted.read_text(encoding="utf-8") == "// drift\n"

    drifted.unlink()
    missing = _run(HERDR_MODS_TASK, check_env)
    assert missing.returncode != 0
    assert "missing" in missing.stderr


@requires_rsync
def test_herdr_mods_default_checkout_resolves_through_symlinked_config(
    tmp_path: Path,
) -> None:
    # The Option A deploy links ~/.config/mise into the checkout; walking `..`
    # lexically from that symlink would land outside the repo and silently skip.
    fake_repo = tmp_path / "dotfiles-v2"
    task_dir = fake_repo / "unix" / "home" / ".config" / "mise" / "tasks" / "bootstrap"
    task_dir.mkdir(parents=True)
    shutil.copy2(HERDR_MODS_TASK, task_dir / "herdr-mods")
    src = tmp_path / "opencode-utils"
    for name in OWNED_MODS:
        _write_owned_mod(src, name)
    _write_kit(src)
    home = tmp_path / "home"
    link = home / ".config" / "mise"
    link.parent.mkdir(parents=True)
    link.symlink_to(fake_repo / "unix" / "home" / ".config" / "mise")
    herdr_home = home / ".config" / "herdr-app"

    res = _run(link / "tasks" / "bootstrap" / "herdr-mods", _probe_env(tmp_path, home))
    assert res.returncode == 0, res.stderr
    for name in OWNED_MODS:
        assert (herdr_home / "mods" / name / "main.js").is_file()


def test_herdr_mods_bootstrap_skips_without_checkout(tmp_path: Path) -> None:
    home = tmp_path / "home"
    herdr_home = home / ".config" / "herdr-app"
    _write_local_mods(herdr_home)
    env = _probe_env(tmp_path, home, HERDR_MODS_SRC=str(tmp_path / "absent"))
    res = _run(HERDR_MODS_TASK, env)
    assert res.returncode == 0
    assert "skipping owned-mod sync" in res.stderr
    for name in OWNED_MODS:
        assert not (herdr_home / "mods" / name).exists()

    # --check agrees with the sync contract: missing owned mods are skipped too.
    check = _run(HERDR_MODS_TASK, {**env, "usage_check": "true"})
    assert check.returncode == 0, check.stderr
    assert "no checkout to deploy from" in check.stdout


def _write_session_takeover_src(root: Path) -> Path:
    src = root / "packages" / "typescript" / "src" / "plugin" / "session-takeover"
    src.mkdir(parents=True)
    for name in SESSION_TAKEOVER_FILES:
        (src / name).write_text(f"// {name}\n", encoding="utf-8")
    (src / "README.md").write_text("# not deployed\n", encoding="utf-8")
    return src


def test_session_takeover_bootstrap_installs_plugin_ts_set(tmp_path: Path) -> None:
    home = tmp_path / "home"
    src = tmp_path / "opencode-utils"
    _write_session_takeover_src(src)
    dst = home / ".config" / "opencode" / "plugins" / "session-takeover"
    dst.mkdir(parents=True)
    (dst / "old-sibling.ts").write_text("// removed upstream\n", encoding="utf-8")

    env = _probe_env(tmp_path, home, OPENCODE_UTILS_SRC=str(src))
    res = _run(SESSION_TAKEOVER_TASK, env)
    assert res.returncode == 0, res.stderr
    assert sorted(path.name for path in dst.iterdir()) == sorted(SESSION_TAKEOVER_FILES)
    assert (dst / "index.ts").read_text(encoding="utf-8") == "// index.ts\n"

    check_env = {**env, "usage_check": "true"}
    ok = _run(SESSION_TAKEOVER_TASK, check_env)
    assert ok.returncode == 0, ok.stderr

    (dst / "census.ts").write_text("// drift\n", encoding="utf-8")
    bad = _run(SESSION_TAKEOVER_TASK, check_env)
    assert bad.returncode != 0
    assert "census.ts differs" in bad.stderr

    shutil.copy2(
        src / "packages/typescript/src/plugin/session-takeover/census.ts",
        dst / "census.ts",
    )
    (dst / "stale.ts").write_text("// pruned by sync\n", encoding="utf-8")
    stale = _run(SESSION_TAKEOVER_TASK, check_env)
    assert stale.returncode != 0
    assert "sync would prune it" in stale.stderr
    assert (dst / "stale.ts").is_file()


def test_session_takeover_bootstrap_skips_without_checkout_and_warns_agentsview(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    env = _probe_env(tmp_path, home, OPENCODE_UTILS_SRC=str(tmp_path / "absent"))
    res = _run(SESSION_TAKEOVER_TASK, env)
    assert res.returncode == 0
    assert "skipping plugin install" in res.stderr
    assert "agentsview not on PATH" in res.stderr
    assert not (home / ".config" / "opencode" / "plugins" / "session-takeover").exists()

    # --check agrees with the sync contract: nothing deployed, no checkout, no failure.
    check = _run(SESSION_TAKEOVER_TASK, {**env, "usage_check": "true"})
    assert check.returncode == 0, check.stderr
    assert "no checkout to deploy from" in check.stdout
