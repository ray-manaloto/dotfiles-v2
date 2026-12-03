"""Offline unit tests and latency benchmarks for Step 4 UI/TUI, Herdr mods, statusLine, and dead Codex [otel] cleanup."""

from __future__ import annotations

import json
import os
import re
import resource
import shutil
import stat
import subprocess
import sys
import time
import tomllib
import warnings
from pathlib import Path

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
    cfg_txt = (
        REPO_ROOT / "unix" / "home" / ".config" / "mise" / "config.toml"
    ).read_text(encoding="utf-8")
    cfg = tomllib.loads(cfg_txt)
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


# herdr-app check spawns an isolated launchd checker job that must connect within 30s. On a
# saturated Mac, launchd can leave the job parked in xpcproxy (spawned, never exited) past that
# deadline, before the mod is evaluated. Only that exact signature counts as "never evaluated";
# a worker that started and exited, or any verdict about the mod, stays a failure.
_HERDR_PARKED_CHECKER = re.compile(
    r"isolated checker failed: .*connect \(\d+ seconds, job spawned\): checker job did not "
    r"connect before its deadline; state = xpcproxy; .*last exit code = \(never exited\)"
)


def herdr_check_parked(returncode: int, output: str) -> bool:
    """True when herdr-app check failed only because its checker job never left xpcproxy.

    Every non-blank output line must be the parked diagnostic, so a mod error printed
    alongside it is reported instead of being retried or skipped.
    """
    lines = [line for line in output.splitlines() if line.strip()]
    return (
        returncode != 0
        and bool(lines)
        and all(_HERDR_PARKED_CHECKER.search(line) for line in lines)
    )


def test_herdr_check_parked_signature() -> None:
    parked = (
        "herdr-app: isolated checker failed: gui/501/dev.herdr.check.1.2: connect (30 seconds, "
        "job spawned): checker job did not connect before its deadline; state = xpcproxy; "
        "runs = 1; pid = 9; last exit code = (never exited)"
    )
    assert herdr_check_parked(1, parked)
    assert not herdr_check_parked(0, parked)
    crashed = parked.replace("state = xpcproxy", "state = exited").replace(
        "(never exited)", "1"
    )
    assert not herdr_check_parked(1, crashed)
    assert not herdr_check_parked(1, "herdr-app: mod env-stats: invalid place")
    # A parked line next to a real mod error is a mod failure, never a retry or skip.
    assert not herdr_check_parked(
        1, "herdr-app: mod env-stats: invalid place\n" + parked
    )
    assert not herdr_check_parked(1, parked + "\nerror: mod.json: unknown key")
    assert herdr_check_parked(1, "\n" + parked + "\n")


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
    out = ""
    for _attempt in range(2):
        chk = subprocess.run(
            ["herdr-app", "check", str(chk_mod_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        out = chk.stderr + chk.stdout
        if not herdr_check_parked(chk.returncode, out):
            assert chk.returncode == 0, out
            return
    # Parked twice. Waive it only for an overloaded local run; under CI or normal load it fails.
    load = os.getloadavg()[0]
    cores = os.cpu_count() or 1
    assert not os.environ.get("CI") and load > 0.7 * cores, out
    # CI runs on Linux and cannot give a verdict, so a change to the mod itself must get one here.
    mod_rel = mod_dir.relative_to(REPO_ROOT).as_posix()
    changed = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "diff", "--quiet", "origin/main", "--", mod_rel],
        capture_output=True,
        check=False,
    )
    # copytree also copies untracked and ignored files, which `git diff` does not see.
    extra = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "--others", "-z", "--", mod_rel],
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
    # Never a silent pass: the mod was not evaluated. Warn (shown in the default summary), then skip.
    reason = (
        f"herdr-app checker parked in xpcproxy twice at load {load:.1f} on {cores} cores; "
        f"mod not evaluated: {out.strip()[:200]}"
    )
    warnings.warn(reason, stacklevel=1)
    pytest.skip(reason)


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
    shutil.copytree(mod_dir.parent / "disk-stats", herdr_home / "mods" / "disk-stats")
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
    # - Always verify child CPU time (user+sys) < 25ms/call (contention-invariant).
    # - In isolated runs (no PYTEST_XDIST_WORKER), strictly require wall-clock median < 25ms.
    # - Under parallel xdist load, allow OS scheduler jitter up to 75ms wall-clock median.
    timings_ms: list[float] = []
    load_before = os.getloadavg()[0]
    ru_before = resource.getrusage(resource.RUSAGE_CHILDREN)
    for _ in range(10):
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
    cpu_per_call_ms = (
        (ru_after.ru_utime - ru_before.ru_utime)
        + (ru_after.ru_stime - ru_before.ru_stime)
    ) * 100.0
    timings_ms.sort()
    median_ms = timings_ms[len(timings_ms) // 2]
    assert cpu_per_call_ms < 25.0, (
        f"agy-statusline child CPU {cpu_per_call_ms:.2f}ms >= 25ms"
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
