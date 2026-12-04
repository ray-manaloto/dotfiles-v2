"""Tests for deps:bulk selection policy and run summaries."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from tasks_py_loader import load_module

deps_bulk_policy = load_module("deps_bulk_policy")


def _project(tmp_path: Path, renovate: str) -> Path:
    config = tmp_path / ".github" / "renovate.json5"
    config.parent.mkdir(parents=True)
    config.write_text(renovate, encoding="utf-8")
    return tmp_path


def test_read_config_parses_comments_unquoted_keys_and_trailing_commas(
    tmp_path: Path,
) -> None:
    root = _project(
        tmp_path,
        """{
          // the source uses JSON5
          packageRules: [{
            description: 'HOLD a tool',
            matchDepNames: ['tool',],
            dependencyDashboardApproval: true,
          },],
        }""",
    )

    config = deps_bulk_policy.read_config(root)

    assert config["packageRules"][0]["matchDepNames"] == ["tool"]
    assert config["packageRules"][0]["dependencyDashboardApproval"] is True


@pytest.mark.parametrize("resolved", [True, False], ids=["real-tool", "still-shim"])
def test_read_config_resolves_renovate_shim(tmp_path, monkeypatch, resolved) -> None:
    root = _project(tmp_path, "{packageRules: []}")
    shim = tmp_path / "shims" / "renovate"
    shim.parent.mkdir()
    mise = tmp_path / "mise"
    mise.touch()
    shim.symlink_to(mise)
    tool = tmp_path / "renovate.js"
    tool.touch()
    monkeypatch.setattr(
        deps_bulk_policy.shutil,
        "which",
        lambda name: str(shim) if name == "renovate" else name,
    )

    def run(command, **kwargs):
        if command == ["mise", "which", "renovate"]:
            return SimpleNamespace(stdout=str(tool if resolved else shim))
        assert command[-1] == str(tool)
        return SimpleNamespace(stdout='{"packageRules": []}')

    monkeypatch.setattr(deps_bulk_policy.cancellation, "run", run)
    if resolved:
        assert deps_bulk_policy.read_config(root) == {"packageRules": []}
    else:
        with pytest.raises(RuntimeError, match=r"shim.*mise install"):
            deps_bulk_policy.read_config(root)


def test_read_config_uses_managed_child_runner(tmp_path, monkeypatch) -> None:
    root = _project(tmp_path, "{packageRules: []}")
    calls = []
    monkeypatch.setattr(
        deps_bulk_policy.shutil,
        "which",
        lambda name: f"/tools/{name}" if name in {"node", "renovate"} else None,
    )

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(stdout='{"packageRules": []}')

    monkeypatch.setattr(deps_bulk_policy.cancellation, "run", run)

    assert deps_bulk_policy.read_config(root) == {"packageRules": []}
    assert calls[0][0][:2] == ["/tools/node", "-e"]
    assert calls[0][1]["input"] == "{packageRules: []}"


def test_policy_skips_major_and_held_items_but_explicit_only_can_select_hold(
    tmp_path: Path,
) -> None:
    root = _project(
        tmp_path,
        """{
          packageRules: [
            { description: 'HOLD a tool', matchDepNames: ['held-tool'], dependencyDashboardApproval: true },
            { description: 'Keep held deps out of the all-non-major group', matchPackageNames: ['ubuntu'] },
          ],
        }""",
    )
    rows = [
        {"name": "held-tool", "source": "mise", "old": "1.0.0", "new": "1.1.0"},
        {"name": "ubuntu:26.10", "source": "docker", "old": "26.10", "new": "26.11"},
        {"name": "regular", "source": "mise", "old": "2.0.0", "new": "3.0.0"},
        {"name": "regular-minor", "source": "mise", "old": "2.0.0", "new": "2.1.0"},
    ]

    planned = deps_bulk_policy.plan(root, rows, [], [], False, False)

    assert [row["status"] for row in planned] == [
        "skipped",
        "selected",
        "skipped",
        "selected",
    ]
    assert "held by Renovate approval" in planned[0]["reason"]
    assert planned[1]["reason"] == "selected by dependency policy"
    assert "major updates" in planned[2]["reason"]

    explicitly_selected = deps_bulk_policy.plan(
        root, rows, ["held-tool"], [], True, False
    )
    assert explicitly_selected[0]["status"] == "selected"
    assert explicitly_selected[0]["source"] == "mise"
    assert explicitly_selected[1]["status"] == "skipped"


def test_hold_policy_matches_renovate_regexes_and_source_aliases(
    tmp_path: Path,
) -> None:
    root = _project(
        tmp_path,
        """{
          packageRules: [
            { description: 'HOLD GitHub tools', matchManagers: ['mise'], matchDepNames: ['/^github:/'], dependencyDashboardApproval: true },
          ],
        }""",
    )
    row = {
        "name": "github:kenn-io/agentsview",
        "package_name": "kenn-io/agentsview",
        "source": "mise",
        "old": "1.0.0",
        "new": "1.1.0",
    }

    held = deps_bulk_policy.plan(root, [row], [], [], True, False)
    explicitly_selected = deps_bulk_policy.plan(
        root, [row], ["kenn-io/agentsview"], [], True, False
    )

    assert held[0]["status"] == "skipped"
    assert "held by Renovate approval" in held[0]["reason"]
    assert explicitly_selected[0]["status"] == "selected"


def test_only_short_package_alias_is_used_only_when_unambiguous(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path, "{ packageRules: [], }")
    rows = [
        {
            "name": "github:kenn-io/agentsview",
            "source": "mise-tool",
            "old": "1.0.0",
            "new": "1.1.0",
        },
        {
            "name": "github:other/agentsview",
            "source": "mise-tool",
            "old": "1.0.0",
            "new": "1.1.0",
        },
    ]

    ambiguous = deps_bulk_policy.plan(root, rows, ["agentsview"], [], True, True)
    exact = deps_bulk_policy.plan(
        root, rows, ["github:kenn-io/agentsview"], [], True, True
    )

    assert [row["status"] for row in ambiguous] == ["skipped", "skipped"]
    assert [row["status"] for row in exact] == ["selected", "skipped"]


def test_hold_requires_dashboard_approval_and_honors_scoped_match_fields(
    tmp_path: Path,
) -> None:
    root = _project(
        tmp_path,
        """{
          packageRules: [
            { description: 'HOLD only exact mise tools', matchManagers: ['mise'], matchDepNames: ['tool'], matchUpdateTypes: ['major'], dependencyDashboardApproval: true },
            { description: 'not an approval rule', matchPackageNames: ['ubuntu'] },
          ],
        }""",
    )
    rows = [
        {"name": "tool", "source": "mise-tool", "old": "1.0.0", "new": "2.0.0"},
        {"name": "tool", "source": "mise-tool", "old": "1.0.0", "new": "1.1.0"},
        {"name": "apt:ubuntu", "source": "apt-pin", "old": "26.10", "new": "26.11"},
    ]

    planned = deps_bulk_policy.plan(root, rows, [], [], True, False)

    assert [row["status"] for row in planned] == ["skipped", "selected", "selected"]
    assert "held by Renovate approval" in planned[0]["reason"]


def test_major_policy_ignores_debian_epoch_and_checks_all_uv_lock_versions(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path, "{ packageRules: [], }")
    rows = [
        {
            "name": "apt:curl",
            "source": "apt-pin",
            "old": "amd64=1:1.2.3",
            "new": "amd64=2:1.9.0",
        },
        {
            "name": "shared",
            "source": "uv-lock",
            "old": "1.8.0, 2.4.0",
            "new": "1.9.0, 3.0.0",
        },
    ]

    planned = deps_bulk_policy.plan(root, rows, [], [], False, False)

    assert [row["status"] for row in planned] == ["selected", "skipped"]
    assert "major updates" in planned[1]["reason"]


def test_major_policy_respects_backend_and_marker_aware_adapter_results(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path, "{ packageRules: [], }")
    rows = [
        {
            "name": "vcpkg",
            "source": "mise-tool",
            "old": "2026-10-29",
            "new": "2027-01-05",
            "major": False,
        },
        {
            "name": "multi-marker",
            "source": "uv-lock",
            "old": "1.0.0, 1.1.0, 2.1.0",
            "new": "2.2.0, 1.2.0, 2.3.0",
            "major": True,
        },
    ]

    planned = deps_bulk_policy.plan(root, rows, [], [], False, False)

    assert [row["status"] for row in planned] == ["selected", "skipped"]
    assert "major updates" in planned[1]["reason"]


def test_major_policy_compares_uv_versions_by_marker_and_source_identity(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path, "{ packageRules: [], }")
    marker = "python_version < '3.12'"
    source_a = "a" * 64
    rows = [
        {
            "name": "multi-marker",
            "source": "uv-lock",
            "old": "1.0.0, 1.1.0, 2.1.0",
            "new": "2.2.0, 1.2.0, 2.3.0",
            "version_records_old": [
                {"version": "1.0.0", "marker": marker, "source_id": source_a},
                {
                    "version": "1.1.0",
                    "marker": "python_version >= '3.12'",
                    "source_id": source_a,
                },
                {"version": "2.1.0", "marker": marker, "source_id": "b" * 64},
            ],
            "version_records_new": [
                {"version": "2.2.0", "marker": marker, "source_id": source_a},
                {
                    "version": "1.2.0",
                    "marker": "python_version >= '3.12'",
                    "source_id": source_a,
                },
                {"version": "2.3.0", "marker": marker, "source_id": "b" * 64},
            ],
        },
        {
            "name": "unmatched-source",
            "source": "uv-lock",
            "old": "1.0.0",
            "new": "1.1.0",
            "version_records_old": [
                {"version": "1.0.0", "marker": marker, "source_id": source_a}
            ],
            "version_records_new": [
                {"version": "1.1.0", "marker": marker, "source_id": "c" * 64}
            ],
        },
        {
            "name": "unknown-source",
            "source": "uv-lock",
            "old": "1.0.0",
            "new": "1.1.0",
            "version_records_old": [{"version": "1.0.0", "marker": marker}],
            "version_records_new": [{"version": "1.1.0", "marker": marker}],
        },
    ]

    planned = deps_bulk_policy.plan(root, rows, [], [], False, False)

    assert [row["status"] for row in planned] == ["skipped", "skipped", "skipped"]
    assert all("major updates" in row["reason"] for row in planned)


def test_only_and_exclude_accept_unprefixed_adapter_aliases(tmp_path: Path) -> None:
    root = _project(
        tmp_path,
        """{
          packageRules: [
            { description: 'Keep held deps out of the all-non-major group', matchPackageNames: ['ubuntu'] },
          ],
        }""",
    )
    row = {
        "name": "apt:ubuntu",
        "source": "apt-pin",
        "old": "amd64=1.0.0",
        "new": "amd64=1.1.0",
    }

    selected = deps_bulk_policy.plan(root, [row], ["ubuntu"], [], True, False)
    excluded = deps_bulk_policy.plan(root, [row], [], ["ubuntu"], True, True)

    assert selected[0]["status"] == "selected"
    assert excluded[0]["status"] == "skipped"
    assert excluded[0]["reason"] == "excluded by --exclude"


def test_policy_exclusions_take_precedence_and_preserve_adapter_metadata(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path, "{ packageRules: [], }")
    row = {
        "name": "tool",
        "source": "mise",
        "old": "1.0.0",
        "new": "2.0.0",
        "location": "mise.toml",
        "adapter_metadata": {"os": "linux"},
    }

    planned = deps_bulk_policy.plan(root, [row], ["tool"], ["tool"], True, True)

    assert planned[0]["status"] == "skipped"
    assert planned[0]["reason"] == "excluded by --exclude"
    assert planned[0]["adapter_metadata"] == {"os": "linux"}


def test_aggregate_member_filters_keep_indivisible_groups_safe(tmp_path: Path) -> None:
    root = _project(tmp_path, "{ packageRules: [], }")
    aggregate = {
        "name": "apt:ubuntu",
        "source": "apt",
        "old": "curl=1.0;git=2.0",
        "new": "curl=1.1;git=2.1",
        "status": "drifted",
        "source_status": "drifted",
        "aggregate": True,
        "members": [
            {
                "name": "apt:curl",
                "source_status": "drifted",
                "old": "amd64=1.0",
                "new": "amd64=1.1",
            },
            {
                "name": "apt:git",
                "source_status": "drifted",
                "old": "amd64=2.0",
                "new": "amd64=2.1",
            },
        ],
    }

    member_only = deps_bulk_policy.plan(root, [aggregate], ["apt:curl"], [], True, True)
    excluded_member = deps_bulk_policy.plan(
        root, [aggregate], [], ["apt:curl"], True, True
    )
    whole_group = deps_bulk_policy.plan(
        root, [aggregate], ["apt:ubuntu"], [], True, True
    )

    assert member_only[0]["status"] == "skipped"
    assert "indivisible aggregate" in member_only[0]["reason"]
    assert excluded_member[0]["status"] == "skipped"
    assert "apt:curl" in excluded_member[0]["reason"]
    assert whole_group[0]["status"] == "selected"


def test_mise_candidate_selection_chooses_latest_non_major_once(tmp_path: Path) -> None:
    root = _project(tmp_path, "{ packageRules: [], }")
    rows = [
        {
            "name": "tool",
            "source": "mise",
            "old": "1.0.0",
            "new": "1.4.0",
            "environment": "pc",
            "location": "config.toml",
            "candidate_kind": "in-range",
            "requires_bump": False,
            "major": False,
        },
        {
            "name": "tool",
            "source": "mise",
            "old": "1.0.0",
            "new": "2.0.0",
            "environment": "pc",
            "location": "config.toml",
            "candidate_kind": "bump",
            "requires_bump": True,
            "major": True,
        },
    ]

    planned = deps_bulk_policy.plan(root, rows, [], [], False, False)

    assert [row["status"] for row in planned] == ["selected", "skipped"]
    assert planned[0]["candidate_kind"] == "in-range"
    assert "major updates" in planned[1]["reason"]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("amd64=1.2.3, arm64=1.2.3", "amd64=2.0.0, arm64=2.0.0"),
        (
            "amd64=1:1.2.3-0ubuntu1, arm64=1:1.2.3-0ubuntu1",
            "amd64=1:2.0.0-0ubuntu1, arm64=1:2.0.0-0ubuntu1",
        ),
    ],
)
def test_apt_architecture_and_epoch_versions_require_major_opt_in(
    tmp_path: Path, old: str, new: str
) -> None:
    root = _project(tmp_path, "{ packageRules: [], }")
    row = {
        "name": "apt:curl",
        "source": "apt-pin",
        "old": old,
        "new": new,
        "status": "outdated",
    }

    skipped = deps_bulk_policy.plan(root, [row], [], [], False, False)
    selected = deps_bulk_policy.plan(root, [row], [], [], True, False)

    assert skipped[0]["status"] == "skipped"
    assert "major updates" in skipped[0]["reason"]
    assert selected[0]["status"] == "selected"


def test_apt_aggregate_checks_same_architecture_member_versions(tmp_path: Path) -> None:
    root = _project(tmp_path, "{ packageRules: [], }")
    aggregate = {
        "name": "apt:ubuntu",
        "source": "apt-pin",
        "old": "apt:curl: amd64=1.2.3, arm64=1.2.3",
        "new": "apt:curl: amd64=2.0.0, arm64=2.0.0",
        "status": "outdated",
        "source_status": "drifted",
        "aggregate": True,
        "members": [
            {
                "name": "apt:curl",
                "source_status": "drifted",
                "old": "amd64=1.2.3, arm64=1.2.3",
                "new": "amd64=2.0.0, arm64=2.0.0",
            }
        ],
    }

    planned = deps_bulk_policy.plan(root, [aggregate], [], [], False, False)

    assert planned[0]["status"] == "skipped"
    assert "major updates" in planned[0]["reason"]


def test_source_failures_remain_visible_and_make_summary_incomplete(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path, "{ packageRules: [], }")
    row = {
        "name": "catalog",
        "source": "actions",
        "old": None,
        "new": None,
        "status": "failed",
        "reason": "gh api exited 1",
    }
    planned = deps_bulk_policy.plan(root, [row], [], [], False, False)

    assert planned[0]["status"] == "failed"
    assert planned[0]["reason"] == "gh api exited 1"
    output = tmp_path / "summary.json"
    summary = deps_bulk_policy.write_summary(
        output, planned, "20261202T120000.000000001-0600"
    )

    assert summary["complete"] is False
    assert json.loads(output.read_text(encoding="utf-8")) == summary
    assert re.fullmatch(
        r"[0-9]{8}T[0-9]{6}\.[0-9]{9}[+-][0-9]{4}", summary["timestamp"]
    )
    assert isinstance(summary["timestamp_unix_ns"], int)


def test_source_status_failures_survive_policy_filters_and_enter_errors(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path, "{ packageRules: [], }")
    rows = [
        {
            "name": "tool",
            "source": "mise",
            "old": "1.0.0",
            "new": "1.1.0",
            "status": "outdated",
            "source_status": "failed",
            "reason": "mise outdated exited 1",
        },
        {
            "name": "catalog",
            "source": "actions",
            "old": None,
            "new": None,
            "status": "outdated",
            "source_status": "unknown",
            "reason": "no supported inventory source",
        },
    ]

    planned = deps_bulk_policy.plan(root, rows, [], ["tool", "catalog"], False, False)
    output = tmp_path / "summary.json"
    summary = deps_bulk_policy.write_summary(
        output, planned, "20261202T120000.000000001-0600"
    )

    assert [row["status"] for row in planned] == ["failed", "unknown"]
    assert summary["complete"] is False
    assert [error["message"] for error in summary["errors"]] == [
        "mise outdated exited 1",
        "no supported inventory source",
    ]


def test_false_major_flag_cannot_hide_dotted_major_version_change(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path, "{ packageRules: [], }")
    row = {
        "name": "tool",
        "source": "mise",
        "old": "1.4.0",
        "new": "2.0.0",
        "major": False,
    }

    planned = deps_bulk_policy.plan(root, [row], [], [], False, False)

    assert planned[0]["status"] == "skipped"
    assert "major updates" in planned[0]["reason"]


def test_coordinator_error_makes_summary_incomplete(tmp_path: Path) -> None:
    summary = deps_bulk_policy.write_summary(
        tmp_path / "summary.json",
        [],
        "20261202T120000.000000001-0600",
        run_error="worktree creation failed",
        run_error_code="ERR_PRECONDITION_FAILED",
    )

    assert summary["complete"] is False
    assert summary["run_error"] == "worktree creation failed"
    assert summary["errors"] == [
        {
            "code": "ERR_PRECONDITION_FAILED",
            "message": "worktree creation failed",
            "detail": {"name": "deps:bulk", "source": "coordinator"},
        }
    ]


def test_summary_uses_typed_discovery_error_code(tmp_path: Path) -> None:
    summary = deps_bulk_policy.write_summary(
        tmp_path / "summary.json",
        [
            {
                "name": "apt:ubuntu",
                "source": "apt-pin",
                "status": "error",
                "error_code": "ERR_IO_FAILURE",
                "reason": "index cache could not be read",
            }
        ],
        "20261202T120000.000000001-0600",
    )
    assert summary["errors"][0]["code"] == "ERR_IO_FAILURE"
    assert summary["items"][0]["error_code"] == "ERR_IO_FAILURE"


def test_read_only_dashboard_statuses_survive_filters(tmp_path: Path) -> None:
    root = _project(tmp_path, "{ packageRules: [], }")
    rows = [
        {"name": "Renovate PR #12", "source": "renovate-pr", "status": "observed"},
        {"name": "agent-skill", "source": "renovate-dashboard", "status": "approved"},
        {"name": "agentsview", "source": "renovate-dashboard", "status": "held"},
    ]

    planned = deps_bulk_policy.plan(
        root, rows, ["missing-name"], ["agentsview"], False, False
    )

    assert [row["status"] for row in planned] == ["observed", "approved", "held"]
    summary = deps_bulk_policy.write_summary(
        tmp_path / "summary.json", planned, "20261202T120000.000000001-0600"
    )
    assert summary["complete"] is True
    assert [item["status"] for item in summary["items"]] == [
        "observed",
        "approved",
        "held",
    ]


def test_plan_table_caps_long_dashboard_markup(
    capsys: pytest.CaptureFixture[str],
) -> None:
    deps_bulk_policy.print_plan(
        [
            {
                "name": "[dependency dashboard](https://example.invalid/very/long/path) "
                + "x" * 200,
                "old": "unknown" * 20,
                "new": "unknown" * 20,
                "source": "renovate-dashboard",
                "status": "held",
                "location": "issue #1 " + "x" * 200,
                "reason": "held " + "x" * 200,
            }
        ]
    )

    output = capsys.readouterr().out.splitlines()
    assert len(output[2]) <= 36 + 2 + 28 + 2 + 28 + 2 + 16 + 2 + 14 + 2 + 42
    assert len(output[3]) <= len("  reason: ") + 160
    assert "[dependency dashboard]" in output[2]
    assert output[2].endswith("…")
    assert output[3].endswith("…")


def test_plan_prints_each_typed_aggregate_member(
    capsys: pytest.CaptureFixture[str],
) -> None:
    deps_bulk_policy.print_plan(
        [
            {
                "name": "apt:ubuntu",
                "old": "many packages",
                "new": "many updated packages",
                "source": "apt-pin",
                "status": "selected",
                "location": "config.container.toml",
                "members": [
                    {
                        "name": "apt:curl",
                        "old": "amd64=1.2.3",
                        "new": "amd64=1.2.4",
                        "location": "config.container.toml",
                    },
                    {"name": "apt:git", "old": "arm64=2.3.4", "new": "arm64=3.0.0"},
                    {
                        "name": "apt:curl",
                        "old": "arm64=1.2.2",
                        "new": "arm64=1.2.4",
                        "location": "config.vm.toml",
                    },
                ],
            }
        ]
    )

    output = capsys.readouterr().out
    assert (
        "member: apt:curl  amd64=1.2.3 → amd64=1.2.4  [config.container.toml]" in output
    )
    assert "member: apt:git  arm64=2.3.4 → arm64=3.0.0" in output
    assert "member: apt:curl  arm64=1.2.2 → arm64=1.2.4  [config.vm.toml]" in output


def test_plan_redacts_home_relative_paths_and_synthetic_secrets(
    capsys: pytest.CaptureFixture[str],
) -> None:
    deps_bulk_policy.print_plan(
        [
            {
                "name": "apt:curl",
                "old": "1.2.3",
                "new": "1.2.4",
                "status": "failed",
                "reason": "~/.config/example/lock token=synthetic-secret-value",
            }
        ]
    )

    output = capsys.readouterr().out
    assert "~/.config" not in output
    assert "synthetic-secret-value" not in output
    assert "[path omitted]" in output
    assert "[secret omitted]" in output


def test_public_outputs_sanitize_reasons_and_allowlist_release_links(
    tmp_path: Path,
) -> None:
    row = {
        "name": "tool",
        "source": "mise-tool",
        "old": "1.0.0",
        "new": "1.1.0",
        "status": "failed",
        "reason": (
            "resolver failed for /Users/alice/.cache/private; also ~/.config/example/lockfile "
            "and $HOME/.config/secret\x00\n"
            "https://build-user:synthetic-secret@registry.example/path?token=synthetic-query\x1b[31m"
            "Bearer synthetic-bearer"
        ),
        "url": "https://github.com/org/repo/releases?access_token=synthetic-query#notes",
    }
    output = tmp_path / "summary.json"

    summary = deps_bulk_policy.write_summary(
        output, [row], "20261202T120000.000000001-0600"
    )
    serialized = output.read_text(encoding="utf-8")

    assert "synthetic-secret" not in serialized
    assert "synthetic-query" not in serialized
    assert "synthetic-bearer" not in serialized
    assert "/Users/alice" not in serialized
    assert "~/.config" not in serialized
    assert "$HOME" not in serialized
    assert "\x00" not in serialized
    assert summary["items"][0]["url"] == "https://github.com/org/repo/releases"
    assert "registry.example" not in summary["items"][0]["reason"]
    assert deps_bulk_policy.safe_url("https://example.invalid/release") is None


@pytest.mark.parametrize(
    "header,credential",
    [
        ("Authorization: Basic", "not" + "-a-real-basic-secret"),
        ("authorization: Bearer", "not" + "-a-real-bearer-secret"),
        ('{"Authorization": "Basic', "not" + "-a-real-json-secret"),
    ],
)
def test_public_sanitizer_redacts_complete_authorization_header(
    header: str, credential: str
) -> None:
    sanitized = deps_bulk_policy.safe_reason(f"request failed; {header} {credential}")
    assert sanitized == "[diagnostic omitted]"
    assert credential not in sanitized


def test_authorization_redaction_discards_ambiguous_diagnostic_tail() -> None:
    diagnostic = (
        'request failed: Authorization: Digest username="fixture", '
        'nonce="not'
        + "-a-real-nonce"
        + '", response="not'
        + "-a-real-response"
        + '"\nAuthorization: Bearer not'
        + "-a-real-bearer"
    )
    sanitized = deps_bulk_policy.safe_reason(diagnostic)
    assert sanitized == "[diagnostic omitted]"


@pytest.mark.parametrize(
    "diagnostic",
    [
        "b'Authorization: Digest username=fixture\\r\\n nonce=synthetic'",
        "headers=(('Authorization', 'Digest response=synthetic'),)",
        "Authoriza\x1b[31mtion: Bearer synthetic-secret",
    ],
)
def test_public_sanitizer_discards_encoded_or_structured_authorization_diagnostics(
    diagnostic: str,
) -> None:
    assert deps_bulk_policy.safe_reason(diagnostic) == "[diagnostic omitted]"


def test_summary_projects_and_sanitizes_coordinated_pin_sites(tmp_path: Path) -> None:
    digest = "a" * 64
    summary = deps_bulk_policy.write_summary(
        tmp_path / "summary.json",
        [
            {
                "name": "mise",
                "source": "mise-tool",
                "status": "selected",
                "pin_sites": [
                    {
                        "path": "docker/tool/Dockerfile",
                        "datasource": "docker",
                        "old_pin": "1.0@sha256:old",
                        "target_pin": f"2.0@sha256:{digest}",
                    },
                    {"path": "bad", "datasource": "invalid"},
                ],
            }
        ],
        "20261202T120000.000000001-0600",
    )
    sites = summary["items"][0]["pin_sites"]
    assert len(sites) == 1
    assert sites[0]["path"] == "docker/tool/Dockerfile"
    assert f"sha256:{digest}" in json.dumps(sites)


def test_summary_preserves_execution_and_typed_member_identity(tmp_path: Path) -> None:
    summary = deps_bulk_policy.write_summary(
        tmp_path / "summary.json",
        [
            {
                "name": "apt:ubuntu",
                "source": "apt-pin",
                "old": "apt:curl: amd64=1.0",
                "new": "apt:curl: amd64=1.1",
                "status": "selected",
                "environment": "container",
                "snapshot_current": "20261201T000000Z",
                "snapshot_target": "20261202T000000Z",
                "verification": "direct",
                "members": [
                    {
                        "name": "apt:curl",
                        "source": "apt-pin",
                        "old": "amd64=1.0",
                        "new": "amd64=1.1",
                        "location": "config.container.toml",
                        "status": "selected",
                        "required_by": ["direct-pkg", "direct-pkg"],
                    }
                ],
            },
            {
                "name": "mise:node",
                "source": "mise-tool",
                "old": "24",
                "new": "24.1.0",
                "status": "selected",
                "config_request": "24",
                "resolved_version": "24.1.0",
                "bump_request": "24.1",
                "version_semantics": "numeric",
            },
            {
                "name": "multi-marker",
                "source": "uv-lock",
                "old": "1.0.0, 2.1.0",
                "new": "1.1.0, 2.2.0",
                "status": "selected",
                "major": True,
                "required_group": "uv-closure-42",
                "required_by": ["direct-pkg", "another-pkg", "direct-pkg", 42],
                "version_records_old": [
                    {
                        "version": "1.0.0",
                        "marker": "python_version < '3.12'",
                        "requires_python": ">=3.11",
                        "source_id": "a" * 64,
                    }
                ],
                "version_records_new": [
                    {
                        "version": "1.1.0",
                        "marker": "python_version < '3.12'",
                        "requires_python": ">=3.11",
                        "source_id": "a" * 64,
                    }
                ],
            },
        ],
        "20261202T120000.000000001-0600",
        execution={
            "phase": "pending-commit",
            "base": "a" * 40,
            "head": "b" * 40,
            "branch": "wt/deps-bulk-2026-12-02-1",
            "index_tree": "c" * 40,
            "gate": "passed",
            "ship": "not-run",
            "private": "not public",
        },
    )

    assert summary["execution"] == {
        "phase": "pending-commit",
        "base": "a" * 40,
        "head": "b" * 40,
        "branch": "wt/deps-bulk-2026-12-02-1",
        "index_tree": "c" * 40,
        "gate": "passed",
        "ship": "not-run",
    }
    assert summary["items"][0]["environment"] == "container"
    assert summary["items"][0]["members"][0]["source"] == "apt-pin"
    assert summary["items"][0]["snapshot_target"] == "20261202T000000Z"
    assert summary["items"][0]["verification"] == "direct"
    assert summary["items"][0]["members"][0]["location"] == "config.container.toml"
    assert summary["items"][0]["members"][0]["required_by"] == ["direct-pkg"]
    assert summary["items"][1]["config_request"] == "24"
    assert summary["items"][1]["resolved_version"] == "24.1.0"
    assert summary["items"][1]["bump_request"] == "24.1"
    assert summary["items"][2]["version_records_old"][0]["source_id"] == "a" * 64
    assert summary["items"][2]["required_group"] == "uv-closure-42"
    assert summary["items"][2]["required_by"] == ["direct-pkg", "another-pkg"]


def test_summary_schema_accepts_written_summary(tmp_path: Path) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    referencing = pytest.importorskip("referencing")
    schema_dir = Path(__file__).resolve().parents[1] / "schemas"
    schema = json.loads(
        (schema_dir / "deps_bulk.schema.json").read_text(encoding="utf-8")
    )
    common = json.loads(
        (schema_dir / "common" / "envelope.schema.json").read_text(encoding="utf-8")
    )
    summary = deps_bulk_policy.write_summary(
        tmp_path / "summary.json",
        [
            {
                "name": "tool",
                "source": "mise",
                "old": "1.0.0",
                "new": "1.1.0",
                "status": "selected",
                "source_status": "outdated",
                "major": False,
                "candidate_kind": "in-range",
                "config_request": "24",
                "resolved_version": "24.1.0",
                "bump_request": "24.1",
                "version_semantics": "numeric",
                "snapshot_current": "20261201T000000Z",
                "snapshot_target": "20261202T000000Z",
                "verification": "direct",
                "required_group": "uv-closure-test",
                "required_by": ["direct-pkg", "direct-pkg"],
                "pin_sites": [
                    {
                        "path": "docker/example/Dockerfile",
                        "datasource": "docker",
                        "old_pin": "1.0@sha256:" + "a" * 64,
                        "target_pin": "1.1@sha256:" + "b" * 64,
                    }
                ],
                "version_records_old": [
                    {
                        "version": "1.0.0",
                        "marker": "python_version < '3.12'",
                        "requires_python": ">=3.11",
                        "source_id": "a" * 64,
                    }
                ],
                "version_records_new": [
                    {
                        "version": "1.1.0",
                        "marker": "python_version < '3.12'",
                        "requires_python": ">=3.11",
                        "source_id": "a" * 64,
                    }
                ],
                "members": [
                    {
                        "name": "apt:curl",
                        "location": "config.container.toml",
                        "verification": "direct",
                        "required_by": ["member-pkg", "member-pkg"],
                    }
                ],
            }
        ],
        "20261202T120000.000000001-0600",
        execution={
            "phase": "verifying",
            "base": "a" * 40,
            "head": "b" * 40,
            "branch": "wt/deps-bulk-test",
            "index_tree": "c" * 40,
            "gate": "running",
            "ship": "not-run",
        },
    )

    registry = referencing.Registry().with_resource(
        common["$id"], referencing.Resource.from_contents(common)
    )
    jsonschema.Draft202012Validator(schema, registry=registry).validate(summary)
    assert summary["items"][0]["required_by"] == ["direct-pkg"]
    assert summary["items"][0]["members"][0]["required_by"] == ["member-pkg"]
    assert summary["items"][0]["major"] is False
    assert summary["items"][0]["source_status"] == "outdated"
    assert summary["items"][0]["candidate_kind"] == "in-range"


@pytest.mark.parametrize(
    ("location", "field"),
    [("item", "members"), ("item", "required_group"), ("summary", "execution")],
)
def test_summary_generated_validation_rejects_explicit_null_for_nonnullable_fields(
    tmp_path: Path, location: str, field: str
) -> None:
    summary = deps_bulk_policy.write_summary(
        tmp_path / "summary.json",
        [{"name": "tool", "source": "mise", "status": "selected"}],
        "20261202T120000.000000001-0600",
    )
    target = summary["items"][0] if location == "item" else summary
    target[field] = None
    with pytest.raises(ValueError, match="cannot be null"):
        deps_bulk_policy._validate_summary(summary)
