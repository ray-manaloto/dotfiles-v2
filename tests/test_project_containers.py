"""Project guests (D39): container:up --project naming and mounts, and the guest gh token wrapper."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from test_container_up_preflight import (
    CONTAINER_UP,
    REPO_ROOT,
    _harness,
    _records,
    _write_executable,
)

GH_WRAPPER = REPO_ROOT / "unix/home/.config/agent-secrets/bin/gh"
CONTAINER_DOWN = REPO_ROOT / "tasks/container/down"
# Split so secret scanners never see a token-shaped literal.
FAKE_TOKEN = "ghs" + "_" + "not-a-real-one"


def _run_up(env: dict[str, str], **usage: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash", str(CONTAINER_UP)],
        cwd=REPO_ROOT,
        env={**env, **{f"usage_{k}": v for k, v in usage.items()}},
        text=True,
        capture_output=True,
        check=False,
    )


def _with_ssh_log(env: dict[str, str], tmp_path: Path) -> Path:
    ssh_log = tmp_path / "ssh.log"
    tools = Path(env["PATH"].split(":", 1)[0])
    _write_executable(
        tools / "ssh",
        """#!/bin/sh
printf '%s\\n' "$*" >>"$SSH_LOG"
case "$*" in
  *agents:register*) printf '%s' "$KEYS" ;;
  *'printf "%s" "$HOME"'*) printf '/tmp/pc-home' ;;
  *'--get dotfiles-v2.project'*) printf '%s\\n' "${CHECKOUT_OWNER:-<new>}" ;;
esac
exit 0
""",
    )
    env["SSH_LOG"] = str(ssh_log)
    return ssh_log


def _with_volume_stub(env: dict[str, str], volume_label: str = "") -> None:
    """Answer `volume inspect` / `volume create` ahead of the shared docker stub.

    With no label every project volume is absent and gets created; with a label every
    one already exists and carries it.
    """
    tools = Path(env["PATH"].split(":", 1)[0])
    (tools / "docker").rename(tools / "docker-harness")
    _write_executable(
        tools / "docker",
        """#!/bin/sh
case "$*" in
  *'volume inspect'*)
    for vol; do :; done
    if [ -n "${VOL_LABEL:-}" ]; then label="$VOL_LABEL"
    elif label="$(sed -n "s|^$vol ||p" "$VOL_CREATED" 2>/dev/null)" && [ -n "$label" ]; then :
    else exit 1; fi
    case "$*" in *--format*) printf '%s\\n' "$label" ;; esac
    exit 0 ;;
  *'volume create'*)
    printf '%s\\t%s\\n' "${DOCKER_HOST:-desktop}" "$*" >>"$DOCKER_LOG"
    for vol; do :; done
    printf '%s %s\\n' "$vol" "${4#io.dotfiles-v2.project=}" >>"$VOL_CREATED"
    exit 0 ;;
esac
exec "${0%/*}/docker-harness" "$@"
""",
    )
    env["VOL_LABEL"] = volume_label
    env["VOL_CREATED"] = str(tools / "volumes-created")


def test_project_guest_gets_its_own_name_volumes_registration_and_tag(
    tmp_path: Path,
) -> None:
    env, log = _harness(tmp_path)
    ssh_log = _with_ssh_log(env, tmp_path)
    _with_volume_stub(env)
    result = _run_up(env, target="pc", project="ray-manaloto/Cpp-Core")

    # The docker stub stops at `run -d`, before any state changes.
    assert result.returncode != 0
    pc = [args for host, args in _records(log) if host == "ssh://pc"]
    build = next(args for args in pc if "buildx build" in args)
    launch = next(args for args in pc if "run -d" in args)
    name = "proj-cpp-core"
    assert "-t dotfiles-v2:proj-cpp-core " in build
    assert f"--name {name} " in launch
    assert f"--hostname {name}-pc " in launch
    assert "-e container=docker" in launch
    assert "--privileged" not in launch
    assert f"-v {name}-project:/project" in launch
    # One spelling everywhere: the lease is gh-cpp-core, so the slug is lowercased.
    assert "--label io.dotfiles-v2.project=ray-manaloto/cpp-core" in launch
    created = [args for args in pc if "volume create" in args]
    for vol in (
        "workspace",
        "build",
        "board",
        "claude",
        "codex",
        "opencode",
        "zcode",
        "tailscale",
        "project",
    ):
        assert (
            f"volume create --label io.dotfiles-v2.project=ray-manaloto/cpp-core {name}-{vol}"
            in created
        )
    # Volumes and ownership are settled before the image build.
    assert pc.index(created[-1]) < pc.index(build)
    for vol, dst in (
        ("claude", "/home/dev/.claude"),
        ("codex", "/home/dev/.codex"),
        ("tailscale", "/home/dev/.local/state/tailscale"),
        ("build", "/build"),
    ):
        assert f"-v {name}-{vol}:{dst}" in launch
    # The guest's dotfiles-v2 checkout is its own volume, filled by a throwaway container, never a
    # host checkout the guest could write.
    assert f"-v {name}-workspace:/workspace" in launch
    assert "/tmp/pc-home/dev/containers" not in launch
    helpers = [
        args
        for args in pc
        if f"-v {name}-workspace:/workspace" in args and "run --rm" in args
    ]
    assert any(a.rstrip().endswith("/bin/bash -euo pipefail -c") for a in helpers)
    assert any("-u 0 -e PATH=/usr/sbin:/usr/bin:/sbin:/bin" in a for a in helpers)
    assert "dotfiles-v2-" not in launch.replace("dotfiles-v2:", "")
    ssh_calls = ssh_log.read_text(encoding="utf-8")
    assert f"agents:register '{name}' 'ray-manaloto/cpp-core'" in ssh_calls
    assert "dotfiles-v2.project" not in ssh_calls
    assert "mkdir '.local/state/dotfiles-v2/project-locks/proj-cpp-core'" in ssh_calls
    assert "dotfiles-v2/.git" not in ssh_calls
    state = Path(env["XDG_STATE_HOME"]) / "dotfiles-v2/inventory"
    assert (state / f"buildx-{name}.metadata.json").is_file()
    assert not (state / "buildx-pc.metadata.json").exists()


def test_default_run_is_still_the_dotfiles_v2_container(tmp_path: Path) -> None:
    env, log = _harness(tmp_path)
    ssh_log = _with_ssh_log(env, tmp_path)
    result = _run_up(env, target="pc")

    assert result.returncode != 0
    pc = [args for host, args in _records(log) if host == "ssh://pc"]
    build = next(args for args in pc if "buildx build" in args)
    launch = next(args for args in pc if "run -d" in args)
    assert "-t dotfiles-v2:dev " in build
    assert "--name dotfiles-v2 " in launch
    assert "/project" not in launch
    assert "io.dotfiles-v2.project" not in launch
    assert (
        "agents:register 'dotfiles-v2' 'ray-manaloto/dotfiles-v2'"
        in ssh_log.read_text(encoding="utf-8")
    )
    # No project lock (or its EXIT trap, which would clobber --target all's shared cleanup).
    assert "project-locks" not in ssh_log.read_text(encoding="utf-8")
    state = Path(env["XDG_STATE_HOME"]) / "dotfiles-v2/inventory"
    assert (state / "buildx-pc.metadata.json").is_file()


@pytest.mark.parametrize(
    ("usage", "message"),
    [
        ({"target": "mac", "project": "ray-manaloto/r"}, "pc only"),
        ({"target": "all", "project": "ray-manaloto/r"}, "pc only"),
        ({"target": "pc", "project": "not-a-slug"}, "must be ray-manaloto/<repo>"),
        (
            {"target": "pc", "project": "ray-manaloto/r;x"},
            "must be ray-manaloto/<repo>",
        ),
        # The lease would mint a token for ray-manaloto/cpp-core: other owners are refused.
        (
            {"target": "pc", "project": "someone-else/cpp-core"},
            "must be ray-manaloto/<repo>",
        ),
        # foo_bar and foo.bar would share proj-foo-bar with foo-bar.
        (
            {"target": "pc", "project": "ray-manaloto/foo_bar"},
            "must be ray-manaloto/<repo>",
        ),
        (
            {"target": "pc", "project": "ray-manaloto/foo.bar"},
            "must be ray-manaloto/<repo>",
        ),
        ({"target": "pc", "project": "ray-manaloto/" + "x" * 60}, "too long"),
        (
            {"target": "pc", "project": "ray-manaloto/dotfiles-v2"},
            "is the dotfiles-v2 container",
        ),
    ],
)
def test_project_flag_is_validated_before_any_build(
    tmp_path: Path, usage: dict[str, str], message: str
) -> None:
    env, log = _harness(tmp_path)
    result = _run_up(env, **usage)
    assert result.returncode == 1
    assert message in result.stderr
    assert not log.exists() or not log.read_text(encoding="utf-8")


def test_container_down_refuses_without_yes_and_never_targets_dotfiles_v2(
    tmp_path: Path,
) -> None:
    base = {**os.environ, "PATH": f"{tmp_path}:{os.defpath}"}
    _write_executable(
        tmp_path / "docker", "#!/bin/sh\necho docker-called >&2\nexit 9\n"
    )
    _write_executable(
        tmp_path / "ssh",
        '#!/bin/sh\ncase "$*" in *project-locks*) exit 0 ;; esac\necho ssh-called >&2\nexit 9\n',
    )
    no_yes = subprocess.run(
        ["/bin/bash", str(CONTAINER_DOWN)],
        env={**base, "usage_project": "ray-manaloto/r"},
        text=True,
        capture_output=True,
        check=False,
    )
    assert no_yes.returncode == 1
    assert "pass --yes" in no_yes.stderr
    assert "called" not in no_yes.stderr
    bad = subprocess.run(
        ["/bin/bash", str(CONTAINER_DOWN)],
        env={**base, "usage_project": "../x", "usage_yes": "true"},
        text=True,
        capture_output=True,
        check=False,
    )
    assert bad.returncode == 1
    assert "called" not in bad.stderr


def test_container_down_refuses_an_unlabelled_or_foreign_container(
    tmp_path: Path,
) -> None:
    for label, expect in (
        ("", "has no io.dotfiles-v2.project label"),
        ("ray-manaloto/other", "belongs to ray-manaloto/other"),
    ):
        _write_executable(
            tmp_path / "docker",
            f"""#!/bin/sh
case "$*" in
  *'container ls'*) printf 'abc123\\n' ;;
  *'container inspect --format'*) printf '%s\\n' '{label or "<no value>"}' ;;
  *) echo docker-mutated >&2; exit 9 ;;
esac
""",
        )
        _write_executable(
            tmp_path / "ssh",
            '#!/bin/sh\ncase "$*" in *project-locks*) exit 0 ;; esac\necho ssh-called >&2\nexit 9\n',
        )
        res = subprocess.run(
            ["/bin/bash", str(CONTAINER_DOWN)],
            env={
                **os.environ,
                "PATH": f"{tmp_path}:{os.defpath}",
                "usage_project": "ray-manaloto/r",
                "usage_yes": "true",
            },
            text=True,
            capture_output=True,
            check=False,
        )
        assert res.returncode == 1
        assert expect in res.stderr
        assert "mutated" not in res.stderr
        assert "ssh-called" not in res.stderr


def _wrapper_env(tmp_path: Path, secrets: Path | None) -> tuple[dict[str, str], Path]:
    real = tmp_path / "real"
    real.mkdir()
    out = tmp_path / "seen"
    _write_executable(
        real / "gh",
        f"""#!/bin/sh
{{ printf 'token=%s\\n' "${{GH_TOKEN:-<unset>}}"; printf 'github=%s\\n' "${{GITHUB_TOKEN:-<unset>}}"; printf 'argv=%s\\n' "$*"; }} >"{out}"
""",
    )
    _write_executable(
        real / "mise",
        f'''#!/bin/sh
[ "$*" = "-C $HOME which --tool github-cli gh" ] || exit 1
printf '%s\\n' "{real}/gh"
''',
    )
    wrapper_dir = tmp_path / "wrap"
    wrapper_dir.mkdir()
    (wrapper_dir / "gh").write_bytes(GH_WRAPPER.read_bytes())
    (wrapper_dir / "gh").chmod(0o755)
    env = {
        "PATH": f"{wrapper_dir}:{wrapper_dir}/.:{real}:{os.defpath}",
        "HOME": str(tmp_path),
        "GITHUB_TOKEN": "stale" + "-value",
    }
    if secrets is not None:
        env["AGENT_SECRETS_DIR"] = str(secrets)
    return env, out


def _seen(out: Path) -> dict[str, str]:
    return dict(
        line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines()
    )


def test_gh_wrapper_reads_the_token_file_at_each_call(tmp_path: Path) -> None:
    secrets = tmp_path / "agent-secrets"
    secrets.mkdir()
    (secrets / "gh-token").write_text(FAKE_TOKEN, encoding="utf-8")
    env, out = _wrapper_env(tmp_path, secrets)

    subprocess.run(["gh", "api", "user"], env=env, check=True)
    seen = _seen(out)
    assert seen["token"] == FAKE_TOKEN
    assert seen["github"] == "<unset>"
    assert seen["argv"] == "api user"
    assert FAKE_TOKEN not in seen["argv"]

    # The host rotates the file; the next call uses the new token, not a cached one.
    (secrets / "gh-token").write_text(FAKE_TOKEN + "-rotated", encoding="utf-8")
    subprocess.run(["gh", "auth", "git-credential", "get"], env=env, check=True)
    assert _seen(out)["token"] == FAKE_TOKEN + "-rotated"


@pytest.mark.skipif(
    Path("/run/agent-secrets/gh-token").exists(),
    reason="inside a guest the real token folder is found",
)
def test_gh_wrapper_without_a_token_file_is_plain_gh(tmp_path: Path) -> None:
    env, out = _wrapper_env(tmp_path, tmp_path / "missing")
    subprocess.run(["gh", "--version"], env=env, check=True)
    seen = _seen(out)
    assert seen["token"] == "<unset>"
    assert seen["github"] == "stale-value"
    assert seen["argv"] == "--version"


@pytest.mark.parametrize("has_token", [False, True])
def test_gh_wrapper_before_managed_cli_install(tmp_path: Path, has_token: bool) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    if has_token:
        (secrets / "gh-token").write_text(FAKE_TOKEN)
    elif any(
        (p / "gh-token").exists()
        for p in (
            Path("/run/agent-secrets"),
            Path("/Volumes/My Shared Files/agent-secrets"),
        )
    ):
        pytest.skip("the guest has an actual token mount")
    env, out = _wrapper_env(tmp_path, secrets)
    mise = tmp_path / "real/mise"
    _write_executable(mise, "#!/bin/sh\nexit 1\n")
    dispatch = tmp_path / ".local/share/mise/command-wrappers/bin"
    dispatch.mkdir(parents=True)
    (dispatch / "gh").symlink_to(mise)
    first = tmp_path / "first"
    first.mkdir()
    (first / "gh").write_text("unavailable: no executable permission\n")
    env["PATH"] = (
        f"{tmp_path}/wrap:{tmp_path}/wrap/.:{dispatch}:{first}:{tmp_path}/real"
    )
    res = subprocess.run(["gh", "--version"], env=env, timeout=5, check=False)
    if has_token:
        assert res.returncode == 127
        assert not out.exists()
    else:
        assert res.returncode == 0
        assert _seen(out) == {
            "token": "<unset>",
            "github": "stale-value",
            "argv": "--version",
        }


@pytest.mark.parametrize("content", ["", "\n"])
def test_gh_wrapper_rejects_empty_mounted_token(tmp_path: Path, content: str) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "gh-token").write_text(content)
    env, out = _wrapper_env(tmp_path, secrets)
    res = subprocess.run(["gh", "--version"], env=env, capture_output=True, check=False)
    assert res.returncode == 1
    assert b"mounted gh-token" in res.stderr
    assert not out.exists()


def test_gh_wrapper_fails_cleanly_when_no_real_gh(tmp_path: Path) -> None:
    wrapper_dir = tmp_path / "wrap"
    wrapper_dir.mkdir()
    (wrapper_dir / "gh").write_bytes(GH_WRAPPER.read_bytes())
    (wrapper_dir / "gh").chmod(0o755)
    res = subprocess.run(
        [str(wrapper_dir / "gh"), "--version"],
        env={"PATH": f"{wrapper_dir}:/nonexistent", "HOME": str(tmp_path)},
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert res.returncode == 127
    assert "no gh found" in res.stderr


def test_container_down_aborts_when_docker_cannot_answer(tmp_path: Path) -> None:
    """A Docker error is not "no container": nothing is unregistered or deleted."""
    _write_executable(
        tmp_path / "docker",
        "#!/bin/sh\necho 'Cannot connect to the Docker daemon' >&2\nexit 1\n",
    )
    _write_executable(
        tmp_path / "ssh",
        '#!/bin/sh\ncase "$*" in *project-locks*) exit 0 ;; esac\necho ssh-called >&2\nexit 9\n',
    )
    res = subprocess.run(
        ["/bin/bash", str(CONTAINER_DOWN)],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.defpath}",
            "usage_project": "ray-manaloto/r",
            "usage_yes": "true",
            "usage_volumes": "true",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 1
    assert "nothing changed" in res.stderr
    assert "ssh-called" not in res.stderr


def test_env_sh_moves_the_wrapper_ahead_of_shims_again(tmp_path: Path) -> None:
    """A nested VM shell re-runs vm-env.sh, which puts the shims first; env.sh must win again."""
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "gh-token").write_text(FAKE_TOKEN, encoding="utf-8")
    wrapper = tmp_path / ".config/agent-secrets/bin"
    wrapper.mkdir(parents=True)
    (wrapper / "gh").write_bytes(GH_WRAPPER.read_bytes())
    (wrapper / "gh").chmod(0o755)
    env_sh = REPO_ROOT / "unix/home/.config/agent-secrets/env.sh"
    # env.sh scans fixed folders; point the first one at the fixture by rewriting a copy.
    text = env_sh.read_text(encoding="utf-8").replace(
        "for _as_dir in /run/agent-secrets",
        f"for _as_dir in {secrets} /run/agent-secrets",
        1,
    )
    copy = tmp_path / "env.sh"
    copy.write_text(text, encoding="utf-8")
    shims = "/opt/mise/shims"
    res = subprocess.run(
        ["/bin/sh", "-c", f'. "{copy}"; printf %s "$PATH"'],
        env={
            "HOME": str(tmp_path),
            "PATH": f"{shims}:{wrapper}:/usr/bin:/bin:{wrapper}",
        },
        text=True,
        capture_output=True,
        check=True,
    )
    parts = res.stdout.split(":")
    assert parts[0] == str(wrapper)
    assert parts.count(str(wrapper)) == 1
    assert parts[1:] == [shims, "/usr/bin", "/bin"]


def test_project_up_never_touches_a_foreign_container_or_volume(tmp_path: Path) -> None:
    # A same-named container whose label cannot be confirmed: nothing is built, removed or registered.
    env, log = _harness(tmp_path)
    ssh_log = _with_ssh_log(env, tmp_path)
    _with_volume_stub(env)
    res = _run_up(
        {**env, "SIMULATE_EXISTING": "true"},
        target="pc",
        project="ray-manaloto/cpp-core",
    )
    assert res.returncode != 0
    assert "could not inspect proj-cpp-core" in res.stderr
    records = [args for _, args in _records(log)]
    assert not any(
        "buildx build" in a or a.startswith("rm ") or "run -d" in a for a in records
    )
    assert "agents:register" not in ssh_log.read_text(encoding="utf-8")

    # A same-named volume labelled for another project: refused before the build.
    (tmp_path / "v").mkdir()
    env, log = _harness(tmp_path / "v")
    _with_ssh_log(env, tmp_path / "v")
    _with_volume_stub(env, volume_label="ray-manaloto/other")
    res = _run_up(env, target="pc", project="ray-manaloto/cpp-core")
    assert res.returncode != 0
    assert "volume proj-cpp-core-workspace is not labelled" in res.stderr
    assert not any("buildx build" in args for _, args in _records(log))


def test_container_down_volumes_removes_only_labelled_ones_and_reports_the_rest(
    tmp_path: Path,
) -> None:
    rm_log = tmp_path / "rm.log"
    _write_executable(
        tmp_path / "docker",
        f"""#!/bin/sh
case "$*" in
  *'container ls'*) exit 0 ;;
  *'volume ls --quiet --filter label='*) printf 'proj-r-claude\\nproj-r-project\\nproj-r-x-build\\n' ;;
  *'volume ls --quiet --filter name='*) printf 'proj-r-claude\\nproj-r-project\\nproj-r-build\\nproj-r-x-build\\n' ;;
  *'volume rm'*) printf '%s\\n' "$*" >>"{rm_log}" ;;
  *) echo "unexpected docker $*" >&2; exit 9 ;;
esac
""",
    )
    _write_executable(
        tmp_path / "ssh",
        "#!/bin/sh\ncase \"$*\" in *agents:register*) exit 0 ;; *) printf '<absent>\\n' ;; esac\n",
    )
    res = subprocess.run(
        ["/bin/bash", str(CONTAINER_DOWN)],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.defpath}",
            "usage_project": "ray-manaloto/r",
            "usage_yes": "true",
            "usage_volumes": "true",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    removed = rm_log.read_text(encoding="utf-8").split()
    assert "proj-r-claude" in removed
    assert "proj-r-project" in removed
    # Unlabelled proj-r-build stays and makes the run fail; proj-r-x-build is another guest's.
    assert "proj-r-build" not in removed
    assert "proj-r-x-build" not in removed
    assert res.returncode == 1
    assert "volume proj-r-build is not labelled" in res.stderr
    assert "teardown of proj-r is incomplete" in res.stderr


def test_project_up_waits_for_no_one_when_the_project_lock_is_held(
    tmp_path: Path,
) -> None:
    env, log = _harness(tmp_path)
    ssh_log = _with_ssh_log(env, tmp_path)
    _with_volume_stub(env)
    tools = Path(env["PATH"].split(":", 1)[0])
    ssh = (tools / "ssh").read_text(encoding="utf-8")
    (tools / "ssh").write_text(
        ssh.replace(
            'case "$*" in\n', 'case "$*" in\n  *project-locks*) exit 1 ;;\n', 1
        ),
        encoding="utf-8",
    )
    res = _run_up(env, target="pc", project="ray-manaloto/cpp-core")
    assert res.returncode != 0
    assert "holds ~/.local/state/dotfiles-v2/project-locks/proj-cpp-core" in res.stderr
    assert "agents:register" not in ssh_log.read_text(encoding="utf-8")
    records = [args for _, args in _records(log)] if log.exists() else []
    assert not any("buildx build" in a or "volume create" in a for a in records)


def test_container_down_keeps_a_registration_for_another_repository(
    tmp_path: Path,
) -> None:
    ssh_log = tmp_path / "ssh.log"
    _write_executable(tmp_path / "docker", "#!/bin/sh\nexit 0\n")
    _write_executable(
        tmp_path / "ssh",
        f"""#!/bin/sh
printf '%s\\n' "$*" >>"{ssh_log}"
case "$*" in *agent-secrets/proj-r/repo*) printf 'ray-manaloto/other\\n' ;; esac
""",
    )
    res = subprocess.run(
        ["/bin/bash", str(CONTAINER_DOWN)],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.defpath}",
            "usage_project": "ray-manaloto/r",
            "usage_yes": "true",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 1
    assert "registration left in place" in res.stderr
    assert "--unregister" not in ssh_log.read_text(encoding="utf-8")


def test_every_root_exec_in_container_up_uses_a_system_path() -> None:
    """Root must never resolve binaries through the image PATH, whose first folders dev can write."""
    import re

    root_user = re.compile(r"(?:\s-u\s*(?:0|root)\b|--user[= ](?:0|root)\b)")
    tasks = CONTAINER_UP.parent
    lines = [
        (path.name, line)
        for path in sorted(tasks.iterdir())
        if path.is_file()
        for line in path.read_text(encoding="utf-8").splitlines()
        if root_user.search(line)
    ]
    assert lines
    for name, line in lines:
        assert "-u 0 -e PATH=/usr/sbin:/usr/bin:/sbin:/bin " in line, (name, line)


@pytest.mark.parametrize("start_ok", [True, False])
def test_a_failed_project_recreate_restarts_the_stopped_old_guest(
    tmp_path: Path, start_ok: bool
) -> None:
    """Between the stop for the workspace check and the removal, any exit restarts the old guest."""
    from test_container_up_preflight import _function_source

    calls = tmp_path / "calls"
    _write_executable(
        tmp_path / "docker",
        """#!/bin/sh
printf '%s\\n' "$*" >>"$CALLS"
[ "$START_OK" = 1 ]
""",
    )
    script = "\n".join(
        [
            "set -euo pipefail",
            'name=proj-cpp-core; host=pc; export PATH="$TOOLS:$PATH"',
            _function_source("restart_stopped_guest"),
            'stopped_guest_id=""',
            "trap restart_stopped_guest EXIT",
            # A refusal or error after the stop: the function returns 1 and the run exits.
            "stopped_guest_id=old-id; f() { return 1; }; f || exit 1",
        ]
    )
    proc = subprocess.run(
        ["/bin/bash", "-c", script],
        env={
            **os.environ,
            "TOOLS": str(tmp_path),
            "CALLS": str(calls),
            "START_OK": "1" if start_ok else "0",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 1
    assert calls.read_text(encoding="utf-8").splitlines() == ["start old-id"]
    if not start_ok:
        assert "start it with: docker start old-id" in proc.stderr

    # The wiring: the project trap restarts it, the ID is recorded before `docker stop`, and it is
    # cleared only once the old guest has been removed.
    up = CONTAINER_UP.read_text(encoding="utf-8")
    assert "trap 'restart_stopped_guest; release_project_lock;" in up
    assert up.index('stopped_guest_id="${old_id}"') < up.index(
        'docker stop "${old_id}"'
    )
    removal = up.index('remove_container_for_recreate "${existing_snapshot}"')
    assert up.index('stopped_guest_id=""', removal) == up.index("\n", removal) + 3
