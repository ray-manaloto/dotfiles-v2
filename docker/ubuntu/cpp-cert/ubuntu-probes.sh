#!/usr/bin/env bash
#MISE description="In-container Ubuntu 26.10 C++26 core certification probes (A-V core)"
#USAGE flag "--only <ids>" help="Run only these check IDs or section prefixes (e.g. A3,DB,C4)"
#USAGE flag "--probes <dir>" help="Directory containing probe source fixtures"
#USAGE flag "--json-out <file>" help="Optional path inside container to write JSON summary"
# `cond && res PASS ... || res FAIL ...` is intentional: res returns 0 and increments counters.
# shellcheck disable=SC2015
set -uo pipefail

export MISE_AUTO_INSTALL=0
export MISE_NOT_FOUND_AUTO_INSTALL=0
export PYTHONDONTWRITEBYTECODE=1

probes="${usage_probes:-${PROBES:-}}"
only_raw="${usage_only:-${ONLY:-}}"
json_out="${usage_json_out:-${JSON_OUT:-}}"

while [[ $# -gt 0 ]]; do
	case "$1" in
	--probes)
		[[ $# -ge 2 ]] || {
			echo "ubuntu-probes: --probes requires a value" >&2
			exit 2
		}
		probes="$2"
		shift 2
		;;
	--only)
		[[ $# -ge 2 ]] || {
			echo "ubuntu-probes: --only requires a value" >&2
			exit 2
		}
		only_raw="$2"
		shift 2
		;;
	--json-out)
		[[ $# -ge 2 ]] || {
			echo "ubuntu-probes: --json-out requires a value" >&2
			exit 2
		}
		json_out="$2"
		shift 2
		;;
	*)
		echo "ubuntu-probes: unknown argument '$1'" >&2
		exit 2
		;;
	esac
done

[[ -d ${probes} ]] || {
	echo "cert: --probes <dir> is required" >&2
	exit 2
}

[[ -z ${only_raw} || ${only_raw} =~ ^[A-Z]+[0-9]*(,[A-Z]+[0-9]*)*$ ]] || {
	echo "ubuntu-probes: use comma-separated IDs or sections with --only (e.g. A3,DB,C4)" >&2
	exit 2
}
only=",${only_raw},"
reported=","
L="${CLANGXX:-clang++-23}"
G="${GXX:-g++-16}"
CLANGD="${CLANGD:-$(command -v clangd || true)}"
BUILD_DIR="${BUILD_DIR:-/build}"
EXPECT_DIGEST="${EXPECT_DIGEST:-}"
IMAGE_BASE="${IMAGE_BASE:-}"
HOST_BINFMT_X86="${HOST_BINFMT_X86:-no}"
HOST_ARCH="${HOST_ARCH:-unknown}"
ARCH="$(uname -m)"
probe_target="${CERT_TARGET:-local}"
if [[ ${probe_target} == local && $(uname -r) == *linuxkit* ]]; then
	probe_target=mac
fi
HOST_THREADS="${HOST_THREADS:-}"
HK='[host kernel]'

PROBE="$(mktemp -d /tmp/certify-ubuntu.XXXXXX)"
V4_TMP=""
# shellcheck disable=SC2329
cleanup() {
	rm -rf "${PROBE}"
	[[ -n ${V4_TMP} ]] && rm -rf "${V4_TMP}"
}
trap cleanup EXIT
if [[ -n ${json_out} && ${json_out} != /* ]]; then
	json_out="${PWD}/${json_out}"
fi
cp -R "${probes}"/. "${PROBE}"/
cd "${PROBE}" || exit 2

pass_cnt=0
fail_cnt=0
na_cnt=0
results_jsonl="${PROBE}/results.jsonl"
: >"${results_jsonl}"

want() {
	# Match the entire ID or its section. R1 must not select R10.
	[[ ${only} == ",," || ${only} == *",$1,"* || ${only} == *",${1%%[0-9]*},"* ]]
}

res() {
	local id="$1" st="$2" msg="$3" ev
	reported+="${id},${id%%[0-9]*},"
	ev="$(printf '%s' "${msg}" | tr '\n\t' '  ' | tr -s ' ' | cut -c1-240)"
	printf '%-5s %-4s %s\n' "${id}" "${st}" "${ev}"
	printf '%s\t%s\t%s\n' "${id}" "${st}" "${ev}" >>"${results_jsonl}"
	case "${st}" in
	PASS) pass_cnt=$((pass_cnt + 1)) ;;
	FAIL) fail_cnt=$((fail_cnt + 1)) ;;
	N/A) na_cnt=$((na_cnt + 1)) ;;
	esac
	return 0
}

ver_ge() {
	[[ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" == "$2" ]]
}

# Output of probes/cmake/m: `import std` plus a call into the named module probe_mod (FILE_SET CXX_MODULES).
CMAKE_PROBE_OK="import std ok; probe_mod 42"

cmake_probe() {
	local cxx="$1" tag="$2" flags="${3:-}"
	local b="${PROBE}/cm_${tag}"
	rm -rf "${b}"
	timeout 300 cmake -S "${PROBE}/cmake" -B "${b}" -G Ninja \
		-DCMAKE_CXX_COMPILER="${cxx}" -DCMAKE_CXX_FLAGS="${flags}" >"${b}.log" 2>&1 &&
		timeout 300 cmake --build "${b}" >>"${b}.log" 2>&1 &&
		timeout 30 "${b}/m" 2>&1
}

san_fires() {
	local cxx="$1" san="$2" needle="$3" tag="$4" flags="${5:-}" src="${6:-${PROBE}/san.cpp}"
	local exe="${PROBE}/s_${san}_${tag}"
	# shellcheck disable=SC2086
	"${cxx}" -g -std=c++26 ${flags} -fsanitize="${san}" "${src}" -o "${exe}" >"${exe}.log" 2>&1 || return 2
	local out i n=1 san_rc=0
	[[ ${san} == "thread" ]] && n=3
	for ((i = 1; i <= n; i++)); do
		san_rc=0
		out="$(ASAN_OPTIONS=detect_leaks=0 timeout 60 "${exe}" 2>&1)" || san_rc=$?
		[[ ${san_rc} -ne 124 && ${out} == *"${needle}"* ]] && return 0
	done
	return 1
}

san_set() {
	local cxx="$1" tag="$2" flags="$3" san fired=""
	shift 3
	for san in "$@"; do
		case "${san}" in
		address) san_fires "${cxx}" address 'heap-buffer-overflow' "${tag}" "${flags}" && fired="${fired} asan" ;;
		thread) san_fires "${cxx}" thread 'data race' "${tag}" "${flags}" && fired="${fired} tsan" ;;
		undefined) san_fires "${cxx}" undefined 'signed integer overflow' "${tag}" "${flags}" "${PROBE}/ubsan.cpp" && fired="${fired} ubsan" ;;
		memory) san_fires "${cxx}" memory 'use-of-uninitialized-value' "${tag}" "${flags}" "${PROBE}/msan.cpp" && fired="${fired} msan" ;;
		esac
	done
	printf '%s' "${fired# }"
}

lsan_fires() {
	local cxx="$1" tag="$2"
	local exe="${PROBE}/lsan_${tag}" out lsan_rc=0
	"${cxx}" -g -fsanitize=leak "${PROBE}/leak.cpp" -o "${exe}" >/dev/null 2>&1 || return 2
	out="$(timeout 60 "${exe}" 2>&1)" || lsan_rc=$?
	[[ ${lsan_rc} -ne 124 && ${out} == *"detected memory leaks"* ]]
}

dap_probe() {
	local out rc=0 last=""
	out="$(timeout 120 python3 -I -B "${PROBE}/dap_probe.py" "$1" "$2" "${PROBE}/dap.cpp" 14 2>&1)" || rc=$?
	last="$(printf '%s\n' "${out}" | tail -n 1)"
	if [[ ${rc} -ne 0 ]]; then
		printf 'FAIL (rc=%d): %s\n' "${rc}" "${last:-no output}"
		return 0
	fi
	printf '%s\n' "${last}"
}

PMU=""
PMU_ALL=""
for d in /sys/bus/event_source/devices/*; do
	[[ -e ${d} ]] || continue
	PMU_ALL="${PMU_ALL}${d##*/} "
	[[ -e "${d}/events/cpu-cycles" || -e "${d}/events/cpu_cycles" ]] && PMU="${PMU}${d##*/} "
done

printf '#include <print>\nint main(){std::println("ok");}\n' >"${PROBE}/p.cpp"
printf 'int* p;\nint main(){ p = new int[4]; p = nullptr; }\n' >"${PROBE}/leak.cpp"

# --- A. Host and OS -----------------------------------------------------------
PRETTY_NAME="unknown"
VERSION_ID=""
VERSION_CODENAME=""
if [[ -r /etc/os-release ]]; then
	# shellcheck source=/dev/null
	. /etc/os-release
fi
printf 'HDR os=%s\nHDR kernel=%s\n' "${PRETTY_NAME}" "$(uname -r)"
printf 'HDR glibc=%s\n' "$(ldd --version | head -1 | awk '{print $NF}')"
printf 'HDR arch=%s host_arch=%s\n' "${ARCH}" "${HOST_ARCH}"

if want A1; then
	[[ ${VERSION_ID} == "26.10" && ${VERSION_CODENAME} == "stonking" ]] &&
		res A1 PASS "${PRETTY_NAME} (${VERSION_CODENAME})" ||
		res A1 FAIL "${PRETTY_NAME} (${VERSION_CODENAME}); want 26.10 stonking"
fi

if want A2; then
	[[ -n ${EXPECT_DIGEST} && ${IMAGE_BASE} == "${EXPECT_DIGEST}" ]] &&
		res A2 PASS "base ubuntu:26.10@${IMAGE_BASE:0:19}..." ||
		res A2 FAIL "image base label '${IMAGE_BASE:-none}', Dockerfile digest '${EXPECT_DIGEST:-none}'"
fi

if want A3; then
	a="$(dpkg --print-architecture) ${ARCH}"
	if [[ ${ARCH} == "aarch64" ]]; then
		[[ ${a} == "arm64 aarch64" && (${HOST_ARCH} == "aarch64" || ${HOST_ARCH} == "arm64") ]] &&
			res A3 PASS "${a}; Docker host ${HOST_ARCH}: native" ||
			res A3 FAIL "${a}; Docker host ${HOST_ARCH}"
	else
		[[ ${a} == "amd64 x86_64" && (${HOST_ARCH} == "x86_64" || ${HOST_ARCH} == "amd64") && ${HOST_BINFMT_X86} == "no" ]] &&
			res A3 PASS "${a}; Docker host ${HOST_ARCH}; no qemu-x86_64 in host binfmt_misc: native" ||
			res A3 FAIL "${a}; Docker host ${HOST_ARCH}; qemu-x86_64=${HOST_BINFMT_X86}"
	fi
fi

want A4 && res A4 N/A "kernel $(uname -r), shared with host; recorded ${HK}"

if want A5; then
	g="$(ldd --version | head -1)"
	[[ ${g} == *" 2.44" ]] && res A5 PASS "${g}" || res A5 FAIL "${g} (want 2.44)"
fi

if want A6 && [[ ${ARCH} == "aarch64" ]]; then
	miss=""
	extra=""
	for f in asimd atomics crc32 aes sha2 asimddp lrcpc i8mm bf16; do
		grep -qw "${f}" /proc/cpuinfo || miss="${miss} ${f}"
	done
	grep -qw sve /proc/cpuinfo && extra=" sve"
	[[ -z ${miss} && -z ${extra} ]] &&
		res A6 PASS "asimd atomics crc32 aes sha2 asimddp lrcpc i8mm bf16 present; no sve" ||
		res A6 FAIL "missing:${miss:- none}; unexpected:${extra:- none}"
elif want A6; then
	hw="$(/lib64/ld-linux-x86-64.so.2 --help | sed -n 's/^ *\(x86-64-v[0-9]\) (supported, searched)/\1/p' | tr '\n' ' ')"
	miss=""
	for f in avx2 bmi2 fma adx sha_ni vaes vpclmulqdq; do
		grep -qw "${f}" /proc/cpuinfo || miss="${miss} ${f}"
	done
	if [[ ${hw} == *x86-64-v3* && -z ${miss} ]]; then
		res A6 PASS "glibc-hwcaps: ${hw% }; avx2 bmi2 fma adx sha_ni vaes vpclmulqdq present"
	else
		res A6 FAIL "glibc-hwcaps: ${hw:-none}; missing:${miss:- none}"
	fi
fi

if want A7; then
	# LLVM 23 is the checksum-pinned release tarball (Dockerfile stage llvm-tarball); the provenance marker records
	# which asset was installed.
	f="${LLVM_PROVENANCE_FILE:-/usr/lib/llvm-23/.dotfiles-llvm-tarball}"
	if [[ -f ${f} ]]; then
		prov_ver="$(sed -n 's/^version=//p' "${f}" | head -n 1)"
		prov_asset="$(sed -n 's/^asset=//p' "${f}" | head -n 1)"
		prov_sha="$(sed -n 's/^sha256=//p' "${f}" | head -n 1)"
		case "${ARCH}" in
		x86_64) want_asset="LLVM-${prov_ver}-Linux-X64.tar.zst" ;;
		aarch64) want_asset="LLVM-${prov_ver}-Linux-ARM64.tar.zst" ;;
		*) want_asset="" ;;
		esac
		if [[ ${prov_ver} =~ ^23\.[0-9]+\.[0-9]+$ && -n ${want_asset} && ${prov_asset} == "${want_asset}" && ${prov_sha} =~ ^[0-9a-f]{64}$ && $(grep -c '^' "${f}") -eq 3 ]]; then
			res A7 PASS "LLVM ${prov_ver} release tarball ${prov_asset} sha256 ${prov_sha}"
		else
			res A7 FAIL "llvm tarball provenance (${f}) version '${prov_ver}' asset '${prov_asset}' (want '${want_asset:-none}') sha256 '${prov_sha}'"
		fi
	else
		res A7 FAIL "missing ${f} (LLVM tarball provenance marker)"
	fi
fi

if want A8; then
	# OpenMP GPU offload (pc-cuda image only): compile for the visible GPU's arch and require the kernel to run on the
	# device (OMP_TARGET_OFFLOAD=MANDATORY fails instead of silently falling back to the host).
	cuda_path="${CUDA_PATH:-/opt/cuda-12.9}"
	omp_clang="${OMP_CLANG:-/usr/lib/llvm-23/bin/clang}"
	omp_arch=""
	if [[ ! -d ${cuda_path} ]]; then
		res A8 N/A "no ${cuda_path} (standard image: OpenMP GPU offload ships in the pc-cuda target only)"
	elif [[ ! -x "$(dirname "${omp_clang}")/nvptx-arch" ]]; then
		res A8 FAIL "$(dirname "${omp_clang}")/nvptx-arch missing: the offload toolchain is broken (the CUDA toolkit is present)"
	elif ! omp_arch="$(PATH="$(dirname "${omp_clang}"):${PATH}" nvptx-arch 2>"${PROBE}/nvptx-arch.err" | head -n 1)" || [[ -z ${omp_arch} ]]; then
		# N/A only when no NVIDIA device is exposed; with a device node or a working nvidia-smi, an nvptx-arch failure
		# means broken GPU passthrough or driver and must not pass as N/A.
		nv_dev="${NVIDIA_DEV_DIR:-/dev}"
		if [[ -e ${nv_dev}/nvidiactl || -e ${nv_dev}/nvidia0 ]] || nvidia-smi -L >/dev/null 2>&1; then
			res A8 FAIL "NVIDIA device present but nvptx-arch found no usable GPU: $(tr '\n' ' ' <"${PROBE}/nvptx-arch.err" | cut -c1-300)"
		else
			res A8 N/A "no NVIDIA GPU visible to nvptx-arch (start the container with --gpus)"
		fi
	elif ! timeout 300 env -u LD_LIBRARY_PATH "${omp_clang}" -fopenmp "--offload-arch=${omp_arch}" "--cuda-path=${cuda_path}" -frtlib-add-rpath \
		"${PROBE}/omp_offload.c" -o "${PROBE}/omp_offload" >"${PROBE}/omp_offload.log" 2>&1; then
		res A8 FAIL "clang -fopenmp --offload-arch=${omp_arch} failed: $(tail -n 3 "${PROBE}/omp_offload.log")"
	else
		omp_out="$(env -u LD_LIBRARY_PATH OMP_TARGET_OFFLOAD=MANDATORY timeout 120 "${PROBE}/omp_offload" 2>&1)" && omp_rc=0 || omp_rc=$?
		if [[ ${omp_rc} -eq 0 && ${omp_out} == *"ran_on_host=0"* ]]; then
			res A8 PASS "OpenMP target region ran on the GPU (${omp_arch}, no LD_LIBRARY_PATH): ${omp_out}"
		else
			res A8 FAIL "offload run rc=${omp_rc}: ${omp_out}"
		fi
	fi
fi

# --- B. Build tools -----------------------------------------------------------
if want B1; then
	miss=""
	for t in mise cmake ninja sccache vcpkg gcovr doxygen hyperfine mold; do
		"${t}" --version >/dev/null 2>&1 || miss="${miss} ${t}"
	done
	cm="$(cmake --version 2>/dev/null | head -1 | awk '{print $3}')"
	if [[ -z ${miss} ]] && ver_ge "${cm}" 4.5; then
		res B1 PASS "all 9 build tools active (MISE_AUTO_INSTALL=0); cmake ${cm}; mold $(mold --version | awk '{print $2}')"
	else
		res B1 FAIL "missing:${miss:- none}; cmake ${cm:-none} (want >= 4.5)"
	fi
fi

if want B2; then
	bad=""
	for t in gcc-16 g++-16 clang clang++ lldb clangd clang-format clang-tidy lldb-dap llvm-bolt opt; do
		c="$(command -v "${t}" || true)"
		p=""
		[[ -n ${c} ]] && p="$(readlink -f "${c}")"
		[[ -n ${p} && (${p} == */gcc-16 || ${p} == */g++-16 || ${p} == */x86_64-linux-gnu-g*-16 || ${p} == */aarch64-linux-gnu-g*-16 || ${p} == /usr/lib/llvm-23/*) ]] ||
			bad="${bad} ${t}->${p:-missing}"
	done
	# `mise x`, `mise run` and `mise activate` prepend tool bin dirs (clang-p2996 lists unversioned names);
	# LLVM 23 must still own them there (config.container.toml env._.path).
	for t in clang clang++ clang-format clang-tidy clangd lldb lldb-dap llvm-bolt opt; do
		c="$(MISE_AUTO_INSTALL=0 MISE_NOT_FOUND_AUTO_INSTALL=0 mise x -- sh -c "command -v ${t}" 2>/dev/null || true)"
		p=""
		[[ -n ${c} ]] && p="$(readlink -f "${c}")"
		[[ ${p} == /usr/lib/llvm-23/* ]] || bad="${bad} mise-x:${t}->${p:-missing}"
	done
	for t in cc c++ gcc g++; do
		c="$(command -v "${t}" || true)"
		[[ -n ${c} ]] || continue
		p="$(readlink -f "${c}")"
		[[ ${p} == */gcc-16 || ${p} == */g++-16 || ${p} == */x86_64-linux-gnu-g*-16 || ${p} == */aarch64-linux-gnu-g*-16 || ${p} == /usr/lib/llvm-23/* ]] ||
			bad="${bad} ${t}->${p:-unresolved}"
	done
	others="$(dpkg-query -W -f '${Package}\n' 'llvm-[0-9]*' 'clang-[0-9]*' 'gcc-15*' 'g++-15*' 2>/dev/null | grep -vE -- '^gcc-15-base$' | tr '\n' ' ')"
	stray=""
	nshim=0
	# A project guest (docs/project-containers.md) also has shims for the tools its /project checkout
	# pins; they are active there, not stray. So are the tools pinned by another git worktree of that
	# project: agents work in linked worktrees at other revisions, mise keeps the tools those configs pin,
	# and those shims stay valid there. CPP_CERT_PROJECT only relocates the checkout for tests.
	cert_project="${CPP_CERT_PROJECT:-/project}"
	project_trees=()
	if [[ -e ${cert_project}/.git ]]; then
		project_trees=("${cert_project}")
		# A listed path only counts while it is still a worktree of this repository: a deleted worktree's
		# directory reused by an unrelated checkout has another git common directory, and a stale path recreated
		# as a plain directory inside the checkout shares the common directory by discovery but is not a
		# worktree root (git's top level is the enclosing checkout).
		project_common="$(git -C "${cert_project}" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
		# -z ends each field with NUL, so a worktree path containing a newline stays one field; line porcelain
		# prints the path raw and would split it across two lines.
		while IFS= read -r -d '' field; do
			[[ ${field} == "worktree "* ]] || continue
			tree="${field#worktree }"
			[[ -d ${tree} && ${tree} != "${cert_project}" && -n ${project_common} ]] || continue
			[[ "$(git -C "${tree}" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)" == "${project_common}" ]] ||
				continue
			# Compare the canonical (symlink-resolved) directory with git's canonical top level.
			tree_real="$(cd -P -- "${tree}" 2>/dev/null && pwd -P)" || continue
			[[ "$(git -C "${tree}" rev-parse --show-toplevel 2>/dev/null || true)" == "${tree_real}" ]] &&
				project_trees+=("${tree}")
		done < <(git -C "${cert_project}" worktree list --porcelain -z 2>/dev/null)
	fi
	# A lazy tool has its shim before it is installed (#1427). `mise tool --json` reports lazy_bins as empty (2026.12.14),
	# so ask for it in the config file that mise names as the source of each active, uninstalled tool.
	lazy_bins="$(mise ls --current --json 2>/dev/null |
		jq -r 'to_entries[] | .key as $k | .value[] | select(.installed == false) | [.source.path // empty, $k] | select(length == 2) | @tsv' 2>/dev/null |
		while IFS=$'\t' read -r cfg tool; do
			mise config get -f "${cfg}" "tools.\"${tool}\".lazy_bins" </dev/null 2>/dev/null | jq -r '.[]' 2>/dev/null
		done || true)"
	IFS=: read -r -a pdirs <<<"${PATH}"
	for d in "${pdirs[@]}"; do
		[[ ${d} == */mise/shims && -d ${d} ]] || continue
		for s in "${d}"/*; do
			[[ -e ${s} ]] || continue
			b="${s##*/}"
			nshim=$((nshim + 1))
			if mise which "${b}" >/dev/null 2>&1; then
				continue
			fi
			# The GCC and Clang C/C++ drivers never qualify, so a project cannot pin an extra GCC or LLVM driver
			# past B2 (other toolchains are out of B2's scope). That holds for lazy tools too.
			pinned=false
			if [[ ! ${b} =~ ^([a-z0-9_.]+-)*(cc|c\+\+|gcc|g\+\+|cpp|clang|clang\+\+|clang-cl)(-[0-9.]+)?$ ]]; then
				[[ $'\n'"${lazy_bins}"$'\n' == *$'\n'"${b}"$'\n'* ]] && pinned=true
				for tree in ${project_trees[@]+"${project_trees[@]}"}; do
					# mise's own trust decision stands: an untrusted worktree config does not resolve, so its shim stays stray.
					if mise -C "${tree}" which "${b}" >/dev/null 2>&1; then
						pinned=true
						break
					fi
				done
			fi
			[[ ${pinned} == true ]] && continue
			if [[ ${b} =~ ^(python|pip|idle|pydoc)(3\.[0-9]+)(-config)?$ && -x "/opt/mise/installs/python/${BASH_REMATCH[2]}/bin/${b}" ]]; then
				continue
			fi
			stray="${stray} ${b}"
		done
	done
	[[ -z ${bad} && -z ${others} && -z ${stray} ]] &&
		res B2 PASS "clean compiler links; no stray LLVM/GCC majors; all ${nshim} mise shims active" ||
		# Stray shims lead: res cuts evidence at 240 characters and the links list can be long.
		res B2 FAIL "stray shims:${stray:- none}; links:${bad:- ok}; other pkgs: ${others:-none}"
fi

if want B3; then
	if (
		export SCCACHE_SERVER_UDS="${PROBE}/sccache.sock"
		SCCACHE_START_SERVER=1 SCCACHE_NO_DAEMON=1 sccache </dev/null &
		server=$!
		for _ in {1..50}; do
			[[ -S ${SCCACHE_SERVER_UDS} ]] && break
			kill -0 "${server}" 2>/dev/null || exit 1
			sleep 0.1
		done
		stats_rc=1
		[[ -S ${SCCACHE_SERVER_UDS} ]] && timeout -k 1 5 sccache --show-stats && stats_rc=0
		stop_rc=1
		for _ in 1 2; do
			if timeout -k 1 5 sccache --stop-server; then
				stop_rc=0
				break
			fi
		done
		for _ in {1..50}; do
			if ! kill -0 "${server}" 2>/dev/null; then
				wait "${server}" && ((stats_rc == 0 && stop_rc == 0))
				exit $?
			fi
			sleep 0.1
		done
		kill -KILL "${server}" 2>/dev/null
		exit 1
	) >/dev/null 2>&1; then
		res B3 PASS "sccache UDS start/stats/stop clean"
	else
		res B3 FAIL "sccache UDS probe failed"
	fi
fi

if want B4; then
	bv="$(dpkg-query -W -f '${Version}' binutils 2>/dev/null || true)"
	mv="$(dpkg-query -W -f '${Version}' make 2>/dev/null || true)"
	command -v ld >/dev/null && command -v make >/dev/null && [[ -n ${bv} && -n ${mv} ]] &&
		res B4 PASS "binutils ${bv}; make ${mv}" ||
		res B4 FAIL "binutils '${bv:-none}'; make '${mv:-none}'"
fi

# --- C. LLVM / clang 23 -------------------------------------------------------
if ! command -v "${L}" >/dev/null 2>&1; then
	for id in C1 C2 C3 C4 C5 C6 C7 C8 C9; do
		want "${id}" && res "${id}" FAIL "${L} not found"
	done
else
	if want C1; then
		v="$("${L}" --version | head -1)"
		o="$(sed -n 's/^version=//p' "${LLVM_PROVENANCE_FILE:-/usr/lib/llvm-23/.dotfiles-llvm-tarball}" 2>/dev/null | head -n 1)"
		cp_alias="$(readlink -f "$(command -v clang++ || true)")"
		vt="$(printf '%s\n' "${v}" | sed -n 's/.*clang version \([^ ]*\).*/\1/p')"
		[[ -n ${o} && ${vt} == "${o}" && ${cp_alias} == /usr/lib/llvm-23/* ]] &&
			res C1 PASS "${v}; tarball ${o}; clang++->${cp_alias}" ||
			res C1 FAIL "${v}; tarball '${o}'; clang++->'${cp_alias}'"
	fi

	if want C2; then
		d="$("${L}" -### -x c++ /dev/null -o /dev/null 2>&1 | grep -oE -- '-lstdc\+\+|-lc\+\+' | head -1 || true)"
		mj="$("${L}" -stdlib=libc++ -print-file-name=libc++.modules.json)"
		[[ ${d} == "-lstdc++" && -f ${mj} ]] &&
			res C2 PASS "default libstdc++; -stdlib=libc++ finds ${mj}" ||
			res C2 FAIL "default '${d:-none}'; libc++.modules.json '${mj}'"
	fi

	if want C3; then
		o="$("${L}" -std=c++26 -stdlib=libc++ "${PROBE}/p.cpp" -o "${PROBE}/c3" 2>&1 && "${PROBE}/c3")"
		lib="$(readlink -f "$(ldd "${PROBE}/c3" 2>/dev/null | awk '/libc\+\+\.so/ {print $3; exit}')")"
		[[ ${o} == "ok" && ${lib} == /usr/lib/llvm-23/* ]] &&
			res C3 PASS "ok; ${lib} from the LLVM tarball" ||
			res C3 FAIL "out '${o}'; libc++ '${lib:-none}' (want /usr/lib/llvm-23/*)"
	fi

	if want C4; then
		# clang-scan-deps locates libc++ relative to the compiler path it is given, so the libc++ lane uses
		# the real LLVM bin dir of ${L}; a /usr/local/bin/clang++-23 symlink makes it look in /usr/local/include/c++/v1.
		lc="${L}"
		lr="$(readlink -f "$(command -v "${L}")" 2>/dev/null || true)"
		[[ ${L} == clang++-23 && ${lr} == /usr/lib/llvm-*/bin/* ]] && lc="${lr%/*}/clang++" # only the LLVM alias symlink is rewritten; a wrapper or other override stays as given
		a="$(cmake_probe "${lc}" c4 -stdlib=libc++)" || a="rc=$?"
		b="$(cmake_probe "${L}" c4b)" || b="rc=$?"
		u="$(cmake_probe clang++ c4u -stdlib=libc++)" || u="rc=$?"
		[[ ${a} == *"${CMAKE_PROBE_OK}"* && ${b} == *"${CMAKE_PROBE_OK}"* && ${u} == *"${CMAKE_PROBE_OK}"* ]] &&
			res C4 PASS "import std + named module ok across clang++-23 (libc++ & libstdc++) and unversioned clang++" ||
			res C4 FAIL "Retry mise run cpp:cert --container NAME --only C4. libc++: ${a}; libstdc++: ${b}; alias clang++: ${u}"
	fi

	if want C5; then
		d="$("${L}" -print-runtime-dir)"
		[[ -d ${d} ]] || d="$("${L}" -print-resource-dir)/lib/linux"
		miss=""
		rts="asan tsan msan lsan ubsan_standalone dfsan hwasan memprof nsan rtsan tysan scudo_standalone gwp_asan safestack cfi fuzzer profile xray"
		[[ ${ARCH} == "aarch64" ]] && rts="${rts/ memprof nsan/}"
		for r in ${rts}; do
			compgen -G "${d}/libclang_rt.${r}*${ARCH}*" >/dev/null || compgen -G "${d}/libclang_rt.${r}.a" >/dev/null || miss="${miss} ${r}"
		done
		[[ -z ${miss} ]] &&
			res C5 PASS "all $(wc -w <<<"${rts}") compiler-rt runtimes present for ${ARCH}" ||
			res C5 FAIL "missing runtimes:${miss}"
	fi

	if want C6; then
		f="$(san_set "${L}" c6 -stdlib=libc++ address thread undefined memory)"
		[[ ${f} == "asan tsan ubsan msan" ]] &&
			res C6 PASS "fired: ${f} ${HK}" ||
			res C6 FAIL "fired: ${f:-none} ${HK}"
	fi

	if want C7; then
		miss=""
		for t in clang-tidy-23 clang-format-23 llvm-mca-23 llvm-cov-23 llvm-profdata-23 ld.lld-23 lldb-23 lldb-dap-23 scan-build-23 llvm-bolt-23 clang clang++ clang-scan-deps clang-tidy clang-format lld ld.lld lldb lldb-dap llvm-cov llvm-profdata llvm-symbolizer llvm-mca; do
			command -v "${t}" >/dev/null 2>&1 || miss="${miss} ${t}"
		done
		[[ -n ${CLANGD} && -x ${CLANGD} ]] || miss="${miss} clangd"
		[[ -z ${miss} ]] &&
			res C7 PASS "all LLVM-23 versioned tools, unversioned aliases, and clangd present" ||
			res C7 FAIL "missing:${miss}"
	fi

	if want C8; then
		out=""
		for ld in bfd lld mold; do
			o="$("${L}" -std=c++26 -fuse-ld="${ld}" "${PROBE}/p.cpp" -o "${PROBE}/c8_${ld}" 2>&1 && "${PROBE}/c8_${ld}" || true)"
			out="${out} ${ld}:${o:0:20}"
		done
		[[ ${out} == " bfd:ok lld:ok mold:ok" ]] &&
			res C8 PASS "bfd, lld, mold link and run" ||
			res C8 FAIL "${out}"
	fi

	if want C9; then
		o="$("${L}" -std=c++26 -O2 -Wl,--emit-relocs "${PROBE}/p.cpp" -o "${PROBE}/c9" 2>&1 &&
			llvm-bolt-23 "${PROBE}/c9" -o "${PROBE}/c9.bolt" >"${PROBE}/c9.log" 2>&1 &&
			"${PROBE}/c9.bolt" || true)"
		[[ ${o} == "ok" ]] &&
			res C9 PASS "llvm-bolt-23 rewrote binary and ran ok" ||
			res C9 FAIL "${o:-$(tail -1 "${PROBE}/c9.log" 2>/dev/null || true)}"
	fi
fi

# --- G. GCC 16 ---------------------------------------------------------------
if ! command -v "${G}" >/dev/null 2>&1; then
	for id in G1 G2 G4 G5 G6; do
		want "${id}" && res "${id}" FAIL "${G} not found"
	done
else
	if want G1; then
		v="$("${G}" --version | head -1)"
		pv="$(dpkg-query -W -f '${Version}' g++-16 2>/dev/null || true)"
		[[ ${v} == *" 16.2."* && ${pv} == 16.2.* ]] &&
			res G1 PASS "${v}; deb ${pv}" ||
			res G1 FAIL "${v}; deb ${pv}"
	fi

	if want G2; then
		r="$("${G}" -std=c++26 -freflection "${PROBE}/refl.cpp" -o "${PROBE}/g2" 2>&1 && "${PROBE}/g2")" || r="rc=$?"
		m="$(cmake_probe "${G}" g2)" || m="rc=$?"
		[[ ${r} == "members=2" && ${m} == *"${CMAKE_PROBE_OK}"* ]] &&
			res G2 PASS "members=2; import std + named module ok" ||
			res G2 FAIL "Retry mise run cpp:cert --container NAME --only G2. refl: '${r}'; cmake: '${m}'"
	fi

	if want G4; then
		f="$(san_set "${G}" g4 '' address thread undefined)"
		lsan_fires "${G}" g4 && f="${f} lsan"
		[[ ${f} == "asan tsan ubsan lsan" ]] &&
			res G4 PASS "fired: ${f} ${HK}" ||
			res G4 FAIL "fired: ${f:-none} ${HK}"
	fi

	want G5 && res G5 N/A "rule recorded: C++ dependencies for GCC come from vcpkg with GCC triplet"

	if want G6; then
		o="$("${G}" -std=c++26 -g -fsanitize=address "${PROBE}/san.cpp" -o "${PROBE}/g6" 2>&1 && echo link-ok || true)"
		[[ ${o} == *link-ok* ]] &&
			res G6 PASS "-g -fsanitize=address links cleanly" ||
			res G6 FAIL "$(printf '%s' "${o}" | tail -1)"
	fi
fi

# --- DB. Debuggers ------------------------------------------------------------
if want DB1; then
	v="$(gdb --version | head -1)"
	"${G}" -g -std=c++26 "${PROBE}/dap.cpp" -o "${PROBE}/dapg" >/dev/null 2>&1
	o="$(timeout 120 gdb -batch -ex 'break 14' -ex run -ex 'print v' -ex 'print s' -ex kill "${PROBE}/dapg" 2>&1 || true)"
	py="$(timeout 60 gdb -batch -ex 'python print(40+2)' 2>&1 | tail -1 || true)"
	if [[ ${o} == *"Breakpoint 1, main"* && ${o} == *"std::vector of length 3"*"{1, 2, 3}"* && ${o} == *'"p2996"'* && ${py} == "42" ]]; then
		res DB1 PASS "${v}; breakpoint, libstdc++ printers, python 42 ${HK}"
	else
		res DB1 FAIL "${v}; $(grep -m1 -E 'warning|error' <<<"${o}" || true); python '${py}' ${HK}"
	fi
fi

if want DB2; then
	v="$(lldb-23 --version 2>&1 | head -1)"
	"${L}" -g -std=c++26 "${PROBE}/dap.cpp" -o "${PROBE}/dapd" >/dev/null 2>&1
	o="$(timeout 120 lldb-23 -b -o 'b dap.cpp:14' -o run -o 'frame variable s' -o kill "${PROBE}/dapd" 2>&1 || true)"
	py="$(timeout 60 lldb-23 -b -o 'script print(40+2)' 2>&1 | tail -1 || true)"
	if [[ ${o} == *"stop reason = breakpoint 1.1"* && ${o} == *'"p2996"'* && ${py} == "42" ]]; then
		res DB2 PASS "${v}; breakpoint (default launch, ASLR off), std::string, python 42 ${HK}"
	else
		res DB2 FAIL "${v}; $(grep -m1 -E 'error|stop reason' <<<"${o}" || true); python '${py}' ${HK}"
	fi
fi

if want DB3; then
	[[ -x "${PROBE}/dapd" ]] || "${L}" -g -std=c++26 "${PROBE}/dap.cpp" -o "${PROBE}/dapd" >/dev/null 2>&1
	s="$(dap_probe /usr/lib/llvm-23/bin/lldb-dap "${PROBE}/dapd")"
	[[ ${s} == "PASS" ]] &&
		res DB3 PASS "lldb-dap-23 DAP breakpoint/locals/exit 0 ${HK}" ||
		res DB3 FAIL "${s} ${HK}"
fi

attach_probe() (
	local debugger="$1" child
	sleep 45 &
	child=$!
	trap 'kill "${child}" 2>/dev/null || true; wait "${child}" 2>/dev/null || true' EXIT
	if [[ ${debugger} == gdb ]]; then
		timeout 20 gdb -nx -batch -p "${child}" -ex 'info threads' -ex detach
	else
		timeout 20 lldb-23 --no-lldbinit --batch -p "${child}" -o 'thread list' -o 'process detach'
	fi
)

if want DB4; then
	if o="$(attach_probe gdb 2>&1)" && grep -Fq 'detached' <<<"${o}"; then
		res DB4 PASS "gdb attached to and detached from the probe child"
	else
		res DB4 FAIL "gdb attach: ${o}"
	fi
fi

if want DB5; then
	if o="$(attach_probe lldb 2>&1)" && grep -Fq 'detached' <<<"${o}"; then
		res DB5 PASS "lldb attached to and detached from the probe child"
	else
		res DB5 FAIL "lldb attach: ${o}"
	fi
fi

# --- L / H / K. Library, Hardening & vcpkg -----------------------------------
cxx_of() {
	case "$1" in
	clang23-libcxx) echo "${L} -stdlib=libc++" ;;
	clang23-libstdcxx) echo "${L}" ;;
	gcc16) echo "${G}" ;;
	esac
}

if want L1; then
	bad=""
	for c in clang23-libcxx clang23-libstdcxx gcc16; do
		for h in expected flat_map format mdspan print ranges; do
			# shellcheck disable=SC2046
			printf '#include <%s>\n' "${h}" | $(cxx_of "${c}") -std=c++26 -fsyntax-only -x c++ - >/dev/null 2>&1 || bad="${bad} ${c}:<${h}>"
		done
	done
	[[ -z ${bad} ]] &&
		res L1 PASS "all 6 C++26 headers compile across clang23-libcxx, clang23-libstdcxx, gcc16" ||
		res L1 FAIL "failed:${bad}"
fi

if want L2; then
	printf '#include <version>\n__cpp_lib_generator __cpp_lib_stacktrace\n' >"${PROBE}/v.cpp"
	bad=""
	for c in clang23-libcxx clang23-libstdcxx gcc16; do
		# shellcheck disable=SC2046
		o="$($(cxx_of "${c}") -std=c++26 -E -P "${PROBE}/v.cpp" 2>/dev/null | tail -1 | tr -s ' ')"
		case "${c}" in
		gcc16 | clang23-libstdcxx) e="202207L 202011L" ;;
		*) e="__cpp_lib_generator __cpp_lib_stacktrace" ;;
		esac
		[[ ${o} == "${e}" ]] || bad="${bad} ${c}='${o}'"
	done
	[[ -z ${bad} ]] &&
		res L2 PASS "__cpp_lib_generator/__cpp_lib_stacktrace table verified" ||
		res L2 FAIL "differs:${bad}"
fi

if want L3; then
	printf '#include <version>\n#if defined(__cpp_impl_reflection) || __has_feature(reflection)\nREFL_YES\n#else\nREFL_NO\n#endif\n' >"${PROBE}/l3.cpp"
	gp="$("${G}" -std=c++26 -freflection -E -P "${PROBE}/l3.cpp" 2>/dev/null | tail -1)"
	[[ ${gp} == "REFL_YES" ]] &&
		res L3 PASS "reflection feature guard matches on GCC 16" ||
		res L3 FAIL "gcc16='${gp:-none}'"
fi

if want L4; then
	printf '#include <stacktrace>\n#include <print>\nint main(){ std::println("frames={}", std::stacktrace::current().size() > 0); }\n' >"${PROBE}/st.cpp"
	a="$("${G}" -std=c++26 -g "${PROBE}/st.cpp" -o "${PROBE}/st0" >/dev/null 2>&1 && echo links || echo no-link)"
	b="$("${G}" -std=c++26 -g "${PROBE}/st.cpp" -o "${PROBE}/st1" -lstdc++exp 2>&1 && "${PROBE}/st1" || true)"
	[[ ${a} == "no-link" && ${b} == "frames=true" ]] &&
		res L4 PASS "<stacktrace> requires -lstdc++exp (frames=true)" ||
		res L4 FAIL "without=${a}; with=${b}"
fi

want H1 && res H1 N/A "project rule: libc++ defaults to NONE (H2); project presets set _LIBCPP_HARDENING_MODE"

if want H2; then
	printf '#include <vector>\nstatic_assert(_LIBCPP_HARDENING_MODE == _LIBCPP_HARDENING_MODE_NONE);\nint main(){std::vector<int> v{42}; return v[0] == 42 ? 0 : 1;}\n' >"${PROBE}/h_ctrl.cpp"
	printf '#include <vector>\nint main(){std::vector<int> v(1); return v[5];}\n' >"${PROBE}/h_oob.cpp"
	run_bin() {
		"$1" >/dev/null 2>&1
		echo $?
	}
	def="$(grep -h 'define _LIBCPP_HARDENING_MODE_DEFAULT' /usr/lib/llvm-23/include/c++/v1/__config_site /usr/lib/llvm-23/include/*/c++/v1/__config_site 2>/dev/null | head -1 | awk '{print $3}')"
	cbad=""
	"${L}" -std=c++26 -stdlib=libc++ "${PROBE}/h_ctrl.cpp" -o "${PROBE}/h_none" >/dev/null 2>&1 || cbad="${cbad} h0"
	"${L}" -std=c++26 -stdlib=libc++ -D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_EXTENSIVE "${PROBE}/h_oob.cpp" -o "${PROBE}/h_ext" >/dev/null 2>&1 || cbad="${cbad} h1"
	"${G}" -std=c++26 -D_GLIBCXX_ASSERTIONS "${PROBE}/h_oob.cpp" -o "${PROBE}/h_gcc" >/dev/null 2>&1 || cbad="${cbad} h2"
	a="$(run_bin "${PROBE}/h_none")"
	b="$(run_bin "${PROBE}/h_ext")"
	c="$(run_bin "${PROBE}/h_gcc")"
	[[ ${ARCH} == "aarch64" ]] && tr_=133 trn=SIGTRAP || tr_=132 trn=SIGILL
	if [[ -z ${cbad} && ${def} == "2" && ${a} == "0" && ${b} == "${tr_}" && ${c} == "134" ]]; then
		res H2 PASS "libc++ NONE(${def})=${a}; EXTENSIVE=${b}(${trn}); _GLIBCXX_ASSERTIONS=${c}(SIGABRT)"
	else
		res H2 FAIL "compile:${cbad:-ok}; def=${def} a=${a}(want 0) b=${b}(want ${tr_}) c=${c}(want 134)"
	fi
fi

want K1 && res K1 N/A "triplets live in consumer repos (verified via --shipkit acceptance)"

if want K2; then
	kv_rc=0
	kv_out="$(vcpkg version 2>&1)" || kv_rc=$?
	kv="$(printf '%s\n' "${kv_out}" | head -1)"
	kmiss=""
	for pt in zip unzip pkg-config xz tar; do
		command -v "${pt}" >/dev/null 2>&1 || kmiss="${kmiss} ${pt}"
	done
	[[ ${kv_rc} -eq 0 && ${kv} == "vcpkg package management program version "* && -z ${kmiss} ]] &&
		res K2 PASS "${kv}; OS prereqs present" ||
		res K2 FAIL "rc=${kv_rc} '${kv:-vcpkg missing}'; missing:${kmiss:- none}"
fi

# --- E. Editor ----------------------------------------------------------------
want E1 && res E1 N/A "compile_commands.json verified by consumer project build"

if want E2; then
	cv="$([[ -n ${CLANGD} ]] && "${CLANGD}" --version 2>/dev/null | head -1 | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1 || true)"
	lv="$("${L}" --version | head -1 | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1)"
	mkdir -p "${PROBE}/e2"
	printf '#include <vector>\n#include <print>\nint main(){std::vector<int> v{1}; std::println("{}", v[0]);}\n' >"${PROBE}/e2/e.cpp"
	python3 -I -B - "${PROBE}/e2" >"${PROBE}/e2/compile_commands.json" <<'PY'
import json, sys
print(json.dumps([{"directory": sys.argv[1], "file": "e.cpp", "arguments": ["clang++-23", "-std=c++26", "-c", "e.cpp"]}]))
PY
	o=""
	e2_rc=1
	if [[ -n ${CLANGD} ]]; then
		e2_rc=0
		o="$(cd "${PROBE}/e2" && timeout 120 "${CLANGD}" --check=e.cpp 2>&1)" || e2_rc=$?
	fi
	if [[ ${e2_rc} -eq 0 && -n ${cv} && ${cv%%.*} == "${lv%%.*}" && ${o} == *"All checks completed, 0 errors"* && ${o} == *"include/c++/16"* ]]; then
		res E2 PASS "clangd ${cv} (${CLANGD}) matches LLVM ${lv%%.*} with 0 errors on libstdc++ 16"
	else
		res E2 FAIL "clangd '${cv:-missing}' (${CLANGD:-none}) vs clang '${lv}' (rc=${e2_rc}); check: $(tail -1 <<<"${o}")"
	fi
fi

# --- T. Analysis --------------------------------------------------------------
if want T1; then
	o1="$(timeout 120 clang-tidy-23 --checks='bugprone-*' "${PROBE}/dap.cpp" -- -std=c++26 2>&1)"
	r1=$?
	e1="$(grep -c 'error:' <<<"${o1}" || true)"
	timeout 60 clang-format-23 --dry-run --Werror "${PROBE}/dap.cpp" >/dev/null 2>&1
	r2=$?
	[[ ${r1} == "0" && ${e1} == "0" && ${r2} == "0" ]] &&
		res T1 PASS "clang-tidy-23 and clang-format-23 pass on C++26 code" ||
		res T1 FAIL "tidy exit ${r1} (${e1} errors); format exit ${r2}"
fi

if want T2; then
	o="$(timeout 30 scan-build-23 --help 2>&1 | head -1 || true)"
	[[ ${o} == "USAGE: scan-build"* ]] && res T2 PASS "${o}" || res T2 FAIL "${o:-scan-build failed}"
fi

want T3 && res T3 N/A "IWYU 0.27 deferred to Phase 3 (clang-tidy-23 covers Phase 1)"

if want T4; then
	ok=""
	for f in realtime type; do
		if "${L}" -std=c++26 -fsanitize="${f}" "${PROBE}/p.cpp" -o "${PROBE}/t_${f}" >/dev/null 2>&1 &&
			[[ "$("${PROBE}/t_${f}")" == "ok" ]]; then
			ok="${ok} ${f}"
		fi
	done
	if "${L}" -fsanitize=fuzzer "${PROBE}/fuzz.cpp" -o "${PROBE}/t_fz" >/dev/null 2>&1 &&
		"${PROBE}/t_fz" -runs=16 >"${PROBE}/t_fz.log" 2>&1 &&
		grep -q 'Done 16 runs' "${PROBE}/t_fz.log"; then
		ok="${ok} fuzzer"
	fi
	[[ ${ok} == " realtime type fuzzer" ]] &&
		res T4 PASS "rtsan, tysan run; libFuzzer 16 runs ok" ||
		res T4 FAIL "passed:${ok:- none}"
fi

if want T5; then
	v="$(valgrind --version 2>&1 || true)"
	printf '#include <cstdio>\nint main(){int* p=new int[2]; int r=p[2]; delete[] p; std::printf("%%d\\n", r>0);}\n' >"${PROBE}/inv.cpp"
	"${G}" -g -O0 "${PROBE}/leak.cpp" -o "${PROBE}/vl" >/dev/null 2>&1
	"${G}" -g -O0 "${PROBE}/inv.cpp" -o "${PROBE}/vi" >/dev/null 2>&1
	"${G}" -std=c++26 -O2 "${PROBE}/p.cpp" -o "${PROBE}/vp" >/dev/null 2>&1
	a="$(valgrind --leak-check=full "${PROBE}/vl" 2>&1 | grep -c 'definitely lost: 16 bytes' || true)"
	b="$(valgrind "${PROBE}/vi" 2>&1 | grep -c 'Invalid read of size 4' || true)"
	c="$(valgrind --tool=callgrind --callgrind-out-file="${PROBE}/cg.out" "${PROBE}/vp" 2>&1 | grep -c 'Collected' || true)"
	d="$(valgrind --tool=cachegrind --cache-sim=yes --cachegrind-out-file="${PROBE}/cc.out" "${PROBE}/vp" 2>&1 | grep -c 'D1  miss rate' || true)"
	[[ ${a} -ge 1 && ${b} -ge 1 && ${c} -ge 1 && ${d} -ge 1 ]] &&
		res T5 PASS "${v}: memcheck leak & invalid read, callgrind, cachegrind" ||
		res T5 FAIL "${v}: leak=${a} invalid=${b} callgrind=${c} cachegrind=${d}"
fi

if want T6; then
	cv="$(cppcheck --version 2>&1 | head -1 || true)"
	printf 'int main(){ int a[2] = {0,1}; return a[3]; }\n' >"${PROBE}/cppcheck_bad.cpp"
	cppcheck --enable=warning --error-exitcode=42 "${PROBE}/p.cpp" >/dev/null 2>&1
	clean_rc=$?
	bad_out="$(cppcheck --enable=warning --error-exitcode=42 "${PROBE}/cppcheck_bad.cpp" 2>&1)"
	bad_rc=$?
	[[ -n ${cv} && ${clean_rc} == "0" && ${bad_rc} == "42" && (${bad_out} == *"out of bounds"* || ${bad_out} == *"arrayIndexOutOfBounds"*) ]] &&
		res T6 PASS "${cv}; clean=0 bug=${bad_rc} (out-of-bounds detected)" ||
		res T6 FAIL "${cv:-missing}; clean=${clean_rc} bug=${bad_rc}"
fi

if want T7; then
	rm -f "${PROBE}"/xray-log.*
	t7_rc=0
	{
		"${L}" -std=c++26 -fxray-instrument -fxray-instruction-threshold=1 "${PROBE}/p.cpp" -o "${PROBE}/px" >/dev/null 2>&1 &&
			(cd "${PROBE}" && XRAY_OPTIONS="patch_premain=true xray_mode=xray-basic" ./px >/dev/null 2>&1)
	} || t7_rc=$?
	[[ ${t7_rc} -eq 0 ]] && compgen -G "${PROBE}/xray-log.*" >/dev/null &&
		res T7 PASS "xray-log written (clang 23)" ||
		res T7 FAIL "xray probe failed (rc=${t7_rc})"
fi

# --- R. Profiling -------------------------------------------------------------
if want R2 || want R7; then
	"${G}" -std=c++26 -O2 "${PROBE}/p.cpp" -o "${PROBE}/rp" >/dev/null 2>&1
fi

if want R1; then
	v="$(perf --version 2>&1 || true)"
	[[ ${v} == "perf version"* ]] &&
		res R1 PASS "${v} (linux-perf $(dpkg-query -W -f '${Version}' linux-perf 2>/dev/null || true)) ${HK}" ||
		res R1 FAIL "${v:-perf not found} ${HK}"
fi

if want R2 && [[ ${probe_target} == mac ]]; then
	res R2 N/A "unsupported-on-target: hardware perf on Docker Desktop ${HK}"
elif want R2 && [[ -z ${PMU// /} ]]; then
	res R2 FAIL "no hardware PMU cpu-cycles event (${PMU_ALL% }) ${HK}"
elif want R2; then
	perf_rc=0
	o="$(perf stat -x, -e cycles,instructions,cache-misses,branch-misses -- "${PROBE}/rp" 2>&1 >/dev/null)" || perf_rc=$?
	n="$(grep -cE '^[0-9]+,' <<<"${o}" || true)"
	[[ ${perf_rc} == 0 && ${n} == "4" ]] &&
		res R2 PASS "4 PMU counters counted (CAP_PERFMON) ${HK}" ||
		res R2 FAIL "${n} of 4 counters: $(head -1 <<<"${o}") ${HK}"
fi

if want R3; then
	r3ev=()
	evname=cycles
	printf 'int main(){ volatile unsigned long s = 0; for (unsigned long i = 0; i < 400000000; ++i) s += i; return s == 1; }\n' >"${PROBE}/r3.cpp"
	"${G}" -O1 "${PROBE}/r3.cpp" -o "${PROBE}/r3loop" >/dev/null 2>&1
	if [[ -z ${PMU// /} ]]; then
		r3ev=(-e cpu-clock)
		evname="cpu-clock 0.3s loop (no hardware PMU)"
	fi
	perf record -q -F 999 -g ${r3ev[@]+"${r3ev[@]}"} -o "${PROBE}/r3.data" -- "${PROBE}/r3loop" >/dev/null 2>&1 || true
	s="$(perf report -i "${PROBE}/r3.data" --stdio 2>/dev/null | grep -c '%' || true)"
	[[ ${s} -ge 1 ]] &&
		res R3 PASS "perf record (${evname}) + report: ${s} sample lines ${HK}" ||
		res R3 FAIL "perf record wrote no samples ${HK}"
fi

if want R4; then
	printf 'int dot(const int*a,const int*b,int n){int s=0;for(int i=0;i<n;++i)s+=a[i]*b[i];return s;}\n' >"${PROBE}/k.cpp"
	[[ ${ARCH} == "aarch64" ]] && cpu=apple-m2 cf=-mcpu=apple-m2 || cpu=znver3 cf=-march=znver3
	o="$("${L}" -O2 "${cf}" -S "${PROBE}/k.cpp" -o "${PROBE}/k.s" 2>&1 &&
		llvm-mca-23 -mcpu="${cpu}" "${PROBE}/k.s" 2>/dev/null | awk '/Iterations/ && !seen { print; seen = 1 }' || true)"
	[[ ${o} == *100* ]] &&
		res R4 PASS "llvm-mca-23 -mcpu=${cpu}: Iterations 100" ||
		res R4 FAIL "llvm-mca-23 failed: ${o:-empty}"
fi

if want R5; then
	(cd "${PROBE}" && "${L}" -std=c++26 -ftime-trace -c p.cpp -o p.o >/dev/null 2>&1)
	[[ -f "${PROBE}/p.json" ]] && res R5 PASS "p.json -ftime-trace written" || res R5 FAIL "no p.json"
fi

if want R6; then
	v="$(hyperfine --version 2>&1 | head -1 || true)"
	[[ ${v} == hyperfine* ]] && res R6 PASS "${v}" || res R6 FAIL "${v:-hyperfine missing}"
fi

if want R7; then
	c_ir() { valgrind --tool=callgrind --callgrind-out-file=/dev/null "${PROBE}/rp" 2>&1 | awk '/Collected/ {print $4}'; }
	a="$(c_ir)"
	b="$(c_ir)"
	[[ -n ${a} && ${a} == "${b}" ]] &&
		res R7 PASS "callgrind Ir=${a} deterministic across 2 runs" ||
		res R7 FAIL "callgrind runs: '${a}' '${b}'"
fi

if want R8; then
	if [[ ${probe_target} == mac || ${ARCH} != x86_64 ]]; then
		res R8 N/A "unsupported-on-target: rr certification runs on pc"
	elif o="$(timeout 30 rr record -o "${PROBE}/rr-trace" /bin/true 2>&1)" && [[ -d ${PROBE}/rr-trace ]]; then
		res R8 PASS "rr recorded /bin/true"
	else
		# rr's syscall buffer installs its own seccomp filter; a runtime filter breaks it.
		sc="$(awk '/^Seccomp:/ {print $2}' /proc/self/status)"
		if timeout 30 rr record -n -o "${PROBE}/rr-trace-unbuffered" /bin/true >/dev/null 2>&1; then
			res R8 FAIL "rr record -n succeeded, default recording failed (Seccomp: ${sc:-unknown}): ${o}"
		else
			res R8 FAIL "rr record (Seccomp: ${sc:-unknown}): ${o}"
		fi
	fi
fi

# kfs_mounted TYPE PATH: is a TYPE filesystem mounted at PATH? Sets kfs_rc (findmnt's
# status: 1 = not mounted) and kfs_why; a missing or failing findmnt is never "absent".
kfs_mounted() {
	if ! command -v findmnt >/dev/null; then
		kfs_rc=127 kfs_why="findmnt is not installed"
		return 1
	fi
	kfs_rc=0
	kfs_why="$(findmnt -n -t "$1" -M "$2" 2>&1 >/dev/null)" || kfs_rc=$?
	[[ ${kfs_rc} -eq 0 ]] && return 0
	[[ ${kfs_rc} -eq 1 ]] && kfs_why="$1 is not mounted" || kfs_why="findmnt exited ${kfs_rc}: ${kfs_why}"
	return 1
}

# R9/R10: tracefs and bpffs are root-only on the host (mode 0700), so as on a
# workstation the developer reaches them through passwordless sudo (D46).
if want R9; then
	if [[ ${probe_target} == mac ]]; then
		res R9 N/A "unsupported-on-target: eBPF on Docker Desktop"
	elif ! sudo -n true 2>/dev/null; then
		res R9 FAIL "passwordless sudo unavailable for $(id -un)"
	elif ! kfs_mounted tracefs /sys/kernel/tracing; then
		# Only pc guests bind the host tracefs (tasks/lib/guest-run-flags.sh).
		[[ ${probe_target} == local && -n ${CERT_TARGET:-} && ${kfs_rc} -eq 1 ]] &&
			res R9 N/A "unsupported-on-target: eBPF needs the pc tracefs bind" ||
			res R9 FAIL "tracefs at /sys/kernel/tracing: ${kfs_why}"
	elif ! kfs_mounted debugfs /sys/kernel/debug || [[ -z "$(sudo -n ls -A /sys/kernel/debug 2>/dev/null)" ]]; then
		res R9 FAIL "debugfs at /sys/kernel/debug: ${kfs_why:-not listable through sudo}"
	elif ! kfs_mounted bpf /sys/fs/bpf || ! sudo -n test -w /sys/fs/bpf; then
		res R9 FAIL "bpffs at /sys/fs/bpf: ${kfs_why:-not writable through sudo}"
	elif [[ ! -r ${CERT_BTF_VMLINUX:-/sys/kernel/btf/vmlinux} ]]; then
		res R9 FAIL "kernel BTF unavailable at ${CERT_BTF_VMLINUX:-/sys/kernel/btf/vmlinux}"
	elif o="$(sudo -n timeout -k 5 30 bpftrace -q -e 'tracepoint:sched:sched_process_exec /pid == cpid/ { printf("cert-bpf-ok\n"); exit(); }' -c /usr/bin/true 2>&1)" && grep -Fxq cert-bpf-ok <<<"${o}"; then
		res R9 PASS "debugfs and bpffs usable; sudo bpftrace attached a tracepoint program"
	else
		res R9 FAIL "bpftrace: ${o}"
	fi
fi

if want R10; then
	if [[ ${probe_target} == mac ]]; then
		res R10 N/A "unsupported-on-target: system-wide perf on Docker Desktop"
	elif ! sudo -n true 2>/dev/null; then
		res R10 FAIL "passwordless sudo unavailable for $(id -un)"
	elif ! kfs_mounted tracefs /sys/kernel/tracing; then
		# Only pc guests bind the host tracefs (tasks/lib/guest-run-flags.sh).
		[[ ${probe_target} == local && -n ${CERT_TARGET:-} && ${kfs_rc} -eq 1 ]] &&
			res R10 N/A "unsupported-on-target: system-wide perf needs the pc tracefs bind" ||
			res R10 FAIL "tracefs at /sys/kernel/tracing: ${kfs_why}"
	else
		# Exercise all CPUs with an event filter specific to this run's executable.
		# A script, not a /bin/true link: Ubuntu's uutils multicall binary rejects a
		# foreign argv[0].
		if printf '#!/bin/sh\nexit 0\n' >"${PROBE}/perf-child" && chmod 0755 "${PROBE}/perf-child" &&
			o="$(sudo -n timeout -k 5 20 perf record -a -o "${PROBE}/all.data" -e sched:sched_process_exec \
				--filter "filename == \"${PROBE}/perf-child\"" -- "${PROBE}/perf-child" 2>&1)" &&
			o="$(sudo -n timeout -k 5 15 perf script -i "${PROBE}/all.data" -F event,trace 2>&1)" &&
			grep -Fq "filename=${PROBE}/perf-child" <<<"${o}"; then
			res R10 PASS "sudo perf record -a captured the probe exec tracepoint"
		else
			res R10 FAIL "system-wide perf exec probe: ${o:-no sample}"
		fi
	fi
fi

# --- U. CPU target & PGO/LTO --------------------------------------------------
if [[ ${ARCH} == "aarch64" ]]; then
	targets="armv8-a armv8.2-a armv8.6-a apple-m2"
	tflags() { case "$1" in apple-m2) echo "-mcpu=apple-m2" ;; *) echo "-march=$1" ;; esac; }
else
	targets="x86-64 x86-64-v3 x86-64-v3+tune znver3"
	tflags() {
		case "$1" in
		x86-64) echo "-march=x86-64" ;;
		x86-64-v3) echo "-march=x86-64-v3" ;;
		x86-64-v3+tune) echo "-march=x86-64-v3 -mtune=znver3" ;;
		znver3) echo "-march=znver3" ;;
		esac
	}
fi

if want U1; then
	bad=""
	for t in ${targets}; do
		# shellcheck disable=SC2046
		"${G}" -O2 $(tflags "${t}") -c -x c++ /dev/null -o /dev/null 2>/dev/null || bad="${bad} gcc:${t}"
		# shellcheck disable=SC2046
		"${L}" -O2 $(tflags "${t}") -c -x c++ /dev/null -o /dev/null 2>/dev/null || bad="${bad} clang:${t}"
	done
	[[ ${ARCH} == "aarch64" ]] && natf="-mcpu" || natf="-march"
	nat="$("${G}" "${natf}=native" -Q --help=target 2>/dev/null | awk -v k="${natf}=" '$1 == k {print $2; exit}' || true)"
	[[ -z ${bad} ]] &&
		res U1 PASS "both compilers accept ${targets}; gcc ${natf}=native => ${nat:-unknown}" ||
		res U1 FAIL "rejected:${bad}"
fi

want U2 && res U2 N/A "ISA extension diff informational only (targets verified in U1)"

if want U5; then
	ref="$("${G}" -std=c++26 -O2 "${PROBE}/bench.cpp" -o "${PROBE}/u5r" && "${PROBE}/u5r")" || ref=""
	ok=""
	[[ -n ${ref} ]] && out="$("${G}" -std=c++26 -O2 -flto=auto "${PROBE}/bench.cpp" -o "${PROBE}/u5a" 2>&1 && "${PROBE}/u5a")" && [[ ${out} == "${ref}" ]] && ok="${ok} gcc-lto"
	[[ -n ${ref} ]] && out="$("${L}" -std=c++26 -O2 -flto=thin -fuse-ld=lld "${PROBE}/bench.cpp" -o "${PROBE}/u5b" 2>&1 && "${PROBE}/u5b")" && [[ ${out} == "${ref}" ]] && ok="${ok} clang-thinlto"
	[[ -n ${ref} ]] && "${G}" -std=c++26 -O2 -fprofile-generate="${PROBE}" "${PROBE}/bench.cpp" -o "${PROBE}/u5g" >/dev/null 2>&1 &&
		"${PROBE}/u5g" >/dev/null &&
		out="$("${G}" -std=c++26 -O2 -fprofile-use="${PROBE}" -Werror=missing-profile "${PROBE}/bench.cpp" -o "${PROBE}/u5g" 2>&1 && "${PROBE}/u5g")" &&
		[[ ${out} == "${ref}" ]] &&
		ok="${ok} gcc-pgo"
	[[ -n ${ref} ]] && "${L}" -std=c++26 -O2 -fprofile-generate "${PROBE}/bench.cpp" -o "${PROBE}/u5c" >/dev/null 2>&1 &&
		LLVM_PROFILE_FILE="${PROBE}/u5.profraw" "${PROBE}/u5c" >/dev/null &&
		llvm-profdata-23 merge -o "${PROBE}/u5.profdata" "${PROBE}/u5.profraw" &&
		out="$("${L}" -std=c++26 -O2 -fprofile-use="${PROBE}/u5.profdata" "${PROBE}/bench.cpp" -o "${PROBE}/u5d" 2>&1 && "${PROBE}/u5d")" &&
		[[ ${out} == "${ref}" ]] &&
		ok="${ok} clang-pgo"
	[[ ${ok} == " gcc-lto clang-thinlto gcc-pgo clang-pgo" ]] &&
		res U5 PASS "LTO + PGO match ref output:${ok}" ||
		res U5 FAIL "passed:${ok:- none}"
fi

# --- V. Container runtime -----------------------------------------------------
if want V1; then
	# Read this guest's own cgroup: under --cgroupns host the root has no limit files.
	v1cg="$(awk -F: '$1 == 0 {print $3; exit}' /proc/self/cgroup 2>/dev/null || true)"
	cm="$(cat "/sys/fs/cgroup${v1cg%/}/cpu.max" 2>/dev/null || true)"
	mm="$(cat "/sys/fs/cgroup${v1cg%/}/memory.max" 2>/dev/null || true)"
	n="$(nproc)"
	[[ ${cm} == "max "* && ${mm} == "max" && -n ${HOST_THREADS} && ${n} == "${HOST_THREADS}" ]] &&
		res V1 PASS "cpu.max '${cm}', memory.max ${mm}, nproc ${n} = host ${HOST_THREADS} ${HK}" ||
		res V1 FAIL "cgroup /sys/fs/cgroup${v1cg%/}: cpu.max '${cm}', memory.max '${mm}', nproc ${n}, host ${HOST_THREADS:-unknown} ${HK}"
fi

if want V2; then
	if uid="$(timeout 10 unshare --user --map-root-user --pid --fork --mount-proc id -u 2>&1)" && [[ ${uid} == 0 ]]; then
		res V2 PASS "unshare --user --map-root-user --pid --fork --mount-proc mapped uid 0 with fresh /proc ${HK}"
	else
		res V2 FAIL "unshare --user --map-root-user --pid --fork --mount-proc id -u: ${uid:-no uid returned} ${HK}"
	fi
fi

if want V3; then
	cg="$(awk -F: '$1 == 0 {print $3; exit}' /proc/self/cgroup 2>/dev/null || true)"
	pm=max
	at="none set"
	p="/sys/fs/cgroup${cg%/}"
	while :; do
		if [[ -r "${p}/pids.max" ]]; then
			v="$(cat "${p}/pids.max")"
			if [[ ${v} != "max" ]] && [[ ${pm} == "max" || ${v} -lt ${pm} ]]; then
				pm="${v}"
				at="${p#/sys/fs/cgroup}"
				at="${at:-/}"
			fi
		fi
		[[ ${p} == "/sys/fs/cgroup" ]] && break
		p="${p%/*}"
	done
	ok=no
	[[ ${pm} == "max" || ${pm} -ge 32768 ]] && ok=yes
	[[ -n ${cg} ]] || ok=no
	ev="pids.max ${pm} (${at}); nofile $(ulimit -n); /dev/shm $(df -h /dev/shm | awk 'NR==2 {print $2}')"
	[[ ${ok} == "yes" ]] && res V3 PASS "${ev} ${HK}" || res V3 FAIL "${ev} ${HK}"
fi

if want V4; then
	fs="$(stat -fc %T "${BUILD_DIR}" 2>/dev/null)" || fs=""
	if [[ -d ${BUILD_DIR} && -w ${BUILD_DIR} && -n ${fs} && ${fs} != overlay* ]]; then
		V4_TMP="$(mktemp -d "${BUILD_DIR}/.v4_cm.XXXXXX" 2>/dev/null || true)"
		out=""
		m_rc=1
		if [[ -n ${V4_TMP} && -d ${V4_TMP} ]]; then
			if cmake -S "${PROBE}/cmake" -B "${V4_TMP}/build" -G Ninja -DCMAKE_CXX_COMPILER="${G}" >"${V4_TMP}/build.log" 2>&1 &&
				cmake --build "${V4_TMP}/build" >>"${V4_TMP}/build.log" 2>&1; then
				m_rc=0
				out="$("${V4_TMP}/build/m" 2>&1)" || m_rc=$?
			fi
			rm -rf "${V4_TMP}"
			V4_TMP=""
		fi
		[[ ${m_rc} -eq 0 && ${out} == *"${CMAKE_PROBE_OK}"* ]] &&
			res V4 PASS "BUILD_DIR ${BUILD_DIR} on ${fs} (non-overlayfs), writable, CMake build ok" ||
			res V4 FAIL "BUILD_DIR ${BUILD_DIR} (${fs}) CMake probe failed (rc=${m_rc})"
	else
		res V4 FAIL "BUILD_DIR '${BUILD_DIR}' fs='${fs:-missing}' writable=$([[ -w ${BUILD_DIR} ]] && echo yes || echo no). Run stat -fc %T '${BUILD_DIR}'"
	fi
fi

if want V5; then
	if [[ $(ulimit -l) != unlimited ]]; then
		res V5 FAIL "expected unlimited locked memory, got $(ulimit -l) KiB"
	elif o="$("${G}" "${PROBE}/mlock.cpp" -o "${PROBE}/mlock" 2>&1 && "${PROBE}/mlock" 2>&1)"; then
		res V5 PASS "mlock and munlock succeeded on a 4 KiB buffer"
	else
		res V5 FAIL "memory lock probe: ${o}"
	fi
fi

if want V6; then
	if o="$(chrt --fifo 1 /bin/true 2>&1)"; then
		res V6 PASS "child ran under SCHED_FIFO at priority 1"
	else
		res V6 FAIL "SCHED_FIFO probe: ${o}"
	fi
fi

if want V7; then
	if o="$("${G}" "${PROBE}/uring.cpp" -luring -o "${PROBE}/uring" 2>&1 && timeout 10 "${PROBE}/uring" 2>&1)"; then
		res V7 PASS "io_uring completed one NOP"
	else
		res V7 FAIL "io_uring: ${o}"
	fi
fi

if [[ -n ${only_raw} ]]; then
	known=${reported}
	IFS=, read -r -a requested <<<"${only_raw}"
	for tok in "${requested[@]}"; do
		[[ ${known} == *",${tok},"* ]] || res "${tok}" FAIL "Unknown selection. Correct or remove ${tok} from --only."
	done
fi
total=$((pass_cnt + fail_cnt + na_cnt))
printf 'SUMMARY pass=%d fail=%d na=%d total=%d\n' "${pass_cnt}" "${fail_cnt}" "${na_cnt}" "${total}"

json_rc=0
if [[ -n ${json_out} ]]; then
	python3 -I -B - "${results_jsonl}" "${json_out}" "${pass_cnt}" "${fail_cnt}" "${na_cnt}" "${ARCH}" "${IMAGE_BASE}" <<'PY' || json_rc=$?
import json, sys
from pathlib import Path

rows = []
with open(sys.argv[1], encoding="utf-8", errors="replace", newline="\n") as fh:
	for raw in fh:
		raw = raw.removesuffix("\n")
		if not raw:
			continue
		cid, st, ev = raw.split("\t", 2)
		rows.append({"id": cid, "status": st, "evidence": ev})
payload = {
	"arch": sys.argv[6],
	"base_digest": sys.argv[7],
	"pass": int(sys.argv[3]),
	"fail": int(sys.argv[4]),
	"na": int(sys.argv[5]),
	"checks": rows,
}
Path(sys.argv[2]).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
PY
fi

[[ ${json_rc} -eq 0 && ${total} -gt 0 && ${fail_cnt} -eq 0 ]]
