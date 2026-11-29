# shellcheck shell=bash
# Shared by tasks/api/{run,spend,stop,review,code}: resolve the checkout Python and the ledger CLI.
# Sourced, not executed. Sets: repo_root lib_dir venv_py ledger_cli caps_file.
# shellcheck disable=SC2034 # every variable here is read by the sourcing task

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../../../.." && pwd -P)"
lib_dir="${repo_root}/unix/home/.config/mise/lib"
caps_file="${repo_root}/unix/home/.config/mise/assets/api/caps.toml"
venv_py="${repo_root}/.venv/bin/python"
if [[ ! -x ${venv_py} ]] && command -v git >/dev/null 2>&1; then
	common_dir="$(git -C "${repo_root}" rev-parse --git-common-dir 2>/dev/null || true)"
	if [[ -n ${common_dir} ]]; then
		[[ ${common_dir} == /* ]] || common_dir="${repo_root}/${common_dir}"
		common_root="$(cd "${common_dir}/.." 2>/dev/null && pwd -P || true)"
		if [[ -n ${common_root} && -x "${common_root}/.venv/bin/python" ]]; then
			venv_py="${common_root}/.venv/bin/python"
		fi
	fi
fi
if [[ ! -x ${venv_py} ]]; then
	echo "api: missing .venv/bin/python; run 'mise deps uv'" >&2
	exit 1
fi
# usage-parity-ok: --state-dir tests point the CLI at a scratch ledger; tasks select it with XDG_STATE_HOME
ledger_cli=("${venv_py}" -I -B -c 'import sys; sys.path.insert(0, sys.argv[1]); from api_ledger.cli import main; raise SystemExit(main(sys.argv[2:]))' "${lib_dir}")
