"""Phase 1b of docker/ubuntu/Dockerfile copies only the files the install reads (G6).

A whole-directory COPY of unix/home/.config/mise/ made every merge that touched any mise file
rebuild the image, so lock-step ctr-mac rebuilt on every merge. These checks keep the narrowed
COPY list complete: a file the phase 1b RUN reads must be in it, or the image silently misses it.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from tasks_py_loader import load_module

ROOT = Path(__file__).resolve().parents[1]
MISE = "unix/home/.config/mise"
DOCKERFILE = (ROOT / "docker/ubuntu/Dockerfile").read_text(encoding="utf-8")


def _phase1b_copies() -> list[tuple[list[str], str]]:
    """(sources, destination) for every COPY whose destination is /tmp/phase1b/."""
    copies = []
    for m in re.finditer(
        r"^COPY\s+(.*?)(?<!\\)$", DOCKERFILE.replace("\\\n", " "), re.M
    ):
        toks = [t for t in m.group(1).split() if not t.startswith("--")]
        if toks[-1].startswith("/tmp/phase1b/"):
            copies.append((toks[:-1], toks[-1]))
    return copies


def _copied_files() -> set[str]:
    """Repo-relative files (relative to the mise dir) the phase 1b COPYs bring in."""
    files: set[str] = set()
    for sources, dest in _phase1b_copies():
        for src in sources:
            assert src.startswith(MISE + "/"), src
            rel = src.removeprefix(MISE + "/")
            path = ROOT / MISE / rel
            assert path.exists(), f"phase 1b COPY source missing: {src}"
            if path.is_dir():
                files.update(
                    str(p.relative_to(ROOT / MISE))
                    for p in path.rglob("*")
                    if p.is_file()
                )
            else:
                files.add(rel)
        assert dest.startswith("/tmp/phase1b/")
    return files


def test_phase1b_never_copies_the_whole_mise_dir() -> None:
    for sources, _ in _phase1b_copies():
        assert f"{MISE}/" not in sources and MISE not in sources


def test_phase1b_copies_the_config_layers_and_locks_the_run_reads() -> None:
    copied = _copied_files()
    for needed in (
        "config.toml",
        "config.container.toml",
        "config.linux.toml",
        "miserc.toml",
        "mise.lock",
        "mise.container.lock",
        "lib/retry-on-download-mismatch.sh",
        "tasks/container/phase1b",
    ):
        assert needed in copied, needed
    assert any(f.startswith("locks/") for f in copied)
    # The RUN chmods mise*.lock and locks/ and runs the bootstrap task.
    assert "chmod 0644 /tmp/phase1b/mise*.lock" in DOCKERFILE


def test_phase1b_sync_inputs() -> None:
    sync = load_module("lockstep_sync")
    image = load_module("image_inputs")
    inputs = sync.image_inputs(DOCKERFILE, "docker/ubuntu/Dockerfile")
    assert inputs is not None
    for path in ("config.toml", "mise.lock", "mise.container.lock"):
        assert any(image.covers(src, f"{MISE}/{path}") for src in inputs), path
    for path in ("conf.d/dotfiles.toml", "data/models.json"):
        assert not any(image.covers(src, f"{MISE}/{path}") for src in inputs), path


def test_phase1b_copies_every_task_the_install_and_bootstrap_run() -> None:
    copied = _copied_files()
    config = tomllib.loads((ROOT / MISE / "config.toml").read_text(encoding="utf-8"))
    tasks = [
        h["task"]
        for h in config["hooks"]["postinstall"]
        if isinstance(h, dict) and "task" in h
    ]
    tasks += config["tasks"]["bootstrap"]["depends"]
    assert tasks
    for name in tasks:
        rel = "tasks/" + name.replace(":", "/")
        assert rel in copied, f"phase 1b does not copy task {name} ({rel})"


def test_phase1b_tasks_only_source_copied_or_stdlib_files() -> None:
    copied = _copied_files()
    plugins = (ROOT / MISE / "lib/reviewer_plugins.py").read_text(encoding="utf-8")
    imports = set(re.findall(r"^(?:from|import)\s+(\w+)", plugins, re.M))
    third_party = imports - set(sys.stdlib_module_names) - {"__future__"}
    # An in-tree import would need its module file in the COPY list.
    for mod in third_party:
        if (ROOT / MISE / "lib" / f"{mod}.py").exists() or (
            ROOT / MISE / "lib" / mod
        ).exists():
            assert f"lib/{mod}.py" in copied or any(
                f.startswith(f"lib/{mod}/") for f in copied
            ), (
                f"reviewer_plugins.py imports in-tree {mod}, which phase 1b does not copy"
            )
    for task in (ROOT / MISE / "tasks/bootstrap").iterdir():
        if task.name == "upgrade":  # host-only daily job, never run in the image build
            continue
        for ref in re.findall(
            r"(?:lib|assets)/[\w./-]+\.(?:py|sh|json)", task.read_text()
        ):
            if "$" in ref:
                continue
            assert ref in copied, (
                f"{task.name} reads {ref}, which phase 1b does not copy"
            )


def test_phase1b_sources_are_files_or_known_subdirs() -> None:
    allowed_dirs = {"locks/", "tasks/bootstrap/"}
    for sources, _ in _phase1b_copies():
        for src in sources:
            rel = src.removeprefix(MISE + "/")
            assert not (ROOT / MISE / rel).is_dir() or rel in allowed_dirs, src


def test_phase1b_copied_tasks_depend_only_on_copied_tasks() -> None:
    copied = _copied_files()
    for rel in sorted(f for f in copied if f.startswith("tasks/")):
        text = (ROOT / MISE / rel).read_text(encoding="utf-8")
        for dep_line in re.findall(r"^#MISE\s+depends\s*=\s*(\[.*\])", text, re.M):
            for dep in re.findall(r'"([\w:-]+)"', dep_line):
                assert "tasks/" + dep.replace(":", "/") in copied, (
                    f"{rel} depends on {dep}, which phase 1b does not copy"
                )


def test_phase1b_run_delegates_to_container_phase1b_task() -> None:
    """The Phase 1b shell chain lives in the container:phase1b mise task (#719).

    Run 48168660661 failed inside that chain on linux-arm64 (graphifyy's
    tree-sitter-vb-dotnet has no arm64 wheel); keeping the chain in mise makes
    it exercisable outside Docker. Only the pre-mise lock chmod stays inline,
    because mise reads the locks before any task can run.
    """
    # MISE_AUTO_INSTALL=0: the outer run must not install the toolset unlocked
    # ahead of the task (that would bypass the locked, retry-wrapped install).
    assert (
        "MISE_AUTO_INSTALL=0 MISE_CONFIG_DIR=/tmp/phase1b "
        "MISE_TRUSTED_CONFIG_PATHS=/tmp/phase1b "
        "mise -E container,linux run container:phase1b"
    ) in DOCKERFILE
    assert "bash /tmp/phase1b/lib/retry-on-download-mismatch.sh" not in DOCKERFILE
    assert (
        'ln -s "${DOTFILES_V2_ROOT}/unix/home/.config/mise" /home/dev/.config/mise'
        not in DOCKERFILE
    )
    task = (ROOT / MISE / "tasks/container/phase1b").read_text(encoding="utf-8")
    assert "install --locked" in task
    assert "run bootstrap" in task
    assert "tasks/container/phase1b" in _copied_files()
    # The assembly marks the staging tree; the task refuses unmarked trees.
    assert "touch /tmp/phase1b/.phase1b-staging" in DOCKERFILE
    assert ".phase1b-staging" in task


def _fake_phase1b(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    """A staging tree plus a fake `mise` on PATH; returns (staging, log, env)."""
    staging = tmp_path / "phase1b"
    (staging / "lib").mkdir(parents=True)
    (staging / "tasks/bootstrap").mkdir(parents=True)
    (staging / "tasks/container").mkdir(parents=True)
    (staging / "mise.lock").write_text("", encoding="utf-8")
    (staging / ".phase1b-staging").write_text("", encoding="utf-8")
    (staging / "lib/retry-on-download-mismatch.sh").write_text(
        '#!/usr/bin/env bash\necho "retry-wrapped:$*" >> "${PHASE1B_LOG}"\nexec "$@"\n',
        encoding="utf-8",
    )
    dummy = staging / "tasks/bootstrap/dummy"
    dummy.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    dummy.chmod(0o644)
    task_copy = staging / "tasks/container/phase1b"
    shutil.copyfile(ROOT / MISE / "tasks/container/phase1b", task_copy)
    task_copy.chmod(0o755)
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    fake_mise = fakebin / "mise"
    fake_mise.write_text(
        "#!/usr/bin/env bash\n"
        'echo "mise:$*" >> "${PHASE1B_LOG}"\n'
        'case " $* " in *" install "*) exit "${FAKE_MISE_INSTALL_RC:-0}" ;; esac\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake_mise.chmod(0o755)
    log = tmp_path / "phase1b.log"
    env = {
        **os.environ,
        "PATH": f"{fakebin}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path / "home"),
        "MISE_CONFIG_DIR": str(staging),
        "MISE_TRUSTED_CONFIG_PATHS": str(staging),
        "MISE_AUTO_INSTALL": "0",
        "MISE_NOT_FOUND_AUTO_INSTALL": "0",
        "MISE_YES": "1",
        "PHASE1B_LOG": str(log),
        "DOTFILES_V2_ROOT": str(tmp_path / "root"),
    }
    return staging, log, env


def _run_phase1b_task(
    tmp_path: Path, env: dict[str, str], target_dir: Path
) -> subprocess.CompletedProcess[str]:
    """Run the copied task script directly with Bash (no host mise needed).

    Mise's #USAGE variables are plain environment variables (`usage_dir`,
    `usage_link`); the fake `mise` on PATH serves the task's inner calls.
    The mise-mediated path is covered by the skip-guarded integration test.
    """
    staging = Path(env["MISE_CONFIG_DIR"])
    link = tmp_path / "home/.config/mise"
    link.parent.mkdir(parents=True, exist_ok=True)
    direct_env = {
        **env,
        "usage_dir": str(target_dir),
        "usage_link": str(link),
    }
    return subprocess.run(
        ["bash", str(staging / "tasks/container/phase1b")],
        cwd=tmp_path,
        env=direct_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_container_phase1b_installs_bootstraps_links_and_cleans_up(
    tmp_path: Path,
) -> None:
    staging, log, env = _fake_phase1b(tmp_path)
    result = _run_phase1b_task(tmp_path, env, staging)
    assert result.returncode == 0, result.stdout + result.stderr
    lines = log.read_text(encoding="utf-8").splitlines()
    wrapped = [i for i, line in enumerate(lines) if "install --locked" in line]
    bootstrapped = [i for i, line in enumerate(lines) if "run bootstrap" in line]
    assert wrapped and bootstrapped and wrapped[0] < bootstrapped[0], lines
    assert any(line.startswith("retry-wrapped:") for line in lines), lines
    link = tmp_path / "home/.config/mise"
    assert os.readlink(link) == str(tmp_path / "root/unix/home/.config/mise")
    assert not staging.exists()


def test_container_phase1b_failed_install_keeps_staging_and_skips_link(
    tmp_path: Path,
) -> None:
    staging, log, env = _fake_phase1b(tmp_path)
    env["FAKE_MISE_INSTALL_RC"] = "3"
    result = _run_phase1b_task(tmp_path, env, staging)
    assert result.returncode != 0
    assert not (tmp_path / "home/.config/mise").exists()
    assert staging.exists()
    lines = log.read_text(encoding="utf-8").splitlines()
    assert any("install --locked" in line for line in lines)
    assert not any("run bootstrap" in line for line in lines)
    dummy = staging / "tasks/bootstrap/dummy"
    assert dummy.stat().st_mode & stat.S_IXUSR


def test_container_phase1b_refuses_non_staging_dir(tmp_path: Path) -> None:
    _staging, _log, env = _fake_phase1b(tmp_path)
    bare = tmp_path / "bare"
    bare.mkdir()
    result = _run_phase1b_task(tmp_path, env, bare)
    assert result.returncode != 0
    assert "refusing to run" in result.stdout + result.stderr
    assert bare.exists()


def test_container_phase1b_refuses_unmarked_source_tree(tmp_path: Path) -> None:
    """A real config tree has the lock/retry/bootstrap files but no marker (#728 F1).

    The task deletes its staging dir, so a source-shaped tree passed via --dir
    must be refused untouched.
    """
    _staging, _log, env = _fake_phase1b(tmp_path)
    source_tree = tmp_path / "source-mise"
    (source_tree / "lib").mkdir(parents=True)
    (source_tree / "tasks/bootstrap").mkdir(parents=True)
    (source_tree / "mise.lock").write_text("", encoding="utf-8")
    (source_tree / "lib/retry-on-download-mismatch.sh").write_text(
        "#!/usr/bin/env bash\nexit 0\n", encoding="utf-8"
    )
    sentinel = source_tree / "tasks/bootstrap/keep"
    sentinel.write_text("keep\n", encoding="utf-8")
    result = _run_phase1b_task(tmp_path, env, source_tree)
    assert result.returncode != 0
    assert "refusing to run" in result.stdout + result.stderr
    assert sentinel.read_text(encoding="utf-8") == "keep\n"


def _link_target(tmp_path: Path) -> Path:
    target = tmp_path / "root/unix/home/.config/mise"
    target.mkdir(parents=True)
    (target / "keep").write_text("keep\n", encoding="utf-8")
    return target


def test_container_phase1b_existing_correct_link_is_idempotent(tmp_path: Path) -> None:
    """A link already pointing at the target succeeds without nesting a link inside it."""
    staging, _log, env = _fake_phase1b(tmp_path)
    target = _link_target(tmp_path)
    link = tmp_path / "home/.config/mise"
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, link)
    result = _run_phase1b_task(tmp_path, env, staging)
    assert result.returncode == 0, result.stdout + result.stderr
    assert os.readlink(link) == str(target)
    assert (target / "keep").read_text(encoding="utf-8") == "keep\n"
    assert not (target / "mise").exists()
    assert not staging.exists()


def test_container_phase1b_conflicting_link_path_fails_closed(tmp_path: Path) -> None:
    """A link to a different target, or a regular file, is refused unmodified."""
    for kind in ("wrong-symlink", "regular-file"):
        case = tmp_path / kind
        case.mkdir()
        staging, _log, env = _fake_phase1b(case)
        target = _link_target(case)
        link = case / "home/.config/mise"
        link.parent.mkdir(parents=True, exist_ok=True)
        if kind == "wrong-symlink":
            os.symlink(case / "elsewhere", link)
        else:
            link.write_text("mine\n", encoding="utf-8")
        result = _run_phase1b_task(case, env, staging)
        assert result.returncode != 0, kind
        assert staging.exists(), kind
        if kind == "wrong-symlink":
            assert os.readlink(link) == str(case / "elsewhere")
        else:
            assert link.read_text(encoding="utf-8") == "mine\n"
        assert (target / "keep").read_text(encoding="utf-8") == "keep\n"


@pytest.mark.skipif(
    shutil.which("mise") is None, reason="mise not provisioned in this environment"
)
def test_container_phase1b_via_mise(tmp_path: Path) -> None:
    """Integration: the task is discoverable and runnable through real mise."""
    staging, _log, env = _fake_phase1b(tmp_path)
    real_mise = shutil.which("mise")
    assert real_mise  # guarded by skipif above
    link = tmp_path / "home/.config/mise"
    link.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            real_mise,
            "run",
            "container:phase1b",
            "--dir",
            str(staging),
            "--link",
            str(link),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert os.readlink(link) == str(tmp_path / "root/unix/home/.config/mise")
    assert not staging.exists()


def test_phase1b_reviewer_plugins_assets_are_copied() -> None:
    copied = _copied_files()
    src = (ROOT / MISE / "lib/reviewer_plugins.py").read_text(encoding="utf-8")
    for ref in re.findall(r'"assets"\s*/\s*"([\w.-]+)"', src):
        assert f"assets/{ref}" in copied, ref
