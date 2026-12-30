"""Offline tests for `api:agent`: worktree check, budget meter and the sandbox rules. Stub agents spend nothing."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import subprocess
import sys
import time
import venv
from pathlib import Path
from unittest.mock import Mock

import psutil
import pytest

from api_runner import agent
from api_runner.runner import RunnerError


def git(*args: object) -> None:
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null"]  # fmt: skip
    subprocess.run(["git", *ident, *map(str, args)], check=True, capture_output=True)


@pytest.fixture
def linked(tmp_path: Path) -> Path:
    main, tree = tmp_path / "main", tmp_path / "tree"
    git("init", "-q", main)
    (main / "a.txt").write_text("a\n")
    git("-C", main, "add", "a.txt")
    git("-C", main, "commit", "-qm", "init")
    git("-C", main, "worktree", "add", "-q", "-b", "wt", tree)
    return tree


def check_worktree(path: Path) -> tuple[Path, Path, Path]:
    with contextlib.ExitStack() as lock:
        root, git_dir, common, _ = agent.check_worktree(path, lock)
    return root, git_dir, common


def test_only_a_clean_linked_worktree_root_is_accepted(linked: Path) -> None:
    root, git_dir, common = check_worktree(linked)
    assert root == linked.resolve()
    assert git_dir == common / "worktrees/tree"
    assert common == (linked.parent / "main/.git").resolve()
    (linked / "sub").mkdir()
    for wrong in (linked.parent / "main", linked / "sub", linked.parent, linked / "no"):
        with pytest.raises(RunnerError):
            check_worktree(wrong)
    (linked / "new.txt").write_text("x")
    with pytest.raises(RunnerError, match="uncommitted"):
        check_worktree(linked)


def test_untracked_files_are_checked_even_when_git_hides_them(linked: Path) -> None:
    git("-C", linked, "config", "status.showUntrackedFiles", "no")
    (linked / "new.txt").write_text("x")
    with pytest.raises(RunnerError, match="uncommitted"):
        check_worktree(linked)


def test_untracked_files_are_reported_even_when_git_hides_them(linked: Path) -> None:
    git("-C", linked, "config", "status.showUntrackedFiles", "no")
    root, git_dir, _ = check_worktree(linked)
    (root / "new.txt").write_text("x")
    assert agent.changes(root, {}, [], git_dir=git_dir) == ["?? new.txt"]


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_worktree_with_marked_files_is_refused(linked: Path, flag: str) -> None:
    git("-C", linked, "update-index", flag, "a.txt")
    (linked / "a.txt").write_text("changed\n")
    with pytest.raises(RunnerError, match="skip-worktree or assume-unchanged"):
        check_worktree(linked)


def step(cost: object, reason: str = "tool-calls") -> dict:
    return {"type": "step_finish", "part": {"cost": cost, "reason": reason, "tokens": {"input": 10, "output": 2}}}  # fmt: skip


def test_meter_stops_before_the_step_that_would_pass_the_budget() -> None:
    meter = agent.Meter(1.0)
    assert meter.feed(step(0.4)) is None
    problem = meter.feed(step(0.4))
    assert problem is not None and problem.code.value == "ERR_BUDGET_EXCEEDED"
    last = agent.Meter(1.0)
    assert last.feed(step(0.9, "stop")) is None  # finished: nothing follows
    over = agent.Meter(1.0)
    assert over.feed(step(0.2)) is None
    problem = over.feed(step(0.9, "stop"))
    assert problem is not None and problem.code.value == "ERR_BUDGET_EXCEEDED"
    usage = last.usage(5)
    assert usage is not None and (usage.total_cost_usd, usage.num_turns) == (0.9, 1)


def test_meter_accepts_a_total_exactly_at_the_decimal_budget() -> None:
    meter = agent.Meter(0.3)
    assert meter.feed(step(0.1)) is None
    assert meter.feed(step(0.2, "stop")) is None
    usage = meter.usage(5)
    assert usage is not None and usage.total_cost_usd == 0.3


@pytest.mark.parametrize("cost", [0, None, "1", True, -1, float("nan"), float("inf")])
def test_meter_refuses_a_step_without_a_cost(cost: object) -> None:
    problem = agent.Meter(1.0).feed(step(cost))
    assert problem is not None and problem.code.value == "ERR_MODEL_ERROR"


def run_stub(tmp_path: Path, events: list[dict], tail: str = "", timeout: int = 20):
    lines = "".join(f"print({json.dumps(json.dumps(e))}, flush=True)\n" for e in events)
    stub = tmp_path / "stub.py"
    stub.write_text(f"import sys, time\nsys.stdin.read()\n{lines}{tail}\n")
    return agent.run_opencode(
        [sys.executable, "-I", str(stub)], {}, tmp_path, "task", 1.0, timeout, tmp_path / "err.log"
    )  # fmt: skip


def test_opencode_run_reports_cost_answer_and_every_failure(tmp_path: Path) -> None:
    text = {"type": "text", "part": {"text": "done"}}
    good = run_stub(tmp_path, [step(0.1), text, step(0.2, "stop")])
    assert good.guard_errors == [] and good.result_text == "done"
    assert good.usage is not None and good.usage.total_cost_usd == pytest.approx(0.3)

    def code(*args, **kw) -> str:
        return run_stub(tmp_path, *args, **kw).guard_errors[0].code.value

    assert code([step(0.1)]) == "ERR_COMMAND_FAILED"  # ended in the middle of its work
    assert code([step(0.1, "stop")], "sys.exit(3)") == "ERR_COMMAND_FAILED"
    assert code([step(0.1)], "time.sleep(30)", timeout=1) == "ERR_TIMEOUT"
    assert code([step(0.6)], "time.sleep(30)") == "ERR_BUDGET_EXCEEDED"
    odd = {"type": "step_finish", "part": {"cost": 0.1, "tokens": {"input": {"x": 1}}}}
    start = time.monotonic()
    assert code([odd], "time.sleep(30)") == "ERR_COMMAND_FAILED"
    assert time.monotonic() - start < 10
    key = "sk-" + "a" * 20
    failed = run_stub(tmp_path, [{"type": "error", "error": {"message": f"bad {key}"}}])
    assert failed.guard_errors[0].message == "OpenCode reported: bad <redacted>"
    expired = {"message": "Your API key has expired. Create a new API key to continue."}
    assert code([{"type": "error", "error": expired}]) == "ERR_KEY_REJECTED"


def test_a_timeout_ends_the_whole_process_tree(tmp_path: Path) -> None:
    argv = ["/bin/sh", "-c", "cat >/dev/null; sleep 30 & echo $! > pid; wait"]
    start = time.monotonic()
    result = agent.run_opencode(argv, {"PATH": "/usr/bin:/bin"}, tmp_path, "x", 1.0, 1, tmp_path / "err.log")  # fmt: skip
    assert result.guard_errors[0].code.value == "ERR_TIMEOUT"
    assert (
        time.monotonic() - start < 10
    )  # a surviving child would hold stdout open for 30 s
    pid = int((tmp_path / "pid").read_text())
    try:
        child = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return  # The child exited before we could wait for it.
    _, alive = psutil.wait_procs([child], timeout=5)
    assert not alive


def test_the_time_limit_remains_after_stdout_closes(tmp_path: Path) -> None:
    result = run_stub(
        tmp_path,
        [step(0.1, "stop")],
        "import os; os.close(1); time.sleep(3)",
        timeout=1,
    )
    assert [err.code.value for err in result.guard_errors] == ["ERR_TIMEOUT"]


@pytest.mark.skipif(sys.platform != "darwin", reason="the sandbox is macOS only")
def test_sandbox_confines_files_and_network(linked: Path, tmp_path: Path) -> None:
    root, git_dir, common = check_worktree(linked)
    box = tmp_path / "box"
    run_dir = box / "tmp"
    run_dir.mkdir(parents=True)
    (tmp_path / "secret").write_text("x")
    (root / ".venv").mkdir()
    (root / "sub/.venv").mkdir(parents=True)
    (root / "sub/a.txt").write_text("a")
    (common / "info/exclude").write_text(".venv\nmise.local.toml\n")
    before = agent.ignored_files(root, git_dir=git_dir)
    assert set(before) == {".venv", "sub/.venv"}
    (root / ".env").write_text("private")
    frozen = [root / ".git", root / ".venv", root / "sub/.venv", root / ".env"]
    read = [common, Path(sys.base_prefix)]
    rules = agent.sandbox_profile(tmp_path, root, [run_dir], frozen, read, None, [root / ".env"])  # fmt: skip
    look = agent.inspection(tmp_path, root, [common])
    proxy, other = agent.socket.create_server(("127.0.0.1", 0)), agent.socket.create_server(("127.0.0.1", 0))  # fmt: skip
    ports = [s.getsockname()[1] for s in (proxy, other)]
    connect = "exec 3<>/dev/tcp/127.0.0.1/{}"

    def allowed(script: str) -> bool:
        argv = ["/usr/bin/sandbox-exec", "-D", f"PROXY=localhost:{ports[0]}", "-p", rules, "/bin/bash", "-c", script]  # fmt: skip
        env = {"HOME": str(run_dir), "PATH": "/usr/bin:/bin"}
        return subprocess.run(argv, cwd=root, env=env, capture_output=True, timeout=20).returncode == 0  # fmt: skip

    q = shlex.quote
    with proxy, other:
        assert allowed("echo x > new.txt")
        assert allowed(f"echo x > {q(str(run_dir / 'f'))}")
        assert allowed(connect.format(ports[0]))
        assert not allowed(connect.format(ports[1]))
        assert not allowed(f"cat {q(str(tmp_path / 'secret'))}")
        assert not allowed(f"echo x > {q(str(tmp_path / 'f'))}")
        assert not allowed(f"echo x > {q(str(common / 'hooks/f'))}")
        assert not allowed("open -g -j -a Calculator")
        # What runs outside the sandbox later must not come from the agent.
        assert not allowed("rm .git || mv .git gone")
        assert not allowed("echo x > .venv/python || mv .venv gone")
        assert allowed("echo x > mise.local.toml")
        assert not allowed(f"mv {q(str(root))} {q(str(run_dir / 'old'))}")
        assert allowed("echo y > y.txt && mv y.txt z.txt && rm z.txt")
        assert not allowed("mv sub x")
        assert allowed("mv sub/a.txt sub/b.txt && echo x > sub/a.txt && rm sub/b.txt")
        assert not allowed("defaults write dev.api-agent-test a b")
        assert not allowed("cat .env")
        assert allowed("ls -l .env && echo x > /dev/null && head -c 1 /dev/urandom")
        # Neither the user's terminals nor launchd, which would start a program outside the sandbox.
        assert not allowed("head -c 0 /dev/ptmx") and not allowed("echo x > /dev/ptmx")
        label = "dev.api-agent-test"
        assert not allowed(f"launchctl submit -l {label} -- /usr/bin/true")
        assert subprocess.run(["launchctl", "list", label], capture_output=True).returncode  # fmt: skip
        (root / ".env").unlink()
        assert agent.changes(root, before, [], git_dir=git_dir, wrap=look) == [
            "?? new.txt",
            "?? sub/",
            "!! mise.local.toml",
        ]
        # A process that the agent detached is found and ended; one outside the sandbox is left alone.
        since = time.time()
        detach = f"{q(sys.executable)} -I -c 'import subprocess as s; s.Popen([\"/bin/sleep\", \"30\"], start_new_session=True, env={{}})' >/dev/null 2>&1"  # fmt: skip
        assert allowed(detach)
        # Without its private folder the process could not be recognised; a symlink could point to another run's.
        assert not allowed('rm -rf "$HOME"')
        assert not allowed('mv "$HOME" gone')
        assert allowed('echo x > "$HOME/f" && rm "$HOME/f"')
        outside = subprocess.Popen(["/bin/sleep", "30"])
        wider = f'(version 1)(allow default)(deny file-write*)(allow file-write* (subpath "{tmp_path}"))'
        unrelated = subprocess.Popen(["/usr/bin/sandbox-exec", "-p", wider, "/bin/sleep", "30"])  # fmt: skip
        try:
            assert [p.name() for p in agent.leftovers(run_dir, box, since)] == ["sleep"]
            agent.end_leftovers(run_dir, box, since)
            assert agent.leftovers(run_dir, box, since) == []
            assert outside.poll() is None and unrelated.poll() is None
        finally:
            for proc in (outside, unrelated):
                proc.kill()
                proc.wait()
        other = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(30)"], env={"MARK": "marker" + "-value"})  # fmt: skip
        try:
            # `ps` is refused as a set-user-id program, so ask the kernel directly.
            code = (
                "import ctypes as c, sys; n = c.c_size_t(1 << 20); b = c.create_string_buffer(1 << 20); "
                f"c.CDLL(None).sysctl((c.c_int * 3)(1, 49, {other.pid}), 3, b, c.byref(n), None, 0); "
                "sys.exit(b'marker-value' not in b.raw)"
            )
            peek = f"{q(sys.executable)} -I -c {q(code)}"
            assert allowed(f"{q(sys.executable)} -I -c 'import ctypes'")
            assert subprocess.run(["/bin/bash", "-c", peek]).returncode == 0
            assert not allowed(peek)
            assert not allowed(f"kill {other.pid}")
        finally:
            other.kill()
            other.wait()


def test_the_agents_commands_get_no_credential_of_the_agent(tmp_path: Path) -> None:
    (tmp_path / "bin").mkdir()
    shell = tmp_path / "bin/bash"
    shell.write_text(agent.tool_shell(tmp_path / "it's a tree", tmp_path))
    shell.chmod(0o500)
    env = {"HTTPS_PROXY": "http://u:p@127.0.0.1:1", "OPENCODE_PASSWORD": "p", "ANTHROPIC_API_KEY": "k"}  # fmt: skip
    out = subprocess.run([shell, "-c", 'env; echo "arg=$1"', "x", "a b"], env=env, capture_output=True, text=True, check=True).stdout  # fmt: skip
    assert "arg=a b" in out and f"{tmp_path}/it's a tree/.venv/bin:" in out
    assert not [name for name in env if name in out]


@pytest.mark.parametrize(
    ("origin", "code", "ok"),
    [
        ("https://github.com/o/r.git", "200", True),
        ("git@github.com:o/r.git", "200", True),
        ("https://github.com/o/r", "404", False),  # private, or gone
        ("https://github.com/o/r", "", False),  # no answer
        ("https://github.com.evil.test/o/r", "200", False),
        ("/some/local/path", "200", False),
        (None, "200", False),
    ],
)
def test_the_openai_pool_takes_only_public_repositories(tmp_path: Path, origin: str | None, code: str, ok: bool) -> None:  # fmt: skip
    git("init", "-q", tmp_path / "r")
    if origin:
        git("-C", tmp_path / "r", "remote", "add", "origin", origin)
    curl = tmp_path / "curl"
    curl.write_text(
        f'#!/bin/sh\necho "$@" > {shlex.quote(str(tmp_path / "args"))}\nprintf %s "{code}"\n'
    )
    curl.chmod(0o500)
    lib = Path(agent.__file__).parents[1] / "api_ledger/task-env.sh"
    body = lib.read_text()
    function = body[body.index("require_public_repo() {") :]
    out = subprocess.run(["bash", "-euc", function + '\nrequire_public_repo "$1"', "x", tmp_path / "r"], env={"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)}, capture_output=True, text=True)  # fmt: skip
    assert (out.returncode == 0) is ok, out.stderr
    if ok:
        assert (tmp_path / "args").read_text().split()[-1] == "https://github.com/o/r"


def test_a_replaced_git_folder_is_not_trusted_after_the_run(linked: Path) -> None:
    root, git_dir, _ = check_worktree(linked)
    marker = linked.parent / "ran"
    (root / ".git").unlink()
    git("init", "-q", root)
    git("-C", root, "config", "filter.x.clean", f"touch {shlex.quote(str(marker))}")
    (root / ".gitattributes").write_text("* filter=x\n")
    (root / "a.txt").write_text("b\n")
    assert agent.changes(root, {}, [], git_dir=git_dir) == [
        " M a.txt",
        "?? .gitattributes",
    ]
    assert not marker.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="the sandbox is macOS only")
def test_git_after_the_run_gives_a_script_of_the_repository_no_power(
    linked: Path,
) -> None:
    """The repository's own filter can be a script in the worktree, which the agent may have changed."""
    root, git_dir, common = check_worktree(linked)
    marker = linked.parent / "ran"
    git("-C", root, "config", "filter.x.clean", "sh filter.sh")
    git("-C", root, "config", "filter.x.required", "true")
    off = agent.without_filters(root)
    assert off == ["filter.x.clean=", "filter.x.process=", "filter.x.required=false"]
    (root / "filter.sh").write_text(f"touch {shlex.quote(str(marker))}\ncat\n")
    (root / ".gitattributes").write_text("*.txt filter=x\n")
    (root / "a.txt").write_text("b\n")
    agent.changes(root, {}, [], git_dir=git_dir)
    assert marker.exists()  # the filter does run
    marker.unlink()
    look = agent.inspection(linked.parent, root, [common])
    assert " M a.txt" in agent.changes(root, {}, [], git_dir=git_dir, wrap=look, extra=off)  # fmt: skip
    assert not marker.exists()
    # Even a filter that is left on cannot start anything.
    with pytest.raises(RunnerError):
        agent.changes(root, {}, [], git_dir=git_dir, wrap=look)
    assert not marker.exists()


def test_git_runs_no_hook_and_ignores_an_inherited_repository(linked: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    hooks, marker = linked.parent / "hooks", linked.parent / "ran"
    hooks.mkdir()
    hook = hooks / "post-index-change"
    hook.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\n")
    hook.chmod(0o755)
    git("-C", linked, "config", "core.hooksPath", hooks)
    os.utime(linked / "a.txt", (1, 1))
    monkeypatch.setenv("GIT_DIR", str(linked.parent / "nowhere"))
    root, git_dir, _ = check_worktree(linked)
    assert agent.changes(root, {}, [], git_dir=git_dir) == []
    assert not marker.exists()


def test_a_git_folder_planted_by_the_agent_is_reported(linked: Path) -> None:
    root, git_dir, _ = check_worktree(linked)
    (root / "sub").mkdir()
    (root / "sub/b.txt").write_text("b")
    git("-C", root, "add", "sub/b.txt")
    git(
        "-C",
        root,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.test",
        "commit",
        "-qm",
        "b",
    )
    git("init", "-q", root / "sub")
    assert "!! sub/.git" in agent.changes(root, {}, [], git_dir=git_dir)
    assert "!! sub/.git" not in agent.changes(root, {}, ["sub/.git"], git_dir=git_dir)
    (root / "closed").mkdir(mode=0o000)
    if not os.access(root / "closed", os.R_OK):  # root can read everything
        assert "!! closed" in agent.changes(root, {}, [], git_dir=git_dir)
    (root / "closed").chmod(0o700)


def test_a_repository_with_submodules_is_refused(linked: Path) -> None:
    head = subprocess.run(["git", "-C", linked, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()  # fmt: skip
    git("-C", linked, "update-index", "--add", "--cacheinfo", f"160000,{head},mod")
    git(
        "-C",
        linked,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.test",
        "commit",
        "-qm",
        "m",
    )
    (linked / "mod").mkdir(exist_ok=True)
    with pytest.raises(RunnerError, match="submodules"):
        check_worktree(linked)


def test_the_agents_variables_are_not_arguments_and_leave_no_file(
    tmp_path: Path,
) -> None:
    value = "pass" + "-it's $HOME"
    file = agent.write_env(tmp_path / "env.sh", {"OPENCODE_PASSWORD": value})
    assert file.stat().st_mode & 0o077 == 0
    argv = agent.wrapper("api-coding", "RULES", file)
    assert not [arg for arg in argv if value in arg]
    inner = [a.replace("/usr/bin/sandbox-exec", str(tmp_path / "box")) for a in argv[argv.index("--") + 1 :]]  # fmt: skip
    (tmp_path / "box").write_text('#!/bin/sh\nprintf "%s|" "$OPENCODE_PASSWORD" "$@"\n')
    (tmp_path / "box").chmod(0o500)
    out = subprocess.run([*inner, "cli", "arg"], env={"HTTPS_PROXY": "http://u:p@127.0.0.1:81/"}, capture_output=True, text=True, check=True).stdout  # fmt: skip
    assert out == f"{value}|-D|PROXY=localhost:81|-p|RULES|cli|arg|"
    assert not file.exists()


def test_the_time_limit_also_ends_an_orphan_that_holds_the_output(
    tmp_path: Path,
) -> None:
    pid = tmp_path / "pid"

    def reap() -> None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(pid.read_text()), 9)

    argv = ["/bin/sh", "-c", f"cat >/dev/null; (sleep 30 & echo $! > {shlex.quote(str(pid))})"]  # fmt: skip
    start = time.monotonic()
    result = agent.run_opencode(argv, {"PATH": "/usr/bin:/bin"}, tmp_path, "x", 1.0, 1, tmp_path / "err.log", reap)  # fmt: skip
    assert result.guard_errors[0].code.value == "ERR_TIMEOUT"
    assert time.monotonic() - start < 10


@pytest.fixture
def agent_args(linked: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    prompt = linked.parent / "prompt.txt"
    prompt.write_text("task")
    monkeypatch.setattr(agent, "resolve_claude_bin", lambda: "/usr/bin/true")
    monkeypatch.setattr(agent, "report_cost", lambda *_: None)
    monkeypatch.setattr(agent, "end_leftovers", lambda *_: None)
    return ["--pool", "anthropic", "--worktree", str(linked), "--prompt-file", str(prompt), "--state-dir", str(linked.parent / "state"), "--json"]  # fmt: skip


@pytest.mark.skipif(sys.platform != "darwin", reason="the sandbox is macOS only")
@pytest.mark.parametrize("ignore_directory", [False, True], ids=["self", "parent"])
def test_venv_runs_but_private_ignored_files_stay_closed(
    linked: Path,
    agent_args: list[str],
    monkeypatch: pytest.MonkeyPatch,
    ignore_directory: bool,
) -> None:
    root = linked.resolve()
    venv.EnvBuilder(symlinks=True, scm_ignore_files={"git"}).create(root / ".venv")
    (root / ".venv/private").write_text("private")
    (root / "private").write_text("private")
    common = root.parent / "main/.git"
    (common / "info/exclude").write_text("/private\n" + ("/.venv/\n" if ignore_directory else ""))  # fmt: skip
    if not ignore_directory:
        assert ".venv/pyvenv.cfg" in agent.ignored_files(root)

    profiles = []

    def capture(_profile: str, rules: str, _env_file: Path) -> list[str]:
        profiles.append(rules)
        return []

    monkeypatch.setattr(agent, "wrapper", capture)
    monkeypatch.setattr(agent, "run", lambda *a, **kw: agent.ApiRunnerRunResult(guard_errors=[]))  # fmt: skip
    assert agent.main(agent_args) == 0
    (rules,) = profiles
    command = ["/usr/bin/sandbox-exec", "-D", "PROXY=localhost:1", "-p", rules]

    def allowed(*args: str) -> bool:
        return (
            subprocess.run(
                [*command, *args],
                cwd=root,
                env={"PATH": "/usr/bin:/bin"},
                capture_output=True,
                timeout=20,
            ).returncode
            == 0
        )

    assert allowed(
        ".venv/bin/python",
        "-I",
        "-B",
        "-c",
        "import sys; assert sys.prefix != sys.base_prefix",
    )
    assert allowed("/bin/cat", ".venv/pyvenv.cfg")
    assert not allowed("/bin/cat", "private")
    assert not allowed("/bin/cat", ".venv/private")
    assert not allowed("/usr/bin/touch", ".venv/pyvenv.cfg")
    assert not allowed("/usr/bin/touch", str(common / "worktrees/tree/lock"))


@pytest.mark.skipif(sys.platform != "darwin", reason="the sandbox is macOS only")
@pytest.mark.parametrize("dry_run", [False, True])
def test_checks_status_only_with_filters_off_in_the_sandbox(
    linked: Path, agent_args: list[str], monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    marker = linked.parent / "ran"
    (linked / "filter.sh").write_text(f"touch {shlex.quote(str(marker))}\ncat\n")
    (linked.parent / "main/.git/info/attributes").write_text("a.txt filter=x\n")
    git("-C", linked, "add", "filter.sh")
    git("-C", linked, "commit", "-qm", "install a local test filter")
    git("-C", linked, "config", "filter.x.clean", "sh filter.sh")
    git("-C", linked, "config", "filter.x.required", "true")
    os.utime(linked / "a.txt", (1, 1))
    git("-C", linked, "--no-optional-locks", "status", "--porcelain")
    marker.unlink()  # The control must have run the filter.
    checked = Mock(wraps=agent.git)
    monkeypatch.setattr(agent, "git", checked)
    monkeypatch.setattr(agent, "run", lambda *_args, **_kwargs: agent.ApiRunnerRunResult(guard_errors=[]))  # fmt: skip
    assert agent.main([*agent_args, "--dry-run"] if dry_run else agent_args) == 0
    assert not marker.exists()
    statuses = [
        call.kwargs for call in checked.call_args_list if call.args[1] == "status"
    ]
    assert len(statuses) == (1 if dry_run else 2)
    for settings in statuses:
        assert settings["wrap"][0] == "/usr/bin/sandbox-exec"
        assert {"filter.x.clean=", "filter.x.process=", "filter.x.required=false"} <= set(settings["extra"])  # fmt: skip


def test_a_second_run_cannot_enter_the_same_worktree(
    linked: Path, agent_args: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:  # fmt: skip
    def run(*_args: object, **_kwargs: object) -> agent.ApiRunnerRunResult:
        second = list(agent_args)
        second[second.index("--state-dir") + 1] = str(linked.parent / "other-state")
        assert agent.main([*second, "--dry-run"]) == 2
        refusal = json.loads(capsys.readouterr().out)
        assert "already running in this worktree" in refusal["errors"][0]["message"]
        return agent.ApiRunnerRunResult(guard_errors=[])

    monkeypatch.setattr(agent, "run", run)
    assert agent.main(agent_args) == 0
    assert agent.main([*agent_args, "--dry-run"]) == 0


@pytest.mark.parametrize("error", [RuntimeError, OSError, ValueError])
def test_an_unexpected_run_error_still_reports_edits(
    linked: Path, agent_args: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    error: type[Exception],
) -> None:  # fmt: skip
    def broken(*_args: object, **_kwargs: object) -> None:
        (linked / "new.txt").write_text("x")
        raise error("private message")

    monkeypatch.setattr(agent, "run", broken)
    assert agent.main(agent_args) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["changed_files"] == ["?? new.txt"]
    assert result["errors"][0]["code"] == "ERR_COMMAND_FAILED"
    assert "private message" not in str(result)


def test_a_signal_handler_unknown_to_python_is_left_alone(
    agent_args: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    number = agent.signal.SIGHUP
    get = agent.signal.getsignal
    change = Mock(wraps=agent.signal.signal)
    monkeypatch.setattr(agent.signal, "getsignal", lambda signum: None if signum == number else get(signum))  # fmt: skip
    monkeypatch.setattr(agent.signal, "signal", change)
    monkeypatch.setattr(agent, "run", lambda *_args, **_kwargs: agent.ApiRunnerRunResult(guard_errors=[]))  # fmt: skip
    assert agent.main(agent_args) == 0
    assert all(call.args[0] != number for call in change.call_args_list)


@pytest.mark.skipif(sys.platform != "darwin", reason="the sandbox is macOS only")
def test_a_paid_run_keeps_its_answer_when_its_changes_cannot_be_listed(linked: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:  # fmt: skip
    base = linked.parent
    events = [{"type": "text", "part": {"text": "done"}}, step(0.1, "stop")]
    script = "cat >/dev/null; " + "; ".join(f"echo {shlex.quote(json.dumps(e))}" for e in events)  # fmt: skip
    monkeypatch.setattr(
        agent, "opencode_argv", lambda binary, port: ["/bin/sh", "-c", script]
    )
    monkeypatch.setattr(agent, "wrapper", lambda profile, rules, env_file: ["/usr/bin/sandbox-exec", "-D", "PROXY=localhost:1", "-p", rules])  # fmt: skip
    monkeypatch.setenv("HOME", str(base))
    (base / ".opencode/bin").mkdir(parents=True)
    (base / ".opencode/bin/opencode").symlink_to("/usr/bin/true")
    (base / "p.txt").write_text("task")
    settle = base / "settle.json"
    monkeypatch.setenv("API_LEDGER_SETTLE_FILE", str(settle))
    argv = ["--pool", "openai", "--worktree", str(linked), "--prompt-file", str(base / "p.txt"), "--state-dir", str(base / "state"), "--json"]  # fmt: skip
    assert agent.main(argv) == 0
    good = json.loads(capsys.readouterr().out)
    assert Path(good["result_path"]).read_text() == "done" and settle.exists()

    def broken(*_args: object, **_kw: object) -> list[str]:
        raise agent.invalid("git status failed in the worktree")

    with monkeypatch.context() as patch:
        patch.setattr(agent, "changes", broken)
        assert agent.main(argv) == 1
    bad = json.loads(capsys.readouterr().out)
    assert Path(bad["result_path"]).read_text() == "done"
    assert bad["usage"]["total_cost_usd"] == 0.1
    assert "could not be listed" in bad["errors"][0]["message"]
    # A repository setting that git cannot read in there is refused before anything is paid.
    (base / "extra").write_text("[core]\n")
    git("-C", linked, "config", "include.path", base / "extra")
    assert agent.main([*argv, "--dry-run"]) == 2
    assert "git ls-files failed" in capsys.readouterr().out
