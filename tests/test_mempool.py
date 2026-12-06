"""The mempool watcher (cesspool/mempool.py): a waiting transaction is graded exactly as the same one in
a block, what leaves is told apart (mined, replaced, gone), and the projected blocks keep parents before
children, the node's template first, and the chain's weight limit."""
import copy, gzip, json, os, time, unittest

import support
import fakenode


def read(path):
    with gzip.open(path) as f:
        return json.load(f)


class Harness:
    """A fake node with a stored block's transactions waiting in its mempool, and a Tank on it. The
    engine's answers come from the fixture's stored rows unless the real engine is there."""

    def __init__(self, ns, name="blake2b-981499", engine=False, chain="blake2b"):
        self.block = support.block(name)
        h = self.block["height"]
        self.chain = fakenode.Chain({h: self.block}, header_bytes=164 if chain == "blake2b" else 80,
                                    fork_hash=support.BLAKE2B_961640 if chain == "blake2b" else None)
        self.chain.add_mempool(self.block["tx"][1:])
        self.node = fakenode.Node(self.chain, "a", "b")
        self.ns = ns
        self.mempool = ns.module("mempool")
        self.mempool.Store = mirror_store(self.mempool.Store, os.path.join(ns.out, "d", "m"))
        rpc = ns.module("rpc")
        if not engine:
            rows = support.rows(name)
            ns.module("mempool").run_checker = lambda txs, timeout=None: {t["txid"]: rows[t["txid"]] for t in txs if t["txid"] in rows}
        self.tank = self.mempool.Tank(rpc.Client(self.node.url, "a", "b"), ns.out, chain)

    def turn(self):
        return self.tank.turn()

    def close(self):
        self.node.close()

    def m(self, rel):
        return os.path.join(self.ns.out, "d", "m", rel)


def mirror_store(Store, root):
    """The watcher keeps its files in memory and serves them (mempool.make_server); for the tests, a
    store that also writes each to disk, as <name>.gz, and only when its bytes change, so that tests
    can read them, and see which were written, as files."""
    class Mirror(Store):
        def put(self, name, obj, text=None):
            super().put(name, obj, text)
            path = os.path.join(root, name + ".gz")
            data = self.files[name]
            try:
                with open(path, "rb") as f:
                    if f.read() == data:
                        return
            except OSError:
                pass
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)

        def drop(self, name):
            super().drop(name)
            path = os.path.join(root, name + ".gz")
            try:
                os.remove(path)
                d = os.path.dirname(path)
                if d != root and not os.listdir(d):
                    os.rmdir(d)
            except OSError:
                pass

        def drop_prefix(self, prefix):
            for n in self.names(prefix):
                self.drop(n)
    return Mirror


def records(ns, name):
    """The transaction records process.process_block writes for a stored block, by txid."""
    b = support.block(name)
    txd, _ = ns.module("process").process_block(b, support.rows(name))
    return {r["id"]: r for r in txd["tx"]}


@unittest.skipUnless(support.HAVE_REORG_WATCH, "needs reorg-watch (REORG_WATCH_REAL)")
class GradeTests(unittest.TestCase):
    def test_a_waiting_transaction_grades_as_it_does_in_its_block(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                hn.turn()
                want = records(ns, "blake2b-981499")
                got = {}
                for name in os.listdir(hn.m("i")):
                    got.update(read(hn.m("i/" + name)))
                self.assertEqual(set(got), set(want))
                for t, rec in got.items():
                    mp = rec.pop("mp")
                    self.assertEqual(rec, want[t], t)
                    self.assertEqual(mp["fee"], want[t]["f"])
                    self.assertEqual(mp["vsize"], want[t]["vs"])
            finally:
                hn.close()

    @unittest.skipUnless(support.HAVE_CHECKER, "needs the engine (PLUMB_CHECK_BIN)")
    def test_and_with_the_real_engine(self):
        with support.cesspool({"PLUMB_CHECK_BIN": support.CHECKER}) as ns:
            hn = Harness(ns, engine=True)
            try:
                hn.turn()
                want = records(ns, "blake2b-981499")
                got = {}
                for name in os.listdir(hn.m("i")):
                    got.update(read(hn.m("i/" + name)))
                for t, rec in got.items():
                    rec.pop("mp")
                    self.assertEqual(rec, want[t], t)
            finally:
                hn.close()

    def test_the_summary_counts_clean_gray_and_sewage(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                hn.turn()
                s = read(hn.m("summary.json.gz"))
                want = records(ns, "blake2b-981499")
                tiers = [r.get("k", "clean") for r in want.values()]
                self.assertEqual(s["count"], len(want))
                self.assertEqual(s["mix"]["clean"][0], tiers.count("clean"))
                self.assertEqual(s["mix"]["gray"][0], tiers.count("gray"))
                self.assertEqual(s["mix"]["sewage"][0], tiers.count("sewage"))
                self.assertEqual(s["mix"]["ungraded"][0], 0)
                self.assertEqual(s["software"], "Bitcoin Knots 29.5.1")
                self.assertEqual(len(s["latest"]), min(hn.mempool.LATEST, len(want)))
                self.assertEqual(s["latest"][0]["time"], max(e["time"] for e in hn.chain.entries.values()))
                self.assertEqual(read(hn.m("tip.json.gz"))["n"], len(want))
            finally:
                hn.close()


@unittest.skipUnless(support.HAVE_REORG_WATCH, "needs reorg-watch (REORG_WATCH_REAL)")
class DepartureTests(unittest.TestCase):
    def test_mined_replaced_and_gone(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                hn.turn()
                txs = hn.block["tx"][1:]
                singles = [t for t in txs if not hn.chain.entries[t["txid"]]["depends"]
                           and not any(t["txid"] in e["depends"] for e in hn.chain.entries.values())]
                mined, replaced, dropped = singles[0], singles[1], singles[2]
                # A new block holding `mined`.
                blk = {"height": hn.block["height"] + 1, "hash": "ab" * 32, "tx": [hn.block["tx"][0], mined]}
                hn.chain.mine(blk)
                # `replaced` is replaced by a copy that spends its first input and pays more.
                rbf = copy.deepcopy(replaced)
                rbf["txid"] = rbf["hash"] = "cd" * 32
                rbf["fee"] = replaced["fee"] * 2
                for v in rbf["vin"]:
                    v["prevout"] = hn.chain.utxo.get(f'{v["txid"]}:{v["vout"]}') or v.get("prevout")
                hn.chain.remove_mempool([replaced["txid"]])
                hn.chain.add_mempool([rbf])
                hn.chain.remove_mempool([dropped["txid"]])
                hn.turn()
                gone = {}
                for name in os.listdir(hn.m("x")):
                    gone.update(read(hn.m("x/" + name)))
                self.assertEqual(gone[mined["txid"]]["s"], "mined")
                self.assertEqual(gone[mined["txid"]]["h"], blk["height"])
                self.assertEqual(gone[replaced["txid"]]["s"], "replaced")
                self.assertEqual(gone[replaced["txid"]]["by"], rbf["txid"])
                self.assertEqual(gone[dropped["txid"]]["s"], "gone")
                live = {}
                for name in os.listdir(hn.m("i")):
                    live.update(read(hn.m("i/" + name)))
                self.assertNotIn(mined["txid"], live)
                self.assertIn(rbf["txid"], live)
                # Tombstones survive a restart (written to the state file when the watcher stops), and a
                # day later they are gone.
                hn.tank.save_state(full=True)
                tank2 = hn.mempool.Tank(hn.tank.node, ns.out, "blake2b")
                self.assertIn(replaced["txid"], tank2.gone)
                for g in tank2.gone.values():
                    g["t"] -= 2 * 86400
                tank2.turn()
                self.assertEqual(files(hn, "x"), {})
            finally:
                hn.close()

    def test_a_child_waits_for_its_parent_and_its_prevouts_come_from_it(self):
        # The SHA256 fixture has two transactions that spend another of the same block.
        with support.cesspool(chain="sha256") as ns:
            hn = Harness(ns, name="sha256-975450-cut", chain="sha256")
            try:
                kids = [t for t, e in hn.chain.entries.items() if e["depends"]]
                self.assertTrue(kids)
                want = records(ns, "sha256-975450-cut")
                hn.turn()
                live = {}
                for name in os.listdir(hn.m("i")):
                    live.update(read(hn.m("i/" + name)))
                for k in kids:
                    self.assertIn(k, live)
                    self.assertEqual({x: v for x, v in live[k].items() if x != "mp"}, want[k])  # prevouts from the waiting parent
                    self.assertEqual(live[k]["mp"]["parents"], hn.chain.entries[k]["depends"])
                    for p in hn.chain.entries[k]["depends"]:
                        self.assertIn(k, live[p]["mp"]["children"])
            finally:
                hn.close()


@unittest.skipUnless(support.HAVE_REORG_WATCH, "needs reorg-watch (REORG_WATCH_REAL)")
class ProjectionTests(unittest.TestCase):
    def test_the_template_is_the_next_block_and_the_rest_follow_by_fee(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                ids = list(hn.chain.mempool)
                hn.chain.template = ids[:5]
                hn.turn()
                b0 = read(hn.m("b/0.json.gz"))
                self.assertEqual((b0["source"], b0["ids"]), ("template", ids[:5]))
                rest = read(hn.m("b/1.json.gz"))
                self.assertEqual(rest["source"], "fee")
                self.assertEqual(set(rest["ids"]), set(ids[5:]))
            finally:
                hn.close()

    def test_without_a_template_parents_come_before_children_within_the_weight_limit(self):
        with support.cesspool({"CESSPOOL_CHAIN": "blake2b"}) as ns:
            hn = Harness(ns)
            try:
                hn.chain.template_error = "Support for 'blake2b' rule requires explicit client support"
                hn.mempool.COINBASE_RESERVE = 0
                # A small cap, so the 30 transactions need several blocks.
                cap = sum(e["weight"] for e in hn.chain.entries.values()) // 3
                ns.module("local").block_max_weight = lambda _: cap
                hn.turn()
                seen, n = set(), 0
                while os.path.exists(hn.m(f"b/{n}.json.gz")):
                    b = read(hn.m(f"b/{n}.json.gz"))
                    self.assertEqual(b["source"], "fee")
                    self.assertLessEqual(b["weight"], cap)
                    for t in b["ids"]:
                        for p in hn.chain.entries[t]["depends"]:
                            self.assertIn(p, seen | set(b["ids"][:b["ids"].index(t)]), "a parent after its child")
                    seen |= set(b["ids"])
                    n += 1
                self.assertGreater(n, 1)
                self.assertEqual(seen, set(hn.chain.mempool))
            finally:
                hn.close()

    def test_the_blake2b_template_asks_for_the_blake2b_rule(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                asked = []
                real = hn.chain.rpc

                def spy(method, params):
                    if method == "getblocktemplate":
                        asked.append(params[0]["rules"])
                    return real(method, params)

                hn.chain.rpc = spy
                hn.turn()
                self.assertEqual(asked[0], ["segwit", "blake2b"])
                hn.tank.chain = "sha256"
                hn.tank.project()
                self.assertEqual(asked[-1], ["segwit"])
            finally:
                hn.close()

    def test_fee_levels(self):
        with support.cesspool() as ns:
            mp = ns.module("mempool")
            tank = mp.Tank.__new__(mp.Tank)
            tank.info = {"mempoolminfee": 0.00001}
            one = [{"weight": 10000, "cap": 800000, "median": 5.0}]
            self.assertEqual(tank.fees(one), {"all": 1.0, "fits": True})
            many = [{"weight": 790000, "cap": 800000, "median": m} for m in (20.0, 30.0, 4.0, 2.0)]
            self.assertEqual(tank.fees(many), {"high": 20.0, "medium": 20.0, "low": 4.0, "none": 1.0, "fits": False})
            self.assertEqual(tank.fees([]), {"all": 1.0, "fits": True})


class SoftwareTests(unittest.TestCase):
    def test_names(self):
        with support.cesspool() as ns:
            name = ns.module("mempool").software_name
            self.assertEqual(name("/Satoshi:29.5.1/Knots:20260508/"), "Bitcoin Knots 29.5.1")
            self.assertEqual(name("/Satoshi:32.1.0/KnotsSHA256:20261113/"), "Bitcoin Knots SHA256 32.1.0")
            self.assertEqual(name("/Satoshi:30.0.0/"), "Bitcoin Core 30.0.0")
            self.assertEqual(name(""), "")


@unittest.skipUnless(support.HAVE_REORG_WATCH, "needs reorg-watch (REORG_WATCH_REAL)")
class ScratchTests(unittest.TestCase):
    def test_full_scratch_falls_back_to_home(self):
        with support.cesspool() as ns:
            mp, home = ns.module("mempool"), ns.module("process").HOME
            tried, real = [], mp.checker_in
            mp.SCRATCH = os.path.join(home, "shm")
            os.makedirs(mp.SCRATCH)

            def checker_in(where, txs, timeout):
                tried.append(where)
                if where == mp.SCRATCH:
                    raise OSError(28, "No space left on device")
                return {"ok": True}
            mp.checker_in = checker_in
            self.assertEqual(mp.run_checker([]), {"ok": True})
            self.assertEqual(tried, [mp.SCRATCH, home])
            mp.SCRATCH, tried[:] = home, []
            mp.checker_in = lambda where, txs, timeout: (tried.append(where), (_ for _ in ()).throw(OSError(28, "full")))[1]
            with self.assertRaises(OSError):
                mp.run_checker([])
            self.assertEqual(tried, [home])
            mp.checker_in = real


class WriteTests(unittest.TestCase):
    def test_a_quiet_turn_writes_nothing_and_a_change_writes_only_its_shard(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                hn.turn()
                stamp = {n: os.path.getmtime(hn.m("i/" + n)) for n in os.listdir(hn.m("i"))}
                time.sleep(0.05)
                self.assertFalse(hn.turn())       # nothing changed: nothing done
                victim = next(iter(t for t, e in hn.chain.entries.items() if not e["depends"]
                                   and not any(t in x["depends"] for x in hn.chain.entries.values())))
                hn.chain.remove_mempool([victim])
                hn.turn()
                now = set(os.listdir(hn.m("i")))
                changed = {n for n in now if os.path.getmtime(hn.m("i/" + n)) != stamp.get(n)} | (set(stamp) - now)
                self.assertIn(victim[:3] + ".json.gz", changed)
                self.assertLess(len(changed), len(stamp))
            finally:
                hn.close()


def files(hn, d):
    out = {}
    if os.path.isdir(hn.m(d)):
        for name in os.listdir(hn.m(d)):
            out.update(read(hn.m(d + "/" + name)))
    return out


def loner(hn, skip=()):
    """A waiting transaction with no waiting parent or child."""
    return next(t for t, e in hn.chain.entries.items() if not e["depends"] and t not in skip
                and not any(t in x["depends"] for x in hn.chain.entries.values()))


@unittest.skipUnless(support.HAVE_REORG_WATCH, "needs reorg-watch (REORG_WATCH_REAL)")
class TroubleTests(unittest.TestCase):
    """What the reviews of the watcher found: a turn that fails half way, a transaction the engine
    fails on, a block landing between two calls, a node reloading its mempool, the grading cap."""

    def test_what_left_is_noted_even_when_grading_fails(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                hn.turn()
                victim = loner(hn)
                newcomer = support.block("sha256-975450-cut")["tx"][1]
                hn.chain.remove_mempool([victim])
                hn.chain.add_mempool([newcomer])
                proc = ns.module("mempool")
                good = proc.run_checker

                def boom(txs, timeout=None):
                    raise hn.ns.module("rpc").Unreachable("the node went away")
                proc.run_checker = boom
                with self.assertRaises(Exception):
                    hn.turn()
                proc.run_checker = good
                self.assertEqual(hn.tank.gone[victim]["s"], "gone")
                hn.turn()
                self.assertEqual(files(hn, "x")[victim]["s"], "gone")
                self.assertNotIn(victim, files(hn, "i"))
            finally:
                hn.close()

    def test_a_transaction_the_engine_fails_on_does_not_stop_the_rest(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                proc = ns.module("mempool")
                good = proc.run_checker
                bad = sorted(hn.chain.mempool)[3]

                def picky(txs, timeout=None):
                    if any(t["txid"] == bad for t in txs):
                        raise RuntimeError("plumb-check failed")
                    return good(txs)
                proc.run_checker = picky
                hn.turn()
                live = files(hn, "i")
                self.assertEqual(set(live), set(hn.chain.mempool))
                self.assertEqual(live[bad].get("e"), 1)           # shown unchecked
                self.assertTrue(all("ug" not in r for r in live.values()))
                self.assertTrue(os.path.exists(hn.m("tip.json.gz")))
            finally:
                hn.close()

    def test_a_block_landing_between_the_mempool_and_the_tip_still_reads_as_mined(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                hn.turn()
                a = loner(hn)
                tx = next(t for t in hn.block["tx"] if t["txid"] == a)
                blk = {"height": hn.block["height"] + 1, "hash": "ab" * 32, "tx": [hn.block["tx"][0], tx]}
                hn.chain.mine(blk, leave=False)     # the node lists it still, and has the block
                hn.chain.mempool_seq += 1
                hn.turn()
                self.assertIn(a, files(hn, "i"))
                hn.chain.remove_mempool([a])        # gone from the list a turn later
                hn.turn()
                self.assertEqual(files(hn, "x")[a], {"s": "mined", "t": files(hn, "x")[a]["t"], "h": blk["height"]})
            finally:
                hn.close()

    def test_a_transaction_that_comes_back_loses_its_note(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                hn.turn()
                a = loner(hn)
                tx = next(t for t in hn.block["tx"] if t["txid"] == a)
                hn.chain.remove_mempool([a])
                hn.turn()
                self.assertIn(a, files(hn, "x"))
                hn.chain.add_mempool([tx])
                hn.turn()
                self.assertNotIn(a, files(hn, "x"))
                self.assertIn(a, files(hn, "i"))
            finally:
                hn.close()

    def test_a_node_loading_its_mempool_shows_no_old_numbers(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                hn.turn()
                hn.chain.mempool_loaded = False
                hn.turn()
                s = read(hn.m("summary.json.gz"))
                self.assertTrue(s["loading"])
                self.assertEqual(s["count"], 0)
                self.assertFalse(os.path.exists(hn.m("i")))
                hn.chain.mempool_loaded = True
                hn.turn()
                self.assertEqual(set(files(hn, "i")), set(hn.chain.mempool))
            finally:
                hn.close()

    def test_a_restart_leaves_no_old_pointers(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                hn.turn()
                hn.mempool.Tank(hn.tank.node, ns.out, "blake2b")
                for name in ("tip.json.gz", "summary.json.gz", "i", "b"):
                    self.assertFalse(os.path.exists(hn.m(name)), name)
            finally:
                hn.close()

    def test_over_the_cap_the_best_paying_are_graded_and_the_rest_listed(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                mp = hn.mempool
                mp.MAX_GRADED, mp.GRADE_BATCH = 10, 4
                for _ in range(6):
                    hn.turn()
                graded = {t for t, e in hn.tank.txs.items() if e.graded}
                self.assertEqual(hn.tank.n_graded, len(graded))
                self.assertLessEqual(len(graded), 10 + 4)
                live = files(hn, "i")
                self.assertEqual(set(live), set(hn.chain.mempool))  # every waiting one has a page
                self.assertEqual({t for t, r in live.items() if "ug" not in r}, graded)
                rates = sorted((e.anc_rate for e in hn.tank.txs.values()), reverse=True)
                lowest = min(hn.tank.txs[t].anc_rate for t in graded)
                self.assertGreaterEqual(lowest, rates[min(len(rates), 10) - 1] - 1e-9 if len(graded) >= 10 else 0)
                # a newcomer paying more than anything graded takes a place
                rich = copy.deepcopy(support.block("sha256-975450-cut")["tx"][1])
                rich["fee"] = 10.0
                hn.chain.add_mempool([rich])
                hn.turn()
                self.assertTrue(hn.tank.txs[rich["txid"]].graded)
                self.assertLessEqual(hn.tank.n_graded, 10 + 4)
            finally:
                hn.close()

    def test_projection_waits_ten_seconds_unless_a_block_arrives(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                hn.turn()
                first = hn.tank.last_project
                a = loner(hn)
                hn.chain.remove_mempool([a])
                hn.turn()
                self.assertEqual(hn.tank.last_project, first)
                hn.tank.last_project -= 11
                hn.chain.remove_mempool([loner(hn, {a})])
                hn.turn()
                self.assertGreater(hn.tank.last_project, first)
            finally:
                hn.close()


@unittest.skipUnless(support.HAVE_REORG_WATCH, "needs reorg-watch (REORG_WATCH_REAL)")
class MoreTroubleTests(unittest.TestCase):
    def test_a_replacement_of_one_never_graded_reads_as_replaced(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                hn.mempool.MAX_GRADED, hn.mempool.GRADE_BATCH = 0, 1   # nothing graded at all
                hn.turn()
                fresh = support.block("sha256-975450-cut")["tx"][1]
                hn.chain.add_mempool([fresh])                          # arrives after the first turn
                hn.turn()
                self.assertFalse(hn.tank.txs[fresh["txid"]].graded)
                rbf = copy.deepcopy(fresh)
                rbf["txid"] = rbf["hash"] = "ef" * 32
                rbf["fee"] = fresh["fee"] * 2
                hn.chain.remove_mempool([fresh["txid"]])
                hn.chain.add_mempool([rbf])
                hn.turn()
                g = files(hn, "x")[fresh["txid"]]
                self.assertEqual((g["s"], g["by"]), ("replaced", rbf["txid"]))
                self.assertGreater(g["to"], g["rate"])
            finally:
                hn.close()

    def test_a_failed_write_keeps_the_record_for_the_next_turn(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                real, n = hn.tank.store.put, [0]

                def full(name, obj, text=None):
                    n[0] += 1
                    if n[0] == 3:
                        raise OSError(12, "Cannot allocate memory")
                    return real(name, obj, text)
                hn.tank.store.put = full
                with self.assertRaises(OSError):
                    hn.turn()
                hn.turn()
                live = files(hn, "i")
                self.assertEqual(set(live), set(hn.chain.mempool))
                self.assertTrue(all("ug" not in r for r in live.values()))
            finally:
                hn.close()


@unittest.skipUnless(support.HAVE_REORG_WATCH, "needs reorg-watch (REORG_WATCH_REAL)")
class LoneFailureTests(unittest.TestCase):
    def test_a_lone_transaction_the_engine_fails_on_still_lets_the_files_be_written(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                hn.turn()
                fresh = support.block("sha256-975450-cut")["tx"][1]
                proc = ns.module("mempool")
                good = proc.run_checker

                def picky(txs, timeout=None):
                    if any(t["txid"] == fresh["txid"] for t in txs):
                        raise RuntimeError("plumb-check failed")
                    return good(txs)
                proc.run_checker = picky
                hn.chain.add_mempool([fresh])
                for i in range(3):
                    if i < 2:
                        with self.assertRaises(RuntimeError):
                            hn.turn()
                        self.assertEqual(files(hn, "i")[fresh["txid"]].get("ug"), 1)   # listed, while it waits
                        hn.chain.mempool_seq += 1
                    else:
                        hn.turn()
                rec = files(hn, "i")[fresh["txid"]]
                self.assertEqual(rec.get("e"), 1)
                self.assertEqual(hn.tank.txs[fresh["txid"]].tier, -1)                  # never counted clean
            finally:
                hn.close()


@unittest.skipUnless(support.HAVE_REORG_WATCH, "needs reorg-watch (REORG_WATCH_REAL)")
class HistoryTests(unittest.TestCase):
    def test_history_replacements_and_kinds(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                hn.turn()
                day = read(hn.m("h/24h.json.gz"))
                self.assertEqual(len(day), 1)
                row = day[0]
                total = sum(e["vsize"] for e in hn.chain.entries.values())
                self.assertEqual(sum(row[1:5]), total)          # by grade
                self.assertEqual(sum(row[6:]), total)           # by fee band
                self.assertEqual(row[5], len(hn.chain.mempool))
                b0 = read(hn.m("b/0.json.gz"))
                for r in b0["map"]:
                    self.assertEqual(len(r), 5)
                    if r[4] >= 0:
                        self.assertTrue(b0["kinds"][r[4]])
                self.assertTrue(b0["kinds"])
                # a replacement: listed, and named on both sides
                a = loner(hn)
                tx = copy.deepcopy(next(t for t in hn.block["tx"] if t["txid"] == a))
                tx["txid"] = tx["hash"] = "ab" * 32
                tx["fee"] *= 3
                hn.chain.remove_mempool([a])
                hn.chain.add_mempool([tx])
                hn.turn()
                s = read(hn.m("summary.json.gz"))
                self.assertEqual((s["replacements"][0]["old"], s["replacements"][0]["new"]), (a, tx["txid"]))
                self.assertEqual(files(hn, "i")[tx["txid"]]["mp"]["replaces"], [a])
                # the history survives a restart
                hn.tank.save_state()
                t2 = hn.mempool.Tank(hn.tank.node, ns.out, "blake2b")
                self.assertEqual(len(t2.day), 1)
                self.assertEqual(t2.replacements[0]["old"], a)
            finally:
                hn.close()


class StateFileTests(unittest.TestCase):
    def test_a_bad_state_file_keeps_only_what_is_sound(self):
        with support.cesspool() as ns:
            mp = ns.module("mempool")
            now = int(time.time())
            good = [now - 120] + [1] * 11
            rows = [good, [now - 60, float("nan")] + [1] * 10, [now + 3600] + [1] * 11, ["x"] + [1] * 11, [now - 30] + [1] * 5]
            reps = [{"old": "a" * 64, "new": "b" * 64, "t": now, "from": 1.0, "to": 2.0}, {}, {"old": "x", "new": "b" * 64, "t": now, "from": 1, "to": 2}]
            with open(mp.STATE, "w") as f:
                f.write(json.dumps({"history": {"24h": rows, "7d": rows}, "replacements": reps, "replaced_of": {"c" * 64: ["a" * 64, 5]}}))
            t = mp.Tank(None, ns.out, "blake2b")
            self.assertEqual(t.day, [good])
            self.assertEqual(t.week, [good])
            self.assertEqual([r["old"] for r in t.replacements], ["a" * 64])
            self.assertEqual(t.replaced_of, {"c" * 64: ["a" * 64]})
            with open(mp.STATE, "w") as f:
                f.write('{"history": [1, 2]}')
            t = mp.Tank(None, ns.out, "blake2b")
            self.assertEqual((t.day, t.week), ([], []))


@unittest.skipUnless(support.HAVE_REORG_WATCH, "needs reorg-watch (REORG_WATCH_REAL)")
class AuditTests(unittest.TestCase):
    def test_a_block_against_the_template_from_just_before_it(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                ids = list(hn.chain.mempool)
                hn.chain.template = ids[:10]
                for e in hn.chain.entries.values():
                    e["time"] = 1700000000                       # long before the template
                hn.turn()                                      # the template, on the current tip
                foreign = support.block("sha256-975450-cut")["tx"][1]   # never in the node's mempool
                by = {t["txid"]: t for t in hn.block["tx"]}
                had = ids[12]                                   # in the mempool, not in the template
                blk = {"height": hn.block["height"] + 1, "hash": "ab" * 32, "previousblockhash": hn.block["hash"], "time": 1800000999,
                       "tx": [hn.block["tx"][0]] + [by[t] for t in ids[:8]] + [by[had], foreign]}
                hn.chain.mine(blk)
                # the updater grades the block: its record says what each transaction is
                local = ns.module("local")
                os.makedirs(local.TXD, exist_ok=True)
                with open(f"{local.TXD}/{blk['height']}.json", "w") as f:
                    json.dump({"hash": blk["hash"], "ws": "some-pool", "tx": [{"id": t["txid"], "k": "sewage" if t is foreign else "clean"} for t in blk["tx"][1:]]}, f)
                hn.turn()
                a = read(hn.m(f"audit/{blk['height']}.json.gz"))
                self.assertEqual((a["tmpl"], a["blk"], a["both"]), (10, 10, 8))
                self.assertEqual(a["added"][0], [foreign["txid"], 2, 0])      # sewage the node never had, first
                self.assertIn([had, 0, 1], a["added"])
                self.assertEqual({x[0] for x in a["left"]}, set(ids[8:10]))
                self.assertEqual(a["counts"]["never_sewage"], 1)
                idx = read(hn.m("audit/index.json.gz"))
                left_sewage = sum(1 for t in ids[8:10] if a and dict((x[0], x[1]) for x in a["left"])[t] == 2)
                self.assertEqual(idx, [[blk["height"], 10, 10, 8, 2, 1, 1, 1, 2, left_sewage, "some-pool"]])
                self.assertEqual(a["pool"], "some-pool")
            finally:
                hn.close()

    def test_a_reorged_block_loses_its_audit_and_a_reload_audits_nothing(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                ids = list(hn.chain.mempool)
                hn.chain.template = ids[:10]
                hn.turn()
                by = {t["txid"]: t for t in hn.block["tx"]}
                blk = {"height": hn.block["height"] + 1, "hash": "ab" * 32, "previousblockhash": hn.block["hash"], "time": 1800000999,
                       "tx": [hn.block["tx"][0]] + [by[t] for t in ids[:8]]}
                hn.chain.mine(blk)
                local = ns.module("local")
                os.makedirs(local.TXD, exist_ok=True)
                with open(f"{local.TXD}/{blk['height']}.json", "w") as f:
                    json.dump({"hash": "cd" * 32, "tx": []}, f)        # the updater has another block there
                hn.turn()
                self.assertFalse(os.path.exists(hn.m(f"audit/{blk['height']}.json.gz")))
                self.assertEqual(hn.tank.audits, [])
                # the node reloads its mempool: the template from before audits nothing
                hn.tank.gbt = {"prev": blk["hash"], "ids": ids[8:], "t": time.time(), "tiers": {}}
                hn.chain.mempool_loaded = False
                hn.turn()
                self.assertIsNone(hn.tank.gbt)
            finally:
                hn.close()


@unittest.skipUnless(support.HAVE_REORG_WATCH, "needs reorg-watch (REORG_WATCH_REAL)")
class ServeTests(unittest.TestCase):
    def test_the_watcher_serves_its_files_from_memory(self):
        import gzip as gz, http.client, threading
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                hn.turn()
                srv = hn.mempool.make_server(hn.tank.store, "127.0.0.1", 0)
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                port = srv.server_address[1]

                def get(path, method="GET"):
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    c.request(method, path)
                    r = c.getresponse()
                    return r.status, r.getheader("Content-Encoding"), r.read()
                code, enc, body = get("/d/m/summary.json?s=123")
                self.assertEqual((code, enc), (200, "gzip"))
                self.assertEqual(json.loads(gz.decompress(body))["count"], len(hn.chain.mempool))
                shard = next(iter(hn.tank.store.names("i/")))
                self.assertEqual(get("/d/m/" + shard)[0], 200)
                for bad in ("/d/m/nothing.json", "/d/m/../../etc/passwd", "/d/m/i/../summary.json", "/etc/passwd", "/d/m/audit/1.json"):
                    self.assertEqual(get(bad)[0], 404, bad)
                self.assertNotEqual(get("/d/m/summary.json", "POST")[0], 200)
                srv.shutdown()
                srv.server_close()
            finally:
                hn.close()


class ServeEdgeTests(unittest.TestCase):
    def test_allow_list_head_404_and_busy(self):
        import gzip as gz, http.client, threading
        with support.cesspool({"CESSPOOL_UPDATER_ALLOW": "10.9.9.9, 10.9.9.10"}) as ns:
            mp = ns.module("mempool")
            self.assertEqual(mp.allowed_clients(), {"10.9.9.9", "10.9.9.10", "127.0.0.1", "::1"})
            store = mp.Store()
            store.put("tip.json", {"n": 1})
            srv = mp.make_server(store, "127.0.0.1", 0)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            port = srv.server_address[1]

            def ask(method, path):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                c.request(method, path)
                r = c.getresponse()
                return r.status, r.read(), r.getheader("Server")
            code, body, server = ask("HEAD", "/d/m/tip.json")
            self.assertEqual((code, body, server), (200, b"", "cesspool-mempool"))
            code, body, _ = ask("GET", "/d/m/b/9.json")
            self.assertEqual((code, json.loads(body)), (404, {"error": "not found"}))
            for _ in range(2):  # every slot taken (again once the last requests' threads have let theirs go)
                while srv.slots.acquire(blocking=False):
                    pass
                time.sleep(0.3)
            code, body, _ = ask("GET", "/d/m/tip.json")
            self.assertEqual((code, json.loads(body)), (503, {"error": "busy"}))
            srv.shutdown()
            srv.server_close()
        with support.cesspool() as ns:
            self.assertEqual(ns.module("mempool").allowed_clients(), set())


class StateNotesTests(unittest.TestCase):
    def test_notes_saved_by_kind_loaded_with_care_and_old_files_taken_in(self):
        with support.cesspool() as ns:
            mp = ns.module("mempool")
            now = int(time.time())
            a, b, c, d = ("a" * 64, "b" * 64, "c" * 64, "d" * 64)
            t = mp.Tank(None, ns.out, "blake2b")
            t.gone = {a: {"s": "mined", "t": now, "h": 5}, b: {"s": "replaced", "t": now, "by": c, "rate": 1.0, "to": 2.0}}
            t.save_state()
            with open(mp.STATE) as f:
                self.assertEqual(set(json.load(f)["gone"]), {b})          # mined notes only on a stop
            t.save_state(full=True)
            with open(mp.STATE) as f:
                st = json.load(f)
            self.assertEqual(set(st["gone"]), {a, b})
            st["gone"].update({"xyz": {"s": "gone", "t": now}, c: {"s": "odd", "t": now}, d: {"s": "mined", "t": now - 7200}})
            with open(mp.STATE, "w") as f:
                json.dump(st, f)
            # what an earlier release left on disk: its notes are taken in, its files go, the audits stay
            root = os.path.join(ns.out, "d", "m")
            for rel, doc in (("x/eee.json.gz", {"e" * 64: {"s": "gone", "t": now}}), ("tip.json.gz", {}), ("i/abc.json.gz", {}),
                             ("audit/5.json.gz", {"h": 5})):
                os.makedirs(os.path.dirname(os.path.join(root, rel)), exist_ok=True)
                with gzip.open(os.path.join(root, rel), "wt") as f:
                    json.dump(doc, f)
            t2 = mp.Tank(None, ns.out, "blake2b")
            self.assertEqual(set(t2.gone), {a, b, "e" * 64})
            self.assertEqual(sorted(os.listdir(root)), ["audit"])
            self.assertIn(b, t2.store.read(f"x/{b[:3]}.json"))              # served at once, before a turn


class RawTests(unittest.TestCase):
    def test_outpoints_from_raw_bytes(self):
        with support.cesspool() as ns:
            mp = ns.module("mempool")
            for name in ("blake2b-981499", "sha256-975450-cut"):
                for t in support.block(name)["tx"][1:]:
                    self.assertEqual(mp.outpoints(bytes.fromhex(t["hex"])), [f'{v["txid"]}:{v["vout"]}' for v in t["vin"]])


class ChainTests(unittest.TestCase):
    def test_a_long_unconfirmed_chain_needs_no_recursion(self):
        with support.cesspool() as ns:
            mp = ns.module("mempool")
            tank = mp.Tank.__new__(mp.Tank)
            tank.txs, tank.children = {}, {}
            prev = None
            for i in range(5000):
                t = f"{i:064x}"
                e = mp.Entry(t, {"vsize": 100, "fees": {"base": 0.00001, "ancestor": 0.00001 * (i + 1)}, "ancestorsize": 100 * (i + 1),
                                 "ancestorcount": i + 1, "depends": [prev] if prev else []})
                tank.txs[t] = e
                if prev:
                    tank.children.setdefault(prev, set()).add(t)
                prev = t
            pkg = tank.package(tank.txs[prev], set())
            self.assertEqual([e.txid for e in pkg], [f"{i:064x}" for i in range(5000)])
            self.assertEqual(len(tank.kin([f"{0:064x}"], up=False)), 4999)

    def test_the_effective_rate_follows_a_paying_child_and_a_cheap_parent(self):
        with support.cesspool() as ns:
            mp = ns.module("mempool")
            parent = mp.Entry("p", {"vsize": 100, "fees": {"base": 0.000001, "descendant": 0.000021}, "descendantsize": 200})
            child = mp.Entry("c", {"vsize": 100, "fees": {"base": 0.00002, "ancestor": 0.000021}, "ancestorsize": 200, "depends": ["p"]})
            self.assertAlmostEqual(parent.cpfp_rate, 10.5)
            self.assertAlmostEqual(child.cpfp_rate, 10.5)
            alone = mp.Entry("a", {"vsize": 100, "fees": {"base": 0.000005}})
            self.assertAlmostEqual(alone.cpfp_rate, 5.0)


if __name__ == "__main__":
    unittest.main()
