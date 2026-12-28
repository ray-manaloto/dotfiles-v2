# shellcheck shell=bash
# Sourced by the offload tasks (tasks/offload/{run,verify,quota}): find the checkout's venv python, tell offload hosts
# apart from guests, and run `offload.cli` with the Google Drive secrets when they are needed.

lib_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
repo_root="$(cd "${lib_dir}/../../../../.." && pwd -P)"
venv_py="${repo_root}/.venv/bin/python"
if [[ ! -x ${venv_py} ]] && command -v git >/dev/null 2>&1; then
	common_dir="$(git -C "${repo_root}" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
	if [[ -n ${common_dir} && -x "${common_dir}/../.venv/bin/python" ]]; then
		venv_py="$(cd "${common_dir}/.." && pwd -P)/.venv/bin/python"
	fi
fi

is_offload_host() {
	case "$(uname -s)" in
	Darwin)
		if [[ -f "${HOME}/.config/dotfiles-v2/vm-env.sh" ]]; then
			return 1
		fi
		local sysctl_bin=""
		sysctl_bin="$(command -v sysctl || true)"
		if [[ -z ${sysctl_bin} && -x /usr/sbin/sysctl ]]; then
			sysctl_bin="/usr/sbin/sysctl"
		fi
		local vmm=""
		if [[ -n ${sysctl_bin} ]]; then
			vmm="$("${sysctl_bin}" -n kern.hv_vmm_present 2>/dev/null || true)"
		fi
		[[ ${vmm} != "1" ]]
		;;
	Linux)
		[[ ! -e /.dockerenv && ! -e /run/.containerenv && -f "${HOME}/.config/dotfiles-v2/pc-env.sh" ]]
		;;
	*)
		return 1
		;;
	esac
}

offload_no_venv() {
	echo "offload:$1: missing ${repo_root}/.venv/bin/python; run 'mise deps uv' in the dotfiles-v2 checkout" >&2
	exit 1
}

# Without fnox: planning only, a guest, secrets already in the environment, or fnox unusable.
offload_direct() {
	exec "${venv_py}" -I -B -c 'import sys; sys.path.insert(0, sys.argv[1]); from offload.cli import main; raise SystemExit(main(sys.argv[2:]))' "${lib_dir}" "$@"
}

offload_exec() {
	local fnox_cfg tmp_dir ran_marker ran rc=0
	fnox_cfg="${HOME}/.config/fnox/config.toml"
	if [[ -f "${HOME}/.config/dotfiles-v2/pc-env.sh" && -f "${HOME}/.config/fnox/config.pc.toml" ]]; then
		fnox_cfg="${HOME}/.config/fnox/config.pc.toml"
	fi
	if ! is_offload_host; then
		offload_direct "$@"
	fi
	if [[ -n ${RCLONE_GDRIVE_CLIENT_ID:-} && -n ${RCLONE_GDRIVE_CLIENT_SECRET:-} && -n ${RCLONE_GDRIVE_TOKEN:-} ]]; then
		offload_direct "$@"
	fi
	if ! command -v fnox >/dev/null 2>&1; then
		export DOTFILES_OFFLOAD_FNOX_ERROR="fnox unavailable on PATH"
		offload_direct "$@"
	fi
	if [[ ! -f ${fnox_cfg} ]]; then
		export DOTFILES_OFFLOAD_FNOX_ERROR="missing fnox config ${fnox_cfg}"
		offload_direct "$@"
	fi

	tmp_dir="$(mktemp -d)"
	ran_marker="${tmp_dir}/ran"

	# shellcheck disable=SC2016 # positional args expand inside inner bash -c
	fnox --non-interactive -c "${fnox_cfg}" -P gdrive --no-defaults exec -- \
		bash -c 'touch "$1" && shift && exec "$@"' _ "${ran_marker}" \
		"${venv_py}" -I -B -c 'import sys; sys.path.insert(0, sys.argv[1]); from offload.cli import main; raise SystemExit(main(sys.argv[2:]))' "${lib_dir}" "$@" || rc=$?
	ran=false
	[[ -e ${ran_marker} ]] && ran=true
	rm -rf "${tmp_dir}"
	if [[ ${ran} == "true" ]]; then
		exit "${rc}"
	fi
	export DOTFILES_OFFLOAD_FNOX_ERROR="fnox exited ${rc}"
	offload_direct "$@"
}
