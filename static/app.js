/* DARK GHOST — client. Display only: the server owns every key and rule. */
(function () {
  "use strict";

  var boot = {};
  try { boot = JSON.parse(document.getElementById("boot").textContent); } catch (e) { boot = {}; }
  var state = boot.state || {};
  var ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ";
  var $ = function (s) { return document.querySelector(s); };

  var views = {
    idle: $("#view-idle"),
    waiting: $("#view-waiting"),
    result: $("#view-result"),
    error: $("#view-error"),
    blocked: $("#view-blocked")
  };
  function show(name) {
    Object.keys(views).forEach(function (k) {
      if (views[k]) views[k].classList.toggle("active", k === name);
    });
  }

  var ERR = {
    unconfirmed: "You came back too quickly, so the sponsored step couldn\u2019t be confirmed. Complete the full step and let the page return here on its own.",
    used: "That link was already used. Start again for a new key.",
    expired: "That link expired. Start again for a new key.",
    invalid: "This came from a different browser than the one that started. Start again in the same browser.",
    limit: "You reached the daily limit. Access from this connection is locked for a while.",
    not_configured: "No sponsored link is configured yet.",
    shortener: "The sponsored link is temporarily unavailable. Try again."
  };

  function fmtSpan(sec) {
    sec = Math.max(0, Math.floor(sec));
    var d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
    if (d > 0) return d + "d " + h + "h";
    if (h > 0) return h + "h " + m + "m";
    if (m > 0) return m + "m " + String(s).padStart(2, "0") + "s";
    return s + "s";
  }
  function fmtClock(sec) {
    sec = Math.max(0, Math.floor(sec));
    return Math.floor(sec / 60) + ":" + String(sec % 60).padStart(2, "0");
  }

  var timers = [];
  function track(t) { timers.push(t); return t; }

  function startBlockClock(seconds) {
    var left = Math.max(0, Math.floor(seconds));
    var el = $("#block-timer");
    var paint = function () { if (el) el.textContent = fmtClock(left); };
    paint();
    track(setInterval(function () {
      left = Math.max(0, left - 1);
      paint();
      if (left === 0) location.reload();
    }, 1000));
  }

  function decode(el, final) {
    var start = performance.now(), dur = 1000;
    (function frame(now) {
      var p = Math.min(1, (now - start) / dur);
      var lock = Math.floor(p * final.length);
      var out = "";
      for (var i = 0; i < final.length; i++) {
        var ch = final[i];
        if (ch === "-") { out += "-"; continue; }
        out += i < lock ? ch : ALPHABET[(Math.random() * ALPHABET.length) | 0];
      }
      el.textContent = out;
      if (p < 1) requestAnimationFrame(frame); else el.textContent = final;
    })(performance.now());
  }

  function renderResult(key, keyLeft, revealLeft) {
    show("result");
    if ($("#key")) decode($("#key"), key);
    var kl = Math.max(0, keyLeft || 0), rl = Math.max(0, revealLeft || 0);
    var paint = function () {
      if ($("#m-valid")) $("#m-valid").textContent = fmtSpan(kl);
      if ($("#m-reveal")) $("#m-reveal").textContent = fmtClock(rl);
    };
    paint();
    track(setInterval(function () {
      kl = Math.max(0, kl - 1); rl = Math.max(0, rl - 1); paint();
      if (rl === 0) location.href = "/";
    }, 1000));

    var copy = $("#copy");
    if (copy) copy.addEventListener("click", function () {
      var done = function () { copy.textContent = "Copied"; setTimeout(function () { copy.textContent = "Copy key"; }, 1500); };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(key).then(done, function () { fallback(key, done); });
      } else { fallback(key, done); }
    });
  }
  function fallback(text, done) {
    var ta = document.createElement("textarea");
    ta.value = text; ta.setAttribute("readonly", ""); ta.style.position = "absolute"; ta.style.left = "-9999px";
    document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); done(); } catch (e) {}
    document.body.removeChild(ta);
  }

  function renderError(reason) {
    if ($("#err-msg")) $("#err-msg").textContent = ERR[reason] || ERR.expired;
    show("error");
  }

  function doStart() {
    var btn = $("#continue");
    if (btn) btn.disabled = true;
    fetch("/api/start", { method: "POST", headers: { "Accept": "application/json" } })
      .then(function (r) { return r.json().then(function (d) { return { r: r, d: d }; }); })
      .then(function (res) {
        var d = res.d || {};
        if (res.r.ok && d.ok) { show("waiting"); setTimeout(function () { location.href = d.url; }, 450); return; }
        if (btn) btn.disabled = false;
        if (d.error === "blocked") { show("blocked"); startBlockClock(d.retry_after || 3600); return; }
        renderError(d.error);
      })
      .catch(function () { if (btn) btn.disabled = false; renderError("shortener"); });
  }

  function init() {
    var mode = boot.mode || "idle";
    if ($("#continue")) $("#continue").addEventListener("click", doStart);
    if ($("#retry")) $("#retry").addEventListener("click", function () { location.href = "/"; });
    if (mode === "result" && boot.key) renderResult(boot.key, boot.key_left, boot.reveal_left);
    else if (mode === "error") renderError(boot.reason);
    else show("idle");
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
