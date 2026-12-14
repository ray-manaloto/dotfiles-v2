"""CodeRabbit free-tier config check: settings are read at their YAML keys, not matched as lines."""

from __future__ import annotations

from pathlib import Path

from tasks_py_loader import load_module

cc = load_module("coderabbit_config_check")
ROOT = Path(__file__).resolve().parents[1]
GOOD = (ROOT / ".coderabbit.yaml").read_text()


def check(tmp_path, text, *, private=False):
    path = tmp_path / "c.yaml"
    path.write_text(text)
    return cc.problems(path, private=private)


def test_bot_names_moved_under_the_title_keywords_fail(tmp_path):
    text = GOOD.replace(
        "    ignore_usernames:\n      - renovate[bot]\n", "    ignore_usernames:\n"
    )
    text = text.replace("      - bump\n", "      - bump\n      - renovate[bot]\n")
    assert check(tmp_path, text)


def test_wrong_pause_count_fails(tmp_path):
    assert check(tmp_path, GOOD.replace("reviewed_commits: 1", "reviewed_commits: 5"))


def test_unsupported_construct_is_rejected_not_guessed(tmp_path):
    assert any("unsupported" in p for p in check(tmp_path, GOOD + "  x: [a, b]\n"))


def test_private_file_must_disable_auto_review(tmp_path):
    on = "reviews:\n  auto_review:\n    enabled: true\n"
    assert check(tmp_path, on, private=True)
    assert not check(tmp_path, on.replace("true", "false"), private=True)


def test_wrong_scalar_type_fails(tmp_path):
    assert check(
        tmp_path, GOOD.replace("reviewed_commits: 1", "reviewed_commits: true")
    )


def test_scalar_where_a_mapping_belongs_is_a_named_refusal(tmp_path):
    for text in ("reviews: false\n", "reviews:\n  auto_review: false\n"):
        found = check(tmp_path, text, private=True) + check(tmp_path, text)
        assert found and all("not a mapping" in line for line in found), found
