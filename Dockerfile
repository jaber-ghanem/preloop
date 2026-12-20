FROM python:3.11-slim@sha256:db3ff2e1800a8581e2c48a27c3995339d47bdf046da21c7627accd3d51053a93 AS python-base

FROM ghcr.io/astral-sh/uv:0.11.26@sha256:3d868e555f8f1dbc324afa005066cd11e1053fc4743b9808ca8025283e65efa5 AS uv

# The Rust model gateway (rust/, docs/architecture/gateway-migration). It runs
# in front of the Python gateway when a deployment turns it on (Helm
# gateway.rust.enabled, Compose PRELOOP_GATEWAY_RUST); the image carries it
# either way so one release image serves both topologies. Same pinned
# toolchain image as rust/Dockerfile; release profile, default features only
# (the test-only upstream redirect is never compiled in).
#
# The stage runs on the build machine's platform and cross-compiles for the
# target one: the release builds linux/amd64 and linux/arm64, and compiling
# Rust (and aws-lc's C) under QEMU emulation takes many times longer.
FROM --platform=$BUILDPLATFORM rust:1.100.1-slim-bookworm@sha256:e7e97f5b70b6b2ddad4aa07a235d2cf56863618ea254483aebf9e93fbac6f3bc AS rust-gateway
ARG TARGETARCH
WORKDIR /src
RUN case "$TARGETARCH" in \
      amd64) echo x86_64-unknown-linux-gnu > /tmp/rust-target; cross="gcc-x86-64-linux-gnu libc6-dev-amd64-cross" ;; \
      arm64) echo aarch64-unknown-linux-gnu > /tmp/rust-target; cross="gcc-aarch64-linux-gnu libc6-dev-arm64-cross" ;; \
      *) echo "unsupported TARGETARCH: $TARGETARCH" >&2; exit 1 ;; \
    esac \
    && apt-get update \
    && apt-get install -y --no-install-recommends $cross \
    && rm -rf /var/lib/apt/lists/*
COPY rust/rust-toolchain.toml ./
RUN rustup show active-toolchain && rustup target add "$(cat /tmp/rust-target)"
COPY VERSION /tmp/VERSION
COPY rust/Cargo.toml rust/Cargo.lock ./
COPY rust/crates/ crates/
RUN target="$(cat /tmp/rust-target)" \
    && cc="$(echo "$target" | sed 's/-unknown-linux-gnu$//')-linux-gnu-gcc" \
    && env_target="$(echo "$target" | tr 'a-z-' 'A-Z_')" \
    && export "CC_$(echo "$target" | tr '-' '_')=$cc" \
              "CARGO_TARGET_${env_target}_LINKER=$cc" \
              PRELOOP_RELEASE_VERSION="$(cat /tmp/VERSION)" \
    && cargo build --locked --release --bin preloop-gateway --target "$target" \
    && cp "target/$target/release/preloop-gateway" /preloop-gateway

FROM python-base AS dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

COPY --from=uv /uv /usr/local/bin/uv
COPY requirements/docker-build.txt requirements/runtime.txt /tmp/requirements/
# VERSION and the local project are needed only for the editable install.
RUN uv pip install --system --prefix /install --no-cache --require-hashes \
      -r /tmp/requirements/docker-build.txt \
    && uv pip install --system --prefix /install --no-cache --require-hashes \
      -r /tmp/requirements/runtime.txt

FROM python-base AS runtime
WORKDIR /app

# Keep the client libraries and operational tools used at runtime.
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    libpq5 \
    libxml2 \
    libxmlsec1-openssl \
    curl \
    vim \
    procps \
    iproute2 \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

COPY --from=dependencies /install/ /usr/local/
COPY --from=rust-gateway /preloop-gateway /usr/local/bin/preloop-gateway
COPY requirements/docker-build.txt requirements/runtime.txt requirements/
COPY pyproject.toml VERSION ./

# Copy application code (this changes most frequently, so put it last)
COPY backend/ backend/
COPY scripts/ scripts/

# Install only the local package. Deps came from the hashed runtime lock above.
# `--no-deps` is what OpenSSF Scorecard accepts for an editable install.
RUN pip install --no-cache-dir --no-build-isolation --no-deps -e .

# The server never invokes pip. Drop the installer tooling from the merged
# filesystem so a process in the container cannot import pip, setuptools or
# wheel. Earlier layers still contain those files; a scanner that reads each
# layer tarball will still see them. The SBOM is generated from the merged
# environment, which is the view this uninstall changes. Import is checked
# in the same layer: if the editable install needed setuptools at import
# time, this build fails instead of publishing a broken image.
RUN python -m pip uninstall -y pip setuptools wheel \
    && python -c "import preloop"

# Expose the port
EXPOSE 8000

# Run the application
CMD ["python", "-m", "preloop.server"]
