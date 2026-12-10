#!/bin/sh
# Print the AI-credits cache (written by `mise run credits:collect`, read by
# `mise run credits:statusline --json` and the credits-stats mod).
# Missing cache -> empty stdout with exit 0: the provider parse reports it
# and the last good reading stays on screen. This helper never probes CLIs
# or the network; it only cats the local cache file.
cache="${XDG_STATE_HOME:-$HOME/.local/state}/dotfiles-v2/credits/cache.json"
if [ -r "$cache" ]; then
	cat "$cache" 2>/dev/null
fi
exit 0
