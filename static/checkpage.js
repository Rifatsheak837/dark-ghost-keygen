/* DARK GHOST — the site-wide Cloudflare Turnstile gate.
   Every page is served behind this check; once the server verifies the token
   the visitor is marked human and the page reloads. */
(function () {
  "use strict";

  var boot = {};
  try { boot = JSON.parse(document.getElementById("boot").textContent) || {}; } catch (e) { boot = {}; }
  var KEY = boot.turnstile_site_key || "";
  var box = document.getElementById("cf-box");
  var noteEl = document.querySelector(".check-note");
  var retry = document.getElementById("check-retry");
  var widget = null;

  function note(t) { if (noteEl) noteEl.textContent = t; }

  function render() {
    if (!KEY || !box) return;
    if (!window.turnstile || typeof window.turnstile.render !== "function") {
      setTimeout(render, 300);
      return;
    }
    widget = window.turnstile.render(box, {
      sitekey: KEY,
      action: "dg-verify",
      theme: "dark",
      callback: onToken,
      "expired-callback": function () {},
      "error-callback": function () {}
    });
  }

  function fail() {
    note("Verification did not complete. Please try again.");
    if (retry) retry.hidden = false;
    try { if (widget !== null) window.turnstile.reset(widget); } catch (e) {}
  }

  function onToken(token) {
    if (!token) return;
    note("Verifying\u2026");
    if (retry) retry.hidden = true;
    fetch("/api/human", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify({ token: token })
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) { return { ok: r.ok, d: d }; });
    }).then(function (res) {
      if (res.ok && res.d && res.d.ok) { location.reload(); return; }
      fail();
    }).catch(fail);
  }

  if (retry) {
    retry.addEventListener("click", function () {
      retry.hidden = true;
      note("Complete the check to continue.");
      try { if (widget !== null) window.turnstile.reset(widget); else render(); } catch (e) { render(); }
    });
  }

  render();
})();
