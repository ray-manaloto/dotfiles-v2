# shellcheck shell=sh
export container=docker
if [ -r /run/tailscale/proxy-port ] && IFS= read -r _df_port </run/tailscale/proxy-port && [ -n "${_df_port}" ]; then
	export DOTFILES_TS_PROXY_PORT="${_df_port}"
fi
unset _df_port
export CLAUDE_CONFIG_DIR=/home/dev/.claude
export ZCODE_CREDENTIAL_SECRET_FILE=/home/dev/.zcode/v2/credential-secret
export MISE_DATA_DIR=/opt/mise
export MISE_CACHE_DIR=/opt/mise/cache
export MISE_ENV=container
export MISE_YES=1
export MISE_TRUSTED_CONFIG_PATHS="${DOTFILES_V2_ROOT:+${DOTFILES_V2_ROOT}:}/workspace:/project:/home/dev/.config/mise"
# vcpkg's CMake toolchain needs VCPKG_ROOT before mise runs (a bare cmake, a script, ssh). The docker
# image sets the same value for docker exec; `latest` is the symlink mise keeps to the newest install.
# An inherited VCPKG_ROOT that holds vcpkg.cmake is kept (a dangling one is replaced); a project
# mise.toml [env] still wins wherever mise resolves it.
if [ ! -f "${VCPKG_ROOT:-/nonexistent}/scripts/buildsystems/vcpkg.cmake" ] && [ -f "${MISE_DATA_DIR}/installs/github-microsoft-vcpkg-tool/latest/scripts/buildsystems/vcpkg.cmake" ]; then
	export VCPKG_ROOT="${MISE_DATA_DIR}/installs/github-microsoft-vcpkg-tool/latest"
fi
if [ -n "${BASH_VERSION:-}" ]; then
	export HISTFILE=/home/dev/.local/state/shell/bash_history
fi
_df_prepend_path() {
	_df_new="$1"
	if [ -n "${ZSH_VERSION:-}" ] && command -v emulate >/dev/null; then
		# Repeated prefix/suffix globs on a long PATH are slow in zsh. Split
		# explicitly since zsh started as sh has no tied path array. Keep empty fields.
		emulate zsh -c '
			local -a dirs
			dirs=("${(@s.:.)PATH}")
			_df_old="${(j.:.)${(@)dirs:#$1}}"
		'
	else
		_df_old=":${PATH}:"
		while :; do
			case "${_df_old}" in
			*":${_df_new}:"*) _df_old="${_df_old%%":${_df_new}:"*}:${_df_old#*":${_df_new}:"}" ;;
			*) break ;;
			esac
		done
		_df_old="${_df_old#:}"
		_df_old="${_df_old%:}"
	fi
	PATH="${_df_new}${_df_old:+:${_df_old}}"
}
if [ -d /usr/lib/llvm-23/bin ]; then
	_df_prepend_path /usr/lib/llvm-23/bin
fi
_df_prepend_path /usr/local/bin
# The agent-secrets gh wrapper goes first: it reads the rotating guest GitHub token at each call.
for _df_p in /home/dev/.local/bin /home/dev/.opencode/bin /opt/mise/shims /home/dev/.config/agent-secrets/bin; do
	_df_prepend_path "${_df_p}"
done
unset _df_p _df_new _df_old
unset -f _df_prepend_path
export PATH
# Per-guest host-backed state, ports and daemons (docker/ubuntu/guest-state.json). container:up passes the same values
# to the container; this file carries them to Tailscale SSH and other shells that do not inherit its launch env.
if [ -r /etc/dotfiles-v2-guest/env.sh ]; then
	# shellcheck source=/dev/null
	. /etc/dotfiles-v2-guest/env.sh
fi
if [ -r "${HOME}/.config/board/env.sh" ]; then
	# shellcheck source=/dev/null
	. "${HOME}/.config/board/env.sh"
fi
if [ -r "${HOME}/.config/agentsview/env.sh" ]; then
	# shellcheck source=/dev/null
	. "${HOME}/.config/agentsview/env.sh"
fi
