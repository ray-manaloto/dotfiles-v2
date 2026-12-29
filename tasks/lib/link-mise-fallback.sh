#!/bin/sh
# shellcheck shell=sh
# Make the link ~/.local/share/mise -> /opt/mise in a container from an image that does not have it yet
# (docker/ubuntu/Dockerfile makes it since 2026-12-19; bootstrap cannot declare a link). There it is still an empty
# read-only folder, so every fixed path below it (TE_PYTHON, PWF_TRUSTED_PYTHON, the hook commands) names nothing.
# container:sync runs this after mise has written /etc/mise/miserc.toml. The link is not made without that file, which
# selects the container env for whoever uses it. A folder with content and a link to another place are left alone.
set -eu
[ "${MISE_DATA_DIR:-}" = /opt/mise ] || exit 0
dir="${HOME}/.local/share/mise"
if [ -L "${dir}" ]; then
	target="$(readlink -f "${dir}" || true)"
	[ "${target}" != /opt/mise ] || exit 0
	echo "link-mise-fallback: ${dir} links to ${target:-nothing}, not to /opt/mise, left alone; see mise run doctor:explain mise-fallback-dir" >&2
	exit 1
fi
if [ ! -f /etc/mise/miserc.toml ]; then
	echo "link-mise-fallback: /etc/mise/miserc.toml is missing, ${dir} left alone" >&2
	exit 1
fi
if [ -e "${dir}" ] && ! rmdir "${dir}" 2>/dev/null; then
	echo "link-mise-fallback: ${dir} is not an empty folder, left alone; see mise run doctor:explain mise-fallback-dir" >&2
	exit 1
fi
mkdir -p "${HOME}/.local/share"
ln -sfn /opt/mise "${dir}"
echo "link-mise-fallback: linked ${dir} to /opt/mise" >&2
