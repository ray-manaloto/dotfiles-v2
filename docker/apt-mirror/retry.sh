# shellcheck shell=bash
# Bounded resume for the capture's snapshot downloads (G26, D87); sourced by capture.sh.
#
# capture_retry <label> <command...> runs the command, streaming its output. When it fails and the
# output shows a transient download error (HTTP 5xx, timeouts, connection failures), it waits and runs
# the command again. apt keeps every finished .deb (APT::Keep-Downloaded-Packages), so a later attempt
# downloads only what is still missing: the capture resumes instead of starting over. Any other failure,
# or the last attempt's, is returned unchanged.
# CAPTURE_RETRY_DELAYS: seconds to wait before each retry, space separated (default "120 300 600",
# that is 4 attempts).
capture_retry() {
	local label="$1"
	shift
	local -a delays
	read -r -a delays <<<"${CAPTURE_RETRY_DELAYS-120 300 600}"
	local attempt=1 rc errexit=0 log
	[[ $- == *e* ]] && errexit=1
	log="$(mktemp)"
	while :; do
		set +e
		"$@" 2>&1 | tee "${log}"
		rc=${PIPESTATUS[0]}
		[[ ${errexit} -eq 1 ]] && set -e
		if [[ ${rc} -eq 0 ]]; then
			rm -f "${log}"
			return 0
		fi
		if ((attempt > ${#delays[@]})) || ! capture_transient "${log}"; then
			rm -f "${log}"
			return "${rc}"
		fi
		echo "capture: ${label}: transient download failure (attempt ${attempt}, exit ${rc}); resuming in ${delays[attempt - 1]}s" >&2
		sleep "${delays[attempt - 1]}"
		attempt=$((attempt + 1))
	done
}

# capture_transient <log>: true when the log shows a download error worth retrying. HTTP 5xx only in
# apt's own error shapes ("E: Failed to fetch <url>  503  Service Unavailable" and the indented
# status line under "Err:N <url>"), so size lines such as "Need to get 512 MB" never count.
capture_transient() {
	grep -Eq 'Failed to fetch .*[[:space:]]5[0-9]{2}[[:space:]]+[A-Z]|^[[:space:]]+5[0-9]{2}[[:space:]]+[A-Z][a-z]|Temporary failure resolving|Could not connect|Connection (timed out|failed|reset)|Operation too slow|Undetermined Error' "$1"
}
