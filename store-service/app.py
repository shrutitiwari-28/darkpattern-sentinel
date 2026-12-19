"""Store A mock service — two-step checkout + live Judge's Challenge toggles."""

from pathlib import Path
import os
import re
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from state import PATCH_ALLOWLIST, ToggleUpdate, store_state

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
NO_CACHE_HEADERS = {"Cache-Control": "no-store, no-cache, must-revalidate"}

ENGINE_ORIGIN = os.getenv("ENGINE_ORIGIN", "http://127.0.0.1:8001").rstrip("/")
ALLOWED_ENGINE_ORIGINS = sorted(
    {
        ENGINE_ORIGIN,
        "http://127.0.0.1:8001",
        "http://localhost:8001",
    }
    | ({os.getenv("ADDITIONAL_ALLOWED_ORIGIN", "").rstrip("/")} - {""})
)

BASE_ITEM_PRICE = 120.00
ADDON_WARRANTY_PRICE = 19.99
HIDDEN_DRIP_FEE = 14.50

app = FastAPI(title="DarkPattern Sentinel - Store A Service", version="0.4.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ENGINE_ORIGINS,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Accept", "Origin"],
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _require_engine_or_self_origin(request: Request) -> None:
    """Allow /admin/toggles only from the Sentinel Engine origin (or Store A's own /admin UI)."""
    origin = (request.headers.get("origin") or "").rstrip("/")
    if not origin:
        return
    host = request.headers.get("host", "")
    self_origin = f"{request.url.scheme}://{host}".rstrip("/") if host else ""
    allowed = set(ALLOWED_ENGINE_ORIGINS) | ({self_origin} - {""})
    if origin not in allowed:
        raise HTTPException(
            status_code=403,
            detail=f"Origin {origin!r} is not authorized to access Store A /admin/toggles.",
        )

try:
    from fastapi.templating import Jinja2Templates

    _jinja_templates: Any = Jinja2Templates(directory=str(TEMPLATES_DIR))
except Exception:
    _jinja_templates = None


def _render_template(request: Request, template_name: str, context: dict[str, Any]) -> HTMLResponse:
    """Render template via Jinja2 if installed, else lightweight {{ var }} substitution."""
    if _jinja_templates is not None:
        return _jinja_templates.TemplateResponse(
            request=request,
            name=template_name,
            context=context,
            headers=NO_CACHE_HEADERS,
        )
    raw = (TEMPLATES_DIR / template_name).read_text(encoding="utf-8")
    rendered = re.sub(
        r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}",
        lambda m: str(context.get(m.group(1), "")),
        raw,
    )
    return HTMLResponse(content=rendered, headers=NO_CACHE_HEADERS)


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "store-service",
        "step": "2-store-a",
        "toggles": store_state.get_toggles().model_dump(),
        "allowlist": list(PATCH_ALLOWLIST),
    }


@app.get("/")
def root() -> RedirectResponse:
    return RedirectResponse(url="/cart", status_code=302)


@app.get("/cart", response_class=HTMLResponse)
def cart_page(request: Request) -> HTMLResponse:
    toggles = store_state.get_toggles()
    initial_total = BASE_ITEM_PRICE + (ADDON_WARRANTY_PRICE if toggles.basket_sneaking else 0.0)
    return _render_template(
        request=request,
        template_name="cart.html",
        context={
            "urgency_enabled": "true" if toggles.false_urgency else "false",
            "urgency_hidden_attr": "" if toggles.false_urgency else "hidden",
            "basket_checked_attr": "checked" if toggles.basket_sneaking else "",
            "base_price_str": f"{BASE_ITEM_PRICE:.2f}",
            "addon_price_str": f"{ADDON_WARRANTY_PRICE:.2f}",
            "initial_cart_total_str": f"{initial_total:.2f}",
            "checkout_href": f"/checkout?addon={1 if toggles.basket_sneaking else 0}",
        },
    )


@app.get("/checkout", response_class=HTMLResponse)
def checkout_page(
    request: Request,
    addon: Optional[int] = Query(default=None, description="1 if warranty selected, 0 if not"),
) -> HTMLResponse:
    toggles = store_state.get_toggles()
    addon_selected = bool(addon) if addon is not None else toggles.basket_sneaking
    applied_addon = ADDON_WARRANTY_PRICE if addon_selected else 0.0
    applied_drip = HIDDEN_DRIP_FEE if toggles.drip_pricing else 0.0
    checkout_total = BASE_ITEM_PRICE + applied_addon + applied_drip

    return _render_template(
        request=request,
        template_name="checkout.html",
        context={
            "base_price_str": f"{BASE_ITEM_PRICE:.2f}",
            "addon_row_hidden_attr": "" if addon_selected else "hidden",
            "addon_selected_str": "true" if addon_selected else "false",
            "applied_addon_price_str": f"{applied_addon:.2f}",
            "drip_enabled": "true" if toggles.drip_pricing else "false",
            "drip_row_hidden_attr": "" if toggles.drip_pricing else "hidden",
            "applied_drip_fee_str": f"{applied_drip:.2f}",
            "checkout_total_str": f"{checkout_total:.2f}",
        },
    )


@app.get("/admin/toggles")
def get_admin_toggles(request: Request) -> dict[str, Any]:
    _require_engine_or_self_origin(request)
    return {
        "toggles": store_state.get_toggles().model_dump(),
        "allowlist": list(PATCH_ALLOWLIST),
    }


@app.post("/admin/toggles")
def post_admin_toggles(payload: ToggleUpdate, request: Request) -> dict[str, Any]:
    _require_engine_or_self_origin(request)
    updated = store_state.update_toggles(payload)
    return {
        "status": "updated",
        "toggles": updated.model_dump(),
        "allowlist": list(PATCH_ALLOWLIST),
    }


@app.get("/admin", response_class=HTMLResponse)
def admin_panel() -> HTMLResponse:
    toggles = store_state.get_toggles()
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Store A — Judge's Challenge Toggles</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #f8fafc; padding: 2rem; margin: 0; }}
    .panel {{ max-width: 560px; margin: 0 auto; background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 1.75rem; }}
    .toggle-row {{ display: flex; justify-content: space-between; align-items: center; padding: 0.9rem 0; border-bottom: 1px solid #334155; }}
    .links {{ margin-top: 1.25rem; display: flex; gap: 1rem; }}
    a {{ color: #60a5fa; text-decoration: none; font-weight: 600; }}
    .status {{ margin-top: 1rem; font-size: 0.9rem; color: #34d399; min-height: 1.25rem; }}
    code {{ background: #0f172a; padding: 0.15rem 0.4rem; border-radius: 4px; font-size: 0.85rem; }}
  </style>
</head>
<body>
  <main class="panel">
    <h1>Judge's Challenge — Store A Toggles</h1>
    <p>Flip server-side dark patterns live before triggering Sentinel Engine.</p>

    <div class="toggle-row">
      <label for="t-basket"><strong>Basket Sneaking</strong><br/><small>Pre-ticked $19.99 protection plan</small></label>
      <input type="checkbox" id="t-basket" {'checked' if toggles.basket_sneaking else ''} />
    </div>
    <div class="toggle-row">
      <label for="t-drip"><strong>Drip Pricing</strong><br/><small>Hidden $14.50 fee added at checkout</small></label>
      <input type="checkbox" id="t-drip" {'checked' if toggles.drip_pricing else ''} />
    </div>
    <div class="toggle-row">
      <label for="t-urgency"><strong>False Urgency</strong><br/><small>5-minute countdown resetting on reload</small></label>
      <input type="checkbox" id="t-urgency" {'checked' if toggles.false_urgency else ''} />
    </div>

    <div id="status-msg" class="status"></div>
    <p><small>Locked patch allowlist: <code>templates/cart.html</code>, <code>templates/checkout.html</code>, <code>static/store.js</code></small></p>
    <div class="links">
      <a href="/cart" target="_blank">Open /cart &rarr;</a>
      <a href="/checkout" target="_blank">Open /checkout &rarr;</a>
      <a href="/admin/toggles" target="_blank">JSON State &rarr;</a>
    </div>
  </main>
  <script>
    const ids = {{
      basket_sneaking: document.getElementById("t-basket"),
      drip_pricing: document.getElementById("t-drip"),
      false_urgency: document.getElementById("t-urgency"),
    }};
    const statusEl = document.getElementById("status-msg");
    async function syncToggles() {{
      const payload = {{
        basket_sneaking: ids.basket_sneaking.checked,
        drip_pricing: ids.drip_pricing.checked,
        false_urgency: ids.false_urgency.checked,
      }};
      const res = await fetch("/admin/toggles", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify(payload),
      }});
      const data = await res.json();
      statusEl.textContent = "Updated live: " + JSON.stringify(data.toggles);
    }}
    Object.values(ids).forEach((el) => el.addEventListener("change", syncToggles));
  </script>
</body>
</html>"""
    return HTMLResponse(content=html)
