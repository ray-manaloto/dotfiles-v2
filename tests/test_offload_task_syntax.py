"""Compile extensionless Python file tasks with the project's minimum Python."""

import subprocess
from pathlib import Path


def test_python_offload_tasks_compile(tmp_path):
    root = Path(__file__).resolve().parents[1] / "tasks/offload"
    tasks = sorted(
        path
        for path in root.rglob("*")
        if path.is_file()
        and (path.suffix == ".py" or b"python" in path.read_bytes().split(b"\n", 1)[0])
    )
    assert tasks
    subprocess.run(
        [
            "python3.15",
            "-I",
            "-X",
            f"pycache_prefix={tmp_path}",
            "-m",
            "py_compile",
            *tasks,
        ],
        check=True,
    )
