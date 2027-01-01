"""Wake-on-LAN utility for the Ethereum staking server."""

import os
import socket

from dotenv import find_dotenv, load_dotenv


def send_magic_packet(mac: str, ip_address: str) -> None:
    """Wake a machine: six bytes of FF, then its MAC address 16 times, to UDP port 9."""
    address = bytes.fromhex(mac.replace(":", "").replace("-", "").replace(".", ""))
    if len(address) != 6:
        raise ValueError("A MAC address has 12 hexadecimal digits")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(b"\xff" * 6 + address * 16, (ip_address, 9))


load_dotenv(find_dotenv("config.env"))

send_magic_packet(os.environ["MAC_ADDR"], ip_address="eth.machine.one")
