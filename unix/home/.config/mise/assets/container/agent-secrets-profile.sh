# shellcheck shell=sh
# Containers: the shared guest loader (Claude token export, agy login seed). See docs/secrets.md.
if [ -r "${HOME}/.config/agent-secrets/env.sh" ]; then
	# shellcheck source=/dev/null
	. "${HOME}/.config/agent-secrets/env.sh"
elif [ -s /run/agent-secrets/claude-oauth-token ]; then
	CLAUDE_CODE_OAUTH_TOKEN="$(cat /run/agent-secrets/claude-oauth-token)"
	export CLAUDE_CODE_OAUTH_TOKEN
fi
