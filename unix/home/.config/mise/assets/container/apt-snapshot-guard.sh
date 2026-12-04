#!/usr/bin/env bash
# Run an image phase's package install under a deadline and name a snapshot failure clearly (G19).
#
# The pre-flight (apt-snapshot-preflight.sh) only sees the snapshot at the start of the phase.
# When snapshot.ubuntu.com degrades during the install (#520: pool .deb 502/503s ~35 minutes in),
# apt retries each .deb (Acquire::Retries 8, backoff capped at 60 s) and then reports
# "E: Unable to fetch some archives, maybe run apt update or try with --fix-missing?". A slow but
# reachable snapshot (about 100 kB/s instead of about 5 MB/s) makes the same phase crawl until the
# CI job timeout cancels it with no message at all. This wrapper:
#   - stops the command after APT_SNAPSHOT_DEADLINE seconds (default 1200: a healthy phase takes
#     1-3 minutes, and one .deb's full retry budget is about 7.5 minutes even with stalled
#     connections), and
#   - on failure, prints "snapshot.ubuntu.com <pin> unavailable (...); retry later" only when the
#     output shows a snapshot fetch failure, or the deadline really fired (elapsed >= deadline, not a
#     command that exits 124 by itself) while every pending download was on the snapshot pin.
#     A deadline with other hosts pending prints "apt deadline exceeded (<hosts>)" and keeps exit 124.
#     Any other failure (a missing pinned version, a dpkg error) keeps its own message and exit code.
#
# Usage: apt-snapshot-guard.sh <apt-snapshot.conf> <command> [args...]
# Exit: the command's exit code; 1 with the clear message for a snapshot failure; 2 usage error.
set -uo pipefail

conf="${1:-}"
if [ -z "${conf}" ] || [ ! -r "${conf}" ] || [ "$#" -lt 2 ]; then
	echo "usage: apt-snapshot-guard.sh <apt-snapshot.conf> <command> [args...]" >&2
	exit 2
fi
shift
deadline="${APT_SNAPSHOT_DEADLINE:-1200}"
if ! [[ ${deadline} =~ ^[1-9][0-9]*$ ]]; then
	echo "apt-snapshot-guard: APT_SNAPSHOT_DEADLINE must be a positive number of seconds" >&2
	exit 2
fi
pin="$(sed -n 's/^APT::Snapshot "\([^"]*\)";$/\1/p' "${conf}")"
pin="${pin:-<unknown pin>}"

log="$(mktemp)"
trap 'rm -f "${log}"' EXIT
started="${SECONDS}"
timeout -k 30 "${deadline}" "$@" 2>&1 | tee "${log}"
rc="${PIPESTATUS[0]}"
[ "${rc}" -eq 0 ] && exit 0
elapsed="$((SECONDS - started))"

# apt's fatal line: "E: Failed to fetch <url>  503  Service Unavailable [IP: ...]" (a "W: Failed to
# fetch" is a non-fatal warning and never decides the verdict). With DOTFILES_APT_CACHE the URL is
# rewritten to http://HTTPS///snapshot.ubuntu.com/..., which this also matches.
failed="$(grep -E "(^|[[:space:]])E: Failed to fetch [^ ]*snapshot\.ubuntu\.com[:/][^ ]*/${pin}/" "${log}" | tail -n 1)"
if [ -n "${failed}" ]; then
	code="$(sed -n 's/.*Failed to fetch [^ ]*  *\([1-5][0-9][0-9]\) .*/\1/p' <<<"${failed}")"
	if [ "${code}" = "404" ]; then
		echo "apt-snapshot-guard: snapshot.ubuntu.com ${pin} not found (HTTP 404 during apt fetch); check APT::Snapshot in ${conf}" >&2
	else
		echo "apt-snapshot-guard: snapshot.ubuntu.com ${pin} unavailable (${code:+HTTP ${code} }during apt fetch, after ${elapsed}s); retry later" >&2
	fi
	echo "apt-snapshot-guard:   ${failed#*Failed to fetch }" >&2
	exit 1
fi
# timeout exits 124 when the deadline fired, or 137 when the -k grace kill followed it. Either counts
# as a deadline hit only when the time really elapsed: a command that returns 124 by itself, or a
# 137 from an OOM or external kill before the deadline, keeps its own code and message.
if { [ "${rc}" -eq 124 ] || [ "${rc}" -eq 137 ]; } && [ "${elapsed}" -ge "${deadline}" ]; then
	# Pending downloads are the Get/Ign/Err fetch lines after the last "Fetched" summary (or anywhere,
	# if none yet). apt-get update prints its own "Fetched" before the install downloads; "Hit:" (a
	# warm lists cache) is not a download. Name the snapshot only when every pending fetch is on the
	# snapshot host under this pin (also in the DOTFILES_APT_CACHE http://HTTPS///host/ form);
	# otherwise report the real hosts and keep the exit code.
	last="$(grep -n 'Fetched [0-9]' "${log}" | tail -n 1 | cut -d: -f1)"
	pending="$(tail -n "+$((${last:-0} + 1))" "${log}" | sed -nE 's/^(.*[[:space:]])?(Get|Ign|Err):[0-9]+ ([^ ]+).*/\3/p')"
	if [ -n "${pending}" ]; then
		# an unreadable pin never claims the snapshot (nothing matches the empty pattern)
		snap_re="^$"
		if [[ ${pin} =~ ^[0-9]{8}T[0-9]{6}Z$ ]]; then
			snap_re="^[a-z]+://(HTTPS///)?snapshot\\.ubuntu\\.com(:[0-9]+)?/([^ ]*/)?${pin}(/|\$)"
		fi
		if ! grep -qvE "${snap_re}" <<<"${pending}"; then
			echo "apt-snapshot-guard: snapshot.ubuntu.com ${pin} unavailable (too slow: apt still downloading after the ${deadline}s deadline); retry later" >&2
			exit 1
		fi
		hosts="$(sed -E 's#^[a-z]+://(HTTPS///)?##; s#[:/].*##' <<<"${pending}" | sort -u | paste -sd, - | sed 's/,/, /g')"
		if [[ ${hosts} == *snapshot.ubuntu.com* ]]; then
			verdict="cannot tell which host stalled"
		else
			verdict="not a snapshot failure"
		fi
		echo "apt-snapshot-guard: apt deadline exceeded (${hosts}) after the ${deadline}s deadline; ${verdict}" >&2
	else
		echo "apt-snapshot-guard: command exceeded the ${deadline}s deadline while apt was not downloading; not a snapshot failure" >&2
	fi
fi
exit "${rc}"
