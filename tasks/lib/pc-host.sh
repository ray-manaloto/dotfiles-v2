# shellcheck shell=bash
# Run a command on the pc host: directly when this shell IS the pc host, over ssh otherwise.
# The pc host profile sets MISE_ENV to a comma list holding `pc` (linux,pc); a Mac, a VM and
# every container (MISE_ENV=container, even one running on pc) never carries that token, so
# the check needs no hostname guess and `ssh pc` is never attempted from the host itself.
pc_on_host() {
	if command -v cpp-core-pc-host >/dev/null 2>&1; then
		cpp-core-pc-host on-host
		return
	fi
	[[ ,${MISE_ENV-}, == *,pc,* ]]
}

# pc_run <ssh_host> <simple-word command...>: stdin passes through in both modes. Only the default
# alias `pc` means "this host"; any other --host still goes over ssh. The local branch starts in
# $HOME and drops the invoking task's MISE_*, FNOX_* and DOPPLER_* variables, as an ssh login
# would, so the same remote payloads see the same state; MISE_ENV=linux,pc is set again, as the pc
# login profile does, so a task the payload starts (the update's verification runs `mise run
# pc:doctor`) still sees it is on pc instead of dialling the alias `pc`. Arguments must be plain words (ssh
# re-parses them remotely).
pc_run() {
	if command -v cpp-core-pc-host >/dev/null 2>&1; then
		cpp-core-pc-host run "$@"
		return
	fi
	local host="$1" name
	local -a scrub=()
	shift
	if [[ $host == pc ]] && pc_on_host; then
		while IFS= read -r name; do
			scrub+=(-u "$name")
		done < <(compgen -e | grep -E '^(MISE_|FNOX_|DOPPLER_)' || true)
		(cd "$HOME" && env "${scrub[@]}" MISE_ENV=linux,pc "$@")
	else
		ssh -o BatchMode=yes -- "$host" "$@"
	fi
}
