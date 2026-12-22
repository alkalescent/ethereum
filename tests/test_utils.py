"""Tests for utility functions."""

from unittest.mock import MagicMock

import pytest
import requests

from staker.utils import IP_CHECK_DOMAINS, colorize_log, get_checkpoint, get_public_ip


class TestColorizeLog:
    """Tests for colorize_log function."""

    @pytest.mark.parametrize(
        ("log", "markup"),
        [
            ("OPENVPN connected", "[orange1]OPENVPN[/orange1] connected"),
            ("EXECUTION started", "[bold magenta]EXECUTION[/bold magenta] started"),
            ("CONSENSUS syncing", "[bold cyan]CONSENSUS[/bold cyan] syncing"),
            ("VALIDATION active", "[bold yellow]VALIDATION[/bold yellow] active"),
            ("MEV_BOOST connected", "[bold green]MEV_BOOST[/bold green] connected"),
            ("level=info msg=test", "[green]level=info[/green] msg=test"),
            ("level=warning msg=test", "[bright_yellow]level=warning[/bright_yellow] msg=test"),
            ("level=error msg=test", "[bright_red]level=error[/bright_red] msg=test"),
            ("WARNING disk low", "[bright_yellow]WARNING[/bright_yellow] disk low"),
            ("WARN [12:00:00.000] a", "[bright_yellow]WARN[/bright_yellow] [12:00:00.000] a"),
            ("INFO level=info", "[green]INFO[/green] [green]level=info[/green]"),
            ("some random text", "some random text"),
        ],
    )
    def test_styles_each_keyword(self, log, markup):
        assert colorize_log(log).markup == markup


class TestGetPublicIp:
    """Tests for get_public_ip function."""

    def test_returns_ip_on_first_try(self, mocker):
        mock_response = MagicMock()
        mock_response.text = "1.2.3.4"
        mocker.patch("staker.utils.requests.get", return_value=mock_response)

        result = get_public_ip()

        assert result == "1.2.3.4"

    @pytest.mark.parametrize(
        "failure",
        [requests.exceptions.ConnectionError("Connection error"), "<h1>Bad Gateway</h1>", ""],
    )
    def test_asks_the_other_domain_and_then_again(self, mocker, failure):
        """An answer that is no address counts as a failure."""

        def answer(text):
            return text if isinstance(text, Exception) else MagicMock(text=text)

        get = mocker.patch(
            "staker.utils.requests.get",
            side_effect=[answer(failure), answer(failure), answer(failure), answer("5.6.7.8\n")],
        )
        mock_sleep = mocker.patch("staker.utils.sleep")

        assert get_public_ip() == "5.6.7.8"
        urls = [f"https://{domain}" for domain in IP_CHECK_DOMAINS]
        assert [call.args[0] for call in get.call_args_list] == urls * 2
        mock_sleep.assert_called_once_with(1)


class TestGetCheckpoint:
    """Tests for get_checkpoint function."""

    def test_returns_finalized_root_and_epoch(self, mocker):
        mock_response = MagicMock()
        mock_response.json.return_value = {"data": {"finalized": {"root": "0xabc", "epoch": "123"}}}
        mock_get = mocker.patch("staker.utils.requests.get", return_value=mock_response)

        result = get_checkpoint("hoodi")

        assert result == "0xabc:123"
        assert mock_get.call_args[0][0] == (
            "https://beaconstate-hoodi.chainsafe.io"
            "/eth/v1/beacon/states/finalized/finality_checkpoints"
        )

    def test_raises_on_http_error(self, mocker):
        mock_response = MagicMock()
        mock_response.raise_for_status.side_effect = requests.exceptions.HTTPError("503")
        mocker.patch("staker.utils.requests.get", return_value=mock_response)

        with pytest.raises(requests.exceptions.HTTPError):
            get_checkpoint("mainnet")
