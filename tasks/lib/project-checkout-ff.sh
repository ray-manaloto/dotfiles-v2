#!/usr/bin/env bash
# Fast-forward a project guest's checkout (default /project) to origin/main, or leave it untouched.
# Runs inside the guest (container:sync --project pipes it to `bash -s`); tests run it on a scratch repo.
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

if ! GIT_TERMINAL_PROMPT=0 g fetch -q origin; then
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

changed="$(g status --porcelain --untracked-files=all | wc -l | tr -d ' ')"
if [[ ${changed} != 0 ]]; then
	say "skipped: dirty (${changed} files)"
	exit 0
fi

if ! g rev-parse --verify -q refs/remotes/origin/main >/dev/null; then
	say "skipped: origin/main does not exist"
	exit 0
fi
read -r ahead behind < <(g rev-list --left-right --count HEAD...origin/main)
if [[ ${ahead} != 0 ]]; then
	say "skipped: ${ahead} ahead${behind:+, ${behind} behind}"
	exit 0
fi
if [[ ${behind} == 0 ]]; then
	say "already current at $(short "${before}")"
	exit 0
fi

# merge overwrites an ignored file that the incoming commits track; that file is local state, so keep it.
clash="$(comm -12 <(g diff --name-only HEAD origin/main | sort) <(g ls-files --others --ignored --exclude-standard | sort) | wc -l | tr -d ' ')"
if [[ ${clash} != 0 ]]; then
	say "skipped: ${clash} ignored files would be overwritten"
	exit 0
fi

g merge --ff-only -q origin/main
after="$(g rev-parse HEAD)"
say "fast-forwarded main $(short "${before}") -> $(short "${after}") (${behind} commits)"
