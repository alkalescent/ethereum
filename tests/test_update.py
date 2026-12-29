"""Tests for scripts/update.py, which moves the clients to their latest versions."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "update.py"

# The image's test stage has no scripts folder
pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="no scripts folder")

CHECKSUMS = "/mev-boost/releases/download/v1.2/checksums.txt"
HASHES = [
    f"{i:064}  mev-boost_1.2_{platform}.tar.gz\n"
    for i, platform in enumerate(["darwin_arm64", "linux_amd64", "linux_arm64"])
]


@pytest.fixture
def update(mocker, tmp_path):
    """The script as a module that writes to tmp_path and never commits."""
    spec = importlib.util.spec_from_file_location("update", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    mocker.patch.object(module, "VERSIONS_FILE", tmp_path / "versions")
    mocker.patch.object(module, "CHECKSUMS_FILE", tmp_path / "checksums")
    mocker.patch.object(module, "get_current_branch", return_value="master")
    return module


@pytest.fixture
def github(mocker, update):
    """GitHub's answers, by how their address ends."""
    answers = {
        "/releases/latest": {"tag_name": "v1.2"},
        "/go-ethereum/commits/v1.2": {"sha": "abcd1234ef"},
        CHECKSUMS: "".join(HASHES),
    }

    def get(url, **_):
        [answer] = [answer for end, answer in answers.items() if url.endswith(end)]
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(text=answer, json=lambda: answer, raise_for_status=lambda: None)

    mocker.patch.object(update.requests, "get", side_effect=get)
    return answers


def test_writes_the_latest_versions_and_hashes(update, github):
    assert update.main() == 0
    assert update.VERSIONS_FILE.read_text().splitlines()[1:] == [
        "GETH_VERSION=1.2",
        "GETH_COMMIT=abcd1234",
        "PRYSM_VERSION=1.2",
        "MEVBOOST_VERSION=1.2",
    ]
    assert update.CHECKSUMS_FILE.read_text() == "".join(HASHES[1:])


@pytest.mark.parametrize(
    ("address", "answer", "error"),
    [
        ("/releases/latest", {"tag_name": "v1.2-rc.0"}, "latest release is v1.2-rc.0"),
        ("/go-ethereum/commits/v1.2", ConnectionError("no route"), "no route"),
        (CHECKSUMS, HASHES[0], "No hashes"),
    ],
)
def test_shows_an_error_and_writes_nothing(update, github, address, answer, error):
    github[address] = answer

    with pytest.raises((ValueError, ConnectionError), match=error):
        update.main()

    assert not update.VERSIONS_FILE.exists()
    assert not update.CHECKSUMS_FILE.exists()


@pytest.mark.parametrize("client", ["prysm", "mevboost"])
def test_the_image_downloads_from_the_repository_that_names_the_version(update, client):
    """After a move, the redirect from the old address lasts until a new repository takes it."""
    dockerfile = (SCRIPT.parents[1] / "Dockerfile").read_text()

    assert f"https://github.com/{update.REPOS[client]}/releases/download/" in dockerfile


def test_writes_distinct_client_versions(update, github, mocker):
    tags = {"geth": "v2.3", "prysm": "v3.4", "mevboost": "v1.2"}
    releases = {update.REPOS[name]: {"tag_name": tag} for name, tag in tags.items()}
    mocker.patch.object(update, "get_latest_release", side_effect=releases.__getitem__)
    github["/go-ethereum/commits/v2.3"] = github.pop("/go-ethereum/commits/v1.2")

    assert update.main() == 0

    assert update.VERSIONS_FILE.read_text().splitlines()[1:] == [
        "GETH_VERSION=2.3",
        "GETH_COMMIT=abcd1234",
        "PRYSM_VERSION=3.4",
        "MEVBOOST_VERSION=1.2",
    ]


def test_a_failed_release_update_fails_the_command(update, github, mocker):
    update.get_current_branch.return_value = "test"
    publish = mocker.patch.object(update, "git_commit_and_push", return_value=False)

    assert update.main() == 1
    publish.assert_called_once()


@pytest.mark.parametrize("branch", ["main", "master"])
def test_the_default_branch_does_not_publish_versions(update, github, mocker, branch):
    update.get_current_branch.return_value = branch
    publish = mocker.patch.object(update, "git_commit_and_push")

    assert update.main() == 0
    publish.assert_not_called()
