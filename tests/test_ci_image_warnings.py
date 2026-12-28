"""ci-image-warnings: the log checker and the doctor check decide on whole commands and scopes."""

from __future__ import annotations

from pathlib import Path

import pytest
from tasks_py_loader import load_module

warnings = load_module("ci_warnings")
doctor = load_module("doctor_checks")

_OUTPUTS = "${{ env.IMAGE_CACHE_EXPORT == 'true' && 'type=image,push=false' || 'type=cacheonly' }}"
_STEP = (
    "jobs:\n  b:\n    steps:\n"
    "      - name: Build\n        uses: docker/build-push-action@x\n        with:\n"
    f"          outputs: {_OUTPUTS}\n"
    "      - name: Cmd\n"
)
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


def _tree(
    tmp_path: Path, build: str, dockerfile: str, phase1b_task: str | None = None
) -> Path:
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / "docker/ubuntu").mkdir(parents=True)
    (tmp_path / ".github/workflows/ci.yml").write_text(_STEP + build, encoding="utf-8")
    (tmp_path / "docker/ubuntu/Dockerfile").write_text(dockerfile, encoding="utf-8")
    if phase1b_task is not None:
        task = tmp_path / "unix/home/.config/mise/tasks/container/phase1b"
        task.parent.mkdir(parents=True)
        task.write_text(phase1b_task, encoding="utf-8")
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
        # F8: global flags and a split `buildx \\ build`
        ("          run: docker --debug buildx build .\n", False),
        ("          run: docker -H ssh://h buildx build .\n", False),
        (
            "          run: |\n            docker buildx \\\n              build .\n",
            False,
        ),
        ("          run: docker --debug buildx build --load .\n", True),
        # F9: a chained build cannot vouch for its sibling
        ("          run: docker build --load . && docker build .\n", False),
        ("          run: docker build . ; docker buildx build --load .\n", False),
        ("          run: docker build --load . && docker build --push .\n", True),
        ("          run: FOO=1 docker build .\n", False),
        # F10: text that merely mentions a build is not a build
        ("          run: echo 'docker build .'\n", True),
        ("          run: echo hi # docker build .\n", True),
        ("          run: echo docker build && docker build .\n", False),
        ("          run: docker buildx bake --load\n", True),
        ("          run: docker buildx bake\n", False),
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


@pytest.mark.parametrize(
    "dockerfile,clean",
    [
        # F11: space-form ENV
        ("FROM a\nENV UV_LINK_MODE copy\n" + _INSTALL.replace("@PRE@", ""), True),
        # F11: a derived stage inherits the base stage's ENV
        (
            "FROM a AS base\nENV UV_LINK_MODE=copy\nFROM base\n"
            + _INSTALL.replace("@PRE@", ""),
            True,
        ),
        # a later ENV override invalidates copy
        (
            "FROM a\nENV UV_LINK_MODE=copy\nENV UV_LINK_MODE=symlink\n"
            + _INSTALL.replace("@PRE@", ""),
            False,
        ),
        # an override inside the install RUN wins over the ENV
        (
            "FROM a\nENV UV_LINK_MODE=copy\n"
            + _INSTALL.replace("@PRE@", "export UV_LINK_MODE=symlink && "),
            False,
        ),
        (
            "FROM a\nENV UV_LINK_MODE=copy\n"
            + _INSTALL.replace("@PRE@", "unset UV_LINK_MODE && "),
            False,
        ),
        # a derived stage inherits a base that never set it
        ("FROM a AS base\nFROM base\n" + _INSTALL.replace("@PRE@", ""), False),
        # no install RUN at all
        ("FROM a\nENV UV_LINK_MODE=copy\nRUN true\n", False),
    ],
)
def test_effective_uv_link_mode(tmp_path, dockerfile, clean):
    root = _tree(tmp_path, "", dockerfile)
    errors = doctor.check_ci_image_warnings(root)
    assert (errors == []) is clean, errors


_DELEGATED = (
    "RUN --mount=type=cache,id=uv-cache-amd64,target=/home/dev/.cache/uv \\\n"
    "    @PRE@mise -E container,linux run container:phase1b\n"
)
_TASK_INSTALL = "bash retry.sh mise -E container,linux install --locked\n"


@pytest.mark.parametrize(
    "dockerfile,task,clean",
    [
        # the task exports copy before its locked install
        (
            "FROM a\n" + _DELEGATED.replace("@PRE@", ""),
            "export UV_LINK_MODE=copy\n" + _TASK_INSTALL,
            True,
        ),
        # the task never assigns it; the RUN's own export applies
        (
            "FROM a\n" + _DELEGATED.replace("@PRE@", "export UV_LINK_MODE=copy && "),
            _TASK_INSTALL,
            True,
        ),
        # neither the RUN nor the task sets it
        ("FROM a\n" + _DELEGATED.replace("@PRE@", ""), _TASK_INSTALL, False),
        # the task's override wins over the RUN's copy
        (
            "FROM a\n" + _DELEGATED.replace("@PRE@", "export UV_LINK_MODE=copy && "),
            "export UV_LINK_MODE=hardlink\n" + _TASK_INSTALL,
            False,
        ),
        # an assignment after the install does not count
        (
            "FROM a\n" + _DELEGATED.replace("@PRE@", ""),
            _TASK_INSTALL + "export UV_LINK_MODE=copy\n",
            False,
        ),
        # a comment in the task is not a setting
        (
            "FROM a\n" + _DELEGATED.replace("@PRE@", ""),
            "# export UV_LINK_MODE=copy\n" + _TASK_INSTALL,
            False,
        ),
        # a bare assignment is not exported to the wrapper/mise
        (
            "FROM a\n" + _DELEGATED.replace("@PRE@", ""),
            "UV_LINK_MODE=copy\n" + _TASK_INSTALL,
            False,
        ),
        # a bare assignment exported later counts
        (
            "FROM a\n" + _DELEGATED.replace("@PRE@", ""),
            "UV_LINK_MODE=copy\nexport UV_LINK_MODE\n" + _TASK_INSTALL,
            True,
        ),
        # an env prefix on the install command counts
        (
            "FROM a\n" + _DELEGATED.replace("@PRE@", ""),
            "UV_LINK_MODE=copy bash retry.sh mise -E container,linux install --locked\n",
            True,
        ),
        # a bare task assignment overrides an ENV-exported inherited value
        (
            "FROM a\nENV UV_LINK_MODE=copy\n" + _DELEGATED.replace("@PRE@", ""),
            "UV_LINK_MODE=hardlink\n" + _TASK_INSTALL,
            False,
        ),
        # ...and a bare override of an inherited hardlink can restore copy
        (
            "FROM a\nENV UV_LINK_MODE=hardlink\n" + _DELEGATED.replace("@PRE@", ""),
            "UV_LINK_MODE=copy\n" + _TASK_INSTALL,
            True,
        ),
        # a bare task assignment overrides a RUN-exported inherited value
        (
            "FROM a\n" + _DELEGATED.replace("@PRE@", "export UV_LINK_MODE=copy && "),
            "UV_LINK_MODE=hardlink\n" + _TASK_INSTALL,
            False,
        ),
        # a prefix on an unrelated command is scoped to that command only:
        # a later bare export must not resurrect it for the install
        (
            "FROM a\n" + _DELEGATED.replace("@PRE@", ""),
            "UV_LINK_MODE=copy true\nexport UV_LINK_MODE\n" + _TASK_INSTALL,
            False,
        ),
        # a RUN env prefix exports into the task: a bare task override applies
        (
            "FROM a\n" + _DELEGATED.replace("@PRE@", "UV_LINK_MODE=copy "),
            "UV_LINK_MODE=hardlink\n" + _TASK_INSTALL,
            False,
        ),
        # ...and a bare task assignment can restore copy over a prefixed hardlink
        (
            "FROM a\n" + _DELEGATED.replace("@PRE@", "UV_LINK_MODE=hardlink "),
            "UV_LINK_MODE=copy\n" + _TASK_INSTALL,
            True,
        ),
        # a RUN prefix on an earlier command is scoped to that command: with a
        # silent task the install receives no UV_LINK_MODE at all
        (
            "FROM a\nRUN --mount=type=cache,id=uv-cache-amd64,target=/home/dev/.cache/uv "
            "UV_LINK_MODE=copy true && mise -E container,linux run container:phase1b\n",
            _TASK_INSTALL,
            False,
        ),
        # ...but the task's own export still saves that shape
        (
            "FROM a\nRUN --mount=type=cache,id=uv-cache-amd64,target=/home/dev/.cache/uv "
            "UV_LINK_MODE=copy true && mise -E container,linux run container:phase1b\n",
            "export UV_LINK_MODE=copy\n" + _TASK_INSTALL,
            True,
        ),
        # one recognizer for the locked install: flags between install and
        # --locked still locate it, so a later export does not count
        (
            "FROM a\n" + _DELEGATED.replace("@PRE@", ""),
            "mise -E container,linux install --jobs 4 --locked\nexport UV_LINK_MODE=copy\n",
            False,
        ),
        (
            "FROM a\n" + _DELEGATED.replace("@PRE@", ""),
            "export UV_LINK_MODE=copy\nmise -E container,linux install --jobs 4 --locked\n",
            True,
        ),
        # delegation without the task file cannot be verified clean
        ("FROM a\n" + _DELEGATED.replace("@PRE@", ""), None, False),
    ],
)
def test_delegated_phase1b_uv_link_mode(tmp_path, dockerfile, task, clean):
    root = _tree(tmp_path, "", dockerfile, phase1b_task=task)
    errors = doctor.check_ci_image_warnings(root)
    assert (errors == []) is clean, errors


@pytest.mark.parametrize(
    "task",
    [
        # no install at all: an export alone must not pass
        "export UV_LINK_MODE=copy\nexit 0\n",
        # an unlocked install is not the locked Phase 1b install
        "export UV_LINK_MODE=copy\nmise -E container,linux install\n",
    ],
)
def test_delegated_task_requires_locked_install(tmp_path, task):
    dockerfile = "FROM a\n" + _DELEGATED.replace("@PRE@", "")
    root = _tree(tmp_path, "", dockerfile, phase1b_task=task)
    errors = doctor.check_ci_image_warnings(root)
    assert any("locked" in error for error in errors), errors


def test_every_build_push_action_step_needs_its_own_exporter(tmp_path):
    root = _tree(tmp_path, "", GOOD_DOCKERFILE)
    ci = root / ".github/workflows/ci.yml"
    ci.write_text(
        ci.read_text(encoding="utf-8")
        + "      - name: Second\n        uses: docker/build-push-action@x\n"
        "        with:\n          push: false\n",
        encoding="utf-8",
    )
    errors = doctor.check_ci_image_warnings(root)
    assert len(errors) == 1 and "Second" in errors[0], errors


@pytest.mark.parametrize(
    "output",
    [
        "type=image,push=false",
        "type=cacheonly",
        _OUTPUTS.replace("==", "!="),
        _OUTPUTS.replace("push=false", "push=true"),
        _OUTPUTS.replace("type=cacheonly", ""),
        _OUTPUTS + "\n          outputs: type=cacheonly",
    ],
)
def test_exporter_must_distinguish_reader_and_writer(tmp_path, output):
    root = _tree(tmp_path, "", GOOD_DOCKERFILE)
    ci = root / ".github/workflows/ci.yml"
    ci.write_text(_STEP.replace(_OUTPUTS, output), encoding="utf-8")
    errors = doctor.check_ci_image_warnings(root)
    assert len(errors) == 1 and "outputs:" in errors[0], errors


def test_no_build_push_action_step_is_an_error(tmp_path):
    root = _tree(tmp_path, "", GOOD_DOCKERFILE)
    (root / ".github/workflows/ci.yml").write_text("jobs: {}\n", encoding="utf-8")
    assert any(
        "no docker/build-push-action" in e for e in doctor.check_ci_image_warnings(root)
    )


FIXTURE = Path(__file__).parent / "fixtures" / "ci-warnings" / "main-image-build.txt"
ROOT = Path(__file__).resolve().parent.parent


def _fixture_lines() -> list[str]:
    return FIXTURE.read_text(encoding="utf-8").splitlines()


def test_real_log_payload_rows_are_not_warnings():
    lines = _fixture_lines()
    # the push-event dump's commit messages quote the searched words: the fixture exercises that
    payload = [
        m for raw in lines if (m := warnings.message(raw)) and m.startswith('"message"')
    ]
    assert any(warnings._WARNING.search(m) for m in payload)
    found = warnings.warnings_in(lines)
    assert found == [
        "warn: Unsupported engine",
        "warn:   superstatic@10.0.0: wanted node 20 || 22 || 24, got 26.14.0",
    ]


def test_real_log_is_clean_with_the_reviewed_allowlist():
    allow = warnings.load_allowlist(ROOT)
    allowed, bad = warnings.classify(warnings.warnings_in(_fixture_lines()), allow)
    assert bad == {} and sum(allowed.values()) == 2


def test_an_unlisted_engine_warning_still_fails():
    allow = warnings.load_allowlist(ROOT)
    _, bad = warnings.classify(
        [
            "warn: Unsupported engine",
            "warn:   other@1.0.0: wanted node 20, got 26.14.0",
        ],
        allow,
    )
    assert list(bad) == ["warn:   other@1.0.0: wanted node 20, got 26.14.0"]


def test_a_planted_warning_in_the_real_log_is_unexpected():
    lines = [
        *_fixture_lines(),
        "Image Build (linux/amd64)\tUNKNOWN STEP\t2026-12-05T23:00:09.0Z #39 44.00 warning: planted",
    ]
    allow = warnings.load_allowlist(ROOT)
    _, bad = warnings.classify(warnings.warnings_in(lines), allow)
    assert list(bad) == ["warning: planted"]


def test_a_log_without_an_image_build_is_not_clean():
    assert warnings.image_built(_fixture_lines())
    assert not warnings.image_built(["##[group]Run actions/checkout", "all good"])
    assert warnings.main(["--root", str(ROOT), "--log", str(FIXTURE)]) == 0


def test_cache_only_build_still_checks_warnings(tmp_path):
    prefix = "Image Build (linux/arm64)\tUNKNOWN STEP\t2026-12-27T00:00:00.0Z "
    log = tmp_path / "reader.log"
    log.write_text(
        f"{prefix}  outputs: type=cacheonly\n"
        f"{prefix}##[group]Metadata\n"
        f'{prefix}  "buildx.build.ref": "builder/node/abcd1234",\n',
        encoding="utf-8",
    )
    args = ["--root", str(ROOT), "--log", str(log)]
    assert warnings.main(args) == 0
    with log.open("a", encoding="utf-8") as stream:
        stream.write(f"{prefix}##[warning]unexpected\n")
    assert warnings.main(args) == 1


@pytest.mark.parametrize(
    "lines",
    [
        ["outputs: type=cacheonly", "##[error]buildx failed with: exit code: 1"],
        ["outputs: type=cacheonly", "##[group]Reference", "builder/node/abcd1234"],
        [
            "outputs: type=cacheonly",
            "#8 0.1 ##[group]Metadata",
            '#8 0.2 "buildx.build.ref": "builder/node/abcd1234"',
        ],
        ["outputs: type=cacheonly", '"buildx.build.ref": "builder/node/abcd1234"'],
        ["outputs: type=cacheonly", "##[group]Metadata", '"buildx.build.ref": ""'],
        [
            "outputs: type=image,push=false",
            "##[group]Metadata",
            '"buildx.build.ref": "builder/node/abcd1234"',
        ],
    ],
)
def test_unfinished_build_or_missing_writer_digest_is_not_clean(lines):
    assert not warnings.image_built(lines)


def test_main_rejects_a_log_with_no_image_build(tmp_path):
    log = tmp_path / "job.log"
    log.write_text("nothing built here\n", encoding="utf-8")
    assert warnings.main(["--root", str(ROOT), "--log", str(log)]) == 2


def test_allowlist_entries_need_a_date(tmp_path):
    asset = tmp_path / warnings.ALLOWLIST
    asset.parent.mkdir(parents=True)
    asset.write_text('{"entries": [{"pattern": "x", "reason": "r"}]}', encoding="utf-8")
    with pytest.raises(ValueError, match="added"):
        warnings.load_allowlist(tmp_path)


@pytest.mark.parametrize(
    "build,clean",
    [
        ("          run: x=$(docker buildx build .)\n", False),
        ("          run: if c; then docker build .; fi\n", False),
        ("          run: sudo docker build .\n", False),
        ("          run: time docker image build .\n", False),
        ("          run: docker builder build .\n", False),
        ("          run: docker buildx --builder b build .\n", False),
        ("          run: docker buildx --builder b build --load .\n", True),
        ("          run: docker build --load=false .\n", False),
        ("          run: docker build -o- .\n", True),
        ("          run: docker build --output=type=oci .\n", True),
        ('          run: echo "a; docker build ."\n', True),
        ('          run: docker build -t "a;b" --load .\n', True),
    ],
)
def test_build_parsing_review_cases(tmp_path, build, clean):
    errors = doctor.check_ci_image_warnings(_tree(tmp_path, build, GOOD_DOCKERFILE))
    assert (errors == []) is clean, errors


def test_empty_env_clears_uv_link_mode_and_mise_run_is_not_install(tmp_path):
    cleared = "FROM a\nENV UV_LINK_MODE=copy\nENV UV_LINK_MODE=\n" + _INSTALL.replace(
        "@PRE@", ""
    )
    assert doctor.check_ci_image_warnings(_tree(tmp_path, "", cleared))
    run_only = (
        "FROM a\nENV UV_LINK_MODE=copy\n"
        "RUN --mount=type=cache,id=uv-cache,target=/x mise run install\n"
    )
    assert doctor.check_ci_image_warnings(_tree(tmp_path / "b", "", run_only))


def test_a_quoted_warning_row_that_is_not_json_still_counts():
    assert warnings.warnings_in(['"x" warning: real']) == ['"x" warning: real']
    assert warnings.warnings_in(['"message": "x warning: y"']) == []
