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
    "land_fetch=ok\n"
    "git_credential=ok\n"
    "land_names=ok\n"
    "lease_sidecar=ok\n"
)


def test_green_report_has_no_problems() -> None:
    assert judge(GREEN, AGENTS) == []


@pytest.mark.parametrize(
    ("version", "stalled", "fetch"),
    [
        ("0.1.10", "", "fail"),
        ("0.3.0", "", "ok"),
        ("0.2.0", "", "fail:shipkit-version"),
        ("unknown", "", "fail:shipkit-version"),
        ("0.3.0", "mise", "fail:shipkit-version-timeout"),
        ("0.3.0", "shipkit", "fail:shipkit-version-timeout"),
    ],
)
def test_land_fetch_uses_guest_shipkit(
    tmp_path: Path, version: str, stalled: str, fetch: str
) -> None:
    """A fetch that depends on MISE_DATA_DIR must fail on a guest still on 0.1.10."""
    git = tmp_path / "git"
    git.write_text('#!/bin/sh\ntest "$1" = -c && test "$MISE_DATA_DIR" = /opt/mise\n')
    git.chmod(0o755)
    probe = """
mise() { test "$*" = "which shipkit" && echo shipkit; }
shipkit() { test "$1" = --version && echo "$VERSION"; }
# Even a timed-out lookup can print a valid-looking path or version first.
timeout() {
    shift 3  # -k, kill grace period, time limit
    "$@" || return $?
    test "$1" != "$STALLED" || return 124
}
"""
    result = subprocess.run(
        ["/bin/sh", "-c", probe + DOCTOR["LAND_ROUTE"]],
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "VERSION": version,
            "STALLED": stalled,
            "MISE_DATA_DIR": "/opt/mise",
        },
        capture_output=True,
        text=True,
    )
    assert f"land_fetch={fetch}" in result.stdout.splitlines()


@pytest.mark.parametrize("key", ["land_fetch", "git_credential", "land_names"])
def test_each_land_route_failure_inside_a_mise_task_is_named(key: str) -> None:
    """A missing verdict (the probe never ran under mise) fails too, never passes."""
    for report in (
        GREEN.replace(f"{key}=ok", f"{key}=fail:gh"),
        GREEN.replace(f"{key}=ok\n", ""),
    ):
        problems = judge(report, AGENTS)
        assert len(problems) == 1
        assert "inside a mise task" in problems[0]
        assert "MISE_DATA_DIR" in problems[0]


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


def _init_git_repo(
    work: Path, *, origin_url: str | None = None, email: str | None = None
) -> tuple[list[str], dict[str, str]]:
    work.mkdir(parents=True, exist_ok=True)
    git = ["git", "-C", str(work)]
    env = {
        "PATH": "/usr/bin:/bin",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "HK": "0",
    }
    subprocess.run([*git, "init", "-q", "-b", "wt/demo"], env=env, check=True)
    if email is not None:
        subprocess.run(
            [*git, "config", "user.name", "Raymond Manaloto"], env=env, check=True
        )
        subprocess.run([*git, "config", "user.email", email], env=env, check=True)
        subprocess.run(
            [*git, "commit", "-q", "--allow-empty", "-m", "init"], env=env, check=True
        )
    if origin_url is not None:
        subprocess.run(
            [*git, "remote", "add", "origin", origin_url], env=env, check=True
        )
    return git, env


def test_lease_must_cover_repo_with_write() -> None:
    assert lease_write("ray-manaloto/core", AGENTS)
    assert not lease_write("other-org/core", AGENTS)
    assert not lease_write("ray-manaloto/ro", AGENTS)
    assert not lease_write("ray-manaloto/other", AGENTS)
    assert judge(GREEN.replace("ray-manaloto/core", "ray-manaloto/ro"), AGENTS) == [
        "agents.toml grants no contents and pull_requests write lease for ray-manaloto/ro"
    ]
    assert judge(GREEN, AGENTS, reg_repo="ray-manaloto/other") == [
        "checkout origin ray-manaloto/core does not match registered repo ray-manaloto/other",
        "agents.toml grants no contents and pull_requests write lease for ray-manaloto/other",
    ]
    assert judge(
        GREEN.replace("lease_sidecar=ok", "lease_sidecar=fail:lease-mismatch"),
        AGENTS,
        reg_repo="ray-manaloto/core",
    ) == ["mounted lease permissions sidecar invalid (fail:lease-mismatch)"]
    leaked = judge(
        GREEN.replace(
            "ray-manaloto/core", "https://" + "tok" + ":sec@evil.example/a/b"
        ),
        AGENTS,
        reg_repo="ray-manaloto/core",
    )
    assert leaked == [
        "checkout origin invalid-origin does not match registered repo ray-manaloto/core"
    ]
    assert not any("evil.example" in line or "sec" in line for line in leaked)


def test_lease_repo_and_gh_auth_failures_are_named() -> None:
    report = GREEN.replace("gh=ok", "gh=fail").replace(
        "lease_repo=ok", "lease_repo=lookup-failed"
    )
    assert judge(report, AGENTS) == [
        "`gh auth status` fails",
        "the GitHub lease does not cover ray-manaloto/core (lookup-failed)",
    ]


def test_pr_ship_forwards_author_email_and_drops_ignored_config_paths(
    tmp_path: Path,
) -> None:
    """tasks/pr/ship forwards non-bot --author-email, pins shim gh, and drops mise path filters before exec."""
    work = tmp_path / "work"
    git, git_env = _init_git_repo(
        work, email="1428022+sortakool@users.noreply.github.com"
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
    # tasks/pr/ship runs the pre-push reviewers from PATH; stubs keep the test from starting a billed live review.
    for reviewer in ("codex", "claude"):
        (bindir / reviewer).write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        (bindir / reviewer).chmod(0o755)
    rec_argv, rec_ign, rec_trust, rec_gh = (
        tmp_path / f for f in ("argv.txt", "ign.txt", "trust.txt", "gh.txt")
    )
    shipkit = bindir / "shipkit"
    shipkit.write_text(
        "#!/bin/sh\n"
        'if [ "$1 $2 $3" = "pr ship --help" ]; then echo "--allow-docs-only-skips"; exit 0; fi\n'
        f'printf "%s\\n" "$@" > "{rec_argv}"\n'
        f'printf "%s\\n" "${{MISE_IGNORED_CONFIG_PATHS:-__UNSET__}}" > "{rec_ign}"\n'
        f'printf "%s\\n" "${{MISE_TRUSTED_CONFIG_PATHS:-__UNSET__}}" > "{rec_trust}"\n'
        f'printf "%s\\n" "${{DOTFILES_DRAFT_GH:-__UNSET__}}" > "{rec_gh}"\n',
        encoding="utf-8",
    )
    shipkit.chmod(0o755)
    real_gh = tmp_path / "real-gh"
    view = '{"url": "https://github.com/o/r/pull/7", "comments": []}'
    real_gh.write_text(f"#!/bin/sh\necho '{view}'\n", encoding="utf-8")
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
        for path in (rec_argv, rec_ign, rec_trust, rec_gh):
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
        for path in (rec_argv, rec_ign, rec_trust, rec_gh):
            assert path.exists(), f"missing fresh capture: {path}"
        return (
            rec_argv.read_text(encoding="utf-8").splitlines(),
            rec_ign.read_text(encoding="utf-8").strip(),
            rec_trust.read_text(encoding="utf-8").strip(),
            rec_gh.read_text(encoding="utf-8").strip(),
        )

    argv, ign, trust, draft_gh = _run_ship(base_env)
    assert (
        argv[argv.index("--author-email") + 1]
        == "1428022+sortakool@users.noreply.github.com"
    )
    assert (ign, trust, draft_gh) == ("__UNSET__", "__UNSET__", str(real_gh))

    argv2, _, _, _ = _run_ship(
        {**base_env, "usage_author_email": "custom@users.noreply.github.com"}
    )
    assert argv2[argv2.index("--author-email") + 1] == "custom@users.noreply.github.com"

    subprocess.run(
        [*git, "config", "user.email", "dev@example.com"], env=git_env, check=True
    )
    assert "--author-email" not in _run_ship(base_env)[0]

    subprocess.run(
        [*git, "config", "user.email", "999+bot[bot]@users.noreply.github.com"],
        env=git_env,
        check=True,
    )
    assert "--author-email" not in _run_ship(base_env)[0]

    no_lease = tmp_path / "no-lease"
    no_lease.mkdir()
    assert (
        "--author-email"
        not in _run_ship({**base_env, "AGENT_SECRETS_DIR": str(no_lease)})[0]
    )

    wrapper_bin = tmp_path / "wrapper-bin"
    wrapper_bin.mkdir()
    guest_gh = wrapper_bin / "gh"
    guest_gh.write_text(real_gh.read_text())
    guest_gh.chmod(0o755)
    assert _run_ship(
        {**base_env, "PATH": f"{wrapper_bin}:{bindir}:{os.environ['PATH']}"}
    )[3] == str(guest_gh)

    # A lease wrapper that cannot be used stops the ship; it never goes on with the real gh (#990).
    lease_gh = Path(base_env["HOME"], ".config/agent-secrets/bin/gh")
    lease_gh.parent.mkdir(parents=True)
    lease_gh.write_text(real_gh.read_text())
    lease_gh.chmod(0o755)
    lease_env = {**base_env, "DOTFILES_GUEST_GH": str(lease_gh)}
    assert _run_ship(lease_env)[3] == str(lease_gh)
    for case in ("other path", "not executable", "missing"):
        rec_argv.unlink(missing_ok=True)
        if case == "not executable":
            lease_gh.chmod(0o600)
        elif case == "missing":
            lease_gh.unlink()
        named = str(guest_gh) if case == "other path" else str(lease_gh)
        refused = subprocess.run(
            ["/bin/bash", str(REPO_ROOT / "tasks/pr/ship")],
            cwd=work,
            env={**lease_env, "DOTFILES_GUEST_GH": named},
            capture_output=True,
            text=True,
            check=False,
        )
        assert refused.returncode == 3, (case, refused.stdout + refused.stderr)
        assert "wrapper is not usable" in refused.stderr, case
        assert not rec_argv.exists(), case

    # shipkit may default elsewhere: the reviewed base always reaches it, main included.
    argv = _run_ship(base_env)[0]
    assert argv[argv.index("--base") + 1] == "main"

    (work / ".shipkit.toml").write_text('[ship]\nbase_branch = "stable"\n')
    subprocess.run([*git, "add", ".shipkit.toml"], env=git_env, check=True)
    subprocess.run([*git, "commit", "-qm", "stable base"], env=git_env, check=True)
    subprocess.run(
        [*git, "update-ref", "refs/remotes/origin/stable", "HEAD^"],
        env=git_env,
        check=True,
    )
    argv = _run_ship(base_env)[0]
    assert argv[argv.index("--base") + 1] == "stable"


def test_probe_exact_trusted_paths_and_non_bot_identity(tmp_path: Path) -> None:
    """PROBE checks exact trusted_config_paths JSON membership, non-bot identity, and safe origin slugs."""
    work = tmp_path / "project"
    git, git_env = _init_git_repo(
        work, origin_url="https://github.com/ray-manaloto/demo.git"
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
        '#!/bin/sh\ncase "$*" in\n'
        '*"settings get enable_backends"*) echo \'["core", "pipx"]\' ;;\n'
        f'*"settings get trusted_config_paths"*) cat "{trusted_json}" ;;\n'
        '*"trust --show"*) echo "trusted" ;;\n'
        f'*"which shipkit"*) echo "{shipkit}" ;;\n'
        "*) exit 0 ;;\nesac\n",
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
        "ORIGIN_REPO_CHECK": DOCTOR["ORIGIN_REPO_CHECK"],
        "LEASE_SIDECAR_CHECK": "print('ok')",
        "LAUNCHER_ENV_CHECK": "print('ok')",
    }

    def _run_probe() -> dict[str, str]:
        p = subprocess.run(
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
        assert p.returncode == 0, p.stderr
        return dict(line.split("=", 1) for line in p.stdout.splitlines() if "=" in line)

    trusted_json.write_text(f'["{work}-old"]\n', encoding="utf-8")
    subprocess.run(
        [*git, "config", "user.email", "999+bot[bot]@users.noreply.github.com"],
        env=git_env,
        check=True,
    )
    land = home / ".config/fnox/land"
    land.mkdir(parents=True)
    (land / "guest-linux.toml").write_text('import = ["guest-proxy.toml"]\n')
    facts_bad = _run_probe()
    assert "fnox-config" in facts_bad["land"]
    assert facts_bad["repo"] == "ray-manaloto/demo"
    assert f"trusted_config_paths:{work}" in facts_bad["tools"]
    assert facts_bad["identity"] == "fail"

    for secret_origin in (
        "https://" + "ghp" + "_not_a_real_token@github.com/ray-manaloto/demo.git",
        "https://" + "user" + ":not-a-real-secret@evil.example/a/b.git",
    ):
        subprocess.run(
            [*git, "remote", "set-url", "origin", secret_origin],
            env=git_env,
            check=True,
        )
        facts_origin = _run_probe()
        assert facts_origin["repo"] == "invalid-origin"
        assert (
            "not_a_real" not in facts_origin["repo"]
            and "not-a-real" not in facts_origin["repo"]
        )

    subprocess.run(
        [
            *git,
            "remote",
            "set-url",
            "origin",
            "https://github.com/ray-manaloto/demo.git",
        ],
        env=git_env,
        check=True,
    )
    trusted_json.write_text(f'["{work}"]\n', encoding="utf-8")
    subprocess.run(
        [*git, "config", "user.email", "1428022+sortakool@users.noreply.github.com"],
        env=git_env,
        check=True,
    )
    (land / "guest-proxy.toml").write_text("[proxy]\n")
    facts_ok = _run_probe()
    assert "fnox-config" not in facts_ok["land"]
    assert f"trusted_config_paths:{work}" not in facts_ok["tools"]
    assert facts_ok["identity"] == "ok"


def test_judge_flags_launcher_env_and_missing_pipx_backend() -> None:
    report = GREEN.replace(
        "launcher=ok", "launcher=fail:agent-secrets-bin,mise-env"
    ).replace(
        "tools=ok",
        "tools=missing:enable_backends:pipx,trusted_config_paths:/project,mise-trust:/project",
    )
    assert judge(report, AGENTS) == [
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
    assert judge(GREEN.replace("land=ok", "land=fail:repo-api"), AGENTS) == [
        "shipkit-land-gh check failed (fail:repo-api)"
    ]


def _doctor_checks():
    spec = importlib.util.spec_from_file_location(
        "doctor_checks", REPO_ROOT / "tasks/py/doctor_checks.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_fnox_land_fixture(root: Path, repos: list[str], paths: list[str]) -> None:
    fnox = root / "unix/home/.config/fnox"
    land = fnox / "land"
    land.mkdir(parents=True)
    leases = "\n".join(
        f'[leases.gh-{r}]\ntype = "github-app"\nrepositories = ["{r}"]\n' for r in repos
    )
    (fnox / "agents.toml").write_text(leases, encoding="utf-8")
    quoted = ", ".join(f'"{p}"' for p in paths)
    (land / "guest-proxy.toml").write_text(
        f'[[proxy.rules]]\ndomain = "api.github.com"\npaths = [{quoted}]\n',
        encoding="utf-8",
    )
    for fname in ("guest-linux.toml", "guest-vm.toml"):
        (land / fname).write_text(
            'import = ["guest-proxy.toml"]\n[daemon]\nenabled = false\n',
            encoding="utf-8",
        )


def test_guest_land_paths_passes_when_all_leased_repos_allowed(tmp_path: Path) -> None:
    repos = ["dotfiles-v2", "knowledge-base-v2", "shipkit"]
    paths = ["/graphql", *(f"/repos/ray-manaloto/{r}" for r in repos)]
    _write_fnox_land_fixture(tmp_path, repos, paths)
    assert _doctor_checks()._check_guest_land_paths(tmp_path) == []


@pytest.mark.parametrize(
    "missing", ["/graphql", "/repos/ray-manaloto/knowledge-base-v2"]
)
def test_guest_land_paths_flags_missing_repo_or_graphql(
    tmp_path: Path, missing: str
) -> None:
    repos = ["dotfiles-v2", "knowledge-base-v2", "shipkit"]
    paths = ["/graphql", *(f"/repos/ray-manaloto/{r}" for r in repos)]
    paths.remove(missing)
    _write_fnox_land_fixture(tmp_path, repos, paths)
    errors = _doctor_checks()._check_guest_land_paths(tmp_path)
    assert len(errors) == 1 and "guest-proxy.toml" in errors[0] and missing in errors[0]


def test_guest_land_paths_flags_missing_or_overridden_import(tmp_path: Path) -> None:
    _write_fnox_land_fixture(
        tmp_path, ["example"], ["/graphql", "/repos/ray-manaloto/example"]
    )
    land = tmp_path / "unix/home/.config/fnox/land"
    (land / "guest-linux.toml").write_text("[daemon]\nenabled = false\n")
    (land / "guest-vm.toml").write_text(
        'import = ["guest-proxy.toml"]\n[daemon]\nenabled = false\n[proxy]\n'
    )
    errors = _doctor_checks()._check_guest_land_paths(tmp_path)
    assert len(errors) == 2
    assert "guest-linux.toml must import" in errors[0]
    assert "guest-vm.toml must import" in errors[1]


def test_guest_land_paths_fails_closed_on_malformed_toml(tmp_path: Path) -> None:
    paths = ["/graphql", "/repos/ray-manaloto/dotfiles-v2"]
    _write_fnox_land_fixture(tmp_path, ["dotfiles-v2"], paths)
    (tmp_path / "unix/home/.config/fnox/land/guest-linux.toml").write_text(
        "[proxy\nbroken", encoding="utf-8"
    )
    errors = _doctor_checks()._check_guest_land_paths(tmp_path)
    assert (
        len(errors) == 1
        and "guest-linux.toml cannot be read (TOMLDecodeError)" in errors[0]
    )


def test_guest_land_paths_reports_non_list_repositories_and_paths(
    tmp_path: Path,
) -> None:
    paths = ["/graphql", "/repos/ray-manaloto/dotfiles-v2"]
    _write_fnox_land_fixture(tmp_path, ["dotfiles-v2"], paths)
    (tmp_path / "unix/home/.config/fnox/agents.toml").write_text(
        '[leases.gh-bad]\ntype = "github-app"\nrepositories = 1\n', encoding="utf-8"
    )
    (tmp_path / "unix/home/.config/fnox/land/guest-proxy.toml").write_text(
        '[[proxy.rules]]\ndomain = "api.github.com"\npaths = true\n', encoding="utf-8"
    )
    errors = _doctor_checks()._check_guest_land_paths(tmp_path)
    assert any("repositories must be a list" in err for err in errors), errors
    assert any("proxy.rules[0].paths must be a list" in err for err in errors), errors


def test_guest_land_paths_flags_missing_or_enabled_daemon(tmp_path: Path) -> None:
    paths = ["/graphql", "/repos/ray-manaloto/dotfiles-v2"]
    _write_fnox_land_fixture(tmp_path, ["dotfiles-v2"], paths)
    land = tmp_path / "unix/home/.config/fnox/land"
    (land / "guest-linux.toml").write_text(
        'import = ["guest-proxy.toml"]\n',
        encoding="utf-8",
    )
    (land / "guest-vm.toml").write_text(
        'import = ["guest-proxy.toml"]\n[daemon]\nenabled = true\n',
        encoding="utf-8",
    )
    errors = _doctor_checks()._check_guest_land_paths(tmp_path)
    assert len(errors) == 2
    assert "guest-linux.toml must set [daemon] enabled = false" in errors[0]
    assert "guest-vm.toml must set [daemon] enabled = false" in errors[1]


def test_inspect_guest_reports_expired_deadline_without_running() -> None:
    name, problems = DOCTOR["inspect_guest"](
        "proj-shipkit", AGENTS, time.monotonic() - 1.0
    )
    assert (name, problems) == (
        "proj-shipkit",
        ["probe skipped: overall check deadline exceeded"],
    )


def test_inventory_reports_dangling_symlink(tmp_path: Path) -> None:
    state = tmp_path / ".local/state/agent-secrets"
    (state / "dotfiles-v2").mkdir(parents=True)
    (state / "dotfiles-v2/repo").write_text(
        "ray-manaloto/dotfiles-v2\n", encoding="utf-8"
    )
    (state / "proj-dangling").symlink_to(tmp_path / "missing-target")
    proc = subprocess.run(
        ["/bin/sh", "-c", DOCTOR["INVENTORY"]],
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    )
    valid, bad = DOCTOR["parse_inventory"](proc.stdout)
    assert valid == [("dotfiles-v2", "ray-manaloto/dotfiles-v2")]
    assert bad == [("proj-dangling", "incomplete guest registration (symlink)")]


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
