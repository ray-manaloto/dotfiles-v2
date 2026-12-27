#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=unix/home/.config/mise/lib/agentsview-bin.sh
source "${HOME}/.config/mise/lib/agentsview-bin.sh"
bin="$(agentsview_bin)" || {
	echo "agentsview-wrapper: configured agentsview binary not found (install github:kenn-io/agentsview via mise)" >&2
	exit 127
}

orig_server="${AGENTSVIEW_SERVER-}"
orig_token_file="${AGENTSVIEW_SERVER_TOKEN_FILE-}"
orig_skills_server="${AGENTSVIEW_SKILLS_SERVER-}"
orig_skills_token="${AGENTSVIEW_SKILLS_SERVER_TOKEN_FILE-}"
orig_no_daemon="${AGENTSVIEW_NO_DAEMON-}"
if [[ -r "${HOME}/.config/agentsview/env.sh" ]]; then
	# shellcheck source=/dev/null
	. "${HOME}/.config/agentsview/env.sh"
fi
if [[ -n ${orig_server} && ${orig_server} != "${AGENTSVIEW_SERVER:-}" ]]; then
	# A caller selecting a different server must supply its own credentials.
	unset AGENTSVIEW_SERVER_TOKEN_FILE
	export AGENTSVIEW_SERVER="${orig_server}"
fi
if [[ -n ${orig_token_file} ]]; then
	export AGENTSVIEW_SERVER_TOKEN_FILE="${orig_token_file}"
fi
if [[ -n ${orig_skills_server} && ${orig_skills_server} != "${AGENTSVIEW_SKILLS_SERVER:-}" ]]; then
	unset AGENTSVIEW_SKILLS_SERVER_TOKEN_FILE
	export AGENTSVIEW_SKILLS_SERVER="${orig_skills_server}"
fi
if [[ -n ${orig_skills_token} ]]; then
	export AGENTSVIEW_SKILLS_SERVER_TOKEN_FILE="${orig_skills_token}"
fi
if [[ -n ${orig_no_daemon} ]]; then
	export AGENTSVIEW_NO_DAEMON="${orig_no_daemon}"
fi

is_ts_target=0
if [[ ${AGENTSVIEW_SERVER:-} == https://*.ts.net/* || ${AGENTSVIEW_REMOTE_URL:-} == https://*.ts.net/* ]]; then
	is_ts_target=1
fi
for arg in "$@"; do
	case "${arg}" in
	--server=https://*.ts.net/* | https://*.ts.net/*)
		is_ts_target=1
		;;
	esac
done

if [[ ${is_ts_target} -eq 1 ]]; then
	proxy_port="${DOTFILES_TS_PROXY_PORT:-1055}"
	if (exec 3<>/dev/tcp/127.0.0.1/"${proxy_port}") 2>/dev/null; then
		export HTTPS_PROXY="http://127.0.0.1:${proxy_port}"
		export HTTP_PROXY="http://127.0.0.1:${proxy_port}"
		export https_proxy="http://127.0.0.1:${proxy_port}"
		export http_proxy="http://127.0.0.1:${proxy_port}"
		unset ALL_PROXY all_proxy
	else
		# Native-Tailscale hosts (macOS host) must bypass fnox localhost CONNECT proxy, which rejects *.ts.net with 403.
		unset HTTPS_PROXY HTTP_PROXY https_proxy http_proxy ALL_PROXY all_proxy
	fi
fi

# Session, recall and insight accept output flags before the verb. Only
# inspect a copy of argv and leave all target selection for reads to AgentsView.
uses_saved_remote() {
	local group="${1:-}"
	case "${group}" in
	mcp | report | project | projects | health | stats | activity) return 0 ;;
	session | recall | insight | usage) shift ;;
	*) return 1 ;;
	esac
	while (($#)); do
		case "$1" in
		--json | --json=* | --format=* | --local=false) shift ;;
		--format) shift 2 || return 1 ;;
		*) break ;;
		esac
	done
	case "${group}:${1:-}" in
	session:list | session:search | session:get | session:messages | session:tool-calls | session:compactions | \
		session:commits | session:usage | session:usage-batch | session:diagnose | session:health | \
		recall:list | recall:get | recall:stats | recall:query | recall:brief | insight:list | insight:get | usage:daily) return 0 ;;
	*) return 1 ;;
	esac
}

# Keep the mapping here so a direct maintenance call stays local.
if uses_saved_remote "$@"; then
	if [[ -z ${AGENTSVIEW_REMOTE_URL:-} && -n ${AGENTSVIEW_SERVER:-} ]]; then
		export AGENTSVIEW_REMOTE_URL="${AGENTSVIEW_SERVER}"
		export AGENTSVIEW_REMOTE_TOKEN_FILE="${AGENTSVIEW_REMOTE_TOKEN_FILE:-${AGENTSVIEW_SERVER_TOKEN_FILE:-}}"
	fi
	exec "${bin}" "$@"
fi

case "${1:-}:${2:-}" in
session:* | recall:* | why:* | friction:* | skills:install)
	# Watch, writes and installed skill templates still require explicit flags.
	# Keep local-only operations (including prune) from silently targeting this client.
	for arg in "$@"; do
		case "${arg}" in
		--server | --server=* | --pg | --pg=* | --local | --local=true | -h | --help | -v | --version)
			exec "${bin}" "$@"
			;;
		esac
	done
	server="${AGENTSVIEW_SERVER:-}"
	token_file="${AGENTSVIEW_SERVER_TOKEN_FILE:-}"
	if [[ $1 == skills && -n ${AGENTSVIEW_SKILLS_SERVER:-} ]]; then
		server="${AGENTSVIEW_SKILLS_SERVER}"
		token_file="${AGENTSVIEW_SKILLS_SERVER_TOKEN_FILE:-}"
	fi
	if [[ -n ${server} ]]; then
		subcmd="$1"
		shift
		extra=(--server "${server}")
		[[ -z ${token_file} ]] || extra+=(--server-token-file "${token_file}")
		exec "${bin}" "${subcmd}" "${extra[@]}" "$@"
	fi
	;;
esac
exec "${bin}" "$@"
