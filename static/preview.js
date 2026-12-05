// Cesspool Pruned: Check a transaction (/tx/preview/). What is pasted goes to this install's own
// checker (tools/preview_server.py), which grades it and asks the node whether it would accept it,
// and broadcasts nothing. The answer is drawn with the transaction page's own renderer (site.js,
// window.CesspoolRender), so a checked transaction reads exactly as a mined one. Everything is built
// with createElement and text nodes.
(function () {
  "use strict";
  var app = document.getElementById("mpapp");
  if (!app || app.getAttribute("data-view") !== "preview") return;
  var form = app.querySelector(".pvform"), area = form.querySelector("textarea"), button = form.querySelector("button");
  var say = form.querySelector(".pvsay"), out = app.querySelector(".pvout"), plumb = app.getAttribute("data-plumb") || "Plumb";
  var catalog = null;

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
  function stamp(text, color) { var s = el("span", { cls: "stamp sm", text: text }); s.style.color = color; return s; }

  // A transaction handed over from the header box comes in the fragment, which no request carries;
  // it is taken out of the address at once.
  if (location.hash.length > 1) {
    try { area.value = decodeURIComponent(location.hash.slice(1)); } catch (e) { area.value = location.hash.slice(1); }
    history.replaceState(null, "", location.pathname);
  }

  function getCatalog() {
    if (!catalog) catalog = fetch("/d/catalog.json").then(function (r) { return r.ok ? r.json() : {}; }).catch(function () { return {}; });
    return catalog;
  }

  function check() {
    var text = area.value.trim();
    out.textContent = "";
    if (!text) { say.textContent = "Paste a transaction first."; return; }
    button.disabled = true;
    say.textContent = "Checking…";
    Promise.all([fetch("/tx/preview/check", {
      method: "POST", cache: "no-store",
      headers: { "Content-Type": "application/json", "X-Cesspool-Preview": "1" },
      body: JSON.stringify({ tx: text })
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) { return { status: r.status, j: j }; });
    }), getCatalog()]).then(function (res) {
      var r = res[0], cat = res[1];
      button.disabled = false;
      if (r.status !== 200) {
        say.textContent = r.j.error || (r.status === 413 ? "That is larger than any transaction a node relays (400 kB)."
          : r.status === 504 ? "The check took too long. Try again in a minute."
          : r.status === 404 || r.status === 405 || r.status === 502
          ? "The checker is not running on this install yet. It starts with the updater, once your node is reachable."
          : "The check failed (" + r.status + "). Try again in a minute.");
        return;
      }
      say.textContent = "";
      draw(r.j, cat);
    }).catch(function () {
      button.disabled = false;
      say.textContent = "This install could not be reached. Try again in a minute.";
    });
  }

  function draw(j, cat) {
    var a = j.accept || {};
    var node = el("div", { cls: "pvnode " + (a.allowed ? "yes" : a.allowed === false ? "no" : "") });
    if (a.allowed) node.appendChild(el("p", {}, el("b", { text: "Your node would accept it." }), " It passes your node's own relay policy as it is set now."));
    else if (a.allowed === false) {
      node.appendChild(el("p", {}, el("b", { text: "Your node would refuse it: " }), el("code", { text: a.reason || "no reason given" }), a.details && a.details !== a.reason ? " (" + a.details + ")" : "", "."));
      if (/already|known/.test(a.reason || "")) node.appendChild(el("p", { cls: "small muted", text: "It is already in your node's mempool or in a block, so there is nothing to accept." }));
      if (/script-verify|signature|witness/i.test(a.reason || "")) node.appendChild(el("p", { cls: "small muted", text: "Is it signed? A signature that is missing or does not match is refused by every node. Its grade below counts only what is there: data can sit in the signatures it still needs." }));
    } else node.appendChild(el("p", { cls: "muted", text: "Your node did not say whether it would accept it: " + (a.reason || "no answer") + "." }));
    if (j.waiting) node.appendChild(el("p", {}, "It is already waiting in your node's mempool: ", el("a", { href: "/tx/" + j.txid, text: "open its page" }), "."));
    out.appendChild(node);
    if (j.missing) {
      var nm = j.missing_n || j.missing.length;
      out.appendChild(el("p", {}, "Your node does not know " + (nm === 1 ? "one of the coins" : num(nm) + " of the coins") +
        " it spends, so there is no fee and no grade. They may be spent already, belong to a transaction your node has not seen, or sit in a block your pruned node no longer keeps."));
      var ul = el("ul", { cls: "small mono" });
      j.missing.slice(0, 20).forEach(function (m) { ul.appendChild(el("li", { text: m })); });
      out.appendChild(ul);
      return;
    }
    var render = window.CesspoolRender, box = el("div", {});
    out.appendChild(box);
    if (!render || !j.rec) return;
    render(box, j.rec, { h: 0, t: 0, pool: "", ps: "" }, cat, plumb);
    var sec = box.querySelector("section.dis");
    if (!sec) return;
    var hd = sec.querySelector(".hd");
    if (hd) hd.insertBefore(stamp("Not sent", "var(--muted)"), hd.firstChild);
    if (j.tier === -1 && hd) hd.insertBefore(stamp("Not checked", "var(--faint)"), hd.children[1] || null);
    var meta = sec.querySelector(".meta");
    var m = el("div", { cls: "meta small" }, el("span", {}, el("b", { text: "Not sent" }), ": checked here, broadcast nowhere"),
      el("span", { text: "Fee " + num(j.fee) + " sat (" + (j.fee / j.vsize).toFixed(1) + " sat/vB)" }),
      el("span", { text: num(j.size) + " B, " + num(j.vsize) + " vB" }));
    if (meta) meta.replaceWith(m);
  }

  form.addEventListener("submit", function (e) { e.preventDefault(); check(); });
  // a transaction that came in the address is filled in, not checked: a link from anywhere must not
  // set this install's node to work on someone else's choice
  if (area.value) say.textContent = "Press Check to check it.";
})();
