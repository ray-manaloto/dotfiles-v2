"""host:trust gives every harness its trust once, and container:up applies it on a fresh guest.

Probes run in a scratch HOME: nothing here reads or writes the real harness state.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOST_TRUST = REPO_ROOT / "unix/home/.config/mise/tasks/host/trust"
CONTAINER_UP = REPO_ROOT / "tasks/container/up"

needs_tools = pytest.mark.skipif(
    not (shutil.which("mise") and shutil.which("jq") and shutil.which("git")),
    reason="host:trust needs mise, jq and git",
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "user.name=t",
            *args,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _scratch(tmp_path: Path) -> tuple[dict[str, str], Path, Path]:
    home = tmp_path / "home"
    root = home / "dev" / "github" / "ray-manaloto"
    repo = root / "proj"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", ".")
    _git(repo, "remote", "add", "origin", "https://github.com/ray-manaloto/proj.git")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "i")
    agy = home / ".gemini" / "antigravity-cli"
    agy.mkdir(parents=True)
    (agy / "settings.json").write_text("{}\n", encoding="utf-8")
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").write_text("", encoding="utf-8")
    (home / ".claude.json").write_text('{"projects": {}}\n', encoding="utf-8")
    env = {
        **os.environ,
        "HOME": str(home),
        "MISE_TRUSTED_CONFIG_PATHS": str(root),
        "MISE_GLOBAL_CONFIG_FILE": str(tmp_path / "none.toml"),
        "MISE_DATA_DIR": str(tmp_path / "data"),
        "MISE_CACHE_DIR": str(tmp_path / "cache"),
        "MISE_STATE_DIR": str(tmp_path / "state"),
        "MISE_AUTO_INSTALL": "0",
        "MISE_NOT_FOUND_AUTO_INSTALL": "0",
        "DOTFILES_HOST_TRUST_LOCKED": "1",
    }
    env.pop("CLAUDE_CONFIG_DIR", None)
    env.pop("CI", None)
    env.pop("DOTFILES_DOCTOR_SCOPE", None)
    return env, home, repo


def _run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash", str(HOST_TRUST), *args],
        env={**env, "usage_check": "true" if "--check" in args else "false"},
        text=True,
        capture_output=True,
        check=False,
    )


@needs_tools
def test_fresh_host_is_missing_trust_then_trusted_once_for_every_harness(
    tmp_path: Path,
) -> None:
    env, home, repo = _scratch(tmp_path)
    red = _run(env, "--check")
    assert red.returncode == 1, red.stdout + red.stderr
    for harness in ("agy", "codex", "claude"):
        assert f"MISSING {harness}" in red.stdout

    applied = _run(env)
    assert applied.returncode == 0, applied.stderr
    green = _run(env, "--check")
    assert green.returncode == 0, green.stdout + green.stderr

    claude = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
    assert claude["projects"][str(repo)]["hasTrustDialogAccepted"] is True
    assert (home / ".claude.json").stat().st_mode & 0o777 == 0o600


@needs_tools
@pytest.mark.parametrize("setting", ['trust_level = "untrusted"', ""])
def test_codex_table_alone_is_not_trust(tmp_path: Path, setting: str) -> None:
    env, home, repo = _scratch(tmp_path)
    assert _run(env).returncode == 0
    config = home / ".codex/config.toml"
    content = f'[projects."{repo}"]\n{setting}\n'
    config.write_text(content)
    for args in [("--check",), ()]:
        result = _run(env, *args)
        assert result.returncode == 1 and "trust_level" in result.stderr
        assert config.read_text() == content


@needs_tools
def test_new_worktree_needs_only_an_agy_folder_and_no_extra_claude_or_codex_entry(
    tmp_path: Path,
) -> None:
    env, home, repo = _scratch(tmp_path)
    assert _run(env).returncode == 0
    wt = home / "elsewhere" / "proj" / "x"
    _git(repo, "worktree", "add", "-q", str(wt), "-b", "wt/x")

    red = _run(env, "--check")
    assert red.returncode == 1
    # Codex and Claude Code key trust on the main checkout, so only agy (exact folders) misses it.
    assert "MISSING agy" in red.stdout
    assert "MISSING codex" not in red.stdout
    assert "MISSING claude" not in red.stdout

    assert _run(env).returncode == 0
    assert _run(env, "--check").returncode == 0
    claude = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
    assert str(wt) not in claude["projects"]


@needs_tools
def test_claude_trust_keeps_existing_project_fields_and_ignores_third_party_clones(
    tmp_path: Path,
) -> None:
    env, home, repo = _scratch(tmp_path)
    (home / ".claude.json").write_text(
        json.dumps({"projects": {str(repo): {"allowedTools": ["x"]}}, "keep": 1}),
        encoding="utf-8",
    )
    other = repo.parent / "third-party"
    _git(repo.parent, "clone", "-q", str(repo), str(other))
    _git(other, "remote", "set-url", "origin", "https://github.com/someone-else/x.git")
    _git(other, "worktree", "add", "-q", str(home / "tp-wt"), "-b", "wt/tp")
    assert _run(env).returncode == 0
    claude = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
    assert claude["keep"] == 1
    assert claude["projects"][str(repo)] == {
        "allowedTools": ["x"],
        "hasTrustDialogAccepted": True,
    }
    assert str(other) not in claude["projects"]
    assert "tp-wt" not in (home / ".gemini/antigravity-cli/settings.json").read_text()


@needs_tools
def test_claude_state_is_created_for_a_fresh_guest_under_claude_config_dir(
    tmp_path: Path,
) -> None:
    env, home, repo = _scratch(tmp_path)
    (home / ".claude.json").unlink()
    cfg = home / ".claude"
    cfg.mkdir()
    assert _run({**env, "CLAUDE_CONFIG_DIR": str(cfg)}).returncode == 0
    claude = json.loads((cfg / ".claude.json").read_text(encoding="utf-8"))
    assert claude["projects"][str(repo)]["hasTrustDialogAccepted"] is True
    assert not (home / ".claude.json").exists()


def _function_body(text: str, name: str) -> str:
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.S | re.M)
    assert match, f"{name} not found"
    return match.group(0)


def test_container_up_phase2_runs_host_trust_after_bootstrap(tmp_path: Path) -> None:
    """A fresh container:up guest used to skip host:trust (only container:sync ran it)."""
    source = CONTAINER_UP.read_text(encoding="utf-8").replace(
        "/workspace/tasks/", f"{tmp_path}/tasks/"
    )
    bootstrap = _function_body(source, "run_phase2_bootstrap").replace(
        "/workspace/unix/", f"{REPO_ROOT}/unix/"
    )
    finish = _function_body(source, "finish_guest_setup")
    tools = tmp_path / "bin"
    tools.mkdir()
    calls = tmp_path / "calls.log"
    fake_docker = tools / "fakedocker"
    fake_docker.write_text(
        '#!/bin/sh\n[ "$4" = checked-guest-id ] || exit 1\nshift 4\nexec "$@"\n',
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    mise = tools / "mise"
    mise.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >>"$CALLS"\n', encoding="utf-8")
    mise.chmod(0o755)
    driver = tmp_path / "driver.sh"
    driver.write_text(
        "#!/bin/bash\nset -euo pipefail\nguest_id=checked-guest-id\n"
        f"repo_url=https://example.invalid/r.git\n{bootstrap}\n{finish}\n"
        'run_phase2_bootstrap "$1"\nfinish_guest_setup "$1"\n',
        encoding="utf-8",
    )
    proc = subprocess.run(
        ["/bin/bash", str(driver), str(fake_docker)],
        env={
            **os.environ,
            "PATH": f"{tools}:{os.environ['PATH']}",
            "CALLS": str(calls),
            "root": str(CONTAINER_UP.parents[2]),
            "HOME": str(tmp_path),
        },
        text=True,
        capture_output=True,
        check=False,
        cwd=tmp_path,
    )
    assert proc.returncode == 0, proc.stderr
    lines = calls.read_text(encoding="utf-8").splitlines()
    boot = next(i for i, c in enumerate(lines) if " bootstrap " in f" {c} ")
    trust = next(i for i, c in enumerate(lines) if "run -q host:trust" in c)
    assert boot < trust


def test_container_up_makes_the_first_pass_over_the_mise_cache(tmp_path: Path) -> None:
    """The doctor of a guest without a pass is red, and container:up runs no container:sync (#1861)."""
    source = CONTAINER_UP.read_text(encoding="utf-8")
    finish = _function_body(source, "finish_guest_setup")
    tools, lib = tmp_path / "bin", tmp_path / ".config/mise/lib"
    for folder in (tools, lib.parent, tmp_path / "cache"):
        folder.mkdir(parents=True)
    for name, text in (("docker", 'shift 4; exec "$@"'), ("mise", "exit 0")):
        (tools / name).write_text(f"#!/bin/sh\n{text}\n", encoding="utf-8")
        (tools / name).chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tools}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "MISE_CACHE_DIR": str(tmp_path / "cache"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }

    def up() -> str:
        script = f"set -euo pipefail\nguest_id=g\n{finish}\nfinish_guest_setup docker\n"
        argv = ["/bin/bash", "-c", script]
        proc = subprocess.run(argv, env=env, text=True, capture_output=True, check=True)
        return proc.stderr

    # A ref without the module still comes up.
    assert "WARN no pass over the owners in the mise cache" in up()
    lib.symlink_to(REPO_ROOT / "unix/home/.config/mise/lib")
    assert "WARN no pass" not in up()
    assert list((tmp_path / "state/dotfiles-v2").glob("cache-owners-*cache"))


def test_container_up_phase2_links_private_patterns(tmp_path: Path) -> None:
    """A fresh container:up guest gets the leak-gate link without waiting for a login shell."""
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "private-patterns").write_text("fixture-pattern\n")
    func = (
        _function_body(CONTAINER_UP.read_text(encoding="utf-8"), "run_phase2_bootstrap")
        .replace("/workspace/unix/", f"{CONTAINER_UP.parents[2]}/unix/")
        .replace("/workspace/tasks/", f"{CONTAINER_UP.parents[2]}/tasks/")
        .replace("/run/agent-secrets", str(secrets))
    )
    tools = tmp_path / "bin"
    tools.mkdir()
    fake_docker = tools / "fakedocker"
    fake_docker.write_text('#!/bin/sh\nshift 4\nexec "$@"\n', encoding="utf-8")
    fake_docker.chmod(0o755)
    (tools / "mise").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tools / "mise").chmod(0o755)
    driver = tmp_path / "driver.sh"
    driver.write_text(
        f"#!/bin/bash\nset -euo pipefail\nguest_id=g\nrepo_url=https://example.invalid/r.git\n{func}\nrun_phase2_bootstrap {fake_docker}\n",
        encoding="utf-8",
    )
    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.run(
        ["/bin/bash", str(driver)],
        env={
            **os.environ,
            "PATH": f"{tools}:{os.environ['PATH']}",
            "root": str(CONTAINER_UP.parents[2]),
            "HOME": str(home),
        },
        text=True,
        capture_output=True,
        check=False,
        cwd=tmp_path,
    )
    assert proc.returncode == 0, proc.stderr
    link = home / ".config/agents/private-patterns.txt"
    assert os.readlink(link) == str(secrets / "private-patterns")
    assert "fixture-pattern" not in proc.stdout + proc.stderr


@needs_tools
def test_corrupt_claude_state_is_left_untouched_and_does_not_fail_a_bootstrap(
    tmp_path: Path,
) -> None:
    env, home, _repo = _scratch(tmp_path)
    state = home / ".claude.json"
    state.write_text("{not json", encoding="utf-8")
    proc = _run(env)
    assert proc.returncode == 0, proc.stderr
    assert "skipping Claude Code trust" in proc.stderr
    assert state.read_text(encoding="utf-8") == "{not json"


@needs_tools
def test_symlinked_claude_state_is_updated_in_place(tmp_path: Path) -> None:
    env, home, repo = _scratch(tmp_path)
    real = tmp_path / "real-claude.json"
    real.write_text('{"projects": {}}\n', encoding="utf-8")
    (home / ".claude.json").unlink()
    (home / ".claude.json").symlink_to(real)
    assert _run(env).returncode == 0
    assert (home / ".claude.json").is_symlink()
    claude = json.loads(real.read_text(encoding="utf-8"))
    assert claude["projects"][str(repo)]["hasTrustDialogAccepted"] is True


@needs_tools
def test_agent_branch_worktree_is_not_trusted(tmp_path: Path) -> None:
    env, home, repo = _scratch(tmp_path)
    wt = home / "dev" / "github" / "ray-manaloto" / "proj-agent"
    _git(repo, "worktree", "add", "-q", str(wt), "-b", "agent/x")
    assert _run(env).returncode == 0
    agy = json.loads(
        (home / ".gemini/antigravity-cli/settings.json").read_text(encoding="utf-8")
    )
    assert str(wt) not in agy["trustedWorkspaces"]
    assert str(repo) in agy["trustedWorkspaces"]


@needs_tools
def test_existing_claude_state_is_never_truncated_by_the_placeholder_step(
    tmp_path: Path,
) -> None:
    env, home, repo = _scratch(tmp_path)
    state = home / ".claude.json"
    state.write_text('{"keep": {"a": [1, 2, 3]}}\n', encoding="utf-8")
    assert _run(env).returncode == 0
    claude = json.loads(state.read_text(encoding="utf-8"))
    assert claude["keep"] == {"a": [1, 2, 3]}
    assert claude["projects"][str(repo)]["hasTrustDialogAccepted"] is True
