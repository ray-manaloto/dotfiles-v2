FROM ghcr.io/jdx/mise:2026.12.0@sha256:ba22384217d0fd1272aa780aa2b227fb5d08478b1cdf3e9bc4a6558cd4fc3263 AS mise

# Install the LLVM 23 toolchain from the checksum-pinned official release tarball (llvm/llvm-project
# GitHub release asset digests), not apt.llvm.org: that suite keeps only the newest build, so exact apt
# pins expired in about a day. The tarball is trimmed to what the former apt packages provided (no
# flang/MLIR/Fortran, static LLVM libraries or developer headers) and lands at /usr/lib/llvm-23, the
# path the apt packages used, with versioned `<tool>-23` aliases in /usr/local/bin.
FROM ubuntu:26.10@sha256:29ac5e68db830ab61b7d77c1ffdb78c73f0631de88a5d77bf4399868f64f38dd AS llvm-tarball

ARG TARGETARCH
ARG LLVM_VER=23.1.7
ARG LLVM_SHA256_AMD64=bfee2ae6c504a25959214f4af7bfaa7e29b4aaef54f98f59daa3385449c5baf0
ARG LLVM_SHA256_ARM64=c857d14fc85529a275f37299592886b6e15054200c33694527a07f34fc216260

ENV DEBIAN_FRONTEND=noninteractive
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

COPY --from=mise /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt

# hadolint ignore=DL3008
RUN --mount=type=cache,id=apt-cache-llvm-${TARGETARCH},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lib-llvm-${TARGETARCH},target=/var/lib/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && apt-get update -o Acquire::Retries=5 \
    && apt-get install -y --no-install-recommends -o Acquire::Retries=5 ca-certificates curl zstd \
    && rm -rf /var/lib/apt/lists/* \
    && case "${TARGETARCH}" in \
        amd64) t="LLVM-${LLVM_VER}-Linux-X64" h="${LLVM_SHA256_AMD64}" ;; \
        arm64) t="LLVM-${LLVM_VER}-Linux-ARM64" h="${LLVM_SHA256_ARM64}" ;; \
        *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && curl -fsSLo /tmp/llvm.tar.zst "https://github.com/llvm/llvm-project/releases/download/llvmorg-${LLVM_VER}/${t}.tar.zst" \
    && echo "${h}  /tmp/llvm.tar.zst" | sha256sum -c - \
    && mkdir -p /out/usr/lib/llvm-23 /out/usr/local/bin \
    && zstd -dc --long=30 /tmp/llvm.tar.zst | tar -C /out/usr/lib/llvm-23 --strip-components=1 --no-wildcards-match-slash \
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
    && rm -f /tmp/llvm.tar.zst \
    && for f in /out/usr/lib/llvm-23/bin/*; do \
        n="${f##*/}"; \
        case "${n}" in *-23) continue ;; esac; \
        ln -sfn "/usr/lib/llvm-23/bin/${n}" "/out/usr/local/bin/${n}-23"; \
    done \
    && mkdir -p /out/etc/ld.so.conf.d \
    && { for d in /out/usr/lib/llvm-23/lib/*-unknown-linux-gnu /out/usr/lib/llvm-23/lib; do echo "${d#/out}"; done; } > /out/etc/ld.so.conf.d/llvm-23.conf \
    && printf 'version=%s\nasset=%s.tar.zst\nsha256=%s\n' "${LLVM_VER}" "${t}" "${h}" > /out/usr/lib/llvm-23/.dotfiles-llvm-tarball \
    && /out/usr/lib/llvm-23/bin/clang --version | head -1 | grep -F "clang version ${LLVM_VER%%.*}."

FROM ubuntu:26.10@sha256:29ac5e68db830ab61b7d77c1ffdb78c73f0631de88a5d77bf4399868f64f38dd AS development

LABEL org.opencontainers.image.base.digest="sha256:29ac5e68db830ab61b7d77c1ffdb78c73f0631de88a5d77bf4399868f64f38dd"

ARG DOTFILES_APT_CACHE=""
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
    MISE_TRUSTED_CONFIG_PATHS=${DOTFILES_V2_ROOT}:/workspace:/home/dev/.config/mise \
    PATH=/opt/mise/shims:/home/dev/.opencode/bin:/home/dev/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/lib/llvm-23/bin:/usr/sbin:/usr/bin:/sbin:/bin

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

RUN --mount=type=cache,id=apt-cache-${TARGETARCH},target=/var/cache/apt,sharing=locked \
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
    && envs="container-cpp" \
    && if [ -n "${DOTFILES_APT_CACHE}" ]; then envs="${envs},ubuntu-cache"; fi \
    && mise -E "${envs}" bootstrap --only packages,files --yes \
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

RUN --mount=type=cache,id=apt-cache-${TARGETARCH},target=/var/cache/apt,sharing=locked \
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
    && envs="container,linux" \
    && if [ -n "${DOTFILES_APT_CACHE}" ]; then rm -f /etc/apt/sources.list.d/mise-*.sources && envs="${envs},ubuntu-cache"; fi \
    && mise -E "${envs}" bootstrap --only accounts,packages,files --yes \
    && rm -rf /etc/apt/apt.conf.d/01proxy /etc/apt/apt.conf.d/39-apt-cache-proxy /etc/apt/apt.conf.d/40-apt-cache-routes \
       /tmp/phase1 /tmp/phase1-home /tmp/phase1-mise

USER 1000:1000

COPY --chown=1000:1000 unix/home/.config/mise/ /tmp/phase1b/

RUN --mount=type=cache,id=mise-downloads-${TARGETARCH},target=/opt/mise/cache,uid=1000,gid=1000 \
    --mount=type=cache,id=uv-cache-${TARGETARCH},target=/home/dev/.cache/uv,uid=1000,gid=1000 \
    chmod 0644 /tmp/phase1b/mise*.lock \
    && find /tmp/phase1b/locks -type f -exec chmod 0644 {} + \
    && chmod +x /tmp/phase1b/tasks/bootstrap/* \
    && export MISE_CONFIG_DIR=/tmp/phase1b MISE_TRUSTED_CONFIG_PATHS=/tmp/phase1b \
    && bash /tmp/phase1b/lib/retry-on-download-mismatch.sh mise -E container,linux install --locked \
    && mise -E container,linux run bootstrap \
    && ln -s "${DOTFILES_V2_ROOT}/unix/home/.config/mise" /home/dev/.config/mise \
    && rm -rf /tmp/phase1b

WORKDIR /workspace
CMD ["tailscaled", "--tun=userspace-networking", "--statedir=/home/dev/.local/state/tailscale", "--socket=/var/run/tailscale/tailscaled.sock", "--socks5-server=localhost:1055", "--outbound-http-proxy-listen=localhost:1055"]

# Only --target pc-cuda resolves these linux-x64 archives. Copy out the tools
# clang invokes and their inputs so the final image does not carry two SDKs.
FROM development AS cuda-extract
WORKDIR /tmp
COPY docker/ubuntu/cuda/mise.toml .
RUN export HOME=/tmp/cuda-home MISE_CONFIG_DIR=/tmp MISE_TRUSTED_CONFIG_PATHS=/tmp MISE_ENV="" \
    && export MISE_DATA_DIR=/tmp/cuda-home/data MISE_CACHE_DIR=/tmp/cuda-home/cache \
    && mise install -y \
    && compiler="$(mise where http:cuda-nvcc)" && runtime="$(mise where http:cuda-cudart)" \
    && dest=/tmp/cuda-12.9 && mkdir -p "$dest/bin" "$dest/nvvm" \
    && cp "$compiler/bin/ptxas" "$compiler/bin/nvlink" "$compiler/bin/fatbinary" "$dest/bin/" \
    && cp -R "$compiler/nvvm/libdevice" "$dest/nvvm/" \
    && cp -R "$runtime/include" "$dest/" && cp -R "$compiler/include/." "$dest/include/" \
    && cp "$compiler/LICENSE" "$dest/LICENSE.nvcc" && cp "$runtime/LICENSE" "$dest/LICENSE.cudart"

FROM development AS pc-cuda
LABEL io.dotfiles-v2.cuda="true"
COPY --from=cuda-extract --chown=0:0 /tmp/cuda-12.9 /opt/cuda-12.9

FROM development AS standard
