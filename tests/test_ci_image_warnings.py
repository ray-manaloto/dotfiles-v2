"""ci-image-warnings: the log checker and the doctor check decide on whole commands and scopes."""

from __future__ import annotations

from pathlib import Path

import pytest
from tasks_py_loader import load_module

warnings = load_module("ci_warnings")
doctor = load_module("doctor_checks")

_STEP = "          outputs: type=image,push=false\n"
_INSTALL = (
    "RUN --mount=type=cache,id=uv-cache-amd64,target=/home/dev/.cache/uv \\\n"
    "    @PRE@mise -E container,linux install --locked\n"
)


@pytest.mark.parametrize(
    "line",
    [
        "##[warning]Path Validation Error",
        "::warning::plain",
        "::warning file=app.py,line=10::property form",
        "::warning title=T,file=C:/x.py::with a drive colon",
        "WARN: LegacyKeyValueFormat",
        "2 warnings found (use docker --debug to expand):",
    ],
)
def test_warning_forms_are_found(line):
    assert warnings.warnings_in([line]) == [line]


@pytest.mark.parametrize(
    "line", ["echo '::warning file=a::x'", "::notice::fine", "all good"]
)
def test_non_warnings_are_skipped(line):
    assert warnings.warnings_in([line]) == []


def _tree(tmp_path: Path, build: str, dockerfile: str) -> Path:
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / "docker/ubuntu").mkdir(parents=True)
    (tmp_path / ".github/workflows/ci.yml").write_text(_STEP + build, encoding="utf-8")
    (tmp_path / "docker/ubuntu/Dockerfile").write_text(dockerfile, encoding="utf-8")
    return tmp_path


GOOD_DOCKERFILE = "FROM a\n" + _INSTALL.replace("@PRE@", "export UV_LINK_MODE=copy && ")


@pytest.mark.parametrize(
    "build,clean",
    [
        ("          run: docker buildx build .\n", False),
        (
            "          run: |\n            docker buildx build \\\n              --output type=cacheonly .\n",
            True,
        ),
        ("          run: docker buildx build --load .\n", True),
        ("          run: docker build --push -t x .\n", True),
    ],
)
def test_builds_are_judged_per_complete_command(tmp_path, build, clean):
    errors = doctor.check_ci_image_warnings(_tree(tmp_path, build, GOOD_DOCKERFILE))
    assert (errors == []) is clean, errors


@pytest.mark.parametrize(
    "dockerfile,clean",
    [
        (GOOD_DOCKERFILE, True),
        ("FROM a\nENV UV_LINK_MODE=copy\n" + _INSTALL.replace("@PRE@", ""), True),
        # set only in an unrelated RUN: the install RUN does not get it
        (
            "FROM a\nRUN export UV_LINK_MODE=copy && true\n"
            + _INSTALL.replace("@PRE@", ""),
            False,
        ),
        # set after the install in the same RUN
        (
            "FROM a\n"
            + _INSTALL.replace("@PRE@", "").rstrip("\n")
            + " && export UV_LINK_MODE=copy\n",
            False,
        ),
        # an ENV in an earlier stage does not carry into a stage built FROM scratch
        (
            "FROM a\nENV UV_LINK_MODE=copy\nFROM b\n" + _INSTALL.replace("@PRE@", ""),
            False,
        ),
        # a comment is not a setting
        ("FROM a\n# UV_LINK_MODE=copy\n" + _INSTALL.replace("@PRE@", ""), False),
    ],
)
def test_uv_link_mode_is_scoped_to_the_mise_install_run(tmp_path, dockerfile, clean):
    root = _tree(tmp_path, "", dockerfile)
    errors = doctor.check_ci_image_warnings(root)
    assert (errors == []) is clean, errors
