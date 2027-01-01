"""Utility functions for the Ethereum staking node."""

import re
from ipaddress import ip_address
from time import sleep
from urllib.request import Request, urlopen

import requests
from rich.text import Text

from staker.config import LOG_STYLES

# IP check domains with failover
IP_CHECK_DOMAINS: list[str] = ["4.ident.me", "4.tnedi.me"]

# Log keywords, longest first, so a keyword inside a longer one (WARN in
# WARNING) never matches on its own
LOG_PATTERN: re.Pattern[str] = re.compile(
    "|".join(re.escape(key) for key in sorted(LOG_STYLES, key=len, reverse=True))
)


def try_public_ip() -> str | None:
    """Ask each domain in IP_CHECK_DOMAINS once for the current public IP address.

    Logs failures to console.

    Returns:
        The address, or None if no domain answered with one.
    """
    for domain in IP_CHECK_DOMAINS:
        try:
            response = requests.get(f"https://{domain}", timeout=5)
            response.raise_for_status()
            return str(ip_address(response.text.strip()))
        except (requests.exceptions.RequestException, ValueError) as e:
            print(f"No IP address from {domain}: {e}")
    return None


def get_public_ip() -> str:
    """Get the current public IP address, trying every second until there is one.

    Returns:
        The public IP address as a string.
    """
    while (address := try_public_ip()) is None:
        sleep(1)
    return address


def is_in_sync() -> bool:
    """Ask the beacon node whether it and Geth follow the chain, and print why they don't.

    Its /eth/v1/node/health isn't enough: that one also reports a success while the node is
    behind, and while the head stands still, as after a fork that the clients don't know.

    Returns:
        True if they do.
    """
    try:
        response = requests.get("http://127.0.0.1:3500/eth/v1/node/syncing", timeout=10)
        response.raise_for_status()
        state = response.json()["data"]
        # A head that is two epochs of 32 slots old stands still
        behind = int(state["sync_distance"]) >= 2 * 32
        if behind or state["is_syncing"] or state["is_optimistic"] or state["el_offline"]:
            print(f"No ping, since the node isn't in sync: {state}")
            return False
    except Exception as e:
        print(f"No ping, since the beacon node gave no answer: {type(e).__name__}")
        return False
    return True


def ping(url: str) -> None:
    """Request an address if the node is in sync, and drop the answer.

    A failure prints only its kind, since the text of an error can have the address. The
    requests library can log it too, in a warning, so this uses Python's own.

    Args:
        url: The address, which must not be in the log.
    """
    if not is_in_sync():
        return
    try:
        # Some services refuse the library's own agent
        with urlopen(Request(url, headers={"User-Agent": "staker"}), timeout=10):
            pass
    except Exception as e:
        print(f"The ping failed: {type(e).__name__}")


def colorize_log(text: str) -> Text:
    """Style the keywords in log text for the Rich console.

    One pass finds them, so a keyword is never styled twice or split by a shorter one.
    Rich prints a Text as it is. In a string it would read brackets as markup, drop
    some, and raise an error for others.

    Args:
        text: The log line to colorize.

    Returns:
        The text with its keywords styled.
    """
    styled = Text(text)
    for match in LOG_PATTERN.finditer(text):
        styled.stylize(LOG_STYLES[match.group(0)], *match.span())
    return styled


def get_checkpoint_url(network: str) -> str:
    """Get the ChainSafe checkpoint sync URL for a network.

    Args:
        network: Network name ('hoodi' or 'mainnet').

    Returns:
        The ChainSafe beacon state URL for the network.
    """
    return f"https://beaconstate-{network}.chainsafe.io"


def get_checkpoint(network: str) -> str:
    """Fetch the current weak subjectivity checkpoint from ChainSafe.

    Args:
        network: Network name ('hoodi' or 'mainnet').

    Returns:
        Checkpoint in block_root:epoch format.
    """
    url = f"{get_checkpoint_url(network)}/eth/v1/beacon/states/finalized/finality_checkpoints"
    response = requests.get(url, timeout=30)
    response.raise_for_status()
    data = response.json()
    finalized = data["data"]["finalized"]
    return f"{finalized['root']}:{finalized['epoch']}"
