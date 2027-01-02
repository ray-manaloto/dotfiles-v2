# shellcheck shell=bash
# Sourced by tasks that start a Python program of this checkout. Sets lib_dir, repo_root and venv_py; a linked worktree
# without its own .venv uses the one of the main checkout.
# shellcheck disable=SC2034 # read by the sourcing task

lib_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
repo_root="$(cd "${lib_dir}/../../../../.." && pwd -P)"
venv_py="${repo_root}/.venv/bin/python"
if [[ ! -x ${venv_py} ]] && command -v git >/dev/null 2>&1; then
	common_dir="$(git -C "${repo_root}" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
	if [[ -n ${common_dir} && -x "${common_dir}/../.venv/bin/python" ]]; then
		venv_py="$(cd "${common_dir}/.." && pwd -P)/.venv/bin/python"
	fi
fi

# need_venv <task>: stop with one message when neither checkout has a venv.
need_venv() {
	if command -v cpp-core-venv >/dev/null 2>&1; then
		cpp-core-venv need "$1" "${repo_root}" || exit 1
		return
	fi
	[[ -x ${venv_py} ]] && return
	echo "$1: missing .venv/bin/python; run 'mise deps uv'" >&2
	exit 1
}
