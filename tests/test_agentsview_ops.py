"""agentsview:status/upgrade/maintenance -- daemon coordination, dry-run default, parity verify."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
STATUS = REPO / "unix/home/.config/mise/tasks/agentsview/status"
UPGRADE = REPO / "unix/home/.config/mise/tasks/agentsview/upgrade"
MAINTENANCE = REPO / "unix/home/.config/mise/tasks/agentsview/maintenance"
MIRRORS = REPO / "unix/home/.config/mise/tasks/maintenance/mirror-retention"
SHELL = "/bin/bash" if Path("/bin/bash").exists() else "bash"

FAKE_AGENTSVIEW = """#!/usr/bin/env bash
{ for a in "$@"; do printf " %q" "$a"; done; printf "\\n"; } >>"${FAKE_LOG:?}"
state="${FAKE_STATE:?}"
if [[ "$*" == *"--version"* ]]; then echo "agentsview v${FAKE_INSTALLED_VERSION:-0.51.0} (fake)"; exit 0; fi
if [[ "$*" == *"daemon status"* ]]; then
  if [[ ${FAKE_STATUS_FAIL:-0} == 1 ]]; then echo "boom: cannot read runtime records" >&2; exit 1; fi
  if [[ ${FAKE_STATUS_FAIL_AFTER_STOP:-0} == 1 && ! -s ${state} && -e ${state}.stopped ]]; then echo "boom: runtime records unreadable" >&2; exit 1; fi
  if [[ -s ${state} ]]; then
    read -r running_version <"${state}"
    echo "agentsview running at http://127.0.0.1:8082"
    echo "  pid:     1234"
    echo "  version: v${running_version}"
  else
    echo "No agentsview daemon is running."
  fi
  exit 0
fi
if [[ "$*" == *"daemon restart"* || "$*" == *"daemon start"* ]]; then
  if [[ ${FAKE_START_FAIL:-0} == 1 ]]; then exit 1; fi
  echo "${FAKE_INSTALLED_VERSION:-0.51.0}" >"${state}"; exit 0
fi
if [[ "$*" == *"daemon stop"* ]]; then
  if [[ ${FAKE_STOP_FAIL:-0} == 1 ]]; then [[ ${FAKE_STOP_KEEP:-0} == 1 ]] || { : >"${state}"; : >"${state}.stopped"; }; exit 1; fi
  : >"${state}"; exit 0
fi
exit 0
"""

FAKE_MISE = """#!/usr/bin/env bash
{ printf "NO_DAEMON=%s" "${AGENTSVIEW_NO_DAEMON:-0}"; for a in "$@"; do printf " %q" "$a"; done; printf "\\n"; } >>"${FAKE_LOG:?}"
if [[ "$*" == *"which"* ]]; then
  [[ ${FAKE_WHICH_FAIL:-0} == 1 ]] && exit 1
  printf '%s\\n' "${FAKE_AGENTSVIEW:?}"; exit 0
fi
if [[ "$*" == *"current github:kenn-io/agentsview"* ]]; then echo "${FAKE_PIN:-0.51.0}"; exit 0; fi
exit 0
"""


def _env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("agentsview", FAKE_AGENTSVIEW), ("mise", FAKE_MISE)):
        path = bin_dir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    return {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(home),
        "FAKE_LOG": str(tmp_path / "calls.log"),
        "FAKE_STATE": str(tmp_path / "daemon.state"),
        "FAKE_AGENTSVIEW": str(bin_dir / "agentsview"),
        "MISE_DATA_DIR": str(home / ".local/share/mise"),
        "NO_PROXY": os.environ.get("NO_PROXY", ""),
    }


def _run(
    task: Path, env: dict[str, str], **usage: str
) -> subprocess.CompletedProcess[str]:
    # mise parses the #USAGE spec and passes flags as usage_* env vars; mirror that here.
    run_env = dict(env, **{f"usage_{key}": value for key, value in usage.items()})
    return subprocess.run(
        [SHELL, str(task)],
        env=run_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _calls(env: dict[str, str]) -> list[str]:
    log = Path(env["FAKE_LOG"])
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_status_prints_version_daemon_and_disk(tmp_path: Path) -> None:
    env = _env(tmp_path)
    Path(env["FAKE_STATE"]).write_text("0.51.0\n", encoding="utf-8")
    proc = _run(STATUS, env)
    assert proc.returncode == 0, proc.stderr
    assert "agentsview v0.51.0 (fake)" in proc.stdout
    assert "pin:     0.51.0" in proc.stdout
    assert "version: v0.51.0" in proc.stdout
    assert any("daemon status" in call for call in _calls(env))


def test_upgrade_check_reports_drift_without_restart(tmp_path: Path) -> None:
    env = _env(tmp_path)
    Path(env["FAKE_STATE"]).write_text("0.50.0\n", encoding="utf-8")
    proc = _run(UPGRADE, env)
    assert proc.returncode == 1
    assert "out of sync" in proc.stderr
    assert not any("daemon restart" in call for call in _calls(env))


def test_upgrade_apply_restarts_and_verifies(tmp_path: Path) -> None:
    env = _env(tmp_path)
    Path(env["FAKE_STATE"]).write_text("0.50.0\n", encoding="utf-8")
    proc = _run(UPGRADE, env, apply="true")
    assert proc.returncode == 0, proc.stderr
    assert "restarted: the daemon now reports v0.51.0" in proc.stdout
    assert any("daemon restart" in call for call in _calls(env))


def test_upgrade_without_daemon_never_starts_one(tmp_path: Path) -> None:
    env = _env(tmp_path)
    proc = _run(UPGRADE, env, apply="true")
    assert proc.returncode == 0, proc.stderr
    assert "nothing to restart" in proc.stdout
    assert not any(
        "daemon start" in call or "daemon restart" in call for call in _calls(env)
    )


def test_maintenance_defaults_to_dry_run(tmp_path: Path) -> None:
    env = _env(tmp_path)
    Path(env["FAKE_STATE"]).write_text("0.51.0\n", encoding="utf-8")
    proc = _run(MAINTENANCE, env)
    assert proc.returncode == 0, proc.stderr
    calls = _calls(env)
    assert any(
        "run maintenance:agentsview-retention --days 90 --dry-run" in c for c in calls
    )
    assert not any("daemon stop" in c for c in calls)


def test_maintenance_apply_stops_then_restarts_the_daemon(tmp_path: Path) -> None:
    env = _env(tmp_path)
    Path(env["FAKE_STATE"]).write_text("0.51.0\n", encoding="utf-8")
    proc = _run(MAINTENANCE, env, apply="true")
    assert proc.returncode == 0, proc.stderr
    calls = _calls(env)
    stop = next(i for i, c in enumerate(calls) if "daemon stop" in c)
    prune = next(
        i
        for i, c in enumerate(calls)
        if "maintenance:agentsview-retention --days 90 --apply" in c
    )
    start = next(i for i, c in enumerate(calls) if "daemon start" in c)
    assert stop < prune < start, calls


def _aged(path: Path, days: int) -> None:
    """Create `path` as a file last modified `days` days ago."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    ago = days * 24 * 3600
    os.utime(path, (path.stat().st_atime - ago, path.stat().st_mtime - ago))


def _mirror_env(tmp_path: Path) -> dict[str, str]:
    env = dict(_env(tmp_path), DOTFILES_MIRROR_RETENTION_DAYS="30")
    # An agentsview config with no remote hosts: every host mirror is of a retired host.
    (Path(env["HOME"]) / ".agentsview").mkdir(parents=True, exist_ok=True)
    (Path(env["HOME"]) / ".agentsview/config.toml").write_text("", encoding="utf-8")
    return env


def _fake_gio(env: dict[str, str], body: str) -> None:
    gio = Path(env["PATH"].split(os.pathsep)[0]) / "gio"
    gio.write_text("#!/usr/bin/env bash\n" + body + "\n", encoding="utf-8")
    gio.chmod(0o755)


@pytest.mark.parametrize("apply", [False, True])
def test_maintenance_runs_the_mirror_leaf_only_with_the_flag(
    tmp_path: Path, apply: bool
) -> None:
    env = _env(tmp_path)
    flags = {"apply": "true"} if apply else {}
    without = _run(MAINTENANCE, env, **flags)
    assert without.returncode == 0, without.stderr
    assert not any("mirror-retention" in c for c in _calls(env))

    with_flag = _run(MAINTENANCE, env, mirrors="true", **flags)
    assert with_flag.returncode == 0, with_flag.stderr
    (leaf,) = [c for c in _calls(env) if "mirror-retention" in c]
    assert leaf.endswith(
        "run maintenance:mirror-retention " + ("--apply" if apply else "--dry-run")
    )


def test_mirror_retention_previews_a_stale_host_mirror_by_default(
    tmp_path: Path,
) -> None:
    env = _mirror_env(tmp_path)
    mirror = Path(env["HOME"]) / ".agentsview/remote-mirrors/mac-dead"
    _aged(mirror / "sessions.db", 40)
    preview = _run(MIRRORS, env)
    assert preview.returncode == 0, preview.stderr
    assert "would move" in preview.stdout
    assert "mac-dead" in preview.stdout
    assert mirror.is_dir()


def test_upgrade_check_wins_over_apply(tmp_path: Path) -> None:
    env = _env(tmp_path)
    Path(env["FAKE_STATE"]).write_text("0.50.0\n", encoding="utf-8")
    proc = _run(UPGRADE, env, check="true", apply="true")
    assert proc.returncode == 1
    assert not any("daemon restart" in call for call in _calls(env))


def test_maintenance_sets_no_daemon_for_the_retention_run(tmp_path: Path) -> None:
    env = _env(tmp_path)
    proc = _run(MAINTENANCE, env)
    assert proc.returncode == 0, proc.stderr
    retention = next(c for c in _calls(env) if "maintenance:agentsview-retention" in c)
    assert retention.startswith("NO_DAEMON=1")


@pytest.mark.parametrize("days", ["", "soon", "0", "36501"])
def test_mirror_retention_refuses_a_missing_or_bad_setting(
    tmp_path: Path, days: str
) -> None:
    env = dict(_env(tmp_path), DOTFILES_MIRROR_RETENTION_DAYS=days)
    proc = _run(MIRRORS, env)
    assert proc.returncode == 2
    assert "DOTFILES_MIRROR_RETENTION_DAYS" in proc.stderr


def test_mirror_retention_skips_a_host_without_mirrors(tmp_path: Path) -> None:
    proc = _run(MIRRORS, _mirror_env(tmp_path), apply="true")
    assert proc.returncode == 0, proc.stderr
    assert "SKIP: mirror-retention" in proc.stdout


def test_mirror_retention_trashes_whole_stale_units_and_keeps_live_ones(
    tmp_path: Path,
) -> None:
    env = _mirror_env(tmp_path)
    home = Path(env["HOME"])
    hub = home / ".local/state/pc-hub"
    stale_project = hub / "mac-claude/projects/-Users-x-old"
    _aged(stale_project / "a.jsonl", 40)
    _aged(stale_project / "a/subagents/b.jsonl", 45)
    live_project = hub / "mac-claude/projects/-Users-x-new"
    _aged(live_project / "old.jsonl", 40)
    _aged(live_project / "fresh.jsonl", 2)  # one recent file keeps the whole project
    stale_day = hub / "mac-codex/sessions/2026/09/01"
    _aged(stale_day / "rollout-1.jsonl", 100)
    live_day = hub / "mac-codex/sessions/2026/12/19"
    _aged(live_day / "rollout-2.jsonl", 1)
    live_host = home / ".agentsview/remote-mirrors/mac-live"
    _aged(
        live_host / "old/session.jsonl", 200
    )  # a live host mirror is never thinned file by file
    _aged(live_host / "new/session.jsonl", 0)
    _fake_gio(env, 'printf "%s\\0" "$2" >>"${FAKE_LOG:?}.gio"')

    proc = _run(MIRRORS, env, apply="true")
    assert proc.returncode == 0, proc.stderr
    trashed = Path(env["FAKE_LOG"] + ".gio").read_bytes().split(b"\0")[:-1]
    assert sorted(trashed) == sorted(
        [str(stale_project).encode(), str(stale_day).encode()]
    )
    assert "2 unit(s) with no file newer than 30 days, 3 kept (applied)" in proc.stdout


def test_mirror_retention_never_trashes_a_configured_host_however_quiet(
    tmp_path: Path,
) -> None:
    # agentsview re-fetches every absent file of a configured host (MirrorDir: "mac" -> mac-348a629f).
    env = _mirror_env(tmp_path)
    home = Path(env["HOME"])
    (home / ".agentsview").mkdir(parents=True, exist_ok=True)
    (home / ".agentsview/config.toml").write_text(
        '[[remote_hosts]]\nhost = "mac"\ntransport = "ssh"\n', encoding="utf-8"
    )
    _aged(home / ".agentsview/remote-mirrors/mac-348a629f/old/s.jsonl", 200)
    retired = home / ".agentsview/remote-mirrors/old-box-0a1b2c3d"
    _aged(retired / "s.jsonl", 200)
    _fake_gio(env, 'printf "%s\\0" "$2" >>"${FAKE_LOG:?}.gio"')

    proc = _run(MIRRORS, env, apply="true")
    assert proc.returncode == 0, proc.stderr
    trashed = Path(env["FAKE_LOG"] + ".gio").read_bytes().split(b"\0")[:-1]
    assert trashed == [str(retired).encode()]


@pytest.mark.parametrize("config", ["unreadable", "missing"])
def test_mirror_retention_keeps_every_host_mirror_when_the_config_is_unreadable(
    tmp_path: Path, config: str
) -> None:
    env = _mirror_env(tmp_path)
    home = Path(env["HOME"])
    (home / ".agentsview").mkdir(parents=True, exist_ok=True)
    if config == "missing":
        (home / ".agentsview/config.toml").unlink()
    else:
        (home / ".agentsview/config.toml").write_text(
            "[[remote_hosts]\n", encoding="utf-8"
        )
    _aged(home / ".agentsview/remote-mirrors/old-box-0a1b2c3d/s.jsonl", 200)
    _fake_gio(env, 'printf "%s\\0" "$2" >>"${FAKE_LOG:?}.gio"')

    proc = _run(MIRRORS, env, apply="true")
    assert proc.returncode == 1
    assert "keeping every host mirror" in proc.stderr
    assert not Path(env["FAKE_LOG"] + ".gio").exists()


def test_mirror_retention_check_fails_on_a_stale_unit_and_moves_nothing(
    tmp_path: Path,
) -> None:
    env = _mirror_env(tmp_path)
    hub = Path(env["HOME"]) / ".local/state/pc-hub"
    _aged(hub / "mac-claude/projects/-Users-x-new/a.jsonl", 1)
    ok = _run(MIRRORS, env, check="true")
    assert ok.returncode == 0, ok.stderr
    assert "0 unit(s)" in ok.stdout and "(check)" in ok.stdout

    stale = hub / "mac-claude/projects/-Users-x-old"
    _aged(stale / "a.jsonl", 40)
    _fake_gio(env, 'printf "%s\\0" "$2" >>"${FAKE_LOG:?}.gio"')
    red = _run(MIRRORS, env, check="true", apply="true")
    assert red.returncode == 1
    assert f"{stale} has no file newer than 30 days" in red.stderr
    assert stale.is_dir()
    assert not Path(env["FAKE_LOG"] + ".gio").exists()


def test_mirror_retention_apply_uses_gio(tmp_path: Path) -> None:
    env = _mirror_env(tmp_path)
    _aged(Path(env["HOME"]) / ".agentsview/remote-mirrors/mac-dead/sessions.db", 40)
    _fake_gio(
        env, 'printf " %q" "$@" >>"${FAKE_LOG:?}"; printf "\\n" >>"${FAKE_LOG:?}"'
    )
    proc = _run(MIRRORS, env, apply="true")
    assert proc.returncode == 0, proc.stderr
    assert any("trash" in call and "mac-dead" in call for call in _calls(env))
    assert "moved" in proc.stdout


def test_mirror_retention_apply_without_gio_fails_closed(tmp_path: Path) -> None:
    env = _mirror_env(tmp_path)
    mirror = Path(env["HOME"]) / ".agentsview/remote-mirrors/mac-dead"
    _aged(mirror / "sessions.db", 40)
    if shutil.which("gio", path=env["PATH"]):
        pytest.skip(
            "gio is installed here; the missing-gio branch needs a host without it"
        )
    proc = _run(MIRRORS, env, apply="true")
    assert proc.returncode == 1
    assert "gio is unavailable" in proc.stderr
    assert mirror.is_dir()


def test_upgrade_does_not_treat_a_prerelease_as_the_final_release(
    tmp_path: Path,
) -> None:
    env = _env(tmp_path)
    Path(env["FAKE_STATE"]).write_text("0.51.0-rc1\n", encoding="utf-8")
    proc = _run(UPGRADE, env)
    assert proc.returncode == 1
    assert "out of sync" in proc.stderr


def test_upgrade_does_not_treat_two_unparsable_versions_as_equal(
    tmp_path: Path,
) -> None:
    env = _env(tmp_path)
    env["FAKE_INSTALLED_VERSION"] = "unknown"
    Path(env["FAKE_STATE"]).write_text("unknown\n", encoding="utf-8")
    proc = _run(UPGRADE, env)
    assert proc.returncode == 1
    assert "out of sync" in proc.stderr


def test_status_fallback_uses_the_pin_not_the_newest_install(tmp_path: Path) -> None:
    env = _env(tmp_path)
    installs = Path(env["MISE_DATA_DIR"]) / "installs/github-kenn-io-agentsview"
    for version in ("0.50.0", "0.51.0"):
        path = installs / version / "agentsview"
        path.parent.mkdir(parents=True)
        path.write_text(FAKE_AGENTSVIEW, encoding="utf-8")
        path.chmod(0o755)
    env["FAKE_WHICH_FAIL"] = "1"
    env["FAKE_PIN"] = "0.50.0"
    proc = _run(STATUS, env)
    assert proc.returncode == 0, proc.stderr
    assert f"binary:  {installs}/0.50.0/agentsview" in proc.stdout


def test_upgrade_reports_a_status_inspection_error(tmp_path: Path) -> None:
    env = _env(tmp_path)
    env["FAKE_STATUS_FAIL"] = "1"
    proc = _run(UPGRADE, env, apply="true")
    assert proc.returncode == 1
    assert "cannot inspect the daemon" in proc.stderr
    assert not any("daemon restart" in call for call in _calls(env))


def test_maintenance_recovers_after_a_partial_stop_failure(tmp_path: Path) -> None:
    env = _env(tmp_path)
    Path(env["FAKE_STATE"]).write_text("0.51.0\n", encoding="utf-8")
    env["FAKE_STOP_FAIL"] = "1"  # the stop empties the state, then reports an error
    proc = _run(MAINTENANCE, env, apply="true")
    assert proc.returncode == 0, proc.stderr
    calls = _calls(env)
    assert any("daemon stop" in call for call in calls)
    assert any("daemon start" in call for call in calls)


def test_maintenance_aborts_when_a_failed_stop_leaves_the_daemon(
    tmp_path: Path,
) -> None:
    env = _env(tmp_path)
    Path(env["FAKE_STATE"]).write_text("0.51.0\n", encoding="utf-8")
    env["FAKE_STOP_FAIL"] = "1"
    env["FAKE_STOP_KEEP"] = "1"
    proc = _run(MAINTENANCE, env, apply="true")
    assert proc.returncode == 1
    assert "unverified after a failed stop" in proc.stderr
    assert not any("maintenance:agentsview-retention" in call for call in _calls(env))
    assert not any("daemon start" in call for call in _calls(env))


def test_maintenance_fails_closed_on_a_status_inspection_error(tmp_path: Path) -> None:
    env = _env(tmp_path)
    env["FAKE_STATUS_FAIL"] = "1"
    proc = _run(MAINTENANCE, env, apply="true")
    assert proc.returncode == 1
    assert "cannot inspect the daemon" in proc.stderr
    assert not any("maintenance:agentsview-retention" in call for call in _calls(env))


def test_maintenance_aborts_when_the_post_stop_check_fails(tmp_path: Path) -> None:
    env = _env(tmp_path)
    Path(env["FAKE_STATE"]).write_text("0.51.0\n", encoding="utf-8")
    env["FAKE_STOP_FAIL"] = "1"
    env["FAKE_STATUS_FAIL_AFTER_STOP"] = "1"
    proc = _run(MAINTENANCE, env, apply="true")
    assert proc.returncode == 1
    assert "unverified after a failed stop" in proc.stderr
    assert not any("maintenance:agentsview-retention" in call for call in _calls(env))
    assert not any("daemon start" in call for call in _calls(env))


def test_maintenance_exits_nonzero_when_the_restart_fails(tmp_path: Path) -> None:
    env = _env(tmp_path)
    Path(env["FAKE_STATE"]).write_text("0.51.0\n", encoding="utf-8")
    env["FAKE_STOP_FAIL"] = "1"  # partial stop: state emptied, error returned
    env["FAKE_START_FAIL"] = "1"
    proc = _run(MAINTENANCE, env, apply="true")
    assert proc.returncode == 1
    assert "could not restart the daemon" in proc.stderr


def test_upgrade_does_not_treat_a_truncated_suffix_as_equal(tmp_path: Path) -> None:
    # "0.51.0-rc_1" truncates to "0.51.0-rc" under the token regex: not comparable to 0.51.0.
    env = _env(tmp_path)
    Path(env["FAKE_STATE"]).write_text("0.51.0-rc_1\n", encoding="utf-8")
    proc = _run(UPGRADE, env)
    assert proc.returncode == 1
    assert "out of sync" in proc.stderr


def test_mirror_retention_trashes_a_mirror_whose_name_has_a_newline(
    tmp_path: Path,
) -> None:
    env = _mirror_env(tmp_path)
    mirror = Path(env["HOME"]) / ".agentsview/remote-mirrors/mac\ndead"
    _aged(mirror / "sessions.db", 40)
    # NUL-delimited: the mirror path itself contains a newline.
    _fake_gio(env, 'printf "%s\\0" "$2" >>"${FAKE_LOG:?}.gio"')
    proc = _run(MIRRORS, env, apply="true")
    assert proc.returncode == 0, proc.stderr
    recorded = Path(env["FAKE_LOG"] + ".gio").read_bytes().split(b"\0")
    assert str(mirror).encode() in recorded, recorded


def test_mirror_retention_reports_a_failed_gio_trash(tmp_path: Path) -> None:
    env = _mirror_env(tmp_path)
    _aged(Path(env["HOME"]) / ".agentsview/remote-mirrors/mac-dead/sessions.db", 40)
    _fake_gio(env, "exit 1")
    proc = _run(MIRRORS, env, apply="true")
    assert proc.returncode == 1
    assert "could not move" in proc.stderr
    assert "moved" not in proc.stdout
