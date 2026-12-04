#!/usr/bin/env bash
# Capture one architecture's apt inputs for the image build into /out (G26, D87).
#
# Runs inside docker/apt-mirror/Dockerfile's `capture` stage: the same digest-pinned ubuntu base and
# mise as docker/ubuntu/Dockerfile, with the same config files at the same paths. It runs the image's
# real apt work against the pinned snapshot (apt-sources.sh snapshot mode), keeping every .deb apt
# downloads, so dependency resolution is apt's own and follows the phases' dpkg state:
#   1. the llvm-tarball stage's packages (LLVM_STAGE_PACKAGES) from the fresh base (--download-only)
#   2. phase 1a-cpp: mise -E container-cpp bootstrap --only packages,files
#   3. phase 1a-base: accounts, then mise -E container,linux bootstrap --only accounts,packages,files
# Then it lays out /out/ubuntu/<id>/ like snapshot.ubuntu.com: every InRelease and index file apt
# listed (verbatim, downloaded again from the snapshot), and each kept .deb at its pool Filename.
# Nothing here is trusted yet: `deps:apt-mirror verify` checks the signatures and every checksum.
#
# Usage: capture.sh <apt-snapshot.conf> <apt-sources.sh>   (env LLVM_STAGE_PACKAGES)
set -euo pipefail

conf="$1"
sources="$2"
pin="$(sed -n 's/^APT::Snapshot "\([^"]*\)";$/\1/p' "${conf}")"
arch="$(dpkg --print-architecture)"
base="https://snapshot.ubuntu.com/ubuntu/${pin}/"
out=/out
root="${out}/ubuntu/${pin}"
read -r -a llvm_packages <<<"${LLVM_STAGE_PACKAGES:?set LLVM_STAGE_PACKAGES}"

rm -f /etc/apt/apt.conf.d/docker-clean /etc/apt/sources.list.d/mise-*.sources
# Same retry budget as the image's 10-retries; keep every downloaded .deb.
cat >/etc/apt/apt.conf.d/09-capture <<'EOF'
Acquire::Retries "8";
Acquire::Retries::Delay "true";
Acquire::Retries::Delay::Maximum "60";
APT::Update::Error-Mode "any";
Acquire::https::CaInfo "/etc/ssl/certs/ca-certificates.crt";
APT::Keep-Downloaded-Packages "true";
Binary::apt::APT::Keep-Downloaded-Packages "true";
EOF
mkdir -p /tmp/no-mirror
mode="$(bash "${sources}" "${conf}" /tmp/no-mirror)"
[ "${mode}" = snapshot ] || {
	echo "capture: expected snapshot mode, got ${mode}" >&2
	exit 1
}
uris="$(apt-get --print-uris update | sed -n "s/^'\([^']*\)'.*/\1/p")"

# Each step that downloads resumes after transient snapshot errors (retry.sh).
# shellcheck source=docker/apt-mirror/retry.sh
. "$(dirname "$0")/retry.sh"

# 1. llvm-tarball stage: same fresh base, nothing installed yet.
capture_retry "apt-get update" apt-get update
capture_retry "llvm-tarball packages" apt-get install -y --no-install-recommends --download-only "${llvm_packages[@]}"

# 2-3. The image's phase 1a commands (see docker/ubuntu/Dockerfile).
export HOME=/tmp/phase1-home XDG_DATA_HOME=/tmp/phase1-home/data XDG_STATE_HOME=/tmp/phase1-home/state \
	XDG_CACHE_HOME=/tmp/phase1-home/cache MISE_DATA_DIR=/tmp/phase1-mise MISE_CACHE_DIR=/tmp/phase1-mise/cache \
	MISE_STATE_DIR=/tmp/phase1-mise/state
capture_retry "phase 1a-cpp" env MISE_CONFIG_DIR=/tmp/phase1-cpp MISE_TRUSTED_CONFIG_PATHS=/tmp/phase1-cpp \
	mise -E container-cpp bootstrap --only packages,files --yes
MISE_CONFIG_DIR=/tmp/phase1 MISE_TRUSTED_CONFIG_PATHS=/tmp/phase1 \
	mise -E container-prune-ubuntu bootstrap --only accounts --yes
capture_retry "phase 1a-base" env MISE_CONFIG_DIR=/tmp/phase1 MISE_TRUSTED_CONFIG_PATHS=/tmp/phase1 \
	mise -E container,linux bootstrap --only accounts,packages,files --yes
# The mise files phase rewrote apt config; the source must still be the pinned stanza.
grep -qx "URIs: ${base}" /etc/apt/sources.list.d/ubuntu.sources

# Indexes: every InRelease first, then each listed index the InRelease names (apt also lists
# optional targets such as binary-all, which the snapshot does not serve).
mkdir -p "${root}"
# apt-helper downloads as the sandbox user _apt, which cannot write the root-owned /out ("Download is
# performed unsandboxed as root"). Download into an _apt-owned staging dir, then install the file
# root-owned 0644; a sandbox warning fails the capture.
stage="$(mktemp -d)"
chown _apt "${stage}"
fetch() { # fetch <url> <dest>
	capture_retry "$1" fetch_once "$1" "$2"
}
fetch_once() {
	local log
	if ! log="$(/usr/lib/apt/apt-helper download-file "$1" "${stage}/file" 2>&1)"; then
		printf 'capture: download of %s failed:\n%s\n' "$1" "${log}" >&2
		return 1
	fi
	if grep -q 'unsandboxed' <<<"${log}"; then
		printf 'capture: apt-helper ran unsandboxed:\n%s\n' "${log}" >&2
		return 1
	fi
	# capture_retry runs this with errexit off, so every step's status is checked by hand.
	install -D -m 0644 "${stage}/file" "$2" || return 1
	rm -f "${stage}/file" || return 1
}
while IFS= read -r url; do
	case "${url}" in "${base}"dists/*/InRelease) fetch "${url}" "${root}/${url#"${base}"}" ;; esac
done <<<"${uris}"
while IFS= read -r url; do
	rel="${url#"${base}"}"
	case "${rel}" in dists/*/InRelease) continue ;; esac
	suite="${rel#dists/}"
	suite="${suite%%/*}"
	inner="${rel#dists/"${suite}"/}"
	if grep -Eq "^ [0-9a-f]{64,128} +[0-9]+ ${inner//./\\.}$" "${root}/dists/${suite}/InRelease"; then
		fetch "${url}" "${root}/${rel}"
	fi
done <<<"${uris}"

# Pool: every kept .deb at the Filename its index gives.
count=0
for deb in /var/cache/apt/archives/*.deb; do
	pkg="$(dpkg-deb -f "${deb}" Package)"
	ver="$(dpkg-deb -f "${deb}" Version)"
	a="$(dpkg-deb -f "${deb}" Architecture)"
	spec="${pkg}=${ver}"
	[ "${a}" = all ] || spec="${pkg}:${a}=${ver}"
	file="$(apt-cache show "${spec}" 2>/dev/null | sed -n 's/^Filename: //p' | head -n 1)"
	if [ -z "${file}" ]; then
		echo "capture: ${pkg}:${a}=${ver} is not in the pinned indexes" >&2
		exit 1
	fi
	install -D -m 0644 "${deb}" "${root}/${file}"
	count=$((count + 1))
done
[ "${count}" -gt 0 ] || {
	echo "capture: apt kept no .deb files" >&2
	exit 1
}
printf 'format=1\nsnapshot=%s\narch=%s\n' "${pin}" "${arch}" >"${out}/.dotfiles-apt-mirror"
echo "capture: ${arch} snapshot ${pin}: ${count} packages"
