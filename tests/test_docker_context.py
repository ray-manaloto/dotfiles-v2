"""Exercise Docker context selection on synthetic trees only."""

from pathlib import Path

import pytest
from tasks_py_loader import load_module

context = load_module("docker_context")


@pytest.mark.parametrize(
    ("ignore", "expected"),
    [
        ("*\n!/src/tool\n", True),
        ("*\n!/src/tool\nsrc/\n", False),
        ("*\n!./src/**\n**/tool\n", False),
        ("src/\n!src/t?ol\n", True),
        ("tool\n", True),
        ("\ufeff# comment\n.\n /src/ \n", False),
        ("**/*.local.*\n", True),
        ("**tool", False),
        ("src/[^a]ool", False),
        ("src/[!t]ool", False),
        ("**rc/tool", False),
        ("s**tool", False),
    ],
)
def test_ignore_order_and_ancestors(ignore: str, expected: bool):
    assert context.admitted("src/tool", context.patterns(ignore)) is expected


def test_escaped_ignore_pattern():
    assert not context.admitted("#tool", context.patterns(r"\#tool"))


@pytest.mark.parametrize(
    "recipe", ["Dockerfile", "sub/Dockerfile.test", "ci/tool.Containerfile"]
)
def test_recipe_specific_rules_replace_root_rules(tmp_path: Path, recipe: str):
    path = tmp_path / recipe
    path.parent.mkdir(exist_ok=True)
    path.write_text("FROM scratch\nCOPY tool /bin/\n")
    (tmp_path / ".dockerignore").write_text("*\n")
    override = recipe + ".dockerignore"
    files = {recipe, "tool", ".dockerignore", override}
    (tmp_path / override).write_text("")
    assert context.check(tmp_path, files) == []
    (tmp_path / ".dockerignore").write_text("!tool\n")
    (tmp_path / override).write_text("tool\n")
    assert context.check(tmp_path, files) == [f"{recipe}: tool excluded by {override}"]


def test_missing_descendants_and_mixed_instructions(tmp_path: Path):
    recipe = "Containerfile"
    (tmp_path / recipe).write_text(
        "FROM scratch\n"
        "COPY --from=stage /generated /bin/\n"
        "COPY $TARGETARCH/ /\n"
        "ADD https://example.org/archive /data/\n"
        "COPY --chmod=755 tool \\\n"
        "    # second source\n"
        "    bin/ /dest/\n"
        'ADD ["with space", "/data/"]\n'
    )
    (tmp_path / ".dockerignore").write_text("*\n!bin/one\n!with space\n")
    files = {recipe, ".dockerignore", "tool", "bin/one", "bin/two", "with space"}
    assert context.check(tmp_path, files) == [
        f"{recipe}: tool excluded by .dockerignore"
    ]
    (tmp_path / ".dockerignore").write_text("bin/\n")
    assert context.check(tmp_path, files) == [
        f"{recipe}: bin excluded by .dockerignore"
    ]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("COPY --link ./tool /bin/", ["tool"]),
        ('ADD ["./data/file name", "/dest"]', ["data/file name"]),
        ("COPY ./app $TARGETARCH/* other /dest/", ["app", "other"]),
        ("COPY [ab]* tool /dest/", ["tool"]),
        ("COPY --from=previous tool /dest", []),
        ("RUN <<'EOS'\nCOPY dummy /here\nEOS\nADD file /there", ["file"]),
        ("COPY <<EOF /tmp/config\nCOPY text /bin/\nEOF", []),
        ("COPY . /dest", []),
        ("# escape=`\nCOPY `\n  tool /bin/", ["tool"]),
        ("RUN <<END-1\nCOPY example /demo\nEND-1\nCOPY tool /bin/", ["tool"]),
        ("COPY tool \\\n\n /bin/", ["tool"]),
        ("RUN echo ' <<EOF '\nCOPY tool /bin/", ["tool"]),
        ('RUN echo " <<EOF " $((1 <<2 ))\nCOPY tool /bin/', ["tool"]),
        ("RUN <<EOF\n\tEOF\nCOPY text /demo\nEOF", []),
        ("RUN <<-EOF\n\tEOF\nCOPY tool /bin/", ["tool"]),
        ("FROM scratch\n# escape=`\nCOPY \\ \t\n tool /bin/", ["tool"]),
        ("# prose\n# escape=`\nCOPY \\\n tool /bin/", ["tool"]),
        ("# syntax=docker/dockerfile:1\n# escape=`\nCOPY ` \n tool /bin/", ["tool"]),
    ],
)
def test_static_sources_are_independent_of_unknown_inputs(line, expected):
    assert list(context.sources(line)) == expected


def test_incomplete_scan_fails(tmp_path: Path):
    assert context.check(tmp_path, set())
    assert context.check(tmp_path, {".dockerignore", "tool"})
    (tmp_path / ".dockerignore").write_text("*\n")
    (tmp_path / "Dockerfile").write_text("RUN <<END\nCOPY tool /bin/\n")
    errors = context.check(tmp_path, {".dockerignore", "Dockerfile", "tool"})
    assert "unterminated heredoc END" in errors[0]
    with pytest.raises(ValueError, match="cannot parse COPY operands"):
        list(context.sources('COPY ["tool", "/bin/"'))


def test_staged_context_does_not_imply_a_missing_repository_file(tmp_path: Path):
    (tmp_path / "Dockerfile").write_text("FROM scratch\nCOPY generated /bin/\n")
    (tmp_path / ".dockerignore").write_text("*\n")
    assert context.check(tmp_path, {"Dockerfile", ".dockerignore"}) == []


@pytest.mark.parametrize(
    "args", ['["src", 1]', '["broken"', '"unclosed', "--link ./src /", "[ab]* tool /"]
)
def test_trigger_parser_still_requires_a_proven_input_set(args):
    images = load_module("image_inputs")
    assert images.copy_sources("COPY " + args) is None
