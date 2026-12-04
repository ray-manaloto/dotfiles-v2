#!/bin/sh
# Private Ubuntu 24.04 arm64 image with apt, curl, systemd and outbound HTTPS.
set -eu
rm -f /run/offload-ready
umask 077
# shellcheck source=/dev/null
. /etc/os-release
test "$ID" = ubuntu
test "$VERSION_CODENAME" = noble
test "$(dpkg --print-architecture)" = arm64
minimum=1.104.4
installed=$(dpkg-query -W -f='${db:Status-Abbrev} ${Version}' tailscale 2>/dev/null || true)
if [ "${installed%% *}" != ii ] || ! dpkg --compare-versions "${installed##* }" ge "$minimum"; then
	keyring=/usr/share/keyrings/tailscale-archive-keyring.gpg
	pending=$(mktemp "${keyring}.XXXXXX")
	trap 'rm -f "$pending"' EXIT
	curl -fsSLo "$pending" https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg
	echo "3e03dacf222698c60b8e2f990b809ca1b3e104de127767864284e6c228f1fb39  $pending" | sha256sum -c -
	chmod 644 "$pending"
	mv "$pending" "$keyring"
	echo "deb [signed-by=$keyring] https://pkgs.tailscale.com/stable/ubuntu noble main" >/etc/apt/sources.list.d/tailscale.list
	apt-get update
	DEBIAN_FRONTEND=noninteractive apt-get install -y tailscale
fi
dpkg --compare-versions "$(dpkg-query -W -f='${Version}' tailscale)" ge "$minimum"
id dev >/dev/null 2>&1 || useradd --create-home --shell /bin/bash dev
systemctl enable --now tailscaled
touch /run/offload-ready
