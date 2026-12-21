# shellcheck shell=bash
# Runs only inside a fresh development image. Keep setup output off the
# report stream. The stage exit codes distinguish setup from a red doctor.
set -euo pipefail
[[ ${container:-} == docker && $PWD == /workspace ]] || exit 10
export GIT_TERMINAL_PROMPT=0 MISE_YES=1 MISE_AUTO_INSTALL=0 MISE_NOT_FOUND_AUTO_INSTALL=0
url=https://github.com/ray-manaloto/dotfiles-v2.git
stage=10
trap 'exit "$stage"' ERR
{
	git init -q /workspace
	git remote add origin "$url"
	git fetch -q --no-tags origin "$1" "$2:refs/remotes/origin/main"
	# This is the guest's only checkout. Host checks expect it to be on main.
	git checkout -q -b main "$1"
	[[ $(git rev-parse HEAD) == "$1" ]]

	# The same Option A inputs as container:sync, without the live guest,
	# host-backed settings, credentials or background services.
	stage=11
	MISE_LOCKED=1 mise -E container,linux bootstrap --from "$url" --from-dir /workspace \
		--config-dir unix/home/.config/mise --only dotfiles,tools,task --force-dotfiles --yes
	mise -E container,linux -C "$HOME" run -q host:trust
	mise -C /workspace deps
	mise -E container,linux -C "$HOME" run -q codex:hook-trust --repair --managed-plugins-only
	stage=12
	[[ $(realpath "$HOME/.config/mise") == /workspace/unix/home/.config/mise ]]
	[[ $(git symbolic-ref --short HEAD) == main ]]
	[[ $(git rev-parse HEAD) == "$1" && $(git rev-parse origin/main) == "$2" ]]
} </dev/null >/dev/null
exec mise doctor project --json </dev/null
