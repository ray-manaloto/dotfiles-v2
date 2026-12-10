#!/usr/bin/env bash
# Point apt at exactly one pinned Ubuntu source for an image build phase (G26, D87).
#
# Stock Ubuntu sources plus APT::Snapshot still fetch the live archive.ubuntu.com and
# security.ubuntu.com indexes on every `apt-get update` (apt reads them, then the snapshot), so a
# build was never snapshot-only. This script replaces /etc/apt/sources.list.d/ubuntu.sources with one
# deb822 stanza that has `Snapshot: no` and a base URI already pinned to the APT::Snapshot ID, in
# this order of preference:
#   mirror    file:<mirror>/ubuntu/<id>/: the digest-pinned OCI apt mirror bind-mounted at <mirror>
#             (verbatim signed InRelease, its indexes and every pinned .deb; no network at all)
#   cache     http://HTTPS///snapshot.ubuntu.com/ubuntu/<id>/ through apt-cacher-ultra
#             (DOTFILES_APT_CACHE set and reachable from the build, the pc build path; an
#             unreachable cache keeps the snapshot base below)
#   snapshot  https://snapshot.ubuntu.com/ubuntu/<id>/ (no mirror mounted: forks, no package access)
# It never falls back to an unpinned archive. apt still verifies the InRelease signature against the
# Ubuntu archive keyring and every index and .deb checksum, whatever the base.
# A mirror whose marker names another snapshot ID or architecture, or a non-empty mount without a
# marker, is an error, not a reason to fall back. Any other apt source (sources.list entries, other
# .sources or .list files) is an error too, so nothing else can be fetched.
# Last, it asks apt which URLs `apt-get update` would fetch and fails unless every one is under the
# chosen base (the D87 regression check, run in every build phase).
#
# Usage: apt-sources.sh <apt-snapshot.conf> <mirror dir>   select a source; prints the mode
#        apt-sources.sh --final <apt-snapshot.conf>          the image's runtime source (snapshot)
#        apt-sources.sh --probe-cache <url>                  exit 0 iff the apt cache answers there
# Exit: 0 ok, 1 refused (message on stderr), 2 usage error.
set -euo pipefail

# probe_cache <url>: can this network open the cache's TCP port? The cache URL is http://host:port,
# and this runs inside the build, so a cache the task host reaches but the builder does not is
# caught here (the health probe on the host cannot see the builder's network).
# sanitize_url <url>: print the URL with any userinfo (user:pass@) removed, for
# log lines that must never carry a cache credential.
sanitize_url() {
	local u="${1:-}" scheme="" rest
	case "${u}" in
	*://*)
		scheme="${u%%://*}://"
		rest="${u#*://}"
		;;
	*) rest="${u}" ;;
	esac
	rest="${rest##*@}"
	printf '%s%s' "${scheme}" "${rest}"
}

probe_cache() {
	local scheme="${1:-}" hp="${1:-}" host port rest default_port probe_pid watcher_pid rc=0
	scheme="${scheme%%://*}"
	hp="${hp#*://}"
	case "${1:-}" in *://*) ;; *) return 1 ;; esac
	hp="${hp%%/*}"
	hp="${hp##*@}"
	default_port=80
	[ "${scheme}" = "https" ] && default_port=443
	case "${hp}" in
	'['*)
		host="${hp%%]*}"
		host="${host#[}"
		rest="${hp#*]}"
		case "${rest}" in
		:*) port="${rest#:}" ;;
		'') port="${default_port}" ;;
		*) return 1 ;;
		esac
		;;
	*:*)
		host="${hp%:*}"
		port="${hp##*:}"
		;;
	*)
		host="${hp}"
		port="${default_port}"
		;;
	esac
	[[ -n ${host} && ${port} =~ ^[0-9]+$ ]] || return 1
	if command -v timeout >/dev/null 2>&1; then
		timeout 3 bash -c 'exec 3<>"/dev/tcp/$1/$2"' _ "${host}" "${port}" 2>/dev/null
	else
		# No timeout(1): bound the /dev/tcp connect with a watchdog that kills it after 3 s,
		# so an unreachable cache cannot stall the build until the kernel gives up.
		# Host and port go to bash -c as arguments, never interpolated into its command
		# string, and the watchdog's stdout/stderr are /dev/null so a killed watcher's
		# orphaned sleep cannot hold a caller's $(...) capture pipe open.
		bash -c 'exec 3<>"/dev/tcp/$1/$2"' _ "${host}" "${port}" 2>/dev/null &
		probe_pid=$!
		(
			sleep 3
			kill "${probe_pid}" 2>/dev/null
		) >/dev/null 2>&1 &
		watcher_pid=$!
		wait "${probe_pid}" 2>/dev/null || rc=$?
		kill "${watcher_pid}" 2>/dev/null || true
		wait "${watcher_pid}" 2>/dev/null || true
		return "${rc}"
	fi
}

if [ "${1:-}" = "--probe-cache" ]; then
	if [ "$#" -ne 2 ]; then
		echo "usage: apt-sources.sh --probe-cache <url>" >&2
		exit 2
	fi
	if probe_cache "$2"; then
		echo "apt-sources: apt cache $(sanitize_url "$2") answers" >&2
		exit 0
	fi
	echo "apt-sources: apt cache $(sanitize_url "$2") is unreachable" >&2
	exit 1
fi

final=0
if [ "${1:-}" = "--final" ]; then
	final=1
	shift
fi
conf="${1:-}"
mirror="${2:-}"
if [ -z "${conf}" ] || [ ! -r "${conf}" ] || { [ "${final}" -eq 0 ] && [ -z "${mirror}" ]; }; then
	echo "usage: apt-sources.sh <apt-snapshot.conf> <mirror dir> | apt-sources.sh --final <apt-snapshot.conf>" >&2
	exit 2
fi

pin="$(sed -n 's/^APT::Snapshot "\([^"]*\)";$/\1/p' "${conf}")"
if ! [[ ${pin} =~ ^[0-9]{8}T[0-9]{6}Z$ ]]; then
	echo "apt-sources: no APT::Snapshot \"<YYYYmmddTHHMMSSZ>\"; line in ${conf}" >&2
	exit 2
fi
arch="$(dpkg --print-architecture)"
codename="$(sed -n 's/^VERSION_CODENAME=//p' /etc/os-release)"
if [ -z "${codename}" ]; then
	echo "apt-sources: /etc/os-release has no VERSION_CODENAME" >&2
	exit 2
fi
keyring=/usr/share/keyrings/ubuntu-archive-keyring.gpg
if [ ! -r "${keyring}" ]; then
	echo "apt-sources: missing ${keyring}" >&2
	exit 1
fi

mode=snapshot
base="https://snapshot.ubuntu.com/ubuntu/${pin}/"
if [ "${final}" -eq 1 ]; then
	mode=runtime # the image's own source after the build; not a build-time choice
else
	marker="${mirror}/.dotfiles-apt-mirror"
	if [ -e "${marker}" ]; then
		m_snapshot="$(sed -n 's/^snapshot=//p' "${marker}")"
		m_arch="$(sed -n 's/^arch=//p' "${marker}")"
		if [ "${m_snapshot}" != "${pin}" ] || [ "${m_arch}" != "${arch}" ]; then
			echo "apt-sources: the apt mirror holds snapshot '${m_snapshot}' for '${m_arch}', but this build pins '${pin}' for '${arch}'; publish a mirror for this pin (deps:apt-mirror) and update APT_MIRROR_IMAGE" >&2
			exit 1
		fi
		if [ ! -r "${mirror}/ubuntu/${pin}/dists/${codename}/InRelease" ]; then
			echo "apt-sources: the apt mirror has no ubuntu/${pin}/dists/${codename}/InRelease" >&2
			exit 1
		fi
		mode=mirror
		base="file:${mirror}/ubuntu/${pin}/"
	elif [ -d "${mirror}" ] && [ -n "$(ls -A "${mirror}" 2>/dev/null)" ]; then
		echo "apt-sources: ${mirror} is not empty but has no .dotfiles-apt-mirror marker; refusing an unknown apt mirror" >&2
		exit 1
	elif [ -n "${DOTFILES_APT_CACHE:-}" ]; then
		if probe_cache "${DOTFILES_APT_CACHE}"; then
			mode=cache
			base="http://HTTPS///snapshot.ubuntu.com/ubuntu/${pin}/"
		else
			echo "apt-sources: apt cache $(sanitize_url "${DOTFILES_APT_CACHE}") is unreachable from the build network; using the pinned snapshot" >&2
		fi
	fi
fi

# Nothing but the one stanza below may feed apt.
others="$(find /etc/apt/sources.list.d -mindepth 1 -maxdepth 1 \( -name '*.list' -o -name '*.sources' \) ! -name ubuntu.sources 2>/dev/null || true)"
if [ -n "${others}" ]; then
	printf 'apt-sources: unexpected apt sources (only the pinned Ubuntu stanza is allowed):\n%s\n' "${others}" >&2
	exit 1
fi
if [ -f /etc/apt/sources.list ] && grep -Eq '^[[:space:]]*deb' /etc/apt/sources.list; then
	echo "apt-sources: /etc/apt/sources.list has active entries; only the pinned Ubuntu stanza is allowed" >&2
	exit 1
fi

cat >/etc/apt/sources.list.d/ubuntu.sources <<EOF
# Written by apt-sources.sh (dotfiles-v2 G26, D87): one pinned Ubuntu source, never the live archive.
Types: deb
URIs: ${base}
Suites: ${codename} ${codename}-updates ${codename}-backports ${codename}-security
Components: main universe restricted multiverse
Signed-By: ${keyring}
Snapshot: no
EOF

# D87 regression check: every URL apt would fetch is under the pinned base.
if ! uris="$(apt-get --print-uris update 2>&1)"; then
	printf 'apt-sources: apt-get --print-uris update failed:\n%s\n' "${uris}" >&2
	exit 1
fi
listed="$(printf '%s\n' "${uris}" | sed -n "s/^'\([^']*\)'.*/\1/p")"
if [ -z "${listed}" ]; then
	printf 'apt-sources: apt listed no URLs:\n%s\n' "${uris}" >&2
	exit 1
fi
stray="$(printf '%s\n' "${listed}" | while IFS= read -r url; do
	case "${url}" in "${base}"*) ;; *) printf '%s\n' "${url}" ;; esac
done)"
if [ -n "${stray}" ]; then
	printf 'apt-sources: apt would fetch outside %s:\n%s\n' "${base}" "${stray}" >&2
	exit 1
fi
echo "apt-sources: ${mode} ${base} ($(printf '%s\n' "${listed}" | wc -l | tr -d ' ') index URLs, all pinned)" >&2
echo "${mode}"
