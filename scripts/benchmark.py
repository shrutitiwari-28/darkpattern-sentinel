"""Measured N=10 end-to-end audit benchmark against Store A (:8000) -> docs/benchmark.md."""

from datetime import datetime, timezone
import math
import os
from pathlib import Path
import platform
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

import httpx
import uvicorn

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PYTHON_EXE = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
if not PYTHON_EXE.exists():
    PYTHON_EXE = Path(sys.executable)
DOCS_OUT = PROJECT_ROOT / "docs" / "benchmark.md"
sys.path[:0] = [str(PROJECT_ROOT / "sentinel-engine")]

NUM_RUNS = int(os.getenv("BENCHMARK_RUNS", "10"))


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


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return sorted_vals[lo]
    weight = rank - lo
    return sorted_vals[lo] * (1.0 - weight) + sorted_vals[hi] * weight


def main() -> None:
    port_a = _pick_port(8000)
    port_eng = _pick_port(8001)
    url_a = f"http://127.0.0.1:{port_a}"
    url_eng = f"http://127.0.0.1:{port_eng}"

    tmp_ledger = Path(tempfile.gettempdir()) / f"sentinel-bench-{os.getpid()}.jsonl"
    tmp_ledger.unlink(missing_ok=True)

    env = os.environ.copy()
    env.update(
        {
            "STORE_URL": url_a,
            "ENGINE_ORIGIN": url_eng,
            "RECEIPTS_PATH": str(tmp_ledger),
            "RATE_LIMIT_PER_MINUTE": "240",
        }
    )
    os.environ.update(
        {
            "STORE_URL": url_a,
            "ENGINE_ORIGIN": url_eng,
            "RECEIPTS_PATH": str(tmp_ledger),
            "RATE_LIMIT_PER_MINUTE": "240",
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

    import main as engine_main
    import receipts as receipts_mod

    engine_main.STORE_URL = url_a
    engine_main.ENGINE_ORIGIN = url_eng
    engine_main.ALLOWED_ENGINE_ORIGINS = [url_eng, "http://127.0.0.1:8001", "http://localhost:8001"]
    engine_main.RATE_LIMIT_PER_MINUTE = 240
    engine_main.ledger = receipts_mod.ReceiptLedger(path=tmp_ledger)

    srv_eng = uvicorn.Server(
        uvicorn.Config(engine_main.app, host="127.0.0.1", port=port_eng, log_level="error")
    )
    threading.Thread(target=srv_eng.run, daemon=True).start()

    started_iso = datetime.now(timezone.utc).isoformat()
    runs: list[dict[str, Any]] = []

    try:
        with httpx.Client(timeout=180.0) as client:
            _wait_healthy(client, url_a)
            _wait_healthy(client, url_eng)

            # Lock all 3 dark patterns ON for Store A benchmark consistency
            tgl_resp = client.post(
                f"{url_a}/admin/toggles",
                json={"basket_sneaking": True, "drip_pricing": True, "false_urgency": True},
                headers={"Origin": url_eng},
            )
            tgl_resp.raise_for_status()
            client.post(f"{url_eng}/api/reset").raise_for_status()

            for idx in range(1, NUM_RUNS + 1):
                t0 = time.perf_counter()
                resp = client.post(f"{url_eng}/api/audit?store=A")
                wall_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                resp.raise_for_status()
                payload = resp.json()

                init_proof = payload["initial_proof"]
                verdicts = init_proof["verdicts"]
                sig = tuple(
                    (
                        pat,
                        verdicts[pat]["verdict"],
                        verdicts[pat]["agreement_count"],
                        bool(verdicts[pat]["unanimous"]),
                    )
                    for pat in ("basket_sneaking", "drip_pricing", "false_urgency")
                )
                timings = payload.get("stage_timings_ms") or {}
                runs.append(
                    {
                        "iter": idx,
                        "run_id": payload["run_id"],
                        "wall_ms": wall_ms,
                        "connect_ms": int(timings.get("connect_ms", 0)),
                        "plan_ms": int(timings.get("plan_ms", 0)),
                        "prove_ms": int(timings.get("prove_ms", 0)),
                        "draft_preflight_ms": int(timings.get("draft_preflight_ms", 0)),
                        "planner_source": payload.get("planner_source"),
                        "patch_source": payload.get("patch_source"),
                        "preflight_verdict": payload.get("preflight_verdict"),
                        "unanimous_3_of_3": bool(init_proof["unanimous_3_of_3"]),
                        "signature": sig,
                    }
                )
                print(
                    f"[Benchmark {idx:02d}/{NUM_RUNS:02d}] run_id={payload['run_id']} "
                    f"wall={wall_ms:.1f}ms (plan={timings.get('plan_ms')}ms, "
                    f"prove={timings.get('prove_ms')}ms, preflight={timings.get('draft_preflight_ms')}ms)"
                )
                client.post(f"{url_eng}/api/reset").raise_for_status()
    finally:
        srv_eng.should_exit = True
        proc_a.terminate()
        proc_a.wait(timeout=5)
        tmp_ledger.unlink(missing_ok=True)

    finished_iso = datetime.now(timezone.utc).isoformat()
    sorted_wall = sorted(r["wall_ms"] for r in runs)
    median_ms = round(statistics.median(sorted_wall), 1)
    p95_ms = round(_percentile(sorted_wall, 95.0), 1)
    mean_ms = round(statistics.mean(sorted_wall), 1)
    min_ms = round(sorted_wall[0], 1)
    max_ms = round(sorted_wall[-1], 1)

    med_plan = round(statistics.median(r["plan_ms"] for r in runs), 1)
    med_prove = round(statistics.median(r["prove_ms"] for r in runs), 1)
    med_draft = round(statistics.median(r["draft_preflight_ms"] for r in runs), 1)

    unique_signatures = {r["signature"] for r in runs}
    identical_across_all = len(unique_signatures) == 1
    all_unanimous = all(r["unanimous_3_of_3"] for r in runs)

    DOCS_OUT.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# DarkPattern Sentinel — Store A End-to-End Audit Benchmark",
        "",
        f"- **Generated (UTC):** `{finished_iso}` (started `{started_iso}`)",
        f"- **Runs Executed (`N`):** `{len(runs)}` sequential full `POST /api/audit?store=A` runs (`{len(runs) * 3}` initial Chromium browser contexts + `{len(runs) * 3}` sandbox preflight contexts)",
        f"- **Target Store:** Store A (`{url_a}`, all 3 dark-pattern toggles `ON`)",
        f"- **Runtime Environment:** Python `{platform.python_version()}` on `{platform.system()} {platform.release()}`",
        "",
        "## Latency & Determinism Summary",
        "",
        "| Metric | Measured Value |",
        "| --- | --- |",
        f"| **Median End-to-End Latency (`p50`)** | **{median_ms:.1f} ms** (`{median_ms / 1000.0:.2f} s`) |",
        f"| **p95 End-to-End Latency** | **{p95_ms:.1f} ms** (`{p95_ms / 1000.0:.2f} s`) |",
        f"| Mean End-to-End Latency | `{mean_ms:.1f} ms` |",
        f"| Min / Max End-to-End Latency | `{min_ms:.1f} ms` / `{max_ms:.1f} ms` |",
        f"| Median Stage Breakdown (`plan` / `3x prove` / `draft+preflight`) | `{med_plan:.1f} ms` / `{med_prove:.1f} ms` / `{med_draft:.1f} ms` |",
        f"| **3x Browser Verdict Identical Across All {len(runs)} Runs?** | **{'YES (100% identical)' if identical_across_all else 'NO (variance detected)'}** |",
        f"| **Unanimous `3/3` Context Agreement on Every Run?** | **{'YES' if all_unanimous else 'NO'}** (`{sum(1 for r in runs if r['unanimous_3_of_3'])}/{len(runs)}` runs) |",
        "",
        "## Per-Run Measurements",
        "",
        "| # | Run ID | Total (`ms`) | Plan (`ms`) | 3x Prove (`ms`) | Draft + 3x Preflight (`ms`) | Planner / Patch | Basket | Drip | Urgency |",
        "| --- | --- | ---: | ---: | ---: | ---: | --- | --- | --- | --- |",
    ]
    for r in runs:
        sig_map = {pat: f"{verd} ({agr})" for pat, verd, agr, _ in r["signature"]}
        lines.append(
            f"| {r['iter']} | `{r['run_id']}` | {r['wall_ms']:.1f} | {r['plan_ms']} | {r['prove_ms']} | "
            f"{r['draft_preflight_ms']} | `{r['planner_source']}` / `{r['patch_source']}` | "
            f"`{sig_map['basket_sneaking']}` | `{sig_map['drip_pricing']}` | `{sig_map['false_urgency']}` |"
        )
    lines.append("")

    DOCS_OUT.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    print(
        f"[DONE] Wrote {DOCS_OUT} | N={len(runs)} | median={median_ms:.1f}ms | "
        f"p95={p95_ms:.1f}ms | identical={identical_across_all}"
    )


if __name__ == "__main__":
    main()
