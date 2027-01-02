"""Tests for operational host, secret, Remote Control, and env:enter tasks."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mise_config_files import global_config, merged_config, project_config_paths

REPO_ROOT = Path(__file__).resolve().parents[1]
TASKS_DIR = REPO_ROOT / "tasks"
MISE_TASKS_DIR = REPO_ROOT / "unix" / "home" / ".config" / "mise" / "tasks"


def _claude_mirrors(home: Path, mode: str) -> subprocess.CompletedProcess[str]:
    helper = MISE_TASKS_DIR.parent / "lib/claude_mirrors.py"
    return subprocess.run(
        [sys.executable, "-I", "-B", str(helper), mode],
        env={"HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude")},
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_claude_mirror_preflight_matches_apply(tmp_path: Path) -> None:
    shared = tmp_path / ".agents/skills"
    config = tmp_path / ".claude"
    target = config / "skills"
    plugin = config / "plugins/demo"
    (plugin / "skills/tdd").mkdir(parents=True)
    (plugin / "skills/tdd/SKILL.md").touch()
    (config / "settings.json").write_text(
        '{"enabledPlugins":{"demo@builtin":true,"demo@market":true}}'
    )
    install = {"scope": "user", "installPath": str(plugin)}
    (config / "plugins/installed_plugins.json").write_text(
        json.dumps({"plugins": {"demo@market": [install]}})
    )
    for name in ("usage", "openwiki", "tdd", "code-review", "triage", "handoff"):
        (shared / name).mkdir(parents=True)
        (shared / name / "SKILL.md").touch()
    (target / "openwiki").mkdir(parents=True)
    local = target / "openwiki/SKILL.md"
    local.write_text("personal")
    for name in ("usage", "tdd", "code-review"):
        (target / name).symlink_to(f"../../.agents/skills/{name}")

    preview = _claude_mirrors(tmp_path, "preflight")
    assert preview.returncode == 0, preview.stderr
    assert json.loads(preview.stdout) == {
        "add": ["skills/handoff", "skills/triage"],
        "remove": ["skills/code-review", "skills/usage"],
    }
    for mode in ("shadow", "check"):
        result = _claude_mirrors(tmp_path, mode)
        assert result.returncode != 0 and "shadows /code-review" in result.stderr
    assert sorted(p.name for p in target.iterdir()) == [
        "code-review",
        "openwiki",
        "tdd",
        "usage",
    ]

    applied = _claude_mirrors(tmp_path, "apply")
    assert applied.returncode == 0, applied.stderr
    # apply reports what it changed in preflight's format (the Mac sync logs it, #1283 item 3).
    assert json.loads(applied.stdout) == json.loads(preview.stdout)
    assert sorted(p.name for p in target.iterdir()) == [
        "handoff",
        "openwiki",
        "tdd",
        "triage",
    ]
    assert not local.parent.is_symlink() and local.read_text() == "personal"
    for name in ("handoff", "tdd", "triage"):
        assert os.readlink(target / name) == f"../../.agents/skills/{name}"
    for mode in ("shadow", "check"):
        result = _claude_mirrors(tmp_path, mode)
        assert result.returncode == 0, result.stderr
    assert json.loads(_claude_mirrors(tmp_path, "preflight").stdout) == {
        "add": [],
        "remove": [],
    }


def _links(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): os.readlink(p)
        for p in sorted(root.rglob("*"))
        if p.is_symlink()
    }


def test_claude_mirror_keeps_a_shared_alias_that_resolves_through_claude(
    tmp_path: Path,
) -> None:
    """#1283 item 2: removing the built-in `usage` mirror would orphan `jdx-usage`."""
    shared = tmp_path / ".agents/skills"
    (shared / "usage").mkdir(parents=True)
    (shared / "usage/SKILL.md").write_text("---\nname: usage\n---\n")
    target = tmp_path / ".claude/skills"
    target.mkdir(parents=True)
    (target / "usage").symlink_to("../../.agents/skills/usage")
    alias = shared / "jdx-usage"
    alias.symlink_to("../../.claude/skills/usage")
    before = _links(tmp_path)
    assert (alias / "SKILL.md").is_file()
    for mode in ("preflight", "apply", "check"):
        result = _claude_mirrors(tmp_path, mode)
        assert result.returncode != 0, (mode, result.stdout)
        assert (
            "shared skill jdx-usage resolves through skills/usage; refusing to remove it"
            in result.stderr
        ), (mode, result.stderr)
    assert (alias / "SKILL.md").is_file()
    assert _links(tmp_path) == before

    # The state the old writer left behind: the mirror is gone and the alias dangles.
    (target / "usage").unlink()
    for mode in ("check", "preflight", "apply"):
        result = _claude_mirrors(tmp_path, mode)
        assert result.returncode != 0, (mode, result.stdout)
        assert (
            "shared skill jdx-usage no longer resolves through ~/.claude/skills"
            in result.stderr
        ), (mode, result.stderr)

    # Control: an alias that resolves inside the shared tree is mirrored as usual.
    alias.unlink()
    alias.symlink_to("usage")
    (target / "usage").symlink_to("../../.agents/skills/usage")
    applied = _claude_mirrors(tmp_path, "apply")
    assert applied.returncode == 0, applied.stderr
    assert json.loads(applied.stdout) == {
        "add": ["skills/jdx-usage"],
        "remove": ["skills/usage"],
    }
    assert (target / "jdx-usage/SKILL.md").is_file()

    # Same destination, different link text. It is not the managed mirror.
    (target / "usage").symlink_to(shared / "usage")
    before = _links(tmp_path)
    assert "shadows /usage" in _claude_mirrors(tmp_path, "apply").stderr
    assert _links(tmp_path) == before


@pytest.mark.parametrize("legacy", [False, True])
def test_claude_mirror_preserves_an_indirect_skill_file(
    tmp_path: Path, legacy: bool
) -> None:
    from claude_mirrors import reconcile

    shared = tmp_path / ".agents/skills"
    (shared / "usage").mkdir(parents=True)
    (shared / "usage/SKILL.md").touch()
    (shared / "custom").mkdir()
    target = tmp_path / ".claude/skills"
    target.parent.mkdir()
    if legacy:
        target.symlink_to("../.agents/skills")
    else:
        target.mkdir()
        (target / "usage").symlink_to("../../.agents/skills/usage")
    (tmp_path / "via").symlink_to(target / "usage")
    entry = shared / "custom/SKILL.md"
    entry.symlink_to("../../../via/SKILL.md")
    before = _links(tmp_path)
    for mode in ("preflight", "apply"):
        with pytest.raises(
            ValueError, match="shared skill custom resolves through skills"
        ):
            reconcile(tmp_path, mode)
        assert _links(tmp_path) == before
        assert entry.is_file()


def test_claude_mirror_preflight_reports_legacy_root(tmp_path: Path) -> None:
    shared = tmp_path / ".agents/skills/example"
    shared.mkdir(parents=True)
    (shared / "SKILL.md").touch()
    target = tmp_path / ".claude/skills"
    target.parent.mkdir()
    target.symlink_to("../.agents/skills")
    result = _claude_mirrors(tmp_path, "preflight")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "add": ["skills/example"],
        "remove": ["skills"],
    }
    assert target.is_symlink()


@pytest.mark.parametrize("scope", ["user", "project", "local"])
def test_claude_plugin_does_not_reserve_short_command(
    tmp_path: Path, scope: str
) -> None:
    from claude_mirrors import reconcile

    config = tmp_path / ".claude"
    plugin = config / "plugins/example"
    (plugin / "commands").mkdir(parents=True)
    (plugin / "commands/deploy.md").touch()
    (config / "settings.json").write_text('{"enabledPlugins":{"example@market":true}}')
    install = {"scope": scope, "installPath": str(plugin)}
    (config / "plugins/installed_plugins.json").write_text(
        json.dumps({"plugins": {"example@market": [install]}})
    )
    shared = tmp_path / ".agents/skills/deploy"
    shared.mkdir(parents=True)
    (shared / "SKILL.md").touch()
    assert reconcile(tmp_path, "apply") == 1
    assert (config / "skills/deploy").samefile(shared)
    assert reconcile(tmp_path, "shadow") == 0


def test_claude_mirror_leaves_local_directories_unmanaged(tmp_path: Path) -> None:
    from claude_mirrors import reconcile

    target = tmp_path / ".claude/skills"
    category = target / "review"
    (category / "local").mkdir(parents=True)
    (category / "local/SKILL.md").touch()
    shared = tmp_path / ".agents/skills/other"
    shared.mkdir(parents=True)
    (shared / "SKILL.md").touch()
    assert reconcile(tmp_path, "shadow") == 0
    (category / "SKILL.md").touch()
    assert reconcile(tmp_path, "apply") == 1
    assert (target / "other").samefile(shared)
    assert (category / "local/SKILL.md").is_file()
    with pytest.raises(ValueError, match="shadows /review"):
        reconcile(tmp_path, "shadow")


def _make_stub(directory: Path, name: str, script_body: str) -> Path:
    path = directory / name
    path.write_text(f"#!/usr/bin/env bash\n{script_body}", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.mark.parametrize("required", [None, [], ["write"], ["read"]])
def test_stored_login_needs_a_scope_policy(tmp_path: Path, required) -> None:
    _make_stub(tmp_path, "gh", "echo read")
    policy = tmp_path / "scopes.json"
    data = {"$schema": "schema", "required": required, "any_of": []}
    policy.write_text("" if required is None else json.dumps(data))
    task = (MISE_TASKS_DIR / "gh/login-check").read_text()
    cmd = ["bash", "-c", task.replace("/run/agent-secrets", "./no-mount")]
    env = {"HOME": str(tmp_path), "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    env.update(GH_SCOPES_FILE=str(policy), usage_check="scopes")
    result = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True)
    assert result.returncode == (0 if required == ["read"] else 1), result.stderr


@pytest.mark.parametrize(
    "fragment",
    ["conf.d/40-sync-gemini.toml", "conf.d/sync-gemini/mise.toml"],
)
def test_sync_gemini_reads_positive_global_conf_d_declarations(
    tmp_path: Path, fragment: str
) -> None:
    repo = tmp_path / "repo"
    mise_dir = repo / "unix/home/.config/mise"
    mise_lib = mise_dir / "lib"
    (mise_dir / "conf.d").mkdir(parents=True)
    (mise_dir / "config.toml").write_text("# fragment declarations live separately\n")
    fragment_path = mise_dir / fragment
    fragment_path.parent.mkdir(parents=True, exist_ok=True)
    fragment_path.write_text(
        "[dotfiles]\n"
        '"~/.gemini/config/hooks.json/dotfiles-v2" = { main_checkout = true }\n'
        '"~/.gemini/antigravity-cli/settings.json/common" = { main_checkout = true }\n'
        '"~/.local/bin/agy-statusline" = { main_checkout = true }\n'
        '"~/.gemini/config/AGENTS.md" = { main_checkout = true }\n',
        encoding="utf-8",
    )
    mise_lib.mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        REPO_ROOT / "unix/home/.config/mise/lib/mise_config_files.py",
        mise_lib / "mise_config_files.py",
    )
    shutil.copy2(
        REPO_ROOT / "unix/home/.config/mise/lib/gemini_legacy_skills.py",
        mise_lib / "gemini_legacy_skills.py",
    )
    for module in ("claude_mirrors.py", "plugin_manifest.py"):
        shutil.copy2(REPO_ROOT / "unix/home/.config/mise/lib" / module, mise_lib)
    commands = Path("assets/claude/builtin-commands.txt")
    (mise_dir / commands.parent).mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "unix/home/.config/mise" / commands, mise_dir / commands)
    gemini_config = repo / "unix/home/.gemini/config"
    gemini_config.mkdir(parents=True)
    (gemini_config / "hooks.json").write_text("{}\n", encoding="utf-8")
    (repo / "unix/home/.agents/skills").mkdir(parents=True)
    task = repo / "tasks/host/sync-gemini"
    task.parent.mkdir(parents=True)
    shutil.copy2(TASKS_DIR / "host/sync-gemini", task)
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)

    home = tmp_path / "home"
    result = subprocess.run(
        ["bash", str(task)],
        cwd=repo,
        env={
            "HOME": str(home),
            "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert "Synced 0 ~/.gemini/config file(s)" in result.stdout
    assert (home / ".gemini/config/hooks.json").is_file()


@pytest.mark.parametrize("profiles", ["default\nteam.ops", ""])
def test_secret_doctor_checks_native_profile_names(
    tmp_path: Path, profiles: str
) -> None:
    log = tmp_path / "profiles"
    _make_stub(
        tmp_path,
        "fnox",
        'case "$*" in\n'
        '  *" profiles --complete") printf "%s\\n" "$PROFILE_NAMES" ;;\n'
        '  *" check -P "*) printf "%s\\n" "$*" >> "$PROFILE_LOG" ;;\n'
        '  *" doctor"|*" provider test --all") exit 0 ;;\n'
        "  *) exit 9 ;;\n"
        "esac",
    )
    _make_stub(tmp_path, "doppler", "exit 0")
    result = subprocess.run(
        ["bash", str(MISE_TASKS_DIR / "secret" / "doctor")],
        env={
            "HOME": str(tmp_path),
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "PROFILE_NAMES": profiles,
            "PROFILE_LOG": str(log),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    if profiles:
        assert result.returncode == 0, result.stderr
        assert [line.split(" check ")[1] for line in log.read_text().splitlines()] == [
            f"-P {name} --all --strict" for name in profiles.splitlines()
        ]
    else:
        assert result.returncode != 0
        assert "no profile names" in result.stderr
        assert not log.exists()


def test_secret_set_and_delete_clear_fnox_daemon_and_reject_existing(
    tmp_path: Path,
) -> None:
    bin_stub = tmp_path / "bin"
    bin_stub.mkdir()
    call_log = tmp_path / "calls.log"
    _make_stub(
        bin_stub,
        "doppler",
        f'printf "doppler %s\\n" "$*" >> "{call_log}"\n'
        'if [ "$1" = "secrets" ] && [ "$2" = "--only-names" ]; then\n'
        "  echo '{\"EXISTING_KEY\":{}}'\n"
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
    )
    (tmp_path / ".config" / "fnox").mkdir(parents=True)
    (tmp_path / ".config" / "fnox" / "config.toml").write_text("", encoding="utf-8")
    _make_stub(
        bin_stub,
        "fnox",
        f'printf "fnox %s\\n" "$*" >> "{call_log}"\nexit 0\n',
    )
    base_env = {
        "HOME": str(tmp_path),
        "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
    }
    set_task = MISE_TASKS_DIR / "secret" / "set"
    del_task = MISE_TASKS_DIR / "secret" / "delete"

    bad_name = subprocess.run(
        ["bash", str(set_task)],
        env={**base_env, "usage_name": "lowercase_bad"},
        input="val\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_name.returncode == 1
    assert "UPPER_SNAKE" in bad_name.stderr

    dup = subprocess.run(
        ["bash", str(set_task)],
        env={**base_env, "usage_name": "EXISTING_KEY"},
        input="val\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert dup.returncode == 1
    assert "--replace" in dup.stderr

    ok_set = subprocess.run(
        ["bash", str(set_task)],
        env={**base_env, "usage_name": "NEW_KEY"},
        input="secret-value\n",
        capture_output=True,
        text=True,
        check=True,
    )
    assert "stored NEW_KEY" in ok_set.stdout

    ok_rep = subprocess.run(
        ["bash", str(set_task)],
        env={**base_env, "usage_name": "EXISTING_KEY", "usage_replace": "true"},
        input="updated\n",
        capture_output=True,
        text=True,
        check=True,
    )
    assert "stored EXISTING_KEY" in ok_rep.stdout

    ok_del = subprocess.run(
        ["bash", str(del_task)],
        env={**base_env, "usage_names": "NEW_KEY EXISTING_KEY"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "deleted NEW_KEY EXISTING_KEY" in ok_del.stdout

    log_txt = call_log.read_text(encoding="utf-8")
    assert log_txt.count("daemon clear") == 3
    assert "doppler secrets set NEW_KEY" in log_txt
    assert "doppler secrets delete NEW_KEY EXISTING_KEY" in log_txt


def test_host_prune_cleans_zsh_completions_and_reads_imported_fnox_secrets(
    tmp_path: Path,
) -> None:
    bin_stub = tmp_path / "bin"
    bin_stub.mkdir()
    fake_home = tmp_path / "home"
    (fake_home / ".cache" / "zsh" / "completions").mkdir(parents=True)
    (fake_home / ".config" / "fnox").mkdir(parents=True)
    mise_dir = fake_home / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text("[tools]\n", encoding="utf-8")
    clean_git_env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    subprocess.run(
        ["git", "-C", str(mise_dir), "init", "-q"],
        env=clean_git_env,
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(mise_dir), "config", "user.email", "test@example.com"],
        env=clean_git_env,
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(mise_dir), "config", "user.name", "Test User"],
        env=clean_git_env,
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(mise_dir), "add", "config.toml"],
        env=clean_git_env,
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(mise_dir), "commit", "-q", "--no-verify", "-m", "init"],
        env=clean_git_env,
        check=True,
    )
    config_local = mise_dir / "config.local.toml"
    config_local.write_text(
        '[env]\nCLOUDFLARE_ACCOUNT_ID = "acct-123"\n', encoding="utf-8"
    )

    (fake_home / ".config" / "fnox" / "shared.toml").write_text(
        '[secrets.CLOUDFLARE_ACCOUNT_ID]\nprovider = "age"\n', encoding="utf-8"
    )
    (fake_home / ".config" / "fnox" / "config.toml").write_text(
        'import = ["./shared.toml"]\n', encoding="utf-8"
    )

    zcomp = fake_home / ".cache" / "zsh" / "completions"
    dead_link = zcomp / "_sbx"
    dead_link.symlink_to(fake_home / "missing-comp")
    zero_file = zcomp / "._empty123"
    zero_file.write_text("", encoding="utf-8")
    keep_file = zcomp / "_valid"
    keep_file.write_text("#compdef mise\n", encoding="utf-8")
    # The retired shell-start generator's output and a full-size orphaned mktemp temp (#1131).
    retired_files = [zcomp / "_mise", zcomp / "_fnox.N8fGzr"]
    # A temp that a killed `mise completion --install` left; a fresh one may belong to a running install.
    site = fake_home / ".local" / "share" / "zsh" / "site-functions"
    site.mkdir(parents=True)
    retired_files.append(site / "_hk.usage-123-0.tmp")
    kept_site_files = [site / "_hk", site / "_gh.usage-124-0.tmp"]
    for path in [*retired_files, *kept_site_files]:
        path.write_text("#compdef x\n", encoding="utf-8")
    os.utime(retired_files[-1], (0, 0))
    os.utime(kept_site_files[0], (0, 0))

    fnox_log = tmp_path / "fnox.log"
    _make_stub(
        bin_stub,
        "mise",
        'if [ "$1" = "registry" ]; then exit 0; fi; case "$*" in *"ls --prunable --json"*) echo "{}";; esac; exit 0',
    )
    _make_stub(
        bin_stub,
        "fnox",
        f'printf "%s\\n" "$*" >> "{fnox_log}"\nexit 0',
    )

    prune_task = MISE_TASKS_DIR / "host" / "prune"
    env = {
        "HOME": str(fake_home),
        "MISE_DATA_DIR": str(tmp_path / "mise_data"),
        "PATH": f"{bin_stub}:{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin",
    }
    dry = subprocess.run(
        ["bash", str(prune_task)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"WOULD REMOVE dead symlink: {dead_link}" in dry.stdout
    assert f"WOULD REMOVE zero-byte file: {zero_file}" in dry.stdout
    assert f"WOULD BACK UP & REMOVE untracked {config_local}" in dry.stdout
    for retired in retired_files:
        assert f"WOULD REMOVE retired zsh completion: {retired}" in dry.stdout
        assert retired.is_file()
    assert dead_link.is_symlink()
    assert zero_file.exists()
    assert config_local.is_file()

    app = subprocess.run(
        ["bash", str(prune_task)],
        env={**env, "usage_apply": "true"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"REMOVED dead symlink: {dead_link}" in app.stdout
    assert f"REMOVED zero-byte file: {zero_file}" in app.stdout
    assert f"BACKED UP & REMOVED untracked {config_local}" in app.stdout
    assert not dead_link.is_symlink()
    assert not zero_file.exists()
    assert not config_local.exists()
    assert list(
        (fake_home / ".local" / "state" / "dotfiles-v2").glob("config.local.toml.bak.*")
    )
    assert "check --all --strict" in fnox_log.read_text(encoding="utf-8")
    for retired in retired_files:
        assert f"REMOVED retired zsh completion: {retired}" in app.stdout
        assert not retired.exists()
    assert keep_file.is_file()
    assert all(path.is_file() for path in kept_site_files)

    # Behind a symlinked cache directory the files are not the generator's.
    moved = zcomp.rename(tmp_path / "elsewhere")
    zcomp.symlink_to(moved)
    foreign = moved / "_gh"
    foreign.write_text("#compdef gh\n", encoding="utf-8")
    linked = subprocess.run(
        ["bash", str(prune_task)],
        env={**env, "usage_apply": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert linked.returncode == 0, linked.stderr
    assert foreign.is_file()


def test_host_prune_codex_otel_leaves_mcp_servers_and_plugins_untouched(
    tmp_path: Path,
) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".gemini" / "config").mkdir(parents=True)
    (fake_home / ".codex").mkdir(parents=True)
    mcp_cfg = fake_home / ".gemini" / "config" / "mcp_config.json"
    mcp_text = json.dumps(
        {
            "mcpServers": {
                "exa": {"url": "https://mcp.exa.ai/mcp"},
                "custom-keep": {"command": "echo"},
            }
        }
    )
    mcp_cfg.write_text(mcp_text, encoding="utf-8")
    claude_json = fake_home / ".claude.json"
    claude_text = json.dumps({"mcpServers": {"mcp-jdx": {}, "keep": {}}})
    claude_json.write_text(claude_text, encoding="utf-8")
    codex_cfg = fake_home / ".codex" / "config.toml"
    codex_text = (
        '[mcp_servers.context7]\nurl = "https://mcp.context7.com/mcp"\n'
        '[plugins."context7@context7-marketplace"]\nenabled = true\n'
        '[mcp_servers.keepme]\ncommand = "echo"\n'
    )
    codex_cfg.write_text(codex_text, encoding="utf-8")
    task = MISE_TASKS_DIR / "host" / "prune-codex-otel"

    def run(flag: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(task)],
            env={
                "HOME": str(fake_home),
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                flag: "true",
            },
            capture_output=True,
            text=True,
            check=True,
        )

    chk = run("usage_check")
    assert "no dead Codex [otel] stanza found" in chk.stdout
    app = run("usage_apply")
    assert "no dead Codex [otel] stanza found" in app.stdout
    assert "PRUNED" not in app.stdout
    assert mcp_cfg.read_text(encoding="utf-8") == mcp_text
    assert claude_json.read_text(encoding="utf-8") == claude_text
    assert codex_cfg.read_text(encoding="utf-8") == codex_text
    assert not (fake_home / ".local" / "state" / "dotfiles-v2" / "backups").exists()


def test_host_prune_codex_otel_apply_prunes_only_otel(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".codex").mkdir(parents=True)
    codex_cfg = fake_home / ".codex" / "config.toml"
    codex_cfg.write_text(
        '[mcp_servers.context7]\nurl = "https://mcp.context7.com/mcp"\n'
        '[otel]\nenvironment = "symphony-cpp-local"\n'
        '[otel.exporter.otlp-http]\nendpoint = "http://127.0.0.1:4318/v1/logs"\n'
        '[mcp_servers.keepme]\ncommand = "echo"\n',
        encoding="utf-8",
    )
    task = MISE_TASKS_DIR / "host" / "prune-codex-otel"
    env = {"HOME": str(fake_home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
    chk = subprocess.run(
        ["bash", str(task)],
        env={**env, "usage_check": "true"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "FOUND codex-dead-otel" in chk.stdout
    assert "[otel]" in codex_cfg.read_text(encoding="utf-8")
    app = subprocess.run(
        ["bash", str(task)],
        env={**env, "usage_apply": "true"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "PRUNED codex" in app.stdout
    after = codex_cfg.read_text(encoding="utf-8")
    assert "otel" not in after
    assert "[mcp_servers.context7]" in after
    assert "[mcp_servers.keepme]" in after
    backups = list(
        (fake_home / ".local" / "state" / "dotfiles-v2" / "backups").glob("*.bak")
    )
    assert len(backups) == 1


def test_host_prune_removes_dangling_unix_home_symlinks_in_local_bin(
    tmp_path: Path,
) -> None:
    bin_stub = tmp_path / "bin"
    bin_stub.mkdir()
    fake_home = tmp_path / "home"
    local_bin = fake_home / ".local" / "bin"
    local_bin.mkdir(parents=True)

    valid_target = tmp_path / "repo" / "unix" / "home" / ".local" / "bin" / "keep-tool"
    valid_target.parent.mkdir(parents=True)
    valid_target.write_text("#!/bin/sh\n", encoding="utf-8")

    valid_link = local_bin / "keep-tool"
    valid_link.symlink_to(valid_target)

    dangling_dotfiles = local_bin / "agy-hc"
    dangling_dotfiles.symlink_to(
        tmp_path / "repo" / "unix" / "home" / ".local" / "bin" / "agy-hc"
    )

    dangling_custom = local_bin / "custom-missing"
    dangling_custom.symlink_to(tmp_path / "other" / "bin" / "custom-missing")

    _make_stub(
        bin_stub,
        "mise",
        'if [ "$1" = "registry" ]; then exit 0; fi; case "$*" in *"ls --prunable --json"*) echo "{}";; esac; exit 0',
    )
    prune_task = MISE_TASKS_DIR / "host" / "prune"
    env = {
        "HOME": str(fake_home),
        "MISE_DATA_DIR": str(tmp_path / "mise_data"),
        "PATH": f"{bin_stub}:{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin",
    }

    dry = subprocess.run(
        ["bash", str(prune_task)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"WOULD REMOVE dangling dotfiles symlink: {dangling_dotfiles}" in dry.stdout
    assert str(dangling_custom) not in dry.stdout
    assert str(valid_link) not in dry.stdout
    assert dangling_dotfiles.is_symlink()

    app = subprocess.run(
        ["bash", str(prune_task)],
        env={**env, "usage_apply": "true"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"REMOVED dangling dotfiles symlink: {dangling_dotfiles}" in app.stdout
    assert not dangling_dotfiles.is_symlink()
    assert valid_link.is_symlink() and valid_link.exists()
    assert dangling_custom.is_symlink() and not dangling_custom.exists()


def test_agy_rc_guard_check_and_never_runs_serve_help(tmp_path: Path) -> None:
    guard_script = MISE_TASKS_DIR / "host" / "agy-rc-guard"
    txt = guard_script.read_text(encoding="utf-8")
    # Issue #1742 invariant: serve --help leaks zombie remote-control listener
    non_comment_lines = "\n".join(
        line for line in txt.splitlines() if not line.lstrip().startswith("#")
    )
    assert "serve --help" not in non_comment_lines
    assert "kickstart" in txt  # #1269 handling
    assert "antigravity-oauth-token" in txt  # #1401 token check

    # Mock LaunchAgent + clean token passes --check --json
    bin_stub = tmp_path / "bin"
    bin_stub.mkdir()
    fake_home = tmp_path / "home"
    (fake_home / "Library" / "LaunchAgents").mkdir(parents=True)
    (fake_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    token_file = fake_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    token_file.write_text("tok\n", encoding="utf-8")
    plist = (
        fake_home
        / "Library"
        / "LaunchAgents"
        / "com.google.antigravity-cli-daemon.plist"
    )
    plist.write_text(
        "<plist><dict><key>Label</key><string>com.google.antigravity-cli-daemon</string></dict></plist>\n",
        encoding="utf-8",
    )
    _make_stub(
        bin_stub,
        "agy",
        'if [ "$1" = "remote-control" ] && [ "$2" = "status" ]; then echo "Daemon status: running"; exit 0; fi; exit 1',
    )
    _make_stub(
        bin_stub,
        "launchctl",
        'echo "state = running"; exit 0',
    )

    if os.uname().sysname == "Darwin":
        # agy 1.5.16 prints `Daemon state = running`; older builds print `Daemon status: running`.
        for status_line in ("Daemon state = running", "Daemon status: running"):
            _make_stub(
                bin_stub,
                "agy",
                'if [ "$1" = "remote-control" ] && [ "$2" = "status" ]; then echo "'
                + status_line
                + '"; exit 0; fi; exit 1',
            )
            proc = subprocess.run(
                ["bash", str(guard_script)],
                env={
                    "HOME": str(fake_home),
                    "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
                    "usage_check": "true",
                    "usage_json": "true",
                },
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, status_line + proc.stdout + proc.stderr
            parsed = json.loads(proc.stdout)
            assert parsed["token_ok"] is True
            assert parsed["token_source"] == "file"
            assert parsed["rc_running"] is True, status_line
            assert parsed["issues"] == []

        # Keychain-authenticated agy 1.5.16 daemon (`antigravity-oauth-token` absent, log shows `Authenticated as `)
        token_file.unlink()
        daemon_log = fake_home / "Library" / "Logs" / "antigravity-cli-daemon.log"
        daemon_log.parent.mkdir(parents=True, exist_ok=True)
        daemon_log.write_text(
            "starting daemon\nAuthenticated as user@example.com\n", encoding="utf-8"
        )
        _make_stub(
            bin_stub,
            "agy",
            'if [ "$1" = "remote-control" ] && [ "$2" = "status" ]; then echo "Daemon state = running"; exit 0; fi; exit 1',
        )
        kc_proc = subprocess.run(
            ["bash", str(guard_script)],
            env={
                "HOME": str(fake_home),
                "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
                "usage_check": "true",
                "usage_json": "true",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert kc_proc.returncode == 0, kc_proc.stdout + kc_proc.stderr
        kc_parsed = json.loads(kc_proc.stdout)
        assert kc_parsed["token_ok"] is True
        assert kc_parsed["token_source"] == "keychain-daemon"
        assert kc_parsed["auth_error_in_log"] is False
        assert kc_parsed["issues"] == []

        # Later auth error overrides earlier `Authenticated as`
        daemon_log.write_text(
            "Authenticated as user@example.com\nerror getting token source: expired\n",
            encoding="utf-8",
        )
        err_proc = subprocess.run(
            ["bash", str(guard_script)],
            env={
                "HOME": str(fake_home),
                "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
                "usage_check": "true",
                "usage_json": "true",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert err_proc.returncode == 1
        err_parsed = json.loads(err_proc.stdout)
        assert err_parsed["auth_error_in_log"] is True
        assert err_parsed["token_ok"] is False
        assert err_parsed["token_source"] == "missing"
        assert any("recent OAuth failure" in i for i in err_parsed["issues"])

        # Recovery (`Authenticated as` after earlier auth error) restores keychain-daemon health
        daemon_log.write_text(
            "You are not logged into Antigravity\nAuthenticated as user@example.com\n",
            encoding="utf-8",
        )
        rec_proc = subprocess.run(
            ["bash", str(guard_script)],
            env={
                "HOME": str(fake_home),
                "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
                "usage_check": "true",
                "usage_json": "true",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert rec_proc.returncode == 0, rec_proc.stdout + rec_proc.stderr
        rec_parsed = json.loads(rec_proc.stdout)
        assert rec_parsed["auth_error_in_log"] is False
        assert rec_parsed["token_ok"] is True
        assert rec_parsed["token_source"] == "keychain-daemon"
        assert rec_parsed["issues"] == []

        # Long (>33 KiB) trailing diagnostic line does not hide an earlier `Authenticated as` line
        daemon_log.write_text(
            "Authenticated as user@example.com\n" + ("x" * 34000) + "\n",
            encoding="utf-8",
        )
        long_proc = subprocess.run(
            ["bash", str(guard_script)],
            env={
                "HOME": str(fake_home),
                "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
                "usage_check": "true",
                "usage_json": "true",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert long_proc.returncode == 0, long_proc.stdout + long_proc.stderr
        assert json.loads(long_proc.stdout)["token_source"] == "keychain-daemon"

        # 80 lines spanning >32 KiB (crossing chunk boundaries + UTF-8) detect error cleanly;
        # an error line quoting `"Authenticated as "` stays a failure.
        token_file.write_text("tok\n", encoding="utf-8")
        long_post_line = ("é" * 350) + " post\n"
        daemon_log.write_text(
            ("pad line\n" * 4500)
            + "error getting token source: expected 'Authenticated as '\n"
            + (long_post_line * 79),
            encoding="utf-8",
        )
        bnd_proc = subprocess.run(
            ["bash", str(guard_script)],
            env={
                "HOME": str(fake_home),
                "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
                "usage_check": "true",
                "usage_json": "true",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert bnd_proc.returncode == 1
        bnd_parsed = json.loads(bnd_proc.stdout)
        assert bnd_parsed["auth_error_in_log"] is True
        assert bnd_parsed["token_source"] == "file"

        # Aligned 4 MiB boundary preserves a complete failure record at exact cap start
        four_mib = 4 * 1024 * 1024
        err_rec = b"error getting token source: aligned\n"
        trailing = b"ok diag line\n" * 10
        prefix_len = four_mib - (len(err_rec) + len(trailing))
        assert prefix_len > 0
        daemon_log.write_bytes((b"a" * (prefix_len - 1)) + b"\n" + err_rec + trailing)
        aligned_proc = subprocess.run(
            ["bash", str(guard_script)],
            env={
                "HOME": str(fake_home),
                "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
                "usage_check": "true",
                "usage_json": "true",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert aligned_proc.returncode == 1
        assert json.loads(aligned_proc.stdout)["auth_error_in_log"] is True

        # Missing token file and no daemon log fails closed
        token_file.unlink()
        daemon_log.unlink()
        miss_proc = subprocess.run(
            ["bash", str(guard_script)],
            env={
                "HOME": str(fake_home),
                "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
                "usage_check": "true",
                "usage_json": "true",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert miss_proc.returncode == 1
        miss_parsed = json.loads(miss_proc.stdout)
        assert miss_parsed["token_ok"] is False
        assert miss_parsed["token_source"] == "missing"
        assert any(
            "antigravity-oauth-token" in i and "#1401" in i
            for i in miss_parsed["issues"]
        )
        token_file.write_text("tok\n", encoding="utf-8")

        # Nonzero exit status from `agy remote-control status` fails even if text matches.
        _make_stub(
            bin_stub,
            "agy",
            'if [ "$1" = "remote-control" ] && [ "$2" = "status" ]; then echo "Daemon state = running"; exit 1; fi; exit 1',
        )
        nz_proc = subprocess.run(
            ["bash", str(guard_script)],
            env={
                "HOME": str(fake_home),
                "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
                "usage_check": "true",
                "usage_json": "true",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert nz_proc.returncode == 1
        assert json.loads(nz_proc.stdout)["rc_running"] is False

        # #1269 stuck loaded LaunchAgent triggers launchctl kickstart -k (not stop/start)
        rc_log = tmp_path / "rc.log"
        _make_stub(
            bin_stub,
            "agy",
            f'printf "agy %s\\n" "$*" >> "{rc_log}"\n'
            'if [ "$1" = "remote-control" ] && [ "$2" = "status" ]; then\n'
            '  if [ -f "'
            + str(tmp_path / "kicked")
            + '" ]; then echo "Daemon status: running"; else echo "Daemon status: stopped"; fi\n'
            "  exit 0\n"
            "fi\n"
            "exit 0\n",
        )
        _make_stub(
            bin_stub,
            "launchctl",
            f'printf "launchctl %s\\n" "$*" >> "{rc_log}"\n'
            'if [ "$1" = "kickstart" ]; then\n'
            f'  touch "{tmp_path / "kicked"}"\n'
            "  exit 0\n"
            "fi\n"
            f'if [ -f "{tmp_path / "kicked"}" ]; then echo "state = running"; else echo "state = waiting"; fi\n'
            "exit 0\n",
        )
        rep = subprocess.run(
            ["bash", str(guard_script)],
            env={
                "HOME": str(fake_home),
                "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
                "usage_repair": "true",
                "usage_json": "true",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert rep.returncode == 0, rep.stdout + rep.stderr
        rc_calls = rc_log.read_text(encoding="utf-8")
        assert "launchctl kickstart -k" in rc_calls
        assert "agy remote-control stop" not in rc_calls

        # #1401 missing token triggers clean stop + reseed + start
        token_file.unlink()
        rc_log.write_text("", encoding="utf-8")
        _make_stub(
            bin_stub,
            "agy",
            f'printf "agy %s\\n" "$*" >> "{rc_log}"\n'
            'if [ "$1" = "--print" ]; then printf "tok" > "'
            + str(token_file)
            + '"; exit 0; fi\n'
            'if [ "$1" = "remote-control" ] && [ "$2" = "status" ]; then echo "Daemon status: running"; exit 0; fi\n'
            "exit 0\n",
        )
        rep2 = subprocess.run(
            ["bash", str(guard_script)],
            env={
                "HOME": str(fake_home),
                "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
                "usage_repair": "true",
                "usage_json": "true",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert rep2.returncode == 0, rep2.stdout + rep2.stderr
        rc_calls2 = rc_log.read_text(encoding="utf-8")
        assert "agy remote-control stop" in rc_calls2
        assert "agy --print /status" in rc_calls2
        assert "agy remote-control start" in rc_calls2

    # Non-Darwin skip path works everywhere (stubbed Linux uname)
    non_darwin_bin = tmp_path / "non_darwin_bin"
    non_darwin_bin.mkdir()
    _make_stub(non_darwin_bin, "uname", 'echo "Linux"')
    skip_proc = subprocess.run(
        ["bash", str(guard_script)],
        env={
            "HOME": str(fake_home),
            "PATH": f"{non_darwin_bin}:/usr/bin:/bin",
            "usage_check": "true",
            "usage_json": "true",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(skip_proc.stdout) == {"status": "skipped", "reason": "non-darwin"}


def test_env_enter_falls_back_to_docker_when_tailscale_ssh_unavailable(
    tmp_path: Path,
) -> None:
    bin_stub = tmp_path / "bin"
    bin_stub.mkdir()
    log_file = tmp_path / "calls.log"
    _make_stub(bin_stub, "tailscale", "exit 1")
    _make_stub(bin_stub, "ssh", "exit 255")
    _make_stub(
        bin_stub,
        "docker",
        f'printf "%s\\n" "$*" >> "{log_file}"; exit 0',
    )

    proc = subprocess.run(
        ["bash", str(MISE_TASKS_DIR / "env" / "enter")],
        env={
            "HOME": str(tmp_path),
            "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
            "usage_target": "pc",
            "usage_project": "kb-v2",
            "usage_cmd": "pwd",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert "falling back to direct runtime exec" in proc.stderr
    logged = log_file.read_text(encoding="utf-8")
    assert "exec -i dotfiles-v2 /bin/bash -lc" in logged
    assert "/workspace-kb" in logged
    assert "exit 1" in logged  # fails closed when workspace dir missing

    # --exec bypasses Tailscale SSH probe even if ssh succeeds, and aliases (df/kb/cpp) resolve cleanly
    _make_stub(bin_stub, "ssh", "echo SHOULD_NOT_PROBE_SSH >&2; exit 0")
    exec_log = tmp_path / "exec-calls.log"
    _make_stub(
        bin_stub,
        "docker",
        f'printf "%s\\n" "$*" >> "{exec_log}"; exit 0',
    )
    for alias_proj, want_dir in (
        ("df", "/workspace"),
        ("kb", "/workspace-kb"),
        ("cpp", "/workspace-cpp"),
    ):
        p_alias = subprocess.run(
            ["bash", str(MISE_TASKS_DIR / "env" / "enter")],
            env={
                "HOME": str(tmp_path),
                "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
                "usage_target": "mac",
                "usage_project": alias_proj,
                "usage_exec": "true",
            },
            capture_output=True,
            text=True,
            check=True,
        )
        assert "falling back" not in p_alias.stderr
        assert "SHOULD_NOT_PROBE_SSH" not in p_alias.stderr
        alias_logged = exec_log.read_text(encoding="utf-8").splitlines()[-1]
        assert want_dir in alias_logged
        assert "exec zsh -il" in alias_logged

    # container/shell & vm/shell fail closed if workspace dir does not exist
    shell_txt = (TASKS_DIR / "container" / "shell").read_text(encoding="utf-8")
    vm_txt = (TASKS_DIR / "vm" / "shell").read_text(encoding="utf-8")
    assert "/bin/bash -lc" in shell_txt
    assert "/bin/zsh -lc" in vm_txt
    assert "exit 1" in shell_txt
    assert "exit 1" in vm_txt


def test_sync_gemini_and_6harness_parity_retire_legacy_mirrors(
    tmp_path: Path, monkeypatch
) -> None:
    from tasks_py_loader import load_module

    doc_mod = load_module("doctor_checks")
    fx_repo = tmp_path / "fx_repo"
    fx_mise = fx_repo / "unix" / "home" / ".config" / "mise"
    fx_mise.mkdir(parents=True)
    (fx_repo / "unix" / "home" / ".zshenv").write_text("# zshenv\n", encoding="utf-8")
    fx_prog = fx_repo / "unix" / "home" / ".config" / "herdr-app"
    fx_prog.mkdir(parents=True)
    (fx_prog / "programs.json").write_text(
        json.dumps(
            {
                "programs": {
                    "antigravity": {"run": ["agy"]},
                    "codex": {"run": ["codex", "--no-daemon"]},
                    "opencode": {"run": ["opencode", "--standalone"]},
                }
            }
        ),
        encoding="utf-8",
    )
    config = fx_mise / "config.toml"
    config.write_text(
        '[dotfiles]\n"~/.zshenv" = { main_checkout = true }\n'
        '"~/.config/herdr-app/programs.json" = { main_checkout = true }\n'
        '"~/.gemini/GEMINI.md" = { mode = "absent" }\n'
        '"~/.example" = { source = "{{ mise_config_dir }}/assets/example" }\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(doc_mod, "_load_mise_registry_map", lambda: {})
    (fx_mise / "assets").mkdir()
    asset = fx_mise / "assets/example"
    asset.touch()
    assert any("Phase 1b input" in e for e in doc_mod.check_config_hygiene(fx_repo))
    (fx_mise / "conf.d").mkdir()
    fragment = config.rename(fx_mise / "conf.d/dotfiles.toml")
    config.touch()
    assert doc_mod.check_config_hygiene(fx_repo) == []

    # An `absent` target must NOT satisfy another entry's `source` dependency.
    asset.unlink()
    with fragment.open("a", encoding="utf-8") as stream:
        stream.write(
            '"~/.gemini/config/AGENTS.md" = { source = "~/.gemini/GEMINI.md" }\n'
        )
    absent_dep_errs = doc_mod.check_config_hygiene(fx_repo)
    assert any("missing source" in e and "assets/example" in e for e in absent_dep_errs)
    assert any("undeclared tilde source" in e for e in absent_dep_errs)

    fake_home = tmp_path / "home"
    (fake_home / ".gemini" / "config" / "skills" / "pwf-status").mkdir(parents=True)
    (
        (fake_home / ".gemini" / "config" / "skills" / "pwf-status") / "SKILL.md"
    ).symlink_to("../../../../.agents/skills/pwf-status/SKILL.md")
    zcode_skills = fake_home / ".zcode" / "skills"
    zcode_skills.mkdir(parents=True)
    (zcode_skills / "pwf-status").symlink_to("../../.agents/skills/pwf-status")
    (zcode_skills / "custom-alias").symlink_to("../../.agents/skills/vercel-board")
    (zcode_skills / "custom-user-skill").mkdir()
    (zcode_skills / "custom-user-skill" / "SKILL.md").write_text(
        "# custom\n", encoding="utf-8"
    )

    # A legacy Claude wrapper is a personal directory: sync keeps it and --check accepts it.
    claude_wrapper = fake_home / ".claude" / "skills" / "pwf-status"
    claude_wrapper.mkdir(parents=True)
    (claude_wrapper / "SKILL.md").symlink_to(
        fake_home / ".agents" / "skills" / "pwf-status" / "SKILL.md"
    )

    test_path = f"{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin"
    apply_proc = subprocess.run(
        ["bash", str(TASKS_DIR / "host" / "sync-gemini")],
        cwd=REPO_ROOT,
        env={
            "HOME": str(fake_home),
            "PATH": test_path,
            "usage_check": "false",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert "legacy zcode mirror(s) retired" in apply_proc.stdout
    assert not (fake_home / ".gemini" / "config" / "skills").exists()
    assert not (zcode_skills / "pwf-status").is_symlink()
    assert (zcode_skills / "custom-alias").is_symlink()
    assert (zcode_skills / "custom-user-skill" / "SKILL.md").is_file()

    check_proc = subprocess.run(
        ["bash", str(TASKS_DIR / "host" / "sync-gemini")],
        cwd=REPO_ROOT,
        env={
            "HOME": str(fake_home),
            "PATH": test_path,
            "usage_check": "true",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert "OK:" in check_proc.stdout
    assert (claude_wrapper / "SKILL.md").is_symlink()

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(
        doc_mod,
        "_is_dotfiles_v2_mise_cutover",
        lambda home, repo_root=None: (True, "ok"),
    )
    monkeypatch.setattr(
        doc_mod.shutil,
        "which",
        lambda name: "/usr/local/bin/agentsview" if name == "agentsview" else None,
    )

    missing_av, _ = doc_mod.check_skills_6harness_parity(REPO_ROOT)
    assert any("agentsview-finding-history must be a real" in e for e in missing_av)

    av_dir = fake_home / ".agents" / "skills" / "agentsview-finding-history"
    av_dir.mkdir(parents=True)
    (av_dir / "SKILL.md").write_text("# agentsview\n", encoding="utf-8")
    # Personal directories are unmanaged. A mismatched symlink is still an error.
    claude_av_dir = fake_home / ".claude" / "skills" / "agentsview-finding-history"
    claude_av_dir.mkdir(parents=True)
    (claude_av_dir / "SKILL.md").write_text("# agentsview\n", encoding="utf-8")
    assert not doc_mod.check_skills_6harness_parity(REPO_ROOT)[0]
    (claude_av_dir / "SKILL.md").unlink()
    claude_av_dir.rmdir()
    claude_av_dir.symlink_to("../../.agents/skills/pwf-status")
    bad_claude_errs, _ = doc_mod.check_skills_6harness_parity(REPO_ROOT)
    assert any(
        "~/.claude/skills/agentsview-finding-history must symlink" in e
        for e in bad_claude_errs
    )
    claude_av_dir.unlink()
    claude_av_dir.symlink_to("../../.agents/skills/agentsview-finding-history")
    clean_errs, _ = doc_mod.check_skills_6harness_parity(REPO_ROOT)
    assert clean_errs == []

    # A malformed skills object must stop reconciliation before removing any link.
    lock = fake_home / ".agents/.skill-lock.json"
    stale = fake_home / ".claude/skills/retired"
    stale.symlink_to("../../.agents/skills/retired")
    for invalid in ({}, {"skills": None}, {"skills": []}, {"skills": "bad"}):
        lock.write_text(json.dumps(invalid))
        errors, _ = doc_mod.check_skills_6harness_parity(REPO_ROOT)
        assert any("skills must be an object" in e for e in errors)
        failed = _claude_mirrors(fake_home, "apply")
        assert failed.returncode != 0 and "skills must be an object" in failed.stderr
        assert os.readlink(stale) == "../../.agents/skills/retired"
    lock.write_text('{"skills":{"local":{}}}')
    preview = _claude_mirrors(fake_home, "preflight")
    assert json.loads(preview.stdout) == {"add": [], "remove": ["skills/retired"]}
    assert _claude_mirrors(fake_home, "apply").returncode == 0
    assert not stale.is_symlink()
    assert not doc_mod.check_skills_6harness_parity(REPO_ROOT)[0]

    # Missing canonical required skill on host fails 6-harness parity.
    saved_req = (fake_home / ".agents" / "skills" / "pwf-status").resolve()
    (fake_home / ".agents" / "skills" / "pwf-status").unlink()
    missing_req_errs, _ = doc_mod.check_skills_6harness_parity(REPO_ROOT)
    assert any(
        "missing canonical host skill ~/.agents/skills/pwf-status" in e
        for e in missing_req_errs
    )
    (fake_home / ".agents" / "skills" / "pwf-status").symlink_to(saved_req)

    # Reintroducing a legacy same-name ~/.zcode/skills mirror trips 6-harness parity.
    (zcode_skills / "pwf-status").symlink_to("../../.agents/skills/pwf-status")
    stale_errs, _ = doc_mod.check_skills_6harness_parity(REPO_ROOT)
    assert any("stale ~/.zcode/skills/pwf-status" in e for e in stale_errs)
    (zcode_skills / "pwf-status").unlink()

    # Whole-directory ~/.zcode/skills symlink to ~/.agents/skills also fails.
    (zcode_skills / "custom-user-skill" / "SKILL.md").unlink()
    (zcode_skills / "custom-user-skill").rmdir()
    (zcode_skills / "custom-alias").unlink()
    zcode_skills.rmdir()
    zcode_skills.symlink_to(fake_home / ".agents" / "skills")
    root_zcode_errs, _ = doc_mod.check_skills_6harness_parity(REPO_ROOT)
    assert any("stale ~/.zcode/skills root symlink" in e for e in root_zcode_errs)

    # Git config [hook] blocks must parse cleanly without `;` comment truncation.
    mise_cfg = global_config(REPO_ROOT / "unix" / "home" / ".config" / "mise")
    gc = tmp_path / "gitconfig"
    gc.write_text(
        mise_cfg["dotfiles"]["~/.gitconfig/gh-doctor"]["block"]
        + "\n"
        + mise_cfg["dotfiles"]["~/.gitconfig/hk"]["block"],
        encoding="utf-8",
    )
    pre_commit_cmd = subprocess.check_output(
        ["git", "config", "--file", str(gc), "--get", "hook.hk-pre-commit.command"],
        text=True,
    ).strip()
    pre_push_cmd = subprocess.check_output(
        [
            "git",
            "config",
            "--file",
            str(gc),
            "--get",
            "hook.gh-doctor-pre-push.command",
        ],
        text=True,
    ).strip()
    assert pre_commit_cmd.endswith("hk run pre-commit --from-hook --staged")
    assert "doctor project -J" in pre_push_cmd and pre_push_cmd.endswith('exit "$rc"\'')


# Pure live-host checks implemented as mise tasks: wrapped by tasks/py/host_check.sh.
WRAPPED_HOST_DOCTOR_CHECKS = (
    "host-gemini-sync",
    "agy-learn-heal",
    "disk-pressure",
    "fleet-drift",
    "drive-quota",
    "mise-host-floor",
    "mise-sanctioned-path",
    "guest-mise-not-below-pin",
    "guest-image-present",
)
# Python checks that mix committed-file assertions with live-host probes: they skip
# only the live-host part in repo scope (doctor_checks._live_host_skipped).
SCOPE_AWARE_DOCTOR_CHECKS = (
    "host-option-a",
    "mise-doctor-clean",
    "host-hygiene",
    "herdr-app-bundle",
    "codex-hook-trust",
    "mise-binary-integrity",
    "agy-rc-health",
    "skills-6harness-parity",
    "python-ca-bundle",
)


def test_host_doctor_checks_skip_in_repo_scope_and_pre_push_sets_it() -> None:
    """Pushes must depend on the branch, not on live-host drift (owner decision 2026-11-25)."""
    repo = REPO_ROOT
    checks = merged_config(project_config_paths(repo))["doctor"]["checks"]
    gate = "sh tasks/py/host_check.sh "
    for name in WRAPPED_HOST_DOCTOR_CHECKS:
        assert checks[name]["run"].startswith(gate), name
    others = set(checks) - set(WRAPPED_HOST_DOCTOR_CHECKS)
    assert not any("host_check.sh" in checks[n]["run"] for n in others)
    for name in SCOPE_AWARE_DOCTOR_CHECKS:
        assert checks[name]["run"].startswith(
            "python3 -I -B tasks/py/doctor_checks.py "
        ), name
    gc = repo / "unix/home/.config/mise/config.toml"
    cfg = global_config(gc.parent)
    block = cfg["dotfiles"]["~/.gitconfig/gh-doctor"]["block"]
    pre_push = subprocess.run(
        ["git", "config", "--file", "-", "--get", "hook.gh-doctor-pre-push.command"],
        input=block,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "DOTFILES_DOCTOR_SCOPE=repo sh -c" in pre_push
    assert "doctor project -J" in pre_push


def test_pre_push_doctor_hook_prints_only_failures_on_stderr(tmp_path: Path) -> None:
    """A failed push shows the failed checks last, on stderr, and nothing on stdout (#1004 B1)."""
    block = global_config(REPO_ROOT / "unix/home/.config/mise")["dotfiles"][
        "~/.gitconfig/gh-doctor"
    ]["block"]
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(block, encoding="utf-8")
    report = {
        "errors": [],
        "checks": [
            {"name": "good-one", "description": "d", "status": "pass", "message": None},
            {
                "name": "skip-one",
                "description": "d",
                "status": "skipped",
                "message": "n/a",
            },
            {
                "name": "slow-one",
                "description": "times out",
                "status": "error",
                "message": "timed out after 1s",
                "hint": "raise the timeout",
            },
            {
                "name": "bad-one",
                "description": "what it checks",
                "status": "fail",
                "message": "the cause",
                "hint": "do this",
            },
        ],
    }
    (tmp_path / "report.json").write_text(json.dumps(report), encoding="utf-8")
    fake = tmp_path / "bin" / "mise"
    fake.parent.mkdir()
    # `mise doctor project -J` prints the report and exits 1; `mise x jq -- jq ...` runs the real jq.
    fake.write_text(
        '#!/bin/sh\n[ "$1" = x ] && { shift 4; exec jq "$@"; }\ncat "$FAKE_REPORT"\nexit 1\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    cmd = subprocess.check_output(
        [
            "git",
            "config",
            "--file",
            str(gitconfig),
            "--get",
            "hook.gh-doctor-pre-push.command",
        ],
        text=True,
    ).strip()
    # Own repo, HOME and git config: the hook writes into the git dir of its working directory.
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env = {
        "PATH": f"{fake.parent}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": str(tmp_path / "empty-gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "FAKE_REPORT": str(tmp_path / "report.json"),
    }
    proc = subprocess.run(
        ["sh", "-c", cmd],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert proc.stdout == ""
    # Every status except pass, skipped and warn is listed, under its own word.
    expected = [
        "ERROR slow-one: times out",
        "  timed out after 1s",
        "  hint: raise the timeout",
        "FAIL bad-one: what it checks",
        "  the cause",
        "  hint: do this",
    ]
    assert proc.stderr.splitlines() == expected
    saved = repo / ".git" / "hk" / "doctor-failures.log"
    assert saved.read_text(encoding="utf-8").splitlines() == expected
    # When jq fails the hook says so and keeps only the report lines that mention a failure, with the original exit code.
    report["checks"] += [
        {"name": f"p{i}", "description": "d", "status": "pass", "message": None}
        for i in range(300)
    ]
    (tmp_path / "report.json").write_text(
        json.dumps(report, indent=1), encoding="utf-8"
    )
    fake.write_text(
        '#!/bin/sh\n[ "$1" = x ] && exit 1\ncat "$FAKE_REPORT"\nexit 1\n',
        encoding="utf-8",
    )
    fallback = subprocess.run(
        ["sh", "-c", cmd],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    lines = fallback.stderr.splitlines()
    assert fallback.returncode == 1 and fallback.stdout == ""
    assert "could not be extracted" in lines[0] and "mise doctor project" in lines[0]
    assert len(lines) <= 11 and '"status": "fail"' in fallback.stderr


def test_host_check_helper_rejects_missing_command() -> None:
    repo = REPO_ROOT
    proc = subprocess.run(
        ["sh", str(repo / "tasks/py/host_check.sh")],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2


@pytest.mark.parametrize(
    ("scope", "rc", "out"),
    [("repo", 0, "SKIP: host check"), ("full", 7, ""), (None, 7, "")],
)
def test_host_check_helper_runs_or_skips(scope: str | None, rc: int, out: str) -> None:
    repo = REPO_ROOT
    env = {"PATH": "/usr/bin:/bin"}
    if scope is not None:
        env["DOTFILES_DOCTOR_SCOPE"] = scope
    proc = subprocess.run(
        ["sh", str(repo / "tasks/py/host_check.sh"), "sh", "-c", "exit 7"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == rc
    # SKIP goes to stdout (shown by mise doctor); full scope prints nothing itself.
    assert proc.stdout == (f"{out} (DOTFILES_DOCTOR_SCOPE=repo)\n" if out else "")
    assert proc.stderr == ""


def _daily_env(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A stub PATH for maintenance:daily: logged mise, Darwin uname, sysctl 0 (a Mac fleet host)."""
    bin_stub = tmp_path / "bin"
    bin_stub.mkdir()
    log = tmp_path / "mise.log"
    _make_stub(bin_stub, "mise", f'printf "%s\\n" "$*" >> "{log}"\nexit 0')
    _make_stub(bin_stub, "uname", "echo Darwin")
    _make_stub(bin_stub, "sysctl", "echo 0")
    home = tmp_path / "home"
    home.mkdir()
    return bin_stub, home, log


def _run_daily(
    bin_stub: Path, home: Path, extra_env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(home),
        "PATH": f"{bin_stub}:/usr/bin:/bin",
        "usage_scheduled": "true",
        "PYTEST_CURRENT_TEST": "1",  # tell_owner.py --hourly stays off the network
    }
    env.update(extra_env)
    return subprocess.run(
        ["bash", str(MISE_TASKS_DIR / "maintenance" / "daily")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("sysctl_body", "message"),
    [("exit 1", "probe failed"), ("echo 2", "unexpected kern.hv_vmm_present")],
)
def test_maintenance_daily_scheduled_refuses_an_unprovable_darwin_identity(
    tmp_path: Path, sysctl_body: str, message: str
) -> None:
    """A failed or odd identity probe fails the run; it never silently counts as a fleet host."""
    bin_stub, home, log = _daily_env(tmp_path)
    _make_stub(bin_stub, "sysctl", sysctl_body)
    proc = _run_daily(bin_stub, home, {})
    assert proc.returncode == 1
    assert message in proc.stderr
    assert not log.exists()


def test_host_reclaim_all_rejects_enforce_cap_without_scheduled(
    tmp_path: Path,
) -> None:
    """The fan-out branch drops --enforce-cap, so it must reject it before dispatch."""
    bin_stub = tmp_path / "bin"
    bin_stub.mkdir()
    log = tmp_path / "mise.log"
    _make_stub(bin_stub, "mise", f'printf "%s\\n" "$*" >> "{log}"\nexit 0')
    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.run(
        ["bash", str(MISE_TASKS_DIR / "host" / "reclaim")],
        env={
            "HOME": str(home),
            "PATH": f"{bin_stub}:/usr/bin:/bin",
            "usage_target": "all",
            "usage_enforce_cap": "true",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2, proc.stderr
    assert "--enforce-cap needs --scheduled" in proc.stderr
    assert not log.exists()  # rejected before the fan-out


def test_maintenance_daily_scheduled_applies_all_leaves(tmp_path: Path) -> None:
    """With no recorded success, --scheduled applies all leaves and records the run."""
    bin_stub, home, log = _daily_env(tmp_path)
    proc = _run_daily(bin_stub, home, {})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = log.read_text(encoding="utf-8").splitlines()
    assert "run host:prune --apply" in lines
    assert "run host:harden-bins --scheduled" in lines
    assert "run agentsview:maintenance --scheduled" in lines
    assert [line for line in lines if "host:lock-reap" in line] == [
        "run host:lock-reap"
    ]
    assert "run gh:login-check" in lines
    assert "run codex:remote-plugins-check --scheduled" in lines
    record = json.loads(
        (home / ".local/state/dotfiles-v2/maintenance/maintenance-daily.log.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()[-1]
    )
    assert (record["mode"], record["scheduled"], record["outcome"]) == (
        "apply",
        True,
        "ok",
    )


def test_maintenance_daily_scheduled_skips_after_a_recent_success(
    tmp_path: Path,
) -> None:
    """A second scheduled trigger after a success (the next hour, or pc's duplicate scheduler) is a no-op."""
    bin_stub, home, log = _daily_env(tmp_path)
    assert _run_daily(bin_stub, home, {}).returncode == 0
    log.unlink()
    proc = _run_daily(bin_stub, home, {})
    assert proc.returncode == 0
    assert "SKIP: maintenance:daily --scheduled (not due:" in proc.stdout
    assert not log.exists()


@pytest.mark.parametrize(
    "failed_task", ["host:prune", "host:lock-reap", "host:harden-bins"]
)
def test_maintenance_daily_records_a_failed_leaf_and_runs_the_rest(
    tmp_path: Path,
    failed_task: str,
) -> None:
    """One failing leaf fails the run, the other leaves still run, and the record names the failed step."""
    bin_stub, home, log = _daily_env(tmp_path)
    _make_stub(
        bin_stub,
        "mise",
        f'printf "%s\\n" "$*" >> "{log}"\ncase "$*" in *{failed_task}*) echo "mise ERROR denied" >&2; exit 1 ;; esac\nexit 0',
    )
    proc = _run_daily(bin_stub, home, {})
    assert proc.returncode == 1
    lines = log.read_text(encoding="utf-8").splitlines()
    assert "run agentsview:maintenance --scheduled" in lines
    assert "run gh:login-check" in lines
    assert "run codex:remote-plugins-check --scheduled" in lines
    record = json.loads(
        (home / ".local/state/dotfiles-v2/maintenance/maintenance-daily.log.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()[-1]
    )
    assert record["outcome"] == "failed"
    assert record["errors"] == [
        {"code": "STEP_FAILED", "step": failed_task, "message": "mise ERROR denied"}
    ]


@pytest.mark.parametrize(
    ("scheduled", "apply"), [("true", "false"), ("false", "true"), ("true", "true")]
)
def test_maintenance_daily_dry_run_wins_over_the_apply_flags(
    tmp_path: Path, scheduled: str, apply: str
) -> None:
    """--dry-run overrides --scheduled and --apply, including the reaper's apply default."""
    bin_stub, home, log = _daily_env(tmp_path)
    proc = _run_daily(
        bin_stub,
        home,
        {
            "usage_scheduled": scheduled,
            "usage_apply": apply,
            "usage_dry_run": "true",
        },
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = log.read_text(encoding="utf-8").splitlines()
    assert "run host:prune" in lines
    assert "run host:harden-bins --scheduled --dry-run" in lines
    assert "run agentsview:maintenance" in lines
    assert [line for line in lines if "host:lock-reap" in line] == [
        "run host:lock-reap --check"
    ]
    assert "run codex:remote-plugins-check --dry-run" in lines
    assert not any("--apply" in line for line in lines), lines


def test_maintenance_runs_host_then_containers_sequentially(
    tmp_path: Path,
) -> None:
    """Scheduled checks run on the host first, then each running development guest."""
    bin_stub = tmp_path / "bin"
    bin_stub.mkdir()
    home = tmp_path / "home"
    (home / ".local/bin").mkdir(parents=True)
    # Place codex ONLY in ~/.local/bin (like pc's systemd unit without ~/.local/bin on PATH).
    _make_stub(home / ".local/bin", "codex", "exit 0")
    order_log = tmp_path / "order.log"

    _make_stub(bin_stub, "uname", "echo Darwin")
    _make_stub(bin_stub, "sysctl", "echo 0")
    _make_stub(
        bin_stub,
        "docker",
        'if [ -n "${DOCKER_HOST:-}" ]; then echo "ambient DOCKER_HOST leaked" >&2; exit 9; fi\n'
        'if [ "$1" = "--context" ] && [ "$2" = "desktop-linux" ]; then shift 2; fi\n'
        'if [ "$1" = "ps" ]; then\n'
        '  printf "proj-beta|ray-manaloto/beta\\npc-hub-caddy|\\ndotfiles-v2|\\n'
        "proj-alpha|ray-manaloto/alpha\\nproj-unlabelled|\\n"
        "proj-gamma-candidate-abc123|ray-manaloto/gamma\\n"
        'proj-delta-failed-123456789abc|ray-manaloto/delta\\n"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "exec" ]; then\n'
        f'  printf "docker:%s\\n" "$*" >> "{order_log}"\n'
        "  exit 0\n"
        "fi\n"
        'case "$*" in *State.Paused*) echo false ;; esac\n'
        "exit 0",
    )
    _make_stub(
        bin_stub,
        "python3",
        f'printf "host:%s timeout=%s\\n" "$*" "${{DOTFILES_CODEX_REMOTE_LIST_TIMEOUT_S:-}}" >> "{order_log}"\n'
        "exit 0",
    )

    base_env = {
        "HOME": str(home),
        "PATH": f"{bin_stub}:/usr/bin:/bin",
        "DOCKER_HOST": "ssh://should-be-cleared",
    }

    dry = subprocess.run(
        ["bash", str(MISE_TASKS_DIR / "codex" / "remote-plugins-check")],
        env={**base_env, "usage_dry_run": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "DRY-RUN: would run full remote Codex plugin check on mac" in dry.stdout
    assert "container dotfiles-v2" in dry.stdout
    assert "container proj-alpha" in dry.stdout
    assert "pc-hub-caddy" not in dry.stdout
    assert "proj-unlabelled" not in dry.stdout
    assert "candidate" not in dry.stdout and "failed" not in dry.stdout
    assert not order_log.exists()

    live = subprocess.run(
        ["bash", str(MISE_TASKS_DIR / "codex" / "remote-plugins-check")],
        env={**base_env, "usage_scheduled": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert live.returncode == 0, live.stdout + live.stderr
    entries = order_log.read_text(encoding="utf-8").splitlines()
    assert len(entries) == 4, entries
    assert entries[0].startswith("host:") and "--force-remote" in entries[0]
    assert "timeout=2400" in entries[0]
    assert [e.split()[3] for e in entries[1:]] == [
        "dotfiles-v2",
        "proj-alpha",
        "proj-beta",
    ], entries
    assert all(
        "DOTFILES_CODEX_REMOTE_LIST_TIMEOUT_S=2400" in e and "--force-remote" in e
        for e in entries[1:]
    ), entries

    # The daily full walk must reach the same running guests in the same order.
    order_log.unlink()
    installs = home / "installs"
    installs.mkdir()
    harden = ["bash", str(MISE_TASKS_DIR / "host/harden-bins")]
    harden_env = {**base_env, "usage_dir": str(installs), "usage_scheduled": "true"}
    preview = subprocess.run(
        harden,
        env={**harden_env, "usage_dry_run": "true"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "would run full binary hardening in container proj-alpha" in preview.stdout
    assert len(order_log.read_text().splitlines()) == 1  # host preview only
    order_log.unlink()
    subprocess.run(harden, env=harden_env, check=True)
    host, owners, *guests = order_log.read_text().splitlines()
    assert host.startswith("host:") and f"mise_binaries.py {installs} --full" in host
    assert owners.startswith("host:") and "mise_cache_owner.py --full " in owners
    assert guests == [
        "docker:exec -u dev -e MISE_AUTO_INSTALL=0 -e MISE_NOT_FOUND_AUTO_INSTALL=0 "
        f"{name} mise -E container,linux -C /home/dev run --skip-tools host:harden-bins --full"
        for name in ("dotfiles-v2", "proj-alpha", "proj-beta")
    ]
    # Without an installs folder there is nothing to harden, but the cache still has owners.
    order_log.unlink()
    alone = {**base_env, "usage_dir": str(home / "none"), "usage_full": "true"}
    subprocess.run(harden, env=alone, check=True)
    (owners,) = order_log.read_text().splitlines()
    assert "mise_cache_owner.py --full " in owners

    # F4: docker inspect daemon error mid-exec must fail closed, never SKIP.
    _make_stub(
        bin_stub,
        "docker",
        'if [ "$1" = "--context" ] && [ "$2" = "desktop-linux" ]; then shift 2; fi\n'
        'if [ "$1" = "ps" ]; then echo "dotfiles-v2|"; exit 0; fi\n'
        'if [ "$1" = "exec" ]; then exit 1; fi\n'
        'if [ "$1" = "inspect" ]; then echo "Cannot connect to the Docker daemon" >&2; exit 1; fi\n',
    )
    daemon_err = subprocess.run(
        ["bash", str(MISE_TASKS_DIR / "codex" / "remote-plugins-check")],
        env={**base_env, "usage_scheduled": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert daemon_err.returncode == 1
    assert "docker inspect failed" in daemon_err.stderr

    # F6: non-fleet macOS VM (sysctl 1 without vm-env.sh) skips --scheduled.
    _make_stub(bin_stub, "sysctl", "echo 1")
    non_fleet = subprocess.run(
        ["bash", str(MISE_TASKS_DIR / "codex" / "remote-plugins-check")],
        env={**base_env, "usage_scheduled": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert non_fleet.returncode == 0
    assert "not a fleet host: macos-other" in non_fleet.stdout


def test_mise_update_moves_the_machine_and_each_running_guest(tmp_path: Path) -> None:
    """The newest release goes to host:mise-install here and in our own running containers; a failure is reported."""
    bin_stub, home, _ = _daily_env(tmp_path)
    tasks = tmp_path / "config/tasks/host"
    tasks.mkdir(parents=True)
    shutil.copy(MISE_TASKS_DIR / "host" / "mise-update", tasks)
    shutil.copytree(MISE_TASKS_DIR.parent / "lib", tmp_path / "config/lib")
    log = tmp_path / "installs.log"
    (tasks / "mise-install").write_text(f'echo "${{GUEST:-machine}} $1" >> "{log}"\n')
    _make_stub(bin_stub, "mise", """echo '{'; echo '  "latest": "2026.12.20",'""")
    _make_stub(
        bin_stub,
        "docker",
        """[ "$1 $2" = "--context desktop-linux" ] && [ -z "${DOCKER_HOST:-}" ] || exit 9
shift 2
case "$1" in
ps) printf '%s\\n' 'dotfiles-v2|' 'pc-hub-caddy|' 'proj-a|x/a' 'proj-b|x/b' 'proj-none|' 'proj-a-candidate-1|x/a' ;;
exec) [ "$3" = dotfiles-v2 ] || exit 1; export GUEST="$3"; shift 3; exec "$@" ;;
inspect) case "$*" in *State.Paused*) echo false ;; *proj-b) echo running ;; *) echo exited ;; esac ;;
esac""",
    )

    def run(**env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(tasks / "mise-update")],
            env={
                "HOME": str(home),
                "PATH": f"{bin_stub}:/usr/bin:/bin",
                "DOCKER_HOST": "ssh://other-engine",
                **env,
            },
            capture_output=True,
            text=True,
            check=False,
        )

    assert run().returncode == 0
    assert not log.exists()  # a preview installs nothing
    proc = run(usage_apply="true")
    assert log.read_text().splitlines() == [
        "machine 2026.12.20",
        "dotfiles-v2 2026.12.20",
    ]
    # proj-a stopped meanwhile, which is no failure; proj-b still runs, so its failure counts.
    assert proc.returncode == 1
    assert "proj-b did not reach" in proc.stderr and "proj-a" not in proc.stderr
    log.unlink()
    _make_stub(bin_stub, "mise", """echo '{'; echo '  "latest": null'""")
    assert run(usage_apply="true").returncode == 1
    assert not log.exists()


def test_maintenance_daily_staggers_default_hour_on_vm_without_mise_env(
    tmp_path: Path,
) -> None:
    """F3: VM pitchfork runs without MISE_ENV=vm, so maintenance:daily itself must pick hour 5 on vm."""
    bin_stub, home, _ = _daily_env(tmp_path)
    args_log = tmp_path / "py_args.log"
    _make_stub(bin_stub, "sysctl", "echo 1")
    (home / ".config/dotfiles-v2").mkdir(parents=True)
    (home / ".config/dotfiles-v2/vm-env.sh").write_text("", encoding="utf-8")
    _make_stub(
        bin_stub,
        "python3",
        f'printf "%s\\n" "$*" >> "{args_log}"\nexit 0',
    )
    proc = _run_daily(bin_stub, home, {})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "--preferred-hour 5" in args_log.read_text(encoding="utf-8")


@pytest.mark.parametrize("task", ["host/harden-bins", "host/mise-update"])
@pytest.mark.parametrize(
    "case",
    [
        "thaws",
        "stays-frozen",
        "froze-in-between",
        "really-fails",
        "failed-during-a-freeze",
        "timed-out",
        "refused-on-stdout",
        "refused-yet-zero",
        "128-for-real",
        "refused-by-runc",
        "refused-twice",
    ],
)
def test_a_guest_frozen_for_a_moment_is_waited_for(
    tmp_path: Path, case: str, task: str
) -> None:
    """A lock-step sync freezes a guest for seconds: wait and run; report only one that stays frozen or fails."""
    bin_stub, home, _ = _daily_env(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    (state / "frozen").write_text({"thaws": "3", "stays-frozen": "9999"}.get(case, "0"))
    if case == "froze-in-between":
        (state / "fail-once").touch()
    # What Docker prints on stdout when a pause lands after it accepted the exec (#1831), as 29.10.2 writes it.
    exited_zero = f"Container {'9f' * 32} is paused, unpause the container before exec"
    refusal = {
        "refused-on-stdout": ("cannot exec in a paused state", 128),
        "refused-yet-zero": (exited_zero, 0),
        "refused-twice": (exited_zero, 0),
        "refused-by-runc": (
            "OCI runtime exec failed: exec failed: cannot exec in a paused container: unknown",
            128,
        ),
        "128-for-real": ("fatal: not a git repository", 128),
    }.get(case)
    if refusal:
        (state / "said-once").write_text(refusal[0] + "\r\n")
        (state / "said-rc").write_text(str(refusal[1]))
        if case == "refused-twice":
            (state / "again").touch()
    if case in ("really-fails", "failed-during-a-freeze", "timed-out"):
        (state / "fail").write_text("124" if case == "timed-out" else "1")
    if case in ("failed-during-a-freeze", "timed-out"):
        # A recorded pause is no proof that the exec was refused.
        (state / "paused-event").touch()
    _make_stub(bin_stub, "sleep", "exit 0")
    _make_stub(bin_stub, "python3", "exit 0")
    _make_stub(bin_stub, "mise", """echo '{'; echo '  "latest": "2026.12.20",'""")
    # A paused guest is listed only when asked for, as Docker does it.
    _make_stub(
        bin_stub,
        "docker",
        f"""S="{state}"
[ "$1 $2" = "--context desktop-linux" ] && shift 2
case "$1" in
ps) echo 'dotfiles-v2|'; [[ "$*" != *status=paused* ]] || echo 'proj-a|x/a' ;;
inspect)
  if [[ "$*" == *Paused* && "$*" == *proj-a* && $(<"$S/frozen") -gt 0 ]]; then
    echo $(($(<"$S/frozen") - 1)) >"$S/frozen"; echo true
  elif [[ "$*" == *Paused* ]]; then echo false
  else echo true; fi ;;
events) [[ "$*" != *container=proj-a* || ! -e "$S/paused-event" ]] || echo proj-a ;;
exec)
  name=dotfiles-v2; [[ "$*" != *proj-a* ]] || name=proj-a
  cat >/dev/null
  echo "$name" >>"$S/exec.log"
  [ "$name" = proj-a ] || exit 0
  if [ -e "$S/fail-once" ]; then
    rm "$S/fail-once"
    echo "Error response from daemon: Container proj-a is paused, unpause the container before exec" >&2
    exit 1
  fi
  if [ -e "$S/said-once" ]; then
    cat "$S/said-once"; [ -e "$S/again" ] || rm "$S/said-once"; exit "$(<"$S/said-rc")"
  fi
  [ ! -e "$S/fail" ] || {{ echo "the check says no" >&2; exit "$(<"$S/fail")"; }} ;;
esac
""",
    )
    tasks = tmp_path / "host"
    tasks.mkdir()
    script = MISE_TASKS_DIR / task
    env = {"HOME": str(home), "PATH": f"{bin_stub}:/usr/bin:/bin"}
    if task == "host/mise-update":
        # beside the real library, but with an install script that does nothing
        script = tmp_path / "config/tasks/host/mise-update"
        script.parent.mkdir(parents=True)
        shutil.copy(MISE_TASKS_DIR / "host/mise-update", script)
        shutil.copytree(MISE_TASKS_DIR.parent / "lib", tmp_path / "config/lib")
        (script.parent / "mise-install").write_text("true\n")
        env["usage_apply"] = "true"
    else:
        (home / "installs").mkdir()
        env.update(usage_dir=str(home / "installs"), usage_scheduled="true")
    env["MAINTENANCE_THAW_SECONDS"] = "1" if case == "stays-frozen" else "120"

    proc = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, check=False
    )

    ran = (state / "exec.log").read_text().split()
    wanted = {
        "thaws": 1,
        "stays-frozen": 0,
        "froze-in-between": 2,
        "refused-on-stdout": 2,
        "refused-yet-zero": 2,
        "refused-by-runc": 2,
        "refused-twice": 2,
    }
    said = proc.stdout + proc.stderr
    assert ran.count("proj-a") == wanted.get(case, 1), said
    assert ran.count("dotfiles-v2") == 1, said
    good = ("thaws", "froze-in-between", "refused-on-stdout", "refused-yet-zero")
    good += ("refused-by-runc",)
    assert proc.returncode == (case not in good), said
    assert ("proj-a is still paused" in proc.stderr) == (case == "stays-frozen"), said
    # What the command itself reports on stderr still comes through.
    told = ("really-fails", "failed-during-a-freeze", "timed-out")
    assert ("the check says no" in proc.stderr) == (case in told), said


@pytest.mark.parametrize("task", ["host/harden-bins", "host/mise-update"])
@pytest.mark.parametrize(
    ("words", "removed"),
    [
        ("error: no such object: dotfiles-v2", True),
        ("Error: No such object: dotfiles-v2", True),
        ("Cannot connect to the Docker daemon", False),
        # 29.10.2 with its socket gone: "no such" of something else is no removed guest.
        (
            "failed to connect to the docker API: dial unix: no such file or directory",
            False,
        ),
    ],
)
def test_a_guest_whose_state_cannot_be_read_gets_no_step(
    tmp_path: Path, task: str, words: str, removed: bool
) -> None:
    """A removed guest is a SKIP (#1849); any other unreadable state fails and shows what Docker said."""
    bin_stub, home, _ = _daily_env(tmp_path)
    ran = tmp_path / "exec.log"
    _make_stub(bin_stub, "python3", "exit 0")
    _make_stub(bin_stub, "mise", """echo '{'; echo '  "latest": "2026.12.20",'""")
    _make_stub(
        bin_stub,
        "docker",
        f"""[ "$1 $2" = "--context desktop-linux" ] && shift 2
case "$1" in
ps) echo 'dotfiles-v2|' ;;
inspect) echo; echo '{words}' >&2; exit 1 ;;
exec) echo x >>"{ran}" ;;
esac""",
    )
    tasks = tmp_path / "config/tasks/host"
    tasks.mkdir(parents=True)
    shutil.copy(MISE_TASKS_DIR / task, tasks)
    shutil.copytree(MISE_TASKS_DIR.parent / "lib", tmp_path / "config/lib")
    (tasks / "mise-install").write_text("true\n")
    (home / "installs").mkdir()
    env = {"HOME": str(home), "PATH": f"{bin_stub}:/usr/bin:/bin"}
    env.update(usage_apply="true", usage_dir=str(home / "installs"))
    env["usage_scheduled"] = "true"

    proc = subprocess.run(
        ["bash", str(tasks / task.removeprefix("host/"))],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    said = proc.stdout + proc.stderr
    assert not ran.exists(), said
    assert proc.returncode == (not removed), said
    assert words in proc.stderr and ("SKIP:" in proc.stdout) == removed, said


def test_the_wait_for_a_frozen_guest_ends_by_the_clock(tmp_path: Path) -> None:
    """A slow `docker inspect` must not stretch the wait (#1831): it used to count polls."""
    calls = tmp_path / "calls"
    library = MISE_TASKS_DIR.parent / "lib/maintenance-containers.sh"
    script = f"""set -euo pipefail
source "{library}"
guest_docker() {{ echo x >>"{calls}"; /bin/sleep 1; echo true; }}
sleep() {{ :; }}
MAINTENANCE_THAW_SECONDS=2 wait_for_thaw proj-a
"""

    proc = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=False, timeout=60
    )

    assert proc.returncode == 1
    assert "proj-a is still paused after 2 seconds" in proc.stderr
    assert len(calls.read_text().split()) <= 4
