"""Offline unit tests and latency benchmarks for Step 4 UI/TUI, Herdr mods, statusLine, and dead Codex [otel] cleanup."""

from __future__ import annotations

import contextlib
import json
import os
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import time
import tomllib
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

import pytest
from tasks_py_loader import load_module

from dotfiles_py.generated.env_stats_schema import (
    AgySessionStatus,
    EnvStatsReturnCode,
    EnvStatsSnapshotResponse,
    EnvTargetName,
    EnvTargetState,
)
from env_stats.collector import collect_env_stats
from mise_config_files import global_config

REPO_ROOT = Path(__file__).resolve().parents[1]
TASKS_DIR = REPO_ROOT / "tasks"
MISE_TASKS_DIR = REPO_ROOT / "unix" / "home" / ".config" / "mise" / "tasks"
AGY_STATUSLINE = REPO_ROOT / "unix" / "home" / ".local" / "bin" / "agy-statusline"


def _make_stub(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(f"#!/usr/bin/env bash\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_bottom_locked_and_env_top_targets(tmp_path: Path) -> None:
    cfg_dir = REPO_ROOT / "unix" / "home" / ".config" / "mise"
    cfg = global_config(cfg_dir)
    tools = cfg["tools"]
    assert tools.get("bottom") == "0.15.0"
    for forbidden in ("btop", "beszel", "macmon", "alloy", "otelcol"):
        assert forbidden not in tools

    lock_path = REPO_ROOT / "unix" / "home" / ".config" / "mise" / "mise.lock"
    assert (stat.S_IMODE(lock_path.stat().st_mode) & 0o044) == 0o044
    lock_data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    bottom_entries = lock_data["tools"]["bottom"]
    assert len(bottom_entries) == 1
    assert bottom_entries[0]["version"] == "0.15.0"
    assert bottom_entries[0]["backend"] == "aqua:ClementTsang/bottom"
    for plat in ("linux-arm64", "linux-x64", "macos-arm64"):
        assert f"platforms.{plat}" in bottom_entries[0]

    bin_stub = tmp_path / "bin"
    bin_stub.mkdir()
    call_log = tmp_path / "top-calls.log"
    _make_stub(
        bin_stub,
        "btm",
        f'printf "btm %s\\n" "$*" >> "{call_log}"\nexit 0\n',
    )
    _make_stub(
        bin_stub,
        "ssh",
        f'if [ "$1" = "-n" ]; then exit 0; fi\nprintf "ssh %s\\n" "$*" >> "{call_log}"\nexit 0\n',
    )
    _make_stub(
        bin_stub,
        "tailscale",
        'if [ "$1" = "status" ]; then echo \'{"Peer":[]}\'; fi\nexit 0\n',
    )
    _make_stub(
        bin_stub,
        "docker",
        f'printf "docker %s\\n" "$*" >> "{call_log}"\nexit 0\n',
    )
    if sys.platform == "darwin":
        _make_stub(
            bin_stub,
            "tart",
            f'printf "tart %s\\n" "$*" >> "{call_log}"\nexit 0\n',
        )

    top_task = TASKS_DIR / "env" / "top"
    base_env = {
        "HOME": str(tmp_path / "home"),
        "PATH": f"{bin_stub}:/usr/bin:/bin:/usr/sbin:/sbin",
    }

    for tgt in ("host", "pc-host", "pc", "mac", "vm"):
        res = subprocess.run(
            ["bash", str(top_task)],
            env={**base_env, "usage_target": tgt},
            capture_output=True,
            text=True,
            check=True,
        )
        assert res.returncode == 0

    log_lines = call_log.read_text(encoding="utf-8").splitlines()
    assert any("btm --basic" in line for line in log_lines)
    assert any("pc /usr/bin/btop" in line for line in log_lines)
    assert any(
        "dev@dotfiles-v2-pc" in line and "btm --basic" in line for line in log_lines
    )
    assert any(
        "dev@dotfiles-v2-mac" in line and "btm --basic" in line for line in log_lines
    )
    assert any(
        "admin@dotfiles-v2-vm" in line and "btm --basic" in line for line in log_lines
    )

    # --exec forces docker exec on pc/mac
    exec_pc = subprocess.run(
        ["bash", str(top_task)],
        env={**base_env, "usage_target": "pc", "usage_exec": "true"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert exec_pc.returncode == 0
    assert any(
        "docker exec -i dotfiles-v2 /bin/bash -lc" in line
        for line in call_log.read_text(encoding="utf-8").splitlines()
    )

    bad = subprocess.run(
        ["bash", str(top_task)],
        env={**base_env, "usage_target": "invalid-target"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 1


def test_dead_codex_otel_cleanup_and_doctor_guard(tmp_path: Path, monkeypatch) -> None:
    doc_mod = load_module("doctor_checks")
    fake_home = tmp_path / "home"
    codex_dir = fake_home / ".codex"
    codex_dir.mkdir(parents=True)
    codex_cfg = codex_dir / "config.toml"
    codex_cfg.write_text(
        'model = "gpt-6.2-astra"\n\n'
        "[otel]\n"
        '  environment = "symphony-cpp-local"\n'
        "  log_user_prompt = false\n\n"
        "    [otel.exporter.otlp-http]\n"
        '      endpoint = "http://127.0.0.1:4318/v1/logs"\n'
        '      protocol = "binary"\n\n'
        "[notice]\n"
        "hide_rate_limit_model_nudge = true\n",
        encoding="utf-8",
    )

    assert doc_mod.find_dead_codex_otel(codex_cfg) != []

    # Check host hygiene catches dead-codex-otel cleanly in isolated fake_home.
    (fake_home / ".agents" / "skills").mkdir(parents=True)
    (fake_home / ".agents" / "skills" / ".mise-skills.json").write_text(
        '{"links":{}}', encoding="utf-8"
    )
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path / "mise_data"))
    monkeypatch.setenv("MISE_STATE_DIR", str(tmp_path / "mise_state"))
    monkeypatch.setattr(doc_mod.shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(
        doc_mod.subprocess,
        "check_output",
        lambda cmd, **_kw: "[]" if "skills" in cmd else "",
    )
    hygiene_errs, _ = doc_mod.check_host_hygiene(REPO_ROOT)
    assert any("dead-codex-otel:" in err for err in hygiene_errs)

    prune_task = MISE_TASKS_DIR / "host" / "prune-codex-otel"
    chk = subprocess.run(
        ["bash", str(prune_task)],
        env={
            "HOME": str(fake_home),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "usage_check": "true",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert "FOUND codex-dead-otel" in chk.stdout
    assert "[otel]" in codex_cfg.read_text(encoding="utf-8")

    app = subprocess.run(
        ["bash", str(prune_task)],
        env={
            "HOME": str(fake_home),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "usage_apply": "true",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert "PRUNED codex" in app.stdout
    after = codex_cfg.read_text(encoding="utf-8")
    assert "[otel]" not in after
    assert "symphony-cpp-local" not in after
    assert "127.0.0.1:4318" not in after
    assert "hide_rate_limit_model_nudge = true" in after
    assert (stat.S_IMODE(codex_cfg.stat().st_mode)) == 0o600
    backups = list(
        (fake_home / ".local" / "state" / "dotfiles-v2" / "backups").glob(
            "config.toml.*.bak"
        )
    )
    assert len(backups) == 1
    assert doc_mod.find_dead_codex_otel(codex_cfg) == []

    # Idempotent re-check passes cleanly, and non-dead [otel] is preserved.
    rechk = subprocess.run(
        ["bash", str(prune_task)],
        env={
            "HOME": str(fake_home),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "usage_check": "true",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert "no dead Codex [otel] stanza found" in rechk.stdout

    codex_cfg.write_text(
        "[otel]\n"
        '  environment = "custom-prod"\n'
        "[otel.exporter.otlp-http]\n"
        '  endpoint = "https://otel.example.com/v1/logs"\n',
        encoding="utf-8",
    )
    assert doc_mod.find_dead_codex_otel(codex_cfg) == []


def test_herdr_disk_stats_sources() -> None:
    """Exercise the actual collector with a partial fleet envelope and basic probes."""
    mod = REPO_ROOT / "unix/home/.config/herdr-app/mods/disk-stats"
    config = tomllib.loads((MISE_TASKS_DIR.parent / "config.macos.toml").read_text())
    assert config["dotfile_groups"]["herdr-disk-stats"]["target"].endswith(
        "/disk-stats"
    )
    assert json.loads((mod / "mod.json").read_text())["place"] == "none"
    script = r"""
import assert from "node:assert/strict";
import { collect, discover, TARGETS } from "./data.js";
const calls = [];
const docker = [
  { Type: "Volumes", Size: "800MB", Reclaimable: "64MB" },
  { Type: "Build Cache", Size: "2GB", Reclaimable: "1GB" }
];
const disk = { total_bytes: 8192, free_bytes: 1024, used_percent: 96, level: "fail", path: "/" };
let installed = false;
const read = async path => {
  if (!installed) throw Error("Absent");
  if (path.endsWith(".json")) return JSON.stringify({retention:{disk_warn_percent:80,disk_fail_percent:90}});
  return "installed";
};
async function exec(tool, args) {
  calls.push([tool, ...args]);
  assert.ok(!args.includes("--apply"));
  if (tool === "git") return {code:0,stdout:"/repo\n"};
  if (tool.endsWith("/mise")) {
    const target = args[3];
    assert.ok(TARGETS.includes(target));
    const data = args[1] === "fleet:status"
      ? {targets:[{target, reachable:true, disk, reclaimable:[]}], errors:[{code:"ERR_DISK_PRESSURE"}]}
      : {reports:[{target, apply:false, actions:[{source:"uv_cache",status:"planned"}]}]};
    return {code:1,stdout:JSON.stringify(data)};
  }
  if (args.includes("-Pk")) return {code:0,stdout:"Filesystem blocks used free Capacity Mount\ndev 100 85 15 85% /\n"};
  return {code:0,stdout:docker.map(x => JSON.stringify(x)).join("\n")};
}
const basic = await discover(exec, read, "/home/test");
for (const target of TARGETS) {
  const sample = await collect(exec, basic, target);
  assert.equal(sample.mode, "basic");
  assert.equal(sample.disk.used, 85 * 1024);
  assert.equal(sample.disk.free, 15 * 1024);
  assert.equal(sample.disk.level, "warn");
  if (target !== "vm") assert.equal(sample.docker[0].source, "Build Cache");
}
assert.ok(calls.some(c => c[0] === "ssh" && c.includes("BatchMode=yes")));
assert.deepEqual(calls.find(c => c[0] === "ssh" && c.includes("docker")), [
  "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "pc", "docker", "system", "df", "--format", "json"
]);
assert.ok(calls.some(c => c[0] === "tart" && c.includes("/System/Volumes/Data")));
assert.ok(calls.some(c => c[0] === "docker" && c.includes("desktop-linux")));
installed = true;
const fleet = await discover(exec, read, "/home/test");
assert.equal(fleet.limits.fail, 90);
const partial = await collect(exec, fleet, "pc");
assert.equal(partial.mode, "fleet");
assert.equal(partial.disk.level, "fail");
assert.equal(partial.caches.find(c => c.name === "uv").status, "planned");
assert.deepEqual(calls.filter(c => c[0].endsWith("/mise")).map(c => c.slice(1)), [
  ["run","fleet:status","--target","pc","--json"], ["run","host:reclaim","--target","pc","--json"]
]);
const failed = await collect(async () => ({code:1, stdout:""}), basic, "pc");
for (const target of ["mac", "vm"]) {
  const sample = await collect(exec, fleet, target);
  assert.equal(sample.mode, "fleet");
  assert.equal(sample.disk.used, 7168);
  assert.equal(sample.caches.some(c => c.name === "Tart"), target === "mac");
}
assert.equal(failed.disk, null);
assert.equal(failed.docker, null);
"""
    subprocess.run(["node", "--input-type=module", "-e", script], cwd=mod, check=True)


def test_herdr_disk_tab_setup(tmp_path: Path) -> None:
    log = tmp_path / "commands"
    _make_stub(
        tmp_path,
        "herdr-app",
        'if [ "$1" = ls ]; then cat "$STATE"; else echo "$*" >> "$LOG"; fi\n',
    )
    state = tmp_path / "spaces.json"
    space = {"id": "sp1", "name": "realtime-stats", "tabs": []}
    state.write_text(json.dumps({"spaces": [space]}))
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{Path(sys.executable).parent}:/usr/bin:/bin:{os.environ['PATH']}",
        "STATE": str(state),
        "LOG": str(log),
        "usage_disk": "true",
    }
    task = ["bash", str(MISE_TASKS_DIR / "herdr" / "realtime-stats")]
    subprocess.run(task, env=env, check=True)
    space["tabs"] = [{"id": "tb1", "name": "Disk"}]
    state.write_text(json.dumps({"spaces": [space]}))
    subprocess.run(task, env=env, check=True)
    assert log.read_text().splitlines() == [
        "do tab.new --space sp1 --name Disk --mod disk-stats --focus false"
    ]


# herdr-app check spawns a one-shot LaunchAgent (ProcessType=Background, PRI 4) so AppKit stays
# out of the caller's coalition. In macos_check::worker(), UnixStream::connect() runs before
# reading invocation.json or spawning the inner checker child. Under host saturation, launchd can
# starve that Background-QoS job past the 30s connect deadline either while parked in xpcproxy or
# after execve into Herdr (`state = running`) during dyld/framework load before connect() runs.
# Those exact pre-connect, never-exited signatures mean "mod never evaluated" (1 warm retry on
# local overload); an exited/signaled worker or mixed output stays a failure. Post-connect hangs
# indicate the inner checker started, so generic wall timeouts fail loudly even under load.
_HERDR_CONNECT_TIMEOUT_PREFIX = re.compile(
    r"herdr-app: isolated checker failed: gui/\d+/dev\.herdr\.check\.\d+\.\d+: "
    r"connect \(\d+ seconds, job spawned\): checker job did not connect before its deadline; "
    r"(?P<state>.+)"
)
_HERDR_PRECONNECT_STATES = frozenset({"xpcproxy", "running"})


def herdr_check_preconnect_state(line: str) -> str | None:
    """Return 'xpcproxy' or 'running' iff one line is a pure pre-connect starvation timeout."""
    match = _HERDR_CONNECT_TIMEOUT_PREFIX.fullmatch(line.strip())
    if not match:
        return None
    state: str | None = None
    never_exited = False
    spawn_fields: set[str] = set()
    seen_keys: set[str] = set()
    for field in match.group("state").split("; "):
        key, sep, value = field.partition(" = ")
        if not sep or key in seen_keys:
            return None
        seen_keys.add(key)
        if key == "state":
            if value not in _HERDR_PRECONNECT_STATES:
                return None
            state = value
        elif key in {"runs", "pid"}:
            if not re.fullmatch(r"[1-9]\d*", value):
                return None
            spawn_fields.add(key)
        elif key == "pended nondemand spawn":
            if not value or "\n" in value or "\r" in value:
                return None
        elif key == "last exit code":
            if value != "(never exited)":
                return None
            never_exited = True
        else:
            return None
    if state is None or not never_exited or spawn_fields != {"runs", "pid"}:
        return None
    return state


def herdr_check_parked(returncode: int, output: str) -> bool:
    """True when herdr-app check failed only before the checker worker connected.

    Matches only pre-connect launchd timeouts (`state = xpcproxy` or `state = running` with
    `last exit code = (never exited)` and no terminating signal), where `macos_check::worker`
    never reached `UnixStream::connect` and therefore never loaded or evaluated the mod. Every
    non-blank output line must match so any mod or worker error alongside it fails loudly.
    """
    lines = [line for line in output.splitlines() if line.strip()]
    return (
        returncode > 0
        and bool(lines)
        and all(herdr_check_preconnect_state(line) is not None for line in lines)
    )


class HerdrCheckTimeoutError(AssertionError):
    """Raised when `herdr-app check` hangs past its bounded wall-clock wait."""


def _cleanup_herdr_check_orphans(caller_pid: int, started_at_ns: int) -> None:
    """Best-effort cleanup of this invocation's uniquely named launchd job."""
    if sys.platform == "darwin":
        uid = os.getuid()
        label_pattern = re.compile(rf"dev\.herdr\.check\.{caller_pid}\.(\d{{1,20}})")
        try:
            listed = subprocess.run(
                ["launchctl", "list"],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            for line in listed.stdout.splitlines():
                parts = line.split()
                if not parts:
                    continue
                match = label_pattern.fullmatch(parts[-1])
                if match and started_at_ns <= int(match.group(1)) <= time.time_ns():
                    subprocess.run(
                        ["launchctl", "bootout", f"gui/{uid}/{parts[-1]}"],
                        capture_output=True,
                        timeout=5.0,
                        check=False,
                    )
        except OSError, subprocess.SubprocessError:
            pass


class _ManagedProc(Protocol):
    def communicate(
        self, input: str | None = None, timeout: float | None = None
    ) -> tuple[str, str]: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int: ...


def _signal_proc_or_group(proc: _ManagedProc, sig: signal.Signals) -> None:
    """Signal proc's dedicated process group when it owns one, otherwise proc itself."""
    proc_pid = getattr(proc, "pid", None)
    if isinstance(proc_pid, int) and proc_pid > 0 and hasattr(os, "killpg"):
        try:
            pgid = os.getpgid(proc_pid)
            if pgid == proc_pid:
                os.killpg(pgid, sig)
                return
        except OSError:
            pass
    if sig == getattr(signal, "SIGKILL", signal.SIGTERM):
        proc.kill()
    else:
        proc.terminate()


def _drain_or_close_pipes(
    proc: _ManagedProc, *, timeout_s: float = 2.0
) -> tuple[str, str]:
    """Drain proc output within a strict bound, closing pipes if descendants still hold them."""
    try:
        return proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        for pipe_name in ("stdout", "stderr"):
            pipe = getattr(proc, pipe_name, None)
            if pipe is not None:
                with contextlib.suppress(OSError, ValueError):
                    pipe.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=timeout_s)
        return "", ""


def _run_herdr_check(
    mod_dir: Path,
    *,
    cmd: list[str] | None = None,
    timeout_s: float = 90.0,
) -> tuple[int, str]:
    """Run `herdr-app check` with a bounded wait and process-group cleanup."""
    started_at_ns = time.time_ns()
    proc = subprocess.Popen(
        cmd or ["herdr-app", "check", str(mod_dir)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        proc_pid = getattr(proc, "pid", None)
        cleaned_orphans = False
        _signal_proc_or_group(proc, signal.SIGTERM)
        try:
            stdout, stderr = proc.communicate(timeout=5.0)
        except subprocess.TimeoutExpired:
            _signal_proc_or_group(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
            if isinstance(proc_pid, int) and proc_pid > 0:
                _cleanup_herdr_check_orphans(proc_pid, started_at_ns)
                cleaned_orphans = True
            stdout, stderr = _drain_or_close_pipes(proc, timeout_s=2.0)
        if not cleaned_orphans and isinstance(proc_pid, int) and proc_pid > 0:
            _cleanup_herdr_check_orphans(proc_pid, started_at_ns)
        partial = (stderr or "") + (stdout or "")
        raise HerdrCheckTimeoutError(
            f"herdr-app check hung past {timeout_s:.1f}s (rc={proc.returncode}; "
            "launchd starvation was not verified): "
            f"{partial.strip()[:300]}"
        ) from exc
    return proc.returncode, (stderr or "") + (stdout or "")


def _assert_mod_clean_for_waiver(
    mod_dir: Path, out: str, *, repo_root: Path = REPO_ROOT
) -> None:
    """Refuse overload skip unless the repo mod directory matches origin/main with no extras."""
    mod_rel = mod_dir.relative_to(repo_root).as_posix()
    changed = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--quiet", "origin/main", "--", mod_rel],
        capture_output=True,
        check=False,
    )
    # copytree also copies untracked and ignored files, which `git diff` does not see.
    extra = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "--others", "-z", "--", mod_rel],
        capture_output=True,
        check=False,
    )
    assert extra.returncode == 0 and not extra.stdout, (
        f"{mod_rel} has untracked or ignored files (git rc {extra.returncode}), so "
        f"herdr-app must evaluate it; re-run on a quieter Mac.\n{out}"
    )
    assert changed.returncode == 0, (
        f"{mod_rel} differs from origin/main (git rc {changed.returncode}), so herdr-app "
        f"must evaluate it; re-run on a quieter Mac.\n{out}"
    )


def _assert_local_overload(
    load_before: float, failure_detail: str, *, mode: str
) -> tuple[float, int]:
    """Fail loudly unless running locally on an overloaded host (never skip in CI or quiet load)."""
    load = max(load_before, os.getloadavg()[0])
    cores = os.cpu_count() or 1
    if os.environ.get("CI") or load <= 0.7 * cores:
        raise AssertionError(
            f"{mode} without local overload "
            f"(load {load:.1f} on {cores} cores, CI={bool(os.environ.get('CI'))}):\n"
            f"{failure_detail}"
        )
    return load, cores


def _evaluate_herdr_mod_check(
    *,
    repo_mod_dir: Path,
    check_mod_dir: Path,
    runner: Callable[[Path], tuple[int, str]] = _run_herdr_check,
    repo_root: Path = REPO_ROOT,
) -> str | None:
    """Evaluate a Herdr mod; waive only verified ProcessType=Background QoS starvation on clean mods."""
    load_before = os.getloadavg()[0]

    rc, out = runner(check_mod_dir)

    if rc == 0:
        return None
    if not herdr_check_parked(rc, out):
        raise AssertionError(out)

    # Never blindly retry in CI or on a quiet host: only local overload permits one warm retry.
    _assert_local_overload(
        load_before,
        out,
        mode="herdr-app checker timed out pre-connect",
    )

    rc2, out2 = runner(check_mod_dir)

    if rc2 == 0:
        return None
    if not herdr_check_parked(rc2, out2):
        raise AssertionError(out2)

    _assert_mod_clean_for_waiver(repo_mod_dir, out2, repo_root=repo_root)
    load = max(load_before, os.getloadavg()[0])
    cores = os.cpu_count() or 1
    states = ",".join(
        dict.fromkeys(
            s
            for line in f"{out}\n{out2}".splitlines()
            if line.strip() and (s := herdr_check_preconnect_state(line)) is not None
        )
    )
    return (
        f"herdr-app checker timed out pre-connect twice in state={states} "
        f"(launchd ProcessType=Background QoS starvation before socket connect) "
        f"at load {load:.1f} on {cores} cores; mod not evaluated: {out2.strip()[:200]}"
    )


def test_herdr_check_parked_signature() -> None:
    parked = (
        "herdr-app: isolated checker failed: gui/501/dev.herdr.check.1.2: connect (30 seconds, "
        "job spawned): checker job did not connect before its deadline; state = xpcproxy; "
        "runs = 1; pid = 9; last exit code = (never exited)"
    )
    running = (
        "herdr-app: isolated checker failed: gui/501/dev.herdr.check.32248.1796186368252129000: "
        "connect (30 seconds, job spawned): checker job did not connect before its deadline; "
        "state = running; runs = 1; pid = 32337; last exit code = (never exited)"
    )
    running_reordered = (
        "herdr-app: isolated checker failed: gui/501/dev.herdr.check.32248.1796186368252129000: "
        "connect (30 seconds, job spawned): checker job did not connect before its deadline; "
        "state = running; pid = 32337; runs = 1; pended nondemand spawn = speculative; "
        "last exit code = (never exited)"
    )
    assert herdr_check_parked(1, parked)
    assert herdr_check_parked(1, running)
    assert herdr_check_parked(1, running_reordered)
    assert not herdr_check_parked(0, parked)
    assert not herdr_check_parked(-signal.SIGTERM, parked)
    assert not herdr_check_parked(0, running)
    assert not herdr_check_parked(1, "")
    crashed = parked.replace("state = xpcproxy", "state = exited").replace(
        "(never exited)", "1"
    )
    assert not herdr_check_parked(1, crashed)
    assert not herdr_check_parked(1, running.replace("(never exited)", "1"))
    assert not herdr_check_parked(
        1,
        running.replace(
            "last exit code = (never exited)",
            "last terminating signal = Killed: 9; last exit code = (never exited)",
        ),
    )
    assert not herdr_check_parked(
        1, running.replace("runs = 1; pid = 32337", "runs = 0")
    )
    assert not herdr_check_parked(1, "herdr-app: mod env-stats: invalid place")
    # Mixed, inline, or worker-stderr lines next to a pre-connect timeout stay a failure.
    assert not herdr_check_parked(
        1, "herdr-app: mod env-stats: invalid place\n" + running
    )
    assert not herdr_check_parked(1, running + "\nerror: mod.json: unknown key")
    assert not herdr_check_parked(1, "prefix " + running)
    assert not herdr_check_parked(1, running + "; error: extra")
    assert not herdr_check_parked(1, running.replace("runs = 1; ", ""))
    assert not herdr_check_parked(1, running.replace("pid = 32337; ", ""))
    assert not herdr_check_parked(
        1,
        running.replace(
            "dev.herdr.check.32248.1796186368252129000", "dev.herdr.check.32248.invalid"
        ),
    )
    assert not herdr_check_parked(
        1,
        "herdr-app: isolated checker failed: gui/501/dev.herdr.check.1.2: connect (10 seconds): "
        "checker job did not connect before its deadline; state = spawn scheduled; runs = 0",
    )
    assert not herdr_check_parked(
        1,
        "herdr-app: isolated checker failed: gui/501/dev.herdr.check.1.2: connect (30 seconds, "
        "job spawned): checker job did not connect before its deadline; job state unavailable: timeout",
    )
    assert herdr_check_parked(1, "\n" + running + "\n")


def test_herdr_check_overload_policy_and_timeout_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    mod_rel = Path("unix/home/.config/herdr-app/mods/env-stats")
    mod_dir = repo / mod_rel
    mod_dir.mkdir(parents=True)
    (mod_dir / "mod.json").write_text('{"place":"none"}\n', encoding="utf-8")
    (mod_dir / "main.js").write_text("export default class {}\n", encoding="utf-8")
    git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "XDG_CONFIG_HOME": "/dev/null",
        "HK": "0",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    git_base = [
        "git",
        "-C",
        str(repo),
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "commit.gpgsign=false",
    ]
    subprocess.run([*git_base, "init", "-q"], env=git_env, check=True)
    subprocess.run([*git_base, "add", str(mod_rel)], env=git_env, check=True)
    subprocess.run([*git_base, "commit", "-qm", "init"], env=git_env, check=True)
    subprocess.run(
        [*git_base, "update-ref", "refs/remotes/origin/main", "HEAD"],
        env=git_env,
        check=True,
    )
    (repo / ".gitignore").write_text("**/ignored.js\n", encoding="utf-8")
    subprocess.run([*git_base, "add", ".gitignore"], env=git_env, check=True)
    subprocess.run(
        [*git_base, "commit", "-qm", "ignore generated fixture"],
        env=git_env,
        check=True,
    )
    subprocess.run(
        [*git_base, "update-ref", "refs/remotes/origin/main", "HEAD"],
        env=git_env,
        check=True,
    )

    running = (
        "herdr-app: isolated checker failed: gui/501/dev.herdr.check.1.2: "
        "connect (30 seconds, job spawned): checker job did not connect before its deadline; "
        "state = running; runs = 1; pid = 42; last exit code = (never exited)"
    )

    # Normal load: zero blind retries; fails immediately on attempt 1.
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 10)
    monkeypatch.setattr(os, "getloadavg", lambda: (2.0, 2.0, 2.0))
    calls: list[Path] = []

    def _always_running(path: Path) -> tuple[int, str]:
        calls.append(path)
        return 1, running

    with pytest.raises(AssertionError, match="without local overload"):
        _evaluate_herdr_mod_check(
            repo_mod_dir=mod_dir,
            check_mod_dir=mod_dir,
            runner=_always_running,
            repo_root=repo,
        )
    assert len(calls) == 1

    # CI set: zero retries even at high load.
    monkeypatch.setenv("CI", "1")
    monkeypatch.setattr(os, "getloadavg", lambda: (30.0, 30.0, 30.0))
    calls.clear()
    with pytest.raises(AssertionError, match="CI=True"):
        _evaluate_herdr_mod_check(
            repo_mod_dir=mod_dir,
            check_mod_dir=mod_dir,
            runner=_always_running,
            repo_root=repo,
        )
    assert len(calls) == 1

    # Local overload + real or mixed error on attempt 1: fails immediately, zero retries.
    monkeypatch.delenv("CI", raising=False)
    calls.clear()
    with pytest.raises(AssertionError, match="invalid place"):
        _evaluate_herdr_mod_check(
            repo_mod_dir=mod_dir,
            check_mod_dir=mod_dir,
            runner=lambda p: (
                calls.append(p)
                or (1, "herdr-app: mod env-stats: invalid place\n" + running)
            ),
            repo_root=repo,
        )
    assert len(calls) == 1

    # Local overload + state=running once then real pass -> passes without skip.
    seq = iter([(1, running), (0, "")])
    assert (
        _evaluate_herdr_mod_check(
            repo_mod_dir=mod_dir,
            check_mod_dir=mod_dir,
            runner=lambda _p: next(seq),
            repo_root=repo,
        )
        is None
    )

    # Local overload + state=running once then real mod error -> fails loudly.
    seq_err = iter([(1, running), (1, "error: mod.json: unknown key")])
    with pytest.raises(AssertionError, match="unknown key"):
        _evaluate_herdr_mod_check(
            repo_mod_dir=mod_dir,
            check_mod_dir=mod_dir,
            runner=lambda _p: next(seq_err),
            repo_root=repo,
        )

    # Local overload + state=running twice on clean mod -> returns diagnostic skip reason.
    reason = _evaluate_herdr_mod_check(
        repo_mod_dir=mod_dir,
        check_mod_dir=mod_dir,
        runner=lambda _p: (1, running),
        repo_root=repo,
    )
    assert reason is not None
    assert "state=running" in reason
    assert "ProcessType=Background" in reason

    # Mixed pre-connect states across attempt 1 and retry 2 are both preserved.
    xpcproxy = running.replace("state = running", "state = xpcproxy")
    seq_mixed = iter([(1, xpcproxy), (1, running)])
    mixed_reason = _evaluate_herdr_mod_check(
        repo_mod_dir=mod_dir,
        check_mod_dir=mod_dir,
        runner=lambda _p: next(seq_mixed),
        repo_root=repo,
    )
    assert mixed_reason is not None
    assert "state=xpcproxy,running" in mixed_reason

    # A generic wall timeout cannot be waived based on load and a clean mod tree alone.
    def _hang_runner(_p: Path) -> tuple[int, str]:
        raise HerdrCheckTimeoutError(
            "herdr-app check hung past 90.0s; launchd starvation was not verified"
        )

    with pytest.raises(
        HerdrCheckTimeoutError, match="launchd starvation was not verified"
    ):
        _evaluate_herdr_mod_check(
            repo_mod_dir=mod_dir,
            check_mod_dir=mod_dir,
            runner=_hang_runner,
            repo_root=repo,
        )

    # A generic timeout after a pre-connect retry also fails closed.
    retry_hang_calls = 0

    def _running_then_hang(_p: Path) -> tuple[int, str]:
        nonlocal retry_hang_calls
        retry_hang_calls += 1
        if retry_hang_calls == 1:
            return 1, running
        raise HerdrCheckTimeoutError(
            "herdr-app check hung past 90.0s; launchd starvation was not verified"
        )

    with pytest.raises(
        HerdrCheckTimeoutError, match="launchd starvation was not verified"
    ):
        _evaluate_herdr_mod_check(
            repo_mod_dir=mod_dir,
            check_mod_dir=mod_dir,
            runner=_running_then_hang,
            repo_root=repo,
        )

    # Normal load and CI also fail on generic timeouts.
    monkeypatch.setenv("CI", "1")
    with pytest.raises(
        HerdrCheckTimeoutError, match="launchd starvation was not verified"
    ):
        _evaluate_herdr_mod_check(
            repo_mod_dir=mod_dir,
            check_mod_dir=mod_dir,
            runner=_hang_runner,
            repo_root=repo,
        )
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(os, "getloadavg", lambda: (2.0, 2.0, 2.0))
    with pytest.raises(
        HerdrCheckTimeoutError, match="launchd starvation was not verified"
    ):
        _evaluate_herdr_mod_check(
            repo_mod_dir=mod_dir,
            check_mod_dir=mod_dir,
            runner=_hang_runner,
            repo_root=repo,
        )
    monkeypatch.setattr(os, "getloadavg", lambda: (30.0, 30.0, 30.0))

    # Local overload + state=running twice when mod has untracked/modified files fails closed.
    (mod_dir / "extra.js").write_text("// untracked\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="untracked or ignored files"):
        _evaluate_herdr_mod_check(
            repo_mod_dir=mod_dir,
            check_mod_dir=mod_dir,
            runner=lambda _p: (1, running),
            repo_root=repo,
        )
    (mod_dir / "extra.js").unlink()
    (mod_dir / "ignored.js").write_text("// ignored\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="untracked or ignored files"):
        _evaluate_herdr_mod_check(
            repo_mod_dir=mod_dir,
            check_mod_dir=mod_dir,
            runner=lambda _p: (1, running),
            repo_root=repo,
        )
    (mod_dir / "ignored.js").unlink()
    orig_main = (mod_dir / "main.js").read_text(encoding="utf-8")
    (mod_dir / "main.js").write_text("// modified\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="differs from origin/main"):
        _evaluate_herdr_mod_check(
            repo_mod_dir=mod_dir,
            check_mod_dir=mod_dir,
            runner=lambda _p: (1, running),
            repo_root=repo,
        )
    (mod_dir / "main.js").write_text(orig_main, encoding="utf-8")

    # Post-connect hang exceeds timeout_s -> killpg(SIGTERM) terminates sleep grandchild quickly, fails loudly.
    # Stub launchctl cleanup so host state cannot affect the bounded-runner test.
    orphan_cleanup_calls: list[int] = []
    with monkeypatch.context() as mp:
        mp.setattr(
            sys.modules[__name__],
            "_cleanup_herdr_check_orphans",
            lambda pid, _started_at_ns: orphan_cleanup_calls.append(pid),
        )
        hang_start = time.monotonic()
        with pytest.raises(HerdrCheckTimeoutError, match="hung past") as exc_info:
            _run_herdr_check(
                mod_dir,
                cmd=[
                    "/bin/sh",
                    "-c",
                    'trap "echo got-sigterm >&2; exit 0" TERM; sleep 30 & wait $!',
                ],
                timeout_s=0.3,
            )
        hang_elapsed = time.monotonic() - hang_start
    assert len(orphan_cleanup_calls) == 1
    assert hang_elapsed < 10.0, (
        f"session process-group SIGTERM should terminate sleep grandchild promptly, took {hang_elapsed:.2f}s"
    )
    err_msg = str(exc_info.value)
    assert "got-sigterm" in err_msg or "rc=-15" in err_msg

    # Verify SIGKILL fallback + bounded post-kill drain when SIGTERM is ignored.
    events: list[str] = []

    class _StubbornProc:
        returncode = -9

        def __init__(self, *, hold_pipes_forever: bool = False) -> None:
            self._killed = False
            self._hold_pipes_forever = hold_pipes_forever
            self.stdout = _FakePipe("stdout")
            self.stderr = _FakePipe("stderr")

        def communicate(
            self, input: str | None = None, timeout: float | None = None
        ) -> tuple[str, str]:
            events.append(f"communicate:{timeout}")
            if self._killed and not self._hold_pipes_forever:
                return "", "stubborn"
            raise subprocess.TimeoutExpired(cmd=["herdr-app"], timeout=timeout or 0.0)

        def terminate(self) -> None:
            events.append("terminate")

        def kill(self) -> None:
            events.append("kill")
            self._killed = True

        def wait(self, timeout: float | None = None) -> int:
            events.append(f"wait:{timeout}")
            return self.returncode

    class _FakePipe:
        def __init__(self, name: str) -> None:
            self._name = name

        def close(self) -> None:
            events.append(f"{self._name}.close")

    with monkeypatch.context() as mp:
        mp.setattr(subprocess, "Popen", lambda *_a, **_kw: _StubbornProc())
        with pytest.raises(HerdrCheckTimeoutError, match="stubborn"):
            _run_herdr_check(mod_dir, timeout_s=0.1)
    assert events == [
        "communicate:0.1",
        "terminate",
        "communicate:5.0",
        "kill",
        "communicate:2.0",
    ]

    # When a descendant keeps pipes open after kill, _drain_or_close_pipes bounds the drain.
    events.clear()

    class _PipeStuckProc(_StubbornProc):
        pid = 500

        def __init__(self) -> None:
            super().__init__(hold_pipes_forever=True)

    with monkeypatch.context() as mp:
        mp.setattr(sys, "platform", "linux")
        mp.setattr(os, "getpgid", lambda _p: 1)
        mp.setattr(
            subprocess,
            "run",
            lambda cmd, **_kw: (
                events.append(f"cleanup:{cmd[0]}")
                or subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            ),
        )
        mp.setattr(subprocess, "Popen", lambda *_a, **_kw: _PipeStuckProc())
        with pytest.raises(HerdrCheckTimeoutError, match="hung past"):
            _run_herdr_check(mod_dir, timeout_s=0.1)
    assert events == [
        "communicate:0.1",
        "terminate",
        "communicate:5.0",
        "kill",
        "communicate:2.0",
        "stdout.close",
        "stderr.close",
        "wait:2.0",
    ]

    # Verify orphan cleanup boots out only this invocation's uniquely named launchd job.
    cleanup_calls: list[object] = []

    def _fake_subproc_run(
        cmd: list[str], **_kw: object
    ) -> subprocess.CompletedProcess[str]:
        cleanup_calls.append(cmd)
        if cmd[:2] == ["launchctl", "list"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    "111\t0\tdev.herdr.check.500.bad\n"
                    "112\t0\tdev.herdr.check.500.99\n"
                    "113\t0\tdev.herdr.check.500.123\n"
                    "114\t0\tdev.herdr.check.500.201\n"
                    "222\t0\tdev.herdr.check.999.456\n"
                ),
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with monkeypatch.context() as mp:
        mp.setattr(sys, "platform", "darwin")
        mp.setattr(subprocess, "run", _fake_subproc_run)
        mp.setattr(time, "time_ns", lambda: 200)
        _cleanup_herdr_check_orphans(500, started_at_ns=100)

    uid = os.getuid()
    assert cleanup_calls == [
        ["launchctl", "list"],
        ["launchctl", "bootout", f"gui/{uid}/dev.herdr.check.500.123"],
    ]


@pytest.mark.skipif(
    not (shutil.which("herdr-app") and sys.platform == "darwin"),
    reason="herdr-app check needs herdr-app on macOS",
)
def test_herdr_env_stats_mod_passes_herdr_check(tmp_path: Path) -> None:
    mod_dir = (
        REPO_ROOT / "unix" / "home" / ".config" / "herdr-app" / "mods" / "env-stats"
    )
    chk_mod_dir = tmp_path / "herdr-check-env-stats"
    shutil.copytree(mod_dir, chk_mod_dir)
    skip_reason = _evaluate_herdr_mod_check(
        repo_mod_dir=mod_dir,
        check_mod_dir=chk_mod_dir,
    )
    if skip_reason is not None:
        warnings.warn(skip_reason, stacklevel=1)
        pytest.skip(skip_reason)


def test_herdr_env_stats_mod_and_sync_tasks(tmp_path: Path) -> None:
    mod_dir = (
        REPO_ROOT / "unix" / "home" / ".config" / "herdr-app" / "mods" / "env-stats"
    )
    mod_json = json.loads((mod_dir / "mod.json").read_text(encoding="utf-8"))
    assert mod_json["place"] == "none"
    assert mod_json["focusable"] is True

    main_js = (mod_dir / "main.js").read_text(encoding="utf-8")
    assert "window()?.visible" in main_js
    assert "checking()" in main_js
    assert "watchFolder(" in main_js
    assert 'run("pane.split"' in main_js
    assert '"env:top"' in main_js
    assert "WebView" not in main_js

    # Test bootstrap:herdr-mods offline using HERDR_USAGE_LIMITS_SRC fixture.
    fake_home = tmp_path / "home"
    herdr_home = fake_home / ".config" / "herdr-app"
    (herdr_home / "layouts").mkdir(parents=True)
    (herdr_home / "mods" / "env-stats").mkdir(parents=True)
    shutil.copy2(mod_dir / "mod.json", herdr_home / "mods" / "env-stats" / "mod.json")
    shutil.copy2(mod_dir / "main.js", herdr_home / "mods" / "env-stats" / "main.js")
    shutil.copytree(
        mod_dir.parent / "env-board-controls",
        herdr_home / "mods" / "env-board-controls",
    )
    shutil.copytree(
        mod_dir.parent / "disk-stats",
        herdr_home / "mods" / "disk-stats",
    )
    shutil.copytree(
        mod_dir.parent / "pr-flow",
        herdr_home / "mods" / "pr-flow",
    )
    (herdr_home / "layouts" / "main.json").write_text(
        json.dumps(
            {
                "id": "root",
                "type": "column",
                "children": [
                    {
                        "id": "status",
                        "type": "block",
                        "size": {"px": 28},
                        "content": {"mod": "workspace-status"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    fake_src = tmp_path / "src-ul"
    (fake_src / "mods" / "usage-limits").mkdir(parents=True)
    (fake_src / "mods" / "usage-limits" / "main.js").write_text(
        "export default class UsageLimits {}\n", encoding="utf-8"
    )
    (fake_src / "mods" / "usage-limits" / "mod.json").write_text(
        '{"place":"none"}\n', encoding="utf-8"
    )

    bin_stub = tmp_path / "bin"
    bin_stub.mkdir()
    _make_stub(bin_stub, "herdr-app", "exit 0\n")

    boot_task = MISE_TASKS_DIR / "bootstrap" / "herdr-mods"
    env = {
        "HOME": str(fake_home),
        "HERDR_APP_HOME": str(herdr_home),
        "HERDR_USAGE_LIMITS_SRC": str(fake_src),
        "PATH": f"{bin_stub}:{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin",
    }
    if sys.platform == "darwin":
        subprocess.run(
            ["bash", str(boot_task)],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert (herdr_home / "mods" / "usage-limits" / "main.js").is_file()
        stats_layout = json.loads(
            (herdr_home / "layouts" / "main-stats.json").read_text(encoding="utf-8")
        )
        assert stats_layout["children"][0]["id"] == "status-row"
        assert (
            stats_layout["children"][0]["children"][1]["content"]["mod"]
            == "usage-limits"
        )

        subprocess.run(
            ["bash", str(boot_task)],
            env={**env, "usage_check": "true"},
            capture_output=True,
            text=True,
            check=True,
        )

    # Test herdr:realtime-stats --dry-run --grid --json with stubbed herdr-app
    _make_stub(
        bin_stub,
        "herdr-app",
        'if [ "$1" = "ls" ]; then echo \'{"spaces":[{"id":"sp1","name":"realtime-stats"}]}\'; exit 0; fi\nexit 0\n',
    )
    rt_task = MISE_TASKS_DIR / "herdr" / "realtime-stats"
    jq_dir = str(Path(shutil.which("jq") or "/usr/bin/jq").parent)
    rt = subprocess.run(
        ["bash", str(rt_task)],
        env={
            "HOME": str(fake_home),
            "PATH": f"{bin_stub}:{jq_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
            "usage_dry_run": "true",
            "usage_grid": "true",
            "usage_env_stats": "true",
            "usage_json": "true",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    rt_json = json.loads(rt.stdout)
    assert rt_json["ok"] is True
    assert rt_json["space"] == "sp1"
    assert rt_json["grid"] is True

    rt_q = subprocess.run(
        ["bash", str(rt_task)],
        env={
            "HOME": str(fake_home),
            "PATH": f"{bin_stub}:{jq_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
            "usage_dry_run": "true",
            "usage_quotas": "true",
            "usage_json": "true",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    rt_q_json = json.loads(rt_q.stdout)
    assert rt_q_json["quotas"] is True
    assert rt_q_json["env_stats"] is False
    assert rt_q_json["space"] == "sp1"

    # Test host:prune cleans dangling symlinks in ~/.config/herdr-app/mods/ without deleting real mods
    dangling_mod = herdr_home / "mods" / "stale-mod"
    dangling_mod.symlink_to(tmp_path / "does-not-exist")
    _make_stub(bin_stub, "mise", 'if [ "$1" = "doctor" ]; then echo "{}"; fi\nexit 0\n')
    prune_res = subprocess.run(
        ["bash", str(MISE_TASKS_DIR / "host" / "prune")],
        env={
            "HOME": str(fake_home),
            "MISE_DATA_DIR": str(tmp_path / "mise_data"),
            "PATH": f"{bin_stub}:{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin",
            "usage_apply": "true",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"REMOVED dead symlink: {dangling_mod}" in prune_res.stdout
    assert not dangling_mod.is_symlink()
    assert (herdr_home / "mods" / "env-stats" / "main.js").is_file()


def _quota_stubs(
    tmp_path: Path, start_with_tab: bool, ls_delay: str = "0"
) -> tuple[dict[str, str], Path, Path]:
    bin_stub = tmp_path / "bin"
    bin_stub.mkdir()
    log = tmp_path / "calls.log"
    log.write_text("", encoding="utf-8")
    no_tab = '{"spaces":[{"id":"sp1","name":"realtime-stats","tabs":[]}]}'
    empty_tab = (
        '{"spaces":[{"id":"sp1","name":"realtime-stats","tabs":[{"id":"tb1",'
        '"name":"AI Harness Quotas & Usage","terminals":[]}]}]}'
    )
    with_board = (
        '{"spaces":[{"id":"sp1","name":"realtime-stats","tabs":[{"id":"tb1",'
        '"name":"AI Harness Quotas & Usage","terminals":[{"terminal":"t1",'
        '"pane":"p9","name":"quota-board"}]}]}]}'
    )
    first = empty_tab if start_with_tab else no_tab
    # ls shows the board once a tab.new or hc run has started it.
    _make_stub(
        bin_stub,
        "herdr-app",
        f'if [ "$1" = "ls" ]; then if grep -q -e "tab.new" -e "^hc run" "{log}"; then echo \'{with_board}\'; '
        f"else sleep {ls_delay}; echo '{first}'; fi; exit 0; fi\n"
        f'echo "$@" >> "{log}"\necho \'{{"pane":"p10"}}\'\n',
    )
    _make_stub(
        bin_stub,
        "hc",
        f'if [ "$1" = "run" ]; then echo "hc $@" >> "{log}"; fi\necho \'[]\'\n',
    )
    jq_dir = str(Path(shutil.which("jq") or "/usr/bin/jq").parent)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = {
        "HOME": str(fake_home),
        "PATH": f"{bin_stub}:{jq_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "usage_quotas": "true",
    }
    return env, log, MISE_TASKS_DIR / "herdr" / "realtime-stats"


def test_realtime_stats_splits_controls_only_in_new_tab(tmp_path: Path) -> None:
    env, log, task = _quota_stubs(tmp_path, start_with_tab=False)
    subprocess.run(
        ["bash", str(task)], env=env, capture_output=True, text=True, check=True
    )
    calls = log.read_text(encoding="utf-8").splitlines()
    assert [c for c in calls if c.startswith("do pane.split")] == [
        "do pane.split --direction right --pane p9 --mod env-board-controls"
    ]
    # Widths are reset, not nudged: borders pinned, then fixed widths handed back.
    assert [c for c in calls if c.startswith("do pane.resize")] == [
        "do pane.resize --direction left --pane p9 --px 100000",
        "do pane.resize --direction right --pane p9 --px 100000",
        "do pane.resize --direction left --pane p9 --px -260",
        "do pane.resize --direction right --pane p9 --px -170",
    ]


def test_realtime_stats_refill_after_restart_adds_no_second_widget(
    tmp_path: Path,
) -> None:
    env, log, task = _quota_stubs(tmp_path, start_with_tab=True)
    for _ in range(2):
        subprocess.run(
            ["bash", str(task)], env=env, capture_output=True, text=True, check=True
        )
    calls = log.read_text(encoding="utf-8").splitlines()
    assert sum(c.startswith("hc run") for c in calls) == 1
    assert not any("pane.split" in c for c in calls)
    # The refilled board lands right of the widget: swap it back left, then reset the widths
    # (Herdr gave the dead board's width to its left neighbour). No 100px nudge any more.
    assert [c for c in calls if c.startswith(("do pane.swap", "do pane.resize"))] == [
        "do pane.swap --pane p9 --direction left",
        "do pane.resize --direction left --pane p9 --px 100000",
        "do pane.resize --direction right --pane p9 --px 100000",
        "do pane.resize --direction left --pane p9 --px -260",
        "do pane.resize --direction right --pane p9 --px -170",
    ]
    assert not any(c.endswith("--px 100") for c in calls)


def test_realtime_stats_concurrent_runs_add_one_widget(tmp_path: Path) -> None:
    # ls is slow until a tab exists, so both runs would see "no tab" without the lock.
    env, log, task = _quota_stubs(tmp_path, start_with_tab=False, ls_delay="0.4")
    procs = [
        subprocess.Popen(
            ["bash", str(task)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    for proc in procs:
        _out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err
    calls = log.read_text(encoding="utf-8").splitlines()
    assert sum(c.startswith("do tab.new") for c in calls) == 1
    assert sum(c.startswith("do pane.split") for c in calls) == 1


def test_agy_statusline_atomic_output_cache_and_sub25ms_latency(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    cid = "12345678-abcd-ef01-2345-6789abcdef01"
    swarm_dir = (
        fake_home
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / cid
        / ".system_generated"
        / "swarm"
    )
    swarm_dir.mkdir(parents=True)
    (swarm_dir / "swarm.json").write_text(
        json.dumps({"title": "Phase 13 UI"}), encoding="utf-8"
    )
    (swarm_dir / "members.json").write_text(
        json.dumps(
            {
                "members": {
                    "w1": {"phase": "WORKING", "killed": False},
                    "w2": {"phase": "WAITING", "killed": False},
                    "w3": {"phase": "KILLED", "killed": True},
                }
            }
        ),
        encoding="utf-8",
    )

    ws_dir = tmp_path / "workspace"
    (ws_dir / ".planning").mkdir(parents=True)
    (ws_dir / ".planning" / ".active_plan").write_text(
        "2026-11-24-phase13-stats-ui\n", encoding="utf-8"
    )

    cache_home = tmp_path / "cache"
    quota_cache = cache_home / "herdr-usage-limits" / "antigravity.json"
    payload = json.dumps(
        {
            "conversation_id": cid,
            "model": {
                "id": "gemini-4-hydrogen-high",
                "display_name": "Gemini 4 Hydrogen (High)",
                "effort": "high",
            },
            "agent_state": "working",
            "cycle_mode": "auto",
            "plan_tier": "Ultra",
            "terminal_width": 120,
            "context_window": {
                "context_window_size": 1048576,
                "used_percentage": 24.22,
                "current_usage": {
                    "input_tokens": 200000,
                    "cache_read_input_tokens": 54000,
                    "cache_creation_input_tokens": 0,
                },
            },
            "quota": {
                "gemini-5h": {
                    "remaining_fraction": 0.65,
                    "reset_time": "2026-11-30T20:00:00Z",
                }
            },
            "cost": {"total_usd": 0.42},
        }
    )

    env = {
        "HOME": str(fake_home),
        "XDG_CACHE_HOME": str(cache_home),
        "HERDR_USAGE_AGY_CACHE": str(quota_cache),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    }

    res = subprocess.run(
        [str(AGY_STATUSLINE)],
        cwd=ws_dir,
        env=env,
        input=payload,
        capture_output=True,
        text=True,
        check=True,
    )
    line = res.stdout.strip()
    assert "[working]" in line
    assert "Gemini 4 Hydrogen (High)" in line
    assert "254k/~508k" in line
    assert "50%" in line
    assert "~254k left" in line
    assert "q:65%" in line
    assert "swarm:1w/1i" in line
    assert "plan:2026-11-24-phase13-stats-ui" in line

    sess_file = cache_home / "usage-telemetry" / "agy-sessions" / f"{cid}.json"
    assert sess_file.is_file()
    sess_model = AgySessionStatus.model_validate(
        json.loads(sess_file.read_text(encoding="utf-8"))
    )
    assert sess_model.compaction_limit == 508000
    assert sess_model.used_tokens == 254000
    assert sess_model.compaction_headroom_tokens == 254000
    assert sess_model.swarm_working == 1
    assert sess_model.swarm_idle == 1
    assert sess_model.plan_id == "2026-11-24-phase13-stats-ui"

    # Monotonic quota merge keeps lower remaining_fraction for the same reset_time.
    higher_frac_payload = json.dumps(
        {
            "conversation_id": cid,
            "model": {"id": "gemini-4-hydrogen-high"},
            "quota": {
                "gemini-5h": {
                    "remaining_fraction": 0.90,
                    "reset_time": "2026-11-30T20:00:00Z",
                }
            },
        }
    )
    subprocess.run(
        [str(AGY_STATUSLINE)],
        cwd=ws_dir,
        env=env,
        input=higher_frac_payload,
        capture_output=True,
        text=True,
        check=True,
    )
    merged_q = json.loads(quota_cache.read_text(encoding="utf-8"))
    assert merged_q["quota"]["gemini-5h"]["remaining_fraction"] == 0.65

    # Benchmark latency across 10 invocations:
    # - Always verify the median call's child CPU time (user+sys) < 25ms. Contention (cache and
    #   TLB misses, SMT sharing, frequency drops) inflates a few calls, which skews a mean but
    #   not the median, while a regression on most calls raises the median.
    # - In isolated runs (no PYTEST_XDIST_WORKER), strictly require wall-clock median < 25ms.
    # - Under parallel xdist load, allow OS scheduler jitter up to 75ms wall-clock median.
    timings_ms: list[float] = []
    cpu_ms: list[float] = []
    load_before = os.getloadavg()[0]
    for _ in range(10):
        ru_before = resource.getrusage(resource.RUSAGE_CHILDREN)
        t0 = time.perf_counter()
        subprocess.run(
            [str(AGY_STATUSLINE)],
            cwd=ws_dir,
            env=env,
            input=payload,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            check=True,
        )
        timings_ms.append((time.perf_counter() - t0) * 1000.0)
        ru_after = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpu_ms.append(
            (
                (ru_after.ru_utime - ru_before.ru_utime)
                + (ru_after.ru_stime - ru_before.ru_stime)
            )
            * 1000.0
        )
    cpu_per_call_ms = sorted(cpu_ms)[len(cpu_ms) // 2]
    timings_ms.sort()
    median_ms = timings_ms[len(timings_ms) // 2]
    assert cpu_per_call_ms < 25.0, (
        f"agy-statusline median-call child CPU {cpu_per_call_ms:.2f}ms >= 25ms ({cpu_ms})"
    )
    # The wall-clock median catches blocking latency (sleeps, I/O) that CPU time cannot
    # see, but it only means something on a quiet host. Above 0.7 load per core the
    # scheduler sets the latency, so say so loudly and rely on the CPU bound alone.
    # CI (quiet hosted runners) always enforces it, so it is the guaranteed gate.
    load = max(load_before, os.getloadavg()[0])
    if not os.environ.get("CI") and load > 0.7 * (os.cpu_count() or 1):
        warnings.warn(
            f"agy-statusline wall-clock assertion skipped: load {load:.1f} on "
            f"{os.cpu_count()} cores (median was {median_ms:.1f}ms)",
            stacklevel=1,
        )
        return
    if os.environ.get("PYTEST_XDIST_WORKER"):
        assert median_ms < 75.0, (
            f"agy-statusline parallel wall median {median_ms:.2f}ms >= 75ms ({timings_ms})"
        )
    else:
        assert median_ms < 25.0, (
            f"agy-statusline isolated wall median {median_ms:.2f}ms >= 25ms ({timings_ms})"
        )


def test_env_stats_schema_first_collector_and_cli(tmp_path: Path) -> None:
    cache_home = tmp_path / "cache"
    sess_dir = cache_home / "usage-telemetry" / "agy-sessions"
    sess_dir.mkdir(parents=True)
    (sess_dir / "cid-1.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-1",
                "updated_at": 1764000000,
                "model_id": "gemini-4-hydrogen-high",
                "model_display_name": "Gemini 4 Hydrogen (High)",
                "agent_state": "working",
                "context_window_size": 1048576,
                "used_tokens": 254000,
                "used_percentage": 24.2,
                "compaction_limit": 508000,
                "compaction_used_percentage": 50.0,
                "compaction_headroom_tokens": 254000,
                "swarm_working": 2,
                "swarm_idle": 1,
                "swarm_total": 3,
                "plan_id": "2026-11-24-phase13-stats-ui",
            }
        ),
        encoding="utf-8",
    )

    herdr_home = tmp_path / "herdr"
    (herdr_home / "mods" / "env-stats").mkdir(parents=True)
    (herdr_home / "mods" / "env-stats" / "main.js").write_text(
        "// mod", encoding="utf-8"
    )

    resp = collect_env_stats(
        cache_home=cache_home,
        herdr_home=herdr_home,
        remote_states={EnvTargetName.PC: EnvTargetState.READY},
    )
    assert resp.rc == 0
    assert resp.returns[0].code == EnvStatsReturnCode.RET_OK
    assert len(resp.environments) == 5
    assert resp.agy_sessions[0].conversation_id == "cid-1"
    assert resp.herdr.env_stats_installed is True
    assert resp.herdr.usage_limits_installed is False

    # Corrupt session file triggers RET_PARTIAL cleanly without raising.
    (sess_dir / "broken.json").write_text("{not-json", encoding="utf-8")
    partial = collect_env_stats(cache_home=cache_home, herdr_home=herdr_home)
    assert partial.rc == 1
    assert partial.returns[0].code == EnvStatsReturnCode.RET_PARTIAL
    assert len(partial.errors) == 1

    # Remove broken file and verify tasks/env/stats --json CLI.
    (sess_dir / "broken.json").unlink()
    cli_res = subprocess.run(
        ["bash", str(TASKS_DIR / "env" / "stats")],
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "usage_cache_home": str(cache_home),
            "usage_herdr_home": str(herdr_home),
            "usage_json": "true",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    validated = EnvStatsSnapshotResponse.model_validate(json.loads(cli_res.stdout))
    assert validated.rc == 0
    assert validated.agy_sessions[0].compaction_headroom_tokens == 254000


_FLOCK_HOLDER = """
import fcntl, sys, time
handle = open(sys.argv[1], "a")
fcntl.flock(handle, fcntl.LOCK_EX)
print("held", flush=True)
time.sleep(60)
"""


def test_realtime_stats_waits_for_live_holder_then_runs_after_it_dies(
    tmp_path: Path,
) -> None:
    env, log, task = _quota_stubs(tmp_path, start_with_tab=False)
    lock = Path(env["HOME"]) / ".local" / "state" / "env-board" / "quotas-tab.lock"
    lock.parent.mkdir(parents=True)
    holder = subprocess.Popen(
        [sys.executable, "-I", "-c", _FLOCK_HOLDER, str(lock)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        blocked = subprocess.run(
            ["bash", str(task)],
            env={**env, "HERDR_QUOTAS_LOCK_WAIT_S": "1"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert blocked.returncode == 1 and "holds" in blocked.stderr
        assert "tab.new" not in log.read_text(encoding="utf-8")
    finally:
        holder.kill()  # SIGKILL: the kernel must drop the lock with the process
        holder.wait()
    subprocess.run(
        ["bash", str(task)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    calls = log.read_text(encoding="utf-8").splitlines()
    assert sum(c.startswith("do tab.new") for c in calls) == 1


def test_realtime_stats_leftover_lock_file_does_not_block(tmp_path: Path) -> None:
    env, log, task = _quota_stubs(tmp_path, start_with_tab=False)
    lock = Path(env["HOME"]) / ".local" / "state" / "env-board" / "quotas-tab.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("", encoding="utf-8")
    subprocess.run(
        ["bash", str(task)],
        env={**env, "HERDR_QUOTAS_LOCK_WAIT_S": "1"},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert "do tab.new" in log.read_text(encoding="utf-8")
