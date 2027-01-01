"""Tests for what the workflows may do, and when."""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
DEPLOY = WORKFLOWS / "deploy.yml"
BY_HAND = "if: github.event_name == 'workflow_dispatch'"

# The image's test stage has no workflows folder
pytestmark = pytest.mark.skipif(not DEPLOY.exists(), reason="no workflows folder")


def jobs(workflow: Path) -> dict[str, str]:
    """Return the text of each of a workflow's jobs."""
    _, text = workflow.read_text().split("\njobs:\n")
    return {
        name: job
        for job in re.split(r"\n(?=  \w+:\n)", text)
        for name in re.findall(r"^  (\w+):\n", job)
    }


def deploy_steps() -> list[tuple[str, str]]:
    """Return each step with the head of its job, which holds the job's own condition."""
    return [
        (head, step)
        for job in jobs(DEPLOY).values()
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


@pytest.mark.parametrize("workflow", sorted(path.name for path in WORKFLOWS.glob("*.yml")))
def test_a_job_that_hangs_ends(workflow):
    # GitHub's own limit is six hours. A job that calls another workflow has none of its own
    runs = {name: job for name, job in jobs(WORKFLOWS / workflow).items() if "runs-on:" in job}

    assert runs
    assert [name for name, job in runs.items() if "\n    timeout-minutes: " not in job] == []


def test_no_job_keeps_its_token_on_disk():
    # Checkout leaves it in a file that every later step, and every package in it, can read
    kept = [
        (workflow.name, name)
        for workflow in WORKFLOWS.glob("*.yml")
        for name, job in jobs(workflow).items()
        if "actions/checkout@" in job and "persist-credentials: false" not in job
    ]

    assert kept == []


def test_the_job_that_publishes_to_pypi_runs_no_build_code():
    # Every package in the same job could ask for the token that uploads to PyPI
    [publish] = [
        job for job in jobs(WORKFLOWS / "release.yml").values() if "id-token: write" in job
    ]

    assert re.findall(r"uses: ([\w/-]+)@", publish) == [
        "actions/download-artifact",
        "pypa/gh-action-pypi-publish",
    ]
    assert "run:" not in publish


def test_a_github_release_waits_for_the_pypi_upload():
    release = jobs(WORKFLOWS / "release.yml")["release"]

    assert "    needs: [version, publish]\n" in release


def test_a_client_update_opens_on_any_day_and_publishes_a_version():
    """The release for a hard fork can come out days before it, and a node is updated by version."""
    settings = json.loads((ROOT / "renovate.json").read_text())
    [clients] = [r for r in settings["packageRules"] if r.get("matchDepNames") == ["geth", "prysm"]]

    assert settings["commitMessageSuffix"] in jobs(WORKFLOWS / "release.yml")["version"]
    assert clients["commitMessageSuffix"] == ""
    assert clients["schedule"] == ["* * * * *"]


def test_the_guards_job_runs_for_files_that_exist():
    """A path filter that names a moved file no longer starts the job, and nothing says so."""
    triggers = (WORKFLOWS / "guard.yml").read_text().split("\npermissions:\n")[0]
    paths = re.findall(r"^      - (\S+)$", triggers, re.MULTILINE)

    assert len(paths) == 6
    assert [path for path in paths if not any(ROOT.glob(path))] == []


def test_the_guards_job_reaches_no_network_and_holds_up_no_merge():
    """Renovate merges its own pull requests once every check has passed, but not Prysm's."""
    guard = jobs(WORKFLOWS / "guard.yml")["guard"]

    assert "docker run --rm --network none " in guard
    assert "secrets." not in guard
    assert (
        "    if: ${{ !startsWith(github.head_ref, 'renovate/')"
        " || contains(github.head_ref, 'prysm') }}\n"
    ) in guard
