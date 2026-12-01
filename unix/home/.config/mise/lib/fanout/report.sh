# shellcheck shell=bash disable=SC2034 # FANOUT_RC is read by the sourcing task
# Used by tasks/container/sync (container:up still has its own fan-out; adopting this is the follow-up). Native `mise run ... :::` fan-out plus a report-file adapter.
# Sourced, not executed. Needs jq. Public contract kept by callers: both leaves always run, output is
# grouped per leaf (keep-order), an unreadable report fails closed, per-target rc is exact.

# fanout_run <root> <report> <jobs> <mise run args...>: run the `:::` chain, store mise's own rc in
# FANOUT_RC. Signals reach mise through the process group; this shell stays alive to summarize.
fanout_run() {
	local root="$1" report="$2" jobs="$3"
	shift 3
	FANOUT_RC=0
	trap ':' INT TERM
	mise -C "${root}" run -j "${jobs}" --continue-on-error --output keep-order \
		--report-file "${report}" "$@" || FANOUT_RC=$?
}

# fanout_report_ok <report>: succeeds only for a non-empty v1 report with a tasks array.
fanout_report_ok() {
	[[ -s $1 ]] && jq -e '.version == 1 and (.tasks | type == "array")' "$1" >/dev/null 2>&1
}

# fanout_report_rc <report> <task> <target>: print the leaf's exit code (0 only when it passed).
# Anything other than exactly one passed/failed record (missing, skipped, cancelled, duplicated)
# prints 1 and explains on stderr.
fanout_report_rc() {
	local report="$1" task="$2" target="$3" status code sel
	# shellcheck disable=SC2016 # $n and $t are jq variables
	sel='[.tasks[] | select(.name == $n) | select((.args | index("--target")) as $i | $i != null and .args[$i + 1] == $t)]'
	status="$(jq -r --arg n "${task}" --arg t "${target}" "${sel} | if length == 1 then .[0].status else \"missing\" end" "${report}" 2>/dev/null)" || status="unparsable"
	case "${status}" in
	passed) printf '0' ;;
	failed)
		code="$(jq -r --arg n "${task}" --arg t "${target}" "${sel}[0].exit_code // 1" "${report}" 2>/dev/null)" || code=1
		[[ ${code} =~ ^[0-9]+$ && ${code} -ne 0 ]] || code=1
		printf '%s' "${code}"
		;;
	*)
		echo "${task} [${target}]: report status '${status}'" >&2
		printf '1'
		;;
	esac
}
