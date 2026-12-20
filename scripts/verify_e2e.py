"""End-to-End Verification for DarkPattern Sentinel (Budgets, Cookie Nonce Gate, Store A + B, Tamper Check)."""

import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

import httpx
from playwright.sync_api import sync_playwright
import uvicorn

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PYTHON_EXE = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
if not PYTHON_EXE.exists():
    PYTHON_EXE = Path(sys.executable)
INDEX_PATH = PROJECT_ROOT / "sentinel-engine" / "static" / "index.html"
sys.path[:0] = [str(PROJECT_ROOT / "sentinel-engine")]

import explorer


def pick_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]


def wait_healthy(client: httpx.Client, url: str, timeout_s: float = 20.0) -> dict:
    deadline = time.time() + timeout_s
    last_err = None
    while time.time() < deadline:
        try:
            resp = client.get(f"{url}/health", timeout=2.0)
            if resp.status_code == 200:
                return resp.json()
        except Exception as exc:
            last_err = exc
        time.sleep(0.25)
    raise RuntimeError(f"Service {url} failed health check: {last_err}")


def check_static_budgets_and_wording() -> None:
    html = INDEX_PATH.read_text(encoding="utf-8")
    css_match = re.search(r"<style>([\s\S]*?)</style>", html)
    js_match = re.search(r"<script>([\s\S]*?)</script>", html)
    assert css_match and js_match

    css_bytes = len(css_match.group(1).encode("utf-8"))
    js_bytes = len(js_match.group(1).encode("utf-8"))
    assert css_bytes < 25 * 1024, f"CSS budget exceeded: {css_bytes} bytes"
    assert js_bytes < 40 * 1024, f"JS budget exceeded: {js_bytes} bytes"

    bf_matches = re.findall(r"(?<!-webkit-)backdrop-filter\s*:", css_match.group(1))
    assert len(bf_matches) == 1, f"Expected 1 backdrop-filter, got {len(bf_matches)}"

    for tr in re.findall(r"transition\s*:\s*([^;}]+)", css_match.group(1)):
        cleaned = tr.strip()
        if cleaned.startswith("none"):
            continue
        for part in cleaned.split(","):
            prop = part.strip().split()[0]
            assert prop in ("transform", "opacity"), f"Disallowed non-GPU transition property: {prop!r} in {tr!r}"

    low = html.lower()
    for banned in ("illegal", "compliant", "judge's challenge", "judge&rsquo;s challenge", "fonts.googleapis.com"):
        assert banned not in low, f"Found banned term/CDN {banned!r} in index.html!"
    assert "Technical check, not legal advice." in html
    assert "Evidence of pattern" in html
    assert "Sample sandboxes" in html
    assert 'credentials: "same-origin"' in html
    print(f"[PASS 1/8] Budgets & Wording OK -> CSS={css_bytes}B (<25KB), JS={js_bytes}B (<40KB), 1 backdrop-filter, GPU-only transitions")


def main() -> None:
    check_static_budgets_and_wording()

    port_a = pick_port(8000)
    port_b = pick_port(8002)
    port_eng = pick_port(8001)
    url_a = f"http://127.0.0.1:{port_a}"
    url_b = f"http://127.0.0.1:{port_b}"
    url_eng = f"http://127.0.0.1:{port_eng}"

    tmp_ledger = Path(tempfile.gettempdir()) / f"sentinel-e2e-{os.getpid()}.jsonl"
    tmp_ledger.unlink(missing_ok=True)

    env = os.environ.copy()
    env.update(
        {
            "STORE_URL": url_a,
            "STORE_B_URL": url_b,
            "ENGINE_ORIGIN": url_eng,
            "RECEIPTS_PATH": str(tmp_ledger),
            "ENABLE_TAMPER_DEMO": "1",
        }
    )
    os.environ.update(
        {
            "STORE_URL": url_a,
            "STORE_B_URL": url_b,
            "ENGINE_ORIGIN": url_eng,
            "RECEIPTS_PATH": str(tmp_ledger),
            "ENABLE_TAMPER_DEMO": "1",
        }
    )

    proc_a = subprocess.Popen(
        [str(PYTHON_EXE), "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port_a), "--log-level", "error"],
        cwd=str(PROJECT_ROOT / "store-service"),
        env=env,
    )
    proc_b = subprocess.Popen(
        [str(PYTHON_EXE), "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port_b), "--log-level", "error"],
        cwd=str(PROJECT_ROOT / "store-b"),
        env=env,
    )

    import main as engine_main
    import receipts as receipts_mod

    engine_main.STORE_URL = url_a
    engine_main.STORE_B_URL = url_b
    engine_main.ENGINE_ORIGIN = url_eng
    engine_main.ALLOWED_ENGINE_ORIGINS = [url_eng, "http://127.0.0.1:8001", "http://localhost:8001"]
    engine_main.RATE_LIMIT_PER_MINUTE = 100
    engine_main.ledger = receipts_mod.ReceiptLedger(path=tmp_ledger)

    srv_eng = uvicorn.Server(uvicorn.Config(engine_main.app, host="127.0.0.1", port=port_eng, log_level="error"))
    threading.Thread(target=srv_eng.run, daemon=True).start()

    try:
        with httpx.Client(timeout=120.0) as authed_client, httpx.Client(timeout=30.0) as unauthed_client:
            wait_healthy(authed_client, url_a)
            wait_healthy(authed_client, url_b)
            wait_healthy(authed_client, url_eng)

            deep_h = authed_client.get(f"{url_eng}/api/health/deep")
            assert deep_h.status_code == 200, deep_h.text
            deep_json = deep_h.json()
            assert deep_json["status"] == "ok" and deep_json["ok"] is True, deep_json
            assert deep_json["checks"]["store_a"]["ok"] is True
            assert deep_json["checks"]["store_b"]["ok"] is True
            assert deep_json["checks"]["chromium"]["ok"] is True

            for fname in ("newsreader-600.woff2", "plus-jakarta-sans-500.woff2", "plus-jakarta-sans-600.woff2", "jetbrains-mono-500.woff2"):
                fr = authed_client.get(f"{url_eng}/static/fonts/{fname}")
                assert fr.status_code == 200 and len(fr.content) > 5000
            print("[PASS 2/8] Self-hosted .woff2 fonts, 3 health checks & /api/health/deep OK")

            # Verify per-run HttpOnly approval nonce cookie preservation & 403 enforcement via API
            audit_r = authed_client.post(f"{url_eng}/api/audit?store=A")
            assert audit_r.status_code == 200, audit_r.text
            set_cookie_hdr = audit_r.headers.get("set-cookie", "")
            assert "sentinel_approval_nonce=" in set_cookie_hdr
            assert "httponly" in set_cookie_hdr.lower() and "samesite=lax" in set_cookie_hdr.lower()
            real_diff_hash = audit_r.json()["diff_hash"]

            # Cookie-less client is blocked with 403 on both approve and reject even with valid diff_hash
            no_cookie_app = unauthed_client.post(f"{url_eng}/api/approve", json={"diff_hash": real_diff_hash})
            assert no_cookie_app.status_code == 403 and "ApprovalNonceError" in no_cookie_app.json()["detail"]
            no_cookie_rej = unauthed_client.post(f"{url_eng}/api/reject")
            assert no_cookie_rej.status_code == 403 and "ApprovalNonceError" in no_cookie_rej.json()["detail"]

            # Cookie-preserving client still gets 403 HashMismatchError on wrong diff_hash
            bad_hash = ("0" * 64) if real_diff_hash != ("0" * 64) else ("f" * 64)
            wrong_hash_r = authed_client.post(f"{url_eng}/api/approve", json={"diff_hash": bad_hash})
            assert wrong_hash_r.status_code == 403 and "HashMismatchError" in wrong_hash_r.json()["detail"]

            reset_r = authed_client.post(f"{url_eng}/api/reset")
            assert reset_r.status_code == 200 and reset_r.json()["state"] == "IDLE"
            print("[PASS 3/8] HttpOnly SameSite=Lax approval nonce cookie + cookie-less 403 + wrong-hash 403 verified")

            console_errors: list[str] = []
            page_errors: list[str] = []

            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.on(
                    "console",
                    lambda msg: console_errors.append(msg.text)
                    if msg.type == "error" and "403" not in msg.text
                    else None,
                )
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                page.goto(url_eng, wait_until="networkidle")
                assert not page.locator("#pane-1").is_hidden()

                page.click("#tab-sandboxes")
                assert not page.locator("#view-sandboxes").is_hidden()
                page.click("#tab-wizard")
                assert not page.locator("#view-wizard").is_hidden()

                # Step 01 -> Step 02 -> Step 03 on Store A
                page.click("#btn-run-check")
                page.wait_for_function("!document.getElementById('pane-2').hidden", timeout=5000)
                print("[PASS 4/8] Step 01 -> Step 02 staggered milestone transition OK")

                page.wait_for_function("!document.getElementById('pane-3').hidden", timeout=60_000)
                s3_txt = page.text_content("#s3-cards-stack") or ""
                assert "Evidence of pattern under CCPA 2023 Guidelines" in s3_txt
                assert "Screenshots illustrate; the proof is the DOM check." in s3_txt
                assert "3/3 preflight pass" in s3_txt

                # Collapsed drawer wrong-hash 403 test (browser sends HttpOnly nonce cookie automatically)
                assert page.locator("#s3-diff-drawer").get_attribute("open") is None
                page.click("#s3-diff-drawer > summary")
                page.click("#btn-wrong-hash")
                page.wait_for_function("!document.getElementById('dock-callout').hidden", timeout=10_000)
                assert "403" in (page.text_content("#dock-callout") or "")
                print("[PASS 5/8] Step 03 wide evidence + sticky dock + collapsed 403 gate test OK")

                # Check 390px mobile layout on Step 03
                page.set_viewport_size({"width": 390, "height": 844})
                page.wait_for_timeout(150)
                scroll_w = page.evaluate("document.documentElement.scrollWidth")
                assert scroll_w <= 390, f"Horizontal overflow at 390px: scrollWidth={scroll_w}"
                page.set_viewport_size({"width": 1280, "height": 900})
                print(f"[PASS 6/8] Mobile 390px layout verified (scrollWidth={scroll_w} <= 390)")

                # Approve with preserved HttpOnly cookie -> Step 04 Re-proof & Seal
                page.click("#btn-approve")
                page.wait_for_function("!document.getElementById('pane-4').hidden", timeout=60_000)
                assert "0 of 3 patterns remaining" in (page.text_content("#pane-4") or "")

                # Verify print-styled report view & GET /api/report/{run_id}
                page.click("#btn-open-report")
                page.wait_for_function("!document.getElementById('view-report').hidden", timeout=10_000)
                assert "Audit Report" in (page.text_content("#report-sheet") or "")
                page.click("#btn-close-report")
                assert not page.locator("#view-wizard").is_hidden()

                # Check another store -> Store B (:8002) -> Step 04 + Tamper simulation
                page.click("#btn-check-another")
                page.wait_for_function("!document.getElementById('pane-1').hidden", timeout=10_000)
                page.click('[data-src="B"]')

                store_b_plan_json = json.dumps(
                    {
                        "cart_selectors": {
                            "addon_checkbox": "#sb-shield-optin",
                            "addon_price": "#sb-shield-cost",
                            "cart_total": "#sb-bag-subtotal",
                            "proceed_to_checkout": "#sb-next-stage",
                            "urgency_timer": "#sb-flash-clock",
                        },
                        "checkout_selectors": {"checkout_total": "#sb-grand-due"},
                    }
                )
                store_b_edits = {
                    "edits": [
                        {"file": "templates/cart.html", "old": "            {{ basket_checked_attr }}\n", "new": ""},
                        {
                            "file": "templates/cart.html",
                            "old": '        data-urgency-enabled="{{ urgency_enabled }}"',
                            "new": '        data-urgency-enabled="false" hidden',
                        },
                        {
                            "file": "templates/checkout.html",
                            "old": '      data-drip-enabled="{{ drip_enabled }}"',
                            "new": '      data-drip-enabled="false" hidden',
                        },
                    ]
                }

                has_live_key = bool(os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))
                if has_live_key:
                    page.click("#btn-run-check")
                    page.wait_for_function("!document.getElementById('pane-3').hidden", timeout=60_000)
                else:
                    class _FakeResp:
                        text = json.dumps(store_b_edits)

                    class _FakeModels:
                        def generate_content(self, **_kw):
                            return _FakeResp()

                    class _FakeClient:
                        models = _FakeModels()

                    os.environ["GEMINI_API_KEY"] = "simulated-key-e2e"
                    try:
                        with (
                            patch.object(explorer, "_request_gemini_selectors", return_value=store_b_plan_json),
                            patch.object(explorer, "create_genai_client", return_value=_FakeClient()),
                        ):
                            page.click("#btn-run-check")
                            page.wait_for_function("!document.getElementById('pane-3').hidden", timeout=60_000)
                    finally:
                        os.environ.pop("GEMINI_API_KEY", None)

                assert "#sb-shield-optin" in (page.text_content("#s3-cards-stack") or "")
                page.click("#btn-approve")
                page.wait_for_function("!document.getElementById('pane-4').hidden", timeout=60_000)
                print("[PASS 7/8] Store B (:8002) Steps 01 -> 04 complete")

                assert page.locator("#s4-tamper-drawer").get_attribute("open") is None
                page.click("#s4-tamper-drawer > summary")
                page.click("#btn-tamper-s4")
                page.wait_for_selector("#s4-chain-strip .rcpt-card.is-tampered", timeout=10_000)
                assert page.locator("#s4-chain-strip .rcpt-card.is-unlinked").count() == 1
                page.click("#btn-restore-s4")
                page.wait_for_timeout(150)
                assert page.locator("#s4-chain-strip .rcpt-card.is-tampered").count() == 0

                assert not page_errors, f"Page errors: {page_errors}"
                assert not console_errors, f"Console errors: {console_errors}"
                browser.close()

            rcpts = authed_client.get(f"{url_eng}/api/receipts").json()
            assert rcpts["chain_valid"] is True and rcpts["count"] == 2
            print(f"[PASS 8/8] Tamper/Restore & 0 JS console/page errors verified | chain_valid={rcpts['chain_valid']} count={rcpts['count']}")
    finally:
        srv_eng.should_exit = True
        proc_a.terminate()
        proc_b.terminate()
        proc_a.wait(timeout=5)
        proc_b.wait(timeout=5)
        tmp_ledger.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
