"""The mempool pages' frames: /mempool/ (the holding tank) and /mempool-block/<n>. What is on them
changes every few seconds, so the pages are written once a build with nothing but their headings, and
static/mempool.js fills them from what cesspool/mempool.py writes under /d/m/. nginx sends every
/mempool-block/<n> to the one page, which reads n from the address."""
import os

TANK_LEDE = ("Transactions your node has accepted and that are waiting to be mined, each graded before it lands "
             "in a block: clean, gray water or sewage, by cesspool's standards whatever your node's own policy is.")


def write_all(out, tip, page, plumb):
    from .site import esc
    tank = f'''<div id="mpapp" data-view="tank" data-plumb="{esc(plumb)}">
<div class="hero"><div class="kicker">Mempool</div><h1>The holding tank</h1>
<p class="lede">{TANK_LEDE}</p></div>
<p class="mpstale small" role="status" hidden></p>
<div class="mpbody"><p class="muted">Looking in your node's mempool…</p></div>
<noscript><p class="muted">This page needs JavaScript: what it shows changes every few seconds.</p></noscript></div>'''
    block = f'''<div id="mpapp" data-view="block" data-plumb="{esc(plumb)}">
<p class="mpstale small" role="status" hidden></p>
<div class="mpbody"><p class="muted" style="padding-top:30px">Looking in your node's mempool…</p></div>
<noscript><p class="muted">This page needs JavaScript: what it shows changes every few seconds.</p></noscript></div>'''
    check = f'''<div id="mpapp" data-view="preview" data-plumb="{esc(plumb)}">
<div class="hero"><div class="kicker">Transaction</div><h1>Check a transaction</h1>
<p class="lede">Paste a transaction before you send it: a signed raw transaction in hex, or a signed PSBT. It is graded as it would be in a block,
and your own node says whether it would accept it. Nothing is broadcast, and nothing is kept.</p></div>
<form class="pvform"><textarea class="mono" rows="6" spellcheck="false" autocomplete="off" aria-label="Raw transaction in hex, or a signed PSBT" placeholder="02000000000101…  or  cHNidP8B…"></textarea>
<p><button class="btn">Check</button> <span class="pvsay small muted" role="status"></span></p></form>
<div class="pvout"></div>
<noscript><p class="muted">This page needs JavaScript.</p></noscript></div>'''
    pages = {
        "mempool/index.html": page("/mempool/", "The holding tank", tank, nav="mempool",
                                   desc="What your node's mempool holds, graded transaction by transaction, and the blocks it would make.", tip=tip),
        "tx/preview/index.html": page("/tx/preview/", "Check a transaction", check, desc="Grade a transaction before you send it, and ask your own node whether it would accept it.", tip=tip),
        "mempool-block/index.html": page("/mempool-block/", "Projected block", block, nav="mempool",
                                         desc="A block your node's mempool would make, graded as a mined block is.", tip=tip),
    }
    for rel, html in pages.items():
        path = os.path.join(out, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path) as f:
                if f.read() == html:
                    continue
        except OSError:
            pass
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(html)
        os.replace(tmp, path)
