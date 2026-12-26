# Captures the image build's apt inputs from the pinned snapshot (G26, D87); context = repo root.
#   docker buildx build -f docker/apt-mirror/Dockerfile --target export \
#     --build-arg LLVM_STAGE_PACKAGES="..." --platform linux/<arch> --output type=local,dest=<dir> .
# Run through `mise run deps:apt-mirror capture`, which passes the llvm-tarball stage's package list,
# then verifies the result. The mise and ubuntu digests must equal docker/ubuntu/Dockerfile's
# (doctor apt-mirror-pin), and the COPY lines mirror its phase 1a inputs.
FROM ghcr.io/jdx/mise:2026.12.18@sha256:df972b961bd7bd70fa65602b3e0ab170921af3e541a41ae1e54f0b86f94c7760 AS mise

FROM ubuntu:26.10@sha256:29ac5e68db830ab61b7d77c1ffdb78c73f0631de88a5d77bf4399868f64f38dd AS capture
ARG LLVM_STAGE_PACKAGES
ENV DEBIAN_FRONTEND=noninteractive \
    MISE_YES=1
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
COPY --from=mise /usr/local/bin/mise /usr/local/bin/mise
COPY --from=mise /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY unix/home/.config/mise/config.container-cpp.toml \
    unix/home/.config/mise/config.ubuntu-cache.toml \
    /tmp/phase1-cpp/
COPY unix/home/.config/mise/assets/container/ /tmp/phase1-cpp/assets/container/
COPY unix/home/.config/mise/config.container-prune-ubuntu.toml \
    unix/home/.config/mise/config.container.toml \
    unix/home/.config/mise/config.linux.toml \
    unix/home/.config/mise/config.ubuntu-cache.toml \
    /tmp/phase1/
COPY unix/home/.config/mise/assets/container/ /tmp/phase1/assets/container/
COPY docker/apt-mirror/capture.sh docker/apt-mirror/retry.sh /tmp/
RUN LLVM_STAGE_PACKAGES="${LLVM_STAGE_PACKAGES}" bash /tmp/capture.sh \
    /tmp/phase1/assets/container/apt-snapshot.conf /tmp/phase1/assets/container/apt-sources.sh

FROM scratch AS export
COPY --from=capture /out/ /

# The Ubuntu archive keyring of the same pinned base, for `deps:apt-mirror verify` on hosts without it.
FROM ubuntu:26.10@sha256:29ac5e68db830ab61b7d77c1ffdb78c73f0631de88a5d77bf4399868f64f38dd AS keyring-src
FROM scratch AS keyring
COPY --from=keyring-src /usr/share/keyrings/ubuntu-archive-keyring.gpg /
