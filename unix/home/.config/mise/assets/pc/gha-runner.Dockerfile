# Runner image for the PC's one-job container slots (public repos: glaze, cpp-utilities, dotfiles).
# Base: GitHub's official runner image (Ubuntu 24.04, user `runner`, uid 1001). Toolchains are mise-first: the
# image carries mise and sccache; each repo's own tools are installed by `gha-slot warm` (a trusted step, from the
# repo's default branch) into the slot's tools volume, which jobs see read-only at /cache/mise.
# Bump the versions below; after the merge pc builds, tests and uses it by itself (`mise run pc:apply-merged`, #1821).
ARG RUNNER_VERSION=2.339.1@sha256:c42d2486c3e48af611257202bf1616cceaa916d5b56d5a1c84a5a138d206e84f
ARG MISE_VERSION=2026.12.22@sha256:e1f5580ab239e3eee23fddfcc3c0695c59e9de6a54607d73f9389d13fa73d455
FROM jdxcode/mise:${MISE_VERSION} AS mise
FROM ghcr.io/actions/actions-runner:${RUNNER_VERSION}
ARG SCCACHE_VERSION=0.23.0
ARG UV_VERSION=0.14.0

# The base image names its users; the runner image keeps that.
# hadolint ignore=DL3066
USER root
# Only what mise and typical C/C++ jobs need from the OS; compilers come from mise per repo.
# The base image pins the release; packages follow it.
# hadolint ignore=DL3008
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      ca-certificates curl git xz-utils zstd unzip jq build-essential pkg-config \
 && rm -rf /var/lib/apt/lists/*
COPY --from=mise /usr/local/bin/mise /usr/local/bin/mise
# sccache and uv are baked into the image (installed by mise at build time). uv is what mise's pipx: backend
# uses when pipx itself is absent (repos pin Python tools as pipx:<pkg>, e.g. cpp-utilities' check-jsonschema).
# The shell here is POSIX sh and the pipes only select a path.
# hadolint ignore=DL4006
RUN export MISE_DATA_DIR=/tmp/m MISE_CACHE_DIR=/tmp/c MISE_STATE_DIR=/tmp/s \
 && mise install-into "sccache@${SCCACHE_VERSION}" /opt/sccache && mise install-into "uv@${UV_VERSION}" /opt/uv \
 && ln -s /opt/sccache/*/sccache /usr/local/bin/sccache \
 && for b in uv uvx; do ln -s "$(find /opt/uv -name "$b" -type f | head -1)" /usr/local/bin/$b; done \
 && rm -rf /tmp/m /tmp/c /tmp/s && sccache --version && uv --version

# The job user may not regain root: drop the image's sudo rights and docker group membership.
RUN rm -f /etc/sudoers.d/* && gpasswd -d runner sudo && gpasswd -d runner docker || true

# /cache/mise = tools volume (read-only in jobs, written only by `gha-slot warm` with MISE_DATA_DIR=/cache/mise),
# /cache/sccache = compiler cache volume (writable). In jobs mise's data dir is the job's home, and the tools
# volume is a shared install dir that mise only reads: tools from the default branch come from there, and a tool a
# branch adds installs into the job's home and is thrown away with the container.
ENV MISE_DATA_DIR=/home/runner/.local/share/mise \
    MISE_SHARED_INSTALL_DIRS=/cache/mise/installs \
    MISE_CACHE_DIR=/home/runner/.cache/mise \
    MISE_STATE_DIR=/home/runner/.local/state/mise \
    MISE_YES=1 \
    SCCACHE_DIR=/cache/sccache \
    PATH=/home/runner/.local/share/mise/shims:$PATH

# hadolint ignore=DL3066
USER runner
WORKDIR /home/runner
