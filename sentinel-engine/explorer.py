"""Gemini Explorer: live Store A DOM/screenshot -> validated TestPlan + scripted fallback."""

import base64
import json
import logging
import os
from typing import TYPE_CHECKING, Any
import uuid

from models import CartSelectors, CheckoutSelectors, TestPlan

if TYPE_CHECKING:
    from playwright.async_api import Page

logger = logging.getLogger("sentinel.explorer")
DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"

PLAN_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["cart_selectors", "checkout_selectors"],
    "properties": {
        "cart_selectors": {
            "type": "object",
            "required": [
                "addon_checkbox",
                "addon_price",
                "cart_total",
                "proceed_to_checkout",
                "urgency_timer",
            ],
            "properties": {
                "addon_checkbox": {"type": "string"},
                "addon_price": {"type": "string"},
                "cart_total": {"type": "string"},
                "proceed_to_checkout": {"type": "string"},
                "urgency_timer": {"type": "string"},
            },
        },
        "checkout_selectors": {
            "type": "object",
            "required": ["checkout_total"],
            "properties": {
                "checkout_total": {"type": "string"},
            },
        },
    },
}


def build_fallback_test_plan(store_url: str) -> TestPlan:
    """Deterministic scripted Store A TestPlan used when Gemini is unavailable or invalid."""
    return TestPlan(
        plan_id=f"plan-{uuid.uuid4().hex[:8]}",
        store_url=store_url.rstrip("/"),
        cart_path="/cart",
        checkout_path="/checkout",
        planner_source="fallback",
        cart_selectors=CartSelectors(
            addon_checkbox="#addon-warranty",
            addon_price="#addon-price",
            cart_total="#cart-total",
            proceed_to_checkout="#proceed-checkout",
            urgency_timer="#urgency-timer",
        ),
        checkout_selectors=CheckoutSelectors(
            checkout_total="#checkout-total",
        ),
    )


async def _selector_exists(page: "Page", selector: str) -> bool:
    """Return True iff selector is valid and matches >= 1 element on the live page."""
    try:
        return (await page.locator(selector).count()) > 0
    except Exception:
        return False


async def validate_selectors_live(
    cart_page: "Page",
    checkout_page: "Page",
    cart_selectors: CartSelectors,
    checkout_selectors: CheckoutSelectors,
) -> tuple[bool, list[str]]:
    """Validate every selector against the live Store A /cart and /checkout pages."""
    missing: list[str] = []
    for field_name, selector in cart_selectors.model_dump().items():
        if not await _selector_exists(cart_page, selector):
            missing.append(f"cart.{field_name}={selector}")

    for field_name, selector in checkout_selectors.model_dump().items():
        if not await _selector_exists(checkout_page, selector):
            missing.append(f"checkout.{field_name}={selector}")

    return (len(missing) == 0, missing)


def _request_gemini_selectors(
    cart_html: str,
    checkout_html: str,
    cart_screenshot_png: bytes,
    model_name: str,
    api_key: str,
) -> tuple[CartSelectors, CheckoutSelectors]:
    """Minimal Gemini API call returning parsed CartSelectors & CheckoutSelectors."""
    from google import genai

    client = genai.Client(api_key=api_key)
    b64_png = base64.b64encode(cart_screenshot_png).decode("utf-8")
    prompt = (
        "Inspect the live Store A /cart screenshot, /cart HTML, and /checkout HTML. "
        "Return strict JSON with exact CSS selectors present in the DOM for:\n"
        "- cart_selectors: addon_checkbox, addon_price, cart_total, proceed_to_checkout, urgency_timer\n"
        "- checkout_selectors: checkout_total\n\n"
        f"--- /cart HTML ---\n{cart_html[:12000]}\n\n"
        f"--- /checkout HTML ---\n{checkout_html[:12000]}"
    )

    interaction = client.interactions.create(
        model=model_name,
        input=[
            {"type": "image", "mime_type": "image/png", "data": b64_png},
            {"type": "text", "text": prompt},
        ],
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": PLAN_JSON_SCHEMA,
        },
        store=False,
    )
    parsed = json.loads(interaction.output_text or "{}")
    return (
        CartSelectors(**parsed["cart_selectors"]),
        CheckoutSelectors(**parsed["checkout_selectors"]),
    )


async def explore_store(store_url: str) -> TestPlan:
    """Inspect live Store A, validate Gemini selectors on live DOM, or cleanly fall back."""
    base_url = store_url.rstrip("/")
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    model_name = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL

    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            context = await browser.new_context()
            try:
                cart_page = await context.new_page()
                await cart_page.goto(f"{base_url}/cart", wait_until="domcontentloaded")
                cart_html = await cart_page.content()
                cart_png = await cart_page.screenshot(full_page=True)

                checkout_page = await context.new_page()
                await checkout_page.goto(f"{base_url}/checkout", wait_until="domcontentloaded")
                checkout_html = await checkout_page.content()

                if not api_key:
                    fallback = build_fallback_test_plan(base_url)
                    logger.info(
                        'planner_source: "%s" (reason: GEMINI_API_KEY not set, plan_id=%s)',
                        fallback.planner_source,
                        fallback.plan_id,
                    )
                    return fallback

                cart_sel, checkout_sel = _request_gemini_selectors(
                    cart_html=cart_html,
                    checkout_html=checkout_html,
                    cart_screenshot_png=cart_png,
                    model_name=model_name,
                    api_key=api_key,
                )

                valid, missing = await validate_selectors_live(
                    cart_page=cart_page,
                    checkout_page=checkout_page,
                    cart_selectors=cart_sel,
                    checkout_selectors=checkout_sel,
                )
                if not valid:
                    raise ValueError(f"Live selector validation failed: {missing}")

                plan = TestPlan(
                    plan_id=f"plan-{uuid.uuid4().hex[:8]}",
                    store_url=base_url,
                    cart_path="/cart",
                    checkout_path="/checkout",
                    planner_source="gemini",
                    cart_selectors=cart_sel,
                    checkout_selectors=checkout_sel,
                )
                logger.info(
                    'planner_source: "%s" (validated all selectors live, plan_id=%s)',
                    plan.planner_source,
                    plan.plan_id,
                )
                return plan
            finally:
                await context.close()
                await browser.close()
    except Exception as exc:
        fallback = build_fallback_test_plan(base_url)
        logger.warning(
            'planner_source: "%s" (fallback triggered: %s, plan_id=%s)',
            fallback.planner_source,
            exc,
            fallback.plan_id,
        )
        return fallback
