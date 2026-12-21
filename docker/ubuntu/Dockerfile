# Hermetic apt inputs (G26, D87): the private, digest-pinned apt mirror for APT::Snapshot (verbatim signed
# InRelease, its indexes and every .deb this build installs), published by the apt-mirror workflow and
# pinned with `mise run deps:apt-mirror pin`; the tag must equal APT::Snapshot (doctor apt-mirror-pin).
# Builds without package access (forks) pass APT_MIRROR_IMAGE=scratch and install from the pinned
# snapshot instead (docker/ubuntu/apt-mirror-image.sh decides); never from an unpinned archive.
ARG APT_MIRROR_IMAGE=ghcr.io/ray-manaloto/dotfiles-v2-apt-mirror:20261201T192657Z@sha256:7d3e7c74d00b4b75e084906a99f3f1916a163bce0d62e53934643ad7bd398995

FROM ghcr.io/jdx/mise:2026.12.14@sha256:68ceb7211167d149314203a33d18f004085412d61b0187b2923b564b43586ea7 AS mise

# hadolint ignore=DL3006
FROM ${APT_MIRROR_IMAGE} AS apt-mirror

# Install the LLVM 23 toolchain from the official llvm/llvm-project release tarball through mise
# (docker/ubuntu/llvm/mise.toml; its mise.lock records each platform's url, sha256 and GitHub attestation), not
# apt.llvm.org: that suite keeps only the newest build, so exact apt pins expired in about a day. The install is
# trimmed to what the former apt packages provided (no flang/MLIR/Fortran, static LLVM libraries or developer
# headers) and lands at /usr/lib/llvm-23, the path the apt packages used, with versioned `<tool>-23` aliases in
# /usr/local/bin. The untrimmed install (about 11 GB) is removed in the same RUN.
FROM ubuntu:26.10@sha256:29ac5e68db830ab61b7d77c1ffdb78c73f0631de88a5d77bf4399868f64f38dd AS llvm-tarball

ARG TARGETARCH

ENV DEBIAN_FRONTEND=noninteractive \
    HOME=/opt/llvm/home \
    MISE_DATA_DIR=/opt/llvm/data \
    MISE_CACHE_DIR=/opt/llvm/cache \
    MISE_STATE_DIR=/opt/llvm/state \
    MISE_CONFIG_DIR=/opt/llvm/global \
    MISE_TRUSTED_CONFIG_PATHS=/opt/llvm \
    MISE_ENV="" \
    MISE_YES=1 \
    MISE_LOCKED=1
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

COPY --from=mise /usr/local/bin/mise /usr/local/bin/mise
COPY --from=mise /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY unix/home/.config/mise/assets/container/apt-snapshot.conf \
    unix/home/.config/mise/assets/container/apt-sources.sh \
    /tmp/apt/
COPY docker/ubuntu/llvm/mise.toml docker/ubuntu/llvm/mise.lock /opt/llvm/
WORKDIR /opt/llvm

# apt-sources.sh pins the only apt source to the mirror (or, without one, the snapshot) for APT::Snapshot.
# hadolint ignore=DL3008
RUN --mount=type=bind,from=apt-mirror,target=/mirror \
    --mount=type=cache,id=apt-cache-llvm-${TARGETARCH},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lib-llvm-${TARGETARCH},target=/var/lib/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && bash /tmp/apt/apt-sources.sh /tmp/apt/apt-snapshot.conf /mirror >/dev/null \
    && apt-get update -o Acquire::Retries=8 -o Acquire::Retries::Delay::Maximum=60 -o APT::Update::Error-Mode=any \
        -o Acquire::https::CaInfo=/etc/ssl/certs/ca-certificates.crt \
    && apt-get install -y --no-install-recommends -o Acquire::Retries=8 -o Acquire::Retries::Delay::Maximum=60 \
        -o Acquire::https::CaInfo=/etc/ssl/certs/ca-certificates.crt ca-certificates curl zstd \
    && bash /tmp/apt/apt-sources.sh --final /tmp/apt/apt-snapshot.conf >/dev/null \
    && rm -rf /var/lib/apt/lists/*

# `mise install --locked` downloads the asset mise.lock names for this platform and checks its sha256. The
# provenance marker records the installed version, asset and sha256 (from the lock) for cpp-cert check A7.
# mise keeps the downloaded release in its cache, a BuildKit cache mount shared with offload-runtimes, so the
# layer holds only the trimmed tree.
RUN --mount=type=cache,id=mise-llvm-cache-${TARGETARCH},target=/opt/llvm/cache,sharing=locked \
    case "${TARGETARCH}" in \
        amd64) platform=linux-x64 ;; \
        arm64) platform=linux-arm64 ;; \
        *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && mise install --locked llvm \
    && src="$(mise where llvm)" && ver="${src##*/}" \
    && entry="$(sed -n "/^\[tools\.llvm\.\"platforms\.${platform}\"\]$/,/^\[/p" mise.lock)" \
    && sha="$(sed -n 's/^checksum = "sha256:\([0-9a-f]\{64\}\)"$/\1/p' <<<"${entry}")" \
    && url="$(sed -n 's/^url = "\(.*\)"$/\1/p' <<<"${entry}")" && asset="${url##*/}" \
    && [[ ${ver} == 23.* && -n ${sha} && ${asset} == "LLVM-${ver}-Linux-"*.tar.zst ]] \
    && mkdir -p /out/usr/lib/llvm-23 /out/usr/local/bin \
    && tar -C "${src}" -cf - . | tar -C /out/usr/lib/llvm-23 --no-wildcards-match-slash \
        --exclude='*/bin/flang*' --exclude='*/bin/bbc' --exclude='*/bin/fir-*' --exclude='*/bin/f18-*' --exclude='*/bin/tco' \
        --exclude='*/bin/mlir-*' --exclude='*/bin/tblgen-*' --exclude='*/bin/*-tblgen' --exclude='*/bin/clang-sycl-linker' \
        --exclude='*/bin/clang-nvlink-wrapper' --exclude='*/bin/clang-repl' --exclude='*/bin/clang-ssaf-*' \
        --exclude='*/bin/llvm-lto' --exclude='*/bin/llvm-lto2' --exclude='*/bin/llvm-reduce' --exclude='*/bin/llvm-ir2vec' \
        --exclude='*/bin/llvm-dwarfutil' --exclude='*/bin/llvm-split' --exclude='*/bin/llvm-c-test' --exclude='*/bin/llvm-gsymutil' \
        --exclude='*/bin/llvm-exegesis' --exclude='*/bin/llvm-jitlink' --exclude='*/bin/lldb-instr' \
        --exclude='*/bin/clang-linker-wrapper' --exclude='*/bin/clang-extdef-mapping' --exclude='*/bin/dsymutil' \
        --exclude='*/lib/libclang-cpp*' \
        --exclude='*/lib/*.a' --exclude='*/lib/libMLIR*' --exclude='*/lib/libmlir*' --exclude='*/lib/libFortran*' \
        --exclude='*/lib/libflang*' --exclude='*/lib/libFIR*' --exclude='*/lib/libHLFIR*' --exclude='*/lib/objects-RELEASE' \
        --exclude='*/include/mlir*' --exclude='*/include/flang' --exclude='*/include/llvm' --exclude='*/include/llvm-c' \
        --exclude='*/include/clang' --exclude='*/include/clang-c' --exclude='*/include/lld' --exclude='*/include/lldb' \
        --exclude='*/include/polly' -xf - \
    && for f in /out/usr/lib/llvm-23/bin/*; do \
        n="${f##*/}"; \
        case "${n}" in *-23) continue ;; esac; \
        ln -sfn "/usr/lib/llvm-23/bin/${n}" "/out/usr/local/bin/${n}-23"; \
    done \
    && mkdir -p /out/etc/ld.so.conf.d \
    && { for d in /out/usr/lib/llvm-23/lib/*-unknown-linux-gnu /out/usr/lib/llvm-23/lib; do echo "${d#/out}"; done; } > /out/etc/ld.so.conf.d/llvm-23.conf \
    && printf 'version=%s\nasset=%s\nsha256=%s\n' "${ver}" "${asset}" "${sha}" > /out/usr/lib/llvm-23/.dotfiles-llvm-tarball \
    && /out/usr/lib/llvm-23/bin/clang --version | head -1 | grep -F "clang version ${ver%%.*}." \
    && mise uninstall --all llvm

FROM ubuntu:26.10@sha256:29ac5e68db830ab61b7d77c1ffdb78c73f0631de88a5d77bf4399868f64f38dd AS development

LABEL org.opencontainers.image.base.digest="sha256:29ac5e68db830ab61b7d77c1ffdb78c73f0631de88a5d77bf4399868f64f38dd"

ARG DOTFILES_APT_CACHE=""
# Seconds each phase 1a package install may take before apt-snapshot-guard.sh stops it with a
# clear snapshot message (healthy: 1-3 minutes); raise it for slow local links.
ARG DOTFILES_APT_DEADLINE=1200
ARG DOTFILES_V2_ROOT=/workspace
ARG TARGETARCH

# ZCODE_CREDENTIAL_SECRET_FILE is a path inside a runtime volume, not a secret value.
# hadolint ignore=DL3064
ENV container=docker \
    DEBIAN_FRONTEND=noninteractive \
    HOME=/home/dev \
    CLAUDE_CONFIG_DIR=/home/dev/.claude \
    ZCODE_CREDENTIAL_SECRET_FILE=/home/dev/.zcode/v2/credential-secret \
    DOTFILES_V2_ROOT=${DOTFILES_V2_ROOT} \
    MISE_DATA_DIR=/opt/mise \
    MISE_CACHE_DIR=/opt/mise/cache \
    MISE_ENV=container \
    MISE_YES=1 \
    MISE_TRUSTED_CONFIG_PATHS=${DOTFILES_V2_ROOT}:/workspace:/project:/home/dev/.config/mise \
    PATH=/home/dev/.config/agent-secrets/bin:/opt/mise/shims:/home/dev/.opencode/bin:/home/dev/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/lib/llvm-23/bin:/usr/sbin:/usr/bin:/sbin:/bin

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

COPY --from=mise /usr/local/bin/mise /usr/local/bin/mise
COPY --from=mise /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=llvm-tarball /out/ /
# The tarball keeps libc++/libc++abi/libunwind/libomp under lib/<triple>; register them like the apt packages did.
RUN ldconfig

# Phase 1a-cpp (root): heavy C++26 apt toolchain layer, isolated from container dotfile/dir edits.
COPY unix/home/.config/mise/config.container-cpp.toml \
    unix/home/.config/mise/config.ubuntu-cache.toml \
    /tmp/phase1-cpp/
COPY unix/home/.config/mise/assets/container/apt-snapshot.conf /tmp/phase1-cpp/assets/container/apt-snapshot.conf
COPY unix/home/.config/mise/assets/container/apt-snapshot-preflight.sh /tmp/phase1-cpp/assets/container/apt-snapshot-preflight.sh
COPY unix/home/.config/mise/assets/container/apt-snapshot-guard.sh /tmp/phase1-cpp/assets/container/apt-snapshot-guard.sh
COPY unix/home/.config/mise/assets/container/apt-sources.sh /tmp/phase1-cpp/assets/container/apt-sources.sh

RUN --mount=type=bind,from=apt-mirror,target=/mirror \
    --mount=type=cache,id=apt-cache-${TARGETARCH},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lib-${TARGETARCH},target=/var/lib/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean /etc/apt/sources.list.d/mise-*.sources \
    && export HOME=/tmp/phase1-home \
      XDG_DATA_HOME=/tmp/phase1-home/data \
      XDG_STATE_HOME=/tmp/phase1-home/state \
      XDG_CACHE_HOME=/tmp/phase1-home/cache \
      MISE_DATA_DIR=/tmp/phase1-mise \
      MISE_CACHE_DIR=/tmp/phase1-mise/cache \
      MISE_STATE_DIR=/tmp/phase1-mise/state \
      MISE_CONFIG_DIR=/tmp/phase1-cpp \
      MISE_TRUSTED_CONFIG_PATHS=/tmp/phase1-cpp \
    && mise --version \
    && apt_mode="$(bash /tmp/phase1-cpp/assets/container/apt-sources.sh /tmp/phase1-cpp/assets/container/apt-snapshot.conf /mirror)" \
    && envs="container-cpp" \
    && if [ "${apt_mode}" = cache ]; then envs="${envs},ubuntu-cache"; \
       elif [ "${apt_mode}" = mirror ]; then echo "apt: digest-pinned mirror, no snapshot preflight"; \
       else bash /tmp/phase1-cpp/assets/container/apt-snapshot-preflight.sh /tmp/phase1-cpp/assets/container/apt-snapshot.conf; fi \
    && APT_SNAPSHOT_DEADLINE="${DOTFILES_APT_DEADLINE}" bash /tmp/phase1-cpp/assets/container/apt-snapshot-guard.sh \
       /tmp/phase1-cpp/assets/container/apt-snapshot.conf mise -E "${envs}" bootstrap --only packages,files --yes \
    && bash /tmp/phase1-cpp/assets/container/apt-sources.sh --final /tmp/phase1-cpp/assets/container/apt-snapshot.conf >/dev/null \
    && if [ -x /usr/bin/perf ]; then setcap cap_perfmon,cap_sys_ptrace=ep /usr/bin/perf; fi \
    && rm -rf /etc/apt/apt.conf.d/01proxy /etc/apt/apt.conf.d/39-apt-cache-proxy /etc/apt/apt.conf.d/40-apt-cache-routes \
       /tmp/phase1-cpp /tmp/phase1-home /tmp/phase1-mise

# Verify every dynamic ELF binary and shared library in the trimmed LLVM tarball resolves after Phase 1a-cpp runtime libs land.
RUN ldconfig \
    && [ -d /usr/lib/llvm-23/bin ] && [ -d /usr/lib/llvm-23/lib ] \
    && find /usr/lib/llvm-23/bin /usr/lib/llvm-23/lib -type f -print0 > /tmp/llvm-files \
    && : > /tmp/llvm-missing \
    && checked=0 \
    && while IFS= read -r -d "" f; do \
        case "$f" in /usr/lib/llvm-23/bin/*|*.so|*.so.*) ;; *) continue ;; esac; \
        magic="$(od -An -tx1 -N4 "$f" | tr -d ' \n')" || { echo "failed to read $f" >&2; exit 1; }; \
        [ "$magic" = "7f454c46" ] || continue; \
        phdrs="$(readelf -l "$f")" || { echo "readelf failed on $f" >&2; exit 1; }; \
        case "$phdrs" in *DYNAMIC*) ;; *) continue ;; esac; \
        checked=$((checked + 1)); \
        out="$(ldd "$f" 2>&1)" || { echo "ldd failed on $f: $out" >&2; exit 1; }; \
        printf '%s\n' "$out" | awk -v f="$f" '/not found/ { print f ": " $0 }' >> /tmp/llvm-missing || { echo "awk failed on $f" >&2; exit 1; }; \
    done < /tmp/llvm-files \
    && rm -f /tmp/llvm-files \
    && if [ "$checked" -eq 0 ]; then echo "no dynamic ELF files found under /usr/lib/llvm-23" >&2; exit 1; fi \
    && if [ -s /tmp/llvm-missing ]; then echo "unresolved shared libraries in the LLVM tarball:" >&2; cat /tmp/llvm-missing >&2; rm -f /tmp/llvm-missing; exit 1; fi \
    && rm -f /tmp/llvm-missing

# Phase 1a-base (root): accounts, base tools, directories, and profile files.
COPY unix/home/.config/mise/config.container-prune-ubuntu.toml \
    unix/home/.config/mise/config.container.toml \
    unix/home/.config/mise/config.linux.toml \
    unix/home/.config/mise/config.ubuntu-cache.toml \
    /tmp/phase1/
COPY unix/home/.config/mise/assets/container/ /tmp/phase1/assets/container/

RUN --mount=type=bind,from=apt-mirror,target=/mirror \
    --mount=type=cache,id=apt-cache-${TARGETARCH},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lib-${TARGETARCH},target=/var/lib/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && export HOME=/tmp/phase1-home \
      XDG_DATA_HOME=/tmp/phase1-home/data \
      XDG_STATE_HOME=/tmp/phase1-home/state \
      XDG_CACHE_HOME=/tmp/phase1-home/cache \
      MISE_DATA_DIR=/tmp/phase1-mise \
      MISE_CACHE_DIR=/tmp/phase1-mise/cache \
      MISE_STATE_DIR=/tmp/phase1-mise/state \
      MISE_CONFIG_DIR=/tmp/phase1 \
      MISE_TRUSTED_CONFIG_PATHS=/tmp/phase1 \
    && mise --version \
    && mise -E container-prune-ubuntu bootstrap --only accounts --yes \
    && rm -f /etc/apt/sources.list.d/mise-*.sources \
    && apt_mode="$(bash /tmp/phase1/assets/container/apt-sources.sh /tmp/phase1/assets/container/apt-snapshot.conf /mirror)" \
    && envs="container,linux" \
    && if [ "${apt_mode}" = cache ]; then envs="${envs},ubuntu-cache"; \
       elif [ "${apt_mode}" = mirror ]; then echo "apt: digest-pinned mirror, no snapshot preflight"; \
       else bash /tmp/phase1/assets/container/apt-snapshot-preflight.sh /tmp/phase1/assets/container/apt-snapshot.conf; fi \
    && APT_SNAPSHOT_DEADLINE="${DOTFILES_APT_DEADLINE}" bash /tmp/phase1/assets/container/apt-snapshot-guard.sh \
       /tmp/phase1/assets/container/apt-snapshot.conf mise -E "${envs}" bootstrap --only accounts,packages,files --yes \
    && bash /tmp/phase1/assets/container/apt-sources.sh --final /tmp/phase1/assets/container/apt-snapshot.conf >/dev/null \
    && visudo -cf /etc/sudoers.d/dev \
    && rm -rf /etc/apt/apt.conf.d/01proxy /etc/apt/apt.conf.d/39-apt-cache-proxy /etc/apt/apt.conf.d/40-apt-cache-routes \
       /tmp/phase1 /tmp/phase1-home /tmp/phase1-mise

USER 1000:1000

# Phase 1b reads only these files: the container/linux config layers, the locks, the two
# `postinstall` hook tasks (bootstrap:skills, host:harden-bins), `bootstrap:*`, the
# `container:phase1b` task that runs them, and what they source.
# Keep this list narrow so a merge that touches nothing here does not rebuild the image
# (tests/test_dockerfile_phase1b_inputs.py guards it). `unix/home/.config/mise/` stays out on purpose.
COPY --chown=1000:1000 unix/home/.config/mise/config.toml unix/home/.config/mise/config.container.toml unix/home/.config/mise/config.linux.toml unix/home/.config/mise/miserc.toml unix/home/.config/mise/mise.lock unix/home/.config/mise/mise.container.lock /tmp/phase1b/
COPY --chown=1000:1000 unix/home/.config/mise/locks/ /tmp/phase1b/locks/
COPY --chown=1000:1000 unix/home/.config/mise/lib/retry-on-download-mismatch.sh unix/home/.config/mise/lib/reviewer_plugins.py unix/home/.config/mise/lib/claude_mirrors.py unix/home/.config/mise/lib/gemini_legacy_skills.py unix/home/.config/mise/lib/plugin_manifest.py /tmp/phase1b/lib/
COPY --chown=1000:1000 unix/home/.config/mise/assets/claude/builtin-commands.txt /tmp/phase1b/assets/claude/
COPY --chown=1000:1000 unix/home/.config/mise/assets/reviewer-plugins.json /tmp/phase1b/assets/
# config.toml reads this file in [vars] (read_json): a missing file fails every mise command, so it ships with the config.
COPY --chown=1000:1000 unix/home/.config/mise/data/models.json /tmp/phase1b/data/
COPY --chown=1000:1000 unix/home/.config/mise/tasks/bootstrap/ /tmp/phase1b/tasks/bootstrap/
COPY --chown=1000:1000 unix/home/.config/mise/tasks/host/harden-bins /tmp/phase1b/tasks/host/harden-bins
COPY --chown=1000:1000 unix/home/.config/mise/tasks/container/phase1b /tmp/phase1b/tasks/container/phase1b

# The lock chmod must precede mise (it reads the locks before any task can run); the rest of
# Phase 1b is the container:phase1b mise task (#719). MISE_AUTO_INSTALL=0 keeps the outer run
# from installing unlocked, outside the task's locked retry-wrapped install.
RUN --mount=type=cache,id=mise-downloads-${TARGETARCH},target=/opt/mise/cache,uid=1000,gid=1000 \
    --mount=type=cache,id=uv-cache-${TARGETARCH},target=/home/dev/.cache/uv,uid=1000,gid=1000 \
    --mount=type=cache,id=cargo-registry-${TARGETARCH},target=/home/dev/.cargo/registry,uid=1000,gid=1000 \
    --mount=type=cache,id=cargo-git-${TARGETARCH},target=/home/dev/.cargo/git,uid=1000,gid=1000 \
    --mount=type=cache,id=cargo-target-${TARGETARCH},target=/home/dev/.cargo/target,uid=1000,gid=1000 \
    chmod 0644 /tmp/phase1b/mise*.lock \
    && find /tmp/phase1b/locks -type f -exec chmod 0644 {} + \
    && chmod +x /tmp/phase1b/tasks/bootstrap/* /tmp/phase1b/tasks/container/phase1b \
    && touch /tmp/phase1b/.phase1b-staging \
    && CARGO_TARGET_DIR=/home/dev/.cargo/target MISE_AUTO_INSTALL=0 MISE_CONFIG_DIR=/tmp/phase1b MISE_TRUSTED_CONFIG_PATHS=/tmp/phase1b mise -E container,linux run container:phase1b

# PID 1 never runs mise (#1051): start-tailscaled execs this root-owned copy, not the /opt/mise/shims/tailscaled
# shim, which loads the bind-mounted /workspace config and dies when the image's mise is below its min_version.
# A copy, not a link: an in-guest prune or tailscale bump can remove the versioned install directory. The image
# owns the daemon version; a rebuild updates it.
USER 0:0
RUN src="$(readlink -f /opt/mise/installs/http-tailscale/latest)/tailscaled" \
    && install -D -m 0755 -o root -g root "${src}" /usr/local/libexec/dotfiles-v2/tailscaled \
    && /usr/local/libexec/dotfiles-v2/tailscaled --version
USER 1000:1000

WORKDIR /workspace
ENV DOTFILES_TS_UDP_PORT=0 DOTFILES_TS_PROXY_PORT=1055
# After the bootstrap layers so this ENV never invalidates their cache; the profile.d file sets the same value.
ENV VCPKG_ROOT=/opt/mise/installs/github-microsoft-vcpkg-tool/latest
COPY --chmod=0755 docker/ubuntu/start-tailscaled /usr/local/bin/start-tailscaled
COPY --chmod=0755 docker/ubuntu/harness-auth-receipt /usr/local/bin/harness-auth-receipt
COPY --chmod=0755 docker/ubuntu/guest-daemons /usr/local/bin/guest-daemons
# mise's fallback data dir resolves to the real one, so a launcher that drops MISE_DATA_DIR (shipkit's land hooks, Codex
# plugin MCP servers) uses the same toolset; /etc/mise/miserc.toml (config.container.toml) restores MISE_ENV=container.
RUN if [ -d /home/dev/.local/share/mise ] && [ ! -L /home/dev/.local/share/mise ]; then rmdir /home/dev/.local/share/mise; fi \
    && ln -sfn /opt/mise /home/dev/.local/share/mise
CMD ["/usr/local/bin/start-tailscaled"]

# Only --target pc-cuda resolves these linux-x64 archives. Copy out the tools
# clang invokes and their inputs so the final image does not carry two SDKs.
FROM development AS cuda-extract
WORKDIR /tmp
COPY docker/ubuntu/cuda/mise.toml docker/ubuntu/cuda/mise.lock ./
RUN export HOME=/tmp/cuda-home MISE_CONFIG_DIR=/tmp MISE_TRUSTED_CONFIG_PATHS=/tmp MISE_ENV="" \
    && export MISE_DATA_DIR=/tmp/cuda-home/data MISE_CACHE_DIR=/tmp/cuda-home/cache \
    && MISE_LOCKED=1 mise install --locked -y \
    && compiler="$(mise where http:cuda-nvcc)" && runtime="$(mise where http:cuda-cudart)" \
    && dest=/tmp/cuda-12.9 && mkdir -p "$dest/bin" "$dest/nvvm" \
    && cp "$compiler/bin/ptxas" "$compiler/bin/nvlink" "$compiler/bin/fatbinary" "$dest/bin/" \
    && cp -R "$compiler/nvvm/libdevice" "$dest/nvvm/" \
    && cp -R "$runtime/include" "$dest/" && cp -R "$compiler/include/." "$dest/include/" \
    && cp "$compiler/LICENSE" "$dest/LICENSE.nvcc" && cp "$runtime/LICENSE" "$dest/LICENSE.cudart"

# OpenMP GPU offload runtimes for the pc-cuda target. No package manager ships an NVPTX device runtime for
# LLVM 23 and the release tarball omits libomptarget/libLLVMOffload/libomptarget-nvptx.bc, so build only the
# runtimes (the Gentoo/Rust-bootstrap/Spack pattern) from the matching llvm-project source with the tarball's own
# clang: pass 1 builds the host side (libomp, libomptarget, libLLVMOffload, CUDA plugin), pass 2 builds the
# nvptx64 device runtime (libomptarget-nvptx.bc). The unfiltered tarball is extracted at /usr/lib/llvm-23 (the
# final path, so rpaths match) and discarded; only the installed runtimes and the two linker wrappers the
# trimmed tarball excludes land in /offload-out. The CUDA plugin dlopens libcuda at run time, so building needs
# no CUDA toolkit or GPU. The untrimmed tarball and the source (`llvm` and `llvm-src` of docker/ubuntu/llvm, each
# locked with its sha256 and attestation) are installed here again: llvm-tarball drops its 11 GB install so its
# cached layer holds only the trimmed tree.
FROM llvm-tarball AS offload-runtimes
ARG TARGETARCH
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
RUN [ "${TARGETARCH}" = amd64 ] || { echo "offload-runtimes: pc-cuda is amd64-only" >&2; exit 1; }
# hadolint ignore=DL3008
RUN --mount=type=cache,id=apt-cache-llvm-${TARGETARCH},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lib-llvm-${TARGETARCH},target=/var/lib/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && apt-get update -o Acquire::Retries=8 -o Acquire::Retries::Delay::Maximum=60 -o APT::Update::Error-Mode=any \
    && apt-get install -y --no-install-recommends -o Acquire::Retries=8 -o Acquire::Retries::Delay::Maximum=60 \
        cmake ninja-build g++ libc6-dev python3 xz-utils zlib1g-dev libzstd-dev libxml2-dev \
    && rm -rf /var/lib/apt/lists/*
# hadolint ignore=SC2086
RUN --mount=type=cache,id=mise-llvm-cache-${TARGETARCH},target=/opt/llvm/cache,sharing=locked \
    mise install --locked llvm llvm-src \
    && [ "$(basename "$(mise where llvm-src)")" = "$(basename "$(mise where llvm)")" ] \
    && mv "$(mise where llvm)" /usr/lib/llvm-23 \
    && mv "$(mise where llvm-src)" /src \
    && common="-G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_C_COMPILER=/usr/lib/llvm-23/bin/clang -DCMAKE_CXX_COMPILER=/usr/lib/llvm-23/bin/clang++ \
        -DLLVM_DIR=/usr/lib/llvm-23/lib/cmake/llvm -DClang_DIR=/usr/lib/llvm-23/lib/cmake/clang -DCMAKE_INSTALL_PREFIX=/usr/lib/llvm-23 \
        -DLLVM_ENABLE_PER_TARGET_RUNTIME_DIR=ON -DLLVM_INCLUDE_TESTS=OFF -DLLVM_ENABLE_ASSERTIONS=OFF" \
    && cmake -S /src/runtimes -B /tmp/b-host ${common} -DLLVM_ENABLE_RUNTIMES="openmp;offload" -DLIBOMPTARGET_PLUGINS_TO_BUILD="host;cuda" \
    && cmake --build /tmp/b-host \
    && DESTDIR=/offload-out cmake --install /tmp/b-host \
    && cmake -S /src/runtimes -B /tmp/b-dev ${common} -DLLVM_ENABLE_RUNTIMES=openmp -DLLVM_DEFAULT_TARGET_TRIPLE=nvptx64-nvidia-cuda \
    && cmake --build /tmp/b-dev \
    && DESTDIR=/offload-out cmake --install /tmp/b-dev \
    && for w in clang-linker-wrapper clang-nvlink-wrapper; do install -D "/usr/lib/llvm-23/bin/${w}" "/offload-out/usr/lib/llvm-23/bin/${w}"; done \
    && for f in lib/x86_64-unknown-linux-gnu/libomptarget.so.23.1 lib/x86_64-unknown-linux-gnu/libomp.so lib/nvptx64-nvidia-cuda/libomptarget-nvptx.bc bin/clang-linker-wrapper bin/clang-nvlink-wrapper; do \
        test -s "/offload-out/usr/lib/llvm-23/${f}" || { echo "offload-runtimes: missing ${f}" >&2; exit 1; }; \
    done \
    && rm -rf /usr/lib/llvm-23 /src /tmp/b-host /tmp/b-dev

FROM development AS pc-cuda
LABEL io.dotfiles-v2.cuda="true"
COPY --from=cuda-extract --chown=0:0 /tmp/cuda-12.9 /opt/cuda-12.9
COPY --from=offload-runtimes --chown=0:0 /offload-out/ /
# Same unresolved-library guard as the trimmed tarball, over the ELF files the offload stage added (ldconfig needs root).
USER 0:0
RUN ldconfig \
    && d=/usr/lib/llvm-23 \
    && for f in "${d}/bin/clang-linker-wrapper" "${d}/bin/clang-nvlink-wrapper" "${d}/lib/x86_64-unknown-linux-gnu/libomp.so" \
        "${d}/lib/x86_64-unknown-linux-gnu/libomptarget.so.23.1" \
        "${d}/lib/x86_64-unknown-linux-gnu/libLLVMOffload.so.23.1" \
        "${d}/lib/x86_64-unknown-linux-gnu/libompd.so" \
        "${d}/lib/x86_64-unknown-linux-gnu/libarcher.so"; do \
        out="$(ldd "${f}" 2>&1)" || { echo "ldd failed on ${f}: ${out}" >&2; exit 1; }; \
        case "${out}" in *'not found'*) echo "unresolved shared libraries in the offload runtimes:" >&2; echo "${f}: ${out}" >&2; exit 1 ;; esac; \
    done
USER 1000:1000

FROM development AS standard
