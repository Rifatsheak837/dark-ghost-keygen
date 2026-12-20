/* Darkghost Admin — small interactions only. The server owns all rules. */
(function () {
  "use strict";

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  /* countdown ------------------------------------------------------- */
  function pad(n) { return String(n).padStart(2, "0"); }
  $$("[data-countdown]").forEach(function (el) {
    var target = Number(el.getAttribute("data-countdown")) * 1000;
    function tick() {
      var left = Math.max(0, target - Date.now());
      var s = Math.floor(left / 1000);
      el.textContent = pad(Math.floor(s / 3600)) + "h " + pad(Math.floor((s % 3600) / 60)) + "m " + pad(s % 60) + "s";
    }
    tick();
    setInterval(tick, 1000);
  });

  /* copy ------------------------------------------------------------ */
  $$("[data-copy]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var text = btn.getAttribute("data-copy");
      var done = function () {
        var old = btn.textContent;
        btn.textContent = "✓";
        setTimeout(function () { btn.textContent = old; }, 1200);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done, done);
      } else {
        var ta = document.createElement("textarea");
        ta.value = text;
        document.body.appendChild(ta);
        ta.select();
        try { document.execCommand("copy"); } catch (e) {}
        document.body.removeChild(ta);
        done();
      }
    });
  });

  /* table filter ---------------------------------------------------- */
  function wireFilter(searchId, filterId, tableId, emptyId) {
    var search = $(searchId), filter = $(filterId), table = $(tableId), empty = $(emptyId);
    if (!search || !table) return;
    var rows = $$("tbody tr", table);
    function apply() {
      var q = search.value.trim().toLowerCase();
      var f = filter ? filter.value : "";
      var shown = 0;
      rows.forEach(function (row) {
        var okQ = !q || (row.getAttribute("data-search") || "").indexOf(q) !== -1;
        var okF = !f || row.getAttribute("data-status") === f;
        var show = okQ && okF;
        row.hidden = !show;
        if (show) shown++;
      });
      if (empty) empty.hidden = shown !== 0;
    }
    search.addEventListener("input", apply);
    if (filter) filter.addEventListener("change", apply);
  }
  wireFilter("#key-search", "#key-filter", "#keys-table", "#keys-empty");
  wireFilter("#rec-search", "#rec-filter", "#records-table", "#records-empty");
  wireFilter("#act-search", "#act-filter", "#activity-table", "#activity-empty");

  /* new key form ---------------------------------------------------- */
  var form = $("#new-key-form");
  if (form) {
    var perDay = Number(form.getAttribute("data-price-per-day")) || 10;
    var minPrice = Number(form.getAttribute("data-min-price")) || 10;
    var balance = Number(form.getAttribute("data-balance")) || 0;
    var unlimited = form.getAttribute("data-unlimited") === "1";
    var valueInput = $("#value-input");
    var devicesInput = $("#devices-input");
    var costOut = $("#cost-preview");
    var expOut = $("#expires-preview");
    var afterOut = $("#after-preview");
    var devicesOut = $("#devices-preview");
    var hintOut = $("#validity-hint");

    function money(v) {
      var s = (Math.round(v * 100) / 100).toFixed(2).replace(/\.00$/, "").replace(/(\.\d)0$/, "$1");
      return "₹" + s;
    }
    function currentUnit() {
      var checked = $("input[name=unit]:checked", form);
      return checked ? checked.value : "days";
    }
    function priceFor(hours) {
      var steps = Math.max(2, Math.ceil(hours / 12 - 1e-9));
      return Math.max(minPrice, steps * (perDay / 2));
    }
    function syncUnit() {
      var isHours = currentUnit() === "hours";
      valueInput.min = isHours ? "1" : "0.5";
      valueInput.max = isHours ? "8760" : "365";
      valueInput.step = isHours ? "1" : "0.5";
    }
    function update() {
      var unit = currentUnit();
      var value = parseFloat(valueInput.value) || 0;
      var hours = unit === "hours" ? value : value * 24;
      var cost = priceFor(hours);
      costOut.textContent = money(cost);
      var exp = new Date(Date.now() + hours * 3600000);
      expOut.textContent = exp.toLocaleString(undefined, {
        day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit"
      });
      if (hintOut) {
        hintOut.textContent = value > 0
          ? (unit === "hours" ? "= " + (value / 24).toFixed(2).replace(/\.?0+$/, "") + " days" : "= " + (value * 24) + " hours")
          : "";
      }
      if (unlimited && devicesInput && devicesOut) {
        var dev = parseInt(devicesInput.value, 10) || 1;
        devicesOut.textContent = dev <= 1 ? "1 device" : dev + " devices";
      }
      if (unlimited) {
        afterOut.textContent = "Unlimited";
        afterOut.style.color = "";
      } else {
        var after = balance - cost;
        afterOut.textContent = money(after);
        afterOut.style.color = after < 0 ? "var(--danger)" : "";
      }
      $$(".chip", form).forEach(function (chip) {
        chip.classList.toggle(
          "on",
          chip.getAttribute("data-unit") === unit &&
          parseFloat(chip.getAttribute("data-value")) === value
        );
      });
    }
    valueInput.addEventListener("input", update);
    $$("input[name=unit]", form).forEach(function (radio) {
      radio.addEventListener("change", function () { syncUnit(); update(); });
    });
    if (devicesInput) devicesInput.addEventListener("input", update);
    $$(".chip", form).forEach(function (chip) {
      chip.addEventListener("click", function () {
        var unit = chip.getAttribute("data-unit");
        var radio = $("input[name=unit][value=" + unit + "]", form);
        if (radio) radio.checked = true;
        valueInput.value = chip.getAttribute("data-value");
        syncUnit();
        update();
      });
    });
    var gen = $("#generate");
    var keyInput = $("#key-input");
    if (gen && keyInput) {
      var alphabet = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ";
      gen.addEventListener("click", function () {
        var body = "";
        var buf = new Uint32Array(13);
        (window.crypto || window.msCrypto).getRandomValues(buf);
        for (var i = 0; i < 13; i++) body += alphabet[buf[i] % alphabet.length];
        keyInput.value = "DARK-" + body;
        keyInput.focus();
      });
    }
    syncUnit();
    update();
  }

  /* sidebar + confirms ---------------------------------------------- */
  var burger = $("#burger");
  if (burger) {
    burger.addEventListener("click", function () {
      var side = $("#side");
      if (side) side.classList.toggle("open");
    });
  }
  $$("form.js-confirm").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (!window.confirm(form.getAttribute("data-confirm") || "Are you sure?")) {
        event.preventDefault();
      }
    });
  });

  /* resellers: custom account days + filter ------------------------- */
  var duration = $("#duration");
  if (duration) {
    var wrap = $("#custom-days-wrap");
    var custom = $("#custom-days");
    var toggleDays = function () {
      var on = duration.value === "custom";
      if (wrap) wrap.hidden = !on;
      if (custom) {
        if (on) custom.setAttribute("required", "required");
        else custom.removeAttribute("required");
      }
    };
    duration.addEventListener("change", toggleDays);
    toggleDays();
  }
  var resellerFilter = $("#reseller-filter");
  if (resellerFilter) {
    resellerFilter.addEventListener("change", function () {
      if (resellerFilter.form) resellerFilter.form.submit();
    });
  }

  /* auto-hide flashes ---------------------------------------------- */
  $$(".flash").forEach(function (el) {
    setTimeout(function () {
      el.style.transition = "opacity .4s";
      el.style.opacity = "0";
      setTimeout(function () { el.remove(); }, 420);
    }, 6000);
  });
})();
