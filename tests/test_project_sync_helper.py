"""Single workspace helper container for `container:sync --project` (#1591).

Drives the real `tasks/container/sync` and `tasks/lib/project-workspace.sh` scripts against
a stateful fake `docker` (enforcing non-forced `rm`, container running state, volume options,
and pause state) backed by a real local git repository and bare origin.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from proc_group import run_in_group
from test_container_sync_fanout import _guest_inspect

REPO = Path(__file__).resolve().parents[1]
SYNC = REPO / "tasks/container/sync"
PROJECT_WORKSPACE_LIB = REPO / "tasks/lib/project-workspace.sh"
GUEST_ID = "1" * 64
GUEST_IMAGE = "sha256:" + "2" * 64
PROJECT_REPO = "ray-manaloto/demo"
GUEST_NAME = "proj-demo"
REPO_URL = "https://github.com/ray-manaloto/dotfiles-v2.git"

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("jq") is None,
    reason="needs git and jq",
)


def _exe(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _git(*args: str, cwd: Path) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        },
    )
    return proc.stdout.strip()


def _project_mounts(pc_home: Path) -> list[dict[str, Any]]:
    mounts: list[dict[str, Any]] = [
        {
            "Type": "volume",
            "Name": f"{GUEST_NAME}-{suffix}",
            "RW": True,
            "Destination": dst,
        }
        for suffix, dst in (
            ("board", "/home/dev/.config/board"),
            ("build", "/build"),
            ("claude", "/home/dev/.claude"),
            ("codex", "/home/dev/.codex"),
            ("opencode", "/home/dev/.local/share/opencode"),
            ("zcode", "/home/dev/.zcode"),
            ("tailscale", "/home/dev/.local/state/tailscale"),
            ("workspace", "/workspace"),
            ("project", "/project"),
            ("agy", "/home/dev/.gemini/antigravity-cli"),
        )
    ]
    mounts.append(
        {
            "Type": "bind",
            "Source": str(pc_home / ".local/state/agent-secrets" / GUEST_NAME),
            "Destination": "/run/agent-secrets",
            "RW": False,
        }
    )
    return mounts


FAKE_DOCKER = r"""#!/usr/bin/env bash
set -euo pipefail

log_call() {
	printf '%s\n' "$(printf '%s' "$*" | tr '\n' ' ')" >>"${DOCKER_LOG}"
}

ssh_is_down() {
	[[ -f "${FAKE_STATE}/ssh_down" ]]
}

trip_ssh_drop() {
	echo "error during connect: ssh exited with status 255: Connection reset by peer" >&2
	if [[ ${FAKE_SSH_STAYS_DOWN:-0} == 1 ]]; then
		: >"${FAKE_STATE}/ssh_down"
	fi
	exit 255
}

maybe_ssh_down() {
	if ssh_is_down; then
		echo "error during connect: ssh exited with status 255: Connection reset by peer" >&2
		exit 255
	fi
}

next_container_id() {
	local n=0
	if [[ -f "${FAKE_STATE}/seq" ]]; then
		n="$(cat "${FAKE_STATE}/seq")"
	fi
	n=$((n + 1))
	printf '%d' "${n}" >"${FAKE_STATE}/seq"
	printf '%064x' "${n}"
}

run_workspace_cmd() {
	local -a cmd=("$@")
	local git_idx=-1 i
	# Strip leading `git` and verify core.hooksPath=/dev/null is always set on workspace git calls.
	if [[ ${cmd[0]:-} == git ]]; then
		if [[ ${cmd[1]:-} != -c || ${cmd[2]:-} != core.hooksPath=/dev/null ]]; then
			echo "fake-docker: workspace git called without -c core.hooksPath=/dev/null: ${cmd[*]}" >&2
			exit 97
		fi
		# Check injected fault points on workspace git commands.
		case " ${cmd[*]} " in
		*" fetch "*)
			if [[ ${FAKE_DROP_SSH_AT:-} == fetch && ! -f "${FAKE_STATE}/tripped_fetch" ]]; then
				: >"${FAKE_STATE}/tripped_fetch"
				trip_ssh_drop
			fi
			;;
		*" checkout "*)
			if [[ ${FAKE_DROP_SSH_AT:-} == checkout && ! -f "${FAKE_STATE}/tripped_checkout" ]]; then
				: >"${FAKE_STATE}/tripped_checkout"
				trip_ssh_drop
			fi
			if [[ ${FAKE_DROP_SSH_AT:-} == checkout-after-write && ! -f "${FAKE_STATE}/tripped_checkout" ]]; then
				: >"${FAKE_STATE}/tripped_checkout"
				(cd "${FAKE_WS}" && "${REAL_GIT}" -c "url.file://${FAKE_ORIGIN}.insteadOf=${REPO_URL}" "${cmd[@]:1}") >/dev/null 2>&1 || true
				if [[ -n ${CURRENT_HELPER_ID:-} && ${FAKE_EXEC_DRAIN_POLLS:-0} -gt 0 ]]; then
					printf '%d\n' "${FAKE_EXEC_DRAIN_POLLS}" >"${FAKE_STATE}/containers/${CURRENT_HELPER_ID}.exec_polls"
				fi
				if [[ ${FAKE_CANCEL_SYNC:-0} == 1 ]]; then
					# run_sync starts a private process group, like lockstep_sync._step.
					kill -TERM 0
					exit 143
				fi
				trip_ssh_drop
			fi
			if [[ ${FAKE_DROP_SSH_AT:-} == checkout-dirty-lock && ! -f "${FAKE_STATE}/tripped_checkout" ]]; then
				: >"${FAKE_STATE}/tripped_checkout"
				# Simulate a checkout interrupted after modifying the worktree and holding index.lock.
				(cd "${FAKE_WS}" && "${REAL_GIT}" -c "url.file://${FAKE_ORIGIN}.insteadOf=${REPO_URL}" "${cmd[@]:1}") >/dev/null 2>&1 || true
				: >"${FAKE_WS}/.git/index.lock"
				printf 'partial-interrupted-write\n' >"${FAKE_WS}/partial-file"
				trip_ssh_drop
			fi
			if [[ ${FAKE_KILL_HELPER_AT:-} == during-checkout && ! -f "${FAKE_STATE}/killed_checkout" ]]; then
				: >"${FAKE_STATE}/killed_checkout"
				if [[ -n ${CURRENT_HELPER_ID:-} && -f "${FAKE_STATE}/containers/${CURRENT_HELPER_ID}" ]]; then
					printf 'stopped\n' >"${FAKE_STATE}/containers/${CURRENT_HELPER_ID}"
				fi
				echo "Error response from daemon: container ${CURRENT_HELPER_ID:-unknown} is not running" >&2
				exit 137
			fi
			if [[ ${FAKE_KILL_HELPER_AT:-} == during-checkout-with-lock && ! -f "${FAKE_STATE}/killed_checkout" ]]; then
				: >"${FAKE_STATE}/killed_checkout"
				: >"${FAKE_WS}/.git/index.lock"
				if [[ -n ${CURRENT_HELPER_ID:-} && -f "${FAKE_STATE}/containers/${CURRENT_HELPER_ID}" ]]; then
					printf 'stopped\n' >"${FAKE_STATE}/containers/${CURRENT_HELPER_ID}"
					if [[ ${FAKE_HELPER_GONE:-0} == 1 ]]; then
						rm -f "${FAKE_STATE}/containers/${CURRENT_HELPER_ID}"
					fi
				fi
				echo "Error response from daemon: container ${CURRENT_HELPER_ID:-unknown} is not running" >&2
				exit 137
			fi
			if [[ ${FAKE_FAIL_CHECKOUT:-0} == 1 && ! -f "${FAKE_STATE}/failed_checkout" ]]; then
				: >"${FAKE_STATE}/failed_checkout"
				echo "error: Your local changes would be overwritten by checkout" >&2
				exit 1
			fi
			;;
		*" update-ref -d "*)
			if [[ ${FAKE_DROP_SSH_AT:-} == update-ref-d && ! -f "${FAKE_STATE}/tripped_update_ref" ]]; then
				: >"${FAKE_STATE}/tripped_update_ref"
				trip_ssh_drop
			fi
			;;
		esac
		if [[ " ${cmd[*]} " == *" rev-parse --show-toplevel "* ]]; then
			local real_top
			real_top="$(cd "${FAKE_WS}" && "${REAL_GIT}" -c core.hooksPath=/dev/null rev-parse --show-toplevel)" || exit $?
			[[ ${real_top} == "${FAKE_WS}" ]] || exit 1
			printf '/workspace\n'
			return 0
		fi
		local rc=0
		(
			cd "${FAKE_WS}"
			GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 \
				"${REAL_GIT}" -c "url.file://${FAKE_ORIGIN}.insteadOf=${REPO_URL}" "${cmd[@]:1}"
		) || rc=$?
		if [[ " ${cmd[*]} " == *" fetch "* && ${FAKE_KILL_HELPER_AT:-} == before-pause && ! -f "${FAKE_STATE}/killed_before_pause" ]]; then
			: >"${FAKE_STATE}/killed_before_pause"
			if [[ -n ${CURRENT_HELPER_ID:-} && -f "${FAKE_STATE}/containers/${CURRENT_HELPER_ID}" ]]; then
				printf 'stopped\n' >"${FAKE_STATE}/containers/${CURRENT_HELPER_ID}"
			fi
		fi
		return "${rc}"
	fi
	if [[ ${cmd[0]:-} == /bin/bash && ${cmd[1]:-} == -euo && ${cmd[2]:-} == pipefail && ${cmd[3]:-} == -c ]]; then
		local body="${cmd[4]}"
		# Rewrite /workspace references for real local execution, keeping `top == /workspace` accurate via fake git wrapper.
		body="${body//\/workspace/${FAKE_WS}}"
		# If the script checks [[ ${top} == /workspace ]], our rewrite changed both; restore via fake git bin on PATH.
		local rc=0
		(
			cd "${FAKE_WS}"
			PATH="${FAKE_GIT_BIN}:${PATH}" GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 \
				/bin/bash -euo pipefail -c "${body}" "${cmd[@]:5}"
		) || rc=$?
		return "${rc}"
	fi
	echo "fake-docker: unexpected workspace command: ${cmd[*]}" >&2
	exit 96
}

log_call "$@"
maybe_ssh_down
if [[ -n ${FAKE_READ:-} && "$*" == *"${FAKE_READ}"* ]]; then
	printf 'read\n' >>"${FAKE_STATE}/attempts"
	if [[ ! -e "${FAKE_STATE}/read_failed" || ${FAKE_REPEAT:-0} == 1 ]]; then
		: >"${FAKE_STATE}/read_failed"
		echo "${FAKE_RESPONSE:-discard this partial output}"
		echo "${FAKE_ERROR:-kex_exchange_identification: read: Connection reset by peer}" >&2
		exit "${FAKE_RC:-255}"
	fi
fi
if [[ ${FAKE_SLOW_DOCKER:-0} == 1 ]]; then
	[[ ${FAKE_IGNORE_TERM:-0} != 1 ]] || trap '' TERM
	exec sleep 10
fi

sub="${1:-}"
shift || true

case "${sub}" in
info)
	printf 'fixture-daemon\n'
	exit 0
	;;
image)
	if [[ ${1:-} == inspect ]]; then
		printf '%s\n' "${GUEST_IMAGE}"
		exit 0
	fi
	exit 99
	;;
volume)
	if [[ ${1:-} == inspect ]]; then
		printf 'local|default|%s\n' "${PROJECT_REPO}"
		exit 0
	fi
	exit 99
	;;
container)
	if [[ ${1:-} == inspect ]]; then
		fmt=""
		target=""
		shift
		while (($#)); do
			case "$1" in
			--format)
				fmt="$2"
				shift 2
				;;
			*)
				target="$1"
				shift
				;;
			esac
		done
		if [[ ${target} == "${GUEST_NAME}" || ${target} == "${GUEST_ID}" ]]; then
			case "${fmt}" in
			'{{.Id}}|{{.Image}}|{{.State.Status}}')
				printf '%s|%s|running\n' "${GUEST_ID}" "${GUEST_IMAGE}"
				;;
			'{{index .Config.Labels "io.dotfiles-v2.project"}}')
				printf '%s\n' "${PROJECT_REPO}"
				;;
			'{{json .Mounts}}')
				cat "${FAKE_STATE}/mounts.json"
				;;
			'{{json .Config.Labels}}')
				printf '{}\n'
				;;
			'{{.State.Paused}}')
				cat "${FAKE_STATE}/guest_paused"
				;;
			'{"HostConfig":'*)
				cat "${FAKE_STATE}/runtime.json"
				;;
			*)
				echo "fake-docker: unexpected guest inspect format: ${fmt}" >&2
				exit 95
				;;
			esac
			exit 0
		fi
		if [[ ${FAKE_INSPECT_WARNING:-0} == 1 ]]; then
			echo "WARNING: fixture CLI configuration" >&2
		fi
		if [[ ! -f "${FAKE_STATE}/containers/${target}" && ! -f "${FAKE_STATE}/names/${target}" ]]; then
			# On pc, formatted inspect prints a newline even for a missing ID.
			printf '%s\n' "${FAKE_MISSING_STDOUT:-}"
			echo "Error response from daemon: No such container: ${target}" >&2
			exit 1
		fi
		if [[ ${fmt} == '{{.State.Status}}|{{.State.StartedAt}}|{{.Id}}' ]]; then
			cid="$(cat "${FAKE_STATE}/names/${target}")"
			printf '%s|%s\n' "${FAKE_START_STATE}" "${cid}"
			if [[ ${FAKE_LATE_START:-0} == 1 ]]; then
				printf 'running\n' >"${FAKE_STATE}/containers/${cid}"
			fi
			exit "${FAKE_INSPECT_RC:-0}"
		fi
		# Helper running + active exec count inspect.
		if [[ ${fmt} == '{{.State.Running}}|{{len .ExecIDs}}' ]]; then
			if [[ -n ${FAKE_INSPECT_ERROR:-} ]]; then
				echo "${FAKE_INSPECT_ERROR}" >&2
				exit 1
			fi
			cstate="$(cat "${FAKE_STATE}/containers/${target}")"
			crunning=false
			[[ ${cstate} == running ]] && crunning=true
			exec_count=0
			if [[ ${crunning} == true && -f "${FAKE_STATE}/containers/${target}.exec_polls" ]]; then
				rem="$(cat "${FAKE_STATE}/containers/${target}.exec_polls")"
				if ((rem > 0)); then
					exec_count=1
					printf '%d\n' "$((rem - 1))" >"${FAKE_STATE}/containers/${target}.exec_polls"
				fi
			fi
			printf '%s|%s\n' "${crunning}" "${exec_count}"
			exit 0
		fi
		# Pending helper lookup by name or confirmation by immutable ID.
		if [[ ${fmt} == '{{.Id}}' ]]; then
			if [[ -f "${FAKE_STATE}/containers/${target}" ]]; then
				printf '%s\n' "${target}"
				exit 0
			fi
			cat "${FAKE_STATE}/names/${target}"
			exit 0
		fi
		echo "fake-docker: unexpected helper inspect format: ${fmt}" >&2
		exit 95
	fi
	exit 99
	;;
pause)
	printf 'true\n' >"${FAKE_STATE}/guest_paused"
	printf '%s\n' "$*"
	exit 0
	;;
unpause)
	if [[ ${FAKE_DROP_SSH_AT:-} == unpause && ! -f "${FAKE_STATE}/tripped_unpause" ]]; then
		: >"${FAKE_STATE}/tripped_unpause"
		trip_ssh_drop
	fi
	printf 'false\n' >"${FAKE_STATE}/guest_paused"
	printf '%s\n' "$*"
	exit 0
	;;
run)
	detached=false
	rm_flag=false
	cname=""
	mount_arg=""
	image=""
	privileged=false
	has_init=false
	ipc_mode=""
	while (($#)); do
		case "$1" in
		-d|--detach) detached=true; shift ;;
		--rm) rm_flag=true; shift ;;
		--init) has_init=true; shift ;;
		--privileged) privileged=true; shift ;;
		--ipc) ipc_mode="$2"; shift 2 ;;
		--name) cname="$2"; shift 2 ;;
		--mount) mount_arg="$2"; shift 2 ;;
		-e|-w|-u) shift 2 ;;
		--) shift; break ;;
		-*) shift ;;
		*) image="$1"; shift; break ;;
		esac
	done
	if [[ ${privileged} == true ]]; then
		echo "fake-docker: helper must not run --privileged" >&2
		exit 94
	fi
	if [[ ${FAKE_MISSING_VOLUME:-0} == 1 ]]; then
		echo "docker: Error response from daemon: invalid option: dotfiles-v2.require-existing" >&2
		exit 125
	fi
	if [[ ${mount_arg} != *"dotfiles-v2.require-existing=true"* ]]; then
		echo "fake-docker: missing require-existing mount option: ${mount_arg}" >&2
		exit 93
	fi
	paused_now="$(cat "${FAKE_STATE}/guest_paused")"
	flat_cmd="$(printf '%s' "$*" | tr '\n' ' ')"
	printf 'run detached=%s rm=%s paused=%s name=%s init=%s ipc=%s mount=%s image=%s cmd=%s\n' \
		"${detached}" "${rm_flag}" "${paused_now}" "${cname:-<auto>}" "${has_init}" "${ipc_mode}" "${mount_arg}" "${image}" "${flat_cmd}" \
		>>"${CONTAINERS_LOG}"
	if [[ ${detached} == true ]]; then
		cid="$(next_container_id)"
		printf 'running\n' >"${FAKE_STATE}/containers/${cid}"
		if [[ -n ${cname} ]]; then
			printf '%s\n' "${cid}" >"${FAKE_STATE}/names/${cname}"
			printf '%s\n' "${cname}" >"${FAKE_STATE}/containers/${cid}.name"
		fi
		if [[ -n ${FAKE_START_STATE:-} && ${paused_now} == "${FAKE_START_PAUSED:-false}" ]]; then
			printf '%s\n' "${FAKE_START_STATE%%|*}" >"${FAKE_STATE}/containers/${cid}"
			exit "${FAKE_START_RC:-124}"
		fi
		if [[ ${FAKE_DROP_SSH_AT:-} == helper-start-after-create && ! -f "${FAKE_STATE}/tripped_start" ]]; then
			: >"${FAKE_STATE}/tripped_start"
			trip_ssh_drop
		fi
		printf '%s\n' "${cid}"
		exit 0
	fi
	run_workspace_cmd "$@"
	exit $?
	;;
create)
	cname=""
	mount_arg=""
	while (($#)); do
		case "$1" in
		--init) shift ;;
		--ipc|--name|--mount|-e|-w|-u)
			[[ $1 == --mount ]] && mount_arg="$2"
			[[ $1 == --name ]] && cname="$2"
			shift 2
			;;
		-*) shift ;;
		*) shift; break ;;
		esac
	done
	paused_now="$(cat "${FAKE_STATE}/guest_paused")"
	flat_cmd="$(printf '%s' "$*" | tr '\n' ' ')"
	printf 'create paused=%s name=%s mount=%s cmd=%s\n' "${paused_now}" "${cname:-<auto>}" "${mount_arg}" "${flat_cmd}" >>"${CONTAINERS_LOG}"
	cid="$(next_container_id)"
	printf 'created\n' >"${FAKE_STATE}/containers/${cid}"
	printf '%q ' "$@" >"${FAKE_STATE}/containers/${cid}.cmd"
	printf '%s\n' "${cid}"
	exit 0
	;;
start)
	cid="$1"
	[[ -f "${FAKE_STATE}/containers/${cid}" ]] || { echo "Error: No such container: ${cid}" >&2; exit 1; }
	printf 'running\n' >"${FAKE_STATE}/containers/${cid}"
	rc=0
	# shellcheck disable=SC1090
	eval "cmd=( $(cat "${FAKE_STATE}/containers/${cid}.cmd") )"
	CURRENT_HELPER_ID="${cid}" run_workspace_cmd "${cmd[@]}" >"${FAKE_STATE}/containers/${cid}.log" 2>&1 || rc=$?
	printf '%d\n' "${rc}" >"${FAKE_STATE}/containers/${cid}.rc"
	printf 'stopped\n' >"${FAKE_STATE}/containers/${cid}"
	printf '%s\n' "${cid}"
	exit 0
	;;
wait)
	cid="$1"
	cat "${FAKE_STATE}/containers/${cid}.rc"
	exit 0
	;;
logs)
	cid="$1"
	cat "${FAKE_STATE}/containers/${cid}.log"
	exit 0
	;;
exec)
	exec_workdir=""
	exec_stdin=false
	while (($#)); do
		case "$1" in
		-i|-it) exec_stdin=true; shift ;;
		-t) shift ;;
		-w|-u|-e)
			[[ $1 == -w ]] && exec_workdir="$2"
			shift 2
			;;
		*) break ;;
		esac
	done
	target="$1"
	shift
	if [[ ${target} == "${GUEST_ID}" ]]; then
		if [[ "$(cat "${FAKE_STATE}/guest_paused")" == true ]]; then
			echo "Error response from daemon: Container ${GUEST_ID} is paused, unpause the container before exec" >&2
			exit 1
		fi
		# Guest-side checks and bootstrap stubs.
		if [[ $1 == git && $2 == config && $3 == --get && $4 == remote.origin.url ]]; then
			printf '%s\n' "${REPO_URL}"
			exit 0
		fi
		if [[ ${exec_workdir} == /project ]]; then
			exit 0
		fi
		# bootstrap_phase2 (preflight reads stdin; main phase succeeds; idle probe prints idle)
		case "$*" in
		mktemp*)
			permit="$(mktemp "${FAKE_STATE}/${2##*/}")"
			printf '/tmp/%s\n' "${permit##*/}"
			exit 0
			;;
		unlink*)
			permit="${!#}"
			if [[ ${FAKE_DISPATCH:-} == reclaim-failed ]]; then trip_ssh_drop; fi
			unlink "${FAKE_STATE}/${permit##*/}"
			exit 0
			;;
		*"/tmp/.dotfiles-v2-sync-bootstrap.pid"*"echo idle"*)
			[[ ${FAKE_DISPATCH:-} != after && ${FAKE_DISPATCH:-} != reclaim-failed ]] || exit 3
			printf 'idle\n'
			exit 0
			;;
		*"mise_floor_guard"*)
			if [[ ${exec_stdin} == true ]]; then
				cat >/dev/null || true
				printf 'exec\n' >>"${FAKE_STATE}/dispatches"
				if [[ ${FAKE_DISPATCH:-} == always || ${FAKE_DISPATCH:-} == reclaim-failed || ( ${FAKE_DISPATCH:-} == before && ! -e ${FAKE_STATE}/dropped ) ]]; then
					: >"${FAKE_STATE}/dropped"
					trip_ssh_drop
				fi
				permit="${!#}"
				[[ ${permit} != /tmp/* ]] || unlink "${FAKE_STATE}/${permit##*/}"
				[[ ${FAKE_DISPATCH:-} != after ]] || trip_ssh_drop
			fi
			if [[ ${FAKE_FLOOR_FAIL:-0} == 1 ]]; then
				echo "guest mise 2026.1.0 < 2099.1.0" >&2
				exit 5
			fi
			exit 0
			;;
		*)
			exit 0
			;;
		esac
	fi
	# Helper container exec.
	if [[ ! -f "${FAKE_STATE}/containers/${target}" ]]; then
		echo "Error: No such container: ${target}" >&2
		exit 1
	fi
	state="$(cat "${FAKE_STATE}/containers/${target}")"
	if [[ ${state} != running ]]; then
		echo "Error response from daemon: container ${target} is not running" >&2
		exit 1
	fi
	if [[ -n ${FAKE_PAUSED_READ:-} && "$*" == *"${FAKE_PAUSED_READ}"* && $(<"${FAKE_STATE}/guest_paused") == true ]]; then
		printf '%d\n' "${FAKE_EXEC_DRAIN_POLLS:-0}" >"${FAKE_STATE}/containers/${target}.exec_polls"
		trip_ssh_drop
	fi
	CURRENT_HELPER_ID="${target}" run_workspace_cmd "$@"
	exit $?
	;;
stop)
	while (($#)); do
		case "$1" in
		-t|--time|--timeout) shift 2 ;;
		*) break ;;
		esac
	done
	cid="$1"
	if [[ ${FAKE_DROP_SSH_AT:-} == stop && ! -f "${FAKE_STATE}/tripped_stop" ]]; then
		: >"${FAKE_STATE}/tripped_stop"
		trip_ssh_drop
	fi
	if [[ ! -f "${FAKE_STATE}/containers/${cid}" ]]; then
		echo "Error: No such container: ${cid}" >&2
		exit 1
	fi
	if [[ ${FAKE_STOP_FAILS:-0} == 1 ]]; then
		echo "Error response from daemon: cannot stop container ${cid}" >&2
		exit 1
	fi
	printf 'stopped\n' >"${FAKE_STATE}/containers/${cid}"
	# The helper has exited, but the stop client may time out awaiting its reply.
	[[ ${FAKE_STOP_RC:-0} == 0 ]] || exit "${FAKE_STOP_RC}"
	printf '%s\n' "${cid}"
	exit 0
	;;
rm)
	forced=false
	while (($#)); do
		case "$1" in
		-f|--force) forced=true; : >"${FAKE_STATE}/force_rm_used"; shift ;;
		*) break ;;
		esac
	done
	cid="$1"
	if [[ ${FAKE_DROP_SSH_AT:-} == rm && ! -f "${FAKE_STATE}/tripped_rm" ]]; then
		: >"${FAKE_STATE}/tripped_rm"
		trip_ssh_drop
	fi
	if [[ ${FAKE_RM_FAILS:-0} == 1 ]]; then
		echo "Error response from daemon: cannot remove container ${cid}: device or resource busy" >&2
		exit 1
	fi
	if [[ ! -f "${FAKE_STATE}/containers/${cid}" ]]; then
		echo "Error response from daemon: No such container: ${cid}" >&2
		exit 1
	fi
	state="$(cat "${FAKE_STATE}/containers/${cid}")"
	if [[ ${forced} != true && ${state} == running ]]; then
		echo "Error response from daemon: cannot remove container ${cid}: container is running" >&2
		exit 1
	fi
	if [[ -f "${FAKE_STATE}/containers/${cid}.name" ]]; then
		rm -f "${FAKE_STATE}/names/$(cat "${FAKE_STATE}/containers/${cid}.name")"
	fi
	rm -f "${FAKE_STATE}/containers/${cid}" "${FAKE_STATE}/containers/${cid}.name"
	if [[ ${FAKE_DROP_SSH_AT:-} == rm-after-remove && ! -f "${FAKE_STATE}/tripped_rm" ]]; then
		: >"${FAKE_STATE}/tripped_rm"
		trip_ssh_drop
	fi
	if [[ ${FAKE_RM_GONE:-0} == 1 ]]; then
		echo "Error response from daemon: No such container: ${cid}" >&2
		exit 1
	fi
	[[ ${FAKE_RM_SILENT:-0} != 1 ]] || exit 0
	printf '%s\n' "${cid}"
	exit 0
	;;
*)
	echo "fake-docker: unhandled subcommand ${sub} $*" >&2
	exit 98
	;;
esac
"""


FAKE_SSH = r"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >>"${SSH_LOG}"
case "$*" in
*project-locks*)
	if [[ ${FAKE_LOCK_DROP:-} == always || ( ${FAKE_LOCK_DROP:-} == once && ! -e ${FAKE_STATE}/lock_drop ) ]]; then
		: >"${FAKE_STATE}/lock_drop"
		echo "kex_exchange_identification: Connection reset by peer" >&2
		exit 255
	fi
	echo LOCKED
	while IFS= read -r cmd; do
		if [[ ${cmd} == retain ]]; then
			printf 'RETAINED\n' >>"${LOCK_LOG}"
			echo RETAINED_OK
		fi
	done
	printf 'CLOSED\n' >>"${LOCK_LOG}"
	exit 0
	;;
*'ln -sT'*)
	printf 'RETAINED_NEW_SSH\n' >>"${LOCK_LOG}"
	exit 0
	;;
*'printf "%s" "$HOME"'*)
	printf '%s' "${FAKE_PC_HOME}"
	exit 0
	;;
*'agy-oauth-token'*)
	exit 0
	;;
esac
exit 0
"""


FAKE_GIT_WRAPPER = r"""#!/usr/bin/env bash
set -euo pipefail
if [[ ${1:-} != -c || ${2:-} != core.hooksPath=/dev/null ]]; then
	echo "fake-git-wrapper: workspace git called without -c core.hooksPath=/dev/null: $*" >&2
	exit 97
fi
args=()
prev=""
for a in "$@"; do
	if [[ ${prev} == -C && ${a} == "${FAKE_WS}" ]]; then
		args+=("${FAKE_WS}")
	else
		args+=("${a}")
	fi
	prev="${a}"
done
exec "${REAL_GIT}" -c "url.file://${FAKE_ORIGIN}.insteadOf=${REPO_URL}" "${args[@]}"
"""


class ProjectSyncRig:
    """Self-contained environment running real `tasks/container/sync --project`."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path
        self.state = tmp_path / "state"
        (self.state / "containers").mkdir(parents=True)
        (self.state / "names").mkdir(parents=True)
        (self.state / "guest_paused").write_text("false\n", encoding="utf-8")
        self.pc_home = tmp_path / "pc-home"
        self.pc_home.mkdir()
        self.docker_log = tmp_path / "docker.log"
        self.containers_log = tmp_path / "containers.log"
        self.ssh_log = tmp_path / "ssh.log"
        self.lock_log = tmp_path / "lock.log"

        # Bare origin + initial commit A + target commit B.
        self.origin = tmp_path / "origin.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(self.origin)],
            check=True,
        )
        seed = tmp_path / "seed"
        seed.mkdir()
        _git("init", "-q", "-b", "main", cwd=seed)
        (seed / "docker/ubuntu").mkdir(parents=True)
        for policy in ("host-equivalent.jq", "persistent-mounts.jq"):
            shutil.copyfile(
                REPO / "docker/ubuntu" / policy, seed / "docker/ubuntu" / policy
            )
        (seed / "unix/home/.config/mise").mkdir(parents=True)
        (seed / "unix/home/.config/mise/config.toml").write_text(
            'min_version = "2026.1.1"\n', encoding="utf-8"
        )
        (seed / "version.txt").write_text("v1\n", encoding="utf-8")
        _git("add", ".", cwd=seed)
        _git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "commit-a",
            cwd=seed,
        )
        self.commit_a = _git("rev-parse", "HEAD", cwd=seed)
        _git("push", "-q", str(self.origin), "main", cwd=seed)

        # Workspace volume checkout starts at commit A with expected origin URL.
        self.workspace = tmp_path / "workspace"
        subprocess.run(
            ["git", "clone", "-q", str(self.origin), str(self.workspace)],
            check=True,
            env={
                **os.environ,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )
        _git("remote", "set-url", "origin", REPO_URL, cwd=self.workspace)

        # Advance origin/main to commit B.
        (seed / "version.txt").write_text("v2\n", encoding="utf-8")
        _git("add", "version.txt", cwd=seed)
        _git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "commit-b",
            cwd=seed,
        )
        self.commit_b = _git("rev-parse", "HEAD", cwd=seed)
        _git("push", "-q", str(self.origin), "main", cwd=seed)

        # Runtime & mounts fixtures for proj-demo.
        runtime = _guest_inspect(pc=True)
        runtime["Config"]["Hostname"] = f"{GUEST_NAME}-pc"
        runtime["HostConfig"]["ExtraHosts"] = [f"{GUEST_NAME}-pc:127.0.1.1"]
        (self.state / "runtime.json").write_text(json.dumps(runtime), encoding="utf-8")
        (self.state / "mounts.json").write_text(
            json.dumps(_project_mounts(self.pc_home)), encoding="utf-8"
        )

        # Fake binaries on PATH.
        self.bin_dir = tmp_path / "bin"
        self.git_bin = tmp_path / "git-bin"
        _exe(self.bin_dir / "docker", FAKE_DOCKER)
        _exe(self.bin_dir / "ssh", FAKE_SSH)
        _exe(self.bin_dir / "mise", "#!/bin/sh\nexit 0\n")
        _exe(self.git_bin / "git", FAKE_GIT_WRAPPER)

        real_git = shutil.which("git")
        assert real_git is not None
        self.base_env = {
            **os.environ,
            "PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}",
            "DOCKER_LOG": str(self.docker_log),
            "CONTAINERS_LOG": str(self.containers_log),
            "SSH_LOG": str(self.ssh_log),
            "LOCK_LOG": str(self.lock_log),
            "FAKE_STATE": str(self.state),
            "FAKE_PC_HOME": str(self.pc_home),
            "FAKE_WS": str(self.workspace),
            "FAKE_ORIGIN": str(self.origin),
            "FAKE_GIT_BIN": str(self.git_bin),
            "REAL_GIT": real_git,
            "GUEST_ID": GUEST_ID,
            "GUEST_IMAGE": GUEST_IMAGE,
            "GUEST_NAME": GUEST_NAME,
            "PROJECT_REPO": PROJECT_REPO,
            "REPO_URL": REPO_URL,
            "usage_target": "pc",
            "usage_host": "pc",
            "usage_project": PROJECT_REPO,
            "usage_ref": "main",
        }

    def run_sync(self, **extra_env: str) -> subprocess.CompletedProcess[str]:
        return run_in_group(
            ["/bin/bash", str(SYNC)],
            cwd=REPO,
            env={**self.base_env, **extra_env},
            timeout=180,
        )

    def containers_started(self) -> list[str]:
        if not self.containers_log.exists():
            return []
        return self.containers_log.read_text(encoding="utf-8").splitlines()

    def docker_calls(self) -> list[str]:
        if not self.docker_log.exists():
            return []
        return self.docker_log.read_text(encoding="utf-8").splitlines()

    def workspace_head(self) -> str:
        return _git("rev-parse", "HEAD", cwd=self.workspace)

    def guest_paused(self) -> bool:
        return (self.state / "guest_paused").read_text(
            encoding="utf-8"
        ).strip() == "true"

    def lock_retained(self) -> bool:
        if not self.lock_log.exists():
            return False
        text = self.lock_log.read_text(encoding="utf-8")
        return "RETAINED" in text

    def surviving_containers(self) -> list[str]:
        return sorted(
            p.name for p in (self.state / "containers").iterdir() if "." not in p.name
        )

    def sync_refs(self) -> list[str]:
        out = _git(
            "for-each-ref",
            "--format=%(refname)",
            "refs/dotfiles-sync",
            cwd=self.workspace,
        )
        return [line for line in out.splitlines() if line]


@pytest.mark.parametrize("stop_rc", ["0", "124", "137"])
def test_sync_starts_one_helper_and_removes_it_before_unpause(
    tmp_path: Path, stop_rc: str
) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(FAKE_STOP_RC=stop_rc)
    assert res.returncode == 0, res.stderr
    assert rig.workspace_head() == rig.commit_b
    assert not rig.guest_paused()
    assert not rig.lock_retained()
    assert rig.surviving_containers() == []
    assert rig.sync_refs() == []
    assert not (rig.state / "force_rm_used").exists()

    started = rig.containers_started()
    assert len(started) == 1, started
    entry = started[0]
    assert "detached=true" in entry
    assert "paused=false" in entry
    assert "init=true" in entry
    assert "ipc=private" in entry
    assert (
        f"src={GUEST_NAME}-workspace,dst=/workspace,volume-driver=local,volume-opt=dotfiles-v2.require-existing=true"
        in entry
    )
    assert "name=dotfiles-sync-helper-" in entry
    assert "name=proj-" not in entry
    assert "/bin/sleep " in entry

    # Non-forced stop + rm of the helper must finish before unpause.
    calls = rig.docker_calls()
    pause_idx = next(
        i for i, c in enumerate(calls) if c.startswith(f"pause {GUEST_ID}")
    )
    unpause_idx = next(
        i for i, c in enumerate(calls) if c.startswith(f"unpause {GUEST_ID}")
    )
    stop_indices = [i for i, c in enumerate(calls) if c.startswith("stop ")]
    rm_indices = [i for i, c in enumerate(calls) if c.startswith("rm ")]
    assert len(stop_indices) == 1 and len(rm_indices) == 1
    assert pause_idx < stop_indices[0] < rm_indices[0] < unpause_idx, calls[
        pause_idx : unpause_idx + 1
    ]
    assert not any(
        c.startswith(("run ", "create ")) for c in calls[pause_idx:unpause_idx]
    )
    # Every git exec inside the persistent helper disables auto-gc/maintenance so fetch never
    # forks a daemonized git gc child that outlives its exec.
    git_command = re.compile(r"(?: |\$\()git ")
    helper_git_execs = [
        c
        for c in calls
        if c.startswith("exec -w /workspace ")
        and f" {GUEST_ID} " not in c
        and git_command.search(c)
    ]
    assert sum("rev-parse --show-toplevel" in c for c in helper_git_execs) == 2, calls
    for call in helper_git_execs:
        for match in git_command.finditer(call):
            assert call.startswith(
                "-c core.hooksPath=/dev/null -c gc.auto=0 -c maintenance.auto=false ",
                match.end(),
            ), call
    fetch_calls = [
        c for c in helper_git_execs if "/bin/bash" not in c and " fetch " in c
    ]
    assert len(fetch_calls) == 2 and all(
        "--no-auto-maintenance" in c for c in fetch_calls
    ), fetch_calls

    # Per-step timing lines in the target log.
    for step in (
        "helper-start",
        "fetch-and-verify",
        "mise-preflight",
        "paused-checkout",
        "bootstrap",
        "total",
    ):
        assert re.search(
            rf"container:sync: step {re.escape(step)} \d+s\b", res.stderr
        ), res.stderr


@pytest.mark.parametrize("drop", ["once", "always"])
def test_dropped_lock_connection_before_reply(tmp_path: Path, drop: str) -> None:
    rig = ProjectSyncRig(tmp_path)
    result = rig.run_sync(FAKE_LOCK_DROP=drop)
    assert (result.returncode == 0) == (drop == "once"), result.stderr
    assert "Connection reset by peer" in result.stderr
    calls = [
        line for line in rig.ssh_log.read_text().splitlines() if "project-locks" in line
    ]
    assert len(calls) == 2
    assert all("-o ControlPath=none" in line for line in calls)
    assert not rig.lock_retained()
    assert len(rig.containers_started()) == (1 if drop == "once" else 0)


@pytest.mark.parametrize(
    "read",
    [
        "info --format",
        "image inspect",
        "volume inspect",
        ":docker/ubuntu/persistent-mounts.jq",
        "maintenance.auto=false show",
    ],
)
def test_dropped_read_retries_without_reusing_partial_output(
    tmp_path: Path, read: str
) -> None:
    rig = ProjectSyncRig(tmp_path)
    # Only the first volume probe drops, the rest are distinct volumes.
    result = rig.run_sync(FAKE_READ=read)
    assert result.returncode == 0, result.stderr
    assert "Connection reset by peer" in result.stderr
    assert "retry" in result.stderr
    assert rig.workspace_head() == rig.commit_b and not rig.lock_retained()
    assert (rig.state / "dispatches").read_text().splitlines() == ["exec"]


@pytest.mark.parametrize(
    ("read", "rc", "error", "attempts"),
    [
        (":docker/ubuntu/persistent-mounts.jq", "255", "Connection reset by peer", 2),
        (
            ":docker/ubuntu/host-equivalent.jq",
            "1",
            "error during connect: command [ssh -T -- pc docker system dial-stdio] has exited with exit status 255",
            2,
        ),
        (":docker/ubuntu/persistent-mounts.jq", "128", "fatal: invalid object name", 1),
        (":docker/ubuntu/host-equivalent.jq", "0", "malformed object id", 1),
        ("maintenance.auto=false show", "5", "failed to read config", 1),
        ("maintenance.auto=false show", "255", "Connection reset by peer", 2),
    ],
)
def test_failed_read_never_starts_setup_or_suggests_a_rebuild(
    tmp_path: Path, read: str, rc: str, error: str, attempts: int
) -> None:
    rig = ProjectSyncRig(tmp_path)
    result = rig.run_sync(FAKE_READ=read, FAKE_RC=rc, FAKE_ERROR=error, FAKE_REPEAT="1")
    assert result.returncode not in {0, 5}
    assert (rig.state / "attempts").read_text().splitlines() == ["read"] * attempts
    assert error in result.stderr and "could not read" in result.stderr
    assert "different" not in result.stderr and "rebuild" not in result.stderr
    assert "failed mise preflight" not in result.stderr
    assert not (rig.state / "dispatches").exists()
    assert not rig.lock_retained() and not rig.surviving_containers()
    assert rig.workspace_head() == rig.commit_a and not rig.guest_paused()


def test_drop_inspecting_image_does_not_report_missing_images(tmp_path: Path) -> None:
    rig = ProjectSyncRig(tmp_path)
    result = rig.run_sync(
        FAKE_READ="image inspect",
        FAKE_RC="1",
        FAKE_ERROR="error during connect: ssh exited with status 255",
        FAKE_REPEAT="1",
    )
    assert result.returncode == 1
    assert (rig.state / "attempts").read_text().splitlines() == ["read", "read"]
    assert "ssh exited with status 255" in result.stderr
    assert "missing" not in result.stderr and "rebuild" not in result.stderr
    assert not rig.lock_retained() and not rig.containers_started()


@pytest.mark.parametrize("early", [True, False])
def test_permit_retried_only_on_failed_handshake(tmp_path: Path, early: bool) -> None:
    rig = ProjectSyncRig(tmp_path)
    result = rig.run_sync(
        FAKE_READ="mktemp /tmp/.dotfiles-v2-preflight-",
        FAKE_ERROR="kex_exchange_identification: Connection reset"
        if early
        else "Broken pipe",
    )
    assert (result.returncode == 0) == early, result.stderr
    assert not rig.lock_retained() and not rig.surviving_containers()
    assert (rig.state / "dispatches").exists() == early
    assert (rig.state / "attempts").read_text().splitlines() == ["read"] * (
        2 if early else 1
    )


def test_unexpected_permit_path_never_reaches_guest_setup(tmp_path: Path) -> None:
    rig = ProjectSyncRig(tmp_path)
    result = rig.run_sync(
        FAKE_READ="mktemp /tmp/.dotfiles-v2-preflight-",
        FAKE_RC="0",
        FAKE_RESPONSE="/tmp/unrelated",
        FAKE_ERROR=" ",
    )
    assert result.returncode == 1 and "invalid preflight file" in result.stderr
    assert not (rig.state / "dispatches").exists() and not rig.lock_retained()
    assert not any("/tmp/unrelated" in command for command in rig.docker_calls())


def test_readable_policy_mismatch_reports_drift(tmp_path: Path) -> None:
    rig = ProjectSyncRig(tmp_path)
    result = rig.run_sync(
        FAKE_READ=":docker/ubuntu/persistent-mounts.jq",
        FAKE_RC="0",
        FAKE_RESPONSE="f" * 40,
        FAKE_ERROR=" ",
    )
    assert result.returncode == 1
    assert "different persistent-mounts.jq" in result.stderr
    assert "could not read" not in result.stderr
    assert not rig.lock_retained() and rig.workspace_head() == rig.commit_a


@pytest.mark.parametrize("drop", ["before", "always", "after", "reclaim-failed"])
def test_preflight_retries_only_with_proof_it_never_started(
    tmp_path: Path, drop: str
) -> None:
    rig = ProjectSyncRig(tmp_path)
    result = rig.run_sync(FAKE_DISPATCH=drop)
    assert (result.returncode == 0) == (drop == "before"), result.stderr
    uncertain = drop in {"after", "reclaim-failed"}
    assert (rig.state / "dispatches").read_text().splitlines() == ["exec"] * (
        1 if uncertain else 2
    )
    assert rig.lock_retained() == uncertain, result.stderr
    assert (
        "Connection reset by peer" in result.stderr
        and "failed mise preflight" not in result.stderr
    )
    assert rig.workspace_head() == (rig.commit_b if drop == "before" else rig.commit_a)
    assert not rig.guest_paused() and not rig.surviving_containers()


def test_missing_workspace_volume_fails_closed(tmp_path: Path) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(FAKE_MISSING_VOLUME="1")
    assert res.returncode != 0
    assert rig.workspace_head() == rig.commit_a
    assert not rig.guest_paused()
    # run returned no immutable ID. Absence by name alone cannot confirm cleanup.
    assert rig.lock_retained()
    assert "could not inspect pending workspace helper" in res.stderr
    assert rig.surviving_containers() == []


@pytest.mark.parametrize("rollback", [False, True])
def test_slow_helper_start(tmp_path: Path, rollback: bool) -> None:
    rig = ProjectSyncRig(tmp_path)
    real_timeout = shutil.which("timeout")
    assert real_timeout
    _exe(
        rig.bin_dir / "timeout",
        r"""#!/usr/bin/env bash
# Model a 40s create + start without waiting for the wall clock.
if [[ "$*" == *"docker run -d "* ]]; then
    (( $4 >= 40 )) || exit 124
    echo "$4" >>"$FAKE_STATE/start_limits"
elif [[ "$*" == *"docker stop "* || "$*" == *"docker rm "* ]]; then
    [[ $4 == 30 ]] || exit 98
fi
exec "$REAL_TIMEOUT" "$@"
""",
    )
    res = rig.run_sync(REAL_TIMEOUT=real_timeout, FAKE_FAIL_CHECKOUT=str(int(rollback)))
    assert (res.returncode != 0) == rollback, res.stderr
    assert not rig.lock_retained() and not rig.guest_paused(), res.stderr
    assert rig.workspace_head() == (rig.commit_a if rollback else rig.commit_b)
    assert (rig.state / "start_limits").read_text().splitlines() == ["180"] * (
        2 if rollback else 1
    )


@pytest.mark.parametrize(
    ("state", "fault", "outcome"),
    [
        ("created|0001-01-01T00:00:00Z", {}, "removed"),
        ("created|", {}, "removed"),
        ("running|2026-01-01T00:00:00Z", {}, "untouched"),
        ("created|2026-01-01T00:00:00Z", {}, "untouched"),
        ("created", {}, "untouched"),
        ("created|", {"FAKE_INSPECT_RC": "1"}, "untouched"),
        ("created|", {"FAKE_LATE_START": "1"}, "unconfirmed"),
        ("created|", {"FAKE_DROP_SSH_AT": "rm-after-remove"}, "unconfirmed"),
        ("created|", {"FAKE_RM_SILENT": "1"}, "unconfirmed"),
        ("running|", {"FAKE_START_RC": "137"}, "untouched"),
    ],
)
def test_helper_start_timeout(
    tmp_path: Path, state: str, fault: dict[str, str], outcome: str
) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(FAKE_START_STATE=state, **fault)
    assert res.returncode == 124, res.stderr
    assert rig.lock_retained() == (outcome != "removed"), res.stderr
    assert not rig.guest_paused() and rig.workspace_head() == rig.commit_a
    calls = rig.docker_calls()
    assert any("container inspect" in c and "dotfiles-sync-helper-" in c for c in calls)
    assert not any(c.startswith(("stop ", "pause ")) for c in calls)
    removed = [c for c in calls if c.startswith("rm ")]
    assert removed == ([] if outcome == "untouched" else [f"rm {1:064x}"])
    if outcome == "removed":
        assert not rig.surviving_containers()
    assert "helper-start timed out after 180s" in res.stderr


@pytest.mark.parametrize("state", ["created|", "running|"])
def test_rollback_helper_start_timeout_keeps_pause_and_lock(
    tmp_path: Path, state: str
) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(
        FAKE_FAIL_CHECKOUT="1", FAKE_START_PAUSED="true", FAKE_START_STATE=state
    )
    assert res.returncode != 0
    assert rig.lock_retained() and rig.guest_paused()
    assert rig.surviving_containers() == ([] if state == "created|" else [f"{2:064x}"])
    assert "helper-start timed out after 180s" in res.stderr


@pytest.mark.parametrize("stays_down", ["0", "1"])
def test_connection_lost_during_helper_start(tmp_path: Path, stays_down: str) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(
        FAKE_DROP_SSH_AT="helper-start-after-create",
        FAKE_SSH_STAYS_DOWN=stays_down,
    )
    assert res.returncode != 0
    assert rig.workspace_head() == rig.commit_a
    assert not rig.guest_paused()
    if stays_down == "0":
        # Trap inspected the pending name, stopped and removed it without force.
        assert rig.surviving_containers() == []
        assert not rig.lock_retained()
    else:
        # Unreachable daemon: cannot confirm cleanup, so lock is retained.
        assert rig.lock_retained()
    assert not (rig.state / "force_rm_used").exists()


@pytest.mark.parametrize("stays_down", ["0", "1"])
def test_connection_lost_before_checkout_during_fetch(
    tmp_path: Path, stays_down: str
) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(FAKE_DROP_SSH_AT="fetch", FAKE_SSH_STAYS_DOWN=stays_down)
    assert res.returncode != 0
    assert rig.workspace_head() == rig.commit_a
    assert not rig.guest_paused()
    if stays_down == "0":
        assert rig.surviving_containers() == []
        assert rig.sync_refs() == []
        assert not rig.lock_retained()
    else:
        assert rig.lock_retained()
    assert not (rig.state / "force_rm_used").exists()


@pytest.mark.parametrize(
    ("drop_mode", "stays_down"),
    [
        ("checkout", "1"),
        ("checkout-after-write", "0"),
        ("checkout-dirty-lock", "0"),
    ],
)
def test_connection_lost_during_checkout(
    tmp_path: Path, drop_mode: str, stays_down: str
) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(FAKE_DROP_SSH_AT=drop_mode, FAKE_SSH_STAYS_DOWN=stays_down)
    assert res.returncode != 0
    assert not (rig.state / "force_rm_used").exists()
    if stays_down == "1":
        # Helper cannot be confirmed stopped: guest stays paused, lock stays retained.
        assert rig.guest_paused()
        assert rig.lock_retained()
    elif drop_mode == "checkout-after-write":
        # SSH recovered: old helper removed before rollback, workspace restored to commit A, guest unpaused.
        assert rig.workspace_head() == rig.commit_a
        assert not rig.guest_paused()
        assert not rig.lock_retained()
        assert rig.surviving_containers() == []
        assert rig.sync_refs() == []
        calls = rig.docker_calls()
        # First helper must be removed before the rollback helper starts.
        first_rm = next(i for i, c in enumerate(calls) if c.startswith("rm "))
        runs = [i for i, c in enumerate(calls) if c.startswith("run -d ")]
        assert len(runs) == 2 and runs[0] < first_rm < runs[1], calls
    else:
        # checkout-dirty-lock: index.lock blocks rollback -> fail closed (guest paused, lock retained).
        assert rig.guest_paused()
        assert rig.lock_retained()
        assert rig.surviving_containers() == []


@pytest.mark.parametrize(
    ("drop_at", "stays_down"),
    [
        ("update-ref-d", "1"),
        ("update-ref-d", "0"),
        ("unpause", "1"),
    ],
)
def test_connection_lost_after_checkout(
    tmp_path: Path, drop_at: str, stays_down: str
) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(FAKE_DROP_SSH_AT=drop_at, FAKE_SSH_STAYS_DOWN=stays_down)
    assert res.returncode != 0
    assert not (rig.state / "force_rm_used").exists()
    if drop_at == "update-ref-d" and stays_down == "0":
        # Failed before unpause and SSH recovered: workspace rolled back to commit A, guest unpaused.
        assert rig.workspace_head() == rig.commit_a
        assert not rig.guest_paused()
        assert not rig.lock_retained()
        assert rig.surviving_containers() == []
        assert rig.sync_refs() == []
    elif drop_at == "update-ref-d" and stays_down == "1":
        # Helper could not be removed: guest stays paused, lock retained.
        assert rig.guest_paused()
        assert rig.lock_retained()
    else:
        # Helper already removed before unpause; unpause dropped -> lock retained, setup incomplete.
        assert rig.surviving_containers() == []
        assert rig.guest_paused()
        assert rig.lock_retained()
        assert "setup incomplete at" in res.stderr


@pytest.mark.parametrize("when", ["before-pause", "during-checkout"])
def test_helper_killed_recovers_cleanly(tmp_path: Path, when: str) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(FAKE_KILL_HELPER_AT=when)
    assert res.returncode != 0
    assert rig.workspace_head() == rig.commit_a
    assert not rig.guest_paused()
    assert not rig.lock_retained()
    assert rig.surviving_containers() == []
    assert rig.sync_refs() == []
    assert not (rig.state / "force_rm_used").exists()


@pytest.mark.parametrize("fault", ["rm-after-remove", "rm-gone", "during-recovery"])
def test_removed_helper_is_confirmed_by_full_id(tmp_path: Path, fault: str) -> None:
    rig = ProjectSyncRig(tmp_path)
    recovering = fault == "during-recovery"
    res = rig.run_sync(
        FAKE_DROP_SSH_AT="rm-after-remove" if fault != "rm-gone" else "",
        FAKE_RM_GONE="1" if fault == "rm-gone" else "0",
        FAKE_FAIL_CHECKOUT="1" if recovering else "0",
        FAKE_MISSING_STDOUT=" \t" if recovering else "",
    )
    assert (res.returncode != 0) == recovering, res.stderr
    assert not rig.guest_paused(), res.stderr
    assert not rig.lock_retained()
    assert rig.surviving_containers() == []
    assert not (rig.state / "force_rm_used").exists()
    assert rig.workspace_head() == (rig.commit_a if recovering else rig.commit_b)


@pytest.mark.parametrize("pending", [False, True])
def test_helper_inspect_ignores_stderr_warnings(tmp_path: Path, pending: bool) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(
        FAKE_INSPECT_WARNING="1",
        FAKE_DROP_SSH_AT="helper-start-after-create" if pending else "",
    )
    assert (res.returncode != 0) == pending, res.stderr
    assert "WARNING: fixture CLI configuration" in res.stderr
    assert not rig.guest_paused()
    assert not rig.lock_retained(), res.stderr
    assert rig.surviving_containers() == []


@pytest.mark.parametrize(
    "error",
    [
        "Error: No such container: " + "a" * 64,
        "Error: No such container: 000000000001",
        "ssh: Error: No such container: " + f"{1:064x}",
        "Error: No such container: " + f"{1:064x}" + "\nconnection lost",
    ],
)
def test_ambiguous_helper_inspect_keeps_lock(tmp_path: Path, error: str) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(FAKE_INSPECT_ERROR=error)
    assert res.returncode != 0 and error in res.stderr
    assert rig.guest_paused() and rig.lock_retained()
    assert not any(c.startswith(("stop ", "rm ")) for c in rig.docker_calls())


def test_cancelled_sync_retains_lock_before_drain(tmp_path: Path) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(
        FAKE_CANCEL_SYNC="1",
        FAKE_DROP_SSH_AT="checkout-after-write",
        FAKE_EXEC_DRAIN_POLLS="30",
        DOTFILES_WORKSPACE_HELPER_DRAIN_TRIES="2",
    )
    assert res.returncode == 143, res.stderr
    assert rig.lock_retained() and rig.guest_paused(), res.stderr
    assert not any(".ExecIDs" in c for c in rig.docker_calls())
    assert not any(
        c.startswith(("stop ", "rm ", "unpause ")) for c in rig.docker_calls()
    )


PAUSED_READS = (
    "config --local --get-all remote.origin.url",
    "ls-files -v",
    "symbolic-full-name HEAD",
)


def _assert_paused_read_recovered(rig: ProjectSyncRig) -> None:
    assert rig.workspace_head() == rig.commit_a
    assert not rig.guest_paused() and not rig.lock_retained()
    assert "CLOSED" in rig.lock_log.read_text()
    assert not rig.surviving_containers() and not rig.sync_refs()
    calls = rig.docker_calls()
    removed = next(i for i, c in enumerate(calls) if c.startswith("rm "))
    assert removed < calls.index(f"unpause {GUEST_ID}")
    assert not (rig.state / "force_rm_used").exists()


@pytest.mark.parametrize("command", PAUSED_READS)
@pytest.mark.parametrize("fault", ["recovered", "busy", "offline", "remove-failed"])
def test_connection_lost_during_paused_read(
    tmp_path: Path, command: str, fault: str
) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(
        FAKE_PAUSED_READ=command,
        FAKE_SSH_STAYS_DOWN="1" if fault == "offline" else "0",
        FAKE_EXEC_DRAIN_POLLS="2" if fault == "busy" else "0",
        FAKE_RM_FAILS="1" if fault == "remove-failed" else "0",
        DOTFILES_WORKSPACE_HELPER_DRAIN_TRIES="1",
    )
    assert res.returncode != 0 and "Connection reset by peer" in res.stderr
    if fault == "recovered":
        _assert_paused_read_recovered(rig)
    else:
        assert rig.guest_paused() and rig.lock_retained()
        assert rig.surviving_containers() and rig.workspace_head() == rig.commit_a
        calls = rig.docker_calls()
        assert not any(c.startswith("unpause ") or "update-ref -d" in c for c in calls)
        if fault == "remove-failed":
            assert "could not remove workspace helper" in res.stderr
        else:
            assert not any(c.startswith(("stop ", "rm ")) for c in calls)


@pytest.mark.parametrize(
    ("command", "phase"),
    [
        ("docker run -d", "preflight"),
        ("maintenance.auto=false fetch", "preflight"),
        ("+main:refs/remotes/origin/main", "preflight"),
        ("maintenance.auto=false merge-base", "preflight"),
        (":docker/ubuntu/host-equivalent.jq", "preflight"),
        ("maintenance.auto=false show", "failed-preflight"),
        ("docker run --rm", "failed-fetch"),
        *((command, "paused-read") for command in PAUSED_READS),
        ("maintenance.auto=false checkout", "paused"),
        ("maintenance.auto=false update-ref -d", "paused"),
        ("maintenance.auto=false update-ref -d", "rollback"),
        (".ExecIDs", "paused"),
        ("docker stop", "paused"),
        ("docker rm", "paused"),
    ],
)
def test_helper_timeout_recovers_only_paused_reads(
    tmp_path: Path, command: str, phase: str
) -> None:
    rig = ProjectSyncRig(tmp_path)
    # Shorten just the first matching deadline. A second attempt would succeed.
    real_timeout = shutil.which("timeout")
    assert real_timeout
    _exe(
        rig.bin_dir / "timeout",
        r"""#!/usr/bin/env bash
if [[ "$*" == *"$FAKE_TIMEOUT_AT"* && ! -e $FAKE_STATE/timeout &&
      ($FAKE_PHASE != paused-read || $(<"$FAKE_STATE/guest_paused") == true) ]]; then
    printf '%s\n' "$*" >"$FAKE_STATE/timeout"
    while [[ $1 != env ]]; do shift || exit 98; done
    export FAKE_SLOW_DOCKER=1
    exec "$REAL_TIMEOUT" --foreground -k 1 0.2 "$@"
fi
exec "$REAL_TIMEOUT" "$@"
""",
    )
    res = rig.run_sync(
        REAL_TIMEOUT=real_timeout,
        FAKE_TIMEOUT_AT=command,
        FAKE_PHASE=phase,
        FAKE_DROP_SSH_AT="fetch" if phase == "failed-fetch" else "",
        FAKE_FLOOR_FAIL="1" if phase == "failed-preflight" else "0",
        FAKE_FAIL_CHECKOUT="1" if phase == "rollback" else "0",
        FAKE_IGNORE_TERM="1" if command.endswith("checkout") else "0",
    )
    assert (rig.state / "timeout").exists(), command
    limit = (rig.state / "timeout").read_text().split(" env ", 1)[0]
    if phase == "paused-read":
        assert res.returncode == 124, res.stderr
        assert limit.endswith(" 30" if "origin.url" in command else " 600")
        _assert_paused_read_recovered(rig)
        return
    if "merge-base" in command or "host-equivalent" in command or "show" in command:
        assert limit.endswith(" 30")
    elif "fetch" in command or "checkout" in command:
        assert limit.endswith(" 600")
    assert res.returncode != 0, res.stderr
    assert rig.guest_paused() == (phase in {"paused", "rollback"}), res.stderr
    assert rig.lock_retained(), res.stderr
    assert not any(c.startswith("unpause ") for c in rig.docker_calls())


@pytest.mark.parametrize(
    "fault",
    [
        {"FAKE_RM_FAILS": "1"},
        {"FAKE_DROP_SSH_AT": "rm-after-remove", "FAKE_MISSING_STDOUT": "true|0"},
    ],
)
def test_helper_cannot_be_removed_keeps_guest_paused_and_lock_retained(
    tmp_path: Path, fault: dict[str, str]
) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(**fault)
    assert res.returncode != 0
    assert rig.guest_paused()
    assert rig.lock_retained()
    assert not (rig.state / "force_rm_used").exists()
    assert "could not confirm workspace helper stopped and removed" in res.stderr
    assert not any(c.startswith(f"unpause {GUEST_ID}") for c in rig.docker_calls())
    assert f"original HEAD {rig.commit_a}" in res.stderr


@pytest.mark.parametrize(
    "fault",
    [{"FAKE_RM_SILENT": "1"}, {"FAKE_DROP_SSH_AT": "rm-after-remove"}],
)
def test_stop_timeout_requires_confirmed_removal(
    tmp_path: Path, fault: dict[str, str]
) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(FAKE_STOP_RC="124", **fault)
    assert res.returncode != 0
    assert rig.guest_paused()
    assert rig.lock_retained()
    assert sum(c.startswith("rm ") for c in rig.docker_calls()) == 1
    assert not any(c.startswith("unpause ") for c in rig.docker_calls())


def test_checkout_failure_rolls_back_and_unpauses(tmp_path: Path) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(FAKE_FAIL_CHECKOUT="1")
    assert res.returncode != 0
    assert "project workspace checkout failed (status 1)" in res.stderr
    assert rig.workspace_head() == rig.commit_a
    assert not rig.guest_paused()
    assert not rig.lock_retained()
    assert rig.surviving_containers() == []
    assert rig.sync_refs() == []
    assert not (rig.state / "force_rm_used").exists()


def test_active_exec_drains_cleanly_before_helper_stop(tmp_path: Path) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(
        FAKE_DROP_SSH_AT="checkout-after-write",
        FAKE_SSH_STAYS_DOWN="0",
        FAKE_EXEC_DRAIN_POLLS="2",
        DOTFILES_WORKSPACE_HELPER_DRAIN_TRIES="5",
    )
    assert res.returncode != 0
    assert rig.workspace_head() == rig.commit_a
    assert not rig.guest_paused()
    assert not rig.lock_retained()
    assert rig.surviving_containers() == []
    assert not (rig.state / "force_rm_used").exists()
    calls = rig.docker_calls()
    first_stop = next(i for i, c in enumerate(calls) if c.startswith("stop "))
    drain_inspects = [
        i
        for i, c in enumerate(calls[:first_stop])
        if "{{.State.Running}}|{{len .ExecIDs}}" in c
    ]
    assert len(drain_inspects) == 3, calls[: first_stop + 1]


def test_active_exec_refuses_stop_when_drain_times_out(tmp_path: Path) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(
        FAKE_DROP_SSH_AT="checkout-after-write",
        FAKE_SSH_STAYS_DOWN="0",
        FAKE_EXEC_DRAIN_POLLS="10",
        DOTFILES_WORKSPACE_HELPER_DRAIN_TRIES="2",
    )
    assert res.returncode != 0
    assert rig.guest_paused()
    assert rig.lock_retained()
    assert not (rig.state / "force_rm_used").exists()
    assert "refusing to kill in-flight git work" in res.stderr
    calls = rig.docker_calls()
    assert not any(c.startswith(("stop ", "rm ")) for c in calls), calls
    assert not any(c.startswith(f"unpause {GUEST_ID}") for c in calls), calls


@pytest.mark.parametrize("gone", ["0", "1"])
def test_helper_killed_during_checkout_with_stale_git_lock_fails_closed(
    tmp_path: Path, gone: str
) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(
        FAKE_KILL_HELPER_AT="during-checkout-with-lock", FAKE_HELPER_GONE=gone
    )
    assert res.returncode != 0
    assert rig.guest_paused()
    assert rig.lock_retained()
    assert rig.surviving_containers() == []
    assert not (rig.state / "force_rm_used").exists()
    assert "leaving git lock file(s) in /workspace/.git" in res.stderr
    assert not any(c.startswith(f"unpause {GUEST_ID}") for c in rig.docker_calls())


def test_mise_preflight_failure_uses_single_helper_and_cleans_up(
    tmp_path: Path,
) -> None:
    rig = ProjectSyncRig(tmp_path)
    res = rig.run_sync(FAKE_FLOOR_FAIL="1")
    assert res.returncode == 5
    assert len(rig.containers_started()) == 1
    assert rig.workspace_head() == rig.commit_a
    assert not rig.guest_paused()
    assert not rig.lock_retained()
    assert rig.surviving_containers() == []
    assert rig.sync_refs() == []


@pytest.mark.parametrize("case", ["existing", "absent", "detached", "dirty"])
def test_remember_workspace_helper_fast_path_matches_fallback(
    tmp_path: Path, case: str
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _git("init", "-q", "-b", "original", cwd=ws)
    (ws / "a.txt").write_text("one\n", encoding="utf-8")
    _git("add", "a.txt", cwd=ws)
    _git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-qm",
        "init",
        cwd=ws,
    )
    head = _git("rev-parse", "HEAD", cwd=ws)
    if case == "existing":
        _git("branch", "main", head, cwd=ws)
    elif case == "detached":
        _git("checkout", "-q", "--detach", cwd=ws)
    elif case == "dirty":
        _git("branch", "main", head, cwd=ws)
        (ws / "a.txt").write_text("changed\n", encoding="utf-8")
        (ws / "u.txt").write_text("untracked\n", encoding="utf-8")

    script = f"""
set -euo pipefail
source "{PROJECT_WORKSPACE_LIB}"
name=proj-demo
ref=main
workspace_sha={head}
pc_docker=(/bin/bash -c '
    if [[ $1 == exec ]]; then
        shift
        [[ $1 == -w ]] && shift 2
        shift # container id
        (cd "{ws}" && "$@")
        exit $?
    fi
    # Fallback run --rm path: skip flags up to image and run git in ws.
    while (($#)); do
        if [[ $1 == git ]]; then break; fi
        shift
    done
    [[ "$*" == "git -c core.hooksPath=/dev/null -c gc.auto=0 -c maintenance.auto=false "* ]] || exit 97
    (cd "{ws}" && "$@")
' bash)
project_workspace_helper=""
remember_workspace img
fb_branch=$workspace_branch fb_tip=$workspace_target_before fb_before=$workspace_before fb_status=$workspace_status_before

project_workspace_helper=helper-id
remember_workspace img
[[ $workspace_branch == "$fb_branch" ]]
[[ $workspace_target_before == "$fb_tip" ]]
[[ $workspace_before == "$fb_before" ]]
[[ $workspace_status_before == "$fb_status" ]]
"""
    res = subprocess.run(
        ["/bin/bash", "-c", script],
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
