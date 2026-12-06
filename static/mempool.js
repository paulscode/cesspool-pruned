// Cesspool Pruned: the mempool. The home page's projected jars, /mempool/ (the holding tank),
// /mempool-block/<n> and the transaction page's states for a transaction that is not in a graded block:
// Waiting, Mined (swapped in place), Replaced, Left and Not found.
//
// cesspool/mempool.py serves what is waiting as JSON under /d/m/ (tip, summary, b/<n>, i/<xxx>, x/<xxx>,
// h/), from memory; this script reads it and polls /d/m/tip.json while the page is on screen. A 404
// means "not there" (or, for the tip, the view is off); any other failure is a moment's hiccup, ridden out. Nothing here asks
// the node anything. Everything is built with createElement and text nodes; no transaction data is
// parsed as HTML.
(function () {
  "use strict";

  var GRADES = { pristine: ["Pristine", "g-pristine"], tainted: ["Tainted", "g-tainted"], foul: ["Foul", "g-foul"], raw: ["Raw sewage", "g-raw"] };
  // site.py's LIQUID and SLUDGE: the jar's water, and the lid color of each grade
  var LIQUID = { pristine: ["#8fe6ff", "#c8f4ff"], tainted: ["#6e9a9c", "#97b7b4"], foul: ["#8a7a48", "#a8986a"], raw: ["#6b4f1d", "#8c6b30"] };
  var SLUDGE = "#5a3f12";
  var TIER = { 0: ["Normal", "var(--ok)"], 1: ["Gray water", "var(--gray)"], 2: ["Sewage", "var(--sewage)"], "-1": ["Not graded", "var(--faint)"] };
  var TIER_NAME = { clean: 0, gray: 1, sewage: 2 };
  var CHAIN = { blake2b: "BLAKE2b", sha256: "SHA256" };
  var POLL = 5000;
  var BLOCK_MINUTES = 10;

  function el(tag, attrs) {
    var e = document.createElement(tag);
    if (attrs) Object.keys(attrs).forEach(function (k) {
      if (k === "text") e.textContent = attrs[k];
      else if (k === "cls") e.className = attrs[k];
      else e.setAttribute(k, attrs[k]);
    });
    for (var i = 2; i < arguments.length; i++) {
      var c = arguments[i];
      if (c == null || c === false) continue;
      e.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    }
    return e;
  }
  function svg(tag, attrs) {
    var e = document.createElementNS("http://www.w3.org/2000/svg", tag);
    Object.keys(attrs || {}).forEach(function (k) { e.setAttribute(k, attrs[k]); });
    return e;
  }
  function num(x) { return Number(x).toLocaleString("en-US"); }
  function plural(k, word, many) { return num(k) + " " + (k === 1 ? word : (many || word + "s")); }
  function pct(x) { return x <= 0 ? "0%" : x < 0.001 ? "<0.1%" : (100 * x).toFixed(x < 0.1 ? 1 : 0) + "%"; }
  function rate(r) { return r == null ? "?" : r < 10 ? (Math.round(r * 10) / 10).toString() : Math.round(r).toString(); }
  function vsize(v) { return v >= 1e6 ? (v / 1e6).toFixed(2) + " vMB" : v >= 1e3 ? Math.round(v / 1e3) + " kvB" : num(v) + " vB"; }
  function btc(s) { return s >= 1e5 ? (s / 1e8).toFixed(s >= 1e8 ? 2 : 4) + " BTC" : num(s) + " sat"; }
  function ago(t) {
    var s = Math.max(0, Date.now() / 1000 - t);
    if (s < 90) return "just now";
    if (s < 3600) return Math.round(s / 60) + " min ago";
    if (s < 86400 * 2) return Math.round(s / 3600) + " h ago";
    return Math.round(s / 86400) + " days ago";
  }
  function minutes(m) { return m < 60 ? "~" + m + " min" : "~" + (Math.round(m / 30) / 2) + " h"; }
  function ordinal(k) { return k + (k % 10 === 1 && k % 100 !== 11 ? "st" : k % 10 === 2 && k % 100 !== 12 ? "nd" : k % 10 === 3 && k % 100 !== 13 ? "rd" : "th"); }
  function when(t) { return new Date(t * 1000).toISOString().replace("T", " ").slice(0, 16) + " UTC"; }
  function stamp(text, color, cls) { var s = el("span", { cls: "stamp sm" + (cls ? " " + cls : ""), text: text }); if (color) s.style.color = color; return s; }
  function gradeStamp(g, projected) {
    var x = GRADES[g] || GRADES.pristine;
    return el("span", { cls: "stamp " + x[1] + (projected ? " proj" : ""), text: x[0], title: projected ? "Projected: the grade this block would get if it were mined as it stands" : "" });
  }
  function short(id) { return id.slice(0, 10) + "…" + id.slice(-6); }
  function txLink(id) { return el("a", { cls: "mono", href: "/tx/" + id, text: short(id) }); }

  // Mempool files change every few seconds, so each read names the tip it is for, and the browser keeps no copy.
  function getJSON(url, fresh) {
    return fetch(url + (url.indexOf("?") < 0 ? "?" : "&") + "s=" + (fresh || Date.now()), { cache: "no-store" })
      .then(function (r) { if (r.status === 404) return null; if (!r.ok) throw new Error(r.status); return r.json(); });
  }
  var catalog = null;
  function getCatalog() {
    if (!catalog) catalog = fetch("/d/catalog.json").then(function (r) { return r.ok ? r.json() : {}; }).catch(function () { return {}; });
    return catalog;
  }
  // A transaction's kind, by the name the Field Guide gives it.
  function kindName(cat, kind, tier) {
    var t = (cat.types || {})[kind] || (cat.known || {})[kind];
    if (t && t.name) return t.name;
    return tier === 2 ? "Unknown" : tier === 1 ? "Small note" : tier === -1 ? "Not graded yet" : "Payment";
  }

  // Calls back with /d/m/tip.json each time it changes, and with null when there is none (the mempool
  // view is off, or the watcher is starting again). One missing answer after a good one is not taken
  // for that: a page does not blank itself for a moment's hiccup. Only while the page is on screen.
  // A callback may return a promise: the next check waits for it, so two never overlap.
  function watch(cb, every) {
    var last, busy = false, missed = false;
    function done() { busy = false; }
    function tick() {
      if (document.hidden || busy) return;
      busy = true;
      fetch("/d/m/tip.json?s=" + Date.now(), { cache: "no-store" })
        .then(function (r) { return r.status === 404 ? null : r.ok ? r.json() : undefined; })
        .then(function (t) {
          if (t === undefined) return done();
          if (t === null && last && last !== "null" && !missed) { missed = true; return done(); }
          missed = false;
          var key = JSON.stringify(t);
          if (key === last) return done();
          last = key;
          var r;
          try { r = cb(t); } catch (e) { return done(); }
          Promise.resolve(r).then(done, done);
        }, done);
    }
    tick();
    var timer = setInterval(tick, every || POLL);
    document.addEventListener("visibilitychange", tick);
    return function () { clearInterval(timer); document.removeEventListener("visibilitychange", tick); };
  }

  // A line that says so when the watcher has written nothing new for a while: its node away. (A watcher
  // that stopped serves nothing at all, and the page says the view is off or starting.)
  // The pages then keep what they last showed, marked as old.
  function staleness(app) {
    var line = app.querySelector(".mpstale"), tip = null;
    function check() {
      if (!line) return;
      var old = tip && Date.now() / 1000 - tip.t > 180;
      line.hidden = !old;
      if (old) line.textContent = "Last updated " + ago(tip.t) + ": this install has not heard from your node's mempool since. What follows is how it stood then.";
    }
    setInterval(check, 15000);
    return function (t) { tip = t; check(); };
  }

  // ------------------------------------------------------------ jars

  // A projected block as a jar: site.py's cube(), filling. The same layers (everything that is not sewage
  // in blue, the sewage in brown on it, each as deep as it weighs, the surface in the grade's color), with
  // a dashed outline and no lid, since nothing has sealed it yet.
  function jar(h) {
    var cap = h.cap || 4000000, fill = Math.min(1, (h.weight || 0) / cap);
    var brown = Math.min(fill, ((h.mix && h.mix.sewage && h.mix.sewage[1]) || 0) / cap), blue = fill - brown;
    var s = svg("svg", { viewBox: "0 0 128 132", role: "img", "aria-label": pct(fill) + " full" });
    s.appendChild(svg("polygon", { points: "8,30 64,54 64,128 8,104", fill: "var(--panel2)", stroke: "var(--line)", "stroke-width": "1" }));
    s.appendChild(svg("polygon", { points: "64,54 120,30 120,104 64,128", fill: "var(--panel)", stroke: "var(--line)", "stroke-width": "1" }));
    function band(lo, hi, color, op) {
      var y0 = 74 * lo, y1 = 74 * hi;
      s.appendChild(svg("polygon", { points: "8," + (104 - y0) + " 64," + (128 - y0) + " 64," + (128 - y1) + " 8," + (104 - y1), fill: color, opacity: op }));
      s.appendChild(svg("polygon", { points: "64," + (128 - y0) + " 120," + (104 - y0) + " 120," + (104 - y1) + " 64," + (128 - y1), fill: color, opacity: (op * 0.8).toFixed(2) }));
    }
    if (blue > 0) band(0, blue, LIQUID.pristine[0], 0.9);
    if (brown > 0) band(blue, fill, SLUDGE, 0.95);
    if (fill > 0.003) {
      var y = 74 * fill;
      s.appendChild(svg("polygon", { points: "8," + (104 - y) + " 64," + (128 - y) + " 120," + (104 - y) + " 64," + (80 - y), fill: (LIQUID[h.grade] || LIQUID.pristine)[1], opacity: ".95" }));
    }
    s.appendChild(svg("polygon", { points: "64,6 120,30 64,54 8,30", fill: "none", stroke: "var(--faint)", "stroke-width": "1.2", "stroke-dasharray": "3 3" }));
    s.appendChild(svg("polyline", { points: "8,30 8,104 64,128 120,104 120,30", fill: "none", stroke: "var(--faint)", "stroke-width": "1.4", "stroke-dasharray": "5 3", opacity: ".8" }));
    s.appendChild(svg("line", { x1: "64", y1: "54", x2: "64", y2: "128", stroke: "var(--faint)", "stroke-width": "1", opacity: ".5" }));
    return s;
  }
  function jarName(n) { return n === 0 ? "Next block" : "Block " + (n + 1) + " from now"; }
  function feeRange(h) { return h.count ? (h.min === h.max ? rate(h.min) : rate(h.min) + "–" + rate(h.max)) + " sat/vB" : "empty"; }
  function jarLink(h) {
    var g = GRADES[h.grade] || GRADES.pristine, sewage = h.mix.sewage[0];
    return el("a", { cls: "cube mpjar", href: "/mempool-block/" + h.n, title: jarName(h.n) + ", as it stands: " + plural(h.count, "transaction") },
      jar(h), el("div", { cls: "h", text: h.n === 0 ? "Next" : ordinal(h.n + 1) }),
      el("div", { cls: "p", text: minutes(h.eta) }),
      el("div", { cls: "g " + g[1], text: g[0] + (sewage ? " " + pct(h.share) : "") }),
      el("div", { cls: "p", text: feeRange(h) }));
  }
  // Up to `most` projected jars, the next block last so it stands beside the mined ones.
  function jarRow(blocks, most) {
    var f = document.createDocumentFragment();
    blocks.slice(0, most).reverse().forEach(function (h) { f.appendChild(jarLink(h)); });
    return f;
  }

  function softwareLine(s) {
    return (s.software || "Your node") + (CHAIN[s.chain] ? " (" + CHAIN[s.chain] + ")" : "");
  }
  // "would grade Foul: 12 sewage transactions, 3.1% of its weight, 9 of them refused by Plumb 17"
  function gradeWords(h, plumb) {
    var sn = h.mix.sewage[0], g = (GRADES[h.grade] || GRADES.pristine)[0];
    if (!sn) return g + ": " + (h.count ? "none of its " + plural(h.count, "transaction") + " is sewage" : "it would hold no transactions") + ".";
    var r = h.ref || {}, words = g + ": " + plural(sn, "sewage transaction") + ", " + pct(h.share) + " of its weight";
    if (plumb && r.plumb != null) words += r.plumb === sn ? (sn === 1 ? ", which " + plumb + " refuses" : ", all of them refused by " + plumb)
      : r.plumb ? ", " + num(r.plumb) + " of them refused by " + plumb : ", none of them refused by " + plumb;
    return words + ".";
  }

  // ------------------------------------------------------------ home page

  function home(strip) {
    var row = el("span", { cls: "mprow" }), div = el("span", { cls: "mpdiv", "aria-hidden": "true" });
    var key = strip.nextElementSibling, line = el("p", { cls: "small mpline" });
    var placed = false;
    function clear() { if (!placed) return; row.remove(); div.remove(); line.remove(); placed = false; }
    watch(function (tip) {
      if (!tip) return clear();
      getJSON("/d/m/summary.json", tip.t).then(function (s) {
        if (!s) return;  // a fetch that failed for a moment: keep what is shown; the tip says when the view is off
        row.textContent = "";
        line.textContent = "";
        if (s.loading) {
          line.appendChild(el("a", { href: "/mempool/", text: "Your node is still loading its mempool." }));
        } else {
          row.appendChild(jarRow(s.blocks, 3));
          var more = s.blocks.length - 3;
          if (more > 0) row.insertBefore(el("a", { cls: "mpmore small muted", href: "/mempool/", text: "+" + plural(more, "block") + " more" }), row.firstChild);
          line.appendChild(el("a", { href: "/mempool/" }, el("b", { text: plural(s.count, "transaction") + " waiting" })));
          line.appendChild(document.createTextNode(", " + vsize(s.vsize) + ". Your node: " + softwareLine(s) + "."));
          var b0 = s.blocks[0];
          if (b0) {
            line.appendChild(document.createTextNode(" If it mined now, its block would grade "));
            line.appendChild(el("a", { cls: (GRADES[b0.grade] || GRADES.pristine)[1], href: "/mempool-block/0", text: gradeWords(b0, null) }));
          }
        }
        if (!placed) {
          var scrolled = strip.scrollLeft;
          strip.insertBefore(div, strip.firstChild);
          strip.insertBefore(row, div);
          (key && key.parentNode === strip.parentNode ? key : strip).insertAdjacentElement("afterend", line);
          placed = true;
          // a narrow screen starts at the next block, with the mined ones beside it; the later ones are a scroll to the left
          if (!scrolled && strip.scrollWidth > strip.clientWidth) strip.scrollLeft = Math.max(0, div.offsetLeft - strip.offsetLeft - 150);
        }
      }).catch(function () {});
    });
  }

  // ------------------------------------------------------------ /mempool/

  function tile(v, l, s, cls) {
    return el("div", { cls: "tile" + (cls ? " " + cls : "") }, el("div", { cls: "v" }, v), el("div", { cls: "l", text: l }), s ? el("div", { cls: "s" }, s) : null);
  }
  function mixBar(mix, total) {
    var bar = el("div", { cls: "fill mpmix", role: "img" });
    var parts = [["clean", "var(--water)", "Clean"], ["gray", "var(--gray)", "Gray water"], ["sewage", "var(--sewage)", "Sewage"], ["ungraded", "var(--faint)", "Not graded"]];
    var label = [];
    parts.forEach(function (p) {
      var v = mix[p[0]][1];
      if (!v) return;
      var sp = el("span", { title: p[2] + ": " + plural(mix[p[0]][0], "transaction") + ", " + vsize(v) });
      sp.style.width = (100 * v / (total || 1)) + "%";
      sp.style.background = p[1];
      bar.appendChild(sp);
      label.push(p[2] + " " + pct(v / (total || 1)));
    });
    bar.setAttribute("aria-label", label.join(", "));
    return bar;
  }

  function tank(app) {
    var body = app.querySelector(".mpbody"), plumb = app.getAttribute("data-plumb") || "Plumb";
    var first = true, seen = staleness(app);
    // kept across redraws: the chart (and its data), and the filter the reader picked
    var keep = { hist: null, histBox: el("div", { cls: "mphistbox" }), filter: "all" };
    // The chart stays in the page between redraws, so what the reader opened, hovered or focused in it
    // stays too; what comes before and after it is drawn again.
    var histSec = el("section", { cls: "mphistsec", hidden: "" }, el("h2", { text: "Over time" }), keep.histBox), body2 = el("div", { cls: "mpbody" });
    body.insertAdjacentElement("afterend", histSec);
    histSec.insertAdjacentElement("afterend", body2);
    watch(function (tip) {
      seen(tip);
      if (!tip) {
        body.textContent = "";
        body2.textContent = "";
        histSec.hidden = true;
        body.appendChild(el("p", {}, "The mempool view is off, or starting. It starts with the updater, a minute or two after your node is reachable, and this page fills in then; ",
          "where it is off, turn it on in this install's settings (", el("a", { href: "/about/#settings", text: "About" }), ", or the Mempool action on StartOS)."));
        return;
      }
      return Promise.all([getJSON("/d/m/summary.json", tip.t), getCatalog()]).then(function (r) {
        var s = r[0], cat = r[1];
        if (!s) return;
        // drawn aside and swapped in whole, keeping where the reader had scrolled the jars to
        var old = body.querySelector(".mpstrip"), scroll = old && old.scrollWidth - old.clientWidth - old.scrollLeft > 2 ? old.scrollLeft : null;
        var had = focusedPill();
        var f = document.createElement("div"), f2 = document.createElement("div");
        drawTank(f, s, cat, plumb, keep, f2);
        body.textContent = "";
        body2.textContent = "";
        while (f.firstChild) body.appendChild(f.firstChild);
        while (f2.firstChild) body2.appendChild(f2.firstChild);
        histSec.hidden = !!s.loading;
        refocus(had);
        if (!s.loading) {
          if (!keep.hist) keep.hist = history(keep.histBox);
          keep.hist.refresh();
        }
        var strip = body.querySelector(".mpstrip");
        if (strip) strip.scrollLeft = first || scroll === null ? strip.scrollWidth : scroll;
        first = false;
      }).catch(function () {});
    });
  }

  function drawTank(body, s, cat, plumb, keep, after) {
    if (s.loading) {
      body.appendChild(el("p", { cls: "panel", text: "Your node is still loading its mempool. The tank shows here once it has." }));
      return;
    }
    // 1. the projected blocks
    var strip = el("div", { cls: "strip mpstrip" });
    strip.appendChild(jarRow(s.blocks, 8));
    if (s.blocks.length) {
      body.appendChild(strip);
      body.appendChild(el("p", { cls: "small muted", style: "margin:4px 0 16px",
        text: "The blocks your node's mempool would fill, the next one on the right. Each jar is drawn as a mined block's is, with a dashed outline: nothing has sealed it yet. The first is your node's own template; the rest are filled by fee." }));
    }
    // 2. what is waiting
    var total = s.vsize || 0, mix = s.mix;
    if (!s.count) {
      body.appendChild(el("div", { cls: "panel", text: "The tank is empty: your node has no transactions waiting. The next one it hears of shows here within seconds." }));
    } else if (s.blocks.length <= 1 && (!s.fee || s.fee.fits)) {
      body.appendChild(el("p", { cls: "lede", text: "The tank is nearly empty: " + plural(s.count, "transaction") + ", " + vsize(total) + ". The next block would hold all of them." }));
    }
    var tiles = el("div", { cls: "tiles" });
    tiles.appendChild(tile(num(s.count), "transactions waiting", vsize(total) + (s.usage ? ", " + vsize(s.usage).replace("vMB", "MB").replace("kvB", "kB").replace(" vB", " B") + " of memory" : "")));
    var make = tile(mixBar(mix, total), "what it is made of, by size",
      el("span", {}, el("b", { text: num(mix.clean[0]) }), " clean, ", el("b", { text: num(mix.gray[0]) }), " gray water, ", el("b", { text: num(mix.sewage[0]) }), " sewage" + (mix.ungraded[0] ? ", " + num(mix.ungraded[0]) + " not graded" : "")), "mpmake");
    tiles.appendChild(make);
    tiles.appendChild(tile(btc(s.fees || 0), "in fees, waiting"));
    tiles.appendChild(tile(el("span", {}, rate(s.minfee), el("span", { cls: "muted", style: "font-size:1rem", text: " sat/vB" })), "the lowest fee rate your node accepts now", "Its mempool minimum fee"));
    body.appendChild(tiles);

    // 3. fees
    body.appendChild(el("h2", { text: "What it takes to get in" }));
    var f = s.fee || {};
    if (f.fits) {
      body.appendChild(el("p", { text: "Everything waiting fits in the next block, so the lowest fee rate your node relays, " + rate(f.all) + " sat/vB, is enough to be in it as things stand." }));
    } else {
      var ft = el("div", { cls: "tiles mpfees" });
      [["none", "No priority", "may wait a long time"], ["low", "Low", "within " + minutes(30)], ["medium", "Medium", "within " + minutes(20)], ["high", "High", "the next block"]]
        .forEach(function (x) { ft.appendChild(tile(el("span", {}, rate(f[x[0]]), el("span", { cls: "muted", style: "font-size:1rem", text: " sat/vB" })), x[1], x[2])); });
      body.appendChild(ft);
      body.appendChild(el("p", { cls: "small muted", text: "From the median fee rate of each projected block, counting a parent and child together as one package. An estimate, not a promise: it holds only until the next transactions arrive." }));
    }

    // 4. the node's next block
    var b0 = s.blocks[0];
    if (b0) {
      body.appendChild(el("h2", { text: "Your node's next block" }));
      var g = GRADES[b0.grade] || GRADES.pristine;
      var txt = el("div", {},
        el("p", { style: "margin-top:0" }, "If your node mined now, its block would grade ", el("b", { cls: g[1], text: gradeWords(b0, plumb) })),
        el("p", { cls: "small muted", text: b0.source === "template"
          ? "This is the block your node builds itself (getblocktemplate), graded as every mined block is: cesspool's standards, whatever your node's own policy. " + plural(b0.count, "transaction") + ", " + pct(b0.weight / b0.cap) + " full, fees " + btc(b0.fees) + "."
          : "Your node did not hand out a template, so this block is projected by fee from what waits. " + plural(b0.count, "transaction") + ", " + pct(b0.weight / b0.cap) + " full." }),
        el("p", {}, el("a", { cls: "btn ghost", href: "/mempool-block/0", text: "Open its block map" })));
      body.appendChild(el("div", { cls: "panel mpnext" }, el("div", { cls: "cube mpjar" }, jar(b0)), txt, el("div", {}, gradeStamp(b0.grade, true))));
    }

    // 5. the node and its policy
    body.appendChild(el("h2", { text: "Your node" }));
    var who = el("p", {}, "Your node runs ", el("b", { text: softwareLine(s) }), ". ");
    if (s.count) {
      who.appendChild(document.createTextNode("Of the " + plural(s.count, "transaction") + " waiting, " + num(mix.clean[0]) + " " + (mix.clean[0] === 1 ? "is" : "are") + " clean, "
        + num(mix.gray[0]) + " gray water and " + num(mix.sewage[0]) + " sewage" + (mix.ungraded[0] ? ", and " + num(mix.ungraded[0]) + " not graded" : "") + "."));
    }
    body.appendChild(who);
    var sn = s.sewage || 0, rel = s.relays || {};
    if (sn) {
      var refuse = sn - (rel.plumb || 0);
      var n0 = function (k) { return k ? num(k) : "none"; };
      body.appendChild(el("p", {}, "Of the " + plural(sn, "sewage transaction") + " waiting here, at their default settings Bitcoin Core would relay " + n0(rel.core || 0)
        + ", Knots " + n0(rel.knots || 0) + " and " + plumb + " " + n0(rel.plumb || 0) + "."
        + (refuse && refuse < sn ? " " + plumb + " would refuse " + num(refuse) + " of them." : "")));
    } else if (s.count) {
      var sw = (s.software || "").toLowerCase(), filtering = sw.indexOf("knots") >= 0 || sw.indexOf("plumb") >= 0;
      body.appendChild(el("p", {}, filtering
        ? "No sewage is waiting. Your node refuses most of it at the door, so it never waits here. What gets mined anyway shows on block pages and on "
        : "No sewage is waiting right now. What gets mined shows on block pages and on ",
        el("a", { href: "/past-defaults/", text: "Past the Defaults" }), "."
        + (s.chain === "blake2b" ? " On this chain the reduced-data rules (BIP110) also make some data transactions invalid outright." : "")));
    }
    if (s.capped) body.appendChild(el("p", { cls: "small muted", text: "Your node holds more than this install grades at once. It grades the " + num(s.graded_cap) + " that pay the most; the other " + num(s.capped) + " are counted, not graded, and their pages say so." }));

    // 6. over time: the chart, which stays in the page (tank()); 7 and 8 come after it
    body = after || body;

    // 7. the latest arrivals, with filters by grade and kind
    if (s.latest && s.latest.length) {
      body.appendChild(el("h2", { text: "Latest arrivals" }));
      var t = el("table", {});
      var fill = function (f) {
        t.textContent = "";
        t.appendChild(el("tr", {}, el("th", { text: "Grade" }), el("th", { text: "What it is" }), el("th", { cls: "r", text: "Fee rate" }), el("th", { cls: "r", text: "Size" }), el("th", { cls: "r", text: "Arrived" }), el("th", { text: "Transaction" })));
        var shown = s.latest.filter(function (x) { return matches(f, x.tier, x.kind); });
        shown.forEach(function (x) {
          var tr = TIER[x.tier] || TIER[-1];
          t.appendChild(el("tr", {}, el("td", {}, stamp(tr[0], tr[1])), el("td", { text: kindName(cat, x.kind, x.tier) }),
            el("td", { cls: "r num", text: rate(x.rate) + " sat/vB" }), el("td", { cls: "r num", text: num(x.vsize) + " vB" }),
            el("td", { cls: "r", title: when(x.time), text: ago(x.time) }), el("td", {}, txLink(x.id))));
        });
        if (!shown.length) t.appendChild(el("tr", {}, el("td", { colspan: "6", cls: "muted", text: "None of the latest " + s.latest.length + " arrivals." })));
      };
      if (keep && keep.filter !== "all" && !s.latest.some(function (x) { return matches(keep.filter, x.tier, x.kind); })) keep.filter = "all";
      body.appendChild(goggles(cat, s.latest, keep ? keep.filter : "all", function (f) { if (keep) keep.filter = f; fill(f); }));
      fill(keep ? keep.filter : "all");
      body.appendChild(el("div", { cls: "tw" }, t));
    }

    // 8. recent replacements
    if (s.replacements && s.replacements.length) {
      body.appendChild(el("h2", { text: "Recent replacements" }));
      body.appendChild(el("p", { cls: "small muted", text: "A transaction that signals it may be replaced (RBF), or whose sender pays more to spend the same coins again, is swapped out of the tank for the one that pays more." }));
      body.appendChild(replacementsTable(s.replacements, cat));
    }
    body.appendChild(el("p", { cls: "small muted", text: "Updated " + ago(s.t) + ", every few seconds while this page is open." }));
  }

  // ------------------------------------------------------------ /mempool-block/<n>

  function blockPage(app) {
    var body = app.querySelector(".mpbody"), plumb = app.getAttribute("data-plumb") || "Plumb";
    var m = /^\/mempool-block\/(\d+)\/?$/.exec(location.pathname), n = m ? parseInt(m[1], 10) : 0;
    var hl = (/[?&]tx=([0-9a-f]{64})/.exec(location.search) || [])[1] || null;
    var seen = staleness(app);
    // the block's view is made once and kept (hidden while there is no such block); the message beside it
    var root = el("div", { hidden: "" }), note = el("div", {}), view = null;
    body.textContent = "";
    body.appendChild(note);
    body.appendChild(root);
    note.appendChild(el("p", { cls: "muted", style: "padding-top:30px", text: "Looking in your node's mempool…" }));
    document.title = jarName(n) + " · " + (document.body.getAttribute("data-brand") || "cesspool");
    function say(parts) {
      root.hidden = true;
      note.textContent = "";
      note.appendChild(el("div", { cls: "hero" }, el("div", { cls: "kicker", text: "Mempool" }), el("h1", { text: jarName(n) })));
      note.appendChild(el.apply(null, ["p", {}].concat(parts)));
    }
    watch(function (tip) {
      seen(tip);
      if (!tip) return say(["The mempool view is off, or starting; this page fills in once it runs."]);
      return Promise.all([getJSON("/d/m/b/" + n + ".json", tip.t), getJSON("/d/m/summary.json", tip.t), getCatalog()]).then(function (r) {
        var d = r[0], s = r[1], cat = r[2];
        if (!d && view && s && s.blocks.length > n) return;  // the summary has it: a fetch that failed for a moment
        if (!d) {
          var have = s ? s.blocks.length : 0;
          return say([s && s.loading ? "Your node is still loading its mempool. " : have
            ? "Nothing projected that far back: what your node holds fills " + (have >= 8 ? "at least 8 blocks, and this install projects 8. " : plural(have, "block") + ". ")
            : "Nothing is waiting in your node's mempool. ", el("a", { href: "/mempool/", text: "The holding tank" }), "."]);
        }
        note.textContent = "";
        root.hidden = false;
        if (view) view.update(d, s); else view = drawBlock(root, d, s, cat, plumb, n, hl);
      }).catch(function () {});
    }, 10000);
  }

  function drawBlock(body, d, s, cat, plumb, n, hl) {
    var head = el("div", { cls: "bhead" }), mapbox = el("div", { cls: "mapbox" }), legend = el("div", { cls: "legend" }), list = el("div", {});
    var canvas = el("canvas", { id: "mpmap", role: "img", "aria-label": "Map of every transaction in the projected block, sized by virtual size" }), tip = el("div", { cls: "tip" });
    mapbox.appendChild(canvas);
    mapbox.appendChild(tip);
    var filt = el("div", { cls: "mpfilt" }), picked = "all";
    body.appendChild(head);
    body.appendChild(filt);
    body.appendChild(mapbox);
    body.appendChild(legend);
    body.appendChild(list);
    var map = treemap(canvas, tip, cat, plumb);
    function update(d, s) {
      var open = list.querySelector("details[open]") !== null;
      tip.style.display = "none";
      head.textContent = "";
      legend.textContent = "";
      list.textContent = "";
      var g = GRADES[d.grade] || GRADES.pristine, sn = d.mix.sewage[0];
      var tmpl = d.source === "template";
      var t = el("div", { cls: "t" },
        el("div", { cls: "kicker", text: "Mempool · " + (tmpl ? "your node's template" : "projected by fee") }),
        el("h1", { text: n === 0 ? "Next block" : "Block " + (n + 1) + " from now" }),
        el("div", { cls: "meta" },
          el("span", {}, "In ", el("b", { cls: "num", text: minutes(d.eta) })),
          el("span", {}, el("b", { cls: "num", text: num(d.count) }), " transactions"),
          el("span", {}, el("b", { cls: "num", text: pct(d.weight / d.cap) }), " full"),
          el("span", {}, "Fees ", el("b", { cls: "num", text: feeRange(d) })),
          el("span", {}, "Median ", el("b", { cls: "num", text: rate(d.median) + " sat/vB" })),
          el("span", {}, "Total ", el("b", { cls: "num", text: btc(d.fees) }))));
      var verdict;
      if (sn) {
        var missed = d.spam.filter(function (x) { return x.tier === "sewage" && x.m; }).length;
        verdict = plural(sn, "sewage transaction") + " would take " + pct(d.share) + " of this block." + (missed ? " " + (missed === 1 ? "One of them gets" : num(missed) + " of them get") + " past " + plumb + "'s filters." : "");
      } else {
        var gn = d.mix.gray[0];
        verdict = gn ? "No sewage. " + plural(gn, "small note") + " inside " + plumb + "'s data allowance." : d.count ? "No sewage: every transaction in it is a payment." : "Empty.";
      }
      t.appendChild(el("p", { style: "margin-top:14px;max-width:70ch" }, "If it were mined as it stands, it would grade ", el("b", { cls: g[1], text: g[0] }), ". " + verdict));
      t.appendChild(el("p", { cls: "small muted", style: "max-width:70ch", text: tmpl
        ? "This is the block your node would mine now, exactly as it builds it (getblocktemplate), graded by cesspool's standards whatever your node's own policy is."
        : n === 0 ? "Your node did not hand out a template just now, so this block is projected by fee from what waits."
        : "Projected from what is left after the blocks before it: the transactions paying the most per byte, each with any unconfirmed parent it needs. It changes as transactions arrive." }));
      var navpn = el("div", { cls: "navpn" });
      if (n > 0) navpn.appendChild(el("a", { href: "/mempool-block/" + (n - 1), text: "← " + jarName(n - 1) }));
      if (s && n + 1 < s.blocks.length) navpn.appendChild(el("a", { href: "/mempool-block/" + (n + 1), text: jarName(n + 1) + " →" }));
      navpn.appendChild(el("a", { href: "/mempool/", text: "The holding tank" }));
      t.appendChild(el("div", { style: "display:flex;gap:10px;align-items:center;flex-wrap:wrap" }, navpn));
      head.appendChild(t);
      head.appendChild(el("div", { cls: "stampbox" }, gradeStamp(d.grade, true)));

      var w = d.weight || 1, mw = 0, gw = d.mix.gray[1], sw = d.mix.sewage[1], uw = d.mix.ungraded[1];
      d.spam.forEach(function (x, i) { if (x.tier === "sewage" && x.m) { d.map.forEach(function (r) { if (r[3] === i) mw += r[0] * 4; }); } });
      [["background:var(--water);opacity:.55", "Payment", (w - gw - sw - uw) / w], ["background:var(--gray)", "Gray water (small note)", gw / w],
        ["background:var(--sewage)", "Sewage", Math.max(0, sw - mw) / w], ["border:2px solid var(--miss)", "Sewage " + plumb + " misses", mw / w]]
        .concat(uw ? [["background:var(--faint);opacity:.4", "Not graded yet", uw / w]] : [])
        .forEach(function (x) { var i = el("i"); i.style.cssText = x[0]; legend.appendChild(el("span", {}, i, x[1] + " " + pct(x[2]))); });

      map.set(d, hl);
      // filters: the map dims what does not match
      var rows = d.map.map(function (r) { return { tier: r[2], kind: r[4] >= 0 ? d.kinds[r[4]] : "" }; });
      var says = el("span", { cls: "small muted" });
      var pick = function (f) {
        picked = f;
        map.filter(f);
        var n = 0, v = 0;
        rows.forEach(function (r, i) { if (matches(f, r.tier, r.kind)) { n++; v += d.map[i][0]; } });
        says.textContent = f === "all" ? "" : plural(n, "transaction") + ", " + vsize(v) + ", " + pct(v / (d.vsize || 1)) + " of the block";
      };
      var had = focusedPill();
      filt.textContent = "";
      if (picked !== "all" && !rows.some(function (r) { return matches(picked, r.tier, r.kind); })) picked = "all";
      if (rows.some(function (r) { return r.tier === -1 || r.tier > 0 || r.kind; })) {
        filt.appendChild(goggles(cat, rows, picked, pick));
        filt.appendChild(says);
      } else picked = "all";
      pick(picked);
      refocus(had);
      var sew = d.spam.filter(function (x) { return x.tier === "sewage"; });
      if (sew.length) { var det = sewageList(sew, d, cat, plumb); det.open = open; list.appendChild(det); }
    }
    update(d, s);
    return { update: update };
  }

  // The sewage in a projected block: kind, payload, and what each policy does with it. Collapsed; each row
  // opens the transaction's page, which has the whole dissection.
  function sewageList(sew, d, cat, plumb) {
    var ids = {};
    d.map.forEach(function (r, i) { if (r[3] >= 0) ids[r[3]] = d.ids[i]; });
    var t = el("table", {}, el("tr", {}, el("th", { text: "What it is" }), el("th", { cls: "r", text: "Payload" }), el("th", { text: "Core" }), el("th", { text: "Knots" }), el("th", { text: plumb }), el("th", { text: "Transaction" })));
    sew.sort(function (a, b) { return (b.m - a.m) || (b.d - a.d); }).slice(0, 500).forEach(function (x) {
      var i = d.spam.indexOf(x), id = ids[i];
      function v(k) { var r = (x.v || {})[k] || []; return el("td", { cls: r.length ? "stop" : "pass", title: r.join(", "), text: r.length ? "Refuses" : "Relays" }); }
      t.appendChild(el("tr", {}, el("td", { text: kindName(cat, x.n, 2) }), el("td", { cls: "r num", text: num(x.d || 0) + " B" }), v("core"), v("knots"), v("plumb"),
        el("td", {}, id ? txLink(id) : el("span", { cls: "mono", text: x.id }))));
    });
    return el("details", { cls: "mpsew" }, el("summary", {}, el("h2", { style: "display:inline", text: "Dissection" }), " ", el("span", { cls: "muted", text: plural(sew.length, "sewage transaction") + ": what each is, and what each policy does with it" })),
      el("div", { cls: "tw" }, t));
  }

  // The block map of a projected block: site.js's squarified treemap, with each rectangle opening its
  // transaction's page, and the one the reader came from outlined.
  function treemap(canvas, tip, cat, plumb) {
    var css = getComputedStyle(document.documentElement), data = null, rects = [], hl = null, flt = "all";
    function col(n) { return css.getPropertyValue(n).trim(); }
    // Squarified, as site.js lays a block out, in one pass: the items come largest first, so a row's
    // largest is its first and its smallest its last, and a row's sum grows as it goes.
    function worst(s, mx, mn, w) { return Math.max(w * w * mx / (s * s), (s * s) / (w * w * mn)); }
    function layout(items, x, y, w, h) {
      var out = [], i = 0, n = items.length;
      while (i < n) {
        var side = Math.min(w, h), j = i + 1, s = items[i].a, mx = items[i].a;
        while (j < n && worst(s + items[j].a, mx, items[j].a, side) <= worst(s, mx, items[j - 1].a, side)) { s += items[j].a; j++; }
        var k;
        if (w >= h) { var cw = s / h, cy = y; for (k = i; k < j; k++) { var rh = items[k].a / cw; out.push([items[k], x, cy, cw, rh]); cy += rh; } x += cw; w -= cw; }
        else { var rh2 = s / w, cx = x; for (k = i; k < j; k++) { var rw = items[k].a / rh2; out.push([items[k], cx, y, rw, rh2]); cx += rw; } y += rh2; h -= rh2; }
        i = j;
      }
      return out;
    }
    function draw() {
      if (!data) return;
      var dpr = window.devicePixelRatio || 1, W = canvas.clientWidth, H = canvas.clientHeight;
      canvas.width = W * dpr; canvas.height = H * dpr;
      var ctx = canvas.getContext("2d");
      ctx.scale(dpr, dpr);
      ctx.clearRect(0, 0, W, H);
      var cap = Math.max(1, data.cap / 4), area = W * H * Math.min(1, Math.max(0.35, data.vsize / cap));
      // the map fills as much of the box as the block is full, so a near-empty block looks it (a third
      // of the box at the least, so that each transaction is still there to point at)
      var side = Math.sqrt(area / (W * H)), w0 = W * side, h0 = H * side;
      var total = data.map.reduce(function (a, t) { return a + t[0]; }, 0) || 1;
      var items = data.map.map(function (t, i) { return { a: t[0] / total * w0 * h0, t: t, i: i }; }).sort(function (a, b) { return b.a - a.a; });
      rects = layout(items, 0, H - h0, w0, h0);
      var c = { 0: col("--water"), 1: col("--gray"), 2: col("--sewage"), "-1": col("--faint") }, miss = col("--miss"), bg = col("--panel"), fg = col("--text");
      var mark = null;
      rects.forEach(function (q) {
        var t = q[0].t, s = t[3] >= 0 ? data.spam[t[3]] : null, x = q[1], y = q[2], w = q[3], h = q[4];
        ctx.fillStyle = c[t[2]];
        ctx.globalAlpha = (t[2] === 0 ? 0.55 : t[2] === -1 ? 0.35 : 0.95) * (matches(flt, t[2], t[4] >= 0 ? data.kinds[t[4]] : "") ? 1 : 0.15);
        ctx.fillRect(x + 0.5, y + 0.5, Math.max(0, w - 1), Math.max(0, h - 1));
        ctx.globalAlpha = 1;
        if (s && s.m) { ctx.strokeStyle = miss; ctx.lineWidth = 2; ctx.strokeRect(x + 1.5, y + 1.5, Math.max(0, w - 3), Math.max(0, h - 3)); }
        ctx.strokeStyle = bg; ctx.lineWidth = 1; ctx.strokeRect(x, y, w, h);
        if (hl && data.ids[q[0].i] === hl) mark = q;
      });
      if (mark) { ctx.strokeStyle = fg; ctx.lineWidth = 3; ctx.strokeRect(mark[1] + 1.5, mark[2] + 1.5, Math.max(2, mark[3] - 3), Math.max(2, mark[4] - 3)); }
      ctx.strokeStyle = col("--line"); ctx.setLineDash([4, 4]); ctx.lineWidth = 1; ctx.strokeRect(0.5, 0.5, W - 1, H - 1); ctx.setLineDash([]);
    }
    function hit(ev) {
      var b = canvas.getBoundingClientRect(), x = ev.clientX - b.left, y = ev.clientY - b.top;
      for (var i = 0; i < rects.length; i++) { var q = rects[i]; if (x >= q[1] && x < q[1] + q[3] && y >= q[2] && y < q[2] + q[4]) return { q: q, x: x, y: y }; }
      return null;
    }
    canvas.addEventListener("mousemove", function (ev) {
      var h = hit(ev);
      if (!h) { tip.style.display = "none"; canvas.style.cursor = "default"; return; }
      canvas.style.cursor = "pointer";
      var t = h.q[0].t, s = t[3] >= 0 ? data.spam[t[3]] : null;
      tip.textContent = "";
      tip.appendChild(el("b", { text: s ? kindName(cat, s.n, t[2]) : (TIER[t[2]] || TIER[-1])[0] === "Normal" ? "Payment" : (TIER[t[2]] || TIER[-1])[0] }));
      tip.appendChild(el("br"));
      tip.appendChild(document.createTextNode(num(t[0]) + " vB · " + rate(t[0] ? t[1] / t[0] : 0) + " sat/vB"));
      if (s && s.d) { tip.appendChild(el("br")); tip.appendChild(document.createTextNode(num(s.d) + " bytes of payload")); }
      if (s && s.m) { tip.appendChild(el("br")); tip.appendChild(el("span", { style: "color:var(--miss)", text: plumb + " relays this" })); }
      tip.appendChild(el("br"));
      tip.appendChild(el("span", { style: "opacity:.7", text: "Click for the details" }));
      tip.style.display = "block";
      var bx = canvas.parentNode.getBoundingClientRect(), cb = canvas.getBoundingClientRect();
      var left = h.x + (cb.left - bx.left) + 14, top = h.y + (cb.top - bx.top) + 14;
      if (left + 280 > bx.width) left -= 300;
      tip.style.left = left + "px"; tip.style.top = top + "px";
    });
    canvas.addEventListener("mouseleave", function () { tip.style.display = "none"; });
    canvas.addEventListener("click", function (ev) { var h = hit(ev); if (h) location.href = "/tx/" + data.ids[h.q[0].i]; });
    var rt;
    window.addEventListener("resize", function () { clearTimeout(rt); rt = setTimeout(draw, 120); });
    if (window.matchMedia) window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", function () { css = getComputedStyle(document.documentElement); draw(); });
    return { set: function (d, h) { data = d; hl = h; draw(); }, filter: function (f) { flt = f; draw(); } };
  }

  // ------------------------------------------------------------ M2: filters, history, replacements

  // A row of filter buttons (the site's .tabs pills): options [[key, label]], one picked at a time.
  // The pill a keyboard reader was on, so that a redraw can give it back focus.
  function focusedPill() {
    var a = document.activeElement;
    return a && a.closest && a.closest(".mptabs") ? [a.closest(".mptabs").getAttribute("aria-label"), a.getAttribute("data-k")] : null;
  }
  function refocus(f) {
    if (!f) return;
    var b = document.querySelector('.mptabs[aria-label="' + f[0] + '"] button[data-k="' + (window.CSS && CSS.escape ? CSS.escape(f[1]) : f[1]) + '"]');
    if (b) b.focus();
  }
  function pills(options, picked, onPick, label) {
    var box = el("div", { cls: "tabs mptabs", role: "group", "aria-label": label || "Filter" });
    options.forEach(function (o) {
      var b = el("button", { type: "button", "data-k": o[0], cls: o[0] === picked ? "on" : "", "aria-pressed": o[0] === picked ? "true" : "false", text: o[1] });
      b.addEventListener("click", function () {
        box.querySelectorAll("button").forEach(function (x) { x.classList.toggle("on", x === b); x.setAttribute("aria-pressed", x === b ? "true" : "false"); });
        onPick(o[0]);
      });
      box.appendChild(b);
    });
    return box;
  }
  // Filters by grade and by kind: "all", "t:<tier>" or "k:<kind>". Kinds offered are those present, most common first.
  function goggles(cat, rows, picked, onPick) {
    var opts = [["all", "Everything"], ["t:0", "Clean"], ["t:1", "Gray water"], ["t:2", "Sewage"]];
    var count = {};
    rows.forEach(function (r) { if (r.kind) count[r.kind] = (count[r.kind] || 0) + 1; });
    Object.keys(count).sort(function (a, b) { return count[b] - count[a] || (a < b ? -1 : 1); }).slice(0, 8)
      .forEach(function (k) { opts.push(["k:" + k, kindName(cat, k, 2) + " (" + count[k] + ")"]); });
    if (rows.some(function (r) { return r.tier === -1; })) opts.push(["t:-1", "Not graded"]);
    return pills(opts, picked, onPick, "Show by grade or kind");
  }
  function matches(f, tier, kind) {
    if (!f || f === "all") return true;
    if (f.indexOf("t:") === 0) return String(tier) === f.slice(2);
    return kind === f.slice(2);
  }

  var GRADE_SERIES = [[1, "Clean", "var(--water)", 0.55], [2, "Sewage", "var(--sewage)", 0.95], [3, "Gray water", "var(--gray)", 0.95], [4, "Not graded", "var(--faint)", 0.5]];
  function bandSeries() {
    // the highest-paying at the bottom: the first to go into a block. One hue, darker as it pays more.
    var edges = [0, 2, 5, 10, 20, 50], out = [];
    for (var i = edges.length - 1; i >= 0; i--) {
      out.push([6 + i, i === edges.length - 1 ? edges[i] + "+ sat/vB" : edges[i] + "–" + edges[i + 1] + " sat/vB", "var(--water)", 0.25 + 0.75 * i / (edges.length - 1)]);
    }
    return out;
  }

  // The history chart: what waits over time, stacked by grade or by fee band. SVG, with a crosshair
  // that reads out every series at the hovered time, direct labels at the right edge, and a table.
  function history(box) {
    var range = "24h", by = "grade", cache = {}, lastFetch = {};
    var head = el("div", { cls: "mphhead" });
    var plot = el("div", { cls: "mphist" }), legend = el("div", { cls: "legend" }), table = el("div", {});
    head.appendChild(pills([["24h", "24 hours"], ["7d", "7 days"]], range, function (k) { range = k; load(true); }, "Time range"));
    head.appendChild(pills([["grade", "By grade"], ["fee", "By fee rate"]], by, function (k) { by = k; draw(); }, "Split by"));
    box.appendChild(head);
    box.appendChild(plot);
    box.appendChild(legend);
    box.appendChild(table);
    var drawn = null;
    function load(force) {
      if (!force && cache[range] && Date.now() - (lastFetch[range] || 0) < 60000) return draw();
      getJSON("/d/m/h/" + range + ".json").then(function (rows) { cache[range] = Array.isArray(rows) ? rows : []; lastFetch[range] = Date.now(); draw(); })
        .catch(function () { cache[range] = cache[range] || []; draw(); });
    }
    // Drawn again only when something it shows changed: the data, the choice, or the width. Never while
    // out of the page, where it has no width to measure.
    function draw(again) {
      if (!box.isConnected) return;
      var rows0 = cache[range] || [], key = [range, by, rows0.length, rows0.length ? rows0[rows0.length - 1][0] : 0, plot.clientWidth].join("|");
      if (key === drawn && !again) return;
      drawn = key;
      var wasOpen = !!table.querySelector("details[open]");
      var rows = rows0, series = by === "grade" ? GRADE_SERIES : bandSeries();
      plot.textContent = ""; legend.textContent = ""; table.textContent = "";
      if (rows.length < 2) {
        plot.appendChild(el("p", { cls: "small muted", text: "The chart fills in as the minutes pass: one reading a minute, kept for a day, and one every ten minutes, kept for a week." }));
        return;
      }
      var W = Math.max(280, plot.clientWidth || 600), H = W < 600 ? 170 : 220, L = 46, R = 92, T = 8, B = 22;
      var t0 = rows[0][0], t1 = rows[rows.length - 1][0], span = Math.max(1, t1 - t0);
      var gapAt = (range === "24h" ? 60 : 600) * 3;
      var top = 0;
      rows.forEach(function (r) { var s = 0; series.forEach(function (x) { s += r[x[0]]; }); if (s > top) top = s; });
      var step = niceStep(top / 3), ymax = Math.max(step * Math.ceil(top / step), step);
      function X(t) { return L + (W - L - R) * (t - t0) / span; }
      function Y(v) { return T + (H - T - B) * (1 - v / ymax); }
      var s = svg("svg", { viewBox: "0 0 " + W + " " + H, width: W, height: H, role: "img",
        "aria-label": "What waits in your node's mempool over the last " + (range === "24h" ? "24 hours" : "7 days") + ", in vbytes, stacked " + (by === "grade" ? "by grade" : "by fee rate") + ". The numbers are in the table below." });
      for (var g = 0; g <= ymax + 1e-9; g += step) {
        s.appendChild(svg("line", { x1: L, x2: W - R, y1: Y(g), y2: Y(g), stroke: "var(--line)", "stroke-width": "1" }));
        var lab = svg("text", { x: L - 6, y: Y(g) + 4, "text-anchor": "end", fill: "var(--muted)", "font-size": "11" });
        lab.textContent = vsize(g).replace(" vMB", " M").replace(" kvB", " k").replace(" vB", "");
        s.appendChild(lab);
      }
      [0, 1 / 3, 2 / 3, 1].forEach(function (f) {
        var t = t0 + span * f, d = new Date(t * 1000), txt = range === "24h" ? d.toTimeString().slice(0, 5) : d.toDateString().slice(4, 10);
        var lab = svg("text", { x: X(t), y: H - 6, "text-anchor": f === 0 ? "start" : f === 1 ? "end" : "middle", fill: "var(--muted)", "font-size": "11" });
        lab.textContent = txt;
        s.appendChild(lab);
      });
      // runs of samples with no gap between them; a gap (the watcher off) is left empty
      var runs = [[rows[0]]];
      for (var i = 1; i < rows.length; i++) { if (rows[i][0] - rows[i - 1][0] > gapAt) runs.push([]); runs[runs.length - 1].push(rows[i]); }
      runs.forEach(function (run) {
        var base = run.map(function () { return 0; });
        series.forEach(function (x) {
          var up = run.map(function (r, j) { return base[j] + r[x[0]]; });
          var d = "M" + run.map(function (r, j) { return X(r[0]).toFixed(1) + "," + Y(up[j]).toFixed(1); }).join("L")
            + "L" + run.slice().reverse().map(function (r, j) { return X(r[0]).toFixed(1) + "," + Y(base[run.length - 1 - j]).toFixed(1); }).join("L") + "Z";
          s.appendChild(svg("path", { d: d, fill: x[2], "fill-opacity": x[3], stroke: "var(--panel)", "stroke-width": "1" }));
          base = up;
        });
      });
      // direct labels at the right, for the series thick enough to carry one
      var last = rows[rows.length - 1], acc = 0, placed = [];
      series.forEach(function (x) {
        var v = last[x[0]], mid = acc + v / 2;
        acc += v;
        if (v < ymax * 0.06) return;
        var y = Y(mid) + 4;
        if (placed.some(function (p) { return Math.abs(p - y) < 13; })) return;
        placed.push(y);
        var lab = svg("text", { x: W - R + 6, y: y, fill: "var(--text)", "font-size": "11" });
        lab.textContent = x[1];
        s.appendChild(lab);
      });
      var hair = svg("line", { y1: T, y2: H - B, stroke: "var(--muted)", "stroke-width": "1", visibility: "hidden" });
      s.appendChild(hair);
      var tipbox = el("div", { cls: "tip" });
      plot.style.position = "relative";
      plot.appendChild(s);
      plot.appendChild(tipbox);
      function at(clientX) {
        var b = s.getBoundingClientRect(), x = (clientX - b.left) * W / b.width, t = t0 + (x - L) / (W - L - R) * span;
        var lo = 0, hi = rows.length - 1;
        while (hi - lo > 1) { var m = (lo + hi) >> 1; if (rows[m][0] < t) lo = m; else hi = m; }
        return Math.abs(rows[lo][0] - t) < Math.abs(rows[hi][0] - t) ? rows[lo] : rows[hi];
      }
      function show(r) {
        hair.setAttribute("x1", X(r[0])); hair.setAttribute("x2", X(r[0])); hair.setAttribute("visibility", "visible");
        tipbox.textContent = "";
        tipbox.appendChild(el("div", { cls: "muted", text: when(r[0]) + " · " + plural(r[5], "transaction") }));
        series.slice().reverse().forEach(function (x) {
          var key = el("i", { cls: "mpkey" }); key.style.background = x[2]; key.style.opacity = x[3];
          tipbox.appendChild(el("div", {}, key, el("b", { text: vsize(r[x[0]]) }), " " + x[1]));
        });
        tipbox.style.display = "block";
        var px = X(r[0]) * plot.clientWidth / W, tw = tipbox.offsetWidth || 220;
        tipbox.style.left = Math.max(0, Math.min(plot.clientWidth - tw, px > plot.clientWidth / 2 ? px - tw - 12 : px + 12)) + "px";
        tipbox.style.top = "8px";
      }
      s.addEventListener("pointermove", function (ev) { show(at(ev.clientX)); });
      s.addEventListener("pointerdown", function (ev) { show(at(ev.clientX)); });
      s.addEventListener("pointerleave", function (ev) { if (ev.pointerType === "touch") return; hair.setAttribute("visibility", "hidden"); tipbox.style.display = "none"; });
      series.slice().reverse().forEach(function (x) { var i = el("i"); i.style.background = x[2]; i.style.opacity = x[3]; legend.appendChild(el("span", {}, i, x[1])); });
      // the numbers, an hour (or twelve) apart
      var every = range === "24h" ? 3600 : 43200, pick = [], next = -Infinity;
      rows.forEach(function (r) { if (r[0] >= next) { pick.push(r); next = r[0] + every; } });
      var hr = el("tr", {}, el("th", { text: "Time" }), el("th", { cls: "r", text: "Waiting" }));
      series.slice().reverse().forEach(function (x) { hr.appendChild(el("th", { cls: "r", text: x[1] })); });
      var tb = el("table", {}, hr);
      pick.reverse().forEach(function (r) {
        var tr = el("tr", {}, el("td", { text: when(r[0]) }), el("td", { cls: "r num", text: num(r[5]) + " tx" }));
        series.slice().reverse().forEach(function (x) { tr.appendChild(el("td", { cls: "r num", text: vsize(r[x[0]]) })); });
        tb.appendChild(tr);
      });
      var det = el("details", { cls: "small" }, el("summary", { text: "The numbers" }), el("div", { cls: "tw" }, tb));
      det.open = wasOpen;
      table.appendChild(det);
    }
    var rt;
    window.addEventListener("resize", function () { clearTimeout(rt); rt = setTimeout(draw, 150); });
    return { refresh: function () { load(false); } };
  }
  function niceStep(x) {
    if (!(x > 0)) return 1000;
    var p = Math.pow(10, Math.floor(Math.log10(x))), f = x / p;
    return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * p;
  }

  function replacementsTable(list, cat) {
    var t = el("table", {}, el("tr", {}, el("th", { text: "When" }), el("th", { text: "Replaced" }), el("th", { cls: "r", text: "Fee rate" }), el("th", { text: "By" }), el("th", { text: "Grade" })));
    list.forEach(function (x) {
      var tr = TIER[x.tier] || TIER[-1];
      t.appendChild(el("tr", {}, el("td", { title: when(x.t), text: ago(x.t) }), el("td", {}, txLink(x.old)),
        el("td", { cls: "r num", text: rate(x.from) + " → " + rate(x.to) + " sat/vB" }), el("td", {}, txLink(x.new)),
        el("td", {}, stamp(tr[0], tr[1]), " ", el("span", { cls: "small muted", text: x.tier >= 0 ? kindName(cat, x.kind, x.tier) : "" }))));
    });
    return el("div", { cls: "tw" }, t);
  }

  // The replacements a transaction is part of, oldest first: what it replaced (its record's "replaces",
  // or a note's "of"), and what replaced it, followed through the notes of what left, ten steps at most.
  function timeline(box, q, mp, g) {
    var steps = [];
    function note(id) { return getJSON("/d/m/x/" + id.slice(0, 3) + ".json").then(function (x) { return x && x[id]; }); }
    function wait(id) { return getJSON("/d/m/i/" + id.slice(0, 3) + ".json").then(function (x) { return x && x[id]; }); }
    // back through what it replaced, and what those replaced, ten in all at most
    var older = [], seen = {};
    function back(ids) {
      ids = ids.filter(function (id) { return !seen[id]; }).slice(0, 10 - older.length);
      if (!ids.length) return Promise.resolve();
      return Promise.all(ids.map(function (id) { seen[id] = 1; return note(id).then(function (n) { return [id, n]; }); })).then(function (got) {
        var next = [];
        got.forEach(function (o) { if (o[1]) { older.push({ id: o[0], rate: o[1].rate, t: o[1].t, what: "replaced" }); next = next.concat(o[1].of || []); } });
        return back(next);
      });
    }
    seen[q] = 1;
    back((mp && mp.replaces) || (g && g.of) || []).then(function () {
      older.sort(function (a, b) { return a.t - b.t; }).forEach(function (o) { steps.push(o); });
      var self = { id: q, rate: mp ? mp.rate : g && g.rate, t: g ? g.t : null, what: g ? g.s : "waiting" };
      steps.push(self);
      function forward(n, id, hops) {
        if (!n || n.s !== "replaced" || hops >= 10) return Promise.resolve();
        return Promise.all([note(n.by), wait(n.by)]).then(function (r) {
          var nn = r[0], w = r[1];
          steps.push({ id: n.by, rate: nn ? nn.rate : w && w.mp ? w.mp.rate : n.to, t: nn ? nn.t : null, what: nn ? nn.s : w ? "waiting" : "unknown", h: nn && nn.h });
          return forward(nn, n.by, hops + 1);
        });
      }
      return forward(g, q, 0);
    }).then(function () {
      if (steps.length < 2) return;
      var words = { replaced: "replaced", waiting: "waiting", mined: "mined", gone: "left the mempool", unknown: "not seen here" };
      var ol = el("ol", { cls: "mptime" });
      steps.forEach(function (st) {
        ol.appendChild(el("li", { cls: st.id === q ? "me" : "" }, st.id === q ? el("b", { cls: "mono", text: short(st.id) }) : txLink(st.id),
          st.rate != null ? " · " + rate(st.rate) + " sat/vB" : "", " · " + words[st.what] + (st.h ? " in block " + st.h : "") + (st.t && st.what !== "waiting" ? ", " + ago(st.t) : "")));
      });
      box.textContent = "";
      box.appendChild(el("h4", { text: "Replacements" }));
      box.appendChild(ol);
    }).catch(function () {});
  }

  // The package a waiting transaction is mined with: its unconfirmed parents and children, each with its
  // own rate, and the rate the package pays together.
  function cluster(box, q, mp, me) {
    var ids = (mp.parents || []).map(function (p) { return [p, "parent"]; }).concat((mp.children || []).map(function (c) { return [c, "child"]; })).slice(0, 12);
    if (!ids.length) return;
    Promise.all(ids.map(function (x) { return getJSON("/d/m/i/" + x[0].slice(0, 3) + ".json").then(function (sh) { return [x[0], x[1], sh && sh[x[0]]]; }); })).then(function (rows) {
      var t = el("table", {}, el("tr", {}, el("th", { text: "" }), el("th", { text: "Transaction" }), el("th", { cls: "r", text: "Fee rate" }), el("th", { cls: "r", text: "Size" }), el("th", { text: "Grade" })));
      function row(role, id, w) {
        var m = (w && w.mp) || {}, tier = w ? (w.ug || w.e ? -1 : TIER_NAME[w.k || "clean"]) : -1, tr = TIER[tier] || TIER[-1];
        return el("tr", { cls: id === q ? "me" : "" }, el("td", { cls: "muted", text: role }), el("td", {}, id === q ? el("b", { cls: "mono", text: short(id) }) : txLink(id)),
          el("td", { cls: "r num", text: m.rate != null ? rate(m.rate) + " sat/vB" : "?" }), el("td", { cls: "r num", text: m.vsize ? num(m.vsize) + " vB" : "?" }),
          el("td", {}, w ? stamp(tr[0], tr[1]) : el("span", { cls: "muted", text: "no longer waiting" })));
      }
      rows.filter(function (r) { return r[1] === "parent"; }).forEach(function (r) { t.appendChild(row("parent", r[0], r[2])); });
      t.appendChild(row("this one", q, { mp: mp, k: me && me.k, ug: me && me.ug, e: me && me.e }));
      rows.filter(function (r) { return r[1] === "child"; }).forEach(function (r) { t.appendChild(row("child", r[0], r[2])); });
      box.textContent = "";
      box.appendChild(el("h4", { text: "Mined together" }));
      box.appendChild(el("p", { cls: "small muted" }, "A miner takes a transaction with the unconfirmed parents it spends, and a child can pay for its parent. Together this package pays ",
        el("span", { cls: "mpeffnow", text: rate(mp.eff) }), " sat/vB, the rate it is placed by."));
      box.appendChild(el("div", { cls: "tw" }, t));
    }).catch(function () {});
  }

  // ------------------------------------------------------------ /tx/<txid>, when no graded block has it

  // Where a transaction stands in the projected blocks, from its effective rate and each block's lowest:
  // the blocks are filled best-paying first, so the first block whose lowest rate it reaches is its own.
  // -1: below what the projected blocks take.
  function placeOf(eff, s) {
    var b = (s && s.blocks) || [];
    if (!b.length) return -1;
    if (b.length === 1 && s.fee && s.fee.fits) return 0;
    for (var i = 0; i < b.length; i++) if (b[i].count && eff >= b[i].min) return i;
    return b.length < 8 ? b.length - 1 : -1;
  }

  // ctx: {out, q, cat, app, plumb, render, notFound}, from site.js's transaction page.
  function txState(ctx) {
    var q = ctx.q, out = ctx.out, rec = null, state = "", stop = null, shown = null, lookingSince = Date.now();
    function confirmedHeight() {
      return getJSON("/d/i/" + q.slice(0, 3) + ".json").then(function (sh) { return (sh && sh[q.slice(3, 16)]) || null; });
    }
    var misses = 0;
    function look(tip) {
      if (!tip) {  // off, or the watcher starting again: what is shown stays, and the checks go on
        if (state === "") { state = "off"; ctx.notFound(out, q); }
        return;
      }
      if (state === "off") state = "";
      return Promise.all([getJSON("/d/m/i/" + q.slice(0, 3) + ".json", tip.t), getJSON("/d/m/x/" + q.slice(0, 3) + ".json", tip.t), getJSON("/d/m/summary.json", tip.t)]).then(function (r) {
        var w = r[0] && r[0][q], gone = r[1] && r[1][q], s = r[2];
        if (w) { misses = 0; return w.ug ? ungraded(w, s) : waiting(w, s); }
        if (s && s.loading && state !== "") return;  // the node is reading its mempool again: nothing has left
        if (gone && gone.s === "mined") return mined(gone.h, gone.t);
        if (gone && gone.s === "replaced") return left(gone, true);
        // no word of it in the tank: a block graded since may have it
        return confirmedHeight().then(function (h) {
          if (h) return mined(h, null);
          if (gone) return left(gone, false);
          if (state === "mining") return;  // its note expired before the block was graded here: keep saying so
          if (state === "waiting" || state === "ungraded") {
            // the files are written one after another: one look that finds nothing may be between two of them
            if (++misses < 2) return;
            return left({ t: Date.now() / 1000 }, false);
          }
          if (/^[rl]/.test(state)) return;  // the banner stays once its note has expired
          return notFound(tip, s);
        });
      }).catch(function () {});
    }
    function heading() {
      document.title = "Transaction " + q.slice(0, 16) + "… · " + (document.body.getAttribute("data-brand") || "cesspool");
      var hero = ctx.app.querySelector(".hero");
      if (hero) { hero.querySelector("h1").textContent = "Transaction"; var lede = hero.querySelector(".lede"); if (lede) lede.remove(); }
    }
    function copyButton() {
      var copy = el("button", { cls: "copy", type: "button", text: "Copy link" });
      copy.addEventListener("click", function () { if (navigator.clipboard) navigator.clipboard.writeText(location.origin + "/tx/" + q).then(function () { copy.textContent = "Copied"; setTimeout(function () { copy.textContent = "Copy link"; }, 1400); }, function () {}); });
      return copy;
    }
    // The parts that change while it waits: the meta line and the box under it.
    function live(sec, w, mp, s) {
      var meta = sec.querySelector(".meta");
      var nm = waitMeta(w, mp, (meta && meta.querySelector("button.copy")) || copyButton());
      if (meta) meta.replaceWith(nm); else sec.insertBefore(nm, sec.querySelector(".txid") ? sec.querySelector(".txid").nextSibling : null);
      var box = sec.querySelector(".mpbox") || el("div", { cls: "mpbox" });
      box.textContent = "";
      fillWait(box, w, mp, s);
      if (!box.parentNode) nm.insertAdjacentElement("afterend", box);
    }

    function waiting(w, s) {
      rec = w;
      var mp = w.mp || {};
      if (state !== "waiting") {
        state = "waiting";
        heading();
        // the confirmed page's own renderer, with a block of none; then the parts that say it is waiting
        ctx.render(out, w, { h: 0, t: mp.time || 0, pool: "", ps: "" }, ctx.cat, ctx.plumb);
        var sec = out.querySelector("section.dis");
        if (sec) {
          sec.classList.add("waiting");
          var hd = sec.querySelector(".hd");
          if (hd) hd.insertBefore(stamp("Waiting", "var(--water)", "mpwaiting"), hd.firstChild);
        }
      }
      var sec2 = out.querySelector("section.dis");
      if (sec2) { live(sec2, w, w.mp || {}, s); family(sec2, w); }
    }
    // Its package and its replacements, drawn again only when they change.
    var famKey = null;
    function family(sec, w) {
      var mp = w.mp || {}, key = JSON.stringify([mp.parents, mp.children, mp.replaces]);
      var box = sec.querySelector(".mpfam");
      if (box && key === famKey) {
        var now = box.querySelector(".mpeffnow");
        if (now) now.textContent = rate(mp.eff);
        return;
      }
      famKey = key;
      if (!box) { box = el("div", { cls: "mpfam" }); sec.appendChild(box); }
      box.textContent = "";
      var c = el("div", {}), t = el("div", {});
      box.appendChild(c);
      box.appendChild(t);
      cluster(c, q, mp, w);
      if (mp.replaces && mp.replaces.length) timeline(t, q, mp, null);
    }
    // In the mempool, not graded yet: the node's figures, and why there is no grade.
    function ungraded(w, s) {
      rec = w;
      var mp = w.mp || {};
      if (state !== "ungraded") {
        state = "ungraded";
        heading();
        out.textContent = "";
        out.appendChild(el("section", { cls: "dis normal waiting" },
          el("div", { cls: "hd" }, stamp("Waiting", "var(--water)", "mpwaiting"), stamp("Not graded yet", "var(--faint)"), el("h3", { text: "Transaction" })),
          el("div", { cls: "txid", text: q }), el("div", { cls: "meta small" }), el("p", { cls: "small muted mpwhy" })));
      }
      var sec = out.querySelector("section.dis");
      live(sec, { id: q, f: w.f, vs: w.vs, s: null }, mp, s);
      family(sec, w);
      sec.querySelector(".mpwhy").textContent = s && s.capped && !s.grading
        ? "Your node holds more transactions than this install grades at once. It grades the " + num(s.graded_cap) + " that pay the most, and this one pays less, so it has no grade or verdicts here. They appear if it moves up."
        : "cesspool grades what arrives within a few seconds, the best-paying first; the grade, the verdicts and what it carries appear here then.";
    }
    function waitMeta(w, mp, copy) {
      var m = el("div", { cls: "meta small" },
        el("span", {}, el("b", { text: "Waiting" }), " in your node's mempool"),
        mp.time ? el("span", { title: when(mp.time) }, "First seen " + ago(mp.time)) : null,
        el("span", { text: "Fee " + num(mp.fee != null ? mp.fee : w.f) + " sat (" + rate(mp.rate) + " sat/vB)" }),
        mp.eff != null && Math.abs(mp.eff - mp.rate) >= 0.05 ? el("span", { title: "The rate a miner sees it at: with the unconfirmed parent it needs, or the child that pays for it" }, "Effective " + rate(mp.eff) + " sat/vB") : null,
        el("span", { text: (w.s ? num(w.s) + " B, " : "") + num(mp.vsize || w.vs) + " vB" }),
        el("span", { text: mp.rbf ? "Signals RBF" : "No RBF signal" }));
      if (copy) m.appendChild(copy);
      return m;
    }
    function fillWait(box, w, mp, s) {
      var blk = placeOf(mp.eff != null ? mp.eff : mp.rate, s), where;
      if (blk === 0) where = el("span", {}, el("b", { text: "In the next block" }), ", as things stand (" + minutes(BLOCK_MINUTES) + "). ");
      else if (blk > 0) where = el("span", {}, el("b", { text: "In about " + (blk + 1) + " blocks" }), " (" + minutes((blk + 1) * BLOCK_MINUTES) + "), as things stand. ");
      else where = el("span", {}, el("b", { text: "Below what the next " + plural((s && s.blocks.length) || 8, "block") + " would take" }), ": it may wait a long time, or be dropped. ");
      var p = el("p", { cls: "mpeta" }, where);
      if (blk >= 0) p.appendChild(el("a", { href: "/mempool-block/" + blk + "?tx=" + q, text: "See it in " + (blk === 0 ? "the next block" : "that block") }));
      box.appendChild(p);
      var fam = el("p", { cls: "small" });
      if (mp.parents && mp.parents.length) {
        fam.appendChild(document.createTextNode("Waits on " + plural(mp.parents.length, "unconfirmed parent") + ": "));
        mp.parents.forEach(function (id, i) { if (i) fam.appendChild(document.createTextNode(", ")); fam.appendChild(txLink(id)); });
        fam.appendChild(document.createTextNode(". "));
      }
      if (mp.children && mp.children.length) {
        fam.appendChild(document.createTextNode(plural(mp.children.length, "child waits", "children wait") + " on it: "));
        mp.children.forEach(function (id, i) { if (i) fam.appendChild(document.createTextNode(", ")); fam.appendChild(txLink(id)); });
        fam.appendChild(document.createTextNode(". "));
      }
      if (fam.childNodes.length) box.appendChild(fam);
      if (w.s == null) return;  // not graded: nothing to say about policies yet
      // what each policy does with it, while it waits: the node took it; would the others?
      var x = w.x || {}, refusers = [["Bitcoin Core", x.core], ["Knots", x.knots], [ctx.plumb, x.plumb]].filter(function (r) { return r[1] && r[1].length; });
      var pol = el("p", { cls: "small mppolicy" });
      if (w.e) pol.appendChild(document.createTextNode("Your node accepted this. cesspool could not run its policy check on it, so it is not graded."));
      else if (!refusers.length) pol.appendChild(document.createTextNode("Your node accepted this, and every policy here relays it."));
      else {
        pol.appendChild(document.createTextNode("Your node accepted this. "));
        refusers.forEach(function (r, i) {
          if (i) pol.appendChild(document.createTextNode(" "));
          pol.appendChild(document.createTextNode(r[0] + " would refuse it: "));
          r[1].forEach(function (why, j) { if (j) pol.appendChild(document.createTextNode(", ")); pol.appendChild(el("code", { text: why })); });
          pol.appendChild(document.createTextNode("."));
        });
      }
      box.appendChild(pol);
    }

    function banner(cls, parts) {
      var old = out.querySelector(".mpbanner");
      if (old) old.remove();
      var b = el("div", { cls: "mpbanner " + cls, role: "status" });
      parts.forEach(function (p) { b.appendChild(typeof p === "string" ? document.createTextNode(p) : p); });
      out.insertBefore(b, out.firstChild);
      return b;
    }
    function markGone() {
      var sec = out.querySelector("section.dis");
      if (sec) { sec.classList.add("gone"); sec.querySelectorAll(".mpbox, .mpfam").forEach(function (b) { b.remove(); }); }
    }
    // Mined: once cesspool has graded the block, the confirmed page, in place, under a banner.
    function mined(h, t) {
      if (state === "mined") return;
      return confirmedHeight().then(function (ch) {
        if (!ch) {
          if (state !== "mining") {
            state = "mining";
            if (!rec) { heading(); out.textContent = ""; }
            markGone();
            banner("mined", [el("b", { text: "Mined in block " + h + (t ? ", " + ago(t) : "") + "." }), " cesspool grades that block within a few minutes, and this page shows it then."]);
          }
          return;
        }
        return getJSON("/d/b/" + ch + ".json", "b" + ch).then(function (b) {
          var tx = b && b.tx.filter(function (x) { return x.id === q; })[0];
          if (!tx) return;
          state = "mined";
          if (stop) { stop(); stop = null; }
          heading();
          ctx.render(out, tx, b, ctx.cat, ctx.plumb);
          var bn = banner("mined", [el("b", {}, "Mined in block ", el("a", { href: "/block/" + ch + "/", text: String(ch) }), t ? ", " + ago(t) + "." : ".")]);
          fetch("/api/v1/block/" + ch + ".json").then(function (r) { return r.ok ? r.json() : null; }).then(function (a) {
            if (a && a.grade_label) bn.appendChild(document.createTextNode(" That block graded " + a.grade_label + "."));
          }).catch(function () {});
          setTimeout(function () { bn.classList.add("fade"); }, 60000);
        });
      }).catch(function () {});
    }
    // Replaced, or gone from the mempool without being mined. What was shown stays, marked as gone.
    function left(g, replaced) {
      var key = (replaced ? "r" : "l") + (g.by || "");
      if (state === key) return;
      state = key;
      if (!rec) { heading(); out.textContent = ""; }
      markGone();
      var parts = replaced
        ? [el("b", { text: "Replaced" }), " " + ago(g.t) + " by ", txLink(g.by), ", which pays more" + (g.rate != null && g.to != null ? " (" + rate(g.rate) + " → " + rate(g.to) + " sat/vB)" : g.rate != null ? " (this one paid " + rate(g.rate) + " sat/vB)" : "") + ". It will not be mined unless the replacement is dropped."]
        : [el("b", { text: "Left your node's mempool" }), " " + ago(g.t) + " without being mined" + (g.rate != null ? " (it paid " + rate(g.rate) + " sat/vB)" : "") + ". A transaction leaves when it expires after two weeks, when the mempool is full and it pays among the least, or when a transaction that spends the same coins is mined or replaces it."];
      var bn = banner("left", parts);
      var fam = out.querySelector(".mpfam");
      if (fam) fam.remove();
      if (g.s) { var tl = el("div", { cls: "mpfam" }); bn.insertAdjacentElement("afterend", tl); timeline(tl, q, null, g); }
      if (!rec) {
        var words = { 0: "It was clean", 1: "It was gray water", 2: "It was sewage", "-1": "It was not graded" };
        var was = g.tier != null ? words[g.tier] + (g.kind && g.tier >= 0 ? ": " + kindName(ctx.cat, g.kind, g.tier) : "") : "";
        out.appendChild(el("p", { cls: "muted", text: (was ? was + (g.vs ? ", " + num(g.vs) + " vB" : "") + ". " : "")
          + "This install keeps a note of what left for a day, not the whole record." }));
      }
    }
    function notFound(tip, s) {
      if (state !== "missing") { state = "missing"; shown = null; }
      var looking = Date.now() - lookingSince < 5 * 60000;
      var mode = (looking ? "looking" : "stopped") + (s && s.grading ? ":grading" : "");
      if (shown === mode) return;
      shown = mode;
      out.textContent = "";
      var reasons = el("ul", {});
      if (s && s.grading) reasons.appendChild(el("li", { text: "This install is still reading what your node holds: " + num(s.graded) + " of " + num(s.count) + " transactions so far. It lists the rest within a minute." }));
      if (s && s.loading) reasons.appendChild(el("li", { text: "Your node is still loading its mempool." }));
      [ "It carries data your node's filters refuse, so your node never took it in. Block pages show such transactions once they are mined.",
        "It has not reached your node yet, or was never broadcast.",
        "Its fee rate is below the lowest your node accepts" + (s && s.minfee ? " (" + rate(s.minfee) + " sat/vB now)" : "") + ".",
        "It is in a block this install has not graded: it covers blocks from " + (document.body.getAttribute("data-fork") || "the fork") + " on, and grades a new block a minute or two after it is mined." ]
        .forEach(function (t) { reasons.appendChild(el("li", { text: t })); });
      out.appendChild(el("p", {}, "No transaction ", el("code", { text: q }), " in a block graded here, or in your node's mempool. The likely reasons, most likely first:"));
      out.appendChild(reasons);
      out.appendChild(el("p", {}, el("a", { cls: "btn ghost", href: "/tx/preview/", text: "Check it anyway" }),
        " ", el("span", { cls: "small muted", text: "Paste the transaction itself: it is graded, and your node says whether it would accept it, and why not." })));
      var again = el("p", { cls: "small muted mplook" });
      if (looking) again.appendChild(document.createTextNode("Still looking… this page checks again every few seconds for five minutes."));
      else {
        again.appendChild(document.createTextNode("Stopped looking. "));
        var b = el("button", { cls: "btn ghost", type: "button", text: "Check again" });
        b.addEventListener("click", function () { lookingSince = Date.now(); shown = null; state = ""; out.textContent = "Looking in your node's mempool…"; if (stop) stop(); stop = watch(look); });
        again.appendChild(b);
        if (stop) { stop(); stop = null; }
      }
      out.appendChild(again);
      if (looking) setTimeout(function () { if (state === "missing" && stop) look(tip); }, 5 * 60000 - (Date.now() - lookingSince) + 50);
    }
    // The page's live region would read the waiting figures out every few seconds: the banners say
    // what matters (role=status), so the region goes.
    out.removeAttribute("aria-live");
    out.textContent = "Looking in your node's mempool…";
    stop = watch(look);
  }

  window.CesspoolMempool = { tx: txState };

  var app = document.getElementById("mpapp");
  if (app && app.getAttribute("data-view") === "tank") tank(app);
  else if (app && app.getAttribute("data-view") === "block") blockPage(app);
  var strip = document.querySelector(".home .strip");
  if (strip) home(strip);
})();
