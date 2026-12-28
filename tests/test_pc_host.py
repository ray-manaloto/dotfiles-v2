import hashlib
import http.client
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import time
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / "tasks/pc"
MISE = ROOT / "unix/home/.config/mise"


@pytest.fixture
def offline_env(tmp_path: Path) -> dict[str, str]:
    # Record only the requested command. Never interpret a remote script.
    for command in ("ssh", "mise"):
        stub = tmp_path / command
        # ssh drains stdin so the piped token and script writer never gets SIGPIPE.
        # mise answers `config get` with a fixed floor so pc:up has one to send.
        tail = (
            'case "$*" in *"uname -sm") echo "Linux x86_64"; exit 0;; esac\ncat >/dev/null\n'
            if command == "ssh"
            else '[ "$1" = config ] && echo 2026.1.1\nexit 0\n'
        )
        stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$PC_CALLS"\n' + tail)
        stub.chmod(0o755)
    return {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "PC_CALLS": str(tmp_path / "calls"),
    }


@pytest.mark.parametrize("task", ["up", "sync", "doctor"])
def test_usage_and_dry_run(task: str, offline_env: dict[str, str]) -> None:
    path = TASKS / task
    subprocess.run(["usage", "lint", "-W", "-q", path], check=True)
    for args, host in [([], "pc"), (["--host", "fixture"], "fixture")]:
        output = subprocess.check_output(
            [path, "--dry-run", *args], text=True, env=offline_env
        )
        assert f"pc:{task} dry-run ({host})" in output
        assert "omarchy update" not in output
    result = subprocess.run([path, "--unknown-option"], env=offline_env, check=False)
    assert result.returncode != 0
    assert not Path(offline_env["PC_CALLS"]).exists()


def test_qualify_once_is_limited_to_toolchains(offline_env: dict[str, str]) -> None:
    path = TASKS / "qualify-once"
    subprocess.run(["usage", "lint", "-W", "-q", path], env=offline_env, check=True)
    calls = Path(offline_env["PC_CALLS"])
    refused = subprocess.run([path, "other"], env=offline_env, check=False)
    assert refused.returncode == 64
    assert not calls.exists()
    subprocess.run(
        [path, "--host", "fixture", "toolchains"], env=offline_env, check=True
    )
    assert calls.read_text().splitlines() == [
        "-o BatchMode=yes -o ConnectTimeout=10 -- fixture /bin/bash -euo pipefail -s -- toolchains"
    ]


def _qualify_once_env(
    tmp_path: Path,
    *,
    lock_state: str = "present",
    flock_result: int = 0,
    sudo_result: int = 0,
) -> tuple[dict[str, str], Path, Path]:
    """Run the real remote payload locally while stubbing SSH, sudo, and flock."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "qualify-calls"
    lock_dir = tmp_path / "state/dotfiles-v2"
    lock_dir.mkdir(parents=True)
    lock = lock_dir / "pc-sync.lock"
    if lock_state == "present":
        lock.touch()
    elif lock_state == "symlink":
        target = tmp_path / "other-lock"
        target.touch()
        lock.symlink_to(target)

    ssh = bin_dir / "ssh"
    ssh.write_text(
        "#!/bin/bash\n"
        'printf "ssh:%s\\n" "$*" >>"$QUALIFY_CALLS"\n'
        'while [[ "$1" != -- ]]; do shift; done\n'
        "shift\n"
        "shift\n"  # host; execute the supplied remote command with stdin intact
        'exec "$@"\n'
    )
    ssh.chmod(0o755)
    sudo = bin_dir / "sudo"
    sudo.write_text(
        "#!/bin/bash\n"
        'printf "sudo:%s\\n" "$*" >>"$QUALIFY_CALLS"\n'
        f"exit {sudo_result}\n"
    )
    sudo.chmod(0o755)
    flock = bin_dir / "flock"
    flock.write_text(
        "#!/bin/bash\n"
        'printf "flock:%s\\n" "$*" >>"$QUALIFY_CALLS"\n'
        f"exit {flock_result}\n"
    )
    flock.chmod(0o755)
    stat = bin_dir / "stat"
    stat.write_text('#!/bin/bash\n[[ "$1" == -c && "$2" == %u ]] || exit 2\nid -u\n')
    stat.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "QUALIFY_CALLS": str(calls),
    }
    return env, calls, lock


def test_qualify_once_executes_guarded_remote_payload_and_sudo(
    tmp_path: Path,
) -> None:
    env, calls, lock = _qualify_once_env(tmp_path)
    result = subprocess.run(
        [TASKS / "qualify-once", "--host", "fixture", "toolchains"],
        env=env,
        check=False,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    recorded = calls.read_text().splitlines()
    assert recorded[0] == (
        "ssh:-o BatchMode=yes -o ConnectTimeout=10 -- fixture "
        "/bin/bash -euo pipefail -s -- toolchains"
    )
    assert recorded[1] == "flock:--shared --nonblock 9"
    assert recorded[2] == (
        f"sudo:-n env XDG_STATE_HOME={tmp_path / 'state'} "
        f"PC_SYNC_LOCK={lock} /usr/local/sbin/gha-slot once toolchains"
    )


@pytest.mark.parametrize(
    ("lock_state", "flock_result", "expected", "sudo_called"),
    [
        ("missing", 0, 75, False),
        ("symlink", 0, 75, False),
        ("present", 1, 75, False),
    ],
    ids=["missing-lock", "symlink-lock", "maintenance-lock-held"],
)
def test_qualify_once_fails_closed_before_sudo(
    tmp_path: Path,
    lock_state: str,
    flock_result: int,
    expected: int,
    sudo_called: bool,
) -> None:
    env, calls, _ = _qualify_once_env(
        tmp_path, lock_state=lock_state, flock_result=flock_result
    )
    result = subprocess.run(
        [TASKS / "qualify-once", "--host", "fixture", "toolchains"],
        env=env,
        check=False,
        text=True,
        capture_output=True,
    )
    assert result.returncode == expected
    recorded = calls.read_text().splitlines()
    assert any(line.startswith("flock:") for line in recorded) is (
        lock_state == "present"
    )
    assert any(line.startswith("sudo:") for line in recorded) is sudo_called


def test_qualify_once_propagates_sudo_failure(tmp_path: Path) -> None:
    env, calls, _ = _qualify_once_env(tmp_path, sudo_result=42)
    result = subprocess.run(
        [TASKS / "qualify-once", "--host", "fixture", "toolchains"],
        env=env,
        check=False,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 42
    assert any(line.startswith("sudo:") for line in calls.read_text().splitlines())


@pytest.mark.parametrize("opt_in", [False, True])
def test_upgrade_requires_opt_in(opt_in: bool, offline_env: dict[str, str]) -> None:
    offline_env["usage_upgrade_omarchy"] = "true"
    args = [TASKS / "up", "--host", "fixture"]
    if opt_in:
        args.append("--upgrade-omarchy")
    output = subprocess.check_output([*args, "--dry-run"], text=True, env=offline_env)
    calls = Path(offline_env["PC_CALLS"])
    assert ("omarchy update -y" in output) == opt_in
    assert not calls.exists()
    subprocess.run(args, env=offline_env, check=True)
    commands = [
        c for c in calls.read_text().splitlines() if not c.startswith("config get")
    ]
    expected = [
        "-n -o BatchMode=yes -- fixture uname -sm",
        "-o BatchMode=yes -- fixture /bin/bash -s -- 2026.1.1",
        "run pc:sync --host fixture",
    ]
    if opt_in:
        expected.insert(
            0,
            "-n -o BatchMode=yes -- fixture export OMARCHY_PATH=/usr/share/omarchy;"
            " [[ $(omarchy-channel-current) == rc ]] || omarchy-channel-set rc;"
            " omarchy update -y",
        )
    assert commands == expected


@pytest.mark.skipif(
    shutil.which("zsh") is None, reason="zsh not installed (e.g. CI runner)"
)
def test_pc_overlay_and_zsh(tmp_path: Path) -> None:
    source = (MISE / "config.pc.toml").read_text()
    assert source.splitlines()[0] == "#:schema https://mise.jdx.dev/schema/mise.json"
    config = tomllib.loads(source)
    assert config["settings"]["upgrade"] == {"auto_prune": True, "prune_after": "24h"}
    # No age key on pc: fnox uses the Doppler CLI's stored token.
    assert not any("AGE_KEY" in name for name in config["env"])
    dotfiles = config["dotfiles"]
    assert "~/.zshenv" not in dotfiles
    pc_fnox = "~/.config/fnox/config.pc.toml"
    assert dotfiles[pc_fnox] == {"main_checkout": True}
    assert dotfiles["~/.config/fnox/config.toml"] == {
        "source": pc_fnox,
        "main_checkout": True,
        "depends": [pc_fnox],
    }
    (tmp_path / ".zshenv").symlink_to(ROOT / "unix/home/.zshenv")
    (tmp_path / ".bashrc").write_text("return\n")
    (tmp_path / ".profile").write_text("export MISE_ENV=old\n")
    (tmp_path / "mise.toml").write_text(source)
    env = {
        "HOME": str(tmp_path),
        "PATH": os.defpath,
        "MISE_EXPERIMENTAL": "1",
        "MISE_TRUSTED_CONFIG_PATHS": str(tmp_path),
        "MISE_OFFLINE": "1",
    }
    mise = shutil.which("mise")
    assert mise
    subprocess.run(
        [
            mise,
            "dotfiles",
            "apply",
            "~/.config/dotfiles-v2/pc-env.sh",
            "~/.bashrc",
            "~/.profile",
        ],
        env=env,
        cwd=tmp_path,
        check=True,
    )
    result = subprocess.check_output(
        ["zsh", "-c", 'echo "$MISE_ENV $ZDOTDIR $MISE_SYSTEM_CONFIG_DIR"'],
        env=env,
        text=True,
    )
    assert result.strip() == f"linux,pc {tmp_path}/.config/zsh /nonexistent"
    for rc in (".bashrc", ".profile"):
        result = subprocess.check_output(
            [
                "bash",
                "-c",
                '. "$HOME/$1"; echo "$MISE_ENV $MISE_SYSTEM_CONFIG_DIR"',
                "bash",
                rc,
            ],
            env=env,
            text=True,
        )
        assert result.strip() == "linux,pc /nonexistent"


@pytest.mark.parametrize("login_shell", ["/usr/bin/bash", "/usr/bin/zsh"])
def test_sync_bootstraps_without_identity(tmp_path: Path, login_shell: str) -> None:
    assert "agent-secrets" not in (TASKS / "up").read_text()
    checkout = tmp_path / "dev/dotfiles-v2"
    (checkout / ".git").mkdir(parents=True)
    target = checkout / "unix/home/.config/mise"
    target.mkdir(parents=True)
    (target / "config.pc.toml").touch()
    sudo_calls = tmp_path / "sudo_calls"
    for name, body in {
        "git": """
test "$MISE_SYSTEM_CONFIG_DIR" = "/nonexistent"
[ "$1" = --version ] && { echo "2026.12.0 linux-x64 (test)"; exit 0; }
case "$*" in
    "-c core.hooksPath=/dev/null -C $HOME/dev/dotfiles-v2 fetch -q origin main") ;;
    "-C $HOME/dev/dotfiles-v2 status --porcelain --untracked-files=normal") ;;
    "-C $HOME/dev/dotfiles-v2 symbolic-ref --short -q HEAD") echo main ;;
    "-C $HOME/dev/dotfiles-v2 merge-base --is-ancestor HEAD origin/main") ;;
    "-C "*" rev-parse HEAD") if [ -e "$HOME/merged" ]; then echo newsha; else echo oldsha; fi ;;
    "-c core.hooksPath=/dev/null -C $HOME/dev/dotfiles-v2 merge --ff-only --no-overwrite-ignore origin/main") test "${HK:-}" = 0 && touch "$HOME/merged" ;;
    *) echo "unexpected git $*" >&2; exit 99 ;;
esac
""",
        "flock": 'test "$*" = "-n 9"',
        "getent": f'printf "fixture:x:1000:1000::/tmp:{login_shell}\\n"',
        "zsh": "exit 0",
        "sudo": f'printf "%s\\n" "$*" >> "{sudo_calls}"',
        "mise": """
set -eu
test "$MISE_SYSTEM_CONFIG_DIR" = "/nonexistent"
[ "$1" = --version ] && { echo "2026.12.0 linux-x64 (test)"; exit 0; }
test "$MISE_YES" = "1"
if [ "$1" = bootstrap ]; then
    case "$*" in *"--only dotfiles,tools,task"*) ;; *) echo "bootstrap must be scoped" >&2; exit 98 ;; esac
    ln -s "$HOME/dev/dotfiles-v2/unix/home/.config/mise" "$HOME/.config/mise"
elif [ "$*" = "-C $HOME run -q host:trust" ]; then
    touch "$HOME/host-trust-ran"
elif [ "$*" = "-C $HOME run -q codex:hook-trust --repair --managed-plugins-only" ]; then
    test -f "$HOME/dev/dotfiles-v2/deps-ran"
    touch "$HOME/hooks-trusted"
elif [ "$*" = "x hk -- hk run post-merge --from-hook --from-ref oldsha --to-ref HEAD 0" ]; then
    test -L "$HOME/.config/mise"
    touch "$HOME/post-merge-after-apply"
else
    test "$#" -eq 3
    test "$1" = "-C"
    test "$2" = "$HOME/dev/dotfiles-v2"
    test "$3" = "deps"
    test -L "$HOME/.config/mise"
    touch "$2/deps-ran"
fi
""",
    }.items():
        stub = tmp_path / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)
    # Exercise the SSH payload locally with a disposable standalone mise.
    script = (TASKS / "sync").read_text().split("<<'REMOTE'\n", 1)[1].split(
        "\nREMOTE\n", 1
    )[0] + "\n"
    script = script.replace("/usr/local/bin", '"$HOME"')
    result = subprocess.run(
        ["bash", "-euo", "pipefail"],
        input=script,
        text=True,
        capture_output=True,
        env={"HOME": str(tmp_path), "PATH": f"{tmp_path}:{os.defpath}"},
        check=True,
    )
    assert (tmp_path / "host-trust-ran").exists()
    assert (tmp_path / "hooks-trusted").exists(), result.stderr
    # The merge ran with HK=0 (stub), so the post-merge hk steps ran once, after the apply linked the config.
    assert (tmp_path / "post-merge-after-apply").exists()
    user = subprocess.check_output(["id", "-un"], text=True).strip()
    if login_shell.endswith("/bash"):
        assert sudo_calls.read_text().splitlines() == [
            f"-n usermod -s {tmp_path / 'zsh'} {user}"
        ]
    else:
        assert not sudo_calls.exists()
    assert "doppler-pc.env" in result.stderr and "0600" in result.stderr
    assert stat.S_IMODE((tmp_path / ".config/fnox").stat().st_mode) == 0o700
    assert not (tmp_path / ".config/fnox/age.txt").exists()
    assert (tmp_path / ".config/mise").resolve() == target
    assert (checkout / "deps-ran").is_file()


@pytest.fixture
def pc_stack_doctor() -> ModuleType:
    path = ROOT / "tasks/py/pc_stack_doctor.py"
    spec = importlib.util.spec_from_file_location("pc_stack_doctor", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_failed_command_reports_its_own_message(pc_stack_doctor: ModuleType) -> None:
    with pytest.raises(ValueError, match=r"exited 3: gha-slot: the cause$"):
        pc_stack_doctor.run("sh", "-c", "echo 'gha-slot: the cause' >&2; exit 3")


def test_guest_lease_age_turns_red_before_a_lease_expires(
    pc_stack_doctor: ModuleType, tmp_path: Path
) -> None:
    """A stalled agents:secrets-write shows up while guest leases still have about 15 minutes left."""
    check = pc_stack_doctor.guest_lease_age
    root = tmp_path / "agent-secrets"
    assert check(root) == "no guest registrations"
    now = 1_000_000.0

    def guest(name: str, age_min: float | None, repo: bool = True) -> None:
        folder = root / name
        folder.mkdir(parents=True)
        if repo:
            (folder / "repo").write_text("ray-manaloto/fixture\n")
        if age_min is not None:
            token = folder / "gh-token"
            token.write_text("fixture")
            os.utime(token, (now - age_min * 60, now - age_min * 60))

    guest("fresh", 10)
    guest(".register.pending", None)  # a pending --register has no lease yet
    guest("unregistered", 90, repo=False)  # no repo file: not a registered guest
    assert check(root, now) == "1 guest lease(s) younger than 45 min"
    guest("edge", 44.9)
    assert check(root, now) == "2 guest lease(s) younger than 45 min"
    guest("stalled", 47)
    guest("never-minted", None)
    with pytest.raises(ValueError) as error:
        check(root, now)
    message = str(error.value)
    assert "stalled (47 min)" in message and "never-minted (no gh-token)" in message
    assert (
        "fresh" not in message
        and "edge" not in message
        and "unregistered" not in message
    )
    assert "fixture" not in message


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root reads a mode-0 directory, so nothing is unreadable"
)
@pytest.mark.parametrize("locked", ["root", "guest"])
def test_guest_lease_age_is_red_when_a_registration_is_unreadable(
    pc_stack_doctor: ModuleType, tmp_path: Path, locked: str
) -> None:
    """An unreadable root or guest folder is a red row, never "no guests", a skipped guest or a traceback."""
    root = tmp_path / "agent-secrets"
    guest = root / "proj-fixture"
    guest.mkdir(parents=True)
    (guest / "repo").write_text("ray-manaloto/fixture\n")
    (guest / "gh-token").write_text("fixture")
    assert (
        pc_stack_doctor.guest_lease_age(root) == "1 guest lease(s) younger than 45 min"
    )
    target = root if locked == "root" else guest
    target.chmod(0)
    try:
        with pytest.raises(ValueError, match="cannot read guest registrations"):
            pc_stack_doctor.guest_lease_age(root)
    finally:
        target.chmod(0o700)


@pytest.mark.parametrize("check", ["status", "plan"])
def test_doctor_rejects_each_missing_bootstrap_resource(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, check: str
) -> None:
    config = tomllib.loads((MISE / "config.pc.toml").read_text())["bootstrap"]
    declared = {("file", name) for name in config["files"]}
    declared.update(
        ("user-service" if spec.get("scope") == "user" else "service", name)
        for name, spec in config["services"].items()
        if spec.get("state") != "absent"  # a removal, not a resource pc must have
    )
    if check == "plan":
        declared.update(("package", name) for name in config["packages"])

    def report_for(resources: set[tuple[str, str]]) -> dict:
        entries = [
            (
                kind,
                {
                    "id": {"kind": kind, "name": str(Path(name).expanduser())},
                    "origin": None if kind == "package" else {"environment": ["pc"]},
                    "action": "noop",
                },
            )
            for kind, name in sorted(resources)
        ]
        if check == "plan":
            return {"resources": [entry for _, entry in entries]}
        return {
            "files": [entry for kind, entry in entries if kind == "file"],
            "services": [entry for kind, entry in entries if kind == "service"],
            "user_services": [
                {"name": name, "action": "noop"}
                for kind, name in resources
                if kind == "user-service"
            ],
        }

    def fake_run(*args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args[2] == check
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(report))

    monkeypatch.setattr(pc_stack_doctor, "run", fake_run)
    report = report_for(declared)
    assert pc_stack_doctor.bootstrap(check) == f"{len(declared)} pc resources match"

    for kind, name in sorted(declared):
        report = report_for(declared - {(kind, name)})
        with pytest.raises(ValueError) as error:
            pc_stack_doctor.bootstrap(check)
        assert str(error.value) == f"missing pc declarations: {kind}:{name}"


@pytest.mark.parametrize("second_state", ["inactive", "activating", "failed"])
def test_doctor_retries_activating_cdi_once(
    pc_stack_doctor: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    second_state: str,
) -> None:
    states = iter(("activating", second_state))
    shown = []
    sleeps = []
    spec = tmp_path / "nvidia.yaml"
    spec.touch()

    def fake_run(*args: str) -> subprocess.CompletedProcess[str]:
        output = ""
        if args[:2] == ("systemctl", "show"):
            state = next(states)
            shown.append(state)
            output = (
                f"LoadState=loaded\nUnitFileState=enabled\nActiveState={state}\n"
                "Result=success\n"
            )
        elif args[0] == "nvidia-ctk":
            output = "nvidia.com/gpu=all\n"
        return subprocess.CompletedProcess(args, 0, stdout=output)

    monkeypatch.setattr(pc_stack_doctor, "run", fake_run)
    monkeypatch.setattr(pc_stack_doctor, "Path", lambda _: spec)
    monkeypatch.setattr(pc_stack_doctor.os.path, "lexists", lambda _: False)
    monkeypatch.setattr(pc_stack_doctor.time, "sleep", sleeps.append)
    if second_state == "failed":
        with pytest.raises(ValueError, match="outside its successful oneshot state"):
            pc_stack_doctor.gpu_cdi()
    else:
        assert "device spec match" in pc_stack_doctor.gpu_cdi()
    assert sleeps == [2]
    assert shown == ["activating", second_state]


def test_omarchy_channel_pin_matches_up_and_doctor() -> None:
    up = (TASKS / "up").read_text()
    doctor = (TASKS / "doctor").read_text()
    assert "omarchy_channel=rc" in up
    assert "[[ $channel == rc ]]" in doctor


def test_workstation_sysctls_match_doctor(pc_stack_doctor: ModuleType) -> None:
    fragment = MISE / "assets/pc/90-dotfiles-dev.conf"
    settings = dict(
        line.split(" = ", 1)
        for line in fragment.read_text().splitlines()
        if line and not line.startswith("#")
    )
    keys = (
        "kernel.perf_event_paranoid",
        "kernel.yama.ptrace_scope",
        "kernel.kptr_restrict",
        "kernel.io_uring_disabled",
        "net.bridge.bridge-nf-call-iptables",
    )
    assert settings == {key: pc_stack_doctor.KERNEL[key] for key in keys}


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("1", None),
        ("0", "bridge-nf-call-iptables is 0, expected 1"),
        (None, "bridge-nf-call-iptables is missing (br_netfilter is not loaded)"),
    ],
)
def test_kernel_watch_names_a_wrong_or_missing_bridge_value(
    pc_stack_doctor: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    value: str | None,
    message: str | None,
) -> None:
    """The stub acts like sysctl: it prints the keys it has and exits 1 when one does not exist."""
    values = pc_stack_doctor.KERNEL | {"net.bridge.bridge-nf-call-iptables": value}
    shown = tmp_path / "values"
    shown.write_text("".join(f"{k} = {v}\n" for k, v in values.items() if v))
    stub = tmp_path / "sysctl"
    stub.write_text(f"#!/bin/sh\ncat '{shown}'\nexit {int(value is None)}\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    if message is None:
        assert "settings match" in pc_stack_doctor.kernel_watch()
    else:
        with pytest.raises(ValueError, match=re.escape(message)):
            pc_stack_doctor.kernel_watch()


@pytest.mark.parametrize(
    ("state", "setting", "readings", "error"),
    [
        ("enabled", "MAX_FREQ=1200000", ["1100000", "1200000"], None),
        (
            "enabled",
            "MAX_FREQ=1199999",
            ["1100000", "1200000"],
            "cpu1.*1200000.*1199999",
        ),
        ("disabled", "MAX_FREQ=1200000", ["1200000"], "cpupower.service"),
        ("enabled-runtime", "MAX_FREQ=1200000", ["1200000"], "cpupower.service"),
        ("enabled", "MAX_FREQ=", ["1200000"], "MAX_FREQ"),
        ("enabled", "MAX_FREQ=1200000\nFREQ=900000", ["900000"], "MAX_FREQ"),
        ("enabled", "MAX_FREQ=1200000", [], "no CPU"),
        ("enabled", "MAX_FREQ=1200000", ["1200000", None], "scaling_max_freq"),
        ("enabled", "MAX_FREQ=1200000", ["unknown"], "scaling_max_freq"),
    ],
)
def test_cpu_limit(
    pc_stack_doctor: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    setting: str,
    readings: list[str | None],
    error: str | None,
) -> None:
    def systemctl(*args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args == ("systemctl", "is-enabled", "cpupower.service")
        return subprocess.CompletedProcess(args, int(state == "disabled"), state + "\n")

    monkeypatch.setattr(pc_stack_doctor, "run", systemctl)
    monkeypatch.setattr(pc_stack_doctor, "MISE_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(pc_stack_doctor, "CPU_ROOT", tmp_path)
    config = tmp_path / "assets/pc/cpupower-service.conf"
    config.parent.mkdir(parents=True)
    config.write_text(setting + "\n")
    for index, reading in enumerate(readings):
        path = tmp_path / f"cpu{index}/cpufreq/scaling_max_freq"
        path.parent.mkdir(parents=True)
        if reading is not None:
            path.write_text(reading + "\n")
    if error is None:
        assert "2 CPUs" in pc_stack_doctor.cpu_limit()
    else:
        with pytest.raises(ValueError, match=error):
            pc_stack_doctor.cpu_limit()


def test_rr_zen_helper_matches_upstream_release() -> None:
    helper = MISE / "assets/pc/rr-5.9.0/zen_workaround.upstream"
    assert hashlib.sha256(helper.read_bytes()).hexdigest() == (
        "99e062372a7aa00237495a6c8b53c1c5ac2badd5bb31ad9aca1a12e13b0c2727"
    )


def test_pc_reviewer_plugins_match_manifest(pc_stack_doctor: ModuleType) -> None:
    """pc runs the doctor from stdin and cannot read the manifest, so its plugin list is inlined."""
    manifest = json.loads((MISE / "assets/reviewer-plugins.json").read_text())["claude"]
    assert not manifest.get("platforms"), "gated plugins need per-host filtering in pc"
    assert list(pc_stack_doctor.REVIEWER_CLAUDE_PLUGINS) == manifest["plugins"]


def test_pc_reviewer_plugins_flags_missing_and_disabled(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugins = pc_stack_doctor.REVIEWER_CLAUDE_PLUGINS
    rows = [{"id": p, "enabled": True, "scope": "user"} for p in plugins]

    def fake_run(*args: str, **_kw: object) -> subprocess.CompletedProcess[str]:
        assert args[1:] == ("plugin", "list", "--json")
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(rows))

    monkeypatch.setattr(pc_stack_doctor, "run", fake_run)
    assert "installed" in pc_stack_doctor.reviewer_plugins()
    rows.pop(0)
    rows[0]["enabled"] = False
    with pytest.raises(ValueError, match="2 claude plugins missing/disabled"):
        pc_stack_doctor.reviewer_plugins()


def test_pc_dead_shims_reports_count_and_first_names(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    shims = tmp_path / "shims"
    shims.mkdir()
    live_bin = tmp_path / "bin"
    live_bin.mkdir()
    for name in ("alive", "gone1", "gone2", "gone3", "gone4", "gone5", "gone6", "mise"):
        (shims / name).touch()
    (live_bin / "alive").touch()
    probed: list[str] = []

    def fake_run(*args: str, **_kw: object) -> subprocess.CompletedProcess[str]:
        if args[1] == "bin-paths":
            return subprocess.CompletedProcess(args, 0, stdout=f"{live_bin}\n")
        probed.append(args[2])
        if (
            args[2] == "gone6"
        ):  # installed but outside the active config, like hub:up's ollama
            msg = "mise ERROR gone6 is a mise bin however it is not currently active."
            return subprocess.CompletedProcess(args, 1, stdout="", stderr=msg)
        return subprocess.CompletedProcess(
            args, 1, stdout="", stderr="mise ERROR no tool"
        )

    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(pc_stack_doctor, "run", fake_run)
    with pytest.raises(ValueError, match="5 of 8 mise shims are dead") as error:
        pc_stack_doctor.dead_shims()
    assert "gone1, gone2, gone3, gone4, gone5;" in str(error.value)
    assert "1 installed but inactive: gone6" in str(error.value)
    assert probed == [f"gone{i}" for i in range(1, 7)]  # live shims are never probed
    for name in probed[:5]:
        (live_bin / name).touch()
    assert pc_stack_doctor.dead_shims() == (
        "no dead mise shims among 8 (1 installed but inactive: gone6)"
    )
    (live_bin / "gone6").touch()
    assert pc_stack_doctor.dead_shims() == "no dead mise shims among 8"


ASSETS = MISE / "assets/pc"


def _conf(tmp_path: Path, baseline: str = "2455", port: str = "8087") -> Path:
    path = tmp_path / "disk-health.conf"
    path.write_text(
        f"# comment\nNVME_MEDIA_ERRORS_BASELINE={baseline}\nSCRUTINY_PORT={port}\n"
    )
    return path


def test_disk_health_baseline_is_config_not_code(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    shipped = ASSETS / "disk-health.conf"
    monkeypatch.setattr(pc_stack_doctor, "DISK_HEALTH_CONF", shipped)
    values = pc_stack_doctor.disk_health_conf()
    assert values["NVME_MEDIA_ERRORS_BASELINE"] >= 0
    assert values["SCRUTINY_PORT"] > 0
    # The doctor honours whatever the conf says, not a value baked into code.
    other = _conf(tmp_path, baseline="7", port="9090")
    monkeypatch.setattr(pc_stack_doctor, "DISK_HEALTH_CONF", other)
    assert pc_stack_doctor.disk_health_conf() == {
        "NVME_MEDIA_ERRORS_BASELINE": 7,
        "SCRUTINY_PORT": 9090,
    }
    for name in (
        "tasks/py/pc_stack_doctor.py",
        "unix/home/.config/mise/assets/pc/hw-watch",
    ):
        assert "2455" not in (ROOT / name).read_text(), name
    monkeypatch.setattr(pc_stack_doctor, "DISK_HEALTH_CONF", tmp_path / "missing")
    with pytest.raises(ValueError, match="cannot read"):
        pc_stack_doctor.disk_health_conf()


@pytest.mark.parametrize("baseline", ["-1", "abc", "", "1_0", " 5", "9" * 19, "٣"])
def test_disk_health_conf_rejects_what_hw_watch_rejects(
    pc_stack_doctor: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    baseline: str,
) -> None:
    conf = _conf(tmp_path, baseline=baseline)
    monkeypatch.setattr(pc_stack_doctor, "DISK_HEALTH_CONF", conf)
    with pytest.raises(ValueError, match="cannot read"):
        pc_stack_doctor.disk_health_conf()
    ok = _conf(tmp_path, baseline="9" * 18)
    monkeypatch.setattr(pc_stack_doctor, "DISK_HEALTH_CONF", ok)
    assert (
        pc_stack_doctor.disk_health_conf()["NVME_MEDIA_ERRORS_BASELINE"] == 10**18 - 1
    )


@pytest.mark.parametrize(
    ("errors", "ok"), [("2455", True), ("100", True), ("2456", False)]
)
def test_doctor_media_errors_against_baseline(
    pc_stack_doctor: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    errors: str,
    ok: bool,
) -> None:
    monkeypatch.setattr(pc_stack_doctor, "DISK_HEALTH_CONF", _conf(tmp_path))

    def fake_run(*args: str, **_kw: object) -> subprocess.CompletedProcess[str]:
        assert args[:3] == ("sudo", "-n", "nvme")
        return subprocess.CompletedProcess(
            args, 0, stdout=json.dumps({"media_errors": int(errors)})
        )

    monkeypatch.setattr(pc_stack_doctor, "run", fake_run)
    if ok:
        assert "baseline 2455" in pc_stack_doctor.nvme_media_errors()
    else:
        with pytest.raises(ValueError, match="2456 exceed the baseline 2455"):
            pc_stack_doctor.nvme_media_errors()


def test_pc_silent_doctor_requires_a_topic_and_recent_success(
    pc_stack_doctor: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stamp = tmp_path / "renewed"
    topic = tmp_path / "topic"
    now = 1_000_000
    check = pc_stack_doctor.pc_silent_renewed
    # Exercise the actual topic check against a fixture, without sudo.
    run = pc_stack_doctor.run

    def local(*args):
        assert args[:2] == ("sudo", "-n") and args[-1] == "/etc/hw-watch/ntfy-topic"
        return run(*args[2:-1], str(topic))

    monkeypatch.setattr(pc_stack_doctor, "run", local)
    monkeypatch.setattr(pc_stack_doctor, "PC_SILENT_RENEWED", stamp)
    stamp.touch()
    os.utime(stamp, (now, now))
    for content in (None, "", " \n"):
        if content is not None:
            topic.write_text(content)
        with pytest.raises(ValueError, match="topic"):
            check(now=now)
    topic.write_text("fake" + "-destination\n")
    assert "renewed" in check(now=now + 3600)
    assert "renewed" in check(now=now + 86400)
    for when in (now + 86401, now - 10):
        with pytest.raises(ValueError, match="renewal"):
            check(now=when)
    stamp.unlink()
    with pytest.raises(ValueError, match="renewal"):
        check(now=now)
    stamp.symlink_to(topic)
    with pytest.raises(ValueError, match="renewal"):
        check(now=topic.stat().st_mtime)


@pytest.mark.parametrize("action", ["renew", "cancel"])
def test_pc_silent_only_records_a_completed_http_200(
    tmp_path: Path, action: str
) -> None:
    stamp, topic, called = (tmp_path / name for name in ("renewed", "topic", "called"))
    fake = tmp_path / "curl"
    fake.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$@" >called\n'
        'cat topic >&2\nprintf "%s" "$CODE"\nexit "$RC"\n'
    )
    fake.chmod(0o755)
    script = (
        (ASSETS / "pc-silent")
        .read_text()
        .replace("/etc/hw-watch/ntfy-topic", str(topic))
        .replace("/var/lib/pc-silent/renewed", str(stamp))
        .replace("/usr/bin/curl", str(fake))
    )
    destination = "fake" + "-destination"

    def invoke(code="200", rc="0"):
        result = subprocess.run(
            ["/bin/sh", "-c", script, "pc-silent", action],
            env={"PATH": f"{tmp_path}:/usr/bin:/bin", "CODE": code, "RC": rc},
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert destination not in result.stdout + result.stderr
        return result.returncode

    for content in (None, "", " \n"):
        if content is not None:
            topic.write_text(content)
        assert invoke() != 0 and not called.exists() and not stamp.exists()
    topic.write_text(destination + "\n")
    assert invoke("307") != 0 and not stamp.exists()
    args = called.read_text().splitlines()
    assert destination not in called.read_text()
    assert ("DELETE" in args) == (action == "cancel")
    assert ("In: 30m" in args) == (action == "renew")
    stamp.touch()
    for code, rc in (("200", "28"), ("429", "0"), ("500", "22"), ("", "0")):
        os.utime(stamp, (1, 1))
        assert invoke(code, rc) != 0 and stamp.stat().st_mtime == 1
    assert invoke() == 0
    assert (stamp.stat().st_mtime > 1) == (action == "renew")


def test_doctor_smartd_and_scrub_timer_must_be_active(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    down: set[str] = set()

    def fake_run(*args: str, **_kw: object) -> subprocess.CompletedProcess[str]:
        if args[-1] in down:
            raise ValueError(f"{' '.join(args[:3])} exited 3")
        return subprocess.CompletedProcess(args, 0, stdout="")

    monkeypatch.setattr(pc_stack_doctor, "run", fake_run)
    assert "smartd" in pc_stack_doctor.smartd()
    assert "scrub" in pc_stack_doctor.scrub_timer()
    down.update({"smartd.service", "btrfs-scrub@-.timer"})
    with pytest.raises(ValueError, match="smartd"):
        pc_stack_doctor.smartd()
    with pytest.raises(ValueError, match="scrub"):
        pc_stack_doctor.scrub_timer()


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b'{"success": true}', None),
        (b'{"success": false}', "not healthy"),
        (b"<html>", "not healthy"),
        (b"[1, 2]", "not healthy"),
        (b"null", "not healthy"),
    ],
)
def test_doctor_scrutiny_must_answer_on_the_tailnet_address(
    pc_stack_doctor: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    body: bytes,
    error: str | None,
) -> None:
    monkeypatch.setattr(pc_stack_doctor, "DISK_HEALTH_CONF", _conf(tmp_path))
    urls: list[str] = []

    class Response:
        status = 200

        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def read(self) -> bytes:
            return body

    def fake_open(url: str, timeout: float) -> Response:
        urls.append(url)
        return Response()

    monkeypatch.setattr(
        pc_stack_doctor,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="100.64.1.2\n"),
    )
    monkeypatch.setattr(pc_stack_doctor, "urlopen", fake_open)
    if error is None:
        assert "100.64.1.2:8087" in pc_stack_doctor.scrutiny()
    else:
        with pytest.raises(ValueError, match=error):
            pc_stack_doctor.scrutiny()
    assert urls == ["http://100.64.1.2:8087/api/health"]

    def refuse(url: str, timeout: float) -> Response:
        raise OSError("refused")

    monkeypatch.setattr(pc_stack_doctor, "urlopen", refuse)
    with pytest.raises(ValueError, match="not answering"):
        pc_stack_doctor.scrutiny()

    def truncated(url: str, timeout: float) -> Response:
        raise http.client.IncompleteRead(b"")

    monkeypatch.setattr(pc_stack_doctor, "urlopen", truncated)
    with pytest.raises(ValueError, match="not answering"):
        pc_stack_doctor.scrutiny()

    monkeypatch.setattr(
        pc_stack_doctor,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="\n"),
    )
    with pytest.raises(ValueError, match="no Tailscale IPv4 address"):
        pc_stack_doctor.scrutiny()


def test_disk_health_declarations() -> None:
    config = tomllib.loads((MISE / "config.pc.toml").read_text())["bootstrap"]
    services = config["services"]
    for name in ("smartd.service", "scrutiny.service", "btrfs-scrub@-.timer"):
        assert services[name] == {"state": "running", "enabled": True}
    unit = (ASSETS / "scrutiny.service").read_text()
    assert "--privileged" not in unit
    assert "0.0.0.0" not in unit
    assert "tailscale ip -4" in unit and "--device /dev/nvme0 " in unit
    assert "--cap-add SYS_RAWIO --cap-add SYS_ADMIN" in unit
    assert "--security-opt no-new-privileges" in unit
    # A missing baseline must warn, not silently skip the media_errors alert.
    # The wording must not contain ERR or CRIT: hw-watch pages urgent on those substrings.
    assert "lacks a numeric media-error baseline" in (ASSETS / "hw-watch").read_text()
    assert re.search(r"scrutiny:v\d+\.\d+\.\d+-omnibus@sha256:[0-9a-f]{64}", unit)
    smartd = [
        line
        for line in (ASSETS / "smartd.conf").read_text().splitlines()
        if line and not line.startswith("#")
    ]
    assert len(smartd) == 1
    for directive in (
        "/dev/nvme0",
        "-d nvme",
        "-H",
        "-f",
        "-l error",
        "-W ",
        "-M exec",
    ):
        assert directive in smartd[0]
    assert (ASSETS / "smartd-notify").stat().st_mode & stat.S_IXUSR


def test_smartd_notify_logs_to_the_journal_and_calls_hw_notify(tmp_path: Path) -> None:
    for name in ("logger", "hw-notify"):
        stub = tmp_path / name
        stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$STUB_LOG"\n')
        stub.chmod(0o755)
    script = (
        (ASSETS / "smartd-notify")
        .read_text()
        .replace("/usr/local/sbin/hw-notify", str(tmp_path / "hw-notify"))
    )
    log = tmp_path / "log"
    result = subprocess.run(
        ["/bin/sh", "-c", script],
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "STUB_LOG": str(log),
            "SMARTD_FAILTYPE": "Health",
            "SMARTD_DEVICE": "/dev/nvme0",
            "SMARTD_MESSAGE": "media errors up",
        },
        check=False,
    )
    assert result.returncode == 0
    lines = log.read_text().splitlines()
    assert any("smartd-notify" in x and "media errors up" in x for x in lines)
    assert any(x.startswith("urgent smartd Health on /dev/nvme0") for x in lines)


@pytest.mark.parametrize(
    ("conf", "warns", "errs"),
    [
        ("NVME_MEDIA_ERRORS_BASELINE=100\n", False, False),
        ("NVME_MEDIA_ERRORS_BASELINE=5\n", False, True),
        ("NVME_MEDIA_ERRORS_BASELINE=abc\n", True, False),
        ("NVME_MEDIA_ERRORS_BASELINE=-1\n", True, False),
        ("NVME_MEDIA_ERRORS_BASELINE=\n", True, False),
        ("SCRUTINY_PORT=8087\n", True, False),
        ("NVME_MEDIA_ERRORS_BASELINE=99999999999999999999\n", True, False),
        ("foo bar (\nNVME_MEDIA_ERRORS_BASELINE=5\n", False, True),
        (None, True, False),
    ],
)
def test_hw_watch_never_fails_open_on_a_bad_baseline(
    tmp_path: Path, conf: str | None, warns: bool, errs: bool
) -> None:
    result = _run_hw_watch(tmp_path, conf, '{"media_errors": 50}')
    assert result.returncode == 0
    assert "integer expression" not in result.stderr
    assert ("lacks a numeric media-error baseline" in result.stdout) is warns
    assert ("media_errors rose" in result.stdout) is errs


@pytest.mark.parametrize("nvme", ["", "{}", '{"media_errors": "x"}', "not json"])
def test_hw_watch_warns_when_media_errors_is_unreadable(
    tmp_path: Path, nvme: str
) -> None:
    result = _run_hw_watch(tmp_path, "NVME_MEDIA_ERRORS_BASELINE=5\n", nvme)
    assert result.returncode == 0
    assert "integer expression" not in result.stderr
    assert "media_errors unreadable" in result.stdout
    assert "media_errors rose" not in result.stdout


def _run_hw_watch(
    tmp_path: Path, conf: str | None, nvme: str
) -> subprocess.CompletedProcess[str]:
    (tmp_path / "nvme-out").write_text(nvme)
    for name, body in (
        ("sensors", "echo '{}'"),
        ("nvme", f"cat {tmp_path / 'nvme-out'}"),
        ("hw-notify", "true"),
    ):
        stub = tmp_path / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)
    script = (
        (ASSETS / "hw-watch")
        .read_text()
        .replace("/usr/local/sbin/hw-notify", str(tmp_path / "hw-notify"))
        .replace("/run/hw-watch", str(tmp_path / "hw-watch"))
    )
    conf_path = tmp_path / "disk-health.conf"
    if conf is not None:
        conf_path.write_text(conf)
    return subprocess.run(
        ["/bin/sh", "-c", script],
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "DISK_HEALTH_CONF": str(conf_path),
            "NVME_MEDIA_ERRORS_BASELINE": "1",  # must not leak past a missing conf
        },
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "text",
    [
        "NVME_MEDIA_ERRORS_BASELINE=5\r\nSCRUTINY_PORT=8087\n",
        " NVME_MEDIA_ERRORS_BASELINE=5\nSCRUTINY_PORT=8087\n",
        "NVME_MEDIA_ERRORS_BASELINE =5\nSCRUTINY_PORT=8087\n",
        "NVME_MEDIA_ERRORS_BASELINE=5\x0b1\nSCRUTINY_PORT=8087\n",
        "NVME_MEDIA_ERRORS_BASELINE=5\nSCRUTINY_PORT=0\n",
        "NVME_MEDIA_ERRORS_BASELINE=5\nSCRUTINY_PORT=70000\n",
        "NVME_MEDIA_ERRORS_BASELINE=5\nSCRUTINY_PORT=abc\n",
        "SCRUTINY_PORT=8087\n",
        "NVME_MEDIA_ERRORS_BASELINE=9\nNVME_MEDIA_ERRORS_BASELINE=\nSCRUTINY_PORT=8087\n",
    ],
)
def test_disk_health_conf_matches_hw_watch_parsing(
    pc_stack_doctor: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    text: str,
) -> None:
    path = tmp_path / "disk-health.conf"
    path.write_bytes(text.encode())
    monkeypatch.setattr(pc_stack_doctor, "DISK_HEALTH_CONF", path)
    with pytest.raises(ValueError, match="cannot read"):
        pc_stack_doctor.disk_health_conf()


def test_disk_health_conf_ignores_junk_lines_and_last_key_wins(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "disk-health.conf"
    path.write_text(
        "junk\n  # note\nNVME_MEDIA_ERRORS_BASELINE=1\n"
        "NVME_MEDIA_ERRORS_BASELINE=7\nSCRUTINY_PORT=9090\n"
    )
    monkeypatch.setattr(pc_stack_doctor, "DISK_HEALTH_CONF", path)
    assert pc_stack_doctor.disk_health_conf() == {
        "NVME_MEDIA_ERRORS_BASELINE": 7,
        "SCRUTINY_PORT": 9090,
    }


def test_doctor_runner_memory_budget_uses_installed_checker(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_run(*args: str, **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(
            args, 0, stdout="32 GiB runner budget fits\n"
        )

    monkeypatch.setattr(pc_stack_doctor, "run", fake_run)
    assert pc_stack_doctor.runner_memory_budget() == "32 GiB runner budget fits"
    assert calls == [("sudo", "-n", "/usr/local/sbin/gha-slot", "budget-check")]


def test_doctor_runner_memory_budget_rejects_empty_checker_report(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        pc_stack_doctor,
        "run",
        lambda *args, **_: subprocess.CompletedProcess(args, 0, stdout="  \n"),
    )
    with pytest.raises(ValueError, match="budget check returned no report"):
        pc_stack_doctor.runner_memory_budget()


BOOT = "0b0f4c1e-boot-a"
BTIME = 1_800_000_000
CLK_TCK = 100


def _iso(epoch: float) -> str:
    import datetime

    when = datetime.datetime.fromtimestamp(epoch, datetime.UTC)
    return when.strftime("%Y-%m-%dT%H:%M:%S.123456789Z")


def _fake_proc(
    root: Path, procs: dict[int, tuple[bytes, int]], boot: str = BOOT
) -> Path:
    """A /proc fixture: pid -> (cmdline, start ticks after boot)."""
    (root / "sys/kernel/random").mkdir(parents=True)
    (root / "sys/kernel/random/boot_id").write_text(boot + "\n")
    (root / "stat").write_text(f"cpu  1 2 3\nbtime {BTIME}\n")
    for pid, (cmdline, start) in procs.items():
        (root / str(pid)).mkdir()
        (root / str(pid) / "cmdline").write_bytes(cmdline)
        # comm may contain spaces and parentheses; field 22 is the 20th after the last ")"
        fields = ["S", *["0"] * 18, str(start), *["0"] * 5]
        (root / str(pid) / "stat").write_text(
            f"{pid} (gha (slot) x) {' '.join(fields)}\n"
        )
    return root


def _slot_cmd(slot: str, verb: str = "once") -> bytes:
    return f"/bin/bash\0/usr/local/sbin/gha-slot\0{verb}\0{slot}\0service\0".encode()


def _container(
    name: str,
    *,
    state: str = "running",
    created: float = BTIME + 100,
    labels: dict[str, str] | None = None,
) -> dict[str, object]:
    return {
        "Name": f"/{name}",
        "State": {"Status": state},
        "Created": _iso(created),
        "Config": {"Labels": labels or {}},
    }


def _owner_labels(slot: str, pid: int, start: int, boot: str = BOOT) -> dict[str, str]:
    return {
        "gha-slot.slot": slot,
        "gha-slot.owner-pid": str(pid),
        "gha-slot.owner-start": str(start),
        "gha-slot.boot-id": boot,
        "gha-slot.round": f"1796-{pid}-77",
    }


def _doctor_fixture(
    pc_stack_doctor: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    containers: list[dict[str, object]],
    procs: dict[int, tuple[bytes, int]],
    boot: str = BOOT,
) -> None:
    monkeypatch.setattr(
        pc_stack_doctor, "PROC", _fake_proc(tmp_path / "proc", procs, boot)
    )
    monkeypatch.setattr(pc_stack_doctor, "CLOCK_TICKS", CLK_TCK)
    calls: list[tuple[str, ...]] = []

    def fake_run(*args: str, **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[:2] == ("docker", "ps"):
            ids = "".join(f"id{i}\n" for i, _ in enumerate(containers))
            return subprocess.CompletedProcess(args, 0, stdout=ids)
        assert args[:2] == ("docker", "inspect"), args
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(containers))

    monkeypatch.setattr(pc_stack_doctor, "run", fake_run)


def test_doctor_runner_orphans_accepts_labelled_containers_of_the_live_owner(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _doctor_fixture(
        pc_stack_doctor,
        monkeypatch,
        tmp_path,
        [
            _container(
                "pc-x86-hft-challenges-20261203201433",
                labels=_owner_labels("hft-challenges", 4242, 1000),
            ),
            _container(
                "pc-x86-hft-challenges-warm-4242",
                labels=_owner_labels("hft-challenges", 4242, 1000),
            ),
        ],
        {4242: (_slot_cmd("hft-challenges"), 1000)},
    )

    assert pc_stack_doctor.runner_orphans() == (
        "2 pc-x86 container(s), all owned by a live gha-slot process"
    )


def test_doctor_runner_orphans_rejects_a_reused_pid_for_a_job_container(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The stale container's owner (start tick 1000) is gone; Linux handed PID 4242 to a later
    # gha-slot round for the same slot (start tick 90000).
    _doctor_fixture(
        pc_stack_doctor,
        monkeypatch,
        tmp_path,
        [
            _container(
                "pc-x86-glaze-20261203154949",
                labels=_owner_labels("glaze", 4242, 1000),
            )
        ],
        {4242: (_slot_cmd("glaze"), 90000)},
    )

    with pytest.raises(ValueError, match=r"pc-x86-glaze-20261203154949 \(running\)"):
        pc_stack_doctor.runner_orphans()


def test_doctor_runner_orphans_rejects_a_warm_container_owned_by_another_slot(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _doctor_fixture(
        pc_stack_doctor,
        monkeypatch,
        tmp_path,
        [
            _container(
                "pc-x86-glaze-warm-4242", labels=_owner_labels("glaze", 4242, 1000)
            ),
            _container("pc-x86-glaze-warm-4243"),
        ],
        {
            4242: (_slot_cmd("hft"), 1000),  # same start, wrong slot
            4243: (_slot_cmd("hft"), 100),  # legacy container, wrong slot
        },
    )

    with pytest.raises(ValueError) as error:
        pc_stack_doctor.runner_orphans()
    assert "pc-x86-glaze-warm-4242" in str(error.value)
    assert "pc-x86-glaze-warm-4243" in str(error.value)


def test_doctor_runner_orphans_rejects_a_container_from_a_previous_boot(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _doctor_fixture(
        pc_stack_doctor,
        monkeypatch,
        tmp_path,
        [
            _container(
                "pc-x86-glaze-20261203154949",
                labels=_owner_labels("glaze", 4242, 1000, boot="previous-boot"),
            )
        ],
        {4242: (_slot_cmd("glaze"), 1000)},
    )

    with pytest.raises(ValueError, match="pc-x86-glaze-20261203154949"):
        pc_stack_doctor.runner_orphans()


def test_doctor_runner_orphans_checks_legacy_containers_by_start_order(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Containers created before the identity labels shipped carry only the round label. Their
    # owner must have started before the container was created; a later process holds a reused PID.
    created = (
        BTIME + 50
    )  # the owner (start tick 1000 = +10 s) predates it; tick 9000 (+90 s) does not
    _doctor_fixture(
        pc_stack_doctor,
        monkeypatch,
        tmp_path,
        [
            _container(
                "pc-x86-glaze-20261203201433",
                created=created,
                labels={"gha-slot.round": "1796-4242-77"},
            ),
            _container(
                "pc-x86-glaze-20261203201434",
                created=created,
                labels={"gha-slot.round": "1796-4243-78"},
            ),
        ],
        {4242: (_slot_cmd("glaze"), 1000), 4243: (_slot_cmd("glaze"), 9000)},
    )

    with pytest.raises(ValueError) as error:
        pc_stack_doctor.runner_orphans()
    message = str(error.value)
    assert "20261203201434" in message
    assert "20261203201433" not in message


def test_doctor_runner_orphans_rejects_a_partial_owner_label_set_as_legacy(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Legacy start-order matching applies only when ALL owner-label keys are absent. A container
    # with just owner-pid (no boot-id or owner-start) would pass the start-order test, so it must
    # be flagged instead of being accepted as legacy.
    _doctor_fixture(
        pc_stack_doctor,
        monkeypatch,
        tmp_path,
        [
            _container(
                "pc-x86-glaze-20261203201433",
                created=BTIME + 50,
                labels={
                    "gha-slot.round": "1796-4242-77",
                    "gha-slot.owner-pid": "4242",
                },
            ),
        ],
        {4242: (_slot_cmd("glaze"), 1000)},
    )

    with pytest.raises(ValueError) as error:
        pc_stack_doctor.runner_orphans()
    assert "20261203201433" in str(error.value)


def test_doctor_runner_orphans_flags_dead_owner_and_exited_containers(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _doctor_fixture(
        pc_stack_doctor,
        monkeypatch,
        tmp_path,
        [
            _container(
                "pc-x86-glaze-20261203154949",
                labels=_owner_labels("glaze", 9999, 1000),
            ),
            _container(
                "pc-x86-hft-20261203154950",
                state="exited",
                labels=_owner_labels("hft", 4242, 1000),
            ),
            _container(
                "pc-x86-glaze-20261203201433",
                labels=_owner_labels("glaze", 4242, 1000),
            ),
        ],
        {4242: (_slot_cmd("glaze"), 1000)},
    )

    with pytest.raises(ValueError) as error:
        pc_stack_doctor.runner_orphans()
    message = str(error.value)
    assert "pc-x86-glaze-20261203154949 (running)" in message
    assert "pc-x86-hft-20261203154950 (exited)" in message
    assert "20261203201433" not in message


def test_doctor_runner_orphans_with_no_containers_passes(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _doctor_fixture(pc_stack_doctor, monkeypatch, tmp_path, [], {})

    assert pc_stack_doctor.runner_orphans().startswith("0 pc-x86 container(s)")


def test_doctor_runner_orphans_tolerates_every_listed_container_vanishing(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A --rm job container can finish between `docker ps` and `docker inspect`: inspect then
    # prints [] and a fresh listing is empty, which is zero containers, not a failure.
    _doctor_fixture(pc_stack_doctor, monkeypatch, tmp_path, [], {})
    listings = iter(["pc-x86-glaze-20261203154949\n", ""])
    monkeypatch.setattr(
        pc_stack_doctor,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 0, stdout=next(listings) if args[1] == "ps" else "[]", stderr=""
        ),
    )

    assert pc_stack_doctor.runner_orphans().startswith("0 pc-x86 container(s)")


def test_doctor_runner_orphans_fails_when_inspect_returns_nothing_for_live_containers(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _doctor_fixture(pc_stack_doctor, monkeypatch, tmp_path, [], {})
    monkeypatch.setattr(
        pc_stack_doctor,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args,
            0,
            stdout="pc-x86-glaze-20261203154949\n" if args[1] == "ps" else "",
            stderr="",
        ),
    )

    with pytest.raises(ValueError, match="inspect returned nothing"):
        pc_stack_doctor.runner_orphans()


def test_doctor_registers_the_runner_orphans_check() -> None:
    source = (
        Path(__file__).resolve().parents[1] / "tasks/py/pc_stack_doctor.py"
    ).read_text()
    assert '("runner-orphans", runner_orphans)' in source


def test_doctor_lists_containers_with_a_format_docker_ps_supports() -> None:
    # `docker ps --format` exposes .Labels as one "k=v,k=v" string, so indexing it fails at
    # runtime ("cannot index slice/array with type string"); the doctor must not do that.
    source = (
        Path(__file__).resolve().parents[1] / "tasks/py/pc_stack_doctor.py"
    ).read_text()
    assert "index .Labels" not in source


def test_doctor_slot_process_alive_requires_a_gha_slot_command_for_the_slot(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        pc_stack_doctor,
        "PROC",
        _fake_proc(
            tmp_path / "proc",
            {
                10: (_slot_cmd("glaze"), 1),
                11: (b"/usr/bin/vim\0notes.txt\0", 1),
            },
        ),
    )

    assert pc_stack_doctor._slot_process_alive("10", "glaze")
    assert not pc_stack_doctor._slot_process_alive("10", "hft")
    assert not pc_stack_doctor._slot_process_alive("11", "glaze")
    assert not pc_stack_doctor._slot_process_alive("12", "glaze")


def _doctor_tree(tmp_path: Path) -> tuple[Path, dict[str, str], Path]:
    """Copy pc:doctor beside a stub payload; ssh fails like it does ON pc (no `pc` host)."""
    tree = tmp_path / "tree/tasks"
    (tree / "pc").mkdir(parents=True)
    (tree / "py").mkdir()
    (tree / "lib").mkdir()
    for name in ("doctor", "up"):
        shutil.copy(TASKS / name, tree / "pc" / name)
    shutil.copy(ROOT / "tasks/lib/pc-host.sh", tree / "lib/pc-host.sh")
    # pc:doctor reads its minimum mise (min_version) from the global config, two levels above tasks/pc.
    config = tmp_path / "tree/unix/home/.config/mise/config.toml"
    config.parent.mkdir(parents=True)
    shutil.copy(ROOT / "unix/home/.config/mise/config.toml", config)
    (tree / "py/pc_stack_doctor.py").write_text('print("LOCAL-PAYLOAD-RAN")\n')
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "ssh-calls"
    ssh = bin_dir / "ssh"
    ssh.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$G24_CALLS"\n'
        'echo "ssh: Could not resolve hostname pc: Name or service not known" >&2\n'
        "exit 255\n"
    )
    ssh.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **{k: v for k, v in os.environ.items() if k != "MISE_ENV"},
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "G24_CALLS": str(calls),
        "HOME": str(home),
    }
    return tree / "pc/doctor", env, calls


def test_doctor_runs_locally_on_the_pc_host(tmp_path: Path) -> None:
    doctor, env, calls = _doctor_tree(tmp_path)
    result = subprocess.run(
        [doctor], env={**env, "MISE_ENV": "linux,pc"}, text=True, capture_output=True
    )
    assert not calls.exists(), calls.read_text()
    assert "Could not resolve" not in result.stderr
    assert "LOCAL-PAYLOAD-RAN" in result.stdout


@pytest.mark.parametrize("mise_env", [None, "container", "linux", "mac,pcx"])
def test_doctor_uses_ssh_off_the_pc_host(tmp_path: Path, mise_env: str | None) -> None:
    doctor, env, calls = _doctor_tree(tmp_path)
    if mise_env is not None:
        env["MISE_ENV"] = mise_env
    subprocess.run([doctor], env=env, text=True, capture_output=True, check=False)
    lines = calls.read_text().splitlines()
    assert lines == [
        "-o BatchMode=yes -- pc /usr/bin/python3 -I -B -",
        "-o BatchMode=yes -- pc /bin/bash -euo pipefail",
    ]


def _pc_run(tmp_path: Path, mise_env: str, host: str, *argv: str, stdin: str = ""):
    env = {
        **os.environ,
        "MISE_ENV": mise_env,
        "MISE_DATA_DIR": "/leak",
        "HOME": str(tmp_path),
    }
    script = f'. "{ROOT}/tasks/lib/pc-host.sh"; pc_run "{host}" "$@"'
    return subprocess.run(
        ["bash", "-c", script, "x", *argv],
        env=env,
        input=stdin,
        text=True,
        capture_output=True,
        check=False,
    )


def test_pc_run_local_keeps_stdin_cwd_exit_code_and_scrubs_mise_env(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    result = _pc_run(
        tmp_path,
        "linux,pc",
        "pc",
        "/bin/sh",
        "-c",
        'cat; pwd; echo "leak=${MISE_DATA_DIR-unset}"; exit 3',
        stdin="piped\n",
    )
    assert result.returncode == 3
    assert result.stdout.splitlines() == ["piped", str(home), "leak=unset"]


def test_pc_run_local_payload_still_knows_it_is_on_pc(tmp_path: Path) -> None:
    # The nightly update's verification starts `mise run pc:doctor` from inside such a payload; with
    # MISE_ENV scrubbed it dialled the alias `pc`, which does not resolve on pc itself.
    result = _pc_run(
        tmp_path,
        "linux,pc",
        "pc",
        "/bin/bash",
        "-c",
        f'. "{ROOT}/tasks/lib/pc-host.sh"; pc_on_host && echo on-pc',
    )
    assert result.stdout == "on-pc\n"


def test_pc_run_uses_ssh_for_a_non_default_host_even_on_pc(tmp_path: Path) -> None:
    ssh = tmp_path / "ssh"
    ssh.write_text('#!/bin/sh\necho "ssh $*"\n')
    ssh.chmod(0o755)
    env_path = f"{tmp_path}:{os.environ['PATH']}"
    script = f'. "{ROOT}/tasks/lib/pc-host.sh"; pc_run other true'
    result = subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "PATH": env_path, "MISE_ENV": "linux,pc"},
        text=True,
        capture_output=True,
        check=True,
    )
    assert result.stdout == "ssh -o BatchMode=yes -- other true\n"


def _timer_fixture(
    pc_stack_doctor: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    failed: set[str],
    lease_age_s: int,
    missing: frozenset[str] = frozenset(),
    never_fired: frozenset[str] = frozenset(),
    running: frozenset[str] = frozenset(),
    next_elapse: dict[str, tuple[str, str]] | None = None,
) -> list[tuple[str, ...]]:
    """Real declared units and writer script, a state dir with two guests, and a faked systemctl."""
    mise = tmp_path / "mise"
    (mise / "tasks/agents").mkdir(parents=True)
    src = ROOT / "unix/home/.config/mise"
    shutil.copy(src / "config.pc.toml", mise / "config.pc.toml")
    shutil.copy(src / "tasks/agents/secrets-write", mise / "tasks/agents/secrets-write")
    state = tmp_path / "state"
    for guest in ("proj-a", "proj-b"):
        (state / guest).mkdir(parents=True)
        (state / guest / "repo").write_text("ray-manaloto/x\n")
        token = state / guest / "gh-token"
        token.write_text("t")
        stamp = time.time() - lease_age_s
        os.utime(token, (stamp, stamp))
    monkeypatch.setattr(pc_stack_doctor, "MISE_CONFIG_DIR", mise)
    monkeypatch.setattr(pc_stack_doctor, "AGENT_SECRETS_STATE", state)
    calls: list[tuple[str, ...]] = []

    def fake_run(*args: str, **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        unit = args[3]
        if unit in missing:
            body = "LoadState=not-found\nResult=success\nActiveState=inactive\nLastTriggerUSec=n/a\n"
        elif unit.endswith(".timer"):
            trigger = "n/a" if unit in never_fired else "Sun 2026-12-06 12:14:38 CST"
            sub = "running" if unit in running else "waiting"
            default_elapse = (
                ("", "infinity")
                if unit in never_fired
                else (f"@{int(time.time()) + 3600}", "0")
            )
            real, mono = (next_elapse or {}).get(unit, default_elapse)
            body = (
                f"LoadState=loaded\nActiveState=active\nSubState={sub}\nLastTriggerUSec={trigger}\n"
                f"NextElapseUSecRealtime={real}\nNextElapseUSecMonotonic={mono}\n"
                "ActiveEnterTimestampMonotonic=1\n"
            )
        else:
            result = "exit-code" if unit in failed else "success"
            active = "activating" if unit in running else "inactive"
            body = f"LoadState=loaded\nActiveState={active}\nResult={result}\n"
        return subprocess.CompletedProcess(args, 0, body, "")

    monkeypatch.setattr(pc_stack_doctor, "run", fake_run)
    return calls


def test_timer_health_replays_the_lease_outage(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """2026-12-06: agents-secrets failed 18 runs in a row and every guest lease aged to 3h; nothing flagged it."""
    _timer_fixture(
        pc_stack_doctor,
        monkeypatch,
        tmp_path,
        failed={"dev.mise.agents-secrets.service"},
        lease_age_s=3 * 3600,
    )
    with pytest.raises(ValueError) as error:
        pc_stack_doctor.timer_health()
    text = str(error.value)
    assert "dev.mise.agents-secrets.service last run failed" in text
    assert "proj-a: lease is 180 min old (limit 60" in text
    assert "proj-b: lease is 180 min old" in text


def test_timer_health_passes_when_clean_and_follows_the_declaration(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _timer_fixture(
        pc_stack_doctor, monkeypatch, tmp_path, failed=set(), lease_age_s=25 * 60
    )
    message = pc_stack_doctor.timer_health()
    declared = {
        name[: -len("-timer")]
        for name in tomllib.loads(
            (pc_stack_doctor.MISE_CONFIG_DIR / "config.pc.toml").read_text()
        )["bootstrap"]["linux"]["systemd"]["units"]
        if name.endswith("-timer")
    }
    assert len(declared) >= 4  # the declared set grows; the check follows it
    assert f"{len(declared)} declared timers" in message and "2 guest leases" in message
    shown = {c[3] for c in calls if c[3].endswith(".service")}
    assert {f"dev.mise.{n}.service" for n in declared} <= shown
    # a later declaration is checked without touching the doctor: the list comes from config.pc.toml
    cfg = pc_stack_doctor.MISE_CONFIG_DIR / "config.pc.toml"
    cfg.write_text(
        cfg.read_text()
        + '\n[bootstrap.linux.systemd.units.extra-timer]\nunit = "extra"\non_unit_active_sec = "1h"\n'
    )
    calls.clear()
    pc_stack_doctor.timer_health()
    assert "dev.mise.extra.service" in {c[3] for c in calls}


def test_timer_health_fails_closed_on_never_run_missing_and_malformed(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # a not-found service reports Result=success; a never-fired timer reports no trigger: both must be red
    _timer_fixture(
        pc_stack_doctor,
        monkeypatch,
        tmp_path,
        failed=set(),
        lease_age_s=60,
        missing=frozenset({"dev.mise.host-reclaim.service"}),
        never_fired=frozenset({"dev.mise.drive-offload-timer.timer"}),
    )
    monkeypatch.setattr(pc_stack_doctor.time, "clock_gettime", lambda _: 10_000.0)
    with pytest.raises(ValueError) as error:
        pc_stack_doctor.timer_health()
    text = str(error.value)
    assert "dev.mise.host-reclaim.service is not loaded" in text
    assert "dev.mise.drive-offload-timer.timer has been active" in text
    assert "never fired" in text
    # inside the grace window after boot a never-fired timer is not red
    monkeypatch.setattr(pc_stack_doctor.time, "clock_gettime", lambda _: 100.0)
    with pytest.raises(ValueError) as error:
        pc_stack_doctor.timer_health()
    assert "never fired" not in str(error.value)


def test_timer_health_never_fired_is_fine_while_its_next_elapse_is_ahead(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """2026-12-06: pc rebooted; pc-update-window (02:00) had not fired yet and the doctor went red."""
    window = "dev.mise.drive-offload-timer.timer"
    ahead = f"@{int(time.time()) + 11 * 3600}"
    behind = f"@{int(time.time()) - 3 * 3600}"

    def check(next_elapse: dict[str, tuple[str, str]]) -> str:
        _timer_fixture(
            pc_stack_doctor,
            monkeypatch,
            tmp_path / str(len(list(tmp_path.iterdir()))),
            failed=set(),
            lease_age_s=60,
            never_fired=frozenset({window}),
            next_elapse=next_elapse,
        )
        monkeypatch.setattr(pc_stack_doctor.time, "clock_gettime", lambda _: 10_000.0)
        return pc_stack_doctor.timer_health()

    assert "declared timers ran clean" in check(
        {window: (ahead, "0")}
    )  # calendar timer
    assert "declared timers ran clean" in check(
        {window: ("", "3h 5min 2.5s")}
    )  # monotonic, ahead of 10000 s
    for unscheduled in ({window: ("", "infinity")}, {window: ("", "0")}, {}):
        with pytest.raises(ValueError, match="has nothing scheduled"):
            check(unscheduled)
    with pytest.raises(ValueError, match="is overdue"):
        check({window: (behind, "0")})
    with pytest.raises(ValueError, match="is overdue"):
        check({window: ("", "1min")})  # elapse 9940 s before now (monotonic 10000)


def test_timer_next_elapse_parses_systemd_values(pc_stack_doctor: ModuleType) -> None:
    f = pc_stack_doctor.timer_next_elapse
    assert f({"NextElapseUSecRealtime": "@2000"}, 1000.0, 0.0) == 1000.0
    assert f(
        {"NextElapseUSecMonotonic": "1d 28min 37.086995s"}, 0.0, 0.0
    ) == pytest.approx(86400 + 28 * 60 + 37.086995)
    assert f({"NextElapseUSecMonotonic": "1w 3d"}, 0.0, 0.0) == pytest.approx(
        10 * 86400.0
    )
    assert f({"NextElapseUSecMonotonic": "1month 2w"}, 0.0, 0.0) == pytest.approx(
        2629800.0 + 2 * 604800.0
    )
    assert f({"NextElapseUSecMonotonic": "1y 1month"}, 0.0, 0.0) == pytest.approx(
        31557600.0 + 2629800.0
    )
    assert f({"NextElapseUSecMonotonic": "269.106ms"}, 0.0, 0.0) == pytest.approx(
        0.269106
    )
    assert (
        f(
            {"NextElapseUSecRealtime": "@2000", "NextElapseUSecMonotonic": "50s"},
            1000.0,
            0.0,
        )
        == 50.0
    )
    for junk in ("", "0", "infinity", "soon", "5 parsecs"):
        assert f({"NextElapseUSecMonotonic": junk}, 0.0, 0.0) is None


def test_timer_health_flags_an_unreadable_manager_and_bad_declarations(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _timer_fixture(pc_stack_doctor, monkeypatch, tmp_path, failed=set(), lease_age_s=60)

    def broken(*args: str, **_: object) -> subprocess.CompletedProcess[str]:
        raise ValueError("systemctl --user show exited 1")

    monkeypatch.setattr(pc_stack_doctor, "run", broken)
    with pytest.raises(ValueError, match="exited 1"):
        pc_stack_doctor.timer_health()
    cfg = pc_stack_doctor.MISE_CONFIG_DIR / "config.pc.toml"
    cfg.write_text(
        '[bootstrap.linux.systemd.units.oops-timer]\non_unit_active_sec = "1h"\n'
    )
    with pytest.raises(ValueError, match="oops-timer has no `unit`"):
        pc_stack_doctor.timer_health()
    cfg.write_text(
        '[bootstrap.linux.systemd.units.oops-timer]\nunit = "   "\non_unit_active_sec = "1h"\n'
    )
    with pytest.raises(ValueError, match="oops-timer has no `unit`"):
        pc_stack_doctor.timer_health()
    cfg.write_text('bootstrap = "oops"\n')
    with pytest.raises(ValueError, match="`bootstrap` is not a table"):
        pc_stack_doctor.timer_health()
    cfg.write_text("")
    with pytest.raises(ValueError, match="declares no systemd user timers"):
        pc_stack_doctor.timer_health()


def test_timer_health_ignores_pending_and_symlinks_and_flags_missing_token(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _timer_fixture(pc_stack_doctor, monkeypatch, tmp_path, failed=set(), lease_age_s=60)
    state = pc_stack_doctor.AGENT_SECRETS_STATE
    pending = state / ".register.pending"
    pending.mkdir()
    (pending / "repo").write_text("ray-manaloto/x\n")
    (state / "link-guest").symlink_to(state / "proj-a")
    message = pc_stack_doctor.timer_health()
    assert "2 guest leases are within 60 min" in message

    (state / "proj-a" / "gh-token").unlink()
    with pytest.raises(ValueError, match="proj-a: no gh-token lease"):
        pc_stack_doctor.timer_health()

    monkeypatch.setattr(
        pc_stack_doctor, "AGENT_SECRETS_STATE", tmp_path / "no-such-state"
    )
    assert "0 guest leases are within 60 min" in pc_stack_doctor.timer_health()


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root reads a mode-0 directory, so nothing is unreadable"
)
@pytest.mark.parametrize("locked", ["root", "guest"])
def test_timer_health_flags_unreadable_registration_dirs(
    pc_stack_doctor: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    locked: str,
) -> None:
    _timer_fixture(pc_stack_doctor, monkeypatch, tmp_path, failed=set(), lease_age_s=60)
    state = pc_stack_doctor.AGENT_SECRETS_STATE
    target = state if locked == "root" else state / "proj-a"
    target.chmod(0)
    try:
        with pytest.raises(
            ValueError,
            match=(
                "cannot read guest registrations"
                if locked == "root"
                else "proj-a: cannot read guest registration"
            ),
        ):
            pc_stack_doctor.timer_health()
    finally:
        target.chmod(0o700)


def test_timer_health_checks_next_elapse_after_prior_trigger(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """OpenAI F1 + Stage 1 R4: check next elapse after prior triggers, skip absent/one-shot/running, keep timer problems."""
    recurring = "dev.mise.drive-offload-timer.timer"
    service = "dev.mise.drive-offload.service"
    behind = f"@{int(time.time()) - 3 * 3600}"

    def run_case(
        *,
        next_elapse: dict[str, tuple[str, str]] | None = None,
        running: frozenset[str] = frozenset(),
        never_fired: frozenset[str] = frozenset(),
        extra_toml: str = "",
        drop_writer: bool = False,
    ) -> str:
        case_dir = tmp_path / str(len(list(tmp_path.iterdir())))
        _timer_fixture(
            pc_stack_doctor,
            monkeypatch,
            case_dir,
            failed=set(),
            lease_age_s=60,
            never_fired=never_fired,
            running=running,
            next_elapse=next_elapse,
        )
        if extra_toml:
            cfg = pc_stack_doctor.MISE_CONFIG_DIR / "config.pc.toml"
            cfg.write_text(cfg.read_text() + extra_toml)
        if drop_writer:
            (pc_stack_doctor.MISE_CONFIG_DIR / "tasks/agents/secrets-write").unlink()
        monkeypatch.setattr(pc_stack_doctor.time, "clock_gettime", lambda _: 10_000.0)
        return pc_stack_doctor.timer_health()

    # 1. Recurring timer with prior successful trigger + overdue next elapse -> red
    with pytest.raises(ValueError, match="next elapse is overdue"):
        run_case(next_elapse={recurring: (behind, "0")})

    # 2. Recurring timer with prior successful trigger + no next elapse -> red
    for unscheduled in (("", "infinity"), ("", "0")):
        with pytest.raises(ValueError, match="has nothing scheduled"):
            run_case(next_elapse={recurring: unscheduled})

    # 3. Recurring timer with prior trigger + no next elapse while timer or service is running -> green
    assert "declared timers ran clean" in run_case(
        next_elapse={recurring: ("", "infinity")},
        running=frozenset({recurring}),
    )
    assert "declared timers ran clean" in run_case(
        next_elapse={recurring: ("", "infinity")},
        running=frozenset({service}),
    )

    # 4. One-shot timer (on_boot_sec only): passes after firing, fails if never fired past grace
    oneshot_toml = '\n[bootstrap.linux.systemd.units.boot-once-timer]\nunit = "boot-once"\non_boot_sec = "30s"\n'
    oneshot = "dev.mise.boot-once-timer.timer"
    assert "declared timers ran clean" in run_case(
        extra_toml=oneshot_toml,
        next_elapse={oneshot: ("", "infinity")},
    )
    with pytest.raises(ValueError, match=f"{oneshot} has been active"):
        run_case(
            extra_toml=oneshot_toml,
            never_fired=frozenset({oneshot}),
            next_elapse={oneshot: ("", "infinity")},
        )

    # 5. state = "absent" timer skipped, and missing secrets-write still preserves timer problems
    absent_toml = '\n[bootstrap.linux.systemd.units.retired-timer]\nstate = "absent"\nunit = "retired"\n'
    baseline = run_case()
    assert run_case(extra_toml=absent_toml) == baseline
    with pytest.raises(ValueError) as error:
        run_case(next_elapse={recurring: (behind, "0")}, drop_writer=True)
    message = str(error.value)
    assert "next elapse is overdue" in message
    assert "cannot read secrets-write" in message


def test_doctor_rejects_cdi_proc_params_hook(
    pc_stack_doctor: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spec = tmp_path / "nvidia.yaml"
    spec.write_text(
        "hooks:\n  - args:\n      - nvidia-cdi-hook\n      - disable-device-node-modification\n",
        encoding="utf-8",
    )

    def fake_run(*args: str) -> subprocess.CompletedProcess[str]:
        output = ""
        if args[:2] == ("systemctl", "show"):
            output = "LoadState=loaded\nUnitFileState=enabled\nActiveState=inactive\nResult=success\n"
        elif args[0] == "nvidia-ctk":
            output = "nvidia.com/gpu=all\n"
        return subprocess.CompletedProcess(args, 0, stdout=output)

    monkeypatch.setattr(pc_stack_doctor, "run", fake_run)
    monkeypatch.setattr(pc_stack_doctor, "Path", lambda _: spec)
    monkeypatch.setattr(pc_stack_doctor.os.path, "lexists", lambda _: False)

    with pytest.raises(ValueError, match="disable-device-node-modification"):
        pc_stack_doctor.gpu_cdi()

    spec.write_text(
        "# disable-device-node-modification is skipped\nhooks:\n  - args:\n      - nvidia-cdi-hook\n      - update-ldcache\n",
        encoding="utf-8",
    )
    assert "device spec match" in pc_stack_doctor.gpu_cdi()


def _v2_probe_script(v2_body: str) -> str:
    return (
        "#!/usr/bin/env bash\n"
        "set -uo pipefail\n"
        'only="${2:-}"\n'
        'want() { [ "${only}" = "$1" ] || [ "${2:-}" = "$1" ]; }\n'
        'while [ $# -gt 0 ]; do case "$1" in --only) only="$2"; shift 2 ;; *) shift ;; esac; done\n'
        "fail=0\n"
        'res() { [ "$2" = "FAIL" ] && fail=1; printf "%s %s %s\\n" "$1" "$2" "$3"; }\n'
        f"{v2_body}\n"
        "exit $fail\n"
    )


def _write_cdi_userns_repo(tmp_path: Path) -> Path:
    mise_dir = tmp_path / "unix/home/.config/mise"
    (mise_dir / "assets/pc").mkdir(parents=True)
    (tmp_path / "tasks/py").mkdir(parents=True)
    (tmp_path / "docker/ubuntu/cpp-cert").mkdir(parents=True)
    (mise_dir / "config.pc.toml").write_text(
        '[bootstrap.directories."/etc/nvidia-container-toolkit"]\n'
        'os = "linux"\n\n'
        '[bootstrap.files."/etc/nvidia-container-toolkit/nvidia-cdi-refresh.env"]\n'
        'os = "linux"\n'
        'source = "assets/pc/nvidia-cdi-refresh.env"\n',
        encoding="utf-8",
    )
    (mise_dir / "assets/pc/nvidia-cdi-refresh.env").write_text(
        "NVIDIA_CTK_CDI_GENERATE_DISABLED_HOOKS=chmod,disable-device-node-modification\n",
        encoding="utf-8",
    )
    (tmp_path / "tasks/py/pc_stack_doctor.py").write_text(
        'PC_BOOTSTRAP_REQUIRED = {"file:/etc/nvidia-container-toolkit/nvidia-cdi-refresh.env"}\n'
        "def gpu_cdi():\n"
        '    text = open("/run/cdi/nvidia.yaml", encoding="utf-8").read()\n'
        '    if "disable-device-node-modification" in text:\n'
        '        raise ValueError("bad hook")\n'
        '    return "ok"\n'
        "def main():\n"
        '    checks = (("gpu-cdi", gpu_cdi),)\n'
        "    return 0\n",
        encoding="utf-8",
    )
    (tmp_path / "docker/ubuntu/cpp-cert/ubuntu-probes.sh").write_text(
        _v2_probe_script(
            "if want V2; then\n"
            '  if uid="$(timeout 10 unshare --user --map-root-user --pid --fork --mount-proc id -u 2>&1)" && [ "$uid" = "0" ]; then\n'
            '    res V2 PASS "ok"\n'
            "  else\n"
            '    res V2 FAIL "failed"\n'
            "  fi\n"
            "fi"
        ),
        encoding="utf-8",
    )
    return tmp_path


# altitude-ok: imports doctor_checks._unshare_argv_has_mount_proc to unit-test option parsing logic
def test_unshare_argv_has_mount_proc() -> None:
    path = ROOT / "tasks/py/doctor_checks.py"
    spec = importlib.util.spec_from_file_location("doctor_checks", path)
    assert spec is not None and spec.loader is not None
    doctor_checks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(doctor_checks)

    fn = doctor_checks._unshare_argv_has_mount_proc
    assert fn(
        ["--user", "--map-root-user", "--pid", "--fork", "--mount-proc", "id", "-u"]
    )
    assert fn(["-Urpf", "--mount-proc=/proc", "id", "-u"])
    assert fn(
        [
            "--propagation",
            "slave",
            "-S",
            "0",
            "-l",
            "/bin/sh",
            "--owner",
            "0:0",
            "--whitelist-env",
            "PATH",
            "--user",
            "--pid",
            "--fork",
            "--mount-proc",
            "id",
        ]
    )
    assert not fn(["-l", "--mount-proc", "-Urpf", "id"])
    assert not fn(["-Ur", "echo", "--mount-proc"])
    assert not fn(["--user", "--pid", "--fork", "--", "--mount-proc", "id"])
    assert not fn(["--user", "--pid", "--mount-proc", "id"])


def test_check_pc_cdi_userns_proc_branches(tmp_path: Path) -> None:
    path = ROOT / "tasks/py/doctor_checks.py"
    spec = importlib.util.spec_from_file_location("doctor_checks", path)
    assert spec is not None and spec.loader is not None
    doctor_checks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(doctor_checks)

    repo = _write_cdi_userns_repo(tmp_path)
    assert doctor_checks.check_pc_cdi_userns_proc(repo) == []

    # Missing disabled hook in nvidia-cdi-refresh.env must fail.
    env_file = repo / "unix/home/.config/mise/assets/pc/nvidia-cdi-refresh.env"
    env_file.write_text(
        "# comment only\nNVIDIA_CTK_CDI_GENERATE_DISABLED_HOOKS=chmod\n",
        encoding="utf-8",
    )
    errs = doctor_checks.check_pc_cdi_userns_proc(repo)
    assert any("nvidia-cdi-refresh.env" in e for e in errs)

    env_file.write_text(
        "NVIDIA_CTK_CDI_GENERATE_DISABLED_HOOKS=disable-device-node-modification\n",
        encoding="utf-8",
    )
    probes = repo / "docker/ubuntu/cpp-cert/ubuntu-probes.sh"

    # OpenAI F1: `echo unshare --mount-proc` alongside `unshare -Ur` must fail.
    probes.write_text(
        _v2_probe_script(
            "if want V2; then\n"
            "  echo unshare --user --map-root-user --pid --fork --mount-proc\n"
            '  if uid="$(timeout 10 unshare -Ur id -u 2>&1)" && [ "$uid" = "0" ]; then\n'
            '    res V2 PASS "ok"\n'
            "  else\n"
            '    res V2 FAIL "failed"\n'
            "  fi\n"
            "fi"
        ),
        encoding="utf-8",
    )
    errs = doctor_checks.check_pc_cdi_userns_proc(repo)
    assert any("--mount-proc" in e for e in errs)

    # Positional `--mount-proc` after child command must fail.
    probes.write_text(
        _v2_probe_script(
            "if want V2; then\n"
            "  unshare -Urpf echo --mount-proc && res V2 PASS ok || res V2 FAIL fail\n"
            "fi"
        ),
        encoding="utf-8",
    )
    errs = doctor_checks.check_pc_cdi_userns_proc(repo)
    assert any("--mount-proc" in e for e in errs)

    # Swallowing a failing unshare exit 0 must fail.
    probes.write_text(
        _v2_probe_script(
            "if want V2; then\n"
            "  unshare --user --map-root-user --pid --fork --mount-proc id -u >/dev/null 2>&1 || true\n"
            '  res V2 PASS "swallowed"\n'
            "fi"
        ),
        encoding="utf-8",
    )
    errs = doctor_checks.check_pc_cdi_userns_proc(repo)
    assert any("non-zero" in e for e in errs)

    probes.write_text(
        _v2_probe_script(
            "if want V2; then\n"
            '  if uid="$(timeout 10 unshare --user --map-root-user --pid --fork --mount-proc id -u 2>&1)"; then\n'
            '    res V2 PASS "ok"\n'
            "  else\n"
            '    res V2 FAIL "failed"\n'
            "  fi\n"
            "fi"
        ),
        encoding="utf-8",
    )
    assert doctor_checks.check_pc_cdi_userns_proc(repo) == []

    pc_doc = repo / "tasks/py/pc_stack_doctor.py"
    pc_doc.write_text(
        'PC_BOOTSTRAP_REQUIRED = {"file:/etc/nvidia-container-toolkit/nvidia-cdi-refresh.env"}\n'
        "def gpu_cdi():\n"
        "    if False:\n"
        '        raise ValueError("unrelated raise")\n'
        '    if "disable-device-node-modification" in "/run/cdi/nvidia.yaml":\n'
        "        return 'warn only'\n"
        '    return "ok"\n'
        "def main():\n"
        '    checks = (("gpu-cdi", gpu_cdi),)\n'
        "    return 0\n",
        encoding="utf-8",
    )
    errs = doctor_checks.check_pc_cdi_userns_proc(repo)
    assert any("gpu_cdi" in e for e in errs)

    pc_doc.write_text(
        'PC_BOOTSTRAP_REQUIRED = {"file:/etc/nvidia-container-toolkit/nvidia-cdi-refresh.env"}\n'
        "def gpu_cdi():\n"
        '    if "disable-device-node-modification" in "/run/cdi/nvidia.yaml":\n'
        '        raise ValueError("bad")\n'
        '    return "ok"\n'
        "def main():\n"
        "    return 0\n",
        encoding="utf-8",
    )
    errs = doctor_checks.check_pc_cdi_userns_proc(repo)
    assert any("gpu_cdi" in e for e in errs)

    pc_doc.write_text(
        'PC_BOOTSTRAP_REQUIRED = {"file:/etc/nvidia-container-toolkit/nvidia-cdi-refresh.env"}\n'
        "def gpu_cdi():\n"
        '    if "disable-device-node-modification" in "/run/cdi/nvidia.yaml":\n'
        '        raise ValueError("bad")\n'
        "def main():\n"
        '    checks = (("gpu-cdi", gpu_cdi),)\n'
        "    return 0\n",
        encoding="utf-8",
    )
    (repo / "unix/home/.config/mise/config.pc.toml").write_text(
        '[bootstrap.directories."/etc/nvidia-container-toolkit"]\n'
        'os = "linux"\n\n'
        '[bootstrap.files."/etc/nvidia-container-toolkit/nvidia-cdi-refresh.env"]\n'
        'os = "linux"\n'
        'state = "absent"\n'
        'source = "assets/pc/nvidia-cdi-refresh.env"\n',
        encoding="utf-8",
    )
    errs = doctor_checks.check_pc_cdi_userns_proc(repo)
    assert any(
        "/etc/nvidia-container-toolkit/nvidia-cdi-refresh.env" in e for e in errs
    )
