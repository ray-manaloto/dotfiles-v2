# shellcheck shell=bash
# The one launcher for a guest's Claude agent with Remote Control (D103): container:rc and vm:rc source this
# and differ only in the guest transport (their `<kind>:shell` task) and the default session name.
#
# Remote Control needs a full claude.ai login. A guest's `claude` wrapper injects the long-lived
# CLAUDE_CODE_OAUTH_TOKEN, which Claude restricts to inference only, so the launch runs the native binary
# with the token variables removed. The login is never copied into a guest and never automated here.

# shellcheck disable=SC2016 # ${HOME} expands in the guest, not here
guest_rc_bin='${HOME}/.local/bin/claude'
guest_rc_unset_env='env -u CLAUDE_CODE_OAUTH_TOKEN -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN'

# guest_rc_check_name <task> <name>: exit 1 unless the name is safe to put in a command line.
guest_rc_check_name() {
	if [[ ! $2 =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$ ]]; then
		echo "$1: --name must be letters, digits, '.', '_' or '-', got '$2'" >&2
		exit 1
	fi
}

# guest_rc_launch <name> [prompt]: print the command to run in the guest.
guest_rc_launch() {
	local line="exec ${guest_rc_unset_env} ${guest_rc_bin} --name $1 --remote-control $1"
	if [[ -n ${2:-} ]]; then
		line+=" -- $(printf '%q' "$2")"
	fi
	printf '%s' "${line}"
}

# guest_rc_login_probe: the guest command that succeeds only for a full-scope claude.ai login.
guest_rc_login_probe() {
	# shellcheck disable=SC2016
	printf '%s %s auth status 2>/dev/null | jq -er %s >/dev/null' \
		"${guest_rc_unset_env}" "${guest_rc_bin}" "'.loggedIn == true and .authMethod != \"oauth_token\"'"
}

# guest_rc_need_tty <task>: exit 1 without a terminal on stdin and stdout.
guest_rc_need_tty() {
	if [[ ! -t 0 || ! -t 1 ]]; then
		echo "$1: an interactive Claude session needs a TTY; run this from a terminal or a Herdr tab (use --dry-run to print the command)" >&2
		exit 1
	fi
}

# guest_rc_login_missing <task> <label> <shell-task command line> [where the login is stored]: print the owner step and exit 2.
guest_rc_login_missing() {
	{
		printf '%s: %s has no full-scope claude.ai login, which Remote Control requires.\n' "$1" "$2"
		printf 'Owner step (human only, once per guest; %s):\n' "${4:-it persists in the guest}"
		printf "  %s '%s %s auth login'\n" "$3" "${guest_rc_unset_env}" "${guest_rc_bin}"
		printf 'Then run this task again.\n'
	} >&2
	exit 2
}
