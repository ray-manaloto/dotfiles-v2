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

run_bounded() {
	local limit="$1"
	shift
	if command -v timeout >/dev/null 2>&1; then
		timeout --kill-after=30 "${limit}" "$@"
	elif command -v gtimeout >/dev/null 2>&1; then
		gtimeout --kill-after=30 "${limit}" "$@"
	else
		python3 -I -B -c '
import subprocess, sys
limit = int(sys.argv[1])
try:
	sys.exit(subprocess.run(sys.argv[2:], check=False, timeout=limit).returncode)
except subprocess.TimeoutExpired:
	sys.exit(124)
' "${limit}" "$@"
	fi
}

run_local_docker() {
	local limit="$1"
	shift
	local ctx="default"
	if [[ ${role:?} == "mac" ]]; then
		ctx="desktop-linux"
	fi
	run_bounded "${limit}" \
		env -u DOCKER_HOST -u DOCKER_CONTEXT -u DOCKER_TLS_VERIFY -u DOCKER_CERT_PATH -u DOCKER_CONFIG \
		docker --context "${ctx}" "$@"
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
	local list_out
	if ! list_out="$(run_local_docker 60 ps --filter status=running --format '{{.Names}}|{{.Label "io.dotfiles-v2.project"}}' </dev/null 2>&1)"; then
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
		run_guest_check "${cname}" "${timeout_s}" || rc=$?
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
