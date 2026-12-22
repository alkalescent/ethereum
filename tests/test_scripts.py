"""Tests for the shell scripts."""

import shutil
import subprocess
from itertools import pairwise
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1] / "scripts"

# The image's test stage has no scripts folder
pytestmark = pytest.mark.skipif(not SCRIPTS.is_dir(), reason="no scripts folder")


def docker_args(script: str, tmp_path: Path, **env: str) -> list[str]:
    """Run a script with a docker that only prints its arguments, and return those.

    PATH holds nothing else, so the script can't reach the real docker, and source does
    nothing, so the settings are the ones in env.
    """
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    docker.chmod(0o755)
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run(
        [bash, "-c", 'source() { :; }; . "$0"', str(SCRIPTS / script)],
        env={"PATH": str(tmp_path), "HOME": "/home/staker", **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.splitlines()


def test_run_keeps_the_validator_database(tmp_path):
    args = docker_args("run.sh", tmp_path, ETH_ADDR="0x0", VPN_USER="", VPN_PASS="", VPN="false")

    mounts = [value for flag, value in pairwise(args) if flag == "-v"]
    # Prysm's validator keeps its database in ~/.eth2, and the image's home is /root
    assert "/home/staker/.eth2validators/db:/root/.eth2" in mounts


def test_kill_interrupts_the_node_and_waits_for_its_end(tmp_path):
    args = docker_args("kill.sh", tmp_path)

    assert args == ["kill", "--signal=SIGINT", "ethereum", "wait", "ethereum"]
