"""NyxVM: a small, deterministic, gas-metered stack machine for smart contracts.

A contract is written in a short assembly language (one instruction per line, `label:` lines
mark jump targets, `;` starts a comment). Deploying stores the source on chain; every node
assembles and runs it the same way, so every node reaches the same contract storage.

Every instruction costs gas. A transaction's fee sets its gas budget (GAS_PER_NYX gas per
NYX). If a run exceeds the budget, divides by zero, overflows or hits REVERT, all its
changes are rolled back, but the fee for the gas spent is still charged. Without metering,
a single contract with an endless loop would freeze every node that executes it; with
metering it simply runs out of gas (see scripts/contract_attack_demo.py).
"""

from .crypto import is_address

GAS_PER_NYX = 100          # 1 NYX of fee buys 100 gas
MAX_CODE_BYTES = 8_192
MAX_INSTRUCTIONS = 1_024
MAX_STACK = 256
MAX_STR = 64
MAX_STORAGE_KEYS = 1_024   # per contract: limits state bloat
MAX_ARGS = 16
MAX_LOGS = 32
INT_LIMIT = 2 ** 127       # values stay in (-2^127, 2^127)

# Gas per instruction. Storage writes and coin transfers cost most, because every node
# keeps their result forever.
GAS = {"SLOAD": 5, "SSTORE": 20, "SEND": 25, "LOG": 5}
DEFAULT_GAS = 1
DEPLOY_BASE_GAS = 50       # plus 1 gas per 16 bytes of code

# opcode -> number of operands written after it in the source
OPS = {
    "PUSH": 1, "POP": 0, "DUP": 0, "SWAP": 0, "OVER": 0,
    "ADD": 0, "SUB": 0, "MUL": 0, "DIV": 0, "MOD": 0,
    "EQ": 0, "LT": 0, "GT": 0, "NOT": 0, "AND": 0, "OR": 0,
    "JUMP": 1, "JUMPI": 1,
    "METHOD": 0, "ARG": 1, "NARGS": 0, "CALLER": 0, "VALUE": 0, "SELF": 0,
    "HEIGHT": 0, "BALANCE": 0,
    "SLOAD": 0, "SSTORE": 0, "SEND": 0, "LOG": 0,
    "REQUIRE": 1, "REVERT": 1, "RETURN": 0, "STOP": 0,
}


class VMError(Exception):
    """The contract failed at run time: all its changes are rolled back."""


class OutOfGas(VMError):
    pass


class BadCode(Exception):
    """The source does not assemble: the deploy transaction is invalid."""


def _literal(tok: str):
    if len(tok) >= 2 and tok[0] == tok[-1] == '"':
        s = tok[1:-1]
        if len(s) > MAX_STR:
            raise BadCode(f"string longer than {MAX_STR}: {s[:20]}...")
        return s
    try:
        v = int(tok, 0)
    except ValueError:
        raise BadCode(f"bad literal {tok!r}")
    if abs(v) >= INT_LIMIT:
        raise BadCode("integer literal too large")
    return v


def assemble(src: str) -> list:
    """Source text -> list of (opcode, operand). Raises BadCode."""
    if not isinstance(src, str) or len(src.encode()) > MAX_CODE_BYTES:
        raise BadCode(f"code must be text of at most {MAX_CODE_BYTES} bytes")
    lines, labels = [], {}
    for raw in src.splitlines():
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        if line.endswith(":") and " " not in line:
            name = line[:-1]
            if name in labels:
                raise BadCode(f"duplicate label {name}")
            labels[name] = len(lines)
            continue
        parts = line.split(None, 1)
        op = parts[0].upper()
        if op not in OPS:
            raise BadCode(f"unknown instruction {parts[0]!r}")
        arg = parts[1].strip() if len(parts) > 1 else None
        if (arg is None) != (OPS[op] == 0):
            raise BadCode(f"{op} takes {OPS[op]} operand(s)")
        lines.append((op, arg))
    if not lines:
        raise BadCode("empty program")
    if len(lines) > MAX_INSTRUCTIONS:
        raise BadCode(f"more than {MAX_INSTRUCTIONS} instructions")
    prog = []
    for op, arg in lines:
        if op in ("JUMP", "JUMPI"):
            if arg not in labels:
                raise BadCode(f"unknown label {arg!r}")
            prog.append((op, labels[arg]))
        elif op == "PUSH":
            prog.append((op, _literal(arg)))
        elif op == "ARG":
            i = _literal(arg)
            if not isinstance(i, int) or not 0 <= i < MAX_ARGS:
                raise BadCode("ARG index out of range")
            prog.append((op, i))
        elif op in ("REQUIRE", "REVERT"):
            m = _literal(arg)
            if not isinstance(m, str):
                raise BadCode(f"{op} needs a message string")
            prog.append((op, m))
        else:
            prog.append((op, None))
    return prog


def deploy_gas(src: str) -> int:
    return DEPLOY_BASE_GAS + len(src.encode()) // 16


def valid_value(v) -> bool:
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return abs(v) < INT_LIMIT
    return isinstance(v, str) and len(v) <= MAX_STR


class Context:
    """Everything a run may read; writes go to `storage`, `sends` and `logs` until committed."""

    def __init__(self, address, caller, value, method, args, height, balance, storage):
        self.address = address
        self.caller = caller
        self.value = value
        self.method = method
        self.args = list(args)
        self.height = height
        self.balance = balance          # contract balance, including the value sent with this call
        self.storage = dict(storage)    # a private copy: discarded if the run fails
        self.sends = []                 # (address, amount) paid out by the contract
        self.logs = []
        self.ret = None


def run(prog: list, ctx: Context, gas_limit: int, metered: bool = True, max_steps: int = None) -> int:
    """Execute until RETURN/STOP/end. Returns gas used. Raises VMError (or OutOfGas).

    `metered=False` exists only for the attack demo, to show what would happen without gas;
    nodes always run metered.
    """
    stack, pc, gas, steps = [], 0, 0, 0

    def pop():
        if not stack:
            raise VMError(f"stack underflow at {pc}")
        return stack.pop()

    def push(v):
        if isinstance(v, int) and abs(v) >= INT_LIMIT:
            raise VMError("integer overflow")
        if len(stack) >= MAX_STACK:
            raise VMError("stack overflow")
        stack.append(v)

    def num(v):
        if not isinstance(v, int):
            raise VMError(f"expected a number, got {v!r}")
        return v

    while pc < len(prog):
        op, arg = prog[pc]
        cost = GAS.get(op, DEFAULT_GAS)
        if metered:
            if gas + cost > gas_limit:
                raise OutOfGas(f"out of gas after {gas} gas (limit {gas_limit})")
            gas += cost
        steps += 1
        if max_steps is not None and steps > max_steps:
            raise VMError("step limit reached")
        pc += 1
        if op == "PUSH":
            push(arg)
        elif op == "POP":
            pop()
        elif op == "DUP":
            v = pop(); push(v); push(v)
        elif op == "SWAP":
            b, a = pop(), pop(); push(b); push(a)
        elif op == "OVER":
            b, a = pop(), pop(); push(a); push(b); push(a)
        elif op in ("ADD", "SUB", "MUL", "DIV", "MOD", "LT", "GT", "AND", "OR"):
            b, a = num(pop()), num(pop())
            if op in ("DIV", "MOD") and b == 0:
                raise VMError("division by zero")
            push({"ADD": lambda: a + b, "SUB": lambda: a - b, "MUL": lambda: a * b,
                  "DIV": lambda: a // b, "MOD": lambda: a % b,
                  "LT": lambda: int(a < b), "GT": lambda: int(a > b),
                  "AND": lambda: int(bool(a) and bool(b)), "OR": lambda: int(bool(a) or bool(b))}[op]())
        elif op == "EQ":
            b, a = pop(), pop(); push(int(a == b))
        elif op == "NOT":
            push(int(not num(pop())))
        elif op == "JUMP":
            pc = arg
        elif op == "JUMPI":
            if num(pop()):
                pc = arg
        elif op == "METHOD":
            push(ctx.method)
        elif op == "ARG":
            if arg >= len(ctx.args):
                raise VMError(f"missing argument {arg}")
            push(ctx.args[arg])
        elif op == "NARGS":
            push(len(ctx.args))
        elif op == "CALLER":
            push(ctx.caller)
        elif op == "VALUE":
            push(ctx.value)
        elif op == "SELF":
            push(ctx.address)
        elif op == "HEIGHT":
            push(ctx.height)
        elif op == "BALANCE":
            push(ctx.balance - sum(a for _, a in ctx.sends))
        elif op == "SLOAD":
            push(ctx.storage.get(str(pop()), 0))
        elif op == "SSTORE":
            v, k = pop(), str(pop())
            if k not in ctx.storage and len(ctx.storage) >= MAX_STORAGE_KEYS:
                raise VMError("contract storage full")
            ctx.storage[k] = v
        elif op == "SEND":
            amount, to = num(pop()), pop()
            if not is_address(to):
                raise VMError(f"SEND to invalid address {to!r}")
            if amount <= 0:
                raise VMError("SEND amount must be positive")
            if amount > ctx.balance - sum(a for _, a in ctx.sends):
                raise VMError("contract balance too low for SEND")
            ctx.sends.append((to, amount))
        elif op == "LOG":
            if len(ctx.logs) >= MAX_LOGS:
                raise VMError("too many logs")
            ctx.logs.append(pop())
        elif op == "REQUIRE":
            if not num(pop()):
                raise VMError(f"require failed: {arg}")
        elif op == "REVERT":
            raise VMError(f"reverted: {arg}")
        elif op == "RETURN":
            ctx.ret = pop()
            return gas
        elif op == "STOP":
            return gas
    return gas
