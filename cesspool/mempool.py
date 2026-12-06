"""The holding tank: what the node's mempool holds, every transaction in it graded the way a mined
one is, and the blocks it would make.

tools/mempool.py runs this as a long-lived process beside the updater. Each turn it asks the node what
is waiting, grades what is new with the same engine and classifier as a block, works out what has
left and why, and from time to time projects the next blocks: the first as the node itself would build
it (getblocktemplate), the rest by fee. What it learns is served as JSON under /d/m/ (below), which
static/mempool.js reads; nothing a visitor does makes it ask the node anything.

The files are kept in memory, not on disk: they change every few seconds, and a disk would take a
write for each. The watcher serves them itself (make_server(), GET /d/m/<name>.json), and nginx passes
/d/m/ to it. Only the block audits (audit/) are files, served by nginx: they change once a block and
are worth keeping across a restart.

Grading follows cesspool's standards whatever the node's own policy is: a Core node lets in what Knots
refuses, and even Plumb lets some kinds through, so every waiting transaction gets the three verdicts
and a tier, clean ones included.

What is served under /d/m/ (gzipped JSON):

  tip.json        {"seq", "t", "n", "vsize", "blocks", "height"}: what pages poll, written last
  summary.json    the tiles, fee levels, the projected blocks' headers, the node, the latest arrivals
  b/<n>.json      projected block n (0: the node's next block), with its map and sewage list
  i/<xxx>.json    txid -> every waiting transaction in it, by txid[:3]: its record (txdetail.tx_record)
                  plus "mp", the node's figures; one not graded yet is {"id", "ug": 1, "vs", "w", "f", "mp"}
  x/<xxx>.json    txid -> what became of a transaction that left: replaced or gone (kept a day), or
                  mined (kept an hour, until its block's page has it)
  h/24h.json      the history chart: [t, vsize clean, sewage, gray, not graded, count, vsize by fee band...]
  h/7d.json       a sample a minute for a day, one every ten minutes for a week (BANDS)
  audit/<h>.json  (on disk, <out>/d/m/audit/) block h against the node's template from just before it: {"h", "hash", "t", "tmpl", "blk",
                  "both", "added": [[txid, tier, had it]], "left": [[txid, tier]], "counts": {...}}
  audit/index.json [[h, tmpl, blk, both, added, added sewage, never had, never had sewage, left, left sewage, pool slug]]

State: <HOME>/mempool-state.json keeps what the node cannot give back: the history, the recent
replacements, and (written when the watcher stops) the notes of what left.
"""
import collections, gzip, heapq, itertools, json, math, os, re, shutil, statistics, subprocess, tempfile, time

from . import classify, local, process, rpc, txdetail

MAX_GRADED = int(local._number("CESSPOOL_MEMPOOL_MAX_TX", 50000))  # transactions graded at once; the rest are counted
GRADE_BATCH = 2000          # transactions graded in one turn, so a full mempool at start costs a few turns, not one long one
RPC_BATCH = 250             # calls in one JSON-RPC batch
NOTE_BATCH = 2000           # transactions whose inputs are read from their raw bytes in one turn
PROJECTED = 8               # blocks projected
COINBASE_RESERVE = 4000     # weight units kept for the coinbase, as Core's block assembler does
BLOCK_MINUTES = 10          # the target spacing, on both chains
TOMBSTONE_SECONDS = 86400  # how long a replaced or gone transaction's note is kept
MINED_SECONDS = 3600        # a mined one's: until its block is graded here, and its page has it
EXPIRE_EVERY = 600          # notes are expired this often, so the x/ files are not written every turn
PROJECT_EVERY = 10          # seconds between projections, unless a block arrives
RECENT_BLOCKS = 12          # blocks whose transactions are remembered, so one that leaves late still reads as mined
SOFTWARE_EVERY = 600        # how often the node's version is asked again
CHECK_TIMEOUT = 300         # seconds the engine may take over one batch
LATEST = 40                 # arrivals listed on /mempool/
REPLACEMENTS = 20           # recent replacements listed on /mempool/
BANDS = (2, 5, 10, 20, 50)  # fee-rate bands of the history chart, in sat/vB: below 2, 2 to 5, ... 50 and over
DAY_SAMPLES = 1440          # the 24-hour history: a sample a minute
WEEK_EVERY = 600            # the week's: a sample every ten minutes
WEEK_SAMPLES = 1008
AUDITS_KEPT = 2016          # block audits kept: two weeks of blocks
AUDIT_LIST = 2000           # transactions listed in one audit's added or left-out list
AUDIT_WAIT = 3600           # seconds an audit waits for its block to be graded here before it is written without grades
STATE = f"{local.HOME}/mempool-state.json"
TIERS = {"clean": 0, "gray": 1, "sewage": 2}


def sats(btc):
    return round(btc * 1e8)


def shard(txid):
    return txid[:3]


class Entry:
    """What the node says about one waiting transaction (getmempoolentry), and what grading added. The
    graded record itself is not kept here: it goes, gzipped, into its shard in the store (about half a
    kilobyte a transaction), and is read back from there when the shard is written again."""
    __slots__ = ("txid", "vsize", "weight", "fee", "time", "anc_fee", "anc_vsize", "anc_count", "desc_fee", "desc_vsize",
                 "depends", "rbf", "graded", "tier", "spam", "kind", "inputs", "outs", "eff", "shown_eff")

    def __init__(self, txid, e):
        self.txid = txid
        self.graded = False
        self.spam = self.kind = self.inputs = self.outs = self.eff = self.shown_eff = None
        self.tier = -1  # not graded (yet)
        self.update(e)

    def update(self, e):
        """Take the node's figures; True when any that a page shows changed."""
        before = self.figures() if hasattr(self, "fee") else None
        f = e.get("fees") or {}
        self.vsize = int(e.get("vsize") or 0)
        self.weight = int(e.get("weight") or self.vsize * 4)
        self.fee = sats(f.get("base", e.get("fee", 0)) or 0)
        self.time = int(e.get("time") or 0)
        self.anc_fee = sats(f.get("ancestor") or 0) or self.fee
        self.anc_vsize = int(e.get("ancestorsize") or self.vsize)
        self.anc_count = int(e.get("ancestorcount") or 1)
        self.desc_fee = sats(f.get("descendant") or 0) or self.fee
        self.desc_vsize = int(e.get("descendantsize") or self.vsize)
        self.depends = tuple(e.get("depends") or ())
        self.rbf = bool(e.get("bip125-replaceable"))
        return before != self.figures()

    def figures(self):
        return (self.vsize, self.fee, self.time, self.anc_fee, self.anc_vsize, self.desc_fee, self.desc_vsize, self.depends, self.rbf)

    @property
    def rate(self):
        return self.fee / self.vsize if self.vsize else 0.0

    @property
    def anc_rate(self):
        return self.anc_fee / self.anc_vsize if self.anc_vsize else 0.0

    @property
    def cpfp_rate(self):
        """The rate a miner sees it at: pulled up by a child that pays for it, or down to the package
        it needs when an unconfirmed parent pays less."""
        desc = self.desc_fee / self.desc_vsize if self.desc_vsize else 0.0
        if desc > self.rate:
            return desc
        return min(self.rate, self.anc_rate)


def grade_one(t, row):
    """(record, tier, sewage-list entry or None, protocol) for one REST-shaped transaction and its engine
    row: the per-transaction half of process.process_block, so a waiting transaction and the same one in
    a block read alike."""
    fee = sats(t.get("fee", 0))
    k = classify.known(t)
    if row is None or "error" in row:
        return txdetail.tx_record(t, row, None, k), 0, None, k
    c = classify.classify(t, row)
    rec = txdetail.tx_record(t, row, c, k)
    tier = TIERS[c["tier"]]
    spam = None
    if tier:
        d = process.tx_detail(t, {"data_in": row.get("data_in", []), "data_out": row.get("data_out", [])}, c.get("fm_in"))
        spam = {"txid": t["txid"], "tier": c["tier"], "types": c["types"], "labels": c["labels"],
                "data": c["data_bytes"], "missed": c["missed"], "w": t["weight"], "vsize": t["vsize"], "size": t["size"],
                "fee": fee, "v": {x: c["reasons"][x]["reasons"] for x in ("core", "knots", "plumb")}, **({"kp": k} if k else {}), **d}
    return rec, tier, spam, k


SCRATCH = "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK | os.X_OK) else process.HOME


def run_checker(txs, timeout=None):
    """process.run_checker, with a time limit: plumb-check rows keyed by txid, one test_bitcoin run for
    all txs given; a run past `timeout` seconds fails as a failed run does. A copy rather than a change
    to process.py, because process.py is part of what local.grader() fingerprints, and a change to it
    makes every install grade its whole history again. The two files, and the data directory the engine
    makes for itself, go in memory (/dev/shm) when the container has it: a batch every two seconds
    written to disk is most of what this watcher would write."""
    try:
        return checker_in(SCRATCH, txs, timeout)
    except OSError:
        if SCRATCH == process.HOME:
            raise
        return checker_in(process.HOME, txs, timeout)  # /dev/shm full (a container's is often 64 MB)


def checker_in(where, txs, timeout):
    with tempfile.TemporaryDirectory(dir=where) as d:
        inp, out = f"{d}/in.txt", f"{d}/out.txt"
        with open(inp, "w") as f:
            for t in txs:
                prev = ",".join(f'{v["prevout"]["scriptPubKey"]["hex"]}:{sats(v["prevout"]["value"])}' for v in t["vin"])
                f.write(f'{t["txid"]} {t["hex"]} {prev}\n')
        # TMPDIR: test_bitcoin makes a data directory of its own on every run, under /tmp otherwise.
        env = dict(os.environ, PLUMB_CHECK_IN=inp, PLUMB_CHECK_OUT=out, TMPDIR=d)
        try:
            r = subprocess.run([process.CHECKER, "--run_test=plumb_check_tests", "--log_level=error"], env=env,
                               capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"plumb-check took more than {timeout} s")
        if r.returncode:
            raise RuntimeError(f"plumb-check failed: {r.stdout[-2000:]} {r.stderr[-2000:]}")
        rows = {}
        with open(out) as f:
            for line in f:
                row = json.loads(line)
                rows[row["txid"]] = row
        return rows


def varint(b, i):
    n = b[i]
    if n < 0xfd:
        return n, i + 1
    w = {0xfd: 2, 0xfe: 4, 0xff: 8}[n]
    return int.from_bytes(b[i + 1:i + 1 + w], "little"), i + 1 + w


def outpoints(raw):
    """"txid:n" for each input of a serialized transaction."""
    i = 4
    if raw[4] == 0 and raw[5] == 1:  # the segwit marker and flag
        i = 6
    n, i = varint(raw, i)
    out = []
    for _ in range(n):
        txid = raw[i:i + 32][::-1].hex()
        vout = int.from_bytes(raw[i + 32:i + 36], "little")
        slen, i = varint(raw, i + 36)
        i += slen + 4
        out.append(f"{txid}:{vout}")
    if i > len(raw):
        raise ValueError("truncated")
    return out


def slim(o):
    """An output as far as a spend of it needs it: value, script, type and address."""
    spk = o["scriptPubKey"]
    return {"value": o["value"], "scriptPubKey": {k: spk[k] for k in ("hex", "type", "address") if k in spk}}


def read_gz(path):
    try:
        with gzip.open(path) as f:
            doc = json.load(f)
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError, EOFError):
        return {}


def read_gz_list(path):
    try:
        with gzip.open(path) as f:
            doc = json.load(f)
        return [r for r in doc if isinstance(r, list) and r and isinstance(r[0], int)] if isinstance(doc, list) else []
    except (OSError, ValueError, EOFError):
        return []


class Store:
    """The mempool's files, in memory: name ("summary.json", "i/0ab.json") -> gzipped JSON. A file is
    replaced whole, in one assignment, so a reader in another thread sees the old one or the new."""

    def __init__(self):
        self.files = {}

    def put(self, name, obj, text=None):
        raw = (text if text is not None else json.dumps(obj, separators=(",", ":"))).encode()
        self.files[name] = gzip.compress(raw, compresslevel=5, mtime=0)

    def drop(self, name):
        self.files.pop(name, None)

    def get(self, name):
        return self.files.get(name)

    def read(self, name):
        b = self.files.get(name)
        return json.loads(gzip.decompress(b)) if b is not None else None

    def names(self, prefix):
        return [n for n in list(self.files) if n.startswith(prefix)]

    def drop_prefix(self, prefix):
        for n in self.names(prefix):
            self.files.pop(n, None)


def allowed_clients():
    """Where the updater's servers listen beyond loopback (Umbrel, CESSPOOL_UPDATER_BIND=0.0.0.0), the
    addresses they answer: CESSPOOL_UPDATER_ALLOW, the web container's, and loopback. Empty: anyone who
    can reach the port, which on loopback is this machine's own processes."""
    names = os.environ.get("CESSPOOL_UPDATER_ALLOW", "").replace(",", " ").split()
    return set(names) | {"127.0.0.1", "::1"} if names else set()


SERVE_NAME = re.compile(r"^/d/m/((?:[ibxh]/)?[0-9a-z]{1,16}\.json)$")


def make_server(store, bind, port):
    """An HTTP server for the store: GET /d/m/<name>.json, gzipped, nothing else. It reads memory only:
    no request reaches the node. nginx sits in front. Beyond loopback (Umbrel: CESSPOOL_UPDATER_BIND)
    it answers only the addresses CESSPOOL_UPDATER_ALLOW names. A 404 means there is no such file;
    when it is too busy it answers 503, which a page takes for "try again", not for "gone"."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    from urllib.parse import urlsplit

    class Handler(BaseHTTPRequestHandler):
        server_version = "cesspool-mempool"
        sys_version = ""
        timeout = 15

        def version_string(self):
            return self.server_version

        def log_message(self, fmt, *args):
            pass  # no access log

        def send(self, code, body, gz):
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            if gz:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return body

        def do_GET(self):
            m = SERVE_NAME.match(urlsplit(self.path).path)
            b = store.get(m.group(1)) if m else None
            body = self.send(200, b, True) if b is not None else self.send(404, b'{"error":"not found"}\n', False)
            if self.command != "HEAD":
                self.wfile.write(body)

        do_HEAD = do_GET

    allowed, refused = allowed_clients(), set()

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 1024  # a turn holds the interpreter for a moment: connections wait, not fail

        def __init__(self, *a, **k):
            self.slots = threading.BoundedSemaphore(64)
            super().__init__(*a, **k)

        def verify_request(self, request, client_address):
            if not allowed or client_address[0] in allowed:
                return True
            if client_address[0] not in refused:  # said once an address, so a wrong setting is not silent
                refused.add(client_address[0])
                print(f"mempool: refused {client_address[0]}, which CESSPOOL_UPDATER_ALLOW does not name", flush=True)
            return False

        def handle_error(self, request, client_address):
            pass  # a client that went away (nginx gives up on a slow answer): nothing to report

        def process_request(self, request, client_address):
            if not self.slots.acquire(blocking=False):
                try:  # full: said so, so that nginx passes on "busy" and not "gone"
                    body = b'{"error":"busy"}\n'
                    request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                                    b"Content-Length: %d\r\n\r\n%s" % (len(body), body))
                except OSError:
                    pass
                self.shutdown_request(request)
                return
            try:
                super().process_request(request, client_address)
            except Exception:
                self.slots.release()
                self.shutdown_request(request)

        def process_request_thread(self, request, client_address):
            # A request is one short GET: a connection still open after this long is trickling, and goes.
            def cut_off():
                try:
                    request.shutdown(2)
                except OSError:
                    pass
            cut = threading.Timer(20, cut_off)
            cut.daemon = True
            try:
                cut.start()
                super().process_request_thread(request, client_address)
            finally:
                cut.cancel()
                self.slots.release()

    return Server((bind, port), Handler)


class Tank:
    def __init__(self, client, out, chain, store=None):
        self.node, self.out, self.chain = client, out, chain
        self.root = f"{out}/d/m"      # on disk: the audits alone
        self.store = store if store is not None else Store()
        self.txs = {}                 # txid -> Entry
        self.children = collections.defaultdict(set)   # txid -> waiting txids that spend it
        self.by_shard = collections.defaultdict(set)   # shard -> waiting txids in it
        self.spenders = {}            # "txid:n" -> the graded waiting txid that spends it
        self.pending = {}             # txid -> graded record not yet written to its shard
        self.fails = {}               # txid -> turns the engine failed on it alone
        self.n_graded = 0
        self.more = False             # transactions left to grade after this turn
        self.gone = {}                # txid -> {"s": mined|replaced|gone, "t", ...}: what x/ holds
        self.mined = {}               # txid -> height, for the last RECENT_BLOCKS blocks
        self.seq = None
        self.tip = None               # the node's best block hash, as of the last turn
        self.height = None
        self.dirty, self.dirty_gone = set(), set()
        self.blocks, self.block_text = [], {}
        self.software, self.software_at = "", -1e9
        self.info = {}
        self.last_project = self.last_expire = -1e9
        self.day, self.week = [], []  # history samples (sample()), a minute apart and ten minutes apart
        self.last_sample = self.last_save = -1e9
        self.replacements = collections.deque(maxlen=REPLACEMENTS)
        self.replaced_of = {}         # waiting txid -> the txids it replaced
        self.gbt = None               # the node's last template: {"prev", "ids", "tiers"}
        self.audits = []              # blocks waiting to be graded here before their audit is written
        # Files an earlier release kept on disk, all but the audits: what is served now is in memory.
        # Its notes of what left are taken in first, once (load_state then adds the state file's).
        xdir = f"{self.root}/x"
        for name in os.listdir(xdir) if os.path.isdir(xdir) else ():
            for txid, g in read_gz(f"{xdir}/{name}").items():
                if (re.match(r"^[0-9a-f]{64}$", str(txid)) and isinstance(g, dict) and type(g.get("t")) in (int, float)
                        and math.isfinite(g["t"]) and g.get("s") in ("mined", "replaced", "gone")):
                    self.gone[txid] = g
                    self.dirty_gone.add(shard(txid))
        for name in os.listdir(self.root) if os.path.isdir(self.root) else ():
            if name != "audit":
                p = f"{self.root}/{name}"
                try:
                    shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.remove(p)
                except OSError:
                    pass  # not ours to fail over: what is served now does not come from here
        self.load_state()
        # What was saved is served at once, before the first turn (which waits for the node).
        if self.day:
            self.store.put("h/24h.json", self.day)
        if self.week:
            self.store.put("h/7d.json", self.week)
        self.flush_gone()

    # ---------------------------------------------------------------- state across restarts

    def load_state(self):
        """The history, the recent replacements and the notes of what left, from the state file; and an
        audit file a killed run left half written goes."""
        adir = f"{self.root}/audit"
        for name in os.listdir(adir) if os.path.isdir(adir) else ():
            if name.endswith(".tmp"):
                try:
                    os.remove(f"{adir}/{name}")
                except OSError:
                    pass
        try:
            with open(STATE) as f:
                st = json.load(f)
            now = time.time()
            hexid = re.compile(r"^[0-9a-f]{64}$")
            gone = st.get("gone") or {}
            if isinstance(gone, dict):
                for txid, g in gone.items():
                    if (hexid.match(str(txid)) and isinstance(g, dict) and g.get("s") in ("mined", "replaced", "gone")
                            and type(g.get("t")) in (int, float) and math.isfinite(g["t"])
                            and now - g["t"] < (MINED_SECONDS if g["s"] == "mined" else TOMBSTONE_SECONDS)):
                        self.gone[txid] = g
                        self.dirty_gone.add(shard(txid))
            h = st.get("history") or {}

            def good(x, span):
                return (isinstance(x, list) and len(x) == 6 + len(BANDS) + 1
                        and all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in x) and now - span < x[0] <= now + 60)
            day = [x for x in h.get("24h") or [] if good(x, 86400)]
            week = [x for x in h.get("7d") or [] if good(x, 7 * 86400)]
            self.day = sorted(day)[-DAY_SAMPLES:]
            self.week = sorted(week)[-WEEK_SAMPLES:]
            self.replacements.extend(x for x in (st.get("replacements") or [])[:REPLACEMENTS] if isinstance(x, dict)
                                     and hexid.match(str(x.get("old"))) and hexid.match(str(x.get("new")))
                                     and type(x.get("t")) in (int, float) and math.isfinite(x["t"])
                                     and all(type(x.get(k)) in (int, float) and math.isfinite(x[k]) for k in ("from", "to")))
            ro = st.get("replaced_of") or {}
            self.replaced_of = {k: [x for x in v if isinstance(x, str) and hexid.match(x)][:20] for k, v in ro.items()
                                if isinstance(k, str) and hexid.match(k) and isinstance(v, list)} if isinstance(ro, dict) else {}
        except (OSError, ValueError, TypeError, AttributeError):
            self.day, self.week = [], []
            self.replacements.clear()
            self.replaced_of = {}

    saving = False  # True while save_state runs, so a stop signal does not write on top of it

    def save_state(self, full=False):
        """Every ten minutes, the history, the replacements and the notes of replaced and gone
        transactions; when the watcher stops (full), the notes of mined ones as well."""
        doc = {"history": {"24h": self.day, "7d": self.week}, "replacements": list(self.replacements),
               "replaced_of": self.replaced_of}
        # Every ten minutes the replaced and gone notes, which are few; the mined ones, a block's worth
        # every ten minutes and kept an hour, only when the watcher stops.
        doc["gone"] = self.gone if full else {t: g for t, g in self.gone.items() if g.get("s") != "mined"}
        self.saving = True
        try:
            local._write(STATE, doc)
        finally:
            self.saving = False

    def sample(self):
        """One history sample a minute: what waits, by grade and by fee band, in vbytes."""
        mono, now = time.monotonic(), time.time()
        if mono - self.last_sample < 60:
            return False
        self.last_sample = mono
        mix = self.counts()
        bands = [0] * (len(BANDS) + 1)
        for e in self.txs.values():
            r = self.shown_rate(e)
            bands[sum(1 for b in BANDS if r >= b)] += e.vsize
        row = [int(now), mix["clean"][1], mix["sewage"][1], mix["gray"][1], mix["ungraded"][1], len(self.txs)] + bands
        # rows from a clock that ran ahead are dropped, so the series stay in order
        self.day = [x for x in self.day if now - 86400 < x[0] < now][-(DAY_SAMPLES - 1):] + [row]
        self.store.put("h/24h.json", self.day)
        self.week = [x for x in self.week if now - 7 * 86400 < x[0] < now]
        if not self.week or now - self.week[-1][0] >= WEEK_EVERY - 30 or self.store.get("h/7d.json") is None:
            if not self.week or now - self.week[-1][0] >= WEEK_EVERY - 30:
                self.week = self.week[-(WEEK_SAMPLES - 1):] + [row]
            self.store.put("h/7d.json", self.week)
        if mono - self.last_save >= 600:
            self.last_save = mono
            self.save_state()
        return True

    def reset(self):
        """Forget what is waiting, as when the node starts loading its mempool again."""
        self.txs.clear()
        self.children.clear()
        self.by_shard.clear()
        self.spenders.clear()
        self.pending.clear()
        self.replaced_of.clear()
        self.gbt = None  # a template from before: nothing to audit against until a turn has run again
        self.n_graded = 0
        self.blocks, self.block_text = [], {}
        self.seq = None
        self.dirty.clear()
        for d in ("i/", "b/"):
            self.store.drop_prefix(d)

    # ---------------------------------------------------------------- one turn

    def turn(self):
        """Ask the node what changed and bring the files up to date. Returns True when anything moved.
        Nothing is changed until the node has answered what this turn needs, and what left is noted
        even when grading fails half way."""
        info = self.node.call("getmempoolinfo", timeout=30)
        if not isinstance(info, dict):
            raise ValueError("getmempoolinfo gave no answer")
        self.info = info
        if not info.get("loaded", True):
            if self.txs or self.seq is not None:
                self.reset()
            self.write_summary(loading=True)
            self.write_tip()
            return False
        r = self.node.call("getrawmempool", False, True, timeout=120)
        if not isinstance(r, dict) or not isinstance(r.get("txids"), list):
            raise ValueError("getrawmempool gave no mempool sequence; the node is older than Bitcoin Core 21")
        txids, seq = r["txids"], r.get("mempool_sequence")
        # After the mempool: a block that lands in between is read now, and what it took is known when
        # those transactions leave the list next turn.
        best = self.node.getbestblockhash()
        new_block = best != self.tip
        if new_block:
            self.scan_blocks(best, set(txids))
        now = time.monotonic()
        if seq == self.seq and not new_block and not self.more and now - self.last_project < 60:
            return False
        listed = set(txids)
        added = [t for t in txids if t not in self.txs]
        removed = [t for t in self.txs if t not in listed]
        self.fetch_entries(added)
        if self.seq is None and self.replaced_of:  # kept from the last run: only those still waiting
            self.replaced_of = {k: v for k, v in self.replaced_of.items() if k in self.txs}
        left = [self.remove(t) for t in removed]
        failed = None
        try:
            self.refresh(removed, added + [p for e in left for p in e.depends if p in self.txs])
            if self.seq is not None:  # not the first turn's whole mempool: what arrived since
                self.note_inputs([t for t in added if t in self.txs])
            try:
                self.grade_pending()
            except RuntimeError as e:  # the engine: what is known is still written, and the error told
                failed = e
            # what waited before this run and is not graded: its inputs, a few thousand a turn
            self.note_inputs([t for t, e in itertools.islice(((t, e) for t, e in self.txs.items() if e.inputs is None and not e.graded), NOTE_BATCH)])
        finally:
            # After grading, a replacement that arrived this turn names the inputs it spends.
            self.depart(left)
        if new_block or now - self.last_project >= PROJECT_EVERY or (self.txs and not self.blocks):
            self.project()
        self.write_all()
        self.seq = seq  # only once written: a turn that fails to write is done again
        if failed:
            raise failed
        return True

    def scan_blocks(self, best, listed=frozenset()):
        """Remember the transactions of the blocks since the last turn, so those that leave read as
        mined. A tip that moved without growing is a reorg: the last two blocks are read again."""
        top = self.node.getblockchaininfo()["blocks"]
        if self.chain and local.detect_chain(self.node) not in (None, self.chain):
            raise SystemExit(f"the node is on another chain now; {self.chain} was this watcher's")
        if self.height is None:  # the first turn: nothing has left yet, and what waits is not in the tip
            self.height, self.tip = top, best
            return
        try:
            same = top >= self.height and self.node.getblockhash(self.height) == self.tip
        except rpc.RpcError:
            same = False
        if same:
            lo = max(self.height + 1, top - RECENT_BLOCKS + 1)
        else:  # a reorg: read the last blocks again, and forget what the old ones held
            lo = max(0, min(top, self.height) - 1)
            self.mined = {t: h for t, h in self.mined.items() if h < lo}
        for h in range(lo, top + 1):
            try:
                b = self.node.getblock(self.node.getblockhash(h), 1)
            except rpc.RpcError:
                continue  # pruned away already, or replaced in a reorg: what it held reads as gone
            for txid in b["tx"][1:]:
                self.mined[txid] = h
            g = self.gbt
            if same and g and b.get("previousblockhash") == g["prev"] and time.time() - g["t"] < 60 and self.seq is not None:
                # The node's template from seconds before, against what was mined on the same parent.
                # What waits here now is what the node had: the block's transactions leave it only later.
                tmpl, blk = set(g["ids"]), b["tx"][1:]
                self.audits.append({"h": h, "hash": b["hash"], "t": b.get("time"), "at": time.monotonic(), "tmpl": g["ids"], "tiers": g["tiers"],
                                    # 0: never in the node's mempool, 1: there before its template, 2: arrived after it
                                    # (one the node lists now but this watcher has not fetched yet came after the template)
                                    "added": [[x, (1 if self.txs[x].time < int(g["t"]) else 2) if x in self.txs else 2 if x in listed else 0]
                                              for x in blk if x not in tmpl],
                                    "blk": len(blk),
                                    "both": sum(1 for x in blk if x in tmpl), "inblk": set(blk)})
                self.gbt = None
        floor = top - RECENT_BLOCKS
        if any(h <= floor for h in self.mined.values()):
            self.mined = {t: h for t, h in self.mined.items() if h > floor}
        self.height, self.tip = top, best

    def fetch_entries(self, txids):
        for i in range(0, len(txids), RPC_BATCH):
            chunk = txids[i:i + RPC_BATCH]
            got = 0
            for txid, e in zip(chunk, self.node.batch([("getmempoolentry", [t]) for t in chunk])):
                if isinstance(e, dict):
                    got += 1
                    self.add(txid, Entry(txid, e))
            if not got and len(chunk) >= 10:
                raise rpc.RpcError("the node answered no getmempoolentry call")

    def add(self, txid, e):
        self.txs[txid] = e
        s = shard(txid)
        self.by_shard[s].add(txid)
        self.dirty.add(s)
        for p in e.depends:
            self.children[p].add(txid)
            self.dirty.add(shard(p))
        if txid in self.gone:  # back again: rebroadcast, or put back by a reorg
            del self.gone[txid]
            self.dirty_gone.add(s)

    def remove(self, txid):
        e = self.txs.pop(txid)
        s = shard(txid)
        self.by_shard[s].discard(txid)
        if not self.by_shard[s]:
            del self.by_shard[s]
        self.dirty.add(s)
        for p in e.depends:
            kids = self.children.get(p)
            if kids is not None:
                kids.discard(txid)
                if not kids:
                    del self.children[p]
            if p in self.txs:
                self.dirty.add(shard(p))
        self.pending.pop(txid, None)
        if e.graded:
            self.n_graded -= 1
        return e

    def depart(self, left):
        """Notes for the transactions that left: mined, replaced by one now spending an input of
        theirs, or gone (expired, evicted, or conflicted by a block, which the node does not say)."""
        now = int(time.time())
        for e in left:
            txid = e.txid
            if txid in self.mined:
                g = {"s": "mined", "t": now, "h": self.mined[txid]}
            else:
                by = self.replaced_by(e)
                g = ({"s": "replaced", "t": now, "by": by, "rate": round(e.rate, 2), "to": round(self.txs[by].rate, 2)} if by
                     else {"s": "gone", "t": now, "rate": round(e.rate, 2)})
                if e.graded:
                    g["tier"], g["kind"] = e.tier, e.kind or ""
                g["vs"], g["f"] = e.vsize, e.fee
                if by:
                    olds = self.replaced_of.setdefault(by, [])
                    if txid not in olds and len(olds) < 20:
                        olds.append(txid)
                        self.dirty.add(shard(by))
                    nb = self.txs[by]
                    self.replacements.appendleft({"old": txid, "new": by, "t": now, "from": round(e.rate, 2), "to": round(nb.rate, 2),
                                                  "tier": nb.tier, "kind": nb.kind or "", "vs": nb.vsize})
            of = self.replaced_of.pop(txid, None)
            if of:
                g["of"] = of
            for op in e.inputs or ():
                if self.spenders.get(op) == txid:
                    del self.spenders[op]
            self.gone[txid] = g
            self.dirty_gone.add(shard(txid))

    def replaced_by(self, e):
        """The waiting transaction that now spends one of e's inputs, if any: e was replaced by it."""
        for op in e.inputs or ():
            other = self.spenders.get(op)
            if other and other != e.txid and other in self.txs:
                return other
        return None

    def kin(self, start, up):
        """Every waiting ancestor (up) or descendant of the txids in `start`, not counting them."""
        seen, todo = set(), list(start)
        while todo:
            t = todo.pop()
            nxt = (self.txs[t].depends if t in self.txs else ()) if up else self.children.get(t, ())
            for x in nxt:
                if x not in seen and x in self.txs:
                    seen.add(x)
                    todo.append(x)
        return seen

    def refresh(self, removed, added):
        """Transactions whose package changed have new ancestor or descendant figures: every descendant
        of one that left, and every ancestor of one that arrived. Ask the node again."""
        # A transaction that left keeps its entry in self.children until here, so its descendants are found.
        stale = sorted(self.kin(removed, up=False) | self.kin(added, up=True) | {t for t in added if t in self.txs})
        for t in removed:
            self.children.pop(t, None)
        for i in range(0, len(stale), RPC_BATCH):
            chunk = stale[i:i + RPC_BATCH]
            for txid, e in zip(chunk, self.node.batch([("getmempoolentry", [t]) for t in chunk])):
                if not isinstance(e, dict) or txid not in self.txs:
                    continue
                x = self.txs[txid]
                was = set(x.depends)
                if x.update(e):
                    self.dirty.add(shard(txid))
                    for p in was - set(x.depends):
                        kids = self.children.get(p)
                        if kids is not None:
                            kids.discard(txid)
                            if not kids:
                                del self.children[p]
                    for p in set(x.depends) - was:
                        self.children[p].add(txid)

    def claim(self, op, e):
        """Note that e spends coin `op`. Of two waiting spenders of one coin (the moment a replacement
        arrives, before the one it replaces is gone from the list), the later is the replacement."""
        cur = self.spenders.get(op)
        if cur is None or cur == e.txid or cur not in self.txs or self.txs[cur].time <= e.time:
            self.spenders[op] = e.txid

    def note_inputs(self, txids):
        """The coins each of `txids` spends, from its raw bytes, for those not graded this turn: so that
        when one is replaced, or replaces another, it is known even before it is graded."""
        for i in range(0, len(txids), RPC_BATCH):
            chunk = txids[i:i + RPC_BATCH]
            for txid, hx in zip(chunk, self.node.batch([("getrawtransaction", [t, 0]) for t in chunk])):
                e = self.txs.get(txid)
                if e is None or e.inputs is not None:
                    continue
                if not isinstance(hx, str):
                    e.inputs = ()  # the node will not say: not asked again
                    continue
                try:
                    e.inputs = tuple(outpoints(bytes.fromhex(hx)))
                except (ValueError, IndexError):
                    continue
                for op in e.inputs:
                    self.claim(op, e)

    # ---------------------------------------------------------------- grading

    def package(self, e, skip):
        """e and its waiting ancestors not in `skip`, parents first (an ancestor has fewer ancestors)."""
        pkg = [self.txs[t] for t in self.kin([e.txid], up=True) if t not in skip]
        pkg.append(e)
        pkg.sort(key=lambda x: x.anc_count)
        return pkg

    def ungrade(self, e):
        e.graded, e.tier, e.spam, e.kind = False, -1, None, None
        self.pending.pop(e.txid, None)
        self.n_graded -= 1
        self.dirty.add(shard(e.txid))

    def grade_pending(self):
        """Grade the ungraded transactions most likely to be mined first, up to GRADE_BATCH this turn
        and MAX_GRADED in all. When the cap is reached and better-paying ones wait ungraded, the
        lowest-paying graded ones give up their place. A transaction is graded with its unconfirmed
        parents first, since its prevouts come from them."""
        waiting = [e for e in self.txs.values() if not e.graded]
        if not waiting:
            self.more = False
            return
        best = heapq.nlargest(GRADE_BATCH, waiting, key=lambda e: e.anc_rate)
        room = MAX_GRADED - self.n_graded
        if room < len(best):
            worst = heapq.nsmallest(len(best) - max(0, room), (e for e in self.txs.values() if e.graded), key=lambda e: e.anc_rate)
            for lo, hi in zip(worst, best[max(0, room):]):
                if hi.anc_rate <= lo.anc_rate:
                    break
                self.ungrade(lo)
                room += 1
        limit = min(max(0, room), GRADE_BATCH)
        order, seen = [], set()
        for e in best:
            if len(order) >= limit:
                break
            if e.txid in seen:
                continue
            pkg = [x for x in self.package(e, seen) if not x.graded]
            if order and len(order) + len(pkg) > limit:
                break
            order += pkg
            seen.update(x.txid for x in pkg)
        if order:
            self.grade(order)
        self.more = any(not e.graded for e in self.txs.values()) and (
            self.n_graded < MAX_GRADED or bool(order))

    def check(self, txs):
        """The engine's rows for `txs`. A transaction the engine fails on is left out (it is recorded
        as not checked) rather than stopping the rest: the batch is split until it is found. When the
        engine fails on two transactions alone as well, the fault is the engine's or the machine's, not
        a transaction's, and the whole batch is left for a later turn."""
        try:
            return run_checker(txs, timeout=CHECK_TIMEOUT)
        except RuntimeError as e:
            if len(txs) == 1:
                # one alone: the engine's fault or this transaction's. After three turns, its.
                t = txs[0]["txid"]
                self.fails[t] = self.fails.get(t, 0) + 1
                if self.fails[t] < 3:
                    raise
                del self.fails[t]
                print(f"mempool: the policy check fails on {t}; it is shown unchecked", flush=True)
                return {}
            for probe in (txs[:1], txs[-1:]):
                try:
                    run_checker(probe, timeout=CHECK_TIMEOUT)
                    break
                except RuntimeError:
                    continue
            else:
                raise RuntimeError(f"the policy check fails on every transaction: {e}")
            return self.split(txs)

    def split(self, txs):
        if len(txs) == 1:
            try:
                return run_checker(txs, timeout=CHECK_TIMEOUT)
            except RuntimeError:
                print(f"mempool: the policy check fails on {txs[0]['txid']}; it is shown unchecked", flush=True)
                return {}
        try:
            return run_checker(txs, timeout=CHECK_TIMEOUT)
        except RuntimeError:
            mid = len(txs) // 2
            rows = self.split(txs[:mid])
            rows.update(self.split(txs[mid:]))
            return rows

    def grade(self, entries):
        """Fetch, rebuild with prevouts, run the engine on, and classify `entries`, parents first."""
        raw = {}
        ids = [e.txid for e in entries]
        for i in range(0, len(ids), RPC_BATCH):
            chunk = ids[i:i + RPC_BATCH]
            for txid, t in zip(chunk, self.node.batch([("getrawtransaction", [x, 1]) for x in chunk])):
                if isinstance(t, dict):
                    raw[txid] = t
        # Prevouts: a waiting parent's own outputs, else the UTXO set (gettxout, confirmed outputs only).
        need = []
        for txid, t in raw.items():
            for v in t["vin"]:
                if "coinbase" in v:
                    continue
                p = v["txid"]
                if p in raw or (p in self.txs and self.txs[p].outs is not None):
                    continue
                need.append((p, v["vout"]))
        utxo = {}
        need = sorted(set(need))
        for i in range(0, len(need), RPC_BATCH):
            chunk = need[i:i + RPC_BATCH]
            for (p, n), o in zip(chunk, self.node.batch([("gettxout", [p, n, False]) for p, n in chunk])):
                if isinstance(o, dict):
                    utxo[f"{p}:{n}"] = slim(o)
        ready = []
        for e in entries:
            t = raw.get(e.txid)
            if t is None:
                continue
            ok = True
            for v in t["vin"]:
                if "coinbase" in v:
                    continue
                p, n = v["txid"], v["vout"]
                src = raw.get(p) or (self.txs[p].outs if p in self.txs and self.txs[p].outs is not None else None)
                if src is not None:
                    vouts = src["vout"] if isinstance(src, dict) else src
                    if n >= len(vouts):
                        ok = False
                        break
                    v["prevout"] = slim(vouts[n])
                elif f"{p}:{n}" in utxo:
                    v["prevout"] = utxo[f"{p}:{n}"]
                else:
                    ok = False  # its parent was mined or replaced in between: next turn
                    break
            if ok:
                t["fee"] = e.fee / 1e8
                ready.append((e, t))
        if not ready:
            return
        rows = self.check([t for _, t in ready])
        for e, t in ready:
            if e.txid not in self.txs or e.graded:
                continue
            rec, tier, spam, k = grade_one(t, rows.get(t["txid"]))
            if rec.get("e"):
                tier = -1  # not checked: counted with the ungraded, never as clean
            e.graded, e.tier, e.spam = True, tier, spam
            e.kind = (rec.get("ty") or [rec.get("kp") or ""])[0]
            e.outs = [slim(o) for o in t["vout"]]
            e.inputs = tuple(f'{v["txid"]}:{v["vout"]}' for v in t["vin"] if "coinbase" not in v)
            for op in e.inputs:
                self.claim(op, e)
            self.pending[e.txid] = rec
            self.n_graded += 1
            self.dirty.add(shard(e.txid))

    # ---------------------------------------------------------------- projecting blocks

    def template(self):
        """The node's own next block, as txids in its order, or None when the node will not say."""
        rules = ["segwit", "blake2b"] if self.chain == "blake2b" else ["segwit"]
        try:
            t = self.node.call("getblocktemplate", {"rules": rules}, timeout=120)
        except (rpc.RpcError, rpc.Unreachable):
            self.gbt = None
            return None
        if not isinstance(t, dict):
            self.gbt = None
            return None
        ids = [x["txid"] for x in t.get("transactions") or []]
        self.gbt = {"prev": t.get("previousblockhash"), "ids": ids, "t": time.time(),
                    "tiers": {x: self.txs[x].tier for x in ids if x in self.txs}}
        return ids

    def project(self):
        """The next PROJECTED blocks. The first is the node's template when it gives one; the rest are
        filled by ancestor fee rate, a parent always before its child, up to the chain's weight limit.
        Each transaction's effective rate is the rate of the package it went in with (in the template,
        the rate the node's own figures give it)."""
        cap = local.block_max_weight(800_000) - COINBASE_RESERVE
        for e in self.txs.values():
            e.eff = None
        blocks = []
        placed = set()
        tmpl = self.template()
        if tmpl is not None:
            ids = [t for t in tmpl if t in self.txs]
            for t in ids:
                placed.add(t)
                self.txs[t].eff = self.txs[t].cpfp_rate
            blocks.append({"ids": ids, "source": "template"})
        left = sorted((e for e in self.txs.values() if e.txid not in placed), key=lambda e: -e.anc_rate)
        cur, w = [], 0
        for e in left:
            if len(blocks) >= PROJECTED:
                break
            if e.txid in placed:
                continue
            pkg = self.package(e, placed)
            pw = sum(x.weight for x in pkg)
            if w + pw > cap and cur:
                blocks.append({"ids": cur, "source": "fee"})
                cur, w = [], 0
                if len(blocks) >= PROJECTED:
                    break
            rate = sum(x.fee for x in pkg) / max(1, sum(x.vsize for x in pkg))
            for x in pkg:
                placed.add(x.txid)
                x.eff = rate
                cur.append(x.txid)
            w += pw
        if cur and len(blocks) < PROJECTED:
            blocks.append({"ids": cur, "source": "fee"})
        self.blocks = blocks
        self.last_project = time.monotonic()
        for e in self.txs.values():
            if e.shown_eff is not None and self.shown_rate(e) != e.shown_eff:
                self.dirty.add(shard(e.txid))

    # ---------------------------------------------------------------- what the pages read

    def block_doc(self, i, b):
        """A projected block as its page and jar draw it: header figures and the map."""
        es = [self.txs[t] for t in b["ids"] if t in self.txs]
        vs = sum(e.vsize for e in es)
        w = sum(e.weight for e in es)
        rates = sorted(e.eff if e.eff is not None else e.rate for e in es)
        mix = {"clean": [0, 0], "gray": [0, 0], "sewage": [0, 0], "ungraded": [0, 0]}  # [count, weight]
        names = {0: "clean", 1: "gray", 2: "sewage", -1: "ungraded"}
        ref = {"core": 0, "knots": 0, "plumb": 0}  # sewage each policy refuses
        spam, rows, ids, kinds, kind_at = [], [], [], [], {}
        for e in es:
            m = mix[names[e.tier]]
            m[0] += 1
            m[1] += e.weight
            idx = -1
            if e.spam is not None:
                spam.append({"id": e.txid[:16], "n": e.spam["types"][0] if e.spam["types"] else "", "d": e.spam["data"], "m": 1 if e.spam["missed"] else 0,
                             "tier": e.spam["tier"], "v": e.spam["v"], "lb": e.spam["labels"][:1]})
                idx = len(spam) - 1
                if e.tier == 2:
                    for k in ref:
                        ref[k] += bool(e.spam["v"][k])
            k = -1
            if e.kind:
                if e.kind not in kind_at:
                    kind_at[e.kind] = len(kinds)
                    kinds.append(e.kind)
                k = kind_at[e.kind]
            rows.append([e.vsize, e.fee, e.tier, idx, k])
            ids.append(e.txid)
        sw = mix["sewage"][1]
        from . import site
        share = sw / w if w else 0
        return {"n": i, "source": b["source"], "count": len(es), "vsize": vs, "weight": w, "fees": sum(e.fee for e in es),
                "min": round(rates[0], 2) if rates else 0, "max": round(rates[-1], 2) if rates else 0,
                "median": round(statistics.median(rates), 2) if rates else 0, "mix": mix, "ref": ref,
                "grade": site.grade(mix["sewage"][0], share), "share": share, "cap": local.block_max_weight(800_000),
                "eta": (i + 1) * BLOCK_MINUTES, "map": rows, "ids": ids, "spam": spam, "kinds": kinds}

    def fees(self, docs):
        """Fee levels in sat/vB, from the projected blocks' medians, never below the node's floor, and
        never rising from one level to the next. When everything waiting fits the next block, one level."""
        floor = round((self.info.get("mempoolminfee") or 0.00001) * 1e5, 2)
        if not docs:
            return {"all": floor, "fits": True}
        first = docs[0]
        if first["weight"] < 0.9 * (first["cap"] - COINBASE_RESERVE) and len(docs) == 1:
            return {"all": floor, "fits": True}
        med = [d["median"] for d in docs] + [floor] * 3
        high = max(floor, med[0])
        medium = max(floor, min(high, med[1]))
        low = max(floor, min(medium, med[2]))
        return {"high": high, "medium": medium, "low": low, "none": floor, "fits": False}

    def counts(self):
        mix = {"clean": [0, 0], "gray": [0, 0], "sewage": [0, 0], "ungraded": [0, 0]}  # [count, vsize]
        names = {0: "clean", 1: "gray", 2: "sewage", -1: "ungraded"}
        for e in self.txs.values():
            m = mix[names[e.tier]]
            m[0] += 1
            m[1] += e.vsize
        return mix

    def shown_rate(self, e):
        """The effective rate a page shows: that of the package the projection put it in, else what the
        node's figures give it. It moves only when its relatives do."""
        return round(e.eff if e.eff is not None else e.cpfp_rate, 2)

    def mp(self, e):
        """The mempool half of a waiting transaction's record: what the node says about it now. Where it
        stands in the projected blocks is not here, since that moves with every arrival; the page works
        it out from its effective rate and the blocks' lowest rates in summary.json, as the projection
        filled them."""
        e.shown_eff = self.shown_rate(e)
        return {"fee": e.fee, "vsize": e.vsize, "rate": round(e.rate, 2), "eff": e.shown_eff,
                "time": e.time, "rbf": e.rbf, "parents": list(e.depends), "children": sorted(self.children.get(e.txid, ()))[:50],
                "replaces": self.replaced_of.get(e.txid, [])}

    def flush_gone(self):
        """x/<s>.json for each shard whose notes of what left changed."""
        if not self.dirty_gone:
            return
        gb = collections.defaultdict(dict)
        for t, g in self.gone.items():
            if shard(t) in self.dirty_gone:
                gb[shard(t)][t] = g
        for s in self.dirty_gone:
            if gb.get(s):
                self.store.put(f"x/{s}.json", gb[s])
            else:
                self.store.drop(f"x/{s}.json")
        self.dirty_gone.clear()

    def write_shard(self, s):
        """i/<s>.json: every waiting transaction in the shard, graded ones with their record, read back
        from the store when it is not new. One whose record is lost is graded again."""
        name = f"i/{s}.json"
        cur = self.store.read(name) or {}
        doc = {}
        for t in sorted(self.by_shard.get(s, ())):
            e = self.txs[t]
            rec = None
            if e.graded:
                rec = self.pending.get(t)
                if rec is None:
                    old = cur.get(t)
                    if isinstance(old, dict) and "ug" not in old:
                        rec = {k: v for k, v in old.items() if k != "mp"}
                    else:
                        self.ungrade(e)
                        self.more = True
            doc[t] = dict(rec, mp=self.mp(e)) if rec is not None else {"id": t, "ug": 1, "vs": e.vsize, "w": e.weight, "f": e.fee, "mp": self.mp(e)}
        if doc:
            self.store.put(name, doc)
            for t in doc:
                self.pending.pop(t, None)
        else:
            self.store.drop(name)

    def write_all(self):
        """Notes of what left first, then the waiting transactions, the projected blocks, the summary,
        and tip.json last: a page that sees the new tip finds everything it names."""
        now = time.time()
        if time.monotonic() - self.last_expire >= EXPIRE_EVERY:
            self.last_expire = time.monotonic()
            for t in [t for t, g in self.gone.items() if now - g["t"] >= (MINED_SECONDS if g["s"] == "mined" else TOMBSTONE_SECONDS)]:
                del self.gone[t]
                self.dirty_gone.add(shard(t))
        self.flush_gone()
        while self.dirty:
            s = self.dirty.pop()
            try:
                self.write_shard(s)
            except OSError:
                self.dirty.add(s)  # written next turn, its new records still held
                raise
        docs = [self.block_doc(i, b) for i, b in enumerate(self.blocks)]
        for d in docs:
            text = json.dumps(d, separators=(",", ":"))
            if self.block_text.get(d["n"]) != text:
                self.store.put(f"b/{d['n']}.json", d, text)
                self.block_text[d["n"]] = text
        self.write_audits()
        self.sample()
        self.write_summary(docs=docs)
        self.write_tip()
        for n in [n for n in self.block_text if n >= len(docs)]:
            self.store.drop(f"b/{n}.json")
            del self.block_text[n]

    def write_audits(self):
        """Each block's audit, once the block is graded here (its record names each added transaction's
        tier), or after AUDIT_WAIT without; then the index of them all, AUDITS_KEPT blocks long."""
        done = []
        for a in self.audits:
            rec = None
            try:
                with open(f"{local.TXD}/{a['h']}.json") as f:
                    rec = json.load(f)
                if rec.get("hash") != a["hash"]:
                    done.append(a)  # another block at that height: this one was reorged out, and its audit goes with it
                    continue
            except (OSError, ValueError, AttributeError):
                rec = None
            if rec is None and time.monotonic() - a["at"] < AUDIT_WAIT:
                continue
            done.append(a)
            tiers = {}
            for t in (rec or {}).get("tx") or []:
                tiers[t["id"]] = -1 if t.get("e") else TIERS.get(t.get("k") or "clean", 0)
            added = [[x, tiers.get(x, -1), had] for x, had in a["added"]]
            left = [[x, a["tiers"].get(x, -1)] for x in a["tmpl"] if x not in a["inblk"]]
            counts = {"added": len(added), "added_sewage": sum(1 for x in added if x[1] == 2),
                      "never": sum(1 for x in added if not x[2]), "never_sewage": sum(1 for x in added if not x[2] and x[1] == 2),
                      "late": sum(1 for x in added if x[2] == 2),
                      "left": len(left), "left_sewage": sum(1 for x in left if x[1] == 2)}
            # sewage first, then what the node never had: what the reader looks for
            added.sort(key=lambda x: (-(x[1] == 2), x[2]))
            left.sort(key=lambda x: -(x[1] == 2))
            doc = {"h": a["h"], "hash": a["hash"], "t": a["t"], "pool": (rec or {}).get("ws") or "",
                   "tmpl": len(a["tmpl"]), "blk": a["blk"], "both": a["both"],
                   "added": added[:AUDIT_LIST], "left": left[:AUDIT_LIST], "counts": counts, "graded": rec is not None}
            write_gz(f"{self.root}/audit/{a['h']}.json.gz", doc)
            index = [r for r in read_gz_list(f"{self.root}/audit/index.json.gz") if r[0] != a["h"]]
            index.append([a["h"], doc["tmpl"], doc["blk"], doc["both"], counts["added"], counts["added_sewage"], counts["never"],
                          counts["never_sewage"], counts["left"], counts["left_sewage"], doc["pool"]])
            index.sort()
            for old in index[:-AUDITS_KEPT]:
                try:
                    os.remove(f"{self.root}/audit/{old[0]}.json.gz")
                except OSError:
                    pass
            write_gz(f"{self.root}/audit/index.json.gz", index[-AUDITS_KEPT:])
            keep = {f"{r[0]}.json.gz" for r in index[-AUDITS_KEPT:]} | {"index.json.gz"}
            for name in os.listdir(f"{self.root}/audit"):
                if name not in keep and name.endswith(".json.gz"):
                    try:
                        os.remove(f"{self.root}/audit/{name}")
                    except OSError:
                        pass
        if done:
            self.audits = [a for a in self.audits if not any(a is d for d in done)]
        if len(self.audits) > 50:  # a record that never comes: keep the newest
            self.audits = self.audits[-50:]

    def write_summary(self, docs=None, loading=False):
        docs = docs or []
        if time.monotonic() - self.software_at >= SOFTWARE_EVERY:
            self.software_at = time.monotonic()
            try:
                self.software = (self.node.call("getnetworkinfo", timeout=30) or {}).get("subversion", "") or self.software
            except (rpc.RpcError, rpc.Unreachable, AttributeError):
                pass
        heads = [{k: d[k] for k in ("n", "source", "count", "vsize", "weight", "fees", "min", "max", "median", "mix", "ref", "grade", "share", "cap", "eta")}
                 for d in docs]
        latest = [{"id": e.txid, "tier": e.tier, "kind": e.kind or "", "rate": round(e.rate, 2),
                   "vsize": e.vsize, "fee": e.fee, "time": e.time}
                  for e in heapq.nlargest(LATEST, (e for e in self.txs.values() if e.graded), key=lambda e: (e.time, e.txid))]
        mix = self.counts()
        relays = {k: 0 for k in ("core", "knots", "plumb")}
        sewage_n = 0
        for e in self.txs.values():
            if e.tier == 2 and e.spam is not None:
                sewage_n += 1
                for k in relays:
                    relays[k] += not e.spam["v"][k]
        doc = {"t": int(time.time()), "chain": self.chain, "loading": loading, "software": software_name(self.software),
               "subversion": self.software, "count": len(self.txs), "vsize": sum(e.vsize for e in self.txs.values()),
               "fees": sum(e.fee for e in self.txs.values()), "bytes": self.info.get("bytes"), "usage": self.info.get("usage"),
               "maxmempool": self.info.get("maxmempool"), "minfee": round((self.info.get("mempoolminfee") or 0) * 1e5, 2),
               "mix": mix, "sewage": sewage_n, "relays": relays, "graded": self.n_graded, "graded_cap": MAX_GRADED,
               "capped": max(0, len(self.txs) - MAX_GRADED), "grading": self.more,
               "blocks": heads, "fee": self.fees(docs), "latest": latest, "replacements": list(self.replacements), "cap": local.block_max_weight(800_000),
               "height": self.height}
        self.store.put("summary.json", doc)

    def write_tip(self):
        self.store.put("tip.json", {"seq": self.seq, "t": int(time.time()), "n": len(self.txs),
                                              "vsize": sum(e.vsize for e in self.txs.values()), "blocks": len(self.blocks),
                                              "height": self.height})


def software_name(subversion):
    """'Bitcoin Knots 29.5.1' from '/Satoshi:29.5.1/Knots:20260508/', and the like."""
    parts = [p for p in (subversion or "").strip("/").split("/") if p]
    names = dict(p.split(":", 1) for p in parts if ":" in p)
    core = names.get("Satoshi", "")
    for key, name in (("Plumb", "Plumb"), ("KnotsSHA256", "Bitcoin Knots SHA256"), ("Knots", "Bitcoin Knots")):
        if key in names:
            return f"{name} {core}".strip()
    return f"Bitcoin Core {core}".strip() if core else ""


def write_gz(path, obj, text=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with gzip.open(tmp, "wb", compresslevel=5) as f:
        f.write((text if text is not None else json.dumps(obj, separators=(",", ":"))).encode())
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def clear(out):
    """Remove the mempool's files on disk (the audits), as when the watcher is turned off. What it
    served from memory went with it, and the pages say the view is off."""
    shutil.rmtree(f"{out}/d/m", ignore_errors=True)
