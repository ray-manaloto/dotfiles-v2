"""Project guests carry the owner's git identity and VCPKG_ROOT in every shell (G9)."""

from __future__ import annotations

import os
import re
import runpy
import shlex
import subprocess
from pathlib import Path

from test_container_up_preflight import REPO_ROOT

GIT_CONFIG = REPO_ROOT / "unix/home/.config/git/config"
ENV_ASSET = REPO_ROOT / "unix/home/.config/mise/assets/container/dotfiles-v2-env.sh"
DOCKERFILE = REPO_ROOT / "docker/ubuntu/Dockerfile"
DOCTOR = runpy.run_path(str(REPO_ROOT / "tasks/doctor/guest-identity-env"))
NAME, EMAIL = DOCTOR["IDENTITY"]
TOOLCHAIN = DOCTOR["TOOLCHAIN"]
CLEAN_ENV = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1"}


def _commit_in_fresh_repo(
    tmp_path: Path, home: Path
) -> subprocess.CompletedProcess[str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    env = {**CLEAN_ENV, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}
    subprocess.run(["git", "init", "-q", str(repo)], env=env, check=True)
    (repo / "f").write_text("x\n")
    subprocess.run(["git", "add", "f"], cwd=repo, env=env, check=True)
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
         "-c", "user.useConfigOnly=true", "commit", "-qm", "fixture"],
        cwd=repo, env=env, capture_output=True, text=True, check=False,
    )  # fmt: skip


def test_managed_git_config_commits_with_the_noreply_identity(tmp_path: Path) -> None:
    bare = tmp_path / "bare"
    (bare / ".config").mkdir(parents=True)
    red = _commit_in_fresh_repo(tmp_path / "red", bare)
    assert red.returncode != 0  # without the managed config git stops: identity unknown

    home = tmp_path / "home"
    (home / ".config/git").mkdir(parents=True)
    (home / ".config/git/config").write_text(GIT_CONFIG.read_text())
    green = _commit_in_fresh_repo(tmp_path / "green", home)
    assert green.returncode == 0, green.stderr
    env = {**CLEAN_ENV, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}
    author = subprocess.check_output(
        ["git", "-C", str(tmp_path / "green/repo"), "log", "-1", "--format=%an <%ae>"],
        env=env, text=True,
    ).strip()  # fmt: skip
    assert author == f"{NAME} <{EMAIL}>"


def _vcpkg_root_after_sourcing(data_dir: Path, **extra: str) -> str:
    # The asset pins MISE_DATA_DIR=/opt/mise; point a copy at the scratch install tree.
    asset = data_dir / "env.sh"
    text = ENV_ASSET.read_text()
    assert "export MISE_DATA_DIR=/opt/mise\n" in text
    asset.write_text(
        text.replace(
            "export MISE_DATA_DIR=/opt/mise\n",
            f"export MISE_DATA_DIR={shlex.quote(str(data_dir))}\n",
        )
    )
    result = subprocess.run(
        ["sh", "-c", f'. "{asset}"; printf %s "${{VCPKG_ROOT:-}}"'],
        env={**CLEAN_ENV, "HOME": str(data_dir), **extra},
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return result.stdout


def _install_vcpkg(data_dir: Path) -> Path:
    latest = data_dir / "installs/github-microsoft-vcpkg-tool/latest"
    (latest / TOOLCHAIN).parent.mkdir(parents=True)
    (latest / TOOLCHAIN).write_text("# fixture\n")
    return latest


def test_profile_exports_vcpkg_root_only_for_a_real_install(tmp_path: Path) -> None:
    assert (
        _vcpkg_root_after_sourcing(tmp_path) == ""
    )  # red: nothing installed, nothing exported
    latest = _install_vcpkg(tmp_path)
    assert _vcpkg_root_after_sourcing(tmp_path) == str(latest)
    kept = _install_vcpkg(tmp_path / "pinned")
    assert _vcpkg_root_after_sourcing(tmp_path, VCPKG_ROOT=str(kept)) == str(kept)
    # a dangling inherited value (image ENV without an install) is replaced, not trusted
    assert _vcpkg_root_after_sourcing(tmp_path, VCPKG_ROOT="/gone") == str(latest)


def test_image_env_and_profile_name_the_same_vcpkg_directory() -> None:
    image = re.search(r"^\s+VCPKG_ROOT=(\S+) \\$", DOCKERFILE.read_text(), re.MULTILINE)
    assert image, (
        "docker/ubuntu/Dockerfile must set VCPKG_ROOT in its ENV (docker exec shells)"
    )
    asset = re.search(
        r'export VCPKG_ROOT="\$\{MISE_DATA_DIR\}/(installs/\S+?)"',
        ENV_ASSET.read_text(),
    )
    assert asset
    assert image.group(1) == f"/opt/mise/{asset.group(1)}"


def _probe(tmp_path: Path, *, vcpkg_root: str | None, login_root: str | None) -> str:
    """Run the guest probe against a scratch HOME; a fake bash -lc stands in for the login shell."""
    home = tmp_path / "home"
    (home / ".config/git").mkdir(parents=True)
    (home / ".config/git/config").write_text(GIT_CONFIG.read_text())
    env = {**CLEAN_ENV, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}
    if vcpkg_root is not None:
        env["VCPKG_ROOT"] = vcpkg_root
    shim = tmp_path / "bin"
    shim.mkdir()
    fake = shim / "bash"
    # the probe must call `bash -lc` and must not leak the image-level VCPKG_ROOT into it
    fake.write_text(
        '#!/bin/sh\n[ "$1" = -lc ] || exit 9\n[ -z "${VCPKG_ROOT:-}" ] || exit 8\n'
        f"printf '%s\\n' '{login_root or ''}'\n"
    )
    fake.chmod(0o755)
    env["PATH"] = f"{shim}:{os.defpath}"
    return subprocess.run(
        ["/bin/sh", "-c", DOCTOR["PROBE"]],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_doctor_probe_goes_red_without_vcpkg_root_and_green_with_it(
    tmp_path: Path,
) -> None:
    latest = _install_vcpkg(tmp_path / "vcpkg")
    red = DOCTOR["judge"](_probe(tmp_path / "red", vcpkg_root=None, login_root=None))
    assert len(red) == 2 and all("VCPKG_ROOT" in p for p in red), red
    green = DOCTOR["judge"](
        _probe(tmp_path / "green", vcpkg_root=str(latest), login_root=str(latest))
    )
    assert green == []


def test_doctor_judge_rejects_missing_or_foreign_identity() -> None:
    ok = f"name={NAME}\nemail={EMAIL}\nnonlogin=ok /r\nlogin=ok /r\n"
    assert DOCTOR["judge"](ok) == []
    assert len(DOCTOR["judge"](ok.replace(NAME, ""))) == 1
    assert len(DOCTOR["judge"](ok.replace(EMAIL, "someone@example.org"))) == 1
    assert len(DOCTOR["judge"]("")) == 4
