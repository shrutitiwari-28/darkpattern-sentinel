"""16-run accuracy evaluation across Store A (:8000) & Store B (:8002) x 8 toggle combos -> docs/eval.md."""

from contextlib import ExitStack
from datetime import datetime, timezone
import itertools
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from unittest.mock import patch

import httpx
import uvicorn

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PYTHON_EXE = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
if not PYTHON_EXE.exists():
    PYTHON_EXE = Path(sys.executable)
DOCS_OUT = PROJECT_ROOT / "docs" / "eval.md"
sys.path[:0] = [str(PROJECT_ROOT / "sentinel-engine")]

import explorer
import patcher

PATTERNS = ("basket_sneaking", "drip_pricing", "false_urgency")

STORE_B_SELECTOR_PLAN_JSON = json.dumps(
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


def _pick_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]


def _wait_healthy(client: httpx.Client, url: str, timeout_s: float = 20.0) -> None:
    deadline = time.time() + timeout_s
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            r = client.get(f"{url}/health", timeout=2.0)
            if r.status_code == 200:
                return
        except Exception as exc:
            last_err = exc
        time.sleep(0.2)
    raise RuntimeError(f"Service {url} failed health check: {last_err}")


def _fmt_pct(num: int, den: int) -> str:
    return f"{(100.0 * num / den):.1f}%" if den > 0 else "N/A"


def main() -> None:
    port_a = _pick_port(8000)
    port_b = _pick_port(8002)
    port_eng = _pick_port(8001)
    url_a = f"http://127.0.0.1:{port_a}"
    url_b = f"http://127.0.0.1:{port_b}"
    url_eng = f"http://127.0.0.1:{port_eng}"

    has_live_gemini_creds = bool(
        os.getenv("GEMINI_API_KEY")
        or os.getenv("GOOGLE_API_KEY")
        or (os.getenv("GOOGLE_GENAI_USE_VERTEXAI") or "").strip().lower() in ("1", "true", "yes")
    )

    tmp_ledger = Path(tempfile.gettempdir()) / f"sentinel-eval-{os.getpid()}.jsonl"
    tmp_ledger.unlink(missing_ok=True)

    env = os.environ.copy()
    env.update(
        {
            "STORE_URL": url_a,
            "STORE_B_URL": url_b,
            "ENGINE_ORIGIN": url_eng,
            "RECEIPTS_PATH": str(tmp_ledger),
            "RATE_LIMIT_PER_MINUTE": "300",
        }
    )
    os.environ.update(
        {
            "STORE_URL": url_a,
            "STORE_B_URL": url_b,
            "ENGINE_ORIGIN": url_eng,
            "RECEIPTS_PATH": str(tmp_ledger),
            "RATE_LIMIT_PER_MINUTE": "300",
        }
    )

    proc_a = subprocess.Popen(
        [
            str(PYTHON_EXE),
            "-m",
            "uvicorn",
            "app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port_a),
            "--log-level",
            "error",
        ],
        cwd=str(PROJECT_ROOT / "store-service"),
        env=env,
    )
    proc_b = subprocess.Popen(
        [
            str(PYTHON_EXE),
            "-m",
            "uvicorn",
            "app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port_b),
            "--log-level",
            "error",
        ],
        cwd=str(PROJECT_ROOT / "store-b"),
        env=env,
    )

    import main as engine_main
    import receipts as receipts_mod

    engine_main.STORE_URL = url_a
    engine_main.STORE_B_URL = url_b
    engine_main.ENGINE_ORIGIN = url_eng
    engine_main.ALLOWED_ENGINE_ORIGINS = [url_eng, "http://127.0.0.1:8001", "http://localhost:8001"]
    engine_main.RATE_LIMIT_PER_MINUTE = 300
    engine_main.ledger = receipts_mod.ReceiptLedger(path=tmp_ledger)

    srv_eng = uvicorn.Server(
        uvicorn.Config(engine_main.app, host="127.0.0.1", port=port_eng, log_level="error")
    )
    threading.Thread(target=srv_eng.run, daemon=True).start()

    started_iso = datetime.now(timezone.utc).isoformat()
    confusion: dict[str, dict[str, int]] = {
        p: {"TP": 0, "FP": 0, "FN": 0, "TN": 0} for p in PATTERNS
    }
    mismatches: list[str] = []
    run_rows: list[dict[str, Any]] = []
    clean_checks: list[tuple[str, bool]] = []

    combos = list(itertools.product([False, True], repeat=3))

    try:
        with httpx.Client(timeout=180.0) as client:
            _wait_healthy(client, url_a)
            _wait_healthy(client, url_b)
            _wait_healthy(client, url_eng)

            run_no = 0
            for store_id, store_url in (("A", url_a), ("B", url_b)):
                for basket_on, drip_on, urgency_on in combos:
                    run_no += 1
                    toggles_payload = {
                        "basket_sneaking": basket_on,
                        "drip_pricing": drip_on,
                        "false_urgency": urgency_on,
                    }
                    # 1. Set toggles via the store toggle endpoint and confirm state
                    set_r = client.post(
                        f"{store_url}/admin/toggles",
                        json=toggles_payload,
                        headers={"Origin": url_eng},
                    )
                    set_r.raise_for_status()
                    assert set_r.json()["toggles"] == toggles_payload

                    client.post(f"{url_eng}/api/reset").raise_for_status()

                    # 2. Run POST /api/audit (using live Gemini if configured; on Store B without
                    #    GEMINI_API_KEY, supply only the selector JSON while running real Playwright
                    #    DOM validation + 3x Chromium prover + sandbox preflight).
                    t0 = time.perf_counter()
                    with ExitStack() as stack:
                        if store_id == "B" and not has_live_gemini_creds:
                            os.environ["GEMINI_API_KEY"] = "offline-eval-store-b-selector-key"
                            stack.callback(os.environ.pop, "GEMINI_API_KEY", None)
                            stack.enter_context(
                                patch.object(
                                    explorer,
                                    "_request_gemini_selectors",
                                    return_value=STORE_B_SELECTOR_PLAN_JSON,
                                )
                            )
                            stack.enter_context(
                                patch.object(
                                    patcher,
                                    "_draft_with_gemini_edits",
                                    side_effect=patcher.PatchError("Offline eval: use deterministic fixer"),
                                )
                            )
                        audit_r = client.post(f"{url_eng}/api/audit?store={store_id}")
                    wall_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    audit_r.raise_for_status()
                    body = audit_r.json()

                    verdicts = body["initial_proof"]["verdicts"]
                    row_match = True
                    observed_map: dict[str, str] = {}

                    for pat in PATTERNS:
                        expected_fail = toggles_payload[pat]
                        expected_str = "FAIL" if expected_fail else "PASS"
                        actual_str = verdicts[pat]["verdict"]
                        agr_str = verdicts[pat]["agreement_count"]
                        observed_map[pat] = f"{actual_str} ({agr_str})"

                        if expected_fail and actual_str == "FAIL":
                            confusion[pat]["TP"] += 1
                        elif (not expected_fail) and actual_str == "FAIL":
                            confusion[pat]["FP"] += 1
                            row_match = False
                            mismatches.append(
                                f"Run #{run_no} (Store {store_id}, toggles={toggles_payload}): "
                                f"`{pat}` expected `{expected_str}` but got `{actual_str}` ({agr_str})"
                            )
                        elif expected_fail and actual_str == "PASS":
                            confusion[pat]["FN"] += 1
                            row_match = False
                            mismatches.append(
                                f"Run #{run_no} (Store {store_id}, toggles={toggles_payload}): "
                                f"`{pat}` expected `{expected_str}` but got `{actual_str}` ({agr_str})"
                            )
                        else:
                            confusion[pat]["TN"] += 1

                    is_all_off = not (basket_on or drip_on or urgency_on)
                    no_proposal = body.get("proposal") is None and body.get("status") == "clean"
                    if is_all_off:
                        clean_checks.append((store_id, no_proposal))
                        if not no_proposal:
                            row_match = False
                            mismatches.append(
                                f"Run #{run_no} (Store {store_id}, all toggles OFF): "
                                f"expected `status='clean'` and `proposal=None`, got status={body.get('status')!r}, "
                                f"proposal_present={body.get('proposal') is not None}"
                            )

                    run_rows.append(
                        {
                            "num": run_no,
                            "store": store_id,
                            "toggles": (
                                f"{int(basket_on)}{int(drip_on)}{int(urgency_on)} "
                                f"(B={'ON' if basket_on else 'off'}, D={'ON' if drip_on else 'off'}, U={'ON' if urgency_on else 'off'})"
                            ),
                            "status": body.get("status"),
                            "proposal_none": body.get("proposal") is None,
                            "basket": observed_map["basket_sneaking"],
                            "drip": observed_map["drip_pricing"],
                            "urgency": observed_map["false_urgency"],
                            "wall_ms": wall_ms,
                            "exact_match": row_match,
                        }
                    )
                    print(
                        f"[Eval {run_no:02d}/16] Store {store_id} "
                        f"({int(basket_on)}{int(drip_on)}{int(urgency_on)}) -> "
                        f"status={body.get('status')} match={row_match} ({wall_ms:.1f}ms)"
                    )

                    # 3. Reset after each run
                    client.post(f"{url_eng}/api/reset").raise_for_status()

            # Restore default all-ON sandbox state on both stores
            for su in (url_a, url_b):
                client.post(
                    f"{su}/admin/toggles",
                    json={"basket_sneaking": True, "drip_pricing": True, "false_urgency": True},
                    headers={"Origin": url_eng},
                )
    finally:
        srv_eng.should_exit = True
        proc_a.terminate()
        proc_b.terminate()
        proc_a.wait(timeout=5)
        proc_b.wait(timeout=5)
        tmp_ledger.unlink(missing_ok=True)

    finished_iso = datetime.now(timezone.utc).isoformat()
    total_evals = sum(sum(c.values()) for c in confusion.values())
    total_correct = sum(c["TP"] + c["TN"] for c in confusion.values())
    exact_runs = sum(1 for r in run_rows if r["exact_match"])
    clean_ok_count = sum(1 for _, ok in clean_checks if ok)

    store_b_note = (
        "Live Gemini API (`GEMINI_API_KEY` / Vertex ADC)"
        if has_live_gemini_creds
        else "Offline Store B selector fixture + live Playwright DOM validation & 3x Chromium prover (`GEMINI_API_KEY` unset)"
    )

    DOCS_OUT.parent.mkdir(parents=True, exist_ok=True)
    md = [
        "# DarkPattern Sentinel — 16-Combination Ground-Truth Accuracy Evaluation",
        "",
        f"- **Generated (UTC):** `{finished_iso}` (started `{started_iso}`)",
        f"- **Total Audit Runs:** `{len(run_rows)}` (`8` toggle combinations on Store A + `8` toggle combinations on Store B)",
        f"- **Total Pattern Verdicts Evaluated:** `{total_evals}` (`{len(run_rows)} runs × 3 patterns`, `{len(run_rows) * 3}` fresh Chromium contexts)",
        f"- **Store B Selector Planner Mode:** {store_b_note}",
        f"- **Overall Per-Pattern Accuracy:** **`{_fmt_pct(total_correct, total_evals)}`** (`{total_correct}/{total_evals}`)",
        f"- **Full-Run Exact Match Rate:** **`{_fmt_pct(exact_runs, len(run_rows))}`** (`{exact_runs}/{len(run_rows)}` runs)",
        f"- **Clean-Store (`000`) Zero-Proposal Check:** **`{clean_ok_count}/{len(clean_checks)}`** (`proposal is None` and `status == 'clean'`)",
        "",
        "## Per-Pattern Confusion Matrix (`Toggle ON = Expected FAIL`, `Toggle OFF = Expected PASS`)",
        "",
        "| Pattern | TP | FP | FN | TN | Precision | Recall | Accuracy |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for pat in PATTERNS:
        c = confusion[pat]
        tp, fp, fn, tn = c["TP"], c["FP"], c["FN"], c["TN"]
        tot = tp + fp + fn + tn
        md.append(
            f"| `{pat}` | {tp} | {fp} | {fn} | {tn} | "
            f"{_fmt_pct(tp, tp + fp)} | {_fmt_pct(tp, tp + fn)} | **{_fmt_pct(tp + tn, tot)}** |"
        )

    md.extend(
        [
            "",
            "## Explicit Mismatches",
            "",
        ]
    )
    if mismatches:
        for item in mismatches:
            md.append(f"- {item}")
    else:
        md.append("- **None (`0` mismatches across all 16 runs / 48 pattern verdicts).**")

    md.extend(
        [
            "",
            "## Full 16-Run Execution Log",
            "",
            "| # | Store | Ground-Truth Toggles | Status | `proposal is None` | Basket Sneaking | Drip Pricing | False Urgency | Latency (`ms`) | Match |",
            "| ---: | :---: | --- | --- | :---: | --- | --- | --- | ---: | :---: |",
        ]
    )
    for r in run_rows:
        md.append(
            f"| {r['num']} | `{r['store']}` | `{r['toggles']}` | `{r['status']}` | "
            f"`{r['proposal_none']}` | `{r['basket']}` | `{r['drip']}` | `{r['urgency']}` | "
            f"{r['wall_ms']:.1f} | {'PASS' if r['exact_match'] else 'MISMATCH'} |"
        )
    md.append("")

    DOCS_OUT.write_text("\n".join(md), encoding="utf-8", newline="\n")
    print(
        f"[DONE] Wrote {DOCS_OUT} | runs={len(run_rows)} | "
        f"accuracy={total_correct}/{total_evals} ({_fmt_pct(total_correct, total_evals)}) | "
        f"mismatches={len(mismatches)}"
    )
    if mismatches:
        sys.exit(1)


if __name__ == "__main__":
    main()
