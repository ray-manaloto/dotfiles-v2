# shellcheck shell=bash
# Runs inside the guest, wrapping the bootstrap command supplied as arguments.
set -euo pipefail
if command -v cpp-core-container-mise-rollback >/dev/null 2>&1; then
	exec cpp-core-container-mise-rollback "$@"
fi
config="${HOME}/.config/mise"
if [[ -L ${config} || ! -e ${config} ]]; then
	exec "$@"
fi

# A sibling on the writable container layer permits atomic renames in both directions.
backup="$(mktemp -d "${HOME}/.config/.mise-rollback.XXXXXXXX")"
finish_bootstrap() {
	local rc=$?
	if [[ -e ${backup}/original ]]; then
		if [[ ${rc} == 0 ]]; then
			rm -rf -- "${backup:?}/original"
		else
			if [[ -L ${config} ]]; then
				unlink "${config}"
			elif [[ -e ${config} ]]; then
				mv -- "${config}" "${backup}/partial"
				echo "Partial bootstrap configuration retained at ${backup}/partial" >&2
			fi
			mv -- "${backup}/original" "${config}"
		fi
	fi
	[[ -e ${backup}/partial ]] || rmdir -- "${backup}"
	exit "${rc}"
}
trap finish_bootstrap EXIT
mv -- "${config}" "${backup}/original"
"$@"
