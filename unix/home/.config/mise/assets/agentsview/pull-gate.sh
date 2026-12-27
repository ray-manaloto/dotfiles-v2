#!/usr/bin/env bash
# Forced command (`command="..."` in authorized_keys) for the pc hub's AgentsView pull key (#218).
# sshd runs this for every login of that key and puts the client's command line in
# SSH_ORIGINAL_COMMAND. Only the fixed scripts the pinned AgentsView SSH transport sends are run:
#   probe  sh -c '<probe script for N binary identities>'   (internal/sshremote/provision.go probeScript)
#   serve  sh -c '<serve script for one op>'                (internal/sshremote/source.go serveScript)
# Each is rebuilt here from the upstream template and compared for exact equality, so the only
# free parts are binary identities (^[0-9A-Za-z][0-9A-Za-z._+-]*$) and the op
# (targets|manifest|archive|origin-metadata).
# The install script is refused: it unpacks and runs an uploaded binary, so the hub could never be
# a code-execution path. The Mac already has agentsview on PATH, which probe prefers to an upload.
# Anything else is refused with exit 77. Reference: docs/agentsview-hub.md. bash 3.2 compatible.
# The templates below hold literal `$HOME`, `$bin` etc. that the remote `sh` must expand, not this script.
# shellcheck disable=SC2016
set -u

refuse() {
	local shown
	shown="${SSH_ORIGINAL_COMMAND:-<none>}"
	printf "agentsview-pull-gate: refused: only the AgentsView ssh sync commands are allowed (got: %q)\n" "${shown:0:160}" >&2
	exit 77
}

bin_dir='$HOME/.cache/agentsview/bin'
id_re='[0-9A-Za-z][0-9A-Za-z._+-]*'
case_pat='v0.2[3-9]*|0.2[3-9]*|v0.[3-9][0-9]*|0.[3-9][0-9]*|v0.[1-9][0-9][0-9]*|0.[1-9][0-9][0-9]*|v[1-9]*.*|[1-9]*.*'
missing='echo "agentsview is no longer installed on the remote" >&2; exit 69'

# probe: for id in <ids>; ... (ids are space-separated identities)
probe_head='bin="$HOME/.cache/agentsview/bin"; echo "os=$(uname -s)"; echo "arch=$(uname -m)"; for id in '
probe_tail='; do if [ -x "$bin/$id/agentsview" ] && out=$("$bin/$id/agentsview" remote-sync probe 2>/dev/null) && touch "$bin/$id/.last-used" 2>/dev/null; then printf "cached %s %s" "$id" "$out"; echo; fi; done; if command -v agentsview >/dev/null 2>&1; then v=$(agentsview version </dev/null 2>/dev/null) || v=""; case "${v#agentsview }" in '"${case_pat}"') if out=$(agentsview remote-sync probe </dev/null 2>/dev/null); then printf "path %s" "$out"; echo; fi;; esac; fi'

# `pull-gate.sh --print-probe <id>` prints the probe command AgentsView sends (hub:mac-pull-key uses it
# to prove the pull works through this gate). sshd never passes arguments to a forced command.
if [[ ${1:-} == --print-probe ]]; then
	[[ ${2:-} =~ ^${id_re}$ ]] || {
		echo "usage: pull-gate.sh --print-probe <identity>" >&2
		exit 2
	}
	printf "sh -c '%s%s%s'\n" "${probe_head}" "$2" "${probe_tail}"
	exit 0
fi

cmd="${SSH_ORIGINAL_COMMAND:-}"
[[ -n ${cmd} ]] || refuse
prefix="sh -c '"
[[ ${cmd} == "${prefix}"*"'" ]] || refuse
body="${cmd#"${prefix}"}"
body="${body%\'}"
[[ ${body} != *"'"* ]] || refuse

allowed=0
if [[ ${body} == "${probe_head}"*"${probe_tail}" ]]; then
	ids="${body#"${probe_head}"}"
	ids="${ids%"${probe_tail}"}"
	if [[ ${ids} =~ ^${id_re}( ${id_re}){0,3}$ ]]; then
		allowed=1
	fi
fi

# serve: exec the cached binary (by identity) or the one on PATH, for one op.
if [[ ${allowed} -eq 0 ]]; then
	for op in targets manifest archive origin-metadata; do
		path_form="if command -v agentsview >/dev/null 2>&1; then exec agentsview remote-sync serve --op ${op}; fi; ${missing}"
		if [[ ${body} == "${path_form}" ]]; then
			allowed=1
			break
		fi
		cached_head='if [ -e "'"${bin_dir}"'/'
		cached_mid='/agentsview" ]; then exec "'"${bin_dir}"'/'
		if [[ ${body} == "${cached_head}"* ]]; then
			rest="${body#"${cached_head}"}"
			id="${rest%%/*}"
			if [[ ${id} =~ ^${id_re}$ ]] &&
				[[ ${body} == "${cached_head}${id}${cached_mid}${id}/agentsview\" remote-sync serve --op ${op}; fi; ${missing}" ]]; then
				allowed=1
				break
			fi
		fi
	done
fi

[[ ${allowed} -eq 1 ]] || refuse
exec sh -c "${body}"
