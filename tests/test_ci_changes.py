"""ci.yml path gating: docs-only skips heavy jobs, image triggers cover every Dockerfile input."""

from __future__ import annotations

import json
import os
import re
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml
from tasks_py_loader import load_module

ROOT = Path(__file__).resolve().parent.parent
ci = load_module("ci_changes")
WORKFLOW = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
CI_SCRIPT = (ROOT / "tasks/py/ci_changes.py").read_text(encoding="utf-8")
IMAGE_INPUTS = (ROOT / "tasks/py/image_inputs.py").read_text(encoding="utf-8")


def test_hk_runs_the_only_full_suite_in_ci():
    config = yaml.safe_load(WORKFLOW)
    steps = [
        step.get("run", "") for job in config["jobs"].values() for step in job["steps"]
    ]
    commands = [line.strip() for step in steps for line in step.splitlines()]
    checks = [line for line in commands if line.startswith("hk check --all")]
    assert len(checks) == 1 and "--junit-xml" in checks[0]
    assert not any("mise run py:test" in line for line in commands)


def test_docs_only_skips_everything_heavy():
    r = ci.classify(["ROADMAP.md", "README.md"])
    assert r["docs_only"] is True and r["image"] is False


def test_agent_markdown_is_not_docs():
    for p in ("AGENTS.md", "unix/home/.agents/skills/x/SKILL.md", "sub/CLAUDE.md"):
        assert ci.classify([p])["docs_only"] is False


def test_mixed_docs_and_dockerfile_builds_image():
    r = ci.classify(["ROADMAP.md", "docker/ubuntu/Dockerfile"])
    assert r == {**r, "docs_only": False, "image": True}


def test_workflow_keeps_merge_group_and_never_forces_a_cold_build():
    assert "merge_group:\n    types: [checks_requested]" in WORKFLOW
    assert "no-cache: true" not in WORKFLOW
    assert "no-cache-filters:" not in WORKFLOW


def test_python_only_change_skips_image_but_runs_gates():
    r = ci.classify(["tasks/py/gate_slot.py"])
    assert r["docs_only"] is False and r["image"] is False


def test_empty_diff_fails_open():
    r = ci.classify([])
    assert r["docs_only"] is False and r["image"] is True


def test_unknown_event_fails_open(capsys):
    assert ci.main(["--event", "workflow_dispatch", "--base", "abc"]) == 0
    out = capsys.readouterr().out
    assert "docs_only=false" in out and "image=true" in out


@pytest.mark.parametrize("base", ["", "0" * 40, "f" * 40])
def test_merge_group_without_a_usable_base_runs_everything(
    tmp_path, monkeypatch, capsys, base
):
    _init_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert ci.main(["--event", "merge_group", "--base", base]) == 0
    out = capsys.readouterr().out
    assert "docs_only=false" in out and "image=true" in out
    assert "classified=true" not in out


def _dockerfile_sources():
    text = (
        (ROOT / "docker/ubuntu/Dockerfile")
        .read_text(encoding="utf-8")
        .replace("\\\n", " ")
    )
    sources = []
    for line in text.splitlines():
        m = re.match(r"\s*(?:COPY|ADD)\s+(.*)", line)
        if not m or "--from=" in m.group(1):
            continue
        toks = [t for t in m.group(1).split() if not t.startswith("--")]
        sources.extend(toks[:-1])
    return sources


MISE = "unix/home/.config/mise"
# Lock-step's own extras on top of the COPY sources (see lockstep_sync.image_inputs): the recipe, its
# per-recipe ignore file, the shared ignore file and the up task whose flags shape the build.
LOCKSTEP_EXTRAS = {
    "docker/ubuntu/Dockerfile",
    "docker/ubuntu/Dockerfile.dockerignore",
    ".dockerignore",
    "tasks/container/up",
}


def _triggers():
    triggers = ci.image_triggers(ROOT)
    assert triggers, "image triggers could not be derived from the Dockerfile"
    return triggers


def test_every_dockerfile_copy_source_is_an_image_trigger():
    sources = _dockerfile_sources()
    assert sources, "no COPY sources parsed"
    for s in sources:
        assert ci.is_image_trigger(s, _triggers()), (
            f"COPY source {s} is not covered by the image triggers"
        )
    assert ci.is_image_trigger("docker/ubuntu/Dockerfile", _triggers())


def test_lockstep_accepts_only_binds_of_an_earlier_stage():
    lockstep = load_module("lockstep_sync")
    head = (
        "FROM ghcr.io/x/m@sha256:" + "a" * 64 + " AS apt-mirror\nFROM ubuntu AS base\n"
    )
    stage_bind = "RUN --mount=type=bind,from=apt-mirror,target=/mirror true\n"
    assert lockstep.image_inputs(head + stage_bind, "D") is not None
    for mount in (
        "type=bind,target=/src",  # the build context: an unknown input
        "type=bind,from=elsewhere,target=/x",  # not a stage of this recipe
        "type=secret,id=t",
    ):
        assert lockstep.image_inputs(head + f"RUN --mount={mount} true\n", "D") is None


def test_an_inherited_instruction_is_an_unknown_input():
    """#466: an ONBUILD COPY reads the context of the build that uses this stage as a base."""
    images = load_module("image_inputs")
    lockstep = load_module("lockstep_sync")
    inherited = "FROM scratch AS base\nONBUILD COPY NOTES.md /notes.md\nFROM base\n"
    for recipe in (inherited, inherited.replace("ONBUILD", "onbuild")):
        assert images.copy_sources(recipe) is None
        assert lockstep.image_inputs(recipe, "D") is None
    # Deferred work that reads nothing from the context is still beyond this parser.
    assert images.copy_sources("FROM base\nONBUILD RUN true\n") is None


@pytest.mark.parametrize(
    "body,expected",
    [
        ("  # comment \\\nONBUILD COPY NOTES.md /notes.md", None),
        ("RUN echo end\\\\\nONBUILD COPY NOTES.md /notes.md", None),
        ("RUN \\\n  # comment\n  --mount=type=bind,target=/src true", None),
        ("RUN echo \\\nONBUILD is just text", ["tool.py"]),
    ],
)
def test_continuations_cannot_hide_image_inputs(body, expected):
    recipe = f"FROM scratch AS base\nCOPY tool.py /tool.py\n{body}\nFROM base\n"
    assert ci.copy_sources(recipe) == expected


def test_lockstep_covers_each_source_in_the_build_recipe():
    recipe = "docker/ubuntu/Dockerfile"
    lockstep = load_module("lockstep_sync")
    inputs = lockstep.image_inputs((ROOT / recipe).read_text(), recipe)
    assert inputs and set(_dockerfile_sources()) <= set(inputs)
    assert recipe in inputs and ".dockerignore" in inputs


def test_ci_image_triggers_and_lockstep_image_inputs_do_not_drift():
    """CI's Changes job and lock-step sync read one COPY set: derived from the Dockerfile."""
    recipe = "docker/ubuntu/Dockerfile"
    lockstep = load_module("lockstep_sync")
    inputs = set(lockstep.image_inputs((ROOT / recipe).read_text(), recipe))
    triggers = set(_triggers())
    extras = set(ci.EXTRA_IMAGE_TRIGGERS)
    assert triggers - extras == inputs - LOCKSTEP_EXTRAS
    # Everything lock-step rebuilds on, CI also runs Image Build on (tasks/container/up only
    # shapes the Mac build flags, which CI's Image Build does not run).
    for path in inputs - {"tasks/container/up"}:
        assert ci.is_image_trigger(path, _triggers()), path


def test_every_extra_image_trigger_names_a_real_path():
    for t in ci.EXTRA_IMAGE_TRIGGERS:
        assert (ROOT / t).exists(), t


def test_dockerignore_allowlist_entries_are_triggers_except_the_mise_context_glob():
    """.dockerignore admits the whole mise dir to the context; only the COPY sources are read."""
    entries = [
        ln[1:].strip()
        for ln in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if ln.startswith("!")
    ]
    assert entries
    for e in entries:
        if (
            e == f"{MISE}/**"
        ):  # context admission, not a read: narrowed by the COPY list
            continue
        assert ci.is_image_trigger(e.replace("**", "x"), _triggers()), (
            f"allowlisted {e} is not an image trigger"
        )


def test_every_compose_file_is_an_image_trigger():
    for f in (ROOT / "docker").glob("*/compose.yaml"):
        assert ci.is_image_trigger(str(f.relative_to(ROOT)), _triggers())


def test_runtime_mise_changes_skip_image_build(monkeypatch):
    """Red before the derived triggers: any file under the mise dir ran a 45 minute image build."""
    monkeypatch.chdir(ROOT)
    for path in (
        f"{MISE}/tasks/codex/hook-probe",
        f"{MISE}/config.macos.toml",
        f"{MISE}/assets/mcp-policy.json",
        f"{MISE}/conf.d/example/mise.toml",
        f"{MISE}/conf.d/dotfiles.toml",
        f"{MISE}/data/models.json",
    ):
        result = ci.classify([path])
        assert result["image"] is False, path
        assert result["docs_only"] is False, path


@pytest.mark.parametrize(
    "path",
    [
        f"{MISE}/config.toml",
        f"{MISE}/mise.lock",
        f"{MISE}/mise.container.lock",
        f"{MISE}/config.container.toml",
        f"{MISE}/locks/example.lock",
        f"{MISE}/tasks/bootstrap/claude",
        f"{MISE}/tasks/host/harden-bins",
        f"{MISE}/lib/reviewer_plugins.py",
        "docker/ubuntu/Dockerfile",
        "docker/ubuntu/start-tailscaled",
        ".dockerignore",
        ".github/workflows/ci.yml",
        "tasks/py/image_inputs.py",
    ],
)
def test_image_inputs_still_run_image_build(monkeypatch, path):
    monkeypatch.chdir(ROOT)
    assert ci.classify([path])["image"] is True


@pytest.mark.parametrize("source", [".", "./", "./a", "/abs", "../a", "a/*", ""])
def test_copy_sources_refuses_sources_it_cannot_turn_into_a_prefix(source):
    """A whole-context or relative-dot COPY source is unprovable: callers must fail open to a build."""
    images = load_module("image_inputs")
    assert images.copy_sources(f"FROM a\nCOPY {source} /x\n") is None


def test_a_root_markdown_the_dockerfile_copies_is_an_image_input_not_docs(tmp_path):
    dockerfile = tmp_path / "docker/ubuntu/Dockerfile"
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text("FROM scratch\nCOPY NOTES.md /notes.md\n", encoding="utf-8")
    out = ci.classify(["NOTES.md"], root=tmp_path)
    assert out["image"] is True
    assert out["docs_only"] is False
    other = ci.classify(["ROADMAP.md"], root=tmp_path)
    assert other["docs_only"] is True
    assert other["image"] is False


def test_an_unreadable_dockerfile_fails_open(tmp_path):
    result = ci.classify([f"{MISE}/tasks/codex/hook-probe"], root=tmp_path)
    assert result["image"] is True
    assert "cannot derive" in result["reason"]


@pytest.mark.parametrize(
    "recipe",
    [
        None,  # no recipe in the checkout
        "FROM scratch\nCOPY *.md /notes/\n",  # a source the parser cannot turn into a prefix
        "FROM scratch AS base\nONBUILD COPY NOTES.md /notes.md\nFROM base\n",  # #466
    ],
)
@pytest.mark.parametrize(
    "path", ["ROADMAP.md", "NOTES.md", f"{MISE}/tasks/codex/hook-probe"]
)
def test_unknown_image_inputs_run_everything_before_docs(tmp_path, recipe, path):
    """Unknown inputs (#1207): a root *.md edit cannot be proven unread, so nothing is skipped and
    the diff is not classified: a main push cannot reuse prior queue checks."""
    if recipe is not None:
        dockerfile = tmp_path / "docker/ubuntu/Dockerfile"
        dockerfile.parent.mkdir(parents=True)
        dockerfile.write_text(recipe, encoding="utf-8")
    assert ci.classify([path], root=tmp_path) == {
        "docs_only": False,
        "image": True,
        "reason": "cannot derive image inputs from docker/ubuntu/Dockerfile, running everything",
    }


def test_workflow_wires_the_gate():
    assert "tasks/py/ci_changes.py" in WORKFLOW
    for needle in ("needs.changes.outputs.docs_only", "needs.changes.outputs.image"):
        assert needle in WORKFLOW


def test_checked_docs_still_gate():
    assert ci.classify(["docs/decisions/decisions-log.md"])["docs_only"] is False
    assert ci.classify(["docs/pr-shipping-protocol.md"])["docs_only"] is False
    assert ci.classify(["unix/home/.config/mise/README.md"])["docs_only"] is False


def test_rename_out_of_dockerfile_is_seen(tmp_path, monkeypatch):
    import subprocess

    def git(*a):
        subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "a@b.c")
    git("config", "user.name", "t")
    (tmp_path / "docker/ubuntu").mkdir(parents=True)
    (tmp_path / "docker/ubuntu/Dockerfile").write_text("FROM x\n" * 20)
    git("add", "-A")
    git("commit", "-qm", "a")
    git("mv", "docker/ubuntu/Dockerfile", "NOTES.md")
    git("commit", "-qam", "b")
    monkeypatch.chdir(tmp_path)
    paths = ci.changed_paths("HEAD~1")
    assert "docker/ubuntu/Dockerfile" in paths
    assert ci.classify(paths)["docs_only"] is False


def test_gate_job_requires_changes_and_accepts_skipped(gate):
    no_image = dict(IMAGE="false", READ_BUILD="skipped", COMPOSE="skipped")
    assert gate(**no_image) == 0
    assert gate(**no_image, CHANGES="failure") != 0
    assert gate(**no_image, LINT="failure") != 0
    assert gate(**no_image, LINT="cancelled") != 0
    assert gate(**no_image, LINT="skipped", SKIP_LINT="true") == 0


def test_markdown_outside_docs_is_not_light():
    for p in (
        ".github/pull_request_template.md",
        "unix/home/.agents/review-standards.md",
        "unix/home/.gemini/config/rules/a.md",
        "docs/mise-services.md",
        "docs/diagram.png",
        "docs/guide/x.md",
    ):
        assert ci.classify([p])["docs_only"] is False, p
    assert ci.classify(["ROADMAP.md", "README.md"])["docs_only"] is True


def test_gate_accepts_skips_only_when_changes_authorised_them():
    gate = WORKFLOW.split("image-build-gate:")[1]
    assert "needs.changes.outputs.image" in gate
    assert "needs.changes.result" in gate


def test_non_utf8_path_fails_open(monkeypatch, capsys):
    def boom(*_a, **_k):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(ci.subprocess, "run", boom)
    assert ci.main(["--event", "pull_request", "--base", "HEAD~1"]) == 0
    out = capsys.readouterr().out
    assert "docs_only=false" in out and "image=true" in out


def _init_repo(tmp_path: Path):
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "a@b.c")
    git("config", "user.name", "t")
    return git, env


def _docs_repo(tmp_path: Path, roadmap: str):
    """`_init_repo` plus the harmless recipe and a committed ROADMAP.md: the base of a docs edit."""
    git, env = _init_repo(tmp_path)
    _seed_recipe(tmp_path, UNRELATED_RECIPE)
    (tmp_path / "ROADMAP.md").write_text(roadmap, encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base")
    return git, env


def _workflow_step_run(step_name: str) -> str:
    lines = WORKFLOW.splitlines()
    for idx, line in enumerate(lines):
        if re.match(rf"^\s*- name:\s*{re.escape(step_name)}\s*$", line):
            step_indent = len(line) - len(line.lstrip())
            for j in range(idx + 1, len(lines)):
                cur = lines[j]
                if cur.strip() and (len(cur) - len(cur.lstrip())) <= step_indent:
                    break
                m_single = re.match(r"^(\s*)run:\s*(\S.*)$", cur)
                if m_single and m_single.group(2) != "|":
                    return m_single.group(2)
                m_block = re.match(r"^(\s*)run:\s*\|\s*$", cur)
                if m_block:
                    run_indent = len(m_block.group(1))
                    body: list[str] = []
                    for k in range(j + 1, len(lines)):
                        b = lines[k]
                        if b.strip() and (len(b) - len(b.lstrip())) <= run_indent:
                            break
                        body.append(b)
                    return textwrap.dedent("\n".join(body))
    raise AssertionError(f"step {step_name!r} run block not found")


def _job_block(job_id: str) -> str:
    m = re.search(rf"^  {re.escape(job_id)}:\n(.*?)(?=^  \S|\Z)", WORKFLOW, re.M | re.S)
    assert m is not None, f"job {job_id!r} not found"
    return m.group(1)


def _run_classify_step(
    tmp_path: Path,
    env: dict[str, str],
    event_name: str,
    base_sha: str,
    base_ref: str = "main",
) -> dict[str, str]:
    out_file = tmp_path / "github_output.txt"
    out_file.write_text("", encoding="utf-8")
    step_env = {
        **env,
        "EVENT_NAME": event_name,
        "BASE_SHA": base_sha,
        "BASE_REF": base_ref,
        "GITHUB_OUTPUT": str(out_file),
    }
    subprocess.run(
        ["bash", "-c", _workflow_step_run("Classify changed paths")],
        cwd=tmp_path,
        env=step_env,
        check=True,
        capture_output=True,
        text=True,
    )
    parsed: dict[str, str] = {}
    for line in out_file.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            parsed[k] = v
    return parsed


def test_classifier_forces_full_run_when_self_or_workflow_changed():
    for p in (
        "tasks/py/ci_changes.py",
        ".github/workflows/ci.yml",
    ):
        r = ci.classify([p, "ROADMAP.md"])
        assert r["docs_only"] is False and r["image"] is True, p


def test_changes_step_runs_base_classifier_not_pr_copy(tmp_path):
    git, env = _init_repo(tmp_path)
    (tmp_path / "tasks/py").mkdir(parents=True)
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / "docker/ubuntu").mkdir(parents=True)
    (tmp_path / "tasks/py/ci_changes.py").write_text(CI_SCRIPT, encoding="utf-8")
    (tmp_path / "tasks/py/image_inputs.py").write_text(IMAGE_INPUTS, encoding="utf-8")
    (tmp_path / ".github/workflows/ci.yml").write_text(WORKFLOW, encoding="utf-8")
    (tmp_path / "docker/ubuntu/Dockerfile").write_text("FROM x\n", encoding="utf-8")
    (tmp_path / "ROADMAP.md").write_text("# Roadmap\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base")
    base_sha = git("rev-parse", "HEAD")

    # Accidental PR edit modifies Dockerfile AND replaces PR classifier with always-skip stub.
    (tmp_path / "docker/ubuntu/Dockerfile").write_text("FROM y\n", encoding="utf-8")
    (tmp_path / "tasks/py/ci_changes.py").write_text(
        "import os\nopen(os.environ['GITHUB_OUTPUT'],'a').write('docs_only=true\\nimage=false\\n')\n",
        encoding="utf-8",
    )
    git("commit", "-qam", "tamper")

    out = _run_classify_step(tmp_path, env, "pull_request", base_sha)
    assert out["docs_only"] == "false"
    assert out["image"] == "true"


def test_changes_step_forces_full_run_on_workflow_edit_only(tmp_path):
    git, env = _init_repo(tmp_path)
    (tmp_path / "tasks/py").mkdir(parents=True)
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / "tasks/py/ci_changes.py").write_text(CI_SCRIPT, encoding="utf-8")
    (tmp_path / "tasks/py/image_inputs.py").write_text(IMAGE_INPUTS, encoding="utf-8")
    (tmp_path / ".github/workflows/ci.yml").write_text(WORKFLOW, encoding="utf-8")
    (tmp_path / "ROADMAP.md").write_text("# Roadmap\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base")
    base_sha = git("rev-parse", "HEAD")

    (tmp_path / ".github/workflows/ci.yml").write_text(
        WORKFLOW + "\n# edit\n", encoding="utf-8"
    )
    (tmp_path / "ROADMAP.md").write_text("# Roadmap\n- note\n", encoding="utf-8")
    git("commit", "-qam", "workflow edit")

    out = _run_classify_step(tmp_path, env, "pull_request", base_sha)
    assert out["docs_only"] == "false"
    assert out["image"] == "true"


@pytest.mark.parametrize(
    "changed,image",
    [
        (f"{MISE}/tasks/codex/hook-probe", "false"),
        (f"{MISE}/config.macos.toml", "false"),
        (f"{MISE}/config.toml", "true"),
        (f"{MISE}/tasks/bootstrap/claude", "true"),
    ],
)
def test_changes_step_decides_image_build_from_the_derived_inputs(
    tmp_path, changed, image
):
    """Drives the real `Classify changed paths` step: the Dockerfile's COPY set decides Image Build."""
    git, env = _init_repo(tmp_path)
    for rel, text in (
        ("tasks/py/ci_changes.py", CI_SCRIPT),
        ("tasks/py/image_inputs.py", IMAGE_INPUTS),
        (".github/workflows/ci.yml", WORKFLOW),
        (
            "docker/ubuntu/Dockerfile",
            (ROOT / "docker/ubuntu/Dockerfile").read_text(encoding="utf-8"),
        ),
        (changed, "before\n"),
    ):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base")
    base_sha = git("rev-parse", "HEAD")

    (tmp_path / changed).write_text("after\n", encoding="utf-8")
    git("commit", "-qam", "change")

    out = _run_classify_step(tmp_path, env, "pull_request", base_sha)
    assert out["docs_only"] == "false"
    assert out["image"] == image, out


def test_changes_step_fails_open_when_classifier_missing_on_base(tmp_path):
    git, env = _init_repo(tmp_path)
    (tmp_path / "ROADMAP.md").write_text("# Roadmap\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base without classifier")
    base_sha = git("rev-parse", "HEAD")

    (tmp_path / "tasks/py").mkdir(parents=True)
    (tmp_path / "tasks/py/ci_changes.py").write_text(
        "import os\nopen(os.environ['GITHUB_OUTPUT'],'a').write('docs_only=true\\nimage=false\\n')\n",
        encoding="utf-8",
    )
    git("add", "-A")
    git("commit", "-qm", "add classifier")

    out = _run_classify_step(tmp_path, env, "pull_request", base_sha)
    assert out["docs_only"] == "false"
    assert out["image"] == "true"


def test_changes_step_fails_open_when_parser_missing_on_base(tmp_path):
    """The first PR after this lands has a base classifier but no image_inputs.py."""
    git, env = _init_repo(tmp_path)
    (tmp_path / "tasks/py").mkdir(parents=True)
    (tmp_path / "tasks/py/ci_changes.py").write_text(CI_SCRIPT, encoding="utf-8")
    (tmp_path / "ROADMAP.md").write_text("# Roadmap\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base with classifier only")
    base_sha = git("rev-parse", "HEAD")

    (tmp_path / "tasks/py/image_inputs.py").write_text(IMAGE_INPUTS, encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "add parser")

    out = _run_classify_step(tmp_path, env, "pull_request", base_sha)
    assert out["docs_only"] == "false"
    assert out["image"] == "true"


def test_changes_step_uses_base_classifier_for_light_docs_pr(tmp_path):
    git, env = _init_repo(tmp_path)
    (tmp_path / "tasks/py").mkdir(parents=True)
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / "tasks/py/ci_changes.py").write_text(CI_SCRIPT, encoding="utf-8")
    (tmp_path / "tasks/py/image_inputs.py").write_text(IMAGE_INPUTS, encoding="utf-8")
    (tmp_path / ".github/workflows/ci.yml").write_text(WORKFLOW, encoding="utf-8")
    _seed_recipe(tmp_path, UNRELATED_RECIPE)
    (tmp_path / "ROADMAP.md").write_text("# Roadmap\n- [ ] task\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base")
    base_sha = git("rev-parse", "HEAD")

    (tmp_path / "ROADMAP.md").write_text("# Roadmap\n- [x] task\n", encoding="utf-8")
    git("commit", "-qam", "docs only")

    out = _run_classify_step(tmp_path, env, "pull_request", base_sha)
    assert out["docs_only"] == "true"
    assert out["image"] == "false"


def test_merge_group_classifies_the_whole_batch_from_its_base(tmp_path):
    git, env = _init_repo(tmp_path)
    for name, body in {
        "tasks/py/ci_changes.py": CI_SCRIPT,
        "tasks/py/image_inputs.py": IMAGE_INPUTS,
        "docker/ubuntu/Dockerfile": "FROM scratch\nCOPY input /input\n",
        "input": "original",
        "tool.py": "before",
    }.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        git("add", name)
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (tmp_path / "input").write_text("changed", encoding="utf-8")
    git("commit", "-qam", "first queued change affects the image")
    first = git("rev-parse", "HEAD")
    (tmp_path / "tool.py").write_text("after", encoding="utf-8")
    git("commit", "-qam", "second change affects lint only")

    single = _run_classify_step(tmp_path, env, "merge_group", first)
    assert single["docs_only"] == "false" and single["image"] == "false"
    batch = _run_classify_step(tmp_path, env, "merge_group", base)
    assert batch["image"] == "true" and batch["classified"] == "true"
    assert _run_classify_step(tmp_path, env, "merge_group", "f" * 40)["image"] == "true"


# A readable recipe whose only COPY source is not root Markdown. A fixture that means to exercise
# a resolved path (docs-only, an added link, a deleted page) seeds it before its base commit:
# without a recipe the classifier cannot derive the image inputs and runs everything instead.
UNRELATED_RECIPE = "FROM scratch\nCOPY tool.py /tool.py\n"

# The recipes of the fixtures that drive the real step. A checkout without a recipe, a source the
# parser cannot turn into a prefix and an inherited ONBUILD are all unknown image inputs.
STEP_RECIPES = {
    "missing": None,
    "wildcard": "FROM scratch\nCOPY *.md /notes/\n",
    "inherited": "FROM scratch AS base\nONBUILD COPY NOTES.md /notes.md\nFROM base\n",
    "literal": "FROM scratch\nCOPY NOTES.md /notes.md\n",
    "unrelated": UNRELATED_RECIPE,
}

# One committed change on top of the base commit: a plain root Markdown edit, an added link, a
# deleted root page, a code file only `unrelated` reads, and the root page `literal` copies.
STEP_CHANGES = {
    "edit": ("ROADMAP.md", "# Roadmap\n- [x] plain item\n"),
    "add-link": (
        "ROADMAP.md",
        "# Roadmap\n- [ ] plain item\n- see [guide](docs/broken.md)\n",
    ),
    "delete-page": ("GUIDE.md", None),
    "code": ("tool.py", "after\n"),
    "notes": ("NOTES.md", "# Notes\nafter\n"),
}


def _seed_recipe(tmp_path: Path, recipe: str) -> None:
    dockerfile = tmp_path / "docker/ubuntu/Dockerfile"
    dockerfile.parent.mkdir(parents=True, exist_ok=True)
    dockerfile.write_text(recipe, encoding="utf-8")


def _step_repo(tmp_path: Path, recipe: str | None, change: str):
    """The base's classifier and parser, a recipe and one committed change: (git, env, base sha)."""
    git, env = _init_repo(tmp_path)
    for rel, text in (
        ("tasks/py/ci_changes.py", CI_SCRIPT),
        ("tasks/py/image_inputs.py", IMAGE_INPUTS),
        (".github/workflows/ci.yml", WORKFLOW),
        ("ROADMAP.md", "# Roadmap\n- [ ] plain item\n"),
        ("NOTES.md", "# Notes\nbefore\n"),
        ("GUIDE.md", "# Guide\n"),
        ("tool.py", "before\n"),
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    if recipe is not None:
        _seed_recipe(tmp_path, recipe)
    git("add", "-A")
    git("commit", "-qm", "base")
    base_sha = git("rev-parse", "HEAD")
    path, text = STEP_CHANGES[change]
    if text is None:
        git("rm", "-q", path)
    else:
        (tmp_path / path).write_text(text, encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", change)
    return git, env, base_sha


@pytest.mark.parametrize(
    "recipe,change",
    [(r, c) for r in ("missing", "wildcard") for c in STEP_CHANGES]
    + [("inherited", c) for c in ("notes", "edit", "code")],
)
def test_changes_step_runs_everything_for_unknown_image_inputs(
    tmp_path, recipe, change
):
    """#466, #1207: the real step runs everything on a PR, a merge group and a push when the image
    inputs are unknown. The added-link and deleted-page branches do not skip the image, and an
    unclassified diff never reuses prior queue checks."""
    _git, env, base_sha = _step_repo(tmp_path, STEP_RECIPES[recipe], change)
    for event in ("pull_request", "merge_group", "push"):
        out = _run_classify_step(tmp_path, env, event, base_sha)
        assert out["docs_only"] == "false" and out["image"] == "true", (event, out)
        assert out["reason"] == (
            "cannot derive image inputs from docker/ubuntu/Dockerfile, running everything"
        )
        assert "classified" not in out, event


@pytest.mark.parametrize(
    "recipe,change,docs_only,image",
    [
        ("literal", "edit", "true", "false"),
        ("literal", "notes", "false", "true"),
        ("literal", "add-link", "false", "false"),
        ("literal", "delete-page", "false", "false"),
        ("literal", "code", "false", "false"),
        ("unrelated", "edit", "true", "false"),
        ("unrelated", "notes", "true", "false"),
        ("unrelated", "code", "false", "true"),
    ],
)
def test_changes_step_keeps_the_answers_for_known_image_inputs(
    tmp_path, recipe, change, docs_only, image
):
    """A literal NOTES.md hit builds; a root edit the recipe does not read stays docs-only; an
    added link or a deleted page runs lint without the image. Each is a classified diff."""
    _git, env, base_sha = _step_repo(tmp_path, STEP_RECIPES[recipe], change)
    out = _run_classify_step(tmp_path, env, "pull_request", base_sha)
    assert out["docs_only"] == docs_only and out["image"] == image, out
    assert out["classified"] == "true"


def test_changes_step_fails_open_on_dispatch_and_zero_base(tmp_path):
    git, env = _init_repo(tmp_path)
    (tmp_path / "ROADMAP.md").write_text("# Roadmap\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base")

    for event, base in (("workflow_dispatch", ""), ("push", "0" * 40)):
        out = _run_classify_step(tmp_path, env, event, base)
        assert out["docs_only"] == "false", (event, base)
        assert out["image"] == "true", (event, base)


def test_queue_reuse_requires_both_jobs_on_the_successful_commit(tmp_path):
    sha = "a" * 40
    passed = {"status": "completed", "conclusion": "success"}
    lint = dict(passed, name="Lint, Gates, and Tests")
    bootstrap = dict(passed, name="Bootstrap Convergence")
    run = dict(passed, event="merge_group", headSha=sha, jobs=[lint, bootstrap])
    script = """
        timeout() {
            case "$2 $3 $4" in
                "gh run list") echo "$RUN_ID" ;;
                "gh run view") echo "$RUN_JSON" ;;
                *) return 1 ;;
            esac
            [[ "$4" != "$FAIL" ]]
        }
    """ + _workflow_step_run("Check merge queue results for this commit")

    def verified(data, run_id="123", fail=""):
        output = tmp_path / "outputs"
        output.write_text("")
        subprocess.run(
            ["bash", "-c", script],
            cwd=tmp_path,
            env={
                "PATH": os.environ["PATH"],
                "GITHUB_SHA": sha,
                "GITHUB_OUTPUT": str(output),
                "RUN_ID": run_id,
                "RUN_JSON": json.dumps(data),
                "FAIL": fail,
            },
            check=True,
            capture_output=True,
        )
        return output.read_text()

    assert verified(run) == "verified=true\n"
    assert not verified(run, run_id="")
    assert not verified(run, fail="list")
    assert not verified(run, fail="view")
    assert not verified(dict(run, event="push"))
    assert not verified(dict(run, headSha="b" * 40))
    assert not verified(dict(run, status="in_progress"))
    assert not verified(dict(run, conclusion="failure"))
    assert not verified(dict(run, jobs=None))
    assert not verified(dict(run, jobs=[lint]))
    assert not verified(dict(run, jobs=[lint, bootstrap, bootstrap]))
    for result in ("skipped", "cancelled", "failure", None):
        assert not verified(dict(run, jobs=[dict(lint, conclusion=result), bootstrap]))


def test_checkout_binds_the_actual_commit_run_and_attempt(tmp_path):
    git, _ = _init_repo(tmp_path)
    git("commit", "-qm", "test", "--allow-empty")
    head = git("rev-parse", "HEAD")
    steps = yaml.safe_load(WORKFLOW)["jobs"]["pytest"]["steps"]
    script = next(s["run"] for s in steps if s.get("id") == "tested")
    output = tmp_path / "output"

    def verify(expected):
        return subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script],
            cwd=tmp_path,
            env={
                "PATH": os.environ["PATH"],
                "EXPECTED_SHA": expected,
                "GITHUB_RUN_ID": "42",
                "GITHUB_RUN_ATTEMPT": "2",
                "GITHUB_OUTPUT": str(output),
            },
            capture_output=True,
        ).returncode

    assert verify("a" * 40) != 0
    assert not output.exists()
    assert verify(head) == 0
    assert output.read_text() == f"proof={head}-42-2\n"


def test_a_head_without_the_ci_proof_is_tested_as_the_merge_commit(tmp_path):
    git, _ = _init_repo(tmp_path)
    git("commit", "-qm", "before the proof", "--allow-empty")
    old = git("rev-parse", "HEAD")
    proof = tmp_path / "tasks/py/ci_test_proof.py"
    proof.parent.mkdir(parents=True, exist_ok=True)
    proof.write_text("")
    git("add", "tasks/py/ci_test_proof.py")
    git("commit", "-qm", "with the proof")
    new = git("rev-parse", "HEAD")
    script = _workflow_step_run("Choose the commit to test")

    def choose(head):
        output = tmp_path / "output"
        output.unlink(missing_ok=True)
        done = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script],
            cwd=tmp_path,
            env={
                "PATH": os.environ["PATH"],
                "HEAD_SHA": head,
                "GITHUB_SHA": "b" * 40,
                "GITHUB_OUTPUT": str(output),
            },
            capture_output=True,
        )
        return done.returncode, output.read_text() if output.exists() else ""

    assert choose(new) == (0, f"sha={new}\n")
    assert choose(old) == (0, f"sha={'b' * 40}\n")
    rc, chosen = choose("a" * 40)  # an unreadable head never becomes a pass
    assert rc != 0 and not chosen


def test_required_lint_step_rejects_an_unsuccessful_matrix(tmp_path):
    script = _workflow_step_run("Require lint and every shard to succeed")
    jobs = ["changes", "lint-and-gates", "pytest"]
    results = {name: {"result": "success"} for name in jobs}

    def run():
        return subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script],
            cwd=tmp_path,
            env={"PATH": os.environ["PATH"], "RESULTS": json.dumps(results)},
            capture_output=True,
        ).returncode

    assert run() == 0
    for status in ("failure", "skipped", "cancelled"):
        results["pytest"]["result"] = status
        assert run() != 0
    del results["pytest"]
    assert run() != 0


@pytest.fixture
def gate(tmp_path):
    gate_script = _workflow_step_run(
        "Require every image build and compose check to pass"
    )

    def run(**overrides: str) -> int:
        env = {
            "CHANGES": "success",
            "LINT": "success",
            "SKIP_LINT": "false",
            "IMAGE": "true",
            "READ_BUILD": "success",
            "EXPORT_BUILD": "skipped",
            "LEAK_SCAN": "skipped",
            "COMPOSE": "success",
            **overrides,
        }
        return subprocess.run(
            ["bash", "-c", gate_script],
            cwd=tmp_path,
            env={**os.environ, **env},
            capture_output=True,
            text=True,
        ).returncode

    return run


def test_downstream_jobs_only_skip_when_changes_succeeded(gate):
    assert gate() == 0
    assert gate(CHANGES="failure") != 0
    assert gate(LINT="failure") != 0
    assert gate(LINT="skipped") != 0
    assert (
        gate(
            LINT="skipped",
            SKIP_LINT="true",
            READ_BUILD="skipped",
            EXPORT_BUILD="success",
        )
        == 0
    )
    # Exactly one of the reader and exporter builds must run and pass.
    assert gate(READ_BUILD="skipped", EXPORT_BUILD="success") == 0
    assert gate(READ_BUILD="skipped", EXPORT_BUILD="failure") != 0
    assert gate(READ_BUILD="success", EXPORT_BUILD="success") != 0
    assert gate(READ_BUILD="failure") != 0
    assert gate(READ_BUILD="skipped", EXPORT_BUILD="skipped") != 0
    assert (
        gate(
            READ_BUILD="skipped",
            EXPORT_BUILD="skipped",
            COMPOSE="skipped",
            IMAGE="false",
        )
        == 0
    )
    # A failed leak scan fails the gate; a skipped one (no cache_export dispatch) passes.
    assert gate(READ_BUILD="skipped", EXPORT_BUILD="success", LEAK_SCAN="failure") != 0
    assert gate(READ_BUILD="skipped", EXPORT_BUILD="success", LEAK_SCAN="success") == 0


def test_root_markdown_plain_edit_stays_docs_only(tmp_path, monkeypatch):
    git, _env = _docs_repo(
        tmp_path, "- [x] [#1](https://example.com/1)\n- [ ] plain item\n"
    )
    (tmp_path / "ROADMAP.md").write_text(
        "- [x] [#1](https://example.com/1)\n- [x] plain item\n",
        encoding="utf-8",
    )
    git("commit", "-qam", "check off plain item")

    monkeypatch.chdir(tmp_path)
    out_file = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    assert ci.main(["--event", "pull_request", "--base", "HEAD~1"]) == 0
    text = out_file.read_text(encoding="utf-8")
    assert "docs_only=true" in text and "image=false" in text


def test_root_markdown_deleting_link_stays_docs_only(tmp_path, monkeypatch):
    git, _env = _docs_repo(tmp_path, "# Roadmap\n- [old](docs/old.md)\n- plain\n")
    (tmp_path / "ROADMAP.md").write_text("# Roadmap\n- plain\n")
    git("commit", "-qam", "remove link")

    monkeypatch.chdir(tmp_path)
    out_file = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    assert ci.main(["--event", "pull_request", "--base", "HEAD~1"]) == 0
    text = out_file.read_text(encoding="utf-8")
    assert "docs_only=true" in text and "image=false" in text


def test_root_markdown_diff_markers_in_prose_stay_docs_only(tmp_path, monkeypatch):
    git, _env = _docs_repo(tmp_path, "# Roadmap\n")
    (tmp_path / "ROADMAP.md").write_text(
        "# Roadmap\n+++ plain heading\n@@ plain note\n",
        encoding="utf-8",
    )
    git("commit", "-qam", "prose with markers")

    monkeypatch.chdir(tmp_path)
    out_file = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    assert ci.main(["--event", "pull_request", "--base", "HEAD~1"]) == 0
    text = out_file.read_text(encoding="utf-8")
    assert "docs_only=true" in text and "image=false" in text


@pytest.mark.parametrize(
    "added_line",
    [
        "- see [guide](docs/broken.md)\n",
        "- https://example.com/broken\n",
        "- http://example.com/broken\n",
        "[ref]: docs/broken.md\n",
        "[ref]:docs/broken.md\n",
        "- [ref]: docs/broken.md\n",
        "> [ref]:docs/broken.md\n",
        "- [r]:\n  docs/broken.md\n",
        "note\u2028[a](docs/x.md)\n",
        "note\x0c[a](docs/x.md)\n",
        "[ref]:<./broken.md>\n",
        "[ref]:\n  docs/broken.md\n",
        "- <file:///tmp/broken>\n",
        '- <a href="docs/broken.md">x</a>\n',
    ],
)
def test_root_markdown_added_link_or_url_runs_lint(tmp_path, monkeypatch, added_line):
    git, _env = _docs_repo(tmp_path, "# Roadmap\n")
    (tmp_path / "ROADMAP.md").write_text("# Roadmap\n" + added_line, encoding="utf-8")
    git("commit", "-qam", "add link")

    monkeypatch.chdir(tmp_path)
    out_file = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    assert ci.main(["--event", "pull_request", "--base", "HEAD~1"]) == 0
    text = out_file.read_text(encoding="utf-8")
    assert "docs_only=false" in text and "image=false" in text


def test_root_markdown_binary_diff_runs_lint(tmp_path, monkeypatch):
    git, _env = _docs_repo(tmp_path, "# Roadmap\n")
    (tmp_path / "ROADMAP.md").write_bytes(b"# Roadmap\nbad\x00bytes\n")
    git("commit", "-qam", "binary roadmap")

    monkeypatch.chdir(tmp_path)
    out_file = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    assert ci.main(["--event", "pull_request", "--base", "HEAD~1"]) == 0
    text = out_file.read_text(encoding="utf-8")
    assert "docs_only=false" in text and "image=false" in text


def test_diff_adds_links_chunks_large_path_lists(tmp_path, monkeypatch):
    git, _env = _docs_repo(tmp_path, "# Roadmap\n")
    (tmp_path / "ROADMAP.md").write_text(
        "# Roadmap\n- [x](docs/broken.md)\n", encoding="utf-8"
    )
    git("commit", "-qam", "add link")

    monkeypatch.chdir(tmp_path)
    many = [f"NOTE_{i:03d}.md" for i in range(250)] + ["ROADMAP.md"]
    result = ci.classify(many, base="HEAD~1")
    assert result["docs_only"] is False and result["image"] is False


def test_image_cache_only_exports_from_the_export_job():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert (
        "\n  merge_group:\n    types: [checks_requested]"
        in workflow.split("\njobs:")[0]
    )
    job = workflow.split("\n  image-build:\n", 1)[1].split("\n  compose-config:", 1)[0]
    matrix, steps = job.split("\n    steps: &image-build-steps", 1)
    rows = matrix.split("          - platform: ")
    assert {
        (row.splitlines()[0], row.split("scope: ", 1)[1].splitlines()[0])
        for row in rows[1:]
    } == {("linux/amd64", "image-amd64"), ("linux/arm64", "image-arm64")}
    assert "IMAGE_CACHE_EXPORT: 'false'" in matrix
    exporter = _job_block("image-build-export")
    assert "steps: *image-build-steps" in exporter
    assert "strategy: *image-build-strategy" in exporter
    assert "IMAGE_CACHE_EXPORT: 'true'" in exporter
    build = steps.split("uses: docker/build-push-action@", 1)[1].split("\n      - ", 1)[
        0
    ]
    inputs = [line.strip() for line in build.splitlines()]
    ref = "ghcr.io/ray-manaloto/dotfiles-v2-buildcache"
    assert f"cache-from: type=registry,ref={ref}:${{{{ matrix.scope }}}}" in inputs
    assert (
        sum(line.lstrip().startswith("cache-to:") for line in workflow.splitlines())
        == 1
    )
    export_condition = "env.IMAGE_CACHE_EXPORT == 'true'"
    assert [line for line in inputs if line.startswith("cache-to:")] == [
        "cache-to: ${{ "
        + export_condition
        + " && format('type=registry,ref="
        + ref
        + ":{0},mode=max,image-manifest=true,oci-mediatypes=true,ignore-error=true', matrix.scope) || '' }}"
    ]
    history = steps.split("id: history-report", 1)[1].split("\n      - ", 1)[0]
    assert "CACHE_EXPORT_CONFIGURED: ${{ " + export_condition + " }}" in history
    assert '--cache-export-configured "${CACHE_EXPORT_CONFIGURED}"' in history


def test_push_runs_never_cancel_each_other():
    """A skipped docs-only push must not supersede an unverified code push."""
    wf = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    block = wf.split("concurrency:", 1)[1].split("\ndefaults:", 1)[0]
    assert "github.event_name == 'push' && github.sha" in block
    assert "cancel-in-progress: ${{ github.event_name != 'push' }}" in block


def test_root_markdown_multiline_destination_edit_runs_lint(tmp_path, monkeypatch):
    git, _env = _docs_repo(
        tmp_path, "# Roadmap\n- [ ] item\n[guide](\n  docs/existing.md\n)\n"
    )
    (tmp_path / "ROADMAP.md").write_text(
        "# Roadmap\n- [ ] item\n[guide](\n  docs/broken.md\n)\n", encoding="utf-8"
    )
    git("commit", "-qam", "change destination only")

    monkeypatch.chdir(tmp_path)
    out_file = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    assert ci.main(["--event", "pull_request", "--base", "HEAD~1"]) == 0
    text = out_file.read_text(encoding="utf-8")
    assert "docs_only=false" in text and "image=false" in text


def test_root_markdown_checkbox_beside_multiline_link_stays_docs_only(
    tmp_path, monkeypatch
):
    body = "# Roadmap\n[guide](\n  docs/existing.md\n)\n- [ ] item\n"
    git, _env = _docs_repo(tmp_path, body)
    (tmp_path / "ROADMAP.md").write_text(
        body.replace("- [ ] item", "- [x] item"), encoding="utf-8"
    )
    git("commit", "-qam", "check item")

    monkeypatch.chdir(tmp_path)
    out_file = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    assert ci.main(["--event", "pull_request", "--base", "HEAD~1"]) == 0
    assert "docs_only=true" in out_file.read_text(encoding="utf-8")


def test_changes_step_runs_everything_for_stacked_pr_base(tmp_path):
    git, env = _init_repo(tmp_path)
    (tmp_path / "tasks/py").mkdir(parents=True)
    (tmp_path / "tasks/py/ci_changes.py").write_text(CI_SCRIPT, encoding="utf-8")
    (tmp_path / "ROADMAP.md").write_text("# Roadmap\n- [ ] task\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base")
    base_sha = git("rev-parse", "HEAD")
    (tmp_path / "ROADMAP.md").write_text("# Roadmap\n- [x] task\n", encoding="utf-8")
    git("commit", "-qam", "docs only")

    out = _run_classify_step(
        tmp_path, env, "pull_request", base_sha, base_ref="wt/parent"
    )
    assert out["docs_only"] == "false"
    assert out["image"] == "true"


def test_changes_step_maps_base_ref_from_the_pull_request():
    step = WORKFLOW.split("- name: Classify changed paths", 1)[1].split("run: |", 1)[0]
    assert "BASE_REF: ${{ github.event.pull_request.base.ref }}" in step


def test_root_markdown_reference_destination_only_edit_runs_lint(tmp_path, monkeypatch):
    git, _env = _docs_repo(
        tmp_path, "# Roadmap\n[r]:\n  docs/existing.md\n- [ ] item\n"
    )
    (tmp_path / "ROADMAP.md").write_text(
        "# Roadmap\n[r]:\n  docs/broken.md\n- [ ] item\n", encoding="utf-8"
    )
    git("commit", "-qam", "change destination only")

    monkeypatch.chdir(tmp_path)
    out_file = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    assert ci.main(["--event", "pull_request", "--base", "HEAD~1"]) == 0
    text = out_file.read_text(encoding="utf-8")
    assert "docs_only=false" in text and "image=false" in text


@pytest.mark.parametrize("name", ["ci_changes", "image_inputs"])
def test_classifier_modules_parse_as_python_39(name):
    """The Changes job runs the base's copies under the runner's bare python3."""
    import ast

    path = ROOT / "tasks/py" / f"{name}.py"
    ast.parse(path.read_text(encoding="utf-8"), str(path), feature_version=(3, 9))
