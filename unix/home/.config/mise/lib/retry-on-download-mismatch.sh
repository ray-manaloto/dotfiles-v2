#!/usr/bin/env bash
# Run a command (normally `mise install --locked` or `mise bootstrap`) and
# re-run it only when it failed with a download-integrity signature:
#   - `Checksum mismatch for file ...`  (aqua/github/http backends)
#   - `sha256 is <hex>, the packslip says <hex>` or `document says <hex>` (packslip backend)
#   - `bundle is not valid JSON` in a packslip verification error
#
# Why: GitHub's release CDN intermittently answers a fresh signed link with the
# nonstandard HTTP status 618 (`jwt:expired`, a ~431-byte HTML body). mise 2026.11.x
# treats it as a successful download and saves the HTML as the archive, so the
# lockfile checksum (which is correct) "mismatches" and the failed set differs from
# run to run (jdx/mise#16284, fixed upstream in jdx/mise#16283). A fresh attempt fetches
# the real asset. The lockfile checksums are never relaxed: every attempt still
# verifies them, and any other failure is returned immediately without a retry.
#
# Usage: retry-on-download-mismatch.sh <command> [args...]
# Env:   DOWNLOAD_RETRY_ATTEMPTS (default 4), DOWNLOAD_RETRY_DELAY seconds (default 10, linear backoff)
set -uo pipefail

attempts="${DOWNLOAD_RETRY_ATTEMPTS:-4}"
delay="${DOWNLOAD_RETRY_DELAY:-10}"
signature='Checksum mismatch for file|sha256 is [0-9a-f]{64}, (the packslip|document) says [0-9a-f]{64}'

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
while :; do
	"$@" 2>&1 | tee "${log}"
	rc="${PIPESTATUS[0]}"
	if [[ ${rc} -eq 0 ]]; then
		exit 0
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
