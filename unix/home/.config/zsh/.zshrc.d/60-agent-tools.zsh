# OpenCode launches through `mise run opencode:paid` (fnox opencode-paid profile), so no shell
# function stands in front of it here.
if [[ -r "${HOME}/.config/board/env.sh" ]]; then
	. "${HOME}/.config/board/env.sh"
fi
if [[ -r "${HOME}/.config/agentsview/env.sh" ]]; then
	. "${HOME}/.config/agentsview/env.sh"
fi
