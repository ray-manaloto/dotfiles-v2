"""Pure logic of the mise host floor guard (#1004 B3). The binary move itself is proven live in a disposable container (PR body), not faked here."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "mise_host_floor",
    Path(__file__).resolve().parents[1] / "tasks/py/mise_host_floor.py",
)
assert SPEC is not None and SPEC.loader is not None
floor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(floor)


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ('min_version = "2026.12.11"\n', "2026.12.11"),
        ('[settings]\nmin_version = "2026.12.11"\n', "2026.12.11"),
        ("[tools]\n", None),
    ],
)
def test_floors_from_texts_reads_a_plain_floor_or_none(text, want):
    got = floor.floors_from_texts({"mise.toml": text})
    assert got == ({} if want is None else {"mise.toml": want})


@pytest.mark.parametrize(
    "text", ['min_version = { hard = "2026.12.11" }\n', "min_version = '2026.12.11'\n"]
)
def test_floors_from_texts_refuses_a_form_it_cannot_read(text):
    with pytest.raises(RuntimeError, match="cannot parse the min_version"):
        floor.floors_from_texts({"mise.toml": text})


@pytest.mark.parametrize(
    ("running", "required", "older"),
    [
        ("2026.12.10", "2026.12.11", True),
        ("2026.12.11", "2026.12.11", False),
        ("2026.12.9", "2026.12.11", True),  # numeric, not lexical
        ("2027.1.1", "2026.12.11", False),
    ],
)
def test_older_compares_numerically(running, required, older):
    assert floor._older(running, required) is older


def _git(repo, *args):
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=F",
            "-c",
            "user.email=f@example.com",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_texts_from_git_reads_the_commit_the_ref_names_not_the_working_tree(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / "mise.toml").write_text('min_version = "2026.12.11"\n')
    _git(tmp_path, "add", "mise.toml")
    _git(tmp_path, "commit", "-q", "-m", "floor")
    (tmp_path / "mise.toml").write_text('min_version = "2999.1.1"\n')  # uncommitted
    commit, texts = floor.texts_from_git(tmp_path, "HEAD")
    assert commit == _git(tmp_path, "rev-parse", "HEAD")
    assert floor.floors_from_texts(texts) == {
        "mise.toml": "2026.12.11"
    }  # the second file is absent: no floor


def test_texts_from_git_fails_closed_on_an_unknown_ref(tmp_path):
    _git(tmp_path, "init", "-q")
    with pytest.raises(RuntimeError, match="cannot resolve"):
        floor.texts_from_git(tmp_path, "origin/nope")
