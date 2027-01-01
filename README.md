# Ethereum Staking Node

[![PyPI version](https://img.shields.io/pypi/v/staker.svg)](https://pypi.org/project/staker/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

An Ethereum validator node: **Geth** (execution), **Prysm** (consensus), and **MEV-Boost** in one Docker container, on a machine of your own or on AWS ECS.

## 🏗️ Architecture

```mermaid
graph TB
    subgraph Docker["Docker Container"]
        subgraph Node["staker.node (Process Orchestrator)"]
            Geth["Geth<br/>(Execution)"]
            Beacon["Beacon Chain<br/>(Consensus)"]
            Validator["Validator"]
            MEV["MEV-Boost"]
            VPN["VPN<br/>(optional)"]
        end
    end
    
    subgraph AWS["AWS (optional)"]
        ECS["ECS (EC2 Mode)"]
        EBS["EBS Volume"]
        Snapshot["EBS Snapshots"]
        SSM["SSM Parameter Store"]
        ASG["Auto Scaling Group"]
    end
    
    subgraph External["External"]
        Relays["MEV Relays"]
        Peers["P2P Network"]
    end
    
    Docker --> ECS
    ECS --> EBS
    Node --> Snapshot
    Node --> SSM
    MEV --> Relays
    Geth --> Peers
    Beacon --> Peers
    ASG --> ECS
```

## 💖 Support

Love this tool? Your support means the world! ❤️

<table align="center">
  <tr>
    <th>Currency</th>
    <th>Address</th>
    <th>QR</th>
  </tr>
  <tr>
    <td><strong>₿ BTC</strong></td>
    <td><code>bc1qwn7ea6s8wqx66hl5rr2supk4kv7qtcxnlqcqfk</code></td>
    <td><img src="assets/qr_btc.png" width="80" /></td>
  </tr>
  <tr>
    <td><strong>Ξ ETH</strong></td>
    <td><code>0x7cdB1861AC1B4385521a6e16dF198e7bc43fDE5f</code></td>
    <td><img src="assets/qr_eth.png" width="80" /></td>
  </tr>
  <tr>
    <td><strong>ɱ XMR</strong></td>
    <td><code>463fMSWyDrk9DVQ8QCiAir8TQd4h3aRAiDGA8CKKjknGaip7cnHGmS7bQmxSiS2aYtE9tT31Zf7dSbK1wyVARNgA9pkzVxX</code></td>
    <td><img src="assets/qr_xmr.png" width="80" /></td>
  </tr>
  <tr>
    <td><strong>◈ BNB</strong></td>
    <td><code>0x7cdB1861AC1B4385521a6e16dF198e7bc43fDE5f</code></td>
    <td><img src="assets/qr_bnb.png" width="80" /></td>
  </tr>
</table>

## 📦 Installation

### From Source

```bash
git clone https://github.com/alkalescent/ethereum.git
cd ethereum
make install
```

### PyPI

```bash
uv pip install staker
```

The package holds only the program that starts the clients. It needs `geth`, `beacon-chain`, `validator`, and `mev-boost` on the `PATH`, which the Docker image has.

## 📁 Project Structure

```
src/staker/
├── config.py       # Configuration constants and relay lists
├── environment.py  # Runtime abstraction (AWS vs local)
├── mev.py          # MEV relay selection and health checking
├── node.py         # Main orchestrator, starts and monitors processes
├── snapshot.py     # EBS snapshot management for persistence
└── utils.py        # Utility functions (IP check, log coloring)
```

## ✅ Prerequisites

- [uv](https://docs.astral.sh/uv/) (Python package manager)
- Docker
- Python 3.11+
- AWS CLI, only for `make deploy`

## ⚙️ Configuration

### Environment Variables

| Variable | Description | Required |
|----------|-------------|----------|
| `DEPLOY_ENV` | `dev` is the Hoodi testnet, and any other value is Mainnet. The image sets it (`prod` with `make build`) | ✅ |
| `ETH_ADDR` | Fee recipient address | ✅ |
| `AWS` | Set to `true` when running on AWS | ❌ |
| `DOCKER` | Set to `true` when running in container | ❌ |
| `VPN` | Set to `true` to connect to a VPN first. Needs `VPN_USER`, `VPN_PASS`, and an image with the VPN's files, as `make build` makes it | ❌ |
| `PING_URL` | Address that the node pings while it is well (see Outside Notice). Without one, it sends nothing | ❌ |
| `BUILDER_URLS` | Builders and relays, separated by commas, that the validator asks for bids after the Gloas fork (see MEV Relays). Without one, it asks none | ❌ |
| `BUILDER_MAX_PAYMENT` | How much of a payment that they only promise counts in a bid, in Gwei. Without it, none of it does | ❌ |

`make run` takes `ETH_ADDR` from `config.env`, a file beside the `Makefile` that git ignores, and uses no VPN. To use one, add `VPN_USER` and `VPN_PASS` to the file and start the node with `scripts/run.sh`. Both need `/dev/net/tun` on the Docker host.

### Network Ports

| Port | Protocol | Purpose |
|------|----------|---------|
| 30303 | TCP/UDP | Geth P2P |
| 13000 | TCP/UDP | Prysm P2P |
| 12000 | UDP | Prysm peer discovery |

`make run` publishes them. Behind a home router, forward them to the machine as well: without that, the node only has the peers that it finds and calls itself.

## 🛠️ Development

```bash
make install   # Install dependencies
make lint      # Run linting
make type      # Run type checking
make format    # Format code
make test      # Run tests
make cov       # Run tests with coverage
make build     # Build Docker image (Mainnet, amd64)
make run       # Run Docker container
make kill      # Stop container gracefully
make deploy    # Deploy to AWS (DEPLOY_ENV=dev by default)
```

### Home Server Scripts

These are for a node on a machine at home. Each runs by hand, and the image has none of them.

| Script | Purpose |
|--------|---------|
| `backup.sh` | Copies `~/.ethereum` and `~/.eth2` to drive `D:` from WSL. Stop the node first. The wallet folder, `~/.eth2validators`, is not in the copy |
| `restore.sh` | Copies both back over the ones in the home folder. Stop the node first |
| `sync.sh` | Prints how much of the chain Geth has, in percent, from the running container. It prints `NaN` once Geth is in sync |
| `ddns.py` | Points a host name's A record in Route 53 at the public IP address of this network, once an hour until it is stopped. Needs `HOSTED_ZONE` in `config.env` and AWS credentials |
| `wol.py` | Wakes the server over the network. Needs `MAC_ADDR` in `config.env` |
| `exec.sh` | Notes on `ddns.py` as a Windows service. It runs nothing |

Without Docker, `~/.eth2` also holds the validator's record of what it has signed. `restore.sh` then replaces that record with an older one, and a validator that starts with it can sign twice. With `make run`, the record is in `~/.eth2validators/db`, which neither script touches.

The two Python scripts import a package that `uv.lock` does not hold:

```bash
uv run --with python-dotenv python scripts/ddns.py
uv run --with python-dotenv python scripts/wol.py
```

## 🔄 Dependencies

[Renovate](https://docs.renovatebot.com/) keeps the packages, the GitHub Actions, and the image's base, geth, Prysm, and uv installer current. `.github/workflows/renovate.yml` runs it daily, after each run that passes on one of its branches, and on dispatch. It uses a GitHub App's token (the secrets `RENOVATE_APP_ID` and `RENOVATE_APP_PRIVATE_KEY`), and ends with a notice until both exist. `renovate.json` holds the rules:

- **Schedule**: pull requests open on the 1st of the month (UTC), geth's and Prysm's on any day, since the release for a hard fork can come out days before it. All of them rebase and merge on any day
- **Release Age**: a release waits 7 days, also in a lock refresh (`exclude-newer` in `pyproject.toml`)
- **Renovate Merges**: minor, patch, and digest updates of the packages, the Actions, and uv in one pull request, and the monthly `uv.lock` refresh, each once every check passes
- **A Person Merges**: geth and Prysm, each after a read of its release notes, since a release can change the flags the node passes. Also majors, Python's next minor, and the Ubuntu base image
- **MEV-Boost**: no pull request. `make update` takes the latest release of all three clients, and writes the hashes that a new MEV-Boost needs in `mev-boost.sha256`. On any branch but `master` or `main`, it also commits and pushes the result
- **Lock Refresh**: the packages `pyproject.toml` names without a version (boto3, requests, and rich among them) get no pull request of their own, and move here with everything they bring in
- **Checks**: Test, and a build of the image that is pushed nowhere, and that fails if a client does not know a flag that the node passes. The jobs that hold a write token or PyPI access skip Renovate's branches
- **Releases**: an update's commit holds `[skip release]`, so merging it publishes no version. Those of geth and Prysm go without it, so that a node can get the new client with a version. Security updates need the repository's Dependabot alerts on

## ⚡ MEV Relays

The node connects to multiple MEV relays for optimal block building:

**Mainnet**: Flashbots, Ultra Sound, bloXroute, Aestus, Agnostic, Titan, Wenmerge

**Hoodi**: Flashbots, Aestus, bloXroute, Titan

Before each start of MEV-Boost, while the other clients already start, the node tests all of them and leaves out those that fail a request. With a VPN the tests go through it, as MEV-Boost's own requests do. Among six or more, it also leaves out one that takes much longer than the others. If fewer than two pass, it uses all of them.

### Gloas Fork

The Gloas fork is set for 2027-01-26, 14:40:23 UTC, on mainnet. From then on, the beacon node gets builders' bids over the network, and MEV-Boost and the relays above have no more part in a block. The node needs no setting for this.

Two optional settings let builders and relays bid directly as well, as [Prysm's guide](https://prysm.offchainlabs.com/docs/validators/builders/) describes:

- `BUILDER_URLS` names the ones that the validator asks for bids.
- `BUILDER_MAX_PAYMENT` is how much of a payment that they only promise counts in a bid, in Gwei. Without it, only the payment that the chain guarantees counts, and their bids may lose to the node's own block. With it, you rely on them to pay, as with MEV-Boost before the fork.

The validator does not start with a value that Prysm refuses, such as a list that names a builder twice.

## 🛑 Validator Halt

Each time the validator starts, Prysm's doppelganger check looks for another validator that signed with the same keys in the last three epochs. A key that is added later is checked before its first duty. If a check finds one for any key, the node stops the validator for all of them, keeps the other clients running, and writes a `HALTED` file beside the wallet folder (`~/.eth2validators/HALTED` with `make run`). The validator then stays off, through restarts as well, until you:

1. Make sure that no other validator runs with the same keys.
2. Delete the `HALTED` file as root: `sudo rm ~/.eth2validators/HALTED`.
3. Restart the node with `make kill` and `make run`.

While the log says `Could not write` about that file, any restart ends the halt, so do step 1 first.

A check can also end without an answer, for example when the beacon node ends. That halts nothing: the validator ends before it signs, the node starts its clients again, and the check runs again.

The node also locks the file `NODE_LOCK` in that folder. A second node with the same folder ends with an error before it starts a client. So does a new node while a client of the last one still runs. The lock can't see a node on another machine, or one with its own copy of the keys. Some shared folders know no locks: the log then says `Could not lock`, and the lock does not stop a second node.

### First Start

**Wait 26 minutes between the end of the old node and the start of the new version.** The first start of v0.6.1 or later finds the validator's database folder, `~/.eth2validators/db`, empty. The check then takes the last attestations of your own old node for another validator's, and the node halts the validator, unless four epochs have passed since. The same holds for any other start with that folder empty.

1. Check that `versions.env` names no older Geth or Prysm than the old node runs. An older client may not read a newer one's database.
2. Build the new version while the old node still runs: `make build`.
3. Stop the old node: `make kill`.
4. **Wait 26 minutes** (four epochs).
5. Start the new version: `make run`.

An ordinary restart needs no wait. The database protects the keys from signing twice, and the check skips keys that it shows as active in the last epochs.

### Manual Halt

To halt the validator yourself, make the file: `sudo touch ~/.eth2validators/HALTED`. The node then stops the validator at once and keeps the other clients running. The three steps of a halt end this one too.

## 🔔 Outside Notice

The node can't report that its own machine is off, so a service outside can do it. With an address in `PING_URL`, the node requests that address every five minutes while all its clients run, the validator isn't halted, the beacon node says that it and Geth are in sync, and the chain counts the validator's attestations. The service tells you when the pings stop. To set it up:

1. Make a free account with a service that watches for missed pings. It may call them heartbeats, or cron job monitoring.
2. Add a check there with a period of 5 minutes and a grace time of 15 minutes, and choose how it tells you.
3. Add the check's address to `config.env`, in quotes: `PING_URL="https://..."`. Keep it private, since anyone who has it can send pings in the node's place.
4. Restart the node with `make kill` and `make run`.
5. Look at the check after ten minutes. It must show a ping. While the node still catches up, its log says `No ping`, so look again later. A service can accept a wrong address without an error, and may warn only after a first ping.

A notice of missed pings usually means one of these:

- The machine is off, asleep, or without internet.
- The node doesn't run. After a reboot, it stays off until `make run`.
- A client keeps ending within five minutes of its start.
- The validator is halted. The node's log then says `VALIDATOR HALTED`.
- The chain has counted none of the validator's attestations for an hour. The log then says `No ping` as well. Its `Previous epoch voting summary` lines give the votes of each key. This also follows when all keys have left the chain, and ends at the next `make run`.
- The node isn't in sync. The beacon node or Geth is behind, the connection between them is lost, or the head of the chain has stood still for two epochs, as after a fork that the clients don't know. The log then says `No ping` and why.
- The service is down, the check's address has changed, or the route to it fails. The validator goes on signing all the same.

**A notice never proves that the validator is off.** Make sure on the machine itself before you start another copy with the same keys.

A long stop of your own, such as the wait before a first start, brings a notice as well. Until the chain has counted the first attestation since `make run`, pings don't show that the validator attests, since its keys may still wait for their activation. With several keys, one that attests is enough. A failed ping is a line in the log that gives the kind of error and never the address. `make deploy` doesn't pass the setting on.

## 💾 Backup Strategy

On AWS, the node backs its volume up in EBS snapshots:

- It makes one every 30 days, and one more when the instance drains.
- It deletes those older than 60 days, except the newest, the newest completed one, any that is still pending, and the ones that the SSM parameter, the launch template, or the running instance names.
- When it starts and when the instance drains, it points the launch template at the latest one that hasn't failed, so a new instance restores from it. While that snapshot is still pending, a launch fails. The restored volume holds the validator's slashing protection history as of that snapshot, so nothing that was signed later is in it.

`make run` makes no backups.

## 📊 Version Info

`versions.env` names the versions of Geth, Prysm, and MEV-Boost that go into the image, whose base is Ubuntu 24.04.

## 📄 License

MIT License. See [LICENSE](LICENSE) for details.
