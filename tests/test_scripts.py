"""Tests for the shell scripts."""

import re
import shutil
import subprocess
from itertools import pairwise
from pathlib import Path

import pytest

from staker.config import KILL_TIME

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


def test_build_uses_the_newest_base_image(tmp_path):
    """CI does too, since a runner starts without one."""
    versions = ["GETH_VERSION", "GETH_COMMIT", "PRYSM_VERSION", "MEVBOOST_VERSION"]

    args = docker_args("build.sh", tmp_path, **dict.fromkeys(versions, "1"))

    assert args[:2] == ["build", "--pull"]


@pytest.fixture
def run_args(tmp_path) -> list[str]:
    return docker_args("run.sh", tmp_path, ETH_ADDR="0x0", VPN_USER="", VPN_PASS="", VPN="false")


def test_run_keeps_the_validator_database(run_args):
    mounts = [value for flag, value in pairwise(run_args) if flag == "-v"]
    # Prysm's validator keeps its database in ~/.eth2, and the image's home is /root
    assert "/home/staker/.eth2validators/db:/root/.eth2" in mounts


def test_peers_reach_every_port_that_the_clients_listen_on(run_args):
    """Geth's one port, and Prysm's for TCP, for QUIC, and for finding peers."""
    ports = {"30303/tcp", "30303/udp", "13000/tcp", "13000/udp", "12000/udp"}
    dockerfile, template, readme = (
        (SCRIPTS.parent / name).read_text() for name in ("Dockerfile", "template.yaml", "README.md")
    )

    published = {value for flag, value in pairwise(run_args) if flag == "-p"}
    assert published == {f"{port.split('/')[0]}:{port}" for port in ports}
    [exposed] = re.findall(r"^EXPOSE (.+)$", dockerfile, re.M)
    assert set(exposed.split()) == ports
    rules = re.findall(r"IpProtocol: (\w+)\s+FromPort: (\d+)\s+ToPort: \2\s", template)
    assert {f"{port}/{protocol}" for protocol, port in rules} == ports
    rows = re.findall(r"^\| (\d+) \| ([A-Z/]+) \|", readme, re.M)
    assert {f"{port}/{name.lower()}" for port, names in rows for name in names.split("/")} == ports


def test_docker_stop_waits_until_the_node_has_stopped(run_args):
    """The node sends its clients three signals, and each gets KILL_TIME to work."""
    [timeout] = [arg for arg in run_args if arg.startswith("--stop-timeout=")]
    assert int(timeout.partition("=")[2]) > 3 * KILL_TIME


def test_dockers_own_log_has_a_size_limit(run_args):
    """Its default driver keeps all that the node prints, on the disk that the chain needs."""
    assert "--log-driver=local" in run_args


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


# deploy.sh reads the stack's parameters once it has its snapshot. tmp_path has no such
# file, so a deploy that gets there says that it misses one.
MISSES_PARAMETERS = "dev-parameters.env: No such file"


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        ("ssm) echo None ;;", "starting fresh"),
        ("ssm) echo snap-1 ;; ec2) echo completed ;;", "Found valid snapshot: snap-1"),
    ],
)
def test_deploy_restores_the_snapshot_if_there_is_one(tmp_path, answers, message):
    result = run("deploy.sh", tmp_path, "aws", f"case $1 in {answers} esac")

    assert message in result.stderr
    assert MISSES_PARAMETERS in result.stderr


@pytest.mark.parametrize(
    "answers",
    [
        "ssm) exit 254 ;;",
        "ssm) echo snap-1 ;; ec2) exit 254 ;;",  # it was deleted, or the read failed
        "ssm) echo snap-1 ;; ec2) echo pending ;;",
    ],
)
def test_deploy_stops_without_the_snapshot_that_it_needs(tmp_path, answers):
    """A fresh volume has no slashing protection history."""
    result = run("deploy.sh", tmp_path, "aws", f"case $1 in {answers} esac")

    assert result.returncode != 0
    assert MISSES_PARAMETERS not in result.stderr
