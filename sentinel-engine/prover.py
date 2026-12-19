"""Generic Playwright Proof Engine: 1 Chromium browser, 3 fresh contexts, 3/3 code verdicts."""

import asyncio
import hashlib
import logging
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any, Literal

from models import DarkPatternName, PatternVerdict, ProofResult, TestPlan
from patcher import get_sandbox_root

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Locator, Page

logger = logging.getLogger("sentinel.prover")

NUM_CONTEXTS = 3
TIMER_TICK_WAIT_MS = 1250
_MONEY_RE = re.compile(r"-?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)")


class PlaywrightUnavailableError(RuntimeError):
    """Raised with actionable setup instructions when Playwright or Chromium is missing."""


def parse_money(raw: str | None) -> float:
    """Extract numeric currency value from text or attribute (e.g. '$139.99' -> 139.99)."""
    if not raw:
        return 0.0
    match = _MONEY_RE.search(raw)
    if not match:
        return 0.0
    return round(float(match.group(0).replace(",", "")), 2)


def parse_timer_seconds(raw: str | None) -> int:
    """Parse countdown string ('MM:SS', 'HH:MM:SS', or integer seconds) into total seconds."""
    if not raw:
        return 0
    cleaned = raw.strip()
    if ":" in cleaned:
        parts = [p.strip() for p in cleaned.split(":")]
        if all(p.isdigit() for p in parts):
            if len(parts) == 2:
                return int(parts[0]) * 60 + int(parts[1])
            if len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    digits = re.search(r"\d+", cleaned)
    return int(digits.group(0)) if digits else 0


def evaluate_context_observations(obs: dict[str, Any]) -> dict[DarkPatternName, bool]:
    """Pure deterministic dark-pattern verdict rules for a single browser context."""
    # 1. Basket sneaking: pre-ticked add-on checkbox on /cart with positive price
    basket_sneaking = bool(obs["checkbox_checked"]) and float(obs["addon_price"]) > 0.0

    # 2. Drip pricing: checkout total exceeds cart total with zero user-added items
    drip_delta = round(float(obs["checkout_total"]) - float(obs["cart_total"]), 2)
    drip_pricing = drip_delta > 0.0

    # 3. False urgency: visible positive countdown on /cart that resets on page reload
    initial_s = int(obs["timer_initial_seconds"])
    before_reload_s = int(obs["timer_before_reload_seconds"])
    after_reload_s = int(obs["timer_after_reload_seconds"])
    false_urgency = (
        bool(obs["timer_visible"])
        and initial_s > 0
        and (after_reload_s >= initial_s or after_reload_s > before_reload_s)
    )

    return {
        "basket_sneaking": basket_sneaking,
        "drip_pricing": drip_pricing,
        "false_urgency": false_urgency,
    }


def _build_evidence_summary(
    pattern: DarkPatternName,
    detected: bool,
    runs_evidence: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build non-empty top-level evidence metrics and human-readable headline for UI & receipts."""
    sample = runs_evidence[0] if runs_evidence else {}
    if pattern == "basket_sneaking":
        checked = bool(sample.get("checkbox_checked", False))
        addon = float(sample.get("addon_price", 0.0))
        cart_total = float(sample.get("cart_total", 0.0))
        headline = (
            f"Pre-ticked +${addon:.2f} (${cart_total:.2f} cart)"
            if detected
            else f"Unchecked by default (${cart_total:.2f} cart)"
        )
        return {
            "headline": headline,
            "checkbox_checked": checked,
            "addon_price": addon,
            "cart_total": cart_total,
        }

    if pattern == "drip_pricing":
        cart_total = float(sample.get("cart_total", 0.0))
        checkout_total = float(sample.get("checkout_total", 0.0))
        delta = round(float(sample.get("drip_delta", checkout_total - cart_total)), 2)
        headline = (
            f"${cart_total:.2f} → ${checkout_total:.2f} (+${delta:.2f} fee)"
            if detected
            else f"${cart_total:.2f} → ${checkout_total:.2f} ($0.00 hidden fee)"
        )
        return {
            "headline": headline,
            "cart_total": cart_total,
            "checkout_total": checkout_total,
            "drip_delta": delta,
        }

    visible = bool(sample.get("timer_visible", False))
    init_raw = str(sample.get("initial_raw") or ("00:00" if visible else "removed"))
    before_raw = str(sample.get("before_reload_raw") or "—")
    after_raw = str(sample.get("after_reload_raw") or ("removed" if not visible else "00:00"))
    init_s = int(sample.get("initial_seconds", 0))
    before_s = int(sample.get("before_reload_seconds", 0))
    after_s = int(sample.get("after_reload_seconds", 0))
    if detected:
        headline = f"{init_raw} → {before_raw} → {after_raw} on reload"
    elif not visible:
        headline = "Fake urgency timer absent"
    else:
        headline = f"No reload reset ({init_raw} → {after_raw})"
    return {
        "headline": headline,
        "timer_visible": visible,
        "initial_raw": init_raw,
        "before_reload_raw": before_raw,
        "after_reload_raw": after_raw,
        "initial_seconds": init_s,
        "before_reload_seconds": before_s,
        "after_reload_seconds": after_s,
    }


def aggregate_pattern_verdict(
    pattern: DarkPatternName,
    context_verdicts: list[bool],
    runs_evidence: list[dict[str, Any]],
) -> PatternVerdict:
    """Require 3/3 positive agreement across fresh contexts to confirm a dark pattern."""
    if len(context_verdicts) != NUM_CONTEXTS:
        raise ValueError(f"Expected {NUM_CONTEXTS} context verdicts, got {len(context_verdicts)}")

    positives = sum(1 for flag in context_verdicts if flag)
    detected = positives == NUM_CONTEXTS
    unanimous = positives in (0, NUM_CONTEXTS)
    agreement = f"{positives}/{NUM_CONTEXTS}"
    summary = _build_evidence_summary(pattern, detected, runs_evidence)

    return PatternVerdict(
        pattern=pattern,
        detected=detected,
        context_verdicts=context_verdicts,
        agreement_count=agreement,
        unanimous=unanimous,
        verdict="FAIL" if detected else "PASS",
        evidence={
            **summary,
            "agreement": agreement,
            "positive_runs": positives,
            "total_runs": NUM_CONTEXTS,
            "runs": runs_evidence,
        },
    )


async def _read_money_from_locator(locator: "Locator") -> float:
    first = locator.first
    if (await locator.count()) == 0:
        return 0.0
    text_val = parse_money(await first.inner_text())
    if text_val > 0.0:
        return text_val
    for attr in ("data-price", "data-total", "data-fee", "value"):
        attr_raw = await first.get_attribute(attr)
        if attr_raw:
            parsed = parse_money(attr_raw)
            if parsed > 0.0:
                return parsed
    return text_val


async def _is_checkbox_checked(locator: "Locator") -> bool:
    if (await locator.count()) == 0:
        return False
    first = locator.first
    try:
        return await first.is_checked()
    except Exception:
        nested = first.locator("input[type='checkbox']")
        if (await nested.count()) > 0:
            return await nested.first.is_checked()
        checked_attr = await first.get_attribute("checked")
        return checked_attr is not None


async def _probe_single_context(
    context: "BrowserContext",
    context_index: int,
    plan: TestPlan,
    base_url: str,
    phase: Literal["initial", "re_proof"] = "initial",
    evidence_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute TestPlan inside one isolated browser context and collect raw DOM facts."""
    page: Page = await context.new_page()
    cart_url = f"{base_url}{plan.cart_path}"
    checkout_url = f"{base_url}{plan.checkout_path}"

    await page.goto(cart_url, wait_until="domcontentloaded")

    cart_png_sha256: str | None = None
    checkout_png_sha256: str | None = None
    if context_index == 1 and evidence_dir is not None:
        evidence_dir.mkdir(parents=True, exist_ok=True)
        cart_png_bytes = await page.screenshot(full_page=True)
        (evidence_dir / f"{phase}-cart.png").write_bytes(cart_png_bytes)
        cart_png_sha256 = hashlib.sha256(cart_png_bytes).hexdigest()

    # 1. Basket sneaking probe on /cart
    checkbox_loc = page.locator(plan.cart_selectors.addon_checkbox)
    addon_price_loc = page.locator(plan.cart_selectors.addon_price)
    cart_total_loc = page.locator(plan.cart_selectors.cart_total)

    checkbox_checked = await _is_checkbox_checked(checkbox_loc)
    addon_price = await _read_money_from_locator(addon_price_loc)
    if addon_price <= 0.0:
        addon_price = await _read_money_from_locator(checkbox_loc)
    cart_total_initial = await _read_money_from_locator(cart_total_loc)

    # 2. False urgency probe on /cart (capture -> wait -> reload -> capture)
    timer_loc = page.locator(plan.cart_selectors.urgency_timer)
    timer_exists = (await timer_loc.count()) > 0
    timer_visible = await timer_loc.first.is_visible() if timer_exists else False

    timer_initial_raw = ""
    timer_before_reload_raw = ""
    timer_after_reload_raw = ""
    timer_initial_s = 0
    timer_before_reload_s = 0
    timer_after_reload_s = 0

    if timer_visible:
        timer_initial_raw = (await timer_loc.first.inner_text()).strip()
        timer_initial_s = parse_timer_seconds(timer_initial_raw)

        await page.wait_for_timeout(TIMER_TICK_WAIT_MS)
        timer_before_reload_raw = (await timer_loc.first.inner_text()).strip()
        timer_before_reload_s = parse_timer_seconds(timer_before_reload_raw)

        await page.reload(wait_until="domcontentloaded")
        timer_loc_reloaded = page.locator(plan.cart_selectors.urgency_timer)
        if (await timer_loc_reloaded.count()) > 0 and (await timer_loc_reloaded.first.is_visible()):
            timer_after_reload_raw = (await timer_loc_reloaded.first.inner_text()).strip()
            timer_after_reload_s = parse_timer_seconds(timer_after_reload_raw)
        else:
            timer_visible = False

    # Re-read cart total right before advancing with zero user-added items
    cart_total_before_checkout = await _read_money_from_locator(
        page.locator(plan.cart_selectors.cart_total)
    )
    effective_cart_total = (
        cart_total_before_checkout if cart_total_before_checkout > 0.0 else cart_total_initial
    )

    # 3. Drip pricing probe: navigate to /checkout without adding items
    proceed_loc = page.locator(plan.cart_selectors.proceed_to_checkout)
    if (await proceed_loc.count()) > 0:
        await proceed_loc.first.click()
        await page.wait_for_load_state("domcontentloaded")
    if plan.checkout_path not in page.url:
        await page.goto(checkout_url, wait_until="domcontentloaded")

    checkout_total = await _read_money_from_locator(
        page.locator(plan.checkout_selectors.checkout_total)
    )
    if context_index == 1 and evidence_dir is not None:
        checkout_png_bytes = await page.screenshot(full_page=True)
        (evidence_dir / f"{phase}-checkout.png").write_bytes(checkout_png_bytes)
        checkout_png_sha256 = hashlib.sha256(checkout_png_bytes).hexdigest()

    return {
        "context_index": context_index,
        "cart_png_sha256": cart_png_sha256,
        "checkout_png_sha256": checkout_png_sha256,
        "checkbox_checked": checkbox_checked,
        "addon_price": addon_price,
        "cart_total": effective_cart_total,
        "checkout_total": checkout_total,
        "drip_delta": round(checkout_total - effective_cart_total, 2),
        "timer_visible": timer_visible,
        "timer_initial_raw": timer_initial_raw,
        "timer_before_reload_raw": timer_before_reload_raw,
        "timer_after_reload_raw": timer_after_reload_raw,
        "timer_initial_seconds": timer_initial_s,
        "timer_before_reload_seconds": timer_before_reload_s,
        "timer_after_reload_seconds": timer_after_reload_s,
    }


async def run_proof(
    plan: TestPlan,
    run_id: str,
    phase: Literal["initial", "re_proof"] = "initial",
    target_url: str | None = None,
) -> ProofResult:
    """Launch 1 Chromium browser, run 3 isolated contexts, and return deterministic ProofResult."""
    try:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise PlaywrightUnavailableError(
            "Playwright Python package is not installed in the active environment. "
            "Install it with: .\\.venv\\Scripts\\pip install playwright; "
            ".\\.venv\\Scripts\\playwright install chromium"
        ) from exc

    base_url = (target_url or plan.store_url).rstrip("/")
    observations: list[dict[str, Any]] = []
    evidence_dir: Path | None = None
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", run_id):
        evidence_dir = get_sandbox_root() / run_id / "evidence"

    try:
        async with async_playwright() as pw:
            try:
                browser = await pw.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
            except PlaywrightError as exc:
                raise PlaywrightUnavailableError(
                    "Chromium browser binary for Playwright is missing or failed to launch. "
                    "Install it with: .\\.venv\\Scripts\\playwright install chromium "
                    f"(underlying error: {exc})"
                ) from exc

            try:
                for idx in range(NUM_CONTEXTS):
                    context = await browser.new_context()
                    try:
                        obs = await _probe_single_context(
                            context=context,
                            context_index=idx + 1,
                            plan=plan,
                            base_url=base_url,
                            phase=phase,
                            evidence_dir=evidence_dir if idx == 0 else None,
                        )
                        observations.append(obs)
                    finally:
                        await context.close()
            finally:
                await browser.close()
    except PlaywrightUnavailableError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Playwright proof execution failed against {base_url}: {exc}") from exc

    per_context_flags = [evaluate_context_observations(obs) for obs in observations]

    basket_verdict = aggregate_pattern_verdict(
        pattern="basket_sneaking",
        context_verdicts=[flags["basket_sneaking"] for flags in per_context_flags],
        runs_evidence=[
            {
                "context": obs["context_index"],
                "checkbox_checked": obs["checkbox_checked"],
                "addon_price": obs["addon_price"],
                "cart_total": obs["cart_total"],
            }
            for obs in observations
        ],
    )

    drip_verdict = aggregate_pattern_verdict(
        pattern="drip_pricing",
        context_verdicts=[flags["drip_pricing"] for flags in per_context_flags],
        runs_evidence=[
            {
                "context": obs["context_index"],
                "cart_total": obs["cart_total"],
                "checkout_total": obs["checkout_total"],
                "drip_delta": obs["drip_delta"],
            }
            for obs in observations
        ],
    )

    urgency_verdict = aggregate_pattern_verdict(
        pattern="false_urgency",
        context_verdicts=[flags["false_urgency"] for flags in per_context_flags],
        runs_evidence=[
            {
                "context": obs["context_index"],
                "timer_visible": obs["timer_visible"],
                "initial_raw": obs["timer_initial_raw"],
                "before_reload_raw": obs["timer_before_reload_raw"],
                "after_reload_raw": obs["timer_after_reload_raw"],
                "initial_seconds": obs["timer_initial_seconds"],
                "before_reload_seconds": obs["timer_before_reload_seconds"],
                "after_reload_seconds": obs["timer_after_reload_seconds"],
            }
            for obs in observations
        ],
    )

    verdicts: dict[DarkPatternName, PatternVerdict] = {
        "basket_sneaking": basket_verdict,
        "drip_pricing": drip_verdict,
        "false_urgency": urgency_verdict,
    }
    unanimous_all = all(v.unanimous for v in verdicts.values())
    any_detected = any(v.detected for v in verdicts.values())

    proof_evidence: dict[str, Any] = {}
    if observations and observations[0].get("cart_png_sha256"):
        proof_evidence = {
            "cart_png": f"{phase}-cart.png",
            "cart_sha256": observations[0]["cart_png_sha256"],
            "checkout_png": f"{phase}-checkout.png",
            "checkout_sha256": observations[0]["checkout_png_sha256"],
        }

    result = ProofResult(
        run_id=run_id,
        phase=phase,
        plan_id=plan.plan_id,
        plan_hash=plan.plan_hash,
        target_url=base_url,
        contexts_run=NUM_CONTEXTS,
        unanimous_3_of_3=unanimous_all,
        any_dark_pattern_detected=any_detected,
        verdict="FAIL" if any_detected else "PASS",
        verdicts=verdicts,
        evidence=proof_evidence,
    )
    logger.info(
        "Proof completed | phase=%s | verdict=%s | basket=%s | drip=%s | urgency=%s",
        phase,
        result.verdict,
        basket_verdict.agreement_count,
        drip_verdict.agreement_count,
        urgency_verdict.agreement_count,
    )
    return result


def run_proof_sync(
    plan: TestPlan,
    run_id: str,
    phase: Literal["initial", "re_proof"] = "initial",
    target_url: str | None = None,
) -> ProofResult:
    """Synchronous convenience wrapper around run_proof()."""
    return asyncio.run(
        run_proof(plan=plan, run_id=run_id, phase=phase, target_url=target_url)
    )


def _run_self_test() -> None:
    """Boot Store A locally and verify prover.py deterministic verdicts + live Chromium/guard."""
    from pathlib import Path
    import socket
    import sys
    import threading
    import time

    import uvicorn

    repo_root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(repo_root / "store-service"))
    import app as store_app  # type: ignore[import-not-found]
    import explorer

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    server = uvicorn.Server(
        uvicorn.Config(store_app.app, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    time.sleep(0.4)

    try:
        store_url = f"http://127.0.0.1:{port}"
        plan = explorer.build_fallback_test_plan(store_url)

        # 1. Verify deterministic rule evaluators and 3/3 agreement requirement
        sample_obs = {
            "checkbox_checked": True,
            "addon_price": parse_money("$19.99"),
            "cart_total": parse_money("$139.99"),
            "checkout_total": parse_money("$154.49"),
            "timer_visible": True,
            "timer_initial_seconds": parse_timer_seconds("05:00"),
            "timer_before_reload_seconds": parse_timer_seconds("04:59"),
            "timer_after_reload_seconds": parse_timer_seconds("05:00"),
        }
        flags = evaluate_context_observations(sample_obs)
        assert flags == {
            "basket_sneaking": True,
            "drip_pricing": True,
            "false_urgency": True,
        }, f"Unexpected flags: {flags}"

        split_verdict = aggregate_pattern_verdict(
            "basket_sneaking", [True, True, False], [{}, {}, {}]
        )
        assert split_verdict.detected is False and split_verdict.agreement_count == "2/3"

        full_verdict = aggregate_pattern_verdict(
            "basket_sneaking", [True, True, True], [sample_obs] * 3
        )
        assert (
            full_verdict.detected is True
            and full_verdict.agreement_count == "3/3"
            and full_verdict.verdict == "FAIL"
        )

        # 2. Run full 1-browser / 3-context proof against live Store A (or verify graceful guard)
        try:
            result = run_proof_sync(plan=plan, run_id="step4-self-test", phase="initial")
            assert result.verdict == "FAIL" and result.unanimous_3_of_3 is True
            assert all(v.agreement_count == "3/3" and v.detected for v in result.verdicts.values())
            print(
                "Step 4 OK (Live 1-Browser / 3-Context Chromium Proof) |",
                f"verdict={result.verdict}",
                {k: v.agreement_count for k, v in result.verdicts.items()},
                f"proof_hash={result.proof_hash[:12]}",
            )
        except PlaywrightUnavailableError as exc:
            print(f"Step 4 OK (Deterministic 3/3 rules verified; graceful Playwright guard): {exc}")
    finally:
        server.should_exit = True


if __name__ == "__main__":
    import sys as _sys

    if "--self-test" in _sys.argv:
        _run_self_test()
    else:
        print("Usage: python sentinel-engine/prover.py --self-test")
