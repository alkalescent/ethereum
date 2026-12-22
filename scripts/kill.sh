#!/bin/bash

set -eu

docker kill --signal=SIGINT ethereum
# Fails if --rm has already removed the container, but also on a lost connection to Docker
docker wait ethereum || true

running=$(docker ps --quiet --filter 'name=^ethereum$')
if [[ -n "${running}" ]]; then
    echo "❌ The node is still running" >&2
    exit 1
fi
