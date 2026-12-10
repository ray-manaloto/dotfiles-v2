"""ship-protocol doctor check reads the evaluated pre-push hook, not hk.pkl text."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from tasks_py_loader import load_module

ROOT = Path(__file__).resolve().parents[1]
GATE = '  ["review-receipts"] = new Step {'
GATED_STEPS = ("review-receipts", "betterleaks-commits", "private-paths-outgoing")
HEADERS = {
    "review-receipts": GATE,
    "betterleaks-commits": '  ["betterleaks-commits"] = (Builtins.betterleaks) {',
    "private-paths-outgoing": '  ["private-paths-outgoing"] = new Step {',
}


def test_unreadable_fragment_has_no_pinned_hk_version(tmp_path: Path) -> None:
    config_dir = tmp_path / "unix/home/.config/mise"
    fragments = config_dir / "conf.d"
    fragments.mkdir(parents=True)
    (config_dir / "config.toml").write_text('[tools]\nhk = "2.15.0"\n')
    (fragments / "tools.toml").write_bytes(b"\xff")
    assert load_module("doctor_checks")._pinned_hk_version(tmp_path) is None


def _run(tmp_path: Path, hk_text: str) -> list[str]:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    for entry in ROOT.iterdir():
        if entry.name not in {"hk.pkl", ".git"}:
            (repo / entry.name).symlink_to(entry)
    (repo / "hk.pkl").write_text(hk_text)
    mod = load_module("doctor_checks")
    errors, _ = mod.check_ship_protocol(repo)
    return [e for e in errors if "pre-push" in e]


def test_step_name_only_in_a_comment_is_rejected(tmp_path: Path) -> None:
    text = (ROOT / "hk.pkl").read_text()
    assert GATE in text
    hollow = text.replace(
        GATE, '  // ["review-receipts"] "--check-push"\n  ["x-review"] = new Step {', 1
    )
    errors = _run(tmp_path, hollow)
    assert errors, "a comment must not satisfy the gate"


def test_gate_without_check_push_flag_is_rejected(tmp_path: Path) -> None:
    text = (ROOT / "hk.pkl").read_text()
    assert '"--check-push"' in text
    errors = _run(tmp_path, text.replace('"--check-push"', '"--noop"', 1))
    assert errors, "the gate must keep --check-push in its evaluated argv"


@pytest.mark.parametrize(
    "disabler",
    [
        'condition = "false"',
        'step_condition = "false"',
        'profiles = List("slow")',
        "profile_condition = \"profile('slow')\"",
        'required = List("NEVER_SET_ENV_VAR")',
        'glob = List("nothing-matches.xyz")',
        "allow_failure = true",
        'exclude = List("**")',
        "cache = true",
        'check_diff = "true"',
        'check_list_files = "true"',
        "check_failed_files = true",
        'fix = "true"',
        'prefix = "true"',
        'env { ["DOTFILES_OWNER_PUSH"] = "1" }',
        'depends = "no-core-worktree"',
        'shell = "true"',
    ],
)
def test_gate_disabled_by_hk_field_is_rejected(tmp_path: Path, disabler: str) -> None:
    text = (ROOT / "hk.pkl").read_text()
    assert GATE in text
    # Drop the Pkl-level throw so the doctor, not hk.pkl evaluation, is what refuses the gate.
    unthrown = text.replace(
        'if (prePushParityError == "") prePushSteps else throw(prePushParityError)',
        "prePushSteps",
        1,
    )
    assert unthrown != text
    gated = unthrown.replace(GATE, GATE + f"\n    {disabler}\n", 1)
    errors = _run(tmp_path, gated)
    assert any("disabled or neutralised" in e for e in errors), errors


def test_disabled_pre_push_hook_is_rejected(tmp_path: Path) -> None:
    text = (ROOT / "hk.pkl").read_text()
    anchor = '  ["pre-push"] {\n'
    assert anchor in text
    errors = _run(tmp_path, text.replace(anchor, anchor + "    enabled = false\n", 1))
    assert any("disabled" in e for e in errors), errors


def test_gate_without_hook_stdin_is_rejected(tmp_path: Path) -> None:
    text = (ROOT / "hk.pkl").read_text()
    start = text.index(GATE)
    stdin = '    stdin = "{{hook_stdin}}"\n'
    idx = text.index(stdin, start)
    errors = _run(tmp_path, text[:idx] + text[idx + len(stdin) :])
    assert any("pushed refs" in e for e in errors), errors


@pytest.mark.parametrize(
    "line",
    ["fix = true", "timeout = 5.s", 'env { ["HK_SKIP_STEPS"] = "review-receipts" }'],
)
def test_pre_push_hook_level_field_is_rejected(tmp_path: Path, line: str) -> None:
    text = (ROOT / "hk.pkl").read_text()
    anchor = '  ["pre-push"] {\n'
    errors = _run(tmp_path, text.replace(anchor, anchor + f"    {line}\n", 1))
    assert any("pre-push" in e for e in errors), errors


PRE_PUSH_ENV = '    env { ["MISE_IGNORED_CONFIG_PATHS"] = "" }\n'


@pytest.mark.parametrize(
    "replacement",
    [
        "",
        '    env { ["MISE_IGNORED_CONFIG_PATHS"] = ""; ["DOTFILES_OWNER_PUSH"] = "1" }\n',
        '    env { ["MISE_IGNORED_CONFIG_PATHS"] = "/elsewhere" }\n',
    ],
)
def test_pre_push_hook_env_is_exactly_the_caller_config_reset(
    tmp_path: Path, replacement: str
) -> None:
    """Without the reset a push inside dotfiles-sanctioned pr:ship hides the repo's tasks from its own hooks; with
    anything more, a hook-level variable could pass review-receipts."""
    text = (ROOT / "hk.pkl").read_text()
    assert text.count(PRE_PUSH_ENV) == 1
    errors = _run(tmp_path, text.replace(PRE_PUSH_ENV, replacement, 1))
    assert any('hooks["pre-push"]' in e for e in errors), errors


@pytest.mark.parametrize("step", GATED_STEPS)
def test_regenerated_baseline_matches_the_dict(step: str) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    mod = load_module("doctor_checks")
    try:
        fresh = mod.regenerate_inert_baseline(mod.GATE_INERT_BASELINE_HK, step)
    except RuntimeError as exc:  # hk package not fetchable offline
        pytest.skip(f"cannot evaluate hk Config.pkl: {exc}")
    assert fresh == mod.GATE_INERT_BASELINE[step]


def test_pinned_version_drift_names_the_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    mod = load_module("doctor_checks")
    monkeypatch.setattr(mod, "_pinned_hk_version", lambda _root: "99.0.0")
    repo = tmp_path / "repo"
    repo.mkdir()
    for entry in ROOT.iterdir():
        if entry.name != ".git":
            (repo / entry.name).symlink_to(entry)
    errors, _ = mod.check_ship_protocol(repo)
    assert any(
        "hk is pinned to 99.0.0" in e
        and f"captured from hk {mod.GATE_INERT_BASELINE_HK}" in e
        and "gate-baseline" in e
        for e in errors
    ), errors


def test_regenerate_rejects_unknown_step_and_bad_version() -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    mod = load_module("doctor_checks")
    with pytest.raises(RuntimeError, match="unknown gated step"):
        mod.regenerate_inert_baseline("2.14.0", "nope")
    with pytest.raises(RuntimeError, match="plain hk version"):
        mod.regenerate_inert_baseline('2.14.0"\n', "review-receipts")


def test_hk_pkl_package_import_is_rejected(tmp_path: Path) -> None:
    """hk.pkl must load hk's schema through hk: modules, so the installed hk (pinned with the baseline) supplies it."""
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    mod = load_module("doctor_checks")
    text = (ROOT / "hk.pkl").read_text()
    pinned = mod.GATE_INERT_BASELINE_HK
    packaged = text.replace(
        'import "hk:/Builtins.pkl"',
        f'import "package://github.com/jdx/hk/releases/download/v{pinned}/hk@{pinned}#/Builtins.pkl"',
        1,
    )
    assert packaged != text
    repo = tmp_path / "repo"
    repo.mkdir()
    for entry in ROOT.iterdir():
        if entry.name not in {"hk.pkl", ".git"}:
            (repo / entry.name).symlink_to(entry)
    (repo / "hk.pkl").write_text(packaged)
    errors, _ = mod.check_ship_protocol(repo)
    assert any(
        f"imports hk's schema from a package:// URL ({pinned})" in e for e in errors
    ), errors


def test_hk_pkl_uses_hk_scheme_imports() -> None:
    text = (ROOT / "hk.pkl").read_text()
    assert 'import "hk:/Builtins.pkl"' in text
    assert "package://github.com/jdx/hk/" not in text


def _block(text: str, step: str) -> tuple[int, int]:
    """Span of the step's Pkl body in hk.pkl (header line to the next two-space-indented entry)."""
    start = text.index(HEADERS[step])
    end = text.index('\n  ["', start + len(HEADERS[step]))
    return start, end


def _mutate(step: str, kind: str) -> str:
    text = (ROOT / "hk.pkl").read_text()
    # Drop the Pkl-level throw so the doctor, not hk.pkl evaluation, is what refuses the gate.
    unthrown = text.replace(
        'if (prePushParityError == "") prePushSteps else throw(prePushParityError)',
        "prePushSteps",
        1,
    )
    assert unthrown != text
    start, end = _block(unthrown, step)
    body = unthrown[start:end]
    header = HEADERS[step]
    inserts = {
        "check_diff": 'check_diff = "true"',
        "prefix": 'prefix = "true;"',
        "shell": 'shell = "true"',
        "depends": 'depends = "no-core-worktree"',
        "fix": 'fix = "true"',
        "condition": 'condition = "false"',
        "glob": 'glob = List("nothing-matches.xyz")',
        "allow_failure": "allow_failure = true",
        # Empty values still skip a step in hk 2.14 (probed with a failing check).
        "glob_empty_str": 'glob = ""',
        "glob_empty_list": "glob = List()",
        "types_empty": "types = List()",
        "exclude_empty_str": 'exclude = ""',
        "profile_condition_empty": 'profile_condition = ""',
        "workspace_indicator_empty": 'workspace_indicator = ""',
        "required_env": 'required = List("NEVER_SET_ENV_VAR")',
    }
    if kind in inserts:
        body = body.replace(header, header + f"\n    {inserts[kind]}", 1)
    elif kind == "env":
        if "env {" in body:
            body = body.replace(
                '["BETTERLEAKS_CONFIG"] = ".betterleaks.toml"',
                '["BETTERLEAKS_CONFIG"] = "/dev/null"',
                1,
            )
        else:
            body = body.replace(header, header + '\n    env { ["X"] = "1" }', 1)
    elif kind == "argv":
        if step == "private-paths-outgoing":
            body = body.replace("--outgoing", "--noop", 1)
        elif step == "betterleaks-commits":
            body = body.replace('"{{hook_args}}"', '"--noop"', 1)
        else:
            body = body.replace('"--check-push"', '"--check-push", "--noop"', 1)
    elif kind == "stdin":
        body = body.replace('    stdin = "{{hook_stdin}}"\n', "", 1)
    elif kind == "exclusive":
        body = body.replace("exclusive = true", "exclusive = false", 1)
    else:
        raise AssertionError(kind)
    assert body != unthrown[start:end], (step, kind)
    return unthrown[:start] + body + unthrown[end:]


CASES = [
    (step, kind)
    for step in GATED_STEPS
    for kind in (
        "check_diff",
        "prefix",
        "shell",
        "depends",
        "fix",
        "condition",
        "glob",
        "allow_failure",
        "glob_empty_str",
        "glob_empty_list",
        "types_empty",
        "exclude_empty_str",
        "profile_condition_empty",
        "workspace_indicator_empty",
        "required_env",
        "env",
        "argv",
        "stdin",
    )
] + [("review-receipts", "exclusive"), ("private-paths-outgoing", "exclusive")]
FIELD_FOR = {
    "argv": "check",
    "glob_empty_str": "glob",
    "glob_empty_list": "glob",
    "exclude_empty_str": "exclude",
    "required_env": "required",
}


@pytest.mark.parametrize(("step", "kind"), CASES)
def test_every_gated_step_is_allowlisted(tmp_path: Path, step: str, kind: str) -> None:
    errors = _run(tmp_path, _mutate(step, kind))
    field = FIELD_FOR.get(kind, kind)
    if kind.endswith("_empty"):
        field = kind.removesuffix("_empty")
    # review-receipts keeps its dedicated argv/stdin messages; every other field comes from the allowlist.
    specific = {
        ("review-receipts", "argv"): "argv must be exactly",
        ("review-receipts", "stdin"): "must read the pushed refs",
    }.get((step, kind))
    if specific:
        assert any(f"pre-push {step}" in e and specific in e for e in errors), errors
    else:
        pattern = rf"pre-push {step} step is disabled or neutralised by hk fields \([^)]*\b{field}\b"
        assert any(re.search(pattern, e) for e in errors), errors


def test_gated_steps_have_baselines() -> None:
    mod = load_module("doctor_checks")
    assert set(mod.GATE_INERT_BASELINE) == set(GATED_STEPS) == set(mod.GATE_STEPS)
    assert set(mod.GATE_BASELINE_STEP_PKL) == set(GATED_STEPS)


@pytest.mark.parametrize(
    "line",
    [
        'skip_steps = List("review-receipts", "betterleaks-commits", "private-paths-outgoing")',
        'skip_hooks = List("pre-push")',
        'exclude = List("**")',
        'profiles = List("slow")',
    ],
)
def test_top_level_skip_setting_is_rejected(tmp_path: Path, line: str) -> None:
    text = (ROOT / "hk.pkl").read_text()
    errors = _run(tmp_path, text + f"\n{line}\n")
    key = line.split(" ", 1)[0]
    assert any(f"top-level {key}" in e for e in errors), errors


@pytest.mark.parametrize(
    "extra", ['["OWNER_MARKER"] = "1"', '["PATH"] = "/nonexistent"']
)
def test_top_level_env_injection_is_rejected(tmp_path: Path, extra: str) -> None:
    text = (ROOT / "hk.pkl").read_text()
    anchor = 'env { ["GIT_OPTIONAL_LOCKS"] = "0" }'
    assert anchor in text
    errors = _run(tmp_path, text.replace(anchor, anchor[:-2] + f"\n  {extra}\n}}", 1))
    assert any("top-level env" in e for e in errors), errors


def _linked_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    for entry in ROOT.iterdir():
        if entry.name != ".git":
            (repo / entry.name).symlink_to(entry)
    return repo


@pytest.mark.parametrize("name", ["hk.local.pkl", "hk.toml"])
def test_shadowing_hk_config_is_rejected(tmp_path: Path, name: str) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    repo = _linked_repo(tmp_path)
    (repo / name).write_text("")
    errors, _ = load_module("doctor_checks").check_ship_protocol(repo)
    assert any(f"{name} overrides hk.pkl" in e for e in errors), errors


def test_git_config_hk_skip_is_rejected(tmp_path: Path) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    repo = _linked_repo(tmp_path)
    for cmd in (
        ["git", "init", "-q", str(repo)],
        ["git", "-C", str(repo), "config", "hk.skipSteps", "review-receipts"],
    ):
        subprocess.run(cmd, check=True)
    _, err = load_module("doctor_checks")._evaluated_pre_push_steps(repo)
    assert "hk.skipsteps" in err.lower(), err


@pytest.fixture
def hermetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Scratch HOME and git config so the developer's real ones never leak into a probe."""
    home = tmp_path / "home"
    home.mkdir()
    real_pkl = Path.home() / ".pkl"
    if (
        real_pkl.exists()
    ):  # share the (read-only) package cache so hk.pkl evaluates offline
        (home / ".pkl").symlink_to(real_pkl)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in list(os.environ):
        if var.startswith("HK") or var == "HK":
            monkeypatch.delenv(var)
    return home


def _user_config(home: Path, body: str) -> Path:
    cfg = home / ".config" / "hk" / "config.pkl"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        # The doctor's pkl starts `hk read`, so a user config can use hk: modules like hk.pkl does.
        'amends "hk:/Config.pkl"\n' + body + "\n"
    )
    return cfg


def _doctor_err(repo: Path) -> str:
    return load_module("doctor_checks")._evaluated_pre_push_steps(repo)[1]


def test_clean_hermetic_environment_passes(tmp_path: Path, hermetic: Path) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    errors, _ = load_module("doctor_checks").check_ship_protocol(_linked_repo(tmp_path))
    assert not [e for e in errors if "pre-push" in e or "hk" in e.lower()], errors


def test_ship_protocol_requires_base_mise_config_with_pack_fragment(
    tmp_path: Path, hermetic: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    monkeypatch.setenv("CI", "1")
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    repo = _linked_repo(tmp_path)
    (repo / "unix").unlink()
    home = repo / "unix/home"
    (home / ".config/mise/conf.d").mkdir(parents=True)
    (home / ".gemini").symlink_to(ROOT / "unix/home/.gemini")
    (home / ".config/dcg").symlink_to(ROOT / "unix/home/.config/dcg")
    (home / ".config/mise/conf.d/ship-protocol.toml").write_text(
        '[dotfiles]\n"~/.config/dcg/packs/ship-protocol.yaml" = { main_checkout = true }\n',
        encoding="utf-8",
    )

    errors, _ = load_module("doctor_checks").check_ship_protocol(repo)

    assert any(
        "missing required unix/home/.config/mise/config.toml" in error
        for error in errors
    ), errors
    assert not any("[dotfiles] does not link" in error for error in errors), errors


@pytest.mark.parametrize(
    ("base_entry", "fragment_entry", "linked"),
    [
        (
            '{ mode = "absent" }',
            '"assets/dcg/packs/ship-protocol.yaml"',
            False,
        ),
        (
            '"assets/dcg/packs/ship-protocol.yaml"',
            '{ mode = "absent" }',
            True,
        ),
    ],
)
def test_ship_protocol_pack_link_modes(
    tmp_path: Path,
    hermetic: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_entry: str,
    fragment_entry: str | None,
    linked: bool,
) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    monkeypatch.setenv("CI", "1")
    monkeypatch.setenv("DOTFILES_DOCTOR_SCOPE", "repo")
    repo = _linked_repo(tmp_path)
    (repo / "unix").unlink()
    home = repo / "unix/home"
    mise_dir = home / ".config/mise"
    (mise_dir / "conf.d").mkdir(parents=True)
    (home / ".gemini").symlink_to(ROOT / "unix/home/.gemini")
    (home / ".config/dcg").symlink_to(ROOT / "unix/home/.config/dcg")
    target = '"~/.config/dcg/packs/ship-protocol.yaml"'
    (mise_dir / "config.toml").write_text(
        f"[dotfiles]\n{target} = {base_entry}\n",
        encoding="utf-8",
    )
    if fragment_entry is not None:
        (mise_dir / "conf.d/ship.toml").write_text(
            f"[dotfiles]\n{target} = {fragment_entry}\n", encoding="utf-8"
        )

    errors, _ = load_module("doctor_checks").check_ship_protocol(repo)

    assert any("[dotfiles] does not link" in error for error in errors) is not linked, (
        errors
    )


@pytest.mark.parametrize(
    ("body", "needle"),
    [
        ('skip_steps = List("betterleaks-commits")', "betterleaks-commits"),
        ('skip_hooks = List("pre-push")', "skip_hooks"),
        ('exclude = List("**")', "exclude"),
        ('hooks { ["pre-push"] { enabled = false } }', "disables"),
        ('env { ["DOTFILES_OWNER_PUSH"] = "1" }', "sets env"),
        ('hooks { ["pre-push"] { env { ["X"] = "1" } } }', "sets env"),
    ],
)
def test_user_hk_config_skip_is_rejected(
    tmp_path: Path, hermetic: Path, body: str, needle: str
) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    cfg = _user_config(hermetic, body)
    err = _doctor_err(_linked_repo(tmp_path))
    assert str(cfg) in err and needle in err, err


def test_user_hk_config_in_hk_config_dir_is_read(
    tmp_path: Path, hermetic: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    cfg = _user_config(hermetic, 'skip_steps = List("private-paths-outgoing")')
    moved = tmp_path / "elsewhere"
    moved.mkdir()
    shutil.move(str(cfg), str(moved / "config.pkl"))
    repo = _linked_repo(tmp_path)
    assert _doctor_err(repo) == ""
    monkeypatch.setenv("HK_CONFIG_DIR", str(moved))
    assert "private-paths-outgoing" in _doctor_err(repo)


def test_unevaluable_user_hk_config_fails_closed(
    tmp_path: Path, hermetic: Path
) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    _user_config(hermetic, "skip_steps = nonsense(")
    assert "fail closed" in _doctor_err(_linked_repo(tmp_path))


def test_benign_user_hk_config_is_allowed(tmp_path: Path, hermetic: Path) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    _user_config(hermetic, 'jobs = 4\nskip_steps = List("some-optional-lint")')
    assert _doctor_err(_linked_repo(tmp_path)) == ""


@pytest.mark.parametrize(
    ("var", "value", "needle"),
    [
        ("HK_SKIP_STEPS", "private-paths-outgoing", "private-paths-outgoing"),
        ("HK_SKIP_STEP", "x, review-receipts", "review-receipts"),
        ("HK_SKIP_HOOK", "pre-commit,pre-push", "pre-push"),
        ("HK_SKIP_HOOKS", "pre-push", "pre-push"),
        ("HK", "0", "HK is set"),
        ("HK_FILE", "/nonexistent/hk.pkl", "HK_FILE"),
        ("HK_EXCLUDE", "**", "HK_EXCLUDE"),
    ],
)
def test_hk_skip_environment_is_rejected(
    tmp_path: Path,
    hermetic: Path,
    monkeypatch: pytest.MonkeyPatch,
    var: str,
    value: str,
    needle: str,
) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    monkeypatch.setenv(var, value)
    err = _doctor_err(_linked_repo(tmp_path))
    assert var in err and needle in err, err


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("HK_SKIP_STEPS", "some-optional-lint"),
        ("HK_SKIP_HOOK", "pre-commit"),
        ("HK", "1"),
    ],
)
def test_unrelated_hk_environment_is_allowed(
    tmp_path: Path,
    hermetic: Path,
    monkeypatch: pytest.MonkeyPatch,
    var: str,
    value: str,
) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    monkeypatch.setenv(var, value)
    assert _doctor_err(_linked_repo(tmp_path)) == ""


def _stub_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    git = bindir / "git"
    git.write_text(f"#!/bin/sh\n{body}\n")
    git.chmod(git.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize("code", [2, 128])
def test_git_error_fails_closed(
    tmp_path: Path, hermetic: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    repo = _linked_repo(tmp_path)
    _stub_git(tmp_path, monkeypatch, f"echo fatal: boom >&2; exit {code}")
    err = _doctor_err(repo)
    assert f"exited {code}" in err and "fail closed" in err, err


def test_missing_git_fails_closed(
    tmp_path: Path, hermetic: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_module("doctor_checks")
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    err = mod._git_hk_skip_error(tmp_path)
    assert "cannot run git" in err and "fail closed" in err, err


def test_git_timeout_fails_closed(
    tmp_path: Path, hermetic: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_module("doctor_checks")

    def boom(*_a: object, **_k: object) -> None:
        raise subprocess.TimeoutExpired("git", 15)

    monkeypatch.setattr(mod.subprocess, "run", boom)
    assert "timed out" in mod._git_hk_skip_error(tmp_path)


def test_git_no_match_exit_one_is_clean(
    tmp_path: Path, hermetic: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_git(tmp_path, monkeypatch, "exit 1")
    assert load_module("doctor_checks")._git_hk_skip_error(tmp_path) == ""


def _gate_baseline(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(ROOT / "tasks/py/doctor_checks.py"),
            "gate-baseline",
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
        timeout=300,
    )


def test_gate_baseline_check_without_step_covers_every_step(
    tmp_path: Path, hermetic: Path
) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    mod = load_module("doctor_checks")
    clean = _gate_baseline("--check", cwd=ROOT)
    if clean.returncode != 0 and "cannot" in clean.stderr:
        pytest.skip(f"cannot evaluate hk Config.pkl: {clean.stderr}")
    assert clean.returncode == 0, clean.stderr
    assert all(step in clean.stdout for step in mod.GATE_STEPS)
    # Mutate only private-paths-outgoing in a scratch copy: the no-step check must fail on it.
    scratch = tmp_path / "scratch"
    shutil.copytree(ROOT / "tasks" / "py", scratch / "tasks" / "py")
    shutil.copytree(
        ROOT / "unix" / "home" / ".config" / "mise",
        scratch / "unix" / "home" / ".config" / "mise",
        symlinks=True,
    )
    src = scratch / "tasks" / "py" / "doctor_checks.py"
    text = src.read_text()
    needle = (
        '              "privacy:scan",\n'
        '              "--outgoing",\n'
        '              "--hook-args",\n'
        '              "{{hook_args}}",\n'
    )
    assert needle in text
    broken = needle.replace('"privacy:scan"', '"privacy:scan-broken"', 1)
    src.write_text(text.replace(needle, broken, 1))
    mutated = subprocess.run(
        [sys.executable, "-I", "-B", str(src), "gate-baseline", "--check"],
        capture_output=True,
        text=True,
        check=False,
        cwd=scratch,
        timeout=300,
    )
    assert mutated.returncode != 0
    assert "private-paths-outgoing" in mutated.stderr
    assert "review-receipts" not in mutated.stderr


def test_gate_baseline_print_without_step_is_one_pasteable_dict() -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    mod = load_module("doctor_checks")
    out = _gate_baseline(cwd=ROOT)
    if out.returncode != 0:
        pytest.skip(f"cannot evaluate hk Config.pkl: {out.stderr}")
    head, _, literal = out.stdout.partition("GATE_INERT_BASELINE = ")
    assert f'GATE_INERT_BASELINE_HK = "{mod.GATE_INERT_BASELINE_HK}"' in head
    import ast

    assert ast.literal_eval(literal) == mod.GATE_INERT_BASELINE
