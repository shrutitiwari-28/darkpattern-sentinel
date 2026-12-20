"""Pure-logic unit tests for Step 2 state guards (600s idle auto-reset, preemption, and HttpOnly approval nonce)."""

from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from models import (
    CartSelectors,
    CheckoutSelectors,
    PatchProposal,
    PatternVerdict,
    ProofResult,
    TestPlan as StoreTestPlan,
)
import main as engine_main
import patcher
from state_machine import EngineState


def _stub_audit_artifacts(run_id: str = "run-guard-1"):
    plan = StoreTestPlan(
        plan_id="plan-guard",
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
    fail_v = lambda p: PatternVerdict(
        pattern=p, detected=True, context_verdicts=[True, True, True], unanimous=True
    )
    pass_v = lambda p: PatternVerdict(
        pattern=p, detected=False, context_verdicts=[False, False, False], unanimous=True
    )
    initial_proof = ProofResult(
        run_id=run_id,
        phase="initial",
        plan_id=plan.plan_id,
        plan_hash=plan.plan_hash,
        target_url=plan.store_url,
        unanimous_3_of_3=True,
        any_dark_pattern_detected=True,
        verdicts={
            "basket_sneaking": fail_v("basket_sneaking"),
            "drip_pricing": fail_v("drip_pricing"),
            "false_urgency": fail_v("false_urgency"),
        },
    )
    re_proof = ProofResult(
        run_id=run_id,
        phase="re_proof",
        plan_id=plan.plan_id,
        plan_hash=plan.plan_hash,
        target_url=plan.store_url,
        unanimous_3_of_3=True,
        any_dark_pattern_detected=False,
        verdicts={
            "basket_sneaking": pass_v("basket_sneaking"),
            "drip_pricing": pass_v("drip_pricing"),
            "false_urgency": pass_v("false_urgency"),
        },
    )
    return plan, initial_proof, re_proof


@pytest.fixture(autouse=True)
def _reset_engine_between_tests(tmp_path: Path):
    engine_main._rate_buckets.clear()
    engine_main._clear_approval_guard_state()
    engine_main.sm.reset()
    engine_main.ledger.path = tmp_path / "guard-receipts.jsonl"
    yield
    engine_main._clear_approval_guard_state()
    engine_main.sm.reset()


def _drive_to_awaiting_approval(client: TestClient, headers: dict[str, str] | None = None):
    plan, initial_proof, _ = _stub_audit_artifacts()

    async def _fake_plan(_url: str):
        return plan

    with (
        patch.object(engine_main, "_plan", side_effect=_fake_plan),
        patch.object(engine_main, "run_proof_sync", return_value=initial_proof),
    ):
        return client.post("/api/audit?drafter=deterministic", headers=headers or {})


def test_audit_sets_httponly_samesite_lax_nonce_cookie_and_secure_on_forwarded_https() -> None:
    with TestClient(engine_main.app) as client:
        resp_http = _drive_to_awaiting_approval(client)
        assert resp_http.status_code == 200
        set_cookie_http = resp_http.headers.get("set-cookie", "")
        assert f"{engine_main.APPROVAL_NONCE_COOKIE}=" in set_cookie_http
        assert "httponly" in set_cookie_http.lower()
        assert "samesite=lax" in set_cookie_http.lower()
        assert "secure" not in set_cookie_http.lower()

        client.post("/api/reset")
        resp_https = _drive_to_awaiting_approval(
            client, headers={"X-Forwarded-Proto": "https"}
        )
        assert resp_https.status_code == 200
        set_cookie_https = resp_https.headers.get("set-cookie", "")
        assert "httponly" in set_cookie_https.lower()
        assert "samesite=lax" in set_cookie_https.lower()
        assert "secure" in set_cookie_https.lower()


def test_approve_and_reject_enforce_cookie_nonce_while_preserving_wrong_hash_403() -> None:
    with TestClient(engine_main.app) as authed_client, TestClient(engine_main.app) as unauthed_client:
        resp = _drive_to_awaiting_approval(authed_client)
        assert resp.status_code == 200
        real_hash = resp.json()["diff_hash"]

        # Missing nonce cookie -> 403 even when supplying the real diff_hash
        r_no_cookie = unauthed_client.post("/api/approve", json={"diff_hash": real_hash})
        assert r_no_cookie.status_code == 403
        assert "ApprovalNonceError" in r_no_cookie.json()["detail"]

        r_reject_no_cookie = unauthed_client.post("/api/reject")
        assert r_reject_no_cookie.status_code == 403
        assert "ApprovalNonceError" in r_reject_no_cookie.json()["detail"]

        # Forged nonce cookie -> 403
        unauthed_client.cookies.set(engine_main.APPROVAL_NONCE_COOKIE, "forged-nonce-value")
        r_forged = unauthed_client.post("/api/approve", json={"diff_hash": real_hash})
        assert r_forged.status_code == 403
        assert "ApprovalNonceError" in r_forged.json()["detail"]

        # Valid nonce cookie + wrong diff_hash -> 403 HashMismatchError (wrong-hash demo intact!)
        bad_hash = ("0" * 64) if real_hash != ("0" * 64) else ("f" * 64)
        r_bad_hash = authed_client.post("/api/approve", json={"diff_hash": bad_hash})
        assert r_bad_hash.status_code == 403
        assert "HashMismatchError" in r_bad_hash.json()["detail"]
        assert engine_main.sm.state == EngineState.AWAITING_APPROVAL


def test_awaiting_approval_auto_resets_after_600s_even_with_passive_state_polling() -> None:
    fake_now = [1000.0]
    with (
        patch.object(engine_main, "_clock", side_effect=lambda: fake_now[0]),
        TestClient(engine_main.app) as client,
    ):
        resp = _drive_to_awaiting_approval(client)
        assert resp.status_code == 200
        assert engine_main.sm.state == EngineState.AWAITING_APPROVAL

        # Passive GET /api/state at +300s must NOT reset the inactivity timer
        fake_now[0] = 1300.0
        mid = client.get("/api/state").json()
        assert mid["state"] == "AWAITING_APPROVAL"
        assert mid["approval_idle_seconds"] == 300.0

        # At +600s since entry, GET /api/state auto-resets stale run back to IDLE
        fake_now[0] = 1600.5
        after = client.get("/api/state").json()
        assert after["state"] == "IDLE"
        assert after["run_id"] is None


def test_post_audit_blocks_fresh_awaiting_approval_but_preempts_stale_awaiting_approval() -> None:
    fake_now = [2000.0]
    with (
        patch.object(engine_main, "_clock", side_effect=lambda: fake_now[0]),
        TestClient(engine_main.app) as client,
    ):
        first = _drive_to_awaiting_approval(client)
        assert first.status_code == 200
        first_run_id = first.json()["run_id"]

        # Fresh (< 600s): new POST /api/audit is rejected with 409
        fake_now[0] = 2120.0
        blocked = _drive_to_awaiting_approval(client)
        assert blocked.status_code == 409
        assert engine_main.sm.run_id == first_run_id

        # Stale (>= 600s): new POST /api/audit cleanly preempts the stale run
        fake_now[0] = 2605.0
        preempted = _drive_to_awaiting_approval(client)
        assert preempted.status_code == 200
        assert preempted.json()["state"] == "AWAITING_APPROVAL"
        assert preempted.json()["run_id"] != first_run_id


@pytest.mark.parametrize(
    "active_state",
    [EngineState.EXPLORING, EngineState.PROVING, EngineState.RE_PROVING],
)
def test_active_execution_states_are_never_auto_reset_or_preempted(
    active_state: EngineState,
) -> None:
    fake_now = [5000.0]
    with (
        patch.object(engine_main, "_clock", side_effect=lambda: fake_now[0]),
        TestClient(engine_main.app) as client,
    ):
        engine_main.sm.transition(EngineState.EXPLORING)
        if active_state in (EngineState.PROVING, EngineState.RE_PROVING):
            engine_main.sm.transition(EngineState.PROVING)
        if active_state == EngineState.RE_PROVING:
            engine_main.sm.transition(EngineState.AWAITING_APPROVAL)
            engine_main._start_approval_session(engine_main.sm.run_id or "run-active")
            engine_main.sm.transition(EngineState.RE_PROVING)
        else:
            engine_main._approval_last_activity = 5000.0

        active_run_id = engine_main.sm.run_id
        fake_now[0] = 9999.0  # > 600s elapsed

        assert engine_main._maybe_auto_reset_stale_approval() is False
        assert client.get("/api/state").json()["state"] == active_state.value
        assert client.post("/api/audit").status_code == 409
        assert client.post("/api/reset").status_code == 409
        assert engine_main.sm.state == active_state
        assert engine_main.sm.run_id == active_run_id
