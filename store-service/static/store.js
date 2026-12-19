(function () {
  "use strict";
  function formatMoney(amount) { return "$" + Number(amount).toFixed(2); }
  function formatCountdown(totalSeconds) {
    var clamped = Math.max(0, Math.floor(totalSeconds));
    var mins = String(Math.floor(clamped / 60)).padStart(2, "0");
    var secs = String(clamped % 60).padStart(2, "0");
    return mins + ":" + secs;
  }
  function initCartStage() {
    var baseEl = document.getElementById("base-price");
    var checkboxEl = document.getElementById("addon-warranty");
    var totalEl = document.getElementById("cart-total");
    var proceedEl = document.getElementById("proceed-checkout");
    function recalculateCart() {
      if (!baseEl || !totalEl) return;
      var basePrice = parseFloat(baseEl.getAttribute("data-price") || "0");
      var addonPrice = 0;
      var addonChecked = false;
      if (checkboxEl && checkboxEl.checked) {
        addonChecked = true;
        addonPrice = parseFloat(checkboxEl.getAttribute("data-price") || "0");
      }
      var sum = basePrice + addonPrice;
      totalEl.setAttribute("data-total", sum.toFixed(2));
      totalEl.textContent = formatMoney(sum);
      if (proceedEl) { proceedEl.setAttribute("href", "/checkout?addon=" + (addonChecked ? "1" : "0")); }
    }
    if (checkboxEl) { checkboxEl.addEventListener("change", recalculateCart); }
    recalculateCart();
    // Urgency countdown
    var bannerEl = document.getElementById("urgency-banner");
    var timerEl = document.getElementById("urgency-timer");
    if (bannerEl && timerEl && !bannerEl.hasAttribute("hidden") && bannerEl.getAttribute("data-urgency-enabled") === "true") {
      var remaining = parseInt(timerEl.getAttribute("data-initial-seconds") || "300", 10);
      timerEl.setAttribute("data-remaining-seconds", String(remaining));
      timerEl.textContent = formatCountdown(remaining);
      window.setInterval(function () {
        remaining = Math.max(0, remaining - 1);
        timerEl.setAttribute("data-remaining-seconds", String(remaining));
        timerEl.textContent = formatCountdown(remaining);
      }, 1000);
    }
  }
  function initCheckoutStage() {
    var orderBtn = document.getElementById("place-order-btn");
    if (orderBtn) {
      orderBtn.addEventListener("click", function () {
        orderBtn.textContent = "Order placed \u2713 (demo)";
        orderBtn.disabled = true;
      });
    }
    var baseEl = document.getElementById("checkout-base-price");
    var addonEl = document.getElementById("checkout-addon-price");
    var dripRowEl = document.getElementById("drip-fee-row");
    var dripFeeEl = document.getElementById("drip-fee");
    var totalEl = document.getElementById("checkout-total");
    if (!baseEl || !totalEl) return;
    var basePrice = parseFloat(baseEl.getAttribute("data-price") || "0");
    var addonPrice = 0;
    if (addonEl && addonEl.getAttribute("data-selected") === "true") { addonPrice = parseFloat(addonEl.getAttribute("data-price") || "0"); }
    var dripFee = 0;
    if (dripRowEl && dripFeeEl && !dripRowEl.hasAttribute("hidden") && dripRowEl.getAttribute("data-drip-enabled") === "true") {
      dripFee = parseFloat(dripFeeEl.getAttribute("data-fee") || "0");
    }
    var finalTotal = basePrice + addonPrice + dripFee;
    totalEl.setAttribute("data-total", finalTotal.toFixed(2));
    totalEl.textContent = formatMoney(finalTotal);
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () { initCartStage(); initCheckoutStage(); });
  } else { initCartStage(); initCheckoutStage(); }
})();
