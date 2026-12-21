"""bootstrap:session-takeover deploys the opencode-utils-owned plugin as a managed copy, and
bootstrap:herdr-mods installs the pinned herdr-mods panels: sync that keeps the owner's files,
honest read-only --check, and skip-without-checkout."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MISE_TASKS_DIR = ROOT / "unix" / "home" / ".config" / "mise" / "tasks"
HERDR_MODS_TASK = MISE_TASKS_DIR / "bootstrap" / "herdr-mods"
SESSION_TAKEOVER_TASK = MISE_TASKS_DIR / "bootstrap" / "session-takeover"

PANELS = (
    "disk-stats",
    "env-stats",
    "env-board-controls",
    "hft-repair-status",
    "pr-flow",
    "session-tree",
    "usage-limits",
)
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


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "HK": "0",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    res = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


@requires_rsync
def test_herdr_mods_installs_pinned_commit_keeps_owner_files_and_checks_drift(
    tmp_path: Path,
) -> None:
    repos = tmp_path / "repos"
    src = repos / "own" / "mods-repo"
    src.mkdir(parents=True)
    _git(src, "init", "-q")
    for name in PANELS:
        panel = src / "mods" / name
        panel.mkdir(parents=True)
        (panel / "mod.json").write_text('{"place":"none"}\n', encoding="utf-8")
        (panel / "main.js").write_text(f"// {name} v1\n", encoding="utf-8")
    (src / "mods" / "env-stats" / "generated").mkdir()
    (src / "mods" / "env-stats" / "generated" / "c.js").write_text(
        "// c\n", encoding="utf-8"
    )
    (src / "mods" / "usage-limits" / "test").mkdir()
    (src / "mods" / "usage-limits" / "test" / "t.js").write_text(
        "// t\n", encoding="utf-8"
    )
    (src / "layouts").mkdir()
    (src / "layouts" / "main-stats.json").write_text('{"usage":1}\n', encoding="utf-8")
    _git(src, "add", "-A")
    _git(src, "commit", "-qm", "pinned")
    sha = _git(src, "rev-parse", "HEAD")
    # The working tree moves on after the pin: the install must read the commit, not this file.
    (src / "mods" / "pr-flow" / "main.js").write_text("// UNPINNED\n", encoding="utf-8")

    home = tmp_path / "home"
    herdr = home / ".config" / "herdr-app"
    tree = herdr / "mods" / "session-tree"
    tree.mkdir(parents=True)
    (tree / "history.json").write_text("seed\n", encoding="utf-8")
    (tree / ".git").mkdir()
    (tree / "gpui-kit.d.ts").write_text("app\n", encoding="utf-8")
    builtin = herdr / "mods" / "tabs"
    builtin.mkdir(parents=True)
    (builtin / "main.js").write_text("// built-in\n", encoding="utf-8")
    (herdr / "mods" / "env-stats" / "generated").mkdir(parents=True)
    (herdr / "mods" / "env-stats" / "generated" / "app.js").write_text(
        "// app\n", encoding="utf-8"
    )
    (herdr / "mods" / "pr-flow").mkdir()
    (herdr / "mods" / "pr-flow" / "stray.txt").write_text("x\n", encoding="utf-8")
    (herdr / "layouts").mkdir()
    (herdr / "layouts" / "main.json").write_text("{}\n", encoding="utf-8")

    env = _probe_env(
        tmp_path,
        home,
        DOTFILES_REPOS_ROOT=str(repos),
        HERDR_MODS_PIN=f"own/mods-repo@{sha}",
    )
    check_env = {**env, "usage_check": "true"}
    red = _run(HERDR_MODS_TASK, check_env)
    assert red.returncode == 1
    assert "pr-flow differs" in red.stderr and "stray.txt" in red.stderr
    assert not (herdr / "mods" / "disk-stats").exists()  # --check wrote nothing

    done = _run(HERDR_MODS_TASK, env)
    assert done.returncode == 0, done.stderr
    assert (herdr / "mods" / "pr-flow" / "main.js").read_text() == "// pr-flow v1\n"
    assert (herdr / "mods" / "pr-flow" / "stray.txt").exists()  # kept without --prune
    assert "kept extra file" in done.stdout
    assert _run(HERDR_MODS_TASK, check_env).returncode == 1  # the extra is still drift
    pruned = _run(HERDR_MODS_TASK, {**env, "usage_prune": "true"})
    assert pruned.returncode == 0, pruned.stderr
    assert not (herdr / "mods" / "pr-flow" / "stray.txt").exists()
    assert not (herdr / "mods" / "usage-limits" / "test").exists()
    assert (herdr / "layouts" / "main-stats.json").read_text() == '{"usage":1}\n'
    assert (herdr / "layouts" / "main.json").read_text() == "{}\n"
    assert (tree / "history.json").read_text() == "seed\n"
    assert (tree / ".git").is_dir() and (tree / "gpui-kit.d.ts").is_file()
    assert (builtin / "main.js").is_file()
    assert (herdr / "mods" / "env-stats" / "generated" / "app.js").is_file()
    assert (herdr / "mods" / "env-stats" / "generated" / "c.js").is_file()
    assert _run(HERDR_MODS_TASK, check_env).returncode == 0

    (herdr / "mods" / "env-stats" / "main.js").write_text(
        "// edited\n", encoding="utf-8"
    )
    assert _run(HERDR_MODS_TASK, check_env).returncode == 1


@requires_rsync
def test_herdr_mods_extracts_archive_from_file_not_pipe(tmp_path: Path) -> None:
    real_tar = shutil.which("tar")
    assert real_tar is not None
    repos = tmp_path / "repos"
    src = repos / "own" / "mods-repo"
    src.mkdir(parents=True)
    _git(src, "init", "-q")
    for name in PANELS:
        panel = src / "mods" / name
        panel.mkdir(parents=True)
        (panel / "mod.json").write_text('{"place":"none"}\n', encoding="utf-8")
        (panel / "main.js").write_text(f"// {name}\n", encoding="utf-8")
    # More than a pipe buffer of content, so git archive is still writing when a reader stops early.
    (src / "mods" / "pr-flow" / "big.js").write_text("x" * (1 << 20), encoding="utf-8")
    (src / "layouts").mkdir()
    (src / "layouts" / "main-stats.json").write_text('{"usage":1}\n', encoding="utf-8")
    _git(src, "add", "-A")
    _git(src, "commit", "-qm", "pinned")
    sha = _git(src, "rev-parse", "HEAD")

    home = tmp_path / "home"
    (home / ".config" / "herdr-app").mkdir(parents=True)
    env = _probe_env(
        tmp_path,
        home,
        DOTFILES_REPOS_ROOT=str(repos),
        HERDR_MODS_PIN=f"own/mods-repo@{sha}",
    )
    # A tar that reads 512 bytes of stdin and exits 0, like bsdtar stopping at the end-of-archive
    # marker. With -f (the file form) it runs the real tar.
    _make_stub(
        tmp_path / "bin",
        "tar",
        f'case " $* " in *" -f "*) exec {real_tar} "$@" ;; esac\n'
        "head -c 512 >/dev/null\nexit 0\n",
    )

    done = _run(HERDR_MODS_TASK, env)
    assert done.returncode == 0, done.stderr
    installed = home / ".config" / "herdr-app" / "mods" / "pr-flow"
    assert (installed / "big.js").stat().st_size == 1 << 20
    assert (home / ".config" / "herdr-app" / "layouts" / "main-stats.json").is_file()
    check = _run(HERDR_MODS_TASK, {**env, "usage_check": "true"})
    assert check.returncode == 0, check.stderr


def test_herdr_mods_skips_without_checkout_and_rejects_a_bad_pin(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    (home / ".config" / "herdr-app").mkdir(parents=True)
    pin = "own/mods-repo@" + "a" * 40
    env = _probe_env(
        tmp_path, home, DOTFILES_REPOS_ROOT=str(tmp_path / "none"), HERDR_MODS_PIN=pin
    )
    for extra in ({}, {"usage_check": "true"}):
        res = _run(HERDR_MODS_TASK, {**env, **extra})
        assert res.returncode == 0
        assert "skipped: no own/mods-repo checkout" in res.stdout
    bad = _run(HERDR_MODS_TASK, {**env, "HERDR_MODS_PIN": "own/mods-repo@main"})
    assert bad.returncode == 1
    # A checkout that lacks the pinned commit cannot be verified: --check fails, never skips green.
    _git(tmp_path, "init", "-q", str(tmp_path / "none" / "own" / "mods-repo"))
    lacking = _run(HERDR_MODS_TASK, {**env, "usage_check": "true"})
    assert lacking.returncode == 1
    assert "cannot verify" in lacking.stderr
