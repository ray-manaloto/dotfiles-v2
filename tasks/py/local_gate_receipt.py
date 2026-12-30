"""Reuse a successful worktree gate at its clean head or across proven main merges."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree

import tomllib


def git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()


PYTEST_CONFIGS = (
    "pytest.ini",
    ".pytest.ini",
    "pytest.toml",
    ".pytest.toml",
    "tox.ini",
    "setup.cfg",
)


def scrub_git_environment() -> None:
    """Drop repository-local Git variables so every lookup uses the caller's working directory."""
    for name in git("rev-parse", "--local-env-vars").split():
        os.environ.pop(name, None)


def show_caller_config() -> None:
    """Let the gates see the caller's own mise config.

    dotfiles-sanctioned hides the caller worktree's config from the trusted task (MISE_IGNORED_CONFIG_PATHS) so it
    cannot redirect which task runs. Every subprocess here (hk, pytest, doctor) judges that worktree and must read its
    config exactly as a direct run does. Only this variable is dropped; a nested `mise run` in launcher-run code names
    its trusted root explicitly (hk step sanctioned-pinned-mise), so showing the config cannot redirect it.
    """
    os.environ.pop("MISE_IGNORED_CONFIG_PATHS", None)


def hidden_input_error(cwd: Path) -> str:
    """Name any state that changes what gates read but that a clean status cannot show."""
    flagged = [
        line[2:]
        for line in git("ls-files", "-v", cwd=cwd).splitlines()
        if line[:1].islower() or line[:1] == "S"
    ]
    if flagged:
        return (
            f"tracked paths hidden from status by index flags: {', '.join(flagged[:5])}"
        )
    ignored = git(
        "ls-files", "--others", "--ignored", "--exclude-standard", "-z", cwd=cwd
    ).split("\0")
    shadows = [
        path
        for path in ignored
        if path
        and not path.startswith((".venv/", "node_modules/"))
        and (path in PYTEST_CONFIGS or Path(path).name == "conftest.py")
    ]
    if shadows:
        return f"ignored files can reshape pytest collection: {', '.join(shadows[:5])}"
    for pattern in (
        "mise.local.toml",
        ".mise.local.toml",
        "mise.*.local.toml",
        ".mise.*.local.toml",
    ):
        for path in sorted(cwd.glob(pattern)):
            try:
                data = tomllib.loads(path.read_text())
            except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
                return f"{path.name} cannot be read (fail closed)"
            if "doctor" in data or "tasks" in data:
                return f"{path.name} defines doctor checks or tasks that can shadow committed ones"
    return ""


def clean_head(cwd: Path) -> str:
    head = git("rev-parse", "--verify", "HEAD", cwd=cwd)
    if git(
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--ignore-submodules=none",
        cwd=cwd,
    ):
        return ""
    return head


def qualified_source(receipt: Path, head: str, repo_root: Path) -> str:
    if not head or os.environ.get("CI"):
        return ""
    base = os.environ.get("DOTFILES_PR_BASE", os.environ.get("SHIPKIT_BASE", "main"))
    helper = Path(__file__).resolve().with_name("pr_ship_receipts.py")
    if not helper.is_file():
        # Older standalone copies have no lineage proof. Only exact hits can qualify.
        try:
            return head if receipt.read_bytes() == (head + "\n").encode("ascii") else ""
        except OSError:
            return ""
    proof = runpy.run_path(str(helper))
    return proof["gate_source"](repo_root, receipt, head, base)


def reuse_gates(receipt: Path, head: str, repo_root: Path) -> bool:
    source = qualified_source(receipt, head, repo_root)
    if not source:
        return False
    if clean_head(repo_root) != head:
        sys.exit(
            "Worktree or HEAD changed during local shipping gates. Run them on the new clean head."
        )
    sys.stdout.write(f"Local hk, pytest and repo doctor already passed for {source}.\n")
    return True


def pytest_scope():
    """The module that picks a commit's tests, imported lazily (-I leaves this script's directory off sys.path)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import pytest_scope

    return pytest_scope


def plan_focus(head: str, repo_root: Path) -> str:
    """The receipt line that a focused run of this commit must earn, or "" for the full suite. Prints the reason."""
    if os.environ.get("CI"):
        return ""
    scope = pytest_scope()
    try:
        if os.environ.get("DOTFILES_GATE_FULL") == "1":
            raise scope.FullRun("requested with --full")
        basis, modules = scope.focus(repo_root, head, scope.base_from_env())
    except scope.FullRun as reason:
        sys.stdout.write(f"Full pytest suite: {reason}.\n")
        return ""
    fitting = len(set(modules) - scope.GUEST)
    sys.stdout.write(
        f"Focused pytest: {fitting or 'NO'} modules fit the change, {len(scope.GUEST)} always run here. "
        "GitHub runs the full suite on this commit.\n"
        + "".join(f"  {module}\n" for module in modules)
    )
    return scope.stamp(head, basis, modules)


def write_receipt(receipt: Path, text: str) -> None:
    with tempfile.TemporaryDirectory(dir=receipt.parent) as tmp:
        pending = Path(tmp) / "receipt"
        pending.write_text(text, encoding="ascii")
        pending.replace(receipt)


def read_receipt(receipt: Path) -> str:
    try:
        return receipt.read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return ""


def reuse_focused_gates(receipt: Path, focus: str, head: str, repo_root: Path) -> bool:
    if not focus or read_receipt(focused_gates(receipt)) != focus:
        return False
    if clean_head(repo_root) != head:
        sys.exit(
            "Worktree or HEAD changed during local shipping gates. Run them on the new clean head."
        )
    sys.stdout.write(
        f"Local hk, focused pytest and repo doctor already passed for {head}.\n"
    )
    return True


def focused_gates(receipt: Path) -> Path:
    return receipt.with_name(pytest_scope().GATES_RECEIPT)


def record_gates(receipt: Path, head: str, focus: str) -> str:
    """A focused run never writes the full receipt. Returns how to name the pytest leg."""
    if not focus:
        write_receipt(receipt, head + "\n")
        return "pytest"
    write_receipt(focused_gates(receipt), focus)
    return "focused pytest"


def slot_wanted() -> bool:
    """False on CI and when DOTFILES_GATE_NO_AUTO_SLOT=1 opts out."""
    return not (
        os.environ.get("CI") or os.environ.get("DOTFILES_GATE_NO_AUTO_SLOT") == "1"
    )


def slotted(command: list[str]) -> list[str]:
    """The command run inside a shared gate:slot lane, which caps `-n auto` through PYTEST_XDIST_AUTO_NUM_WORKERS.

    A bare `uv run pytest -n auto` (a targeted `py:test`, a hook) used every core however many other agents were
    testing: five concurrent runs took the Mac to a load of 120 on 12 cores. Inside a lane that is already held,
    gate_slot admits a nested call with a cheap exec; a stale marker re-acquires. Unchanged on CI or with
    DOTFILES_GATE_NO_AUTO_SLOT=1."""
    if not slot_wanted():
        return command
    gate = Path(__file__).resolve().with_name("gate_slot.py")
    return [sys.executable, "-I", "-B", str(gate), "--", *command]


def pytest_environment(env: dict[str, str]) -> dict[str, str]:
    """Keep the stack base and the focus through qualification, never inside nested test repositories."""
    private = (
        "DOTFILES_PR_BASE",
        "SHIPKIT_BASE",
        "DOTFILES_PYTEST_BASIS",
        "DOTFILES_GATE_FULL",
    )
    return {k: v for k, v in env.items() if k not in private}


def suite_focus(pytest_args: list[str], repo_root: Path) -> tuple[str, list[str]]:
    """Receipt line and modules when the shipping gates ask for a focused run through hk; empty for every other call.

    gate_slot asks this too, before hk starts, to decide whether the run needs a full lock."""
    scope = pytest_scope()
    basis = os.environ.get(scope.BASIS_ENV)
    forced = os.environ.get("DOTFILES_GATE_FULL") == "1"
    if not basis or forced or pytest_args or os.environ.get("CI"):
        return "", []
    head = clean_head(repo_root)
    try:
        modules = scope.select(repo_root, head, basis)
    except scope.FullRun as exc:
        sys.exit(f"The shipping gates asked for a focused run, but {exc}.")
    return scope.stamp(head, basis, modules), modules


def suite_receipt(receipt: Path, focus: str) -> Path:
    return receipt.with_name(pytest_scope().SUITE_RECEIPT) if focus else receipt


def run_suite(receipt: Path, pytest_args: list[str], repo_root: Path) -> int:
    focus, modules = suite_focus(pytest_args, repo_root)
    command = [
        "uv",
        "run",
        "--offline",
        "--locked",
        "pytest",
        "-c",
        "pyproject.toml",
        "-n",
        "auto",
        "--dist",
        "worksteal",
    ]
    command.extend(modules or pytest_args)
    # A filtered or plugin-modified run may be useful locally but cannot qualify the suite.
    filtered = pytest_args or any(
        os.environ.get(key)
        for key in (
            "CI",
            "PYTEST_ADDOPTS",
            "PYTEST_PLUGINS",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
            "UV_WORKING_DIR",
            "UV_ENV_FILE",
        )
    )
    head = "" if filtered else clean_head(repo_root)
    if head and hidden_input_error(repo_root):
        head = ""

    def reused() -> bool:
        source = qualified_source(receipt, head, repo_root)
        if source and clean_head(repo_root) == head:
            sys.stdout.write(f"Full pytest already passed for {source}.\n")
            return True
        if focus and read_receipt(suite_receipt(receipt, focus)) == focus:
            sys.stdout.write(f"Focused pytest already passed for {head}.\n")
            return True
        return False

    if head and reused():
        return 0
    with contextlib.ExitStack() as stack:
        # Queue before locking the receipt. Only now do we know whether the
        # actual pytest command has test paths selected by the shipping gate.
        env = os.environ.copy()
        if slot_wanted():
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import gate_slot

            env = stack.enter_context(gate_slot.gate_environment(command))
        env = pytest_environment(env)
        if not head:
            return subprocess.run(
                command, close_fds=False, check=False, cwd=repo_root, env=env
            ).returncode
        try:
            lock = stack.enter_context(receipt.with_suffix(".lock").open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(
                "Full pytest is already running in this worktree. Retry after it finishes."
            )
        except OSError:
            return subprocess.run(
                command, close_fds=False, check=False, cwd=repo_root, env=env
            ).returncode
        if clean_head(repo_root) != head or hidden_input_error(repo_root):
            sys.exit(
                "Worktree or HEAD changed while waiting for pytest. Retry the gate."
            )
        if reused():
            return 0
        env.pop("UV_WORKING_DIR", None)
        subprocess.run(command, close_fds=False, check=True, cwd=repo_root, env=env)
        if clean_head(repo_root) != head:
            sys.exit(
                "Worktree or HEAD changed during pytest. Run it on the new clean head."
            )
        with contextlib.suppress(OSError):
            write_receipt(suite_receipt(receipt, focus), focus or head + "\n")
    return 0


def validate_hk_plan(env: dict[str, str], repo_root: Path) -> None:
    command = ["hk", "check", "--all", "--plan", "--json"]
    hint = f"Run `{' '.join(command)}` in the worktree to inspect the plan."
    try:
        result = subprocess.run(
            command, env=env, cwd=repo_root, capture_output=True, text=True, check=True
        )
        plan = json.loads(result.stdout)
    except (OSError, subprocess.CalledProcessError, ValueError, RecursionError):
        sys.exit(f"Cannot read the hk check plan. {hint}")
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if not isinstance(steps, list) or not steps:
        sys.exit(f"Missing or empty hk check plan. {hint}")

    # hk can report positive matches alongside a skip. Only file selection
    # and false conditions explain a skip without weakening the gate.
    matches = {
        "filter_match",
        "profile_include",
        "condition_true",
        "condition_unknown",
        "cli_include",
    }
    allowed_skips = {"filter_no_match", "no_files", "condition_false"}
    skipped = []
    for step in steps:
        if (
            not isinstance(step, dict)
            or not isinstance(step.get("name"), str)
            or not step["name"].strip()
            or step.get("status") not in ("included", "skipped")
            or not isinstance(step.get("reasons"), list)
            or any(
                not isinstance(reason, dict) or not isinstance(reason.get("kind"), str)
                for reason in step["reasons"]
            )
        ):
            sys.exit(f"Malformed step in the hk check plan. {hint}")
        causes = {reason["kind"] for reason in step["reasons"]} - matches
        if step["status"] == "skipped":
            if not causes or not causes <= allowed_skips:
                skipped.append(step["name"])
        elif causes:
            sys.exit(f"Inconsistent included step in the hk check plan. {hint}")
    if sum(step["name"] == "pytest" for step in steps) != 1:
        sys.exit(f"The hk check plan must list pytest exactly once. {hint}")
    if skipped:
        sys.exit(
            "hk plan excludes required checks "
            + ", ".join(sorted(skipped))
            + f". {hint}"
        )


def validate_mutable_hk_inputs(env: dict[str, str], repo_root: Path) -> None:
    source = Path(__file__).resolve().with_name("doctor_checks.py")
    doctor = runpy.run_path(str(source))
    override_error = doctor["mutable_hk_override_error"](repo_root, env)
    if override_error:
        sys.exit("Unsafe mutable hk configuration: " + override_error)
    result = subprocess.run(
        ["hk", "config", "get", "exclude", "--json"],
        env=env,
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    excludes = json.loads(result.stdout)
    if not isinstance(excludes, list):
        sys.exit("hk effective exclude setting is not a list; fail closed.")
    if excludes:
        sys.exit(
            "hk effective exclude setting filters files from required checks. "
            "No local gates receipt may be reused or issued."
        )
    result = subprocess.run(
        ["hk", "config", "get", "skip_hooks", "--json"],
        env=env,
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    skipped_hooks = json.loads(result.stdout)
    if not isinstance(skipped_hooks, list) or "check" in skipped_hooks:
        sys.exit(
            "hk effective skip_hooks setting disables the check hook. "
            "No local gates receipt may be reused or issued."
        )
    hidden = hidden_input_error(repo_root)
    if hidden:
        sys.exit(f"{hidden}. No local gates receipt may be reused or issued.")


def gate_input_environment(
    repo_root: Path, source_env: dict[str, str] | None = None
) -> dict[str, str]:
    """Validate the same effective inputs used for exact-head local gates."""
    env = dict(os.environ if source_env is None else source_env)
    env.pop("MISE_IGNORED_CONFIG_PATHS", None)
    for key in (
        "DOTFILES_DOCTOR_SCOPE",
        "DOTFILES_PYTEST_BASIS",
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    ):
        env.pop(key, None)
    for key in (
        "HK_SKIP_STEP",
        "HK_SKIP_STEPS",
        "HK_SKIP_HOOK",
        "HK_SKIP_HOOKS",
        "HK_EXCLUDE",
        "HK_FILE",
    ):
        if env.get(key):
            sys.exit(f"Unset {key} before qualifying the full local gates.")
    validate_mutable_hk_inputs(env, repo_root)
    validate_hk_plan(env, repo_root)
    return env


def run_gates(receipt: Path, repo_root: Path) -> int:
    with receipt.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(
                "Local gates are already running in this worktree. Retry once that run finishes."
            )
        head = clean_head(repo_root)
        if not head:
            sys.exit("Local shipping gates require a clean, committed worktree.")
        env = gate_input_environment(repo_root)
        if reuse_gates(receipt, head, repo_root):
            return 0
        focus = plan_focus(head, repo_root)
        if reuse_focused_gates(receipt, focus, head, repo_root):
            return 0
        if focus:
            env[pytest_scope().BASIS_ENV] = focus.split()[1]
        with tempfile.TemporaryDirectory(dir=receipt.parent) as tmp:
            if focus:
                # CI is Linux only, so a Mac still owes every test that names its platform.
                run_macos_host_tests(env, repo_root, Path(tmp))
            junit = Path(tmp) / "hk.xml"
            subprocess.run(
                ["hk", "check", "--all", "--junit-xml", str(junit)],
                env=env,
                close_fds=False,
                check=True,
                cwd=repo_root,
            )
            cases = ElementTree.parse(junit).findall(
                ".//testcase[@classname='hk.check'][@name='pytest']"
            )
            if len(cases) != 1 or any(
                cases[0].find(tag) is not None
                for tag in ("skipped", "error", "failure")
            ):
                sys.exit(
                    "hk did not record a passing pytest step. No local gates receipt issued."
                )
            suite = receipt.with_name("dotfiles-local-pytest-v2")
            if (
                not env.get("CI")
                and not qualified_source(suite, head, repo_root)
                and not (focus and read_receipt(suite_receipt(suite, focus)) == focus)
            ):
                sys.exit(
                    f"The {'focused' if focus else 'full'} pytest run did not qualify this commit. "
                    "No local gates receipt issued."
                )
            subprocess.run(
                ["mise", "doctor", "project"],
                env={**env, "DOTFILES_DOCTOR_SCOPE": "repo"},
                close_fds=False,
                check=True,
                cwd=repo_root,
            )
            if clean_head(repo_root) != head:
                sys.exit(
                    "Worktree or HEAD changed during local shipping gates. Run them on the new clean head."
                )
            suite_name = "pytest"
            if not env.get("CI"):
                suite_name = record_gates(receipt, head, focus)
            sys.stdout.write(
                f"Local hk, {suite_name} and repo doctor passed for {head}.\n"
            )
    return 0


def remote_legs():
    """The remote-legs module, imported lazily (-I leaves this script's directory off sys.path)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import remote_gate_legs

    return remote_gate_legs


def in_guest() -> bool:
    """True inside a dotfiles-v2 Linux container, which already is the remote Linux host."""
    return Path("/.dockerenv").exists() or os.environ.get("container") == "docker"  # noqa: SIM112 (systemd convention)


def run_host_steps(env: dict[str, str], repo_root: Path, tmp: Path) -> None:
    """The hk steps that judge this machine, run here; the rest of `hk check --all` ran in the guest."""
    steps = remote_legs().MAC_ONLY_STEPS
    junit = tmp / "host-steps.xml"
    flags = [flag for step in steps for flag in ("--step", step)]
    subprocess.run(
        ["hk", "check", "--all", *flags, "--junit-xml", str(junit)],
        env=env,
        close_fds=False,
        check=True,
        cwd=repo_root,
    )
    root = ElementTree.parse(junit)
    for step in steps:
        cases = root.findall(f".//testcase[@classname='hk.check'][@name='{step}']")
        if len(cases) != 1 or any(
            cases[0].find(tag) is not None for tag in ("skipped", "error", "failure")
        ):
            sys.exit(
                f"hk did not record a passing {step} step. No local gates receipt issued."
            )


# A macos_host test may skip on the Mac only because its premise is another platform's or an optional tool is
# absent; any other skip, a failure, or a collected case with no result fails the leg.
MACOS_SKIP_REASONS = (
    "needs herdr-app",
    "exercise the installed Linux launcher",
    "slot-add integration uses the Linux host's stat and flock tools",
    "Linux guest doctor",
    "Linux CPU PSI and twelve lanes",
    "Linux full suite locks",
    "only Linux takes such a name",
)


def macos_pytest(extra: list[str], env: dict[str, str], repo_root: Path):
    done = subprocess.run(
        [
            "uv",
            "run",
            "--offline",
            "--locked",
            "pytest",
            "-c",
            "pyproject.toml",
            "-n",
            "0",
            "-m",
            "macos_host",
            *extra,
        ],
        env={
            **{
                k: v
                for k, v in pytest_environment(env).items()
                if k not in ("UV_WORKING_DIR", "UV_ENV_FILE")
            },
            "DOTFILES_GATE_NO_AUTO_SLOT": "1",
        },
        close_fds=False,
        check=False,
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        sys.stderr.write(done.stdout[-4000:] + done.stderr[-1000:])
        sys.exit(
            f"macos_host pytest exited {done.returncode}. No local gates receipt issued."
        )
    return done


def run_macos_host_tests(env: dict[str, str], repo_root: Path, tmp: Path) -> None:
    """The `macos_host` pytest subset on this machine: tests that name the platform (tests/conftest.py marks them)
    or are marked by hand. The guest runs them on Linux, where they take the other branch or skip, and CI is Linux
    only, so only a macOS shipping machine can run them. Floor = the collected count, computed here."""
    if sys.platform != "darwin":
        return
    collected = [
        line
        for line in macos_pytest(["--collect-only"], env, repo_root).stdout.splitlines()
        if "::" in line
    ]
    if not collected:
        sys.exit("No macos_host tests were collected. No local gates receipt issued.")
    junit = tmp / "macos-host.xml"
    result = macos_pytest(["--junitxml", str(junit)], env, repo_root)
    sys.stdout.write(result.stdout[-400:])
    cases = ElementTree.parse(junit).findall(".//testcase")
    for case in cases:
        if any(case.find(tag) is not None for tag in ("error", "failure")):
            sys.exit("A macos_host test failed. No local gates receipt issued.")
        skipped = case.find("skipped")
        if skipped is not None and not any(
            reason in skipped.get("message", "") for reason in MACOS_SKIP_REASONS
        ):
            sys.exit(
                "A macos_host test was skipped for an unexpected reason. No local gates receipt issued."
            )
    if len(cases) != len(collected):
        sys.exit(
            f"{len(collected)} macos_host tests collected but {len(cases)} reported. No local gates receipt issued."
        )
    sys.stdout.write(
        f"macos_host leg: {len(cases)} tests ran or skipped as expected.\n"
    )


LOCAL_ADVICE = (
    "No receipt was written and nothing fell back to this machine. The explicit all-local path (loads this "
    "machine, so it takes a gate lane): `MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates --local </dev/null` "
    "in the worktree, then ship with `~/.local/bin/dotfiles-sanctioned --slot pr:ship` (or `pr:reship <worktree>`), "
    "which reuses that receipt. From a shipkit-launched pr:ship the same switch is DOTFILES_GATE_LOCAL=1; "
    "DOTFILES_GATE_REMOTE_GUEST names another guest."
)


def release_lane_for_remote_wait() -> None:
    """Free an inherited Mac gate lane once the Mac-local legs are done: the remote legs only wait on the guest.

    A standalone `gate:slot -- mise run pr:ship-gates` otherwise held its lane idle for the whole remote run. Under
    pr:ship (`DOTFILES_GATE_KEEP_LANE=1`, set by tasks/pr/ship-gates) the lane is kept for the push that follows."""
    if os.environ.get("DOTFILES_GATE_KEEP_LANE") == "1":
        return
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import gate_slot

    lane = gate_slot.release_held()
    if lane:
        sys.stdout.write(
            f"Released gate lane {lane}: the remote legs use no CPU on this machine.\n"
        )


def run_remote_gates(receipt: Path, repo_root: Path) -> int:
    """Same receipt as run_gates, but hk (all but the host-judging steps) and repo doctor ran in the Linux guest.

    No gate lane: the heavy legs use no Mac CPU. Fails closed with the reason; `--local` is the explicit
    all-Mac path. The receipt is written only when every leg passed for this HEAD and the worktree is unchanged."""
    if os.environ.get("CI") or in_guest():
        sys.stdout.write(
            "Remote legs do not apply on CI or inside a guest (already Linux): running the local gates.\n"
        )
        return run_gates(receipt, repo_root)
    legs = remote_legs()
    with receipt.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(
                "Local gates are already running in this worktree. Retry once that run finishes."
            )
        head = clean_head(repo_root)
        if not head:
            sys.exit("Local shipping gates require a clean, committed worktree.")
        env = gate_input_environment(repo_root)
        if reuse_gates(receipt, head, repo_root):
            return 0
        focus = plan_focus(head, repo_root)
        if reuse_focused_gates(receipt, focus, head, repo_root):
            return 0
        workdir = None
        try:
            guest = legs.guest_from_env()
            legs.probe_guest(guest)
            with tempfile.TemporaryDirectory(dir=receipt.parent) as tmp:
                run_host_steps(env, repo_root, Path(tmp))
                run_macos_host_tests(env, repo_root, Path(tmp))
            release_lane_for_remote_wait()
            workdir = legs.make_workdir(receipt.parent / "gate-remote", head)
            reasons, scratch = legs.run_remote_legs(
                repo_root, head, guest, workdir, focus=focus
            )
        except legs.RemoteLegsError as exc:
            sys.exit(f"Remote gate legs failed closed: {exc}. {LOCAL_ADVICE}")
        if reasons:
            sys.exit(
                f"Remote gate legs failed for {head}: "
                + "; ".join(reasons)
                + f". Results: {workdir / 'results'}; guest scratch kept: {guest}:{scratch}."
                + " No local gates receipt issued. If the guest is the problem, "
                + LOCAL_ADVICE
            )
        if clean_head(repo_root) != head:
            sys.exit(
                "Worktree or HEAD changed during local shipping gates. Run them on the new clean head."
            )
        suite_name = record_gates(receipt, head, focus)
        shutil.rmtree(workdir, ignore_errors=True)
        sys.stdout.write(
            f"Local hk (remote legs), {suite_name} and repo doctor passed for {head}.\n"
        )
    return 0


def main(mode: str, pytest_args: list[str] | None = None) -> int:
    scrub_git_environment()
    show_caller_config()
    repo_root = Path(git("rev-parse", "--show-toplevel", cwd=Path.cwd())).resolve()
    receipt = Path(
        git(
            "rev-parse",
            "--path-format=absolute",
            "--git-path",
            "dotfiles-local-gates-v2",
            cwd=repo_root,
        )
    )
    if mode == "suite":
        return run_suite(
            receipt.with_name("dotfiles-local-pytest-v2"), pytest_args or [], repo_root
        )
    if (
        mode in {"run", "remote"}
        and (repo_root / ".mode").exists()
        and git("rev-parse", "--abbrev-ref", "HEAD", cwd=repo_root).startswith("wt/")
    ):
        export = os.environ.get("DOTFILES_TRUSTED_ROOT")
        helper = (
            Path(export) / "tasks/py/pr_ship_receipts.py"
            if export
            else Path(__file__).resolve().with_name("pr_ship_receipts.py")
        )
        proof = runpy.run_path(str(helper))
        required = {"worktree_plan_error", "require_gate_review"}
        if not required <= proof.keys():
            # While this change is landing, the pinned launcher still checks the
            # plan inline. Never start tests or load a checker from the branch.
            # Only its trusted reader can confirm an existing full run on HEAD.
            source = proof.get("gate_source")
            if (
                export
                and required.isdisjoint(proof)
                and callable(source)
                and not os.environ.get("CI")
                and (head := clean_head(repo_root))
                and source(repo_root, receipt, head) == head
            ):
                gate_input_environment(repo_root)
                if clean_head(repo_root) == head:
                    sys.stdout.write(f"Using successful local gates for {head}.\n")
                    return 0
            sys.stderr.write(
                "pr:ship-gates: the trusted export lacks the learning checks. "
                "Record post-task-learn, run `mise run gate:slot -- mise run pr:ship-gates --full` "
                "on this clean commit, then retry pr:ship.\n"
            )
            return 1
        problem = proof["worktree_plan_error"](repo_root)
        if not problem:
            try:
                proof["require_gate_review"](repo_root, pytest_scope().base_from_env())
            except ValueError as exc:
                problem = f"post-task-learn: {exc}"
        if problem:
            sys.stderr.write(f"pr:ship-gates: REFUSED before gates: {problem}\n")
            return 1
    if mode == "run":
        return run_gates(receipt, repo_root)
    if mode == "remote":
        return run_remote_gates(receipt, repo_root)
    head = clean_head(repo_root)
    source = qualified_source(receipt, head, repo_root)
    focused = False
    if not source:
        scope = pytest_scope()
        focused = bool(head) and scope.qualifies(
            repo_root,
            receipt.with_name(scope.GATES_RECEIPT),
            head,
            scope.base_from_env(),
        )
        if not focused:
            return 1
        source = head
    refs: list[list[str]] | None = None
    if mode == "push":
        refs = [line.split() for line in sys.stdin]
        if not refs or any(len(ref) != 4 or ref[1] != head for ref in refs):
            return 1
        # GitHub's full run happens on a pull request, so a focused receipt covers only a task branch.
        if focused and any(not ref[2].startswith("refs/heads/wt/") for ref in refs):
            return 1
        if source != head:
            branch = git("symbolic-ref", "HEAD", cwd=repo_root)
            if os.environ.get("DOTFILES_PR_BASE") != "main" or any(
                ref[2] != branch for ref in refs
            ):
                return 1
    env = os.environ.copy()
    validate_mutable_hk_inputs(env, repo_root)
    validate_hk_plan(env, repo_root)
    if clean_head(repo_root) != head:
        return 1
    kind = "focused local gates" if focused else "local gates"
    sys.stdout.write(f"Using successful {kind} for {source}.\n")
    return 0


if __name__ == "__main__":
    arguments = sys.argv[1:]
    if (
        not arguments
        or arguments[0] not in ("run", "suite", "check", "push", "slot", "remote")
        or (arguments[0] not in ("suite", "slot") and len(arguments) != 1)
        or (arguments[0] == "slot" and len(arguments) < 2)
    ):
        sys.exit(
            "usage: local_gate_receipt.py run|remote|suite|check|push|slot <command>..."
        )
    show_caller_config()
    if arguments[0] == "slot":
        wrapped = slotted(arguments[1:])
        os.execvp(wrapped[0], wrapped)
    try:
        sys.exit(main(arguments[0], arguments[1:]))
    except (OSError, subprocess.CalledProcessError, ElementTree.ParseError) as exc:
        sys.exit(f"Local gates: {exc}")
