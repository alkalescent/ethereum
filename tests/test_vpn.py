"""Tests for vpn/download.py, which keeps the VPN servers near the home server."""

import importlib.util
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).parents[1] / "vpn" / "download.py"

# The image's test stage has no vpn folder
pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="no vpn folder")

RECORDS = {
    "192.0.2.1": {"city": {"names": {"de": "Atlanta (DE)", "en": "Atlanta"}}, "country": {}},
    "192.0.2.2": {"city": {"names": {"de": "Miami (DE)"}}},
    "192.0.2.3": {"country": {"iso_code": "US"}},
}


@pytest.fixture
def geolocate(monkeypatch, tmp_path):
    """The script's function, which reads a config and a database made up here."""
    reader = nullcontext(SimpleNamespace(get=RECORDS.get))
    maxminddb = SimpleNamespace(open_database=lambda path: reader)
    monkeypatch.setitem(sys.modules, "maxminddb", maxminddb)
    spec = importlib.util.spec_from_file_location("download", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def locate(config: str) -> str | None:
        file = tmp_path / "us1.tcp.ovpn"
        file.write_text(config)
        return module.geolocate(str(file))

    return locate


@pytest.mark.parametrize(
    ("config", "city"),
    [
        ("client\nremote 192.0.2.1 443\nremote 192.0.2.2 443\n", "Atlanta"),
        ("client\nremote 192.0.2.2 443\n", None),
        ("client\nremote 192.0.2.3 443\n", None),
        ("client\n", None),
    ],
)
def test_a_server_has_its_citys_english_name(geolocate, config, city):
    assert geolocate(config) == city


def test_an_address_that_the_database_lacks_stops_the_build(geolocate):
    with pytest.raises(LookupError, match=r"does not hold 192\.0\.2\.9"):
        geolocate("remote 192.0.2.9 443\n")
