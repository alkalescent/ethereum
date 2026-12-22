"""Tests for the shell scripts."""

import shutil
import subprocess
from itertools import pairwise
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1] / "scripts"

# The image's test stage has no scripts folder
pytestmark = pytest.mark.skipif(not SCRIPTS.is_dir(), reason="no scripts folder")


def run(
    script: str, tmp_path: Path, command: str, body: str, **env: str
) -> subprocess.CompletedProcess[str]:
    """Run a script with a shell body in place of the one command that it needs.

    PATH holds nothing else, so the script can't reach the real command, and source does
    nothing, so the settings are the ones in env.
    """
    stand_in = tmp_path / command
    stand_in.write_text(f"#!/bin/sh\n{body}\n")
    stand_in.chmod(0o755)
    bash = shutil.which("bash")
    assert bash is not None
    return subprocess.run(
        [bash, "-c", 'source() { :; }; . "$0"', str(SCRIPTS / script)],
        cwd=tmp_path,
        env={"PATH": str(tmp_path), "HOME": "/home/staker", **env},
        capture_output=True,
        text=True,
    )


def docker_args(script: str, tmp_path: Path, **env: str) -> list[str]:
    """Return the arguments that a script gives to docker."""
    result = run(script, tmp_path, "docker", 'printf "%s\\n" "$@"', **env)
    result.check_returncode()
    return result.stdout.splitlines()


def test_run_keeps_the_validator_database(tmp_path):
    args = docker_args("run.sh", tmp_path, ETH_ADDR="0x0", VPN_USER="", VPN_PASS="", VPN="false")

    mounts = [value for flag, value in pairwise(args) if flag == "-v"]
    # Prysm's validator keeps its database in ~/.eth2, and the image's home is /root
    assert "/home/staker/.eth2validators/db:/root/.eth2" in mounts


@pytest.mark.parametrize(
    ("answers", "ended"),
    [
        ("", True),
        ("wait) exit 1 ;;", True),  # --rm has already removed the container
        ("wait) exit 1 ;; ps) echo 1f2e3d ;;", False),  # the connection was lost for a while
        ("wait) exit 1 ;; ps) exit 1 ;;", False),  # and here it still is
    ],
)
def test_kill_succeeds_only_once_the_node_has_ended(tmp_path, answers, ended):
    body = f'echo "$@" >> calls\ncase $1 in {answers} esac'

    result = run("kill.sh", tmp_path, "docker", body)

    assert (result.returncode == 0) is ended
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls[:2] == ["kill --signal=SIGINT ethereum", "wait ethereum"]
