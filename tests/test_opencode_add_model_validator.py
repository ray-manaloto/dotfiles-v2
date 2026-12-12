"""Unit tests for the opencode-add-model validator: JSONC parsing and pinned schemas."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "unix/home/.agents/skills/opencode-add-model/scripts/validate_config.py"
)


def _load_validator() -> Any:
    spec = importlib.util.spec_from_file_location("validate_config", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_block_comment_does_not_merge_tokens() -> None:
    validator = _load_validator()
    # Removing `/* c */` outright would turn [1/* c */2] into the valid JSON [12].
    with pytest.raises(json.JSONDecodeError):
        validator.parse_jsonc("[1/* c */2]")
    assert validator.parse_jsonc("[1, /* c */ 2]") == [1, 2]
    assert validator.parse_jsonc('{"a": 1 /* c */, "b": 2}') == {"a": 1, "b": 2}


def test_unterminated_block_comment_is_rejected() -> None:
    validator = _load_validator()
    with pytest.raises(ValueError, match="unterminated block comment"):
        validator.parse_jsonc('{"a": 1} /* unterminated')


def test_line_comment_ends_at_lone_cr() -> None:
    validator = _load_validator()
    assert validator.parse_jsonc('{\r// c\r"a": 1\r}') == {"a": 1}


def test_trailing_comma_only_after_a_member_or_element() -> None:
    validator = _load_validator()
    assert validator.parse_jsonc("{}") == {}
    assert validator.parse_jsonc('{"a": 1,}') == {"a": 1}
    assert validator.parse_jsonc("[1,]") == [1]
    for malformed in ("{,}", "[,]", '{"a":,}'):
        with pytest.raises(json.JSONDecodeError):
            validator.parse_jsonc(malformed)


def test_non_json_constants_are_rejected() -> None:
    validator = _load_validator()
    for text in ('{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}'):
        with pytest.raises(ValueError):
            validator.parse_jsonc(text)


def test_unknown_option_and_extra_positionals_are_usage_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    validator = _load_validator()
    for argv in (
        ["validate_config.py", "--expectt", "acme/m"],
        ["validate_config.py", "a.json", "b.json"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exc:
            validator.main()
        assert exc.value.code == 2


def test_empty_expect_is_a_usage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    validator = _load_validator()
    for selector in ("", "acme", "acme/", "acme/#high"):
        monkeypatch.setattr(
            sys, "argv", ["validate_config.py", "opencode.json", "--expect", selector]
        )
        with pytest.raises(SystemExit) as exc:
            validator.main()
        assert exc.value.code == 2, selector


def test_refresh_writes_nothing_when_a_fetch_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    validator = _load_validator()
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    monkeypatch.setattr(
        validator,
        "SCHEMA_SOURCES",
        {validator.SCHEMA_URL: first, validator.MODELS_DEV_SCHEMA_URL: second},
    )

    def _fetch(url: str) -> Any:
        if url == validator.SCHEMA_URL:
            return {"type": "object", "properties": {}, "$defs": {}}
        raise OSError("boom")

    monkeypatch.setattr(validator, "fetch_json", _fetch)
    monkeypatch.setattr(sys, "argv", ["validate_config.py", "--refresh-schema"])
    with pytest.raises(SystemExit) as exc:
        validator.main()
    assert exc.value.code == 2
    assert not first.exists() and not second.exists(), (
        "a partial refresh must not leave a mismatched pair of schemas"
    )


def test_refresh_rejects_an_empty_schema(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    validator = _load_validator()
    target = tmp_path / "a.json"
    monkeypatch.setattr(validator, "SCHEMA_SOURCES", {validator.SCHEMA_URL: target})
    monkeypatch.setattr(validator, "fetch_json", lambda url: {})
    monkeypatch.setattr(sys, "argv", ["validate_config.py", "--refresh-schema"])
    with pytest.raises(SystemExit) as exc:
        validator.main()
    assert exc.value.code == 2
    assert not target.exists(), "an empty schema must never be published"


def test_validation_run_uses_no_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    validator = _load_validator()

    def _no_network(url: str) -> Any:
        raise AssertionError(f"network used: {url}")

    monkeypatch.setattr(validator, "fetch_json", _no_network)
    monkeypatch.setattr(
        validator.urllib.request,
        "urlopen",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("network used")),
    )
    config = tmp_path / "opencode.json"
    config.write_text(
        '{"$schema": "https://opencode.ai/config.json",'
        ' "providers": {"acme": {'
        '"package": "@opencode/ai/providers/openai-compatible",'
        '"models": {"m": {"name": "M", "limit": {"context": 1000, "output": 100}}}}}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys, "argv", ["validate_config.py", str(config), "--expect", "acme/m"]
    )
    with pytest.raises(SystemExit) as exc:
        validator.main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "FOUND: acme/m" in out
    assert out.split("FOUND: acme/m")[1].strip() == "", (
        "the matched entry must never be printed, only the selector"
    )
