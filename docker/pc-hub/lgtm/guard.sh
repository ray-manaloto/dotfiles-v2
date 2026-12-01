#!/bin/sh
# pc Hub telemetry guard (dotfiles-v2 #285, D7): a one-shot that every telemetry service waits on
# (`service_completed_successfully`), so a direct `docker compose --profile telemetry up` fails closed
# when a Doppler-sourced secret file is missing, empty, short, a default, unsafe or reused. It prints only
# file names and reasons, never a value.
set -eu

fail=0
seen=""
for file in "$@"; do
	name=${file##*/}
	if [ ! -f "$file" ] || [ ! -r "$file" ]; then
		echo "telemetry-guard: ${name} is missing or unreadable" >&2
		fail=1
		continue
	fi
	value=$(cat "$file")
	if [ "${#value}" -lt 32 ]; then
		echo "telemetry-guard: ${name} is shorter than 32 characters" >&2
		fail=1
		continue
	fi
	case "$value" in
	*[!A-Za-z0-9._~+/=-]*)
		echo "telemetry-guard: ${name} has characters outside [A-Za-z0-9._~+/=-]" >&2
		fail=1
		continue
		;;
	esac
	lower=$(printf '%s' "$value" | tr '[:upper:]' '[:lower:]')
	# shellcheck disable=SC2016 # a literal ${ marks an unresolved reference
	case "$lower" in
	admin* | password* | changeme* | grafana* | *'${'*)
		echo "telemetry-guard: ${name} is a default or an unresolved reference" >&2
		fail=1
		continue
		;;
	esac
	case " $seen " in
	*" $value "*)
		echo "telemetry-guard: ${name} reuses another secret's value" >&2
		fail=1
		;;
	esac
	seen="$seen $value"
done
exit $((fail * 64))
