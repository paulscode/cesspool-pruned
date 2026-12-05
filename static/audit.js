// Cesspool Pruned: the block audit. For each block mined while this install followed the mempool,
// cesspool/mempool.py kept the node's own template from just before it and compared the two:
// what the miner added that the node's template did not have (and whether the node had it at all),
// and what the template had that the block left out. This script shows that on the block page, and
// sums it up on a pool's page and on Past the Defaults. Files: /d/m/audit/<height>.json and
// /d/m/audit/index.json. Everything is built with createElement and text nodes.
(function () {
  "use strict";
  var TIER = { 0: ["Normal", "var(--ok)"], 1: ["Gray water", "var(--gray)"], 2: ["Sewage", "var(--sewage)"], "-1": ["Not graded", "var(--faint)"] };
  // index rows: [height, in template, in block, in both, added, added sewage, not in the mempool, that and sewage, left out, left out sewage, pool]
  var H = 0, TMPL = 1, BLK = 2, BOTH = 3, ADDED = 4, ADDED_SEW = 5, NEVER = 6, NEVER_SEW = 7, LEFT = 8, LEFT_SEW = 9, POOL = 10;
  var HAD = { 0: "no", 1: "yes, before its template", 2: "arrived after its template" };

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
  function num(x) { return Number(x).toLocaleString("en-US"); }
  function plural(k, word, many) { return num(k) + " " + (k === 1 ? word : (many || word + "s")); }
  function pct(x) { return (100 * x).toFixed(x >= 0.995 || x < 0.1 ? 1 : 0) + "%"; }
  function getJSON(url) {
    return fetch(url, { cache: "no-store" }).then(function (r) { if (r.status === 404) return null; if (!r.ok) throw new Error(r.status); return r.json(); });
  }
  function stamp(t) { var x = TIER[t] || TIER[-1], s = el("span", { cls: "stamp sm", text: x[0] }); s.style.color = x[1]; return s; }
  function short(id) { return id.slice(0, 10) + "…" + id.slice(-6); }
  function match(r) { return r[TMPL] ? r[BOTH] / r[TMPL] : 1; }

  // "Matched 97% of what your node would have mined. Added 41 transactions your node never saw, 38 of them sewage."
  function sentence(a) {
    var c = a.counts, words = a.tmpl ? "Matched " + pct(a.both / a.tmpl) + " of what your node would have mined (" + plural(a.both, "transaction") + " of " + num(a.tmpl) + "). "
      : "Your node's template held no transactions. ";
    if (c.added) {
      words += "Added " + plural(c.added, "transaction") + " your node's template did not have";
      words += c.never ? ", " + num(c.never) + " of them not in your node's mempool seconds before" + (c.never_sewage ? " (" + num(c.never_sewage) + " sewage)" : "") : "";
      words += c.late ? ", " + num(c.late) + " too new for its template" : "";
      words += c.added_sewage ? "; " + num(c.added_sewage) + " of the " + num(c.added) + " are sewage. " : ". ";
    } else words += "Added nothing your node's template did not have. ";
    words += c.left ? "Left out " + plural(c.left, "transaction") + " your node would have put in" + (c.left_sewage ? ", " + num(c.left_sewage) + " of them sewage" : "") + "." : "Left nothing out.";
    return words;
  }

  function list(rows, had) {
    var t = el("table", {}, el("tr", {}, el("th", { text: "Transaction" }), el("th", { text: "Grade" }), had ? el("th", { text: "In your node's mempool" }) : null));
    rows.forEach(function (r) {
      t.appendChild(el("tr", {}, el("td", {}, el("a", { cls: "mono", href: "/tx/" + r[0], text: short(r[0]) })), el("td", {}, stamp(r[1])),
        had ? el("td", { text: HAD[r[2]] || "" }) : null));
    });
    return el("div", { cls: "tw" }, t);
  }

  function blockPage(h, legend) {
    Promise.all([getJSON("/d/m/audit/" + h + ".json"), getJSON("/d/m/audit/index.json"), getJSON("/api/v1/block/" + h + ".json").catch(function () { return null; })]).then(function (r) {
      var a = r[0], idx = r[1], api = r[2];
      if (a && api && api.hash && a.hash !== api.hash) a = null;  // the audit of a block a reorg replaced
      if (!a && !(idx && idx.length && h >= idx[0][H])) return;  // older than every audit: nothing to say
      var sec = el("section", { cls: "audit" }, el("h2", { text: "Audit" }));
      if (!a) {
        var newest = idx[idx.length - 1][H];
        sec.appendChild(el("p", { cls: "muted", text: h > newest && h - newest <= 3
          ? "The audit of this block is written once cesspool has graded it, within a few minutes of it being mined."
          : "No audit for this block: this install was not following your node's mempool when it was mined, or had no fresh template from your node just before it." }));
      } else {
        sec.appendChild(el("p", { style: "max-width:75ch", text: sentence(a) }));
        sec.appendChild(el("p", { cls: "small muted", style: "max-width:75ch", text: "Compared with the block your node itself was building (getblocktemplate) seconds before this one was found. What a miner adds that a filtering node never had is how sewage the node refuses still gets mined." }));
        if (a.graded === false) sec.appendChild(el("p", { cls: "small muted", text: "This block was not graded here within an hour of it being mined, so what the miner added is listed without grades." }));
        if (a.added.length) sec.appendChild(el("details", {}, el("summary", { text: "Added by the miner (" + num(a.counts.added) + ")" }), list(a.added, true),
          a.counts.added > a.added.length ? el("p", { cls: "small muted", text: "The first " + num(a.added.length) + " shown." }) : null));
        if (a.left.length) sec.appendChild(el("details", {}, el("summary", { text: "In your node's template, left out (" + num(a.counts.left) + ")" }), list(a.left, false),
          a.counts.left > a.left.length ? el("p", { cls: "small muted", text: "The first " + num(a.left.length) + " shown." }) : null));
      }
      legend.insertAdjacentElement("afterend", sec);
    }).catch(function () {});
  }

  function poolPage(main, slug) {
    getJSON("/d/m/audit/index.json").then(function (idx) {
      if (!idx) return;
      var mine = idx.filter(function (r) { return r[POOL] === slug; });
      if (!mine.length) return;
      var both = 0, tmpl = 0, never = 0, neverSew = 0;
      mine.forEach(function (r) { both += r[BOTH]; tmpl += r[TMPL]; never += r[NEVER]; neverSew += r[NEVER_SEW]; });
      var sec = el("section", { cls: "audit panel" }, el("div", { cls: "kicker", text: "Audited by your node" }),
        el("p", { style: "margin:0" }, plural(mine.length, "of its blocks was", "of its blocks were") + " mined while this install followed your node's mempool. "
          + "They matched " + pct(tmpl ? both / tmpl : 1) + " of what your node would have mined, and added " + plural(never, "transaction") + " your node did not have"
          + (neverSew ? ", " + num(neverSew) + " of them sewage." : ".")));
      var first = main.querySelector("h2");
      if (first) first.insertAdjacentElement("beforebegin", sec); else main.appendChild(sec);
    }).catch(function () {});
  }

  function pastPage(main) {
    getJSON("/d/m/audit/index.json").then(function (idx) {
      if (!idx || !idx.length) return;
      var rows = idx.filter(function (r) { return r[NEVER_SEW] > 0; }).reverse().slice(0, 50);
      var sec = el("section", { cls: "audit" }, el("h3", { text: "Sewage your node never saw, mined anyway" }),
        el("p", { cls: "small", style: "max-width:75ch", text: "For " + plural(idx.length, "block") + " mined while this install followed your node's mempool, the sewage the miner put in that was not in your node's mempool seconds before: what filtering keeps out of a node, and a miner adds all the same." }));
      if (!rows.length) sec.appendChild(el("p", { cls: "muted", text: "None so far." }));
      else {
        var t = el("table", {}, el("tr", {}, el("th", { text: "Block" }), el("th", { cls: "r", text: "Sewage your node never had" }), el("th", { cls: "r", text: "Added in all" }), el("th", { cls: "r", text: "Matched your node's template" })));
        rows.forEach(function (r) {
          t.appendChild(el("tr", {}, el("td", {}, el("a", { href: "/block/" + r[H] + "/", text: String(r[H]) })), el("td", { cls: "r num", text: num(r[NEVER_SEW]) }),
            el("td", { cls: "r num", text: num(r[ADDED]) }), el("td", { cls: "r num", text: pct(match(r)) })));
        });
        sec.appendChild(el("div", { cls: "tw" }, t));
      }
      var tiles = main.querySelector(".tiles");
      if (tiles) tiles.insertAdjacentElement("afterend", sec); else main.appendChild(sec);
    }).catch(function () {});
  }

  var path = location.pathname, main = document.querySelector("main");
  var bm = /^\/block\/(\d+)\/$/.exec(path), legend = document.querySelector(".legend");
  if (bm && legend) blockPage(parseInt(bm[1], 10), legend);
  else if (/^\/pool\/([^/]+)\/$/.test(path) && main) poolPage(main, decodeURIComponent(/^\/pool\/([^/]+)\/$/.exec(path)[1]));
  else if (path === "/past-defaults/" && main) pastPage(main);
})();
