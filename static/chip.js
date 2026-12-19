/* DARK GHOST — balance chip + dashboard popover.

   The chip is a button (not a link). It toggles a small dashboard panel that
   mirrors a coin dashboard: the balance, the masked season tag and the coin
   timer. With no live season the timer sits idle at 15:00 and says it starts
   when the next coin lands; with a live season it counts the remaining mm:ss
   down (and turns "hot" in the last two minutes).

   The balance itself is server-rendered (and refreshed by app.js/manage.js);
   this only mirrors it into the panel and drives the countdown. */
(function () {
  "use strict";

  var chip = document.querySelector("[data-dgc-chip]");
  if (!chip) return;

  var wrap = chip.closest(".chipwrap") || chip.parentNode || chip;
  var pop = document.querySelector("[data-dgc-pop]");

  var boot = {};
  try {
    var bootEl = document.getElementById("boot");
    if (bootEl) boot = JSON.parse(bootEl.textContent) || {};
  } catch (e) { boot = {}; }
  var season = boot.season || {};

  var leftEl = chip.querySelector("[data-dgc-left]");
  var chipBal = chip.querySelector("[data-dgc-balance]");
  var panelBal = pop ? pop.querySelector("[data-dgc-panelbal]") : null;
  var tagEl = pop ? pop.querySelector("[data-dgc-tag]") : null;
  var timerEl = pop ? pop.querySelector("[data-dgc-timer]") : null;
  var noteEl = pop ? pop.querySelector("[data-dgc-note]") : null;

  // Seconds until the season (and its balance) expires. Falls back to the
  // server-rendered attribute, then to boot.season, then to "no season".
  var left = parseInt(chip.getAttribute("data-left") || "", 10);
  if (isNaN(left)) left = typeof season.left === "number" ? season.left : 0;
  left = Math.max(0, left || 0);

  var tag = (chip.getAttribute("data-tag") || season.tag || "").toString();
  var persistent = chip.getAttribute("data-persistent") === "1" || season.persistent === true;

  // The idle timer shows the full season window (SEASON_TTL_SECONDS = 15:00).
  var IDLE = 900;
  var open = false;

  function fmt(sec) {
    sec = Math.max(0, Math.floor(sec));
    return Math.floor(sec / 60) + ":" + String(sec % 60).padStart(2, "0");
  }

  function active() { return left > 0; }

  function paint() {
    if (chipBal && panelBal) panelBal.textContent = chipBal.textContent;
    if (tagEl && tag) tagEl.textContent = "#" + tag;
    if (persistent) {
      // Telegram wallet: the balance never expires, so there is no countdown.
      if (leftEl) leftEl.textContent = "";
      chip.classList.remove("hot");
      if (timerEl) {
        timerEl.textContent = "Saved";
        timerEl.classList.add("idle");
      }
      if (noteEl) {
        noteEl.hidden = false;
        noteEl.textContent = "Saved in your Telegram wallet.";
      }
      return;
    }
    if (leftEl) leftEl.textContent = fmt(left);
    chip.classList.toggle("hot", active() && left <= 120);
    if (timerEl) {
      timerEl.textContent = active() ? fmt(left) : fmt(IDLE);
      timerEl.classList.toggle("idle", !active());
    }
    if (noteEl) noteEl.hidden = active();
  }

  function setOpen(next) {
    open = !!next;
    chip.setAttribute("aria-expanded", open ? "true" : "false");
    if (pop) pop.classList.toggle("open", open);
  }

  chip.addEventListener("click", function (e) {
    // Keep this click from reaching the document handler and closing us again.
    e.stopPropagation();
    setOpen(!open);
  });

  document.addEventListener("click", function (e) {
    if (open && !wrap.contains(e.target)) setOpen(false);
  });

  document.addEventListener("keydown", function (e) {
    if (open && (e.key === "Escape" || e.key === "Esc")) {
      setOpen(false);
      if (chip.focus) chip.focus();
    }
  });

  paint();
  // Always tick: the countdown runs only with a live season, but the panel also
  // mirrors a balance that app.js/manage.js may have changed after a purchase.
  setInterval(function () {
    if (active()) left = Math.max(0, left - 1);
    paint();
  }, 1000);
})();
