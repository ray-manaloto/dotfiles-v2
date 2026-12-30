# shellcheck shell=bash
# Project guest identity and workspace transaction shared by up and sync.

project="${usage_project:-}"
project_repo=""
if [[ -n ${project} ]]; then
	# The owner must be ray-manaloto: every [leases.gh-<repo>] mints from that one App installation, so
	# another owner's repository of the same name would get a token for ours. Repository names are limited
	# to letters, digits and '-', so proj-<lowercase repo> is one-to-one (GitHub names ignore case) and
	# two projects can never share a container, volumes, registration or Tailscale name.
	if [[ ! ${project} =~ ^ray-manaloto/[A-Za-z0-9][A-Za-z0-9-]*$ ]]; then
		echo "project guest: --project must be ray-manaloto/<repo> with only letters, digits and '-' in <repo>, got '${project}'" >&2
		exit 1
	fi
	if [[ ${target:?} != pc ]]; then
		echo "project guest: --project runs project guests on pc only (--target pc)" >&2
		exit 1
	fi
	# One spelling everywhere (lease gh-<repo>, registration, labels): GitHub names ignore case.
	project="$(printf '%s' "${project}" | tr '[:upper:]' '[:lower:]')"
	if [[ ${project} == "${slug_repo}" ]]; then
		echo "project guest: ${slug_repo} is the dotfiles-v2 container; omit --project" >&2
		exit 1
	fi
	project_repo="${project}"
	name="proj-${project#*/}"
	# The callers verify every one of these volumes.
	# shellcheck disable=SC2034
	project_volumes=(workspace build board claude codex opencode zcode tailscale project agy)
	if [[ ${#name} -gt 55 ]]; then
		echo "project guest: repository name too long for a Tailscale name: '${project}'" >&2
		exit 1
	fi
	slug_repo="${project}"
fi

# The local driver rejects this deliberately unsupported create option. Moby
# resolves existing volumes before calling the driver, so a missing name
# fails closed. A plain --mount creates an unlabelled volume on a miss.
project_mount_options="volume-driver=local,volume-opt=dotfiles-v2.require-existing=true"
# The git-only helper needs an image the daemon still has. The guest's own image ID can vanish (its tag was
# repointed and the old image pruned), which used to kill the sync with "No such image" deep in the
# transaction. Usage: project_helper_image <preferred-image> <docker command...>. Prints the first of the
# guest's image, the project image tag, then the shared dotfiles-v2:dev tag that the daemon can inspect, or
# fails early with the reason. The tag fallbacks are git-capable dotfiles-v2 images built from the same recipe.
project_helper_image() {
	local preferred="$1" candidate
	shift
	for candidate in "${preferred}" "dotfiles-v2:proj-${name#proj-}" "dotfiles-v2:dev"; do
		[[ -n ${candidate} ]] || continue
		if "$@" image inspect --format '{{.Id}}' "${candidate}" >/dev/null 2> >(sed -E '/^Error( response from daemon)?: No such image: /d' >&2); then
			[[ ${candidate} == "${preferred}" ]] ||
				echo "container:sync: guest image ${preferred:-unknown} is gone from the daemon; using ${candidate} for the git helper" >&2
			printf '%s' "${candidate}"
			return 0
		else
			# A failed transport says nothing about any of the image tags.
			case $? in 124 | 137 | 255) return 1 ;; esac
		fi
	done
	echo "container:sync: no helper image: guest image ${preferred:-unknown}, dotfiles-v2:proj-${name#proj-} and dotfiles-v2:dev are all missing on the daemon; run mise run container:up --project ${project_repo:-<owner>/<repo>} to rebuild (volumes are kept)" >&2
	return 1
}

project_workspace_helper=""
project_workspace_helper_name=""
# shellcheck disable=SC2034 # consumed by tasks/container/sync recovery
project_workspace_helper_was_dead=false

# Keep Docker in the rollout's process group so cancellation reaches it while Bash waits.
# Creating the helper can take longer than a control request, even during rollback.
project_workspace_control=(timeout --foreground -k 5 30)
project_workspace_start_seconds=180
project_workspace_git_limit=(timeout --foreground -k 5 600)

# Docker can wrap ssh's status in its own nonzero exit. Keep the original
# diagnostic and never pass a partial first response to the caller.
ssh_dropped() {
	case $1 in
	255) return 0 ;;
	1 | 125) grep -Eq 'ssh .*exit(ed with)? (exit )?status 255([^0-9]|$)' "$2" ;;
	*) return 1 ;;
	esac
}

# A read can be repeated after loss of the reply. A fetch or permit creation
# can only be repeated on an SSH handshake failure, before command dispatch.
sync_retry() {
	local kind="$1" attempt rc out="${policy_copy_dir:?}/read.out" err="${policy_copy_dir}/read.err"
	shift
	for attempt in 1 2; do
		rc=0
		"$@" >"${out}" 2>"${err}" || rc=$?
		[[ ! -s ${err} ]] || cat "${err}" >&2
		if ((rc == 0)); then
			cat "${out}"
			return
		fi
		if ! ssh_dropped "${rc}" "${err}"; then
			case ${rc} in
			124 | 137) echo "container:sync: ${kind} timed out on ${target}" >&2 ;;
			5) return 1 ;; # Only a confirmed guest mismatch may request a rebuild.
			esac
			return "${rc}"
		fi
		if [[ ${kind} != read ]] && ! grep -Eq '(kex|ssh)_exchange_identification:' "${err}"; then
			echo "container:sync: SSH connection to ${host:?} lost during ${kind}; not retrying" >&2
			return 255
		fi
		if ((attempt == 2)); then
			echo "container:sync: SSH connection to ${host} failed twice during ${kind}" >&2
			return 255
		fi
		echo "container:sync: SSH connection to ${host} failed; retrying ${kind} once" >&2
		sleep "1.$((RANDOM % 1000))"
	done
}

# Only the short Git queries use this prefix. Fetch, checkout, rollback and
# helper teardown must never inherit retries.
project_read() {
	local -a project_workspace_git_limit=(sync_retry read "${project_workspace_control[@]}")
	case $1 in
	rev-parse | merge-base | show) project_workspace_git "$@" ;;
	*) return 64 ;;
	esac
}

start_project_workspace_helper() {
	local image="$1" helper_name="${2:-}" ttl="${DOTFILES_WORKSPACE_HELPER_TTL:-1800}" id
	local -a name_args=()
	[[ ${ttl} =~ ^[1-9][0-9]*$ ]] || ttl=1800
	project_workspace_helper=""
	project_workspace_helper_name=""
	project_workspace_helper_was_dead=false
	if [[ -n ${helper_name} ]]; then
		name_args=(--name "${helper_name}")
		project_workspace_helper_name="${helper_name}"
	fi
	# A git-only helper, not a development guest: it keeps Docker's default isolation and only
	# mounts the workspace volume (a missing volume fails closed). Bounded sleep ensures an
	# abandoned helper after a hard kill or permanent SSH loss exits on its own instead of
	# holding the volume forever; --init reaps children and exits promptly on `docker stop`.
	# pc-docker.sh selects the endpoint in the caller.
	# shellcheck disable=SC2154
	id="$(timeout --foreground -k 5 "${project_workspace_start_seconds}" "${pc_docker[@]}" run -d --init -e container=docker --ipc private \
		${name_args[@]+"${name_args[@]}"} \
		--mount "type=volume,src=${name}-workspace,dst=/workspace,${project_mount_options}" -w /workspace \
		"${image}" /bin/sleep "${ttl}" </dev/null)" || {
			local rc=$? state removed
			((rc == 124 || rc == 137)) || return "${rc}"
			echo "container:sync: helper-start timed out after ${project_workspace_start_seconds}s (${helper_name})" >&2
			local -a docker=("${project_workspace_control[@]}" "${pc_docker[@]}")
			# Docker refuses non-forced rm if a late start wins the race. Once
			# removal begins, the daemon rejects further starts of that ID.
			if [[ -n ${helper_name} ]] &&
				state="$("${docker[@]}" container inspect --format '{{.State.Status}}|{{.State.StartedAt}}|{{.Id}}' "${helper_name}" </dev/null)" &&
				[[ ${state} =~ ^created\|(0001-01-01T00:00:00Z)?\|([0-9a-f]{64})$ ]]; then
				id="${BASH_REMATCH[2]}"
				if removed="$("${docker[@]}" rm "${id}" </dev/null)" && [[ ${removed} == "${id}" ]]; then
					project_workspace_helper_name=""
				fi
			fi
			return 124
		}
	if [[ ! ${id} =~ ^[0-9a-f]{64}$ ]]; then
		echo "project guest: invalid workspace helper ID" >&2
		return 1
	fi
	project_workspace_helper="${id}"
	project_workspace_helper_name=""
}

# A transport error can quote Docker output. Accept only the daemon's complete answer
# for our immutable ID, with the Docker CLI's not-found exit status. Formatted
# inspect may still print a blank line on stdout.
workspace_helper_missing() {
	[[ $1 =~ ^[0-9a-f]{64}$ && $2 == 1 && $3 =~ ^[[:space:]]*$ &&
		($4 == "Error: No such container: $1" || $4 == "Error response from daemon: No such container: $1") ]]
}

stop_project_workspace_helper() {
	local id="${project_workspace_helper:-}" pending="${project_workspace_helper_name:-}"
	local err="" inspect_rc=0 stop_err="" stop_rc=0 rm_err="" rm_rc=0
	local err_file="${policy_copy_dir:?}/helper.err"
	# shellcheck disable=SC2154
	local -a docker=("${project_workspace_control[@]}" "${pc_docker[@]}")
	local drain_tries="${DOTFILES_WORKSPACE_HELPER_DRAIN_TRIES:-15}"
	[[ ${drain_tries} =~ ^[1-9][0-9]*$ ]] || drain_tries=15
	project_workspace_helper_was_dead=false
	if [[ -z ${id} && -n ${pending} ]]; then
		# A name can recover an ID after a lost run reply. Its absence cannot prove removal.
		if ! id="$("${docker[@]}" container inspect --format '{{.Id}}' "${pending}" </dev/null)" ||
			[[ ! ${id} =~ ^[0-9a-f]{64}$ ]]; then
			echo "project guest: could not inspect pending workspace helper ${pending}" >&2
			return 1
		fi
		project_workspace_helper="${id}"
		project_workspace_helper_name=""
	fi
	[[ -n ${id} ]] || return 0
	# Never SIGKILL an active docker exec (e.g. an in-flight git checkout or fetch after a dropped SSH
	# connection): `docker stop` ends PID 1 (/bin/sleep under --init) immediately and PID-namespace
	# teardown would SIGKILL the running exec without running git's SIGTERM lockfile cleanup. Wait
	# boundedly for active execs to finish; fail closed if any stay active or state is unreadable.
	local state="" running="" execs="" try
	for ((try = 0; try < drain_tries; try++)); do
		inspect_rc=0
		state="$("${docker[@]}" container inspect --format '{{.State.Running}}|{{len .ExecIDs}}' "${id}" 2>"${err_file}" </dev/null)" || inspect_rc=$?
		if ((inspect_rc != 0)); then
			err="$(<"${err_file}")"
			if workspace_helper_missing "${id}" "${inspect_rc}" "${state}" "${err}"; then
				# The previous rm may have succeeded without a reply. If checkout was
				# interrupted, still check for stale Git locks during recovery.
				project_workspace_helper_was_dead=true
				project_workspace_helper=""
				return 0
			fi
			echo "project guest: could not inspect workspace helper ${id}: ${err:-exit ${inspect_rc}}" >&2
			return "${inspect_rc}"
		fi
		[[ ! -s ${err_file} ]] || cat "${err_file}" >&2
		if [[ ! ${state} =~ ^(true|false)\|([0-9]+)$ ]]; then
			echo "project guest: unreadable workspace helper state for ${id}: ${state}" >&2
			return 1
		fi
		running="${BASH_REMATCH[1]}"
		execs="${BASH_REMATCH[2]}"
		# 137 can mean either a dead container or a hard timeout on the Docker client.
		# Only a confirmed dead helper permits recovery in that case.
		if [[ ${1:-0} == 137 && ${running} == true ]]; then
			echo "project guest: workspace helper request killed while ${id} is still running" >&2
			return 1
		fi
		if [[ ${running} == false || ${execs} == 0 ]]; then
			break
		fi
		if ((try + 1 < drain_tries)); then
			sleep 1
		fi
	done
	if [[ ${running} == true && ${execs} != 0 ]]; then
		echo "project guest: workspace helper ${id} still has ${execs} active exec session(s); refusing to kill in-flight git work" >&2
		return 1
	fi
	if [[ ${running} == false ]]; then
		# shellcheck disable=SC2034 # consumed by tasks/container/sync recovery
		project_workspace_helper_was_dead=true
	else
		# Stop the idle helper, then remove it without --force: non-forced `docker rm` succeeds
		# only when the daemon confirms the container is stopped and removed.
		stop_err="$("${docker[@]}" stop -t 5 "${id}" 2>&1 >/dev/null </dev/null)" || stop_rc=$?
	fi
	# The helper may have exited before the stop reply timed out. Never repeat
	# stop. Only a confirmed non-forced removal of this ID resolves that timeout.
	state="$("${docker[@]}" rm "${id}" 2>"${err_file}" </dev/null)" || rm_rc=$?
	if ((stop_rc == 124 || stop_rc == 137)); then
		echo "project guest: workspace helper stop timed out for ${id}" >&2
		if ((rm_rc != 0)) || [[ ${state} != "${id}" ]]; then
			return 124
		fi
	fi
	if ((rm_rc != 0)); then
		rm_err="$(<"${err_file}")"
		if ((rm_rc == 124 || rm_rc == 137)); then
			echo "project guest: workspace helper removal timed out for ${id}" >&2
			return 124
		fi
		# A lost reply can happen during EXIT recovery too, when there is no later retry.
		# Ask by full ID once, without repeating the destructive operation.
		if ! workspace_helper_missing "${id}" "${rm_rc}" "${state}" "${rm_err}"; then
			inspect_rc=0
			state="$("${docker[@]}" container inspect --format '{{.Id}}' "${id}" 2>"${err_file}" </dev/null)" || inspect_rc=$?
			err="$(<"${err_file}")"
			if ! workspace_helper_missing "${id}" "${inspect_rc}" "${state}" "${err}"; then
				[[ -z ${stop_err} ]] || echo "project guest: workspace helper stop failed (${stop_rc}): ${stop_err}" >&2
				echo "project guest: could not remove workspace helper ${id}: ${rm_err:-exit ${rm_rc}}${err:+; inspect: ${err}}" >&2
				return 1
			fi
		fi
	fi
	project_workspace_helper=""
	project_workspace_helper_name=""
}

project_workspace_git() {
	if [[ -n ${project_workspace_helper:-} ]]; then
		# Disable background auto-gc/maintenance so a fetch cannot fork a daemonized git gc child
		# inside the long-lived helper (which would outlive the exec and bypass ExecIDs draining).
		# shellcheck disable=SC2154
		"${project_workspace_git_limit[@]}" "${pc_docker[@]}" exec -w /workspace "${project_workspace_helper}" \
			git -c core.hooksPath=/dev/null -c gc.auto=0 -c maintenance.auto=false "$@" </dev/null
	else
		project_workspace_git_helper run "$@"
	fi
}

project_workspace_git_helper() {
	local -a launch=("$1")
	shift
	if [[ ${launch[0]} == run ]]; then launch+=(--rm); fi
	# A git-only helper, not a development guest: it keeps Docker's default isolation.
	# pc-docker.sh selects the endpoint in the caller.
	# shellcheck disable=SC2154
	"${pc_docker[@]}" "${launch[@]}" --init -e container=docker --ipc private \
		--mount "type=volume,src=${name}-workspace,dst=/workspace,${project_mount_options}" -w /workspace \
		"${rollback_image}" git -c core.hooksPath=/dev/null -c gc.auto=0 -c maintenance.auto=false "$@" </dev/null
}

workspace_target_tip() {
	project_workspace_git for-each-ref --format='%(refname) %(objectname) %(symref)' "refs/heads/${ref:?}" |
		awk -v target="refs/heads/${ref}" '$1 == target {if (NF != 2) exit 1; print $2}'
}

remember_workspace() {
	rollback_image="$1"
	if [[ -n ${project_workspace_helper:-} && -n ${workspace_sha:-} ]]; then
		local snap
		# Read HEAD, target tip, commit sha and porcelain status in one docker exec (runs while guest is paused).
		# shellcheck disable=SC2016,SC2154
		snap="$("${project_workspace_git_limit[@]}" "${pc_docker[@]}" exec -w /workspace "${project_workspace_helper}" /bin/bash -euo pipefail -c '
			g() { git -c core.hooksPath=/dev/null -c gc.auto=0 -c maintenance.auto=false "$@"; }
			branch="$(g rev-parse --symbolic-full-name HEAD)"
			tip="$(g for-each-ref --format="%(refname) %(objectname) %(symref)" "refs/heads/$1" |
				awk -v target="refs/heads/$1" "\$1 == target {if (NF != 2) exit 1; print \$2}")"
			before="$(g rev-parse --verify "HEAD^{commit}")"
			status="$(g --no-optional-locks status --porcelain --untracked-files=all)"
			printf "%s\n%s\n%s\n%s\nEND" "${branch}" "${tip}" "${before}" "${status}"
		' bash "${ref:?}" </dev/null)" || return
		[[ ${snap} == *$'\n'*$'\n'*$'\n'*$'\nEND' ]] || return 1
		snap="${snap%$'\nEND'}"
		workspace_branch="${snap%%$'\n'*}"
		snap="${snap#*$'\n'}"
		workspace_target_before="${snap%%$'\n'*}"
		snap="${snap#*$'\n'}"
		workspace_before="${snap%%$'\n'*}"
		workspace_status_before="${snap#*$'\n'}"
		[[ ${workspace_before} =~ ^[0-9a-f]{40}$ ]]
		return
	fi
	workspace_branch="$(project_workspace_git rev-parse --symbolic-full-name HEAD)" || return 1
	# An empty result means this exact branch did not exist before the upgrade.
	workspace_target_before="$(workspace_target_tip)" || return 1
	if [[ -z ${workspace_sha} ]]; then
		project_workspace_git fetch -q "${repo_url:?}" "${ref}" || return 1
		workspace_sha="$(project_workspace_git rev-parse --verify 'FETCH_HEAD^{commit}')" || return 1
	fi
	workspace_status_before="$(project_workspace_git --no-optional-locks status --porcelain --untracked-files=all)" || return 1
	workspace_before="$(project_workspace_git rev-parse --verify 'HEAD^{commit}')" || return 1
	[[ ${workspace_before} =~ ^[0-9a-f]{40}$ ]]
}

restore_workspace() {
	local current original head branch dirty target_ref="refs/heads/${ref}"
	current="$(workspace_target_tip)" || return 1
	head="$(project_workspace_git rev-parse --verify HEAD)" || return 1
	branch="$(project_workspace_git rev-parse --symbolic-full-name HEAD)" || return 1
	if [[ ${head} == "${workspace_before}" && ${branch} == "${workspace_branch}" && ${current} == "${workspace_target_before}" ]]; then
		dirty="$(project_workspace_git --no-optional-locks status --porcelain --untracked-files=all)" || return 1
		[[ ${dirty} == "${workspace_status_before}" ]] && return 0
	fi
	if [[ ${current} != "${workspace_target_before}" && ${current} != "${workspace_sha}" ]]; then
		echo "project guest: ${target_ref} changed unexpectedly; refusing rollback" >&2
		return 1
	fi
	if [[ ${workspace_branch} != HEAD && ${workspace_branch} != "${target_ref}" ]]; then
		original="$(project_workspace_git rev-parse --verify "${workspace_branch}")" || return 1
		[[ ${original} == "${workspace_before}" ]] || return 1
	fi
	project_workspace_git checkout --no-overwrite-ignore --detach "${workspace_before}" || return 1
	if [[ ${current} != "${workspace_target_before}" ]]; then
		if [[ -n ${workspace_target_before} ]]; then
			project_workspace_git update-ref --no-deref "${target_ref}" "${workspace_target_before}" "${workspace_sha}" || return 1
		else
			project_workspace_git update-ref --no-deref -d "${target_ref}" "${workspace_sha}" || return 1
		fi
	fi
	if [[ ${workspace_branch} != HEAD ]]; then
		project_workspace_git checkout --no-overwrite-ignore --no-guess "${workspace_branch#refs/heads/}" || return 1
	fi
	dirty="$(project_workspace_git --no-optional-locks status --porcelain --untracked-files=all)" || return 1
	[[ ${dirty} == "${workspace_status_before}" ]] || {
		echo "project guest: restored workspace status differs; inspect local changes" >&2; return 1
	}
}

# Clone or update the guest's dotfiles-v2 checkout in its workspace volume from a throwaway container of
# the new image (no secrets, no other mounts), pinned to the verified commit like the host checkout.
# Mode `check` runs only the safety checks (local edits, local commits) and changes nothing but git's fetch
# state, so it can run before the old guest is removed; mode `apply` checks again and moves the checkout.
sync_project_workspace() {
	local mode="$1" image="$2"
	shift 2
	local -a exec_cmd=()
	if [[ -n ${project_workspace_helper:-} ]]; then
		# Reuse the caller's running workspace helper (same image, isolation and workspace-only volume mount).
		# shellcheck disable=SC2016
		[[ ${mode} == check ]] || "$@" exec -u 0 -e PATH=/usr/sbin:/usr/bin:/sbin:/bin "${project_workspace_helper}" /bin/sh -euc '[ "$(/usr/bin/stat -c %U /workspace)" = dev ] || /usr/bin/chown dev:dev /workspace' </dev/null
		exec_cmd=("$@" exec -w /workspace "${project_workspace_helper}")
	else
		# A git-only helper, not a development guest: it keeps Docker's default isolation.
		local -a run=("$@" run --rm --init -e container=docker --ipc private --mount "type=volume,src=${name}-workspace,dst=/workspace,${project_mount_options}")
		# The new volume mounts root-owned: hand only its top folder to dev, as root with a system PATH.
		# shellcheck disable=SC2016
		[[ ${mode} == check ]] || "${run[@]}" -u 0 -e PATH=/usr/sbin:/usr/bin:/sbin:/bin "${image}" /bin/sh -euc '[ "$(/usr/bin/stat -c %U /workspace)" = dev ] || /usr/bin/chown dev:dev /workspace' </dev/null
		exec_cmd=("${run[@]}" "${image}")
	fi
	# shellcheck disable=SC2016
	"${exec_cmd[@]}" /bin/bash -euo pipefail -c '
		g() { git -c core.hooksPath=/dev/null -c gc.auto=0 -c maintenance.auto=false "$@"; }
		if [ -d /workspace/.git ]; then
			# Phase 2 must read exactly the verified commit: refuse local edits and local mise overrides.
			if [ "$4" != true ]; then
				hidden="$(g -C /workspace ls-files -v | awk "/^[[:lower:]S] / {found=1} END {print found+0}")"
				if [ "${hidden}" != 0 ]; then
					echo "project guest: clear assume-unchanged and skip-worktree flags before syncing /workspace" >&2
					exit 1
				fi
				dirty="$(g -C /workspace status --porcelain --untracked-files=all)"
				local_mise="$(g -C /workspace ls-files --others --ignored --exclude-standard -- "*mise.local.toml" "*mise.*.local.toml" "*.mise.local.toml")"
				if [ -n "${dirty}${local_mise}" ]; then
					echo "project guest: the guest /workspace has local changes; resolve them inside the guest before retrying:" >&2
					printf "%s\n" "${dirty}" "${local_mise}" | sed "/^$/d" >&2
					exit 1
				fi
			fi
			# Fetch from the expected repository, never from whatever origin the guest configured.
			if [ "$6" != true ]; then g -C /workspace fetch -q --no-auto-maintenance "$1" "$2"; fi
			target="${3:-$(g -C /workspace rev-parse FETCH_HEAD)}"
			# checkout -B would move the branch: refuse when HEAD or the branch holds commits the target
			# lacks (they would survive only in the reflog).
			if [ "$4" != true ]; then
				for r in HEAD "refs/heads/$2"; do
					if [ "$r" != HEAD ]; then
						lookup_rc=0
						g -C /workspace show-ref --exists "$r" || lookup_rc=$?
						case "$lookup_rc" in
							0) ;;
							2) continue ;;
							*) echo "could not inspect workspace ref $r" >&2; exit 1 ;;
						esac
					fi
					ahead="$(g -C /workspace rev-list -n 1 "$target..$r")"
					if [ -n "$ahead" ]; then
						echo "project guest: the guest /workspace $r has commits that $target lacks; preserve them before moving the branch and retrying" >&2
						exit 1
					fi
				done
			fi
			[ "$5" = check ] && exit 0
			g -C /workspace checkout --no-overwrite-ignore -q -B "$2" "$target"
		elif [ "$6" = true ]; then
			echo "project guest: expected an existing /workspace checkout" >&2
			exit 1
		elif [ -n "$(ls -A /workspace)" ]; then
			echo "project guest: /workspace volume is not empty and not a checkout" >&2
			exit 1
		elif [ "$5" = check ]; then
			exit 0
		else
			g clone -q -b "$2" "$1" /workspace
		fi
		[ -z "$3" ] || g -C /workspace checkout --no-overwrite-ignore -q -B "$2" "$3"
	' bash "${repo_url}" "${ref}" "${workspace_sha}" "${usage_allow_drift:-false}" "${mode}" "${workspace_offline:-false}" </dev/null
}

require_project_volume() {
	local volume="$1" identity
	shift
	identity="$("$@" volume inspect --format '{{.Driver}}|{{if .Options}}configured{{else}}default{{end}}|{{index .Labels "io.dotfiles-v2.project"}}' "${volume}")" || return 1
	if [[ ${identity} != "local|default|"* ]]; then
		echo "project guest: volume ${volume} must use the local driver with default options" >&2
		return 1
	fi
	if [[ ${identity} != "local|default|${project_repo}" ]]; then
		echo "project guest: volume ${volume} must be labelled io.dotfiles-v2.project=${project_repo}" >&2
		return 1
	fi
}

require_persistent_mounts() {
	local policy_directory="$1" keys="$2" workspace="$3" desktop="$4" inspect mounts applied
	shift 4
	[[ ${guest_id:?} != none ]] || return 0
	inspect="$("$@" container inspect --format '{{json .Mounts}}' "${guest_id}")" || exit 1
	_persistent_mounts_match() {
		jq -r --arg name "${name}" --arg keys "${keys}" --arg workspace "${workspace}" --argjson desktop "${desktop}" \
			--argjson project "$([[ -n ${project_repo} ]] && echo true || echo false)" --argjson extras "$1" \
			--argjson codex_backed_up "${usage_codex_state_backed_up:-false}" \
			-f "${policy_directory:?}/persistent-mounts.jq" <<<"${inspect}"
	}
	mounts="$(_persistent_mounts_match "${guest_extra_mounts:-[]}")" || exit 1
	# A bind retired from guest-state.json: accepted only when container:up recorded it on this guest (guest-state.sh).
	if [[ ${mounts} != true ]] &&
		applied="$("$@" container inspect --format '{{json .Config.Labels}}' "${guest_id}" | guest_applied_binds)" &&
		[[ ${applied} != '[]' ]]; then
		mounts="$(_persistent_mounts_match "$(jq -cn --argjson a "${guest_extra_mounts:-[]}" --argjson b "${applied}" '$a + $b')")" || exit 1
	fi
	if [[ ${mounts} != true ]]; then
		echo "project guest: unexpected persistent mounts on ${guest_id}; preserve its data and migrate it before replacement" >&2
		exit 1
	fi
}

require_project_owner() {
	local expected="$1" id label
	shift
	[[ -n ${project_repo} ]] || return 0
	IFS='|' read -r id _ _ <<<"${expected}"
	[[ ${id} != none ]] || return 0
	label="$("$@" container inspect --format '{{index .Config.Labels "io.dotfiles-v2.project"}}' "${id}")" || {
		echo "project guest: could not inspect ${name}; nothing changed" >&2
		return 1
	}
	if [[ ${label} != "${project_repo}" ]]; then
		echo "project guest: ${name} exists but is not labelled io.dotfiles-v2.project=${project_repo} (has '${label}'); leaving it untouched" >&2
		return 1
	fi
}

check_project_checkout() {
	# shellcheck disable=SC2016
	"$@" exec -w /project "${guest_id:?}" /bin/bash -euo pipefail -c '
		top="$(git -C /project rev-parse --show-toplevel)" || { echo "cannot resolve /project top level" >&2; exit 1; }
		url="$(git -C /project remote get-url origin)" || { echo "cannot resolve /project origin" >&2; exit 1; }
		url="$(printf "%s" "${url%.git}" | tr "[:upper:]" "[:lower:]")"
		if [ "${top}" != /project ] || [ "${url}" != "https://github.com/$1" ]; then
			echo "project guest: /project is not a checkout of https://github.com/$1 (top-level ${top:-none}); fix or move it inside the guest" >&2
			exit 1
		fi
	' bash "${project_repo}" </dev/null
}
