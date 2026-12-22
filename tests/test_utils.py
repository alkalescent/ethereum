"""Tests for utility functions."""

from unittest.mock import MagicMock

import pytest
import requests

from staker.utils import colorize_log, get_checkpoint, get_public_ip


class TestColorizeLog:
    """Tests for colorize_log function."""

    def test_colorizes_execution(self):
        result = colorize_log("EXECUTION started").markup
        assert "[bold magenta]EXECUTION[/bold magenta]" in result

    def test_colorizes_consensus(self):
        result = colorize_log("CONSENSUS syncing").markup
        assert "[bold cyan]CONSENSUS[/bold cyan]" in result

    def test_colorizes_validation(self):
        result = colorize_log("VALIDATION active").markup
        assert "[bold yellow]VALIDATION[/bold yellow]" in result

    def test_colorizes_mev_boost(self):
        result = colorize_log("MEV_BOOST connected").markup
        assert "[bold green]MEV_BOOST[/bold green]" in result

    def test_colorizes_info_level(self):
        result = colorize_log("level=info msg=test").markup
        assert "[green]level=info[/green]" in result

    def test_colorizes_warning_level(self):
        result = colorize_log("level=warning msg=test").markup
        assert "[bright_yellow]level=warning[/bright_yellow]" in result

    def test_colorizes_error_level(self):
        result = colorize_log("level=error msg=test").markup
        assert "[bright_red]level=error[/bright_red]" in result

    def test_colorizes_openvpn(self):
        result = colorize_log("OPENVPN connected").markup
        assert result == "[orange1]OPENVPN[/orange1] connected"

    def test_colorizes_whole_warning(self):
        result = colorize_log("WARNING disk low").markup
        assert result == "[bright_yellow]WARNING[/bright_yellow] disk low"

    def test_colorizes_warn(self):
        result = colorize_log("WARN [11-25|12:00:00.000] Dropped peer").markup
        assert result == "[bright_yellow]WARN[/bright_yellow] [11-25|12:00:00.000] Dropped peer"

    def test_colorizes_each_keyword(self):
        result = colorize_log("EXECUTION INFO level=info").markup
        assert result == (
            "[bold magenta]EXECUTION[/bold magenta] [green]INFO[/green] [green]level=info[/green]"
        )

    def test_no_color_for_unknown(self):
        result = colorize_log("some random text").markup
        assert result == "some random text"


class TestGetPublicIp:
    """Tests for get_public_ip function."""

    def test_returns_ip_on_first_try(self, mocker):
        mock_response = MagicMock()
        mock_response.text = "1.2.3.4"
        mocker.patch("staker.utils.requests.get", return_value=mock_response)

        result = get_public_ip()

        assert result == "1.2.3.4"

    def test_retries_on_failure(self, mocker):
        # First call fails, second succeeds
        mock_response = MagicMock()
        mock_response.text = "5.6.7.8"

        mocker.patch(
            "staker.utils.requests.get",
            side_effect=[
                requests.exceptions.RequestException("Connection error"),
                mock_response,
            ],
        )
        mock_print = mocker.patch("builtins.print")
        mock_sleep = mocker.patch("staker.utils.sleep")

        result = get_public_ip()

        assert result == "5.6.7.8"
        mock_print.assert_called_once()
        assert "trying alternate" in str(mock_print.call_args)
        mock_sleep.assert_called_once_with(1)

    def test_alternates_domains(self, mocker):
        # Both domains fail once each, then second succeeds
        mock_response = MagicMock()
        mock_response.text = "9.10.11.12"

        mocker.patch(
            "staker.utils.requests.get",
            side_effect=[
                requests.exceptions.RequestException("Fail 1"),
                requests.exceptions.RequestException("Fail 2"),
                mock_response,
            ],
        )
        mocker.patch("builtins.print")
        mocker.patch("staker.utils.sleep")

        result = get_public_ip()

        assert result == "9.10.11.12"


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
