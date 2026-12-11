/* DARK GHOST — buy page. Chooses a plan and opens Telegram with a ready message. */
(function () {
  "use strict";

  var plans = Array.prototype.slice.call(document.querySelectorAll(".plan"));
  var row = document.getElementById("custom-row");
  var days = document.getElementById("custom-days");
  var go = document.getElementById("buy-go");
  var telegram = go ? go.getAttribute("href") : "";
  var selected = "30-day";

  function message() {
    if (selected === "3-day") return "Hi, I want to buy the $1 3-day key.";
    if (selected === "30-day") return "Hi, I want to buy the $10 30-day key.";
    var n = parseInt((days && days.value) || "0", 10);
    if (!n || n < 1) n = 1;
    return "Hi, I want a custom key plan (" + n + " days). Please tell me the price.";
  }

  function paint() {
    plans.forEach(function (p) {
      var on = p.getAttribute("data-plan") === selected;
      p.classList.toggle("sel", on);
      p.setAttribute("aria-pressed", on ? "true" : "false");
    });
    if (row) row.hidden = selected !== "custom";
    if (go) go.setAttribute("href", telegram + "?text=" + encodeURIComponent(message()));
  }

  plans.forEach(function (p) {
    p.addEventListener("click", function () {
      selected = p.getAttribute("data-plan");
      paint();
    });
  });
  if (days) days.addEventListener("input", paint);
  paint();
})();