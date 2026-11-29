#!/usr/bin/env bash
set -euo pipefail

cmd="$(basename "$0")"
data_dir="${MISE_DATA_DIR:-${HOME}/.local/share/mise}"
bin=""
if command -v mise >/dev/null 2>&1; then
	bin="$(mise which --tool npm:@vercel/board "${cmd}" 2>/dev/null || true)"
	if [[ -z ${bin} || ${bin} == */command-wrappers/* || ! -x ${bin} ]]; then
		candidate="$(mise which "${cmd}" 2>/dev/null || true)"
		if [[ -n ${candidate} && ${candidate} != */command-wrappers/* && -x ${candidate} ]]; then
			bin="${candidate}"
		else
			bin=""
		fi
	fi
fi
if [[ -z ${bin} || ! -x ${bin} ]]; then
	direct="${data_dir}/installs/npm-vercel-board/latest/node_modules/.bin/${cmd}"
	if [[ -x ${direct} ]]; then
		bin="${direct}"
	else
		latest_match="$(
			for match in "${data_dir}/installs/npm-vercel-board"/*/node_modules/.bin/"${cmd}"; do
				[[ -x ${match} ]] && printf '%s\n' "${match}"
			done | sort -V | tail -n 1 || true
		)"
		if [[ -n ${latest_match} && -x ${latest_match} ]]; then
			bin="${latest_match}"
		else
			# No shim fallback: config.toml shims.exclude keeps mise from shimming this name.
			bin=""
		fi
	fi
fi
if [[ -z ${bin} || ! -x ${bin} ]]; then
	echo "vb-proxy-wrapper: executable '${cmd}' not found (install npm:@vercel/board via mise)" >&2
	exit 127
fi

orig_board_url="${BOARD_URL-}"
orig_board_token="${BOARD_TOKEN-}"
if [[ -r "${HOME}/.config/board/env.sh" ]]; then
	# shellcheck source=/dev/null
	. "${HOME}/.config/board/env.sh"
fi
if [[ -n ${orig_board_url} ]]; then
	export BOARD_URL="${orig_board_url}"
fi
if [[ -n ${orig_board_token} ]]; then
	export BOARD_TOKEN="${orig_board_token}"
fi

is_ts_target=0
ts_url=""
if [[ ${BOARD_URL:-} == https://*.ts.net/* ]]; then
	is_ts_target=1
	ts_url="${BOARD_URL}"
fi
for arg in "$@"; do
	case "${arg}" in
	--url=https://*.ts.net/* | https://*.ts.net/*)
		is_ts_target=1
		ts_url="${arg#--url=}"
		;;
	esac
done

proxy_port="${VB_TAILSCALED_PROXY_PORT:-1055}"
proxy_url="http://127.0.0.1:${proxy_port}"

# The board host from an https URL: strip the scheme, then any path, userinfo and port.
board_host() {
	local h="${ts_url#https://}"
	h="${h%%/*}"
	h="${h##*@}"
	printf '%s' "${h%%:*}"
}

# True when the board answers over a direct TLS connection (any HTTP status counts). Proxy
# variables are cleared for the probe so fnox's localhost CONNECT proxy is not used. Without
# curl the probe cannot run, so assume direct (the proxy path is the one known to stall).
board_direct_ok() {
	local host
	host="$(board_host)"
	[[ ${host} == *.ts.net ]] || return 1
	command -v curl >/dev/null 2>&1 || return 0
	env -u HTTPS_PROXY -u HTTP_PROXY -u https_proxy -u http_proxy -u ALL_PROXY -u all_proxy \
		curl -s -o /dev/null --connect-timeout 1 --max-time 2 "https://${host}/" 2>/dev/null
}

# Auto route, cached per board host and proxy port for about a minute so loops of vb calls
# pay the probe once.
auto_route() {
	local cache_dir cache_file route=""
	cache_dir="${XDG_RUNTIME_DIR:-${XDG_STATE_HOME:-${HOME}/.local/state}}/vb-route"
	cache_file="${cache_dir}/$(board_host).${proxy_port}"
	if [[ -f ${cache_file} && -n "$(find "${cache_file}" -mmin -1 2>/dev/null)" ]]; then
		route="$(cat "${cache_file}" 2>/dev/null || true)"
	fi
	if [[ ${route} != direct && ${route} != proxy ]]; then
		if (exec 3<>"/dev/tcp/127.0.0.1/${proxy_port}") 2>/dev/null; then
			if board_direct_ok; then route=direct; else route=proxy; fi
			{ mkdir -p "${cache_dir}" && printf '%s\n' "${route}" >"${cache_file}"; } 2>/dev/null || true
		else
			# No tailscaled proxy here (native-Tailscale macOS host): direct, uncached.
			route=direct
		fi
	fi
	printf '%s' "${route}"
}

use_direct() {
	# Native-Tailscale hosts (macOS host) must bypass fnox localhost CONNECT proxy, which rejects *.ts.net with 403.
	unset HTTPS_PROXY HTTP_PROXY https_proxy http_proxy ALL_PROXY all_proxy
}

use_tailscaled_proxy() {
	export NODE_OPTIONS="${NODE_OPTIONS:+${NODE_OPTIONS} }--use-env-proxy"
	export HTTPS_PROXY="${proxy_url}"
	export HTTP_PROXY="${proxy_url}"
	export https_proxy="${proxy_url}"
	export http_proxy="${proxy_url}"
	unset ALL_PROXY all_proxy
}

if [[ ${is_ts_target} -eq 1 ]]; then
	# VB_ROUTE=direct|proxy forces a route; the default (auto) prefers a working direct path.
	# Direct first: in the Tart VM, Node 26's post-quantum TLS ClientHello stalls through the
	# userspace tailscaled proxy (X25519-only hellos and curl pass; likely a path MTU issue),
	# while the VM reaches the board directly through the Mac's tailnet. Containers that cannot
	# reach it directly (pc) fail the probe fast and keep using the proxy.
	route="${VB_ROUTE:-auto}"
	case "${route}" in
	direct | proxy | auto) ;;
	*)
		echo "vb-proxy-wrapper: ignoring VB_ROUTE=${route} (use direct, proxy or auto)" >&2
		route=auto
		;;
	esac
	if [[ ${route} == auto ]]; then
		route="$(auto_route)"
	fi
	if [[ ${route} == proxy ]]; then
		use_tailscaled_proxy
	else
		use_direct
	fi
fi

exec "${bin}" "$@"
