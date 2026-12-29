"""project-harness-overrides: a project's harness config must agree with the global baseline.

Owner ruling 2026-12-02: project-level overrides "must fail if the configuration is not correct".
Each test builds a fixture project in tmp_path; fake credentials are concatenated pieces so
betterleaks stays quiet.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mise_config_files import global_config

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "unix/home/.config/mise/lib/project_harness_overrides.py"


def _load():
    spec = importlib.util.spec_from_file_location("project_harness_overrides", LIB)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


phc = _load()


def _project(tmp_path: Path, files: dict[str, str | dict]) -> Path:
    for rel, body in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            body if isinstance(body, str) else json.dumps(body), encoding="utf-8"
        )
    return tmp_path


def _run(root: Path) -> list[str]:
    findings, _, _ = phc.check_project(root)
    return findings


def _has(findings: list[str], *parts: str) -> bool:
    return any(all(part in line for part in parts) for line in findings)


def test_clean_project_passes_and_empty_project_is_a_noop(tmp_path: Path) -> None:
    assert _run(tmp_path) == []
    good = _project(
        tmp_path,
        {
            ".claude/settings.json": {
                "permissions": {"allow": ["Bash(ls -l)"], "deny": ["Bash(rm -rf *)"]},
                "enabledPlugins": {
                    "skills@ray-manaloto-skills": True,
                    "unlisted-project-plugin": True,
                },
            },
            ".mcp.json": {"mcpServers": {"disabled-one": {"disabled": True}}},
            ".codex/config.toml": 'model = "x"\n[mcp_servers.off]\nenabled = false\n',
            "opencode.jsonc": '{\n // comment\n "plugins": ["graphify-opencode"],\n}\n',
        },
    )
    assert _run(good) == []


@pytest.mark.parametrize(
    ("files", "needle"),
    [
        ({".claude/settings.json": "{not json"}, ("parse", ".claude/settings.json")),
        ({".claude/settings.json": "[]"}, ("parse", "JSON object")),
        ({".codex/config.toml": "model = = 1"}, ("parse", ".codex/config.toml")),
        (
            {".claude/settings.json": {"enabledPlugins": []}},
            ("parse", "enabledPlugins"),
        ),
        ({".mcp.json": {"mcpServers": {"context7": {}}}}, ("mcp", "context7", "cli")),
        (
            {".mcp.json": {"mcpServers": {"claude-flow": {}}}},
            ("mcp", "claude-flow", "deny"),
        ),
        (
            {".mcp.json": {"mcpServers": {"brand-new": {}}}},
            ("mcp", "name withheld", "unlisted"),
        ),
        (
            {".claude/settings.json": {"enabledMcpjsonServers": ["github"]}},
            ("mcp", "github"),
        ),
        (
            {
                ".claude/settings.json": {
                    "enabledPlugins": {"context7@context7-marketplace": True}
                }
            },
            ("plugin", "context7@context7-marketplace"),
        ),
        (
            {
                ".claude/settings.json": {
                    "enabledPlugins": {"skills@ray-manaloto-skills": False}
                }
            },
            ("plugin", "required by the global manifest"),
        ),
        (
            {".codex/config.toml": '[plugins."egm@egm"]\nenabled = false\n'},
            ("plugin", "egm@egm", "required"),
        ),
        (
            {".codex/config.toml": '[mcp_servers.exa]\ncommand = "x"\n'},
            ("mcp", "exa", "skill"),
        ),
        (
            {".claude/settings.json": {"disableAllHooks": True}},
            ("safety", "disableAllHooks"),
        ),
        (
            {".claude/settings.json": {"disableClaudeAiConnectors": False}},
            ("safety", "disableClaudeAiConnectors"),
        ),
        (
            {".claude/settings.json": {"permissions": {"allow": ["Bash(fnox get *)"]}}},
            ("safety", "Bash(fnox get *)"),
        ),
        (
            {".claude/settings.json": {"autoUpdatesChannel": "stable"}},
            ("pin", "autoUpdatesChannel"),
        ),
        (
            {".claude/settings.json": {"env": {"DISABLE_AUTOUPDATER": "1"}}},
            ("pin", "DISABLE_AUTOUPDATER"),
        ),
        (
            {
                ".claude/settings.json": {
                    "extraKnownMarketplaces": {
                        "m": {"source": {"source": "github", "ref": "v1"}}
                    }
                }
            },
            ("pin", "marketplace <key>"),
        ),
        (
            {".codex/config.toml": '[marketplaces.m]\nsource = "o/r"\nref = "abc"\n'},
            ("pin", "marketplace <key>"),
        ),
        (
            {
                ".codex/config.toml": '[marketplaces.m]\nsource = "o/r@'
                + "a1" * 20
                + '"\n'
            },
            ("pin", "marketplace <key>"),
        ),
        (
            {"opencode.json": {"plugins": ["opencode-foo@1.2.0"]}},
            ("pin", "opencode-foo"),
        ),
        ({"opencode.json": {"update": "disable"}}, ("pin", "OpenCode")),
        (
            {"opencode.json": {"mcp": {"servers": {"github": {}}}}},
            ("mcp", "github"),
        ),
        (
            {
                ".codex/config.toml": "[desktop]\nexternal-agent-import-sync-enabled = true\n"
            },
            ("safety", "import sync"),
        ),
        (
            {".gemini/config/mcp_config.json": {"mcpServers": {"firecrawl": {}}}},
            ("mcp", "agy server 'firecrawl'"),
        ),
        ({".agents/plugins.json": "7"}, ("parse", "array or object")),
    ],
)
def test_incorrect_project_config_fails(
    tmp_path: Path, files: dict, needle: tuple
) -> None:
    findings = _run(_project(tmp_path, files))
    assert findings, "bad fixture must produce a finding"
    assert _has(findings, *needle), findings


def test_opencode_mcp_timeout_is_not_a_server(tmp_path: Path) -> None:
    mcp = {"timeout": {"startup": 1, "catalog": 2, "execution": 3}, "servers": {}}
    assert not _run(_project(tmp_path, {"opencode.json": {"mcp": mcp}}))
    mcp["servers"] = {"timeout": {}}
    assert _has(_run(_project(tmp_path, {"opencode.json": {"mcp": mcp}})), "unlisted")
    for bad in ({"startup": True}, {"execution": 0}, {"catalog": 2**53}, {"url": "x"}):
        root = _project(tmp_path, {"opencode.json": {"mcp": {"timeout": bad}}})
        assert _has(_run(root), "parse", "mcp.timeout")


def test_secrets_fail_without_echoing_the_value(tmp_path: Path) -> None:
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
    literal = "hunter2-" + "not-a-real-one"
    root = _project(
        tmp_path,
        {
            ".mcp.json": {
                "mcpServers": {
                    "exa": {"env": {"EXA_API_KEY": literal}},
                    "github": {"headers": {"Authorization": "Bearer " + token}},
                }
            },
            ".codex/config.toml": '[mcp_servers.x.env]\nMY_TOKEN = "' + literal + '"\n',
        },
    )
    findings = [f for f in _run(root) if "secret" in f]
    assert len(findings) == 3, findings
    assert not any(token in f or literal in f for f in findings)


def test_env_references_and_helpers_are_not_secrets(tmp_path: Path) -> None:
    root = _project(
        tmp_path,
        {
            ".claude/settings.json": {
                "apiKeyHelper": "~/bin/helper",
                "env": {
                    "GITHUB_TOKEN": "${GITHUB_TOKEN}",
                    "X_API_KEY": "fnox-placeholder-exa",
                },
            },
            ".codex/config.toml": '[mcp_servers.ok]\nenabled = false\nbearer_token_env_var = "TOKEN_VAR"\n',
        },
    )
    assert _run(root) == []


def test_local_settings_secrets_only_count_when_git_tracks_the_file(
    tmp_path: Path,
) -> None:
    body = {"env": {"X_API_KEY": "hunter2-" + "not-a-real-one"}}
    root = _project(tmp_path, {".claude/settings.local.json": body})
    assert _run(root) == [], "an untracked local file is the user's own"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        ["git", "-C", str(root), "add", ".claude/settings.local.json"], check=True
    )
    assert _has(_run(root), "secret", "settings.local.json")


def test_local_settings_enforce_policy_like_the_shared_file(tmp_path: Path) -> None:
    root = _project(
        tmp_path, {".claude/settings.local.json": {"disableAllHooks": True}}
    )
    assert _has(_run(root), "safety", ".claude/settings.local.json")


def test_unreadable_baseline_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path, {".mcp.json": {"mcpServers": {}}})
    monkeypatch.setattr(phc, "POLICY_PATH", tmp_path / "missing.json")
    assert _has(_run(root), "cannot read the dotfiles-v2 baseline")


def test_main_exit_codes_and_report_has_no_trace(tmp_path: Path) -> None:
    bad = _project(
        tmp_path / "bad", {".claude/settings.json": {"disableAllHooks": True}}
    )
    good = _project(tmp_path / "good", {".claude/settings.json": {"model": "opus"}})
    run = lambda root: subprocess.run(  # noqa: E731
        [sys.executable, "-I", "-B", str(LIB), "--root", str(root)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run(bad).returncode == 1 and "disableAllHooks" in run(bad).stderr
    assert run(good).returncode == 0


def test_global_doctor_check_and_hk_step_are_wired() -> None:
    config = global_config(ROOT / "unix/home/.config/mise")
    check = config["doctor"]["checks"]["project-harness-overrides"]
    assert 'mise -C "$HOME" which python' in check["run"]
    assert "project_harness_overrides.py" in check["run"]
    assert int(check["timeout"].rstrip("s")) >= 30
    pkl = (ROOT / "hk.pkl").read_text()
    assert '["project-harness-overrides"] = new Step' in pkl
    assert (
        '["project-harness-overrides"] = fastSteps["project-harness-overrides"]' in pkl
    )


def test_dotfiles_v2_own_project_files_pass() -> None:
    assert _run(ROOT) == []


@pytest.mark.skipif(shutil.which("mise") is None, reason="mise is not installed")
def test_mise_doctor_project_runs_the_global_check_in_a_foreign_project(
    tmp_path: Path,
) -> None:
    """End to end: the global config (not the project's mise.toml) supplies the check."""
    home = tmp_path / "home"
    home.mkdir()
    managed_version = global_config(ROOT / "unix/home/.config/mise")["tools"]["python"]
    managed_bin = tmp_path / "data/installs/python" / managed_version / "bin"
    managed_bin.mkdir(parents=True)
    (managed_bin / "python").symlink_to(sys.executable)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "MISE_CONFIG_DIR": str(ROOT / "unix/home/.config/mise"),
        "MISE_TRUSTED_CONFIG_PATHS": f"{tmp_path}:{ROOT}",
        "MISE_AUTO_INSTALL": "0",
        "MISE_NOT_FOUND_AUTO_INSTALL": "0",
        "MISE_YES": "1",
        "MISE_DATA_DIR": str(tmp_path / "data"),
        "MISE_CACHE_DIR": str(tmp_path / "cache"),
        "MISE_STATE_DIR": str(tmp_path / "state"),
    }

    def verdict(name: str, files: dict, remote: str | None = None) -> str:
        project = _project(tmp_path / name, {"mise.toml": "[settings]\n", **files})
        if remote:
            _with_remote(project, remote)
        result = subprocess.run(
            ["mise", "doctor", "project", "-J"],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        report = json.loads(result.stdout)
        checks = {c["name"]: c["status"] for c in report["checks"]}
        assert "project-harness-overrides" in checks, result.stdout[:500]
        return checks["project-harness-overrides"]

    assert (
        verdict("bad", {".claude/settings.json": {"disableAllHooks": True}}) == "fail"
    )
    assert verdict("good", {".codex/config.toml": "[plugins]\n"}) == "pass"
    unlisted = {".mcp.json": {"mcpServers": {"brand-new": {}}}}
    assert verdict("owned", unlisted) == "fail"
    assert verdict("clone", unlisted, "https://github.com/someone-else/repo") == "pass"


@pytest.mark.parametrize(
    ("files", "needle"),
    [
        ({".mcp.json": '{"mcpServers": null}'}, None),
        ({".codex/config.toml": "[plugins]\n"}, None),
        (
            {"opencode.json": '{"mcp": null, "plugin": [null, 7, ["x@1.2.3"]]}'},
            ("pin", "'x'"),
        ),
        ({"opencode.json": {"mcp": {"evil": {"type": "local"}}}}, ("mcp", "unlisted")),
        ({"opencode.json": {"mcp": {"off": {"enabled": False}}}}, None),
        (
            {
                ".mcp.json": {
                    "mcpServers": {
                        "x": {"url": "https://h/mcp?api_key=" + "abcd1234" * 2}
                    }
                }
            },
            ("secret", "mcpServers.<key>.url"),
        ),
        (
            {".mcp.json": {"mcpServers": {"x": {"env": {"PASSWORD": "hunt" + "er2"}}}}},
            ("secret", "env.<key>"),
        ),
        (
            {
                ".mcp.json": {
                    "mcpServers": {"x": {"args": ["--token", "abcdefgh" + "ijklmnop"]}}
                }
            },
            ("secret", "args[1]"),
        ),
        (
            {".claude/settings.json": {"enableAllProjectMcpServers": True}},
            ("mcp", "enableAll"),
        ),
        (
            {".claude/settings.json": {"permissions": {"allow": ["Bash(*)"]}}},
            ("safety", "Bash(*)"),
        ),
    ],
)
def test_review_round_one_regressions(
    tmp_path: Path, files: dict, needle: tuple | None
) -> None:
    findings = _run(_project(tmp_path, files))
    if needle is None:
        assert not any(
            "unexpected structure" in f or "Traceback" in f for f in findings
        ), findings
    else:
        assert _has(findings, *needle), findings


def test_jsonc_trailing_comma_inside_string_is_preserved() -> None:
    parsed = json.loads(phc.strip_jsonc('{"a": "x,}", /* c */ "b": [1,],}'))
    assert parsed == {"a": "x,}", "b": [1]}


def test_symlink_leaving_the_project_fails(tmp_path: Path) -> None:
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    root = tmp_path / "proj"
    (root / ".claude").mkdir(parents=True)
    (root / ".claude/settings.json").symlink_to(outside)
    assert _has(_run(root), "safety", "symlink")


def test_home_directory_is_not_treated_as_a_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path, {".claude/settings.json": {"disableAllHooks": True}})
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert phc.main([]) == 0


def test_secret_key_rule_matches_credential_names_not_words_containing_them(
    tmp_path: Path,
) -> None:
    root = _project(
        tmp_path,
        {
            ".mcp.json": {
                "mcpServers": {
                    "openwiki": {
                        "args": [
                            "--auth-token-from",
                            "keychain",
                            "--tokenizer",
                            "bert-base-uncased",
                        ],
                        "env": {
                            "TOKENIZER": "bert-base-uncased",
                            "SECRET_NAME": "my-secret-name",
                        },
                    }
                }
            }
        },
    )
    assert not any("secret" in f for f in _run(root))


@pytest.mark.parametrize(
    "rule",
    [
        "Bash(claude plugin install:*)",
        "Bash(claude plugin *)",
        "Bash(claude  mcp add *)",
        "Bash(claude mcp add *)",
        "Bash(gh api repos/* --verbose)",
    ],
)
def test_allow_rules_that_cover_a_gated_rule_fail(tmp_path: Path, rule: str) -> None:
    root = _project(
        tmp_path, {".claude/settings.json": {"permissions": {"allow": [rule]}}}
    )
    assert _has(_run(root), "safety", "loosens")


def test_pathological_nesting_is_a_finding_not_a_traceback(tmp_path: Path) -> None:
    root = _project(tmp_path, {".mcp.json": "[" * 5000 + "]" * 5000})
    assert _has(_run(root), "parse", ".mcp.json")


def test_per_user_local_settings_may_widen_allow_rules(tmp_path: Path) -> None:
    local = {
        "enableAllProjectMcpServers": True,
        "permissions": {"allow": ["Bash(claude plugin *)"]},
    }
    root = _project(tmp_path, {".claude/settings.local.json": local})
    assert _run(root) == []
    shared = _project(tmp_path / "s", {".claude/settings.json": local})
    assert _has(_run(shared), "safety", "loosens") and _has(
        _run(shared), "mcp", "enableAll"
    )


def test_secret_name_variants_and_authorization_schemes(tmp_path: Path) -> None:
    secret = "abcd1234" + "efgh"
    names = [
        "AWS_SECRET_ACCESS_KEY",
        "SECRET_KEY",
        "ACCESS_KEY",
        "DB_PASS",
        "API_KEY_VALUE",
    ]
    env = {name: secret for name in names}
    env["Authorization"] = "Basic " + "dXNlcjpwYXNz"
    root = _project(tmp_path, {".mcp.json": {"mcpServers": {"x": {"env": env}}}})
    flagged = [f for f in _run(root) if "secret" in f]
    assert len(flagged) == len(env), flagged


def test_narrow_allow_under_a_gated_glob_fails(tmp_path: Path) -> None:
    rule = "Bash(claude plugin install " + "foo)"
    root = _project(
        tmp_path, {".claude/settings.json": {"permissions": {"allow": [rule]}}}
    )
    assert _has(_run(root), "safety", "loosens")


def test_read_only_allow_and_env_substitution_are_not_findings(
    tmp_path: Path,
) -> None:
    root = _project(
        tmp_path,
        {
            ".claude/settings.json": {
                "permissions": {"allow": ["Bash(git status)", "Bash(ls -l)"]}
            },
            "opencode.json": {
                "provider": {
                    "x": {
                        "options": {
                            "headers": {"Authorization": "Bearer {env:MY_TOKEN}"}
                        }
                    }
                }
            },
            ".mcp.json": {
                "mcpServers": {
                    "openwiki": {
                        "env": {"BYPASS": "some-host.local", "MAX_TOKENS": "123456789"}
                    }
                }
            },
        },
    )
    assert _run(root) == []


def test_inline_flag_credentials_and_value_free_diagnostics(tmp_path: Path) -> None:
    secret = "s3cr3t" + "valuexyz"
    root = _project(
        tmp_path,
        {
            ".mcp.json": {"mcpServers": {"openwiki": {"args": [f"--token={secret}"]}}},
            ".claude/settings.json": {"autoUpdatesChannel": secret},
            "opencode.json": {"plugin": [f"pkg@{secret}"]},
        },
    )
    findings = _run(root)
    assert any("secret" in f for f in findings)
    assert any("autoUpdatesChannel" in f for f in findings)
    assert any("version-pinned" in f for f in findings)
    assert not any(secret in f for f in findings)


def test_wrong_typed_falsy_containers_are_parse_findings(tmp_path: Path) -> None:
    root = _project(
        tmp_path,
        {
            ".codex/config.toml": "mcp_servers = false\nplugins = []\nmarketplaces = ''\n",
            ".mcp.json": {"mcpServers": []},
        },
    )
    findings = _run(root)
    assert sum("parse" in f for f in findings) >= 4


def test_round5_credential_shaped_names_and_env_args_stay_out_of_output(
    tmp_path: Path,
) -> None:
    userinfo = "SEKRET" + "pass99"
    token = "ghp_" + "abcdefghijklmnopqrstuvwx1234"
    hunter = "hunter2" + "hunter2"
    root = _project(
        tmp_path,
        {
            "opencode.json": {
                "plugin": [f"https://user:{userinfo}@host/pkg", f"{token}@x"]
            },
            ".claude/settings.json": {"enabledMcpjsonServers": [token]},
            ".mcp.json": {
                "mcpServers": {"openwiki": {"args": ["-e", f"API_TOKEN={hunter}"]}}
            },
        },
    )
    findings = _run(root)
    joined = "\n".join(findings)
    for leaked in (userinfo, token, hunter):
        assert leaked not in joined
    assert any("secret" in f and "mcp.json" in f for f in findings)
    assert any("opencode.json" in f for f in findings)


def test_round6_names_paths_and_header_args_never_leak(tmp_path: Path) -> None:
    token = "ghp_" + "abcdefghijklmnopqrstuvwx1234"
    key = "abcdefgh" + "12345678"
    root = _project(
        tmp_path,
        {
            ".mcp.json": {
                "mcpServers": {
                    token: "x",
                    "ok": {
                        "headers": {token: token},
                        "args": ["--header", f"X-Api-Key: {key}"],
                    },
                }
            },
            ".claude/settings.json": {"extraKnownMarketplaces": {token: "s"}},
        },
    )
    findings = _run(root)
    joined = "\n".join(findings)
    assert token not in joined
    assert key not in joined
    assert any("secret" in f and "args" in f for f in findings)


def test_secret_diagnostic_withholds_opaque_key(tmp_path: Path) -> None:
    opaque = "opaque-" + "identifier"
    findings = _run(
        _project(
            tmp_path,
            {
                ".claude/settings.json": {
                    opaque: {"password": "test" + "value"},
                    "extraKnownMarketplaces": {opaque: 3},
                },
                ".mcp.json": {"mcpServers": {opaque: {"enabled": 3}}},
                "opencode.json": {"mcp": {opaque: {}, "servers": {opaque: {}}}},
            },
        )
    )
    assert _has(findings, "secret", "<key>")
    assert all(opaque not in finding for finding in findings)


@pytest.mark.parametrize("source", ['{"n":1/* gap */2}', "{} /* unfinished"])
def test_invalid_jsonc_is_reported(tmp_path: Path, source: str) -> None:
    assert _has(
        _run(_project(tmp_path, {"opencode.jsonc": source})), "parse", "opencode.jsonc"
    )


# ------------------------------------------------------------------ owner scope

OWNED_URLS = [
    "https://github.com/ray-manaloto/dotfiles-v2.git",
    "git@github.com:ray-manaloto/dotfiles-v2.git",
    "ssh://git@github.com:22/Ray-Manaloto/dotfiles-v2",
    "https://user@github.com/ray-manaloto/x/",
]
FOREIGN_URLS = [
    "https://github.com/someone-else/repo.git",
    "git@github.com:someone-else/repo.git",
    "ssh://git@ssh.github.com:443/someone-else/repo",
]


def _with_remote(root: Path, *urls: str) -> Path:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for i, url in enumerate(urls):
        name = "origin" if i == 0 else f"extra{i}"
        subprocess.run(["git", "-C", str(root), "remote", "add", name, url], check=True)
    return root


def _scoped(tmp_path: Path, urls: tuple[str, ...], server: str):
    root = _project(tmp_path, {".mcp.json": {"mcpServers": {server: {}}}})
    _with_remote(root, *urls)
    findings, _, warnings = phc.check_project(root)
    return findings, warnings


@pytest.mark.parametrize("url", [None, *OWNED_URLS])
def test_owned_checkouts_fail_on_unlisted_and_denied_servers(
    tmp_path: Path, url: str | None
) -> None:
    for server in ("brand-new", "claude-flow"):
        findings, warnings = _scoped(tmp_path / server, (url,) if url else (), server)
        assert _has(findings, "mcp", "unlisted" if server == "brand-new" else server), (
            url
        )
        assert warnings == []


@pytest.mark.parametrize("url", FOREIGN_URLS)
def test_foreign_checkouts_warn_but_do_not_fail(tmp_path: Path, url: str) -> None:
    findings, warnings = _scoped(tmp_path / "u", (url,), "brand-new")
    assert findings == []
    assert _has(warnings, "mcp", "unlisted", "another owner")
    findings, warnings = _scoped(tmp_path / "d", (url,), "claude-flow")
    assert findings == []
    assert _has(warnings, "claude-flow", "deny", "denies this server")


def test_unlisted_server_names_are_withheld_from_warnings(tmp_path: Path) -> None:
    secret = "opaque" + "-" + "credential-value"
    findings, warnings = _scoped(tmp_path, (FOREIGN_URLS[0],), secret)
    assert findings == []
    assert warnings and secret not in "\n".join(warnings)


@pytest.mark.parametrize("server", ["context7", "exa"])
def test_foreign_checkouts_still_fail_cli_and_skill_decisions(
    tmp_path: Path, server: str
) -> None:
    root = _project(tmp_path, {".codex/config.toml": f"[mcp_servers.{server}]\n"})
    _with_remote(root, FOREIGN_URLS[0])
    findings, _, warnings = phc.check_project(root)
    assert _has(findings, "mcp", server) and warnings == []


@pytest.mark.parametrize(
    "files",
    [
        {".claude/settings.json": {"disableAllHooks": True}},
        {".codex/config.toml": 'mcp_servers = { a = "scalar" }\n'},
        {".gemini/config/mcp_config.json": {"mcpServers": {"a": "scalar"}}},
        {"opencode.json": {"mcp": {"a": ["list"]}}},
    ],
)
def test_foreign_checkouts_still_fail_every_non_policy_rule(
    tmp_path: Path, files: dict
) -> None:
    root = _project(tmp_path, files)
    _with_remote(root, FOREIGN_URLS[0])
    findings, _, _ = phc.check_project(root)
    assert findings


@pytest.mark.parametrize(
    "urls",
    [
        (
            FOREIGN_URLS[0],
            OWNED_URLS[0],
        ),  # a fork as origin, the owner's repo as upstream
        ("https://gitlab.com/someone-else/repo.git",),  # untrusted host
        ("https://github.com.evil.example/someone-else/repo",),  # lookalike host
        ("https://github.com/someone%2Delse/repo",),  # encoded owner
        ("ftp://github.com/someone-else/repo",),  # unsupported scheme
        ("not a url",),
    ],
)
def test_ambiguous_remote_evidence_stays_strict(
    tmp_path: Path, urls: tuple[str, ...]
) -> None:
    findings, warnings = _scoped(tmp_path, urls, "brand-new")
    assert _has(findings, "mcp") and warnings == []


def test_push_url_and_subdirectory_checkouts_stay_strict(tmp_path: Path) -> None:
    root = _project(tmp_path, {".mcp.json": {"mcpServers": {"brand-new": {}}}})
    _with_remote(root, FOREIGN_URLS[0])
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "remote",
            "set-url",
            "--push",
            "origin",
            OWNED_URLS[0],
        ],
        check=True,
    )
    assert _has(_run(root), "mcp")
    nested = _project(
        tmp_path / "ancestor" / "child", {".mcp.json": {"mcpServers": {"x": {}}}}
    )
    _with_remote(tmp_path / "ancestor", FOREIGN_URLS[0])
    assert _has(_run(nested), "mcp"), "a directory that is not the git root is strict"


def test_owner_list_is_configurable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(phc.OWNERS_ENV, "Someone-Else, other")
    findings, warnings = _scoped(tmp_path / "a", (FOREIGN_URLS[1],), "brand-new")
    assert _has(findings, "mcp") and warnings == []
    findings, warnings = _scoped(tmp_path / "b", (OWNED_URLS[0],), "brand-new")
    assert findings == [] and _has(warnings, "mcp")


@pytest.mark.parametrize("value", ["", " ", ",", " , ,", "bad owner", "a/b"])
def test_invalid_owner_list_fails_closed_without_echoing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(phc.OWNERS_ENV, value)
    findings, warnings = _scoped(tmp_path, (FOREIGN_URLS[0],), "brand-new")
    assert _has(findings, phc.OWNERS_ENV) and _has(findings, "mcp")
    assert warnings == []
    if value.strip(" ,"):
        assert value not in "\n".join(findings)


def test_failed_git_lookup_stays_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path, {".mcp.json": {"mcpServers": {"brand-new": {}}}})
    _with_remote(root, FOREIGN_URLS[0])
    monkeypatch.setattr(phc, "_git_lines", lambda *a, **k: None)
    assert phc.is_owned(root) is True


def test_remote_owner_parsing() -> None:
    assert phc.remote_owner("https://github.com/o/r.git") == "o"
    assert phc.remote_owner("git@github.com:O/r") == "o"
    assert phc.remote_owner("ssh://git@github.com:22/o/r/") == "o"
    assert phc.remote_owner("git+ssh://git@github.com/o/r.git") == "o"
    for bad in ("not a url", "https://gitlab.com/o/r", "https://github.com/a%2Fb/r"):
        assert phc.remote_owner(bad) is None


def test_main_prints_warnings_exits_zero_and_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _project(tmp_path, {".mcp.json": {"mcpServers": {"brand-new": {}}}})
    _with_remote(root, FOREIGN_URLS[0])
    assert phc.main(["--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "WARN project-harness" in out
    assert "have warnings above" in out and "agree with" not in out


@pytest.mark.parametrize(
    "files",
    [
        {".codex/config.toml": '[mcp_servers.a]\nenabled = "false"\n'},
        {".mcp.json": {"mcpServers": {"a": {"disabled": "true"}}}},
        {
            "opencode.json": {
                "mcp": {"a": {"type": "local"}, "servers": {"a": {"enabled": False}}}
            }
        },
    ],
)
def test_wrong_typed_flags_and_shadowed_servers_fail_even_in_clones(
    tmp_path: Path, files: dict
) -> None:
    root = _project(tmp_path, files)
    _with_remote(root, FOREIGN_URLS[0])
    findings, _, _ = phc.check_project(root)
    assert _has(findings, "parse")


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com:99999/someone-else/repo",
        "https://github.com/someone-else/..",
        "https://github.com/someone-else/re po",
    ],
)
def test_malformed_github_urls_are_not_foreign_evidence(url: str) -> None:
    assert phc.remote_owner(url) is None


def test_stored_url_lookup_failure_stays_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path, {".mcp.json": {"mcpServers": {"brand-new": {}}}})
    _with_remote(root, FOREIGN_URLS[0])
    real = phc._git_lines

    def flaky(root: Path, *args: str, **kw):
        return None if args and args[0] == "config" else real(root, *args, **kw)

    monkeypatch.setattr(phc, "_git_lines", flaky)
    assert phc.is_owned(root) is True


def test_owner_list_with_an_empty_entry_is_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(phc.OWNERS_ENV, "a,,b")
    assert phc.owned_owners() is None


def test_every_effective_remote_url_counts_as_evidence(tmp_path: Path) -> None:
    root = _project(tmp_path, {".mcp.json": {"mcpServers": {"brand-new": {}}}})
    _with_remote(root, FOREIGN_URLS[0])
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "remote",
            "set-url",
            "--add",
            "origin",
            FOREIGN_URLS[1],
        ],
        check=True,
    )
    assert phc.is_owned(root) is False
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "config",
            "url." + OWNED_URLS[1] + ".insteadOf",
            FOREIGN_URLS[1],
        ],
        check=True,
    )
    assert phc.is_owned(root) is True, "an insteadOf rewrite to an owned URL is strict"
    assert phc.remote_owner("https://github.com:" + "9" * 5000 + "/o/r") is None
