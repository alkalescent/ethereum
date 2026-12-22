"""Tests for what the Deploy workflow may do, and when."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
DEPLOY = ROOT / ".github" / "workflows" / "deploy.yml"
BY_HAND = "if: github.event_name == 'workflow_dispatch'"

# The image's test stage has no workflows folder
pytestmark = pytest.mark.skipif(not DEPLOY.exists(), reason="no workflows folder")


def deploy_steps() -> list[tuple[str, str]]:
    """Return each step with the head of its job, which holds the job's own condition."""
    _, jobs = DEPLOY.read_text().split("\njobs:\n")
    return [
        (head, step)
        for job in re.split(r"\n(?=  \w+:\n)", jobs)
        for head, *steps in [job.split("\n      - ")]
        for step in steps
    ]


def test_no_push_starts_the_workflow():
    triggers = DEPLOY.read_text().split("\non:\n")[1].split("\npermissions:\n")[0]

    assert re.findall(r"^  (\w+):", triggers, re.MULTILINE) == ["pull_request", "workflow_dispatch"]


def test_only_a_run_by_hand_reads_secrets():
    steps = [(head, step) for head, step in deploy_steps() if "secrets." in step]

    assert len(steps) == 3
    for head, step in steps:
        assert BY_HAND in head or BY_HAND in step, step.splitlines()[0]


def test_the_logs_hide_the_account_id():
    logins = [step for _, step in deploy_steps() if "configure-aws-credentials@" in step]

    assert len(logins) == 2
    for step in logins:
        assert "mask-aws-account-id: true" in step


def test_a_deploy_runs_no_node():
    assert re.findall(r"DesiredCapacity=(\S*)", DEPLOY.read_text()) == ["0"]
    # The script passes the file's parameters on, so it must not add a count of its own
    assert "DesiredCapacity" not in (ROOT / "scripts" / "deploy.sh").read_text()
