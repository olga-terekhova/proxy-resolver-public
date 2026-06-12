# =============================================================================
# Stage 1: Build sing-box from source
#
# Building from source rather than using a pre-built binary ensures the binary
# matches the protocols we need to validate against. The tag set below covers
# all protocols referenced in the project (VMess, VLESS, Trojan, Shadowsocks,
# Hysteria2, gRPC transport, QUIC, WireGuard, Reality TLS).
#
# The official ghcr.io/sagernet/sing-box images exist but are designed for
# running a sing-box server, not for "sing-box check" tooling. Building here
# gives us a known, pinned binary without pulling a server-oriented image.
# =============================================================================
FROM golang:1.25.7-trixie AS singbox-builder

ARG SINGBOX_VERSION=v1.12.22

# Build dependencies for CGO-enabled build (required by some tags)
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN go install -v -trimpath \
    -tags "with_quic,with_dhcp,with_wireguard,with_utls,with_acme,with_clash_api,with_gvisor,with_tailscale" \
    github.com/sagernet/sing-box/cmd/sing-box@${SINGBOX_VERSION}

# Verify the binary was produced and capture version for inspection
RUN /go/bin/sing-box version



# =============================================================================
# Stage 2: Development runtime
#
# Base: Debian Bookworm (same libc as the sing-box builder stage, ensuring the
# binary runs without glibc mismatch). Not Alpine — Go's CGO output and
# Python's ctypes both depend on glibc.
#
# Installs:
#   - Python 3.12 (matches the Lambda target runtime)
#   - Go 1.24 (needed to compile the serenity validation shim at dev time)
#   - sing-box binary (copied from stage 1)
#   - Python dev tooling: pytest, pytest-cov, jsonschema (test-only deps)
#
# The parsers themselves use zero third-party Python packages — stdlib only.
# The Go toolchain is present solely so `go run ./tools/serenity_runner/` works
# without a pre-compile step during testing. The serenity module cache is kept
# inside /workspace so it survives bind-mount sessions if desired.
# =============================================================================

FROM python:3.12-slim AS dev

# --- System packages ----------------------------------------------------------
RUN apt-get update && apt-get install -y --no-install-recommends \
    # Convenience tools inside the container
    curl \
    dnsutils \
    wget \
    git \
    ca-certificates \
    jq \
    # diff, used by the serenity comparison scripts
    diffutils \
    tcpdump \
    # iptables + iproute2 for the test firewall (testfw.sh)
    iptables \
    iproute2 \
    && rm -rf /var/lib/apt/lists/*

# --- Go toolchain (for serenity shim compilation) ----------------------------
# Copy the full Go installation from the builder stage rather than downloading
# again. This keeps the final image size predictable and avoids a second
# network fetch.
COPY --from=singbox-builder /usr/local/go /usr/local/go
ENV PATH="/usr/local/go/bin:${PATH}"
ENV GOPATH="/go"
ENV GOMODCACHE="/go/pkg/mod"

# --- sing-box binary ----------------------------------------------------------
COPY --from=singbox-builder /go/bin/sing-box /usr/local/bin/sing-box
RUN sing-box version

# --- Python tooling -----------------------------------------------------------
# Install test dependencies system-wide (no venv needed inside the container;
# isolation is provided by the container itself).
# The --break-system-packages flag is required on Debian Bookworm because pip
# is managed by the system package manager.
RUN pip install \
#     pytest==8.3.5 \
#     pytest-cov==6.1.0 \
    jsonschema \
    deepdiff \
    boto3 \
    requests[socks] \
    dnspython \
    cryptography

# --- Working directory --------------------------------------------------------
# /workspace is the bind-mount point for the host's workspace/ directory.
# All source, tests, tools, and docs live here and are visible both inside
# the container and on the host machine simultaneously.
WORKDIR /workspace

# Ensure Python can import from the src/ tree without installing the package.
# PYTHONPATH is set at runtime rather than baked into the image so it is
# visible to pytest and ad-hoc python3.12 invocations alike.
ENV PYTHONPATH="/workspace/src:/workspace/refs/sing-box-subscribe:/workspace/refs/singbox2proxy"

# --- Entry point --------------------------------------------------------------
# Default to an interactive shell so the container doubles as a dev REPL.
# Override CMD in docker-compose for specific tasks (pytest, go run, etc.).
CMD ["bash"]
