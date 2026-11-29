"""swallowed-lookup-lint: shell guards never swallow a failed secret lookup (#219)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LINT = ROOT / "tasks/py/swallowed_lookup_lint.py"
# Split so this test file never matches the lint itself.
DPL = "dop" + "pler"
# Placeholders so this file never matches the lint itself.
TOOLS = {
    "DPL": DPL,
    "FNX": "fn" + "ox",
    "GHX": "g" + "h",
    "OPX": "o" + "p",
    "SEC": "secu" + "rity",
    "JQX": "j" + "q",
}
RULE = "swallowed-lookup"


def run(*paths: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(LINT), *map(str, paths)],
        capture_output=True,
        text=True,
        check=False,
    )


def write(tmp_path: Path, body: str, name: str = "t.sh") -> Path:
    path = tmp_path / name
    for token, real in TOOLS.items():
        body = body.replace(token, real)
    path.write_text(body, encoding="utf-8")
    return path


def test_red_pre_227_secret_set_form(tmp_path: Path) -> None:
    # The exact form main had before PR #227 fixed #219.
    bad = write(
        tmp_path,
        "#!/usr/bin/env bash\n"
        'raw="$(DPL secrets get "$name" --project p --config c --plain 2>/dev/null || true)"\n'
        'if [[ -z "${raw}" ]]; then write_it; fi\n',
    )
    proc = run(bad)
    assert proc.returncode == 1
    assert proc.stderr.count(RULE) == 1
    assert "t.sh:2:" in proc.stderr


@pytest.mark.parametrize(
    ("body", "line"),
    [
        pytest.param('x="$(DPL get a || true)"\n', 1, id="or-true"),
        pytest.param('x="$(DPL get a || :)"\n', 1, id="or-colon"),
        pytest.param('x=$(DPL get a || echo "")\n', 1, id="or-echo"),
        pytest.param('x="$(FNX get A 2>/dev/null || true)"\n', 1, id="fnox"),
        pytest.param('t="$(GHX auth token || true)"\n', 1, id="gh-auth"),
        pytest.param('t="$(GHX api user --jq .login || true)"\n', 1, id="gh-api"),
        pytest.param('t="$(OPX read ref || true)"\n', 1, id="op"),
        pytest.param(
            'k="$(SEC find-generic-password -s s -w || true)"\n', 1, id="security"
        ),
        pytest.param('ok="$(JQX -e .a f || true)"\n', 1, id="jq-e"),
        pytest.param('ok="$(JQX -e . <<<"$j" || true)"\n', 1, id="here-string-jq"),
        pytest.param(
            'cat <<EOF\ndon\'t\nEOF\nw="$(DPL get b || true)"\n', 4, id="apostrophe"
        ),
        pytest.param('y="$(DPL get a || echo gone >&2)"\n', 1, id="stderr-only"),
        pytest.param(
            'printf -v t "%s" "$(GHX auth token || true)"\n', 1, id="printf-v"
        ),
        pytest.param(
            'printf %s "$(DPL get a || true)" | DPL secrets set X\n', 1, id="echo-piped"
        ),
        pytest.param('y=$(DPL get a) || y=""\n', 1, id="tail-reassign"),
        pytest.param('r="$(DPL get a || return 0)"\n', 1, id="return-0"),
        pytest.param('g="$(DPL get g)" \\\n  || true\n', 1, id="tail-continuation"),
        pytest.param('t="$(env A=1 B="$x" DPL get b || true)"\n', 1, id="env-assign"),
        pytest.param('t="$(mise exec -- DPL get b || true)"\n', 1, id="mise-exec"),
        pytest.param('w="$(timeout 5 DPL get a || true)"\n', 1, id="wrapper"),
        pytest.param('w="$(sudo -u me DPL get a || true)"\n', 1, id="sudo-flags"),
        pytest.param('k="$(JQX -r -e .t f || true)"\n', 1, id="jq-r-e"),
        pytest.param('r="$(DPL get a 2>/dev/null || exit 0)"\n', 1, id="exit-0"),
        pytest.param('r="$(DPL get a; true)"\n', 1, id="semicolon-true"),
        pytest.param(
            'g="$(DPL get g)" || \\\n  true\n', 1, id="tail-continuation-after"
        ),
        pytest.param('x="$({ DPL get a; } || true)"\n', 1, id="brace-group"),
        pytest.param('r="$(DPL get a)" || echo\n', 1, id="tail-echo"),
        pytest.param('r="$(\n DPL get a ||\n true\n)"\n', 1, id="or-newline"),
        pytest.param(
            'y="$(foo "$(DPL get a || true)")"\n', 1, id="nested-reported-once"
        ),
        pytest.param('x="$(DPL get a)" || true\n', 1, id="tail-or-true"),
        pytest.param('local x="$(DPL get a || true)"\n', 1, id="local"),
        pytest.param('export X="$(DPL get a || true)"\n', 1, id="export"),
        pytest.param('[[ -n "$(DPL get a || true)" ]] && go\n', 1, id="in-guard"),
        pytest.param(
            'true\nx="$(\n  DPL get a \\\n    || true\n)"\n', 2, id="multiline"
        ),
        pytest.param('x="$(cat f | DPL get a || true)"\n', 1, id="in-pipeline"),
        pytest.param('x="${X:-$(DPL get a || true)}"\n', 1, id="default-expansion"),
        pytest.param('y="pre-$(DPL get a || true)"\n', 1, id="embedded"),
        pytest.param('read -r z <<<"$(DPL get a || true)"\n', 1, id="here-string"),
        pytest.param(
            '[[ $a == b && -n "$(DPL get a || true)" ]]\n', 1, id="guard-after-eq"
        ),
    ],
)
def test_flags_swallowed_lookups(tmp_path: Path, body: str, line: int) -> None:
    proc = run(write(tmp_path, body))
    assert proc.returncode == 1, body
    assert proc.stderr.count(RULE) == 1, proc.stderr
    assert f"t.sh:{line}:" in proc.stderr


def test_never_echoes_the_statement(tmp_path: Path) -> None:
    secret = "dp.st." + "prd." + "not-a-real-one"
    proc = run(write(tmp_path, f'x="$(DPL get {secret} || true)"\n'))
    assert proc.returncode == 1
    assert secret not in proc.stderr + proc.stdout


def test_fail_closed_and_unrelated_forms_pass(tmp_path: Path) -> None:
    good = write(
        tmp_path,
        'x="$(DPL get a)"\n'
        'x="$(DPL get a)" || exit 1\n'
        'if ! x="$(DPL get a 2>/dev/null)"; then die; fi\n'
        'n="$(grep -c pat file || true)"\n'
        'v="$(git rev-parse HEAD || echo none)"\n'
        "DPL get a || true\n"
        'echo "$(DPL get a || true)"\n'
        "x=$((1 || 0))\n"
        'have="$(command -v FNX || true)"\n'
        'x="$(DPL get a || { echo missing >&2; exit 1; })"\n'
        'x="$(DPL get a || echo gone >&2; exit 1)"\n'
        'x="$(DPL get a || { echo e >&2; false; })"\n'
        'x="$(DPL get a)" || echo failed >&2; exit 1\n'
        'x="$(DPL get a)" || x="$(DPL get b)"\n'
        '#x="$(DPL get a || true)"\n'
        'x="$(JQX -r .x f | sed -e s/a/b/ || true)"\n'
        '# x="$(DPL get a || true)"\n'
        'y=1  # x="$(DPL get a || true)"\n'
        "msg='$(DPL get a || true)'\n"
        "out=\"$(cat <<'EOF'\nDPL get a || true\nEOF\n)\"\n",
    )
    proc = run(good)
    assert proc.returncode == 0, proc.stderr


def test_allow_marker(tmp_path: Path) -> None:
    ok = write(
        tmp_path,
        '# lookup-ok: absent value is the documented "not configured" state\n'
        'a="$(DPL get a || true)"\n'
        'b="$(DPL get b || true)"  # lookup-ok: optional hint only\n'
        'c="$(\n  DPL get c || true  # lookup-ok: on the continuation\n)"\n',
    )
    proc = run(ok)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    "body",
    [
        pytest.param('# lookup-ok:\nx="$(DPL get a || true)"\n', id="no-reason"),
        pytest.param(
            'x="$(DPL get a || true)"  # lookup-ok: r\ny="$(DPL get b || true)"\n',
            id="same-line-marker-does-not-bleed",
        ),
        pytest.param(
            'z=1  # lookup-ok: not a comment-only line\nx="$(DPL get a || true)"\n',
            id="code-line-above-does-not-count",
        ),
    ],
)
def test_allow_marker_rejected(tmp_path: Path, body: str) -> None:
    proc = run(write(tmp_path, body))
    assert proc.returncode == 1
    assert proc.stderr.count(RULE) == 1, proc.stderr


def test_skips_binary_and_missing_files(tmp_path: Path) -> None:
    blob = tmp_path / "blob.bin"
    blob.write_bytes(b"\0" + f'x="$({DPL} get a || true)"\n'.encode())
    assert run(blob, tmp_path / "missing.sh", tmp_path).returncode == 0


def test_current_tree_is_clean() -> None:
    files = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    # Mirrors the hk step's globs (docs and tests/*.py are not passed to it).
    scoped = [
        f
        for f in files
        if f.startswith(
            (
                "tasks/",
                "unix/home/.config/mise/tasks/",
                "unix/home/.local/bin/",
                "docker/",
                ".github/workflows/",
                "unix/home/.config/zsh/",
            )
        )
        or (f.startswith("unix/home/.agents/skills/") and "/scripts/" in f)
        or f.endswith((".sh", ".zsh"))
    ]
    assert scoped
    proc = run(*(ROOT / f for f in scoped))
    assert proc.returncode == 0, proc.stderr
