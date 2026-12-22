"""Tests for scripts/update.py, which moves the clients to their latest versions."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "update.py"

# The image's test stage has no scripts folder
pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="no scripts folder")

HASHES = [
    f"{i:064}  mev-boost_1.2_{platform}.tar.gz\n"
    for i, platform in enumerate(["darwin_arm64", "linux_amd64", "linux_arm64"])
]


@pytest.fixture
def update(mocker, tmp_path):
    """The script as a module that finds version 1.2, writes to tmp_path, and never commits."""
    spec = importlib.util.spec_from_file_location("update", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    mocker.patch.object(module, "VERSIONS_FILE", tmp_path / "versions")
    mocker.patch.object(module, "CHECKSUMS_FILE", tmp_path / "checksums")
    mocker.patch.object(module, "get_current_branch", return_value="master")
    mocker.patch.object(module, "get_latest_release", return_value={"tag_name": "v1.2"})
    mocker.patch.object(module, "parse_geth_version", return_value=("1.2", "abcd1234"))
    return module


def test_writes_the_hashes_of_the_new_mev_boost_archives(update, mocker):
    response = SimpleNamespace(text="".join(HASHES), raise_for_status=lambda: None)
    get = mocker.patch.object(update.requests, "get", return_value=response)

    assert update.main() == 0
    assert get.call_args.args[0].endswith("/mev-boost/releases/download/v1.2/checksums.txt")
    assert update.CHECKSUMS_FILE.read_text() == "".join(HASHES[1:])
    assert "MEVBOOST_VERSION=1.2\n" in update.VERSIONS_FILE.read_text()


def test_writes_nothing_without_the_hashes(update, mocker):
    response = SimpleNamespace(text=HASHES[0], raise_for_status=lambda: None)
    mocker.patch.object(update.requests, "get", return_value=response)

    with pytest.raises(ValueError, match="No hashes"):
        update.main()

    assert not update.VERSIONS_FILE.exists()
