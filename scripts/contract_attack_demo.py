"""Injected security attack: a denial-of-service contract with an endless loop.

  python scripts/contract_attack_demo.py

Every node re-executes every contract call in every block. An attacker deploys
contracts/loop_attack.nyxasm, whose spin() method never terminates, and floods the
network with spin() calls paying the largest fee allowed.

Part 1 shows the effect on a VM WITHOUT gas metering: the call never finishes, so any
node validating a block that contains it would hang, and since every node validates
every block, the whole chain would halt.
Part 2 runs the same attack against the real network, where NyxVM charges gas per
instruction, caps the gas one transaction may buy, and caps contract gas per block.
"""
import os
import sys
import time

from common import Network, check, heading, node_url, screenshot, status, summary, table, wait_until

from nyx import vm
from nyx.cli import api, make_testnet, send_tx
from nyx.params import BLOCK_GAS_LIMIT, MAX_TX_GAS
from nyx.state import contract_address

N = 4
SLOT = 1.0
BP = 300          # ports 7301.. / 8301..
ATTACK_CALLS = 30
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CODE = open(os.path.join(ROOT, "contracts", "loop_attack.nyxasm")).read()


def part1_unmetered(seconds=5.0):
    heading("1. Effect without protection: run spin() on a VM with gas metering switched off")
    prog = vm.assemble(CODE)
    steps, chunk, t0 = 0, 1_000_000, time.time()
    while time.time() - t0 < seconds:
        ctx = vm.Context("nyx" + "0" * 40, "nyx" + "1" * 40, 0, "spin", [], 1, 0, {})
        try:
            vm.run(prog, ctx, gas_limit=0, metered=False, max_steps=chunk)
            break                       # finished (it never does)
        except vm.VMError:
            steps += chunk              # still looping after another million instructions
    dt = time.time() - t0
    print(f"   after {dt:.1f} s: {steps / 1e6:.0f} million instructions executed, program still running")
    print("   spin() has no exit, so it would run forever. Every node re-executes every block, so the first")
    print("   block containing this call would freeze all validators at once: no blocks, no finality.")
    check("without gas metering one call does not terminate (chain would halt)", steps >= 5 * chunk,
          f"{steps / 1e6:.0f}M instructions in {dt:.0f} s and counting")


def receipt(h, timeout=60):
    def get():
        try:
            return api(node_url(1, BP), f"/receipt/{h}", timeout=3)
        except SystemExit:
            return None
    return wait_until(get, timeout)


def main():
    part1_unmetered()
    net = Network("nyx-dos-")
    d = net.dir
    try:
        heading("2. Same attack on the live network (gas metering + per-tx and per-block gas caps)")
        genesis, vals, users = make_testnet(N, d, start_in=4, slot_seconds=SLOT, stake=500,
                                            extra_accounts=1, base_port=BP)
        attacker, alice, bob = users["user1"], users["alice"], users["bob"]
        for i in range(1, N + 1):
            net.start(i)
        wait_until(lambda: all(status(i, BP) and status(i, BP)["height"] >= 3 for i in range(1, N + 1)), 40)
        node = node_url(1, BP)
        bal = lambda kp: api(node, f"/account/{kp.address}")["balance"]

        nonce = api(node, f"/account/{attacker.address}")["next_nonce"]
        c = contract_address(attacker.address, nonce)
        r = receipt(send_tx(node, attacker, "deploy", "", 0, 2, {"code": CODE}))
        print(f"   attacker {attacker.address[:14]}... deployed the loop contract {c[:14]}... in block #{r['block']}")
        fee = MAX_TX_GAS // vm.GAS_PER_NYX
        before_att, bob0 = bal(attacker), bal(bob)
        s0 = status(1, BP)
        t0 = time.time()
        hashes = [send_tx(node, attacker, "call", c, 0, fee, {"method": "spin"}) for _ in range(ATTACK_CALLS)]
        honest = send_tx(node, alice, "transfer", bob.address, 25, 1)
        print(f"   attacker sent {ATTACK_CALLS} spin() calls, each paying the maximum {fee} NYX fee "
              f"({MAX_TX_GAS:,} gas); Alice sent Bob 25 NYX at the same time")

        rs = [receipt(h, 90) for h in hashes]
        hr = wait_until(lambda: api(node, f"/account/{bob.address}")["balance"] == bob0 + 25, 30)
        time.sleep(4)
        dt = time.time() - t0
        s1 = status(1, BP)
        blocks = sorted({x["block"] for x in rs if x})
        per_block = {b: sum(1 for x in rs if x and x["block"] == b) for b in blocks}
        print(f"   attack calls landed in blocks {blocks[0]}..{blocks[-1]}: per block {list(per_block.values())}")
        print(f"   during the attack: height {s0['height']} -> {s1['height']}, "
              f"finalized {s0['finalized_height']} -> {s1['finalized_height']} in {dt:.0f} s")
        check("every attack call stopped with out_of_gas", all(x and x["status"] == "out_of_gas" for x in rs),
              f"{sum(1 for x in rs if x and x['status'] == 'out_of_gas')}/{ATTACK_CALLS}")
        check("the block gas limit spread the attack over several blocks",
              max(per_block.values()) <= BLOCK_GAS_LIMIT // MAX_TX_GAS,
              f"at most {max(per_block.values())} calls ({max(per_block.values()) * MAX_TX_GAS:,} gas) per block")
        check("blocks kept coming during the attack", s1["height"] - s0["height"] >= int(dt * 0.8 / SLOT),
              f"{s1['height'] - s0['height']} blocks in {dt:.0f} slots")
        check("finality kept advancing", s1["finalized_height"] - s0["finalized_height"] >= int(dt * 0.8 / SLOT))
        check("Alice's honest payment still went through", bool(hr), "Bob +25 NYX")
        paid = before_att - bal(attacker)
        check("the attacker paid for every unit of wasted work", paid == ATTACK_CALLS * fee,
              f"{paid:,} NYX of fees for {ATTACK_CALLS} failed calls")
        st = [status(i, BP) for i in range(1, N + 1)]
        fin = min(x["finalized_height"] for x in st)
        same = len({api(node_url(i, BP), f"/block/{fin}")["hash"] for i in range(1, N + 1)}) == 1
        check("all 4 nodes agree on the finalized chain after the attack", same, f"block #{fin}")
        table(range(1, N + 1), BP)
        screenshot(node_url(1, BP) + "/", os.path.join(os.environ.get("NYX_SHOTS") or ".", "07_contract_attack.png"))

        heading("3. Analysis and resolution")
        for line in [
            "Effect without protection: total halt. One transaction freezes every validator, because",
            "  contract code runs inside block validation on every node.",
            "Resolution implemented in NyxVM:",
            "  1. Gas metering: every instruction costs gas; a run that exceeds its budget is stopped",
            "     and rolled back, but its fee is kept, so the attacker pays for the work it caused.",
            f"  2. Per-transaction cap: at most {MAX_TX_GAS:,} gas per transaction, whatever the fee.",
            f"  3. Per-block cap: at most {BLOCK_GAS_LIMIT:,} gas of contract work per block (about 50 ms),",
            "     so block validation always finishes well within the 1-second slot.",
            "  4. Failed runs forfeit their whole gas budget, so failing costs as much as trying.",
            "Remaining risk: a rich attacker can still fill blocks and delay others' contract calls",
            "  (plain transfers are unaffected). Next step: a fee market that raises the gas price",
            "  as blocks fill up (as in Ethereum's EIP-1559).",
        ]:
            print("   " + line)
        return summary()
    finally:
        net.stop(keep_to=os.environ.get("NYX_LOGS"))


if __name__ == "__main__":
    print(f"NyxChain injected attack: endless-loop contract (DoS) -- {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}")
    sys.exit(main())
