"""Runtime environment abstraction for the Ethereum staking node.

This module provides abstractions for runtime-specific configurations,
allowing the same code to run on AWS or locally with appropriate settings.
"""

import os
from abc import ABC, abstractmethod

from staker.config import DOCKER


class Environment(ABC):
    """Abstract base class for runtime environment configuration.

    This abstracts the differences between running on AWS (container)
    vs locally, separate from network choice (dev/prod).
    """

    @abstractmethod
    def get_logs_path(self) -> str:
        """Get the path to the logs file.

        Returns:
            Absolute path to the logs file.
        """
        ...

    @abstractmethod
    def get_data_prefix(self) -> str:
        """Get the base directory for data (geth, prysm data dirs).

        Returns:
            Path prefix for data directories.
        """
        ...

    @abstractmethod
    def use_colored_logs(self) -> bool:
        """Whether to use colored console output.

        Returns:
            True if colored output should be used.
        """
        ...

    @abstractmethod
    def should_manage_snapshots(self) -> bool:
        """Whether to manage EBS snapshots.

        Returns:
            True if snapshot management is enabled.
        """
        ...


class AWSEnvironment(Environment):
    """Runtime environment for AWS ECS containers."""

    def get_logs_path(self) -> str:
        """Get logs path for AWS environment."""
        return "/mnt/ebs/logs.txt"

    def get_data_prefix(self) -> str:
        """Get data prefix for AWS environment."""
        return "/mnt/ebs"

    def use_colored_logs(self) -> bool:
        """AWS uses plain logs for CloudWatch."""
        return False

    def should_manage_snapshots(self) -> bool:
        """AWS environment manages EBS snapshots."""
        return True


class LocalEnvironment(Environment):
    """Runtime environment for local development."""

    def get_logs_path(self) -> str:
        """Get logs path for local environment. The container's prefix is the home folder."""
        prefix = self.get_data_prefix() if DOCKER else os.path.expanduser("~")
        return f"{prefix}/ethereum/logs.txt"

    def get_data_prefix(self) -> str:
        """Get data prefix for local environment."""
        return "/mnt/ebs"

    def use_colored_logs(self) -> bool:
        """Local environment uses colored logs."""
        return True

    def should_manage_snapshots(self) -> bool:
        """Local environment doesn't manage snapshots."""
        return False
