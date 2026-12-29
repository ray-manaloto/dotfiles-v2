#!/usr/bin/env bash
# Check the effective Git and hk configuration without running a hook.
# Usage: git-hooks-effective.sh [--all-worktrees] [checkout ...]
set -euo pipefail
unset CDPATH

# Discard a calling hook's repository location, but keep its command-scope
# settings so Git sees the same effective hooks here as on the command line.
local_vars=$(git rev-parse --local-env-vars)
for var in $local_vars; do
	case $var in
	GIT_CONFIG_COUNT | GIT_CONFIG_PARAMETERS) continue ;;
	esac
	unset "$var"
done
if [[ ${HK:-1} == 0 ]]; then
	echo "FAIL git-hooks-effective: HK=0 disables the managed hk hooks" >&2
	exit 1
fi

# Compare the commands as Git parses them. A named hook can run a no-op.
config_dir=$(cd "$(dirname "$0")/.." && pwd -P)
managed=$(mise -C / config get --file "$config_dir/conf.d/dotfiles.toml" 'dotfiles."~/.gitconfig/hk".block')
if [[ ! -r "$config_dir/assets/hooks/review-receipt.py" ]]; then
	echo "FAIL git-hooks-effective: cannot read the managed review-pre-push hook" >&2
	exit 1
fi

# A checkout with core.bare=true also reports "bare". Skip it only when
# Git places us inside the Git directory itself.
inside_git_dir() {
	[[ $(git rev-parse --is-inside-git-dir 2>/dev/null) == true ]]
}

# Keep Git warnings out of the path. Only classify errors on failure.
current_checkout() {
	local parent reason
	git rev-parse --show-toplevel 2>/dev/null && return 0
	reason=$(LC_ALL=C git rev-parse --show-toplevel 2>&1) || :
	case $reason in
	"fatal: not a git repository ("*)
		# Git also uses this error for an invalid .git directory.
		parent=$(pwd -P) || return 1
		while [[ -n $parent ]]; do
			if [[ -e $parent/.git || -L $parent/.git ]]; then
				shorten_home "FAIL git-hooks-effective: cannot resolve $parent/.git" >&2
				return 1
			fi
			parent=${parent%/*}
		done
		return 0
		;;
	"fatal: this operation must be run in a work tree"*)
		if inside_git_dir; then return 0; fi
		;;
	esac
	echo "FAIL git-hooks-effective: cannot resolve the current checkout" >&2
	return 1
}

# Emit the same NUL-delimited records as git worktree list, including the
# empty field that terminates each worktree.
checkouts() {
	local seed
	for seed in "$@"; do
		if ((all_worktrees)); then
			(cd -- "$seed" && git worktree list --porcelain -z) || return 1
		else
			printf 'worktree %s\0\0' "$seed"
		fi
	done
}

# Git failures are immediate. Give projects until the #920 rollout date to
# supply their hk.pkl hooks, even when the file defines no hooks at all.
fail_from=20270115
today=$(date +%Y%m%d)

shorten_home() {
	local text=$1
	if [[ -n ${HOME:-} && $HOME != / ]]; then
		text=${text//"$HOME"/\~}
	fi
	printf '%s\n' "$text"
}

fail() {
	shorten_home "FAIL git-hooks-effective: $dir: $*" >&2
	failed=1
}

missing() {
	if ((today < fail_from)); then
		shorten_home "WARN: git-hooks-effective: $dir: $* (fails from 2027-01-15)"
		warnings=$((warnings + 1))
	else
		fail "$@"
	fi
}

# Plan an empty push without network access, push input or a local HEAD.
# hk reports skip_steps, profiles and disabled steps in the plan. A glob that
# matches no files in this probe is still eligible on a real commit.
plan_hook() {
	NO_COLOR=1 hk run "$1" --plan --json --from-ref HEAD \
		--to-ref 0000000000000000000000000000000000000000 </dev/null |
		jq -ers --arg event "$1" '
			select(length == 1) | .[0] | select(.hook == $event) |
			.steps | select(type == "array") |
			if length == 0 then "empty"
			elif any(.[]; .status == "included" or any(.reasons[]; .kind == "filter_no_match")) then "active"
			else "disabled" end'
}

skip_hooks() {
	NO_COLOR=1 hk config dump --json |
		jq -ers 'select(length == 1) | .[0].skip_hooks | select(type == "array") | " " + join(" ") + " "'
}

# Skip hk's generic error wrappers. Don't print the Pkl source excerpt or trace.
settings_error() {
	sed -En '
		s/^[[:space:]]+//
		/^$/d
		/^(Error: Failed to load configuration|Caused by:|Error output:)$/d
		/^([0-9]+: )?Failed to (read config file:|evaluate Pkl config( at |$))/d
		s#/(home|Users)/[^/[:space:]]+#~#g
		p
		q'
}

check_checkout() {
	local version hook event listed expected actual keys skipped detail plan
	if ! version=$(git --version) || [[ ! $version =~ ^git\ version\ ([0-9]+)\.([0-9]+) ]] ||
		((BASH_REMATCH[1] < 2 || (BASH_REMATCH[1] == 2 && BASH_REMATCH[2] < 54))); then
		fail "config-based hooks require Git 2.54+ (found $version)"
		return
	fi
	if [[ $(git rev-parse --is-inside-work-tree 2>/dev/null) != true ]]; then
		fail "not a Git worktree"
		return
	fi
	for hook in hk-pre-commit hk-pre-push review-pre-push; do
		event=${hook#*-}
		# Disabled entries have an extra tab-separated field. A hook from
		# the hookdir or a local hook with the same name doesn't count.
		if ! listed=$(git hook list --show-scope "$event") ||
			! grep -qxE "(global|system)"$'\t'"$hook" <<<"$listed"; then
			fail "no enabled global $hook"
		elif ! expected=$(git config --file - --get "hook.$hook.command" <<<"$managed") ||
			! actual=$(git config --get "hook.$hook.command") ||
			[[ $actual != "$expected" ]]; then
			fail "$hook command differs from the managed global hook"
		fi
	done
	# Git applied command-scope settings above. Check persistent checkout
	# overrides separately, including config.worktree. Never print commands.
	if ! keys=$(git config --show-scope --name-only --list |
		awk '$1 ~ /^(local|worktree)$/ && $2 ~ /^(hook\.|core\.hookspath$)/ {print $2}'); then
		fail "cannot read Git configuration"
	elif [[ -n $keys ]]; then
		fail "repo-local keys override the managed hooks: ${keys//$'\n'/ }"
	fi

	if [[ ! -f hk.pkl && ! -f .config/hk.pkl ]]; then
		missing "no hk.pkl or .config/hk.pkl"
		return
	fi
	# hk chooses the effective file (including hk.local.pkl) separately in each
	# checkout. The planner still lists hooks suppressed through skip_hooks.
	if ! skipped=$(skip_hooks 2>&1); then
		# The generic home pattern would only match part of a nested or spaced name.
		detail=$(shorten_home "$skipped")
		detail=$(settings_error <<<"$detail")
		fail "cannot load hk settings${detail:+: $detail} (run hk validate in this checkout)"
		return
	fi
	# jq emits a space-delimited list after any diagnostics, even for no skips.
	skipped=${skipped##*$'\n'}
	for event in pre-commit pre-push; do
		if [[ $skipped == *" $event "* ]]; then
			fail "hk skips $event"
			continue
		fi
		if plan=$(plan_hook "$event" 2>&1); then
			# The last line is jq's verdict, after any diagnostics from hk.
			case ${plan##*$'\n'} in
			active) ;;
			empty) missing "hk $event has no steps" ;;
			*) fail "hk $event has no enabled steps" ;;
			esac
		elif [[ $plan == *"Hook '$event' not found"* ]]; then
			missing "hk defines no $event hook"
		else
			fail "hk $event is disabled or cannot be planned (run hk validate in this checkout)"
		fi
	done
}

scan() {
	local start=$PWD dir="" field prior failed=0 warnings=0 count=0
	local -a seen=("")
	while IFS= read -r -d '' field; do
		case $field in
		'worktree '*) dir=${field#worktree } ;;
		bare)
			if (cd -- "$dir" 2>/dev/null && inside_git_dir); then dir=""; fi
			;;
		esac
		[[ -z $field && -n $dir ]] || continue
		# Git can still list a prunable checkout. An explicit path must exist.
		if ((all_worktrees)) && [[ ! -d $dir ]]; then continue; fi
		for prior in "${seen[@]}"; do
			[[ $dir != "$prior" ]] || continue 2
		done
		seen+=("$dir")
		count=$((count + 1))
		# mise shims select tools before Git or hk can process a directory flag.
		if ! cd -- "$dir" 2>/dev/null; then
			fail "not a Git worktree"
			continue
		fi
		check_checkout </dev/null
		cd -- "$start" || return 1
	done
	if ((count == 0)); then
		echo "SKIP: not inside a Git worktree"
	else
		echo "git-hooks-effective: checked $count checkout(s), $warnings warning(s)"
	fi
	return "$failed"
}

all_worktrees=0
if [[ ${1:-} == --all-worktrees ]]; then
	all_worktrees=1
	shift
fi
if (($# == 0)); then
	top=$(current_checkout)
	if [[ -n $top ]]; then set -- "$top"; fi
	# Pre-push checks only its own checkout. Doctor also covers the guest roots.
	if [[ ${DOTFILES_DOCTOR_SCOPE:-full} != repo ]]; then
		for root in /project /workspace; do
			if [[ $root != "$top" && -e $root/.git ]]; then set -- "$@" "$root"; fi
		done
	fi
fi
checkouts "$@" | scan
