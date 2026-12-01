#!/usr/bin/env bash
# shellcheck disable=SC2329
set -uo pipefail

usage() {
	cat <<'EOF'
usage: watch-run.sh --run-id ID [options]

Options:
--repo [HOST/]OWNER/REPO  Select a repository explicitly.
--interval SECONDS        Refresh interval passed to gh (default: 30).
--mode MODE               auto (default), events, or poll; auto uses event streams for open-PR runs.
--probe-every SECONDS     Poll mode only: check transitions silently unless changed (default: 60).
--progress-every SECONDS  Emit detailed progress snapshots (default: 300).
--no-progress             Disable transition probes and detailed snapshots.
--tail-lines COUNT        Latest job-log lines per snapshot (default: 20).
--native-tail-lines COUNT Bounded final native watcher lines (default: 20).
--max-line-chars COUNT    Maximum characters per emitted log line (default: 300).
--compact                 Show relevant and failed steps (default).
--all-steps               Show all steps.
--exit-status             Return nonzero when the run fails (default).
--no-exit-status          Do not propagate workflow failure.
--show-failed-logs        Retrieve failed logs once after a failed watch.
-h, --help                Show this help.
EOF
}

run_id=""
repository=""
interval="30"
probe_every="60"
progress_every="300"
tail_lines="20"
native_tail_lines="20"
max_line_chars="300"
compact="true"
exit_status="true"
show_failed_logs="false"
mode="auto"

while (($# > 0)); do
	case "$1" in
	--run-id)
		(($# >= 2)) || {
			echo "error: --run-id requires a value" >&2
			exit 64
		}
		run_id="$2"
		shift 2
		;;
	--repo)
		(($# >= 2)) || {
			echo "error: --repo requires a value" >&2
			exit 64
		}
		repository="$2"
		shift 2
		;;
	--interval)
		(($# >= 2)) || {
			echo "error: --interval requires a value" >&2
			exit 64
		}
		interval="$2"
		shift 2
		;;
	--progress-every)
		(($# >= 2)) || {
			echo "error: --progress-every requires a value" >&2
			exit 64
		}
		progress_every="$2"
		shift 2
		;;
	--mode)
		(($# >= 2)) || {
			echo "error: --mode requires a value" >&2
			exit 64
		}
		mode="$2"
		shift 2
		;;
	--probe-every)
		(($# >= 2)) || {
			echo "error: --probe-every requires a value" >&2
			exit 64
		}
		probe_every="$2"
		shift 2
		;;
	--no-progress)
		progress_every="0"
		shift
		;;
	--tail-lines)
		(($# >= 2)) || {
			echo "error: --tail-lines requires a value" >&2
			exit 64
		}
		tail_lines="$2"
		shift 2
		;;
	--native-tail-lines)
		(($# >= 2)) || {
			echo "error: --native-tail-lines requires a value" >&2
			exit 64
		}
		native_tail_lines="$2"
		shift 2
		;;
	--max-line-chars)
		(($# >= 2)) || {
			echo "error: --max-line-chars requires a value" >&2
			exit 64
		}
		max_line_chars="$2"
		shift 2
		;;
	--compact)
		compact="true"
		shift
		;;
	--all-steps)
		compact="false"
		shift
		;;
	--exit-status)
		exit_status="true"
		shift
		;;
	--no-exit-status)
		exit_status="false"
		shift
		;;
	--show-failed-logs)
		show_failed_logs="true"
		shift
		;;
	-h | --help)
		usage
		exit 0
		;;
	*)
		echo "error: unknown argument: $1" >&2
		usage >&2
		exit 64
		;;
	esac
done

[[ ${run_id} =~ ^[0-9]+$ ]] || {
	echo "error: --run-id must be a numeric GitHub Actions run ID" >&2
	exit 64
}
[[ ${mode} =~ ^(auto|events|poll)$ ]] || {
	echo "error: --mode must be auto, events, or poll" >&2
	exit 64
}
[[ ${interval} =~ ^[1-9][0-9]*$ ]] || {
	echo "error: --interval must be a positive integer" >&2
	exit 64
}
[[ ${progress_every} =~ ^(0|[1-9][0-9]*)$ ]] || {
	echo "error: --progress-every must be zero or a positive integer" >&2
	exit 64
}
[[ ${probe_every} =~ ^[1-9][0-9]*$ ]] || {
	echo "error: --probe-every must be a positive integer" >&2
	exit 64
}
if [[ ${probe_every} -lt 15 ]]; then
	echo "error: --probe-every must be at least 15 seconds" >&2
	exit 64
fi
if [[ ${progress_every} -gt 0 && ${progress_every} -lt 60 ]]; then
	echo "error: --progress-every must be at least 60 seconds, or use --no-progress" >&2
	exit 64
fi
[[ ${tail_lines} =~ ^(0|[1-9][0-9]*)$ ]] || {
	echo "error: --tail-lines must be a non-negative integer" >&2
	exit 64
}
[[ ${native_tail_lines} =~ ^(0|[1-9][0-9]*)$ ]] || {
	echo "error: --native-tail-lines must be a non-negative integer" >&2
	exit 64
}
[[ ${max_line_chars} =~ ^(0|[1-9][0-9]*)$ ]] || {
	echo "error: --max-line-chars must be a non-negative integer" >&2
	exit 64
}
if [[ ${show_failed_logs} == "true" && ${exit_status} != "true" ]]; then
	echo "error: --show-failed-logs requires --exit-status" >&2
	exit 64
fi
command -v gh >/dev/null || {
	echo "error: gh is not installed or not on PATH" >&2
	exit 69
}

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
progress_script="${script_dir}/run-progress.py"
tail_script="${script_dir}/bounded-tail.py"
find_pr_script="${script_dir}/find-pr.py"
# Repo convention: isolated, no bytecode. The scripts are stdlib-only.
py=(python3 -I -B)

watch_args=(run watch "${run_id}" --interval "${interval}")
[[ ${compact} == "true" ]] && watch_args+=(--compact)
[[ ${exit_status} == "true" ]] && watch_args+=(--exit-status)
[[ -n ${repository} ]] && watch_args+=(--repo "${repository}")

progress_args=(
	--run-id "${run_id}"
	--tail-lines "${tail_lines}"
	--max-line-chars "${max_line_chars}"
)
[[ -n ${repository} ]] && progress_args+=(--repo "${repository}")

progress_pid=""
work_dir=""
kill_tree() {
	local child
	# Stop the parent first so it cannot spawn replacements while its children are killed.
	kill -STOP "$1" 2>/dev/null || true
	for child in $(pgrep -P "$1" 2>/dev/null); do
		kill_tree "${child}"
	done
	kill "$1" 2>/dev/null || true
	kill -CONT "$1" 2>/dev/null || true
}
stop_progress() {
	if [[ -n ${progress_pid} ]]; then
		# A second signal must not land between kill_tree's STOP and CONT.
		trap '' INT TERM HUP
		# The whole tree: the gh event listen stream sits below the loop subshell.
		kill_tree "${progress_pid}"
		wait "${progress_pid}" 2>/dev/null || true
		trap 'handle_signal 130' INT
		trap 'handle_signal 143' TERM
		trap 'handle_signal 129' HUP
	fi
}
cleanup() {
	stop_progress
	if [[ -n ${work_dir} ]]; then
		rm -f "${work_dir}/watch" "${work_dir}/state" "${work_dir}/failed" "${work_dir}/pr"
		rm -f "${work_dir}/state.tmp"
		rmdir "${work_dir}"
	fi
}
handle_signal() {
	local status="$1"
	trap - INT TERM
	exit "${status}"
}
trap cleanup EXIT
trap 'handle_signal 130' INT
trap 'handle_signal 143' TERM
trap 'handle_signal 129' HUP
work_dir="$(mktemp -d "${TMPDIR:-/tmp}/gh-watch-run.XXXXXX")" || {
	echo "error: local setup failed: could not create watcher temporary directory" >&2
	exit 73
}
watch_output="${work_dir}/watch"
progress_state="${work_dir}/state"
failed_output="${work_dir}/failed"

snapshot() {
	"${py[@]}" "${progress_script}" "${progress_args[@]}" --active-only \
		--state-file "${progress_state}" "$@" || true
}

# Transition probes for poll mode, and the fallback when an event stream ends.
poll_loop() {
	local next_beat=$((SECONDS + progress_every)) remaining
	while true; do
		remaining=$((next_beat - SECONDS))
		((remaining > probe_every)) && remaining=${probe_every}
		((remaining > 0)) && sleep "${remaining}"
		if ((SECONDS >= next_beat)); then
			snapshot
			next_beat=$((SECONDS + progress_every))
		else
			snapshot --changed-only
		fi
	done
}

# Event mode: an event only says "something changed". Re-read the authoritative run and job
# state after it; run-progress.py --changed-only prints nothing when the state is unchanged,
# so repeated or irrelevant events stay silent. GitHub may deliver an event more than once,
# so also skip an event id already handled. Event streams carry no step events, so the
# heartbeat timer still prints step-level detail every progress_every seconds.
event_loop() {
	local next_beat=$((SECONDS + progress_every)) remaining id type seen=" " status
	# Events are not replayed, so a change between the first snapshot and the stream attaching
	# is lost. A second, silent-unless-changed snapshot after the stream settles closes that gap.
	local settle_at
	{
		snapshot
		settle_at=$((SECONDS + 5))
		while true; do
			remaining=$((next_beat - SECONDS))
			if ((remaining <= 0)); then
				snapshot
				next_beat=$((SECONDS + progress_every))
				continue
			fi
			if ((settle_at > 0)); then
				if ((SECONDS >= settle_at)); then
					settle_at=0
					snapshot --changed-only
					continue
				fi
				((settle_at - SECONDS < remaining)) && remaining=$((settle_at - SECONDS))
			fi
			if IFS=$'\t' read -r -t "${remaining}" id type <&3; then
				[[ ${seen} == *" ${id} "* ]] && continue
				if ((${#seen} > 4000)); then
					# Cut at an id boundary, never mid-id.
					seen="${seen: -2000}"
					seen=" ${seen#* }"
				fi
				seen="${seen}${id} "
				echo "event ${type#com.github.pull_request.}"
				snapshot --changed-only
				continue
			else
				status=$?
			fi
			((status > 128)) && continue
			echo "event stream ended; polling for transitions every ${probe_every}s"
			break
		done
	} 3< <("${listen_args[@]}")
	poll_loop
}

# Choose how transitions are detected. Native `gh run watch` stays the completion authority.
listen_args=()
mode_chosen="polling"
mode_reason=""
if [[ ${progress_every} -eq 0 ]]; then
	mode_chosen="native only"
	mode_reason="--no-progress"
elif [[ ${mode} == "poll" ]]; then
	mode_reason="--mode poll"
elif ! gh event listen --help >/dev/null 2>&1; then
	mode_reason="gh event listen is not available in this gh"
else
	find_pr_args=(--run-id "${run_id}")
	[[ -n ${repository} ]] && find_pr_args+=(--repo "${repository}")
	find_pr_reason="${work_dir}/pr"
	pr_url="$("${py[@]}" "${find_pr_script}" "${find_pr_args[@]}" 2>"${find_pr_reason}" || true)"
	mode_reason="$(head -n 1 "${find_pr_reason}")"
	rm -f "${find_pr_reason}"
	if [[ ${pr_url} =~ ^https://github\.com/[^/]+/[^/]+/pull/[0-9]+$ ]]; then
		mode_chosen="events"
		mode_reason="${mode_reason}; listening on ${pr_url}"
		listen_args=(
			gh event listen --resource "${pr_url}"
			--event "com.github.pull_request.check_suite.status.changed.v1,com.github.pull_request.head.changed.v1"
			--follow --jq '[.id,.type]|@tsv'
		)
	fi
fi
if [[ ${mode} == "events" && ${mode_chosen} != "events" ]]; then
	echo "error: --mode events is not possible: ${mode_reason}" >&2
	exit 69
fi
echo "watch mode: ${mode_chosen} (${mode_reason})"

if [[ ${progress_every} -gt 0 ]]; then
	if [[ ${mode_chosen} == "events" ]]; then
		event_loop &
	else
		(
			snapshot
			poll_loop
		) &
	fi
	progress_pid=$!
fi

echo "native gh watcher attached to run ${run_id}; redraw output is captured and bounded"
gh "${watch_args[@]}" >"${watch_output}" 2>&1
watch_status=$?
stop_progress
progress_pid=""

if [[ ${progress_every} -gt 0 ]]; then
	"${py[@]}" "${progress_script}" "${progress_args[@]}" --state-file "${progress_state}" || true
fi

if [[ ${native_tail_lines} -gt 0 ]]; then
	"${py[@]}" "${tail_script}" \
		--file "${watch_output}" \
		--lines "${native_tail_lines}" \
		--max-line-chars "${max_line_chars}" \
		--label "bounded native watcher tail"
fi

if [[ ${watch_status} -ne 0 && ${show_failed_logs} == "true" ]]; then
	view_args=(run view "${run_id}" --log-failed)
	[[ -n ${repository} ]] && view_args+=(--repo "${repository}")
	gh "${view_args[@]}" >"${failed_output}" 2>&1 || true
	"${py[@]}" "${tail_script}" \
		--file "${failed_output}" \
		--lines "${tail_lines}" \
		--max-line-chars "${max_line_chars}" \
		--label "bounded failed-log tail"
fi

exit "${watch_status}"
