# shellcheck shell=bash
# Guest side of the first-run probe. Reads the repo tarball from $ZT_PROBE_TAR (the per-run archive the task uploaded).
# Everything lives under one private scratch dir per run (umask 077, mktemp -d): scratch HOME, scratch
# CLAUDE_CONFIG_DIR, env -i for claude. Never touches /home/dev state. The dir is removed on exit unless ZT_PROBE_KEEP=1.
# The trust step and every launch run in a disposable project fixture ($S/project, a git repo with no files whose owner-style origin lets host:trust trust it), never the
# guest's real /project checkout, so that checkout's .claude settings, hooks and MCP config are never loaded.
# ZT_PROBE_MISE, ZT_PROBE_CLAUDE_BIN and ZT_PROBE_SCREEN_SECS default to the guest's real paths and a 12 s first
# screen; tests point them at fakes.
set -u
umask 077
MISE=${ZT_PROBE_MISE:-/usr/local/bin/mise}
SECS=${ZT_PROBE_SCREEN_SECS:-12}
S=$(mktemp -d "${TMPDIR:-/tmp}/zt-probe-scratch.XXXXXXXX") || {
	echo "mktemp failed"; exit 2
}
if [ "${ZT_PROBE_KEEP:-0}" = 1 ]; then
	echo "SCRATCH_LEFT=$S"
else
	trap 'rm -rf "$S"' EXIT
fi
echo "SCRATCH=$S"
# host:trust grants Claude folder trust only to repos whose origin is an owner GitHub repo, so the fixture carries
# one (never fetched). Its real path is the key Claude looks up.
if ! { mkdir -p "$S/project" && git -C "$S/project" init -q &&
	git -C "$S/project" remote add origin https://github.com/ray-manaloto/zt-probe-fixture.git; }; then
	echo "project fixture failed"
	exit 2
fi
PROJECT=$(cd "$S/project" && pwd -P)
mkdir -p "$S/src" "$S/.config" "$S/.claude" "$S/.local/share" "$S/.local/state" "$S/.cache"
tar -x -C "$S/src" -f "${ZT_PROBE_TAR:?}" || {
	echo "tar failed"; exit 3
}
git -C "$S/src" init -q
ln -s "$S/src/home/.config/mise" "$S/.config/mise"
MENV=(
	"env"
	"-i"
	"PATH=/usr/local/bin:/usr/bin:/bin"
	"HOME=$S"
	"CLAUDE_CONFIG_DIR=$S/.claude"
	"XDG_CONFIG_HOME=$S/.config"
	"XDG_DATA_HOME=$S/.local/share"
	"XDG_STATE_HOME=$S/.local/state"
	"XDG_CACHE_HOME=$S/.cache"
	"MISE_DATA_DIR=$S/.local/share/mise"
	"MISE_STATE_DIR=$S/.local/state/mise"
	"MISE_CACHE_DIR=$S/.cache/mise"
	"MISE_CONFIG_DIR=$S/.config/mise"
	"MISE_ENV=container,linux"
	"MISE_YES=1"
	"MISE_AUTO_INSTALL=0"
	"MISE_NOT_FOUND_AUTO_INSTALL=0"
	"MISE_TRUSTED_CONFIG_PATHS=$S/src:$PROJECT:$S/.config/mise"
	"DOTFILES_V2_ROOT=$S/src"
)
cd "$S" || exit 4
echo "-- mise dot apply (scratch HOME)"
timeout 150 "${MENV[@]}" "$MISE" dot apply >"$S/apply.log" 2>&1 </dev/null
apply=$?
echo "apply exit=$apply"
tail -3 "$S/apply.log" | cut -c1-160
echo "-- managed keys in scratch settings.json"
jq -c '{tui, theme, model}' "$S/.claude/settings.json" 2>&1
echo "-- scratch .claude.json after apply"
jq -c '{hasCompletedOnboarding, projects: (.projects|keys?)}' "$S/.claude/.claude.json" 2>&1
echo "-- host:trust (scratch, in the project fixture)"
cd "$PROJECT" || exit 5
timeout 120 "${MENV[@]}" "$MISE" -C "$S/.config/mise" run -q host:trust </dev/null >"$S/trust.log" 2>&1
trust=$?
echo "trust exit=$trust"
tail -3 "$S/trust.log" | cut -c1-160
jq -c '{hasCompletedOnboarding, trusted: ((.projects//{})|with_entries(select(.value.hasTrustDialogAccepted==true))|keys)}' "$S/.claude/.claude.json" 2>&1
fixture_trusted=0
jq -e --arg p "$PROJECT" '.projects[$p].hasTrustDialogAccepted == true' "$S/.claude/.claude.json" >/dev/null 2>&1 && fixture_trusted=1
echo "-- launch claude (bootstrap-style: env -i, native binary) and capture first screen"
BIN=${ZT_PROBE_CLAUDE_BIN:-$HOME/.local/bin/claude}
[[ -f $BIN && -x $BIN ]] || {
	echo "Native Claude launcher unavailable. Run mise run bootstrap:claude in the guest." >&2
	echo "VERDICT=RED"
	exit 1
}
strip() { sed -E 's/\x1b\[[0-9;?]*[a-zA-Z]//g; s/\x1b\][^\x07]*\x07//g; s/\x1b[()][A-Z0-9]//g' | tr -d '\r' | grep -v '^\s*$'; }
# The verdict reads the whole normalized capture (a prompt below line 24 or past column 150 still counts);
# only the excerpt printed below is truncated.
export SHELL=/bin/sh
# The scratch and binary paths reach the fixed `script -c` line through the environment, quoted there, so a
# path with spaces or shell metacharacters stays one word and is never parsed as shell.
export ZT_S="$S" ZT_BIN="$BIN"
# shellcheck disable=SC2016 # expands in script's $SHELL, from ZT_S and ZT_BIN
LAUNCH='stty rows 50 cols 140; env -i PATH=/usr/local/bin:/usr/bin:/bin HOME="$ZT_S" CLAUDE_CONFIG_DIR="$ZT_S/.claude" XDG_CONFIG_HOME="$ZT_S/.config" XDG_DATA_HOME="$ZT_S/.local/share" XDG_STATE_HOME="$ZT_S/.local/state" XDG_CACHE_HOME="$ZT_S/.cache" TERM=xterm-256color DISABLE_AUTOUPDATER=1 "$ZT_BIN"'
# `script -e` returns claude's own status; it is kept apart from the normalization. The capture ends by timeout
# (124) or a clean exit; any other status is a crash after (or before) the banner.
launch() {
	# stdin stays open past the timeout, so a healthy launch ends only by timeout (124), never by a stdin EOF.
	(sleep "$((SECS + 5))") | timeout "$((SECS + 3))" script -q -e -c "$LAUNCH" /dev/null >"$1.raw" 2>&1
	echo "${PIPESTATUS[1]}" >"$1.rc"
	strip <"$1.raw" >"$1"
}
launch "$S/screen1.txt"
launch "$S/screen2.txt"
verdict=GREEN
[ "$apply" = 0 ] && [ "$trust" = 0 ] || {
	verdict=RED
	echo "managed config or host:trust failed in scratch"
}
[ "$fixture_trusted" = 1 ] || {
	verdict=RED
	echo "project fixture not trusted after host:trust (no projects[$PROJECT].hasTrustDialogAccepted)"
}
for n in 1 2; do
	echo "-- launch $n first lines"
	head -3 "$S/screen$n.txt" | LC_ALL=C cut -c1-150
	flat=$(tr -d "[:space:]" <"$S/screen$n.txt")
	if printf "%s" "$flat" | grep -qiE "trustthisfolder|Choosethetextstyle|Welcometo.*Claude.*Let.sgetstarted|fullscreenrenderer|Autocompactnowdefaults|needauthentication"; then
		verdict=RED
		echo "launch $n: interstitial present"
	fi
	if ! printf "%s" "$flat" | grep -q "ClaudeCode"; then
		verdict=RED
		echo "launch $n: no REPL banner"
	fi
	rc=$(cat "$S/screen$n.txt.rc")
	case "$rc" in
	0 | 124) ;;
	*)
		verdict=RED
		echo "launch $n: exited $rc"
		;;
	esac
done
echo "VERDICT=$verdict"
echo "-- leak check: any mention of live state in scratch claude debug?"
ls /home/dev/.claude/.claude.json >/dev/null 2>&1 && stat -c 'live .claude.json mtime=%y' /home/dev/.claude/.claude.json
[ "$verdict" = GREEN ]
