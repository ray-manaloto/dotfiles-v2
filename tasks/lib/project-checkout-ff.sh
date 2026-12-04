#!/usr/bin/env bash
# Fast-forward a project guest's checkout (default /project) to origin/main, or leave it untouched.
# Runs inside the guest (container:sync --project passes it to `bash -c`); tests run it on a scratch repo.
#
# It only ever runs `git fetch` and `git merge --ff-only`. It never resets, stashes or checks out, because
# agents' work lives in this checkout. Every outcome is one `project checkout:` line; a skip is not an error.
set -euo pipefail

dir="${1:-/project}"
g() { git -C "${dir}" -c core.hooksPath=/dev/null "$@"; }
say() { printf 'project checkout: %s\n' "$*"; }

before="$(g rev-parse --verify -q HEAD)" || {
	say "skipped: ${dir} has no commits"; exit 0
}
short() { printf '%.12s' "$1"; }

# Fetch main by name (never a cached tracking ref): if the remote lost main, this fails.
# The guest image has timeout; a host without it (the tests on macOS) fetches unbounded.
fetch() { GIT_TERMINAL_PROMPT=0 git -C "${dir}" -c core.hooksPath=/dev/null fetch -q --no-tags --no-prune --no-prune-tags origin "+refs/heads/main:refs/remotes/origin/main"; }
if command -v timeout >/dev/null; then
	fetched=false
	GIT_TERMINAL_PROMPT=0 timeout 120 git -C "${dir}" -c core.hooksPath=/dev/null fetch -q --no-tags --no-prune --no-prune-tags origin "+refs/heads/main:refs/remotes/origin/main" && fetched=true
else
	fetched=false
	fetch && fetched=true
fi
if [[ ${fetched} != true ]]; then
	say "skipped: fetch origin failed (still at $(short "${before}"))"
	exit 0
fi

branch="$(g symbolic-ref -q --short HEAD || true)"
if [[ ${branch} != main ]]; then
	say "skipped: on ${branch:+branch }${branch:-detached HEAD}"
	exit 0
fi

gitdir="$(g rev-parse --absolute-git-dir)"
for state in MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD rebase-merge rebase-apply BISECT_LOG; do
	if [[ -e ${gitdir}/${state} ]]; then
		say "skipped: ${state} in progress"
		exit 0
	fi
done

changed="$(g status --porcelain --untracked-files=all --ignore-submodules=none | wc -l | tr -d ' ')"
if [[ ${changed} != 0 ]]; then
	say "skipped: dirty (${changed} files)"
	exit 0
fi

# status hides edits to files flagged assume-unchanged (lowercase) or skip-worktree (S).
flags="$(g ls-files -v)"
hidden="$(printf '%s\n' "${flags}" | grep -c '^[a-zS] ' || true)"
if [[ ${hidden} != 0 ]]; then
	say "skipped: ${hidden} files hidden from status (assume-unchanged or skip-worktree)"
	exit 0
fi

# Pin the commit id of the fetched tracking ref: a local branch or tag named origin/main must not
# shadow it, and the ancestry check and the merge must use the same commit.
if ! upstream="$(g rev-parse --verify -q "refs/remotes/origin/main^{commit}")"; then
	say "skipped: origin/main does not exist"
	exit 0
fi
read -r ahead behind < <(g rev-list --left-right --count "HEAD...${upstream}")
if [[ ${ahead} != 0 ]]; then
	say "skipped: ${ahead} ahead${behind:+, ${behind} behind}"
	exit 0
fi
if [[ ${behind} == 0 ]]; then
	say "already current at $(short "${before}")"
	exit 0
fi

# --no-overwrite-ignore makes git itself refuse (atomically) to replace an ignored local file.
if ! refusal="$(g merge --ff-only --no-overwrite-ignore -q "${upstream}" 2>&1)"; then
	say "skipped: git refused the fast-forward: $(printf '%s' "${refusal}" | tr '\n' ' ' | cut -c1-200)"
	exit 0
fi
after="$(g rev-parse HEAD)"
say "fast-forwarded main $(short "${before}") -> $(short "${after}") (${behind} commits)"
