# syntax=docker/dockerfile:1

# =============================================================================
# BASE STAGE - Common setup for all stages
# =============================================================================
FROM ubuntu:26.04 AS base

# Configure home dir
ENV HOME="/root"

# Configure env vars
ARG DEPLOY_ENV
ARG ARCH
ARG VPN
ENV DEPLOY_ENV="${DEPLOY_ENV:-prod}"
ENV ARCH="${ARCH:-arm64}"
ENV VPN="${VPN:-false}"
ENV ETH_DIR="${HOME}/ethereum"
ENV EXEC_DIR="${ETH_DIR}/execution"
ENV MEV_DIR_BASE="/mev"
ENV MEV_DIR="${ETH_DIR}${MEV_DIR_BASE}"
ENV PRYSM_DIR_BASE="/consensus/prysm"
ENV PRYSM_DIR="${ETH_DIR}${PRYSM_DIR_BASE}"

# Install deps and uv in single layer
RUN apt-get update && \
    apt-get install -y python3 git curl bash make && \
    rm -rf /var/lib/apt/lists/* && \
    curl -LsSf https://astral.sh/uv/0.14.0/install.sh | sh

ENV PATH="${HOME}/.local/bin:${PATH}"

WORKDIR "${ETH_DIR}"

# =============================================================================
# TEST STAGE - Run lint and coverage checks
# =============================================================================
FROM base AS test

# Copy project files needed for testing
COPY pyproject.toml uv.lock README.md Makefile ./
COPY src/ src/
COPY tests/ tests/

# Install dependencies and run checks in single layer
RUN make ci && make lint && make cov && touch /tmp/.tests_passed

# =============================================================================
# DEPLOY STAGE - Runtime image (can be targeted directly to skip tests)
# =============================================================================
FROM base AS deploy

# Checks a client against its publisher's signature
COPY scripts/verify.sh /usr/local/bin/verify

# The clients come first, the largest before the others. A build downloads a client again only
# if its version, or a layer above it, has changed.
ENV PLATFORM_ARCH="linux-${ARCH}"

# Download prysm (consensus)
# PRYSM_SIGNER is the key in Prysm's own https://github.com/OffchainLabs/prysm/blob/develop/prysm.sh
# The node finds a validator whose doppelganger check found another one, and one that attests,
# by the messages below in its log, so a version that words them in another way must not build
ARG PRYSM_VERSION
ARG PRYSM_SIGNER="0AE0051D647BA3C1A917AF4072E33E4DF1A5036E"
RUN PRYSM_URL="https://github.com/OffchainLabs/prysm/releases/download/v${PRYSM_VERSION}" && \
    BEACON_URL="${PRYSM_URL}/beacon-chain-v${PRYSM_VERSION}-${PLATFORM_ARCH}" && \
    if [ "${ARCH}" = "amd64" ]; then \
        BEACON_URL="${PRYSM_URL}/beacon-chain-v${PRYSM_VERSION}-modern-${PLATFORM_ARCH}"; \
    fi && \
    VALIDATOR_URL="${PRYSM_URL}/validator-v${PRYSM_VERSION}-${PLATFORM_ARCH}" && \
    PRYSMCTL_URL="${PRYSM_URL}/prysmctl-v${PRYSM_VERSION}-${PLATFORM_ARCH}" && \
    mkdir -p "${PRYSM_DIR}" && \
    cd "${PRYSM_DIR}" && \
    curl -fLo beacon-chain "${BEACON_URL}" && \
    curl -fLo beacon-chain.sig "${BEACON_URL}.sig" && \
    curl -fLo validator "${VALIDATOR_URL}" && \
    curl -fLo validator.sig "${VALIDATOR_URL}.sig" && \
    curl -fLo prysmctl "${PRYSMCTL_URL}" && \
    curl -fLo prysmctl.sig "${PRYSMCTL_URL}.sig" && \
    verify "${PRYSM_SIGNER}" beacon-chain validator prysmctl && \
    for MESSAGE in "Could not create validator runner" "Duplicate instances exists in the network" \
            "Doppelganger detected for reloaded key" "Previous epoch aggregated voting summary"; do \
        grep -qF "${MESSAGE}" validator || { echo "The validator no longer says: ${MESSAGE}"; exit 1; }; \
    done && \
    rm ./*.sig && \
    chmod +x beacon-chain validator prysmctl
ENV PATH="${PATH}:${PRYSM_DIR}"

# Download geth (execution) - single layer to avoid orphaned archives
# GETH_SIGNER is the Linux Builder key on https://geth.ethereum.org/downloads
ARG GETH_VERSION
ARG GETH_COMMIT
ARG GETH_SIGNER="FDE5A1A044FA13D2F7ADA019A61A13569BA28146"
# The archive's name has the first 8 characters of the commit
RUN GETH_ARCHIVE="geth-${PLATFORM_ARCH}-${GETH_VERSION}-$(printf '%.8s' "${GETH_COMMIT}")" && \
    GETH_URL="https://gethstore.blob.core.windows.net/builds/${GETH_ARCHIVE}.tar.gz" && \
    mkdir -p "${EXEC_DIR}" && \
    cd "${EXEC_DIR}" && \
    curl -fLO "${GETH_URL}" && \
    curl -fLo "${GETH_ARCHIVE}.tar.gz.sig" "${GETH_URL}.asc" && \
    verify "${GETH_SIGNER}" "${GETH_ARCHIVE}.tar.gz" && \
    tar -xvzf "${GETH_ARCHIVE}.tar.gz" && \
    mv "${GETH_ARCHIVE}/geth" "${GETH_ARCHIVE}/COPYING" . && \
    rm -rf "${GETH_ARCHIVE}"* && \
    chmod +x geth
ENV PATH="${PATH}:${EXEC_DIR}"

# Download mev-boost. Its releases are not signed, so mev-boost.sha256 holds the hashes of the
# version's archives, and scripts/update.py changes the two together
ARG MEVBOOST_VERSION
ENV MEV_ARCHIVE="mev-boost_${MEVBOOST_VERSION}_linux_${ARCH}"
COPY mev-boost.sha256 "${MEV_DIR}/"
RUN cd "${MEV_DIR}" && \
    curl -fLO "https://github.com/PBS-Foundation/mev-boost/releases/download/v${MEVBOOST_VERSION}/${MEV_ARCHIVE}.tar.gz" && \
    sha256sum --check --strict --ignore-missing mev-boost.sha256 && \
    tar -xvzf "${MEV_ARCHIVE}.tar.gz" && \
    rm -f "${MEV_ARCHIVE}.tar.gz" README.md && \
    chmod +x mev-boost
ENV PATH="${PATH}:${MEV_DIR}"

# Install the node's Python dependencies
COPY pyproject.toml uv.lock Makefile ./
RUN make ci DEPLOY=1

# Setup VPN configs (if VPN=true)
# Install build deps, run setup, clean up - all in one layer to avoid bloat
COPY vpn vpn
RUN if [ "${VPN}" = "true" ]; then \
        make ci && \
        bash vpn/setup.sh && \
        make ci DEPLOY=1; \
    fi

COPY src/staker src/staker
ENV PYTHONPATH="${ETH_DIR}/src"
# An update of a client can drop a flag that the node passes, and then it would not start
COPY scripts/flags.py scripts/flags.py
RUN DOCKER=true ETH_ADDR=0x0 .venv/bin/python scripts/flags.py
EXPOSE 30303/tcp 30303/udp 13000/tcp 13000/udp 12000/udp
ENTRYPOINT [".venv/bin/python", "-m", "staker.node"]

# =============================================================================
# DEFAULT STAGE - Ensures tests pass before deploy
# =============================================================================
FROM deploy AS default

# This COPY creates a dependency on the test stage
# Build will fail if tests didn't pass
COPY --from=test /tmp/.tests_passed /tmp/.tests_passed
