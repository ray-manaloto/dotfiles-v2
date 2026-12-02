#!/bin/bash
# Installed by the host and mounted read-only in each dotfiles-v2 JIT runner.
set -eu

deny() {
	echo 'Runner admission refused: unrecognized repository, actor, event or head.' >&2
	exit 1
}

[[ ${GITHUB_REPOSITORY:-} == ray-manaloto/dotfiles-v2 && ${GITHUB_REPOSITORY_ID:-} == 1467938345 ]] || deny
case "${GITHUB_ACTOR:-}:${GITHUB_ACTOR_ID:-}" in
'sortakool:1428022' | 'renovate[bot]:29139614') ;;
*) deny ;;
esac
case "${GITHUB_TRIGGERING_ACTOR:-}" in
'sortakool' | 'renovate[bot]') ;;
*) deny ;;
esac

[[ -r ${GITHUB_EVENT_PATH:-} && -f ${GITHUB_EVENT_PATH:-} ]] || deny
# Slurp so an empty input or multiple JSON documents cannot pass.
jq -se --arg event "${GITHUB_EVENT_NAME:-}" --arg actor "$GITHUB_ACTOR" \
	--arg actor_id "$GITHUB_ACTOR_ID" --arg ref "${GITHUB_REF:-}" '
	length == 1 and (.[0] |
		.repository.id == 1467938345 and .sender.login == $actor and
		(.sender.id | tostring) == $actor_id and
		if $event == "pull_request" then
			.pull_request.head.repo.id == .repository.id and
			.pull_request.base.repo.id == .repository.id and
			(.pull_request.user.id == 1428022 or .pull_request.user.id == 29139614)
		elif $event == "push" then
			$ref == "refs/heads/main" and .ref == $ref and .deleted == false
		elif $event == "workflow_dispatch" then
			($ref | startswith("refs/heads/"))
		else false end)
' "$GITHUB_EVENT_PATH" >/dev/null || deny

# The host claims the same directory when the idle deadline expires. Only
# the first mkdir can succeed in this single-job container's private home.
mkdir "${HOME:?}/.pc-gate-admission" || deny
