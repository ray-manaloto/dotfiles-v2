"""cpp:smoke prints one verdict per step and fails closed: any red step means NOT READY and exit 1."""

from __future__ import annotations

import subprocess
from pathlib import Path

SMOKE = Path(__file__).resolve().parents[1] / "tasks" / "cpp" / "smoke"


def _exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _compiler(path: Path, program_output: str, version: str = "16.2.0") -> Path:
    # Answers -dumpversion/--version, and "compiles" by writing a program that prints program_output.
    return _exe(
        path,
        f"""case "$1" in -dumpversion) echo {version}; exit 0;; --version) echo "fake {version}"; exit 0;; esac
out=""
while (($#)); do if [[ $1 == -o ]]; then shift; out="$1"; fi; shift; done
printf '#!/bin/sh\\necho {program_output}\\n' > "$out"
chmod +x "$out"
""",
    )


def _run(
    tmp_path: Path, *, reflection_ok: bool, clang_out: str, gcc: tuple[str, str] | None
) -> subprocess.CompletedProcess[str]:
    clang = _compiler(tmp_path / "pin" / "clang++", clang_out, "21.0.0")
    reflection = _exe(
        tmp_path / "pin" / "reflection",
        'if [[ ${1:-} == --print-cxx ]]; then echo "$(dirname "$0")/clang++"; exit 0; fi\n'
        + (
            'echo "clang-p2996@1: reflection returned 42"\n'
            if reflection_ok
            else 'echo "no pin" >&2; exit 1\n'
        ),
    )
    assert clang.is_file()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in (
        "dirname",
        "mktemp",
        "head",
        "uname",
        "ln",
        "mkdir",
        "rm",
        "xcrun",
        "cat",
        "bash",
        "chmod",
    ):
        real = subprocess.run(
            ["/bin/sh", "-c", f"command -v {tool}"], capture_output=True, text=True
        ).stdout.strip()
        if real:
            (bindir / tool).symlink_to(real)
    if gcc is not None:
        _compiler(bindir / "g++-16", gcc[0], gcc[1])
    env = {
        "PATH": str(bindir),
        "HOME": str(tmp_path),
        "CPP_SMOKE_REFLECTION": str(reflection),
    }
    return subprocess.run(
        ["/bin/bash", str(SMOKE)],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )


def test_every_step_green_is_ready(tmp_path: Path) -> None:
    result = _run(tmp_path, reflection_ok=True, clang_out="42", gcc=("42", "16.2.0"))

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "cpp:smoke: PASS reflection",
        "cpp:smoke: PASS clang",
        "cpp:smoke: PASS gcc",
        "cpp:smoke: READY",
    ]


def test_wrong_program_output_fails_that_step_only(tmp_path: Path) -> None:
    result = _run(tmp_path, reflection_ok=True, clang_out="41", gcc=("42", "16.2.0"))

    assert result.returncode == 1
    assert "cpp:smoke: FAIL clang" in result.stdout
    assert "cpp:smoke: PASS gcc" in result.stdout
    assert result.stdout.splitlines()[-1] == "cpp:smoke: NOT READY (failed: clang)"


def test_gcc_that_is_not_version_16_is_not_a_lane(tmp_path: Path) -> None:
    result = _run(tmp_path, reflection_ok=True, clang_out="42", gcc=("42", "15.2.0"))

    assert result.returncode == 1
    assert result.stdout.splitlines()[-1] == "cpp:smoke: NOT READY (failed: gcc)"
    assert "no GCC 16 g++" in result.stderr


def test_missing_toolchain_is_red_never_skipped(tmp_path: Path) -> None:
    result = _run(tmp_path, reflection_ok=False, clang_out="42", gcc=None)

    assert result.returncode == 1
    assert result.stdout.splitlines()[-1] == (
        "cpp:smoke: NOT READY (failed: reflection gcc)"
    )
