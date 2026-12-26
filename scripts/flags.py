#!/usr/bin/env python3
"""Fail the image build if node.py passes a flag that a client does not know.

With --help a client reads its flags, prints its help, and ends, so this starts none of them.
Prysm's programs end with 0 even after an unknown flag, so what a client prints decides.
"""

import subprocess
import sys
from itertools import product
from unittest.mock import MagicMock

from staker import node
from staker.node import Node

CLIENTS = (Node._execution, Node._consensus, Node._validation, Node._mev)
# Their flags are only passed with the settings, which a build does not have
node.BUILDER_URLS = "https://builder.example"
node.BUILDER_MAX_PAYMENT = "1"


def complaint(cmd: list[str]) -> str:
    """Return what a client says against its flags, or an empty string."""
    result = subprocess.run([*cmd, "--help"], capture_output=True, text=True, timeout=60)
    lines = (result.stdout + result.stderr).splitlines()
    refusal = next((line for line in lines if "Incorrect Usage" in line), "")
    return refusal or (f"exit code {result.returncode}" if result.returncode else "")


for network, client in product(("mainnet", "hoodi"), CLIENTS):
    cmd = client(MagicMock(network=network, relays=["relay"], _run_cmd=lambda cmd: cmd))
    if found := complaint(cmd):
        sys.exit(f"{cmd[0]} on {network}: {found}")
    if not complaint([cmd[0], "--no-such-flag"]):
        sys.exit(f"{cmd[0]} takes a flag that does not exist")
    print(f"{cmd[0]} knows its flags on {network}")
