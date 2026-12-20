"""Pure-logic unit tests for GET /api/report/{run_id} (clean, awaiting_approval, sealed, 400, 404)."""

from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

import main as engine_main
from models import (
    CartSelectors,
    CheckoutSelectors,
    PatternVerdict,
    ProofResult,
    TestPlan as StoreTestPlan,
)


def _sample_plan() -> StoreTestPlan:
    return StoreTestPlan(
        plan_id="plan-rpt",
        store_url="http://127.0.0.1:8000",
        planner_source="fallback",
        cart_selectors=CartSelectors(
            addon_checkbox="#addon-warranty",
            addon_price="#addon-price",
            cart_total="#cart-total",
            proceed_to_checkout="#proceed-checkout",
            urgency_timer="#urgency-timer",
        ),
        checkout_selectors=CheckoutSelectors(checkout_total="#checkout-total"),
    )


def _make_proof(run_id: str, plan_hash: str, detected: bool, phase: str = "initial") -> ProofResult:
    v = lambda p: PatternVerdict(
        pattern=p,
        detected=detected,
        context_verdicts=[detected, detected, detected],
        unanimous=True,
    )
    return ProofResult(
        run_id=run_id,
        phase=phase,  # type: ignore[arg-type]
        plan_id="plan-rpt",
        plan_hash=plan_hash,
        target_url="http://127.0.0.1:8000",
        unanimous_3_of_3=True,
        any_dark_pattern_detected=detected,
        verdicts={
            "basket_sneaking": v("basket_sneaking"),
            "drip_pricing": v("drip_pricing"),
            "false_urgency": v("false_urgency"),
        },
    )


@pytest.fixture(autouse=True)
def _isolated_report_state(tmp_path: Path):
    engine_main._rate_buckets.clear()
    engine_main._run_snapshots.clear()
    engine_main._clear_approval_guard_state()
    engine_main.sm.reset()
    engine_main.ledger.path = tmp_path / "report-receipts.jsonl"
    yield
    engine_main._run_snapshots.clear()
    engine_main._clear_approval_guard_state()
    engine_main.sm.reset()


def test_report_export_rejects_invalid_run_id_and_404s_unknown_run() -> None:
    with TestClient(engine_main.app) as client:
        assert client.get("/api/report/bad$id!").status_code == 400
        assert client.get("/api/report/run-does-not-exist").status_code == 404


def test_report_export_for_clean_run_has_zero_findings_and_no_proposal() -> None:
    plan = _sample_plan()
    clean_proof = _make_proof("run-clean", plan.plan_hash, detected=False, phase="initial")

    async def _fake_plan(_u: str):
        return plan

    with (
        patch.object(engine_main, "_plan", side_effect=_fake_plan),
        patch.object(engine_main, "run_proof_sync", return_value=clean_proof),
        TestClient(engine_main.app) as client,
    ):
        audit = client.post("/api/audit?drafter=deterministic")
        assert audit.status_code == 200
        run_id = audit.json()["run_id"]

        rep = client.get(f"/api/report/{run_id}")
        assert rep.status_code == 200
        data = rep.json()

    assert data["run_id"] == run_id
    assert data["status"] == "clean"
    assert data["summary"]["initial_detected_count"] == 0
    assert data["summary"]["remaining_detected_count"] == 0
    assert data["proposal"] is None
    assert data["receipt"] is None
    assert data["advisory_disclaimer"] == "Technical check, not legal advice."


def test_report_export_across_awaiting_approval_and_sealed_ledger_recovery() -> None:
    plan = _sample_plan()
    init_proof = _make_proof("run-seal", plan.plan_hash, detected=True, phase="initial")
    re_proof = _make_proof("run-seal", plan.plan_hash, detected=False, phase="re_proof")

    class _DummySandbox:
        url = "http://127.0.0.1:19998"

        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_e: Any) -> None:
            return None

    async def _fake_plan(_u: str):
        return plan

    def _fake_proof(_pl: Any, _rid: str, phase: str = "initial", *_rest: Any):
        return init_proof if phase == "initial" else re_proof

    with (
        patch.object(engine_main, "_plan", side_effect=_fake_plan),
        patch.object(engine_main, "run_proof_sync", side_effect=_fake_proof),
        patch.object(engine_main.patcher, "run_preflight_verification", return_value=("PASS", True)),
        patch.object(engine_main, "SandboxServer", _DummySandbox),
        TestClient(engine_main.app) as client,
    ):
        r_audit = client.post("/api/audit?drafter=deterministic")
        run_id = r_audit.json()["run_id"]
        diff_hash = r_audit.json()["diff_hash"]

        mid_rep = client.get(f"/api/report/{run_id}").json()
        assert mid_rep["status"] == "awaiting_approval"
        assert mid_rep["summary"]["initial_detected_count"] == 3
        assert mid_rep["summary"]["remaining_detected_count"] == 3
        assert mid_rep["proposal"]["diff_hash"] == diff_hash

        r_app = client.post("/api/approve", json={"diff_hash": diff_hash})
        assert r_app.status_code == 200

        # Simulate container restart by clearing in-memory cache; report must still load from ledger
        engine_main._run_snapshots.clear()
        engine_main.sm.reset()

        sealed_rep = client.get(f"/api/report/{run_id}").json()
        assert sealed_rep["status"] == "sealed"
        assert sealed_rep["summary"]["initial_detected_count"] == 3
        assert sealed_rep["summary"]["remaining_detected_count"] == 0
        assert sealed_rep["receipt"]["chain_valid"] is True
        assert all(f["after_verdict"] == "PASS" for f in sealed_rep["findings"])
