#!/usr/bin/env bash
# Run a command (normally `mise install --locked` or `mise bootstrap`) and
# retry a retired Tailscale RC archive (HTTP 404/410) from stable, or retry these packslip failures:
#   - `sha256 is <hex>, the packslip says <hex>` or `document says <hex>` (packslip backend)
#   - `bundle is not valid JSON` in a packslip verification error
#
# Why: a CDN glitch can make the packslip backend see a document whose sha256 differs from the
# one it expects (`sha256 is X, the packslip says Y`); a fresh attempt fetches the real asset.
# mise 2026.12.0 fixed the HTTP 618 download path (jdx/mise#16283), so the aqua/github/http
# `Checksum mismatch for file` signature is no longer retried; the packslip verification paths (sha mismatch,
# malformed bundle) are kept until 2026.12.0 is shown to cover them (watched issue `packslip-cdn-verify`). Lockfile checksums are never relaxed:
# every attempt still verifies them, and any other failure is returned immediately.
#
# Usage: retry-on-download-mismatch.sh <command> [args...]
# Env:   DOWNLOAD_RETRY_ATTEMPTS (default 4), DOWNLOAD_RETRY_DELAY seconds (default 10, linear backoff)
set -uo pipefail

# mise retries a 5xx, a timeout or a dropped connection itself, but its default of 3 retries gives up after about
# 5 seconds. 12 retries wait 70 to 140 seconds, so a short 503 from GitHub's file server no longer fails the job.
export MISE_HTTP_RETRIES="${MISE_HTTP_RETRIES:-12}"

attempts="${DOWNLOAD_RETRY_ATTEMPTS:-4}"
delay="${DOWNLOAD_RETRY_DELAY:-10}"
signature='sha256 is [0-9a-f]{64}, (the packslip|document) says [0-9a-f]{64}'

if [[ ! ${attempts} =~ ^[1-9][0-9]*$ || ! ${delay} =~ ^[0-9]+$ ]]; then
	echo "${0##*/}: DOWNLOAD_RETRY_ATTEMPTS must be >= 1 and DOWNLOAD_RETRY_DELAY a non-negative integer" >&2
	exit 2
fi

if [[ $# -eq 0 ]]; then
	echo "usage: ${0##*/} <command> [args...]" >&2
	exit 2
fi

log="$(mktemp)"
trap 'rm -f "${log}"' EXIT

attempt=1
tailscale_fallback=false
rc_archive='https://pkgs\.tailscale\.com/release-candidate/tailscale_[0-9]+\.[0-9]+\.[0-9]+_(amd64|arm64)\.tgz(\.sha256)?'
while :; do
	"$@" 2>&1 | tee "${log}"
	rc="${PIPESTATUS[0]}"
	if [[ ${rc} -eq 0 ]]; then
		exit 0
	fi
	# Promoted Tailscale releases may disappear from the RC directory. Retry
	# the same locked artifact once, preserving any caller-supplied mirror policy.
	if [[ ${tailscale_fallback} == false && -z ${MISE_URL_REPLACEMENTS:-} ]] &&
		grep -Eq "(^|[^[:digit:]])(404|410)[^[:digit:]].*${rc_archive}|${rc_archive}.*[^[:digit:]](404|410)([^[:digit:]]|$)" "${log}"; then
		export MISE_URL_REPLACEMENTS='{"https://pkgs.tailscale.com/release-candidate/":"https://pkgs.tailscale.com/stable/"}'
		tailscale_fallback=true
		echo "${0##*/}: Tailscale RC archive retired; retrying the locked version from stable" >&2
		continue
	fi
	# mise prints the bundle parser error inline or on the next indented line.
	if ! grep -Eq "${signature}" "${log}" && ! awk '
		/verifying the packslip of .+: .*bundle is not valid JSON/ ||
		(previous && /^[[:space:]]+bundle is not valid JSON/) { found = 1; exit }
		{ previous = /verifying the packslip of / }
		END { exit !found }
	' "${log}"; then
		exit "${rc}"
	fi
	if [[ ${attempt} -ge ${attempts} ]]; then
		echo "${0##*/}: download-integrity failure persisted after ${attempts} attempts" >&2
		exit "${rc}"
	fi
	echo "${0##*/}: download-integrity failure on attempt ${attempt}/${attempts}; retrying in $((10#${delay} * attempt))s" >&2
	sleep "$((10#${delay} * attempt))"
	attempt=$((attempt + 1))
done
