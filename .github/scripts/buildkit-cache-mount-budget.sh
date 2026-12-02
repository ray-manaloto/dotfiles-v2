#!/usr/bin/env bash
set -euo pipefail

store="${1:?usage: buildkit-cache-mount-budget.sh STORE ROOT BUDGET_BYTES}"
root="${2:?usage: buildkit-cache-mount-budget.sh STORE ROOT BUDGET_BYTES}"
budget="${3:?usage: buildkit-cache-mount-budget.sh STORE ROOT BUDGET_BYTES}"

case "$store" in
apt-main | apt-llvm)
	directory="$root/var/cache/apt/archives"
	find_args=(-maxdepth 1 -type f -name '*.deb')
	;;
mise)
	directory="$root/opt/mise/cache/downloads-cas"
	find_args=(-type f)
	;;
uv)
	directory="$root/home/dev/.cache/uv"
	find_args=(-type f)
	;;
*)
	printf 'unknown cache store: %s\n' "$store" >&2
	exit 2
	;;
esac

[[ $budget =~ ^[0-9]+$ ]] || {
	printf 'budget must be bytes: %s\n' "$budget" >&2; exit 2
}
mkdir -p "$directory"

measure_bytes() {
	find "$directory" "${find_args[@]}" -printf '%s\n' | awk '{ total += $1 } END { printf "%.0f\n", total + 0 }'
}

before="$(measure_bytes)"
if ((before > budget)); then
	case "$store" in
	apt-main | apt-llvm)
		kept=0
		while IFS=$'\t' read -r _modified size path; do
			if ((kept + size <= budget)); then
				kept=$((kept + size))
			else
				unlink -- "$path"
			fi
		done < <(find "$directory" "${find_args[@]}" -printf '%T@\t%s\t%p\n' | LC_ALL=C sort -t $'\t' -k1,1nr)
		;;
	mise | uv)
		# These cache formats are opaque; discard the whole store rather than
		# removing individual files that may be part of a logical entry.
		find "$directory" -mindepth 1 -delete
		;;
	esac
fi

after="$(measure_bytes)"
((after <= budget)) || {
	printf 'cache budget exceeded for %s: %s > %s\n' "$store" "$after" "$budget" >&2; exit 1
}
printf 'cache-mount-budget store=%s before_bytes=%s after_bytes=%s budget_bytes=%s\n' "$store" "$before" "$after" "$budget"
