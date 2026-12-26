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
	# Every guest uses file-backed agy token storage (closes upstream #2802 on headless Linux and stops
	# the macOS VM from moving the file into the Keychain).
	AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1
	export AGY_CLI_FORCE_FILE_TOKEN_STORAGE
	# agy keeps a writable copy of its login and refreshes it there, so the delivered file is only a seed:
	# copy it when the guest has none, or when the seed changed (re-login), never on every shell.
	if [ -f "${_as_dir}/agy-oauth-token" ] && [ ! -L "${_as_dir}/agy-oauth-token" ] &&
		[ -s "${_as_dir}/agy-oauth-token" ] && [ -n "${HOME:-}" ] && [ -w "${HOME}" ]; then
		_as_agy="${HOME}/.gemini/antigravity-cli"
		_as_sum="$( (sha256sum "${_as_dir}/agy-oauth-token" 2>/dev/null || shasum -a 256 "${_as_dir}/agy-oauth-token" 2>/dev/null) | cut -c1-64)"
		if [ "${#_as_sum}" -eq 64 ] && { [ ! -s "${_as_agy}/antigravity-oauth-token" ] ||
			[ "$(cat "${_as_agy}/.agy-seed.sha256" 2>/dev/null)" != "${_as_sum}" ]; }; then
			(
				set +C
				umask 077
				mkdir -p "${_as_agy}" && chmod 700 "${_as_agy}" || exit 1
				# Serialize concurrent shells so an older staged seed cannot overwrite a newer rotation.
				exec 9>>"${_as_agy}/.agy-seed.lock" || exit 1
				if command -v flock >/dev/null 2>&1; then
					flock -w 10 9 || exit 1
				elif command -v lockf >/dev/null 2>&1; then
					lockf -s -t 10 9 || exit 1
				fi
				rm -f "${_as_agy}/.antigravity-oauth-token.tmp"
				_as_tmp="$(mktemp "${_as_agy}/.antigravity-oauth-token.XXXXXX")" || exit 1
				# Copy once, then hash the staged copy so token and .agy-seed.sha256 always match the same bytes.
				if ! cat "${_as_dir}/agy-oauth-token" >"${_as_tmp}" || ! [ -s "${_as_tmp}" ] || ! chmod 600 "${_as_tmp}"; then
					rm -f "${_as_tmp}"
					exit 1
				fi
				_as_wsum="$( (sha256sum "${_as_tmp}" 2>/dev/null || shasum -a 256 "${_as_tmp}" 2>/dev/null) | cut -c1-64)"
				if [ "${#_as_wsum}" -ne 64 ]; then
					rm -f "${_as_tmp}"
					exit 1
				fi
				# Re-check under the lock: a peer shell may have already installed this exact seed.
				if [ -s "${_as_agy}/antigravity-oauth-token" ] &&
					[ "$(cat "${_as_agy}/.agy-seed.sha256" 2>/dev/null)" = "${_as_wsum}" ]; then
					rm -f "${_as_tmp}"
					exit 0
				fi
				# Preserve an existing unseeded guest login (e.g. from pre-D324 DOTFILES_AGY_GUEST_LOGIN=1) before replacing it.
				if [ -s "${_as_agy}/antigravity-oauth-token" ] &&
					[ ! -e "${_as_agy}/.agy-seed.sha256" ] && [ ! -L "${_as_agy}/.agy-seed.sha256" ]; then
					_as_btmp="$(mktemp "${_as_agy}/.antigravity-oauth-token.pre-seed.XXXXXX")" || {
						rm -f "${_as_tmp}"
						exit 1
					}
					if ! cat "${_as_agy}/antigravity-oauth-token" >"${_as_btmp}" || ! chmod 600 "${_as_btmp}"; then
						rm -f "${_as_tmp}" "${_as_btmp}"
						exit 1
					fi
					_as_bak="${_as_agy}/antigravity-oauth-token.pre-seed"
					_as_mk=0
					if [ -e "${_as_bak}" ] || [ -L "${_as_bak}" ]; then
						_as_bak="$(mktemp "${_as_agy}/antigravity-oauth-token.pre-seed.XXXXXX")" || {
							rm -f "${_as_tmp}" "${_as_btmp}"
							exit 1
						}
						_as_mk=1
					fi
					if ! mv -f "${_as_btmp}" "${_as_bak}"; then
						rm -f "${_as_tmp}" "${_as_btmp}"
						[ "${_as_mk}" -eq 1 ] && rm -f "${_as_bak}"
						exit 1
					fi
				fi
				if [ -d "${_as_agy}/antigravity-oauth-token" ] || ! mv -f "${_as_tmp}" "${_as_agy}/antigravity-oauth-token"; then
					rm -f "${_as_tmp}"
					exit 1
				fi
				_as_stmp="$(mktemp "${_as_agy}/.agy-seed.sha256.XXXXXX")" || exit 1
				if [ -d "${_as_agy}/.agy-seed.sha256" ] || ! printf '%s\n' "${_as_wsum}" >"${_as_stmp}" ||
					! mv -f "${_as_stmp}" "${_as_agy}/.agy-seed.sha256" ||
					[ "$(cat "${_as_agy}/.agy-seed.sha256" 2>/dev/null)" != "${_as_wsum}" ]; then
					rm -f "${_as_stmp}"
					exit 1
				fi
				# agy 1.6.4 slottedTokenStorage prefers antigravity-oauth-token-unified whenever
				# antigravity-oauth-token-unified-session exists (ignoring antigravity-oauth-token).
				# Move the session flag first and then the unified token aside only when a seed is
				# installed (never on steady-state shells); if the session flag cannot be moved, stop
				# before moving the unified token. Never delete either file.
				for _as_u in "${_as_agy}/antigravity-oauth-token-unified-session" "${_as_agy}/antigravity-oauth-token-unified"; do
					if [ -e "${_as_u}" ] || [ -L "${_as_u}" ]; then
						_as_bak="${_as_u}.pre-seed"
						_as_mk=0
						if [ -e "${_as_bak}" ] || [ -L "${_as_bak}" ]; then
							_as_bak="$(mktemp "${_as_u}.pre-seed.XXXXXX" 2>/dev/null || true)"
							_as_mk=1
						fi
						if [ -n "${_as_bak}" ] && ! mv -f "${_as_u}" "${_as_bak}" 2>/dev/null && [ "${_as_mk}" -eq 1 ]; then
							rm -f "${_as_bak}" 2>/dev/null || true
						fi
						if [ -e "${_as_u}" ] || [ -L "${_as_u}" ]; then
							break
						fi
					fi
				done
			) || true
		fi
	fi
	# agy shows a theme picker and a pre-ticked "Terms of Service & Data Use" screen until its onboarding cache
	# marks onboarding complete; no setting or flag covers it (agy 1.6.1, #1070). The data-sharing answer is
	# saved with the Google account, not here: skipping the screen keeps whatever the account holds (off per
	# the owner ruling, read in /config as Enable Telemetry) and stops a guest from offering the ticked box
	# again. Nothing local can set or read it. agy writes the file all-false on a fresh launch: set the two
	# flags until both are true, then leave it alone. /usr/bin/python3 keeps every other key
	# (enterpriseOnboardingComplete included); without it the fixed three-key object is written. Each shell
	# writes its own mktemp file and renames it into place, so concurrent shells never share a temp file and
	# agy never reads a partial one. The agy-guest-onboarding doctor check reports a guest that is not complete.
	if [ -n "${HOME:-}" ] && [ -w "${HOME}" ]; then
		_as_obd="${HOME}/.gemini/antigravity-cli/cache"
		_as_ob="${_as_obd}/onboarding.json"
		if ! grep -Eq '"onboardingComplete": *true' "${_as_ob}" 2>/dev/null ||
			! grep -Eq '"consumerOnboardingComplete": *true' "${_as_ob}" 2>/dev/null; then
			(
				umask 077
				mkdir -p "${_as_obd}" && rm -f "${_as_ob}.tmp" &&
					_as_obt="$(mktemp "${_as_obd}/.onboarding.json.XXXXXX")" || exit 1
				if ! { [ -x /usr/bin/python3 ] && /usr/bin/python3 -I -B -c '
import json, sys
try:
	with open(sys.argv[1]) as f:
		data = json.load(f)
except (OSError, ValueError):
	data = {}
if not isinstance(data, dict):
	data = {}
data.setdefault("enterpriseOnboardingComplete", False)
data["consumerOnboardingComplete"] = True
data["onboardingComplete"] = True
with open(sys.argv[2], "w") as f:
	json.dump(data, f, indent=2)
	f.write("\n")
' "${_as_ob}" "${_as_obt}" 2>/dev/null; } &&
					! printf '%s\n' '{"consumerOnboardingComplete": true, "enterpriseOnboardingComplete": false, "onboardingComplete": true}' >"${_as_obt}"; then
					rm -f "${_as_obt}"
					exit 1
				fi
				mv -f "${_as_obt}" "${_as_ob}" || {
					rm -f "${_as_obt}"
					exit 1
				}
			) || true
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
	unset _as_dir _as_agy _as_sum _as_ob _as_obd _as_bin _as_rest _as_pp
	return 0
done
unset _as_dir _as_agy _as_sum _as_ob _as_obd _as_bin _as_rest _as_pp
