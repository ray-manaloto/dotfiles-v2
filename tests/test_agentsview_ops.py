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


def test_maintenance_prunes_a_stale_mirror_only_with_the_flag(tmp_path: Path) -> None:
    env = _env(tmp_path)
    mirror = Path(env["HOME"]) / ".agentsview/remote-mirrors/mac-dead"
    mirror.mkdir(parents=True)
    old = mirror / "sessions.db"
    old.write_text("x", encoding="utf-8")
    stale = 40 * 24 * 3600
    os.utime(old, (old.stat().st_atime - stale, old.stat().st_mtime - stale))

    without = _run(MAINTENANCE, env)
    assert without.returncode == 0, without.stderr
    assert "mac-dead" not in without.stdout

    preview = _run(MAINTENANCE, env, mirrors="true")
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


def test_maintenance_rejects_a_bad_mirror_days(tmp_path: Path) -> None:
    env = _env(tmp_path)
    proc = _run(MAINTENANCE, env, mirror_days="soon")
    assert proc.returncode == 2
    assert "--mirror-days must be a positive integer" in proc.stderr


def test_maintenance_mirrors_apply_uses_gio(tmp_path: Path) -> None:
    env = _env(tmp_path)
    mirror = Path(env["HOME"]) / ".agentsview/remote-mirrors/mac-dead"
    mirror.mkdir(parents=True)
    old = mirror / "sessions.db"
    old.write_text("x", encoding="utf-8")
    stale = 40 * 24 * 3600
    os.utime(old, (old.stat().st_atime - stale, old.stat().st_mtime - stale))
    fake_gio = Path(env["PATH"].split(os.pathsep)[0]) / "gio"
    fake_gio.write_text(
        '#!/usr/bin/env bash\nprintf " %q" "$@" >>"${FAKE_LOG:?}"\nprintf "\\n" >>"${FAKE_LOG:?}"\n',
        encoding="utf-8",
    )
    fake_gio.chmod(0o755)
    proc = _run(MAINTENANCE, env, mirrors="true", apply="true")
    assert proc.returncode == 0, proc.stderr
    assert any("trash" in call and "mac-dead" in call for call in _calls(env))
    assert "moved" in proc.stdout


def test_maintenance_mirrors_apply_without_gio_fails_closed(tmp_path: Path) -> None:
    env = _env(tmp_path)
    mirror = Path(env["HOME"]) / ".agentsview/remote-mirrors/mac-dead"
    mirror.mkdir(parents=True)
    old = mirror / "sessions.db"
    old.write_text("x", encoding="utf-8")
    stale = 40 * 24 * 3600
    os.utime(old, (old.stat().st_atime - stale, old.stat().st_mtime - stale))
    if shutil.which("gio", path=env["PATH"]):
        pytest.skip(
            "gio is installed here; the missing-gio branch needs a host without it"
        )
    proc = _run(MAINTENANCE, env, mirrors="true", apply="true")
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


def test_maintenance_trashes_a_mirror_whose_name_has_a_newline(tmp_path: Path) -> None:
    env = _env(tmp_path)
    mirror = Path(env["HOME"]) / ".agentsview/remote-mirrors/mac\ndead"
    mirror.mkdir(parents=True)
    old = mirror / "sessions.db"
    old.write_text("x", encoding="utf-8")
    stale = 40 * 24 * 3600
    os.utime(old, (old.stat().st_atime - stale, old.stat().st_mtime - stale))
    fake_gio = Path(env["PATH"].split(os.pathsep)[0]) / "gio"
    # NUL-delimited: the mirror path itself contains a newline.
    fake_gio.write_text(
        '#!/usr/bin/env bash\nprintf "%s\\0" "$2" >>"${FAKE_LOG:?}.gio"\n',
        encoding="utf-8",
    )
    fake_gio.chmod(0o755)
    proc = _run(MAINTENANCE, env, mirrors="true", apply="true")
    assert proc.returncode == 0, proc.stderr
    recorded = Path(env["FAKE_LOG"] + ".gio").read_bytes().split(b"\0")
    assert str(mirror).encode() in recorded, recorded


def test_maintenance_reports_a_failed_gio_trash(tmp_path: Path) -> None:
    env = _env(tmp_path)
    mirror = Path(env["HOME"]) / ".agentsview/remote-mirrors/mac-dead"
    mirror.mkdir(parents=True)
    old = mirror / "sessions.db"
    old.write_text("x", encoding="utf-8")
    stale = 40 * 24 * 3600
    os.utime(old, (old.stat().st_atime - stale, old.stat().st_mtime - stale))
    fake_gio = Path(env["PATH"].split(os.pathsep)[0]) / "gio"
    fake_gio.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    fake_gio.chmod(0o755)
    proc = _run(MAINTENANCE, env, mirrors="true", apply="true")
    assert proc.returncode == 1
    assert "could not move" in proc.stderr
    assert "moved" not in proc.stdout
