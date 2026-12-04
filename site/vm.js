// NyxVM in the browser: a line-for-line port of nyx/vm.py (assembler, gas table, interpreter).
const NYX_SOURCES = {
"escrow": "; Escrow: the buyer locks coins in the contract; they go to the seller when the buyer\n; (or the arbiter) releases them, or back to the buyer if the arbiter refunds.\n; Deploy:  nyx deploy --key buyer.json --code contracts/escrow.nyxasm --args <seller> <arbiter>\n; Storage: buyer, seller, arbiter, amount, state (0 created, 1 funded, 2 released, 3 refunded)\n\n        METHOD\n        PUSH \"init\"\n        EQ\n        JUMPI init\n        METHOD\n        PUSH \"deposit\"\n        EQ\n        JUMPI deposit\n        METHOD\n        PUSH \"release\"\n        EQ\n        JUMPI release\n        METHOD\n        PUSH \"refund\"\n        EQ\n        JUMPI refund\n        METHOD\n        PUSH \"status\"\n        EQ\n        JUMPI status\n        REVERT \"unknown method\"\n\ninit:                           ; constructor, runs once at deploy: init(seller, arbiter)\n        PUSH \"buyer\"\n        CALLER\n        SSTORE\n        PUSH \"seller\"\n        ARG 0\n        SSTORE\n        PUSH \"arbiter\"\n        ARG 1\n        SSTORE\n        PUSH \"state\"\n        PUSH 0\n        SSTORE\n        STOP\n\ndeposit:                        ; buyer sends the agreed coins with this call\n        CALLER\n        PUSH \"buyer\"\n        SLOAD\n        EQ\n        REQUIRE \"only the buyer can deposit\"\n        PUSH \"state\"\n        SLOAD\n        PUSH 0\n        EQ\n        REQUIRE \"already funded\"\n        VALUE\n        PUSH 0\n        GT\n        REQUIRE \"send coins with deposit\"\n        PUSH \"amount\"\n        VALUE\n        SSTORE\n        PUSH \"state\"\n        PUSH 1\n        SSTORE\n        PUSH \"funded\"\n        LOG\n        STOP\n\nrelease:                        ; buyer or arbiter pays the seller\n        CALLER\n        PUSH \"buyer\"\n        SLOAD\n        EQ\n        CALLER\n        PUSH \"arbiter\"\n        SLOAD\n        EQ\n        OR\n        REQUIRE \"only the buyer or arbiter can release\"\n        PUSH \"state\"\n        SLOAD\n        PUSH 1\n        EQ\n        REQUIRE \"escrow is not funded\"\n        PUSH \"seller\"\n        SLOAD\n        PUSH \"amount\"\n        SLOAD\n        SEND\n        PUSH \"state\"\n        PUSH 2\n        SSTORE\n        PUSH \"released\"\n        LOG\n        STOP\n\nrefund:                         ; arbiter or seller sends the coins back to the buyer\n        CALLER\n        PUSH \"arbiter\"\n        SLOAD\n        EQ\n        CALLER\n        PUSH \"seller\"\n        SLOAD\n        EQ\n        OR\n        REQUIRE \"only the arbiter or seller can refund\"\n        PUSH \"state\"\n        SLOAD\n        PUSH 1\n        EQ\n        REQUIRE \"escrow is not funded\"\n        PUSH \"buyer\"\n        SLOAD\n        PUSH \"amount\"\n        SLOAD\n        SEND\n        PUSH \"state\"\n        PUSH 3\n        SSTORE\n        PUSH \"refunded\"\n        LOG\n        STOP\n\nstatus:\n        PUSH \"state\"\n        SLOAD\n        RETURN\n",
"loop": "; ATTACK CONTRACT (deliberately malicious, used by scripts/contract_attack_demo.py).\n; spin() never terminates. On a VM without gas metering, every node that executes a block\n; containing a call to spin() would loop forever and the whole chain would halt.\n; NyxVM charges gas per instruction, so the call stops when its gas budget runs out.\n\n        METHOD\n        PUSH \"init\"\n        EQ\n        JUMPI done\nloop:\n        PUSH 1\n        JUMPI loop              ; jump back forever\ndone:\n        STOP\n"
};

const NyxVM = (() => {
  const OPS = { PUSH: 1, POP: 0, DUP: 0, SWAP: 0, OVER: 0, ADD: 0, SUB: 0, MUL: 0, DIV: 0, MOD: 0,
    EQ: 0, LT: 0, GT: 0, NOT: 0, AND: 0, OR: 0, JUMP: 1, JUMPI: 1, METHOD: 0, ARG: 1, NARGS: 0,
    CALLER: 0, VALUE: 0, SELF: 0, HEIGHT: 0, BALANCE: 0, SLOAD: 0, SSTORE: 0, SEND: 0, LOG: 0,
    REQUIRE: 1, REVERT: 1, RETURN: 0, STOP: 0 };
  const GAS = { SLOAD: 5, SSTORE: 20, SEND: 25, LOG: 5 };
  const GAS_PER_NYX = 100, MAX_TX_GAS = 50000, DEPLOY_BASE_GAS = 50, MAX_STACK = 256, MAX_STR = 64;

  class VMError extends Error {}
  class OutOfGas extends VMError {}

  function literal(tok) {
    if (tok.length >= 2 && tok[0] === '"' && tok[tok.length - 1] === '"') {
      const s = tok.slice(1, -1);
      if (s.length > MAX_STR) throw new VMError("string too long");
      return s;
    }
    if (!/^-?(0x[0-9a-f]+|\d+)$/i.test(tok)) throw new VMError(`bad literal ${tok}`);
    return Number(tok);
  }

  function assemble(src) {
    const lines = [], labels = {};
    src.split("\n").forEach((raw, lineNo) => {
      const line = raw.split(";")[0].trim();
      if (!line) return;
      if (line.endsWith(":") && !line.includes(" ")) { labels[line.slice(0, -1)] = lines.length; return; }
      const m = line.match(/^(\S+)\s*(.*)$/);
      const op = m[1].toUpperCase(), arg = m[2].trim() || null;
      if (!(op in OPS)) throw new VMError(`unknown instruction ${m[1]}`);
      lines.push({ op, arg, line: lineNo });
    });
    return lines.map(({ op, arg, line }) => {
      let a = null;
      if (op === "JUMP" || op === "JUMPI") { if (!(arg in labels)) throw new VMError(`unknown label ${arg}`); a = labels[arg]; }
      else if (op === "PUSH" || op === "ARG" || op === "REQUIRE" || op === "REVERT") a = literal(arg);
      return { op, arg: a, line };
    });
  }

  // Runs until RETURN/STOP. Returns {gas, hits}. Throws VMError / OutOfGas (with .gas, .hits).
  function run(prog, ctx, gasLimit, metered = true, maxSteps = 2e6) {
    const stack = []; let pc = 0, gas = 0, steps = 0, last = null; const hits = new Map();
    const fail = (E, msg) => { const e = new E(msg); e.gas = gas; e.steps = steps; e.hits = hits; e.last = last; throw e; };
    const pop = () => (stack.length ? stack.pop() : fail(VMError, `stack underflow at ${pc}`));
    const push = (v) => { if (stack.length >= MAX_STACK) fail(VMError, "stack overflow"); stack.push(v); };
    const num = (v) => (typeof v === "number" ? v : fail(VMError, `expected a number, got ${JSON.stringify(v)}`));
    const sent = () => ctx.sends.reduce((t, [, a]) => t + a, 0);
    while (pc < prog.length) {
      const { op, arg, line } = prog[pc];
      const cost = GAS[op] || 1;
      if (metered) {
        if (gas + cost > gasLimit) fail(OutOfGas, `out of gas after ${gas} gas (limit ${gasLimit})`);
        gas += cost;
      }
      steps++;
      if (steps > maxSteps) fail(VMError, "step limit reached");
      hits.set(line, (hits.get(line) || 0) + 1); last = line;
      pc++;
      switch (op) {
        case "PUSH": push(arg); break;
        case "POP": pop(); break;
        case "DUP": { const v = pop(); push(v); push(v); break; }
        case "SWAP": { const b = pop(), a = pop(); push(b); push(a); break; }
        case "OVER": { const b = pop(), a = pop(); push(a); push(b); push(a); break; }
        case "ADD": case "SUB": case "MUL": case "DIV": case "MOD": case "LT": case "GT": case "AND": case "OR": {
          const b = num(pop()), a = num(pop());
          if ((op === "DIV" || op === "MOD") && b === 0) fail(VMError, "division by zero");
          push({ ADD: a + b, SUB: a - b, MUL: a * b, DIV: Math.floor(a / (b || 1)), MOD: a % (b || 1),
                 LT: +(a < b), GT: +(a > b), AND: +(!!a && !!b), OR: +(!!a || !!b) }[op]);
          break;
        }
        case "EQ": { const b = pop(), a = pop(); push(+(a === b)); break; }
        case "NOT": push(+!num(pop())); break;
        case "JUMP": pc = arg; break;
        case "JUMPI": if (num(pop())) pc = arg; break;
        case "METHOD": push(ctx.method); break;
        case "ARG": if (arg >= ctx.args.length) fail(VMError, `missing argument ${arg}`); push(ctx.args[arg]); break;
        case "NARGS": push(ctx.args.length); break;
        case "CALLER": push(ctx.caller); break;
        case "VALUE": push(ctx.value); break;
        case "SELF": push(ctx.address); break;
        case "HEIGHT": push(ctx.height); break;
        case "BALANCE": push(ctx.balance - sent()); break;
        case "SLOAD": { const k = String(pop()); push(k in ctx.storage ? ctx.storage[k] : 0); break; }
        case "SSTORE": { const v = pop(), k = String(pop()); ctx.storage[k] = v; break; }
        case "SEND": {
          const amount = num(pop()), to = pop();
          if (typeof to !== "string" || !to.startsWith("nyx")) fail(VMError, `SEND to invalid address ${JSON.stringify(to)}`);
          if (amount <= 0) fail(VMError, "SEND amount must be positive");
          if (amount > ctx.balance - sent()) fail(VMError, "contract balance too low for SEND");
          ctx.sends.push([to, amount]); break;
        }
        case "LOG": ctx.logs.push(pop()); break;
        case "REQUIRE": if (!num(pop())) fail(VMError, `require failed: ${arg}`); break;
        case "REVERT": fail(VMError, `reverted: ${arg}`); break;
        case "RETURN": ctx.ret = pop(); return { gas, hits, steps, last };
        case "STOP": return { gas, hits, steps, last };
      }
    }
    return { gas, hits, steps, last };
  }

  const deployGas = (src) => DEPLOY_BASE_GAS + Math.floor(new TextEncoder().encode(src).length / 16);
  return { assemble, run, deployGas, VMError, OutOfGas, GAS_PER_NYX, MAX_TX_GAS };
})();
