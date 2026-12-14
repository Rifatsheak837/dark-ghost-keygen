/* DARKGHOST — liquid glass mechanics.
   Pointer-tracked specular lens + scroll materialization. */
(function () {
  "use strict";
  var reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  if (!reduced) {
    Array.prototype.forEach.call(document.querySelectorAll(".glass[data-lens]"), function (el) {
      el.addEventListener("pointermove", function (e) {
        var r = el.getBoundingClientRect();
        el.style.setProperty("--mx", ((e.clientX - r.left) / r.width * 100).toFixed(1) + "%");
        el.style.setProperty("--my", ((e.clientY - r.top) / r.height * 100).toFixed(1) + "%");
      });
      el.addEventListener("pointerleave", function () {
        el.style.setProperty("--mx", "50%");
        el.style.setProperty("--my", "0%");
      });
    });
  }

  var items = Array.prototype.slice.call(document.querySelectorAll("[data-reveal]"));
  if (!reduced && items.length && "IntersectionObserver" in window) {
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) {
          entry.target.classList.add("in");
          io.unobserve(entry.target);
        }
      });
    }, { rootMargin: "0px 0px -10% 0px", threshold: 0.08 });

    items.forEach(function (el) {
      if (el.getBoundingClientRect().top < window.innerHeight * 0.92) return;
      el.classList.add("reveal-init");
      io.observe(el);
    });
  }
})();
/* Bottom dock magnification (pointer-fine only). */
(function () {
  "use strict";
  if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  var dock = document.querySelector(".dock");
  if (!dock) return;
  var items = Array.prototype.slice.call(dock.querySelectorAll(".dock-item"));
  function magnify(e) {
    items.forEach(function (item) {
      var r = item.getBoundingClientRect();
      var d = Math.abs(e.clientX - (r.left + r.width / 2));
      var t = Math.max(0, 1 - d / 130);
      var scale = 1 + 0.22 * t * t;
      item.style.transform = "translateY(" + (-8 * t).toFixed(2) + "px) scale(" + scale.toFixed(3) + ")";
    });
  }
  dock.addEventListener("pointermove", magnify);
  dock.addEventListener("pointerdown", magnify);
  dock.addEventListener("pointerleave", function () {
    items.forEach(function (item) { item.style.transform = ""; });
  });
})();
