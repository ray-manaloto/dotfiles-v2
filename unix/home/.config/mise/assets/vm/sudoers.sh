#!/bin/bash
# Run inside the Tart guest from vm:up and vm:sync. Leave other files and services alone.
set -euo pipefail

fail() {
	echo "VM sudoers: $*" >&2
	exit 1
}

[[ $(/usr/bin/uname -s) == Darwin && $(/usr/sbin/sysctl -n kern.hv_vmm_present) == 1 ]] ||
	fail "requires a macOS guest"
/usr/bin/sudo -n -k /usr/bin/true 2>/dev/null || fail "noninteractive sudo is required. Check the guest's sudo policy."

# Isolate the mode-only apply from the checkout, user and system configs.
assets=$(cd "$(/usr/bin/dirname "$0")" && pwd -P)
cd /
unset MISE_SYSTEM_CONFIG_FILE SUDO_ASKPASS
export MISE_SYSTEM_CONFIG_DIR=/nonexistent
export MISE_GLOBAL_CONFIG_FILE="$assets/admin-nopasswd.toml"
export MISE_SYSTEM_PACKAGES_ELEVATE_WITH="$assets/sudo"
[[ -x $assets/sudo && -f $MISE_GLOBAL_CONFIG_FILE ]] || fail "missing guest bootstrap assets"

# Read only the HOME rule. Do not let an unrelated file, template or extra
# directive enter the privileged install. mise diagnostics can contain home paths.
drop=/etc/sudoers.d/dotfiles-v2-set-home
declared() {
	/usr/local/bin/mise config get --file "$assets/../../config.macos.toml" "bootstrap.files.\"$drop\".$1" </dev/null 2>/dev/null ||
		fail "mise config get failed for $1 of the HOME rule in config.macos.toml (exit $?)"
}
content=$(declared content)
owner=$(declared owner)
group=$(declared group)
mode=$(declared mode)
[[ $owner == root && $group == wheel && $mode == 0440 ]] || fail "HOME rule must declare root:wheel 0440"
policy=$(/usr/bin/awk '!/^# /' <<<"$content")
[[ $content != *\\* && $policy == 'Defaults always_set_home' ]] ||
	fail "expected only Defaults always_set_home and plain comments in the HOME rule"

# Retire this mode correction when the pinned image includes a fix for
# https://github.com/cirruslabs/macos-image-templates/issues/402
dir=${drop%/*}
[[ -d $dir && ! -L $dir ]] || fail "expected a directory at $dir"
admin=$dir/admin-nopasswd
[[ -f $admin && ! -L $admin && -s $admin ]] || fail "expected a nonempty regular file at $admin"
metadata=$(/usr/bin/stat -f '%u:%g:%l:%Lp' "$admin")
case $metadata in
0:0:1:440) ;;
0:0:1:640)
	/usr/local/bin/mise bootstrap files apply --yes </dev/null >/dev/null 2>&1 ||
		fail "mise could not set $admin mode (exit $?). Check config trust and noninteractive elevation."
	# mise warns and skips a missing or unsuitable permissions-only target.
	[[ $(/usr/bin/stat -f '%u:%g:%l:%Lp' "$admin") == 0:0:1:440 ]] || fail "$admin must be root:wheel 0440"
	;;
*) fail "expected a single root:wheel file at $admin (0640 or 0440)" ;;
esac

# Stay privileged through rollback. A rejected policy can prevent a second sudo.
# sudoers skips dotted names. Keep both renames on the same filesystem and
# pass the declared content as data, never shell source.
/usr/bin/sudo -n -H /bin/bash -s -- "$drop" "$content" <<'INSTALL'
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
umask 077
drop=$1
lock=$drop.lock
fail() {
	echo "VM sudoers: $*" >&2
	exit 1
}
check_policy() {
	/usr/sbin/visudo -c >/dev/null 2>&1 || fail "visudo -c failed $1"
}
rollback=0
work=
cleanup() {
	trap '' HUP INT TERM
	if [[ -z $work ]]; then
		rm -f "$lock"
		return
	fi
	# The candidate disappears only when the atomic rename completed.
	if ((rollback)) && [[ ! -e $work/new ]]; then
		if [[ -f $work/previous ]]; then
			mv -f "$work/previous" "$drop" || fail "restore $work/previous to $drop"
		else
			rm -f "$drop" || fail "could not remove rejected $drop"
		fi
		check_policy "after rollback"
	fi
	rm -f "$work/new" "$work/previous"
	rmdir "$work"
	rm -f "$lock"
}
(set -C && : >"$lock") 2>/dev/null || fail "another install is running or needs recovery at $lock"
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
work=$(mktemp -d "$drop.XXXXXXXX")
check_policy "before installation"
printf '%s\n' "$2" >"$work/new"
/usr/sbin/chown root:wheel "$work/new"
chmod 0440 "$work/new"
/usr/sbin/visudo -c -f "$work/new" >/dev/null 2>&1 || fail "visudo rejected the staged HOME rule"
if [[ -e $drop || -L $drop ]]; then
	[[ -f $drop && ! -L $drop && $(/usr/bin/stat -f '%u:%g:%l:%Lp' "$drop") == 0:0:1:440 ]] ||
		fail "refusing to replace an unexpected file at $drop"
	if cmp -s "$work/new" "$drop"; then
		exit 0
	elif [[ $? != 1 ]]; then
		fail "could not compare $drop"
	fi
	# Preserve the original inode until the whole policy passes.
	ln "$drop" "$work/previous"
fi
rollback=1
mv -f "$work/new" "$drop"
[[ $(/usr/bin/stat -f '%u:%g:%l:%Lp' "$drop") == 0:0:1:440 ]] || fail "$drop must be root:wheel 0440"
check_policy "after installation"
rollback=0
INSTALL
