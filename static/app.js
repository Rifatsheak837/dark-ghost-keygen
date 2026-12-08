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
    unconfirmed: "You returned too quickly, so the sponsored step could not be confirmed. Complete the full step and let the page bring you back on its own.",
    used: "This link was already used. Start again to generate a new key.",
    expired: "This link expired. Start again to generate a new key.",
    invalid: "This request came from a different browser than the one that started. Start again in the same browser.",
    limit: "You have reached the daily limit. Access from this connection is locked for a while."
  };

  /* ---- matrix rain -------------------------------------------------------- */
  (function rain() {
    var c = $("#rain"); if (!c || !c.getContext) return;
    var ctx = c.getContext("2d");
    var chars = "DARKGHOST0123456789ABCDEF".split("");
    var cols, drops, dpr = Math.min(window.devicePixelRatio || 1, 2);
    function size() {
      c.width = Math.floor(window.innerWidth * dpr);
      c.height = Math.floor(window.innerHeight * dpr);
      cols = Math.ceil(window.innerWidth / 16);
      drops = new Array(cols).fill(0).map(function () { return Math.random() * -40; });
    }
    size();
    window.addEventListener("resize", size);
    ctx.scale(dpr, dpr);
    function tick() {
      ctx.fillStyle = "rgba(5,7,10,0.09)";
      ctx.fillRect(0, 0, window.innerWidth, window.innerHeight);
      ctx.font = "15px 'IBM Plex Mono', monospace";
      for (var i = 0; i < cols; i++) {
        var t = chars[(Math.random() * chars.length) | 0];
        var x = i * 16, y = drops[i] * 18;
        ctx.fillStyle = Math.random() < 0.06 ? "rgba(180,255,210,0.85)" : "rgba(0,255,65,0.55)";
        ctx.fillText(t, x, y);
        if (y > window.innerHeight && Math.random() > 0.975) drops[i] = 0;
        drops[i] += 0.6;
      }
      requestAnimationFrame(tick);
    }
    tick();
  })();

  /* ---- formatting --------------------------------------------------------- */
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
    var m = Math.floor(sec / 60), s = sec % 60;
    return m + ":" + String(s).padStart(2, "0");
  }

  /* ---- hud ---------------------------------------------------------------- */
  var resetLeft = state.reset_in || 0;
  function paintHud() {
    if ($("#hud-ip")) $("#hud-ip").textContent = state.ip || "—";
    if ($("#hud-used")) $("#hud-used").textContent = (state.used != null ? state.used : "—") + " / " + (state.limit != null ? state.limit : "—");
    if ($("#hud-reset")) $("#hud-reset").textContent = state.ip ? fmtSpan(resetLeft) : "—";
  }
  paintHud();

  /* ---- timers ------------------------------------------------------------- */
  var timers = [];
  function clearTimers() { timers.forEach(clearInterval); timers = []; }

  function startResetClock() {
    if (state.ip == null) return;
    var t = setInterval(function () {
      resetLeft = Math.max(0, resetLeft - 1);
      paintHud();
      if (resetLeft === 0) { clearInterval(t); refreshState(); }
    }, 1000);
    timers.push(t);
  }

  function startBlockClock(seconds) {
    var left = Math.max(0, Math.floor(seconds));
    function paint() { if ($("#block-timer")) $("#block-timer").textContent = fmtClock(left); }
    paint();
    var t = setInterval(function () {
      left = Math.max(0, left - 1);
      paint();
      if (left === 0) { clearInterval(t); location.reload(); }
    }, 1000);
    timers.push(t);
  }

  /* ---- result view -------------------------------------------------------- */
  function decode(el, final) {
    var lockAt = 0, start = performance.now(), dur = 1100;
    function frame(now) {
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
    }
    requestAnimationFrame(frame);
  }

  function renderResult(key, keyLeft, revealLeft) {
    show("result");
    var el = $("#key");
    if (el) decode(el, key);

    var kl = Math.max(0, keyLeft || 0);
    var rl = Math.max(0, revealLeft || 0);
    function paint() {
      if ($("#m-valid")) $("#m-valid").textContent = fmtSpan(kl);
      if ($("#m-reveal")) $("#m-reveal").textContent = fmtClock(rl);
    }
    paint();
    var t = setInterval(function () {
      kl = Math.max(0, kl - 1); rl = Math.max(0, rl - 1); paint();
      if (rl === 0) { clearInterval(t); location.href = "/"; }
    }, 1000);
    timers.push(t);

    var copy = $("#copy");
    if (copy) copy.addEventListener("click", function () {
      var done = function () { copy.textContent = "Copied"; setTimeout(function () { copy.textContent = "Copy key"; }, 1600); };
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

  /* ---- start / continue --------------------------------------------------- */
  function renderError(reason) {
    var msg = ERR[reason] || "The sponsored step could not be confirmed. Complete the full step and return.";
    if ($("#err-msg")) $("#err-msg").textContent = msg;
    var head = $("#view-error .panel-head");
    if (head) head.innerHTML = '<span class="dot red"></span>' + (reason === "unconfirmed" ? "COULDN\u2019T CONFIRM" : "TRY AGAIN");
    show("error");
  }

  function doStart() {
    var btn = $("#continue");
    if (btn) { btn.disabled = true; }
    fetch("/api/start", { method: "POST", headers: { "Accept": "application/json" } })
      .then(function (r) { return r.json().then(function (d) { return { r: r, d: d }; }); })
      .then(function (res) {
        var d = res.d || {};
        if (res.r.ok && d.ok) {
          show("waiting");
          setTimeout(function () { location.href = d.url; }, 500);
          return;
        }
        if (btn) btn.disabled = false;
        if (d.error === "blocked") { show("blocked"); startBlockClock(d.retry_after || 3600); return; }
        renderError(d.error === "shortener" ? "unconfirmed" : d.error);
      })
      .catch(function () {
        if (btn) btn.disabled = false;
        renderError("expired");
      });
  }

  /* ---- state refresh ------------------------------------------------------ */
  function refreshState() {
    return fetch("/api/state", { headers: { "Accept": "application/json" } })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d && d.state) { state = d.state; resetLeft = state.reset_in || 0; paintHud(); }
        return d;
      }).catch(function () {});
  }

  /* ---- boot --------------------------------------------------------------- */
  function init() {
    var mode = boot.mode || "idle";

    if ($("#continue")) $("#continue").addEventListener("click", doStart);
    if ($("#retry")) $("#retry").addEventListener("click", function () { location.href = "/"; });

    if (mode === "result" && boot.key) {
      renderResult(boot.key, boot.key_left, boot.reveal_left);
    } else if (mode === "error") {
      renderError(boot.reason);
    } else {
      show("idle");
    }

    startResetClock();
    setInterval(refreshState, 20000);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
