# Container build for the Rust gateway binary.
#
# This image is not published. The release image builds the same binary in
# the `rust-gateway` stage of the repository's top-level Dockerfile and ships
# it at /usr/local/bin/preloop-gateway (docs/operations/rust-gateway.md).
# This one stays for the Rust CI lane: it checks that the pinned toolchain
# resolves inside a container, that the locked build works with no network
# beyond the registry fetch, and that the binary runs on a slim base with no
# Rust toolchain in the final layer.
#
# Build from the `rust/` directory:
#   docker build --build-arg GIT_SHA="$(git rev-parse --short HEAD)" rust/

# Pinned by digest, like every other base image in this repository: a tag
# moves, a digest does not, and a build that cannot be reproduced is not a
# build anyone can audit.
FROM rust:1.100.1-slim-bookworm@sha256:e7e97f5b70b6b2ddad4aa07a235d2cf56863618ea254483aebf9e93fbac6f3bc AS builder
WORKDIR /src

# Stamped into the binary and reported by `--version`. Unset builds report
# "unknown" rather than an empty field; see gateway_core::UNKNOWN_GIT_SHA.
ARG GIT_SHA=""
ENV PRELOOP_GATEWAY_GIT_SHA=${GIT_SHA}

# The release in the repository's VERSION file, sent on `/api/v1` replies as
# `Preloop-Server-Version` the way the Python package reports its own. The
# build context is rust/, so the file is passed in rather than copied.
ARG RELEASE_VERSION=""
ENV PRELOOP_RELEASE_VERSION=${RELEASE_VERSION}

# rust-toolchain.toml pins the compiler. Copy it first so the image fails on a
# toolchain mismatch before it spends time on the source tree.
COPY rust-toolchain.toml ./
RUN rustup show active-toolchain

COPY Cargo.toml Cargo.lock ./
COPY crates/ crates/
# --locked: the lockfile in the tree is the build, not a starting suggestion.
RUN cargo build --locked --release --bin preloop-gateway

FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e AS runtime
# No toolchain, no source, no package manager state in the final layer.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# The gateway terminates untrusted request bodies; it does not need root to
# do it.
RUN useradd --system --no-create-home --uid 10001 gateway
USER gateway

COPY --from=builder /src/target/release/preloop-gateway /usr/local/bin/preloop-gateway

ENTRYPOINT ["/usr/local/bin/preloop-gateway"]
