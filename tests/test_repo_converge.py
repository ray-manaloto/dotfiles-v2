"""repo:converge: fake-gh drift / no-drift / apply / partial-permission fixtures."""

from __future__ import annotations

import itertools
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from tasks_py_loader import load_module

rc = load_module("repo_converge")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "unix/home/.config/mise/lib"))
from dotfiles_py.generated.repo_converge_schema import RepoConvergeResponse  # noqa: E402
from dotfiles_py.generated.repo_settings_schema import RepoSettingsDocument  # noqa: E402


def _repo(name: str, *, visibility: str = "public", synced: bool = False) -> dict:
    on = "enabled" if synced else "disabled"
    return {
        "name": name,
        "visibility": visibility,
        "delete_branch_on_merge": synced,
        "allow_update_branch": synced,
        "allow_auto_merge": False,
        "has_wiki": False,
        "has_projects": False,
        "allow_merge_commit": False,
        "allow_squash_merge": True,
        "allow_rebase_merge": False,
        "security_and_analysis": None
        if visibility == "private"
        else {
            "secret_scanning": {"status": on},
            "secret_scanning_push_protection": {"status": on},
            "secret_scanning_validity_checks": {"status": on},
            "secret_scanning_non_provider_patterns": {"status": on},
        },
        "automated_security_fixes": {"enabled": synced, "paused": False},
        "vulnerability_alerts": synced,
        "private_vulnerability_reporting": {"enabled": synced},
        "topics": ["demo"] if synced else [],
    }


class FakeGh:
    """In-memory gh api double; records every call, can fail writes by substring."""

    def __init__(
        self,
        repos: dict[str, dict],
        fail_writes: tuple[str, ...] = (),
        no_effect_writes: tuple[str, ...] = (),
        fail_reads: tuple[str, ...] = (),
        empty_reads: tuple[str, ...] = (),
    ) -> None:
        self.repos = repos
        self.calls: list[tuple[list[str], str | None]] = []
        self.fail_writes = fail_writes
        self.no_effect_writes = no_effect_writes
        self.fail_reads = fail_reads
        self.empty_reads = empty_reads

    def _reply(self, rc_: int, stdout: str = "", stderr: str = "") -> SimpleNamespace:
        return SimpleNamespace(returncode=rc_, stdout=stdout, stderr=stderr)

    def writes(self) -> list[list[str]]:
        return [argv for argv, _ in self.calls if "-X" in argv]

    def run(self, argv: list[str], input_text: str | None = None) -> SimpleNamespace:
        self.calls.append((list(argv), input_text))
        joined = " ".join(argv)
        target = next((a for a in argv if a.startswith("repos/")), "")
        name = "/".join(target.split("/")[:3]).removeprefix("repos/")
        state = self.repos.get(name)
        if "-X" in argv:
            if any(mark in joined for mark in self.no_effect_writes):
                return self._reply(0, "{}")  # 200 but no effect (validity-checks style)
            if any(mark in joined for mark in self.fail_writes):
                return self._reply(1, stderr="gh: HTTP 403 Forbidden (fixture)")
            method = argv[argv.index("-X") + 1]
            if state is None:
                return self._reply(404, stderr="not found")
            if method == "PATCH" and target == f"repos/{name}":
                for flag, field in itertools.pairwise(argv):
                    if flag in ("-f", "-F") and "=" in field:
                        key, value = field.split("=", 1)
                        nested = re.fullmatch(
                            r"security_and_analysis\[([a-z_]+)\]\[status\]", key
                        )
                        if nested:
                            state["security_and_analysis"][nested.group(1)] = {
                                "status": value
                            }
                        else:
                            state[key] = value == "true"
                return self._reply(0, "{}")
            if method == "PUT" and "/automated-security-fixes" in target:
                state["automated_security_fixes"]["enabled"] = True
                return self._reply(0, "{}")
            if method == "PUT" and "/vulnerability-alerts" in target:
                state["vulnerability_alerts"] = True
                return self._reply(0)
            if method == "PUT" and "/private-vulnerability-reporting" in target:
                state["private_vulnerability_reporting"]["enabled"] = True
                return self._reply(0, "{}")
            if method == "PUT" and "/topics" in target:
                state["topics"] = list(json.loads(input_text or "{}")["names"])
                return self._reply(0, "{}")
            return self._reply(1, stderr=f"fixture: unhandled write {joined}")
        # reads
        if any(mark in joined for mark in self.fail_reads):
            return self._reply(1, stderr="gh: HTTP 403 Forbidden (fixture read)")
        if any(mark in joined for mark in self.empty_reads):
            return self._reply(0, "")
        if state is None:
            return self._reply(404, stderr="not found")
        if target == f"repos/{name}":
            body = {
                k: v
                for k, v in state.items()
                if k
                not in (
                    "automated_security_fixes",
                    "vulnerability_alerts",
                    "private_vulnerability_reporting",
                    "topics",
                )
            }
            return self._reply(0, json.dumps(body))
        if "/topics" in target:
            return self._reply(0, json.dumps({"names": state["topics"]}))
        if "/automated-security-fixes" in target:
            return self._reply(0, json.dumps(state["automated_security_fixes"]))
        if "/vulnerability-alerts" in target:
            return (
                self._reply(0)
                if state["vulnerability_alerts"]
                else self._reply(1, stderr="HTTP 404")
            )
        if "/private-vulnerability-reporting" in target:
            if state["visibility"] == "private":
                return self._reply(1, stderr="HTTP 404")
            return self._reply(0, json.dumps(state["private_vulnerability_reporting"]))
        return self._reply(1, stderr=f"fixture: unhandled read {joined}")


def _entry(
    setting: str,
    value,
    *,
    apply_class: str = "safe",
    visibility: str = "any",
    repo_keys: list[str] | None = None,
) -> dict:
    return {
        "id": setting.replace("_", "-"),
        "setting": setting,
        "api": f"GET/PUT /repos/{{owner}}/{{repo}} ({setting})",
        "value": value,
        "scope_note": "fixture",
        "applies_to": {
            "scope": "repo",
            "visibility": visibility,
            "repo_keys": repo_keys or [],
        },
        "risk": "low",
        "apply_class": apply_class,
        "source": "fixture",
    }


def _asset(repos: list[dict], entries: list[dict]) -> dict:
    return {
        "$schema": "fixture",
        "owner": "ray-manaloto",
        "repositories": [
            {
                "key": r["name"].split("/", 1)[1],
                "name": r["name"],
                "visibility": r["visibility"],
                "profile": "B",
            }
            for r in repos
        ],
        "entries": entries,
    }


SAFE_ENTRIES = [
    _entry("secret_scanning", {"status": "enabled"}, visibility="public"),
    _entry(
        "secret_scanning_push_protection", {"status": "enabled"}, visibility="public"
    ),
    _entry("dependabot_security_updates", {"enabled": True}),
    _entry("delete_branch_on_merge", True),
    _entry("topics", ["demo"], visibility="public"),
]


def _statuses(payload: dict, setting: str) -> list[str]:
    return [r["status"] for r in payload["results"] if r["setting"] == setting]


def test_drift_dry_run_writes_nothing():
    repo = _repo("ray-manaloto/demo")
    fake = FakeGh({repo["name"]: repo})
    payload = rc.build_payload(
        _asset([repo], SAFE_ENTRIES),
        rc.GhClient(fake),
        apply=False,
        repo_filter=None,
        rulesets=False,
    )
    assert payload["mode"] == "dry-run"
    assert _statuses(payload, "secret_scanning") == ["drift"]
    assert _statuses(payload, "delete_branch_on_merge") == ["drift"]
    assert fake.writes() == []
    RepoConvergeResponse.model_validate(payload)


def test_in_sync_apply_writes_nothing():
    repo = _repo("ray-manaloto/demo", synced=True)
    fake = FakeGh({repo["name"]: repo})
    payload = rc.build_payload(
        _asset([repo], SAFE_ENTRIES),
        rc.GhClient(fake),
        apply=True,
        repo_filter=None,
        rulesets=False,
    )
    assert _statuses(payload, "secret_scanning") == ["in-sync"]
    assert _statuses(payload, "topics") == ["in-sync"]
    assert fake.writes() == []


def test_apply_writes_safe_only_never_rulesets_or_actions():
    repo = _repo("ray-manaloto/demo")
    fake = FakeGh({repo["name"]: repo})
    entries = [
        *SAFE_ENTRIES,
        _entry("ruleset_baseline", {"target": "main"}, apply_class="ruleset"),
        _entry("actions_sha_pinning_required", True, apply_class="owner"),
        _entry("allow_auto_merge", False, apply_class="owner"),
    ]
    payload = rc.build_payload(
        _asset([repo], entries),
        rc.GhClient(fake),
        apply=True,
        repo_filter=None,
        rulesets=True,
    )
    assert _statuses(payload, "secret_scanning") == ["applied"]
    assert _statuses(payload, "delete_branch_on_merge") == ["applied"]
    assert _statuses(payload, "topics") == ["applied"]
    assert _statuses(payload, "ruleset_baseline") == ["skipped-ruleset"]
    assert _statuses(payload, "actions_sha_pinning_required") == ["skipped-owner"]
    assert _statuses(payload, "allow_auto_merge") == ["skipped-owner"]
    assert repo["security_and_analysis"]["secret_scanning"] == {"status": "enabled"}
    assert repo["topics"] == ["demo"]
    for argv in fake.writes():
        joined = " ".join(argv)
        assert "rulesets" not in joined
        assert "actions/permissions" not in joined
    ruleset_result = next(
        r for r in payload["results"] if r["setting"] == "ruleset_baseline"
    )
    assert "explicit ruleset plan" in (ruleset_result["message"] or "")


def test_partial_permission_continues_and_reports_ret_partial():
    one = _repo("ray-manaloto/one")
    two = _repo("ray-manaloto/two")
    fake = FakeGh(
        {one["name"]: one, two["name"]: two},
        fail_writes=(
            "repos/ray-manaloto/one -f security_and_analysis[secret_scanning]",
        ),
    )
    payload = rc.build_payload(
        _asset([one, two], SAFE_ENTRIES),
        rc.GhClient(fake),
        apply=True,
        repo_filter=None,
        rulesets=False,
    )
    assert payload["returns"][0]["code"] == "RET_PARTIAL"
    assert len(payload["errors"]) == 1
    assert _statuses(payload, "secret_scanning") == ["apply-failed", "applied"]
    assert two["security_and_analysis"]["secret_scanning"] == {"status": "enabled"}
    assert one["delete_branch_on_merge"] is True  # later entries still applied
    RepoConvergeResponse.model_validate(payload)


def test_no_effect_write_is_apply_failed_not_applied():
    # Live-verified 2026-12-08 class: PATCH returns 200, value stays disabled.
    repo = _repo("ray-manaloto/demo")
    fake = FakeGh(
        {repo["name"]: repo},
        no_effect_writes=("security_and_analysis[secret_scanning][status]=enabled",),
    )
    payload = rc.build_payload(
        _asset([repo], SAFE_ENTRIES),
        rc.GhClient(fake),
        apply=True,
        repo_filter=None,
        rulesets=False,
    )
    assert _statuses(payload, "secret_scanning") == ["apply-failed"]
    assert _statuses(payload, "secret_scanning_push_protection") == ["applied"]
    assert payload["returns"][0]["code"] == "RET_PARTIAL"
    assert "not effective" in payload["errors"][0]["message"]


def test_private_repo_public_entries_skipped_visibility():
    repo = _repo("ray-manaloto/hub", visibility="private")
    fake = FakeGh({repo["name"]: repo})
    payload = rc.build_payload(
        _asset([repo], SAFE_ENTRIES),
        rc.GhClient(fake),
        apply=True,
        repo_filter=None,
        rulesets=False,
    )
    assert _statuses(payload, "secret_scanning") == ["skipped-visibility"]
    assert _statuses(payload, "topics") == ["skipped-visibility"]
    assert _statuses(payload, "dependabot_security_updates") == ["applied"]
    assert fake.writes() and all("topics" not in " ".join(a) for a in fake.writes())


def test_main_json_and_unknown_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = _repo("ray-manaloto/demo")
    asset = _asset([repo], SAFE_ENTRIES)
    asset_path = tmp_path / "repo-settings.json"
    asset_path.write_text(json.dumps(asset), encoding="utf-8")
    fake = FakeGh({repo["name"]: repo})
    monkeypatch.setattr(rc, "RealRunner", lambda: fake)
    code = rc.main(["--json", "--asset", str(asset_path)])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "dry-run"
    RepoConvergeResponse.model_validate(payload)
    assert rc.main(["--repo", "nope", "--asset", str(asset_path)]) == 2


ALERTS_ENTRY = [_entry("dependabot_alerts", {"enabled": True})]


def test_alerts_404_is_disabled_and_apply_enables():
    # SubQ MEDIUM-1: GitHub's documented 404 on this GET means "off", a value —
    # --apply must reach the enabling PUT instead of erroring out.
    repo = _repo("ray-manaloto/demo")  # vulnerability_alerts=False -> GET 404
    fake = FakeGh({repo["name"]: repo})
    dry = rc.build_payload(
        _asset([repo], ALERTS_ENTRY),
        rc.GhClient(fake),
        apply=False,
        repo_filter=None,
        rulesets=False,
    )
    assert _statuses(dry, "dependabot_alerts") == ["drift"]
    assert fake.writes() == []
    applied = rc.build_payload(
        _asset([repo], ALERTS_ENTRY),
        rc.GhClient(fake),
        apply=True,
        repo_filter=None,
        rulesets=False,
    )
    assert _statuses(applied, "dependabot_alerts") == ["applied"]
    assert repo["vulnerability_alerts"] is True
    assert any("/vulnerability-alerts" in " ".join(a) for a in fake.writes())


def test_alerts_enabled_is_noop():
    repo = _repo("ray-manaloto/demo", synced=True)  # GET 204
    fake = FakeGh({repo["name"]: repo})
    payload = rc.build_payload(
        _asset([repo], ALERTS_ENTRY),
        rc.GhClient(fake),
        apply=True,
        repo_filter=None,
        rulesets=False,
    )
    assert _statuses(payload, "dependabot_alerts") == ["in-sync"]
    assert fake.writes() == []


def test_alerts_403_is_error_row_not_disabled():
    repo = _repo("ray-manaloto/demo")
    fake = FakeGh({repo["name"]: repo}, fail_reads=("vulnerability-alerts",))
    payload = rc.build_payload(
        _asset([repo], ALERTS_ENTRY),
        rc.GhClient(fake),
        apply=True,
        repo_filter=None,
        rulesets=False,
    )
    assert _statuses(payload, "dependabot_alerts") == ["error"]
    assert len(payload["errors"]) == 1
    assert fake.writes() == []


def test_empty_200_body_is_could_not_decide_error():
    # SubQ LOW-4: JSON endpoints returning an empty 200 must fail closed.
    repo = _repo("ray-manaloto/demo", synced=True)
    fake = FakeGh({repo["name"]: repo}, empty_reads=("automated-security-fixes",))
    entries = [_entry("dependabot_security_updates", {"enabled": True})]
    payload = rc.build_payload(
        _asset([repo], entries),
        rc.GhClient(fake),
        apply=True,
        repo_filter=None,
        rulesets=False,
    )
    assert _statuses(payload, "dependabot_security_updates") == ["error"]
    assert "could not decide" in payload["errors"][0]["message"]
    assert fake.writes() == []


def _write_asset(tmp_path: Path, asset: dict) -> Path:
    path = tmp_path / "repo-settings.json"
    path.write_text(json.dumps(asset), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "bad_name",
    [
        "other-org/other-repo",
        "ray-manaloto/wrong-name",
        "../escape",
        "ray-manaloto/../x",
    ],
)
def test_load_asset_refuses_repo_names_outside_owner_key(tmp_path: Path, bad_name: str):
    # SubQ MEDIUM-2: name must be exactly ray-manaloto/<key> from this list.
    repo = _repo("ray-manaloto/demo")
    asset = _asset([repo], SAFE_ENTRIES)
    asset["repositories"][0]["name"] = bad_name
    with pytest.raises(rc.Refused, match="repositories\\[0\\]"):
        rc.load_asset(_write_asset(tmp_path, asset))


def test_load_asset_repo_missing_name_is_named_refusal(tmp_path: Path):
    repo = _repo("ray-manaloto/demo")
    asset = _asset([repo], SAFE_ENTRIES)
    del asset["repositories"][0]["name"]
    with pytest.raises(rc.Refused, match="missing field 'name'"):
        rc.load_asset(_write_asset(tmp_path, asset))


def test_load_asset_unknown_apply_class_fails_closed(tmp_path: Path):
    # SubQ LOW-3: a typo'd apply_class must never fall through to the write path.
    repo = _repo("ray-manaloto/demo")
    asset = _asset([repo], SAFE_ENTRIES)
    asset["entries"][0]["apply_class"] = "owenr"
    with pytest.raises(rc.Refused, match="unknown apply_class"):
        rc.load_asset(_write_asset(tmp_path, asset))


def test_load_asset_entry_missing_applies_to_is_named_refusal(tmp_path: Path):
    repo = _repo("ray-manaloto/demo")
    asset = _asset([repo], SAFE_ENTRIES)
    del asset["entries"][0]["applies_to"]
    with pytest.raises(rc.Refused, match="missing fields"):
        rc.load_asset(_write_asset(tmp_path, asset))


# altitude-ok: the tracked asset itself is the contract fixture under test
def test_tracked_asset_validates_against_generated_model():
    asset_path = ROOT / "unix/home/.config/mise/assets/repo-settings.json"
    asset = rc.load_asset(asset_path)
    RepoSettingsDocument.model_validate(asset)
    safe = [e for e in asset["entries"] if e["apply_class"] == "safe"]
    assert safe and all(e["setting"] in rc.SAFE_SETTINGS for e in safe)
    org = [e for e in asset["entries"] if e["applies_to"]["scope"] in ("org", "owner")]
    assert len(org) >= 5
    rulesets = [e for e in asset["entries"] if e["apply_class"] == "ruleset"]
    assert {tuple(e["applies_to"]["repo_keys"]) for e in rulesets} >= {
        ("shipkit", "toolchains"),
        ("dotfiles-v2",),
        ("knowledge-base-v2",),
    }
