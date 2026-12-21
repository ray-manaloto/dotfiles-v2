#!/bin/bash
# Run inside the Tart guest from vm:up and vm:sync. Leave other files and services alone.
set -euo pipefail

fail() {
	echo "VM sudoers: $*" >&2
	exit 1
}

# mise can print the private path of the config or elevation helper. Report the
# failed step with its public system path instead.
guest_mise() {
	/usr/local/bin/mise "$@" </dev/null 2>/dev/null
}

[[ $(/usr/bin/uname -s) == Darwin && $(/usr/sbin/sysctl -n kern.hv_vmm_present) == 1 ]] ||
	fail "requires a macOS guest"
/usr/bin/sudo -n -k /usr/bin/true 2>/dev/null || fail "noninteractive sudo is required. Check the guest's sudo policy."

admin=/etc/sudoers.d/admin-nopasswd
[[ -f $admin && ! -L $admin && -s $admin && $(/usr/bin/stat -f '%u:%g:%l:%Lp' "$admin") =~ ^0:0:1:(640|440)$ ]] ||
	fail "expected a single nonempty root:wheel file at $admin (0640 or 0440)"

# files apply combines both bootstrap phases. Run outside the checkout and the
# home directory so project config cannot add files to either apply.
assets=$(cd "$(/usr/bin/dirname "$0")" && pwd -P)
cd /
[[ -x $assets/sudo && -f $assets/admin-nopasswd.toml ]] || fail "missing guest bootstrap assets"
unset MISE_SYSTEM_CONFIG_FILE SUDO_ASKPASS
export MISE_SYSTEM_CONFIG_DIR=/var/empty/mise
export MISE_SYSTEM_PACKAGES_ELEVATE_WITH="$assets/sudo"

# Retire this mode correction when the pinned image includes a fix for
# https://github.com/cirruslabs/macos-image-templates/issues/402
export MISE_GLOBAL_CONFIG_FILE="$assets/admin-nopasswd.toml"
guest_mise bootstrap files apply --yes >/dev/null || fail "could not apply the Cirrus file mode"
# mise skips a missing or unsuitable permissions-only target with a warning.
[[ $(/usr/bin/stat -f '%u:%g:%l:%Lp' "$admin") == 0:0:1:440 ]] || fail "$admin must be root:wheel 0440"
/usr/bin/sudo -n /usr/sbin/visudo -c >/dev/null 2>&1 || fail "visudo -c failed before drop-in installation"

# Reuse the exact Mac declaration without applying monitrc, directories or future files.
drop=/etc/sudoers.d/dotfiles-v2-set-home
if [[ -e $drop || -L $drop ]]; then
	[[ -f $drop && ! -L $drop && $(/usr/bin/stat -f '%l' "$drop") == 1 ]] ||
		fail "refusing to replace a link or non-regular file at $drop"
fi
key="bootstrap.files.\"$drop\""
tmp=$(mktemp -d)
trap 'rm -f "$tmp/config.toml"; rmdir "$tmp"' EXIT
{
	printf '[%s]\n' "$key"
	guest_mise config get --file "$assets/../../config.macos.toml" "$key" || fail "missing $drop declaration"
} >"$tmp/config.toml"
export MISE_GLOBAL_CONFIG_FILE="$tmp/config.toml"
declared() {
	guest_mise config get --file "$MISE_GLOBAL_CONFIG_FILE" "$key.$1"
}
content=$(declared content) || fail "missing $drop content"
/usr/sbin/visudo -c -f - <<<"$content" >/dev/null 2>&1 || fail "invalid $drop declaration"
/usr/bin/grep -Fxq 'Defaults always_set_home' <<<"$content" || fail "missing always_set_home in $drop declaration"
[[ $(declared owner) == root && $(declared group) == wheel && $(declared mode) == 0440 ]] ||
	fail "$drop must declare root:wheel 0440"
guest_mise bootstrap files apply --yes >/dev/null || fail "could not install $drop"
[[ -f $drop && ! -L $drop && $(/usr/bin/stat -f '%u:%g:%Lp' "$drop") == 0:0:440 ]] || fail "$drop must be root:wheel 0440"
/usr/bin/sudo -n /usr/bin/grep -Fxq 'Defaults always_set_home' "$drop" || fail "missing always_set_home in $drop"
/usr/bin/sudo -n /usr/sbin/visudo -c >/dev/null 2>&1 || fail "visudo -c failed after drop-in installation"
