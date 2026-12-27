#!/usr/bin/env bash
# Check the effective Git and hk configuration without running a hook. Explicit
# checkout arguments limit the scan. Pre-push only judges the current checkout.
set -euo pipefail

# A caller inside a Git hook may have exported its own repository location.
local_vars=$(git rev-parse --local-env-vars)
for var in $local_vars; do unset "$var"; done
if [[ ${HK:-1} == 0 ]]; then
	echo "FAIL git-hooks-effective: HK=0 disables the managed hooks" >&2
	exit 1
fi

version=$(git --version)
if [[ ! $version =~ ^git\ version\ ([0-9]+)\.([0-9]+) ]] ||
	((BASH_REMATCH[1] < 2 || (BASH_REMATCH[1] == 2 && BASH_REMATCH[2] < 54))); then
	echo "git-hooks-effective: config-based hooks require Git 2.54+ (found $version)" >&2
	exit 1
fi

# Compare the commands as Git parses them. A named hook can run a no-op.
config_dir=$(cd "$(dirname "$0")/.." && pwd -P)
managed=$(mise -C / config get --file "$config_dir/conf.d/dotfiles.toml" 'dotfiles."~/.gitconfig/hk".block')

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
				echo "FAIL git-hooks-effective: cannot resolve $parent/.git" >&2
				return 1
			fi
			parent=${parent%/*}
		done
		;;
	"fatal: this operation must be run in a work tree"*) ;;
	*)
		echo "FAIL git-hooks-effective: cannot resolve the current checkout" >&2
		return 1
		;;
	esac
}

# Emit the same NUL-delimited records as git worktree list, including the
# empty field that terminates each worktree.
checkouts() {
	local seed
	if (($#)); then
		printf 'worktree %s\0\0' "$@"
		return
	fi
	if [[ -n $top ]]; then printf 'worktree %s\0\0' "$top"; fi
	[[ ${DOTFILES_DOCTOR_SCOPE:-full} != repo ]] || return 0
	# A full check from home still covers both guest checkouts.
	for seed in "$top" /project /workspace; do
		[[ -n $seed && -e $seed/.git ]] || continue
		git -C "$seed" worktree list --porcelain -z || return 1
	done
}

# Git failures are immediate. Give projects until the #920 rollout date to
# supply their hk.pkl hooks, even when the file defines no hooks at all.
fail_from=20270115
today=$(date +%Y%m%d)
fail() {
	echo "FAIL git-hooks-effective: $dir: $*" >&2
	failed=1
}

missing() {
	if ((today < fail_from)); then
		echo "WARN: git-hooks-effective: $dir: $* (fails from 2027-01-15)"
		warnings=$((warnings + 1))
	else
		fail "$@"
	fi
}

# Plan an empty push without network access, push input or a local HEAD.
# hk reports skip_steps, profiles and disabled steps in the plan. A glob that
# matches no files in this probe is still eligible on a real commit.
plan_hook() {
	NO_COLOR=1 hk --cd "$dir" run "$1" --plan --json --from-ref HEAD \
		--to-ref 0000000000000000000000000000000000000000 </dev/null |
		jq -ers --arg event "$1" '
			select(length == 1) | .[0] | select(.hook == $event) |
			.steps | select(type == "array") |
			if length == 0 then "empty"
			elif any(.[]; .status == "included" or any(.reasons[]; .kind == "filter_no_match")) then "active"
			else "disabled" end'
}

check_checkout() {
	local event listed expected actual keys skipped plan
	if [[ $(git -C "$dir" rev-parse --is-inside-work-tree 2>/dev/null) != true ]]; then
		fail "not a Git worktree"
		return
	fi
	for event in pre-commit pre-push; do
		# Disabled entries have an extra tab-separated field. A hook from
		# the hookdir or a local hook with the same name doesn't count.
		if ! listed=$(git -C "$dir" hook list --show-scope "$event") ||
			! grep -qxE "(global|system)"$'\t'"hk-$event" <<<"$listed"; then
			fail "no enabled global hk-$event"
		elif ! expected=$(git config --file - --get "hook.hk-$event.command" <<<"$managed") ||
			! actual=$(git -C "$dir" config --get "hook.hk-$event.command") ||
			[[ $actual != "$expected" ]]; then
			fail "hk-$event command differs from the managed global hook"
		fi
	done
	# Never print hook commands. Include config.worktree and included files,
	# excluding transient command-line settings from the caller.
	if ! keys=$(git -C "$dir" config --show-scope --name-only --list |
		awk '$1 ~ /^(local|worktree)$/ && $2 ~ /^(hook\.|core\.hookspath$)/ {print $2}'); then
		fail "cannot read Git configuration"
	elif [[ -n $keys ]]; then
		fail "repo-local keys override the managed hooks: ${keys//$'\n'/ }"
	fi

	if [[ ! -f $dir/hk.pkl && ! -f $dir/.config/hk.pkl ]]; then
		missing "no hk.pkl or .config/hk.pkl"
		return
	fi
	# hk chooses the effective file (including hk.local.pkl) separately in each
	# checkout. The planner still lists hooks suppressed through skip_hooks.
	if ! skipped=$(hk --cd "$dir" config dump --json 2>/dev/null | jq -er '.skip_hooks | join(" ")'); then
		fail "cannot load hk settings (run hk validate in this checkout)"
		return
	fi
	for event in pre-commit pre-push; do
		if [[ " $skipped " == *" $event "* ]]; then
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
	local dir="" field prior failed=0 warnings=0 count=0
	local -a seen=("")
	while IFS= read -r -d '' field; do
		case $field in
		'worktree '*) dir=${field#worktree } ;;
		bare) dir="" ;; # Backing repository of a linked worktree.
		esac
		[[ -z $field && -n $dir ]] || continue
		# Git can still list a prunable checkout. An explicit path must exist.
		if (($# == 0)) && [[ ! -d $dir ]]; then continue; fi
		for prior in "${seen[@]}"; do
			[[ $dir != "$prior" ]] || continue 2
		done
		seen+=("$dir")
		count=$((count + 1))
		check_checkout </dev/null
	done
	if ((count == 0)); then
		echo "SKIP: not inside a Git worktree"
	else
		echo "git-hooks-effective: checked $count checkout(s) with $version, $warnings warning(s)"
	fi
	return "$failed"
}

if (($# == 0)); then top=$(current_checkout); fi
checkouts "$@" | scan "$@"
