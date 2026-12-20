# shellcheck shell=sh
# Sourced by pitchfork run lines (config.toml) only after `command -v mise` has failed:
#   command -v mise >/dev/null || . "$HOME/.config/pitchfork/mise-missing.sh" || exit 78
# Prints why the job stops and the restore for this machine, then exits 78 (EX_CONFIG) so the
# job fails fast instead of `sh: mise: command not found` on every cron tick. Plain POSIX sh,
# no mise and no external commands beyond the shell. Restore steps: docs/mise-services.md
# "When mise is missing".
if [ -r "$HOME/.config/dotfiles-v2/vm-env.sh" ]; then
	mise_restore="from the Mac host run 'mise run vm:up' (host:mise-install puts the floor mise back at /usr/local/bin/mise)"
else
	mise_restore="Mac host: run 'bash ~/.config/mise/tasks/host/mise-install' from a terminal (plain bash, asks for the sudo password; it installs the floor mise at /usr/local/bin/mise with jdx's mise.run; see 'When mise is missing' in docs/mise-services.md)"
fi
echo "mise-missing: 'mise' is not on PATH ($PATH), so this scheduled job stops (exit 78). Restore: $mise_restore" >&2
exit 78
