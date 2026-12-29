"""agentsview:status/upgrade/maintenance -- daemon coordination, dry-run default, parity verify."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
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
if [[ "$*" == *"daemon restart"* ]]; then
  echo "${FAKE_INSTALLED_VERSION:-0.51.0}" >"${state}"; exit 0
fi
if [[ "$*" == *"session list"* && ${FAKE_OLDER:-7} != unknown ]]; then
  # One session per page: the old ones, then one that started long ago and ended recently.
  n="${FAKE_OLDER:-7}"; [[ -e ${state}.pruned ]] && n="${FAKE_KEPT:-0}"
  all="$*" at=0; [[ ${all} =~ --cursor.([0-9]+) ]] && at="${BASH_REMATCH[1]}"
  if ((at < n)); then printf '{"total": 9, "sessions": [{"ended_at": "2001-01-01T00:00:00Z"}], "next_cursor": "%s"}' "$((at + 1))"
  else printf '{"total": 9, "sessions": [{"started_at": "2001-01-01T00:00:00Z", "ended_at": "2999-01-01T00:00:00Z"}]}'; fi
  exit 0
fi
if [[ "$*" == *"session prune"* ]]; then
  if [[ -s ${state} ]]; then echo "fatal: refusing to write directly" >&2; exit 1; fi
  : >"${state}.pruned"
  echo "${FAKE_PRUNED:-Found 7 sessions}"; exit "${FAKE_PRUNE_RC:-0}"
fi
if [[ "$*" == *"db compact"* ]]; then echo "${FAKE_COMPACT:-Reclaimed: 1 MB}"; exit "${FAKE_COMPACT_RC:-0}"; fi
exit 0
"""

FAKE_MISE = """#!/usr/bin/env bash
{ printf "NO_DAEMON=%s" "${AGENTSVIEW_NO_DAEMON:-0}"; for a in "$@"; do printf " %q" "$a"; done; printf "\\n"; } >>"${FAKE_LOG:?}"
if [[ "$*" == *"which"* ]]; then
  [[ ${FAKE_WHICH_FAIL:-0} == 1 ]] && exit 1
  printf '%s\\n' "${FAKE_AGENTSVIEW:?}"; exit 0
fi
if [[ "$*" == "run agentsview:maintenance"* ]]; then usage_days="$4" usage_scheduled=false usage_apply=true exec bash "${FAKE_TASK:?}"; fi
if [[ "$*" == *"current github:kenn-io/agentsview"* ]]; then echo "${FAKE_PIN:-0.51.0}"; exit 0; fi
exit 0
"""


FAKE_SYSTEMCTL = """#!/usr/bin/env bash
echo "systemctl $*" >>"${FAKE_LOG:?}"
case "$*" in
*"show -P MainPID"*) echo "${FAKE_HUB_PID:-1234}" ;;
*" cat "*) [[ ${FAKE_HUB:-0} == 1 ]] ;;
*" stop "*) : >"${FAKE_STATE:?}" ;;
*" start "*) [[ ${FAKE_START_FAIL:-0} == 1 ]] || echo 0.51.0 >"${FAKE_STATE:?}" ;;
esac
"""

FAKE_DATE = """#!/usr/bin/env bash
if [[ "$*" == "+%H" ]]; then echo "${FAKE_HOUR:-04}"; else exec /bin/date "$@"; fi
"""

FAKE_LOCK = """#!/usr/bin/env bash
[[ ${FAKE_LOCK_TAKEN:-0} == 1 ]] && exit 1
shift
exec "$@"
"""

FAKE_TIMEOUT = """#!/usr/bin/env bash
[[ -n ${FAKE_HANG:-} && "$*" == *"${FAKE_HANG}"* ]] && exit 124
shift 2
exec "$@"
"""


def _env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (
        ("agentsview", FAKE_AGENTSVIEW),
        ("mise", FAKE_MISE),
        ("systemctl", FAKE_SYSTEMCTL),
        ("date", FAKE_DATE),
        ("omarchy-update-lock", FAKE_LOCK),
        ("timeout", FAKE_TIMEOUT),
        ("sleep", "#!/bin/sh\n"),
    ):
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
        "FAKE_TASK": str(MAINTENANCE),
        "DOTFILES_AGENTSVIEW_RETENTION_DAYS": "365",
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


@pytest.mark.parametrize("suffix", ["_1", "+build.1"])
def test_upgrade_does_not_treat_a_truncated_suffix_as_equal(
    tmp_path: Path, suffix: str
) -> None:
    env = _env(tmp_path)
    env["FAKE_INSTALLED_VERSION"] = "1.2.3-rc"
    Path(env["FAKE_STATE"]).write_text(f"1.2.3-rc{suffix}\n", encoding="utf-8")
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


def _changes(env: dict[str, str]) -> list[str]:
    """The calls that change something, in order."""
    words = {
        "systemctl --user stop": "stop",
        "systemctl --user start": "start",
        "session prune": "prune",
        "db compact": "compact",
    }
    return [
        name + (" preview" if "--dry-run" in call else "")
        for call in _calls(env)
        for text, name in words.items()
        if text in call
    ]


def _hub(tmp_path: Path, clean_days_ago: int | None = 8) -> tuple[dict[str, str], Path]:
    """pc: a running hub that owns the archive, last clean the given number of days ago."""
    env = {**_env(tmp_path), "FAKE_HUB": "1"}
    Path(env["FAKE_STATE"]).write_text("0.51.0\n", encoding="utf-8")
    stamp = (
        Path(env["HOME"])
        / ".local/state/dotfiles-v2/maintenance/agentsview-clean.stamp"
    )
    if clean_days_ago is not None:
        stamp.parent.mkdir(parents=True)
        stamp.touch()
        then = time.time() - clean_days_ago * 24 * 3600
        os.utime(stamp, (then, then))
    return env, stamp


CLEAN_UP = ["stop", "prune", "compact", "start"]


@pytest.mark.parametrize(
    ("clean_days_ago", "extra", "rc", "changes", "text"),
    [
        (8, {}, 0, CLEAN_UP, "the hub runs again"),
        (None, {}, 0, CLEAN_UP, "the hub runs again"),
        (6, {}, 0, [], "less than a week old"),
        (7, {}, 0, CLEAN_UP, "the hub runs again"),
        (30, {"FAKE_OLDER": "0"}, 0, [], "nothing to prune"),
        (8, {"FAKE_HOUR": "09"}, 0, [], "DUE:"),
        (8, {"FAKE_LOCK_TAKEN": "1"}, 0, [], "DUE:"),
        (8, {"FAKE_OLDER": "unknown"}, 0, [], "DUE:"),
        (8, {"FAKE_PRUNE_RC": "1"}, 0, ["stop", "prune", "start"], "DUE:"),
        (8, {"FAKE_HANG": "session prune"}, 0, ["stop", "start"], "DUE:"),
        (8, {"FAKE_HANG": "db compact"}, 0, ["stop", "prune", "start"], "DUE:"),
        (15, {"FAKE_HOUR": "09"}, 1, [], "no clean-up for two weeks"),
        (8, {"FAKE_START_FAIL": "1"}, 3, CLEAN_UP, "the hub did not come back"),
    ],
)
def test_scheduled_clean_up_on_the_hub(
    tmp_path: Path,
    clean_days_ago: int | None,
    extra: dict[str, str],
    rc: int,
    changes: list[str],
    text: str,
) -> None:
    env, stamp = _hub(tmp_path, clean_days_ago)
    proc = _run(MAINTENANCE, {**env, **extra}, scheduled="true")
    assert proc.returncode == rc, proc.stdout + proc.stderr
    for call in _calls(env):
        if "session list" in call:
            assert "--local" in call
    assert _changes(env) == changes
    assert text in proc.stdout + proc.stderr
    clean = text == "the hub runs again" or extra.get("FAKE_OLDER") == "0"
    assert (time.time() - stamp.stat().st_mtime < 3600) == clean


def test_scheduled_prunes_directly_where_no_daemon_runs(tmp_path: Path) -> None:
    env = _env(tmp_path)
    proc = _run(MAINTENANCE, env, scheduled="true")
    assert proc.returncode == 0, proc.stderr
    assert _changes(env) == ["prune", "compact"]


@pytest.mark.parametrize("usage", [{}, {"apply": "true", "dry_run": "true"}])
def test_maintenance_preview_changes_nothing(
    tmp_path: Path, usage: dict[str, str]
) -> None:
    env, _ = _hub(tmp_path)
    proc = _run(MAINTENANCE, env, **usage)
    assert proc.returncode == 0, proc.stderr
    assert _changes(env) == ["compact preview"]


@pytest.mark.parametrize(
    ("extra", "rc", "changes", "text"),
    [
        ({"FAKE_PRUNED": "No sessions match the given filters."}, 0, ["prune"], ""),
        (
            {
                "FAKE_PRUNED": "No sessions to delete: none match the filters, or every match has child sessions that don't."
            },
            0,
            ["prune"],
            "nothing was pruned",
        ),
        (
            {"FAKE_COMPACT": "insufficient x space: need 9", "FAKE_COMPACT_RC": "1"},
            0,
            ["prune", "compact"],
            "too little free disk space",
        ),
        ({"FAKE_COMPACT_RC": "1"}, 1, ["prune", "compact"], ""),
        ({"FAKE_STATUS_FAIL": "1"}, 1, [], "cannot inspect the daemon"),
        ({"FAKE_WHICH_FAIL": "1"}, 1, [], "not installed"),
        ({"DOTFILES_AGENTSVIEW_RETENTION_DAYS": ""}, 2, [], "must be a positive"),
    ],
)
def test_maintenance_apply_without_a_daemon(
    tmp_path: Path, extra: dict[str, str], rc: int, changes: list[str], text: str
) -> None:
    env = {**_env(tmp_path), **extra}
    proc = _run(MAINTENANCE, env, apply="true")
    assert proc.returncode == rc, proc.stdout + proc.stderr
    assert _changes(env) == changes
    assert text in proc.stdout + proc.stderr


def test_maintenance_never_stops_a_daemon_that_is_not_the_hub(tmp_path: Path) -> None:
    env, _ = _hub(tmp_path)
    proc = _run(MAINTENANCE, {**env, "FAKE_HUB_PID": "0"}, apply="true")
    assert proc.returncode == 1
    assert _changes(env) == []


def test_scheduled_does_not_stop_the_hub_again_for_sessions_prune_keeps(
    tmp_path: Path,
) -> None:
    env, stamp = _hub(tmp_path)
    env["FAKE_KEPT"] = "2"
    assert _run(MAINTENANCE, env, scheduled="true").returncode == 0
    assert _changes(env) == CLEAN_UP
    os.utime(stamp, (0, 0))
    proc = _run(MAINTENANCE, env, scheduled="true")
    assert proc.returncode == 0, proc.stderr
    assert "nothing to prune" in proc.stdout
    assert _changes(env) == CLEAN_UP


def test_scheduled_fails_while_the_hub_is_down(tmp_path: Path) -> None:
    """After a hub that did not come back, the next run must not prune directly and turn green."""
    env, _ = _hub(tmp_path)
    Path(env["FAKE_STATE"]).write_text("", encoding="utf-8")
    proc = _run(MAINTENANCE, env, scheduled="true")
    assert proc.returncode == 1
    assert "the hub is not running" in proc.stderr
    assert _changes(env) == []
