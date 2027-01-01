"""Tests for the Node orchestrator."""

import errno
import os
import select
import signal
import subprocess
import sys
from itertools import chain, pairwise, repeat
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest
import requests

from staker.config import (
    ATTESTATION_WAIT,
    EPOCH,
    KILL_TIME,
    PING_INTERVAL,
    RESTART_WAIT,
    VALIDATOR_RESTART_WAIT,
)
from staker.environment import Environment
from staker.node import Node, PrefixedStream, main
from staker.snapshot import NoOpSnapshotManager
from staker.utils import ping


class MockEnvironment(Environment):
    """Mock environment for testing."""

    def __init__(
        self,
        logs_path: str = "/tmp/test.log",
        data_prefix: str = "/tmp",
        colored: bool = True,
        snapshots: bool = False,
    ) -> None:
        self._logs_path = logs_path
        self._data_prefix = data_prefix
        self._colored = colored
        self._snapshots = snapshots

    def get_logs_path(self) -> str:
        return self._logs_path

    def get_data_prefix(self) -> str:
        return self._data_prefix

    def get_p2p_host_dns(self, is_dev: bool) -> str | None:
        return None

    def use_colored_logs(self) -> bool:
        return self._colored

    def should_manage_snapshots(self) -> bool:
        return self._snapshots


def ended_output(output: bytes = b""):
    """Return the stdout of a process that has written the output and ended."""
    read_end, write_end = os.pipe()
    os.write(write_end, output)
    os.close(write_end)
    return os.fdopen(read_end, "rb")


@pytest.fixture
def clock(mocker):
    """Patch monotonic() to a settable clock, which sleep() and a silent select() advance.

    A wait that reads the wall clock never ends here. A time sync can move that one by hours.
    """
    clock = SimpleNamespace(now=1000.0)
    mocker.patch("staker.node.monotonic", side_effect=lambda: clock.now)

    def sleep(seconds):
        clock.now += seconds
        assert clock.now < 10_000, "the wait has no end"

    def silent_select(_rlist, _wlist, _xlist, timeout):
        sleep(timeout)
        return [], [], []

    mocker.patch("staker.node.sleep", side_effect=sleep)
    mocker.patch("staker.node.select.select", side_effect=silent_select)
    return clock


@pytest.fixture
def node(mocker, tmp_path):
    """Return a node that runs on Hoodi, outside the container and without a VPN."""
    mocker.patch("staker.node.DOCKER", False)
    mocker.patch("staker.node.DEV", True)
    mocker.patch("staker.node.VPN", False)
    mocker.patch("staker.node.Booster.get_relays", return_value=[])
    env = MockEnvironment(logs_path=str(tmp_path / "logs.txt"))
    return Node(env=env, snapshot=NoOpSnapshotManager())


class TestNodeInit:
    """Tests for Node initialization."""

    def test_creates_the_logs_folder(self, tmp_path):
        """A home folder without ~/ethereum is enough for a start."""
        env = MockEnvironment(logs_path=str(tmp_path / "ethereum" / "logs.txt"))

        node = Node(env=env, snapshot=NoOpSnapshotManager())

        assert os.path.exists(node.logs_file)

    def test_the_folders_are_in_the_home_folder_without_a_container(self, node, home):
        for folder in (node.geth_data_dir, node.prysm_data_dir, node.prysm_wallet_dir):
            assert folder.startswith(f"{home}/")

    @pytest.mark.parametrize(
        ("dev", "geth"), [(False, "/mnt/ebs/.ethereum"), (True, "/mnt/ebs/.ethereum/hoodi")]
    )
    def test_the_container_uses_the_folders_on_the_mounted_disk(self, mocker, tmp_path, dev, geth):
        """In any other folder the chain and the wallet would be empty."""
        mocker.patch("staker.node.DOCKER", True)
        mocker.patch("staker.node.DEV", dev)
        mocker.patch("staker.node.platform", "linux")
        env = MockEnvironment(logs_path=str(tmp_path / "logs.txt"), data_prefix="/mnt/ebs")

        node = Node(env=env, snapshot=NoOpSnapshotManager())

        assert node.geth_data_dir == geth
        assert node.ipc_path == f"{geth}/geth.ipc"
        assert node.prysm_data_dir == "/mnt/ebs/.eth2"
        assert node.prysm_wallet_dir == "/mnt/ebs/.eth2validators/prysm-wallet-v2"

    @pytest.fixture
    def mock_deps(self, mocker, tmp_path):
        """Set up mocked dependencies."""
        mocker.patch("staker.node.DOCKER", False)
        mocker.patch("staker.node.DEV", True)
        logs_file = tmp_path / "logs.txt"
        return MockEnvironment(logs_path=str(logs_file))

    def test_initializes_with_environment(self, mock_deps):
        node = Node(env=mock_deps, snapshot=NoOpSnapshotManager())
        assert node.env == mock_deps

    def test_initializes_with_snapshot_manager(self, mock_deps):
        snapshot = NoOpSnapshotManager()
        node = Node(env=mock_deps, snapshot=snapshot)
        assert node.snapshot == snapshot

    def test_creates_logs_file(self, mock_deps):
        node = Node(env=mock_deps, snapshot=NoOpSnapshotManager())
        assert os.path.exists(node.logs_file)

    def test_sets_correct_data_dirs(self, mock_deps, mocker):
        mocker.patch("staker.node.platform", "linux")
        node = Node(env=mock_deps, snapshot=NoOpSnapshotManager())
        assert ".ethereum" in node.geth_data_dir
        assert ".eth2" in node.prysm_data_dir


class TestNodeProcesses:
    """Tests for Node process management."""

    def test_a_client_gets_no_credentials_from_the_environment(self, node, monkeypatch):
        """They are the VPN's, the ping's, and in AWS the address of the task role's keys."""
        monkeypatch.setenv("PING_URL", "https://ping.example/secret")
        monkeypatch.setenv("VPN_USER", "user")
        monkeypatch.setenv("VPN_PASS", "pass")
        monkeypatch.setenv("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "/v2/credentials/id")

        process = node._run_cmd([sys.executable, "-c", "import os; print(*os.environ)"])
        names = process.communicate()[0].decode().split()

        assert "PATH" in names
        assert not [name for name in names if name.startswith(("VPN_", "PING_", "AWS_"))]

    def test_a_token_in_the_address_of_a_builder_is_not_printed(self, node, capsys):
        builders = "--builder-urls=https://user:pass@a.example, https://b.example#0x1234"

        assert node._run_cmd(["true", builders, "--hoodi"]).wait() == 0

        assert capsys.readouterr().out == "Running cmd: true --builder-urls=*** --hoodi\n"

    def test_run_cmd_starts_process(self, node, mocker):
        mock_popen = MagicMock()
        mocker.patch("staker.node.subprocess.Popen", return_value=mock_popen)

        result = node._run_cmd(["echo", "test"])

        assert result == mock_popen


class TestNodeLogging:
    """Tests for Node logging functionality."""

    def test_print_line_writes_to_file(self, node):
        node._print_line("PREFIX", b"test message\n")

        with open(node.logs_file) as f:
            content = f.read()
        assert "PREFIX test message" in content

    def test_print_line_goes_on_when_the_file_cannot_be_written(self, node, mocker, capsys):
        """A full disk must not end the node, whose clients would be killed with it."""
        full = OSError(errno.ENOSPC, "No space left on device")
        mocker.patch("staker.node.open", side_effect=full, create=True)

        assert node._print_line("PREFIX", b"test\n") == "PREFIX test"

        out = capsys.readouterr().out
        assert "PREFIX test\n" in out
        assert "No space left on device" in " ".join(out.split())

    def test_print_line_keeps_the_file_and_one_older_one(self, node, mocker):
        """The file is on the disk that the chain needs, so it can't grow for good."""
        mocker.patch("staker.node.MAX_LOG_BYTES", 20)

        for i in range(5):
            node._print_line("PREFIX", f"line {i}".encode())  # 14 bytes in the file

        folder = os.path.dirname(node.logs_file)
        assert sorted(os.listdir(folder)) == ["logs.txt", "logs.txt.1"]
        with open(f"{node.logs_file}.1") as old, open(node.logs_file) as new:
            assert old.read() == "PREFIX line 2\nPREFIX line 3\n"
            assert new.read() == "PREFIX line 4\n"

    def test_print_line_returns_formatted_log(self, node):
        result = node._print_line("PREFIX", b"test\n")
        assert result == "PREFIX test"

    def test_print_line_returns_none_for_empty(self, node):
        result = node._print_line("PREFIX", b"   \n")
        assert result is None

    def test_print_line_replaces_invalid_utf8(self, node):
        result = node._print_line("PREFIX", b"caf\xe9 latin-1\n")
        assert result == "PREFIX caf\ufffd latin-1"

    @pytest.mark.parametrize("colored", [True, False])
    def test_print_line_shows_brackets_as_they_are(self, node, capsys, colored):
        """Rich would drop [eth/68] as a style, and raise an error for a name with [/."""
        node.env._colored = colored
        line = "INFO [eth/68] [/eth2/ping/1/ssz] :100:"

        assert node._print_line("PREFIX", line.encode()) == f"PREFIX {line}"
        assert capsys.readouterr().out == f"PREFIX {line}\n"


class TestNodeProcessState:
    """Tests for Node process state checking."""

    def test_all_processes_are_dead_true(self, node):
        mock_proc1 = MagicMock()
        mock_proc1.poll.return_value = 0  # Dead
        mock_proc2 = MagicMock()
        mock_proc2.poll.return_value = 1  # Dead

        processes = [{"process": mock_proc1}, {"process": mock_proc2}]
        assert node._all_processes_are_dead(processes) is True

    def test_all_processes_are_dead_false(self, node):
        mock_proc1 = MagicMock()
        mock_proc1.poll.return_value = None  # Running
        mock_proc2 = MagicMock()
        mock_proc2.poll.return_value = 0  # Dead

        processes = [{"process": mock_proc1}, {"process": mock_proc2}]
        assert node._all_processes_are_dead(processes) is False

    @pytest.mark.parametrize("exit_code", [0, -9])
    def test_a_client_that_ended_is_named_with_its_exit_code(self, node, capsys, exit_code):
        """The restart of all four follows, and the log doesn't show which one caused it."""
        for prefix, code in (("<<< EXECUTION >>>", None), ("[[[ CONSENSUS ]]]", exit_code)):
            process = MagicMock(returncode=code)
            process.poll.return_value = code
            node._add_process(process, prefix)

        assert node._any_process_is_dead(node.processes) is True

        assert capsys.readouterr().out == f"[[[ CONSENSUS ]]] ended with code {exit_code}\n"

    def test_any_process_is_dead_false(self, node):
        mock_proc1 = MagicMock()
        mock_proc1.poll.return_value = None  # Running
        mock_proc2 = MagicMock()
        mock_proc2.poll.return_value = None  # Running

        processes = [{"process": mock_proc1}, {"process": mock_proc2}]
        assert node._any_process_is_dead(processes) is False


class TestNodeErrorHandling:
    """Tests for Node error detection."""

    def test_finds_a_backfill_failure(self, node):
        logs = ["Normal log", "ERROR Beacon backfilling failed", "Another log"]

        assert node._backfilling_failed(logs) is True

    def test_ignores_normal_logs(self, node):
        assert node._backfilling_failed(["Normal log", "Everything OK", None]) is False


class TestNodeValidatorRestart:
    """Tests for a validator whose start failed, and for the halt."""

    FAILURE = (
        '(( _VALIDATION )) level=error msg="Could not create validator runner" '
        'error="could not determine if beacon node synced"'
    )
    # As Prysm writes it: it colors its log in a pipe as well
    DOPPELGANGER = (
        "(( _VALIDATION )) \x1b[90m[2026-12-22 17:00:00.00]\x1b[0m \x1b[31mERROR\x1b[0m"
        "\x1b[36m client:\x1b[0m Could not create validator runner \x1b[31merror\x1b[0m="
        "could not succeed with doppelganger check: Duplicate instances exists in the network "
        "for validator keys: [0x8000]"
    )
    # What the same check says without an answer, as when a stop ends it
    UNFINISHED_CHECK = (
        '(( _VALIDATION )) level=error msg="Could not create validator runner" '
        'error="could not succeed with doppelganger check: doppelganger check request to beacon '
        'node failed: rpc error: code = Canceled desc = context canceled"'
    )
    RELOADED_DOPPELGANGER = (
        '(( _VALIDATION )) level=error msg="Doppelganger detected for reloaded key; '
        'key remains excluded from duties" pubkey=0x8000'
    )

    @staticmethod
    def _running(node):
        """Give the node four running processes and their streams."""
        prefixes = [
            "<<< EXECUTION >>>",
            "[[[ CONSENSUS ]]]",
            "(( _VALIDATION ))",
            "+++ MEV_BOOST +++",
        ]
        node.processes = []
        for pid, prefix in enumerate(prefixes, start=1):
            process = MagicMock(pid=pid)
            process.poll.return_value = None
            node.processes.append({"process": process, "prefix": prefix})
        node.streams = [MagicMock(prefix=prefix, closed=True) for prefix in prefixes]

    def test_the_wait_is_four_epochs(self):
        """After a shorter one, the new validator's check can find the old one's votes."""
        assert VALIDATOR_RESTART_WAIT >= 4 * 32 * 12

    def test_restarts_only_after_the_wait(self, node, mocker, clock):
        restart = mocker.patch.object(node, "_restart_validator")

        assert node._restart_stuck_validator([self.FAILURE]) is False
        clock.now += VALIDATOR_RESTART_WAIT - 1
        assert node._restart_stuck_validator([None]) is False
        restart.assert_not_called()

        clock.now += 1
        assert node._restart_stuck_validator([None]) is True
        restart.assert_called_once_with()

    def test_keeps_the_first_failure_time(self, node, mocker, clock):
        restart = mocker.patch.object(node, "_restart_validator")

        node._restart_stuck_validator([self.FAILURE])
        clock.now += VALIDATOR_RESTART_WAIT

        assert node._restart_stuck_validator([self.FAILURE]) is True
        restart.assert_called_once_with()

    def test_ignores_the_message_from_other_processes(self, node, clock):
        logs = ['[[[ CONSENSUS ]]] msg="Could not create validator runner"', None]

        assert node._restart_stuck_validator(logs) is False
        assert node.runner_failed_at is None

    def test_restart_replaces_only_the_validator(self, node, mocker, clock):
        self._running(node)
        processes, streams = list(node.processes), list(node.streams)
        old = processes.pop(2)["process"]
        streams.pop(2)
        old.poll.return_value = 0
        new = MagicMock(pid=5, stdout=ended_output(b"new validator\n"))
        mocker.patch.object(node, "_validation", return_value=new)
        node.runner_failed_at = 0.0

        node._restart_validator()

        old.send_signal.assert_called_once_with(signal.SIGINT)
        assert node.processes == [*processes, {"process": new, "prefix": "(( _VALIDATION ))"}]
        *others, output = node.streams
        assert others == streams
        assert output.prefix == "(( _VALIDATION ))"
        assert list(output.read_lines()) == [b"new validator"]
        assert node.runner_failed_at is None

    def test_restart_kills_a_validator_that_outlasts_kill_time(self, node, mocker, clock):
        self._running(node)
        old = node.processes[2]["process"]

        def end(sig):
            if sig == signal.SIGKILL:
                old.poll.return_value = -9

        old.send_signal.side_effect = end
        mocker.patch.object(node, "_validation", return_value=MagicMock())

        node._restart_validator()

        assert old.send_signal.call_args_list == [call(signal.SIGINT), call(signal.SIGKILL)]
        assert clock.now == 1000.0 + KILL_TIME

    @pytest.mark.parametrize("halted", [False, True])
    def test_a_validator_that_outlasts_sigkill_gets_no_successor(
        self, node, mocker, clock, capsys, halted
    ):
        """The node doesn't hang on its output, and says what is true for a halted one too."""
        self._running(node)
        node.validator_halted = halted
        processes = list(node.processes)
        start = mocker.patch.object(node, "_validation", return_value=MagicMock())

        node._restart_validator()

        start.assert_not_called()
        assert node.processes == processes
        assert node.runner_failed_at == clock.now == 1000.0 + 2 * KILL_TIME
        assert "running after SIGKILL, so no new one starts" in capsys.readouterr().out

    def test_restart_goes_on_when_the_validator_already_exited(self, node, mocker, clock):
        self._running(node)
        ended = subprocess.Popen([sys.executable, "-c", ""], stdout=subprocess.PIPE)
        ended.wait()
        node.processes[2]["process"] = ended
        mock_kill = mocker.patch("os.kill")
        new = MagicMock()
        mocker.patch.object(node, "_validation", return_value=new)

        node._restart_validator()

        mock_kill.assert_not_called()
        assert node.processes[-1]["process"] is new

    def test_start_clears_a_recorded_failure(self, node, mocker):
        for name in ("_execution", "_consensus", "_validation", "_mev"):
            mocker.patch.object(node, name, return_value=MagicMock())
        node.runner_failed_at = 1000.0

        node._start()

        assert node.runner_failed_at is None

    def test_run_restarts_the_validator_without_restarting_the_node(self, node, mocker, clock):
        mocker.patch.object(node.snapshot, "backup")
        mocker.patch.object(node.booster, "get_relays", return_value=[])
        mocker.patch.object(node.snapshot, "is_older_than", return_value=False)
        start = mocker.patch.object(node, "_start")
        mocker.patch(
            "staker.node.select.select",
            side_effect=[([], [], []), ([], [], []), KeyboardInterrupt],
        )
        batches = [[self.FAILURE], [None]]

        def stream_logs(_rstreams):
            if len(batches) == 1:
                clock.now += VALIDATOR_RESTART_WAIT
            return batches.pop(0)

        mocker.patch.object(node, "_stream_logs", side_effect=stream_logs)
        mocker.patch.object(node, "_any_process_is_dead", return_value=False)
        restart = mocker.patch.object(node, "_restart_validator")
        handle = mocker.patch.object(node, "_handle_gracefully")

        with pytest.raises(KeyboardInterrupt):
            node.run()

        restart.assert_called_once_with()
        start.assert_called_once()
        handle.assert_not_called()

    @pytest.fixture
    def clients(self, node, mocker):
        """Patch the four clients to start as live, silent processes."""

        def alive():
            process = MagicMock()
            process.poll.return_value = None
            return process

        return SimpleNamespace(
            **{
                name: mocker.patch.object(node, f"_{name}", side_effect=alive)
                for name in ("execution", "consensus", "validation", "mev")
            }
        )

    def _run(self, node, mocker, batches):
        """Run the loop over batches of log lines, each made when it is read."""
        mocker.patch.object(node.snapshot, "backup")
        mocker.patch.object(node.booster, "get_relays", return_value=[])
        mocker.patch.object(node, "_start")
        mocker.patch("staker.node.select.select", return_value=([], [], []))
        mocker.patch.object(node, "_stream_logs", side_effect=chain(batches, [KeyboardInterrupt]))
        with pytest.raises(KeyboardInterrupt):
            node.run()

    @pytest.mark.parametrize("log", [DOPPELGANGER, RELOADED_DOPPELGANGER])
    def test_run_stops_a_validator_that_finds_a_doppelganger_for_good(
        self, node, mocker, clock, clients, log
    ):
        """Four epochs of quiet from the other validator don't start this one again."""
        self._running(node)
        others = [node.processes[i] for i in (0, 1, 3)]
        validator = node.processes[2]["process"]
        validator.send_signal.side_effect = lambda _: setattr(validator.poll, "return_value", 0)

        def batches():
            yield [log]
            for _ in range(3):
                clock.now += VALIDATOR_RESTART_WAIT
                yield [None]

        self._run(node, mocker, batches())

        clients.validation.assert_not_called()
        validator.send_signal.assert_called_once_with(signal.SIGINT)
        assert node.processes == others
        assert [stream.prefix for stream in node.streams] == [meta["prefix"] for meta in others]

    def test_run_stops_the_validator_once_a_person_makes_the_halt_file(
        self, node, mocker, clock, clients, capsys
    ):
        """The file must not wait for the next restart, while the validator goes on signing."""
        self._running(node)
        others = [node.processes[i] for i in (0, 1, 3)]
        validator = node.processes[2]["process"]
        validator.send_signal.side_effect = lambda _: setattr(validator.poll, "return_value", 0)

        def batches():
            yield [None]
            validator.send_signal.assert_not_called()
            os.makedirs(os.path.dirname(node.halt_file))
            open(node.halt_file, "w").close()
            for _ in range(3):
                yield [None]

        self._run(node, mocker, batches())

        clients.validation.assert_not_called()
        validator.send_signal.assert_called_once_with(signal.SIGINT)
        assert node.processes == others
        assert capsys.readouterr().out.count("VALIDATOR HALTED") == 1

    def test_start_leaves_a_halted_validator_out(self, node, mocker, clients, home):
        """The halt file keeps the validator off in a new process of the node as well."""
        os.makedirs(node.prysm_wallet_dir)
        node._halt_on_doppelganger([self.DOPPELGANGER])
        with open(node.halt_file) as file:
            assert file.read() == f"{self.DOPPELGANGER}\n"
        again = Node(env=node.env, snapshot=NoOpSnapshotManager())
        for name in vars(clients):
            mocker.patch.object(again, f"_{name}", getattr(clients, name))

        again._start()

        clients.validation.assert_not_called()
        assert [meta["prefix"] for meta in again.processes] == [
            "<<< EXECUTION >>>",
            "[[[ CONSENSUS ]]]",
            "+++ MEV_BOOST +++",
        ]
        assert len(again.streams) == 3

        os.remove(node.halt_file)
        cleared = Node(env=node.env, snapshot=NoOpSnapshotManager())
        for name in vars(clients):
            mocker.patch.object(cleared, f"_{name}", getattr(clients, name))
        cleared._start()

        clients.validation.assert_called_once_with()

    def test_a_halt_holds_until_its_file_can_be_written(self, node, clients, capsys):
        """The folder is missing at first, as if the disk were full."""
        assert node._halt_on_doppelganger([None, self.DOPPELGANGER]) is True
        node._start()

        clients.validation.assert_not_called()
        assert capsys.readouterr().out.count("Could not write") == 2

        # The run loop does this once an epoch
        os.makedirs(os.path.dirname(node.halt_file))
        node._show_halt()

        with open(node.halt_file) as file:
            assert file.read() == f"{self.DOPPELGANGER}\n"

        # A person ends the halt before the node restarts
        os.remove(node.halt_file)
        node._show_halt()

        assert not os.path.exists(node.halt_file)

    def test_halt_follows_the_wallet(self, node, clients):
        wallet = Path(node.prysm_wallet_dir)
        wallet.mkdir(parents=True)
        (wallet.parent / "HALTED").touch()

        node._start()

        clients.validation.assert_not_called()

    def test_a_halt_file_made_by_hand_keeps_a_restart_from_starting_the_validator(
        self, node, mocker, clock, clients
    ):
        self._running(node)
        validator = node.processes[2]["process"]
        halt = Path(node.halt_file)
        halt.parent.mkdir(parents=True)

        def finish(_signal):
            halt.touch()
            validator.poll.return_value = 0

        validator.send_signal.side_effect = finish

        node._restart_validator()

        clients.validation.assert_not_called()
        assert len(node.processes) == len(node.streams) == 3

    @pytest.mark.parametrize(("log", "halted"), [(DOPPELGANGER, True), (UNFINISHED_CHECK, False)])
    def test_only_a_duplicate_in_the_last_lines_halts_a_stopped_validator(
        self, node, mocker, log, halted
    ):
        """A stop reads them as well, and it can end a check before its answer."""
        self._running(node)
        node.processes[2]["process"].poll.return_value = 0
        line = log.removeprefix("(( _VALIDATION )) ").encode()
        node.streams[2] = PrefixedStream(ended_output(line), "(( _VALIDATION ))")
        start = mocker.patch.object(node, "_validation", return_value=MagicMock())

        node._restart_validator()

        assert node.validator_halted is halted
        assert start.called is not halted
        assert len(node.processes) == len(node.streams) == (3 if halted else 4)

    def test_a_line_in_two_parts_halts_the_validator(self, node):
        """The halt depends on one line, and a stop can begin in the middle of it."""
        line = self.DOPPELGANGER.removeprefix("(( _VALIDATION )) ").encode()
        cut = line.index(b"ganger check")
        code = f"""
import os, time
os.write(1, {line[:cut]})
time.sleep(0.3)
os.write(1, {line[cut:]})
"""
        node._add_process(node._run_cmd([sys.executable, "-c", code]), "(( _VALIDATION ))")

        assert node._stream_logs(node._ready_streams(node.streams, timeout=10)) == []
        assert node._wait_for_exit(node.processes, node.streams) is True

        assert node.validator_halted is True

    @pytest.mark.parametrize(
        "log",
        [
            FAILURE,
            UNFINISHED_CHECK,
            UNFINISHED_CHECK.replace(
                "Canceled desc = context canceled",
                "Unavailable desc = Syncing to latest head, not ready to respond",
            ),
            DOPPELGANGER.replace("(( _VALIDATION ))", "[[[ CONSENSUS ]]]"),
            RELOADED_DOPPELGANGER.replace("(( _VALIDATION ))", "[[[ CONSENSUS ]]]"),
            '(( _VALIDATION )) level=warning msg="Could not wait for checking doppelganger"',
            '(( _VALIDATION )) level=info msg="Running doppelganger check" keyCount=1',
            '(( _VALIDATION )) level=info msg="Reloaded keys held out of duties pending '
            'doppelganger check" keyCount=1',
            '(( _VALIDATION )) level=warning msg="Doppelganger check for reloaded keys failed; '
            'keys stay out of duties until it succeeds" error="no connection"',
            None,
        ],
    )
    def test_nothing_else_halts_the_validator(self, node, log):
        assert node._halt_on_doppelganger([log]) is False
        assert node.validator_halted is False

    def test_run_repeats_the_halt_once_an_epoch(self, node, mocker, clock):
        mock_print = mocker.patch("staker.node.print")
        node.validator_halted = True
        node.halt_shown_at = clock.now

        def quiet():
            for seconds in (383, 1, 383, 1):
                clock.now += seconds
                yield [None]

        self._run(node, mocker, quiet())

        assert mock_print.call_count == 2
        assert all(node.halt_file in args[0] for args, _ in mock_print.call_args_list)

    @pytest.mark.parametrize(
        ("due", "after"), [("_restart_validator", VALIDATOR_RESTART_WAIT), ("_show_halt", EPOCH)]
    )
    def test_run_keeps_its_times_while_every_client_is_silent(
        self, node, mocker, clock, due, after
    ):
        self._running(node)
        node.runner_failed_at = node.halt_shown_at = clock.now
        node.validator_halted = due == "_show_halt"
        mocker.patch.object(node.booster, "get_relays", return_value=[])
        mocker.patch.object(node, "_start")
        mocker.patch.object(node, due, side_effect=KeyboardInterrupt)

        with pytest.raises(KeyboardInterrupt):
            node.run()

        assert clock.now == 1000.0 + after


class TestNodePing:
    """Tests for the pings that tell a service outside that the node is well."""

    ADDRESS = "https://ping.example/secret"
    # What the validator writes at the end of an epoch, if the chain has counted an attestation
    COUNTED = (
        "(( _VALIDATION )) [2026-12-24 12:00:23]  INFO client: Previous epoch aggregated voting "
        "summary attestationInclusionPct=100% averageInactivityScore=0 epoch=412345"
    )

    @pytest.fixture(autouse=True)
    def address(self, mocker):
        mocker.patch("staker.node.PING_URL", self.ADDRESS)

    @pytest.fixture
    def pings(self, mocker, clock):
        """Return the times at which a ping starts."""
        times = []

        def thread(target, args, daemon):
            assert (target, args, daemon) == (ping, (self.ADDRESS,), True)
            return MagicMock(start=lambda: times.append(clock.now))

        mocker.patch("staker.node.Thread", side_effect=thread)
        return times

    def _run(self, node, mocker, clock, seconds, uptime=10_000, lines=()):
        """Run the node for a time, with clients that end after their uptime.

        They write only the lines, each given with the seconds after which it comes.
        """
        end = clock.now + seconds
        lines = [(clock.now + after, line) for after, line in lines]

        def start():
            ends_at = clock.now + uptime
            process = MagicMock(returncode=1)
            process.poll.side_effect = lambda: None if clock.now < ends_at else 1
            node.processes = [{"process": process, "prefix": "(( _VALIDATION ))"}]
            node.streams = [MagicMock(prefix="(( _VALIDATION ))", closed=True)]

        def stream_logs(_streams):
            if clock.now >= end:
                raise KeyboardInterrupt
            ready = [line for at, line in lines if at <= clock.now]
            del lines[: len(ready)]
            return ready

        mocker.patch.object(node.booster, "get_relays", return_value=[])
        mocker.patch.object(node, "_start", side_effect=start)
        mocker.patch.object(node, "_stream_logs", side_effect=stream_logs)
        with pytest.raises(KeyboardInterrupt):
            node.run()

    def test_pings_at_each_interval_while_the_clients_run(self, node, mocker, clock, pings):
        started_at = clock.now

        self._run(node, mocker, clock, 3 * PING_INTERVAL + 10)

        assert pings == [started_at + n * PING_INTERVAL for n in (1, 2, 3)]

    def test_clients_that_keep_ending_send_no_ping(self, node, mocker, clock, pings):
        """A ping at each start would hide it."""
        self._run(node, mocker, clock, 5 * PING_INTERVAL, uptime=PING_INTERVAL - 1)

        assert node._start.call_count > 4
        assert pings == []

    @pytest.mark.parametrize("cause", ["halt file", "unsaved halt", "failed start"])
    def test_a_validator_that_is_off_or_idle_stops_the_pings(
        self, node, mocker, clock, pings, cause
    ):
        if cause == "halt file":
            os.makedirs(os.path.dirname(node.halt_file))
            open(node.halt_file, "w").close()
        node.validator_halted = cause == "unsaved halt"
        node.runner_failed_at = clock.now if cause == "failed start" else None

        self._run(node, mocker, clock, 3 * PING_INTERVAL)

        assert pings == []

    def test_pings_stop_when_the_attestations_do(self, node, mocker, clock, pings, capsys):
        """A validator can run, and the node be in sync, while the chain gets no attestation."""
        started_at = clock.now
        last = 2 * EPOCH

        self._run(
            node,
            mocker,
            clock,
            last + ATTESTATION_WAIT + 3 * PING_INTERVAL,
            lines=[(EPOCH, self.COUNTED), (last, self.COUNTED)],
        )

        assert pings
        assert pings[-1] <= started_at + last + ATTESTATION_WAIT < pings[-1] + PING_INTERVAL
        assert capsys.readouterr().out.count("No ping, since the chain has counted no") == 3

    def test_a_counted_attestation_brings_the_pings_back(self, node, mocker, clock, pings):
        started_at = clock.now
        back = 2 * ATTESTATION_WAIT

        self._run(
            node,
            mocker,
            clock,
            back + PING_INTERVAL,
            lines=[(EPOCH, self.COUNTED), (back, self.COUNTED)],
        )

        assert pings[-1] >= started_at + back
        assert max(later - at for at, later in pairwise(pings)) > PING_INTERVAL

    def test_clients_that_end_before_they_attest_stop_the_pings(self, node, mocker, clock, pings):
        """Each start gets a ping if the clients last for an interval, so pings hid it."""
        started_at = clock.now

        self._run(
            node,
            mocker,
            clock,
            2 * ATTESTATION_WAIT,
            uptime=PING_INTERVAL + 60,
            lines=[(EPOCH / 2, self.COUNTED)],
        )

        assert node._start.call_count > 10
        assert pings
        assert pings[-1] <= started_at + EPOCH / 2 + ATTESTATION_WAIT

    @pytest.mark.parametrize(
        "line",
        [
            pytest.param(None, id="silent"),
            pytest.param(COUNTED.replace("(( _VALIDATION ))", "[[[ CONSENSUS ]]]"), id="other"),
        ],
    )
    def test_a_validator_that_waits_for_its_activation_is_pinged(
        self, node, mocker, clock, pings, line
    ):
        self._run(
            node,
            mocker,
            clock,
            2 * ATTESTATION_WAIT + 10,
            lines=[(EPOCH, line)],
        )

        assert len(pings) == 2 * ATTESTATION_WAIT // PING_INTERVAL

    def test_without_an_address_nothing_is_sent(self, node, mocker, clock, pings):
        mocker.patch("staker.node.PING_URL", "")

        self._run(node, mocker, clock, 3 * PING_INTERVAL)

        assert pings == []

    def test_a_slow_ping_does_not_hold_up_the_run_loop(self, node, mocker, clock):
        answered, finished = Event(), Event()

        def slow_ping(address):
            assert address == self.ADDRESS
            answered.wait(10)
            finished.set()

        mocker.patch("staker.node.ping", side_effect=slow_ping)

        self._run(node, mocker, clock, PING_INTERVAL + 10)

        assert not finished.is_set()
        answered.set()
        assert finished.wait(10)

    def test_a_ping_that_cannot_start_leaves_the_node_running(self, node, mocker, clock, capsys):
        """An error in the run loop would end the node, and every client with it."""
        error = RuntimeError("can't start new thread")
        mocker.patch("staker.node.Thread", side_effect=error)

        self._run(node, mocker, clock, PING_INTERVAL + 10)

        assert str(error) in capsys.readouterr().out


class TestNodeGracefulShutdown:
    """Tests for graceful shutdown handling."""

    @pytest.mark.parametrize(
        ("ends_on", "sent"),
        [
            (signal.SIGINT, [signal.SIGINT]),
            (signal.SIGTERM, [signal.SIGINT, signal.SIGTERM]),
            (signal.SIGKILL, [signal.SIGINT, signal.SIGTERM, signal.SIGKILL]),
            (None, [signal.SIGINT, signal.SIGTERM, signal.SIGKILL]),
        ],
    )
    def test_each_signal_gets_kill_time_to_work(self, node, clock, ends_on, sent):
        """A stop also ends when a client outlives them all."""
        signals = []

        def client():
            process = MagicMock()
            process.poll.return_value = None

            def receive(sig):
                signals.append((sig, clock.now))
                if sig == ends_on:
                    process.poll.return_value = 0

            process.send_signal.side_effect = receive
            return process

        for _ in range(2):
            node._add_process(client(), "PREFIX")

        assert node._handle_gracefully() is (ends_on is not None)

        times = {sig: 1000.0 + i * KILL_TIME for i, sig in enumerate(sent)}
        assert signals == [(sig, times[sig]) for sig in sent for _ in range(2)]
        assert clock.now == times[sent[-1]] + (KILL_TIME if ends_on is None else 0)

    def test_a_stop_signals_only_the_clients_that_run(self, node, mocker, clock):
        """A process that has ended gives its ID back, and another one can get it."""
        ended = subprocess.Popen([sys.executable, "-c", ""], stdout=subprocess.PIPE)
        ended.wait()
        running = MagicMock()
        running.poll.return_value = None
        running.send_signal.side_effect = lambda _: setattr(running.poll, "return_value", 0)
        node._add_process(ended, "ENDED")
        node._add_process(running, "RUNNING")
        mock_kill = mocker.patch("os.kill")

        assert node._handle_gracefully() is True

        mock_kill.assert_not_called()
        running.send_signal.assert_called_once_with(signal.SIGINT)

    def test_a_client_can_write_more_than_a_pipe_holds_while_it_stops(self, node, mocker, capsys):
        """It waits for a reader once the pipe is full, so it ends only if somebody reads."""
        mocker.patch("staker.node.KILL_TIME", 3)
        # The signal can arrive inside the first write. A print() there can't start another.
        code = """
import os, signal, sys, time

def stop(*_):
    for i in range(200):
        os.write(1, f"last line {i} {'x' * 1000}\\n".encode())
    sys.exit(0)

signal.signal(signal.SIGINT, stop)
os.write(1, b"ready\\n")
time.sleep(60)
"""
        process = node._run_cmd([sys.executable, "-c", code])
        node._add_process(process, "PREFIX")
        assert process.stdout.readline() == b"ready\n"

        assert node._handle_gracefully() is True

        assert process.wait() == 0
        assert capsys.readouterr().out.count("PREFIX last line") == 200

    def test_the_wait_leaves_a_closed_pipe_alone(self, node, mocker):
        """select() reports the end of a pipe at once, every time."""
        code = "import os, time; os.close(1); os.close(2); time.sleep(0.5)"
        process = node._run_cmd([sys.executable, "-c", code])
        node._add_process(process, "PREFIX")
        spy = mocker.spy(select, "select")

        assert node._wait_for_exit(node.processes, node.streams) is True
        assert spy.call_count < 5

    def test_a_pipe_that_outlives_its_process_holds_nothing_up(self, node, capsys):
        """A client's child keeps the pipe open for as long as it runs."""
        process = node._run_cmd(["sh", "-c", "echo last line; sleep 5 &"])
        node._add_process(process, "PREFIX")
        process.wait()
        start = monotonic()

        assert node._handle_gracefully() is True

        assert monotonic() - start < 4
        assert "PREFIX last line" in capsys.readouterr().out

    def test_stop_publishes_the_snapshot_after_the_clients_exit(self, node, mocker, clock):
        node.terminating = False  # run() has found the volume current
        client = MagicMock()
        client.poll.return_value = None
        client.send_signal.side_effect = lambda _: setattr(client.poll, "return_value", 0)
        node._add_process(client, "VALIDATOR")
        snap = node.snapshot
        mocker.patch.object(snap, "instance_is_draining", return_value=True)
        calls = []

        def create():
            assert client.poll() == 0
            calls.append("create")

        mocker.patch.object(snap, "force_create", side_effect=create)
        mocker.patch.object(snap, "update", side_effect=lambda: calls.append("publish"))

        node.stop()

        assert calls == ["create", "publish"]

    def test_stop_skips_the_snapshot_of_a_stale_instance(self, node, mocker):
        node.terminating = True
        mocker.patch.object(node, "_handle_gracefully")
        mocker.patch.object(node.snapshot, "instance_is_draining", return_value=True)
        force_create = mocker.patch.object(node.snapshot, "force_create")

        node.stop()

        force_create.assert_not_called()

    def test_stop_skips_snapshot_if_not_draining(self, node, mocker):
        """Test draining logic skip."""
        mocker.patch.object(node, "_handle_gracefully")
        mocker.patch.object(node.snapshot, "instance_is_draining", return_value=False)
        mocker.patch.object(node.snapshot, "force_create")

        node.stop()

        node.snapshot.force_create.assert_not_called()

    def test_stop_calls_handle_gracefully(self, node, mocker):
        """Verify stop calls handle_gracefully."""
        mock_handle = mocker.patch.object(node, "_handle_gracefully")
        mocker.patch("staker.node.exit")

        node.stop()

        mock_handle.assert_called_once()


class TestNodeRun:
    """Tests for the main run loop."""

    @pytest.mark.parametrize(("uptime", "pause"), [(0, RESTART_WAIT), (RESTART_WAIT, 0)])
    def test_a_client_that_ends_restarts_all(self, node, mocker, clock, uptime, pause):
        """After a short run the restart waits, so a client that can't start loops slowly."""
        events = []

        def start():
            events.append(("start", clock.now))
            if len(events) > 2:
                raise KeyboardInterrupt

        def read(_rstreams):
            clock.now += uptime
            return []

        def stop():
            clock.now += 5
            events.append(("stop", clock.now))
            return True

        mocker.patch.object(node.booster, "get_relays", return_value=[])
        mocker.patch.object(node, "_start", side_effect=start)
        mocker.patch("staker.node.select.select", return_value=([], [], []))
        mocker.patch.object(node, "_stream_logs", side_effect=read)
        mocker.patch.object(node, "_any_process_is_dead", return_value=True)
        mocker.patch.object(node, "_handle_gracefully", side_effect=stop)

        with pytest.raises(KeyboardInterrupt):
            node.run()

        stopped = 1000.0 + uptime + 5
        assert events == [("start", 1000.0), ("stop", stopped), ("start", stopped + pause)]

    def test_no_client_starts_beside_one_that_outlives_sigkill(self, node, mocker, clock):
        """On a stuck disk the old validator and a new one could sign the same duties."""
        ends_at = 1000.0 + 10 * KILL_TIME
        starts = []

        def start():
            starts.append(clock.now)
            if len(starts) > 1:
                raise KeyboardInterrupt
            node._add_process(MagicMock(), "ENDED")
            stuck = MagicMock()
            stuck.poll.side_effect = lambda: -9 if clock.now >= ends_at else None
            node._add_process(stuck, "STUCK")

        mocker.patch.object(node.booster, "get_relays", return_value=[])
        mocker.patch.object(node, "_start", side_effect=start)

        with pytest.raises(KeyboardInterrupt):
            node.run()

        assert starts == [1000.0, ends_at + RESTART_WAIT]

    def test_a_closed_pipe_does_not_keep_the_loop_busy(self, node, mocker):
        """select() reports the end of a pipe at once, every time."""
        code = "import os, time; os.close(1); os.close(2); time.sleep(0.5)"
        node._add_process(node._run_cmd([sys.executable, "-c", code]), "PREFIX")
        mocker.patch.object(node.booster, "get_relays", return_value=[])
        mocker.patch.object(node, "_start")
        mocker.patch.object(node, "_handle_gracefully", side_effect=KeyboardInterrupt)
        spy = mocker.spy(select, "select")

        with pytest.raises(KeyboardInterrupt):
            node.run()

        assert spy.call_count < 5

    def test_run_checks_snapshot_update(self, node, mocker):
        """Test run checks snapshot update on start."""
        mock_update = mocker.patch.object(node.snapshot, "update", return_value=False)
        mocker.patch.object(node.snapshot, "backup", side_effect=KeyboardInterrupt)

        with pytest.raises(KeyboardInterrupt):
            node.run()

        mock_update.assert_called_once()

    def test_a_stale_instance_terminates_and_starts_no_client(self, node, mocker):
        mocker.patch.object(node.snapshot, "update", return_value=True)
        terminate = mocker.patch.object(node.snapshot, "terminate")
        # Stands for the shutdown's SIGTERM, which ends the wait
        mocker.patch("staker.node.sleep", side_effect=KeyboardInterrupt)
        start = mocker.patch.object(node, "_start", side_effect=KeyboardInterrupt)

        with pytest.raises(KeyboardInterrupt):
            node.run()

        terminate.assert_called_once()
        start.assert_not_called()

    @pytest.mark.parametrize("cause", ["snapshot", "backfill"])
    def test_a_restart_that_the_node_needs_waits_for_no_client(self, node, mocker, clock, cause):
        """A client that ignores the interrupt gets the next signal after KILL_TIME."""
        signals = []

        def receive(sig):
            signals.append((sig, clock.now))
            if sig == signal.SIGTERM:
                client.poll.return_value = 0

        client = MagicMock()
        client.poll.return_value = None
        client.send_signal.side_effect = receive
        node._add_process(client, "<<< EXECUTION >>>")
        node.runner_failed_at = clock.now - VALIDATOR_RESTART_WAIT
        logs = ["<<< EXECUTION >>> Beacon backfilling failed"] if cause == "backfill" else []
        mocker.patch.object(node.booster, "get_relays", return_value=[])
        mocker.patch.object(node.snapshot, "is_older_than", return_value=cause == "snapshot")
        mocker.patch.object(node, "_start", side_effect=[None, KeyboardInterrupt])
        mocker.patch.object(node, "_stream_logs", side_effect=chain([logs], repeat([])))
        restart = mocker.patch.object(node, "_restart_validator")

        with pytest.raises(KeyboardInterrupt):
            node.run()

        assert signals == [(signal.SIGINT, 1001.0), (signal.SIGTERM, 1001.0 + KILL_TIME)]
        restart.assert_not_called()

    def test_run_starts_processes(self, node, mocker):
        """Test run starts all processes."""
        mocker.patch.object(node.snapshot, "backup")
        mocker.patch.object(node.booster, "get_relays", return_value=[])
        mock_start = mocker.patch.object(node, "_start", return_value=([], []))
        mocker.patch("staker.node.select.select", side_effect=KeyboardInterrupt)
        mocker.patch.object(node, "_handle_gracefully")

        with pytest.raises(KeyboardInterrupt):
            node.run()

        mock_start.assert_called()


class TestNodeVPNWait:
    """Tests for VPN connection logic."""

    HOST = "192.0.2.1"
    VPN = "198.51.100.1"

    @pytest.mark.parametrize(
        ("answers", "vpns"),
        [
            pytest.param([HOST, VPN], 1, id="connects"),
            pytest.param([HOST, HOST, VPN], 2, id="never connects"),
            pytest.param([HOST, requests.exceptions.Timeout(), VPN], 2, id="passes nothing on"),
            pytest.param([HOST, "<h1>Bad Gateway</h1>", VPN], 2, id="address unknown"),
        ],
    )
    def test_waits_for_a_new_address(self, node, mocker, clock, tmp_path, answers, vpns):
        """The next VPN gets its turn after VPN_TIMEOUT, whatever the last one does."""
        started, creds = [], []

        def start():
            started.append(MagicMock())
            creds.append(tmp_path / f"creds {len(started)}")
            creds[-1].write_text("user\npass")
            return started[-1], str(creds[-1])

        def get(_url, timeout):
            """Answer with the address that the newest VPN gives, or the host's before it."""
            answer = answers[len(started)]
            clock.now += timeout
            assert clock.now < 1200, "the wait has no end"
            if isinstance(answer, Exception):
                raise answer
            return MagicMock(text=answer)

        mocker.patch.object(node, "_vpn", side_effect=start)
        mocker.patch("staker.utils.requests.get", side_effect=get)
        mocker.patch("staker.utils.sleep")

        node._wait_for_vpn()

        assert len(started) == vpns
        assert [meta["process"] for meta in node.processes] == [started[-1]]
        assert len(node.streams) == 1
        assert [vpn.kill.call_count for vpn in started] == [1] * (vpns - 1) + [0]
        assert not any(path.exists() for path in creds)

    def test_a_vpn_that_never_connects_ends_and_leaves_its_last_words(self, node, mocker, capsys):
        """Only its output says why, a refused password for example."""
        code = "import time; print('AUTH_FAILED', flush=True); time.sleep(60)"
        vpn = node._run_cmd([sys.executable, "-c", code])
        assert select.select([vpn.stdout], [], [], 10)[0]
        mocker.patch("staker.node.VPN_TIMEOUT", 0)
        mocker.patch("staker.node.get_public_ip", return_value=self.HOST)
        mocker.patch.object(node, "_vpn", side_effect=[(vpn, None), KeyboardInterrupt])

        with pytest.raises(KeyboardInterrupt):
            node._wait_for_vpn()

        assert vpn.returncode == -signal.SIGKILL
        assert "xxx OPENVPN__ xxx AUTH_FAILED" in capsys.readouterr().out
        assert node.processes == node.streams == []


class TestNodeClientProcesses:
    """Tests for Ethereum client process methods."""

    @pytest.mark.parametrize(("dev", "network"), [(True, "hoodi"), (False, "mainnet")])
    @pytest.mark.parametrize("client", ["_execution", "_consensus", "_validation", "_mev"])
    def test_every_client_is_on_the_same_network(self, node, mocker, dev, network, client):
        mocker.patch("staker.node.DEV", dev)
        node = Node(env=node.env, snapshot=NoOpSnapshotManager())
        mock_run = mocker.patch.object(node, "_run_cmd")

        getattr(node, client)()

        flags = {arg.lstrip("-") for arg in mock_run.call_args[0][0]}
        assert flags & {"hoodi", "mainnet"} == {network}

    @pytest.mark.parametrize("docker", [True, False])
    def test_execution_runs_geth_with_its_defaults(self, node, mocker, docker):
        """So it serves no HTTP API, and an old database keeps its state scheme."""
        mocker.patch("staker.node.DOCKER", docker)
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._execution()

        folder = [f"--datadir={node.geth_data_dir}"] if docker else []
        assert mock_run.call_args[0][0] == ["geth", "--hoodi", *folder]

    @pytest.mark.parametrize("client", ["_consensus", "_validation"])
    def test_clients_use_the_configured_fee_address(self, node, mocker, client):
        address = f"0x{123:040x}"
        mocker.patch("staker.node.ETH_ADDR", address)
        run = mocker.patch.object(node, "_run_cmd")

        getattr(node, client)()

        assert f"--suggested-fee-recipient={address}" in run.call_args.args[0]

    def test_consensus_uses_the_execution_socket(self, node, mocker):
        run = mocker.patch.object(node, "_run_cmd")

        node._consensus()

        assert f"--execution-endpoint={node.geth_data_dir}/geth.ipc" in run.call_args.args[0]

    def test_consensus_leaves_the_checkpoint_to_prysm(self, node, mocker):
        """Prysm asks the server once, for an empty database. The node itself never does."""
        get = mocker.patch("requests.get")
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._consensus()

        flags = [arg for arg in mock_run.call_args[0][0] if "https://" in arg]
        assert flags == ["--checkpoint-sync-url=https://beaconstate-hoodi.chainsafe.io"]
        get.assert_not_called()

    def test_consensus_waits_for_a_proposal_before_it_stops(self, node, mocker):
        """A validator that is due to propose a block needs its beacon node until then."""
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._consensus()

        assert "--postpone-shutdown-for-proposals" in mock_run.call_args[0][0]

    def test_validation_includes_enable_builder(self, node, mocker):
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._validation()

        call_args = mock_run.call_args[0][0]
        assert "--enable-builder" in call_args

    def test_validation_enables_doppelganger_check(self, node, mocker):
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._validation()

        call_args = mock_run.call_args[0][0]
        assert "--enable-doppelganger" in call_args

    @pytest.mark.parametrize(
        ("urls", "max_payment", "flags"),
        [
            ("", "", []),
            (
                "https://a.example,https://b.example",
                "",
                ["--builder-urls=https://a.example,https://b.example"],
            ),
            (
                "https://a.example",
                "250000000",
                ["--builder-urls=https://a.example", "--builder-max-execution-payment=250000000"],
            ),
        ],
    )
    def test_validation_trusts_only_the_builders_in_the_settings(
        self, node, mocker, urls, max_payment, flags
    ):
        """Whom to ask for bids, and to rely on for a payment, is up to whoever runs the node."""
        mocker.patch("staker.node.BUILDER_URLS", urls)
        mocker.patch("staker.node.BUILDER_MAX_PAYMENT", max_payment)
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._validation()

        args = mock_run.call_args[0][0]
        assert [arg for arg in args if arg.startswith("--builder-")] == flags

    def test_validation_leaves_database_path_to_prysm(self, node, mocker):
        """A --datadir away from the database Prysm uses today would start it empty."""
        mocker.patch("staker.node.DOCKER", True)
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._validation()

        call_args = mock_run.call_args[0][0]
        assert not any(arg.startswith("--datadir") for arg in call_args)

    def test_mev_includes_relays(self, node, mocker):
        node.relays = ["http://relay1", "http://relay2"]
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._mev()

        call_args = mock_run.call_args[0][0]
        assert "-relays" in call_args
        # Check that comma-separated relays are present
        relay_arg_idx = call_args.index("-relays") + 1
        assert "relay1" in call_args[relay_arg_idx]

    def test_execution_includes_hoodi_for_dev(self, node, mocker):
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._execution()

        call_args = mock_run.call_args[0][0]
        assert "--hoodi" in call_args

    def test_execution_includes_datadir_for_docker(self, node, mocker):
        mocker.patch("staker.node.DOCKER", True)
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._execution()

        call_args = mock_run.call_args[0][0]
        assert any("--datadir=" in arg for arg in call_args)

    def test_consensus_includes_checkpoint_sync(self, node, mocker):
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._consensus()

        call_args = mock_run.call_args[0][0]
        assert any("checkpoint-sync-url" in arg for arg in call_args)


class TestNodeVPN:
    """Tests for VPN handling."""

    def test_vpn_creates_creds_file(self, node, mocker, tmp_path):
        """Test VPN creates secure temp file with credentials."""
        mocker.patch.dict(os.environ, {"VPN_USER": "testuser", "VPN_PASS": "testpass"})
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        mocker.patch("staker.node.choice", return_value="config/us1.tcp.ovpn")

        # Mock tempfile to use tmp_path
        creds_path = str(tmp_path / "vpn_creds_test")
        mock_mkstemp = mocker.patch(
            "staker.node.tempfile.mkstemp",
            return_value=(os.open(creds_path, os.O_CREAT | os.O_WRONLY), creds_path),
        )
        mock_chmod = mocker.patch("os.chmod")

        node._vpn()

        # Verify tempfile was created with secure permissions
        mock_mkstemp.assert_called_once_with(prefix="vpn_creds_", text=True)
        mock_chmod.assert_called_once_with(creds_path, 0o600)
        mock_run.assert_called_once()
        assert "openvpn" in mock_run.call_args[0][0]
        assert creds_path in mock_run.call_args[0][0]

    @pytest.mark.parametrize("configs", [["config/us1.tcp.ovpn"], []])
    def test_a_vpn_that_cannot_start_leaves_no_credentials(self, node, mocker, tmp_path, configs):
        """Without openvpn or its configs, as on a host that never downloaded them."""
        mocker.patch.dict(os.environ, {"VPN_USER": "testuser", "VPN_PASS": "testpass"})
        mocker.patch("staker.node.tempfile.tempdir", str(tmp_path))
        mocker.patch("staker.node.glob", return_value=configs)
        mocker.patch("staker.node.subprocess.Popen", side_effect=FileNotFoundError)

        with pytest.raises((FileNotFoundError, IndexError)):
            node._vpn()

        assert not list(tmp_path.glob("vpn_creds_*"))

    def test_a_stop_removes_credentials_that_the_vpn_wait_left(self, node, mocker, tmp_path):
        """A stop can land in the removal itself, between the check and the unlink."""
        mocker.patch.dict(os.environ, {"VPN_USER": "made-up", "VPN_PASS": "made-up"})
        mocker.patch("staker.node.tempfile.tempdir", str(tmp_path))
        mocker.patch("staker.node.glob", return_value=["config/us1.tcp.ovpn"])
        mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._vpn()

        node.stop()

        assert not list(tmp_path.glob("vpn_creds_*"))


class TestNodeStart:
    """Tests for the start method."""

    def test_start_runs_the_vpn_and_then_the_clients(self, node, mocker):
        mocker.patch("staker.node.VPN", True)
        vpn = MagicMock()
        mocker.patch.object(
            node, "_wait_for_vpn", side_effect=lambda: node._add_process(vpn, "xxx OPENVPN__ xxx")
        )
        clients = [
            mocker.patch.object(node, name, return_value=MagicMock()).return_value
            for name in ("_execution", "_consensus", "_validation", "_mev")
        ]

        node._start()

        prefixes = [
            "xxx OPENVPN__ xxx",
            "<<< EXECUTION >>>",
            "[[[ CONSENSUS ]]]",
            "(( _VALIDATION ))",
            "+++ MEV_BOOST +++",
        ]
        assert [meta["process"] for meta in node.processes] == [vpn, *clients]
        assert [meta["prefix"] for meta in node.processes] == prefixes
        assert [stream.prefix for stream in node.streams] == prefixes

    @pytest.fixture
    def client(self):
        """Return a process that ends on SIGINT."""
        process = MagicMock(stdout=ended_output())
        process.poll.return_value = None
        process.send_signal.side_effect = lambda _: setattr(process.poll, "return_value", 0)
        return process

    def test_a_stop_during_the_start_reaches_the_running_clients(self, node, mocker, client):
        """The beacon chain's start asks a server for a checkpoint, which can take a while."""
        mocker.patch.object(node, "_execution", return_value=client)
        mocker.patch.object(node, "_consensus", side_effect=SystemExit)

        with pytest.raises(SystemExit):
            node._start()
        node.stop()

        client.send_signal.assert_called_once_with(signal.SIGINT)

    def test_the_relays_hold_up_only_mev_boost(self, node, mocker):
        """One that gives no answer takes 10 seconds, and the others need none of them."""
        started = []
        for name in ("_execution", "_consensus", "_validation"):
            mocker.patch.object(node, name, side_effect=lambda name=name: started.append(name))
        mocker.patch.object(node, "_add_process")
        mocker.patch.object(
            node.booster, "get_relays", side_effect=lambda: started.append("relays") or ["relay"]
        )
        mocker.patch.object(node, "_mev", side_effect=lambda: started.append(node.relays))

        node._start()

        assert started == ["_execution", "_consensus", "_validation", "relays", ["relay"]]

    def test_a_stop_during_the_relay_test_reaches_the_running_clients(self, node, mocker, client):
        for name in ("_execution", "_consensus", "_validation"):
            mocker.patch.object(node, name, return_value=client)
        mocker.patch.object(node.booster, "get_relays", side_effect=SystemExit)

        with pytest.raises(SystemExit):
            node._start()
        node.stop()

        assert client.send_signal.call_args_list == [mocker.call(signal.SIGINT)] * 3

    @pytest.mark.parametrize("vpn", [False, True])
    def test_a_stop_while_a_process_starts_reaches_it(
        self, node, mocker, client, clock, tmp_path, vpn
    ):
        """It runs before the node has its handle. Geth is the first one, or else OpenVPN."""
        mocker.patch.dict(os.environ, {"VPN_USER": "user", "VPN_PASS": "pass"})
        mocker.patch("staker.node.VPN", vpn)
        mocker.patch("staker.node.tempfile.tempdir", str(tmp_path))
        mocker.patch("staker.node.glob", return_value=["config/us1.tcp.ovpn"])
        mocker.patch("staker.node.get_public_ip", return_value="192.0.2.1")
        mocker.patch.object(node.booster, "get_relays", return_value=[])
        mocker.patch("staker.node.Node", return_value=node)
        handlers = {}
        mocker.patch("staker.node.signal.signal", side_effect=handlers.__setitem__)

        def start(*_, **__):
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            return client

        popen = mocker.patch("staker.node.subprocess.Popen", side_effect=start)

        with pytest.raises(SystemExit):
            main()

        assert popen.call_args.args[0][0] == ("openvpn" if vpn else "geth")
        popen.assert_called_once()
        client.send_signal.assert_called_once_with(signal.SIGINT)
        assert not list(tmp_path.glob("vpn_creds_*"))

    def test_a_stop_during_the_vpn_wait_reaches_openvpn(self, node, mocker, client, tmp_path):
        """On a host, a VPN left behind would keep all of its traffic."""
        mocker.patch("staker.node.VPN", True)
        creds = tmp_path / "creds"
        creds.write_text("user\npass")
        mocker.patch.object(node, "_vpn", return_value=(client, str(creds)))
        mocker.patch("staker.node.get_public_ip", return_value="192.0.2.1")
        mocker.patch("staker.node.sleep", side_effect=SystemExit)

        with pytest.raises(SystemExit):
            node._start()
        node.stop()

        client.send_signal.assert_called_once_with(signal.SIGINT)
        assert not creds.exists()


class TestNodeStreamLogs:
    """Tests for log streaming."""

    def test_stream_logs_processes_multiple_streams(self, node, mocker):
        mock_stream1 = MagicMock()
        mock_stream1.prefix = "PRE1"
        mock_stream1.read_lines.return_value = [b"log1"]

        mock_stream2 = MagicMock()
        mock_stream2.prefix = "PRE2"
        mock_stream2.read_lines.return_value = [b"log2"]

        result = node._stream_logs([mock_stream1, mock_stream2])

        assert len(result) == 2
        assert "PRE1 log1" in result
        assert "PRE2 log2" in result

    def test_stream_logs_reads_a_whole_burst_from_a_quiet_process(self, node):
        """Lines written at once are all read while the process stays up and silent."""
        code = "import time; print('one\\ntwo\\nthree', flush=True); time.sleep(60)"
        process = node._run_cmd([sys.executable, "-c", code])
        stream = PrefixedStream(process.stdout, "PREFIX")
        logs = []
        try:
            while len(logs) < 3 and select.select([stream], [], [], 10)[0]:
                logs += node._stream_logs([stream])
        finally:
            process.kill()
            process.wait()
            process.stdout.close()

        assert logs == ["PREFIX one", "PREFIX two", "PREFIX three"]


class TestPrefixedStream:
    """Tests for the reading of whole lines."""

    def test_a_line_stays_whole_over_two_reads(self):
        read_end, write_end = os.pipe()
        stream = PrefixedStream(os.fdopen(read_end, "rb"), "PREFIX")

        os.write(write_end, b"one\ntw")
        assert list(stream.read_lines()) == [b"one"]
        os.write(write_end, b"o\nthree")
        os.close(write_end)
        assert list(stream.read_lines()) == [b"two"]
        assert stream.closed is False
        # The last line needs no line break
        assert list(stream.read_lines()) == [b"three"]
        assert stream.closed is True

    def test_a_stop_in_the_middle_of_a_burst_loses_no_line(self):
        """A signal's handler reads on where it has interrupted the caller."""
        stream = PrefixedStream(ended_output(b"one\ntwo\nthree\n"), "PREFIX")

        first = next(stream.read_lines())

        assert [first, *stream.read_lines()][:3] == [b"one", b"two", b"three"]

    def test_fileno_delegates_to_inner_stream(self):
        """Test fileno() delegates to the wrapped stream."""
        from staker.node import PrefixedStream

        inner = MagicMock()
        inner.fileno.return_value = 5
        stream = PrefixedStream(inner, "PREFIX")

        result = stream.fileno()

        assert result == 5
        inner.fileno.assert_called_once()

    def test_prefix_attribute(self):
        """Test prefix is stored correctly."""
        from staker.node import PrefixedStream

        inner = MagicMock()
        stream = PrefixedStream(inner, "+++ GETH +++")

        assert stream.prefix == "+++ GETH +++"


def test_a_second_node_on_the_same_wallet_starts_nothing(node):
    """Not even after the first node has ended, while a client of it still runs."""
    second = Node(env=node.env, snapshot=NoOpSnapshotManager())
    node._lock_wallet()
    with pytest.raises(SystemExit, match="NODE_LOCK"):
        second._lock_wallet()
    client = node._run_cmd([sys.executable, "-c", "import time; time.sleep(30)"])
    os.close(node.wallet_lock)
    try:
        with pytest.raises(SystemExit, match="NODE_LOCK"):
            second._lock_wallet()
    finally:
        client.kill()
        client.wait()
    second._lock_wallet()


def test_a_folder_without_locks_does_not_keep_the_node_off(node, mocker, capsys):
    mocker.patch("staker.node.fcntl.flock", side_effect=OSError(errno.ENOTSUP, "Not supported"))
    node._lock_wallet()
    assert "a second node could start" in capsys.readouterr().out


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_main_stops_the_node_on_a_signal(mocker, signum):
    """The handlers are in place before the first client starts, and act only once."""
    node = mocker.patch("staker.node.Node").return_value
    node.kill_in_progress = node.starting_process = False
    handlers = {}
    mocker.patch("staker.node.signal.signal", side_effect=handlers.__setitem__)
    node.run.side_effect = lambda: handlers[signum](signum, None)
    ended = []

    def stop():
        # The clients panic after repeated interrupts, and a snapshot would be made twice.
        # The second one can come before stop() has done anything.
        handlers[signum](signum, None)
        ended.append(True)

    node.stop.side_effect = stop

    with pytest.raises(SystemExit) as end:
        main()

    assert end.value.code is None
    assert ended == [True]


def test_main_stops_the_clients_of_a_node_that_fails(mocker):
    node = mocker.patch("staker.node.Node").return_value
    mocker.patch("staker.node.signal.signal")
    node.run.side_effect = RuntimeError

    with pytest.raises(RuntimeError):
        main()

    node.stop.assert_called_once_with()


def test_main_fails_when_a_client_outlives_the_stop(mocker):
    node = mocker.patch("staker.node.Node").return_value
    node.kill_in_progress = node.starting_process = False
    mocker.patch("staker.node.signal.signal")
    node.run.side_effect = SystemExit
    node._all_processes_are_dead.return_value = False

    with pytest.raises(SystemExit) as end:
        main()

    assert end.value.code == 1

    # An error ends with code 1 by itself, and its traceback has to stay
    node.run.side_effect = OSError
    with pytest.raises(OSError):
        main()


def test_main_starts_and_stops_nothing_without_the_lock(mocker):
    node = mocker.patch("staker.node.Node").return_value
    node._lock_wallet.side_effect = SystemExit

    with pytest.raises(SystemExit):
        main()

    node.run.assert_not_called()
    # The volume and the credentials are the other node's
    node.stop.assert_not_called()


def test_a_stop_that_interrupts_a_print_reaches_the_clients(tmp_path):
    """Python lets no signal handler print then. Here the print waits for a reader."""
    client = """
import os, signal, sys
signal.signal(signal.SIGINT, lambda *_: sys.exit(open("stopped", "w").close()))
while True:
    os.write(1, b"line\\n" * 100)
"""
    code = f"""
import sys
from staker import node

def start(self):
    self._add_process(self._run_cmd([sys.executable, "-c", {client!r}]), "CLIENT")

node.Node._start = start
node.Booster.get_relays = lambda self: []
node.main()
"""
    node = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    # Long enough to fill the pipe
    sleep(3)

    node.send_signal(signal.SIGTERM)

    # The client doesn't have to wait until somebody reads what the node prints
    for _ in range(100):
        if stopped := (tmp_path / "stopped").exists():
            break
        sleep(0.1)
    _, errors = node.communicate(timeout=60)
    assert (node.returncode, errors.decode()) == (0, "")
    assert stopped is True


def test_a_stop_during_the_first_update_takes_no_snapshot(node, mocker):
    """The volume may be behind until update() answers, and its snapshot would be the newest."""
    snap = node.snapshot
    mocker.patch.object(snap, "instance_is_draining", return_value=True)
    mocker.patch.object(snap, "update", side_effect=[SystemExit(), False, False])
    force_create = mocker.patch.object(snap, "force_create")

    with pytest.raises(SystemExit):
        node.run()
    node.stop()

    force_create.assert_not_called()

    # Once update() has found the volume current, a stop does take one
    mocker.patch.object(snap, "backup", side_effect=SystemExit())
    with pytest.raises(SystemExit):
        node.run()
    node.stop()

    force_create.assert_called_once_with()


class TestNodeProductionMode:
    """Tests for production mode (DEV=False)."""

    @pytest.fixture
    def node(self, mocker, tmp_path):
        mocker.patch("staker.node.DOCKER", True)
        mocker.patch("staker.node.DEV", False)  # Production mode
        logs_file = tmp_path / "logs.txt"
        env = MockEnvironment(logs_path=str(logs_file))
        return Node(env=env, snapshot=NoOpSnapshotManager())

    def test_execution_includes_mainnet(self, node, mocker):
        """Test execution uses --mainnet in production."""
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._execution()

        call_args = mock_run.call_args[0][0]
        assert "--mainnet" in call_args
        assert "--hoodi" not in call_args

    def test_consensus_includes_mainnet(self, node, mocker):
        """Test consensus uses --mainnet in production."""
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._consensus()

        call_args = mock_run.call_args[0][0]
        assert "--mainnet" in call_args
        assert "--hoodi" not in call_args

    def test_validation_includes_mainnet(self, node, mocker):
        """Test validation uses --mainnet in production."""
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._validation()

        call_args = mock_run.call_args[0][0]
        assert "--mainnet" in call_args
        assert "--hoodi" not in call_args

    def test_mev_includes_mainnet(self, node, mocker):
        """Test mev-boost uses -mainnet in production."""
        node.relays = ["http://relay"]
        mock_run = mocker.patch.object(node, "_run_cmd", return_value=MagicMock())
        node._mev()

        call_args = mock_run.call_args[0][0]
        assert "-mainnet" in call_args
        assert "-hoodi" not in call_args
