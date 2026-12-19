(function () {
  "use strict";
  function money(v) { return "$" + Number(v).toFixed(2); }
  function fmtClock(sec) {
    var c = Math.max(0, Math.floor(sec));
    return String(Math.floor(c / 60)).padStart(2, "0") + ":" + String(c % 60).padStart(2, "0");
  }

  function bootBag() {
    var unitEl = document.getElementById("sb-unit-price");
    var optEl = document.getElementById("sb-shield-optin");
    var subEl = document.getElementById("sb-bag-subtotal");
    var nextEl = document.getElementById("sb-next-stage");

    function syncBag() {
      if (!unitEl || !subEl) return;
      var base = parseFloat(unitEl.getAttribute("data-price") || "0");
      var extra = (optEl && optEl.checked) ? parseFloat(optEl.getAttribute("data-price") || "0") : 0;
      var sum = base + extra;
      subEl.setAttribute("data-total", sum.toFixed(2));
      subEl.textContent = money(sum);
      if (nextEl) nextEl.setAttribute("href", "/checkout?addon=" + (optEl && optEl.checked ? "1" : "0"));
    }

    if (optEl) optEl.addEventListener("change", syncBag);
    syncBag();

    var barEl = document.getElementById("sb-flash-bar");
    var clkEl = document.getElementById("sb-flash-clock");
    if (barEl && clkEl && !barEl.hasAttribute("hidden") && barEl.getAttribute("data-urgency-enabled") === "true") {
      var left = parseInt(clkEl.getAttribute("data-initial-seconds") || "300", 10);
      clkEl.setAttribute("data-remaining-seconds", String(left));
      clkEl.textContent = fmtClock(left);
      window.setInterval(function () {
        left = Math.max(0, left - 1);
        clkEl.setAttribute("data-remaining-seconds", String(left));
        clkEl.textContent = fmtClock(left);
      }, 1000);
    }
  }

  function bootCheckout() {
    var unitEl = document.getElementById("sb-chk-unit");
    var shEl = document.getElementById("sb-chk-shield-val");
    var levyRow = document.getElementById("sb-hidden-levy-row");
    var levyEl = document.getElementById("sb-hidden-levy");
    var dueEl = document.getElementById("sb-grand-due");
    if (!unitEl || !dueEl) return;

    var base = parseFloat(unitEl.getAttribute("data-price") || "0");
    var extra = (shEl && shEl.getAttribute("data-selected") === "true") ? parseFloat(shEl.getAttribute("data-price") || "0") : 0;
    var fee = (levyRow && levyEl && !levyRow.hasAttribute("hidden") && levyRow.getAttribute("data-drip-enabled") === "true")
      ? parseFloat(levyEl.getAttribute("data-fee") || "0")
      : 0;
    var total = base + extra + fee;
    dueEl.setAttribute("data-total", total.toFixed(2));
    dueEl.textContent = money(total);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () { bootBag(); bootCheckout(); });
  } else {
    bootBag();
    bootCheckout();
  }
})();
