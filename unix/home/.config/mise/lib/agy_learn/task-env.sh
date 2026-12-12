# shellcheck shell=bash
# Shared by unix/home/.config/mise/tasks/learn/*: resolve lib_dir, repo_root,
# venv_py, and the agy_learn runner without mutating read-only exports.
# Sourced, not executed. Sets: lib_dir repo_root venv_py agy_learn_runner.
# shellcheck disable=SC2034 # variables here are read by the sourcing task

lib_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
repo_root="$(cd "${lib_dir}/../../../../.." && pwd -P)"
venv_py=""
agy_learn_runner=()

_agy_learn_dir_writable() {
	local dir="$1"
	[[ -d ${dir} ]] || return 1
	if ((EUID == 0)); then
		local mode=""
		# GNU stat first: on Linux `stat -f` is filesystem mode and prints text before failing.
		mode="$(stat -c '%a' "${dir}" 2>/dev/null)" || mode="$(stat -f '%Lp' "${dir}" 2>/dev/null || true)"
		[[ ${mode} =~ ^[0-7]+$ ]] || return 1
		if ((8#${mode} & 8#222)); then
			return 0
		fi
		return 1
	fi
	[[ -w ${dir} ]]
}

_agy_learn_home_mise_venv() {
	[[ -n ${HOME:-} ]] || return 1
	local link="${HOME}/.config/mise" resolved_mise="" owner_root=""
	[[ -L ${link} ]] || return 1
	resolved_mise="$(cd "${link}" 2>/dev/null && pwd -P)" || return 1
	owner_root="$(cd "${resolved_mise}/../../../.." 2>/dev/null && pwd -P || true)"
	[[ -n ${owner_root} && -d "${owner_root}/unix/home/.config/mise/lib/agy_learn" ]] || return 1
	if [[ -f "${owner_root}/.venv/bin/python" && -x "${owner_root}/.venv/bin/python" ]]; then
		venv_py="${owner_root}/.venv/bin/python"
		return 0
	fi
	return 1
}

_agy_learn_common_venv_for_dir() {
	local raw_dir="${1:-}" resolved_dir="" common_dir="" common_root=""
	[[ -n ${raw_dir} && -d ${raw_dir} ]] || return 1
	resolved_dir="$(cd "${raw_dir}" 2>/dev/null && pwd -P)" || return 1
	command -v git >/dev/null 2>&1 || return 1
	common_dir="$(env -u GIT_DIR -u GIT_WORK_TREE -u GIT_COMMON_DIR -u GIT_INDEX_FILE git -C "${resolved_dir}" rev-parse --git-common-dir 2>/dev/null || true)"
	[[ -n ${common_dir} ]] || return 1
	if [[ ${common_dir} == /* ]]; then
		common_root="$(cd "${common_dir}/.." 2>/dev/null && pwd -P || true)"
	else
		common_root="$(cd "${resolved_dir}/${common_dir}/.." 2>/dev/null && pwd -P || true)"
	fi
	if [[ -n ${common_root} && -f "${common_root}/.venv/bin/python" && -x "${common_root}/.venv/bin/python" ]]; then
		venv_py="${common_root}/.venv/bin/python"
		return 0
	fi
	return 1
}

_agy_learn_trusted_common_venv() {
	local raw_dir="${1:-}" resolved_dir="" git_dir="" common_dir="" common_root=""
	[[ -n ${raw_dir} && -d ${raw_dir} ]] || return 1
	resolved_dir="$(cd "${raw_dir}" 2>/dev/null && pwd -P)" || return 1
	command -v git >/dev/null 2>&1 || return 1
	git_dir="$(env -u GIT_DIR -u GIT_WORK_TREE -u GIT_COMMON_DIR -u GIT_INDEX_FILE git -C "${resolved_dir}" rev-parse --git-dir 2>/dev/null || true)"
	common_dir="$(env -u GIT_DIR -u GIT_WORK_TREE -u GIT_COMMON_DIR -u GIT_INDEX_FILE git -C "${resolved_dir}" rev-parse --git-common-dir 2>/dev/null || true)"
	[[ -n ${git_dir} && -n ${common_dir} ]] || return 1
	[[ ${git_dir} == /* ]] || git_dir="${resolved_dir}/${git_dir}"
	git_dir="$(cd "${git_dir}" 2>/dev/null && pwd -P || true)"
	[[ ${common_dir} == /* ]] || common_dir="${resolved_dir}/${common_dir}"
	common_dir="$(cd "${common_dir}" 2>/dev/null && pwd -P || true)"
	[[ -n ${git_dir} && -n ${common_dir} ]] || return 1
	[[ ${git_dir} != "${common_dir}" && ${git_dir} == "${common_dir}/worktrees/"* ]] || return 1
	common_root="$(cd "${common_dir}/.." 2>/dev/null && pwd -P || true)"
	[[ -n ${common_root} && ${common_root} != "${resolved_dir}" && ${common_root} != "${resolved_dir}"/* ]] || return 1
	[[ -d "${common_root}/unix/home/.config/mise/lib/agy_learn" && -f "${common_root}/pyproject.toml" ]] || return 1
	if [[ -f "${common_root}/.venv/bin/python" && -x "${common_root}/.venv/bin/python" ]]; then
		venv_py="${common_root}/.venv/bin/python"
		return 0
	fi
	return 1
}

_agy_learn_repo_root_venv() {
	if [[ -f "${repo_root}/.venv/bin/python" && -x "${repo_root}/.venv/bin/python" ]]; then
		venv_py="${repo_root}/.venv/bin/python"
		return 0
	fi
	# A .git-less export must never walk up into an ancestor directory's .git repository.
	if [[ -z ${DOTFILES_TRUSTED_ROOT:-} && -e "${repo_root}/.git" ]]; then
		_agy_learn_common_venv_for_dir "${repo_root}"
		return $?
	fi
	return 1
}

_agy_learn_venv_for_dir() {
	local raw_dir="${1:-}" resolved_dir="" toplevel=""
	[[ -n ${raw_dir} && -d ${raw_dir} ]] || return 1
	resolved_dir="$(cd "${raw_dir}" 2>/dev/null && pwd -P)" || return 1
	if [[ -f "${resolved_dir}/.venv/bin/python" && -x "${resolved_dir}/.venv/bin/python" ]]; then
		venv_py="${resolved_dir}/.venv/bin/python"
		return 0
	fi
	if command -v git >/dev/null 2>&1; then
		toplevel="$(env -u GIT_DIR -u GIT_WORK_TREE -u GIT_COMMON_DIR -u GIT_INDEX_FILE git -C "${resolved_dir}" rev-parse --show-toplevel 2>/dev/null || true)"
		if [[ -n ${toplevel} && -f "${toplevel}/.venv/bin/python" && -x "${toplevel}/.venv/bin/python" ]]; then
			venv_py="${toplevel}/.venv/bin/python"
			return 0
		fi
	fi
	_agy_learn_common_venv_for_dir "${resolved_dir}"
}

# Usage: agy_learn_init <task_name> <read-only|writable> [read_only_msg] [extra_repo_dir...]
agy_learn_init() {
	local task_name="$1"
	local mode="$2"
	local ro_msg=""
	shift 2
	if (($# > 0)); then
		ro_msg="$1"
		shift
	fi

	case "${mode}" in
	read-only | writable) ;;
	*)
		printf 'agy-learn %s: internal error: unknown mode %q\n' "${task_name}" "${mode}" >&2
		exit 1
		;;
	esac

	venv_py=""
	agy_learn_runner=()

	if [[ -n ${DOTFILES_TRUSTED_ROOT:-} ]]; then
		# Under DOTFILES_TRUSTED_ROOT, never accept --repo/--repo-root or an editable worktree's .venv.
		_agy_learn_repo_root_venv ||
			_agy_learn_home_mise_venv ||
			_agy_learn_trusted_common_venv "${DOTFILES_CALLER_DIR:-}" ||
			true
	else
		_agy_learn_repo_root_venv ||
			_agy_learn_venv_for_dir "${DOTFILES_CALLER_DIR:-}" ||
			_agy_learn_home_mise_venv ||
			true
		if [[ -z ${venv_py} ]]; then
			local candidate=""
			for candidate in "$@"; do
				if [[ -n ${candidate} ]] && _agy_learn_venv_for_dir "${candidate}"; then
					break
				fi
			done
		fi
	fi

	if [[ -n ${venv_py} ]]; then
		agy_learn_runner=("${venv_py}")
		return 0
	fi

	if [[ ${mode} == "read-only" ]]; then
		if [[ -n ${ro_msg} ]]; then
			printf '%s\n' "${ro_msg}" >&2
		else
			printf "agy-learn %s: missing .venv/bin/python; run 'mise deps uv' (refusing to mutate disk in read-only %s)\n" \
				"${task_name}" "${task_name}" >&2
		fi
		exit 1
	fi

	if [[ -n ${DOTFILES_TRUSTED_ROOT:-} ]] || ! _agy_learn_dir_writable "${repo_root}" || [[ ! -f "${repo_root}/pyproject.toml" ]]; then
		printf "agy-learn %s: missing .venv/bin/python in repo, caller, or common checkout; refusing uv run --project against read-only or trusted root %s (run 'mise deps uv' in the checkout)\n" \
			"${task_name}" "${repo_root}" >&2
		exit 1
	fi

	agy_learn_runner=(uv run --project "${repo_root}" --offline --locked --no-dev --quiet python)
}
