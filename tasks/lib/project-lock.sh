# shellcheck shell=bash
# The same daemon may be reached through multiple SSH aliases. Acquire and
# release its project lock on the Docker host.
#
# The lock is a kernel flock on the Docker host, held by one long-lived ssh session for the life of the
# holder (the same idea as the gate slots in tasks/py/gate_slot.py). The kernel drops it the moment the
# session ends, whether the holder released it, was killed, or lost its connection, so a dead holder can
# never block the next run and a live holder is never robbed (nothing is stolen by age or by guess).
#
# Retaining the lock on purpose (container:sync could not prove the guest is idle) leaves a marker symlink
# next to the lock file, written over the same session; acquire refuses while the marker exists and names
# its owner. Clear it with `ssh <host> unlink <marker>` after verifying the helper, workspace and guest.
#
# Known limits (owner decision 2026-12-18, refs #1004):
# 1. The lock frees when the holder's ssh session ends, so in-container work started by a hard-killed holder
#    can still be running when the next run acquires. Follow-up: an in-guest work token probed at acquire.
# 2. Copies of the tasks from before this change use the old symlink protocol and do not see this lock
#    (`container:sync --project`, `container:down`, `container:up --allow-drift`), until those worktrees
#    merge main.
project_lock_root="${DOTFILES_PROJECT_LOCK_ROOT:-.local/state/dotfiles-v2/project-locks}"

# Remote side, run by `sh -c` with $1 lock dir, $2 lock file, $3 marker path, $4 owner token, $5 holder description.
# Replies on stdout: BUSY|RETAINED <details>, or LOCKED, then RETAINED_OK / RETAIN_FAIL for each `retain` line.
# Reaching EOF on stdin (holder released, died, or disconnected) ends the shell and the kernel frees the flock.
read -r -d '' _project_lock_remote <<'EOS' || true
umask 077
mkdir -p "$1" || exit 2
exec 9<>"$2" || exit 2
if ! flock -n 9; then printf 'BUSY %s\n' "$(cat "$2")"; exit 3; fi
if [ -L "$3" ]; then printf 'RETAINED %s\n' "$(readlink "$3")"; exit 4; fi
: >"$2"
printf '%s since %s %s\n' "$4" "$(date '+%Y-%m-%d %H:%M:%S %z')" "$5" >&9
echo LOCKED
while read -r cmd; do
	if [ "$cmd" = retain ]; then
		if ln -sT -- "$4" "$3"; then echo RETAINED_OK; else echo RETAIN_FAIL; fi
	fi
done
EOS

# Print the first line of $project_lock_out that starts with one of the words in $1, waiting up to ~60 s.
_project_lock_wait_reply() {
	local tries=0 line word dead=false
	while ((tries < 300)); do
		while IFS= read -r line; do
			for word in $1; do
				[[ ${line} == "${word}"* ]] && {
					printf '%s\n' "${line}"
					return 0
				}
			done
		done <"${project_lock_out}"
		# The session may write its reply and exit between the read and this check: read once more before giving up.
		[[ ${dead} == false ]] || return 1
		kill -0 "${project_lock_ssh_pid}" 2>/dev/null || {
			dead=true
			continue
		}
		sleep 0.2
		tries=$((tries + 1))
	done
	return 1
}

# True while process $1 runs. A zombie (died, not yet reaped by a parent that is not waiting) counts as gone, or its
# watcher would hold the holder's stdout pipe open forever.
_project_lock_alive() {
	kill -0 "$1" 2>/dev/null && [[ $(ps -o stat= -p "$1" 2>/dev/null) != Z* ]]
}

# stdin of the lock session: it stays open while the holder process lives, so the kernel frees the flock the moment
# the holder dies by any means (a watcher, not an inherited descriptor, so a surviving child cannot pin the lock).
# `retain` and `stop` are requests from this process through files in $2.
# The watcher, the lock session and the monitor ignore HUP, INT and TERM: a signal to the whole process group (Ctrl-C, a
# closed terminal, a harness timeout) must not end the session before the holder's own EXIT recovery has released the
# lock, or that recovery would find the session gone and leave a retained marker for someone to clear by hand.
_project_lock_watch() {
	trap '' HUP INT TERM
	while _project_lock_alive "$1" && [[ -d $2 && ! -e $2/stop ]]; do
		if [[ -e $2/retain ]]; then
			echo retain
			rm -f "$2/retain"
		fi
		sleep 0.2
	done
}

# End the session (the remote shell exits and the kernel frees the flock), clean up.
_project_lock_close() {
	local tries=0
	: >"${project_lock_dir}/stop"
	if [[ -n ${project_lock_monitor_pid:-} ]]; then
		kill -KILL "${project_lock_monitor_pid}" 2>/dev/null || true
		wait "${project_lock_monitor_pid}" 2>/dev/null || true
	fi
	project_lock_monitor_pid=""
	while kill -0 "${project_lock_ssh_pid}" 2>/dev/null && ((tries < 100)); do
		sleep 0.2
		tries=$((tries + 1))
	done
	kill -KILL "${project_lock_ssh_pid}" 2>/dev/null || true
	wait "${project_lock_ssh_pid}" 2>/dev/null || true
	rm -rf "${project_lock_dir:?}"
	project_lock_ssh_pid=""
}

# Write the retained marker over a fresh ssh (bounded: connect and keepalive limits), for when the lock session is already
# gone: a run whose lock was lost must leave the marker so no other run starts while it recovers or before someone verifies
# the guest. $1 = number of tries (default 3). Any existing marker counts: another run may have retained it first.
# shellcheck disable=SC2154 # host is set by the caller
_project_lock_mark_over_new_ssh() {
	local tries="${1:-3}" n
	for ((n = 1; n <= tries; n++)); do
		ssh -o ControlPath=none -o BatchMode=yes -o ConnectTimeout=5 -o ServerAliveInterval=3 -o ServerAliveCountMax=2 "${host}" \
			"mkdir -p '${project_lock_path%/*}' && { ln -sT -- '${project_lock_owner}' '${project_lock_path}' || test -L '${project_lock_path}'; }" \
			</dev/null 2>/dev/null && return 0
		((n == tries)) || sleep 2
	done
	return 1
}

# Called first thing by a caller's EXIT recovery: the monitor must not signal a run that is already cleaning up.
# Never fails: a scratch directory that cannot be written must not abort the recovery that follows under `set -e`.
project_lock_quiesce() {
	[[ -z ${project_lock_dir:-} || ! -d ${project_lock_dir} ]] || { : >"${project_lock_dir}/exiting"; } 2>/dev/null || true
}

take_project_lock() {
	# shellcheck disable=SC2154 # pc-docker.sh supplies the caller's Docker command.
	take_project_lock_with_docker "${pc_docker[@]}"
}

# Only the daemon ID read takes the supplied command. Sync passes its bounded
# read wrapper while up and down use the ordinary Docker client.
take_project_lock_with_docker() {
	local daemon reply b64 lock_file attempt ssh_rc
	: "${host:?}" "${name:?}"
	daemon="$("$@" info --format '{{.ID}}')" || {
		echo "could not inspect daemon; nothing changed" >&2; return 1
	}
	[[ ${daemon} =~ ^[a-zA-Z0-9:-]+$ ]] || return 1
	project_lock_path="${project_lock_root}/${daemon}/${name}"
	lock_file="${project_lock_path}.flock"
	project_lock_owner="$(uuidgen)" || return 1
	b64="$(printf '%s' "${_project_lock_remote}" | base64 | tr -d '\n')"
	for attempt in 1 2; do
		project_lock_dir="$(mktemp -d)" || return 1
		project_lock_out="${project_lock_dir}/out"
		: >"${project_lock_out}"
		(
			trap '' HUP INT TERM # inherited by ssh: it ends on stdin EOF (see _project_lock_watch) or SIGKILL only
			# Losing the shared Docker connection must not drop every project's flock.
			exec ssh -o ControlPath=none -o BatchMode=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=4 "${host}" \
				"sh -c \"\$(printf %s '${b64}' | base64 -d)\" sh '${project_lock_path%/*}' '${lock_file}' '${project_lock_path}' '${project_lock_owner}' '${project_lock_task:+${project_lock_task} }pid $$ on $(hostname -s)'"
		) < <(_project_lock_watch "$$" "${project_lock_dir}") >"${project_lock_out}" 2>>"${project_lock_dir}/err" &
		project_lock_ssh_pid=$!
		reply="$(_project_lock_wait_reply 'LOCKED BUSY RETAINED')" || reply=""
		# Only a dead SSH session with no reply can be retried. A second
		# flock still excludes the first even if the peer has not seen EOF.
		if [[ -n ${reply} || ${attempt} == 2 ]] || kill -0 "${project_lock_ssh_pid}" 2>/dev/null; then break; fi
		ssh_rc=0
		wait "${project_lock_ssh_pid}" || ssh_rc=$?
		((ssh_rc == 255)) || break
		cat "${project_lock_dir}/err" >&2
		_project_lock_close
		echo "SSH connection to ${host} dropped before lock reply; retrying once" >&2
		sleep "1.$((RANDOM % 1000))"
	done
	case "${reply}" in
	LOCKED)
		# If the session dies while this run lives (network loss, sshd reset), the kernel has freed the lock under a live
		# holder: stop this run (SIGTERM to it and to its children, so a blocked foreground command ends and its TERM trap runs)
		# rather than let a second one overlap it. Release, retain and project_lock_quiesce (the caller's EXIT recovery) silence it.
		(
			trap '' HUP INT TERM
			while _project_lock_alive "$$" && kill -0 "${project_lock_ssh_pid}" 2>/dev/null && [[ -d ${project_lock_dir} && ! -e ${project_lock_dir}/stop ]]; do sleep 1; done
			# The marker is written even during the run's own recovery (exiting): the lock is gone either way.
			if _project_lock_alive "$$" && [[ -d ${project_lock_dir} && ! -e ${project_lock_dir}/stop ]]; then
				echo "project lock session for ${project_lock_path} on ${host} was lost; leaving a retained marker so no other run starts" >&2
				_project_lock_mark_over_new_ssh 1 || echo "could not write the retained marker ${project_lock_path} on ${host}; no other run is excluded while this one recovers" >&2
			fi
			# The marker ssh took a while: the run may have finished or started its own recovery meanwhile.
			if _project_lock_alive "$$" && [[ -d ${project_lock_dir} && ! -e ${project_lock_dir}/stop && ! -e ${project_lock_dir}/exiting ]]; then
				# TERM the holder first so its trap is pending, then stop its other children (never this monitor, itself a child):
				# a foreground child (docker exec, ssh) would otherwise delay the trap until it returns. The children are listed
				# before the TERM, so a command the holder's recovery starts afterwards is never among them.
				echo "stopping this run: its lock is gone and it is not yet recovering" >&2
				me="$(sh -c 'echo $PPID')"
				# `|| true`: an empty list must not end the monitor (inherited set -e) before the TERM.
				children="$(pgrep -P "$$" || true)"
				kill -TERM "$$" 2>/dev/null
				for child in ${children}; do
					[[ ${child} == "${me}" ]] || kill -TERM "${child}" 2>/dev/null
				done
			fi
		) &
		project_lock_monitor_pid=$!
		return 0
		;;
	BUSY*)
		echo "could not acquire ${project_lock_path} on ${host}: a live run holds it (${reply#BUSY }); see it with ps on the holder's machine, or wait for it to finish" >&2
		;;
	RETAINED*)
		echo "could not acquire ${project_lock_path} on ${host}: a run retained it on purpose, or an older run leaked it, or a copy of the tasks from before the flock lock still holds it (owner ${reply#RETAINED }); confirm no such run is alive, verify the helper, workspace and guest state, then clear it with: ssh ${host} unlink ${project_lock_path}" >&2
		;;
	*)
		echo "could not acquire ${project_lock_path} on ${host}:" >&2
		cat "${project_lock_dir}/err" >&2 2>/dev/null || true
		;;
	esac
	_project_lock_close
	# 75 (busy) lets a rollout tell a lock that someone holds from every other failure (#1835).
	[[ ${reply} != BUSY* ]] || return 75
	return 1
}

release_project_lock() {
	[[ -n ${project_lock_ssh_pid:-} ]] || return 0
	local rc=0
	# A session that already ended means the kernel freed the lock while this run was still working.
	kill -0 "${project_lock_ssh_pid}" 2>/dev/null || {
		echo "project lock session for ${project_lock_path} on ${host} ended before release (owner ${project_lock_owner}); the lock was not held for the whole run" >&2
		rc=1
		# The monitor's marker write may have failed with the network down: try again now.
		_project_lock_mark_over_new_ssh || echo "could not write the retained marker ${project_lock_path} on ${host}; verify the guest before the next run" >&2
	}
	_project_lock_close
	return "${rc}"
}

# Keep the lock after this process exits: record a marker on the host over the live session, then close it.
# The next acquire refuses until the marker is unlinked by hand.
retain_project_lock() {
	[[ -n ${project_lock_ssh_pid:-} ]] || return 1
	local ok=1
	if kill -0 "${project_lock_ssh_pid}" 2>/dev/null; then
		: >"${project_lock_dir}/retain" && _project_lock_wait_reply 'RETAINED_OK RETAIN_FAIL' | grep -q '^RETAINED_OK' && ok=0
	fi
	# The session was already lost (or could not write): the marker still has to exist, so write it over a fresh ssh.
	# This runs before the close, so a session that is still alive keeps the flock until the marker is there.
	[[ ${ok} -eq 0 ]] || ! _project_lock_mark_over_new_ssh || ok=0
	_project_lock_close
	if [[ ${ok} -ne 0 ]]; then
		echo "could not record the retained marker ${project_lock_path} on ${host}; the lock is now free: verify helper, workspace and guest state before the next run" >&2
	fi
	return "${ok}"
}
