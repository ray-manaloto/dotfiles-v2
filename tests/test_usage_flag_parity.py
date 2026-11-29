"""usage-flag-parity: mise file tasks expose every option of the cyclopts CLI they wrap (#234)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from tasks_py_loader import load_module

ROOT = Path(__file__).resolve().parents[1]
LINT = ROOT / "tasks/py/usage_flag_parity.py"
RULE = "usage-flag-parity"
lint = load_module("usage_flag_parity")

CLI = """
from typing import Annotated
import cyclopts

app = cyclopts.App()
JsonFlag = Annotated[bool, cyclopts.Parameter(name="--json", negative="")]


@app.command(name="run")
def run_cmd(*cmd: str, pool: str, label: str | None = None, caps: str = "", json_out: JsonFlag = False) -> int:
    return 0


@app.command(name="fetch")
def fetch_cmd(*, refresh: bool = True) -> int:
    return 0
"""

LAUNCH = (
    """from demo.cli import main; raise SystemExit(main(sys.argv[2:]))' "${lib_dir}\""""
)


def task(body: str) -> str:
    return "#!/usr/bin/env bash\n" + body


FACADE = task(
    '#USAGE flag "--pool <p>" required=#true\n'
    '#USAGE flag "--label <t>"\n'
    '#USAGE flag "--json"\n'
    'args=(run --pool "${usage_pool}" --caps "${caps_file}")\n'
    '[[ -n ${usage_label:-} ]] && args+=(--label "${usage_label}")\n'
    '[[ ${usage_json:-false} == "true" ]] && args+=(--json)\n'
    "exec python -c 'import sys; " + LAUNCH + ' "${args[@]}" -- "${cmd[@]}"\n'
)


@pytest.fixture
def lib(tmp_path: Path) -> Path:
    (tmp_path / "lib/demo").mkdir(parents=True)
    (tmp_path / "lib/demo/cli.py").write_text(CLI)
    return tmp_path / "lib"


def scan(text: str, lib: Path) -> list[tuple[int, str]]:
    return lint.scan_text(text, lib)


def test_facade_that_forwards_every_option_passes(lib: Path) -> None:
    assert scan(FACADE, lib) == []


def test_option_missing_from_the_task_is_unreachable(lib: Path) -> None:
    text = FACADE.replace('#USAGE flag "--label <t>"\n', "").replace(
        '[[ -n ${usage_label:-} ]] && args+=(--label "${usage_label}")\n', ""
    )
    (hit,) = scan(text, lib)
    assert "option --label is unreachable" in hit[1]


def test_declared_but_not_forwarded_flag_is_reported_at_its_declaration(
    lib: Path,
) -> None:
    text = FACADE.replace(
        '[[ -n ${usage_label:-} ]] && args+=(--label "${usage_label}")\n', ""
    )
    hits = scan(text, lib)
    assert (3, "#USAGE flag --label is declared but never forwarded to `run`") in hits


def test_internal_literal_option_and_markers_pass(lib: Path) -> None:
    # --caps is passed literally by the wrapper (internal); a marker allows a deliberate omission.
    text = FACADE.replace(
        '[[ -n ${usage_label:-} ]] && args+=(--label "${usage_label}")\n', ""
    )
    text = text.replace(
        '#USAGE flag "--label <t>"\n',
        "# usage-parity-ok: --label set by the caller env\n",
    )
    assert scan(text, lib) == []
    bare = FACADE.replace(
        '#USAGE flag "--label <t>"\n', "# usage-parity-ok: --label\n"
    ).replace('[[ -n ${usage_label:-} ]] && args+=(--label "${usage_label}")\n', "")
    assert scan(bare, lib), "a marker without a reason must not allow anything"


def test_package_marker_covers_every_wrapper(lib: Path) -> None:
    (lib / "demo/task-env.sh").write_text("# usage-parity-ok: --label tests only\n")
    text = FACADE.replace('#USAGE flag "--label <t>"\n', "").replace(
        '[[ -n ${usage_label:-} ]] && args+=(--label "${usage_label}")\n', ""
    )
    assert scan(text, lib) == []
    # A marker in cli.py is not a package marker: it would hide a future command's regression.
    (lib / "demo/task-env.sh").unlink()
    (lib / "demo/cli.py").write_text(CLI + "\n# usage-parity-ok: --label tests only\n")
    assert scan(text, lib)


DROPPED_LABEL = FACADE.replace('#USAGE flag "--label <t>"\n', "").replace(
    '[[ -n ${usage_label:-} ]] && args+=(--label "${usage_label}")\n', ""
)


def test_option_text_outside_arrays_and_launches_does_not_count(lib: Path) -> None:
    text = DROPPED_LABEL.replace(
        "args=(run", 'echo "pass --label to override"\nother=(x --label y)\nargs=(run'
    )
    (hit,) = scan(text, lib)
    assert "option --label is unreachable" in hit[1]


@pytest.mark.parametrize(
    "cli",
    [
        # positional-or-keyword with a default is still an option
        CLI.replace(
            "*cmd: str, pool: str, label: str | None = None,",
            "pool: str = '', label: str | None = None, *cmd: str,",
        ),
        # bare decorator and positional command name
        CLI.replace(
            '@app.command(name="run")\ndef run_cmd', '@app.command("run")\ndef run_cmd'
        ),
        CLI.replace('@app.command(name="run")\ndef run_cmd', "@app.command\ndef run"),
        # list-valued Parameter name
        CLI.replace(
            "label: str | None = None",
            'label: Annotated[str | None, cyclopts.Parameter(name=["--label", "-l"])] = None',
        ),
    ],
)
def test_other_cyclopts_declaration_forms_are_read(lib: Path, cli: str) -> None:
    (lib / "demo/cli.py").write_text(cli)
    assert scan(FACADE, lib) == []
    (hit,) = scan(DROPPED_LABEL, lib)
    assert "option --label is unreachable" in hit[1]


def test_bool_negative_spelling_counts_as_forwarded(lib: Path) -> None:
    text = task(
        "args=(fetch --no-refresh)\nexec python -c 'import sys; "
        + LAUNCH
        + ' "${args[@]}"\n'
    )
    assert scan(text, lib) == []


def test_fixed_call_with_an_unknown_option_is_reported(lib: Path) -> None:
    good = task(
        "python -c 'import sys; " + LAUNCH + " run --pool openai --caps x -- true\n"
    )
    assert scan(good, lib) == []
    (hit,) = scan(good.replace("--pool", "--pol"), lib)
    assert hit[1] == "demo `run` has no option --pol"


def test_ledger_cli_wrapper_without_group_is_caught_and_repo_is_clean(
    tmp_path: Path,
) -> None:
    run = (ROOT / "tasks/api/run").read_text()
    assert "--group" in run
    mutated = tmp_path / "run"
    mutated.write_text(
        "\n".join(line for line in run.splitlines() if "--group" not in line) + "\n"
    )
    bad = subprocess.run(
        [sys.executable, "-I", "-B", str(LINT), str(mutated)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 1
    assert f"{RULE}: api_ledger `run` option --group is unreachable" in bad.stderr
    tasks = subprocess.run(
        ["git", "ls-files", "tasks", "unix/home/.config/mise/tasks"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    clean = subprocess.run(
        [sys.executable, "-I", "-B", str(LINT), *tasks],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert clean.returncode == 0, clean.stderr
