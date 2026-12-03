# shellcheck shell=bash
# The same daemon may be reached through multiple SSH aliases. Acquire and
# release its project lock on the Docker host. The owner token survives SSH
# disconnects and identifies a stale lock without allowing another run to clear it.
take_project_lock() {
	local daemon
	: "${host:?}" "${name:?}"
	daemon="$(DOCKER_HOST="ssh://${host}" docker info --format '{{.ID}}')" || {
		echo "could not inspect daemon; nothing changed" >&2; return 1
	}
	[[ ${daemon} =~ ^[a-zA-Z0-9:-]+$ ]] || return 1
	project_lock_dir=".local/state/dotfiles-v2/project-locks/${daemon}/${name}"
	project_lock_owner="$(uuidgen)" || return 1
	ssh -o BatchMode=yes "${host}" "umask 077; mkdir -p '${project_lock_dir%/*}' && mkdir '${project_lock_dir}' && printf '%s\n' '${project_lock_owner}' > '${project_lock_dir}/owner'" </dev/null || {
		echo "could not acquire ${project_lock_dir} on ${host}; inspect its owner file" >&2
		return 1
	}
}

release_project_lock() {
	ssh -o BatchMode=yes "${host}" "test \"\$(cat '${project_lock_dir}/owner')\" = '${project_lock_owner}' && unlink '${project_lock_dir}/owner' && rmdir '${project_lock_dir}'" </dev/null || {
		echo "could not release ${project_lock_dir} (owner ${project_lock_owner})" >&2
		return 1
	}
}
