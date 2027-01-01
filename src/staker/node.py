"""Ethereum staking node orchestrator.

This module provides the main Node class that orchestrates the execution,
consensus, validation, and MEV-boost processes for an Ethereum staking node.
"""

from __future__ import annotations

import fcntl
import os
import select
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from glob import glob
from random import choice
from threading import Thread
from time import monotonic, sleep
from typing import IO, TypedDict

from rich.console import Console
from rich.text import Text

from staker.config import (
    ATTESTATION_WAIT,
    AWS,
    BUILDER_MAX_PAYMENT,
    BUILDER_URLS,
    DEV,
    DOCKER,
    EPOCH,
    ETH_ADDR,
    KILL_TIME,
    MAX_LOG_BYTES,
    PING_INTERVAL,
    PING_URL,
    RESTART_WAIT,
    SNAPSHOT_DAYS,
    VALIDATOR_RESTART_WAIT,
    VPN,
    VPN_TIMEOUT,
)
from staker.environment import AWSEnvironment, Environment, LocalEnvironment
from staker.mev import Booster
from staker.snapshot import NoOpSnapshotManager, Snapshot, SnapshotManager
from staker.utils import (
    colorize_log,
    get_checkpoint_url,
    get_public_ip,
    ping,
    try_public_ip,
)

home_dir = os.path.expanduser("~")
platform = sys.platform.lower()
console = Console(highlight=False)
print = console.print

VALIDATION_PREFIX = "(( _VALIDATION ))"
# Prysm's validator logs this when its startup checks fail, and then ends.
RUNNER_FAILURE = "Could not create validator runner"
# The cause it gives when another validator signed with the same keys. Its check can also
# end without an answer, and then the next start checks again before anything is signed.
DOPPELGANGER_FAILURE = "Duplicate instances exists in the network"
# What it logs when another validator signs with a key that was added while it ran. It then
# leaves that key out, but only until its next start.
RELOADED_DOPPELGANGER = "Doppelganger detected for reloaded key"
# What it logs at the end of an epoch if the chain has counted an attestation of the epoch
# before for one of its keys.
ATTESTATION_COUNTED = "Previous epoch aggregated voting summary"


class PrefixedStream:
    """The output of a process, read as whole lines.

    Attributes:
        prefix: What the process's lines begin with in the log.
        closed: Whether the output has ended.
    """

    def __init__(self, stream: IO[bytes], prefix: str) -> None:
        self._stream = stream
        self._rest = b""
        self.prefix = prefix
        self.closed = False

    def fileno(self) -> int:
        """Return the file descriptor, required by select.select()."""
        return self._stream.fileno()

    def read_lines(self) -> Iterator[bytes]:
        """Read once, and yield the lines that are complete.

        The start of a line stays here until its end arrives, or the end of the output. So
        do lines that the caller never took, because a signal's handler interrupted it.
        """
        output = os.read(self.fileno(), 2**16)
        self._rest += output
        while b"\n" in self._rest:
            line, _, self._rest = self._rest.partition(b"\n")
            yield line
        if not output:
            self.closed = True
            line, self._rest = self._rest, b""
            yield line


class ProcessMeta(TypedDict):
    """Metadata for a managed subprocess."""

    process: subprocess.Popen[bytes]
    prefix: str


class Node:
    """Ethereum staking node orchestrator.

    Manages the lifecycle of Geth (execution), Prysm (consensus/validation),
    and MEV-Boost processes, including VPN connection handling, graceful
    shutdown, and optional snapshot management on AWS.

    Attributes:
        env: The runtime environment (AWS or Local).
        snapshot: The snapshot manager for EBS backups.
        booster: The MEV relay selector.
    """

    def __init__(
        self,
        env: Environment,
        snapshot: SnapshotManager,
        booster: Booster | None = None,
    ) -> None:
        """Initialize the Node with injected dependencies.

        Args:
            env: Runtime environment abstraction.
            snapshot: Snapshot manager for backups.
            booster: MEV relay selector (created if not provided).
        """
        self.env = env
        self.snapshot = snapshot
        self.booster = booster or Booster()
        self.network = "hoodi" if DEV else "mainnet"

        on_mac = platform == "darwin"
        prefix = env.get_data_prefix() if DOCKER else home_dir
        geth_dir_base = f"/{'Library/Ethereum' if on_mac else '.ethereum'}"
        prysm_dir_base = f"/{'Library/Eth2' if on_mac else '.eth2'}"
        prysm_wallet_postfix = f"{'V' if on_mac else 'v'}alidators/prysm-wallet-v2"
        geth_dir_postfix = "/hoodi" if DEV else ""

        self.geth_data_dir = f"{prefix}{geth_dir_base}{geth_dir_postfix}"
        self.prysm_data_dir = f"{prefix}{prysm_dir_base}"
        self.prysm_wallet_dir = f"{self.prysm_data_dir}{prysm_wallet_postfix}"

        ipc_postfix = "/geth.ipc"
        self.ipc_path = self.geth_data_dir + ipc_postfix
        self.kill_in_progress = False
        # From before a process starts until it is in self.processes, a stop has to wait
        self.starting_process = False
        self.stop_waits = False
        # The volume may be behind until run() has checked it, so a stop takes no snapshot of it
        self.terminating = True
        self.processes: list[ProcessMeta] = []
        self.streams: list[PrefixedStream] = []
        self.relays: list[str] = []
        self.runner_failed_at: float | None = None
        self.creds_path: str | None = None
        # The validator stays off while this file exists. It is beside the wallet, so
        # nothing can mount the keys without it.
        self.halt_file = f"{os.path.dirname(self.prysm_wallet_dir)}/HALTED"
        self.validator_halted = False
        self.unsaved_halt: str | None = None
        self.halt_shown_at = float("-inf")
        self.pinged_at = float("-inf")
        self.attested_at: float | None = None
        self.most_recent: dict | None = None
        self.logs_file = env.get_logs_path()
        self.wallet_lock: int | None = None

        os.makedirs(os.path.dirname(self.logs_file), exist_ok=True)
        with open(self.logs_file, "w") as _:
            pass

    def _run_cmd(self, cmd: list[str]) -> subprocess.Popen[bytes]:
        """Run a command and return the process handle.

        Args:
            cmd: Command and arguments to run.

        Returns:
            The subprocess.Popen handle.
        """
        # A builder's address can hold a token, and Prysm's own log leaves that out as well
        shown = ["--builder-urls=***" if arg.startswith("--builder-urls=") else arg for arg in cmd]
        print(f"Running cmd: {' '.join(shown)}")
        # The VPN's password, the ping's address and, in AWS, the one of the task role's keys
        secrets = ("VPN_", "PING_", "AWS_")
        env = {name: os.environ[name] for name in os.environ if not name.startswith(secrets)}
        self.starting_process = True
        process = subprocess.Popen(
            cmd,
            env=env,
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            # A client that outlives the node keeps the lock, and no new node starts beside it
            pass_fds=() if self.wallet_lock is None else (self.wallet_lock,),
        )
        return process

    def _execution(self) -> subprocess.Popen[bytes]:
        """Start the Geth execution client.

        Returns:
            The Geth process handle.
        """
        # The beacon node uses the IPC file in the data folder, so Geth serves no HTTP API
        args = [f"--{self.network}"]

        if DOCKER:
            args.append(f"--datadir={self.geth_data_dir}")

        cmd = ["geth"] + args
        return self._run_cmd(cmd)

    def _consensus(self) -> subprocess.Popen[bytes]:
        """Start the Prysm beacon chain.

        Returns:
            The beacon-chain process handle.
        """
        args = [
            "--accept-terms-of-use",
            f"--execution-endpoint={self.ipc_path}",
            f"--suggested-fee-recipient={ETH_ADDR}",
            "--http-mev-relay=http://localhost:18550",
            "--enable-backfill",
            "--enable-proposer-preprocessing",
            "--postpone-shutdown-for-proposals",
            # Experimental in Prysm:
            # "--enable-hashtree",
            # "--enable-experimental-attestation-pool",
            # "--enable-discovery-reboot",
            # Only takes effect in a new database, and a restart corrupted one in June 2026.
            # Prysm called it experimental until 7.3.0:
            # "--enable-state-diff",
        ]
        args.append(f"--{self.network}")

        # Prysm asks this server for a finalized state once, when its database is empty
        args.append(f"--checkpoint-sync-url={get_checkpoint_url(self.network)}")

        if DOCKER:
            args.append(f"--datadir={self.prysm_data_dir}")

        cmd = ["beacon-chain"] + args
        return self._run_cmd(cmd)

    def _validation(self) -> subprocess.Popen[bytes]:
        """Start the Prysm validator client.

        Returns:
            The validator process handle.
        """
        args = [
            "--accept-terms-of-use",
            "--enable-builder",
            "--enable-doppelganger",
            f"--wallet-dir={self.prysm_wallet_dir}",
            f"--suggested-fee-recipient={ETH_ADDR}",
            f"--wallet-password-file={self.prysm_wallet_dir}/password.txt",
            f"--{self.network}",
        ]
        if BUILDER_URLS:
            args.append(f"--builder-urls={BUILDER_URLS}")
        if BUILDER_MAX_PAYMENT:
            args.append(f"--builder-max-execution-payment={BUILDER_MAX_PAYMENT}")

        cmd = ["validator"] + args
        return self._run_cmd(cmd)

    def _mev(self) -> subprocess.Popen[bytes]:
        """Start the MEV-Boost relay.

        Returns:
            The mev-boost process handle.
        """
        args = ["-relay-check", f"-{self.network}", "-relays", ",".join(self.relays)]
        cmd = ["mev-boost"] + args
        return self._run_cmd(cmd)

    def _vpn(self) -> tuple[subprocess.Popen[bytes], str]:
        """Start the OpenVPN client.

        Creates a secure temp file for credentials with restrictive permissions.

        Returns:
            Tuple of (openvpn process handle, path to credentials file).
        """
        vpn_user = os.environ["VPN_USER"]
        vpn_pass = os.environ["VPN_PASS"]

        # Create temp file with 0600 permissions (owner read/write only)
        fd, creds_path = tempfile.mkstemp(prefix="vpn_creds_", text=True)
        self.creds_path = creds_path
        try:
            os.chmod(creds_path, 0o600)
            with os.fdopen(fd, "w") as file:
                file.write(f"{vpn_user}\n{vpn_pass}")

            cfg = choice(glob("config/us*.tcp.ovpn"))
            args = ["--config", cfg, "--auth-user-pass", creds_path]
            cmd = ["openvpn"] + args
            return self._run_cmd(cmd), creds_path
        except BaseException:
            # No config, no openvpn, or a stop: nobody else knows the path
            self._cleanup_creds(creds_path)
            raise

    def _lock_wallet(self) -> None:
        """End this process if another node, or a client of one, uses the same wallet.

        Two validators with the same keys get them slashed. The lock is on the disk of the
        wallet, so it can't see a node on another machine.
        """
        path = f"{os.path.dirname(self.halt_file)}/NODE_LOCK"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self.wallet_lock = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
            fcntl.flock(self.wallet_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(f"Another node, or a client that it left running, holds {path}")
        except OSError as e:
            # Some shared folders know no locks, and the node has to run there as well
            print(Text(f"Could not lock {path}, so a second node could start: {e}", style="yellow"))

    def _cleanup_creds(self, path: str | None) -> None:
        """Remove credentials file if it exists.

        Args:
            path: Path to the credentials file, or None.
        """
        if path and os.path.exists(path):
            os.unlink(path)

    def _add_process(self, process: subprocess.Popen[bytes], prefix: str) -> None:
        """Manage a process as soon as it runs, so that a stop during the start reaches it.

        A stop that came while the process was starting goes on from here.

        Args:
            process: The started process.
            prefix: Log message prefix.
        """
        stdout = process.stdout
        assert stdout is not None
        self.processes.append({"process": process, "prefix": prefix})
        self.streams.append(PrefixedStream(stdout, prefix))
        self.starting_process = False
        if self.stop_waits:
            sys.exit()

    def _wait_for_vpn(self) -> None:
        """Connect to a VPN, and wait until the public IP address has changed.

        Starts another one, indefinitely, if that takes longer than VPN_TIMEOUT seconds.
        """
        start_ip = get_public_ip()

        while True:
            vpn_process, creds_path = self._vpn()
            try:
                self._add_process(vpn_process, "xxx OPENVPN__ xxx")
                deadline = monotonic() + VPN_TIMEOUT
                while monotonic() < deadline:
                    print("Waiting for VPN...")
                    sleep(VPN_TIMEOUT / 3)
                    # None is a tunnel that passes nothing on
                    if try_public_ip() not in (None, start_ip):
                        return
            finally:
                # OpenVPN has read them, or the next one gets its own
                self._cleanup_creds(creds_path)

            print(f"VPN connection timed out after {VPN_TIMEOUT}s, retrying...")
            vpn_process.kill()
            # This also prints what it wrote, which can say why
            self._wait_for_exit(self.processes, self.streams)
            self.processes.pop()
            self.streams.pop()

    def _start(self) -> None:
        """Start all node processes.

        Optionally connects to VPN first, then starts execution, consensus,
        validation, and, once the relays are tested, MEV-boost processes. A halted
        validator stays off.
        """
        self.processes = []
        self.streams = []
        self.runner_failed_at = None

        if VPN:
            self._wait_for_vpn()
        self._add_process(self._execution(), "<<< EXECUTION >>>")
        self._add_process(self._consensus(), "[[[ CONSENSUS ]]]")
        if self._is_halted():
            self._show_halt()
        else:
            self._add_process(self._validation(), VALIDATION_PREFIX)
        # Only MEV-Boost needs the answer, and each relay that gives none takes 10 seconds. The
        # others' output stays in their pipes until then.
        self.relays = self.booster.get_relays()
        self._add_process(self._mev(), "+++ MEV_BOOST +++")

    def _print_line(self, prefix: str, line: bytes) -> str | None:
        """Print and log a line of process output.

        Args:
            prefix: The process prefix for the log line.
            line: The raw output bytes.

        Returns:
            The formatted log line, or None if empty.
        """
        decoded = line.decode(errors="replace").strip()
        if decoded:
            log = f"{prefix} {decoded}"
            print(colorize_log(log) if self.env.use_colored_logs() else Text(log))
            self._write_log(log)
            return log
        return None

    def _write_log(self, log: str) -> None:
        """Add a line to the log file, and set the file aside once it is full.

        A failed write, on a full disk for example, only leaves a message: an error here
        would end the node, and with it every client at once.

        Args:
            log: The formatted log line.
        """
        try:
            with open(self.logs_file, "ab") as file:
                file.write(f"{log}\n".encode())
                full = file.tell() >= MAX_LOG_BYTES
            if full:
                os.replace(self.logs_file, f"{self.logs_file}.1")
        except OSError as e:
            print(Text(f"Could not write to the log file: {e}", style="bright_red"))

    def _ready_streams(self, streams: list[PrefixedStream], timeout: int) -> list[PrefixedStream]:
        """Wait until a process writes something, or closes its output.

        Args:
            streams: List of streams. Closed ones are left out, since they are always ready.
            timeout: Seconds to wait at most.

        Returns:
            List of streams to read from.
        """
        return select.select([s for s in streams if not s.closed], [], [], timeout)[0]

    def _stream_logs(self, rstreams: list[PrefixedStream]) -> list[str | None]:
        """Read and print available log lines from streams.

        Args:
            rstreams: List of ready streams to read from.

        Returns:
            List of formatted log lines.
        """
        return [
            self._print_line(stream.prefix, line)
            for stream in rstreams
            for line in stream.read_lines()
        ]

    def _backfilling_failed(self, logs: list[str | None]) -> bool:
        """Check whether Geth has reported that its beacon backfilling failed.

        Args:
            logs: List of log lines to check.

        Returns:
            True if a line reports it.
        """
        return any(log and "Beacon backfilling failed" in log for log in logs)

    def _halt_on_doppelganger(self, logs: list[str | None]) -> bool:
        """Halt the validator when its doppelganger check has found another one.

        The check looks for one that signed with the same keys in the last three epochs. A
        key that is added later gets a check of its own. A new check passes as soon as the
        other one has been quiet for as long, and if that one then signs again, the two get
        the keys slashed. So the validator stays off until a person has deleted halt_file
        and restarted the node.

        Args:
            logs: List of log lines to check.

        Returns:
            True if a line reports another validator.
        """
        for log in logs:
            if (
                log
                and log.startswith(VALIDATION_PREFIX)
                and (
                    (RUNNER_FAILURE in log and DOPPELGANGER_FAILURE in log)
                    or RELOADED_DOPPELGANGER in log
                )
            ):
                self.validator_halted = True
                self.unsaved_halt = log
                self._show_halt()
                return True
        return False

    def _is_halted(self) -> bool:
        """Say if the validator must stay off. A halt_file made by hand counts too."""
        self.validator_halted = self.validator_halted or os.path.exists(self.halt_file)
        return self.validator_halted

    def _show_halt(self) -> None:
        """Say that the validator is halted, and how to end the halt.

        The run loop does this every epoch. So a halt that could not be saved, as on a
        full disk, is saved as soon as that works.
        """
        self.halt_shown_at = monotonic()
        if self.unsaved_halt:
            try:
                with open(self.halt_file, "w") as file:
                    file.write(f"{self.unsaved_halt}\n")
                self.unsaved_halt = None
            except OSError as e:
                failure = f"Could not write {self.halt_file}, so a restart would end the halt: {e}"
                print(Text(failure, style="bright_red"))
        print(
            "[bright_red]VALIDATOR HALTED: another validator may be running with the same "
            f"keys. Make sure that none is, delete {self.halt_file}, and restart the "
            "node.[/bright_red]"
        )

    def _restart_stuck_validator(self, logs: list[str | None]) -> bool:
        """Restart the validator if it is still up long after a failed start.

        When a startup check fails, Prysm's validator logs RUNNER_FAILURE and ends, and the
        run loop then starts all clients again. One that hangs on its way out would neither
        validate nor end, so it is restarted here. The doppelganger check reads the current
        epoch and the two before it, so the restart waits VALIDATOR_RESTART_WAIT seconds
        for the old validator's last ones to pass.

        Args:
            logs: List of log lines to check.

        Returns:
            True if the validator was restarted.
        """
        if self.runner_failed_at is None:
            for log in logs:
                if log and log.startswith(VALIDATION_PREFIX) and RUNNER_FAILURE in log:
                    self.runner_failed_at = monotonic()
                    print(f"Validator runner failed, restart within {VALIDATOR_RESTART_WAIT}s...")
                    break
        failed_at = self.runner_failed_at
        if failed_at is None or monotonic() - failed_at < VALIDATOR_RESTART_WAIT:
            return False
        self._restart_validator()
        return True

    def _restart_validator(self) -> None:
        """Stop the validator, and start a new one unless it is halted.

        The other processes keep running. Sends SIGINT, waits for KILL_TIME, then sends
        SIGKILL if needed. A validator that outlasts it stays in self.processes.
        """
        index = next(
            i for i, meta in enumerate(self.processes) if meta["prefix"] == VALIDATION_PREFIX
        )
        old = self.processes[index]
        process = old["process"]
        print(f"{'Stopping' if self._is_halted() else 'Restarting'} the validator...")
        for sig in (signal.SIGINT, signal.SIGKILL):
            process.send_signal(sig)
            if self._wait_for_exit([old], [self.streams[index]]):
                break
        else:
            # A stuck disk can keep a killed process alive, and a new validator beside it
            # could sign the same duties. The node restarts as soon as it has ended.
            print("The validator is still running after SIGKILL, so no new one starts...")
            self.runner_failed_at = monotonic()
            return
        self.runner_failed_at = None
        del self.processes[index], self.streams[index]
        if not self._is_halted():
            self._add_process(self._validation(), VALIDATION_PREFIX)

    def _ping(self, logs: list[str | None]) -> None:
        """Ping PING_URL every PING_INTERVAL seconds, but not for a validator that is off.

        The service behind the address tells the owner when pings are missing. The run loop
        calls this only while every client runs, and ping() asks if they are in sync. Once
        the chain has counted an attestation, the next ones must follow as well. Before the
        first, the keys may still wait for their activation.

        Args:
            logs: List of log lines to check.
        """
        if any(
            log and log.startswith(VALIDATION_PREFIX) and ATTESTATION_COUNTED in log for log in logs
        ):
            self.attested_at = monotonic()
        if not PING_URL or monotonic() - self.pinged_at < PING_INTERVAL:
            return
        if self.validator_halted or self.runner_failed_at is not None:
            return
        self.pinged_at = monotonic()
        if self.attested_at is not None and monotonic() - self.attested_at > ATTESTATION_WAIT:
            print("No ping, since the chain has counted no attestation for over an hour")
            return
        try:
            # In a thread, since the run loop can't wait: it reads what the clients write
            Thread(target=ping, args=(PING_URL,), daemon=True).start()
        except RuntimeError as e:
            print(f"The ping failed: {e}")

    def _all_processes_are_dead(self, processes: list[ProcessMeta]) -> bool:
        """Check if all processes have terminated.

        Args:
            processes: List of process metadata dicts.

        Returns:
            True if all processes are dead.
        """
        return all(meta["process"].poll() is not None for meta in processes)

    def _any_process_is_dead(self, processes: list[ProcessMeta]) -> bool:
        """Check if any process has terminated, and say which one, and how.

        Args:
            processes: List of process metadata dicts.

        Returns:
            True if any process is dead.
        """
        dead = [meta for meta in processes if meta["process"].poll() is not None]
        for meta in dead:
            # The code is negative if a signal ended the process, as -9 for a lack of memory
            message = f"{meta['prefix']} ended with code {meta['process'].returncode}"
            print(Text(message, style="bright_red"))
        return bool(dead)

    def _wait_for_exit(self, processes: list[ProcessMeta], streams: list[PrefixedStream]) -> bool:
        """Wait up to KILL_TIME for processes to end, and print all that they write.

        A process whose pipe is full waits for a reader, so without one it can't end. The
        run loop never sees these lines, so a doppelganger is looked for here as well.

        Args:
            processes: List of process metadata dicts.
            streams: Their streams.

        Returns:
            True if all processes are dead.
        """
        deadline = monotonic() + KILL_TIME
        while monotonic() < deadline:
            dead = self._all_processes_are_dead(processes)
            ready = self._ready_streams(streams, timeout=0 if dead else 1)
            self._halt_on_doppelganger(self._stream_logs(ready))
            # An empty pipe is enough: a child of a dead process can keep it from closing
            if dead and not ready:
                return True
        return self._all_processes_are_dead(processes)

    def _handle_gracefully(self) -> bool:
        """Stop all processes with SIGINT, then SIGTERM, then SIGKILL.

        Each signal gets KILL_TIME to work before the next one. All processes get it at
        once: in turn, they could take longer than ECS_CONTAINER_STOP_TIMEOUT allows.

        Returns:
            True if all processes are dead.
        """
        for sig, message in (
            (signal.SIGINT, "Interrupting"),
            (signal.SIGTERM, "Terminating"),
            (signal.SIGKILL, "Killing"),
        ):
            # Before the message, which waits if nobody reads the node's output. No client
            # leaves processes of its own behind, so there is no group to signal.
            for meta in self.processes:
                meta["process"].send_signal(sig)
            print(f"{message} all processes...")
            if self._wait_for_exit(self.processes, self.streams):
                return True
        return False

    def run(self) -> None:
        """Run the staking node main loop.

        Manages snapshot updates, starts all processes, monitors output,
        and handles restarts when needed.
        """
        if self.snapshot.update():
            self.snapshot.terminate()
            while self.terminating:
                print("Waiting for stale EC2 instance to terminate...")
                sleep(5)
        self.terminating = False

        while True:
            self.most_recent = self.snapshot.backup()
            self._start()
            # The first ping comes an interval later, so clients that keep ending send none
            started_at = self.pinged_at = monotonic()

            while True:
                # The checks below also run while no client writes anything
                logs = self._stream_logs(self._ready_streams(self.streams, timeout=1))
                check_failed = self._halt_on_doppelganger(logs)
                if self.snapshot.is_older_than(self.most_recent, SNAPSHOT_DAYS):
                    print("Pausing node to initiate snapshot.")
                    break
                if self._backfilling_failed(logs):
                    break
                # A person can make halt_file while the validator runs
                by_hand = not self.validator_halted and self._is_halted()
                if check_failed or by_hand:
                    self._restart_validator()
                elif self.validator_halted:
                    if monotonic() - self.halt_shown_at >= EPOCH:
                        self._show_halt()
                else:
                    self._restart_stuck_validator(logs)
                if self._any_process_is_dead(self.processes):
                    break
                self._ping(logs)

            uptime = monotonic() - started_at
            while not self._handle_gracefully():
                # The old validator and a new one could sign the same duties
                print("A client is still running after SIGKILL, so no new one starts...")
            if uptime < RESTART_WAIT:
                print(f"The start was not long ago, restarting in {RESTART_WAIT}s...")
                sleep(RESTART_WAIT)

    def stop(self) -> None:
        """Stop the node gracefully, and create a final snapshot if it is draining."""
        # A stop that came while _wait_for_vpn removed the file left it. No signal ends this.
        self._cleanup_creds(self.creds_path)
        stopped = self._handle_gracefully()
        print("Node stopped" if stopped else "A client is still running after SIGKILL")
        if self.snapshot.instance_is_draining() and not self.terminating:
            self.snapshot.force_create()
            self.snapshot.update()


def main() -> None:
    """Entry point for the staking node."""
    env = AWSEnvironment() if AWS else LocalEnvironment()
    snapshot = Snapshot() if AWS else NoOpSnapshotManager()
    node = Node(env=env, snapshot=snapshot)
    node._lock_wallet()

    def handle_signal(*_) -> None:
        # The stop can't run in here: it prints, and Python lets no handler print while it
        # interrupts a print. Once the stop has begun, another signal changes nothing.
        if node.starting_process:
            node.stop_waits = True
        elif not node.kill_in_progress:
            sys.exit()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    try:
        node.run()
    finally:
        # Out here, since a second signal on the way into stop() would end it
        node.kill_in_progress = True
        node.stop()
        survivor = not node._all_processes_are_dead(node.processes)
        if survivor and isinstance(sys.exception(), SystemExit):
            # Whatever restarts the node must not take this for a clean stop
            sys.exit(1)


if __name__ == "__main__":
    main()

# TODO:
# - export metrics / have an easy way to monitor, Prometheus and Grafana Cloud free, node exporter
# for prod, use savings plan (strictly better alt to reserved instances)
#   - compute savings plan ec2 - r6g.xlarge $0.10 53% 3 yrs upfront / $0.14 32% 1 yr upfront
#       ∧∧∧ More flexible
#       ∨∨∨ Limited to instance family r6g - bad if using t4g, fine for either r6g or m6g
#   - ec2 instance savings pla - r6g.xlarge $0.08 62% 3 yrs upfront / $0.12 41% 1 yr upfront
# - cut max peers to save on data out costs

# Extra:
# turn off node for 10 min every 24 hrs?
# - data integrity protection
#   - shutdown / terminate instance if process fails and others continue => forces new vol
#       - perhaps implement counter so if 3 process failures in a row, terminate instance
#   - use `geth --exec '(eth?.syncing?.currentBlock/eth?.syncing?.highestBlock)*100' attach`
#       - will yield NaN if already synced or 68.512213 if syncing
# - enable swap space if need more memory w 4vCPUs
#   - disabled on host by default for ecs optimized amis
#   - also need to set swap in task def
#   - https://docs.aws.amazon.com/AmazonECS/latest/developerguide/container-swap.html
# - use trusted nodes json
#   - perhaps this https://www.ethernodes.org/tor-seed-nodes
