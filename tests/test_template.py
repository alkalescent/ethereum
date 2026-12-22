"""Tests for what the CloudFormation template guarantees the validator.

PyYAML is not a dependency, so these read the template as text.
"""

import textwrap
from itertools import takewhile
from pathlib import Path

import pytest

TEMPLATE = Path(__file__).parents[1] / "template.yaml"

# The image's test stage has no template
pytestmark = pytest.mark.skipif(not TEMPLATE.exists(), reason="no template")


def section(key: str) -> list[str]:
    """Return the lines nested under the first line that reads key, dedented."""
    lines = [line.rstrip() for line in TEMPLATE.read_text().splitlines()]
    start = lines.index(next(line for line in lines if line.strip() == key))
    indent = len(lines[start]) - len(lines[start].lstrip())
    nested = takewhile(
        lambda line: not line or len(line) - len(line.lstrip()) > indent, lines[start + 1 :]
    )
    return textwrap.dedent("\n".join(nested)).splitlines()


def test_the_stack_holds_one_validator_at_most():
    # Two validators that sign with the same keys get slashed
    assert {"Default: 0", "MaxValue: 1"} <= set(section("DesiredCapacity:"))
    assert "  MaxSize: 1" in section("AutoScalingGroup:")
    # The old task stops before the new one starts
    assert section("DeploymentConfiguration:") == [
        "MaximumPercent: 100",
        "MinimumHealthyPercent: 0",
    ]


def test_the_validator_database_is_on_the_volume():
    # Prysm's validator keeps its database in ~/.eth2, and the image's home is /root
    mount = ["- ContainerPath: /root/.eth2", "  ReadOnly: false", "  SourceVolume: ValidatorDB"]
    volume = ["- Host:", "    SourcePath: /mnt/ebs/validator-db", "  Name: ValidatorDB"]

    assert "\n".join(mount) in "\n".join(section("MountPoints:"))
    assert "\n".join(volume) in "\n".join(section("Volumes:"))


def test_a_changed_task_definition_reaches_the_service():
    # A family name reads the same after the change, so the stack update would skip the service
    assert "  TaskDefinition: !Ref TaskDefinition" in section("ECSService:")


def test_docker_waits_for_the_volume_after_a_reboot():
    script = [line.strip() for line in section("UserData:")]
    mount = script.index("mount -o nouuid /dev/sdx /mnt/ebs")
    [entry] = [line.split('"')[1].split() for line in script if line.endswith(">> /etc/fstab")]

    assert script.index("mkdir -p /mnt/ebs/validator-db") > mount
    assert script.index("EBS_UUID=$(blkid -s UUID -o value /dev/sdx)") > mount
    assert entry[:3] == ["UUID=$EBS_UUID", "/mnt/ebs", "xfs"]
    assert {
        "nouuid",
        "x-systemd.before=docker.service",
        "x-systemd.required-by=docker.service",
    } <= set(entry[3].split(","))
