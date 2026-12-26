"""Tests for the duplicate guard of a whole node, from the validator's check to the halt.

Prysm's validator asks its beacon node if someone else signs with its keys, and the node reads
the answer in the validator's log. The other tests give the node lines that they hold
themselves. Here the lines come from a validator: from Prysm's own if PRYSM_VALIDATOR names its
program, as .github/workflows/guard.yml does in the image, and from a stand-in otherwise.

All the rest is a stand-in as well, chain included, and stays on this machine. The keys are the
first two that Ethereum's client teams share for tests
(https://github.com/ethereum/eth2.0-pm/tree/master/interop/mocked_start). The image has no
pytest, so this file needs nothing but Python and the node.
"""

import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from pathlib import Path

from guard.chain import Chain

import staker

GUARD = Path(__file__).parent / "guard"
PRYSM = os.environ.get("PRYSM_VALIDATOR")
VALIDATOR = [PRYSM] if PRYSM else [sys.executable, str(GUARD / "validator.py")]
KEY, ADDED_KEY = (
    "0xa99a76ed7796f7be22d5b7e85deeb7c5677e88e511e0b337618f8c4eb61349b4bf2d153f649f7b53359fe8b94a38e44c",
    "0xb89bebc699769726a318c8e9971bd3171297c61aea4a6578a7a4f94b547dcba5bac16a89108b6b6a1fe3695d1a874a0b",
)
# Mainnet with a slot every second, and with its forks up to Fulu in effect from the start.
# Under another name, Prysm would refuse mainnet's fork versions.
CHAIN_CONFIG = """\
PRESET_BASE: 'mainnet'
CONFIG_NAME: 'mainnet'
SECONDS_PER_SLOT: 1
ALTAIR_FORK_EPOCH: 0
BELLATRIX_FORK_EPOCH: 0
CAPELLA_FORK_EPOCH: 0
DENEB_FORK_EPOCH: 0
ELECTRA_FORK_EPOCH: 0
FULU_FORK_EPOCH: 0
"""
WAIT = "exec /bin/sleep 600"
# The node's flags name a network and a wallet, and these replace both
RUN_VALIDATOR = """
echo $$ >> {starts}
for flag; do
    shift
    [ "$flag" = --hoodi ] || set -- "$@" "$flag"
done
exec {command} "$@" {flags}
"""


class TestGuard(unittest.TestCase):
    """Each test has a node, a chain and a home folder of its own."""

    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.chain = self.enterContext(Chain([KEY]))
        self.addCleanup(self.chain.shutdown)
        self.keys = self.home / "keys"
        self.keys.write_text(f"{KEY}\n")
        self.starts = self.home / "starts"
        self.output = self.home / "output"
        wallets = "Library/Eth2Validators" if sys.platform == "darwin" else ".eth2validators"
        self.halt_file = self.home / wallets / "HALTED"
        self.halt_file.parent.mkdir(parents=True)
        self.write_programs()

    def write_programs(self) -> None:
        """Write the four programs that the node starts, the only ones that it can find."""
        config = self.home / "chain.yaml"
        config.write_text(CHAIN_CONFIG)
        flags = [
            f"--datadir={self.home / 'validator'}",
            f"--chain-config-file={config}",
            f"--beacon-rest-api-provider={self.chain.url}",
            f"--validators-external-signer-url={self.chain.url}",
            f"--validators-external-signer-key-file={self.keys}",
        ]
        validator = RUN_VALIDATOR.format(
            starts=self.starts, command=shlex.join(VALIDATOR), flags=shlex.join(flags)
        )
        programs = {"geth": WAIT, "beacon-chain": WAIT, "mev-boost": WAIT, "validator": validator}
        folder = self.home / "bin"
        folder.mkdir()
        for name, script in programs.items():
            (folder / name).write_text(f"#!/bin/sh\n{script}\n")
            (folder / name).chmod(0o755)

    def start_node(self) -> None:
        """Start a node that can reach no wallet, no other program and no network."""
        env = {
            "HOME": str(self.home),
            "PATH": str(self.home / "bin"),
            "PYTHONPATH": str(Path(staker.__path__[0]).parent),
            "DEPLOY_ENV": "dev",
            "ETH_ADDR": f"0x{0:040}",
        }
        with self.output.open("wb") as output:
            self.node = subprocess.Popen(
                [sys.executable, str(GUARD / "run_node.py")], env=env, stdout=output, stderr=output
            )
        self.addCleanup(self.stop_node)

    def stop_node(self) -> None:
        self.node.send_signal(signal.SIGINT)
        self.node.wait(timeout=60)

    def wait_for(self, what: str, happened: Callable[[], bool], seconds: int = 60) -> None:
        end = time.monotonic() + seconds
        while not happened():
            if time.monotonic() > end or self.node.poll() is not None:
                self.fail(f"No {what}. The node's last words:\n{self.output.read_text()[-3000:]}")
            time.sleep(0.1)

    def validators(self) -> list[int]:
        """Return the process id of each validator that the node has started."""
        return [int(pid) for pid in self.starts.read_text().split()] if self.starts.exists() else []

    def assert_halt(self, reason: str, seconds: int = 60) -> None:
        """Wait for a halt, and see that it lasts while the other clients run on."""
        self.wait_for("halt", self.halt_file.exists, seconds)
        self.assertIn(reason, self.halt_file.read_text())
        shown = self.output.read_text().count("VALIDATOR HALTED")
        self.wait_for(
            "repeated notice",
            lambda: self.output.read_text().count("VALIDATOR HALTED") > shown + 2,
        )
        [validator] = self.validators()
        with self.assertRaises(ProcessLookupError):
            os.kill(validator, 0)

    def test_a_duplicate_at_the_start_halts_the_validator(self) -> None:
        self.chain.signing_elsewhere = {KEY}
        self.start_node()

        self.assert_halt("Duplicate instances exists in the network")

        self.assertFalse(self.chain.asked("/duties/"))
        self.assertFalse(self.chain.asked("/sign/"))

    def test_a_duplicate_of_a_key_that_is_added_later_halts_the_validator(self) -> None:
        self.start_node()
        self.wait_for("first duties", lambda: self.chain.asked("/duties/"))
        self.assertFalse(self.halt_file.exists())

        self.chain.validators.append(ADDED_KEY)
        self.chain.signing_elsewhere = {ADDED_KEY}
        new_keys = self.home / "new"
        new_keys.write_text(f"{KEY}\n{ADDED_KEY}\n")
        new_keys.replace(self.keys)

        self.assert_halt("Doppelganger detected for reloaded key", seconds=300)

    def test_a_check_without_an_answer_halts_nothing(self) -> None:
        """The validator ends, and the node starts its clients until a check passes."""
        self.chain.can_check = False
        self.start_node()
        self.wait_for("second start", lambda: len(self.validators()) > 1)
        self.assertFalse(self.chain.asked("/duties/"))

        self.chain.can_check = True
        self.wait_for("duties", lambda: self.chain.asked("/duties/"))

        self.assertFalse(self.halt_file.exists())
        os.kill(self.validators()[-1], 0)  # It runs


if __name__ == "__main__":
    unittest.main()
