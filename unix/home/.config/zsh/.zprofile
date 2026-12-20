# /etc/zprofile has already run path_helper; restore our declared order.
if [[ -r "${ZDOTDIR:-$HOME/.config/zsh}/path.zsh" ]]; then
	source "${ZDOTDIR:-$HOME/.config/zsh}/path.zsh"
fi
if [[ -r "$HOME/.config/dotfiles-v2/vm-env.sh" ]]; then
	source "$HOME/.config/dotfiles-v2/vm-env.sh"
fi
# Warn (never block) when mise is not resolvable: scheduled jobs stop with exit 78 until it is restored.
# No external commands; the restore table is docs/mise-services.md "When mise is missing".
if ((! $+commands[mise])); then
	if [[ -n ${container:-} ]]; then
		_mise_restore="rebuild the container with 'mise run container:up'"
	elif [[ -r "$HOME/.config/dotfiles-v2/vm-env.sh" ]]; then
		_mise_restore="from the Mac host run 'mise run vm:up'"
	elif [[ -r "$HOME/.config/dotfiles-v2/pc-env.sh" ]]; then
		_mise_restore="from the Mac host run 'mise run pc:up'"
	else
		_mise_restore="Mac host: run 'GH_TOKEN=\"\$(gh auth token)\" sudo --preserve-env=GH_TOKEN /bin/bash ~/.config/mise/assets/mise-install.sh' (any GitHub token works in GH_TOKEN)"
	fi
	print -u2 -r -- "warning: 'mise' is not on PATH; mise tools, tasks and any scheduled jobs fail until it is restored. Restore: ${_mise_restore} (dotfiles-v2 docs/mise-services.md \"When mise is missing\")."
	unset _mise_restore
fi
