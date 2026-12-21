#!/bin/bash
# Installed by the host and mounted read-only in each toolchains JIT runner.
set -eu

deny() {
	echo 'Runner admission refused: repository, workflow, event or ref is not authorized.' >&2
	exit 1
}

[[ ${GITHUB_REPOSITORY:-} == ray-manaloto/toolchains && ${GITHUB_REPOSITORY_ID:-} == 1479802645 ]] || deny
[[ ${GITHUB_EVENT_NAME:-} == workflow_dispatch ]] || deny
[[ ${GITHUB_REF:-} == refs/heads/main ]] || deny
[[ ${GITHUB_WORKFLOW_REF:-} == ray-manaloto/toolchains/.github/workflows/build.yml@refs/heads/main ]] || deny
[[ -r ${GITHUB_EVENT_PATH:-} && -f ${GITHUB_EVENT_PATH:-} ]] || deny

# The runner supplies these contexts before job steps run. Match the webhook payload
# too, so an incomplete or contradictory event cannot pass admission.
jq -se '
	length == 1 and (.[0] | type == "object") and
	(.[0].repository | type == "object" and .id == 1479802645 and .full_name == "ray-manaloto/toolchains") and
	.[0].ref == "main"
' "$GITHUB_EVENT_PATH" >/dev/null || deny

# This marker distinguishes a runner that timed out while waiting for work from
# one admitted into a build. The host gives an admitted build one bounded run
# window after the idle deadline. The host's idle-retirement claim races this one:
# whichever creates the file first wins. noclobber is O_CREAT|O_EXCL in the shell
# itself; uutils mkdir 0.10.0 (Ubuntu 26.04) let two racing mkdirs both succeed (#1074).
(set -C && : >"${HOME:?}/.toolchains-job-admitted") || deny
