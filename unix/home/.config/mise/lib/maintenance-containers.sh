# shellcheck shell=bash
# Fleet host detection and bounded, sequential guest dispatch for maintenance:daily.

# Identify whether this machine is a Docker-capable fleet host (pc or Mac host), VM, or container.
# Matches maintenance:daily's fleet_target() and host:reclaim.
host_role() {
	if command -v cpp-core-host-role >/dev/null 2>&1; then
		cpp-core-host-role "$1"
		return
	fi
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
	local name="$1" tries=0 paused
	while :; do
		paused="$(guest_docker inspect --format '{{.State.Paused}}' "${name}" 2>/dev/null </dev/null)" || paused=""
		[[ ${paused} != false ]] || return 0
		# Only "false" means it can run: no answer, or another one, is not "not frozen".
		if [[ ${paused} != true ]]; then
			echo "cannot tell whether ${name} is paused: docker inspect answered neither true nor false" >&2
			return 1
		fi
		if ((tries++ >= 24)); then
			echo "${name} is still paused after two minutes" >&2
			return 1
		fi
		sleep 5
	done
}

# Run a command against a guest once it is not frozen, and once more when Docker refused it for a freeze.
# The caller sets pipefail.
past_a_freeze() {
	local name="$1" errors rc=0 refused=false
	shift
	wait_for_thaw "${name}" || return 1
	errors="$(mktemp)" || return 1
	{ "$@" 2>&1 1>&3 3>&- | tee "${errors}" >&2; } 3>&1 || rc=$?
	# Only Docker's refusal means the command never ran. Any other failure stands.
	if ((rc == 1)) && grep -q "Error response from daemon: .* is paused, unpause the container before exec" "${errors}"; then
		refused=true
	fi
	rm -f "${errors}"
	[[ ${refused} == true ]] || return "${rc}"
	wait_for_thaw "${name}" || return 1
	"$@"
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
			elif ((inspect_rc != 0)) && [[ ${inspect_out} == *"No such container"* || ${inspect_out} == *"No such object"* ]]; then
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
