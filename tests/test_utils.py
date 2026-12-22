"""Tests for utility functions."""

import socket
from threading import Thread
from unittest.mock import MagicMock

import pytest
import requests

from staker.utils import IP_CHECK_DOMAINS, colorize_log, get_checkpoint, get_public_ip, ping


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


class TestPing:
    """Tests for ping function."""

    @pytest.mark.parametrize(
        ("answer", "printed"),
        [
            (b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK", ""),
            (b"HTTP/1.1 200 OK\r\nno header\r\n\r\n", ""),
            (b"HTTP/1.1 404 Not Found\r\n\r\n", "The ping failed: HTTPError\n"),
            (b"", "The ping failed: RemoteDisconnected\n"),
        ],
    )
    def test_requests_the_address_and_never_prints_it(self, capfd, answer, printed):
        requests_seen = []

        def serve():
            connection, _ = server.accept()
            with connection:
                requests_seen.append(connection.recv(4096))
                connection.sendall(answer)

        with socket.create_server(("127.0.0.1", 0)) as server:
            thread = Thread(target=serve, daemon=True)
            thread.start()
            ping(f"http://127.0.0.1:{server.getsockname()[1]}/secret")
            thread.join(10)

        assert requests_seen[0].startswith(b"GET /secret HTTP/1.1\r\n")
        assert capfd.readouterr() == (printed, "")

    @pytest.mark.parametrize(
        ("address", "error"),
        [
            ("ping.example/secret", "ValueError"),
            ("http://ping.example/a secret", "InvalidURL"),
            ("http://127.0.0.1:1/secret", "URLError"),
        ],
    )
    def test_a_wrong_address_is_not_printed(self, capfd, address, error):
        """The text of the first two errors has it."""
        ping(address)

        assert capfd.readouterr() == (f"The ping failed: {error}\n", "")
