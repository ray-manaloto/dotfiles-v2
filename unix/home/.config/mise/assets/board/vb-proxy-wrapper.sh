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

proxy_port="${VB_TAILSCALED_PROXY_PORT:-${DOTFILES_TS_PROXY_PORT:-1055}}"
proxy_url="http://127.0.0.1:${proxy_port}"
route_state_dir="${XDG_STATE_HOME:-${HOME}/.local/state}/vb-route"

# Tart VM only: when the direct probe or a vb call fails, record the tailnet path state so an
# intermittent failure can be diagnosed later (the VM's direct-IPv6 path to the pc host once
# stalled large first-flight packets while IPv4 worked). One line per event, no addresses:
#   <utc> event=<e> route=<r> ipv6=<yes|no|?> udp=<true|false|?> pc_path=<v4-direct|v6-direct|derp:<region>|?>
capture_on_failure=0
if [[ ${is_ts_target} -eq 1 && -f "${HOME}/.config/dotfiles-v2/vm-env.sh" ]]; then
	capture_on_failure=1
fi
# VB_CAPTURE_TAG marks synthetic runs (the env:doctor canary). It becomes part of the event token
# and the rate-limit stamp name, so only [A-Za-z0-9_-] (1-32 chars) is accepted; anything else
# is still treated as synthetic but logged as "invalid-tag", keeping each log line one record.
capture_tag=""
if [[ -n ${VB_CAPTURE_TAG:-} ]]; then
	if [[ ${VB_CAPTURE_TAG} =~ ^[A-Za-z0-9_-]{1,32}$ ]]; then
		capture_tag="${VB_CAPTURE_TAG}"
	else
		capture_tag="invalid-tag"
	fi
fi

capture_path_state() {
	local event="$1" route_used="$2" ts_bin sock netcheck ipv6 udp pc_path log
	# Bound each probe when `timeout` exists; without it the probes still run (this whole
	# function runs detached in the background, so an unbounded one only delays the log line).
	timeout() {
		# `type -P` finds only the binary (`command -v` would find this function).
		if type -P timeout >/dev/null 2>&1; then
			command timeout "$@"
		else
			shift
			"$@"
		fi
	}
	ts_bin="${VB_TAILSCALE_BIN:-/opt/homebrew/bin/tailscale}"
	[[ -x ${ts_bin} ]] || ts_bin="$(command -v tailscale 2>/dev/null || true)"
	sock="${HOME}/.local/state/tailscale/tailscaled.sock"
	local sockarg=()
	[[ -S ${sock} ]] && sockarg=(--socket="${sock}")
	ipv6="?" udp="?" pc_path="?"
	if [[ -n ${ts_bin} ]]; then
		netcheck="$(timeout 20 "${ts_bin}" ${sockarg[@]+"${sockarg[@]}"} netcheck 2>/dev/null </dev/null || true)"
		ipv6="$(sed -nE 's/^[[:space:]]*\* IPv6: (yes|no).*/\1/p' <<<"${netcheck}" | head -n 1)"
		udp="$(sed -nE 's/^[[:space:]]*\* UDP: (true|false).*/\1/p' <<<"${netcheck}" | head -n 1)"
		# `tailscale status` shows an idle peer as relayed, so ping the pc host (the tag:pc-x86 peer,
		# which serves the board) to learn the path a real connection takes right now:
		# "via [v6]:port", "via v4:port" or "via DERP(x)". The peer comes from status, not the URL,
		# so a wrong board URL still records the real path.
		local via peer
		# A malformed status makes python fail, which leaves peer empty (path "?").
		peer="$(timeout 10 "${ts_bin}" ${sockarg[@]+"${sockarg[@]}"} status --json 2>/dev/null </dev/null |
			python3 -I -c 'import json,sys; d=json.load(sys.stdin); print(next(((p.get("DNSName") or "").rstrip(".") for p in (d.get("Peer") or {}).values() if "tag:pc-x86" in (p.get("Tags") or [])), ""))' 2>/dev/null || true)"
		via=""
		if [[ -n ${peer} ]]; then
			via="$(timeout 10 "${ts_bin}" ${sockarg[@]+"${sockarg[@]}"} ping --c 1 --timeout 5s "${peer}" 2>/dev/null </dev/null | tail -n 1)"
		fi
		case "${via}" in
		*" via ["*) pc_path=v6-direct ;;
		*" via DERP("*)
			pc_path="${via#* via DERP(}"
			pc_path="derp:${pc_path%%)*}"
			;;
		*" via "[0-9]*) pc_path=v4-direct ;;
		*) pc_path="?" ;;
		esac
	fi
	log="${route_state_dir}/failures.log"
	mkdir -p "${route_state_dir}" || return 0
	# One small O_APPEND write per line, so concurrent vb calls do not interleave.
	printf '%s event=%s route=%s ipv6=%s udp=%s pc_path=%s\n' "$(date -u +%Y%m%dT%H%M%SZ)" \
		"${event}" "${route_used}" "${ipv6:-?}" "${udp:-?}" "${pc_path:-?}" >>"${log}"
	# Trim back to the newest 200 lines only once it passes 250, so the rewrite (which could drop
	# a line appended concurrently) is rare.
	if [[ $(wc -l <"${log}") -gt 250 ]]; then
		tail -n 200 "${log}" >"${log}.tmp.$$" && mv -f "${log}.tmp.$$" "${log}"
	fi
}

# Capture in the background, fully detached from the caller's stdin/stdout/stderr and job table,
# so a failing vb (or the route probe running inside $(...)) never waits on netcheck. At most one
# capture per VB_CAPTURE_MIN_INTERVAL seconds (default 30): a loop of failing vb calls must not
# spawn a netcheck each, and extra pings would disturb the path being measured.
capture_bg() {
	[[ ${capture_on_failure} -eq 1 ]] || return 0
	# A tagged (synthetic) run has its own stamp, so a canary never suppresses a real failure's
	# capture, nor the reverse.
	local stamp="${route_state_dir}/.last-capture${capture_tag:+-${capture_tag}}" now last=0
	now="$(date +%s)"
	mkdir -p "${route_state_dir}" 2>/dev/null || return 0
	last="$(cat "${stamp}" 2>/dev/null || echo 0)"
	[[ ${last} =~ ^[0-9]+$ ]] || last=0
	((now - last >= ${VB_CAPTURE_MIN_INTERVAL:-30})) || return 0
	printf '%s\n' "${now}" >"${stamp}" 2>/dev/null || true
	(capture_path_state "$@" || true) </dev/null >/dev/null 2>&1 &
	disown "$!" 2>/dev/null || true
}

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
	cache_dir="${XDG_RUNTIME_DIR:-${route_state_dir%/vb-route}}/vb-route"
	cache_file="${cache_dir}/$(board_host).${proxy_port}"
	if [[ -f ${cache_file} && -n "$(find "${cache_file}" -mmin -1 2>/dev/null)" ]]; then
		route="$(cat "${cache_file}" 2>/dev/null || true)"
	fi
	if [[ ${route} != direct && ${route} != proxy ]]; then
		if (exec 3<>"/dev/tcp/127.0.0.1/${proxy_port}") 2>/dev/null; then
			if board_direct_ok; then
				route=direct
			else
				route=proxy
				capture_bg "${capture_tag:+${capture_tag}-}probe-failed" proxy
			fi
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

if [[ ${capture_on_failure} -eq 1 ]]; then
	# Run vb as a child (not exec) so a failed call can record the path state. The child keeps
	# the wrapper's stdin/stdout/stderr (`<&0` overrides the /dev/null stdin bash gives async
	# commands) and its process group, so the terminal's Ctrl-C reaches it too. TERM, HUP and
	# INT sent to the wrapper are forwarded as the same signal (node, which vb runs on, resets the
	# SIGINT disposition a non-interactive bash gives async children). Traps are set before the
	# fork so no signal falls into a window with the default action; `child` is empty until then.
	child=""
	got_signal=0
	pending_signal=""
	# shellcheck disable=SC2329 # invoked from the traps below.
	forward() {
		got_signal=1
		if [[ -n ${child} ]]; then
			kill "-$1" "${child}" 2>/dev/null
		else
			# Arrived before the fork finished: re-send it as soon as the child exists.
			pending_signal="$1"
		fi
		return 0
	}
	trap 'forward TERM' TERM
	trap 'forward HUP' HUP
	trap 'forward INT' INT
	"${bin}" "$@" <&0 &
	child=$!
	if [[ -n ${pending_signal} ]]; then
		kill "-${pending_signal}" "${child}" 2>/dev/null || true
	fi
	# `wait` is the authority on the exit status (bash reaps children asynchronously, so kill -0
	# cannot tell exited from running). A trapped signal makes `wait` return early with 128+N;
	# only then wait again, which returns the child's saved status even if it was reaped meanwhile.
	while :; do
		got_signal=0
		rc=0
		wait "${child}" || rc=$?
		[[ ${got_signal} -eq 1 && ${rc} -gt 128 ]] || break
	done
	trap - TERM HUP INT
	# Skip user interrupts (Ctrl-C 130, TERM 143): they are not network failures. A tagged
	# synthetic run (the canary, killed by its own timeout on a stall) still records a TERM.
	interrupted=0
	if [[ ${rc} -eq 130 || (${rc} -eq 143 && -z ${capture_tag}) ]]; then
		interrupted=1
	fi
	if [[ ${rc} -ne 0 && ${interrupted} -eq 0 ]]; then
		# Tagged (synthetic) runs are labelled so they never read as real failures.
		capture_bg "${capture_tag:+${capture_tag}-}vb-exit-${rc}" "${route:-none}"
	fi
	exit "${rc}"
fi
exec "${bin}" "$@"
