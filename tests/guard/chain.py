"""A stand-in for a validator's beacon node and remote signer, on this machine alone.

It answers what Prysm's validator asks on its way to its duties, in the form of the Beacon API
(https://ethereum.github.io/beacon-APIs/). The chain is made up, with a slot every second and
no duties for anyone, and the stand-in signs nothing.
"""

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

EPOCH = 32  # Seconds, at a slot a second
PAST_EPOCHS = 10  # Prysm's check looks at the last epochs, but not at a chain's first ones
ROOT = "0x" + "11" * 32
NEVER = str(2**64 - 1)


class Chain(ThreadingHTTPServer):
    """The chain, whose state a test can change at any time."""

    def __init__(self, validators: list[str]) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.validators = validators  # Their public keys. Each one's index is its place.
        self.signing_elsewhere: set[str] = set()
        self.can_check = True
        self.requests: list[str] = []
        self.genesis = int(time.time()) - PAST_EPOCHS * EPOCH
        self.url = f"http://127.0.0.1:{self.server_port}"
        Thread(target=self.serve_forever, daemon=True).start()

    def asked(self, part: str) -> bool:
        """Say if any request had this part in its path."""
        return any(part in path for path in self.requests)

    def state(self, index: int) -> dict:
        """Return a validator as active since the first epoch."""
        validator = {
            "pubkey": self.validators[index],
            "withdrawal_credentials": ROOT,
            "effective_balance": "32000000000",
            "slashed": False,
            "activation_eligibility_epoch": "0",
            "activation_epoch": "0",
            "exit_epoch": NEVER,
            "withdrawable_epoch": NEVER,
        }
        state = {"index": str(index), "balance": "32000000000", "status": "active_ongoing"}
        return state | {"validator": validator}

    def answer(self, path: str, body: bytes) -> tuple[int, dict]:
        """Return the status and the JSON of the answer to a request."""
        head = int(time.time()) - self.genesis
        epochs = {"epoch": str(head // EPOCH), "root": ROOT}
        data: object = None
        match path.strip("/").split("/")[2:]:
            case ["node", "health"] | ["validator", _]:
                return 200, {}
            case ["node", "syncing"]:
                data = {"head_slot": str(head), "sync_distance": "0", "is_syncing": False}
                data |= {"is_optimistic": False, "el_offline": False}
            case ["beacon", "genesis"]:
                data = {"genesis_time": str(self.genesis), "genesis_validators_root": ROOT}
                data |= {"genesis_fork_version": "0x00000000"}
            case ["beacon", "states", _, "validators"]:
                wanted = json.loads(body)["ids"]
                keys = enumerate(self.validators)
                data = [self.state(i) for i, key in keys if key in wanted or str(i) in wanted]
            case ["beacon", "states", _, "finality_checkpoints"]:
                names = ("previous_justified", "current_justified", "finalized")
                data = dict.fromkeys(names, epochs)
            case ["beacon", "headers", _]:
                block = {"slot": str(head), "proposer_index": "0", "parent_root": ROOT}
                message = block | {"state_root": ROOT, "body_root": ROOT}
                header = {"message": message, "signature": "0x" + "00" * 96}
                data = {"root": ROOT, "canonical": True, "header": header}
            case ["validator", "liveness", _]:
                if not self.can_check:
                    return 500, {"code": 500, "message": "The stand-in cannot check"}
                keys = {i: self.validators[int(i)] for i in json.loads(body)}
                data = [
                    {"index": i, "is_live": k in self.signing_elsewhere} for i, k in keys.items()
                ]
            case ["validator", "duties", _, _] | ["beacon", "states", _, "committees"]:
                data = []
            case _:
                return 404, {"code": 404, "message": "The stand-in has no answer"}
        return 200, {"data": data, "dependent_root": ROOT, "execution_optimistic": False}


class Handler(BaseHTTPRequestHandler):
    """One connection to the chain."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        """Print nothing, since a test shows the node's log."""

    def do_GET(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path.partition("?")[0]
        assert isinstance(self.server, Chain)
        self.server.requests.append(path)
        if path.endswith("/events"):
            return self.stream()
        status, answer = self.server.answer(path, body)
        content = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    do_POST = do_GET

    def stream(self) -> None:
        """Keep the stream of events open, with no event in it."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            while True:
                self.wfile.write(b":\n\n")
                time.sleep(1)
        except OSError:
            self.close_connection = True
