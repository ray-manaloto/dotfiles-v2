# shellcheck shell=bash
# The same daemon may be reached through multiple SSH aliases. Acquire and
# release its project lock on the Docker host. The owner token survives SSH
# disconnects and identifies a stale lock without allowing another run to clear it.
take_project_lock() {
	local daemon
	: "${host:?}" "${name:?}"
	# pc-docker.sh supplies the same command array used by the lock's caller.
	# shellcheck disable=SC2154
	daemon="$("${pc_docker[@]}" info --format '{{.ID}}')" || {
		echo "could not inspect daemon; nothing changed" >&2; return 1
	}
	[[ ${daemon} =~ ^[a-zA-Z0-9:-]+$ ]] || return 1
	project_lock_path=".local/state/dotfiles-v2/project-locks/${daemon}/${name}"
	project_lock_owner="$(uuidgen)" || return 1
	# On pc, ln -T publishes the holder identity in one exclusive operation,
	# including when an older invocation already holds a directory at this path.
	ssh -o BatchMode=yes "${host}" "umask 077; mkdir -p '${project_lock_path%/*}' && ln -sT -- '${project_lock_owner}' '${project_lock_path}'" </dev/null || {
		echo "could not acquire ${project_lock_path} on ${host}; inspect its holder:" >&2
		# A holder that retained the lock on purpose printed why in its own run log; name its owner token and age.
		ssh -o BatchMode=yes "${host}" "test -L '${project_lock_path}' && printf 'held by owner %s since %s\n' \"\$(readlink '${project_lock_path}')\" \"\$(stat -c %y '${project_lock_path}')\"" </dev/null >&2 || true
		return 1
	}
}

release_project_lock() {
	ssh -o BatchMode=yes "${host}" "test \"\$(readlink '${project_lock_path}')\" = '${project_lock_owner}' && unlink '${project_lock_path}'" </dev/null || {
		echo "could not release ${project_lock_path} (owner ${project_lock_owner})" >&2
		return 1
	}
}
