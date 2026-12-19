#!/bin/bash
# shellcheck shell=bash
# Install the pinned standalone mise system-wide: `packslip install --system` gives a root-owned
# /usr/local/bin/mise -> /opt/packslip/... on every host (pc, the Tart VM, the Mac). This file is the only
# copy of the mise, packslip and signer pins; pc:up and vm:up pipe it to their target, and host:mise-install
# runs it on the machine it is on. Plain bash 3.2 (macOS /bin/bash): it must work before any mise exists.
#
# Usage (GH_TOKEN holds a GitHub token for packslip; callers pass it in the environment, never argv):
#   sudo --preserve-env=GH_TOKEN /bin/bash mise-install.sh   as root: install when below the pin
#   /bin/bash mise-install.sh --check                        any user, no network: exit 0 at or above
#                                                            the pin, 10 when below, missing or unreadable
# Never downgrades: a mise ahead of the pin (a later self-update as root) is left alone.
set -euo pipefail

MISE_VER="2026.12.12"
PACKSLIP_MISE_PIN="ps1_nlhmwtfeufglxv5myvwvronk7a"
MISE_BIN="/usr/local/bin/mise"

case "$(uname -sm)" in
"Linux x86_64")
	platform="linux-x64"
	PACKSLIP_VER="v1.12.1"
	PACKSLIP_SHA256_LINUX_X64="e3a61ce3f786228f8b8918fb9ec58785ef4e6212370a57269b67e4788d6dfca5"
	packslip_sha="${PACKSLIP_SHA256_LINUX_X64}"
	;;
"Darwin arm64")
	platform="darwin-arm64"
	PACKSLIP_VER="v1.12.1"
	PACKSLIP_SHA256_MACOS_ARM64="0dcda0b30f7833ff0987b10e42cf204b88eda5dbf1f317f387f626ee6e49b668"
	packslip_sha="${PACKSLIP_SHA256_MACOS_ARM64}"
	;;
*)
	echo "mise-install: no pinned packslip for $(uname -sm)" >&2
	exit 1
	;;
esac

# version_ge A B: true when version A >= B (YYYY.N.N, numeric per field).
version_ge() {
	local a1 a2 a3 b1 b2 b3 pair
	IFS=. read -r a1 a2 a3 <<<"$1"
	IFS=. read -r b1 b2 b3 <<<"$2"
	for pair in "${a1}:${b1}" "${a2}:${b2}" "${a3}:${b3}"; do
		if ((10#${pair%%:*} > 10#${pair##*:})); then return 0; fi
		if ((10#${pair%%:*} < 10#${pair##*:})); then return 1; fi
	done
	return 0
}

# installed_version: the version /usr/local/bin/mise reports, or empty when missing or unreadable.
installed_version() {
	local have=""
	if [[ -x ${MISE_BIN} ]]; then
		have="$(MISE_AUTO_INSTALL=0 "${MISE_BIN}" --version </dev/null 2>/dev/null | awk 'NR == 1 {print $1}')" || have=""
	fi
	if [[ ${have} =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
		printf '%s' "${have}"
	fi
}

check_only=false
if [[ ${1:-} == --check ]]; then
	check_only=true
elif [[ -n ${1:-} ]]; then
	echo "mise-install: unknown argument '$1' (only --check)" >&2
	exit 2
fi

if [[ ${check_only} == false ]]; then
	if [[ $(id -u) -ne 0 ]]; then
		echo "mise-install: run as root (sudo --preserve-env=GH_TOKEN /bin/bash <this script>), or pass --check" >&2
		exit 1
	fi
	# Root runs with root's own HOME and no XDG dirs: macOS sudo keeps the caller's HOME, and a root mise or
	# packslip must never write root-owned files into the user's home.
	case "${platform}" in
	darwin-*) export HOME=/var/root ;;
	*) export HOME=/root ;;
	esac
	unset XDG_CONFIG_HOME XDG_CACHE_HOME XDG_DATA_HOME XDG_STATE_HOME MISE_DATA_DIR MISE_CONFIG_DIR MISE_CACHE_DIR MISE_STATE_DIR
	cd /
fi

have="$(installed_version)"
if [[ -n ${have} ]] && version_ge "${have}" "${MISE_VER}"; then
	echo "mise-install: ${MISE_BIN} ${have} is at or above the pin ${MISE_VER}; nothing to do"
	exit 0
fi
if [[ ${check_only} == true ]]; then
	echo "mise-install: ${MISE_BIN} ${have:-missing or unreadable} is below the pin ${MISE_VER}; an install is needed"
	exit 10
fi

# packslip reads GH_TOKEN, else GITHUB_TOKEN (jdx/packslip docs/bootstrap.md); anonymous calls hit the 60/h
# api.github.com limit. Callers pass it through the environment, never argv.
if [[ -z ${GH_TOKEN:-${GITHUB_TOKEN:-}} ]]; then
	echo "mise-install: no GitHub token (GH_TOKEN); packslip would hit the anonymous API rate limit" >&2
	exit 1
fi
tmp_dir="$(mktemp -d)"
trap 'rm -rf "${tmp_dir}"' EXIT
curl -fsSLo "${tmp_dir}/packslip" \
	"https://github.com/jdx/packslip/releases/download/${PACKSLIP_VER}/packslip-${PACKSLIP_VER}-${platform}"
if command -v sha256sum >/dev/null 2>&1; then
	printf '%s  %s\n' "${packslip_sha}" "${tmp_dir}/packslip" | sha256sum -c -
else
	printf '%s  %s\n' "${packslip_sha}" "${tmp_dir}/packslip" | shasum -a 256 -c -
fi
chmod 0755 "${tmp_dir}/packslip"
if [[ ${platform} == darwin-* ]]; then
	# packslip --system refuses a group- or world-writable prefix (mise-bootstrap-ops section 7).
	install -d -o root -g wheel -m 0755 /usr/local/bin
	chown root:wheel /usr/local /usr/local/bin
	chmod 0755 /usr/local /usr/local/bin
fi
"${tmp_dir}/packslip" install github.com/jdx/mise --version "${MISE_VER}" \
	--pin "${PACKSLIP_MISE_PIN}" --system --bin-dir /usr/local/bin --force </dev/null
have="$(installed_version)"
if [[ ${have} != "${MISE_VER}" ]]; then
	echo "mise-install: ${MISE_BIN} reports '${have:-nothing}' after installing ${MISE_VER}" >&2
	exit 1
fi
echo "mise-install: installed ${MISE_BIN} ${MISE_VER}"
