#!/bin/sh
# shellcheck shell=sh
# Link ~/.config/agents/private-patterns.txt, the path leak gates read, to the delivered private-patterns
# in the agent-secrets folder given as $1 (docs/secrets.md). container:sync and container:up run this, so
# the link never waits for a login shell (env.sh). A correct link is left alone, any other link (stale or
# dangling) is replaced, and a regular file (the owner's own) is kept. It reads names, never the patterns.
set -u
src="${1:?usage: link-private-patterns.sh <agent-secrets dir>}/private-patterns"
[ -s "${src}" ] || exit 0
[ -n "${HOME:-}" ] || exit 0
dst="${HOME}/.config/agents/private-patterns.txt"
if [ -L "${dst}" ]; then
	[ "$(readlink "${dst}")" = "${src}" ] && exit 0
elif [ -e "${dst}" ]; then
	echo "agent-secrets: keeping the regular file ~/.config/agents/private-patterns.txt (not a link to ${src})" >&2
	exit 0
fi
umask 077
mkdir -p "${HOME}/.config/agents"
# -n: replace a link to a directory instead of creating the new link inside it.
ln -sfn "${src}" "${dst}"
