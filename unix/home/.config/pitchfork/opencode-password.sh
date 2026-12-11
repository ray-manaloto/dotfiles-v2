#!/bin/sh
# opencode-password.sh - validate, create and read the supervised OpenCode server password.
#
# Sourced by the [daemons.opencode] run snippet in config.toml (pitchfork runs
# that snippet with `sh -c`):
#
#   . "$HOME/.config/pitchfork/opencode-password.sh" || exit 1
#   opencode_daemon_password "$pw" || exit 1
#
# The password file is shared with `opencode --server` clients, so it must stay
# private to the daemon user: a regular file (never a symlink), owned by that
# user, mode 0600. Anything else fails closed instead of handing a credential
# other local users can read to the server. The secret itself is never printed.

# One stat field of an existing path: GNU `stat -c` first, BSD `stat -f` (macOS)
# as the fallback. $1 = GNU format, $2 = BSD format, $3 = path.
_opencode_stat() {
	stat -c "$1" "$3" 2>/dev/null || stat -f "$2" "$3" 2>/dev/null
}

# The directory that holds the password must belong to us and must not be
# group/world writable: another user must not be able to swap the file.
_opencode_private_dir() {
	_opw_dir=$1
	_opw_uid=$(_opencode_stat %u %u "$_opw_dir") || {
		printf 'opencode daemon: cannot stat the password directory %s\n' "$_opw_dir" >&2
		return 1
	}
	_opw_owner=$(id -u)
	if [ "$_opw_uid" != "$_opw_owner" ]; then
		printf 'opencode daemon: password directory %s is owned by uid %s, not the daemon user (uid %s); refusing to use it\n' \
			"$_opw_dir" "$_opw_uid" "$_opw_owner" >&2
		return 1
	fi
	_opw_mode=$(_opencode_stat %a %Lp "$_opw_dir") || {
		printf 'opencode daemon: cannot stat the mode of password directory %s\n' "$_opw_dir" >&2
		return 1
	}
	if [ $((0$_opw_mode & 022)) -ne 0 ]; then
		printf 'opencode daemon: password directory %s has mode %s and is group/world writable; refusing to use it (chmod 700 %s)\n' \
			"$_opw_dir" "$_opw_mode" "$_opw_dir" >&2
		return 1
	fi
	return 0
}

# Validate an existing password file. 0 = missing, 1 = present and private,
# 2 = present but unsafe (already reported on stderr).
_opencode_check_password_file() {
	_opw_pw=$1
	if [ ! -e "$_opw_pw" ] && [ ! -L "$_opw_pw" ]; then
		return 0
	fi
	if [ -L "$_opw_pw" ] || [ ! -f "$_opw_pw" ]; then
		printf 'opencode daemon: %s must be a regular file, not a symlink or special file; refusing to use it\n' \
			"$_opw_pw" >&2
		return 2
	fi
	_opw_uid=$(_opencode_stat %u %u "$_opw_pw") || {
		printf 'opencode daemon: cannot stat %s\n' "$_opw_pw" >&2
		return 2
	}
	_opw_owner=$(id -u)
	if [ "$_opw_uid" != "$_opw_owner" ]; then
		printf 'opencode daemon: %s is owned by uid %s, not the daemon user (uid %s); refusing to use it\n' \
			"$_opw_pw" "$_opw_uid" "$_opw_owner" >&2
		return 2
	fi
	_opw_mode=$(_opencode_stat %a %Lp "$_opw_pw") || {
		printf 'opencode daemon: cannot stat the mode of %s\n' "$_opw_pw" >&2
		return 2
	}
	if [ "$_opw_mode" != 600 ]; then
		printf 'opencode daemon: %s has mode %s, not 0600 (owner read/write only); refusing to use it (chmod 600 %s)\n' \
			"$_opw_pw" "$_opw_mode" "$_opw_pw" >&2
		return 2
	fi
	return 1
}

# Create the password atomically: a private temp file, an explicit 0600 (not
# only the umask), then a rename onto the final path.
_opencode_create_password() {
	_opw_pw=$1
	_opw_dir=$(dirname "$_opw_pw")
	(
		umask 077
		_opw_tmp=$(mktemp "$_opw_dir/.server-password.XXXXXX") || exit 1
		trap 'rm -f "$_opw_tmp"' 0 1 2 15
		openssl rand -base64 32 >"$_opw_tmp" || exit 1
		chmod 600 "$_opw_tmp" || exit 1
		mv -f "$_opw_tmp" "$_opw_pw" || exit 1
		trap - 0 1 2 15
	) || {
		printf 'opencode daemon: cannot create %s (client password); refusing to start\n' "$_opw_pw" >&2
		return 1
	}
	return 0
}

# Ensure the password file exists, is private, and export it as
# OPENCODE_PASSWORD. Returns non-zero (after a message naming the path and the
# required permissions, never the secret) when the daemon must not start.
opencode_daemon_password() {
	_opw_pw=${1:-}
	if [ -z "$_opw_pw" ]; then
		printf 'opencode daemon: password file path is required\n' >&2
		return 1
	fi
	_opw_dir=$(dirname "$_opw_pw")
	if [ -d "$_opw_dir" ]; then
		_opencode_private_dir "$_opw_dir" || return 1
	else
		(umask 077 && mkdir -p "$_opw_dir") || {
			printf 'opencode daemon: cannot create the password directory %s\n' "$_opw_dir" >&2
			return 1
		}
	fi
	_opencode_check_password_file "$_opw_pw"
	_opw_state=$?
	if [ "$_opw_state" -eq 2 ]; then
		return 1
	fi
	if [ ! -s "$_opw_pw" ]; then
		_opencode_create_password "$_opw_pw" || return 1
	fi
	OPENCODE_PASSWORD=$(cat "$_opw_pw" 2>/dev/null) || {
		printf 'opencode daemon: cannot read %s; refusing to start without a client password\n' "$_opw_pw" >&2
		return 1
	}
	if [ -z "$OPENCODE_PASSWORD" ]; then
		printf 'opencode daemon: %s is empty; refusing to start without a client password\n' "$_opw_pw" >&2
		return 1
	fi
	export OPENCODE_PASSWORD
	return 0
}

# Direct run: an operator check that prints nothing and reports through the
# exit status. Sourced, the caller decides when to call the function.
case ${0##*/} in
opencode-password.sh)
	opencode_daemon_password "$@" || exit 1
	;;
esac
