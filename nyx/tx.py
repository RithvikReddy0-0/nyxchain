"""Transactions: transfer, stake, unstake, and smart-contract deploy and call."""
from dataclasses import dataclass, field

from .crypto import address_from_pubkey, canonical, is_address, is_pubkey, sha256_hex, verify
from .params import MAX_TX_GAS, MIN_FEE

KINDS = ("transfer", "stake", "unstake", "deploy", "call")
CONTRACT_KINDS = ("deploy", "call")
MAX_DATA_BYTES = 9_000


class InvalidTx(Exception):
    pass


@dataclass
class Transaction:
    kind: str
    sender: str      # sender's public key (hex); the address is derived from it
    to: str          # recipient address; empty for stake/unstake
    amount: int
    fee: int
    nonce: int
    signature: str = ""
    # deploy: {"code": source, "args": [...]}; call: {"method": name, "args": [...]}
    data: dict = field(default_factory=dict)

    def body(self) -> dict:
        return {
            "kind": self.kind,
            "sender": self.sender,
            "to": self.to,
            "amount": self.amount,
            "fee": self.fee,
            "nonce": self.nonce,
            **({"data": self.data} if self.data else {}),   # omitted for plain txs: their hashes are unchanged
        }

    @property
    def hash(self) -> str:
        return sha256_hex(canonical(self.body()))

    @property
    def gas_budget(self) -> int:
        """Gas this transaction may consume: counts toward the block gas limit (contract txs only)."""
        from .vm import GAS_PER_NYX
        return self.fee * GAS_PER_NYX if self.kind in CONTRACT_KINDS else 0

    @property
    def sender_address(self) -> str:
        return address_from_pubkey(self.sender)

    def sign(self, kp) -> "Transaction":
        if kp.public_hex != self.sender:
            raise ValueError("key does not match sender")
        self.signature = kp.sign(canonical(self.body()))
        return self

    def signature_valid(self) -> bool:
        return verify(self.sender, canonical(self.body()), self.signature)

    def check_format(self) -> None:
        """Checks that need no chain state."""
        if self.kind not in KINDS:
            raise InvalidTx(f"unknown kind {self.kind!r}")
        if not is_pubkey(self.sender):
            raise InvalidTx("sender must be a 32-byte hex public key")
        for name in ("amount", "fee", "nonce"):
            v = getattr(self, name)
            if not isinstance(v, int) or isinstance(v, bool):
                raise InvalidTx(f"{name} must be an integer")
        if self.kind in CONTRACT_KINDS:
            if self.amount < 0:
                raise InvalidTx("amount must not be negative")
        elif self.amount <= 0:
            raise InvalidTx("amount must be positive")
        if self.fee < MIN_FEE:
            raise InvalidTx(f"fee must be at least {MIN_FEE}")
        if self.nonce < 0:
            raise InvalidTx("nonce must be non-negative")
        if self.kind in ("transfer", "call") and not is_address(self.to):
            raise InvalidTx("invalid recipient address")
        if self.kind not in ("transfer", "call") and self.to:
            raise InvalidTx(f"{self.kind} must not have a recipient")
        self._check_data()

    def _check_data(self) -> None:
        from .vm import MAX_ARGS, valid_value
        if self.kind not in CONTRACT_KINDS:
            if self.data:
                raise InvalidTx(f"{self.kind} must not carry data")
            return
        if not isinstance(self.data, dict) or len(canonical(self.data)) > MAX_DATA_BYTES:
            raise InvalidTx(f"data must be an object of at most {MAX_DATA_BYTES} bytes")
        from .vm import GAS_PER_NYX
        if self.fee * GAS_PER_NYX > MAX_TX_GAS:
            raise InvalidTx(f"fee buys more than the {MAX_TX_GAS} gas one transaction may use")
        allowed = {"code", "args"} if self.kind == "deploy" else {"method", "args"}
        if set(self.data) - allowed:
            raise InvalidTx(f"unexpected data fields {sorted(set(self.data) - allowed)}")
        if self.kind == "deploy" and not isinstance(self.data.get("code"), str):
            raise InvalidTx("deploy needs data.code (contract source)")
        if self.kind == "call":
            m = self.data.get("method")
            if not isinstance(m, str) or not 0 < len(m) <= 32:
                raise InvalidTx("call needs data.method (a name of 1-32 characters)")
            if m == "init":
                raise InvalidTx("init runs only once, at deploy")   # stops anyone re-initialising a contract
        args = self.data.get("args", [])
        if not isinstance(args, list) or len(args) > MAX_ARGS or not all(valid_value(a) for a in args):
            raise InvalidTx(f"args must be a list of at most {MAX_ARGS} integers or short strings")

    def to_dict(self) -> dict:
        d = self.body()
        d["signature"] = self.signature
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Transaction":
        try:
            return cls(
                kind=str(d["kind"]),
                sender=str(d["sender"]),
                to=str(d.get("to", "")),
                amount=d["amount"],
                fee=d["fee"],
                nonce=d["nonce"],
                signature=str(d.get("signature", "")),
                data=d.get("data") or {},
            )
        except (KeyError, TypeError, AttributeError) as e:
            raise InvalidTx(f"malformed transaction: {e}")
