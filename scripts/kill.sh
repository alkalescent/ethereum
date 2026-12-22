#!/bin/bash

set -eu

docker kill --signal=SIGINT ethereum
# Fails if --rm has already removed the container
docker wait ethereum || true
