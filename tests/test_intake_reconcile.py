"""intake:reconcile with a fake AgentsView/gh/vb runner (no live services)."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "unix" / "home" / ".config" / "mise" / "lib"))

from tasks_py_loader import load_module  # noqa: E402

ir = load_module("intake_reconcile")

from dotfiles_py.generated.request_intake_schema import (  # noqa: E402
    IntakeMatchKind,
    IntakeRequestStatus,
)

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
REQUEST_TEXT = "Implement the intake reconciliation loop for lost owner requests please"
TRACKED_TEXT = "Fix the flaky pitchfork daemon restart on the Mac host please"
PLAN_TEXT = "Please finish plan 2026-12-08-request-intake-loop and ship it"


def msg(content: str, ordinal: int, **extra: object) -> dict:
    row = {
        "session_id": "ses_test",
        "ordinal": ordinal,
        "role": "user",
        "content": content,
        "timestamp": "2026-12-08T11:00:00Z",
        "is_system": False,
    }
    row.update(extra)
    return row


class FakeRunner:
    """Substring-routed fake CLI runner; mutable issue store for round-trips."""

    def __init__(
        self,
        *,
        server_ok: bool = True,
        local_ok: bool = True,
        messages_fail_for: frozenset[str] = frozenset(),
        extra_sessions: tuple[str, ...] = (),
    ) -> None:
        self.server_ok = server_ok
        self.local_ok = local_ok
        self.messages_fail_for = messages_fail_for
        self.extra_sessions = extra_sessions
        self.calls: list[list[str]] = []
        self.issues: list[dict] = [
            {
                "number": 42,
                "title": "flaky pitchfork",
                "body": ir.marker_for(ir.content_hash(TRACKED_TEXT)),
                "state": "open",
                "url": "https://github.com/ray-manaloto/dotfiles-v2/issues/42",
            }
        ]
        self.messages = [
            msg(REQUEST_TEXT, 1),
            msg(TRACKED_TEXT, 2),
            msg(PLAN_TEXT, 3),
            msg(
                '<background-result kind="subagent">long synthetic result text here</background-result>',
                4,
            ),
            msg("ok", 5),
            msg(f"Update the docs please {ir.marker_for(ir.content_hash('x'))}", 6),
            msg(
                "<tool_result>some tool output that must be skipped entirely</tool_result>",
                7,
            ),
            msg("quiet short reply", 8, role="assistant"),
            msg(REQUEST_TEXT, 9),  # duplicate content in a later ordinal
        ]

    def __call__(self, argv: Sequence[str]) -> tuple[int, str, str]:
        line = " ".join(argv)
        self.calls.append(list(argv))
        if "session list" in line:
            is_server = "--server" in line
            if (is_server and not self.server_ok) or (
                not is_server and not self.local_ok
            ):
                return 1, "", "unreachable"
            sessions = [{"id": "ses_test"}, *({"id": s} for s in self.extra_sessions)]
            return 0, json.dumps({"sessions": sessions}), ""
        if "session messages" in line:
            if any(sid in line for sid in self.messages_fail_for):
                return 1, "", "messages unreadable"
            return 0, json.dumps({"messages": self.messages}), ""
        if "issue list" in line:
            return 0, json.dumps(self.issues), ""
        if "issue create" in line:
            body = argv[argv.index("--body") + 1]
            number = 100 + len(self.issues)
            self.issues.append(
                {
                    "number": number,
                    "title": argv[argv.index("--title") + 1],
                    "body": body,
                    "state": "open",
                    "url": f"https://x/issues/{number}",
                }
            )
            return (
                0,
                f"https://github.com/ray-manaloto/dotfiles-v2/issues/{number}\n",
                "",
            )
        if argv[:2] == ["vb", "read"]:
            return 0, "board chatter without any markers\n", ""
        return 127, "", f"unexpected: {line}"


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    token = tmp_path / "server-token"
    token.write_text("fake-token\n", encoding="utf-8")
    return token


def run_reconcile(runner: FakeRunner, token_file: Path, **kwargs: object):
    return ir.reconcile(
        hours=24,
        runner=runner,
        now=NOW,
        server_url="https://<agentsview-host>/agentsview",
        token_file=token_file,
        plan_texts={"2026-12-08-request-intake-loop": "plan body"},
        **kwargs,
    )


def test_marker_round_trip_and_hash_stability() -> None:
    digest = ir.content_hash("  Fix   the\n thing please ")
    assert digest == ir.content_hash("Fix the thing please")
    assert ir.extract_marker(f"body {ir.marker_for(digest)} tail") == digest
    assert ir.marker_for(digest) == f"<!-- intake:{digest} -->"
    assert ir.extract_marker("no marker here") is None


def test_heuristics_skip_synthetic_short_and_marked() -> None:
    rows, scanned, skipped = ir.extract_requests(
        [
            msg('<background-result>{"x": 1}</background-result>', 1),
            msg("<tool_result>output output output output output</tool_result>", 2),
            msg("ok", 3),
            msg(f"Update docs please {ir.marker_for('a' * 12)}", 4),
            msg(REQUEST_TEXT, 5),
            msg("You are a subagent spawned by another session. BUILDER task here.", 6),
            msg(
                "Lander verified real defects on your PR and asks you to fix them now",
                7,
            ),
        ],
        datetime(2026, 12, 8, tzinfo=UTC),
    )
    assert [r["content_hash"] for r in rows] == [ir.content_hash(REQUEST_TEXT)]
    assert scanned == 7
    assert skipped == 6


def test_matching_against_issue_plan_and_unmatched(
    token_file: Path,
) -> None:
    runner = FakeRunner()
    response = run_reconcile(runner, token_file)
    by_hash = {r.content_hash: r for r in response.requests}
    tracked = by_hash[ir.content_hash(TRACKED_TEXT)]
    assert tracked.status is IntakeRequestStatus.TRACKED
    assert tracked.matched_kind is IntakeMatchKind.ISSUE
    assert tracked.matched_ref == "42"
    planned = by_hash[ir.content_hash(PLAN_TEXT)]
    assert planned.matched_kind is IntakeMatchKind.PLAN
    assert planned.matched_ref == "2026-12-08-request-intake-loop"
    loose = by_hash[ir.content_hash(REQUEST_TEXT)]
    assert loose.status is IntakeRequestStatus.UNMATCHED
    assert loose.matched_kind is IntakeMatchKind.NONE
    assert response.unmatched_count == 1
    assert response.tracked_count == 2
    assert response.source.value == "agentsview_server"
    assert not response.errors
    # Check mode never creates issues.
    assert not any("issue create" in " ".join(c) for c in runner.calls)
    # Schema-valid by construction; dump must round-trip through the model.
    payload = response.model_dump(mode="json")
    assert payload["requests"][0]["marker"].startswith("<!-- intake:")


def test_create_issues_dry_run_default_then_real_create_dedupes(
    token_file: Path,
) -> None:
    runner = FakeRunner()
    preview = run_reconcile(runner, token_file, create_issues=True)
    assert not any("issue create" in " ".join(c) for c in runner.calls)
    assert all(r.created_issue_number is None for r in preview.requests)
    assert preview.unmatched_count == 1

    created = run_reconcile(runner, token_file, create_issues=True, dry_run=False)
    create_calls = [c for c in runner.calls if "issue create" in " ".join(c)]
    assert len(create_calls) == 1
    assert "--label" in create_calls[0] and "intake" in create_calls[0]
    assert ir.marker_for(ir.content_hash(REQUEST_TEXT)) in " ".join(create_calls[0])
    made = [r for r in created.requests if r.created_issue_number is not None]
    assert len(made) == 1
    assert made[0].status is IntakeRequestStatus.TRACKED

    # Repeat run: the marker in the stored issue body dedupes the request.
    again = run_reconcile(runner, token_file, create_issues=True, dry_run=False)
    assert again.unmatched_count == 0
    assert len([c for c in runner.calls if "issue create" in " ".join(c)]) == 1


def test_degraded_server_falls_back_to_local_with_named_u_row(
    token_file: Path,
) -> None:
    runner = FakeRunner(server_ok=False)
    response = run_reconcile(runner, token_file)
    assert response.source.value == "agentsview_local"
    degraded = [
        e for e in response.errors if e.code.value == "ERR_AGENTS_VIEW_DEGRADED"
    ]
    assert len(degraded) == 1
    assert "[U]" in (degraded[0].message or "")
    assert response.unmatched_count == 1


def test_request_dispatcher_agent_asset() -> None:
    import yaml

    asset = ROOT / "unix/home/.config/mise/assets/opencode/agents/request-dispatcher.md"
    text = asset.read_text(encoding="utf-8")
    frontmatter, _, body = text.partition("---\n")
    assert frontmatter == ""
    head, _, _ = text.split("---", 2)[1].partition("---")
    meta = yaml.safe_load(head)
    assert meta["mode"] == "subagent"
    assert meta["model"] == "opencode/muse-ember-1.1-free#max"
    assert meta["steps"] == 12
    permissions = meta["permissions"]
    assert permissions[0] == {"action": "*", "resource": "*", "effect": "deny"}
    allowed = {
        (p["action"], p["resource"]) for p in permissions if p["effect"] == "allow"
    }
    assert ("shell", "gh issue list *") in allowed
    assert ("shell", "gh issue view *") in allowed
    assert not any(action == "edit" for action, _ in allowed)
    assert not any(action == "subagent" for action, _ in allowed)
    assert "REPORT" in body and "never create issues" in body
    config = (ROOT / "unix/home/.config/mise/config.toml").read_text(encoding="utf-8")
    assert '"~/.config/opencode/agents/request-dispatcher.md"' in config
    assert 'source = "assets/opencode/agents/request-dispatcher.md"' in config


def test_request_intake_doctor_check_warn_only(tmp_path: Path) -> None:
    doctor_checks = load_module("doctor_checks")
    state = tmp_path / "last-run.json"
    now_ns = 1_800_000_000_000_000_000

    warnings, _ = doctor_checks.check_request_intake(ROOT, state, now_ns)
    assert warnings and "no readable" in warnings[0]

    fresh = now_ns - 10 * 60 * 1_000_000_000
    state.write_text(
        json.dumps({"timestamp_unix_ns": fresh, "unmatched_count": 0}),
        encoding="utf-8",
    )
    warnings, msg = doctor_checks.check_request_intake(ROOT, state, now_ns)
    assert warnings == []
    assert "10 minutes ago" in msg

    state.write_text(
        json.dumps(
            {
                "timestamp_unix_ns": now_ns - 4 * 3600 * 1_000_000_000,
                "unmatched_count": 2,
            }
        ),
        encoding="utf-8",
    )
    warnings, _ = doctor_checks.check_request_intake(ROOT, state, now_ns)
    assert len(warnings) == 2
    assert "240 minutes old" in warnings[0]
    assert "2 unmatched" in warnings[1]


def test_pitchfork_cron_wiring() -> None:
    pitchfork = (ROOT / "unix/home/.config/pitchfork/config.toml").read_text(
        encoding="utf-8"
    )
    assert "[daemons.request-intake-reconcile]" in pitchfork
    assert 'schedule = "0 7,37 * * * *"' in pitchfork
    assert "intake:reconcile --json" in pitchfork
    assert "request-intake/last-run.json" in pitchfork


def test_no_committed_hostname_and_server_url_resolution(tmp_path: Path) -> None:
    source = (ROOT / "tasks/py/intake_reconcile.py").read_text(encoding="utf-8")
    assert "ts" + ".net" not in source
    assert ir.resolve_server_url("https://explicit.example/agentsview") == (
        "https://explicit.example/agentsview"
    )
    assert (
        ir.resolve_server_url(
            None, environ={"AGENTSVIEW_SERVER": "https://env.example/x"}
        )
        == "https://env.example/x"
    )
    env_sh = tmp_path / "env.sh"
    env_sh.write_text(
        'export AGENTSVIEW_SERVER="https://from-envsh.example/agentsview"\n',
        encoding="utf-8",
    )
    assert (
        ir.resolve_server_url(None, environ={}, env_sh=env_sh)
        == "https://from-envsh.example/agentsview"
    )
    assert ir.resolve_server_url(None, environ={}, env_sh=tmp_path / "absent") is None


def test_parser_accepts_documented_create_path() -> None:
    usage = (ROOT / "tasks/intake/reconcile").read_text(encoding="utf-8")
    assert '"--no-dry-run"' in usage
    parser = ir.build_parser()
    args = parser.parse_args(["--create-issues", "--no-dry-run", "--hours", "2"])
    assert args.create_issues is True
    assert args.dry_run is False
    assert args.hours == 2
    default_args = parser.parse_args(["--create-issues"])
    assert default_args.dry_run is True


def test_messages_failure_propagates_named_u_row(token_file: Path) -> None:
    runner = FakeRunner(
        messages_fail_for=frozenset({"ses_dead"}),
        extra_sessions=("ses_dead",),
    )
    response = run_reconcile(runner, token_file)
    rows = [
        e
        for e in response.errors
        if e.code.value == "ERR_AGENTS_VIEW_UNAVAILABLE"
        and "ses_dead" in (e.message or "")
    ]
    assert len(rows) == 1
    assert "[U]" in (rows[0].message or "")
    # Partial scan stays visible but the healthy session still reconciles.
    assert response.unmatched_count == 1
    assert response.tracked_count == 2


def test_doctor_degraded_snapshot_warns(tmp_path: Path) -> None:
    doctor_checks = load_module("doctor_checks")
    state = tmp_path / "last-run.json"
    now_ns = 1_800_000_000_000_000_000
    state.write_text(
        json.dumps(
            {
                "timestamp_unix_ns": now_ns,
                "unmatched_count": 0,
                "errors": [{"code": "ERR_AGENTS_VIEW_UNAVAILABLE"}],
            }
        ),
        encoding="utf-8",
    )
    warnings, _ = doctor_checks.check_request_intake(ROOT, state, now_ns)
    assert any("ERR_AGENTS_VIEW_UNAVAILABLE" in w for w in warnings)
    state.write_text(
        json.dumps(
            {
                "timestamp_unix_ns": now_ns,
                "unmatched_count": 0,
                "errors": [{"code": "ERR_AGENTS_VIEW_DEGRADED"}],
            }
        ),
        encoding="utf-8",
    )
    warnings, _ = doctor_checks.check_request_intake(ROOT, state, now_ns)
    assert any("ERR_AGENTS_VIEW_DEGRADED" in w for w in warnings)


def test_dispatcher_permissions_resolver_denies_create_and_output() -> None:
    import fnmatch

    import yaml

    asset = ROOT / "unix/home/.config/mise/assets/opencode/agents/request-dispatcher.md"
    head = asset.read_text(encoding="utf-8").split("---", 2)[1]
    permissions = yaml.safe_load(head)["permissions"]

    def effect_for(command: str) -> str:
        effect = "deny"
        for rule in permissions:
            if rule["action"] in ("*", "shell") and fnmatch.fnmatchcase(
                command, rule["resource"]
            ):
                effect = rule["effect"]
        return effect

    assert effect_for("mise run intake:reconcile --json") == "allow"
    assert effect_for("mise run intake:reconcile --hours 2 --json") == "allow"
    assert effect_for("mise run intake:reconcile --json --hours 2") == "allow"
    assert effect_for("vb read") == "allow"
    assert (
        effect_for("mise run intake:reconcile --create-issues --no-dry-run") == "deny"
    )
    assert effect_for("mise run intake:reconcile --json --output /tmp/x.json") == "deny"
    assert effect_for("mise run intake:reconcile --hours 2 --create-issues") == "deny"
    assert effect_for("gh issue create --title x") == "deny"
    assert effect_for("git push origin main") == "deny"


def test_atomic_snapshot_write_and_fallback_window(tmp_path: Path) -> None:
    target = tmp_path / "state" / "last-run.json"
    ir._write_json_atomic(target, {"ok": True})
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}
    assert not list(target.parent.glob(".*tmp*"))
    fallback = ir._fallback_response("[U] x", window_hours=3)
    assert fallback.window_hours == 3


def test_create_redacts_secrets_and_agent_reports_skip() -> None:
    secret = "ghp_" + "x" * 20
    tailnet = "https://a-host." + "ts" + ".net/x"
    assert secret not in ir.redact_text(f"token is {secret} see {tailnet}")
    assert "ts" + ".net" not in ir.redact_text(f"see {tailnet}")
    assert ir.is_request_like("Deploy it now") is True
    assert (
        ir.is_request_like("Tab-cap branch PASSED review at abc123 (report x)") is False
    )
    assert (
        ir.is_request_like("PR #688 (your bulk branch) now has a MERGE CONFLICT")
        is False
    )


def test_create_issue_body_is_redacted(token_file: Path) -> None:
    runner = FakeRunner()
    secret = "ghp_" + "y" * 20
    runner.messages = [msg(f"Fix the widget using token {secret} please now", 1)]
    response = run_reconcile(runner, token_file, create_issues=True, dry_run=False)
    create_calls = [c for c in runner.calls if "issue create" in " ".join(c)]
    assert len(create_calls) == 1
    assert secret not in " ".join(create_calls[0])
    assert "<redacted>" in " ".join(create_calls[0])
    assert response.requests[0].created_issue_number is not None


def test_both_agentsview_paths_down_never_crashes(token_file: Path) -> None:
    runner = FakeRunner(server_ok=False, local_ok=False)
    response = run_reconcile(runner, token_file)
    assert response.requests == []
    codes = {e.code.value for e in response.errors}
    assert "ERR_AGENTS_VIEW_UNAVAILABLE" in codes
