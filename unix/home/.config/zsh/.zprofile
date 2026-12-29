# Herdr seeds /tmp when it captures a Linux login for an implicit server start.
# Leave the default unset so each tab can choose its own scratch space (#1588).
if [[ $OSTYPE == linux* && -n ${HC_LOGIN_CAPTURE:-} && ${TMPDIR:-} == /tmp ]]; then
	unset TMPDIR
fi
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
		_mise_restore="Mac host: run 'bash ~/.config/mise/tasks/host/mise-install' (plain bash; asks for the sudo password)"
	fi
	print -u2 -r -- "warning: 'mise' is not on PATH; mise tools, tasks and any scheduled jobs fail until it is restored. Restore: ${_mise_restore} (dotfiles-v2 docs/mise-services.md \"When mise is missing\")."
	unset _mise_restore
fi
