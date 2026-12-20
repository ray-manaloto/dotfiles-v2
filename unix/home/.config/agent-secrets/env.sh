# shellcheck shell=sh
# Guest side of agent logins (docs/secrets.md). The host writes these files with `agents:secrets-write`
# into a folder each guest mounts read-only: /run/agent-secrets in containers, the VirtioFS share in the VM.
# On the Mac and pc hosts neither path exists, so this file does nothing there.
for _as_dir in /run/agent-secrets "/Volumes/My Shared Files/agent-secrets"; do
	[ -d "${_as_dir}" ] || continue
	# gh (and git, through `!gh auth git-credential`) use the guest's GitHub App token through the gh
	# wrapper in ~/.config/agent-secrets/bin, which reads gh-token at each call. Put it ahead of the mise
	# shims, moving it to the front when it is already listed: a nested VM shell inherits it, then
	# vm-env.sh puts the shims first again. Containers also set it in the image PATH and profile.d.
	if [ -x "${HOME:-/nonexistent}/.config/agent-secrets/bin/gh" ]; then
		_as_bin="${HOME}/.config/agent-secrets/bin"
		_as_rest=":${PATH}:"
		while :; do
			case "${_as_rest}" in
			*":${_as_bin}:"*) _as_rest="${_as_rest%%":${_as_bin}:"*}:${_as_rest#*":${_as_bin}:"}" ;;
			*) break ;;
			esac
		done
		_as_rest="${_as_rest#:}"
		_as_rest="${_as_rest%:}"
		PATH="${_as_bin}${_as_rest:+:${_as_rest}}"
		export PATH
	fi
	if [ ! -f "${_as_dir}/claude-oauth-token" ] || [ -L "${_as_dir}/claude-oauth-token" ] ||
		! _as_claude="$(cat "${_as_dir}/claude-oauth-token")" || [ -z "${_as_claude}" ]; then
		unset CLAUDE_CODE_OAUTH_TOKEN _as_claude
		echo "agent-secrets: missing, empty or unreadable Claude login" >&2
	else
		CLAUDE_CODE_OAUTH_TOKEN="${_as_claude}"
		unset _as_claude
		export CLAUDE_CODE_OAUTH_TOKEN
	fi
	# agy keeps a writable copy of its login and refreshes it there, so the delivered file is only a seed:
	# copy it when the guest has none, or when the seed changed (re-login), never on every shell.
	if [ "${DOTFILES_AGY_GUEST_LOGIN:-}" != 1 ] && [ -s "${_as_dir}/agy-oauth-token" ] && [ -n "${HOME:-}" ] && [ -w "${HOME}" ]; then
		_as_agy="${HOME}/.gemini/antigravity-cli"
		_as_sum="$( (sha256sum "${_as_dir}/agy-oauth-token" 2>/dev/null || shasum -a 256 "${_as_dir}/agy-oauth-token") | cut -c1-64)"
		if [ ! -s "${_as_agy}/antigravity-oauth-token" ] ||
			[ "$(cat "${_as_agy}/.agy-seed.sha256" 2>/dev/null)" != "${_as_sum}" ]; then
			(umask 077 && mkdir -p "${_as_agy}" && chmod 700 "${_as_agy}" &&
				cp "${_as_dir}/agy-oauth-token" "${_as_agy}/.antigravity-oauth-token.tmp" &&
				chmod 600 "${_as_agy}/.antigravity-oauth-token.tmp" &&
				mv -f "${_as_agy}/.antigravity-oauth-token.tmp" "${_as_agy}/antigravity-oauth-token" &&
				printf '%s\n' "${_as_sum}" >"${_as_agy}/.agy-seed.sha256") || true
		fi
		# macOS guests (the VM) would otherwise use the Keychain, and a Keychain save deletes the file.
		case "${_as_dir}" in /Volumes/*)
			AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1
			export AGY_CLI_FORCE_FILE_TOKEN_STORAGE
			;;
		esac
	fi
	# agy shows a theme picker and a pre-ticked "Terms of Service & Data Use" screen until its onboarding cache
	# marks onboarding complete; no setting or flag covers it (agy 1.6.1, #1070). That holds for the seeded login and
	# a guest's own login (DOTFILES_AGY_GUEST_LOGIN=1) alike. The data-sharing answer is saved with the Google
	# account, not here: skipping the screen keeps whatever the account holds (off per the owner ruling, read in
	# /config as Enable Telemetry) and stops a guest from offering the ticked box again. Nothing local can set or
	# read it. agy writes the file all-false on a fresh launch: rewrite it until both flags are true, then leave it
	# alone. The agy-guest-onboarding doctor check reports a guest that is not.
	if [ -n "${HOME:-}" ] && [ -w "${HOME}" ]; then
		_as_ob="${HOME}/.gemini/antigravity-cli/cache/onboarding.json"
		if ! grep -Eq '"onboardingComplete": *true' "${_as_ob}" 2>/dev/null ||
			! grep -Eq '"consumerOnboardingComplete": *true' "${_as_ob}" 2>/dev/null; then
			(umask 077 && mkdir -p "${HOME}/.gemini/antigravity-cli/cache" && rm -f "${_as_ob}.tmp" &&
				printf '%s\n' '{"consumerOnboardingComplete": true, "enterpriseOnboardingComplete": false, "onboardingComplete": true}' >"${_as_ob}.tmp" &&
				mv -f "${_as_ob}.tmp" "${_as_ob}") || true
		fi
	fi
	# Leak-gate patterns: tools read ~/.config/agents/private-patterns.txt (knowledge-base-v2 prototype/ship.py),
	# so link it to the delivered file. Never replace a real file or an existing link; the user-level doctor
	# check agent-private-patterns reports one that does not resolve to the delivered file.
	if [ -s "${_as_dir}/private-patterns" ] && [ -n "${HOME:-}" ] && [ -w "${HOME}" ]; then
		_as_pp="${HOME}/.config/agents/private-patterns.txt"
		if [ ! -e "${_as_pp}" ] && [ ! -L "${_as_pp}" ]; then
			(umask 077 && mkdir -p "${HOME}/.config/agents" && ln -s "${_as_dir}/private-patterns" "${_as_pp}") 2>/dev/null || true
		fi
	fi
	unset _as_dir _as_agy _as_sum _as_ob _as_bin _as_rest _as_pp
	return 0
done
unset _as_dir _as_agy _as_sum _as_ob _as_bin _as_rest _as_pp
