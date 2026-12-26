"""A stand-in for Prysm's validator, as far as the duplicate guard goes.

It takes the same flags, makes the same calls to the beacon node, and says the same in its
log. Prysm's own waits three epochs before it judges a key that is added later.
"""

import json
import signal
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

FLAGS = dict(arg.lstrip("-").partition("=")[::2] for arg in sys.argv[1:])
KEYS = Path(FLAGS["validators-external-signer-key-file"])


def ask(path: str, body: object = None) -> dict:
    """Return the beacon node's answer."""
    content = None if body is None else json.dumps(body).encode()
    request = Request(f"{FLAGS['beacon-rest-api-provider']}/eth/v1{path}", content)
    with urlopen(request, timeout=10) as answer:
        return json.load(answer)


def duplicates(keys: list[str], epochs: range) -> list[str]:
    """Return those of the keys that signed in these epochs."""
    states = ask("/beacon/states/head/validators", {"ids": keys, "statuses": []})["data"]
    names = {state["index"]: state["validator"]["pubkey"] for state in states}
    answers = [ask(f"/validator/liveness/{epoch}", list(names))["data"] for epoch in epochs]
    return sorted({names[key["index"]] for answer in answers for key in answer if key["is_live"]})


def check_at_the_start(keys: list[str], epoch: int) -> str:
    """Return what keeps the validator from starting, or an empty string."""
    try:
        found = duplicates(keys, range(epoch - 1, epoch + 1))
    except HTTPError as e:
        return f"doppelganger check request to beacon node failed: {e}"
    reason = "Duplicate instances exists in the network for validator keys"
    return f"{reason}: [{' '.join(found)}]" if found else ""


def main() -> None:
    signal.signal(signal.SIGINT, lambda *_: sys.exit())
    ask("/beacon/genesis")
    epoch = int(ask("/node/syncing")["data"]["head_slot"]) // 32
    keys = KEYS.read_text().split()
    guarded = "enable-doppelganger" in FLAGS
    if guarded and (reason := check_at_the_start(keys, epoch)):
        failure = (
            "Could not create validator runner error=could not succeed with doppelganger check"
        )
        print(f"ERROR client: {failure}: {reason}")
        return
    while True:
        ask(f"/validator/duties/attester/{epoch}", keys)
        added = [key for key in KEYS.read_text().split() if key not in keys]
        for key in duplicates(added, range(epoch, epoch + 1)) if guarded and added else []:
            message = "Doppelganger detected for reloaded key; key remains excluded from duties"
            print(f"ERROR client: {message} pubkey={key[:14]}", flush=True)
        keys += added
        time.sleep(0.2)


if __name__ == "__main__":
    main()
