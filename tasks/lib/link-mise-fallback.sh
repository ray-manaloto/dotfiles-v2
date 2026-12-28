#!/bin/sh
# shellcheck shell=sh
# Make the link ~/.local/share/mise -> /opt/mise in a container from an image that does not have it yet
# (docker/ubuntu/Dockerfile makes it since 2026-12-19; bootstrap cannot declare a link). There it is still an empty
# read-only folder, so every fixed path below it (TE_PYTHON, PWF_TRUSTED_PYTHON, the hook commands) names nothing.
# container:sync runs this after mise has written /etc/mise/miserc.toml, which belongs to the link. A folder with
# content is left alone and reported.
set -eu
[ "${MISE_DATA_DIR:-}" = /opt/mise ] || exit 0
dir="${HOME}/.local/share/mise"
[ ! -L "${dir}" ] || exit 0
if [ -e "${dir}" ] && ! rmdir "${dir}" 2>/dev/null; then
	echo "link-mise-fallback: ${dir} is not empty, left alone; see mise run doctor:explain mise-fallback-dir" >&2
	exit 1
fi
ln -sfn /opt/mise "${dir}"
echo "link-mise-fallback: linked ${dir} to /opt/mise" >&2
