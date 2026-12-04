#!/usr/bin/env bash
# Fail-fast probe of the pinned snapshot.ubuntu.com before the long apt work in image builds (G19).
#
# apt-get update only WARNS when an index still fails after its retries (APT::Update::Error-Mode
# defaults to "persistent"), so a degraded snapshot used to surface minutes later as the misleading
# "Unable to locate package gcc-16". This probe asks apt itself which snapshot URLs it would fetch
# (`apt-get --print-uris update` with the pinned conf, so apt's own Acquire::Snapshots rewrite is
# used), then downloads every suite's InRelease and the base suite's main/binary-<arch>/Packages index
# with apt's own transport (apt-helper: same TLS, CaInfo and proxy settings; no curl needed),
# then one small pool .deb (base-files) named by that index, since the install phase downloads
# from pool/ and a pool-only outage would otherwise surface late (#520).
# Budget per URL matches the build's 10-retries (APT_SNAPSHOT_PREFLIGHT_RETRIES default 8, backoff
# capped at APT_SNAPSHOT_PREFLIGHT_DELAY_MAX default 60 s, about 3 minutes) with an
# APT_SNAPSHOT_PREFLIGHT_TIMEOUT second timeout (default 30, the 10-retries value). So it never fails a build the real
# apt-get update would survive (run 47294620143 saw intermittent 503s for ~7 minutes), and a hard
# outage still stops about 3 minutes in, at the first dead index, instead of after the whole update.
# It never changes the pin or falls back to another mirror.
#
# Usage: apt-snapshot-preflight.sh <apt-snapshot.conf> [-o Key=Value ...]
# Exit: 0 reachable, 1 unavailable (clear message on stderr), 2 usage or probe setup error.
set -euo pipefail

conf="${1:-}"
if [ -z "${conf}" ] || [ ! -r "${conf}" ]; then
	echo "usage: apt-snapshot-preflight.sh <apt-snapshot.conf> [-o Key=Value ...]" >&2
	exit 2
fi
shift

apt_get="${APT_SNAPSHOT_PREFLIGHT_APT_GET:-apt-get}"
apt_helper="${APT_SNAPSHOT_PREFLIGHT_APT_HELPER:-/usr/lib/apt/apt-helper}"
retries="${APT_SNAPSHOT_PREFLIGHT_RETRIES:-8}"
delay_max="${APT_SNAPSHOT_PREFLIGHT_DELAY_MAX:-60}"
timeout="${APT_SNAPSHOT_PREFLIGHT_TIMEOUT:-30}"

pin="$(sed -n 's/^APT::Snapshot "\([^"]*\)";$/\1/p' "${conf}")"
if ! [[ ${pin} =~ ^[0-9]{8}T[0-9]{6}Z$ ]]; then
	echo "apt-snapshot-preflight: no APT::Snapshot \"<YYYYmmddTHHMMSSZ>\"; line in ${conf}" >&2
	exit 2
fi

opts=(-c "${conf}" -o "Acquire::Retries=${retries}" -o "Acquire::Retries::Delay::Maximum=${delay_max}"
	-o "Acquire::http::Timeout=${timeout}"
	-o "Acquire::https::Timeout=${timeout}")
if [ -r /etc/ssl/certs/ca-certificates.crt ]; then
	opts+=(-o "Acquire::https::CaInfo=/etc/ssl/certs/ca-certificates.crt")
fi
opts+=("$@")

if ! uris="$("${apt_get}" "${opts[@]}" --print-uris update 2>&1)"; then
	printf 'apt-snapshot-preflight: apt-get --print-uris update failed:\n%s\n' "${uris}" >&2
	exit 2
fi

# Lines look like: 'https://snapshot.ubuntu.com/ubuntu/<pin>/dists/<suite>/InRelease' <file> 0
# Keep only URLs under this pin: every suite's InRelease, and the base suite (no "-updates" style
# suffix) main/binary-<arch>/Packages index, which carries the toolchain (gcc-16, make, gdb).
# apt picks the compression (Acquire::CompressionTypes): accept Packages and any Packages.<ext>.
probes=()
has_inrelease=0 has_packages=0
while IFS= read -r url; do
	case "${url}" in
	*/binary-all/* | */Packages.diff/*) continue ;; # pdiffs: apt lists them on a warm lists dir
	*/dists/*/InRelease) has_inrelease=1 ;;
	*/dists/*-*/main/binary-*/Packages | */dists/*-*/main/binary-*/Packages.*) continue ;;
	*/dists/*/main/binary-*/Packages | */dists/*/main/binary-*/Packages.*) has_packages=1 ;;
	*) continue ;;
	esac
	probes+=("${url}")
done < <(printf '%s\n' "${uris}" | sed -n "s/^'\([^']*\/${pin}\/dists\/[^']*\)'.*/\1/p" | sort -u)
if [ "${has_inrelease}" -eq 0 ] || [ "${has_packages}" -eq 0 ]; then
	printf 'apt-snapshot-preflight: apt listed no InRelease and main Packages URLs for snapshot %s:\n%s\n' \
		"${pin}" "${uris}" >&2
	exit 2
fi

tmp="$(mktemp -d)"
chmod 1777 "${tmp}" # apt-helper writes the probe as the sandbox user _apt
trap 'rm -rf "${tmp}"' EXIT
# probe <url> <dest>: download with the retry budget; on failure print the clear message, exit 1.
probe() {
	local url="$1" dest="$2" t0="${SECONDS}" out code reason
	if out="$("${apt_helper}" "${opts[@]}" download-file "${url}" "${dest}" 2>&1)"; then
		echo "apt-snapshot-preflight: ok ($((SECONDS - t0))s) ${url}"
		return 0
	fi
	# apt-helper: "E: Failed to fetch <url>  503  Service Unavailable [IP: ...]"
	code="$(printf '%s\n' "${out}" | sed -n 's/.*Failed to fetch [^ ]*  *\([1-5][0-9][0-9]\) .*/\1/p' | tail -n 1)"
	if [ -z "${code}" ]; then
		if grep -qi 'timed out\|timeout' <<<"${out}"; then
			reason="timeout after ${timeout}s"
		else
			reason="$(sed -n 's/^E: //p' <<<"${out}" | head -n 1)"
			reason="${reason:-unknown error}"
		fi
	else
		reason="HTTP ${code}"
	fi
	if [ "${code}" = "404" ]; then
		echo "apt-snapshot-preflight: snapshot.ubuntu.com ${pin} not found (HTTP 404); check APT::Snapshot in ${conf}" >&2
	else
		echo "apt-snapshot-preflight: snapshot.ubuntu.com ${pin} unavailable (${reason}); retry later" >&2
	fi
	echo "apt-snapshot-preflight:   url: ${url}" >&2
	printf '%s\n' "${out}" | sed 's/^/apt-snapshot-preflight:   /' >&2
	exit 1
}

# Every URL gets its own destination directory (a shared path let a 304 from apt's downloader reuse
# one suite's InRelease for another), keeping the basename so apt-helper cat-file picks the decompressor.
dest_n=0
dest_for() {
	dest_n=$((dest_n + 1))
	local name="${1##*/}"
	case "${name}" in "" | . | ..) name="probe.bin" ;; esac
	mkdir "${tmp}/${dest_n}"
	chmod 1777 "${tmp}/${dest_n}" # the sandbox user _apt writes into it
	dest="${tmp}/${dest_n}/${name}"
}
started="${SECONDS}"
packages=""
dest=""
for url in "${probes[@]}"; do
	dest_for "${url}"
	probe "${url}" "${dest}"
	case "${url}" in
	*/InRelease) ;;
	*)
		packages="${dest}"
		base="${url%%/dists/*}"
		;;
	esac
done

# One pool .deb: base-files (small, always in main), else the index's first package.
if ! index="$("${apt_helper}" cat-file "${packages}" 2>&1)"; then
	printf 'apt-snapshot-preflight: cannot read %s:\n%s\n' "${packages##*/}" "${index}" >&2
	exit 2
fi
deb="$(awk '/^Package: /{p=$2} /^Filename: /{if(p=="base-files"){print $2; exit} if(!f)f=$2} END{if(f)print f}' <<<"${index}" | head -n 1)"
if [ -z "${deb}" ]; then
	echo "apt-snapshot-preflight: no Filename: entry in ${packages##*/}; cannot pick a pool .deb" >&2
	exit 2
fi
dest_for "${deb}"
probe "${base}/${deb}" "${dest}"
echo "apt-snapshot-preflight: snapshot.ubuntu.com ${pin} reachable (${#probes[@]} indexes + 1 pool .deb, $((SECONDS - started))s)"
