# shellcheck shell=bash
# Fleet host detection and bounded, sequential guest dispatch for maintenance:daily.

# Identify whether this machine is a Docker-capable fleet host (pc or Mac host), VM, or container.
# Matches maintenance:daily's fleet_target() and host:reclaim.
host_role() {
	case "$(uname -s)" in
	Darwin)
		local vmm
		if ! vmm="$(sysctl -n kern.hv_vmm_present 2>/dev/null)"; then
			echo "$1: kern.hv_vmm_present probe failed; refusing to guess host identity" >&2
			return 1
		fi
		case "${vmm}" in
		0) echo mac ;;
		1)
			if [[ -f "${HOME}/.config/dotfiles-v2/vm-env.sh" ]]; then
				echo vm
			else
				echo macos-other
			fi
			;;
		*)
			echo "$1: unexpected kern.hv_vmm_present='${vmm}'" >&2
			return 1
			;;
		esac
		;;
	Linux)
		if [[ -e /.dockerenv || -e /run/.containerenv || ${container:-} == "docker" ]]; then
			echo container
		elif [[ -f "${HOME}/.config/dotfiles-v2/pc-env.sh" ]]; then
			echo pc
		else
			echo linux-other
		fi
		;;
	*)
		echo other
		;;
	esac
}

run_local_docker() {
	local limit="$1"
	shift
	local ctx="default"
	if [[ ${role:?} == "mac" ]]; then
		ctx="desktop-linux"
	fi
	timeout --kill-after=30 "${limit}" \
		env -u DOCKER_HOST -u DOCKER_CONTEXT -u DOCKER_TLS_VERIFY -u DOCKER_CERT_PATH -u DOCKER_CONFIG \
		docker --context "${ctx}" "$@"
}

# A lock-step sync freezes a guest for some seconds while it changes its checkout, and Docker refuses `exec` meanwhile.
# The caller supplies guest_docker <docker arguments...>.
wait_for_thaw() {
	# By the clock, not by polls: each `docker inspect` can itself take a minute.
	local name="$1" limit="${MAINTENANCE_THAW_SECONDS:-120}" paused
	local end=$((SECONDS + limit))
	while :; do
		paused="$(guest_docker inspect --format '{{.State.Paused}}' "${name}" </dev/null)" || paused=""
		[[ ${paused} != false ]] || return 0
		# Only "false" means it can run: no answer, or another one, is not "not frozen".
		if [[ ${paused} != true ]]; then
			echo "cannot tell whether ${name} is paused: docker inspect gave no true or false answer" >&2
			return 1
		fi
		if ((SECONDS >= end)); then
			echo "${name} is still paused after ${limit} seconds" >&2
			return 1
		fi
		sleep 5
	done
}

# Whether Docker refused the command for a freeze, so that it never ran. Arguments: exit status, stdout file, stderr file.
refused_for_a_freeze() {
	local rc="$1" last
	local paused='^(Error response from daemon: )?Container [^ ]+ is paused, unpause the container before exec$'
	((rc != 1)) || ! grep -q "Error response from daemon: .* is paused, unpause the container before exec" "$3" || return 0
	# A pause that lands after Docker accepted the exec is reported on stdout, with 128 or even 0, and ends in CRLF.
	# The exit 0 form has no daemon prefix (#1831).
	last="$(LC_ALL=C awk '{ sub(/\r$/, "") } NF { line = $0 } END { print line }' "$2")"
	[[ ${last} =~ ${paused} ]] && ((rc == 0 || rc == 1 || rc == 128)) && return 0
	((rc == 128)) && [[ ${last} == "cannot exec in a paused state"* ||
		${last} == "OCI runtime exec failed:"*paused* ]]
}

# Run a command against a guest once it is not frozen, and once more when Docker refused it for a freeze.
# The caller sets pipefail.
past_a_freeze() {
	local name="$1" output errors rc=0 attempt
	shift
	output="$(mktemp)" || return 1
	errors="$(mktemp)" || {
		rm -f "${output}"
		return 1
	}
	for attempt in 1 2; do
		wait_for_thaw "${name}" || {
			rc=1
			break
		}
		rc=0
		{ { "$@" 2>&1 1>&3 3>&- | tee "${errors}" >&2; } 3>&1 | tee "${output}"; } || rc=$?
		# Only Docker's refusal means the command never ran. Any other result stands.
		refused_for_a_freeze "${rc}" "${output}" "${errors}" || break
		# Refused both times: it is not done, whatever Docker's exit status says.
		((attempt < 2 || rc != 0)) || rc=1
	done
	rm -f "${output}" "${errors}"
	return "${rc}"
}

# The calling task supplies run_guest_check <name> <timeout>.
run_container_checks() {
	local task="$1" description="$2" timeout_s="$3" role="$4" failed=0
	[[ ${role} == "pc" || ${role} == "mac" ]] || return 0
	if ! command -v docker >/dev/null 2>&1; then
		if [[ ${role} == "pc" ]]; then
			echo "FAIL: ${task}: docker not found on pc" >&2
			return 1
		else
			echo "SKIP: ${task}: docker not installed on ${role}"
		fi
		return 0
	fi
	# shellcheck disable=SC2329 # wait_for_thaw calls it
	guest_docker() { run_local_docker 60 "$@"; }
	local list_out
	# A frozen guest is not "running" to Docker: list it too, or its step is left out without a word.
	if ! list_out="$(run_local_docker 60 ps --filter status=running --filter status=paused --format '{{.Names}}|{{.Label "io.dotfiles-v2.project"}}' </dev/null 2>&1)"; then
		if [[ ${role} == "mac" ]]; then
			echo "SKIP: ${task}: Docker Desktop not reachable on mac (${list_out})"
		else
			echo "FAIL: ${task}: cannot list running containers on pc (${list_out})" >&2
			return 1
		fi
		return 0
	fi
	local -a containers=()
	local cname proj_label
	while IFS='|' read -r cname proj_label; do
		[[ -n ${cname} ]] || continue
		if [[ ${cname} == "dotfiles-v2" ]]; then
			containers+=("${cname}")
		elif [[ ${cname} == proj-* && ${cname} != *-candidate-* && ${cname} != *-failed-* && -n ${proj_label} ]]; then
			containers+=("${cname}")
		fi
	done < <(printf '%s\n' "${list_out}" | LC_ALL=C sort)

	if ((${#containers[@]} == 0)); then
		echo "${task}: no running dotfiles-v2 or proj-* containers on ${role}"
		return 0
	fi

	# Keep downloads and full filesystem scans sequential across the guests.
	for cname in "${containers[@]}"; do
		if [[ ${usage_dry_run:-false} == "true" ]]; then
			echo "DRY-RUN: would run ${description} in container ${cname} (timeout ${timeout_s}s)"
			continue
		fi
		echo "=== ${task} [container:${cname}] (timeout ${timeout_s}s) ==="
		local rc=0
		past_a_freeze "${cname}" run_guest_check "${cname}" "${timeout_s}" || rc=$?
		if ((rc != 0)); then
			local inspect_out inspect_rc=0
			inspect_out="$(run_local_docker 60 inspect --format '{{.State.Running}}' "${cname}" </dev/null 2>&1)" || inspect_rc=$?
			if ((inspect_rc == 0)) && [[ ${inspect_out} == "false" ]]; then
				echo "SKIP: ${task} [container:${cname}] stopped before check finished"
			# Docker 29 writes "no such object" in lower case (#1849).
			elif ((inspect_rc != 0)) && [[ ${inspect_out} == *[Nn]"o such container"* || ${inspect_out} == *[Nn]"o such object"* ]]; then
				echo "SKIP: ${task} [container:${cname}] removed before check finished"
			elif ((inspect_rc != 0)); then
				echo "FAIL: ${task} [container:${cname}] (rc=${rc}; docker inspect failed rc=${inspect_rc}: ${inspect_out})" >&2
				failed=1
			else
				echo "FAIL: ${task} [container:${cname}] (rc=${rc})" >&2
				failed=1
			fi
		fi
	done
	return "${failed}"
}
