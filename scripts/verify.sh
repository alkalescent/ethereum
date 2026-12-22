#!/bin/bash
#
# Check files against their publisher's signatures, FILE.sig beside each FILE.
# Usage: verify.sh SIGNER FILE...
#
# SIGNER is the full fingerprint of the publisher's key. The keyserver only delivers the
# key: any other key has another fingerprint.
#

set -euo pipefail

SIGNER=$1
shift

KEYRING=$(mktemp)
trap 'rm -f "${KEYRING}"' EXIT

# gpgv reads only binary keys, so decode the base64 text between the armor's lines
curl -fsSL -m 30 --retry 3 \
    "https://keyserver.ubuntu.com/pks/lookup?op=get&options=mr&search=0x${SIGNER}" |
    sed '1,/^$/d; /^[=-]/,$d' | base64 -d > "${KEYRING}"

for FILE in "$@"; do
    # gpgv accepts a signature of any key it was given, even of a revoked one. So look for
    # the pinned signer, and for GOODSIG, which only a key that is still good gets.
    if ! gpgv --status-fd 1 --keyring "${KEYRING}" "${FILE}.sig" "${FILE}" 2> /dev/null |
        awk -v signer="${SIGNER}" '
            $2 == "GOODSIG" { good = 1 }
            $2 == "VALIDSIG" && $NF == signer { valid = 1 }
            END { exit !(good && valid) }'; then
        echo "${FILE} has no good signature of ${SIGNER}" >&2
        exit 1
    fi
    echo "${FILE} is signed by ${SIGNER}"
done
