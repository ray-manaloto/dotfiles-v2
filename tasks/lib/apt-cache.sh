# shellcheck shell=bash
# The optional pc apt cache (acu-trial on tcp:3142) for image builds and container resolves.
#
# The primary endpoint is the address the SSH alias resolves to. That name can be a MagicDNS
# name another host does not resolve (the Mac today: `ssh -G pc` says `nzxth1desktop`, which
# has no A record there, while the tailnet address answers), so the pc tailnet address is the
# fallback and never the primary.
#
# Only a cache whose /healthz answers is ever used: handing apt an unreachable proxy would
# fail every fetch, while no cache leaves the pinned snapshot (and its fail-closed pre-flight)
# in charge. The chosen endpoint is always reported.

# The pc tailnet address. Keep it in sync with tasks/py/lockstep_sync.py and
# unix/home/.config/mise/lib/deps_apt_pin/resolver.py (the two Python readers).
DOTFILES_PC_APT_CACHE_FALLBACK="http://100.123.126.7:3142"

# pc_apt_cache_url <ssh-host-alias>: print the first healthy cache URL (or nothing).
pc_apt_cache_url() {
	local alias="$1" host url
	host="$(ssh -G "${alias}" 2>/dev/null | awk '$1 == "hostname" && !found { print $2; found = 1 }')" || host=""
	for url in ${host:+http://${host}:3142} "${DOTFILES_PC_APT_CACHE_FALLBACK}"; do
		if curl -fsS --noproxy '*' --max-time 2 "${url}/healthz" >/dev/null 2>&1; then
			if [ "${url}" = "http://${host}:3142" ]; then
				printf 'apt cache: using %s (healthz ok)\n' "${url}" >&2
			else
				printf 'apt cache: using the pc tailnet fallback %s (healthz ok; %s does not resolve or answer from this host)\n' \
					"${url}" "${host:-${alias}}" >&2
			fi
			printf '%s\n' "${url}"
			return 0
		fi
	done
	printf 'apt cache: %s and %s are unreachable; building without the cache\n' \
		"${host:-${alias}}" "${DOTFILES_PC_APT_CACHE_FALLBACK}" >&2
	return 0
}
