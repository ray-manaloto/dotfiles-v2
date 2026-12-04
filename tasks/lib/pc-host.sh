# shellcheck shell=bash
# Run a command on the pc host: directly when this shell IS the pc host, over ssh otherwise.
# The pc host profile sets MISE_ENV to a comma list holding `pc` (linux,pc); a Mac, a VM and
# every container (MISE_ENV=container, even one running on pc) never carries that token, so
# the check needs no hostname guess and `ssh pc` is never attempted from the host itself.
pc_on_host() {
	[[ ,${MISE_ENV-}, == *,pc,* ]]
}

# pc_run <ssh_host> <command...>: stdin passes through in both modes. The local branch starts in
# $HOME like an ssh login does, so the same remote payloads behave identically.
pc_run() {
	local host="$1"
	shift
	if pc_on_host; then
		(cd "$HOME" && "$@")
	else
		ssh -o BatchMode=yes -- "$host" "$@"
	fi
}
