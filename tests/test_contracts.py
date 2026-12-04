"""Smart contracts: NyxVM, deploy/call transactions, gas metering and the escrow contract."""
import os

import pytest

from nyx import vm
from nyx.chain import Chain
from nyx.crypto import KeyPair
from nyx.state import State, contract_address
from nyx.tx import InvalidTx, Transaction

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ESCROW = open(os.path.join(HERE, "contracts", "escrow.nyxasm")).read()
LOOP = open(os.path.join(HERE, "contracts", "loop_attack.nyxasm")).read()


@pytest.fixture
def world():
    buyer, seller, arbiter = KeyPair.generate(), KeyPair.generate(), KeyPair.generate()
    st = State.from_genesis({"balances": {buyer.address: 1000, seller.address: 100, arbiter.address: 100}}, "g")
    return st, buyer, seller, arbiter


def tx(st, kp, kind, to="", amount=0, fee=5, **data):
    return Transaction(kind, kp.public_hex, to, amount, fee, st.nonce(kp.address), data=data).sign(kp)


def deploy_escrow(st, buyer, seller, arbiter):
    addr = contract_address(buyer.address, st.nonce(buyer.address))
    st.apply_tx(tx(st, buyer, "deploy", fee=10, code=ESCROW, args=[seller.address, arbiter.address]), 1)
    assert st.last_receipt["status"] == "ok"
    return addr


def test_escrow_full_flow_and_access_control(world):
    st, buyer, seller, arbiter = world
    supply = st.total_supply()
    c = deploy_escrow(st, buyer, seller, arbiter)
    fees = [st.last_receipt["fee"]]
    assert st.storage[c]["buyer"] == buyer.address and st.storage[c]["state"] == 0

    st.apply_tx(tx(st, buyer, "call", c, 200, method="deposit"), 2)
    assert st.last_receipt["status"] == "ok" and st.last_receipt["logs"] == ["funded"]
    assert st.last_receipt["fee"] < 5                    # a successful call pays only for the gas it used
    fees.append(st.last_receipt["fee"])
    assert st.balance(c) == 200 and st.storage[c]["state"] == 1

    # The seller may not release the money to itself.
    before = st.balance(seller.address)
    st.apply_tx(tx(st, seller, "call", c, method="release"), 3)
    assert st.last_receipt["status"] == "reverted"
    assert "only the buyer or arbiter" in st.last_receipt["error"]
    assert st.balance(c) == 200 and st.storage[c]["state"] == 1
    assert st.balance(seller.address) == before - 5      # a failed call forfeits its whole gas budget
    fees.append(st.last_receipt["fee"])

    st.apply_tx(tx(st, arbiter, "call", c, method="release"), 4)
    assert st.last_receipt["status"] == "ok"
    assert st.balance(c) == 0 and st.storage[c]["state"] == 2
    assert st.balance(seller.address) == before - 5 + 200
    fees.append(st.last_receipt["fee"])

    # Fees leave the accounts (they go to the block proposer at block level); nothing else is created or lost.
    assert st.total_supply() == supply - sum(fees)


def test_refund_returns_coins_to_buyer(world):
    st, buyer, seller, arbiter = world
    c = deploy_escrow(st, buyer, seller, arbiter)
    st.apply_tx(tx(st, buyer, "call", c, 300, method="deposit"), 2)
    b = st.balance(buyer.address)
    st.apply_tx(tx(st, arbiter, "call", c, method="refund"), 3)
    assert st.last_receipt["status"] == "ok" and st.balance(buyer.address) == b + 300
    st.apply_tx(tx(st, arbiter, "call", c, method="refund"), 4)     # cannot refund twice
    assert st.last_receipt["status"] == "reverted"


def test_reverted_call_undoes_value_transfer(world):
    st, buyer, seller, arbiter = world
    c = deploy_escrow(st, buyer, seller, arbiter)
    b = st.balance(seller.address)
    st.apply_tx(tx(st, seller, "call", c, 50, method="deposit"), 2)    # only the buyer may deposit
    assert st.last_receipt["status"] == "reverted"
    assert st.balance(c) == 0 and st.balance(seller.address) == b - 5
    assert st.nonce(seller.address) == 1


def test_infinite_loop_runs_out_of_gas_and_chain_state_is_untouched(world):
    st, buyer, *_ = world
    c = contract_address(buyer.address, 0)
    st.apply_tx(tx(st, buyer, "deploy", fee=2, code=LOOP), 1)
    assert st.last_receipt["status"] == "ok"
    b, storage = st.balance(buyer.address), dict(st.storage[c])
    st.apply_tx(tx(st, buyer, "call", c, 0, fee=3, method="spin"), 2)
    r = st.last_receipt
    assert r["status"] == "out_of_gas" and r["gas_used"] == 300 and r["fee"] == 3
    assert st.balance(buyer.address) == b - 3 and st.storage[c] == storage


def test_without_metering_the_loop_never_ends():
    prog = vm.assemble(LOOP)
    ctx = vm.Context("nyx" + "0" * 40, "nyx" + "1" * 40, 0, "spin", [], 1, 0, {})
    with pytest.raises(vm.VMError, match="step limit"):
        vm.run(prog, ctx, gas_limit=0, metered=False, max_steps=200_000)   # would run forever


def test_bad_code_and_bad_calls_are_rejected(world):
    st, buyer, seller, _ = world
    with pytest.raises(InvalidTx, match="does not assemble"):
        st.apply_tx(tx(st, buyer, "deploy", code="PUSH 1\nFLY"), 1)
    with pytest.raises(InvalidTx, match="no contract"):
        st.apply_tx(tx(st, buyer, "call", seller.address, method="x"), 1)
    with pytest.raises(InvalidTx, match="init runs only once"):
        tx(st, buyer, "call", seller.address, method="init").check_format()
    with pytest.raises(InvalidTx, match="fee too low"):
        st.apply_tx(tx(st, buyer, "deploy", fee=1, code=ESCROW, args=[seller.address, seller.address]), 1)
    with pytest.raises(InvalidTx, match="must not carry data"):
        tx(st, buyer, "transfer", seller.address, 5, method="x").check_format()


def test_plain_transaction_hash_unchanged_by_contract_support():
    kp = KeyPair.generate()
    t = Transaction("transfer", kp.public_hex, kp.address, 5, 1, 0)
    assert "data" not in t.body()


def test_contract_calls_in_blocks_give_identical_state_on_every_node():
    vals = [KeyPair.generate() for _ in range(3)]
    buyer, seller, arbiter = KeyPair.generate(), KeyPair.generate(), KeyPair.generate()
    genesis = {"chain_id": "t", "genesis_time": 1_000_000, "slot_seconds": 2,
               "balances": {buyer.address: 1000, arbiter.address: 50},
               "stakes": {v.address: 500 for v in vals}}
    by_addr = {v.address: v for v in vals}

    class Clock:
        ms = 1_000_000 * 1000

        def __call__(self):
            return self.ms

    clocks = [Clock(), Clock()]
    chains = [Chain(genesis, clock=clocks[0]), Chain(genesis, clock=clocks[1])]
    c = contract_address(buyer.address, 0)
    txs = [
        [Transaction("deploy", buyer.public_hex, "", 0, 10, 0,
                     data={"code": ESCROW, "args": [seller.address, arbiter.address]}).sign(buyer)],
        [Transaction("call", buyer.public_hex, c, 100, 5, 1, data={"method": "deposit"}).sign(buyer)],
        [Transaction("call", arbiter.public_hex, c, 0, 5, 0, data={"method": "release"}).sign(arbiter)],
    ]
    for slot, batch in enumerate(txs, 1):
        clocks[0].ms = clocks[1].ms = 1_000_000 * 1000 + slot * 2000 + 100
        b = chains[0].build_block(by_addr[chains[0].proposer_for(slot)], slot, batch, [], [])
        assert chains[0].add_block(b) == "extended"
        assert chains[1].add_block(b) == "extended"
        assert [r["status"] for r in chains[0].events[b.hash]["receipts"]] == ["ok"]
    s0, s1 = chains[0].state, chains[1].state
    assert s0.to_dict() == s1.to_dict()
    assert s0.balance(seller.address) == 100 and s0.storage[c]["state"] == 2


def test_gas_caps_bound_the_work_an_attacker_can_buy(world):
    st, buyer, *_ = world
    # One transaction may not buy more than MAX_TX_GAS, however much it is willing to pay.
    with pytest.raises(InvalidTx, match="more than the 50000 gas"):
        tx(st, buyer, "deploy", fee=501, code=LOOP).check_format()
    # A block may not carry more contract gas than BLOCK_GAS_LIMIT.
    from nyx.mempool import Mempool
    from nyx.params import BLOCK_GAS_LIMIT
    st.balances[buyer.address] = 100_000          # a rich attacker
    c = contract_address(buyer.address, 0)
    st.apply_tx(tx(st, buyer, "deploy", fee=2, code=LOOP), 1)
    mp = Mempool()
    for n in range(1, 10):
        mp.add(Transaction("call", buyer.public_hex, c, 0, 500, n, data={"method": "spin"}).sign(buyer), st)
    chosen = mp.select(st, 500, 2)
    assert sum(t.gas_budget for t in chosen) <= BLOCK_GAS_LIMIT and len(chosen) == 4
