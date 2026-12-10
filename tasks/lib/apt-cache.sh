# shellcheck shell=bash
# The optional pc apt cache (acu-trial on tcp:3142) for image builds and container resolves.
#
# The endpoint is the pc tailnet address, never the SSH alias's hostname: the alias resolves on
# a host shell (MagicDNS), but a Docker Desktop build network namespace cannot resolve it, so a
# hostname that probes healthy on the host still fails every fetch inside the build (seen on a
# Mac container rebuild while `container:up --target mac` could not connect to the cache).
#
# Only a cache whose /healthz answers is ever used: handing apt an unreachable proxy would
# fail every fetch, while no cache leaves the pinned snapshot (and its fail-closed pre-flight)
# in charge. The chosen endpoint is always reported.

# The pc tailnet address. Keep it in sync with tasks/py/lockstep_sync.py and
# unix/home/.config/mise/lib/deps_apt_pin/resolver.py (the two Python readers).
DOTFILES_PC_APT_CACHE_FALLBACK="http://100.123.126.7:3142"

# pc_apt_cache_url: print the healthy cache URL (or nothing).
pc_apt_cache_url() {
	local url="${DOTFILES_PC_APT_CACHE_FALLBACK}"
	if curl -fsS --noproxy '*' --max-time 2 "${url}/healthz" >/dev/null 2>&1; then
		printf 'apt cache: using %s (healthz ok)\n' "${url}" >&2
		printf '%s\n' "${url}"
		return 0
	fi
	printf 'apt cache: %s is unreachable; building without the cache\n' "${url}" >&2
	return 0
}
