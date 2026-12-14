#!/usr/bin/env bash
# Runs INSIDE one environment (Mac host, pc, the VM, a container or a proj-* guest) for tasks/py/live_proof.py.
# The engine prepends `LP_*` assignments (shell-quoted) and two tar.gz exports (head and base) as base64 here-documents,
# then pipes the whole script to `bash -s`. Nothing is synced: both exports unpack into one mktemp dir under /tmp (never
# under $HOME: mise walks the ancestors of the working directory and would load the real user config from there), the
# items run against them, one `LP|...` line per (ref, item) is printed, and the scratch dir is removed on exit.
#
# Output protocol (parsed by live_proof.py, which treats any missing line as "not proven"):
#   LP|<ref>|<kind>|<name>|<rc>|<seconds>|<message>   kind = check | task | doctor-failed ; rc = a number or `absent`/`nomode`
#   LPJ|<ref>|<base64 gzip of the `mise doctor project -J` JSON>   (full tier only)
#   LP-END|<number of LP lines>
set -u
: "${LP_RUN:?}" "${LP_CONTAINER:=0}" "${LP_CHECKS:=}" "${LP_TASKS:=}" "${LP_FULL:=0}" "${LP_FULL_CWD:=repo}"
G=unix/home/.config/mise
REAL_HOME=$HOME
case ${LP_RUN} in *[!0-9a-f]* | '') exit 97 ;; esac
S=$(mktemp -d "/tmp/lpg.${LP_RUN}.XXXXXX") || exit 97
cleanup() { cd / && rm -r -- "$S"; }
trap cleanup EXIT
case $S in /tmp/lpg.${LP_RUN}.??????) ;; *)
	trap - EXIT; exit 97
	;;
esac
case $S/ in "$REAL_HOME"/*) exit 97 ;; esac # never under $HOME: the ancestor walk would load the real user config
set -o pipefail
mkdir -p "$S/head" "$S/base" || exit 96
base64 -d <<'LP_HEAD_EXPORT' | tar -xz -C "$S/head" || exit 96
@HEAD_B64@
LP_HEAD_EXPORT
cp -RP "$S/head/." "$S/base/" || exit 96 # the base is the head with the differing paths overlaid (the export carries only the delta)
rm -f "$S"/base/.lp/check.*.sh
mkdir -p "$S/delta" || exit 96
base64 -d <<'LP_BASE_EXPORT' | tar -xz -C "$S/delta" || exit 96
@BASE_B64@
LP_BASE_EXPORT
# remove every path the delta touches (a symlink the head left there must not be written through), then overlay it
while IFS= read -r gone; do
	case $gone in '' | /* | *..*) continue ;; esac
	rm -rf -- "${S:?}/base/${gone}"
done <"$S/delta/.lp/deleted"
cp -RP "$S/delta/." "$S/base/" || exit 96

lines=0
emit() { # ref kind name rc secs msg
	lines=$((lines + 1))
	printf 'LP|%s|%s|%s|%s|%s|%s\n' "$1" "$2" "$3" "$4" "$5" "$6"
}
now() { date +%s; }
# bash 3.2 (the macOS /bin/bash) has no mapfile and trips set -u on empty arrays: every array here is non-empty by construction.
cenv=(LP_NOP=1)
[ "${LP_CONTAINER}" = 1 ] && cenv=(container=docker)
lp_wait() { # pid seconds: waits for the item; a hang is killed and reported as rc 124 (a failure, not "unreachable")
	local w
	(sleep "$2" && kill -9 "$1" 2>/dev/null) >/dev/null 2>&1 </dev/null & # off the transport's pipe: an orphan sleep must not hold the session open
	w=$!
	wait "$1"
	rc=$?
	kill "$w" 2>/dev/null
	wait "$w" 2>/dev/null
	[ "$rc" -eq 137 ] && rc=124
	return 0
}
first_line() { # file: the first 240 characters of the output, newlines and the field separator flattened
	head -c 240 "$1" 2>/dev/null | tr '|\r\n' '   '
}

for ref in head base; do
	cfg="$S/$ref/$G"
	# Same resolution for every item: the export's global config replaces the user's (the mechanism gate:pc and CI use).
	benv=("MISE_CONFIG_DIR=$cfg" "MISE_TRUSTED_CONFIG_PATHS=$S/$ref" MISE_OFFLINE=1 MISE_AUTO_INSTALL=0 MISE_NOT_FOUND_AUTO_INSTALL=0)
	for n in ${LP_CHECKS}; do
		f="$S/$ref/.lp/check.$n.sh"
		if [ ! -f "$f" ]; then
			emit "$ref" check "$n" absent 0 ""; continue
		fi
		t0=$(now)
		(
			cd "$S/$ref" || exit 99
			exec env "${cenv[@]}" "${benv[@]}" bash -e "$f"
		) >"$S/out.$ref.check.$n" 2>&1 </dev/null &
		lp_wait $! 300
		emit "$ref" check "$n" "$rc" $(($(now) - t0)) "$(first_line "$S/out.$ref.check.$n")"
	done
	# LP_TASKS: one `name|mode|args|inputs` per line, declared by the engine's own tree (never by the ref under test).
	while IFS='|' read -r tname tmode targs tinputs; do
		[ -n "${tname}" ] || continue
		tfile="$cfg/tasks/bootstrap/$tname"
		if [ ! -f "$tfile" ]; then
			emit "$ref" task "$tname" absent 0 ""; continue
		fi
		t0=$(now)
		case $tmode in
		check) # the task's own read-only flag, through mise so usage parses it (a bare `bash task --check` would not)
			(cd "$S/$ref" && exec env "${cenv[@]}" "${benv[@]}" mise run "bootstrap:$tname" ${targs:+$targs}) >"$S/out.$ref.task.$tname" 2>&1 </dev/null &
			lp_wait $! 300
			;;
		scratch-home) # no read-only flag: run with a throwaway HOME that links only the declared inputs
			H="$S/home.$ref.$tname"
			mkdir -p "$H"
			for rel in ${tinputs//,/ }; do
				case $rel in /* | *..*) continue ;; esac # inputs are relative to $HOME and never climb out of it
				[ -e "$REAL_HOME/$rel" ] || continue
				mkdir -p "$H/$(dirname "$rel")"
				cp -R "$REAL_HOME/$rel" "$H/$rel" # a copy: a task that writes its input must not write the real one
			done
			(
				cd "$S/$ref" || exit 99
				eval "$(env "${benv[@]}" mise env --shell bash 2>/dev/null)"
				exec env "${cenv[@]}" "${benv[@]}" HOME="$H" bash "$tfile"
			) >"$S/out.$ref.task.$tname" 2>&1 </dev/null &
			lp_wait $! 300
			;;
		*)
			emit "$ref" task "$tname" nomode 0 "no check mode declared"
			continue
			;;
		esac
		emit "$ref" task "$tname" "$rc" $(($(now) - t0)) "$(first_line "$S/out.$ref.task.$tname")"
	done <<<"${LP_TASKS}"
	if [ "${LP_FULL}" = 1 ]; then
		t0=$(now)
		wd="$S/$ref"
		if [ "${LP_FULL_CWD}" = empty ]; then
			wd="$S/empty.$ref"
			mkdir -p "$wd"
		fi
		(cd "$wd" && exec env "${cenv[@]}" "${benv[@]}" mise doctor project -J) >"$S/out.$ref.doctor.json" 2>"$S/out.$ref.doctor.err" </dev/null
		rc=$?
		if [ -s "$S/out.$ref.doctor.json" ]; then
			lines=$((lines + 1))
			printf 'LPJ|%s|%s\n' "$ref" "$(gzip -c "$S/out.$ref.doctor.json" | base64 | tr -d '\n')"
		fi
		emit "$ref" doctor-run "project" "$rc" $(($(now) - t0)) "$(head -c 200 "$S/out.$ref.doctor.err" | tr '|\r\n' '   ')"
	fi
done
printf 'LP-END|%s\n' "$lines"
