#!/usr/bin/env bash
# Guest half of the remote gate legs (tasks/py/remote_gate_legs.py streams this file to
# `ssh <guest> bash -se -- <subcommand> ...`). Runs only inside the dotfiles-v2 Linux container.
#   prepare <scratch> <head> <basis>   clone shared objects, report cached|range|full
#   run <scratch> <head> <skip-steps> <basis> <focus>  install, then hk (comma-separated host-only steps skipped) and
#                                      repo doctor; <focus> is the merge base for a focused pytest run, or none
#   clean <scratch>                    remove this run's scratch directory
# `run` never exits non-zero because a leg failed: every leg writes its rc to <scratch>/results/result.txt and
# the caller decides. A non-zero exit means the script itself broke (a missing result is a failed gate).
set -euo pipefail

sub=${1:?subcommand}
shift

scratch_ok() {
	[[ $1 =~ ^\.cache/gate-remote\.[a-zA-Z0-9]{8}$ ]]
}

case $sub in
prepare)
	scratch=$1 head=$2 basis=$3
	scratch_ok "$scratch"
	cd "$scratch"
	if seed=$(git -C "$HOME/.config/mise" rev-parse --show-toplevel 2>/dev/null); then
		git clone -q --shared --no-checkout "$seed" repo
	else
		git init -q repo
	fi
	cd repo
	# A real GitHub origin, as in /workspace: the guest doctor's pr:ship preflight resolves it, and the
	# dev-root-literals check compares against refs/remotes/origin/main (it exits 0 uncompared without it).
	git remote remove origin 2>/dev/null || true
	git remote add origin https://github.com/ray-manaloto/dotfiles-v2.git
	if ! GIT_TERMINAL_PROMPT=0 git fetch -q --no-tags origin refs/heads/main:refs/remotes/origin/main; then
		echo "remote-legs: main fetch failed; checking available objects" >&2
	fi
	if git cat-file -e "$head^{commit}" 2>/dev/null; then
		transfer=cached
	elif [[ $basis != none ]] && git cat-file -e "$basis^{commit}" 2>/dev/null; then
		git update-ref refs/gate/basis "$basis"
		transfer=range
	else
		transfer=full
	fi
	echo "$transfer"
	;;
run)
	scratch=$1 head=$2 skip_steps=$3 basis=$4 focus=$5
	scratch_ok "$scratch"
	cd "$scratch"
	mkdir -p results
	result=$PWD/results/result.txt
	: >"$result"
	note() { printf '%s=%s\n' "$1" "$2" >>"$result"; }
	secs() { date +%s; }
	if [[ -f head.bundle ]]; then
		git -C repo fetch -q ../head.bundle HEAD
	fi
	git -C repo checkout -q --detach "$head"
	cd repo
	[[ $(git rev-parse HEAD) == "$head" ]]
	note head "$head"
	# Offline fallback (main fetch failed): the caller's merge base with its origin/main, now present because the
	# bundle is imported, is a valid comparison baseline for dev-root-literals.
	if ! git rev-parse -q --verify refs/remotes/origin/main >/dev/null && [[ $basis != none ]] &&
		git cat-file -e "$basis^{commit}" 2>/dev/null; then
		git update-ref refs/remotes/origin/main "$basis"
	fi
	export MISE_CONFIG_DIR="$PWD/unix/home/.config/mise" MISE_TRUSTED_CONFIG_PATHS="$PWD" MISE_YES=1
	# Do not discover home-level project config above this scratch checkout.
	export MISE_CEILING_PATHS="${PWD%/*}"
	export MISE_AUTO_INSTALL=0 MISE_NOT_FOUND_AUTO_INSTALL=0
	unset MISE_GLOBAL_CONFIG_FILE MISE_CONFIG_FILE PYTEST_ADDOPTS PYTEST_PLUGINS
	unset HK_SKIP_STEP HK_SKIP_STEPS HK_SKIP_HOOK HK_SKIP_HOOKS HK_EXCLUDE HK_FILE DOTFILES_DOCTOR_SCOPE CI
	unset DOTFILES_PYTEST_BASIS
	if [[ $focus != none ]]; then
		export DOTFILES_PYTEST_BASIS="$focus"
	fi
	# Install hooks can write home files. Give them a scratch home while reusing the guest's versioned
	# installs and downloads.
	export MISE_DATA_DIR="${MISE_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/mise}"
	export MISE_CACHE_DIR="${MISE_CACHE_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/mise}"
	mkdir -p ../install-home
	t0=$(secs)
	prep=0
	{
		env -u XDG_CONFIG_HOME -u XDG_DATA_HOME -u XDG_STATE_HOME -u XDG_CACHE_HOME \
			CARGO_HOME="${CARGO_HOME:-$HOME/.cargo}" RUSTUP_HOME="${RUSTUP_HOME:-$HOME/.rustup}" \
			HOME="$PWD/../install-home" mise install --locked &&
			mise exec -- mise deps uv &&
			mise exec -- mise deps bun
	} </dev/null >../results/prep.log 2>&1 || prep=$?
	note prep_rc "$prep"
	note prep_secs "$(($(secs) - t0))"
	if ((prep != 0)); then
		exit 0
	fi
	# Evidence that only the Mac-only step is excluded, and that no ambient hk setting filters the run.
	HK_SKIP_STEPS="$skip_steps" mise exec -- hk check --all --plan --json </dev/null >../results/plan.json 2>../results/plan.err || note plan_rc "$?"
	mise exec -- hk config get exclude --json </dev/null >../results/exclude.json 2>/dev/null || true
	mise exec -- hk config get skip_hooks --json </dev/null >../results/skip_hooks.json 2>/dev/null || true
	t0=$(secs)
	hk_rc=0
	HK_SKIP_STEPS="$skip_steps" mise run gate:slot -- mise exec -- hk check --all --junit-xml ../results/hk.xml \
		</dev/null >../results/hk.log 2>&1 || hk_rc=$?
	note hk_rc "$hk_rc"
	note hk_secs "$(($(secs) - t0))"
	# The doctor leg needs a baseline: origin/main and a merge base with it (dev-root-literals skips without).
	if git rev-parse -q --verify refs/remotes/origin/main >/dev/null && git merge-base HEAD origin/main >/dev/null 2>&1; then
		note baseline 1
	else
		note baseline 0
	fi
	t0=$(secs)
	doctor_rc=0
	DOTFILES_DOCTOR_SCOPE=repo mise exec -- mise doctor project </dev/null >../results/doctor.log 2>&1 || doctor_rc=$?
	note doctor_rc "$doctor_rc"
	note doctor_secs "$(($(secs) - t0))"
	# A failed `git status` must not read as clean: test its exit code, not just its (empty) output.
	status_rc=0
	status=$(git status --porcelain=v1 --untracked-files=all 2>../results/status.err) || status_rc=$?
	if ((status_rc == 0)) && [[ -z $status && $(git rev-parse HEAD) == "$head" ]]; then
		note clean 1
	else
		note clean 0
		printf 'status_rc=%s\n%s\n' "$status_rc" "$status" >../results/dirty.txt
	fi
	pytest_receipt=$(cat "$(git rev-parse --path-format=absolute --git-path dotfiles-local-pytest-v2)" 2>/dev/null || true)
	note pytest_receipt "$pytest_receipt"
	pytest_focused=$(cat "$(git rev-parse --path-format=absolute --git-path dotfiles-local-pytest-focused-v1)" 2>/dev/null || true)
	note pytest_focused "$pytest_focused"
	;;
clean)
	scratch=$1
	scratch_ok "$scratch"
	rm -rf -- "${HOME:?}/${scratch:?}"
	;;
*)
	echo "remote-legs-guest: unknown subcommand $sub" >&2
	exit 2
	;;
esac
