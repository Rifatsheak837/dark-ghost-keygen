/* DARK GHOST — client. Display only: the server owns every key and rule. */
(function () {
  "use strict";

  var boot = {};
  try { boot = JSON.parse(document.getElementById("boot").textContent); } catch (e) { boot = {}; }
  var state = boot.state || {};
  var $ = function (s) { return document.querySelector(s); };

  var TURNSTILE_KEY = boot.turnstile_site_key || "";
  var humanOK = !!boot.human || !TURNSTILE_KEY;
  var tsWidget = null;
  var tsToken = "";
  var pendingStart = false;

  var views = {
    idle: $("#view-idle"),
    waiting: $("#view-waiting"),
    success: $("#view-success"),
    error: $("#view-error"),
    blocked: $("#view-blocked")
  };
  function show(name) {
    Object.keys(views).forEach(function (k) {
      if (views[k]) views[k].classList.toggle("active", k === name);
    });
  }

  var ERR = {
    unconfirmed: "The sponsored step could not be confirmed. Please complete the full step and allow the page to return automatically.",
    used: "This link has already been used. Please start a new session.",
    expired: "This link has expired. Please start a new session.",
    invalid: "This return could not be verified. Please start again.",
    "return": "Please complete the sponsored step and allow it to return you here automatically.",
    limit: "You have reached the daily limit. Access from this connection is temporarily restricted.",
    not_configured: "This service is temporarily unavailable. Please try again later.",
    shortener: "The sponsored link is temporarily unavailable. Please try again.",
    cooldown: "Too many attempts. Please wait a few minutes and try again.",
    backend: "We could not complete that request. Please try again.",
    turnstile: "Please complete the security verification to continue."
  };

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

  // A coin just landed (credited true) or a repeat sponsor paid nothing
  // (credited false). Shown once; "Continue" returns to the idle screen.
  function renderSuccess(credited) {
    show("success");
    if (credited === false) {
      if ($("#success-title")) $("#success-title").textContent = "No DG Coin this time";
      if ($("#success-msg")) $("#success-msg").textContent = "You already earned this sponsor. Complete a different sponsor to earn more.";
    }
  }

  // Paint the season into the balance chip when a page provides one; the
  // countdown itself lives with the chip (the dashboard popover in chip.js).
  function renderSeason() {
    var season = boot.season || {};
    var balance = document.querySelector("[data-dgc-balance]");
    if (balance) balance.textContent = (season.balance || 0) + " DGC";
    if (balance && season.left) balance.title = fmtClock(season.left) + " left";
    // The masked season tag is shown in the chip's dashboard popover.
    if (season.tag) {
      var chip = document.querySelector("[data-dgc-chip]");
      if (chip) chip.setAttribute("data-tag", season.tag);
      var tagEl = document.querySelector("[data-dgc-tag]");
      if (tagEl) tagEl.textContent = "#" + season.tag;
    }
  }

  // The fixed protection note (``#err-msg``) is the mandated failure copy and
  // must stay visible. A reason-specific detail goes in its own element so it
  // can never replace that note.
  function renderError(reason) {
    var detail = $("#err-detail");
    if (detail) {
      detail.textContent = ERR[reason] || ERR.expired;
      detail.hidden = false;
    }
    show("error");
  }

  function note(text) {
    var el = document.querySelector(".check-note");
    if (el) el.textContent = text;
  }

  function retryBtn(show) {
    var b = $("#check-retry");
    if (b) b.hidden = !show;
  }

  function renderTurnstile() {
    if (!TURNSTILE_KEY) return;
    var el = $("#cf-box");
    if (!el) return;
    // A plain <div id="turnstile"> would otherwise shadow the real global.
    if (!window.turnstile || typeof window.turnstile.render !== "function") {
      setTimeout(renderTurnstile, 300);
      return;
    }
    if (tsWidget !== null) { try { window.turnstile.reset(tsWidget); } catch (e) {} return; }
    tsWidget = window.turnstile.render(el, {
      sitekey: TURNSTILE_KEY,
      action: "dg-verify",
      theme: "dark",
      callback: onToken,
      "expired-callback": function () { tsToken = ""; humanOK = false; },
      "error-callback": function () { tsToken = ""; humanOK = false; }
    });
  }

  function onToken(token) {
    if (!token) return;
    tsToken = token;
    verifyHuman(token);
  }

  // The page only opens once the server has checked the token with Cloudflare.
  function verifyHuman(token) {
    note("Verifying\u2026");
    retryBtn(false);
    fetch("/api/human", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify({ token: token })
    }).then(function (r) {
      return r.text().then(function (t) {
        var d = null;
        try { d = JSON.parse(t); } catch (e) {}
        return { ok: r.ok, d: d };
      });
    }).then(function (res) {
      if (res.ok && res.d && res.d.ok) {
        humanOK = true;
        note("Complete the check to continue.");
        retryBtn(false);
        var c = $("#check"); if (c) c.hidden = true;
        maybeShowWelcome();
        if (pendingStart) { pendingStart = false; doStart(); }
        return;
      }
      checkFailed();
    }).catch(checkFailed);
  }

  function checkFailed() {
    tsToken = "";
    humanOK = false;
    note("Verification did not complete. Please try again.");
    retryBtn(true);
  }

  function retryCheck() {
    tsToken = "";
    humanOK = false;
    retryBtn(false);
    note("Complete the check to continue.");
    if (tsWidget !== null) {
      try { window.turnstile.reset(tsWidget); } catch (e) { renderTurnstile(); }
    } else {
      renderTurnstile();
    }
  }

  function showCheck() {
    note("Complete the check to continue.");
    retryBtn(false);
    var c = $("#check"); if (c) c.hidden = false;
    renderTurnstile();
  }

  function doStart() {
    var btn = $("#continue");
    if (btn) btn.disabled = true;
    var payload = {};
    if (TURNSTILE_KEY && tsToken) payload.token = tsToken;
    fetch("/api/start", {
      method: "POST",
      headers: { "Accept": "application/json", "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    })
      .then(function (r) { return r.json().then(function (d) { return { r: r, d: d }; }); })
      .then(function (res) {
        var d = res.d || {};
        if (res.r.ok && d.ok) { location.href = d.url; return; }
        if (btn) btn.disabled = false;
        if (d.error === "turnstile") { tsToken = ""; humanOK = false; pendingStart = true; showCheck(); return; }
        if (d.error === "cooldown" || d.error === "blocked") {
          show("blocked"); startBlockClock(d.retry_after || 300); return;
        }
        renderError(d.error);
      })
      .catch(function () { if (btn) btn.disabled = false; renderError("shortener"); });
  }

  function maybeShowWelcome() {
    var modal = document.getElementById("welcome");
    if (!modal || !humanOK) return;
    var key = "dg_welcome_v1";
    try { if (sessionStorage.getItem(key)) return; } catch (e) {}
    if (!modal.hidden) return;
    modal.hidden = false;
    modal.setAttribute("aria-hidden", "false");
    document.body.classList.add("welcome-open");
    var first = modal.querySelector(".welcome-link");
    if (first) { try { first.focus({ preventScroll: true }); } catch (e) { first.focus(); } }
    function close() {
      modal.hidden = true;
      modal.setAttribute("aria-hidden", "true");
      document.body.classList.remove("welcome-open");
      try { sessionStorage.setItem(key, "1"); } catch (e) {}
    }
    Array.prototype.forEach.call(modal.querySelectorAll("[data-welcome-close]"), function (el) {
      el.addEventListener("click", close);
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && !modal.hidden) close();
    });
  }

  function init() {
    var mode = boot.mode || "idle";
    if ($("#continue")) $("#continue").addEventListener("click", doStart);
    if ($("#retry")) $("#retry").addEventListener("click", function () { location.href = "/"; });
    if ($("#success-continue")) $("#success-continue").addEventListener("click", function () { show("idle"); });
    if ($("#check-retry")) $("#check-retry").addEventListener("click", retryCheck);
    renderSeason();
    if (mode === "success") renderSuccess(boot.credited);
    else if (mode === "error") renderError(boot.reason);
    else show("idle");

    if (TURNSTILE_KEY && !humanOK) showCheck();
    else maybeShowWelcome();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
