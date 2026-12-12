# shellcheck shell=bash
# Resolve the real AgentsView binary, never the ~/.local/bin wrapper: the wrapper routes
# `session` commands to the configured remote server, while daemon and maintenance commands
# act on the local archive. Mirrors the resolution in tasks/maintenance/agentsview-retention,
# but falls back to the configured pin exactly - never to the newest cached install.
agentsview_bin() {
	local data_dir=${MISE_DATA_DIR:-${HOME}/.local/share/mise}
	local candidate=""
	if command -v mise >/dev/null 2>&1; then
		candidate="$(mise which --tool github:kenn-io/agentsview agentsview 2>/dev/null || true)"
		if [[ ${candidate} == */command-wrappers/* || ${candidate} == */.local/bin/* || ! -x ${candidate} ]]; then
			candidate=""
		fi
	fi
	if [[ -z ${candidate} ]] && command -v mise >/dev/null 2>&1; then
		# A cached install is not the pin: resolve only the version the config selects.
		local pin
		pin="$(mise current github:kenn-io/agentsview 2>/dev/null || true)"
		if [[ -n ${pin} && -x ${data_dir}/installs/github-kenn-io-agentsview/${pin}/agentsview ]]; then
			candidate="${data_dir}/installs/github-kenn-io-agentsview/${pin}/agentsview"
		fi
	fi
	[[ -n ${candidate} && -x ${candidate} ]] || return 1
	printf '%s\n' "${candidate}"
}

# The full X.Y.Z token including a prerelease/build suffix, for comparing the installed
# binary with the running daemon. A truncated suffix or an unparsable line yields nothing,
# and callers treat an empty key as "cannot compare", never as equality.
agentsview_version_key() {
	local line=${1:-} token rest
	token="$(grep -oE '[0-9]+\.[0-9]+\.[0-9]+([-+][0-9A-Za-z.-]+)?' <<<"${line}" | head -1 || true)"
	[[ -n ${token} ]] || return 0
	rest=${line#*"${token}"}
	[[ ${rest:0:1} == [0-9A-Za-z._-] ]] && return 0
	printf '%s\n' "${token}"
}
