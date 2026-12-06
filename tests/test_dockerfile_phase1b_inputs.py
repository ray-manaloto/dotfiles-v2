"""Phase 1b of docker/ubuntu/Dockerfile copies only the files the install reads (G6).

A whole-directory COPY of unix/home/.config/mise/ made every merge that touched any mise file
rebuild the image, so lock-step ctr-mac rebuilt on every merge. These checks keep the narrowed
COPY list complete: a file the phase 1b RUN reads must be in it, or the image silently misses it.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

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
        "mise.linux.lock",
        "lib/retry-on-download-mismatch.sh",
    ):
        assert needed in copied, needed
    assert any(f.startswith("locks/") for f in copied)
    # The RUN chmods mise*.lock and locks/ and runs the bootstrap task.
    assert "chmod 0644 /tmp/phase1b/mise*.lock" in DOCKERFILE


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


def test_phase1b_reviewer_plugins_assets_are_copied() -> None:
    copied = _copied_files()
    src = (ROOT / MISE / "lib/reviewer_plugins.py").read_text(encoding="utf-8")
    for ref in re.findall(r'"assets"\s*/\s*"([\w.-]+)"', src):
        assert f"assets/{ref}" in copied, ref
