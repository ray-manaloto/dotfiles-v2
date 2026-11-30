"""isolated-import-lint: `python3 -I script.py` must not rely on sibling imports (prop-1d1e06e26a7a)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LINT = ROOT / "tasks/py/isolated_import_lint.py"
BOOT = "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parent))\n"


def lint(root: Path, *files: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(LINT), "--root", str(root), *files],
        capture_output=True,
        text=True,
        check=False,
    )


def run_isolated(root: Path, script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", script],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )


def pair(root: Path, a_body: str) -> None:
    (root / "tasks").mkdir()
    (root / "tasks/b.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (root / "tasks/a.py").write_text(a_body + "print(b.f())\n", encoding="utf-8")


def test_red_then_green(tmp_path: Path) -> None:
    pair(tmp_path, "import b\n")
    (tmp_path / "mise.toml").write_text(
        '[tasks.x]\nrun = "python3 -I -B tasks/a.py"\n', encoding="utf-8"
    )
    assert "ModuleNotFoundError" in run_isolated(tmp_path, "tasks/a.py").stderr
    red = lint(tmp_path, "mise.toml")
    assert red.returncode == 1
    assert "mise.toml:2: isolated-sibling-import" in red.stderr
    assert "tasks/a.py:1" in red.stderr and "`b`" in red.stderr

    (tmp_path / "tasks/a.py").write_text(
        BOOT + "import b\nprint(b.f())\n", encoding="utf-8"
    )
    assert run_isolated(tmp_path, "tasks/a.py").stdout.strip() == "1"
    assert lint(tmp_path, "mise.toml").returncode == 0


def test_import_before_bootstrap_still_fails(tmp_path: Path) -> None:
    pair(tmp_path, "import b\n" + BOOT)
    (tmp_path / "mise.toml").write_text(
        'run = "python3 -I -B tasks/a.py"\n', encoding="utf-8"
    )
    assert lint(tmp_path, "mise.toml").returncode == 1


def test_no_isolation_flag_and_stdlib_and_optional_are_ignored(tmp_path: Path) -> None:
    pair(tmp_path, "import b\n")
    (tmp_path / "tasks/c.py").write_text(
        "import json\ntry:\n    import b\nexcept ImportError:\n    b = None\n",
        encoding="utf-8",
    )
    (tmp_path / "mise.toml").write_text(
        'a = "python3 -B tasks/a.py"\nc = "python3 -I -B tasks/c.py"\nd = "python3 -I -B -c \'import b\'"\n',
        encoding="utf-8",
    )
    assert lint(tmp_path, "mise.toml").returncode == 0


def test_flag_spellings_continuations_hk_argv_and_vars(tmp_path: Path) -> None:
    pair(tmp_path, "import b\n")
    (tmp_path / "hk.pkl").write_text(
        'check = new Command { argv = List("python3", "-I", "-B",\n    "tasks/a.py") }\n',
        encoding="utf-8",
    )
    (tmp_path / "t").write_text(
        'exec python3 -IB \\\n  "${MISE_PROJECT_ROOT:?}/tasks/a.py"\n', encoding="utf-8"
    )
    (tmp_path / "w.yml").write_text(
        "run: /usr/bin/python3 -B -I tasks/a.py\n", encoding="utf-8"
    )
    out = lint(tmp_path, "hk.pkl", "t", "w.yml").stderr
    assert "hk.pkl:1:" in out
    assert "t:1:" in out
    assert "w.yml:1:" in out


def test_shebang_is_an_invocation(tmp_path: Path) -> None:
    pair(tmp_path, "#!/usr/bin/env -S /usr/bin/python3 -I -B\nimport b\n")
    assert lint(tmp_path, "tasks/a.py").returncode == 1


def test_unittest_and_pytest_cwd_forms(tmp_path: Path) -> None:
    (tmp_path / "mise.toml").write_text(
        'a = "python3 -I -B -m unittest test_review"\n'
        "b = \"python3 -I -B -m unittest discover -s dir -p 'test_*.py'\"\n"
        'c = "python3 -I -m pytest --pyargs pkg"\n'
        'd = "python3 -B -m unittest test_review"\n',
        encoding="utf-8",
    )
    err = lint(tmp_path, "mise.toml").stderr
    assert "mise.toml:1: isolated-unittest-cwd" in err
    assert "mise.toml:3: isolated-pytest-cwd" in err
    assert ":2:" not in err and ":4:" not in err


def test_review_round_1_shapes(tmp_path: Path) -> None:
    pair(tmp_path, "import b\n")
    (tmp_path / "mise.toml").write_text(
        'a = "python3 -I -W error tasks/a.py"\n'
        'b = "python3 -I -X utf8 tasks/a.py"\n'
        'c = "python3 -I \\"tasks/a.py\\""\n',
        encoding="utf-8",
    )
    err = lint(tmp_path, "mise.toml").stderr
    assert all(f"mise.toml:{n}: isolated-sibling-import" in err for n in (1, 2, 3))


def test_bootstrap_must_be_in_scope_and_live(tmp_path: Path) -> None:
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks/b.py").write_text("X = 1\n", encoding="utf-8")
    cases = {
        "fn.py": "import sys\ndef f():\n    sys.path.insert(0, '.')\nimport b\n",
        "dead.py": "import sys\nif False:\n    sys.path.insert(0, '.')\nimport b\n",
    }
    ok = {
        "typing.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import b\n",
        "local.py": "import sys\ndef f():\n    sys.path.insert(0, '.')\n    import b\n",
    }
    for name, body in {**cases, **ok}.items():
        (tmp_path / "tasks" / name).write_text(body, encoding="utf-8")
    runs = "".join(
        f'x{i} = "python3 -I -B tasks/{n}"\n' for i, n in enumerate([*cases, *ok])
    )
    (tmp_path / "mise.toml").write_text(runs, encoding="utf-8")
    err = lint(tmp_path, "mise.toml").stderr
    assert "mise.toml:1:" in err and "mise.toml:2:" in err
    assert "mise.toml:3:" not in err and "mise.toml:4:" not in err


def test_extensionless_shebang_task_and_unreadable_file(tmp_path: Path) -> None:
    pair(tmp_path, "")
    (tmp_path / "tasks/task").write_text(
        "#!/usr/bin/env -S python3 -I\nimport b\n", encoding="utf-8"
    )
    assert lint(tmp_path, "tasks/task").returncode == 1
    missing = lint(tmp_path, "nope.toml")
    assert missing.returncode == 1 and "isolated-unreadable" in missing.stderr


def test_round_2_shapes(tmp_path: Path) -> None:
    pair(tmp_path, "import b\n")
    (tmp_path / "tasks/ns").mkdir()
    (tmp_path / "tasks/ns/m.py").write_text("", encoding="utf-8")
    (tmp_path / "tasks/n.py").write_text("import ns\n", encoding="utf-8")
    (tmp_path / "tasks/c.py").write_text(
        "async def f(a):\n    async with a:\n        import b\n", encoding="utf-8"
    )
    (tmp_path / "doc.md").write_text(
        "`python3 -I tasks/a.py`\n"
        "python3 -I tasks/n.py,\n"
        "python3 -I tasks/c.py\n"
        "python3 -Im unittest test_x\n"
        "python3 -I -m pytest tests/\necho foo --pyargs bar\n"
        "python3 -I -m unittest\necho hi\n",
        encoding="utf-8",
    )
    err = lint(tmp_path, "doc.md").stderr
    for n in (1, 2, 3):
        assert f"doc.md:{n}: isolated-sibling-import" in err
    assert "doc.md:4: isolated-unittest-cwd" in err
    assert "doc.md:5:" not in err and "doc.md:7:" not in err


def test_allow_comment(tmp_path: Path) -> None:
    pair(tmp_path, "import b\n")
    (tmp_path / "mise.toml").write_text(
        'run = "python3 -I -B tasks/a.py" # isolated-ok: b is vendored\n',
        encoding="utf-8",
    )
    assert lint(tmp_path, "mise.toml").returncode == 0


def test_current_tree_is_clean() -> None:
    res = subprocess.run(
        [sys.executable, "-I", "-B", str(LINT)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
