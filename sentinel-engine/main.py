"""DarkPattern Sentinel orchestrator. Run from sentinel-engine/: uvicorn main:app --port 8001"""
import asyncio
from collections import OrderedDict, defaultdict, deque
from contextlib import asynccontextmanager
import json
import logging
import os
from pathlib import Path
import re
import secrets
from threading import Lock
import time
from typing import Any, Literal
import uuid

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import httpx

import patcher
import receipts
from explorer import (
    FallbackSelectorValidationError,
    build_fallback_test_plan,
    classify_gemini_error,
    explore_store,
    log_startup_models,
    redact_secrets,
    resolve_gemini_config,
    run_planner_selftest,
)
from models import (
    ApproveRequest,
    PlannerDiagnostics,
    SnippetPreviewRequest,
    TamperDemoRequest,
    utc_now_iso,
)
from prover import PlaywrightUnavailableError, run_proof_sync
from sandbox_server import SandboxServer
from state_machine import EngineState, engine_state_machine as sm

logger = logging.getLogger("sentinel.main")
pipeline_logger = logging.getLogger("sentinel.pipeline")
pipeline_logger.setLevel(logging.INFO)
if not logging.getLogger().handlers and not pipeline_logger.handlers:
    _pipe_handler = logging.StreamHandler()
    _pipe_handler.setFormatter(logging.Formatter("%(message)s"))
    pipeline_logger.addHandler(_pipe_handler)
PipelineStage = Literal[
    "connect",
    "plan",
    "prove",
    "draft_preflight",
    "approve",
    "re_prove",
    "seal",
]


def emit_pipeline_log(
    *,
    run_id: str | None,
    stage: PipelineStage | str,
    event: str = "stage_complete",
    level: int = logging.INFO,
    **fields: Any,
) -> dict[str, Any]:
    """Emit a single-line structured JSON pipeline event containing run_id and stage."""
    entry: dict[str, Any] = {
        "timestamp": utc_now_iso(),
        "service": "sentinel-engine",
        "run_id": run_id,
        "stage": stage,
        "event": event,
        **fields,
    }
    pipeline_logger.log(level, json.dumps(entry, sort_keys=True, default=str))
    return entry

STORE_URL = os.getenv("STORE_URL", "http://127.0.0.1:8000").rstrip("/")
STORE_B_URL = os.getenv("STORE_B_URL", "http://127.0.0.1:8002").rstrip("/")
ENGINE_ORIGIN = os.getenv("ENGINE_ORIGIN", "http://127.0.0.1:8001").rstrip("/")
ALLOWED_ENGINE_ORIGINS = sorted(
    {
        ENGINE_ORIGIN,
        "http://127.0.0.1:8001",
        "http://localhost:8001",
    }
    | ({os.getenv("ADDITIONAL_ALLOWED_ORIGIN", "").rstrip("/")} - {""})
)
RATE_LIMIT_PER_MINUTE = int(os.getenv("RATE_LIMIT_PER_MINUTE", "20"))
APPROVAL_IDLE_TIMEOUT_SECONDS = int(os.getenv("APPROVAL_IDLE_TIMEOUT_SECONDS", "600"))
APPROVAL_NONCE_COOKIE = "sentinel_approval_nonce"
ACTIVE_EXECUTION_STATES = frozenset(
    {EngineState.EXPLORING, EngineState.PROVING, EngineState.RE_PROVING}
)
STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_HTML = STATIC_DIR / "index.html"
NO_CACHE_HEADERS = {"Cache-Control": "no-store, no-cache, must-revalidate"}
ledger = receipts.ReceiptLedger()
_busy = asyncio.Lock()
_rate_lock = Lock()
_rate_buckets: dict[str, deque[float]] = defaultdict(deque)
_active_target: dict[str, Any] = {
    "store": "A",
    "store_url": STORE_URL,
    "store_dir": patcher.DEFAULT_STORE_DIR,
}
_stage_timings_ms: dict[str, int] = {}
_run_snapshots: OrderedDict[str, dict[str, Any]] = OrderedDict()
MAX_RUN_SNAPSHOTS = 64
_REPORT_GUIDELINES: dict[str, str] = {
    "basket_sneaking": "Evidence of pattern under CCPA 2023 Guidelines, Annexure I, Clause 2 (Basket Sneaking)",
    "drip_pricing": "Evidence of pattern under CCPA 2023 Guidelines, Annexure I, Clause 3 (Drip Pricing)",
    "false_urgency": "Evidence of pattern under CCPA 2023 Guidelines, Annexure I, Clause 1 (False Urgency)",
}


def _record_run_snapshot(run_id: str, snapshot: dict[str, Any]) -> None:
    _run_snapshots[run_id] = snapshot
    _run_snapshots.move_to_end(run_id)
    while len(_run_snapshots) > MAX_RUN_SNAPSHOTS:
        _run_snapshots.popitem(last=False)
_approval_entered_at: float | None = None
_approval_last_activity: float | None = None
_approval_nonce: str | None = None
_approval_nonce_run_id: str | None = None


def _clock() -> float:
    return time.monotonic()


def _is_https_request(request: Request) -> bool:
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if forwarded_proto == "https":
        return True
    if (request.headers.get("x-forwarded-ssl") or "").strip().lower() == "on":
        return True
    return request.url.scheme == "https"


def _set_approval_cookie(response: Response, request: Request, nonce: str) -> None:
    response.set_cookie(
        key=APPROVAL_NONCE_COOKIE,
        value=nonce,
        max_age=APPROVAL_IDLE_TIMEOUT_SECONDS,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
        path="/",
    )


def _clear_approval_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        key=APPROVAL_NONCE_COOKIE,
        path="/",
        samesite="lax",
        secure=_is_https_request(request),
        httponly=True,
    )


def _clear_approval_guard_state() -> None:
    global _approval_entered_at, _approval_last_activity, _approval_nonce, _approval_nonce_run_id
    _approval_entered_at = None
    _approval_last_activity = None
    _approval_nonce = None
    _approval_nonce_run_id = None


def _start_approval_session(run_id: str, nonce: str | None = None) -> str:
    global _approval_entered_at, _approval_last_activity, _approval_nonce, _approval_nonce_run_id
    now = _clock()
    token = nonce or secrets.token_urlsafe(32)
    _approval_entered_at = now
    _approval_last_activity = now
    _approval_nonce = token
    _approval_nonce_run_id = run_id
    return token


def _touch_approval_activity() -> None:
    global _approval_last_activity
    if sm.state == EngineState.AWAITING_APPROVAL:
        _approval_last_activity = _clock()


def _is_awaiting_approval_stale(now: float | None = None) -> bool:
    if sm.state != EngineState.AWAITING_APPROVAL or _approval_last_activity is None:
        return False
    current = _clock() if now is None else now
    return (current - _approval_last_activity) >= APPROVAL_IDLE_TIMEOUT_SECONDS


def _maybe_auto_reset_stale_approval() -> bool:
    """Auto-reset stale AWAITING_APPROVAL runs after 600s idle; never touch active execution states."""
    if sm.state in ACTIVE_EXECUTION_STATES:
        return False
    if not _is_awaiting_approval_stale():
        return False
    idle_s = (_clock() - _approval_last_activity) if _approval_last_activity is not None else 0.0
    logger.info(
        "Auto-resetting stale AWAITING_APPROVAL run %s after %.1fs of inactivity.",
        sm.run_id,
        idle_s,
    )
    _stage_timings_ms.clear()
    _clear_approval_guard_state()
    sm.reset()
    return True


def _verify_approval_nonce(request: Request, run_id: str) -> None:
    cookie_nonce = (request.cookies.get(APPROVAL_NONCE_COOKIE) or "").strip()
    if (
        not _approval_nonce
        or _approval_nonce_run_id != run_id
        or not cookie_nonce
        or not secrets.compare_digest(cookie_nonce, _approval_nonce)
    ):
        raise HTTPException(
            status_code=403,
            detail="ApprovalNonceError: missing or invalid per-run approval nonce cookie.",
        )


def _enforce_same_origin(request: Request) -> None:
    """Reject cross-origin browser POSTs on mutating audit/approve endpoints."""
    host = request.headers.get("host", "")
    self_origin = f"{request.url.scheme}://{host}".rstrip("/") if host else ""
    allowed = set(ALLOWED_ENGINE_ORIGINS) | ({self_origin} - {""})

    origin = (request.headers.get("origin") or "").rstrip("/")
    if origin:
        if origin not in allowed:
            raise HTTPException(
                status_code=403,
                detail=f"Cross-origin request forbidden ({origin}).",
            )
        return

    referer = request.headers.get("referer") or ""
    if referer and not any(referer.startswith(a + "/") or referer == a for a in allowed):
        raise HTTPException(
            status_code=403,
            detail="Cross-origin referer forbidden.",
        )


def _enforce_rate_limit(request: Request) -> None:
    """Simple per-IP sliding 60-second rate limiter on POST /api/audit and /api/approve."""
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    client_ip = forwarded or (request.client.host if request.client else "unknown")
    now = time.monotonic()
    window = 60.0
    with _rate_lock:
        q = _rate_buckets[client_ip]
        while q and (now - q[0]) > window:
            q.popleft()
        if len(q) >= RATE_LIMIT_PER_MINUTE:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded ({RATE_LIMIT_PER_MINUTE}/min for {client_ip}).",
            )
        q.append(now)


def _resolve_store_target(store: str | None = None, custom_url: str | None = None) -> dict[str, Any]:
    choice = (store or "A").strip().upper()
    if choice == "B":
        url = (custom_url or os.getenv("STORE_B_URL") or STORE_B_URL).rstrip("/")
        return {"store": "B", "store_url": url, "store_dir": patcher.STORE_B_DIR}
    url = (custom_url or os.getenv("STORE_URL") or STORE_URL).rstrip("/")
    return {"store": "A", "store_url": url, "store_dir": patcher.DEFAULT_STORE_DIR}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await asyncio.to_thread(ledger.rebuild)
    await asyncio.to_thread(log_startup_models)
    yield


app = FastAPI(title="DarkPattern Sentinel", version="3.3.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ENGINE_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Accept", "Origin"],
)
STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.exception_handler(Exception)
async def unhandled_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error in Sentinel Engine: %s", exc)
    return JSONResponse(
        status_code=500,
        content={
            "detail": f"{exc.__class__.__name__}: {exc}",
            "state": sm.state.value,
        },
    )


def _d(model: Any) -> Any:
    return model.model_dump(mode="json") if model is not None else None


def _payload() -> dict[str, Any]:
    chain = receipts.verify_chain(ledger.path)
    loaded_receipts = [_d(r) for r in receipts.load_receipts(ledger.path)]
    return {
        "state": sm.state.value,
        "run_id": sm.run_id,
        "history": sm.history,
        "active_store": _active_target["store"],
        "store_url": _active_target["store_url"],
        "store_a_url": os.getenv("STORE_URL", STORE_URL).rstrip("/"),
        "store_b_url": os.getenv("STORE_B_URL", STORE_B_URL).rstrip("/"),
        "sandbox_root": str(patcher.get_sandbox_root()),
        "planner_source": sm.test_plan.planner_source if sm.test_plan else None,
        "planner_diagnostics": _d(sm.test_plan.planner_diagnostics) if sm.test_plan else None,
        "patch_source": sm.patch_proposal.patch_source if sm.patch_proposal else None,
        "preflight_verdict": sm.patch_proposal.preflight_verdict if sm.patch_proposal else None,
        "test_plan": _d(sm.test_plan),
        "initial_proof": _d(sm.initial_proof),
        "proposal": _d(sm.patch_proposal),
        "diff_hash": sm.patch_proposal.diff_hash if sm.patch_proposal else None,
        "re_proof": _d(sm.re_proof),
        "receipt": _d(sm.receipt),
        "receipts": loaded_receipts,
        "rejection_count": sm.rejection_count,
        "allowlist": list(patcher.PATCH_ALLOWLIST),
        "stage_timings_ms": dict(_stage_timings_ms),
        "approval_idle_timeout_seconds": APPROVAL_IDLE_TIMEOUT_SECONDS,
        "approval_idle_seconds": (
            round(max(0.0, _clock() - _approval_last_activity), 1)
            if sm.state == EngineState.AWAITING_APPROVAL and _approval_last_activity is not None
            else None
        ),
        "tamper_demo_enabled": os.getenv("ENABLE_TAMPER_DEMO", "").strip() == "1",
        "chain": chain,
        "chain_valid": chain["valid"],
    }


async def _plan(target_store_url: str):
    t0 = time.perf_counter()
    try:
        return await asyncio.to_thread(lambda: asyncio.run(explore_store(target_store_url)))
    except (PlaywrightUnavailableError, FallbackSelectorValidationError):
        raise
    except Exception as exc:
        reason, err_cls = classify_gemini_error(exc)
        logger.warning(
            "Explorer execution fell back in _plan for %s (%s/%s): %s",
            target_store_url,
            reason,
            err_cls,
            redact_secrets(str(exc)),
        )
        cfg = resolve_gemini_config()
        diag = PlannerDiagnostics(
            model=cfg["model"],
            auth_mode=cfg["auth_mode"],
            key_present=cfg["key_present"],
            error_class=err_cls,
            error_message=redact_secrets(str(exc)),
            selectors_valid=None,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            fallback_reason=reason,
        )
        return build_fallback_test_plan(target_store_url, diagnostics=diag)


def _fail_and_reset(exc: Exception) -> None:
    _clear_approval_guard_state()
    sm.reset()
    if isinstance(exc, PlaywrightUnavailableError):
        raise HTTPException(503, f"Playwright unavailable: {exc}")
    raise HTTPException(500, f"{exc.__class__.__name__}: {exc}")


@app.get("/", response_class=HTMLResponse)
async def index():
    if INDEX_HTML.exists():
        return FileResponse(INDEX_HTML, headers=NO_CACHE_HEADERS)
    return HTMLResponse("<h1>DarkPattern Sentinel</h1><p>static/index.html not found yet.</p>")


async def _probe_http_service(base_url: str, timeout_s: float = 3.0) -> dict[str, Any]:
    target = f"{base_url.rstrip('/')}/health"
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.get(target)
        elapsed = int((time.perf_counter() - t0) * 1000)
        ok = resp.status_code == 200
        return {
            "ok": ok,
            "status": "ok" if ok else "error",
            "url": base_url.rstrip("/"),
            "http_status": resp.status_code,
            "latency_ms": elapsed,
            "detail": None if ok else f"HTTP {resp.status_code}",
        }
    except Exception as exc:
        elapsed = int((time.perf_counter() - t0) * 1000)
        return {
            "ok": False,
            "status": "unreachable",
            "url": base_url.rstrip("/"),
            "http_status": None,
            "latency_ms": elapsed,
            "detail": redact_secrets(f"{exc.__class__.__name__}: {exc}"),
        }


def _probe_chromium_sync() -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            version = browser.version
            browser.close()
        return {
            "ok": True,
            "status": "ok",
            "version": version,
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "detail": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": "unavailable",
            "version": None,
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "detail": redact_secrets(f"{exc.__class__.__name__}: {exc}"),
        }


async def _probe_chromium(timeout_s: float = 10.0) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        return await asyncio.wait_for(asyncio.to_thread(_probe_chromium_sync), timeout=timeout_s)
    except Exception as exc:
        return {
            "ok": False,
            "status": "unavailable",
            "version": None,
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "detail": redact_secrets(f"{exc.__class__.__name__}: {exc}"),
        }


def _probe_gcs_bucket_sync() -> dict[str, Any]:
    bucket_name = (os.getenv("GCS_BUCKET") or "").strip()
    if not bucket_name:
        return {
            "ok": True,
            "configured": False,
            "status": "not_configured",
            "bucket": None,
            "latency_ms": 0,
            "detail": "GCS_BUCKET not set; using local JSONL receipt ledger.",
        }
    t0 = time.perf_counter()
    try:
        client = receipts._get_gcs_client(getattr(ledger, "_gcs_client", None))
        bucket = client.bucket(bucket_name)
        exists = bool(bucket.exists())
        elapsed = int((time.perf_counter() - t0) * 1000)
        return {
            "ok": exists,
            "configured": True,
            "status": "ok" if exists else "not_found",
            "bucket": bucket_name,
            "latency_ms": elapsed,
            "detail": None if exists else f"Bucket {bucket_name!r} was not found.",
        }
    except Exception as exc:
        elapsed = int((time.perf_counter() - t0) * 1000)
        return {
            "ok": False,
            "configured": True,
            "status": "unreachable",
            "bucket": bucket_name,
            "latency_ms": elapsed,
            "detail": redact_secrets(f"{exc.__class__.__name__}: {exc}"),
        }


async def _probe_gcs_bucket(timeout_s: float = 5.0) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        return await asyncio.wait_for(asyncio.to_thread(_probe_gcs_bucket_sync), timeout=timeout_s)
    except Exception as exc:
        return {
            "ok": False,
            "configured": True,
            "status": "unreachable",
            "bucket": (os.getenv("GCS_BUCKET") or "").strip() or None,
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "detail": redact_secrets(f"{exc.__class__.__name__}: {exc}"),
        }


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "sentinel-engine",
        "state": sm.state.value,
        "store_url": STORE_URL,
        "sandbox_root": str(patcher.get_sandbox_root()),
    }


@app.get("/api/health/deep")
async def deep_health() -> dict[str, Any]:
    store_a_url = (os.getenv("STORE_URL") or STORE_URL).rstrip("/")
    store_b_url = (os.getenv("STORE_B_URL") or STORE_B_URL).rstrip("/")
    store_a, store_b, chromium, gcs_bucket = await asyncio.gather(
        _probe_http_service(store_a_url),
        _probe_http_service(store_b_url),
        _probe_chromium(),
        _probe_gcs_bucket(),
    )
    all_ok = bool(store_a["ok"] and store_b["ok"] and chromium["ok"] and gcs_bucket["ok"])
    if all_ok:
        overall = "ok"
    elif chromium["ok"] and (store_a["ok"] or store_b["ok"]):
        overall = "degraded"
    else:
        overall = "unhealthy"
    checks = {
        "store_a": store_a,
        "store_b": store_b,
        "chromium": chromium,
        "gcs_bucket": gcs_bucket,
    }
    return {
        "status": overall,
        "ok": all_ok,
        "service": "sentinel-engine",
        "state": sm.state.value,
        "timestamp": utc_now_iso(),
        "checks": checks,
        **checks,
    }


@app.get("/api/planner/selftest")
async def api_planner_selftest() -> dict[str, Any]:
    diag = await asyncio.to_thread(run_planner_selftest)
    return diag.model_dump(mode="json")


@app.get("/api/state")
async def api_state() -> dict[str, Any]:
    if not _busy.locked():
        _maybe_auto_reset_stale_approval()
    return _payload()


@app.post("/api/audit")
async def api_audit(
    request: Request,
    response: Response,
    store: str = Query(default="A", description="Target store A or B"),
    store_url: str | None = Query(default=None, description="Optional explicit store base URL"),
    drafter: Literal["gemini", "deterministic"] = Query(default="gemini"),
) -> Any:
    _enforce_same_origin(request)
    _enforce_rate_limit(request)
    if sm.state in ACTIVE_EXECUTION_STATES or _busy.locked():
        raise HTTPException(409, "An audit or approval is already running.")
    async with _busy:
        if sm.state in ACTIVE_EXECUTION_STATES:
            raise HTTPException(
                409,
                f"Cannot preempt active run while engine is {sm.state.value}.",
            )
        if sm.state == EngineState.AWAITING_APPROVAL:
            if not _maybe_auto_reset_stale_approval():
                raise HTTPException(
                    409,
                    "Engine is AWAITING_APPROVAL; approve, reject, or POST /api/reset first.",
                )
        elif sm.state != EngineState.IDLE:
            raise HTTPException(409, f"Engine is {sm.state.value}; POST /api/reset first.")

        target = _resolve_store_target(store=store, custom_url=store_url)
        _active_target.update(target)
        _stage_timings_ms.clear()
        _clear_approval_guard_state()
        run_nonce = secrets.token_urlsafe(32)
        try:
            t_connect = time.perf_counter()
            sm.transition(EngineState.EXPLORING)
            run_id = sm.run_id or f"run-{uuid.uuid4().hex[:12]}"
            sm.run_id = run_id
            _stage_timings_ms["connect_ms"] = max(1, int((time.perf_counter() - t_connect) * 1000))
            emit_pipeline_log(
                run_id=run_id,
                stage="connect",
                store=target["store"],
                store_url=target["store_url"],
                duration_ms=_stage_timings_ms["connect_ms"],
            )

            t_plan = time.perf_counter()
            plan = await _plan(target["store_url"])
            sm.test_plan = plan
            _stage_timings_ms["plan_ms"] = int((time.perf_counter() - t_plan) * 1000)
            emit_pipeline_log(
                run_id=run_id,
                stage="plan",
                plan_id=plan.plan_id,
                planner_source=plan.planner_source,
                fallback_reason=(
                    plan.planner_diagnostics.fallback_reason if plan.planner_diagnostics else None
                ),
                duration_ms=_stage_timings_ms["plan_ms"],
            )

            t_prove = time.perf_counter()
            sm.transition(EngineState.PROVING)
            proof = await asyncio.to_thread(run_proof_sync, plan, run_id, "initial")
            sm.initial_proof = proof
            _stage_timings_ms["prove_ms"] = int((time.perf_counter() - t_prove) * 1000)
            emit_pipeline_log(
                run_id=run_id,
                stage="prove",
                verdict=proof.verdict,
                any_detected=proof.any_dark_pattern_detected,
                unanimous_3_of_3=proof.unanimous_3_of_3,
                duration_ms=_stage_timings_ms["prove_ms"],
            )

            if not proof.any_dark_pattern_detected:
                _stage_timings_ms["draft_preflight_ms"] = 0
                emit_pipeline_log(
                    run_id=run_id,
                    stage="draft_preflight",
                    event="stage_skipped",
                    reason="zero_findings",
                    duration_ms=0,
                )
                body = {
                    "status": "clean",
                    "run_id": run_id,
                    "test_plan": _d(plan),
                    "initial_proof": _d(proof),
                    "stage_timings_ms": dict(_stage_timings_ms),
                }
                _record_run_snapshot(
                    run_id,
                    {
                        "status": "clean",
                        "store": target["store"],
                        "target_url": target["store_url"],
                        "test_plan": _d(plan),
                        "initial_proof": _d(proof),
                        "proposal": None,
                        "re_proof": None,
                        "receipt": None,
                        "stage_timings_ms": dict(_stage_timings_ms),
                    },
                )
                _clear_approval_guard_state()
                _clear_approval_cookie(response, request)
                sm.reset()
                return {**_payload(), **body}

            t_draft = time.perf_counter()
            run_dir = patcher.prepare_sandbox(run_id, store_dir=target["store_dir"])
            sm.patch_proposal = await asyncio.to_thread(
                patcher.generate_proposal,
                run_dir,
                run_id,
                proof,
                1,
                drafter,
                plan,
            )
            _stage_timings_ms["draft_preflight_ms"] = int((time.perf_counter() - t_draft) * 1000)
            emit_pipeline_log(
                run_id=run_id,
                stage="draft_preflight",
                proposal_id=sm.patch_proposal.proposal_id,
                patch_source=sm.patch_proposal.patch_source,
                preflight_verdict=sm.patch_proposal.preflight_verdict,
                diff_hash=sm.patch_proposal.diff_hash,
                files_touched=sm.patch_proposal.files_touched,
                duration_ms=_stage_timings_ms["draft_preflight_ms"],
            )
            sm.transition(EngineState.AWAITING_APPROVAL)
            _record_run_snapshot(
                run_id,
                {
                    "status": "awaiting_approval",
                    "store": target["store"],
                    "target_url": target["store_url"],
                    "test_plan": _d(plan),
                    "initial_proof": _d(proof),
                    "proposal": _d(sm.patch_proposal),
                    "re_proof": None,
                    "receipt": None,
                    "stage_timings_ms": dict(_stage_timings_ms),
                },
            )
            _start_approval_session(run_id, nonce=run_nonce)
            _set_approval_cookie(response, request, run_nonce)
        except FallbackSelectorValidationError as exc:
            emit_pipeline_log(
                run_id=sm.run_id,
                stage="plan",
                event="stage_failed",
                level=logging.WARNING,
                planner_source="fallback",
                fallback_reason=exc.diagnostics.fallback_reason,
                detail=redact_secrets(str(exc)),
            )
            _clear_approval_guard_state()
            sm.reset()
            return JSONResponse(
                status_code=422,
                content={
                    "detail": str(exc),
                    "planner_source": "fallback",
                    "planner_diagnostics": exc.diagnostics.model_dump(mode="json"),
                    "active_store": target["store"],
                },
            )
        except HTTPException:
            raise
        except Exception as exc:
            _fail_and_reset(exc)
        return {"status": "awaiting_approval", **_payload()}


@app.post("/api/approve")
async def api_approve(req: ApproveRequest, request: Request, response: Response) -> dict[str, Any]:
    _enforce_same_origin(request)
    _enforce_rate_limit(request)
    if _busy.locked():
        raise HTTPException(409, "An audit or approval is already running.")
    async with _busy:
        if _maybe_auto_reset_stale_approval():
            _clear_approval_cookie(response, request)
            raise HTTPException(
                409,
                f"Approval window expired after {APPROVAL_IDLE_TIMEOUT_SECONDS}s of inactivity; run POST /api/audit again.",
            )
        if sm.state != EngineState.AWAITING_APPROVAL:
            raise HTTPException(409, f"Nothing to approve; engine is {sm.state.value}.")

        proposal, plan = sm.patch_proposal, sm.test_plan
        run_id = sm.run_id or (proposal.run_id if proposal else None)
        if not proposal or not plan or not run_id:
            raise HTTPException(409, "Incomplete approval state; run POST /api/audit again.")

        _verify_approval_nonce(request, run_id)

        run_dir = patcher.get_sandbox_root() / run_id
        if not run_dir.exists():
            run_dir = patcher.prepare_sandbox(run_id, store_dir=_active_target["store_dir"])

        submitted_hash = req.resolved_hash()
        approved_at = utc_now_iso()
        try:
            patcher.apply_patch(run_dir, proposal, submitted_hash)
            emit_pipeline_log(
                run_id=run_id,
                stage="approve",
                proposal_id=proposal.proposal_id,
                diff_hash=proposal.diff_hash,
                approver=req.approver,
            )
        except (patcher.HashMismatchError, patcher.AllowlistViolationError) as exc:
            _touch_approval_activity()
            sm.rejection_count += 1
            emit_pipeline_log(
                run_id=run_id,
                stage="approve",
                event="approval_rejected",
                level=logging.WARNING,
                error_class=exc.__class__.__name__,
            )
            raise HTTPException(
                status_code=403,
                detail=f"{exc.__class__.__name__}: {exc}",
            )
        except patcher.PatchError as exc:
            raise HTTPException(status_code=422, detail=f"{exc.__class__.__name__}: {exc}")

        try:
            proposal.status = "approved"
            t_reprove = time.perf_counter()
            sm.transition(EngineState.RE_PROVING)
            with SandboxServer(run_dir) as srv:
                re_proof = await asyncio.to_thread(
                    run_proof_sync, plan, run_id, "re_proof", srv.url
                )
            _stage_timings_ms["re_prove_ms"] = int((time.perf_counter() - t_reprove) * 1000)
            sm.re_proof = re_proof
            emit_pipeline_log(
                run_id=run_id,
                stage="re_prove",
                verdict=re_proof.verdict,
                unanimous_3_of_3=re_proof.unanimous_3_of_3,
                duration_ms=_stage_timings_ms["re_prove_ms"],
            )
            receipt = ledger.append(
                receipts.build_receipt(
                    run_id=run_id,
                    plan=plan,
                    proposal=proposal,
                    before=sm.initial_proof,
                    after=re_proof,
                    approved_at=approved_at,
                )
            )
            sm.receipt = receipt
            emit_pipeline_log(
                run_id=run_id,
                stage="seal",
                receipt_id=receipt.receipt_id,
                sha256=receipt.sha256,
                prev_sha256=receipt.prev_sha256,
            )
            sm.transition(EngineState.DONE)
            _record_run_snapshot(
                run_id,
                {
                    "status": "sealed",
                    "store": _active_target["store"],
                    "target_url": _active_target["store_url"],
                    "test_plan": _d(plan),
                    "initial_proof": _d(sm.initial_proof),
                    "proposal": _d(proposal),
                    "re_proof": _d(re_proof),
                    "receipt": _d(receipt),
                    "stage_timings_ms": dict(_stage_timings_ms),
                },
            )
            _clear_approval_guard_state()
            _clear_approval_cookie(response, request)
        except HTTPException:
            raise
        except Exception as exc:
            _fail_and_reset(exc)
        return {"status": "done", **_payload()}


@app.post("/api/reject")
async def api_reject(request: Request, response: Response) -> dict[str, Any]:
    """Human reject action: leaves sandbox untouched and regenerates proposal once."""
    _enforce_same_origin(request)
    _enforce_rate_limit(request)
    if _busy.locked():
        raise HTTPException(409, "An audit or approval is already running.")
    async with _busy:
        if _maybe_auto_reset_stale_approval():
            _clear_approval_cookie(response, request)
            raise HTTPException(
                409,
                f"Approval window expired after {APPROVAL_IDLE_TIMEOUT_SECONDS}s of inactivity; run POST /api/audit again.",
            )
        if sm.state != EngineState.AWAITING_APPROVAL:
            raise HTTPException(409, f"Cannot reject when engine is {sm.state.value}.")
        proposal, proof = sm.patch_proposal, sm.initial_proof
        run_id = sm.run_id or (proposal.run_id if proposal else None)
        if not proposal or not proof or not run_id:
            raise HTTPException(409, "Missing proposal state.")

        _verify_approval_nonce(request, run_id)
        _touch_approval_activity()
        sm.rejection_count += 1
        proposal.status = "rejected"
        if proposal.attempt >= 2:
            _clear_approval_guard_state()
            _clear_approval_cookie(response, request)
            sm.reset()
            return {
                "status": "halted_after_second_reject",
                **_payload(),
            }
        run_dir = patcher.get_sandbox_root() / run_id
        if not run_dir.exists():
            run_dir = patcher.prepare_sandbox(run_id, store_dir=_active_target["store_dir"])
        sm.patch_proposal = await asyncio.to_thread(
            patcher.generate_proposal,
            run_dir,
            run_id,
            proof,
            proposal.attempt + 1,
            "gemini",
            sm.test_plan,
        )
        _touch_approval_activity()
        if run_id in _run_snapshots:
            _run_snapshots[run_id]["proposal"] = _d(sm.patch_proposal)
        if _approval_nonce:
            _set_approval_cookie(response, request, _approval_nonce)
        return {"status": "regenerated", **_payload()}


@app.post("/api/reset")
async def api_reset(request: Request, response: Response) -> dict[str, Any]:
    _enforce_same_origin(request)
    if sm.state in ACTIVE_EXECUTION_STATES or _busy.locked():
        raise HTTPException(
            409,
            f"Cannot reset while an active run is in {sm.state.value}.",
        )
    _stage_timings_ms.clear()
    _clear_approval_guard_state()
    _clear_approval_cookie(response, request)
    sm.reset()
    return _payload()


@app.post("/api/snippet/preview")
async def api_snippet_preview(req: SnippetPreviewRequest) -> dict[str, Any]:
    """Static HTML snippet inspection fallback (advisory preview only; no live 3x browser seal)."""
    html = req.html
    basket_match = re.search(
        r"<input\b[^>]*type=[\"']?checkbox[\"']?[^>]*\bchecked\b[^>]*>",
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    drip_match = re.search(
        r"(handling\s+fee|platform\s+fee|convenience\s+fee|service\s+fee|regulatory\s+surcharge|data-drip-enabled\s*=\s*[\"']true[\"'])",
        html,
        flags=re.IGNORECASE,
    )
    urgency_match = re.search(
        r"(data-initial-seconds|expires\s+soon|lock\s+expires|flash\s+deal|hurry|05:00)",
        html,
        flags=re.IGNORECASE,
    )
    findings = [
        {
            "pattern": "basket_sneaking",
            "detected": bool(basket_match),
            "guideline": "CCPA 2023 Annexure I, Clause 2 (Basket Sneaking)",
            "snippet": (basket_match.group(0)[:120] if basket_match else "No pre-ticked checkbox found"),
        },
        {
            "pattern": "drip_pricing",
            "detected": bool(drip_match),
            "guideline": "CCPA 2023 Annexure I, Clause 3 (Drip Pricing)",
            "snippet": (drip_match.group(0)[:120] if drip_match else "No hidden fee marker found"),
        },
        {
            "pattern": "false_urgency",
            "detected": bool(urgency_match),
            "guideline": "CCPA 2023 Annexure I, Clause 1 (False Urgency)",
            "snippet": (urgency_match.group(0)[:120] if urgency_match else "No countdown reset marker found"),
        },
    ]
    return {
        "mode": "static_snippet_preview",
        "sealed": False,
        "advisory_note": "Static snippet preview only. Live 3x Chromium sandbox execution is required for deterministic proof and a SHA-256 receipt.",
        "detected_count": sum(1 for f in findings if f["detected"]),
        "findings": findings,
    }


@app.get("/api/receipts")
async def api_receipts() -> dict[str, Any]:
    chain = receipts.verify_chain(ledger.path)
    return {
        "count": chain["count"],
        "chain_valid": chain["valid"],
        "chain": chain,
        "receipts": [_d(r) for r in receipts.load_receipts(ledger.path)],
    }


@app.post("/api/demo/tamper")
async def api_demo_tamper(req: TamperDemoRequest) -> dict[str, Any]:
    if os.getenv("ENABLE_TAMPER_DEMO", "").strip() != "1":
        raise HTTPException(
            status_code=403,
            detail="Tamper demo is disabled. Set ENABLE_TAMPER_DEMO=1 to enable non-destructive tamper simulation.",
        )
    try:
        result = await asyncio.to_thread(
            receipts.simulate_tamper,
            ledger.path,
            req.index,
            req.field,
        )
        return result
    except IndexError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_EVIDENCE_FILE_RE = re.compile(r"^(initial|re_proof)-(cart|checkout)\.png$")


@app.get("/api/evidence/{run_id}/{filename}")
async def get_evidence_png(run_id: str, filename: str):
    if not _RUN_ID_RE.fullmatch(run_id) or not _EVIDENCE_FILE_RE.fullmatch(filename):
        raise HTTPException(status_code=400, detail="Invalid run_id or evidence filename.")
    root = patcher.get_sandbox_root()
    target = (root / run_id / "evidence" / filename).resolve()
    if not target.is_relative_to(root):
        raise HTTPException(status_code=400, detail="Invalid evidence path.")
    if not target.is_file():
        restored = await asyncio.to_thread(
            receipts.download_evidence_from_gcs, run_id, filename, target
        )
        if not restored or not target.is_file():
            raise HTTPException(
                status_code=404,
                detail=f"Evidence screenshot {filename!r} not found for {run_id!r}.",
            )
    return FileResponse(target, media_type="image/png", headers=NO_CACHE_HEADERS)


@app.get("/api/report/{run_id}")
async def get_run_report(run_id: str) -> dict[str, Any]:
    """Return structured JSON compliance-check report for a run_id (active, clean, or ledger-sealed)."""
    if not _RUN_ID_RE.fullmatch(run_id):
        raise HTTPException(status_code=400, detail="Invalid run_id.")

    chain = receipts.verify_chain(ledger.path)
    all_receipts = receipts.load_receipts(ledger.path)
    matched_receipt = next((r for r in reversed(all_receipts) if r.run_id == run_id), None)
    snap = _run_snapshots.get(run_id)

    if matched_receipt is None and snap is None:
        if sm.run_id == run_id and sm.initial_proof is not None:
            snap = {
                "status": "sealed" if sm.receipt else "awaiting_approval",
                "store": _active_target["store"],
                "target_url": _active_target["store_url"],
                "test_plan": _d(sm.test_plan),
                "initial_proof": _d(sm.initial_proof),
                "proposal": _d(sm.patch_proposal),
                "re_proof": _d(sm.re_proof),
                "receipt": _d(sm.receipt),
                "stage_timings_ms": dict(_stage_timings_ms),
            }
        else:
            raise HTTPException(status_code=404, detail=f"Report for run {run_id!r} not found.")

    init_proof = (
        _d(matched_receipt.before_proof)
        if matched_receipt is not None
        else (snap or {}).get("initial_proof")
    )
    after_proof = (
        _d(matched_receipt.after_proof)
        if matched_receipt is not None
        else (snap or {}).get("re_proof")
    )
    rcpt_dict = _d(matched_receipt) if matched_receipt is not None else (snap or {}).get("receipt")
    prop_dict = (snap or {}).get("proposal")
    plan_dict = (snap or {}).get("test_plan")

    init_verdicts = (init_proof or {}).get("verdicts") or {}
    after_verdicts = (after_proof or {}).get("verdicts") or {}

    findings_out: list[dict[str, Any]] = []
    initial_detected = 0
    remaining_detected = 0

    for pat_key in ("basket_sneaking", "drip_pricing", "false_urgency"):
        v_init = init_verdicts.get(pat_key) or {}
        v_after = after_verdicts.get(pat_key)
        is_init_fail = v_init.get("verdict") == "FAIL"
        if is_init_fail:
            initial_detected += 1
        if v_after is not None:
            if v_after.get("verdict") == "FAIL":
                remaining_detected += 1
        elif is_init_fail:
            remaining_detected += 1

        findings_out.append(
            {
                "pattern": pat_key,
                "guideline": _REPORT_GUIDELINES[pat_key],
                "initial_verdict": v_init.get("verdict", "PASS"),
                "initial_agreement": v_init.get("agreement_count", "0/3"),
                "initial_evidence": v_init.get("evidence") or {},
                "after_verdict": v_after.get("verdict") if v_after else None,
                "after_agreement": v_after.get("agreement_count") if v_after else None,
                "after_evidence": (v_after.get("evidence") or {}) if v_after else None,
            }
        )

    status_label = (
        "sealed"
        if rcpt_dict is not None
        else ((snap or {}).get("status") or ("clean" if initial_detected == 0 else "awaiting_approval"))
    )
    target_url = (
        (snap or {}).get("target_url")
        or (init_proof or {}).get("target_url")
        or STORE_URL
    )
    planner_src = (
        matched_receipt.planner_source
        if matched_receipt is not None
        else ((plan_dict or {}).get("planner_source") or "fallback")
    )
    patch_src = (
        matched_receipt.patch_source
        if matched_receipt is not None
        else ((prop_dict or {}).get("patch_source"))
    )

    return {
        "report_version": "1.0",
        "generated_at": utc_now_iso(),
        "run_id": run_id,
        "status": status_label,
        "store": (snap or {}).get("store") or ("B" if "8002" in target_url else "A"),
        "target_url": target_url,
        "regulatory_framework": "CCPA 2023 Guidelines for Prevention and Regulation of Dark Patterns (India)",
        "advisory_disclaimer": "Technical check, not legal advice.",
        "planner_source": planner_src,
        "patch_source": patch_src,
        "summary": {
            "patterns_checked": 3,
            "initial_detected_count": initial_detected,
            "remaining_detected_count": remaining_detected,
            "unanimous_3_of_3": bool(
                (after_proof or init_proof or {}).get("unanimous_3_of_3", True)
            ),
        },
        "findings": findings_out,
        "proposal": (
            {
                "proposal_id": prop_dict.get("proposal_id"),
                "files_touched": prop_dict.get("files_touched", []),
                "diff_hash": prop_dict.get("diff_hash"),
                "preflight_verdict": prop_dict.get("preflight_verdict"),
            }
            if prop_dict
            else (
                {"diff_hash": matched_receipt.diff_hash, "files_touched": list(patcher.PATCH_ALLOWLIST)}
                if matched_receipt is not None
                else None
            )
        ),
        "receipt": (
            {
                "receipt_id": rcpt_dict.get("receipt_id"),
                "sha256": rcpt_dict.get("sha256"),
                "prev_sha256": rcpt_dict.get("prev_sha256"),
                "approved_at": rcpt_dict.get("approved_at"),
                "chain_valid": chain["valid"],
            }
            if rcpt_dict
            else None
        ),
        "stage_timings_ms": (snap or {}).get("stage_timings_ms") or {},
    }


@app.get("/verify-receipt/{receipt_id}")
async def verify_single_receipt(receipt_id: str) -> dict[str, Any]:
    chain = receipts.verify_chain(ledger.path)
    all_receipts = receipts.load_receipts(ledger.path)
    target = next((r for r in all_receipts if r.receipt_id == receipt_id), None)
    if target is None:
        raise HTTPException(404, f"Receipt {receipt_id!r} not found.")
    recomputed = receipts.receipt_digest(target)
    digest_matches = recomputed == target.sha256
    return {
        "receipt_id": target.receipt_id,
        "valid": bool(chain["valid"] and digest_matches),
        "digest_matches": digest_matches,
        "stored_sha256": target.sha256,
        "recomputed_sha256": recomputed,
        "prev_sha256": target.prev_sha256,
        "chain_valid": chain["valid"],
        "receipt": _d(target),
    }


async def _proxy_store_toggles(
    method: str,
    payload: dict[str, Any] | None = None,
    store: str = "A",
) -> dict[str, Any]:
    target = _resolve_store_target(store=store)
    url = f"{target['store_url']}/admin/toggles"
    headers = {
        "Accept": "application/json",
        "Origin": ENGINE_ORIGIN,
    }
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            if method == "GET":
                resp = await client.get(url, headers=headers)
            else:
                resp = await client.post(url, json=payload or {}, headers=headers)
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=exc.response.status_code,
            detail=f"Store {target['store']} returned HTTP {exc.response.status_code}: {exc.response.text[:200]}",
        )
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Store {target['store']} unreachable at {target['store_url']}: {exc}",
        )


@app.get("/api/toggles")
async def get_toggles(store: str = Query(default="A")) -> dict[str, Any]:
    return await _proxy_store_toggles("GET", store=store)


@app.post("/api/toggles")
async def set_toggles(payload: dict[str, Any], store: str = Query(default="A")) -> dict[str, Any]:
    return await _proxy_store_toggles("POST", payload, store=store)
