"""Smart-contract demo: an escrow contract on a live 4-validator network.

  python scripts/contract_demo.py

Alice (buyer) deploys contracts/escrow.nyxasm naming Bob as seller and Carol as arbiter,
locks 500 NYX in it, Bob tries to release the money to himself (rejected by the contract),
and Carol releases it to Bob. Every node executes every call, so all four nodes must end
with the same contract storage and balances.
"""
import os
import sys
import time

from common import Network, check, heading, node_url, screenshot, status, summary, table, wait_until

from nyx.cli import api, send_tx
from nyx.cli import make_testnet
from nyx.state import contract_address

N = 4
SLOT = 1.0
BP = 200          # ports 7201.. / 8201..
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHOTS = os.environ.get("NYX_SHOTS", "")


def receipt(h, timeout=20):
    def get():
        try:
            return api(node_url(1, BP), f"/receipt/{h}", timeout=3)
        except SystemExit:
            return None
    return wait_until(get, timeout)


def show(r):
    extra = f"logs={r['logs']}" if r["status"] == "ok" else r.get("error", "")
    print(f"   receipt: block #{r['block']}  status={r['status']}  gas={r['gas_used']}  fee={r['fee']} NYX  {extra}")


def main():
    net = Network("nyx-contract-")
    d = net.dir
    try:
        heading("1. Start 4 validators; Alice = buyer, Bob = seller, Carol = arbiter")
        genesis, vals, users = make_testnet(N, d, start_in=4, slot_seconds=SLOT, stake=500,
                                            extra_accounts=1, base_port=BP)
        alice, bob, carol = users["alice"], users["bob"], users["user1"]
        for i in range(1, N + 1):
            net.start(i)
        wait_until(lambda: all(status(i, BP) and status(i, BP)["height"] >= 3 for i in range(1, N + 1)), 40)
        table(range(1, N + 1), BP)
        node = node_url(1, BP)
        bal = lambda kp: api(node, f"/account/{kp.address}")["balance"]
        bob0 = bal(bob)

        heading("2. Alice deploys the escrow contract")
        code = open(os.path.join(ROOT, "contracts", "escrow.nyxasm")).read()
        nonce = api(node, f"/account/{alice.address}")["next_nonce"]
        c = contract_address(alice.address, nonce)
        h = send_tx(node, alice, "deploy", "", 0, 10, {"code": code, "args": [bob.address, carol.address]})
        r = receipt(h)
        show(r)
        info = api(node, f"/contract/{c}")
        print(f"   contract {c}")
        check("contract deployed (constructor ran)", r["status"] == "ok" and info["storage"].get("state") == 0)
        check("constructor stored buyer, seller and arbiter",
              (info["storage"]["buyer"], info["storage"]["seller"], info["storage"]["arbiter"])
              == (alice.address, bob.address, carol.address))
        check("deploy paid only for the gas it used", r["fee"] < 10, f"{r['gas_used']} gas -> {r['fee']} NYX of a 10 NYX budget")

        heading("3. Alice deposits 500 NYX into the escrow")
        r = receipt(send_tx(node, alice, "call", c, 500, 5, {"method": "deposit"}))
        show(r)
        info = api(node, f"/contract/{c}")
        check("contract now holds the 500 NYX", r["status"] == "ok" and info["balance"] == 500 and info["storage"]["state"] == 1)

        heading("4. Bob (seller) tries to release the money to himself")
        r = receipt(send_tx(node, bob, "call", c, 0, 5, {"method": "release"}))
        show(r)
        info = api(node, f"/contract/{c}")
        check("contract refused: only the buyer or arbiter may release",
              r["status"] == "reverted" and "only the buyer or arbiter" in r.get("error", ""))
        check("escrow untouched by the failed call", info["balance"] == 500 and info["storage"]["state"] == 1)
        check("Bob still paid the gas for his failed call", bal(bob) == bob0 - r["fee"], f"fee {r['fee']} NYX")

        heading("5. Carol (arbiter) releases the payment to Bob")
        r = receipt(send_tx(node, carol, "call", c, 0, 5, {"method": "release"}))
        show(r)
        time.sleep(3)
        info = api(node, f"/contract/{c}")
        check("Bob received 500 NYX from the contract", bal(bob) == bob0 - 5 + 500, f"{bob0} -> {bal(bob)}")
        check("escrow closed (state 2 = released, balance 0)", info["storage"]["state"] == 2 and info["balance"] == 0)

        heading("6. Every node executed the contract identically")
        time.sleep(4)
        views = [api(node_url(i, BP), f"/contract/{c}") for i in range(1, N + 1)]
        same = all(v["storage"] == views[0]["storage"] and v["balance"] == views[0]["balance"] for v in views)
        check("all 4 nodes hold the same contract storage and balance", same, f"storage {views[0]['storage']['state']}")
        st = [status(i, BP) for i in range(1, N + 1)]
        fin = min(s["finalized_height"] for s in st)
        hashes = {api(node_url(i, BP), f"/block/{fin}")["hash"] for i in range(1, N + 1)}
        check("blocks holding the contract calls are finalized on every node", len(hashes) == 1 and fin > r["block"],
              f"finalized #{fin} identical on all nodes")
        table(range(1, N + 1), BP)
        screenshot(node_url(1, BP) + "/", os.path.join(SHOTS or ".", "06_contract_escrow.png"))
        return summary()
    finally:
        net.stop(keep_to=os.environ.get("NYX_LOGS"))


if __name__ == "__main__":
    print(f"NyxChain smart-contract demo -- {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}")
    sys.exit(main())
