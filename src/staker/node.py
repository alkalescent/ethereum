"""Ethereum staking node orchestrator.

This module provides the main Node class that orchestrates the execution,
consensus, validation, and MEV-boost processes for an Ethereum staking node.
"""

from __future__ import annotations

import logging
import os
import select
import signal
import subprocess
import sys
import tempfile
from glob import glob
from random import choice
from time import sleep, time
from typing import IO, Protocol, TypedDict, runtime_checkable

from rich.console import Console
from rich.text import Text

from staker.config import (
    AWS,
    DEV,
    DOCKER,
    EPOCH,
    ETH_ADDR,
    KILL_TIME,
    MAX_LOG_BYTES,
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
    get_checkpoint,
    get_checkpoint_url,
    get_public_ip,
    try_public_ip,
)

home_dir = os.path.expanduser("~")
platform = sys.platform.lower()
console = Console(highlight=False)
print = console.print

VALIDATION_PREFIX = "(( _VALIDATION ))"
# Prysm's validator logs this when its startup checks fail, then stays up without validating.
RUNNER_FAILURE = "Could not create validator runner"
# The cause it gives when another validator signed with the same keys, or may have.
DOPPELGANGER_FAILURE = "doppelganger check"


@runtime_checkable
class ProcessStream(Protocol):
    """Protocol for process stdout streams with a prefix attribute."""

    prefix: str

    def readline(self) -> bytes: ...

    def fileno(self) -> int: ...


class PrefixedStream:
    """Wraps a stream to add a prefix, conforming to ProcessStream."""

    def __init__(self, stream: IO[bytes], prefix: str) -> None:
        self._stream = stream
        self.prefix = prefix

    def readline(self) -> bytes:
        """Read a line from the wrapped stream."""
        return self._stream.readline()

    def fileno(self) -> int:
        """Return the file descriptor, required by select.select()."""
        return self._stream.fileno()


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
        self.terminating = False
        self.processes: list[ProcessMeta] = []
        self.streams: list[ProcessStream] = []
        self.relays: list[str] = []
        self.runner_failed_at: float | None = None
        # The validator stays off while this file exists. It is beside the wallet, so
        # nothing can mount the keys without it.
        self.halt_file = f"{os.path.dirname(self.prysm_wallet_dir)}/HALTED"
        self.validator_halted = False
        self.halt_shown_at = 0.0
        self.most_recent: dict | None = None
        self.logs_file = env.get_logs_path()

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
        print(f"Running cmd: {' '.join(cmd)}")
        # The VPN's password and, in AWS, the address of the task role's keys
        secrets = ("VPN_", "AWS_")
        env = {name: os.environ[name] for name in os.environ if not name.startswith(secrets)}
        # select() sees the pipe, and a buffer would take a whole burst of lines out of it
        # for one readline(), so the rest would wait there until the process writes again.
        process = subprocess.Popen(
            cmd,
            bufsize=0,
            env=env,
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        return process

    def _execution(self) -> subprocess.Popen[bytes]:
        """Start the Geth execution client.

        Returns:
            The Geth process handle.
        """
        args = [
            "--http",
            "--http.api",
            "eth,net",
            "--state.scheme=path",
        ]

        if DEV:
            args.append("--hoodi")
        else:
            args.append("--mainnet")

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
            "--blob-storage-layout=by-epoch",
            "--http-mev-relay=http://localhost:18550",
            "--enable-backfill",
            "--enable-proposer-preprocessing",
            # experimental:
            # "--enable-state-diff", # do NOT enable, db corrupted after restart
            # disable these while debugging
            # "--enable-hashtree",
            # "--enable-experimental-attestation-pool",
            # "--enable-discovery-reboot",
            # disable these while debugging
            # DEPRECATED
            # "--enable-historical-state-representation",
        ]

        # Network-specific configuration
        network = "hoodi" if DEV else "mainnet"
        args.append(f"--{network}")

        # ChainSafe checkpoint sync (strongly recommended with weak subjectivity checkpoint)
        checkpoint_url = get_checkpoint_url(network)
        args.append(f"--checkpoint-sync-url={checkpoint_url}")
        args.append(f"--genesis-beacon-api-url={checkpoint_url}")

        # Try to fetch weak subjectivity checkpoint, but don't fail if unavailable
        try:
            checkpoint = get_checkpoint(network)
            args.append(f"--weak-subjectivity-checkpoint={checkpoint}")
        except Exception as e:
            warning = f"WARNING: Failed to fetch weak subjectivity checkpoint: {e}"
            print(Text(warning, style="bright_yellow"))

        if DOCKER:
            args.append(f"--datadir={self.prysm_data_dir}")

        p2p_host = self.env.get_p2p_host_dns(DEV)
        if p2p_host:
            args.append(f"--p2p-host-dns={p2p_host}")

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
        ]

        if DEV:
            args.append("--hoodi")
        else:
            args.append("--mainnet")

        cmd = ["validator"] + args
        return self._run_cmd(cmd)

    def _mev(self) -> subprocess.Popen[bytes]:
        """Start the MEV-Boost relay.

        Returns:
            The mev-boost process handle.
        """
        args = ["-relay-check"]
        if DEV:
            args.append("-hoodi")
        else:
            args.append("-mainnet")

        args += ["-relays", ",".join(self.relays)]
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
        os.chmod(creds_path, 0o600)
        with os.fdopen(fd, "w") as file:
            file.write(f"{vpn_user}\n{vpn_pass}")

        cfg = choice(glob("config/us*.tcp.ovpn"))
        args = ["--config", cfg, "--auth-user-pass", creds_path]
        cmd = ["openvpn"] + args
        return self._run_cmd(cmd), creds_path

    def _cleanup_creds(self, path: str | None) -> None:
        """Remove credentials file if it exists.

        Args:
            path: Path to the credentials file, or None.
        """
        if path and os.path.exists(path):
            os.unlink(path)

    def _add_process(self, process: subprocess.Popen[bytes], prefix: str) -> None:
        """Manage a process as soon as it runs, so that a stop during the start reaches it.

        Args:
            process: The started process.
            prefix: Log message prefix.
        """
        stdout = process.stdout
        assert stdout is not None
        self.processes.append({"process": process, "prefix": prefix})
        self.streams.append(PrefixedStream(stdout, prefix))

    def _wait_for_vpn(self) -> None:
        """Connect to a VPN, and wait until the public IP address has changed.

        Starts another one, indefinitely, if that takes longer than VPN_TIMEOUT seconds.
        """
        start_ip = get_public_ip()

        while True:
            vpn_process, creds_path = self._vpn()
            self._add_process(vpn_process, "xxx OPENVPN__ xxx")
            deadline = time() + VPN_TIMEOUT

            try:
                while time() < deadline:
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
            self.processes.pop()
            self.streams.pop()

    def _start(self) -> tuple[list[ProcessMeta], list[ProcessStream]]:
        """Start all node processes.

        Optionally connects to VPN first, then starts execution, consensus,
        validation, and MEV-boost processes. A halted validator stays off.

        Returns:
            Tuple of (processes list, stdout streams list).
        """
        self.processes = []
        self.streams = []
        self.runner_failed_at = None

        if VPN:
            self._wait_for_vpn()
        self._add_process(self._execution(), "<<< EXECUTION >>>")
        self._add_process(self._consensus(), "[[[ CONSENSUS ]]]")
        if self.validator_halted or os.path.exists(self.halt_file):
            self.validator_halted = True
            self._show_halt()
        else:
            self._add_process(self._validation(), VALIDATION_PREFIX)
        self._add_process(self._mev(), "+++ MEV_BOOST +++")
        return self.processes, self.streams

    def _signal_processes(self, sig: signal.Signals, prefix: str, *, hard: bool = True) -> None:
        """Send a signal to all managed processes that still run.

        Args:
            sig: The signal to send.
            prefix: Log message prefix.
            hard: If False and kill_in_progress, skip signaling.
        """
        if hard or not self.kill_in_progress:
            print(f"{prefix} all processes... [{'HARD' if hard else 'SOFT'}]")
            for meta in self.processes:
                meta["process"].send_signal(sig)

    def _interrupt(self, **kwargs) -> None:
        """Send SIGINT to all processes."""
        self._signal_processes(signal.SIGINT, "Interrupting", **kwargs)

    def _terminate(self, **kwargs) -> None:
        """Send SIGTERM to all processes."""
        self._signal_processes(signal.SIGTERM, "Terminating", **kwargs)

    def _kill(self, **kwargs) -> None:
        """Send SIGKILL to all processes."""
        self._signal_processes(signal.SIGKILL, "Killing", **kwargs)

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

    def _stream_logs(self, rstreams: list[ProcessStream]) -> list[str | None]:
        """Read and print available log lines from streams.

        Args:
            rstreams: List of ready streams to read from.

        Returns:
            List of formatted log lines.
        """
        return [self._print_line(stream.prefix, stream.readline()) for stream in rstreams]

    def _squeeze_logs(self, processes: list[ProcessMeta]) -> None:
        """Drain remaining output from all processes.

        The run loop never sees these lines, so a failed doppelganger check is looked
        for here as well.

        Args:
            processes: List of process metadata dicts.
        """
        for meta in processes:
            stream = meta["process"].stdout
            assert stream is not None
            for line in iter(stream.readline, b""):
                self._halt_on_doppelganger([self._print_line(meta["prefix"], line)])

    def _interrupt_on_error(self, logs: list[str | None]) -> bool:
        """Check for known error conditions and interrupt if found.

        Args:
            logs: List of log lines to check.

        Returns:
            True if an error was detected and interrupt sent.
        """
        for log in logs:
            if log and "Beacon backfilling failed" in log:
                self._interrupt(hard=False)
                return True
        return False

    def _halt_on_doppelganger(self, logs: list[str | None]) -> bool:
        """Halt the validator when its doppelganger check has failed.

        The check fails when another validator has signed with the same keys in the last
        three epochs. A new check passes as soon as the other one has been quiet for as
        long, and if that one then signs again, the two get the keys slashed. So the
        validator stays off until a person has deleted halt_file and restarted the node.

        Args:
            logs: List of log lines to check.

        Returns:
            True if a line reports a failed check.
        """
        for log in logs:
            if (
                log
                and log.startswith(VALIDATION_PREFIX)
                and RUNNER_FAILURE in log
                and DOPPELGANGER_FAILURE in log
            ):
                self.validator_halted = True
                try:
                    with open(self.halt_file, "w") as file:
                        file.write(f"{log}\n")
                except OSError as e:
                    # The halt then lasts only as long as this process
                    logging.exception(e)
                self._show_halt()
                return True
        return False

    def _show_halt(self) -> None:
        """Say that the validator is halted, and how to end the halt."""
        self.halt_shown_at = time()
        print(
            "[bright_red]VALIDATOR HALTED: its doppelganger check failed, so another "
            "validator may be running with the same keys. Make sure that none is, delete "
            f"{self.halt_file}, and restart the node.[/bright_red]"
        )

    def _restart_stuck_validator(self, logs: list[str | None]) -> bool:
        """Restart the validator once it has sat idle long enough after a failed start.

        When a startup check fails, Prysm's validator logs RUNNER_FAILURE and stays up
        without validating or retrying, so no process dies and the node never restarts
        it. A failed doppelganger check halts the validator instead. That check reads
        the current epoch and the two before it, so the restart waits
        VALIDATOR_RESTART_WAIT seconds for the old validator's last ones to pass.

        Args:
            logs: List of log lines to check.

        Returns:
            True if the validator was restarted.
        """
        if self.runner_failed_at is None:
            for log in logs:
                if log and log.startswith(VALIDATION_PREFIX) and RUNNER_FAILURE in log:
                    self.runner_failed_at = time()
                    print(f"Validator runner failed, restarting it in {VALIDATOR_RESTART_WAIT}s...")
                    break
        if self.runner_failed_at is None or time() - self.runner_failed_at < VALIDATOR_RESTART_WAIT:
            return False
        self._restart_validator()
        return True

    def _restart_validator(self) -> None:
        """Stop the validator, and start a new one unless it is halted.

        The other processes keep running. Sends SIGINT, waits for KILL_TIME, then sends
        SIGKILL if needed. The new process and its stream take the old ones' places in
        self.processes and self.streams, the lists the run loop reads. A halted
        validator only leaves them, and one that outlasts SIGKILL stays in them.
        """
        index = next(
            i for i, meta in enumerate(self.processes) if meta["prefix"] == VALIDATION_PREFIX
        )
        old = self.processes[index]
        process = old["process"]
        print(f"{'Stopping' if self.validator_halted else 'Restarting'} the validator...")
        for sig in (signal.SIGINT, signal.SIGKILL):
            process.send_signal(sig)
            if self._wait_for_exit([old], [self.streams[index]]):
                break
        else:
            # A stuck disk can keep a killed process alive. Draining its output would wait
            # for its end, and a new validator beside it could sign the same duties.
            print("The validator is still running after SIGKILL, trying again later...")
            self.runner_failed_at = time()
            return
        self._squeeze_logs([old])
        self.runner_failed_at = None
        if self.validator_halted:
            del self.processes[index], self.streams[index]
            return

        new = self._validation()
        stdout = new.stdout
        assert stdout is not None
        self.processes[index] = {"process": new, "prefix": VALIDATION_PREFIX}
        self.streams[index] = PrefixedStream(stdout, VALIDATION_PREFIX)

    def _poll_processes(self, processes: list[ProcessMeta]):
        """Generate poll results for all processes.

        Args:
            processes: List of process metadata dicts.

        Yields:
            True for each dead process, False for running.
        """
        return (meta["process"].poll() is not None for meta in processes)

    def _all_processes_are_dead(self, processes: list[ProcessMeta]) -> bool:
        """Check if all processes have terminated.

        Args:
            processes: List of process metadata dicts.

        Returns:
            True if all processes are dead.
        """
        return all(self._poll_processes(processes))

    def _any_process_is_dead(self, processes: list[ProcessMeta]) -> bool:
        """Check if any process has terminated.

        Args:
            processes: List of process metadata dicts.

        Returns:
            True if any process is dead.
        """
        return any(self._poll_processes(processes))

    def _wait_for_exit(self, processes: list[ProcessMeta], streams: list[ProcessStream]) -> bool:
        """Wait up to KILL_TIME for processes to end, and print what they write.

        A process whose pipe is full waits for a reader, so without one it can't end.

        Args:
            processes: List of process metadata dicts.
            streams: Their streams.

        Returns:
            True if all processes are dead.
        """
        streams = list(streams)
        start = time()
        while not self._all_processes_are_dead(processes) and time() - start < KILL_TIME:
            for stream in select.select(streams, [], [], 1)[0]:
                # All that the pipe holds. readline() would wait for the end of a line.
                output = os.read(stream.fileno(), 2**16)
                if not output:
                    streams.remove(stream)
                for line in output.splitlines():
                    self._halt_on_doppelganger([self._print_line(stream.prefix, line)])
        return self._all_processes_are_dead(processes)

    def _handle_gracefully(self, processes: list[ProcessMeta], *, hard: bool) -> None:
        """Gracefully stop all processes with escalating signals.

        Sends SIGINT, waits for KILL_TIME, escalates to SIGTERM,
        waits again, then SIGKILL if needed.

        Args:
            processes: List of process metadata dicts.
            hard: Whether this is a hard stop (ignores kill_in_progress).
        """
        # Send SIGINT first for graceful shutdown
        self._interrupt(hard=hard)
        if not self._wait_for_exit(processes, self.streams):
            self._terminate(hard=hard)
        if not self._wait_for_exit(processes, self.streams):
            self._kill(hard=hard)
        # Log rest of output
        self._squeeze_logs(self.processes)

    def run(self) -> None:
        """Run the staking node main loop.

        Manages snapshot updates, starts all processes, monitors output,
        and handles restarts when needed.
        """
        if self.env.should_manage_snapshots():
            terminate = self.snapshot.update()
            if terminate:
                self.terminating = True
                self.snapshot.terminate()
                while self.terminating:
                    print("Waiting for stale EC2 instance to terminate...")
                    sleep(5)

        while True:
            self.most_recent = self.snapshot.backup()
            self.relays = self.booster.get_relays()
            processes, streams = self._start()
            started_at = time()
            sent_interrupt = False
            error_interrupt = False

            while True:
                # The checks below also run while no client writes anything
                rstreams, _, _ = select.select(streams, [], [], 1)
                backup_is_recent = not self.snapshot.is_older_than(self.most_recent, SNAPSHOT_DAYS)
                if not backup_is_recent and not sent_interrupt:
                    print("Pausing node to initiate snapshot.")
                    self._interrupt(hard=False)
                    sent_interrupt = True

                logs = self._stream_logs(rstreams)
                error_interrupt = self._interrupt_on_error(logs) or error_interrupt
                if self._halt_on_doppelganger(logs):
                    self._restart_validator()
                elif self.validator_halted:
                    if time() - self.halt_shown_at >= EPOCH:
                        self._show_halt()
                elif not (sent_interrupt or error_interrupt):
                    self._restart_stuck_validator(logs)
                if self._any_process_is_dead(processes):
                    break

            uptime = time() - started_at
            self._handle_gracefully(self.processes, hard=False)
            if uptime < RESTART_WAIT:
                print(f"A client ended soon after the start, restarting in {RESTART_WAIT}s...")
                sleep(RESTART_WAIT)

    def stop(self) -> None:
        """Stop the node gracefully and exit.

        Handles graceful shutdown, creates final snapshot if draining,
        then exits the process. A second signal changes nothing.
        """
        if self.kill_in_progress:
            return
        self.kill_in_progress = True
        self._handle_gracefully(self.processes, hard=True)
        print("Node stopped")
        if (
            self.env.should_manage_snapshots()
            and self.snapshot.instance_is_draining()
            and not self.terminating
        ):
            self.snapshot.force_create()
            self.snapshot.update()
        exit(0)


def main() -> None:
    """Entry point for the staking node."""
    env = AWSEnvironment() if AWS else LocalEnvironment()
    snapshot = Snapshot() if AWS else NoOpSnapshotManager()
    node = Node(env=env, snapshot=snapshot)

    def handle_signal(*_) -> None:
        node.stop()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    node.run()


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
