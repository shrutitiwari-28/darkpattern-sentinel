"""DarkPattern Sentinel orchestrator. Run from sentinel-engine/: uvicorn main:app --port 8001"""
import asyncio
import json
import os
from pathlib import Path
import urllib.request
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

import patcher
import receipts
from explorer import build_fallback_test_plan, explore_store
from models import utc_now_iso
from prover import PlaywrightUnavailableError, run_proof_sync
from sandbox_server import SandboxServer
from state_machine import EngineState, engine_state_machine as sm

STORE_URL = os.getenv("STORE_URL", "http://127.0.0.1:8000").rstrip("/")
INDEX_HTML = Path(__file__).resolve().parent / "static" / "index.html"
ledger = receipts.ReceiptLedger()
_busy = asyncio.Lock()

app = FastAPI(title="DarkPattern Sentinel")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


class ApproveRequest(BaseModel):
    approved_diff_sha256: str


def _d(model):
    return model.model_dump(mode="json") if model is not None else None


def _payload() -> dict:
    chain = receipts.verify_chain(ledger.path)
    return {
        "state": sm.state.value, "run_id": sm.run_id, "history": sm.history, "store_url": STORE_URL,
        "planner_source": sm.test_plan.planner_source if sm.test_plan else None,
        "test_plan": _d(sm.test_plan), "initial_proof": _d(sm.initial_proof),
        "proposal": _d(sm.patch_proposal), "re_proof": _d(sm.re_proof), "receipt": _d(sm.receipt),
        "rejection_count": sm.rejection_count, "allowlist": list(patcher.PATCH_ALLOWLIST),
        "chain": chain, "chain_valid": chain["valid"],
    }


async def _plan():
    try:
        return await asyncio.to_thread(lambda: asyncio.run(explore_store(STORE_URL)))
    except Exception:
        return build_fallback_test_plan(STORE_URL)


def _fail_and_reset(exc: Exception):
    sm.reset()
    if isinstance(exc, PlaywrightUnavailableError):
        raise HTTPException(503, f"Playwright unavailable: {exc}")
    raise HTTPException(500, f"{exc.__class__.__name__}: {exc}")


@app.get("/", response_class=HTMLResponse)
async def index():
    if INDEX_HTML.exists():
        return FileResponse(INDEX_HTML)
    return HTMLResponse("<h1>DarkPattern Sentinel</h1><p>static/index.html not found yet.</p>")


@app.get("/health")
async def health():
    return {"status": "ok", "service": "sentinel-engine", "state": sm.state.value}


@app.get("/api/state")
async def api_state():
    return _payload()


@app.post("/api/audit")
async def api_audit():
    if _busy.locked():
        raise HTTPException(409, "An audit or approval is already running.")
    async with _busy:
        if sm.state != EngineState.IDLE:
            raise HTTPException(409, f"Engine is {sm.state.value}; POST /api/reset first.")
        try:
            sm.transition(EngineState.EXPLORING)
            run_id = sm.run_id or f"run-{uuid.uuid4().hex[:12]}"
            sm.run_id = run_id
            plan = await _plan()
            sm.test_plan = plan
            sm.transition(EngineState.PROVING)
            proof = await asyncio.to_thread(run_proof_sync, plan, run_id, "initial")
            sm.initial_proof = proof
            if not proof.any_dark_pattern_detected:
                body = {"status": "clean", "test_plan": _d(plan), "initial_proof": _d(proof)}
                sm.reset()
                return {**_payload(), **body}
            run_dir = patcher.prepare_sandbox(run_id)
            sm.patch_proposal = patcher.generate_proposal(run_dir, run_id, proof)
            sm.transition(EngineState.AWAITING_APPROVAL)
        except HTTPException:
            raise
        except Exception as exc:
            _fail_and_reset(exc)
        return {"status": "awaiting_approval", **_payload()}


@app.post("/api/approve")
async def api_approve(req: ApproveRequest):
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
        approved_at = utc_now_iso()
        try:
            patcher.apply_patch(run_dir, proposal, req.approved_diff_sha256)
        except (patcher.HashMismatchError, patcher.AllowlistViolationError) as exc:
            sm.rejection_count += 1
            raise HTTPException(403, f"{exc.__class__.__name__}: {exc}")
        except patcher.PatchError as exc:
            raise HTTPException(422, f"{exc.__class__.__name__}: {exc}")
        try:
            proposal.status = "approved"
            sm.transition(EngineState.RE_PROVING)
            with SandboxServer(run_dir) as srv:
                re_proof = await asyncio.to_thread(run_proof_sync, plan, run_id, "re_proof", srv.url)
            sm.re_proof = re_proof
            receipt = ledger.append(receipts.build_receipt(
                run_id, plan, proposal, sm.initial_proof, re_proof, approved_at))
            sm.receipt = receipt
            sm.transition(EngineState.DONE)
        except Exception as exc:
            _fail_and_reset(exc)
        return {"status": "done", **_payload()}


@app.post("/api/reset")
async def api_reset():
    sm.reset()
    return _payload()


@app.get("/api/receipts")
async def api_receipts():
    chain = receipts.verify_chain(ledger.path)
    return {"count": chain["count"], "chain_valid": chain["valid"], "chain": chain,
            "receipts": [_d(r) for r in receipts.load_receipts(ledger.path)]}


def _store(method: str, path: str, body=None):
    req = urllib.request.Request(STORE_URL + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read() or b"{}")


@app.get("/api/toggles")
async def get_toggles():
    try:
        return await asyncio.to_thread(_store, "GET", "/admin/toggles")
    except Exception as exc:
        raise HTTPException(502, f"Store A unreachable: {exc}")


@app.post("/api/toggles")
async def set_toggles(payload: dict):
    try:
        return await asyncio.to_thread(_store, "POST", "/admin/toggles", payload)
    except Exception as exc:
        raise HTTPException(502, f"Store A unreachable: {exc}")
