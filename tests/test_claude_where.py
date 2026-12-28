"""claude-where: the location line the where-line Claude Code mod draws under the statusline."""

import json
import os
import resource
import shutil
import statistics
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "unix/home/.local/bin/claude-where"

# Fake values only: this repository is public.
TS_STATUS = {
    "Self": {"HostName": "dotfiles-v2-mac", "TailscaleIPs": ["100.64.0.10", "fd7a::1"]},
    "MagicDNSSuffix": "tailnet-example.ts.net",
    "CurrentTailnet": {"Name": "someone" + "@example.invalid"},
}


def _fake_tailscale(tmp: Path, status: dict = TS_STATUS) -> tuple[Path, Path]:
    """A tailscale stand-in that counts its calls."""
    calls = tmp / "ts-calls"
    status_file = tmp / "ts-status.json"
    status_file.write_text(json.dumps(status))
    script = tmp / "tailscale"
    script.write_text(
        "#!/bin/sh\n"
        f"echo x >> '{calls}'\n"
        f"[ \"$1\" = status ] && exec cat '{status_file}'\n"
        '[ "$1" = ip ] && { echo 100.64.0.10; exit 0; }\n'
        "exit 1\n"
    )
    script.chmod(0o755)
    return script, calls


def _run(home: Path, cwd: Path, **env: str) -> dict:
    base = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_STATE_HOME": str(home / ".local/state"),
    }
    out = subprocess.run(
        [str(HELPER)],  # direct: exercises the shebang and executable bit
        cwd=cwd,
        env={**base, **env},
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return json.loads(out.stdout)


@pytest.mark.skipif(not shutil.which("jq"), reason="tailscale fields need jq")
def test_container_role_tailnet_and_cache(tmp_path: Path) -> None:
    ts, calls = _fake_tailscale(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    env = {"CLAUDE_WHERE_TAILSCALE": str(ts), "container": "docker"}
    got = _run(home, tmp_path, **env)
    assert got["role"] == "ctr-mac" and got["kind"] == "ctr"
    assert got["node"] == "dotfiles-v2-mac"
    assert got["ip"] == "100.64.0.10"
    assert got["tailnet"] == "tailnet-example.ts.net"
    assert "example.invalid" not in json.dumps(got)  # never the tailnet login
    assert got["style"] == "powerline"
    # Second call within the TTL reads the cache: tailscale ran once.
    _run(home, tmp_path, **env)
    assert calls.read_text().count("x") == 1
    # TTL 0 refreshes.
    _run(home, tmp_path, CLAUDE_WHERE_TS_TTL="0", **env)
    assert calls.read_text().count("x") == 2


@pytest.mark.skipif(not shutil.which("jq"), reason="tailscale fields need jq")
@pytest.mark.parametrize(
    ("host", "role"),
    [
        ("dotfiles-v2-pc", "ctr-pc"),
        ("proj-cpp-core-pc", "proj-cpp-core"),
        ("odd", "ctr"),
    ],
)
def test_container_roles(tmp_path: Path, host: str, role: str) -> None:
    status = {**TS_STATUS, "Self": {"HostName": host, "TailscaleIPs": ["100.64.0.11"]}}
    ts, _ = _fake_tailscale(tmp_path, status)
    home = tmp_path / "home"
    home.mkdir()
    got = _run(home, tmp_path, CLAUDE_WHERE_TAILSCALE=str(ts), container="docker")
    assert got["role"] == role


def test_vm_marker_flat_style_and_missing_tailscale(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".config/dotfiles-v2").mkdir(parents=True)
    (home / ".config/dotfiles-v2/vm-env.sh").write_text("")
    got = _run(
        home,
        tmp_path,
        CLAUDE_WHERE_TAILSCALE=str(tmp_path / "absent"),
        CLAUDE_WHERE_STYLE="flat",
    )
    assert got["role"] == "vm" and got["kind"] == "vm"
    assert got["style"] == "flat"
    assert got["node"] == "" and got["ip"] == ""


def test_worktree_and_plan_id_from_mise_local(tmp_path: Path) -> None:
    if not shutil.which("git"):
        pytest.skip("needs git")
    main = tmp_path / "main"
    main.mkdir()
    git = [
        "git",
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "-c",
        "commit.gpgSign=false",
    ]
    subprocess.run([*git, "init", "-q", "-b", "main", str(main)], check=True)
    subprocess.run(
        [*git, "-C", str(main), "commit", "-q", "--allow-empty", "-m", "i"], check=True
    )
    wt = tmp_path / "repo-demo"
    subprocess.run(
        [*git, "-C", str(main), "worktree", "add", "-q", "-b", "wt/demo", str(wt)],
        check=True,
    )
    (wt / "mise.local.toml").write_text('[env]\nPLAN_ID = "2026-01-01-demo"\n')
    home = tmp_path / "home"
    home.mkdir()
    got = _run(home, wt, CLAUDE_WHERE_TAILSCALE=str(tmp_path / "absent"))
    assert got["worktree"] == "repo-demo"
    assert got["path"] == str(wt.resolve())
    assert got["plan"] == "2026-01-01-demo"
    # The main checkout is not a linked worktree; PLAN_ID from the env wins.
    got = _run(
        home, main, CLAUDE_WHERE_TAILSCALE=str(tmp_path / "absent"), PLAN_ID="p-env"
    )
    assert got["worktree"] == "" and got["plan"] == "p-env"
    assert got["path"] == str(main.resolve())


def test_values_are_sanitized(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    got = _run(
        home,
        tmp_path,
        CLAUDE_WHERE_TAILSCALE=str(tmp_path / "absent"),
        PLAN_ID='bad"\\id\x1b[31m',
    )
    assert got["plan"] == "badid31m"


def _children_cpu() -> float:
    used = resource.getrusage(resource.RUSAGE_CHILDREN)
    return used.ru_utime + used.ru_stime


@pytest.mark.skipif(not shutil.which("jq"), reason="tailscale fields need jq")
def test_cached_run_cpu_budget(tmp_path: Path) -> None:
    """It runs on the mod's 30 s timer, never per render; keep a warm run cheap anyway.

    CPU time, because wall time measures the host's load (#1189): at load 110 on 24 CPUs a warm run took
    391 to 1102 ms, but 259 to 280 ms of CPU.
    """
    ts, _ = _fake_tailscale(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    env = {"CLAUDE_WHERE_TAILSCALE": str(ts)}
    _run(home, tmp_path, **env)
    timings = []
    for _ in range(5):
        start = _children_cpu()
        _run(home, tmp_path, **env)
        timings.append((_children_cpu() - start) * 1000)
    median = statistics.median(timings)
    assert median < 500, (
        f"warm claude-where median {median:.0f}ms CPU >= 500ms ({timings})"
    )


def test_without_jq_the_ip_stays_in_its_field(tmp_path: Path) -> None:
    """No jq: only `tailscale ip -4`; the empty node must not swallow the IP (US delimiter)."""
    ts, _ = _fake_tailscale(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    got = _run(home, tmp_path, CLAUDE_WHERE_TAILSCALE=str(ts), CLAUDE_WHERE_JQ="none")
    assert got["node"] == "" and got["ip"] == "100.64.0.10" and got["tailnet"] == ""


@pytest.mark.skipif(not shutil.which("jq"), reason="tailscale fields need jq")
def test_empty_middle_field_does_not_shift(tmp_path: Path) -> None:
    """A logged-out node has a HostName and no IP: the suffix stays in `tailnet`."""
    status = {**TS_STATUS, "Self": {"HostName": "dotfiles-v2-mac", "TailscaleIPs": []}}
    ts, _ = _fake_tailscale(tmp_path, status)
    home = tmp_path / "home"
    home.mkdir()
    got = _run(home, tmp_path, CLAUDE_WHERE_TAILSCALE=str(ts))
    assert got["node"] == "dotfiles-v2-mac"
    assert got["ip"] == ""
    assert got["tailnet"] == "tailnet-example.ts.net"


@pytest.mark.skipif(not shutil.which("jq"), reason="tailscale fields need jq")
def test_failed_lookup_keeps_the_last_good_answer(tmp_path: Path) -> None:
    ts, _ = _fake_tailscale(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    env = {"CLAUDE_WHERE_TAILSCALE": str(ts), "container": "docker"}
    assert _run(home, tmp_path, **env)["role"] == "ctr-mac"
    (tmp_path / "ts-status.json").unlink()  # the stand-in now fails every call
    cache = home / ".cache/claude-where/tailscale.us"
    old = time.time() - 61  # past one 60 s TTL, well inside ten
    os.utime(cache, (old, old))
    got = _run(home, tmp_path, CLAUDE_WHERE_TS_TTL="60", **env)
    assert got["node"] == "dotfiles-v2-mac" and got["role"] == "ctr-mac"
    # Untouched, so the next call retries rather than trusting the stale answer.
    assert cache.stat().st_mtime < time.time() - 30


@pytest.mark.skipif(not shutil.which("jq"), reason="tailscale fields need jq")
def test_failed_lookups_drop_a_stale_answer_after_ten_ttls(tmp_path: Path) -> None:
    ts, _ = _fake_tailscale(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    env = {"CLAUDE_WHERE_TAILSCALE": str(ts), "container": "docker"}
    _run(home, tmp_path, CLAUDE_WHERE_TS_TTL="60", **env)
    (tmp_path / "ts-status.json").unlink()
    cache = home / ".cache/claude-where/tailscale.us"
    old = time.time() - 60 * 11
    os.utime(cache, (old, old))
    got = _run(home, tmp_path, CLAUDE_WHERE_TS_TTL="60", **env)
    assert got["node"] == "" and got["ip"] == "" and got["role"] == "ctr"


def test_missing_tailscale_drops_an_expired_cache(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cache = home / ".cache/claude-where/tailscale.us"
    cache.parent.mkdir(parents=True)
    cache.write_text("old-node\x1f100.64.0.1\x1ftailnet-example.ts.net\n")
    old = time.time() - 60 * 11
    os.utime(cache, (old, old))
    env = {"CLAUDE_WHERE_TAILSCALE": str(tmp_path / "absent"), "container": "docker"}
    got = _run(home, tmp_path, CLAUDE_WHERE_TS_TTL="60", **env)
    assert got["node"] == "" and got["ip"] == ""
