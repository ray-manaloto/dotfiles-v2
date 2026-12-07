"""guest-ship-route: registered container guests ship through dotfiles-sanctioned and land via shipkit-land-gh.

These unit tests cover the doctor check's verdict logic on fixed probe reports and the
`tasks/pr/ship` contract under a guest lease.
"""

from __future__ import annotations

import importlib.util
import os
import runpy
import subprocess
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
            "repositories": ["core"],
            "permissions": {"contents": "write", "pull_requests": "write"},
        },
        "gh-ro": {"repositories": ["ro"], "permissions": {"contents": "read"}},
    }
}
GREEN = (
    "repo=o/core\n"
    "launcher=ok\n"
    "tools=ok\n"
    "gh_wrapper=ok\n"
    "gh=ok\n"
    "lease_repo=ok\n"
    "identity=ok\n"
    "settings=ok\n"
    "land=ok\n"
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
    assert lease_write("o/core", AGENTS)
    assert not lease_write("o/ro", AGENTS)
    assert not lease_write("o/other", AGENTS)
    problems = judge(GREEN.replace("o/core", "o/ro"), AGENTS)
    assert problems == [
        "agents.toml grants no contents and pull_requests write lease for o/ro"
    ]


def test_lease_repo_and_gh_auth_failures_are_named() -> None:
    report = GREEN.replace("gh=ok", "gh=fail").replace(
        "lease_repo=ok", "lease_repo=lookup-failed"
    )
    problems = judge(report, AGENTS)
    assert problems == [
        "`gh auth status` fails",
        "the GitHub lease does not cover o/core (lookup-failed)",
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

    # Case 1: under guest lease, defaults --author-email from git config noreply, resolves shim gh, unsets mise path overrides
    proc = subprocess.run(
        ["/bin/bash", str(REPO_ROOT / "tasks/pr/ship")],
        cwd=work,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    argv = recorded_argv.read_text(encoding="utf-8").splitlines()
    assert "--author-email" in argv
    assert (
        argv[argv.index("--author-email") + 1]
        == "1428022+sortakool@users.noreply.github.com"
    )
    assert recorded_ignored.read_text(encoding="utf-8").strip() == "__UNSET__"
    assert recorded_trusted.read_text(encoding="utf-8").strip() == "__UNSET__"
    assert recorded_draft_gh.read_text(encoding="utf-8").strip() == str(real_gh)

    # Case 2: explicit --author-email (usage_author_email) wins over git config
    proc2 = subprocess.run(
        ["/bin/bash", str(REPO_ROOT / "tasks/pr/ship")],
        cwd=work,
        env={**base_env, "usage_author_email": "custom@users.noreply.github.com"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc2.returncode == 0, proc2.stdout + proc2.stderr
    argv2 = recorded_argv.read_text(encoding="utf-8").splitlines()
    assert argv2[argv2.index("--author-email") + 1] == "custom@users.noreply.github.com"

    # Case 3: non-noreply git config under guest lease falls back to git-identity line 2
    subprocess.run(
        [*git, "config", "user.email", "dev@example.com"], env=git_env, check=True
    )
    proc3 = subprocess.run(
        ["/bin/bash", str(REPO_ROOT / "tasks/pr/ship")],
        cwd=work,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc3.returncode == 0, proc3.stdout + proc3.stderr
    argv3 = recorded_argv.read_text(encoding="utf-8").splitlines()
    assert (
        argv3[argv3.index("--author-email") + 1]
        == "999+bot[bot]@users.noreply.github.com"
    )

    # Case 4: without any lease mount, --author-email is not auto-added
    no_lease = tmp_path / "no-lease"
    no_lease.mkdir()
    proc4 = subprocess.run(
        ["/bin/bash", str(REPO_ROOT / "tasks/pr/ship")],
        cwd=work,
        env={**base_env, "AGENT_SECRETS_DIR": str(no_lease)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc4.returncode == 0, proc4.stdout + proc4.stderr
    argv4 = recorded_argv.read_text(encoding="utf-8").splitlines()
    assert "--author-email" not in argv4

    # Case 5: a non-mise guest gh wrapper is preserved unchanged as DOTFILES_DRAFT_GH
    wrapper_bin = tmp_path / "wrapper-bin"
    wrapper_bin.mkdir()
    guest_gh = wrapper_bin / "gh"
    guest_gh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    guest_gh.chmod(0o755)
    proc5 = subprocess.run(
        ["/bin/bash", str(REPO_ROOT / "tasks/pr/ship")],
        cwd=work,
        env={**base_env, "PATH": f"{wrapper_bin}:{bindir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc5.returncode == 0, proc5.stdout + proc5.stderr
    assert recorded_draft_gh.read_text(encoding="utf-8").strip() == str(guest_gh)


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
        lambda cmd, timeout=60: "cpp-core-agents\nproj-Bad!\ndotfiles-v2\n",
    )
    monkeypatch.setitem(
        g, "inspect_guest", lambda name, agents, deadline=None: (name, [])
    )

    rc = main_fn()
    captured = capsys.readouterr().out
    assert rc == 1
    assert "proj-Bad!: invalid guest registration name" in captured
    assert "dotfiles-v2: ok" in captured
    assert "cpp-core-agents" not in captured
    assert "guests=2 failing=1" in captured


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
            repos = ", ".join(f'"{r}"' for r in lease["repositories"])
            lines.append(f"repositories = [{repos}]")
            lines.append(f"[leases.{lease_name}.permissions]")
            for k, v in lease["permissions"].items():
                lines.append(f'{k} = "{v}"')
        return "\n".join(lines)
