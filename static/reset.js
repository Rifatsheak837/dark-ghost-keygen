/* DARK GHOST — reset page. Clears a key's device binding through the server. */
(function () {
  "use strict";

  var input = document.getElementById("reset-key");
  var btn = document.getElementById("reset-go");
  var out = document.getElementById("reset-msg");
  if (!input || !btn || !out) return;

  var MESSAGES = {
    unknown: "We couldn't find that key. Check it and try again.",
    format: "That doesn't look like a key. Paste it exactly as you got it.",
    rate: "Too many resets from this connection. Wait a while and try again.",
    capped: "This key has reached its reset limit and can't be moved again.",
    backend: "The server couldn't be reached. Try again in a moment.",
    not_configured: "Resets are unavailable right now."
  };

  var hideTimer = null;

  function show(kind, text) {
    out.hidden = false;
    out.className = "resetmsg " + kind;
    while (out.firstChild) out.removeChild(out.firstChild);
    var ic = document.createElement("span");
    ic.className = "resetmsg-ic";
    ic.textContent = kind === "ok" ? "\u2713" : (kind === "err" ? "!" : "\u2022");
    var msg = document.createElement("span");
    msg.textContent = text;
    out.appendChild(ic);
    out.appendChild(msg);
    out.classList.remove("in", "out");
    void out.offsetWidth;
    out.classList.add("in");
    if (hideTimer) clearTimeout(hideTimer);
    if (kind !== "info") {
      hideTimer = setTimeout(function () {
        out.classList.remove("in");
        out.classList.add("out");
        setTimeout(function () {
          out.hidden = true;
          out.classList.remove("out");
        }, 420);
      }, kind === "ok" ? 4200 : 6000);
    }
  }

  function reset() {
    var key = (input.value || "").trim().toUpperCase();
    if (!key) {
      show("err", "Enter your key first.");
      input.focus();
      return;
    }
    btn.disabled = true;
    show("info", "Checking\u2026");
    fetch("/api/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify({ key: key })
    }).then(function (r) {
      return r.text().then(function (t) {
        var d = null;
        try { d = JSON.parse(t); } catch (e) {}
        return { ok: r.ok, d: d };
      });
    }).then(function (res) {
      btn.disabled = false;
      var d = res.d || {};
      if (res.ok && d.ok) {
        var left = (typeof d.remaining === "number")
          ? " " + d.remaining + " reset" + (d.remaining === 1 ? "" : "s") + " left for this key."
          : "";
        if (d.fields && d.fields.length) {
          show("ok", "Device cleared. The key is free to use on a new device." + left);
        } else {
          show("ok", "No device was bound to this key yet \u2014 nothing to clear." + left);
        }
        return;
      }
      if (d.error === "capped") {
        show("err", "This key has already been moved " + (d.limit || 3) + " times \u2014 it can't be reset again.");
        return;
      }
      show("err", MESSAGES[d.error] || "Couldn't reset that key. Try again.");
    }).catch(function () {
      btn.disabled = false;
      show("err", "Network problem. Try again.");
    });
  }

  btn.addEventListener("click", reset);
  input.addEventListener("keydown", function (e) {
    if (e.key === "Enter") reset();
  });
})();