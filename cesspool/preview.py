"""Check a transaction before it is sent: /tx/preview. A raw transaction (hex) or a signed PSBT is
graded exactly as a waiting or mined one is, and the node is asked whether it would accept it
(testmempoolaccept). Nothing is broadcast, and nothing is kept.

tools/preview_server.py answers POST /tx/preview/check with check()'s result, one request at a time.
"""
import base64, binascii, re

from . import mempool, process, rpc

MAX_HEX = 2 * 400_000          # no standard transaction is larger than 400 kB; its weight is checked after decoding
MAX_WEIGHT = 400_000           # the most a node relays
MISSING_SHOWN = 50
HEX = re.compile(r"^[0-9a-fA-F]+$")


class Refused(Exception):
    """Something the reader can fix: said back to them as it is."""


def parse(text):
    """The transaction's hex from what was pasted: hex, or a PSBT in base64 or hex."""
    text = "".join((text or "").split())
    if not text:
        raise Refused("Paste a raw transaction in hex, or a signed PSBT.")
    if len(text) > 2 * MAX_HEX:
        raise Refused("That is larger than any transaction a node relays (400 kB).")
    if text.startswith("cHNidP"):
        try:
            return "psbt", base64.b64decode(text, validate=True).hex(), text
        except binascii.Error:
            raise Refused("That looks like a PSBT, but it is not valid base64.")
    if not HEX.match(text) or len(text) % 2:
        raise Refused("A raw transaction is hexadecimal characters only: 0 to 9 and a to f.")
    if text.lower().startswith("70736274ff"):
        return "psbt", text.lower(), base64.b64encode(bytes.fromhex(text)).decode()
    if len(text) > MAX_HEX:
        raise Refused("That is larger than any transaction a node relays (400 kB).")
    return "hex", text.lower(), None


def check(node, text):
    kind, hx, psbt = parse(text)
    if kind == "psbt":
        try:
            done = node.call("finalizepsbt", psbt, True, timeout=30)
        except rpc.RpcError as e:
            raise Refused(f"Your node could not read that PSBT: {e}")
        if not done.get("complete") or not done.get("hex"):
            raise Refused("That PSBT is not fully signed yet. Sign it, then check it: what it carries can sit in its signatures.")
        hx = done["hex"]
    if len(hx) > MAX_HEX:
        raise Refused("That is larger than any transaction a node relays (400 kB).")
    try:
        t = node.call("decoderawtransaction", hx, timeout=20)
    except rpc.RpcError as e:
        raise Refused(f"Your node does not read that as a transaction: {e}")
    t["hex"] = hx
    if t.get("weight", 0) > MAX_WEIGHT:
        raise Refused("That is heavier than any transaction a node relays (400,000 weight units).")
    seen = set()
    for v in t["vin"]:
        op = (v.get("txid"), v.get("vout"))
        if op in seen:
            raise Refused("It spends the same coin twice, so no node would accept it.")
        seen.add(op)
    out = {"txid": t["txid"], "size": t["size"], "vsize": t["vsize"], "weight": t["weight"]}

    # What the node itself says: would it take this now?
    try:
        acc = node.call("testmempoolaccept", [hx], 0, timeout=40)[0]  # no fee ceiling: a high fee is the sender's choice
        out["accept"] = {"allowed": bool(acc.get("allowed")), "reason": acc.get("reject-reason") or "",
                         "details": acc.get("reject-details") or "", "fee": mempool.sats((acc.get("fees") or {}).get("base", 0)) if acc.get("allowed") else None}
    except (rpc.RpcError, IndexError, AttributeError, TypeError) as e:
        out["accept"] = {"allowed": None, "reason": str(e)}

    # Its inputs: confirmed coins, or outputs of transactions waiting in the mempool (gettxout with mempool).
    ins = [v for v in t["vin"] if "coinbase" not in v]
    if not ins:
        raise Refused("That is a coinbase transaction: only a miner makes one, inside a block.")
    # A coin that a waiting transaction already spends (this one, when it is waiting already, or the one
    # it would replace) is not in the mempool's view of the coins: then the confirmed coins are asked,
    # and for an output of a waiting parent, the parent itself.
    got = []
    for i in range(0, len(ins), mempool.RPC_BATCH):
        got += node.batch([("gettxout", [v["txid"], v["vout"], True]) for v in ins[i:i + mempool.RPC_BATCH]], timeout=30)
    todo = [v for v, o in zip(ins, got) if not isinstance(o, dict)]
    for v, o in zip(ins, got):
        if isinstance(o, dict):
            v["prevout"] = mempool.slim(o)
    if todo:
        for v, o in zip(todo, [o for i in range(0, len(todo), mempool.RPC_BATCH)
                               for o in node.batch([("gettxout", [v["txid"], v["vout"], False]) for v in todo[i:i + mempool.RPC_BATCH]], timeout=30)]):
            if isinstance(o, dict):
                v["prevout"] = mempool.slim(o)
    todo = [v for v in todo if "prevout" not in v]
    if todo:
        parents = sorted({v["txid"] for v in todo})
        found = {}
        for i in range(0, len(parents), mempool.RPC_BATCH):
            chunk = parents[i:i + mempool.RPC_BATCH]
            found.update(zip(chunk, node.batch([("getrawtransaction", [p, 1]) for p in chunk], timeout=30)))
        for v in todo:
            p = found.get(v["txid"])
            if isinstance(p, dict) and not p.get("blockhash") and v["vout"] < len(p.get("vout") or []):
                v["prevout"] = mempool.slim(p["vout"][v["vout"]])
    missing = [f'{v["txid"]}:{v["vout"]}' for v in ins if "prevout" not in v]
    if missing:
        # Spent already, never existed, or in a block this node has pruned: no fee and no grade without them.
        out["missing"], out["missing_n"] = missing[:MISSING_SHOWN], len(missing)
        return out
    fee = sum(mempool.sats(v["prevout"]["value"]) for v in ins) - sum(mempool.sats(o["value"]) for o in t["vout"])
    if fee < 0:
        raise Refused("Its outputs add up to more than the coins it spends, so no node would accept it.")
    t["fee"] = fee / 1e8
    rows = process.run_checker([t], timeout=60)
    rec, tier, spam, k = mempool.grade_one(t, rows.get(t["txid"]))
    if rec.get("e"):
        tier = -1
    out.update({"rec": rec, "tier": tier, "fee": fee})
    # Already known here? The page links to it.
    try:
        node.call("getmempoolentry", t["txid"], timeout=10)
        out["waiting"] = True
    except rpc.RpcError:
        out["waiting"] = False
    return out
