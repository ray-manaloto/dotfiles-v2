#!/bin/bash
# pc Hub lgtm entrypoint wrapper (dotfiles-v2 #285, D7). The image ignores Grafana's *__FILE variables
# (proven on the pinned digest: GF_SECURITY_ADMIN_PASSWORD__FILE left the default admin/admin login working),
# so the admin password is read from the mounted file into the lgtm process environment only. It never
# appears in compose, `docker inspect`, `.env` or a command line; the residual is the in-container environ.
#
# Fails closed (exit 64) unless the admin and viewer password files exist, hold at least 32 safe characters,
# are not a default and differ. It then rotates the admin password on an existing Grafana database (the
# env var only seeds a new one), provisions or rotates the read-only `pc-hub-viewer` login used by query
# canaries (a background task once Grafana answers) and supervises the image entrypoint, stopping the container
# when the viewer cannot be pinned to the Viewer role without server-admin.
set -euo pipefail
unset GRAFANA_API_USER GRAFANA_API_PASS

secrets_dir=${PC_HUB_SECRETS_MOUNT:-/run/pc-hub-secrets}
viewer_login=pc-hub-viewer
grafana_bin=/otel-lgtm/grafana/bin/grafana
db=/data/grafana/data/grafana.db

die() {
	echo "lgtm refusing to start: $1" >&2
	exit 64
}

read_secret() {
	local file="${secrets_dir}/$1" value
	[[ -f ${file} && -r ${file} ]] || die "secret file $1 is missing or unreadable"
	value=$(<"${file}")
	((${#value} >= 32)) || die "secret $1 is shorter than 32 characters"
	[[ ${value} =~ ^[A-Za-z0-9._~+/=-]+$ ]] || die "secret $1 has characters outside [A-Za-z0-9._~+/=-]"
	# shellcheck disable=SC2016 # a literal ${ marks an unresolved reference
	case "${value,,}" in
	admin* | password* | changeme* | grafana* | *'${'*) die "secret $1 is a default or an unresolved reference" ;;
	esac
	printf '%s' "${value}"
}

admin_password=$(read_secret grafana_admin_password)
viewer_password=$(read_secret grafana_viewer_password)
[[ ${admin_password} != "${viewer_password}" ]] || die "admin and viewer passwords must differ"

export GF_SECURITY_ADMIN_USER=admin
export GF_SECURITY_ADMIN_PASSWORD="${admin_password}"
export GF_PATHS_HOME=/data/grafana GF_PATHS_DATA=/data/grafana/data

if [[ -f ${db} ]]; then
	"${grafana_bin}" cli --homepath /otel-lgtm/grafana admin reset-admin-password --password-from-stdin \
		<<<"${admin_password}" >/dev/null || die "could not rotate the admin password on the existing database"
fi

grafana_api_once() { # method path [json]; credentials travel through a curl config on a pipe, never argv
	local method=$1 path=$2 body=${3:-}
	local user=${GRAFANA_API_USER:-admin} pass=${GRAFANA_API_PASS:-${admin_password}}
	curl -sS -m 10 -o /tmp/grafana-api.out -w '%{http_code}' -K <(
		printf 'user = "%s:%s"\nrequest = "%s"\nurl = "http://127.0.0.1:3000/grafana%s"\n' \
			"${user}" "${pass}" "${method}" "${path}"
		printf 'header = "Content-Type: application/json"\n'
		[[ -z ${body} ]] || printf 'data = "%s"\n' "${body//\"/\\\"}"
	)
}

# Grafana answers 5xx (a locked SQLite database) for a few seconds after /api/health turns 200 on a slow
# native runner; retry those a bounded number of times, and surface Grafana's own error body on a final failure.
# A POST is never retried: it may have created the resource before the 5xx, and a repeat would answer 4xx.
grafana_api() { # method path [json]
	local code attempt
	for attempt in 1 2 3 4 5 6; do
		code=$(grafana_api_once "$@") || code=000
		[[ ${code} =~ ^(5[0-9][0-9]|000)$ && ${1} != POST ]] || break
		((attempt == 6)) || sleep 3
	done
	[[ ${code} =~ ^(2|3|4)[0-9][0-9]$ ]] || echo "lgtm: Grafana ${1} ${2} answered ${code}: $(head -c 300 /tmp/grafana-api.out 2>/dev/null)" >&2
	printf '%s' "${code}"
}

viewer_auth_status() {
	local GRAFANA_API_USER="${viewer_login}" GRAFANA_API_PASS="${viewer_password}"
	grafana_api GET /api/user
}

provision_viewer() {
	local code id
	for _ in $(seq 1 180); do
		code=$(curl -sS -m 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:3000/grafana/api/health 2>/dev/null) || code=000
		[[ ${code} == 200 ]] && break
		sleep 2
	done
	[[ ${code:-000} == 200 ]] || {
		echo "lgtm: Grafana never became healthy; viewer not provisioned" >&2
		return 1
	}
	code=$(grafana_api GET "/api/users/lookup?loginOrEmail=${viewer_login}") || code=000
	if [[ ${code} == 200 ]]; then
		id=$(sed -n 's/.*"id":\([0-9][0-9]*\).*/\1/p' /tmp/grafana-api.out | head -n 1)
		[[ -n ${id} ]] || {
			echo "lgtm: viewer id missing from lookup response" >&2
			return 1
		}
		# Grafana 13+ rejects setting the viewer password to its existing value with HTTP 500
		# (`user.password-same-as-old`); probe the current viewer credentials first and only rotate on 401.
		code=$(viewer_auth_status) || code=000
		if [[ ${code} == 401 ]]; then
			code=$(grafana_api PUT "/api/admin/users/${id}/password" "{\"password\":\"${viewer_password}\"}") || code=000
			[[ ${code} == 200 ]] || {
				echo "lgtm: viewer password rotation failed (${code})" >&2
				return 1
			}
		elif [[ ${code} != 200 ]]; then
			echo "lgtm: viewer credential check failed (${code})" >&2
			return 1
		fi
	else
		code=$(grafana_api POST /api/admin/users \
			"{\"name\":\"PC Hub Viewer\",\"login\":\"${viewer_login}\",\"password\":\"${viewer_password}\"}") || code=000
		[[ ${code} == 200 ]] || {
			echo "lgtm: viewer creation failed (${code})" >&2
			return 1
		}
		id=$(sed -n 's/.*"id":\([0-9][0-9]*\).*/\1/p' /tmp/grafana-api.out | head -n 1)
	fi
	# Enforced on every start, new or existing account: Viewer org role and no server-admin flag.
	code=$(grafana_api PATCH "/api/org/users/${id}" '{"role":"Viewer"}') || code=000
	[[ ${code} == 200 ]] || {
		echo "lgtm: viewer role pin failed (${code})" >&2
		return 1
	}
	code=$(grafana_api PUT "/api/admin/users/${id}/permissions" '{"isGrafanaAdmin":false}') || code=000
	[[ ${code} == 200 ]] || {
		echo "lgtm: viewer server-admin clear failed (${code})" >&2
		return 1
	}
	rm -f /tmp/grafana-api.out
}

# The wrapper supervises the image entrypoint instead of exec-ing it: an unpinned viewer account must stop
# the container (a signal from inside would be ignored by a PID 1 without a handler), and SIGTERM is
# forwarded so `docker stop` stays graceful.
stopping=0
/otel-lgtm/entrypoint.sh &
main=$!
trap 'stopping=1; kill -TERM "${main}" 2>/dev/null || true' TERM INT
provision_viewer &
prov=$!
# Whichever child ends first decides: a dead image entrypoint must not wait out the provisioning retries
# (the restart policy would be delayed by minutes), and its exit status is preserved.
while kill -0 "${prov}" 2>/dev/null && kill -0 "${main}" 2>/dev/null; do
	sleep 1
done
if ! kill -0 "${main}" 2>/dev/null; then
	prov_rc=0
	if kill -0 "${prov}" 2>/dev/null; then
		kill -TERM "${prov}" 2>/dev/null || true
		wait "${prov}" 2>/dev/null || true
	else
		wait "${prov}" || prov_rc=$?
	fi
	main_rc=0
	wait "${main}" || main_rc=$?
	if ((stopping == 0)); then
		if ((prov_rc != 0)); then
			echo "lgtm: viewer account could not be pinned to Viewer and the image entrypoint exited" >&2
			exit 64
		fi
		if ((main_rc == 0)); then
			echo "lgtm: the image entrypoint exited unexpectedly" >&2
			exit 1
		fi
	fi
	exit "${main_rc}"
fi
prov_rc=0
wait "${prov}" || prov_rc=$?
if ((prov_rc != 0 && stopping == 0)); then
	echo "lgtm: stopping because the viewer account could not be pinned to Viewer" >&2
	kill -TERM "${main}" 2>/dev/null || true
	wait "${main}" || true
	exit 64
fi
main_rc=0
while kill -0 "${main}" 2>/dev/null; do
	wait "${main}" || main_rc=$?
done
if ((stopping == 0 && main_rc == 0)); then
	echo "lgtm: the image entrypoint exited unexpectedly" >&2
	exit 1
fi
exit "${main_rc}"
