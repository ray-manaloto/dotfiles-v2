# shellcheck shell=bash
# Resolve the real AgentsView binary, never the ~/.local/bin wrapper: the wrapper routes
# `session` commands to the configured remote server, while daemon and maintenance commands
# act on the local archive. Mirrors the resolution in tasks/maintenance/agentsview-retention.
agentsview_bin() {
	local data_dir=${MISE_DATA_DIR:-${HOME}/.local/share/mise}
	local candidate=""
	if command -v mise >/dev/null 2>&1; then
		candidate="$(mise which --tool github:kenn-io/agentsview agentsview 2>/dev/null || true)"
		if [[ -z ${candidate} || ${candidate} == */command-wrappers/* || ${candidate} == */.local/bin/* || ! -x ${candidate} ]]; then
			local fallback
			fallback="$(mise which agentsview 2>/dev/null || true)"
			if [[ -n ${fallback} && ${fallback} != */command-wrappers/* && ${fallback} != */.local/bin/* && -x ${fallback} ]]; then
				candidate="${fallback}"
			else
				candidate=""
			fi
		fi
	fi
	if [[ -z ${candidate} || ! -x ${candidate} ]]; then
		candidate="$(
			for match in "${data_dir}/installs/github-kenn-io-agentsview"/*/agentsview; do
				[[ -x ${match} ]] && printf '%s\n' "${match}"
			done | sort -V | tail -n 1 || true
		)"
	fi
	[[ -n ${candidate} && -x ${candidate} ]] || return 1
	printf '%s\n' "${candidate}"
}

# The X.Y.Z part of a version line, for comparing the installed binary with the running daemon.
agentsview_version_key() {
	grep -oE '[0-9]+\.[0-9]+\.[0-9]+' <<<"${1:-}" | head -1
}
