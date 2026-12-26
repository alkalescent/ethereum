#!/bin/bash

set -eu
source config.env

VPN="${VPN:-true}"

# The validator's database is in the container's ~/.eth2, which --rm deletes with the
# container, so it has a folder of its own beside the wallet.
# The node's own stop can take 90 seconds, and Docker's default is to kill it after 10.
# Docker keeps a copy of the output, without a limit by default. The local driver has one.
docker run \
    --env ETH_ADDR="${ETH_ADDR}" \
    --env DOCKER=true \
    --env VPN_USER="${VPN_USER}" \
    --env VPN_PASS="${VPN_PASS}" \
    --env VPN="${VPN}" \
    --env PING_URL="${PING_URL:-}" \
    --env BUILDER_URLS="${BUILDER_URLS:-}" \
    --env BUILDER_MAX_PAYMENT="${BUILDER_MAX_PAYMENT:-}" \
    --cap-add=NET_ADMIN \
    --device=/dev/net/tun \
    -p 30303:30303/tcp \
    -p 30303:30303/udp \
    -p 13000:13000/tcp \
    -p 13000:13000/udp \
    -p 12000:12000/udp \
    -v ~:/mnt/ebs \
    -v ~/.eth2validators/db:/root/.eth2 \
    --dns 8.8.8.8 \
    --name ethereum \
    --stop-timeout=120 \
    --log-driver=local \
    --init \
    --rm \
    --tty \
  ethereum
