"""Tests for the notice to an outside service."""

import socket
from threading import Thread

import pytest
import requests

from staker.utils import ping


class TestPing:
    """Tests for ping function."""

    IN_SYNC = {
        "head_slot": "13400000",
        "sync_distance": "0",
        "is_syncing": False,
        "is_optimistic": False,
        "el_offline": False,
    }

    @pytest.fixture(autouse=True)
    def beacon_node(self, mocker):
        """Answer for a beacon node that is in sync."""
        get = mocker.patch("staker.utils.requests.get")
        get.return_value.json.return_value = {"data": self.IN_SYNC}
        return get

    @pytest.mark.parametrize(
        ("state", "pinged"),
        [
            pytest.param({}, True, id="in sync"),
            pytest.param({"sync_distance": "63"}, True, id="missed blocks"),
            pytest.param({"is_syncing": True}, False, id="behind"),
            pytest.param({"is_optimistic": True}, False, id="optimistic"),
            pytest.param({"el_offline": True}, False, id="Geth offline"),
            pytest.param({"sync_distance": "64"}, False, id="head stands still"),
        ],
    )
    def test_pings_only_while_the_node_is_in_sync(self, mocker, capsys, beacon_node, state, pinged):
        state = self.IN_SYNC | state
        beacon_node.return_value.json.return_value = {"data": state}
        request = mocker.patch("staker.utils.urlopen")

        ping("https://ping.example/secret")

        beacon_node.assert_called_once_with("http://127.0.0.1:3500/eth/v1/node/syncing", timeout=10)
        assert request.called is pinged
        printed = "" if pinged else f"No ping, since the node isn't in sync: {state}\n"
        assert capsys.readouterr().out == printed

    @pytest.mark.parametrize("error", [requests.ConnectionError, requests.HTTPError])
    def test_no_answer_from_the_beacon_node_sends_no_ping(self, mocker, capsys, beacon_node, error):
        refused = error is requests.ConnectionError
        call = beacon_node if refused else beacon_node.return_value.raise_for_status
        call.side_effect = error("not an answer")
        request = mocker.patch("staker.utils.urlopen")

        ping("https://ping.example/secret")

        request.assert_not_called()
        expected = f"No ping, since the beacon node gave no answer: {error.__name__}\n"
        assert capsys.readouterr().out == expected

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

    def test_a_service_that_never_answers_does_not_hold_a_ping(self, mocker, capsys):
        """Without a time limit, each ping would leave one more thread behind."""
        request = mocker.patch("staker.utils.urlopen", side_effect=TimeoutError)

        ping("https://ping.example/secret")

        assert request.call_args.kwargs == {"timeout": 10}
        assert capsys.readouterr().out == "The ping failed: TimeoutError\n"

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
