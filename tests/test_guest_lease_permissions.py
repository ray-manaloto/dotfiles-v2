"""guest-lease-permissions: the decisions that compare lease tables, installation, App and guest mints."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "guest_lease_permissions", REPO_ROOT / "tasks/py/guest_lease_permissions.py"
)
assert _spec and _spec.loader
glp = importlib.util.module_from_spec(_spec)
sys.modules["guest_lease_permissions"] = glp
_spec.loader.exec_module(glp)

DECLARED = {
    "contents": "write",
    "pull_requests": "write",
    "workflows": "write",
    "issues": "write",
    "actions": "read",
    "checks": "read",
    "statuses": "read",
}
INSTALLATION = {**DECLARED, "metadata": "read"}
# Split so secret scanners never see a token-shaped literal.
FAKE_TOKEN = "ghs" + "_" + "not-a-real-one"


def _lease(perms: dict, **over: str) -> dict:
    base = {
        "type": "github-app",
        "app_id": "1",
        "installation_id": "7",
        "env_var": "GH_TOKEN",
        "duration": "1h",
        "permissions": perms,
    }
    return {**base, **over}


def test_project_coverage_requires_matching_single_repo_leases(tmp_path: Path) -> None:
    registry = tmp_path / "guest-ports.json"
    registry.write_text('[{"guest":"dotfiles-v2"},{"guest":"proj-new-project"}]')
    leases = {"gh-dotfiles-v2": {"repositories": ["dotfiles-v2"]}}
    for repos in (None, ["other"], ["new-project", "other"]):
        if repos:
            leases["gh-new-project"] = {"repositories": repos}
        errors = glp.check_projects(leases, registry)
        assert len(errors) == 1 and "[leases.gh-new-project]" in errors[0]
    leases["gh-new-project"] = {"repositories": ["new-project"]}
    assert glp.check_projects(leases, registry) == []
    for invalid in ("invalid", "[]", "[{}]"):
        registry.write_text(invalid)
        assert glp.check_projects(leases, registry)


def test_static_accepts_identical_tables_and_names_drift() -> None:
    leases = {"gh-dotfiles-v2": _lease(DECLARED), "gh-kb": _lease(DECLARED)}
    assert glp.check_static(leases) == []
    drifted = {
        "gh-dotfiles-v2": _lease(DECLARED),
        "gh-kb": _lease(
            {**DECLARED, "administration": "read", "issues": "read"}, duration="2h"
        ),
        "gh-old": _lease({k: v for k, v in DECLARED.items() if k != "issues"}),
    }
    errors = "\n".join(glp.check_static(drifted))
    assert "[leases.gh-kb] duration = '2h'" in errors
    assert "[leases.gh-kb.permissions] extra administration = 'read'" in errors
    assert "[leases.gh-kb.permissions] issues = 'read' (expected 'write')" in errors
    assert "[leases.gh-old.permissions] missing issues = 'write'" in errors


def test_static_requires_issues_write_on_the_reference() -> None:
    no_issues = {k: v for k, v in DECLARED.items() if k != "issues"}
    errors = glp.check_static({"gh-dotfiles-v2": _lease(no_issues)})
    assert errors == [
        "guest-lease-permissions: [leases.gh-dotfiles-v2.permissions] issues = None (expected 'write')"
    ]


def test_layers_flag_each_disagreement() -> None:
    assert glp.check_layers(DECLARED, INSTALLATION, INSTALLATION, "7") == []
    # (a) the leases ask for more than the installation grants: every mint 422s.
    over = glp.check_layers(DECLARED, *[{**INSTALLATION, "issues": "read"}] * 2, "7")
    assert len(over) == 1 and "(a) leases request issues=write" in over[0]
    # (b) the installation grants what no lease requests (today's main): silently dropped.
    lacking = {k: v for k, v in DECLARED.items() if k != "issues"}
    dropped = glp.check_layers(lacking, INSTALLATION, INSTALLATION, "7")
    assert (
        len(dropped) == 1 and "(b) the installation grants issues=write" in dropped[0]
    )
    # (c) the App changed but the installation has not accepted: a Review request is pending.
    pending = glp.check_layers(
        DECLARED, INSTALLATION, {**INSTALLATION, "pages": "read"}, "7"
    )
    assert len(pending) == 1 and "(c)" in pending[0]
    assert "settings/installations/7" in pending[0]


def _guest(state: Path, name: str, repo: str, sidecar: object | None) -> Path:
    reg = state / name
    reg.mkdir(parents=True)
    (reg / "repo").write_text(f"{repo}\n")
    (reg / "gh-token").write_text(FAKE_TOKEN)
    if sidecar is not None:
        (reg / "gh-token.permissions.json").write_text(json.dumps(sidecar))
    return reg


def test_guests_need_a_matching_sidecar_and_a_working_token(tmp_path: Path) -> None:
    seen: list[tuple[str, str]] = []

    def fetch(url: str, token: str) -> int:
        seen.append((url, token))
        return 403 if "/blocked/" in url else 200

    good = {"lease": "gh-good", "source": "requested", "permissions": DECLARED}
    _guest(tmp_path, "proj-good", "ray-manaloto/good", good)
    _guest(tmp_path, "proj-missing", "ray-manaloto/missing", None)
    stale = {
        "lease": "gh-stale",
        "source": "requested",
        "permissions": {"contents": "write"},
    }
    _guest(tmp_path, "proj-stale", "ray-manaloto/stale", stale)
    blocked = {"lease": "gh-blocked", "source": "requested", "permissions": DECLARED}
    _guest(tmp_path, "proj-blocked", "ray-manaloto/blocked", blocked)
    wrong = {"lease": "gh-other", "source": "requested", "permissions": DECLARED}
    _guest(tmp_path, "proj-wrong", "ray-manaloto/wrong", wrong)

    errors, passed = glp.check_guests(tmp_path, DECLARED, fetch)
    assert passed == ["proj-good"]
    text = "\n".join(errors)
    assert "proj-missing: no readable gh-token.permissions.json" in text
    assert "proj-stale: the last mint requested a different set" in text
    assert (
        "proj-blocked: its own token reads ray-manaloto/blocked with issues HTTP 403, actions HTTP 403"
        in text
    )
    assert (
        "proj-wrong: gh-token.permissions.json does not describe lease gh-wrong" in text
    )
    # Only guests whose sidecar matches are probed, each with its own token.
    assert sorted(u for u, _ in seen) == sorted(
        f"https://api.github.com/repos/ray-manaloto/{repo}/{path}"
        for repo in ("blocked", "good")
        for path in glp.PROBES.values()
    )
    assert {t for _, t in seen} == {FAKE_TOKEN}
    assert FAKE_TOKEN not in text


def _config(tmp_path: Path, perms: dict) -> Path:
    lines = [
        '[leases.gh-dotfiles-v2]\ntype = "github-app"\napp_id = "1"\ninstallation_id = "7"\n',
        "[leases.gh-dotfiles-v2.permissions]\n",
        *(f'{k} = "{v}"\n' for k, v in perms.items()),
    ]
    path = tmp_path / "agents.toml"
    path.write_text("".join(lines))
    return path


@pytest.mark.parametrize(
    ("installation", "rc", "needle"),
    [
        (INSTALLATION, 0, "lease tables, installation and App agree"),
        # The App and installation gained a grant no lease requests yet (issues on main before this change).
        (
            {**INSTALLATION, "pages": "read"},
            1,
            "(b) the installation grants pages=read",
        ),
    ],
)
def test_live_reports_red_for_a_dropped_grant(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    installation: dict,
    rc: int,
    needle: str,
) -> None:
    def gh(path: str) -> dict:
        if path.startswith("/orgs/"):
            return {"installations": [{"id": 7, "permissions": installation}]}
        return {"permissions": installation}

    assert (
        glp.run_live(
            _config(tmp_path, DECLARED),
            tmp_path / "none",
            gh=gh,
            fetch=lambda u, t: 200,
        )
        == rc
    )
    out = capsys.readouterr()
    assert needle in out.out + out.err


def test_live_warns_when_the_installation_is_unreadable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def gh(path: str) -> dict:
        raise RuntimeError("HTTP 403: Must be an organization owner")

    assert (
        glp.run_live(
            _config(tmp_path, DECLARED),
            tmp_path / "none",
            gh=gh,
            fetch=lambda u, t: 200,
        )
        == 0
    )
    assert (
        "WARN guest-lease-permissions: installation permissions unreadable"
        in capsys.readouterr().out
    )


@pytest.mark.parametrize(
    "error", [FileNotFoundError("gh"), RuntimeError("HTTP 403: Must be an org owner")]
)
def test_live_warns_on_an_unreadable_app_or_missing_gh(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    """A missing gh is a WARN, not a traceback; the installation layers still run without the App."""

    def gh(path: str) -> dict:
        if path.startswith("/orgs/"):
            return {
                "installations": [
                    {"id": 7, "permissions": {**INSTALLATION, "pages": "read"}}
                ]
            }
        raise error

    rc = glp.run_live(
        _config(tmp_path, DECLARED), tmp_path / "none", gh=gh, fetch=lambda u, t: 200
    )
    out = capsys.readouterr()
    assert "App permissions unreadable" in out.out
    # (b) still fails: an unreadable App never downgrades the installation layers to a pass.
    assert rc == 1 and "(b) the installation grants pages=read" in out.err


def test_guests_skip_the_writers_own_dot_folders(tmp_path: Path) -> None:
    _guest(tmp_path, ".register.abcdefgh", "ray-manaloto/pending", None)
    errors, passed = glp.check_guests(tmp_path, DECLARED, lambda u, t: 200)
    assert errors == [] and passed == []


def test_layers_flag_an_installation_level_above_the_leases() -> None:
    """A write grant the leases only read is as silently unused as a missing key."""
    raised = {**INSTALLATION, "actions": "write"}
    errors = glp.check_layers(DECLARED, raised, raised, "7")
    assert len(errors) == 1
    assert (
        "(b) the installation grants actions=write but the leases request read"
        in errors[0]
    )


def test_live_runs_the_static_rule_and_says_when_layers_are_unverified(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path, DECLARED)
    config.write_text(
        config.read_text()
        + '[leases.gh-kb]\ntype = "github-app"\napp_id = "1"\ninstallation_id = "7"\n'
        + '[leases.gh-kb.permissions]\ncontents = "write"\n'
    )

    def unreadable(path: str) -> dict:
        raise RuntimeError("HTTP 403")

    assert (
        glp.run_live(config, tmp_path / "none", gh=unreadable, fetch=lambda u, t: 200)
        == 1
    )
    assert (
        "[leases.gh-kb.permissions] missing issues = 'write'" in capsys.readouterr().err
    )
    assert (
        glp.run_live(
            _config(tmp_path, DECLARED),
            tmp_path / "none",
            gh=unreadable,
            fetch=lambda u, t: 200,
        )
        == 0
    )
    assert "installation and App NOT verified" in capsys.readouterr().out


def test_guests_skip_a_registration_removed_mid_scan(tmp_path: Path) -> None:
    reg = _guest(tmp_path, "proj-gone", "ray-manaloto/gone", None)
    (reg / "repo").unlink()
    assert glp.check_guests(tmp_path, DECLARED, lambda u, t: 200) == ([], [])
