# shellcheck shell=bash
# Sourced by the disk-watch task facades (tasks/disk/*, tasks/monit/alert): find the checkout's venv python
# and exec `disk_watch.cli <command>`. No `uv sync` and no bytecode, so the tasks still run on a nearly full
# disk (the sunset launchers synced on every run and failed exactly when monit needed them).
# Usage: disk_watch_exec <task-file-dir> <command> [args...]

disk_watch_exec() {
	local script_dir lib_dir repo_root venv_py common_dir
	# A failed exec (a stale or broken venv interpreter) must return here, not end the shell, so monit:alert can
	# still post its fallback notification.
	shopt -s execfail
	script_dir="$(cd "$1" && pwd -P)"
	shift
	lib_dir="$(cd "${script_dir}/../../lib" && pwd -P)"
	repo_root="$(cd "${script_dir}/../../../../../.." && pwd -P)"
	venv_py="${repo_root}/.venv/bin/python"
	if [[ ! -x ${venv_py} ]] && command -v git >/dev/null 2>&1; then
		common_dir="$(git -C "${repo_root}" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
		if [[ -n ${common_dir} && -x "${common_dir}/../.venv/bin/python" ]]; then
			venv_py="$(cd "${common_dir}/.." && pwd -P)/.venv/bin/python"
		fi
	fi
	if [[ ! -x ${venv_py} ]]; then
		# shellcheck disable=SC2034 # read by the sourcing task for its error message
		DISK_WATCH_NO_VENV="${repo_root}/.venv/bin/python"
		return 127
	fi
	# Prove the interpreter runs before exec: macOS /bin/bash 3.2 under set -e ends the script on a failed exec even
	# with execfail, which would skip monit:alert's fallback notification.
	if ! "${venv_py}" -I -B -c 'import sys; sys.path.insert(0, sys.argv[1]); import disk_watch.cli' "${lib_dir}" >/dev/null 2>&1; then
		# shellcheck disable=SC2034 # read by the sourcing task for its error message
		DISK_WATCH_NO_VENV="${venv_py} cannot import disk_watch.cli"
		return 126
	fi
	exec "${venv_py}" -I -B -c 'import sys; sys.path.insert(0, sys.argv[1]); from disk_watch.cli import main; raise SystemExit(main(sys.argv[2:]))' "${lib_dir}" "$@"
	# Only reached when exec failed.
	# shellcheck disable=SC2034 # read by the sourcing task for its error message
	DISK_WATCH_NO_VENV="${venv_py} (exec failed)"
	return 126
}
