"""Pytest fixtures for Ethereum staking node tests."""

import os

import pytest

# Set required environment variables before importing any modules
os.environ.setdefault("DEPLOY_ENV", "dev")
os.environ.setdefault("ETH_ADDR", "0x0000000000000000000000000000000000000000")


@pytest.fixture(autouse=True)
def home(mocker, tmp_path):
    """Give every test an empty home folder, so none reads or halts a real validator's."""
    mocker.patch("staker.node.home_dir", str(tmp_path))
    return tmp_path
