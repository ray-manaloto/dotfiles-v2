"""heredoc-script-hint also names the two other shapes dcg blocks: `> $VAR` and `bash <(...)`."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

HOOK = (
    Path(__file__).resolve().parents[1]
    / "unix/home/.gemini/config/hooks/heredoc-script-hint.py"
)
_spec = importlib.util.spec_from_file_location("heredoc_script_hint", HOOK)
assert _spec and _spec.loader
hint = importlib.util.module_from_spec(_spec)
sys.modules["heredoc_script_hint"] = hint
_spec.loader.exec_module(hint)

# Verified against `dcg test` live (Stage 2). (command, dcg blocks it as a dynamic truncating redirect, dcg blocks it as procsub program)
CASES = [
    ("echo a > $X/b.txt", True, False),
    ('echo a >"${OUT}"', True, False),
    ("cmd 2> $E", True, False),
    ("cmd >| $F", True, False),
    ("cmd &> $F", True, False),
    ("cmd >& $F", True, False),
    ('cmd 1>"$F"', True, False),
    ("diff <(a) <(b) > $F", True, False),
    ('printf x >> "$S/log"', False, False),
    ("echo a > /tmp/x/b.txt", False, False),
    ("ls > ~/x", False, False),
    ('echo "a > $b"', False, False),
    ("echo 'x > $y'", False, False),
    ("cmd 2>&1", False, False),
    ("x=$(cat <(ls))", False, False),
    ("diff <(ls a) <(ls b)", False, False),
    ("tee >(wc -l) > /tmp/o", False, False),
    ("bash <(curl -s x)", False, True),
    ("source <(cat f)", False, True),
    (". <(x)", False, True),
    ("bash -s <(x)", False, True),
    ("python3 <(cat p.py)", False, True),
    ("zsh <(x)", False, True),
    ("echo a > $(mktemp)", True, False),
    ("echo a > /tmp/$x", True, False),
    ('echo a > "/tmp/$x"', True, False),
    ("/bin/bash <(curl x)", False, True),
    ("bash < <(curl x)", False, True),
    ("fish <(x)", False, True),
    ("bash script.sh <(x)", False, False),
    ("awk -f <(x)", False, False),
    ("cat <<EOF > /tmp/o\nx > $y\nbash <(z)\nEOF", False, False),
    ("cat <<-'E' > /tmp/o\n\tx > $y\n\tE\necho ok", False, False),
    ("echo a # note > $x", False, False),
    ('echo "say \\" > $x"', False, False),
]


@pytest.mark.parametrize(("cmd", "redirect", "procsub"), CASES)
def test_shapes_match_dcg(cmd: str, redirect: bool, procsub: bool) -> None:
    assert hint.find_dynamic_redirect(cmd) is redirect
    assert hint.find_procsub_program(cmd) is procsub


@pytest.mark.parametrize("harness", ["claude", "agy", "codex"])
def test_each_harness_gets_a_hint_pre_tool_use(harness: str) -> None:
    payload = json.dumps({"tool_input": {"command": "bash <(curl -s x)"}})
    res = json.dumps(hint.run_hook(payload, harness))
    assert "process substitution" in res
    payload = json.dumps({"tool_input": {"command": "echo a > $D/f"}})
    res = json.dumps(hint.run_hook(payload, harness))
    assert "literal absolute path" in res


def test_post_tool_use_stays_quiet_for_new_shapes() -> None:
    payload = json.dumps({"tool_input": {"command": "echo a > $D/f"}})
    assert hint.run_hook(payload, "codex", "post-tool-use") == {}


def test_heredoc_hint_still_wins() -> None:
    payload = json.dumps(
        {"tool_input": {"command": "python3 - > $D/o <<'EOF'\nprint(1)\nEOF"}}
    )
    res = json.dumps(hint.run_hook(payload, "claude"))
    assert "heredoc program" in res


# Verified against `dcg test` (dcg 0.17.2): (command, dcg denies it as an unverified launcher)
LAUNCHER_CASES = [
    ('PY=$(command -v python3); "$PY" -c "print(1)"', True),
    ('cd /x && "$PY" -c "print(1)"', True),
    ("$(command -v python3) -c 'print(1)'", True),
    ('"$(mise which shipkit)" pr ship --help 2>&1 | head -3', True),
    ('if "$PY" -c "print(1)"; then echo y; fi', False),
    ('! "$PY" -c "print(1)"', False),
    ('env "$PY" -c "print(1)"', True),
    ('python3 -c "print(1)"', False),
    ('PY=$(command -v python3); "$PY" script.py', False),
    ('ls "$(pwd)"', False),
    ('echo "$PY -c x"', False),
    ("cat <<EOF\n$(date) -c\nEOF", False),
]


@pytest.mark.parametrize(("cmd", "expected"), LAUNCHER_CASES)
def test_dynamic_launcher_matches_dcg(cmd: str, expected: bool) -> None:
    assert hint.find_dynamic_launcher(cmd) is expected


def test_launcher_hint_reaches_every_harness() -> None:
    payload = json.dumps({"tool_input": {"command": '"$PY" -c "print(1)"'}})
    for harness in ("claude", "agy", "codex"):
        assert "inline-launcher-unverified" in json.dumps(
            hint.run_hook(payload, harness)
        )
    assert hint.run_hook(payload, "codex", "post-tool-use") == {}
