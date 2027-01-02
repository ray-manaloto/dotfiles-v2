# shellcheck shell=bash
# The one launcher for a guest's Claude agent with Remote Control (D103): container:rc and vm:rc source this
# and differ only in the guest transport (their `<kind>:shell` task) and the default session name.
#
# Remote Control needs a full claude.ai login. A guest's `claude` wrapper injects the long-lived
# CLAUDE_CODE_OAUTH_TOKEN, which Claude restricts to inference only, so the launch runs the native binary
# with the token variables removed. The login is never copied into a guest and never automated here.

# shellcheck disable=SC2016 # ${HOME} expands in the guest, not here
guest_rc_bin='"${HOME}/.local/bin/claude"'
guest_rc_unset_env='env -u CLAUDE_CODE_OAUTH_TOKEN -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN'

# guest_rc_check_name <task> <name>: exit 1 unless the name is safe to put in a command line.
guest_rc_check_name() {
	if command -v cpp-core-guest-rc >/dev/null 2>&1; then
		cpp-core-guest-rc check-name "$1" "$2"
		return
	fi
	if [[ ! $2 =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$ ]]; then
		echo "$1: --name must be letters, digits, '.', '_' or '-', got '$2'" >&2
		exit 1
	fi
}

# guest_rc_shell_quote <string>: emit a POSIX single-quoted literal safe in both bash and zsh
# (never expands leading =, ~, $, globs, or backticks).
guest_rc_shell_quote() {
	if command -v cpp-core-guest-rc >/dev/null 2>&1; then
		cpp-core-guest-rc shell-quote "$1"
		return
	fi
	local sq="'"
	printf '%s' "${sq}${1//${sq}/${sq}\\${sq}${sq}}${sq}"
}

# guest_rc_launch <name> [prompt]: print the command to run in the guest.
guest_rc_launch() {
	if command -v cpp-core-guest-rc >/dev/null 2>&1; then
		cpp-core-guest-rc launch "$@"
		return
	fi
	local line="exec ${guest_rc_unset_env} ${guest_rc_bin} --name $1 --remote-control $1"
	if [[ -n ${2:-} ]]; then
		line+=" -- $(guest_rc_shell_quote "$2")"
	fi
	printf '%s' "${line}"
}

# guest_rc_login_missing_rc: exit status emitted by guest_rc_login_probe ONLY when claude auth status
# returns parseable JSON proving the guest has no eligible full-scope login.
guest_rc_login_missing_rc=42

# guest_rc_login_probe: the guest command that exits 0 only for a full-scope claude.ai login and
# exits ${guest_rc_login_missing_rc} (42) only for a parsed JSON verdict showing no eligible login.
# Any other exit (1 transport/shell failure, 3 empty/unexpected JSON, 5 parse error, 127 missing
# binary, signal exit) is a probe failure and must never be mistaken for logged out.
# jq runs from / because a guest's jq is a mise shim and the guest shell starts in the project checkout: a
# project mise.toml whose min_version is above the guest's mise makes every shim exit 1 there
# (proj-hk-config, 2026-12-19). jq's stderr is passed through so a jq that cannot run names its reason; the
# filter itself writes nothing, and a jq parse error names a position, never the content.
guest_rc_login_probe() {
	local jq_filter
	jq_filter='if length == 1 and (.[0] | type == "object" and (.loggedIn | type) == "boolean") then .[0] as $s | if $rc == 0 and $s.loggedIn == true and $s.authMethod == "claude.ai" and $s.apiProvider == "firstParty" then true elif $s.loggedIn == false then (null | halt_error(42)) elif $rc == 0 and $s.loggedIn == true and (($s.authMethod == "none" or $s.authMethod == "oauth_token" or $s.authMethod == "api_key" or $s.authMethod == "api_key_helper" or $s.authMethod == "third_party") or ($s.authMethod == "claude.ai" and ($s.apiProvider == "bedrock" or $s.apiProvider == "vertex" or $s.apiProvider == "foundry" or $s.apiProvider == "anthropicAws" or $s.apiProvider == "anthropicGoogleCloud" or $s.apiProvider == "mantle" or $s.apiProvider == "gateway"))) then (null | halt_error(42)) else (null | halt_error(3)) end else (null | halt_error(3)) end'
	# shellcheck disable=SC2016
	printf '{ rc=0; out="$(%s %s auth status 2>/dev/null)" || rc=$?; [ "$rc" -eq 0 ] || [ "$rc" -eq 1 ] || { [ "$rc" -eq 42 ] && exit 3 || exit "$rc"; }; printf "%%s" "$out" | (cd / && jq -se --argjson rc "$rc" '\''%s'\'') >/dev/null; }' \
		"${guest_rc_unset_env}" "${guest_rc_bin}" "${jq_filter}"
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

# guest_rc_handle_login_rc <task> <rc> <label> <shell-task command line> [where the login is stored]:
# return 0 on full login; print owner step and exit 2 only for parsed not-logged-in (42);
# otherwise print a probe-failed error and exit 1.
guest_rc_handle_login_rc() {
	local task="$1" rc="$2" label="$3" shell_cmd="$4" where="${5:-it persists in the guest}"
	if [[ ${rc} -eq 0 ]]; then
		return 0
	fi
	if [[ ${rc} -eq ${guest_rc_login_missing_rc} ]]; then
		guest_rc_login_missing "${task}" "${label}" "${shell_cmd}" "${where}"
	fi
	printf '%s: could not read %s claude login state (probe exit %s); not treating it as logged out\n' \
		"${task}" "${label}" "${rc}" >&2
	exit 1
}
