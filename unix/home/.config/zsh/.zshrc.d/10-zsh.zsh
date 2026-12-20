typeset -U fpath chpwd_functions precmd_functions
export ZSH_CACHE_DIR="${ZSH_CACHE_DIR:-$XDG_CACHE_HOME/zsh}"
export ZSH_COMPDUMP="$ZSH_CACHE_DIR/.zcompdump-$ZSH_VERSION"
HISTFILE="$XDG_STATE_HOME/zsh/history"
mkdir -p "${HISTFILE:h}" "$ZSH_CACHE_DIR" "$ZSH_CACHE_DIR/completions"
HISTSIZE=50000
SAVEHIST=10000
setopt HIST_IGNORE_DUPS HIST_IGNORE_SPACE SHARE_HISTORY

# Activate mise before refreshing zsh completions so `whence -p` checks real installed
# binary mtimes rather than symlinked shims.
# Every environment installs the root-owned /usr/local/bin/mise (doctor check mise-sanctioned-path).
_mise_bin="$(whence -p mise 2>/dev/null || true)"
if [[ -z $_mise_bin && -x /usr/local/bin/mise ]]; then
	_mise_bin="/usr/local/bin/mise"
fi
if [[ -n $_mise_bin && -x $_mise_bin ]]; then
	eval "$("$_mise_bin" activate zsh)"
fi
unset _mise_bin
# `mise activate` exports PATH as one scalar string, and `typeset -U path` only dedupes array assignments, so an entry
# mise adds up front (config.container.toml `env._.path`: /usr/lib/llvm-23/bin) repeats the one the inherited
# PATH already carries. Re-assigning the array re-applies the uniqueness; the precmd hook (added after mise's own)
# repeats it whenever mise's hook rewrites PATH. No external commands.
_df_dedupe_path() {
	typeset -gU path
	path=("${path[@]}")
}
_df_dedupe_path
autoload -Uz add-zsh-hook
add-zsh-hook precmd _df_dedupe_path

_df_refresh_zsh_comp() {
	local tool="$1" out="$ZSH_CACHE_DIR/completions/_$1" bin
	shift
	bin="$(whence -p "$tool" 2>/dev/null || true)"
	[[ -n $bin ]] || return 0
	if [[ ! -s $out || $bin -nt $out ]]; then
		local tmp
		tmp="$(mktemp "$out.XXXXXX")" || return 0
		if "$@" >"$tmp" 2>/dev/null && [[ -s $tmp ]]; then
			mv -f "$tmp" "$out"
		else
			rm -f "$tmp"
		fi
	fi
}
_df_refresh_zsh_comp mise mise completion zsh
_df_refresh_zsh_comp gh gh completion -s zsh
_df_refresh_zsh_comp hk hk completion zsh
_df_refresh_zsh_comp pitchfork pitchfork completion zsh
_df_refresh_zsh_comp fnox fnox completion zsh
unset -f _df_refresh_zsh_comp

if [[ $OSTYPE == darwin* && -d /opt/homebrew/share/zsh/site-functions ]]; then
	fpath=(/opt/homebrew/share/zsh/site-functions $fpath)
fi
for _df_comp_dir in "$ZSH_CACHE_DIR/completions" "$HOME/.oh-my-zsh/custom/completions" "$HOME/.docker/completions"; do
	[[ -d $_df_comp_dir ]] && fpath=("$_df_comp_dir" $fpath)
done
unset _df_comp_dir

export LS_COLORS="${LS_COLORS:-di=1;36:ln=35:so=32:pi=33:ex=31:bd=34;46:cd=34;43:su=30;41:sg=30;46:tw=30;42:ow=30;43}"
[[ $OSTYPE == darwin* ]] && export CLICOLOR=1
setopt AUTO_CD
autoload -Uz compinit up-line-or-beginning-search down-line-or-beginning-search
if [[ ${container:-} == docker || $OSTYPE == linux* ]]; then
	compinit -u -d "$ZSH_COMPDUMP"
else
	compinit -d "$ZSH_COMPDUMP"
fi
zstyle ':completion:*' menu select
zstyle ':completion:*' matcher-list 'm:{a-zA-Z}={A-Za-z}'
zle -N up-line-or-beginning-search
zle -N down-line-or-beginning-search
bindkey -e
bindkey '^[[A' up-line-or-beginning-search '^[OA' up-line-or-beginning-search
bindkey '^[[B' down-line-or-beginning-search '^[OB' down-line-or-beginning-search
