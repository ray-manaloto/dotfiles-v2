# shellcheck shell=bash
# A pin or rollback can move back. Keep every commit reachable from the fetched tip or the restored revision.
shared_checkout() {
	if command -v cpp-core-shared-checkout >/dev/null 2>&1; then
		cpp-core-shared-checkout "$@"
		return
	fi
	local dir=$1 branch=$2 revision=$3 tip=${4:-$3} r extra rc=0
	local -a flags=(--detach)
	for r in HEAD "refs/heads/${branch}"; do
		if [[ ${r} != HEAD ]]; then
			[[ -n ${branch} ]] || break
			flags=(-B "${branch}")
			git -C "${dir}" show-ref --exists "${r}" || rc=$?
			[[ ${rc} != 2 ]] || continue
		fi
		if ((rc)) || ! extra="$(git -C "${dir}" rev-list -1 "${r}" --not "${tip}" "${revision}")" || [[ -n ${extra} ]]; then
			echo "container: cannot safely move /workspace. Check git log --oneline ${tip}..${r} there and preserve local commits before retrying." >&2
			return 3
		fi
	done
	git -C "${dir}" -c core.hooksPath=/dev/null checkout -q "${flags[@]}" --no-overwrite-ignore "${revision}"
}
