"""EBS snapshot management for AWS-based Ethereum staking.

This module provides snapshot management capabilities for persisting blockchain
data on AWS EBS volumes, including backup rotation and launch template updates.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from staker.config import AWS, DEPLOY_ENV, MAX_SNAPSHOT_DAYS, SNAPSHOT_DAYS

# A call that still fails after its retries can end the node. When AWS cannot
# be reached, boto3's default mode ("standard") gives up after 3 tries and at
# most 0.15 seconds of waiting. "legacy" makes 5 tries over up to 15 seconds.
CLIENT_CONFIG = Config(retries={"mode": "legacy"})


class SnapshotManager(ABC):
    """Abstract base class for snapshot management.

    This interface allows for different snapshot implementations,
    enabling dependency injection for testing and local development.
    """

    @abstractmethod
    def backup(self) -> dict[str, Any] | None:
        """Create a backup snapshot if needed.

        Returns:
            The created snapshot dict, or None if no backup was needed.
        """
        ...

    @abstractmethod
    def is_older_than(self, snapshot: dict[str, Any] | None, num_days: int) -> bool:
        """Check if a snapshot is older than the given number of days.

        Args:
            snapshot: The snapshot to check.
            num_days: Maximum age in days.

        Returns:
            True if the snapshot is older than num_days.
        """
        ...

    @abstractmethod
    def update(self) -> bool:
        """Update launch template with latest snapshot.

        Returns:
            True if an instance refresh is needed.
        """
        ...

    @abstractmethod
    def instance_is_draining(self) -> bool:
        """Check if the ECS container instance is draining.

        Returns:
            True if the instance is in DRAINING status.
        """
        ...

    @abstractmethod
    def force_create(self) -> dict[str, Any] | None:
        """Force create a new snapshot immediately.

        Returns:
            The created snapshot dict.
        """
        ...

    @abstractmethod
    def terminate(self) -> None:
        """Terminate the current EC2 instance."""
        ...


class NoOpSnapshotManager(SnapshotManager):
    """No-op implementation for local development.

    All methods return safe default values, allowing the staker
    to run without AWS infrastructure.
    """

    def backup(self) -> None:
        """No-op backup."""
        return None

    def is_older_than(self, snapshot: dict[str, Any] | None, num_days: int) -> bool:
        """Always returns False (never triggers backup)."""
        return False

    def update(self) -> bool:
        """No-op update."""
        return False

    def instance_is_draining(self) -> bool:
        """Always returns False."""
        return False

    def force_create(self) -> None:
        """No-op create."""
        return None

    def terminate(self) -> None:
        """No-op terminate."""
        pass


class Snapshot(SnapshotManager):
    """AWS EBS snapshot manager for blockchain data persistence.

    Manages EBS snapshots for the staking node, including:
    - Periodic backup creation
    - Snapshot rotation and cleanup
    - Launch template updates for new instances
    """

    def __init__(self) -> None:
        """Initialize AWS clients and load instance metadata."""
        self.tag = f"{DEPLOY_ENV}_staking_snapshot"
        self.ec2 = boto3.client("ec2", config=CLIENT_CONFIG)
        self.ssm = boto3.client("ssm", config=CLIENT_CONFIG)
        self.auto = boto3.client("autoscaling", config=CLIENT_CONFIG)
        self.ecs = boto3.client("ecs", config=CLIENT_CONFIG)
        self.volume_id: str = ""
        self.instance_id: str = ""
        if AWS:
            self.volume_id = self._get_prefix_id("VOLUME")
            self.instance_id = self._get_prefix_id("INSTANCE")

    def is_older_than(self, snapshot: dict[str, Any] | None, num_days: int) -> bool:
        """Check if a snapshot is older than the given number of days."""
        if snapshot is None:
            return True
        created = self._get_snapshot_time(snapshot)
        now = datetime.now(UTC).replace(tzinfo=None)
        actual_delta = now - created
        max_delta = timedelta(days=num_days)
        return actual_delta > max_delta

    def force_create(self) -> dict[str, Any]:
        """Force create a new snapshot immediately."""
        snapshot = self.ec2.create_snapshot(
            VolumeId=self.volume_id,
            TagSpecifications=[
                {"ResourceType": "snapshot", "Tags": [{"Key": "type", "Value": self.tag}]}
            ],
        )
        return snapshot

    def _create(self, curr_snapshots: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Create a snapshot if all existing ones are old enough.

        Args:
            curr_snapshots: List of current snapshots.

        Returns:
            The new snapshot if created, None otherwise.
        """
        # A failed snapshot doesn't count, so the next backup() tries again. A pending one does.
        all_snapshots_are_old = all(
            self.is_older_than(snapshot, SNAPSHOT_DAYS)
            for snapshot in curr_snapshots
            if not self._is_failed(snapshot)
        )
        if all_snapshots_are_old:
            snapshot = self.force_create()
            self._put_param(snapshot["SnapshotId"])
            return snapshot
        return None

    def _get_prefix_id(self, prefix: str) -> str:
        """Read an ID file from the EBS volume.

        Note: These files are created by the CloudFormation template's
        user data script (see template.yaml UserData).

        Args:
            prefix: The prefix (VOLUME or INSTANCE).

        Returns:
            The ID value from the file.
        """
        with open(f"/mnt/ebs/{prefix}_ID") as file:
            return file.read().strip()

    def _get_snapshots(self) -> list[dict[str, Any]]:
        """Get all snapshots with the staking tag."""
        snapshots = self.ec2.describe_snapshots(
            Filters=[
                {"Name": "tag:type", "Values": [self.tag]},
            ],
            OwnerIds=["self"],
        )["Snapshots"]
        return snapshots

    def _get_exceptions(self) -> set[str] | None:
        """Get snapshot IDs that should not be purged.

        Returns:
            The IDs that SSM, the instance, and the launch template's $Latest version
            name, or None when one of them can't be read, so that nothing is purged.
        """
        try:
            snapshot_ids = [
                self._get_param(),
                self._get_curr_snapshot_id(),
                self._get_template_snapshot_id(),
            ]
        except Exception as e:  # a ClientError, or botocore's connection errors and timeouts
            logging.exception(e)
            return None
        return {snapshot_id for snapshot_id in snapshot_ids if snapshot_id}

    def _get_template_snapshot_id(self) -> str | None:
        """Get the snapshot that the launch template's $Latest version restores from.

        update() moves $Latest only when the node starts or drains, so a node that runs
        longer than MAX_SNAPSHOT_DAYS would otherwise purge the snapshot that a
        replacement instance needs.

        Returns:
            The snapshot ID, or None for a template without one.
        """
        launch_template = self.ec2.describe_launch_template_versions(
            LaunchTemplateName=f"{DEPLOY_ENV}_launch_template",
            Versions=["$Latest"],
        )["LaunchTemplateVersions"][0]
        return self._get_volume_snapshot_id(launch_template)

    @staticmethod
    def _get_volume_snapshot_id(launch_template: dict[str, Any]) -> str | None:
        """Get the snapshot that a launch template restores the data volume from."""
        for device in launch_template["LaunchTemplateData"]["BlockDeviceMappings"]:
            if device["DeviceName"] == "/dev/sdx":
                return device["Ebs"].get("SnapshotId")
        return None

    def _get_snapshot_time(self, snapshot: dict[str, Any]) -> datetime:
        """Extract creation time from a snapshot."""
        return snapshot["StartTime"].replace(tzinfo=None)

    @staticmethod
    def _get_state(snapshot: dict[str, Any]) -> str:
        """A snapshot's state; one without a State key counts as completed."""
        return snapshot.get("State", "completed")

    def _is_failed(self, snapshot: dict[str, Any]) -> bool:
        """Whether a snapshot is in the error state, so nothing can restore from it."""
        return self._get_state(snapshot) == "error"

    def _find_newest(self, snapshots: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Find the snapshot with the latest start time, in any state."""
        return max(snapshots, key=self._get_snapshot_time, default=None)

    def _find_most_recent(self, curr_snapshots: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Find the most recently created snapshot that hasn't failed."""
        return self._find_newest([s for s in curr_snapshots if not self._is_failed(s)])

    def _purge(self, curr_snapshots: list[dict[str, Any]], exceptions: set[str] | None) -> None:
        """Delete snapshots older than MAX_SNAPSHOT_DAYS that nothing needs.

        Keeps the exceptions, the newest snapshot, the newest completed one, and every
        pending one, so a new snapshot that is still pending or has failed never leaves
        the node without a completed one.

        Args:
            curr_snapshots: List of current snapshots.
            exceptions: Set of snapshot IDs to keep, or None to purge nothing.
        """
        if exceptions is None:
            return
        completed = [s for s in curr_snapshots if self._get_state(s) == "completed"]
        newest = [self._find_newest(curr_snapshots), self._find_newest(completed)]
        keep = exceptions | {snapshot["SnapshotId"] for snapshot in newest if snapshot}
        purgeable = [
            snapshot
            for snapshot in curr_snapshots
            if self.is_older_than(snapshot, MAX_SNAPSHOT_DAYS)
            and snapshot["SnapshotId"] not in keep
            and self._get_state(snapshot) != "pending"
        ]

        for snapshot in purgeable:
            self.ec2.delete_snapshot(SnapshotId=snapshot["SnapshotId"])

    def _put_param(self, snapshot_id: str) -> None:
        """Store snapshot ID in SSM Parameter Store."""
        self.ssm.put_parameter(
            Name=self.tag,
            Value=snapshot_id,
            Type="String",
            Overwrite=True,
            Tier="Standard",
            DataType="text",
        )

    def _get_param(self) -> str | None:
        """Get snapshot ID from SSM Parameter Store, or None before the first snapshot."""
        try:
            return self.ssm.get_parameter(Name=self.tag)["Parameter"]["Value"]
        except ClientError as e:
            if e.response["Error"]["Code"] != "ParameterNotFound":
                raise
            return None

    def _get_curr_snapshot_id(self) -> str | None:
        """Get snapshot ID from current instance's launch template.

        Returns:
            The snapshot the instance's volume was created from, or None for a
            volume created without one (and outside AWS).

        Raises:
            ClientError: If the instance's launch template data can't be read.
        """
        if AWS:
            launch_template = self.ec2.get_launch_template_data(InstanceId=self.instance_id)
            return self._get_volume_snapshot_id(launch_template)
        return None

    def _is_behind(self, snapshot: dict[str, Any]) -> bool:
        """Check whether this instance should be replaced by one restored from a snapshot.

        The volume is current when the snapshot was taken from it or when the
        volume was restored from it. With no snapshot there is nothing to restore.

        Args:
            snapshot: The most recent snapshot, or an empty dict.

        Returns:
            True if the snapshot came from another volume and this volume was
            not restored from it. False when the instance's launch template
            can't be read, so a failed read keeps the instance.
        """
        snapshot_id = snapshot.get("SnapshotId")
        if not snapshot_id or snapshot.get("VolumeId") == self.volume_id:
            return False
        try:
            curr_snapshot_id = self._get_curr_snapshot_id()
        except ClientError as e:
            logging.exception(e)
            return False
        return curr_snapshot_id != snapshot_id

    def update(self) -> bool:
        """Update launch template with latest snapshot.

        The latest one counts even while it is pending, as it is on a drain. A launch from
        it fails until it completes. An older one would start the validator with an older
        slashing protection history.

        Returns:
            True if the instance runs an older launch template version and its
            volume is behind the latest snapshot.
        """
        curr_snapshots = self._get_snapshots()
        most_recent = self._find_most_recent(curr_snapshots) or {}
        recent_snapshot_id = most_recent.get("SnapshotId")

        if recent_snapshot_id:
            self._put_param(recent_snapshot_id)

        template_name = f"{DEPLOY_ENV}_launch_template"
        launch_template = self.ec2.describe_launch_template_versions(
            LaunchTemplateName=template_name,
            Versions=["$Latest"],
        )["LaunchTemplateVersions"][0]

        vol = None
        curr_snapshot_id = None
        for device in launch_template["LaunchTemplateData"]["BlockDeviceMappings"]:
            if device["DeviceName"] == "/dev/sdx":
                vol = device
                curr_snapshot_id = device["Ebs"].get("SnapshotId")
                break

        template_version = str(launch_template["VersionNumber"])

        if recent_snapshot_id and curr_snapshot_id != recent_snapshot_id and vol:
            vol["Ebs"]["SnapshotId"] = recent_snapshot_id
            new_template = self.ec2.create_launch_template_version(
                LaunchTemplateName=template_name,
                SourceVersion=template_version,
                LaunchTemplateData={"BlockDeviceMappings": [vol]},
            )
            template_version = str(new_template["LaunchTemplateVersion"]["VersionNumber"])

        asg_name = f"ECS_{DEPLOY_ENV}_staking_ASG"
        asg = self.auto.describe_auto_scaling_groups(AutoScalingGroupNames=[asg_name])[
            "AutoScalingGroups"
        ][0]

        def is_latest_version(curr_version: str, latest_version: str) -> bool:
            return curr_version == latest_version or curr_version == "$Latest"

        update_asg = not is_latest_version(
            str(asg["LaunchTemplate"]["Version"]),
            template_version,
        )

        instance = next(
            (inst for inst in asg["Instances"] if inst["InstanceId"] == self.instance_id),
            None,
        )
        refresh_instance = (
            not is_latest_version(
                str(instance["LaunchTemplate"]["Version"]),
                template_version,
            )
            if instance
            else False
        )

        if update_asg:
            self.auto.update_auto_scaling_group(
                AutoScalingGroupName=asg_name,
                LaunchTemplate={"LaunchTemplateName": template_name, "Version": "$Latest"},
            )

        return (update_asg or refresh_instance) and self._is_behind(most_recent)

    def instance_is_draining(self) -> bool:
        """Check if the ECS container instance is draining."""
        cluster_name = f"{DEPLOY_ENV}-staking-cluster"
        container_instance_arns = self.ecs.list_container_instances(cluster=cluster_name)[
            "containerInstanceArns"
        ]
        container_instances = self.ecs.describe_container_instances(
            cluster=cluster_name,
            containerInstances=container_instance_arns,
        )["containerInstances"]
        container_instance = next(
            (inst for inst in container_instances if inst["ec2InstanceId"] == self.instance_id),
            None,
        )
        return container_instance["status"] == "DRAINING" if container_instance else False

    def backup(self) -> dict[str, Any] | None:
        """Create a backup snapshot if needed.

        Returns:
            The new or most recent snapshot.
        """
        curr_snapshots = self._get_snapshots()
        exceptions = self._get_exceptions()
        snapshot = self._create(curr_snapshots)
        self._purge(curr_snapshots, exceptions)
        return snapshot or self._find_most_recent(curr_snapshots)

    def terminate(self) -> None:
        """Terminate the current EC2 instance."""
        self.ec2.terminate_instances(InstanceIds=[self.instance_id])
