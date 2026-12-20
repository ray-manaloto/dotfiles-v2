# shellcheck shell=bash
# Per-guest host-backed state for project guests (docker/ubuntu/guest-state.json, rendered by guest-state.jq): binds,
# env, host directories, tools and pitchfork daemons. A guest with no entry renders empty lists, so nothing changes for it.
# shellcheck disable=SC2034 # read by the scripts that source this file
guest_state='{"binds":[],"env":{},"mkdirs":[],"tools":[],"daemons":[]}'
# shellcheck disable=SC2034
guest_extra_mounts='[]'

# Usage: guest_state_render <Docker host home> [<guest-ports.json entry>]. Reads ${root} and ${name}.
guest_state_render() {
	local home="$1" ports="${2:-}" listed
	# A guest without an entry needs no port lookup: render the empty state. A missing or malformed file fails, so
	# validate it first (guest-state.jq with an empty guest only validates).
	jq -e --arg guest "" --arg home "" -f "${root:?}/docker/ubuntu/guest-state.jq" "${root}/docker/ubuntu/guest-state.json" >/dev/null || return 1
	listed="$(jq -r --arg guest "${name:?}" 'any(.[]; .guest == $guest)' "${root:?}/docker/ubuntu/guest-state.json")" || return 1
	if [[ ${listed} == false ]]; then
		printf '%s\n' "${guest_state}"
		return 0
	fi
	if [[ -z ${ports} ]]; then
		ports="$(jq -ce --arg guest "${name:?}" -f "${root:?}/docker/ubuntu/guest-ports.jq" "${root}/docker/ubuntu/guest-ports.json")" || return 1
	fi
	jq -ce --arg guest "${name:?}" --arg home "${home}" --argjson ports "${ports}" \
		-f "${root:?}/docker/ubuntu/guest-state.jq" "${root}/docker/ubuntu/guest-state.json"
}
