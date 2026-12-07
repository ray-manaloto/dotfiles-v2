"""guest-ship-route: registered container guests ship through dotfiles-sanctioned and land via shipkit-land-gh.

These unit tests cover the doctor check's verdict logic on fixed probe reports and the
`tasks/pr/ship` contract under a guest lease.
"""

from __future__ import annotations

import importlib.util
import os
import runpy
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCTOR = runpy.run_path(str(REPO_ROOT / "tasks/doctor/guest-ship-route"))
judge = DOCTOR["judge"]
lease_write = DOCTOR["lease_write"]
AGENTS = {
    "leases": {
        "gh-core": {
            "type": "github-app",
            "repositories": ["core"],
            "permissions": {"contents": "write", "pull_requests": "write"},
        },
        "gh-ro": {
            "type": "github-app",
            "repositories": ["ro"],
            "permissions": {"contents": "read"},
        },
        "gh-other-write": {
            "type": "github-app",
            "repositories": ["ro"],
            "permissions": {"contents": "write", "pull_requests": "write"},
        },
    }
}
GREEN = (
    "repo=ray-manaloto/core\n"
    "launcher=ok\n"
    "tools=ok\n"
    "gh_wrapper=ok\n"
    "gh=ok\n"
    "lease_repo=ok\n"
    "identity=ok\n"
    "settings=ok\n"
    "land=ok\n"
    "lease_sidecar=ok\n"
)


def test_green_report_has_no_problems() -> None:
    assert judge(GREEN, AGENTS) == []


def test_missing_repo_dir_short_circuits() -> None:
    assert judge("repo_dir=missing\n", AGENTS) == [
        "guest repository checkout (/project or /workspace) is missing"
    ]


def test_launcher_tools_and_gh_wrapper_failures_are_named() -> None:
    report = (
        GREEN.replace(
            "launcher=ok", "launcher=missing:/home/dev/.local/bin/dotfiles-sanctioned"
        )
        .replace("tools=ok", "tools=missing:/usr/lib/llvm-23/bin/clang-format")
        .replace("gh_wrapper=ok", "gh_wrapper=fail")
    )
    problems = judge(report, AGENTS)
    assert len(problems) == 3
    assert "dotfiles-sanctioned" in problems[0]
    assert "clang-format" in problems[1]
    assert "agent-secrets/bin/gh" in problems[2]


def test_identity_settings_and_land_failures_are_named() -> None:
    report = (
        GREEN.replace("identity=ok", "identity=fail")
        .replace("settings=ok", "settings=fail:missing-launcher-allow")
        .replace("land=ok", "land=fail:repo-view")
    )
    problems = judge(report, AGENTS)
    assert len(problems) == 3
    assert "noreply" in problems[0]
    assert "missing-launcher-allow" in problems[1]
    assert "shipkit-land-gh" in problems[2]


def test_lease_must_cover_repo_with_write() -> None:
    assert lease_write("ray-manaloto/core", AGENTS)
    assert not lease_write("other-org/core", AGENTS)
    assert not lease_write("ray-manaloto/ro", AGENTS)
    assert not lease_write("ray-manaloto/other", AGENTS)
    problems = judge(GREEN.replace("ray-manaloto/core", "ray-manaloto/ro"), AGENTS)
    assert problems == [
        "agents.toml grants no contents and pull_requests write lease for ray-manaloto/ro"
    ]
    mismatch = judge(GREEN, AGENTS, reg_repo="ray-manaloto/other")
    assert mismatch == [
        "checkout origin ray-manaloto/core does not match registered repo ray-manaloto/other",
        "agents.toml grants no contents and pull_requests write lease for ray-manaloto/other",
    ]
    bad_sidecar = judge(
        GREEN.replace("lease_sidecar=ok", "lease_sidecar=fail:lease-mismatch"),
        AGENTS,
        reg_repo="ray-manaloto/core",
    )
    assert bad_sidecar == [
        "mounted lease permissions sidecar invalid (fail:lease-mismatch)"
    ]


def test_lease_repo_and_gh_auth_failures_are_named() -> None:
    report = GREEN.replace("gh=ok", "gh=fail").replace(
        "lease_repo=ok", "lease_repo=lookup-failed"
    )
    problems = judge(report, AGENTS)
    assert problems == [
        "`gh auth status` fails",
        "the GitHub lease does not cover ray-manaloto/core (lookup-failed)",
    ]


def test_pr_ship_forwards_author_email_and_drops_ignored_config_paths(
    tmp_path: Path,
) -> None:
    """tasks/pr/ship must accept --author-email, default it from guest git identity under an
    App lease, resolve mise-shim gh before dropping MISE_IGNORED_CONFIG_PATHS, and unset
    MISE_IGNORED_CONFIG_PATHS before execing shipkit so project hk shims resolve."""
    work = tmp_path / "work"
    work.mkdir()
    git = ["git", "-C", str(work)]

    git_env = {
        "PATH": "/usr/bin:/bin",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "HK": "0",
    }
    subprocess.run([*git, "init", "-q", "-b", "wt/demo"], env=git_env, check=True)
    subprocess.run(
        [*git, "config", "user.name", "Raymond Manaloto"], env=git_env, check=True
    )
    subprocess.run(
        [*git, "config", "user.email", "1428022+sortakool@users.noreply.github.com"],
        env=git_env,
        check=True,
    )
    subprocess.run(
        [*git, "commit", "-q", "--allow-empty", "-m", "init"], env=git_env, check=True
    )
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", str(origin)], env=git_env, check=True
    )
    subprocess.run(
        [*git, "remote", "add", "origin", str(origin)], env=git_env, check=True
    )
    subprocess.run(
        [*git, "update-ref", "refs/remotes/origin/main", "HEAD"],
        env=git_env,
        check=True,
    )

    bindir = tmp_path / "bin"
    bindir.mkdir()
    recorded_argv = tmp_path / "argv.txt"
    recorded_ignored = tmp_path / "ignored.txt"
    recorded_trusted = tmp_path / "trusted.txt"
    recorded_draft_gh = tmp_path / "draft_gh.txt"
    shipkit = bindir / "shipkit"
    shipkit.write_text(
        "#!/bin/sh\n"
        'if [ "$1 $2 $3" = "pr ship --help" ]; then echo "--allow-docs-only-skips"; exit 0; fi\n'
        f'printf "%s\\n" "$@" > "{recorded_argv}"\n'
        f'printf "%s\\n" "${{MISE_IGNORED_CONFIG_PATHS:-__UNSET__}}" > "{recorded_ignored}"\n'
        f'printf "%s\\n" "${{MISE_TRUSTED_CONFIG_PATHS:-__UNSET__}}" > "{recorded_trusted}"\n'
        f'printf "%s\\n" "${{DOTFILES_DRAFT_GH:-__UNSET__}}" > "{recorded_draft_gh}"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    shipkit.chmod(0o755)

    real_gh = tmp_path / "real-gh"
    real_gh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    real_gh.chmod(0o755)
    (bindir / "mise").write_text(
        f'#!/bin/sh\nif [ "$*" = "which --tool github-cli gh" ]; then echo "{real_gh}"; exit 0; fi\nexit 1\n',
        encoding="utf-8",
    )
    (bindir / "mise").chmod(0o755)
    (bindir / "gh").symlink_to(bindir / "mise")

    secrets = tmp_path / "agent-secrets"
    secrets.mkdir()
    (secrets / "gh-token.env").write_text("GH_TOKEN=fixture\n", encoding="utf-8")
    (secrets / "git-identity").write_text(
        "bot[bot]\n999+bot[bot]@users.noreply.github.com\n", encoding="utf-8"
    )

    base_env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("usage_")},
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "DOTFILES_SHIPKIT_BIN": str(shipkit),
        "MISE_IGNORED_CONFIG_PATHS": str(work),
        "MISE_TRUSTED_CONFIG_PATHS": str(tmp_path / "trusted-export"),
        "AGENT_SECRETS_DIR": str(secrets),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "HK": "0",
    }

    def _run_ship(env: dict[str, str]) -> tuple[list[str], str, str, str]:
        for path in (
            recorded_argv,
            recorded_ignored,
            recorded_trusted,
            recorded_draft_gh,
        ):
            path.unlink(missing_ok=True)
        proc = subprocess.run(
            ["/bin/bash", str(REPO_ROOT / "tasks/pr/ship")],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        for path in (
            recorded_argv,
            recorded_ignored,
            recorded_trusted,
            recorded_draft_gh,
        ):
            assert path.exists(), f"missing fresh capture: {path}"
        return (
            recorded_argv.read_text(encoding="utf-8").splitlines(),
            recorded_ignored.read_text(encoding="utf-8").strip(),
            recorded_trusted.read_text(encoding="utf-8").strip(),
            recorded_draft_gh.read_text(encoding="utf-8").strip(),
        )

    # Case 1: under guest lease, defaults --author-email from git config noreply, resolves shim gh, unsets mise path overrides
    argv, ignored_val, trusted_val, draft_gh_val = _run_ship(base_env)
    assert "--author-email" in argv
    assert (
        argv[argv.index("--author-email") + 1]
        == "1428022+sortakool@users.noreply.github.com"
    )
    assert ignored_val == "__UNSET__"
    assert trusted_val == "__UNSET__"
    assert draft_gh_val == str(real_gh)

    # Case 2: explicit --author-email (usage_author_email) wins over git config
    argv2, _, _, _ = _run_ship(
        {**base_env, "usage_author_email": "custom@users.noreply.github.com"}
    )
    assert argv2[argv2.index("--author-email") + 1] == "custom@users.noreply.github.com"

    # Case 3: non-noreply git config under guest lease leaves --author-email unset (never falls back to [bot] git-identity)
    subprocess.run(
        [*git, "config", "user.email", "dev@example.com"], env=git_env, check=True
    )
    argv3, _, _, _ = _run_ship(base_env)
    assert "--author-email" not in argv3

    # Case 3b: [bot] noreply in git config is also rejected (GitHub rejects it on merge)
    subprocess.run(
        [*git, "config", "user.email", "999+bot[bot]@users.noreply.github.com"],
        env=git_env,
        check=True,
    )
    argv3b, _, _, _ = _run_ship(base_env)
    assert "--author-email" not in argv3b

    # Case 4: without any lease mount, --author-email is not auto-added
    no_lease = tmp_path / "no-lease"
    no_lease.mkdir()
    argv4, _, _, _ = _run_ship({**base_env, "AGENT_SECRETS_DIR": str(no_lease)})
    assert "--author-email" not in argv4

    # Case 5: a non-mise guest gh wrapper is preserved unchanged as DOTFILES_DRAFT_GH
    wrapper_bin = tmp_path / "wrapper-bin"
    wrapper_bin.mkdir()
    guest_gh = wrapper_bin / "gh"
    guest_gh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    guest_gh.chmod(0o755)
    _, _, _, draft_gh_val5 = _run_ship(
        {**base_env, "PATH": f"{wrapper_bin}:{bindir}:{os.environ['PATH']}"}
    )
    assert draft_gh_val5 == str(guest_gh)


def test_probe_exact_trusted_paths_and_non_bot_identity(tmp_path: Path) -> None:
    """PROBE requires exact JSON list membership in trusted_config_paths and non-bot git user.email."""
    work = tmp_path / "project"
    work.mkdir()
    git = ["git", "-C", str(work)]
    git_env = {
        "PATH": "/usr/bin:/bin",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "HK": "0",
    }
    subprocess.run([*git, "init", "-q", "-b", "wt/demo"], env=git_env, check=True)
    subprocess.run(
        [*git, "remote", "add", "origin", "https://github.com/ray-manaloto/demo.git"],
        env=git_env,
        check=True,
    )

    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "python3").symlink_to(sys.executable)
    shipkit = bindir / "shipkit"
    shipkit.write_text(
        "#!/bin/sh\necho '--author-email --allow-docs-only-skips'\n", encoding="utf-8"
    )
    shipkit.chmod(0o755)

    trusted_json = tmp_path / "trusted.json"
    (bindir / "mise").write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '*"settings get enable_backends"*) echo \'["core", "pipx"]\' ;;\n'
        f'*"settings get trusted_config_paths"*) cat "{trusted_json}" ;;\n'
        '*"trust --show"*) echo "trusted" ;;\n'
        f'*"which shipkit"*) echo "{shipkit}" ;;\n'
        "*) exit 0 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    (bindir / "mise").chmod(0o755)

    script = DOCTOR["PROBE"].replace("repo_dir=/project", f"repo_dir={work}", 1)
    env = {
        "HOME": str(home),
        "PATH": f"{bindir}:/usr/bin:/bin",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "SETTINGS_CHECK": "print('ok')",
        "LEASE_FRESH_CHECK": "raise SystemExit(0)",
        "JSON_LIST_HAS": DOCTOR["JSON_LIST_HAS"],
        "LEASE_SIDECAR_CHECK": "print('ok')",
        "LAUNCHER_ENV_CHECK": "print('ok')",
    }

    # Substring trap: "<work>-old" must NOT satisfy "<work>", and [bot]/non-noreply user.email must fail identity
    trusted_json.write_text(f'["{work}-old"]\n', encoding="utf-8")
    subprocess.run(
        [*git, "config", "user.email", "999+bot[bot]@users.noreply.github.com"],
        env=git_env,
        check=True,
    )
    p_bad = subprocess.run(
        [
            "/bin/bash",
            "-c",
            script,
            "guest-ship-route",
            "proj-demo",
            "ray-manaloto/demo",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_bad.returncode == 0, p_bad.stderr
    facts_bad = dict(
        line.split("=", 1) for line in p_bad.stdout.splitlines() if "=" in line
    )
    assert f"trusted_config_paths:{work}" in facts_bad["tools"]
    assert facts_bad["identity"] == "fail"

    # Exact "<work>" membership + owner noreply user.email both pass
    trusted_json.write_text(f'["{work}"]\n', encoding="utf-8")
    subprocess.run(
        [*git, "config", "user.email", "1428022+sortakool@users.noreply.github.com"],
        env=git_env,
        check=True,
    )
    p_ok = subprocess.run(
        [
            "/bin/bash",
            "-c",
            script,
            "guest-ship-route",
            "proj-demo",
            "ray-manaloto/demo",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_ok.returncode == 0, p_ok.stderr
    facts_ok = dict(
        line.split("=", 1) for line in p_ok.stdout.splitlines() if "=" in line
    )
    assert f"trusted_config_paths:{work}" not in facts_ok["tools"]
    assert facts_ok["identity"] == "ok"


def test_judge_flags_launcher_env_and_missing_pipx_backend() -> None:
    report = GREEN.replace(
        "launcher=ok", "launcher=fail:agent-secrets-bin,mise-env"
    ).replace(
        "tools=ok",
        "tools=missing:enable_backends:pipx,trusted_config_paths:/project,mise-trust:/project",
    )
    problems = judge(report, AGENTS)
    assert problems == [
        "launcher prerequisites incomplete (fail:agent-secrets-bin,mise-env)",
        "guest ship tools incomplete (missing:enable_backends:pipx,trusted_config_paths:/project,mise-trust:/project)",
    ]


def test_main_flags_malformed_guest_name_and_skips_legacy_agents(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    main_fn = DOCTOR["main"]
    g = main_fn.__globals__
    monkeypatch.setitem(g, "AGENTS_TOML", _FakeAgents(AGENTS))
    monkeypatch.setitem(
        g,
        "output",
        lambda cmd, timeout=60: (
            "cpp-core-agents\tok\tray-manaloto/cpp-core\n"
            "proj-incomplete\tmissing-repo\t\n"
            "proj-empty\tempty-repo\t\n"
            "proj-Bad!\tok\tray-manaloto/bad\n"
            "dotfiles-v2\tok\tray-manaloto/dotfiles-v2\n"
        ),
    )
    seen_reg: list[tuple[str, str]] = []

    def _inspect(name: str, agents: dict, deadline=None, reg_repo: str = ""):
        seen_reg.append((name, reg_repo))
        return name, []

    monkeypatch.setitem(g, "inspect_guest", _inspect)

    rc = main_fn()
    captured = capsys.readouterr().out
    assert rc == 1
    assert "proj-incomplete: incomplete guest registration (missing-repo)" in captured
    assert "proj-empty: incomplete guest registration (empty-repo)" in captured
    assert "proj-Bad!: invalid guest registration name" in captured
    assert "dotfiles-v2: ok" in captured
    assert "cpp-core-agents" not in captured
    assert seen_reg == [("dotfiles-v2", "ray-manaloto/dotfiles-v2")]
    assert "guests=4 failing=3" in captured


def test_judge_flags_land_repo_api_failure() -> None:
    problems = judge(GREEN.replace("land=ok", "land=fail:repo-api"), AGENTS)
    assert problems == ["shipkit-land-gh check failed (fail:repo-api)"]


def _doctor_checks():
    spec = importlib.util.spec_from_file_location(
        "doctor_checks", REPO_ROOT / "tasks/py/doctor_checks.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_fnox_land_fixture(
    root: Path, repos: list[str], linux_paths: list[str], vm_paths: list[str]
) -> None:
    fnox = root / "unix/home/.config/fnox"
    land = fnox / "land"
    land.mkdir(parents=True)
    leases = "\n".join(
        f'[leases.gh-{r}]\ntype = "github-app"\nrepositories = ["{r}"]\n' for r in repos
    )
    (fnox / "agents.toml").write_text(leases, encoding="utf-8")
    for fname, paths in (
        ("guest-linux.toml", linux_paths),
        ("guest-vm.toml", vm_paths),
    ):
        quoted = ", ".join(f'"{p}"' for p in paths)
        (land / fname).write_text(
            f'[[proxy.rules]]\ndomain = "api.github.com"\npaths = [{quoted}]\n',
            encoding="utf-8",
        )


def test_guest_land_paths_passes_when_all_leased_repos_allowed(tmp_path: Path) -> None:
    repos = ["dotfiles-v2", "knowledge-base-v2", "shipkit"]
    paths = ["/graphql", *(f"/repos/ray-manaloto/{r}" for r in repos)]
    _write_fnox_land_fixture(tmp_path, repos, paths, paths)
    assert _doctor_checks()._check_guest_land_paths(tmp_path) == []


def test_guest_land_paths_flags_missing_repo_or_graphql(tmp_path: Path) -> None:
    repos = ["dotfiles-v2", "knowledge-base-v2", "shipkit"]
    _write_fnox_land_fixture(
        tmp_path,
        repos,
        ["/graphql", "/repos/ray-manaloto/dotfiles-v2", "/repos/ray-manaloto/shipkit"],
        [
            "/repos/ray-manaloto/dotfiles-v2",
            "/repos/ray-manaloto/knowledge-base-v2",
            "/repos/ray-manaloto/shipkit",
        ],
    )
    errors = _doctor_checks()._check_guest_land_paths(tmp_path)
    assert len(errors) == 2
    assert "guest-linux.toml" in errors[0]
    assert "/repos/ray-manaloto/knowledge-base-v2" in errors[0]
    assert "guest-vm.toml" in errors[1]
    assert "/graphql" in errors[1]


def test_guest_land_paths_fails_closed_on_malformed_toml(tmp_path: Path) -> None:
    repos = ["dotfiles-v2"]
    paths = ["/graphql", "/repos/ray-manaloto/dotfiles-v2"]
    _write_fnox_land_fixture(tmp_path, repos, paths, paths)
    (tmp_path / "unix/home/.config/fnox/land/guest-linux.toml").write_text(
        "[proxy\nbroken", encoding="utf-8"
    )
    errors = _doctor_checks()._check_guest_land_paths(tmp_path)
    assert len(errors) == 1
    assert "guest-linux.toml cannot be read (TOMLDecodeError)" in errors[0]


def test_guest_land_paths_reports_non_list_repositories_and_paths(
    tmp_path: Path,
) -> None:
    repos = ["dotfiles-v2"]
    paths = ["/graphql", "/repos/ray-manaloto/dotfiles-v2"]
    _write_fnox_land_fixture(tmp_path, repos, paths, paths)
    (tmp_path / "unix/home/.config/fnox/agents.toml").write_text(
        '[leases.gh-bad]\ntype = "github-app"\nrepositories = 1\n',
        encoding="utf-8",
    )
    (tmp_path / "unix/home/.config/fnox/land/guest-linux.toml").write_text(
        '[[proxy.rules]]\ndomain = "api.github.com"\npaths = true\n',
        encoding="utf-8",
    )
    errors = _doctor_checks()._check_guest_land_paths(tmp_path)
    assert any("repositories must be a list" in err for err in errors), errors
    assert any("proxy.rules[0].paths must be a list" in err for err in errors), errors


def test_inspect_guest_reports_expired_deadline_without_running() -> None:
    name, problems = DOCTOR["inspect_guest"](
        "proj-shipkit", AGENTS, time.monotonic() - 1.0
    )
    assert name == "proj-shipkit"
    assert problems == ["probe skipped: overall check deadline exceeded"]


class _FakeAgents:
    def __init__(self, data: dict) -> None:
        self._raw = data
        self.name = "agents.toml"

    def read_text(self, encoding: str = "utf-8") -> str:
        lines = []
        for lease_name, lease in self._raw["leases"].items():
            lines.append(f"[leases.{lease_name}]")
            lines.append(f'type = "{lease["type"]}"')
            repos = ", ".join(f'"{r}"' for r in lease["repositories"])
            lines.append(f"repositories = [{repos}]")
            lines.append(f"[leases.{lease_name}.permissions]")
            for k, v in lease["permissions"].items():
                lines.append(f'{k} = "{v}"')
        return "\n".join(lines)
