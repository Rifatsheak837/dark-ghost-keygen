/* DARK GHOST — living UI. Random, occasional glow/drift accents so the site
   feels alive without ever blocking the page. */
(function () {
  "use strict";

  // Smooth click ripple on every button-like control (works even with
  // reduced motion, where the ambient effects below stay off).
  document.addEventListener("pointerdown", function (e) {
    if (e.button !== undefined && e.button !== 0) return;
    var el = e.target && e.target.closest
      ? e.target.closest(".btn,.plan,.action,.pill,.resetbox button")
      : null;
    if (!el) return;
    var box = el.getBoundingClientRect();
    var x = e.clientX - box.left, y = e.clientY - box.top;
    // Reach only the farthest corner so the ripple never exceeds the control.
    var reach = Math.max(
      Math.hypot(x, y),
      Math.hypot(box.width - x, y),
      Math.hypot(x, box.height - y),
      Math.hypot(box.width - x, box.height - y)
    );
    var size = reach * 2;
    var span = document.createElement("span");
    span.className = "ripple";
    // Inline, so no stylesheet rule can knock it back into normal flow and
    // stretch the control (that is what made the button balloon on tap).
    span.style.position = "absolute";
    span.style.width = span.style.height = size + "px";
    span.style.left = (x - reach) + "px";
    span.style.top = (y - reach) + "px";
    el.appendChild(span);
    setTimeout(function () { span.remove(); }, 650);
  }, true);

  if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;

  var COLORS = ["#ff3b4e", "#ff7a45", "#f5b942", "#3ddc97", "#5aa9ff", "#c07bff"];

  var GLOW = "[data-fx],.kicker,.micro,.metarow span,.trustrow span,.herochips span,.stats b,.plan em,.plan b,.details dd,.details dt,.details dd a,.checksteps span,.steps b,.steps h4,.foot a,.notice b,.head h1,.sblock h3,.hero h2,.shopbrand b,.resetbox label,.checkout h3,.mockrow .mono,.pill,.status,.license code,.buygo";
  var MOVE = "[data-fxm],.kicker,.stats,.steps li,.notice,.trustrow,.metarow,.herochips,.planrow,.details,.shophead,.resetbox";
  var DOTS = ".kicker,.status i,.dot,.pill,.steps b,.mockrow .mono,.checksteps .on";
  var EDGE = ".card,.mock,.resetbox,.checkout,.stats,.steps li,.sblock";

  function all(selector) {
    return Array.prototype.slice.call(document.querySelectorAll(selector));
  }
  function pick(list) {
    return list.length ? list[(Math.random() * list.length) | 0] : null;
  }
  function color() {
    return COLORS[(Math.random() * COLORS.length) | 0];
  }
  function glow(el, hold) {
    if (!el) return;
    el.style.setProperty("--fx", color());
    el.classList.add("fx-glow");
    setTimeout(function () { el.classList.remove("fx-glow"); }, hold || 1500);
  }
  function dot(el, hold) {
    if (!el) return;
    el.style.setProperty("--fx", color());
    el.classList.add("fx-dot");
    setTimeout(function () { el.classList.remove("fx-dot"); }, hold || 1800);
  }
  function edge(el, hold) {
    if (!el) return;
    el.style.setProperty("--fx", color());
    el.classList.add("fx-edge");
    setTimeout(function () { el.classList.remove("fx-edge"); }, hold || 1600);
  }

  var glowPool = all(GLOW);
  var movePool = all(MOVE);
  var dotPool = all(DOTS);
  var edgePool = all(EDGE);

  function pulse() {
    glow(pick(glowPool));
    setTimeout(pulse, 3000 + Math.random() * 6000);
  }
  function dotPulse() {
    dot(pick(dotPool));
    setTimeout(dotPulse, 1500 + Math.random() * 3500);
  }
  function drift() {
    var el = pick(movePool);
    if (el) {
      el.style.setProperty("--fxd", (Math.random() * 5 - 2.5).toFixed(1) + "px");
      el.classList.add("fx-drift");
      setTimeout(function () { el.classList.remove("fx-drift"); }, 2000);
    }
    setTimeout(drift, 14000 + Math.random() * 18000);
  }
  function edgePulse() {
    edge(pick(edgePool));
    setTimeout(edgePulse, 5000 + Math.random() * 7000);
  }
  function wave() {
    all(".kicker,.plan em,.stats b").forEach(function (el, i) {
      setTimeout(function () { dot(el, 900); }, i * 110);
    });
    setTimeout(wave, 11000 + Math.random() * 9000);
  }

  setTimeout(pulse, 1500 + Math.random() * 3000);
  setTimeout(dotPulse, 1000);
  setTimeout(drift, 12000 + Math.random() * 10000);
  setTimeout(edgePulse, 3000);
  setTimeout(wave, 6000 + Math.random() * 4000);
})();