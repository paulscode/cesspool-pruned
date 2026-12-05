"""Check a transaction (/tx/preview): graded as it would be in a block, the node's own answer beside it,
nothing broadcast; and the server in front of it takes only this site's requests, one at a time."""
import http.client, json, threading, time, unittest

import support
import fakenode
from test_mempool import Harness, records


@unittest.skipUnless(support.HAVE_REORG_WATCH, "needs reorg-watch (REORG_WATCH_REAL)")
class CheckTests(unittest.TestCase):
    def test_a_pasted_transaction_grades_as_it_does_in_its_block(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                pv, rpc = ns.module("preview"), ns.module("rpc")
                node = rpc.Client(hn.node.url, "a", "b")
                want = records(ns, "blake2b-981499")
                tx = next(t for t in hn.block["tx"][1:] if not hn.chain.entries[t["txid"]]["depends"]
                          and not any(t["txid"] in e["depends"] for e in hn.chain.entries.values()))
                hn.chain.remove_mempool([tx["txid"]])
                got = pv.check(node, "  " + tx["hex"].upper() + "\n")
                self.assertEqual(got["rec"], want[tx["txid"]])
                self.assertEqual(got["fee"], round(tx["fee"] * 1e8))
                self.assertTrue(got["accept"]["allowed"])
                self.assertFalse(got["waiting"])
                hn.chain.refuse[tx["txid"]] = "txn-datacarrier-exceeded"
                self.assertEqual(pv.check(node, tx["hex"])["accept"], {"allowed": False, "reason": "txn-datacarrier-exceeded", "details": "", "fee": None})
                self.assertNotIn("testmempoolaccept", [c for c in hn.chain.calls if c == "sendrawtransaction"])
                self.assertNotIn("sendrawtransaction", hn.chain.calls)
            finally:
                hn.close()

    def test_a_transaction_already_waiting_is_graded_from_the_coins_it_spends(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                pv, rpc = ns.module("preview"), ns.module("rpc")
                node = rpc.Client(hn.node.url, "a", "b")
                want = records(ns, "blake2b-981499")
                kids = [t for t in hn.block["tx"][1:] if hn.chain.entries[t["txid"]]["depends"]] or hn.block["tx"][1:2]
                for tx in kids + hn.block["tx"][1:3]:
                    got = pv.check(node, tx["hex"])
                    self.assertNotIn("missing", got, tx["txid"])
                    self.assertEqual(got["rec"], want[tx["txid"]])
                    self.assertTrue(got["waiting"])
            finally:
                hn.close()

    def test_what_cannot_be_checked_says_why(self):
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                pv, rpc = ns.module("preview"), ns.module("rpc")
                node = rpc.Client(hn.node.url, "a", "b")
                for text, words in (("", "Paste"), ("xyz", "hexadecimal"), ("abc", "hexadecimal"), ("00" * 10, "does not read"),
                                    ("cHNidP!!", "base64"), ("ab" * 900_000, "larger")):
                    with self.assertRaises(pv.Refused) as e:
                        pv.check(node, text)
                    self.assertIn(words, str(e.exception))
                # a transaction whose coins are gone: no fee, no grade, and it says which
                tx = hn.block["tx"][1]
                hn.chain.remove_mempool([tx["txid"]])
                for v in tx["vin"]:
                    hn.chain.utxo.pop(f'{v["txid"]}:{v["vout"]}', None)
                got = pv.check(node, tx["hex"])
                self.assertEqual(len(got["missing"]), len(tx["vin"]))
                self.assertNotIn("rec", got)
            finally:
                hn.close()


@unittest.skipUnless(support.HAVE_REORG_WATCH, "needs reorg-watch (REORG_WATCH_REAL)")
class ServerTests(unittest.TestCase):
    def test_only_this_sites_requests(self):
        import importlib.util, os, sys
        with support.cesspool() as ns:
            hn = Harness(ns)
            try:
                spec = importlib.util.spec_from_file_location("preview_server", os.path.join(support.ROOT, "tools", "preview_server.py"))
                srv = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(srv)
                rpc = ns.module("rpc")
                srv.local.node = lambda: rpc.Client(hn.node.url, "a", "b")
                srv.READ_WITHIN = 2
                httpd = srv.Server(("127.0.0.1", 0), srv.Handler)
                threading.Thread(target=httpd.serve_forever, daemon=True).start()
                port = httpd.server_address[1]

                def post(body, headers=None, path="/tx/preview/check"):
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
                    h = {"Content-Type": "application/json", srv.HEADER: "1"}
                    h.update(headers or {})
                    c.request("POST", path, body=json.dumps(body).encode(), headers={k: v for k, v in h.items() if v is not None})
                    r = c.getresponse()
                    return r.status, json.loads(r.read())
                tx = hn.block["tx"][2]
                hn.chain.remove_mempool([tx["txid"]])
                self.assertEqual(post({"tx": tx["hex"]})[0], 200)
                self.assertEqual(post({"tx": tx["hex"]}, {srv.HEADER: None})[0], 400)
                self.assertEqual(post({"tx": tx["hex"]}, {"Sec-Fetch-Site": "cross-site"})[0], 403)
                self.assertEqual(post({"tx": 5})[0], 400)
                self.assertEqual(post({"tx": "zz"})[0], 422)
                self.assertEqual(post({"tx": tx["hex"]}, path="/other")[0], 404)
                # a check that takes longer than the reading limit still gets its answer
                real = srv.preview.check
                srv.preview.check = lambda node, text: (time.sleep(3), real(node, text))[1]
                time.sleep(1.1)
                self.assertEqual(post({"tx": tx["hex"]})[0], 200)
                srv.preview.check = real
                # a client that trickles its request is cut off
                import socket
                sk = socket.create_connection(("127.0.0.1", port))
                sk.sendall(b"POST /tx/preview/check HTTP/1.1\r\n")
                t0 = time.time()
                sk.settimeout(10)
                try:
                    while sk.recv(100):
                        pass
                except OSError:
                    pass
                self.assertLess(time.time() - t0, 6)
                sk.close()
                # a node that does not answer: said so, without its address or credentials
                srv.local.node = lambda: rpc.Client("http://secretuser:secretpass@127.0.0.1:1", "secretuser", "secretpass")
                time.sleep(1.1)
                code, body = post({"tx": tx["hex"]})
                self.assertEqual(code, 503)
                self.assertNotIn("secret", json.dumps(body))
                self.assertNotIn("127.0.0.1", json.dumps(body))
                httpd.shutdown()
            finally:
                hn.close()


if __name__ == "__main__":
    unittest.main()
