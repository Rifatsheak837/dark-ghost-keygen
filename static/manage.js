/* DARK GHOST — manage page. Chooses a package, spends coins on POST /api/buy,
   and reveals the key the server minted. Display only: the server owns the
   balance, the price and the key. */
(function () {
  "use strict";

  var boot = {};
  try { boot = JSON.parse(document.getElementById("boot").textContent); } catch (e) { boot = {}; }

  var pkgs = Array.prototype.slice.call(document.querySelectorAll(".pkg"));
  var go = document.getElementById("buy-go");
  var warn = document.getElementById("buy-msg");
  var congrats = document.getElementById("congrats");
  var cKey = document.getElementById("congrats-key");
  var cSub = document.getElementById("congrats-sub");
  var cValid = document.getElementById("congrats-valid");
  var cLeft = document.getElementById("congrats-left");
  var keysList = document.getElementById("keys-list");
  var keysEmpty = document.getElementById("keys-empty");

  var ERR = {
    plan: "This package is currently unavailable. Please select another package.",
    season: "This session could not be verified. Please earn a new DG Coin on this device.",
    balance: "Insufficient DG Coin balance for this package. Earn more coins to continue.",
    backend: "We could not complete this purchase. No coins were deducted. Please try again.",
    rate: "Too many requests. Please wait a moment and try again."
  };

  var balance = (boot.season && boot.season.balance) || 0;
  var selected = null;
  var congratsLeft = 0;
  var busy = false;

  function fmt(sec) {
    sec = Math.max(0, Math.floor(sec));
    return Math.floor(sec / 60) + ":" + String(sec % 60).padStart(2, "0");
  }

  function paintSelection() {
    pkgs.forEach(function (p) {
      var on = p.getAttribute("data-plan") === selected;
      p.classList.toggle("sel", on);
      p.setAttribute("aria-pressed", on ? "true" : "false");
    });
    if (go) go.disabled = busy || !selected;
  }

  function setBalance(n) {
    balance = Math.max(0, n | 0);
    var el = document.querySelector("[data-dgc-balance]");
    if (el) el.textContent = balance + " DGC";
    pkgs.forEach(function (p) {
      var cost = parseInt(p.getAttribute("data-cost") || "0", 10) || 0;
      p.classList.toggle("poor", cost > balance);
    });
    paintSelection();
  }

  function showWarn(text) {
    if (!warn) return;
    warn.textContent = text;
    warn.hidden = false;
  }

  function hideWarn() {
    if (!warn) return;
    warn.hidden = true;
    warn.textContent = "";
  }

  // ---- copy ---------------------------------------------------------------- #
  function legacyCopy(text, done, fail) {
    try {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      var ok = document.execCommand("copy");
      document.body.removeChild(ta);
      if (ok) done(); else if (fail) fail();
    } catch (e) { if (fail) fail(); }
  }

  function copyText(text, done, fail) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, function () { legacyCopy(text, done, fail); });
    } else {
      legacyCopy(text, done, fail);
    }
  }

  function flashCopy(btn, ok) {
    if (!btn) return;
    var label = btn.getAttribute("data-label");
    if (!label) { label = btn.textContent; btn.setAttribute("data-label", label); }
    btn.textContent = ok ? "Copied" : "Copy failed";
    setTimeout(function () { btn.textContent = label; }, 1400);
  }

  function wireCopy(btn, value) {
    btn.addEventListener("click", function () {
      copyText(value,
        function () { flashCopy(btn, true); },
        function () { flashCopy(btn, false); });
    });
  }

  var copyKeyBtn = document.getElementById("copy-key");
  if (copyKeyBtn) {
    copyKeyBtn.addEventListener("click", function () {
      var value = cKey ? cKey.textContent : "";
      copyText(value,
        function () { flashCopy(copyKeyBtn, true); },
        function () { flashCopy(copyKeyBtn, false); });
    });
  }

  Array.prototype.forEach.call(document.querySelectorAll(".copy"), function (btn) {
    wireCopy(btn, btn.getAttribute("data-copy") || "");
  });

  // ---- "Your keys" list ---------------------------------------------------- #
  function addKeyRow(key, left, plan) {
    if (!keysList) return;
    var row = document.createElement("div");
    row.className = "keyrow";
    row.setAttribute("data-key", key);

    var main = document.createElement("div");
    var kk = document.createElement("div");
    kk.className = "k";
    kk.textContent = key;
    var kt = document.createElement("div");
    kt.className = "t";
    kt.textContent = (plan || "Active") + " \u00b7 active";
    main.appendChild(kk);
    main.appendChild(kt);

    var cl = document.createElement("span");
    cl.className = "cn";
    cl.setAttribute("data-left", String(left));
    cl.textContent = fmt(left);

    var cp = document.createElement("button");
    cp.type = "button";
    cp.className = "copy";
    cp.textContent = "Copy";
    wireCopy(cp, key);

    row.appendChild(main);
    row.appendChild(cl);
    row.appendChild(cp);
    keysList.insertBefore(row, keysList.firstChild);
    if (keysEmpty) keysEmpty.hidden = true;
  }

  function tickKeys() {
    if (!keysList) return;
    Array.prototype.forEach.call(keysList.querySelectorAll(".cn"), function (el) {
      var left = Math.max(0, (parseInt(el.getAttribute("data-left"), 10) || 0) - 1);
      el.setAttribute("data-left", String(left));
      el.textContent = fmt(left);
      if (left === 0) {
        var row = el.closest(".keyrow");
        if (row && row.parentNode) row.parentNode.removeChild(row);
        if (!keysList.querySelector(".keyrow") && keysEmpty) keysEmpty.hidden = false;
      }
    });
  }

  // ---- buy ----------------------------------------------------------------- #
  function buy() {
    if (busy || !selected || !go) return;
    var sel = pkgs.filter(function (p) { return p.getAttribute("data-plan") === selected; })[0];
    var cost = sel ? parseInt(sel.getAttribute("data-cost") || "0", 10) || 0 : 0;
    if (cost > balance) { showWarn(ERR.balance); return; }
    busy = true;
    hideWarn();
    paintSelection();
    go.textContent = "Processing\u2026";
    fetch("/api/buy", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify({ plan: selected })
    }).then(function (r) {
      return r.text().then(function (t) {
        var d = null;
        try { d = JSON.parse(t); } catch (e) {}
        return { ok: r.ok, d: d };
      });
    }).then(function (res) {
      busy = false;
      go.textContent = "Proceed to payment";
      var d = res.d || {};
      if (res.ok && d.ok) { onBought(d); return; }
      paintSelection();
      showWarn(ERR[d.error] || "We could not complete this purchase. Please try again.");
    }).catch(function () {
      busy = false;
      go.textContent = "Proceed to payment";
      paintSelection();
      showWarn("Connection error. Please try again.");
    });
  }

  function onBought(d) {
    var plan = selected || "";
    var hours = plan.replace(/[^0-9]/g, "");
    var left = typeof d.display_left === "number" ? d.display_left : 900;

    if (cKey) cKey.textContent = d.key;
    if (cSub) cSub.textContent = "Your " + plan + " key is ready";
    if (cValid) cValid.textContent = "Valid for " + hours + " hours";
    congratsLeft = left;
    if (cLeft) cLeft.textContent = fmt(left);
    if (congrats) {
      congrats.hidden = false;
      congrats.classList.remove("in");
      void congrats.offsetWidth;
      congrats.classList.add("in");
    }

    addKeyRow(d.key, left, plan);
    setBalance(typeof d.balance === "number" ? d.balance : balance);

    if (congrats && congrats.scrollIntoView) {
      try { congrats.scrollIntoView({ behavior: "smooth", block: "nearest" }); } catch (e) {}
    }
  }

  // ---- selection ----------------------------------------------------------- #
  pkgs.forEach(function (p) {
    p.addEventListener("click", function () {
      selected = p.getAttribute("data-plan");
      hideWarn();
      paintSelection();
    });
  });
  if (go) go.addEventListener("click", buy);

  var initial = pkgs.filter(function (p) { return p.classList.contains("sel"); })[0];
  selected = initial ? initial.getAttribute("data-plan") : null;
  paintSelection();

  setInterval(function () {
    tickKeys();
    if (congrats && !congrats.hidden && cLeft) {
      congratsLeft = Math.max(0, congratsLeft - 1);
      cLeft.textContent = fmt(congratsLeft);
    }
  }, 1000);
})();
