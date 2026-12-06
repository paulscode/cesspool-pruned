#!/usr/bin/env python3
"""Answers "Check a transaction" (/tx/preview): POST /tx/preview/check with {"tx": hex or PSBT}, and
replies with cesspool/preview.py's check(). The one place a visitor's request makes this install ask
the node anything, so: one check at a time, at most one a second, a small body, nothing broadcast,
nothing kept, and only requests a page of this site sends (JSON, with a header a cross-site form
cannot set). Who may open the site at all is the platform's business.

Runs in the updater (it has the node's address and credentials); nginx passes it that one path.
tools/serve.py starts it once the chain is known.

preview_server.py [--port 8082] [--bind 127.0.0.1]
"""
import argparse, json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cesspool import local, mempool, preview, rpc  # noqa: E402

HEADER = "X-Cesspool-Preview"
MAX_BODY = 1_000_000
READ_WITHIN = 30
busy = threading.Lock()
last = [0.0]


class Handler(BaseHTTPRequestHandler):
    server_version = "cesspool-preview"
    sys_version = ""
    timeout = 15  # a client that sends nothing for this long is dropped

    def log_message(self, fmt, *args):
        pass  # no access log: what someone checks is theirs

    def reply(self, code, obj):
        body = (json.dumps(obj) + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(405, {"error": "use POST"})

    def do_POST(self):
        if urlsplit(self.path).path != "/tx/preview/check":
            return self.reply(404, {"error": "not found"})
        if self.headers.get(HEADER) != "1" or not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self.reply(400, {"error": "not a request from this site's page"})
        if self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            return self.reply(403, {"error": "another site cannot use this"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if not 0 < n <= MAX_BODY:
            return self.reply(413, {"error": "That is larger than any transaction a node relays (400 kB)."})
        body = self.rfile.read(n)
        self.server.read.add(id(self.request))  # read in full: the time limit on reading no longer applies
        try:
            doc = json.loads(body)
            text = doc["tx"] if isinstance(doc, dict) and isinstance(doc.get("tx"), str) else None
        except (ValueError, RecursionError):
            text = None
        if text is None:
            return self.reply(400, {"error": "not JSON with a transaction in it"})
        if not busy.acquire(blocking=False):
            return self.reply(429, {"error": "Another check is under way. Try again in a few seconds."})
        try:
            wait = 1.0 - (time.monotonic() - last[0])
            if wait > 0:
                time.sleep(wait)
            try:
                return self.reply(200, preview.check(local.node(), text))
            except preview.Refused as e:
                return self.reply(422, {"error": str(e)})
            except (rpc.Unreachable, rpc.RpcError) as e:  # its address and credentials stay here
                print(f"preview: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                return self.reply(503, {"error": "Your node did not answer. Try again in a minute."})
            except RuntimeError as e:
                print(f"preview: {e}", file=sys.stderr, flush=True)
                return self.reply(500, {"error": "The policy check failed on this transaction. Try again in a minute."})
            except Exception as e:  # anything else: said as a failure, never as a checker that is not there
                print(f"preview: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                return self.reply(500, {"error": "The check failed here. Try again in a minute."})
        finally:
            last[0] = time.monotonic()
            busy.release()


class Server(ThreadingHTTPServer):
    """At most 16 connections at once; the rest are closed at once. nginx in front sends one at a time
    anyway; this is for a checker reachable on a shared network without it."""
    request_queue_size = 32
    daemon_threads = True
    slots = threading.BoundedSemaphore(16)
    read = set()  # requests read in full, by id

    def verify_request(self, request, client_address):
        allowed = mempool.allowed_clients()
        return not allowed or client_address[0] in allowed

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        # The whole request, headers and body, must arrive within READ_WITHIN seconds, however slowly
        # it trickles: past that the connection is closed. The check itself is not limited by this.
        cut = threading.Timer(READ_WITHIN, lambda: request.shutdown(2) if id(request) not in self.read else None)
        cut.daemon = True
        cut.start()
        try:
            super().process_request_thread(request, client_address)
        finally:
            cut.cancel()
            self.read.discard(id(request))
            self.slots.release()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8082)  # the port docker/web.sh points nginx at
    # CESSPOOL_PREVIEW_BIND is what 0.3.0's first builds read; still taken.
    ap.add_argument("--bind", default=os.environ.get("CESSPOOL_UPDATER_BIND") or os.environ.get("CESSPOOL_PREVIEW_BIND") or "127.0.0.1")
    a = ap.parse_args()
    os.umask(0o022)
    local.prepare()  # the checker's chain, and the state directory its temporary files go in
    Server((a.bind, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
