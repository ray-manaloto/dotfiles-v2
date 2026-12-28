#!/bin/bash
# Doctor checks for a project guest's host-backed state (docker/ubuntu/guest-state.json), run inside the guest.
# Usage: guest-state-check.sh binds|state|ignored|port
#   binds    each store bind is a real, writable directory mounted at its own host path
#   state    the state dir is a host bind (not the writable layer) and every state variable points inside it
#   ignored  mise ignores config files under every store bind (MISE_IGNORED_CONFIG_PATHS and the effective setting)
#   port     each reserved TCP port equals the guest-ports.json ledger and any listener on it is loopback-only
# Anywhere without /etc/dotfiles-v2-guest/env.sh (hosts, the VM, guests with no guest-state entry) it skips.
set -u -o pipefail
env_file=/etc/dotfiles-v2-guest/env.sh
if [ ! -r "${env_file}" ]; then
	# A guest launched with guest-state (DOTFILES_GUEST_STATE_DIR in its env) must have the file: fail, not skip.
	if [ -n "${DOTFILES_GUEST_STATE_DIR:-}" ]; then
		echo "${1:-guest-state}: ${env_file} is missing or unreadable in a guest launched with guest-state; run container:up for it" >&2
		exit 1
	fi
	echo "SKIP: no per-guest state here (${env_file} absent)"
	exit 0
fi
# The launch env and the file must agree: compare after reading the file into a subshell.
declare -A want=()
env_dump="$(env -i bash -c '. "$1" && env' bash "${env_file}")" || {
	echo "${1:-guest-state}: sourcing ${env_file} failed" >&2
	exit 1
}
while IFS='=' read -r key value; do
	case "${key}" in PWD | SHLVL | _ | '') continue ;; esac
	want["${key}"]="${value}"
done <<<"${env_dump}"
rc=0
bad() {
	echo "$*" >&2
	rc=1
}
is_mountpoint() { [ "$(findmnt -n -o TARGET --target "$1" 2>/dev/null)" = "$1" ]; }
IFS=: read -r -a binds <<<"${want[DOTFILES_GUEST_BINDS]:-}"
# The deployed lists cannot tell us what was omitted. Re-render the launcher's ledgers.
root="${DOTFILES_V2_ROOT:-/workspace}/docker/ubuntu"
guest="${want[DOTFILES_GUEST_NAME]:-}"
stale() {
	echo "guest-state: missing or stale $1; run ~/.local/bin/dotfiles-sanctioned container:project-up <repo>" >&2
	exit 1
}
[[ -n ${guest} ]] || stale DOTFILES_GUEST_NAME
ports="$(jq -ce --arg guest "${guest}" -f "${root}/guest-ports.jq" "${root}/guest-ports.json")" || stale guest-ports.json
# Only the host's home prefix is unknown here. Every bind must share it.
home=/host
if [[ -n ${binds[0]:-} ]]; then
	first="$(jq -r --arg g "${guest}" '.[] | select(.guest == $g) | .home_binds[0] // empty' "${root}/guest-state.json")" || stale guest-state.json
	home="${binds[0]%/"${first}"}"
fi
expected="$(jq -ce --arg guest "${guest}" --arg home "${home}" --argjson ports "${ports}" \
	-f "${root}/guest-state.jq" "${root}/guest-state.json")" || stale guest-state.json
for key in DOTFILES_GUEST_{NAME,STATE_DIR,TCP_VARS,STATE_VARS,BINDS}; do
	value="$(jq -er --arg k "${key}" '.env[$k] | strings' <<<"${expected}")" || stale "${key}"
	[[ ${want[${key}]:-} == "${value}" && ${!key-${value}} == "${value}" ]] || stale "${key}"
done
case "${1:-}" in
binds)
	for b in "${binds[@]}"; do
		if [ -L "${b}" ]; then
			bad "binds: ${b} is a symlink; it must be the real host directory"; continue
		fi
		[ -d "${b}" ] || {
			bad "binds: ${b} is not a directory"; continue
		}
		is_mountpoint "${b}" || bad "binds: ${b} is not mounted at its own path (the guest was not recreated with its guest-state binds)"
		[ -w "${b}" ] || bad "binds: ${b} is not writable by $(id -un)"
	done
	[ "${rc}" -ne 0 ] || echo "binds: ${binds[*]:-none} mounted at the host path"
	;;
state)
	d="${want[DOTFILES_GUEST_STATE_DIR]:-}"
	if [ -z "${d}" ] || ! is_mountpoint "${d}" || [ "$(findmnt -n -o FSTYPE --target "${d}")" = overlay ]; then
		bad "state: ${d:-DOTFILES_GUEST_STATE_DIR} is not a host bind; state written there would not survive a recreate"
	fi
	for v in ${want[DOTFILES_GUEST_STATE_VARS]:-}; do
		val="${!v:-}"
		[ "${val}" = "${want[${v}]:-}" ] || bad "state: ${v} is '${val}' in this process but '${want[${v}]:-}' in ${env_file}"
		case "${val}" in "${d}"/*) ;; *) bad "state: ${v}=${val} is outside ${d}" ;; esac
		# Resolve symlinks too: a link inside the bind that points out of it would write to the writable layer.
		case "$(readlink -m -- "${val}")" in "$(readlink -m -- "${d}")"/*) ;; *) bad "state: ${v}=${val} resolves outside ${d} ($(readlink -m -- "${val}"))" ;; esac
		parent="${val%/*}"
		[ -d "${parent}" ] && [ -w "${parent}" ] || bad "state: ${parent} (for ${v}) is missing or not writable"
		# A state directory itself must be writable too (a state file may not exist yet).
		[ ! -e "${val}" ] || [ -w "${val}" ] || bad "state: ${val} (${v}) is not writable"
	done
	[ "${rc}" -ne 0 ] || echo "state: ${want[DOTFILES_GUEST_STATE_VARS]:-none} under the host bind ${d}"
	;;
ignored)
	effective="$(mise settings get ignored_config_paths 2>/dev/null </dev/null)" || bad "ignored: mise settings get ignored_config_paths failed"
	# Whole-entry match: the setting prints as a list (["/a", "/b"] or one path per line); split it once.
	entries="$(tr -s '[],"'"'"' \t' '\n' <<<"${effective:-}")"
	for b in "${binds[@]}"; do
		case ":${MISE_IGNORED_CONFIG_PATHS:-}:" in *":${b}:"*) ;; *) bad "ignored: MISE_IGNORED_CONFIG_PATHS does not list ${b}" ;; esac
		grep -qxF -- "${b}" <<<"${entries}" || bad "ignored: mise's effective ignored_config_paths does not list ${b}"
	done
	[ "${rc}" -ne 0 ] || echo "ignored: mise ignores config under ${binds[*]:-none}"
	;;
port)
	for v in ${want[DOTFILES_GUEST_TCP_VARS]:-}; do
		reserved="$(jq -er --arg v "${v}" '.env[$v] | strings' <<<"${expected}")" || stale "${v}"
		[ "${!v:-}" = "${reserved}" ] || bad "port: ${v} is '${!v:-}' here but the ledger reserves ${reserved}"
		[ "${want[${v}]:-}" = "${reserved}" ] || bad "port: ${env_file} has ${v}=${want[${v}]:-} but the ledger reserves ${reserved}"
		# Guests have no ss: read the kernel's socket tables (shared with pc under --network host). Listening sockets
		# (state 0A) on the port, with the local address in kernel hex: 127.x.x.x ends in 7F, ::1 is 0...01000000, and
		# IPv4-mapped ::ffff:127.x.x.x is 0000000000000000FFFF0000 followed by the IPv4 word.
		if [ ! -r /proc/net/tcp ] || [ ! -r /proc/net/tcp6 ]; then
			bad "port: cannot read /proc/net/tcp or /proc/net/tcp6 to check listeners on ${v}=${reserved}"
			continue
		fi
		listeners="$(awk -v p="$(printf '%04X' "${reserved}")" '$4 == "0A" { split($2, a, ":"); if (a[2] == p) print a[1] }' \
			/proc/net/tcp /proc/net/tcp6 | sort -u)" || {
				bad "port: reading the socket tables failed for ${v}=${reserved}"
				continue
			}
		if [ -z "${listeners}" ]; then
			echo "port: ${v}=${reserved} matches the ledger; nothing listens on it yet"
			continue
		fi
		while IFS= read -r l; do
			case "${l}" in ??????7F | 00000000000000000000000001000000 | 0000000000000000FFFF0000??????7F) ;; *) bad "port: a socket listens on ${v}=${reserved} beyond loopback (kernel address ${l}); bind 127.0.0.1 only" ;; esac
		done <<<"${listeners}"
		[ "${rc}" -ne 0 ] || echo "port: ${v}=${reserved} matches the ledger and listens on loopback only"
	done
	;;
*)
	echo "usage: guest-state-check.sh binds|state|ignored|port" >&2
	exit 2
	;;
esac
exit "${rc}"
