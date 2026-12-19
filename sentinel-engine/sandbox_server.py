"""Serves the PATCHED sandbox copy of Store A so re-proof runs against the real patched files.
Renders the same {{ placeholders }} Store A uses, with every Judge's Challenge toggle ON,
so a pass proves the template/JS patch itself removes the dark patterns."""
import re
import socket
import threading
import time
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, Response

BASE, ADDON, FEE = 120.00, 19.99, 14.50
_m = lambda x: f"{x:.2f}"
_NOCACHE = {"Cache-Control": "no-store"}


def _render(tpl: str, ctx: dict) -> str:
    return re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda m: str(ctx.get(m.group(1), "")), tpl)


def create_sandbox_app(run_dir: Path) -> FastAPI:
    app = FastAPI()
    read = lambda rel: (Path(run_dir) / rel).read_text(encoding="utf-8")

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/cart", response_class=HTMLResponse)
    def cart():
        ctx = {"urgency_enabled": "true", "urgency_hidden_attr": "", "base_price_str": _m(BASE),
               "addon_price_str": _m(ADDON), "basket_checked_attr": "checked",
               "initial_cart_total_str": _m(BASE + ADDON), "checkout_href": "/checkout?addon=1"}
        return HTMLResponse(_render(read("templates/cart.html"), ctx), headers=_NOCACHE)

    @app.get("/checkout", response_class=HTMLResponse)
    def checkout(addon: int = 0):
        sel = addon == 1
        ctx = {"base_price_str": _m(BASE), "addon_row_hidden_attr": "" if sel else "hidden",
               "addon_selected_str": "true" if sel else "false",
               "applied_addon_price_str": _m(ADDON if sel else 0), "drip_enabled": "true",
               "drip_row_hidden_attr": "", "applied_drip_fee_str": _m(FEE),
               "checkout_total_str": _m(BASE + (ADDON if sel else 0) + FEE)}
        return HTMLResponse(_render(read("templates/checkout.html"), ctx), headers=_NOCACHE)

    @app.get("/static/store.js")
    def js():
        return Response(read("static/store.js"), media_type="application/javascript", headers=_NOCACHE)

    return app


class SandboxServer:
    def __init__(self, run_dir: Path, host: str = "127.0.0.1"):
        with socket.socket() as s:
            s.bind((host, 0))
            self.port = s.getsockname()[1]
        self.url = f"http://{host}:{self.port}"
        self._server = uvicorn.Server(uvicorn.Config(
            create_sandbox_app(run_dir), host=host, port=self.port, log_level="warning"))
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def __enter__(self):
        self._thread.start()
        for _ in range(100):
            if self._server.started:
                return self
            time.sleep(0.05)
        raise RuntimeError("Sandbox server failed to start")

    def __exit__(self, *exc):
        self._server.should_exit = True
        self._thread.join(timeout=5)
