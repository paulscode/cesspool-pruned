#!/usr/bin/env python3
"""The mempool watcher: keeps <out>/d/m/ in step with the node's mempool (cesspool/mempool.py).
tools/serve.py starts it once it knows the chain, and stops it when the chain changes.

mempool.py --out /data/www/<chain> [--every 2] [--port 8083] [--bind 127.0.0.1]

It also serves what it writes, from memory, on --port (GET /d/m/<name>.json): nginx passes /d/m/ to it.

A failure (the node away, a bad answer) is logged once and retried; the files keep their last state
and their time stamp, so the pages can tell how old they are.
"""
import argparse, os, signal, sys, threading, time, traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cesspool import local, mempool  # noqa: E402

STATUS = f"{local.HOME}/mempool.json"
said = [None, 0]


def note(state, message):
    """<HOME>/mempool.json, for status.json: written when the state changes, or once a minute (a count
    in the message changes every turn, and is no reason to write)."""
    if state != said[0] or time.time() - said[1] >= 60:
        local._write(STATUS, {"state": state, "message": message, "t": int(time.time())})
        said[0], said[1] = state, time.time()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--every", type=float, default=2.0)
    ap.add_argument("--port", type=int, default=8083)  # the port docker/web.sh points nginx at
    ap.add_argument("--bind", default=os.environ.get("CESSPOOL_UPDATER_BIND") or os.environ.get("CESSPOOL_PREVIEW_BIND") or "127.0.0.1")
    a = ap.parse_args()
    # A stop waits for the turn under way to finish its writes, rather than cutting one in half.
    stop = threading.Event()
    tank = None

    def stopping(*_):
        # Asked to stop: saved now, in case the turn under way outlasts the time a stop is given
        # (tools/serve.py kills after 20 s); saved again when the loop ends.
        stop.set()
        if tank is not None and not tank.saving:  # not on top of a save the signal interrupted
            try:
                tank.save_state(full=True)
            except Exception:
                pass
    signal.signal(signal.SIGTERM, stopping)
    signal.signal(signal.SIGINT, stopping)
    os.umask(0o022)
    local.prepare(a.out)  # the checker's chain and the state directory
    # What the pages read is kept in memory and served from here: nginx passes /d/m/ to this port.
    store = mempool.Store()
    try:
        server = mempool.make_server(store, a.bind, a.port)
    except OSError as e:
        sys.exit(f"mempool: cannot listen on {a.bind}:{a.port}, where nginx looks for the mempool: {e}")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    tank = mempool.Tank(local.node(), a.out, local.chain(), store)
    last_error = None
    try:
        loop(tank, stop, a)
    finally:  # however it stops, a chain change included: keep the history and the replacements
        try:
            tank.save_state(full=True)
        except OSError:
            pass


def loop(tank, stop, a):
    last_error = None
    while not stop.is_set():
        started = time.monotonic()
        try:
            tank.turn()
            if last_error:
                print("mempool: back in step with the node", flush=True)
            last_error = None
            note("loading" if not tank.info.get("loaded", True) else "ok",
                 "The node is loading its mempool" if not tank.info.get("loaded", True) else f"{len(tank.txs):,} transactions waiting")
        except Exception as e:  # anything: the node away, an odd answer, a bug; logged once, then tried again
            text = f"{type(e).__name__}: {e}"
            if text != last_error:
                print(f"mempool: {text}", flush=True)
                if not isinstance(e, (OSError, ValueError, KeyError)) and type(e).__module__ != "cesspool.rpc":
                    traceback.print_exc()
            last_error = text
            note("error", str(e))
            stop.wait(10)
        stop.wait(max(0.2, a.every - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
