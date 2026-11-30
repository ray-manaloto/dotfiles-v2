"""local-python-lint: rejects a literal local /usr/bin/python3 in task scripts, passes the exempt shapes."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LINT = REPO / "tasks" / "py" / "local_python_lint.py"

BAD_SH = """#!/usr/bin/env bash
exec /usr/bin/python3 -I -B "$script"
done < <(/usr/bin/python3 -c 'print(1)')
"""

GOOD_SH = """#!/usr/bin/env bash
# /usr/bin/python3 in a comment is prose
ssh -o BatchMode=yes -- "$host" /usr/bin/python3 -I -B - <x.py
printf -v remote '/usr/bin/python3 -I -B - %q' "$p"  # local-python-ok: ssh remote runs on pc
# local-python-ok: fallback when mise python3 is absent
py_bin="/usr/bin/python3"
exec python3 -I -B "$script"
"""

BAD_PY = '''"""Docstring mentioning /usr/bin/python3 is fine."""
import subprocess
subprocess.run(["/usr/bin/python3", "-I", "x.py"])
cmd = "/usr/bin/python3 -I -B x.py"
'''

GOOD_PY = '''"""Runs under /usr/bin/python3 3.9."""
import subprocess
subprocess.run(["ssh", "pc", "/usr/bin/python3 -I -B -"])  # remote
subprocess.run(["python3", "-I", "x.py"])
'''


def run(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(LINT), str(path)],
        capture_output=True,
        text=True,
        check=False,
    )


def write(tmp_path: Path, name: str, body: str) -> Path:
    f = tmp_path / name
    f.write_text(body, encoding="utf-8")
    return f


def test_flags_shell_commands(tmp_path: Path) -> None:
    p = run(write(tmp_path, "task", BAD_SH))
    assert p.returncode == 1
    assert [ln.split(":")[1] for ln in p.stderr.strip().splitlines()] == ["2", "3"]


def test_passes_exempt_shell_shapes(tmp_path: Path) -> None:
    p = run(write(tmp_path, "task", GOOD_SH))
    assert (p.returncode, p.stderr) == (0, "")


def test_flags_python_command_strings_not_docstrings(tmp_path: Path) -> None:
    p = run(write(tmp_path, "tool.py", BAD_PY))
    assert p.returncode == 1
    assert [ln.split(":")[1] for ln in p.stderr.strip().splitlines()] == ["3", "4"]


def test_passes_python_docstrings_and_remote(tmp_path: Path) -> None:
    p = run(write(tmp_path, "tool.py", GOOD_PY))
    assert (p.returncode, p.stderr) == (0, "")


def test_repo_task_dirs_are_clean() -> None:
    files = subprocess.run(
        [
            "git",
            "-C",
            str(REPO),
            "ls-files",
            "-z",
            "tasks",
            "unix/home/.config/mise/tasks",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    paths = [str(REPO / f) for f in files if f and (REPO / f).is_file()]
    p = subprocess.run(
        [sys.executable, "-I", "-B", str(LINT), *paths],
        capture_output=True,
        text=True,
        check=False,
    )
    assert (p.returncode, p.stderr) == (0, "")


def test_flags_shebang_and_ssh_path_lookalike(tmp_path: Path) -> None:
    sb = run(write(tmp_path, "t1", "#!/usr/bin/env -S /usr/bin/python3 -I -B\n"))
    assert sb.returncode == 1
    sp = run(
        write(
            tmp_path,
            "t2",
            '#!/usr/bin/env bash\n/usr/bin/python3 -I -B - "${HOME}/.ssh/x" <<PY\nPY\n',
        )
    )
    assert sp.returncode == 1


def test_flags_python_file_shebang(tmp_path: Path) -> None:
    p = run(
        write(tmp_path, "h.py", "#!/usr/bin/env -S /usr/bin/python3 -I -B\nx = 1\n")
    )
    assert p.returncode == 1
    ok = run(write(tmp_path, "ok.py", "#!/usr/bin/env -S python3 -I -B\nx = 1\n"))
    assert ok.returncode == 0


def test_ssh_after_the_command_does_not_exempt(tmp_path: Path) -> None:
    p = run(write(tmp_path, "t", '/usr/bin/python3 -c 1; ssh h "x"\n'))
    assert p.returncode == 1


def test_marker_needs_a_comment_with_a_reason(tmp_path: Path) -> None:
    bare = run(write(tmp_path, "a", "/usr/bin/python3 x # local-python-ok:\n"))
    assert bare.returncode == 1
    text = run(write(tmp_path, "b", 'echo "local-python-ok: x"; /usr/bin/python3 x\n'))
    assert text.returncode == 1
    ok = run(
        write(tmp_path, "c", "/usr/bin/python3 x  # local-python-ok: host fallback\n")
    )
    assert ok.returncode == 0


def test_ssh_exemption_covers_only_its_own_command(tmp_path: Path) -> None:
    after = run(write(tmp_path, "a", 'ssh h "x"; /usr/bin/python3 y\n'))
    assert after.returncode == 1
    piped = run(write(tmp_path, "b", "ssh h true && /usr/bin/python3 y\n"))
    assert piped.returncode == 1
    remote = run(write(tmp_path, "c", 'ssh pc "cd /x; /usr/bin/python3 -I -B -"\n'))
    assert remote.returncode == 0
