# AGENTS.md

## Overview

This repo is a Python CLI tool (`src/staker/`) that runs an Ethereum staking node: the execution and consensus clients, the validator, and MEV-boost, in one Docker container, locally or on AWS ECS with EBS snapshots.

## CI Checks

All changes must pass these checks before merging (runs on ubuntu):

```bash
make lint      # ruff check . && ruff format --check .
make type      # ty check src tests
make cov       # pytest with coverage (threshold enforced)
```

The coverage minimum is 90%. Write a test to hold a behavior, never only to raise the number.

Code that a person wrote stays, even when nothing calls it, and so do its tests. Commit `f1d2daaf5` is the last one before agents wrote code here, so everything in it is a person's. Once a month, remove code that an agent wrote and nothing uses, together with the tests that only hold it.

`tests/test_guard.py` starts a node and waits until the duplicate guard halts its validator. `make cov` runs it with a stand-in for Prysm's validator. A pull request that changes the node, the image, a client version, or this test also runs it in the image with Prysm's own (`.github/workflows/guard.yml`). Of Renovate's branches, only Prysm's do.

## Running Checks Locally

```bash
make ci                # install deps (frozen lockfile, requires uv)
make lint              # lint + format check
make type              # type check (ty)
make test              # unit tests only
make cov               # unit tests with coverage
make format            # auto-fix lint + format
```

## Project Structure

- `src/staker/`: core CLI module (node orchestration, config, environment, snapshots, MEV-boost, utils)
- `tests/`: pytest unit tests
- `scripts/`: utility scripts (build, deploy, QR codes, update, version), and the owner's own for a home server, which nothing calls (README, Home Server Scripts)
- `vpn/`: setup of the VPN's files in the image
- `pyproject.toml`: project config, dependencies, and tool settings
- `Makefile`: build/test/lint/deploy commands

## Key Conventions

- **Package manager**: `uv` (all commands run via `uv run`)
- **Type checker**: `ty` (astral, not mypy)
- **Linter/Formatter**: `ruff`
- **Test runner**: `pytest` with `pytest-xdist` (`-n auto`) and `pytest-cov`
- **Python version**: 3.11 or later (CI runs 3.13, the image has Ubuntu's 3.12)
