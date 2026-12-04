# shellcheck shell=bash
# Keep the lock identity and project operations on the selected SSH daemon.
# shellcheck disable=SC2034
pc_docker=(env -u DOCKER_CONTEXT "DOCKER_HOST=ssh://${host:?}" docker)
