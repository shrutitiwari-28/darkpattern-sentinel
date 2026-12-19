"""DarkPattern Sentinel orchestrator. Run from sentinel-engine/: uvicorn main:app --port 8001"""
import asyncio
from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
import time
from typing import Any
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
import httpx

import patcher
import receipts
from explorer import (
    build_fallback_test_plan,
    explore_store,
    log_startup_models,
    redact_secrets,
    resolve_gemini_config,
    run_planner_selftest,
)
from models import ApproveRequest, PlannerDiagnostics, utc_now_iso
from prover import PlaywrightUnavailableError, run_proof_sync
from sandbox_server import SandboxServer
from state_machine import EngineState, engine_state_machine as sm

logger = logging.getLogger("sentinel.main")

STORE_URL = os.getenv("STORE_URL", "http://127.0.0.1:8000").rstrip("/")
INDEX_HTML = Path(__file__).resolve().parent / "static" / "index.html"
NO_CACHE_HEADERS = {"Cache-Control": "no-store, no-cache, must-revalidate"}
ledger = receipts.ReceiptLedger()
_busy = asyncio.Lock()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await asyncio.to_thread(log_startup_models)
    yield


app = FastAPI(title="DarkPattern Sentinel", version="3.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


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
        "store_url": STORE_URL,
        "sandbox_root": str(patcher.get_sandbox_root()),
        "planner_source": sm.test_plan.planner_source if sm.test_plan else None,
        "planner_diagnostics": _d(sm.test_plan.planner_diagnostics) if sm.test_plan else None,
        "test_plan": _d(sm.test_plan),
        "initial_proof": _d(sm.initial_proof),
        "proposal": _d(sm.patch_proposal),
        "diff_hash": sm.patch_proposal.diff_hash if sm.patch_proposal else None,
        "re_proof": _d(sm.re_proof),
        "receipt": _d(sm.receipt),
        "receipts": loaded_receipts,
        "rejection_count": sm.rejection_count,
        "allowlist": list(patcher.PATCH_ALLOWLIST),
        "chain": chain,
        "chain_valid": chain["valid"],
    }


async def _plan(target_store_url: str):
    t0 = time.perf_counter()
    try:
        return await asyncio.to_thread(lambda: asyncio.run(explore_store(target_store_url)))
    except PlaywrightUnavailableError:
        raise
    except Exception as exc:
        logger.exception("Explorer execution crashed in _plan for %s", target_store_url)
        cfg = resolve_gemini_config()
        diag = PlannerDiagnostics(
            model=cfg["model"],
            auth_mode=cfg["auth_mode"],
            key_present=cfg["key_present"],
            error_class=exc.__class__.__name__,
            error_message=redact_secrets(str(exc)),
            selectors_valid=None,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            fallback_reason="api_error",
        )
        return build_fallback_test_plan(target_store_url, diagnostics=diag)


def _fail_and_reset(exc: Exception) -> None:
    sm.reset()
    if isinstance(exc, PlaywrightUnavailableError):
        raise HTTPException(503, f"Playwright unavailable: {exc}")
    raise HTTPException(500, f"{exc.__class__.__name__}: {exc}")


@app.get("/", response_class=HTMLResponse)
async def index():
    if INDEX_HTML.exists():
        return FileResponse(INDEX_HTML, headers=NO_CACHE_HEADERS)
    return HTMLResponse("<h1>DarkPattern Sentinel</h1><p>static/index.html not found yet.</p>")


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "sentinel-engine",
        "state": sm.state.value,
        "store_url": STORE_URL,
        "sandbox_root": str(patcher.get_sandbox_root()),
    }


@app.get("/api/planner/selftest")
async def api_planner_selftest() -> dict[str, Any]:
    diag = await asyncio.to_thread(run_planner_selftest)
    return diag.model_dump(mode="json")


@app.get("/api/state")
async def api_state() -> dict[str, Any]:
    return _payload()


@app.post("/api/audit")
async def api_audit() -> dict[str, Any]:
    if _busy.locked():
        raise HTTPException(409, "An audit or approval is already running.")
    async with _busy:
        if sm.state != EngineState.IDLE:
            raise HTTPException(409, f"Engine is {sm.state.value}; POST /api/reset first.")
        try:
            sm.transition(EngineState.EXPLORING)
            run_id = sm.run_id or f"run-{uuid.uuid4().hex[:12]}"
            sm.run_id = run_id

            plan = await _plan(STORE_URL)
            sm.test_plan = plan

            sm.transition(EngineState.PROVING)
            proof = await asyncio.to_thread(run_proof_sync, plan, run_id, "initial")
            sm.initial_proof = proof

            if not proof.any_dark_pattern_detected:
                body = {
                    "status": "clean",
                    "test_plan": _d(plan),
                    "initial_proof": _d(proof),
                }
                sm.reset()
                return {**_payload(), **body}

            run_dir = patcher.prepare_sandbox(run_id)
            sm.patch_proposal = patcher.generate_proposal(run_dir, run_id, proof, attempt=1)
            sm.transition(EngineState.AWAITING_APPROVAL)
        except HTTPException:
            raise
        except Exception as exc:
            _fail_and_reset(exc)
        return {"status": "awaiting_approval", **_payload()}


@app.post("/api/approve")
async def api_approve(req: ApproveRequest) -> dict[str, Any]:
    if _busy.locked():
        raise HTTPException(409, "An audit or approval is already running.")
    async with _busy:
        if sm.state != EngineState.AWAITING_APPROVAL:
            raise HTTPException(409, f"Nothing to approve; engine is {sm.state.value}.")

        proposal, plan = sm.patch_proposal, sm.test_plan
        run_id = sm.run_id or (proposal.run_id if proposal else None)
        if not proposal or not plan or not run_id:
            raise HTTPException(409, "Incomplete approval state; run POST /api/audit again.")

        run_dir = patcher.get_sandbox_root() / run_id
        if not run_dir.exists():
            run_dir = patcher.prepare_sandbox(run_id)

        submitted_hash = req.resolved_hash()
        approved_at = utc_now_iso()
        try:
            patcher.apply_patch(run_dir, proposal, submitted_hash)
        except (patcher.HashMismatchError, patcher.AllowlistViolationError) as exc:
            sm.rejection_count += 1
            raise HTTPException(
                status_code=403,
                detail=f"{exc.__class__.__name__}: {exc}",
            )
        except patcher.PatchError as exc:
            raise HTTPException(status_code=422, detail=f"{exc.__class__.__name__}: {exc}")

        try:
            proposal.status = "approved"
            sm.transition(EngineState.RE_PROVING)
            with SandboxServer(run_dir) as srv:
                re_proof = await asyncio.to_thread(
                    run_proof_sync, plan, run_id, "re_proof", srv.url
                )
            sm.re_proof = re_proof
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
            sm.transition(EngineState.DONE)
        except HTTPException:
            raise
        except Exception as exc:
            _fail_and_reset(exc)
        return {"status": "done", **_payload()}


@app.post("/api/reject")
async def api_reject() -> dict[str, Any]:
    """Human reject action: leaves sandbox untouched and regenerates proposal once."""
    if _busy.locked():
        raise HTTPException(409, "An audit or approval is already running.")
    async with _busy:
        if sm.state != EngineState.AWAITING_APPROVAL:
            raise HTTPException(409, f"Cannot reject when engine is {sm.state.value}.")
        proposal, proof = sm.patch_proposal, sm.initial_proof
        run_id = sm.run_id or (proposal.run_id if proposal else None)
        if not proposal or not proof or not run_id:
            raise HTTPException(409, "Missing proposal state.")

        sm.rejection_count += 1
        proposal.status = "rejected"
        if proposal.attempt >= 2:
            sm.reset()
            return {
                "status": "halted_after_second_reject",
                **_payload(),
            }
        run_dir = patcher.get_sandbox_root() / run_id
        if not run_dir.exists():
            run_dir = patcher.prepare_sandbox(run_id)
        sm.patch_proposal = patcher.generate_proposal(
            run_dir, run_id, proof, attempt=proposal.attempt + 1
        )
        return {"status": "regenerated", **_payload()}


@app.post("/api/reset")
async def api_reset() -> dict[str, Any]:
    sm.reset()
    return _payload()


@app.get("/api/receipts")
async def api_receipts() -> dict[str, Any]:
    chain = receipts.verify_chain(ledger.path)
    return {
        "count": chain["count"],
        "chain_valid": chain["valid"],
        "chain": chain,
        "receipts": [_d(r) for r in receipts.load_receipts(ledger.path)],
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


async def _proxy_store_toggles(method: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"{STORE_URL}/admin/toggles"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            if method == "GET":
                resp = await client.get(url, headers={"Accept": "application/json"})
            else:
                resp = await client.post(url, json=payload or {})
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=exc.response.status_code,
            detail=f"Store A returned HTTP {exc.response.status_code}: {exc.response.text[:200]}",
        )
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Store A unreachable at {STORE_URL}: {exc}",
        )


@app.get("/api/toggles")
async def get_toggles() -> dict[str, Any]:
    return await _proxy_store_toggles("GET")


@app.post("/api/toggles")
async def set_toggles(payload: dict[str, Any]) -> dict[str, Any]:
    return await _proxy_store_toggles("POST", payload)
