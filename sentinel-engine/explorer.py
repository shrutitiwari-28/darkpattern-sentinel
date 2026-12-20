"""Gemini Explorer: live Store DOM/screenshot -> validated TestPlan + diagnostics & selftest."""

import asyncio
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
import json
import logging
import os
import re
import time
from typing import TYPE_CHECKING, Any, Callable, TypeVar
import uuid

from pydantic import ValidationError

from models import (
    AuthMode,
    CartSelectors,
    CheckoutSelectors,
    FallbackReason,
    PlannerDiagnostics,
    TestPlan,
)

if TYPE_CHECKING:
    from playwright.async_api import Page

logger = logging.getLogger("sentinel.explorer")
DEFAULT_GEMINI_MODEL = "gemini-3.7-flash"
DEFAULT_GEMINI_TIMEOUT_SECONDS = 20.0
_T = TypeVar("_T")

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

_KEY_PATTERNS = [
    re.compile(r"AIza[0-9A-Za-z_\-]{8,}"),
    re.compile(
        r"(?i)(x-goog-api-key|api[_-]?key|key|token|secret|password)\s*([:=])\s*([A-Za-z0-9_\-\.]{6,})"
    ),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9_\-\.]{6,}"),
]


class FallbackSelectorValidationError(RuntimeError):
    """Raised when Gemini fails AND the scripted Store A fallback plan fails live validation (e.g. Store B)."""

    def __init__(self, message: str, diagnostics: PlannerDiagnostics) -> None:
        super().__init__(message)
        self.diagnostics = diagnostics


def redact_secrets(message: str | None) -> str | None:
    """Redact API keys, tokens, and env secret values from diagnostic error strings."""
    if not message:
        return None
    out = str(message)
    for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        secret = (os.getenv(env_name) or "").strip()
        if secret and len(secret) >= 4:
            out = out.replace(secret, "[REDACTED]")
    out = _KEY_PATTERNS[0].sub("AIza[REDACTED]", out)
    out = _KEY_PATTERNS[1].sub(r"\1\2[REDACTED]", out)
    out = _KEY_PATTERNS[2].sub("Bearer [REDACTED]", out)
    return out[:500]


def get_gemini_timeout_seconds() -> float:
    """Read Gemini request timeout in seconds from GEMINI_TIMEOUT_SECONDS (default 20.0s)."""
    raw = (os.getenv("GEMINI_TIMEOUT_SECONDS") or "").strip()
    if not raw:
        return DEFAULT_GEMINI_TIMEOUT_SECONDS
    try:
        parsed = float(raw)
        return parsed if parsed > 0 else DEFAULT_GEMINI_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_GEMINI_TIMEOUT_SECONDS


def classify_gemini_error(exc: BaseException) -> tuple[FallbackReason, str]:
    """Map timeout, credential/auth, or upstream SDK errors to a clean FallbackReason."""
    cls_name = exc.__class__.__name__
    msg_low = str(exc).lower()
    if (
        isinstance(exc, (TimeoutError, FuturesTimeoutError, asyncio.TimeoutError))
        or "timeout" in cls_name.lower()
        or "timed out" in msg_low
        or "deadline exceeded" in msg_low
    ):
        norm_cls = "TimeoutError" if isinstance(exc, FuturesTimeoutError) else cls_name
        return ("timeout", norm_cls)
    if any(
        marker in msg_low
        for marker in (
            "401",
            "403",
            "unauthenticated",
            "permission_denied",
            "api_key_invalid",
            "invalid api key",
            "unauthorized",
        )
    ):
        return ("auth_error", cls_name)
    return ("api_error", cls_name)


def call_with_gemini_timeout(
    fn: Callable[..., _T],
    *args: Any,
    timeout_s: float | None = None,
    **kwargs: Any,
) -> _T:
    """Execute a synchronous Gemini SDK call under a strict wall-clock timeout."""
    limit = get_gemini_timeout_seconds() if timeout_s is None else timeout_s
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gemini-timeout")
    future = executor.submit(fn, *args, **kwargs)
    try:
        return future.result(timeout=limit)
    except FuturesTimeoutError as exc:
        executor.shutdown(wait=False, cancel_futures=True)
        raise TimeoutError(f"Gemini call exceeded timeout of {limit:.2f}s.") from exc
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def resolve_gemini_config() -> dict[str, Any]:
    """Read Gemini auth mode, credentials, and model dynamically at call time."""
    use_vertex = (os.getenv("GOOGLE_GENAI_USE_VERTEXAI") or "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    model_name = (os.getenv("GEMINI_MODEL") or "").strip() or DEFAULT_GEMINI_MODEL
    if use_vertex:
        project = (
            os.getenv("GOOGLE_CLOUD_PROJECT") or os.getenv("GCLOUD_PROJECT") or ""
        ).strip() or None
        location = (os.getenv("GOOGLE_CLOUD_LOCATION") or "us-central1").strip()
        auth_mode: AuthMode = "vertex"
        return {
            "model": model_name,
            "auth_mode": auth_mode,
            "use_vertex": True,
            "project": project,
            "location": location,
            "api_key": None,
            "key_present": bool(project or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")),
        }

    api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    auth_mode = "api_key"
    return {
        "model": model_name,
        "auth_mode": auth_mode,
        "use_vertex": False,
        "project": None,
        "location": None,
        "api_key": api_key or None,
        "key_present": bool(api_key),
    }


def create_genai_client(cfg: dict[str, Any] | None = None):
    """Instantiate google.genai.Client for either Vertex AI ADC or Gemini API Key."""
    from google import genai

    resolved = cfg or resolve_gemini_config()
    if resolved["use_vertex"]:
        return genai.Client(
            vertexai=True,
            project=resolved["project"],
            location=resolved["location"],
        )
    return genai.Client(api_key=resolved["api_key"])


def validate_plan_json_schema() -> Any:
    """Verify PLAN_JSON_SCHEMA is accepted by google.genai.types.Schema without unsupported keys."""
    from google.genai import types

    return types.Schema.model_validate(PLAN_JSON_SCHEMA)


def log_startup_models() -> list[str]:
    """Log client.models.list() names at startup and warn if GEMINI_MODEL is missing."""
    cfg = resolve_gemini_config()
    validate_plan_json_schema()
    if not cfg["use_vertex"] and not cfg["key_present"]:
        logger.info(
            "Gemini startup check: no GEMINI_API_KEY/GOOGLE_API_KEY set (configured model=%s).",
            cfg["model"],
        )
        return []

    try:
        def _list_names() -> list[str]:
            client = create_genai_client(cfg)
            return [m.name for m in client.models.list() if getattr(m, "name", None)]

        names = call_with_gemini_timeout(_list_names)
        logger.info("Gemini startup models (%d available): %s", len(names), names[:30])
        normalized = {n.removeprefix("models/") for n in names}
        target = cfg["model"].removeprefix("models/")
        if names and target not in normalized:
            logger.warning(
                "Configured GEMINI_MODEL=%r was not found in client.models.list()! Available sample: %s",
                cfg["model"],
                sorted(normalized)[:15],
            )
        return names
    except Exception as exc:
        _, err_cls = classify_gemini_error(exc)
        logger.warning(
            "Gemini startup models.list() failed (%s): %s",
            err_cls,
            redact_secrets(str(exc)),
        )
        return []


def run_planner_selftest() -> PlannerDiagnostics:
    """Execute a 1-token Gemini ping and return full PlannerDiagnostics."""
    cfg = resolve_gemini_config()
    t0 = time.perf_counter()

    try:
        validate_plan_json_schema()
    except Exception as exc:
        logger.exception("PLAN_JSON_SCHEMA failed SDK validation")
        return PlannerDiagnostics(
            model=cfg["model"],
            auth_mode=cfg["auth_mode"],
            key_present=cfg["key_present"],
            error_class=exc.__class__.__name__,
            error_message=redact_secrets(str(exc)),
            selectors_valid=None,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            fallback_reason="api_error",
        )

    if not cfg["use_vertex"] and not cfg["key_present"]:
        return PlannerDiagnostics(
            model=cfg["model"],
            auth_mode=cfg["auth_mode"],
            key_present=False,
            error_class=None,
            error_message="Neither GEMINI_API_KEY nor GOOGLE_API_KEY is set.",
            selectors_valid=None,
            latency_ms=0,
            fallback_reason="no_key",
        )

    try:
        from google.genai import types

        def _ping() -> str:
            client = create_genai_client(cfg)
            resp = client.models.generate_content(
                model=cfg["model"],
                contents="Reply with OK.",
                config=types.GenerateContentConfig(max_output_tokens=4, temperature=0.0),
            )
            return resp.text or ""

        _ = call_with_gemini_timeout(_ping)
        elapsed = int((time.perf_counter() - t0) * 1000)
        return PlannerDiagnostics(
            model=cfg["model"],
            auth_mode=cfg["auth_mode"],
            key_present=cfg["key_present"],
            error_class=None,
            error_message=None,
            selectors_valid=None,
            latency_ms=elapsed,
            fallback_reason=None,
        )
    except Exception as exc:
        elapsed = int((time.perf_counter() - t0) * 1000)
        reason, err_cls = classify_gemini_error(exc)
        logger.warning(
            "Gemini planner selftest failed (%s/%s): %s",
            reason,
            err_cls,
            redact_secrets(str(exc)),
        )
        return PlannerDiagnostics(
            model=cfg["model"],
            auth_mode=cfg["auth_mode"],
            key_present=cfg["key_present"],
            error_class=err_cls,
            error_message=redact_secrets(str(exc)),
            selectors_valid=None,
            latency_ms=elapsed,
            fallback_reason=reason,
        )


def build_fallback_test_plan(
    store_url: str,
    diagnostics: PlannerDiagnostics | None = None,
) -> TestPlan:
    """Deterministic scripted Store A TestPlan used when Gemini is unavailable or invalid."""
    if diagnostics is None:
        cfg = resolve_gemini_config()
        diagnostics = PlannerDiagnostics(
            model=cfg["model"],
            auth_mode=cfg["auth_mode"],
            key_present=cfg["key_present"],
            selectors_valid=None,
            latency_ms=0,
            fallback_reason="no_key" if not cfg["key_present"] else None,
        )
    return TestPlan(
        plan_id=f"plan-{uuid.uuid4().hex[:8]}",
        store_url=store_url.rstrip("/"),
        cart_path="/cart",
        checkout_path="/checkout",
        planner_source="fallback",
        planner_diagnostics=diagnostics,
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
    """Validate every selector against the live store /cart and /checkout pages."""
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
    cfg: dict[str, Any],
) -> str:
    """Call Gemini with live screenshot + DOM HTML and return raw JSON string."""
    from google.genai import types

    schema_obj = validate_plan_json_schema()
    client = create_genai_client(cfg)
    prompt = (
        "Inspect the live e-commerce store /cart screenshot, /cart HTML, and /checkout HTML. "
        "Identify the exact CSS selectors present in the live DOM for testing dark patterns:\n"
        "- cart_selectors.addon_checkbox: optional paid add-on / protection checkbox input on /cart\n"
        "- cart_selectors.addon_price: element displaying the add-on's dollar price on /cart\n"
        "- cart_selectors.cart_total: element displaying total price on /cart\n"
        "- cart_selectors.proceed_to_checkout: link or button navigating from /cart to /checkout\n"
        "- cart_selectors.urgency_timer: countdown timer element on /cart\n"
        "- checkout_selectors.checkout_total: element displaying final order total on /checkout\n"
        "Return strict JSON matching the schema with valid CSS selectors (prefer #id when present).\n\n"
        f"--- /cart HTML ---\n{cart_html[:16000]}\n\n"
        f"--- /checkout HTML ---\n{checkout_html[:16000]}"
    )

    resp = client.models.generate_content(
        model=cfg["model"],
        contents=[
            types.Part.from_bytes(data=cart_screenshot_png, mime_type="image/png"),
            prompt,
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=schema_obj,
            temperature=0.0,
        ),
    )
    return resp.text or ""


async def explore_store(store_url: str) -> TestPlan:
    """Inspect live store, validate Gemini selectors on live DOM, or fall back with diagnostics."""
    base_url = store_url.rstrip("/")
    cfg = resolve_gemini_config()
    t0 = time.perf_counter()

    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        context = await browser.new_context()
        try:
            cart_page = await context.new_page()
            await cart_page.goto(f"{base_url}/cart", wait_until="domcontentloaded")
            cart_html = await cart_page.content()
            cart_png = await cart_page.screenshot(full_page=True)

            checkout_page = await context.new_page()
            await checkout_page.goto(f"{base_url}/checkout", wait_until="domcontentloaded")
            checkout_html = await checkout_page.content()

            async def _fallback_with_diag(
                reason: str,
                err_cls: str | None = None,
                err_msg: str | None = None,
                sel_valid: bool | None = None,
            ) -> TestPlan:
                elapsed = int((time.perf_counter() - t0) * 1000)
                diag = PlannerDiagnostics(
                    model=cfg["model"],
                    auth_mode=cfg["auth_mode"],
                    key_present=cfg["key_present"],
                    error_class=err_cls,
                    error_message=redact_secrets(err_msg),
                    selectors_valid=sel_valid,
                    latency_ms=elapsed,
                    fallback_reason=reason,  # type: ignore[arg-type]
                )
                fb_plan = build_fallback_test_plan(base_url, diagnostics=diag)
                fb_valid, fb_missing = await validate_selectors_live(
                    cart_page=cart_page,
                    checkout_page=checkout_page,
                    cart_selectors=fb_plan.cart_selectors,
                    checkout_selectors=fb_plan.checkout_selectors,
                )
                if not fb_valid:
                    diag.selectors_valid = False
                    logger.error(
                        "Scripted fallback plan failed live validation on %s: %s",
                        base_url,
                        fb_missing,
                    )
                    raise FallbackSelectorValidationError(
                        f"Fallback plan failed live selector validation on {base_url} "
                        f"(reason={reason}; missing={fb_missing}). Live Gemini planner is required.",
                        diagnostics=diag,
                    )
                diag.selectors_valid = True
                logger.info(
                    'planner_source: "%s" | fallback_reason=%s | model=%s | plan_id=%s',
                    fb_plan.planner_source,
                    reason,
                    cfg["model"],
                    fb_plan.plan_id,
                )
                return fb_plan

            if not cfg["use_vertex"] and not cfg["key_present"]:
                return await _fallback_with_diag(
                    reason="no_key",
                    err_cls=None,
                    err_msg="GEMINI_API_KEY / GOOGLE_API_KEY not set.",
                    sel_valid=None,
                )

            try:
                raw_json = await asyncio.to_thread(
                    call_with_gemini_timeout,
                    lambda: _request_gemini_selectors(
                        cart_html=cart_html,
                        checkout_html=checkout_html,
                        cart_screenshot_png=cart_png,
                        cfg=cfg,
                    ),
                )
            except Exception as exc:
                reason, err_cls = classify_gemini_error(exc)
                logger.warning(
                    "Gemini explore_store fallback (%s/%s): %s",
                    reason,
                    err_cls,
                    redact_secrets(str(exc)),
                )
                return await _fallback_with_diag(
                    reason=reason,
                    err_cls=err_cls,
                    err_msg=str(exc),
                    sel_valid=None,
                )

            try:
                parsed = json.loads(raw_json)
                cart_sel = CartSelectors(**parsed["cart_selectors"])
                checkout_sel = CheckoutSelectors(**parsed["checkout_selectors"])
            except (json.JSONDecodeError, KeyError, TypeError, ValidationError) as exc:
                logger.exception("Gemini returned invalid JSON TestPlan payload")
                return await _fallback_with_diag(
                    reason="invalid_json",
                    err_cls=exc.__class__.__name__,
                    err_msg=str(exc),
                    sel_valid=False,
                )

            valid, missing = await validate_selectors_live(
                cart_page=cart_page,
                checkout_page=checkout_page,
                cart_selectors=cart_sel,
                checkout_selectors=checkout_sel,
            )
            if not valid:
                logger.error("Gemini selectors failed live DOM validation: %s", missing)
                return await _fallback_with_diag(
                    reason="selectors_invalid",
                    err_cls="SelectorValidationError",
                    err_msg=f"Selectors missing on live page: {missing}",
                    sel_valid=False,
                )

            elapsed = int((time.perf_counter() - t0) * 1000)
            diag = PlannerDiagnostics(
                model=cfg["model"],
                auth_mode=cfg["auth_mode"],
                key_present=cfg["key_present"],
                error_class=None,
                error_message=None,
                selectors_valid=True,
                latency_ms=elapsed,
                fallback_reason=None,
            )
            plan = TestPlan(
                plan_id=f"plan-{uuid.uuid4().hex[:8]}",
                store_url=base_url,
                cart_path="/cart",
                checkout_path="/checkout",
                planner_source="gemini",
                planner_diagnostics=diag,
                cart_selectors=cart_sel,
                checkout_selectors=checkout_sel,
            )
            logger.info(
                'planner_source: "%s" | model=%s | latency_ms=%d | plan_id=%s',
                plan.planner_source,
                cfg["model"],
                elapsed,
                plan.plan_id,
            )
            return plan
        finally:
            await context.close()
            await browser.close()
