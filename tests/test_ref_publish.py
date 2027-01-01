"""proof:publish and release:tag refuse what they must and make exactly the intended calls (D93)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "tasks/py/ref_publish.py"
_spec = importlib.util.spec_from_file_location("ref_publish", _PATH)
assert _spec and _spec.loader
rp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rp)

SHA = "a" * 40


@pytest.fixture(autouse=True)
def _trusted_tools(monkeypatch):
    monkeypatch.setattr(rp, "_resolve_tool", lambda name, **_: f"/trusted/bin/{name}")


class FakeRun:
    """Answers commands by prefix and records every call."""

    def __init__(self, answers: dict[str, tuple[int, str, str]]) -> None:
        self.answers = answers
        self.calls: list[list[str]] = []
        self.envs: list[dict | None] = []

    def __call__(self, cmd, *, env=None, check=True):
        self.calls.append(list(cmd))
        self.envs.append(env)
        text = " ".join(cmd)
        for prefix, (code, out, err) in self.answers.items():
            if prefix in text:
                proc = subprocess.CompletedProcess(cmd, code, out, err)
                if check and code != 0:
                    raise rp.Refused(err or "failed")
                return proc
        return subprocess.CompletedProcess(cmd, 0, "", "")


def _publish_answers(**over):
    base = {
        "rev-parse --show-toplevel": (0, "/w\n", ""),
        "remote get-url": (0, "git@github.com:ray-manaloto/dotfiles-v2.git\n", ""),
        "--jq .default_branch": (0, "main\n", ""),
        "--jq .protected": (1, "", "gh: Not Found (HTTP 404)"),
        "rev-parse HEAD": (0, SHA + "\n", ""),
        "ls-remote": (0, "", ""),
        "--get-all remote.origin.url": (
            0,
            "local\tgit@github.com:ray-manaloto/dotfiles-v2.git\n",
            "",
        ),
        "hook list": (0, "global\thk-pre-push\nglobal\treview-pre-push\n", ""),
        "graphql": (
            0,
            '{"data":{"repository":{"branchProtectionRules":{"pageInfo":{"hasNextPage":false},"nodes":[{"pattern":"main"}]}}}}',
            "",
        ),
        "/rules/branches/": (0, "[]", ""),
    }
    base.update(over)
    return base


@pytest.mark.parametrize(
    "branch",
    [
        "main",
        "master",
        "wt/x-proof",
        "refs/heads/x-proof",
        "Feature",
        "x-proof.lock",
        "a..b-proof",
        "x",
    ],
)
def test_publish_refuses_bad_branches(branch: str) -> None:
    with pytest.raises(rp.Refused):
        rp.publish("/w", branch, run=FakeRun(_publish_answers()))


def test_publish_pushes_head_to_proof_branch_without_force() -> None:
    run = FakeRun(_publish_answers())
    assert "g17-proof" in rp.publish("/w", "g17-proof", run=run)
    pushes = [c for c in run.calls if "push" in c]
    assert pushes == [
        [
            "git",
            "-C",
            "/w",
            "push",
            "--no-follow-tags",
            "origin",
            f"{SHA}:refs/heads/g17-proof",
        ]
    ]
    assert not any(
        "--force" in " ".join(c) or "--no-verify" in " ".join(c) for c in run.calls
    )


def test_publish_refuses_protected_and_unknown_protection() -> None:
    with pytest.raises(rp.Refused, match="protected"):
        rp.publish(
            "/w",
            "g17-proof",
            run=FakeRun(_publish_answers(**{"--jq .protected": (0, "true\n", "")})),
        )
    with pytest.raises(rp.Refused, match="fail closed"):
        rp.publish(
            "/w",
            "g17-proof",
            run=FakeRun(_publish_answers(**{"--jq .protected": (1, "", "HTTP 502")})),
        )


@pytest.mark.parametrize("out", ["", "null\n", "True\n", "yes\n"])
def test_publish_treats_anything_but_an_explicit_false_as_protected(out) -> None:
    with pytest.raises(rp.Refused, match="protected"):
        rp.publish(
            "/w",
            "g17-proof",
            run=FakeRun(_publish_answers(**{"--jq .protected": (0, out, "")})),
        )


def test_publish_refuses_non_fast_forward() -> None:
    answers = _publish_answers(
        **{
            "ls-remote": (0, "b" * 40 + "\trefs/heads/g17-proof\n", ""),
            "--is-ancestor": (1, "", ""),
        }
    )
    with pytest.raises(rp.Refused, match="never forces"):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))


def test_publish_refuses_foreign_remote() -> None:
    answers = _publish_answers(
        **{"remote get-url": (0, "git@github.com:someone/else.git\n", "")}
    )
    with pytest.raises(rp.Refused, match="ray-manaloto"):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))


def _tag_answers(**over):
    base = {
        "--jq .default_branch": (0, "main\n", ""),
        "/commits/main": (0, SHA + "\n", ""),
        "/compare/main": (0, "behind\n", ""),
        "git/ref/tags/": (1, "", "Not Found"),
        "git/tags": (0, "c" * 40 + "\n", ""),
    }
    base.update(over)
    return base


def test_tag_creates_annotated_tag_via_api() -> None:
    run = FakeRun(_tag_answers())
    out = rp.tag("shipkit", "v0.1.6", None, run=run, token="not" + "-a-real-one")
    assert "v0.1.6" in out
    assert any(
        "git/refs" in " ".join(c) and "sha=" + "c" * 40 in " ".join(c)
        for c in run.calls
    )
    assert all("not-a-real-one" not in " ".join(c) for c in run.calls)


@pytest.mark.parametrize(
    ("repo", "name", "answers", "needle"),
    [
        ("other", "v0.1.6", {}, "not in release-tag-allowlist"),
        ("shipkit", "latest", {}, "does not match"),
        ("shipkit", "v0.1.6", {"/compare/main": (0, "diverged\n", "")}, "not on"),
        ("shipkit", "v0.1.6", {"git/ref/tags/": (0, "{}", "")}, "already exists"),
    ],
)
def test_tag_refusals(repo: str, name: str, answers: dict, needle: str) -> None:
    with pytest.raises(rp.Refused, match=needle):
        rp.tag(repo, name, None, run=FakeRun(_tag_answers(**answers)), token="x" * 8)


def test_tag_rejects_short_sha() -> None:
    with pytest.raises(rp.Refused, match="40-hex"):
        rp.tag(
            "shipkit", "v0.1.6", "abc123", run=FakeRun(_tag_answers()), token="x" * 8
        )


def test_real_allowlist_loads() -> None:
    assert "shipkit" in rp.load_allowlist()


def test_publish_refuses_redirected_push_url() -> None:
    answers = {
        "get-url --push": (0, "git@github.com:someone/else.git\n", ""),
        **_publish_answers(),
    }
    with pytest.raises(rp.Refused, match="ray-manaloto"):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))


def test_publish_refuses_ci_definition_changes() -> None:
    answers = _publish_answers(
        **{"diff --name-only": (0, ".github/workflows/ci.yml\n", "")}
    )
    with pytest.raises(rp.Refused, match="CI definitions"):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))


def test_publish_refuses_local_hooks_path() -> None:
    answers = {"--get core.hooksPath": (0, "/dev/null\n", ""), **_publish_answers()}
    with pytest.raises(rp.Refused, match="hooksPath"):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))


def test_publish_refuses_branch_ruleset() -> None:
    answers = _publish_answers(**{"/rules/branches/": (0, '[{"type":"update"}]', "")})
    with pytest.raises(rp.Refused, match="ruleset"):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))


def test_publish_refuses_multiple_push_urls() -> None:
    answers = {
        "get-url --push": (
            0,
            "git@github.com:ray-manaloto/dotfiles-v2.git\ngit@github.com:someone/else.git\n",
            "",
        ),
        **_publish_answers(),
    }
    with pytest.raises(rp.Refused, match="exactly one"):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))


@pytest.mark.parametrize(
    "listed",
    [
        (0, "global\tdisabled\thk-pre-push\n", ""),
        # Some other pre-push hook does not stand in for the managed one.
        (0, "global\tgh-doctor-pre-push\nhook from hookdir\n", ""),
        (0, "global\tdisabled\thk-pre-push\nglobal\tgh-doctor-pre-push\n", ""),
    ],
)
def test_publish_refuses_without_the_managed_pre_push_hook(listed) -> None:
    answers = _publish_answers(**{"hook list": listed})
    with pytest.raises(
        rp.Refused, match="managed pre-push hook 'hk-pre-push' is not enabled"
    ):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))


@pytest.mark.parametrize(
    "listed",
    [
        "global\thk-pre-push\n",
        "global\thk-pre-push\nglobal\tdisabled\treview-pre-push\n",
        "global\thk-pre-push\nlocal\treview-pre-push\n",
    ],
)
def test_publish_refuses_without_the_review_pre_push_hook(listed) -> None:
    # The upload review is its own hook; hk alone does not check it.
    answers = _publish_answers(**{"hook list": (0, listed, "")})
    with pytest.raises(
        rp.Refused, match="managed pre-push hook 'review-pre-push' is not enabled"
    ):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))


@pytest.mark.parametrize(
    ("listed", "reason"),
    [
        (
            (129, "", "usage: git hook run [--ignore-missing] <hook-name>\n"),
            "usage: git hook run",
        ),
        (
            (1, "", "warning: no hooks found for event 'pre-push'"),
            "warning: no hooks found",
        ),
    ],
)
def test_publish_names_the_git_version_when_hook_list_fails(listed, reason) -> None:
    answers = _publish_answers(
        **{"hook list": listed, "--version": (0, "git version 2.35.1\n", "")}
    )
    with pytest.raises(rp.Refused) as refused:
        rp.publish("/w", "g17-proof", run=FakeRun(answers))
    message = str(refused.value)
    assert f"exited {listed[0]} under git version 2.35.1 ({reason}" in message
    assert "is not enabled" not in message


def test_publish_compares_ci_trees_against_the_fetched_default_tip() -> None:
    run = FakeRun(_publish_answers())
    rp.publish("/w", "g17-proof", run=run)
    diff = next(c for c in run.calls if "--no-renames" in c)
    assert f"refs/proof-publish/{os.getpid()}" in diff and SHA in diff
    assert not any("..." in part for part in diff)
    assert diff[-3:] == ["--", ".github/workflows", ".github/actions"]


def test_every_gh_api_call_pins_github_com_and_drops_host_overrides(
    monkeypatch,
) -> None:
    for key in ("GH_HOST", "GH_ENTERPRISE_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.setenv(key, "x")
    run = FakeRun(_publish_answers())
    rp.publish("/w", "g17-proof", run=run)
    gh = [
        (c, e)
        for c, e in zip(run.calls, run.envs, strict=True)
        if c[:2] == ["gh", "api"]
    ]
    assert gh
    for cmd, env in gh:
        assert cmd[2:4] == ["--hostname", "github.com"]
        assert env is not None and not set(env) & {
            "GH_HOST",
            "GH_ENTERPRISE_TOKEN",
            "GITHUB_TOKEN",
            "GH_TOKEN",
        }


def test_publish_reads_changed_paths_nul_delimited() -> None:
    answers = {
        "--no-renames -z": (0, "docs/a.md\0.github/workflows/caf\u00e9.yml\0", ""),
        **_publish_answers(),
    }
    with pytest.raises(rp.Refused, match="CI definitions"):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))


def test_publish_pins_home_and_drops_config_redirects(monkeypatch) -> None:
    monkeypatch.setenv("HOME", "/tmp/attacker-home")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/tmp/attacker-xdg")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/tmp/attacker-gitconfig")
    run = FakeRun(_publish_answers())
    rp.publish("/w", "g17-proof", run=run)
    push_env = next(e for c, e in zip(run.calls, run.envs, strict=True) if "push" in c)
    assert push_env is not None
    assert push_env["HOME"] != "/tmp/attacker-home"
    assert "XDG_CONFIG_HOME" not in push_env
    assert "GIT_CONFIG_GLOBAL" not in push_env


def test_every_call_carries_the_pinned_environment(monkeypatch) -> None:
    monkeypatch.setenv("HOME", "/tmp/attacker-home")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_COMMON_DIR", "/tmp/attacker-common")
    run = FakeRun(_publish_answers())
    rp.publish("/w", "g17-proof", run=run)
    assert run.envs
    for env in run.envs:
        assert env is not None
        assert env["HOME"] != "/tmp/attacker-home"
        assert not any(k.startswith("GIT_") for k in env)


def test_a_guest_publishes_through_the_lease_wrapper_or_not_at_all(
    tmp_path, monkeypatch
) -> None:
    shim = _tool(tmp_path / ".config/agent-secrets/bin/gh")
    _resolver_home(tmp_path, monkeypatch, lambda home: "/nowhere")
    monkeypatch.setenv("DOTFILES_GUEST_GH", str(shim))
    run = FakeRun(_publish_answers())
    rp.publish("/w", "g17-proof", run=run)
    # By its path, so a wrapper lost on the way fails instead of a gh further down PATH answering. Its folder is the
    # guest agent's, so it stays off PATH, where it could also replace git.
    assert {c[0] for c in run.calls} == {"git", str(shim)}
    for env in run.envs:
        assert env is not None
        assert env["DOTFILES_GH_REQUIRE_LEASE"] == "1"
        assert "PATH" not in env  # as _sanitized_env gave it
    shim.chmod(0o600)
    run = FakeRun(_publish_answers())
    with pytest.raises(rp.Refused, match="lease wrapper"):
        rp.publish("/w", "g17-proof", run=run)
    assert run.calls == []


def test_release_tag_pins_host_and_injects_only_the_lease_token(monkeypatch) -> None:
    for key in ("GH_HOST", "GH_ENTERPRISE_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.setenv(key, "x")
    monkeypatch.setenv("GH_TOKEN", "ambient")
    repos = rp.load_allowlist()
    key = next(iter(repos))
    entry = repos[key]
    name = "v1.0.0"
    if not rp.re.fullmatch(entry["tag_pattern"], name):
        pytest.skip("allowlist tag pattern differs from the sample name")
    run = FakeRun(
        {
            "--jq .default_branch": (0, "main\n", ""),
            "--jq .status": (0, "identical\n", ""),
            "git/ref/tags": (1, "", "Not Found"),
            "--jq .sha": (0, "b" * 40 + "\n", ""),
        }
    )
    rp.tag(key, name, SHA, run=run, token="lease-token")
    assert run.calls
    for cmd, env in zip(run.calls, run.envs, strict=True):
        assert cmd[2:4] == ["--hostname", "github.com"]
        assert env is not None
        assert env["GH_TOKEN"] == "lease-token"
        assert not {"GH_HOST", "GH_ENTERPRISE_TOKEN", "GITHUB_TOKEN"} & set(env)


@pytest.mark.parametrize(
    "line",
    [
        "local\tcredential.helper store",
        "worktree\tcore.hookspath /tmp/evil",
        "local\tcore.sshcommand ssh -o ProxyCommand=x",
        "local\thttp.proxy http://127.0.0.1:1",
        "local\turl.git@evil:.insteadof git@github.com:",
        "local\thook.hk-pre-push.enabled false",
        "worktree\thook.evil.event pre-push",
        "local\tremote.origin.pushurl git@github.com:someone/else.git",
    ],
)
def test_publish_refuses_repo_scoped_config_that_redirects_the_push(line: str) -> None:
    answers = _publish_answers(**{"--show-scope": (0, line + "\n", "")})
    with pytest.raises(rp.Refused, match="git config sets"):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))


def test_publish_allows_global_scope_credential_helpers() -> None:
    answers = _publish_answers(
        **{
            "--show-scope": (
                0,
                "global\tcredential.helper !gh auth git-credential\n",
                "",
            )
        }
    )
    assert "g17-proof" in rp.publish("/w", "g17-proof", run=FakeRun(answers))


def test_release_tag_keeps_the_allowlisted_token_on_guests(monkeypatch) -> None:
    monkeypatch.setenv("GH_CONFIG_DIR", "/tmp/evil")
    monkeypatch.setenv("SSL_CERT_FILE", "/tmp/evil.pem")
    key = next(iter(rp.load_allowlist()))
    run = FakeRun(
        {
            "--jq .default_branch": (0, "main\n", ""),
            "--jq .status": (0, "identical\n", ""),
            "git/ref/tags": (1, "", "Not Found"),
            "--jq .sha": (0, "b" * 40 + "\n", ""),
        }
    )
    if not re.fullmatch(rp.load_allowlist()[key]["tag_pattern"], "v1.0.0"):
        pytest.skip("allowlist tag pattern differs from the sample name")
    rp.tag(key, "v1.0.0", SHA, run=run, token="lease-token")
    assert all(call[0] == "/trusted/bin/gh" for call in run.calls)
    for env in run.envs:
        assert env is not None
        assert env["DOTFILES_GH_TOKEN_OVERRIDE"] == "1"
        assert not {"GH_CONFIG_DIR", "SSL_CERT_FILE"} & set(env)


def test_publish_refuses_when_ruleset_lookup_fails_even_with_404() -> None:
    answers = _publish_answers(
        **{"/rules/branches/": (1, "", "gh: Not Found (HTTP 404)")}
    )
    with pytest.raises(rp.Refused, match="fail closed"):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))


@pytest.mark.parametrize(
    "graphql",
    [
        (
            0,
            '{"data":{"repository":{"branchProtectionRules":{"pageInfo":{"hasNextPage":false},"nodes":[{"pattern":"*-proof"}]}}}}',
            "",
        ),
    ],
)
def test_publish_refuses_a_branch_matching_a_legacy_protection_pattern(graphql) -> None:
    with pytest.raises(rp.Refused, match="legacy branch protection"):
        rp.publish("/w", "g17-proof", run=FakeRun(_publish_answers(graphql=graphql)))


@pytest.mark.parametrize("graphql", [(1, "", "HTTP 502"), (0, "not json", "")])
def test_publish_fails_closed_when_legacy_protection_is_unreadable(graphql) -> None:
    with pytest.raises(rp.Refused, match="fail closed"):
        rp.publish("/w", "g17-proof", run=FakeRun(_publish_answers(graphql=graphql)))


def test_publish_fails_closed_when_there_are_more_than_one_page_of_legacy_rules() -> (
    None
):
    page = '{"data":{"repository":{"branchProtectionRules":{"pageInfo":{"hasNextPage":true},"nodes":[]}}}}'
    with pytest.raises(rp.Refused, match="fail closed"):
        rp.publish(
            "/w", "g17-proof", run=FakeRun(_publish_answers(graphql=(0, page, "")))
        )


def _resolver_home(tmp_path, monkeypatch, answer):
    """A fake account home with a mise binary; `mise which` answers `answer(home)` and its call is recorded."""
    monkeypatch.undo()  # the autouse stub would hide the real resolver
    monkeypatch.setattr(rp, "_resolved", {})
    monkeypatch.delenv("MISE_DATA_DIR", raising=False)
    monkeypatch.setattr(rp, "_sanitized_env", lambda: {"HOME": str(tmp_path)})
    mise = tmp_path / ".local/bin/mise"
    mise.parent.mkdir(parents=True)
    mise.write_text("#!/bin/sh\n")
    mise.chmod(0o755)
    seen: list[tuple] = []

    def fake_run(cmd, *, env=None, check=True):
        seen.append((list(cmd), env))
        return subprocess.CompletedProcess(cmd, 0, answer(tmp_path), "")

    monkeypatch.setattr(rp, "_run", fake_run)
    return seen


def _tool(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_resolve_tool_accepts_the_mise_install_tree_with_a_fixed_env(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("PATH", "/tmp/evil")
    monkeypatch.setenv("MISE_CONFIG_DIR", "/tmp/evil")
    good = _tool(tmp_path / ".local/share/mise/installs/gh/1/bin/gh")
    seen = _resolver_home(tmp_path, monkeypatch, lambda home: str(good))
    assert rp._resolve_tool("gh") == str(good.resolve())
    cmd, env = seen[0]
    assert cmd[1:] == ["-C", str(tmp_path), "which", "gh"]
    assert env == {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "MISE_DATA_DIR": f"{tmp_path}/.local/share/mise",
    }


@pytest.mark.parametrize(
    "where",
    [
        "/tmp/evil/gh",
        ".local/share/mise-evil/gh",  # prefix collision with the trusted root
        "",  # empty `mise which` output
    ],
)
def test_resolve_tool_refuses_untrusted_answers(tmp_path, monkeypatch, where) -> None:
    def answer(home):
        if where.startswith("/") or not where:
            return where
        return str(_tool(home / where))

    _resolver_home(tmp_path, monkeypatch, answer)
    with pytest.raises(rp.Refused, match="trusted install roots"):
        rp._resolve_tool("gh")


def test_resolve_tool_refuses_a_symlink_out_of_the_root(tmp_path, monkeypatch) -> None:
    evil = _tool(tmp_path / "elsewhere/gh")
    link = tmp_path / ".local/share/mise/installs/gh/1/bin/gh"
    link.parent.mkdir(parents=True)
    link.symlink_to(evil)
    _resolver_home(tmp_path, monkeypatch, lambda home: str(link))
    with pytest.raises(rp.Refused, match="trusted install roots"):
        rp._resolve_tool("gh")


def test_resolve_tool_needs_a_trusted_mise(tmp_path, monkeypatch) -> None:
    _resolver_home(tmp_path, monkeypatch, lambda home: "")
    (tmp_path / ".local/bin/mise").unlink()
    monkeypatch.setattr(os.path, "isfile", lambda p: False)
    with pytest.raises(rp.Refused, match="trusted mise"):
        rp._resolve_tool("gh")


def test_the_tool_lookup_uses_the_callers_runner(tmp_path, monkeypatch) -> None:
    good = _tool(tmp_path / ".local/share/mise/installs/gh/1/bin/gh")
    _resolver_home(tmp_path, monkeypatch, lambda home: str(good))
    run = FakeRun({"which gh": (0, f"{good}\n", "")})
    rp.github_api("tok", run=run)
    assert run.calls[0][-2:] == ["which", "gh"]


def test_mint_token_runs_the_resolved_fnox_with_a_controlled_path() -> None:
    run = FakeRun({"lease create": (0, "export GH_TOKEN='tok'\n", "")})
    assert rp.mint_token("lease-x", run=run) == "tok"
    assert run.calls[0][0] == "/trusted/bin/fnox"
    assert "--no-daemon" in run.calls[0]
    assert run.calls[0].index("--no-daemon") < run.calls[0].index("lease")
    env = run.envs[0]
    assert env is not None and env["PATH"] == "/trusted/bin:/usr/bin:/bin"


def _split_resolver(monkeypatch, missing: str | None = None) -> None:
    """Each tool in its own install dir, as in the real mise tree; `missing` fails like an untrusted answer."""

    def resolve(name: str, **_) -> str:
        if name == missing:
            raise rp.Refused(
                f"{name} resolves to '', outside the trusted install roots"
            )
        return f"/trusted/{name}/bin/{name}"

    monkeypatch.setattr(rp, "_resolve_tool", resolve)


def test_mint_token_puts_only_the_resolved_doppler_dir_beside_fnox(monkeypatch) -> None:
    # fnox reads the App key through its Doppler provider, which runs the doppler CLI from PATH.
    _split_resolver(monkeypatch)
    monkeypatch.setenv("PATH", "/evil/bin:/usr/local/bin")
    run = FakeRun({"lease create": (0, "export GH_TOKEN='tok'\n", "")})
    assert rp.mint_token("lease-x", run=run) == "tok"
    assert run.calls[0][0] == "/trusted/fnox/bin/fnox"
    env = run.envs[0]
    assert env is not None
    assert env["PATH"] == "/trusted/fnox/bin:/trusted/doppler/bin:/usr/bin:/bin"


def test_mint_token_fails_closed_when_doppler_does_not_resolve(monkeypatch) -> None:
    _split_resolver(monkeypatch, missing="doppler")
    run = FakeRun({"lease create": (0, "export GH_TOKEN='tok'\n", "")})
    with pytest.raises(rp.Refused, match="doppler"):
        rp.mint_token("lease-x", run=run)
    assert run.calls == []


def test_release_tag_gh_env_keeps_only_the_gh_dir(monkeypatch) -> None:
    _split_resolver(monkeypatch)
    monkeypatch.setenv("PATH", "/evil/bin")
    repos = rp.load_allowlist()
    key = next(iter(repos))
    run = FakeRun(
        {
            "--jq .default_branch": (0, "main\n", ""),
            "--jq .status": (0, "identical\n", ""),
            "git/ref/tags": (1, "", "Not Found"),
            "--jq .sha": (0, "b" * 40 + "\n", ""),
        }
    )
    rp.tag(key, "v1.0.0", SHA, run=run, token="lease-token")
    assert run.calls
    for env in run.envs:
        assert env is not None and env["PATH"] == "/trusted/gh/bin:/usr/bin:/bin"


_INJECTION = (
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "NODE_OPTIONS",
    "NODE_PATH",
    "BASH_ENV",
    "ENV",
    "PERL5OPT",
    "RUBYOPT",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "GH_TOKEN",
    "GH_HOST",
    "GH_ANYTHING",
    "FNOX_CONFIG_DIR",
    "ALL_PROXY",
)


def test_credential_env_is_an_allowlist_without_injection_variables(
    monkeypatch,
) -> None:
    for key in _INJECTION:
        monkeypatch.setenv(key, "/tmp/evil")
    monkeypatch.setenv("LANG", "C.UTF-8")
    env = rp._sanitized_env()
    assert not set(env) & set(_INJECTION) - {"FNOX_CONFIG_DIR"}
    assert env["LANG"] == "C.UTF-8"
    # fnox reads the account's config directory, never the one the caller names.
    assert env["FNOX_CONFIG_DIR"] == f"{env['HOME']}/.config/fnox"
    assert set(env) <= rp.ENV_ALLOW | {"HOME", "FNOX_CONFIG_DIR"}


def test_credential_env_keeps_loopback_proxy_and_drops_node_variables(
    monkeypatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1055")
    monkeypatch.setenv("http_proxy", "localhost:3128")
    monkeypatch.setenv("NO_PROXY", "internal")
    monkeypatch.setenv("NODE_USE_ENV_PROXY", "1")
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/etc/ssl/ca.pem")
    env = rp._sanitized_env()
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:1055"
    assert env["http_proxy"] == "localhost:3128"
    assert env["NO_PROXY"] == "internal"
    assert not [k for k in env if k.startswith("NODE_")]


@pytest.mark.parametrize(
    ("name", "value", "why"),
    [
        ("HTTPS_PROXY", "http://proxy.example.com:3128", "non-loopback proxy"),
        ("HTTP_PROXY", "http://10.0.0.5:8080", "non-loopback proxy"),
        ("https_proxy", "evil.example:1", "non-loopback proxy"),
        ("HTTPS_PROXY", "http://127.0.0.1.evil.example:1055", "non-loopback proxy"),
        ("HTTPS_PROXY", "ftp://127.0.0.1:1055", "unsupported proxy scheme"),
        ("HTTPS_PROXY", "http://user@evil.example:1055", "plain loopback proxy URL"),
        (
            "HTTPS_PROXY",
            "http://evil.example\\@127.0.0.1:1055",
            "plain loopback proxy URL",
        ),
        ("HTTPS_PROXY", "http://127.0.0.1:1055 evil", "plain loopback proxy URL"),
    ],
)
def test_credential_env_refuses_a_non_loopback_proxy(
    monkeypatch, name: str, value: str, why: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(rp.Refused, match=why):
        rp._sanitized_env()


@pytest.mark.parametrize(
    ("pattern", "branch", "expected"),
    [
        ("a/**/b-proof", "a/b-proof", True),
        ("a/**/b-proof", "a/x/y/b-proof", True),
        ("a/*/b-proof", "a/b-proof", False),
        ("a/*", "a/x/y", False),
        ("a/**", "a/x/y", True),
        ("g1?-proof", "g17-proof", True),
        ("g[0-9]-proof", "g7-proof", True),
        ("g[!0-9]-proof", "g7-proof", False),
        ("main", "main2", False),
    ],
)
def test_github_branch_pattern_semantics(pattern, branch, expected) -> None:
    assert rp._github_pattern_matches(pattern, branch) is expected


def test_publish_refuses_a_double_star_rule_that_python_fnmatch_misses() -> None:
    answers = _publish_answers(
        graphql=(
            0,
            '{"data":{"repository":{"branchProtectionRules":{"pageInfo":{"hasNextPage":false},'
            '"nodes":[{"pattern":"a/**/b-proof"}]}}}}',
            "",
        )
    )
    with pytest.raises(rp.Refused, match="legacy branch protection"):
        rp.publish("/w", "a/b-proof", run=FakeRun(answers))


def test_publish_refuses_a_pattern_it_cannot_interpret() -> None:
    answers = _publish_answers(
        graphql=(
            0,
            '{"data":{"repository":{"branchProtectionRules":{"pageInfo":{"hasNextPage":false},'
            '"nodes":[{"pattern":"g[[:alpha:]]-proof"}]}}}}',
            "",
        )
    )
    with pytest.raises(rp.Refused, match="cannot interpret"):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))


def test_publish_checks_every_commit_in_the_range_for_ci_paths() -> None:
    # The end trees are identical (add then revert), so only the per-commit history shows the workflow.
    answers = {
        "log --format= --name-only": (0, ".github/workflows/x.yml\0", ""),
        **_publish_answers(),
    }
    with pytest.raises(rp.Refused, match="CI definitions"):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))
    run = FakeRun(_publish_answers())
    rp.publish("/w", "g17-proof", run=run)
    log = next(c for c in run.calls if "log" in c)
    assert f"refs/proof-publish/{os.getpid()}..{SHA}" in log
    assert log[-3:] == ["--", ".github/workflows", ".github/actions"]
    # A pathspec simplifies history: without --full-history a merge of an add-then-revert branch hides it.
    assert "--full-history" in log


def test_gh_and_fnox_env_drops_the_ssh_agent(monkeypatch) -> None:
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    base = rp._sanitized_env()
    assert base["SSH_AUTH_SOCK"] == "/tmp/agent.sock"  # git over ssh still gets it
    assert "SSH_AUTH_SOCK" not in rp._tool_env(base, "/x/bin/gh")


@pytest.mark.parametrize(
    ("pattern", "why"),
    [
        ("v[0-9]+$", "anchored"),
        ("^v[0-9]+", "anchored"),
        ("^v[0-9]+\\$", "anchored"),
        ("^v(1$", "does not compile"),
        (7, "anchored"),
    ],
)
def test_allowlist_refuses_an_unanchored_or_uncompilable_tag_pattern(
    tmp_path, pattern, why
) -> None:
    path = tmp_path / "allow.json"
    entry = {"repository": "ray-manaloto/x", "tag_pattern": pattern, "lease": "gh-x"}
    path.write_text(json.dumps({"repos": {"x": entry}}), encoding="utf-8")
    with pytest.raises(rp.Refused, match=why):
        rp.load_allowlist(path)


def test_allowlist_accepts_a_pattern_ending_in_an_escaped_backslash(tmp_path) -> None:
    path = tmp_path / "allow.json"
    entry = {"repository": "ray-manaloto/x", "tag_pattern": "^v\\\\$", "lease": "gh-x"}
    path.write_text(json.dumps({"repos": {"x": entry}}), encoding="utf-8")
    assert "x" in rp.load_allowlist(path)


def test_resolve_tool_uses_only_the_exact_guest_lease_shim_for_lease_callers(
    tmp_path, monkeypatch
) -> None:
    shim = _tool(tmp_path / ".config/agent-secrets/bin/gh")
    seen = _resolver_home(tmp_path, monkeypatch, lambda home: "/nowhere")
    monkeypatch.setenv("DOTFILES_GUEST_GH", str(shim))
    assert rp._resolve_tool("gh", guest_lease=True) == str(shim)
    assert seen == []  # no mise lookup: the real gh has no token in a guest
    monkeypatch.setattr(rp, "_resolved", {})
    # release:tag mints a more privileged token and never takes the agent-writable shim.
    with pytest.raises(rp.Refused):
        rp._resolve_tool("gh")
    # An unusable shim is refused: the lookup never goes on to the real gh.
    shim.chmod(0o600)
    with pytest.raises(rp.Refused, match="lease wrapper"):
        rp._resolve_tool("gh", guest_lease=True)
    # So is a forged variable naming another program.
    other = _tool(tmp_path / "other/gh")
    monkeypatch.setenv("DOTFILES_GUEST_GH", str(other))
    monkeypatch.setattr(rp, "_resolved", {})
    with pytest.raises(rp.Refused, match="lease wrapper"):
        rp._resolve_tool("gh", guest_lease=True)


def test_tool_env_gives_the_guest_shim_mise_and_the_guest_data_dir(
    monkeypatch,
) -> None:
    monkeypatch.setenv("DOTFILES_GUEST_GH", "/home/dev/.config/agent-secrets/bin/gh")
    monkeypatch.setenv("MISE_DATA_DIR", "/opt/mise")
    env = rp._tool_env({}, "/home/dev/.config/agent-secrets/bin/gh")
    assert env["PATH"].split(":")[:2] == [
        "/home/dev/.config/agent-secrets/bin",
        "/usr/local/bin",
    ]
    assert env["MISE_DATA_DIR"] == "/opt/mise"
    assert env["DOTFILES_GH_REQUIRE_LEASE"] == "1"
    assert "MISE_DATA_DIR" not in rp._tool_env({}, "/opt/mise/installs/gh/1/bin/gh")


def test_publish_dry_run_stops_before_the_push() -> None:
    run = FakeRun(_publish_answers())
    assert "dry run" in rp.publish("/w", "g17-proof", run=run, dry_run=True)
    assert not [c for c in run.calls if "push" in c]


def test_publish_refuses_a_configured_origin_url_naming_another_repository() -> None:
    answers = _publish_answers(
        **{
            "--get-all remote.origin.url": (
                0,
                "local\thttps://github.com/ray-manaloto/dotfiles-v2.git\n"
                "local\thttps://github.com/someone/else.git\n",
                "",
            )
        }
    )
    with pytest.raises(
        rp.Refused, match=re.escape("a URL outside github.com/ray-manaloto, not")
    ):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))
    answers["--get-all remote.origin.url"] = (
        0,
        "local\tgit@github.com:ray-manaloto/else.git\n",
        "",
    )
    with pytest.raises(
        rp.Refused,
        match=re.escape("github.com/ray-manaloto/else, not ray-manaloto/dotfiles-v2"),
    ):
        rp.publish("/w", "g17-proof", run=FakeRun(answers))


def test_publish_refusal_never_prints_a_written_origin_url() -> None:
    secret = "not" + "-a-real-one"
    answers = _publish_answers(
        **{
            "--get-all remote.origin.url": (
                0,
                f"local\thttps://agent:{secret}@git.example.invalid/x.git\n",
                "",
            )
        }
    )
    with pytest.raises(
        rp.Refused, match=re.escape("a URL outside github.com")
    ) as refused:
        rp.publish("/w", "g17-proof", run=FakeRun(answers))
    assert secret not in str(refused.value)


class RealClone:
    """Runs git for real in a scratch clone with an isolated global config; answers gh and network calls.

    publish() passes its credential env (the account HOME, so the real ~/.gitconfig); the clone's own
    env replaces it so the test reads only the scratch global config.
    """

    def __init__(self, top: Path, env: dict[str, str]) -> None:
        self.top, self.env = top, env
        self.gh = FakeRun(_publish_answers())
        self.pushes: list[list[str]] = []

    def __call__(self, cmd, *, env=None, check=True):
        cmd = list(cmd)
        if cmd[0] == "gh":
            return self.gh(cmd, env=env, check=check)
        if "push" in cmd:
            self.pushes.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if "ls-remote" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if "fetch" in cmd:  # +refs/heads/main:<private ref> -> the clone's own main
            dst = cmd[-1].split(":", 1)[1]
            cmd = ["git", "-C", str(self.top), "update-ref", dst, "refs/heads/main"]
        proc = subprocess.run(
            cmd, capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL
        )
        if check and proc.returncode != 0:
            raise rp.Refused(proc.stderr)
        return proc


@pytest.fixture
def real_clone(tmp_path: Path) -> RealClone:
    home = tmp_path / "home"
    home.mkdir()
    gitconfig = home / ".gitconfig"
    # hk installs its hooks as global `hook.<name>` config, so a clone has no hooks/pre-push file.
    gitconfig.write_text(
        '[hook "hk-pre-push"]\n\tevent = pre-push\n\tcommand = true\n'
        '[hook "review-pre-push"]\n\tevent = pre-push\n\tcommand = true\n'
        "[user]\n\tname = T\n\temail = t@example.invalid\n"
    )
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": str(gitconfig),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    top = tmp_path / "clone"
    for cmd in (
        ["git", "init", "-q", "-b", "main", str(top)],
        ["git", "-C", str(top), "commit", "-q", "--allow-empty", "-m", "init"],
        # Every clone sets this key in its local config: the case that refused every clone.
        [
            "git",
            "-C",
            str(top),
            "remote",
            "add",
            "origin",
            "https://github.com/ray-manaloto/dotfiles-v2.git",
        ],
    ):
        subprocess.run(cmd, check=True, env=env, capture_output=True)
    return RealClone(top.resolve(), env)


def _git_config(clone: RealClone, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(clone.top), "config", *args],
        check=True,
        env=clone.env,
        capture_output=True,
    )


def test_publish_accepts_a_real_clone_with_a_local_origin_url_and_global_hooks(
    real_clone: RealClone,
) -> None:
    message = rp.publish(str(real_clone.top), "g17-proof", run=real_clone)
    assert "ray-manaloto/dotfiles-v2 g17-proof" in message
    assert len(real_clone.pushes) == 1


def test_publish_dry_run_on_a_real_clone_pushes_nothing(real_clone: RealClone) -> None:
    assert "dry run" in rp.publish(
        str(real_clone.top), "g17-proof", run=real_clone, dry_run=True
    )
    assert real_clone.pushes == []


def test_publish_refuses_a_real_clone_whose_written_origin_is_rewritten_to_github(
    real_clone: RealClone,
) -> None:
    # A global insteadOf makes `remote get-url` print the github URL; the written value still points elsewhere.
    _git_config(
        real_clone,
        "--file",
        real_clone.env["GIT_CONFIG_GLOBAL"],
        "url.https://github.com/ray-manaloto/dotfiles-v2.git.insteadOf",
        "https://example.invalid/x.git",
    )
    _git_config(real_clone, "remote.origin.url", "https://example.invalid/x.git")
    with pytest.raises(rp.Refused, match=r"remote\.origin\.url"):
        rp.publish(str(real_clone.top), "g17-proof", run=real_clone)
    assert real_clone.pushes == []


@pytest.mark.parametrize(
    ("key", "value", "needle"),
    [
        ("hook.hk-pre-push.enabled", "false", "hook.hk-pre-push.enabled"),
        (
            "remote.origin.pushurl",
            "https://github.com/someone/else.git",
            "ray-manaloto",
        ),
    ],
)
def test_publish_refuses_a_real_clone_with_repo_scoped_overrides(
    real_clone: RealClone, key: str, value: str, needle: str
) -> None:
    _git_config(real_clone, key, value)
    with pytest.raises(rp.Refused, match=needle):
        rp.publish(str(real_clone.top), "g17-proof", run=real_clone)
    assert real_clone.pushes == []


def test_publish_refuses_a_real_clone_without_any_pre_push_hook(
    real_clone: RealClone,
) -> None:
    Path(real_clone.env["GIT_CONFIG_GLOBAL"]).write_text(
        "[user]\n\tname = T\n\temail = t@example.invalid\n"
    )
    with pytest.raises(rp.Refused, match="managed pre-push hook"):
        rp.publish(str(real_clone.top), "g17-proof", run=real_clone)


def test_publish_refuses_a_real_clone_with_only_an_unmanaged_pre_push_hook(
    real_clone: RealClone,
) -> None:
    Path(real_clone.env["GIT_CONFIG_GLOBAL"]).write_text(
        "[user]\n\tname = T\n\temail = t@example.invalid\n"
        '[hook "other"]\n\tevent = pre-push\n\tcommand = true\n'
    )
    hook = Path(real_clone.top) / ".git/hooks/pre-push"
    hook.write_text("#!/bin/sh\nexit 0\n")
    hook.chmod(0o755)
    with pytest.raises(rp.Refused, match="managed pre-push hook"):
        rp.publish(str(real_clone.top), "g17-proof", run=real_clone)
    assert real_clone.pushes == []
