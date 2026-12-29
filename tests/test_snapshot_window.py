"""Tests for the snapshot window: what backup() creates, keeps, and deletes.

backup() runs against in-memory stand-ins for EC2 and SSM, with snapshot.py's clock set by
each test, so no AWS call is made.
"""

from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from staker import config, snapshot
from staker.config import DEPLOY_ENV

START = datetime(2027, 1, 1, 6, 0, tzinfo=UTC)


class Clock:
    """Stands in for snapshot.py's datetime, whose now() the tests set."""

    def __init__(self) -> None:
        self.current = START

    def now(self, tz: Any = None) -> datetime:
        if tz is None:
            return (self.current - timedelta(hours=5)).replace(tzinfo=None)
        return self.current.astimezone(tz)


class FakeEC2:
    """EC2's snapshot and launch template calls, in memory.

    A new snapshot is pending for its first hour, then completed, unless its ID is in
    stuck.
    """

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.deleted: list[str] = []
        self.stuck: set[str] = set()
        self.template_snapshot: str | None = None
        self.instance_snapshot: str | None = None
        self.count = 0

    def add(self, age_days: float, state: str = "completed") -> str:
        self.count += 1
        snapshot_id = f"snap-{self.count:03d}"
        self.snapshots[snapshot_id] = {
            "SnapshotId": snapshot_id,
            "VolumeId": "vol-current",
            "StartTime": self.clock.current - timedelta(days=age_days),
            "State": state,
        }
        return snapshot_id

    def describe_snapshots(self, **_: Any) -> dict[str, Any]:
        for snapshot_id, item in self.snapshots.items():
            started_an_hour_ago = self.clock.current - item["StartTime"] >= timedelta(hours=1)
            if item["State"] == "pending" and started_an_hour_ago and snapshot_id not in self.stuck:
                item["State"] = "completed"
        return {"Snapshots": [dict(item) for item in self.snapshots.values()]}

    def create_snapshot(self, VolumeId: str, **_: Any) -> dict[str, Any]:
        return dict(self.snapshots[self.add(0, "pending")])

    def delete_snapshot(self, SnapshotId: str) -> None:
        self.deleted.append(SnapshotId)
        del self.snapshots[SnapshotId]

    @staticmethod
    def _data(snapshot_id: str | None) -> dict[str, Any]:
        ebs = {"SnapshotId": snapshot_id} if snapshot_id else {"VolumeSize": 500}
        return {"BlockDeviceMappings": [{"DeviceName": "/dev/sdx", "Ebs": ebs}]}

    def get_launch_template_data(self, InstanceId: str) -> dict[str, Any]:
        return {"LaunchTemplateData": self._data(self.instance_snapshot)}

    def describe_launch_template_versions(
        self, LaunchTemplateName: str, Versions: list[str]
    ) -> dict[str, Any]:
        assert LaunchTemplateName == f"{DEPLOY_ENV}_launch_template"
        assert Versions == ["$Latest"]
        return {
            "LaunchTemplateVersions": [
                {"VersionNumber": 7, "LaunchTemplateData": self._data(self.template_snapshot)}
            ]
        }


class FakeSSM:
    """SSM's parameter calls, in memory."""

    def __init__(self) -> None:
        self.value: str | None = None

    def get_parameter(self, Name: str) -> dict[str, Any]:
        if self.value is None:
            raise ClientError({"Error": {"Code": "ParameterNotFound"}}, "GetParameter")
        return {"Parameter": {"Value": self.value}}

    def put_parameter(self, Name: str, Value: str, **_: Any) -> None:
        self.value = Value


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(snapshot, "datetime", clock)
    return clock


@pytest.fixture
def ec2(clock) -> FakeEC2:
    return FakeEC2(clock)


@pytest.fixture
def ssm() -> FakeSSM:
    return FakeSSM()


@pytest.fixture
def snap(mocker, ec2, ssm) -> snapshot.Snapshot:
    """A Snapshot on the stand-ins, reading the instance's launch data as on AWS."""
    mocker.patch("staker.snapshot.boto3.client")
    mocker.patch("staker.snapshot.AWS", False)  # no ID files to read
    manager = snapshot.Snapshot()
    manager.ec2, manager.ssm = ec2, ssm
    manager.volume_id, manager.instance_id = "vol-current", "i-current"
    mocker.patch("staker.snapshot.AWS", True)
    return manager


def connection_error(**_: Any) -> NoReturn:
    raise EndpointConnectionError(endpoint_url="https://ec2.us-east-1.amazonaws.com")


def access_denied(**_: Any) -> NoReturn:
    raise ClientError({"Error": {"Code": "UnauthorizedOperation"}}, "GetLaunchTemplateData")


def no_versions(**_: Any) -> dict[str, Any]:
    return {"LaunchTemplateVersions": []}


class TestSnapshotWindow:
    """Two 30-day snapshots in a 60-day window."""

    def test_purge_window_boundary(self, snap, ec2):
        inside = ec2.add(59.9)
        outside = ec2.add(60.1)
        recent = ec2.add(5)
        snap.backup()
        assert ec2.deleted == [outside]
        assert {inside, recent} <= set(ec2.snapshots)

    def test_age_counts_across_the_turn_of_the_year(self, snap, ec2, clock):
        """At 00:00 UTC on 2027-01-01, a snapshot from 23:00 on the 31st is an hour old."""
        clock.current = datetime(2027, 1, 1, tzinfo=UTC)
        hour_ago = ec2.snapshots[ec2.add(1 / 24)]
        day_and_hour_ago = ec2.snapshots[ec2.add(25 / 24)]
        assert not snap.is_older_than(hour_ago, 1)
        assert snap.is_older_than(day_and_hour_ago, 1)

    @pytest.mark.parametrize("restart_every_days", [1, 7, 30])
    def test_a_year_of_backups_keeps_two(self, snap, ec2, ssm, clock, restart_every_days):
        """backup() runs at every start, and the 30-day pause is one of them."""
        first = ec2.add(0)  # the running volume and $Latest both come from it
        ec2.template_snapshot = ec2.instance_snapshot = ssm.value = first
        counts, ages = [], []
        for day in range(1, 366):
            clock.current = START + timedelta(days=day, hours=1)
            pause_is_due = snap.is_older_than(
                snap._find_most_recent(list(ec2.snapshots.values())), config.SNAPSHOT_DAYS
            )
            if day % restart_every_days and not pause_is_due:
                continue
            snap.backup()
            others = [s for snapshot_id, s in ec2.snapshots.items() if snapshot_id != first]
            counts.append(len(others))
            ages.extend(clock.current - other["StartTime"] for other in others)
        assert max(counts) == 2
        assert max(ages) <= timedelta(days=config.MAX_SNAPSHOT_DAYS + 2)
        assert first in ec2.snapshots

    def test_first_start_deletes_only_unprotected_older_than_60_days(self, snap, ec2, ssm):
        """The two past the window go, since nothing names them."""
        newest, middle = ec2.add(5), ec2.add(35)
        oldest, older = ec2.add(65), ec2.add(120)
        ec2.template_snapshot = ssm.value = newest
        ec2.instance_snapshot = "snap-not-listed"
        snap.backup()
        assert sorted(ec2.deleted) == sorted([oldest, older])
        assert set(ec2.snapshots) == {newest, middle}


class TestPurgeKeeps:
    """What the purge keeps past the window, and when it deletes nothing."""

    def test_launch_template_snapshot_outlives_window(self, snap, ec2, ssm):
        """$Latest can restore from a snapshot that neither SSM nor the instance names."""
        template, instance = ec2.add(120), ec2.add(400)
        stale, middle = ec2.add(100), ec2.add(35)
        ec2.template_snapshot, ec2.instance_snapshot = template, instance
        ssm.value = ec2.add(2)
        snap.backup()
        assert ec2.deleted == [stale]
        assert {template, instance, middle, ssm.value} <= set(ec2.snapshots)

    def test_launch_template_without_snapshot_protects_nothing(self, snap, ec2):
        old = ec2.add(61)
        ec2.add(10)
        snap.backup()
        assert ec2.deleted == [old]

    @pytest.mark.parametrize("failure", [access_denied, connection_error, no_versions])
    @pytest.mark.parametrize(
        "call", ["describe_launch_template_versions", "get_launch_template_data", "get_parameter"]
    )
    def test_a_failed_read_purges_nothing(self, snap, ec2, ssm, mocker, call, failure):
        """The snapshot that the failed read would have named can be any of them."""
        ec2.add(200)
        ec2.add(100)
        mocker.patch.object(ssm if call == "get_parameter" else ec2, call, side_effect=failure)
        assert snap.backup() is not None
        assert ec2.deleted == []

    def test_a_missing_parameter_protects_nothing(self, snap, ec2):
        template, old = ec2.add(120), ec2.add(100)
        ec2.add(3)
        ec2.template_snapshot = template
        snap.backup()
        assert ec2.deleted == [old]

    def test_newest_completed_outlives_window_while_new_one_is_pending(self, snap, ec2):
        """A node that stayed down for months: backup() makes a new snapshot, and until it
        completes, the newest old one is the only restore point."""
        oldest, newest = ec2.add(130), ec2.add(100)
        made = snap.backup()
        assert made is not None and made["State"] == "pending"
        assert ec2.deleted == [oldest]
        assert newest in ec2.snapshots

    def test_pending_snapshot_keeps_last_completed(self, snap, ec2, ssm):
        completed, pending = ec2.add(95), ec2.add(1, "pending")
        ec2.stuck.add(pending)
        ec2.template_snapshot = ssm.value = pending
        previous_count = len(ec2.snapshots)
        result = snap.backup()
        assert result is not None and result["SnapshotId"] == pending
        assert len(ec2.snapshots) == previous_count
        assert ec2.deleted == []
        assert completed in ec2.snapshots

    def test_pending_snapshot_is_never_deleted(self, snap, ec2):
        pending = ec2.add(95, "pending")
        ec2.stuck.add(pending)
        ec2.add(10)
        snap.backup()
        assert ec2.deleted == []

    def test_failed_snapshot_keeps_last_completed(self, snap, ec2, ssm):
        completed, failed = ec2.add(95), ec2.add(35, "error")
        ec2.template_snapshot = ssm.value = failed
        snap.backup()
        assert completed in ec2.snapshots

    def test_failed_snapshot_is_retried(self, snap, ec2, ssm):
        ec2.add(31)
        ssm.value = ec2.add(2, "error")
        before = set(ec2.snapshots)
        made = snap.backup()
        assert made is not None and made["SnapshotId"] not in before
        assert ssm.value == made["SnapshotId"]
