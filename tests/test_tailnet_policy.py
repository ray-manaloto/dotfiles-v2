"""Tests for tasks/py/tailnet_policy.py: HuJSON-preserving edits and the guarded apply flow."""

from __future__ import annotations

import json

import pytest
from tasks_py_loader import load_module

tp = load_module("tailnet_policy")

FAKE_KEY = "tskey-api-" + "not" + "-a-real-one"

POLICY = """// owner comment: keep me
{
\t// tag owners
\t"tagOwners": {
\t\t"tag:dev-env": ["autogroup:admin"], // trailing comment
\t\t"tag:pc-x86":  ["autogroup:admin"],
\t},
\t"acls": [
\t\t{"action": "accept", "src": ["autogroup:member"], "dst": ["*:*"]}, /* block */
\t],
\t"hosts": {"weird": "100.64.0.1"}, // "grants": [ in a comment must be ignored
\t"note": "a string with // and \\"grants\\": [ inside",
}
"""


def test_to_json_handles_comments_trailing_commas_and_strings() -> None:
    data = tp.to_json(POLICY)
    assert data["note"] == 'a string with // and "grants": [ inside'
    assert data["tagOwners"]["tag:pc-x86"] == ["autogroup:admin"]
    assert "grants" not in data


def test_plan_adds_both_sections_and_preserves_comments() -> None:
    new, missing = tp.plan(POLICY)
    assert missing == ["tagOwners", "grants", "tests"]
    assert "// owner comment: keep me" in new
    assert "/* block */" in new
    assert new.count('"grants"') == 2  # the comment mention plus the new key
    data = tp.to_json(new)
    assert tp.present(data, "grants", tp.REQUIRED_GRANT)
    assert tp.present(data, "tests", tp.REQUIRED_TEST)
    assert tp.plan(new) == (new, [])  # idempotent


def test_plan_appends_into_existing_grants_array() -> None:
    text = '{\n\t"grants": [\n\t\t{"src": ["a"], "dst": ["b"], "ip": ["*"]},\n\t],\n}\n'
    new, missing = tp.plan(text)
    assert missing == ["tagOwners", "grants", "tests"]
    grants = tp.to_json(new)["grants"]
    assert len(grants) == 3 and {"src": ["a"], "dst": ["b"], "ip": ["*"]} in grants


def test_broader_or_extra_keys_do_not_count_as_present() -> None:
    wider = {"grants": [{"src": ["tag:dev-env"], "dst": ["*"], "ip": ["tcp:443"]}]}
    app = {"grants": [dict(tp.REQUIRED_GRANT, app={"x": []})]}
    assert not tp.present(wider, "grants", tp.REQUIRED_GRANT)
    assert not tp.present(app, "grants", tp.REQUIRED_GRANT)


def test_added_lines_shows_only_insertions() -> None:
    new, _ = tp.plan(POLICY)
    lines = tp.added_lines(POLICY, new)
    assert lines and all(ln.startswith(("@@", "+")) for ln in lines)
    assert not any("100.64.0.1" in ln or "autogroup:member" in ln for ln in lines)


def test_non_array_section_is_refused() -> None:
    with pytest.raises(tp.PolicyError, match="not an array"):
        tp.plan('{"grants": {}}')


class FakeApi:
    def __init__(
        self, policy: str, *, save_status: int = 200, validate_body: bytes = b"{}"
    ):
        self.policy, self.etag = policy, '"etag-1"'
        self.save_status, self.validate_body = save_status, validate_body
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, method, path, *, body=None, headers=None):
        self.calls.append((method, path, dict(headers or {})))
        if (method, path) == ("GET", "/acl"):
            return 200, {"ETag": self.etag}, self.policy.encode()
        if (method, path) == ("POST", "/acl/validate"):
            return 200, {}, self.validate_body
        if (method, path) == ("POST", "/acl"):
            if self.save_status == 200:
                assert body is not None
                self.policy, self.etag = body.decode(), '"etag-2"'
            return self.save_status, {}, b'{"message": "precondition failed"}'
        raise AssertionError((method, path))


def test_check_is_read_only_and_exits_missing(monkeypatch, capsys) -> None:
    api = FakeApi(POLICY)
    monkeypatch.setattr(tp, "_request", api)
    assert tp.main(["--check"]) == tp.EXIT_MISSING
    assert [(m, p) for m, p, _ in api.calls] == [
        ("GET", "/acl"),
        ("POST", "/acl/validate"),
    ]
    out = capsys.readouterr().out
    assert "grants rule missing" in out and '+\t\t{ "src": ["tag:dev-env"]' in out


def test_apply_validates_backs_up_and_sends_if_match(
    monkeypatch, tmp_path, capsys
) -> None:
    api = FakeApi(POLICY)
    monkeypatch.setattr(tp, "_request", api)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert tp.main(["--apply"]) == tp.EXIT_OK
    saves = [h for m, p, h in api.calls if (m, p) == ("POST", "/acl")]
    assert saves == [{"Content-Type": "application/hujson", "If-Match": '"etag-1"'}]
    backups = list((tmp_path / "dotfiles-v2/tailnet-policy").glob("policy-*.hujson"))
    assert len(backups) == 1 and backups[0].read_text() == POLICY
    assert oct(backups[0].stat().st_mode & 0o777) == "0o600"
    assert "applied and re-read OK" in capsys.readouterr().out
    assert tp.main(["--check"]) == tp.EXIT_OK  # second run: nothing to change


def test_apply_refuses_on_concurrent_edit(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.setattr(tp, "_request", FakeApi(POLICY, save_status=412))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert tp.main(["--apply"]) == tp.EXIT_ERROR
    assert "HTTP 412" in capsys.readouterr().err


def test_validation_failure_stops_before_save(monkeypatch, capsys) -> None:
    api = FakeApi(POLICY, validate_body=json.dumps({"message": "test failed"}).encode())
    monkeypatch.setattr(tp, "_request", api)
    assert tp.main(["--apply"]) == tp.EXIT_ERROR
    assert not any((m, p) == ("POST", "/acl") for m, p, _ in api.calls)
    assert "rejected" in capsys.readouterr().err


def test_missing_key_is_reported_without_network(monkeypatch, capsys) -> None:
    monkeypatch.delenv("TAILSCALE_API_KEY", raising=False)
    assert tp.main(["--check"]) == tp.EXIT_ERROR
    assert "TAILSCALE_API_KEY is unset" in capsys.readouterr().err


def test_key_is_never_printed(monkeypatch, capsys) -> None:
    monkeypatch.setenv("TAILSCALE_API_KEY", FAKE_KEY)
    monkeypatch.setattr(tp, "_request", FakeApi(POLICY, save_status=500))
    tp.main(["--apply"])
    captured = capsys.readouterr()
    assert FAKE_KEY not in captured.out + captured.err


def test_compact_one_line_policy_never_prints_existing_text() -> None:
    text = '{"acls": [{"action": "accept", "src": ["eve@example.com"], "dst": ["*:*"]}], "grants": [{"src": ["a"], "dst": ["b"], "ip": ["*"]}], "tests": []}'
    new, missing = tp.plan(text)
    assert missing == ["tagOwners", "grants", "tests"]
    lines = tp.added_lines(text, new)
    joined = "\n".join(lines)
    assert "eve@example.com" not in joined and '"src": ["a"]' not in joined
    assert '"tag:dev-env"' in joined and "re-wrapped" in joined


def test_string_value_equal_to_section_name_is_not_the_key() -> None:
    text = '{\n\t"note": "grants",\n\t"x": {"grants": []},\n}\n'
    new, missing = tp.plan(text)
    data = tp.to_json(new)
    assert missing == ["tagOwners", "grants", "tests"]
    assert data["note"] == "grants" and data["x"] == {"grants": []}
    assert tp.present(data, "grants", tp.REQUIRED_GRANT)


def test_empty_arrays_and_comments_between_key_and_bracket() -> None:
    text = '{\n\t"grants" /* c */ : // d\n\t[],\n\t"tests": [ ],\n}\n'
    new, _ = tp.plan(text)
    data = tp.to_json(new)
    assert len(data["grants"]) == 2 and len(data["tests"]) == 2


def test_validate_rejects_non_dict_ok_body(monkeypatch, capsys) -> None:
    api = FakeApi(POLICY, validate_body=b"null")
    monkeypatch.setattr(tp, "_request", api)
    assert tp.main(["--check"]) == tp.EXIT_ERROR
    assert "unexpected JSON NoneType" in capsys.readouterr().err


def test_api_message_is_sanitized_and_capped() -> None:
    assert "\x1b" not in tp._api_message(b"\x1b[31mboom")
    long = json.dumps({"message": "x" * 1000}).encode()
    assert len(tp._api_message(long)) <= 401


def test_backup_failure_exits_error_and_never_saves(
    monkeypatch, tmp_path, capsys
) -> None:
    api = FakeApi(POLICY)
    monkeypatch.setattr(tp, "_request", api)
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("XDG_STATE_HOME", str(blocker))
    assert tp.main(["--apply"]) == tp.EXIT_ERROR
    assert not any((m, p) == ("POST", "/acl") for m, p, _ in api.calls)
    assert "unexpected" in capsys.readouterr().err


def test_ci_apt_cache_grant_is_narrow_and_tested() -> None:
    grant, test = tp.CI_APT_CACHE_GRANT, tp.CI_APT_CACHE_TEST
    assert grant == {"src": ["tag:ci"], "dst": ["tag:pc-x86"], "ip": ["tcp:3142"]}
    assert test["accept"] == ["tag:pc-x86:3142"]
    assert set(test["deny"]) == {"tag:pc-x86:22", "tag:pc-x86:443"}
    # The existing dev-env grant stays, and the two grants are independent required rules.
    assert tp.REQUIRED_GRANT["src"] == ["tag:dev-env"]
    new, missing = tp.plan(POLICY)
    data = tp.to_json(new)
    assert missing == ["tagOwners", "grants", "tests"]
    assert tp.present(data, "grants", tp.REQUIRED_GRANT)
    assert tp.present(data, "grants", grant)
    assert tp.present(data, "tests", test)
    assert len(data["grants"]) == 2 and len(data["tests"]) == 2


def test_missing_ci_grant_is_added_next_to_existing_dev_env_grant() -> None:
    text = (
        '{\n\t"grants": [\n\t\t{ "src": ["tag:dev-env"], "dst": ["tag:pc-x86"],'
        ' "ip": ["tcp:443"] },\n\t],\n}\n'
    )
    new, missing = tp.plan(text)
    assert missing == ["tagOwners", "grants", "tests"]
    grants = tp.to_json(new)["grants"]
    assert tp.CI_APT_CACHE_GRANT in grants and tp.REQUIRED_GRANT in grants
    assert len(grants) == 2
    assert tp.plan(new) == (new, [])


def test_ci_grant_does_not_open_ssh_or_https() -> None:
    """tcp:3142 is the only port; a wider ip list or extra key is not the required rule."""
    wider = {"grants": [dict(tp.CI_APT_CACHE_GRANT, ip=["tcp:3142", "tcp:22"])]}
    star = {"grants": [dict(tp.CI_APT_CACHE_GRANT, ip=["*"])]}
    assert not tp.present(wider, "grants", tp.CI_APT_CACHE_GRANT)
    assert not tp.present(star, "grants", tp.CI_APT_CACHE_GRANT)


def test_tag_owner_is_inserted_once_and_existing_owners_are_kept() -> None:
    new, missing = tp.plan(POLICY)
    assert "tagOwners" in missing
    owners = tp.to_json(new)["tagOwners"]
    assert owners["tag:ci"] == ["autogroup:admin"]
    assert owners["tag:dev-env"] == ["autogroup:admin"]  # untouched
    assert "// trailing comment" in new
    assert tp.plan(new) == (new, [])
    custom = '{"tagOwners": {"tag:ci": ["group:ops"]}}'
    kept, miss = tp.plan(custom)
    assert "tagOwners" not in miss and '"group:ops"' in kept  # never rewritten


def test_tag_owner_section_is_created_when_absent() -> None:
    new, missing = tp.plan("{\n}\n")
    assert missing[0] == "tagOwners"
    assert tp.to_json(new)["tagOwners"] == {"tag:ci": ["autogroup:admin"]}


def test_non_object_tag_owners_is_refused() -> None:
    with pytest.raises(tp.PolicyError, match="not an object"):
        tp.plan('{"tagOwners": []}')
