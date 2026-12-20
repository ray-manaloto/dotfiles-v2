# shellcheck shell=sh
# Sourced by pitchfork run lines (config.toml) only after `command -v mise` has failed:
#   command -v mise >/dev/null || . "$HOME/.config/pitchfork/mise-missing.sh" || exit 78
# Prints why the job stops and the restore for this machine, then exits 78 (EX_CONFIG) so the
# job fails fast instead of `sh: mise: command not found` on every cron tick. Plain POSIX sh,
# no mise and no external commands beyond the shell. Restore steps: docs/mise-services.md
# "When mise is missing".
if [ -r "$HOME/.config/dotfiles-v2/vm-env.sh" ]; then
	mise_restore="from the Mac host run 'mise run vm:up' (reinstalls the pinned mise into /usr/local/bin with packslip)"
else
	mise_restore="Mac host: run 'GH_TOKEN=\"\$(gh auth token)\" sudo --preserve-env=GH_TOKEN /bin/bash ~/.config/mise/assets/mise-install.sh' (any GitHub token works in GH_TOKEN; it reinstalls the pinned mise into /usr/local/bin with packslip; see 'When mise is missing' in docs/mise-services.md)"
fi
echo "mise-missing: 'mise' is not on PATH ($PATH), so this scheduled job stops (exit 78). Restore: $mise_restore" >&2
exit 78
