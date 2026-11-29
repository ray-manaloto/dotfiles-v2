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
    assert missing == ["grants", "tests"]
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
    assert missing == ["grants", "tests"]
    grants = tp.to_json(new)["grants"]
    assert len(grants) == 2 and {"src": ["a"], "dst": ["b"], "ip": ["*"]} in grants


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
