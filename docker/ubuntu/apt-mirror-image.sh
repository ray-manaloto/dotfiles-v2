#!/usr/bin/env bash
# Print the APT_MIRROR_IMAGE build-arg value for docker/ubuntu/Dockerfile (G26, D87).
#
# The Dockerfile defaults APT_MIRROR_IMAGE to the private, digest-pinned apt mirror. A builder that
# cannot pull it (a fork PR, a host not logged in to ghcr.io) would fail at `FROM ${APT_MIRROR_IMAGE}`,
# so builders ask this script first: it checks the pinned ref with `buildx imagetools inspect` (the
# credentials the build will use) and prints the ref when it resolves. When it does not:
#   --policy require   exit 1 (CI on this repository: the mirror must work, a fallback would hide rot)
#   --policy fallback  print "scratch" with a warning; the build then installs from the pinned
#                      snapshot (apt-sources.sh snapshot or cache mode), never an unpinned archive
# Usage: apt-mirror-image.sh --policy require|fallback [docker command prefix...]
#        (default prefix: docker; e.g. `ssh pc docker` or `docker --context desktop-linux`)
set -euo pipefail

policy=""
if [ "${1:-}" = "--policy" ]; then
	policy="${2:-}"
	shift 2 || true
fi
case "${policy}" in
require | fallback) ;;
*)
	echo "usage: apt-mirror-image.sh --policy require|fallback [docker command prefix...]" >&2
	exit 2
	;;
esac
docker_cmd=("$@")
[ "${#docker_cmd[@]}" -gt 0 ] || docker_cmd=(docker)

dockerfile="$(cd "$(dirname "$0")" && pwd -P)/Dockerfile"
ref="$(sed -n 's/^ARG APT_MIRROR_IMAGE=\([^ ]*\)$/\1/p' "${dockerfile}")"
if ! [[ ${ref} =~ ^ghcr\.io/ray-manaloto/dotfiles-v2-apt-mirror:[0-9]{8}T[0-9]{6}Z@sha256:[0-9a-f]{64}$ ]]; then
	echo "apt-mirror-image: ${dockerfile} has no digest-pinned ARG APT_MIRROR_IMAGE= line" >&2
	exit 2
fi

if out="$("${docker_cmd[@]}" buildx imagetools inspect "${ref}" 2>&1 >/dev/null </dev/null)"; then
	echo "apt-mirror-image: ${ref} is pullable; apt installs from the mirror" >&2
	printf '%s\n' "${ref}"
	exit 0
fi
reason="$(printf '%s\n' "${out}" | tail -n 1)"
if [ "${policy}" = require ]; then
	echo "apt-mirror-image: cannot pull ${ref} (${reason}); this build requires the apt mirror (check the packages: read permission and the package's Actions access)" >&2
	exit 1
fi
echo "apt-mirror-image: cannot pull ${ref} (${reason}); falling back to the pinned snapshot (log in to ghcr.io with read:packages to use the mirror)" >&2
printf 'scratch\n'
