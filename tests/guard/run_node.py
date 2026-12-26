"""Run the node as it is, but with seconds for its minutes, and with no question to a relay."""

from staker import node

node.EPOCH = 1
node.KILL_TIME = 5
node.RESTART_WAIT = 1
node.VALIDATOR_RESTART_WAIT = 20
node.Booster.get_relays = lambda self: ["http://127.0.0.1:9"]
node.main()
