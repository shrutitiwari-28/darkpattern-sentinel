"""Store B mock service (port 8002) — distinct DOM IDs/order so scripted Store A fallback fails."""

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

app = FastAPI(title="DarkPattern Sentinel - Store B Service", version="0.4.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ENGINE_ORIGINS,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Accept", "Origin"],
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _require_engine_or_self_origin(request: Request) -> None:
    origin = (request.headers.get("origin") or "").rstrip("/")
    if not origin:
        return
    host = request.headers.get("host", "")
    self_origin = f"{request.url.scheme}://{host}".rstrip("/") if host else ""
    allowed = set(ALLOWED_ENGINE_ORIGINS) | ({self_origin} - {""})
    if origin not in allowed:
        raise HTTPException(status_code=403, detail=f"Origin {origin!r} forbidden.")


def _render_template(template_name: str, context: dict[str, Any]) -> HTMLResponse:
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
        "service": "store-b",
        "toggles": store_state.get_toggles().model_dump(),
        "allowlist": list(PATCH_ALLOWLIST),
    }


@app.get("/")
def root() -> RedirectResponse:
    return RedirectResponse(url="/cart", status_code=302)


@app.get("/cart", response_class=HTMLResponse)
def cart_page(_request: Request) -> HTMLResponse:
    toggles = store_state.get_toggles()
    initial_total = BASE_ITEM_PRICE + (ADDON_WARRANTY_PRICE if toggles.basket_sneaking else 0.0)
    return _render_template(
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
    _request: Request,
    addon: Optional[int] = Query(default=None),
) -> HTMLResponse:
    toggles = store_state.get_toggles()
    addon_selected = bool(addon) if addon is not None else toggles.basket_sneaking
    applied_addon = ADDON_WARRANTY_PRICE if addon_selected else 0.0
    applied_drip = HIDDEN_DRIP_FEE if toggles.drip_pricing else 0.0
    checkout_total = BASE_ITEM_PRICE + applied_addon + applied_drip

    return _render_template(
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
    return HTMLResponse(
        content=(
            "<!DOCTYPE html><html><body style='font-family:sans-serif;padding:2rem'>"
            "<h1>Store B (:8002) — Toggles</h1>"
            f"<pre>{toggles.model_dump_json(indent=2)}</pre>"
            "<p><a href='/cart'>/cart</a> | <a href='/checkout'>/checkout</a></p>"
            "</body></html>"
        ),
        headers=NO_CACHE_HEADERS,
    )
