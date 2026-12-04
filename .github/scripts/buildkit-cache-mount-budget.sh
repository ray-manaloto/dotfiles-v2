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
apt-lists)
	directory="$root/var/lib/apt/lists"
	find_args=(-maxdepth 1 -type f -name '*_*')
	;;
mise)
	directory="$root/opt/mise/cache/downloads-cas"
	find_args=(-type f
		\( -path "$directory/blobs/*"
		-or -path "$directory/pins/*/*.json"
		-or -path "$directory/urls/*.json" \))
	;;
uv)
	directory="$root/home/dev/.cache/uv"
	find_args=(-type f \( -path "$directory/archive-v0/*"
		-or \( -path "$directory/wheels-v*/*" \( -name '*.http' -o -name '*.rev' \) \) \))
	;;
*)
	printf 'unknown cache store: %s\n' "$store" >&2
	exit 2
	;;
esac

[[ $budget =~ ^(0|[1-9][0-9]*)$ ]] || {
	printf 'budget must be bytes: %s\n' "$budget" >&2; exit 2
}
mkdir -p "$directory"
if [[ $store == mise ]]; then
	mkdir -p "$directory/blobs" "$directory/pins" "$directory/urls"
elif [[ $store == uv ]]; then
	mkdir -p "$directory/archive-v0"
fi

measure_bytes() {
	find "$directory" "${find_args[@]}" -printf '%s\n' | awk '{ total += $1 } END { printf "%.0f\n", total + 0 }'
}

if [[ $store == mise ]]; then
	# Interrupted `.building-*` staging directories are never exported; drop them (and empty
	# hash directories) before measuring so they cannot push a store over budget.
	find "$directory/blobs" -mindepth 1 -maxdepth 1 -regextype posix-extended -type d ! -regex '.*/[0-9a-f]{64}' -exec find {} -depth -delete \;
	find "$directory/blobs" -mindepth 1 -maxdepth 1 -regextype posix-extended -type d -regex '.*/[0-9a-f]{64}' -empty -delete
fi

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
	apt-lists | mise | uv)
		# These cache formats are opaque; discard the whole store rather than
		# removing individual files that may be part of a logical entry.
		printf '::warning::cache-mount-budget %s over budget (%s > %s); store discarded\n' "$store" "$before" "$budget" >&2
		if [[ $store == apt-lists ]]; then
			find "$directory" "${find_args[@]}" -delete
		else
			find "$directory" -mindepth 1 -delete
		fi
		;;
	esac
fi

if [[ $store == mise ]]; then
	# Indexes do not identify reusable downloads without their content blobs.
	# Completed CAS blobs live at blobs/<blake3>/<filename>; `.building-*`
	# directories are interrupted staging entries and must not be exported.
	mkdir -p "$directory/blobs" "$directory/pins" "$directory/urls"
	valid_blob="$(find "$directory/blobs" -mindepth 2 -maxdepth 2 -regextype posix-extended -type f -regex '.*/[0-9a-f]{64}/[^/]+' -print -quit)"
	if [[ -z $valid_blob ]]; then
		find "$directory/pins" "$directory/urls" -mindepth 1 -type f -delete
	fi
elif [[ $store == uv ]]; then
	mkdir -p "$directory/archive-v0"
	# uv needs both an archive payload and a .http/.rev wheel record to reuse a download.
	# Remove both sides when either is absent so an incomplete exact hit cannot persist.
	archive_file="$(find "$directory/archive-v0" -type f -print -quit)"
	wheel_record="$(find "$directory" -type f -path "$directory/wheels-v*/*" \( -name '*.http' -o -name '*.rev' \) -print -quit)"
	if [[ -z $archive_file || -z $wheel_record ]]; then
		find "$directory/archive-v0" -mindepth 1 -delete
		find "$directory" -mindepth 1 -maxdepth 1 -type d -name 'wheels-v*' -exec find {} -mindepth 1 -delete \;
	fi
fi

after="$(measure_bytes)"
((after <= budget)) || {
	printf 'cache budget exceeded for %s: %s > %s\n' "$store" "$after" "$budget" >&2; exit 1
}
printf 'cache-mount-budget store=%s before_bytes=%s after_bytes=%s budget_bytes=%s\n' "$store" "$before" "$after" "$budget"
