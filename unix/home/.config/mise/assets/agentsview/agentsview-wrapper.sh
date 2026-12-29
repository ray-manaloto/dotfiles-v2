#!/usr/bin/env bash
set -euo pipefail

# mise's fixed path to the globally selected version, so resolving the tool starts no mise (docs/harness-config.md,
# "Hooks skip the mise shims").
installs="${MISE_DATA_DIR:-${HOME}/.local/share/mise}/installs/github-kenn-io-agentsview"
bin="${installs}/global/agentsview"
if [[ ! -x ${bin} ]]; then
	# mise makes the link after the global postinstall hook, so on a first install bootstrap:skills gets here.
	found="$(mise -C "${HOME}" which --tool github:kenn-io/agentsview agentsview 2>/dev/null || true)"
	if [[ ! -x ${found} || ${found} == */command-wrappers/* || ${found} == */.local/bin/* ]]; then
		# mise drops the link while the selected version is not installed, e.g. after its download failed in a sync.
		found="${installs}/latest/agentsview"
		if [[ ! -x ${found} ]]; then
			echo "agentsview-wrapper: ${bin} is missing (with mise on PATH run: mise -C ~ install github:kenn-io/agentsview)" >&2
			exit 127
		fi
		echo "agentsview-wrapper: the selected version is not installed, using the newest installed one (run: mise -C ~ install github:kenn-io/agentsview)" >&2
	fi
	bin="${found}"
fi

orig_server="${AGENTSVIEW_SERVER-}"
orig_token_file="${AGENTSVIEW_SERVER_TOKEN_FILE-}"
orig_skills_server="${AGENTSVIEW_SKILLS_SERVER-}"
orig_skills_token="${AGENTSVIEW_SKILLS_SERVER_TOKEN_FILE-}"
orig_no_daemon="${AGENTSVIEW_NO_DAEMON-}"
if [[ -r "${HOME}/.config/agentsview/env.sh" ]]; then
	# shellcheck source=/dev/null
	. "${HOME}/.config/agentsview/env.sh"
fi
if [[ -n ${orig_server} ]]; then
	export AGENTSVIEW_SERVER="${orig_server}"
fi
if [[ -n ${orig_token_file} ]]; then
	export AGENTSVIEW_SERVER_TOKEN_FILE="${orig_token_file}"
fi
if [[ -n ${orig_skills_server} ]]; then
	export AGENTSVIEW_SKILLS_SERVER="${orig_skills_server}"
fi
if [[ -n ${orig_skills_token} ]]; then
	export AGENTSVIEW_SKILLS_SERVER_TOKEN_FILE="${orig_skills_token}"
fi
if [[ -n ${orig_no_daemon} ]]; then
	export AGENTSVIEW_NO_DAEMON="${orig_no_daemon}"
fi

is_ts_target=0
if [[ ${AGENTSVIEW_SERVER:-} == https://*.ts.net/* ]]; then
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

# Route supported client read/skill commands to the offloaded pc Hub when configured.
subcmd="${1:-}"
subcmd2="${2:-}"
inject_server=0
case "${subcmd}" in
session | recall | why | friction | mcp)
	inject_server=1
	;;
skills)
	if [[ ${subcmd2} == "install" ]]; then
		inject_server=1
	fi
	;;
esac

if [[ ${inject_server} -eq 1 && -n ${AGENTSVIEW_SERVER:-} ]]; then
	has_explicit_target=0
	has_help=0
	for arg in "$@"; do
		case "${arg}" in
		--server | --server=* | --pg | --pg=*)
			has_explicit_target=1
			;;
		-h | --help | -v | --version)
			has_help=1
			;;
		esac
	done
	if [[ ${has_explicit_target} -eq 0 && ${has_help} -eq 0 ]]; then
		shift
		extra=(--server "${AGENTSVIEW_SERVER}")
		if [[ -n ${AGENTSVIEW_SERVER_TOKEN_FILE:-} && -r ${AGENTSVIEW_SERVER_TOKEN_FILE} ]]; then
			extra+=(--server-token-file "${AGENTSVIEW_SERVER_TOKEN_FILE}")
		fi
		exec "${bin}" "${subcmd}" "${extra[@]}" "$@"
	fi
fi

exec "${bin}" "$@"
