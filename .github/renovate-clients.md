# Client Updates

geth, prysm, and mev-boost are updated by hand: a client release can add, rename, or remove flags
the node passes, so each update starts from the release notes. Renovate's main config has no
manager for `versions.env`, so Renovate leaves that file alone. This branch keeps the work for when
that changes.

## Files

- `renovate-clients.json`: three regex managers for `versions.env` (geth's version with its tag
  commit, prysm, mev-boost) and a rule that puts them in one pull request that never merges itself.
  Renovate reads none of it until its `customManagers` and `packageRules` are copied into
  `renovate.json`.

## Geth Commit

Renovate writes geth's tag commit as 40 characters and cannot keep 8: after the write it reads the
file again and drops the update unless the commit equals the full one. Options:

1. `scripts/update.py` stays the pair's only writer, and the geth manager is dropped.
2. Renovate owns the pair (the manager reads 8 or 40 characters), and the Dockerfile's geth step
   cuts the archive name's 8, for example
   `GETH_ARCHIVE="geth-${PLATFORM_ARCH}-${GETH_VERSION}-$(printf '%.8s' "${GETH_COMMIT}")"` in place
   of the `ENV GETH_ARCHIVE` line. Today's 8-character value keeps working. Recommended.
3. Option 2 plus a post-upgrade command that cuts the commit back to 8. It needs the command allowed
   in the self-hosted config, and whether it runs after Renovate's check is untested.

## Before Turning It On

- The managers match the file's five-line format (checked 2026-12-08 against that format).
- mev-boost's two-part tags (1.12) compare as 1.12.0; release candidates are refused.
- A client pull request gets the image build and a start of the node on the new versions, plus a
  read of each release's flag changes, before it merges.
