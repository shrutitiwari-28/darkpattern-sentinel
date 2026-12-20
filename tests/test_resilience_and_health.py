"""Mocked unit tests for Step 3: Gemini timeouts/fallbacks, structured JSON logs, and /api/health/deep."""

import asyncio
import json
import logging
from pathlib import Path
import time
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

import explorer
import main as engine_main
from models import (
    CartSelectors,
    CheckoutSelectors,
    PatternVerdict,
    ProofResult,
    TestPlan as StoreTestPlan,
)


class _FakeLocator:
    def __init__(self, present: bool = True) -> None:
        self._present = present

    async def count(self) -> int:
        return 1 if self._present else 0


class _FakePage:
    async def goto(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def content(self) -> str:
        return "<html><body>mock store dom</body></html>"

    async def screenshot(self, **_kwargs: Any) -> bytes:
        return b"\x89PNG\r\n\x1a\nmock"

    def locator(self, selector: str) -> _FakeLocator:
        store_a_ids = {
            "#addon-warranty",
            "#addon-price",
            "#cart-total",
            "#proceed-checkout",
            "#urgency-timer",
            "#checkout-total",
        }
        return _FakeLocator(present=selector in store_a_ids)


class _FakeContext:
    async def new_page(self) -> _FakePage:
        return _FakePage()

    async def close(self) -> None:
        return None


class _FakeBrowser:
    async def new_context(self) -> _FakeContext:
        return _FakeContext()

    async def close(self) -> None:
        return None


class _FakePlaywrightCM:
    async def __aenter__(self):
        class _PW:
            class chromium:
                @staticmethod
                async def launch(**_kwargs: Any) -> _FakeBrowser:
                    return _FakeBrowser()

        return _PW()

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _reset_engine_state(tmp_path: Path):
    engine_main._rate_buckets.clear()
    engine_main._clear_approval_guard_state()
    engine_main.sm.reset()
    engine_main.ledger.path = tmp_path / "step3-receipts.jsonl"
    yield
    engine_main._clear_approval_guard_state()
    engine_main.sm.reset()


def test_gemini_timeout_env_default_and_custom_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_TIMEOUT_SECONDS", raising=False)
    assert explorer.get_gemini_timeout_seconds() == 20.0

    monkeypatch.setenv("GEMINI_TIMEOUT_SECONDS", "6.5")
    assert explorer.get_gemini_timeout_seconds() == 6.5

    monkeypatch.setenv("GEMINI_TIMEOUT_SECONDS", "-3")
    assert explorer.get_gemini_timeout_seconds() == 20.0

    monkeypatch.setenv("GEMINI_TIMEOUT_SECONDS", "not-a-float")
    assert explorer.get_gemini_timeout_seconds() == 20.0


def test_selftest_timeout_falls_back_cleanly_without_500_and_redacts_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_key = "AIzaSyTopSecretKey9876543210"
    monkeypatch.setenv("GEMINI_API_KEY", secret_key)
    monkeypatch.setenv("GEMINI_TIMEOUT_SECONDS", "0.05")

    class _HangingModels:
        def generate_content(self, **_kwargs: Any):
            time.sleep(0.30)
            raise AssertionError("Should have timed out before returning")

    class _HangingClient:
        models = _HangingModels()

    with (
        patch.object(explorer, "create_genai_client", return_value=_HangingClient()),
        TestClient(engine_main.app) as client,
    ):
        t0 = time.perf_counter()
        resp = client.get("/api/planner/selftest")
        elapsed = time.perf_counter() - t0

    assert resp.status_code == 200
    body = resp.json()
    assert body["fallback_reason"] == "timeout"
    assert body["error_class"] == "TimeoutError"
    assert body["key_present"] is True
    assert secret_key not in (body.get("error_message") or "")
    assert elapsed < 0.8


@pytest.mark.parametrize(
    ("mode", "expected_reason"),
    [
        ("timeout", "timeout"),
        ("auth_error", "auth_error"),
        ("api_error", "api_error"),
    ],
)
def test_explore_store_timeout_auth_and_api_errors_fallback_with_redaction(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    expected_reason: str,
) -> None:
    env_secret = "AIzaSyEnvSecretKey1234567890"
    inline_secret = "mySuperSecretHeaderToken999"
    monkeypatch.setenv("GEMINI_API_KEY", env_secret)
    monkeypatch.setenv("GEMINI_TIMEOUT_SECONDS", "0.05")

    class _MockModels:
        def generate_content(self, **_kwargs: Any):
            if mode == "timeout":
                time.sleep(0.30)
            if mode == "auth_error":
                raise RuntimeError(
                    f"401 UNAUTHENTICATED: key={env_secret} Bearer {inline_secret}"
                )
            raise RuntimeError(
                f"503 Service Unavailable; x-goog-api-key: {inline_secret}"
            )

    class _MockClient:
        models = _MockModels()

    import playwright.async_api as pw_async

    with (
        patch.object(pw_async, "async_playwright", return_value=_FakePlaywrightCM()),
        patch.object(explorer, "create_genai_client", return_value=_MockClient()),
    ):
        plan = asyncio.run(explorer.explore_store("http://127.0.0.1:8000"))

    assert plan.planner_source == "fallback"
    assert plan.planner_diagnostics is not None
    assert plan.planner_diagnostics.fallback_reason == expected_reason
    assert plan.planner_diagnostics.selectors_valid is True
    err_msg = plan.planner_diagnostics.error_message or ""
    assert env_secret not in err_msg
    assert inline_secret not in err_msg
    if mode != "timeout":
        assert "[REDACTED]" in err_msg


def test_audit_never_returns_500_on_gemini_planner_and_drafter_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_key = "AIzaSyAuditSecretKey00001111"
    monkeypatch.setenv("GEMINI_API_KEY", secret_key)
    monkeypatch.setenv("GEMINI_TIMEOUT_SECONDS", "0.05")

    class _FailingModels:
        def generate_content(self, **_kwargs: Any):
            raise RuntimeError(f"503 Gemini unavailable for api_key={secret_key}")

    class _FailingClient:
        models = _FailingModels()

    import playwright.async_api as pw_async

    fail_v = lambda p: PatternVerdict(
        pattern=p, detected=True, context_verdicts=[True, True, True], unanimous=True
    )
    initial_proof = ProofResult(
        run_id="run-resil",
        phase="initial",
        plan_id="plan-resil",
        plan_hash="a" * 64,
        target_url="http://127.0.0.1:8000",
        unanimous_3_of_3=True,
        any_dark_pattern_detected=True,
        verdicts={
            "basket_sneaking": fail_v("basket_sneaking"),
            "drip_pricing": fail_v("drip_pricing"),
            "false_urgency": fail_v("false_urgency"),
        },
    )

    with (
        patch.object(pw_async, "async_playwright", return_value=_FakePlaywrightCM()),
        patch.object(explorer, "create_genai_client", return_value=_FailingClient()),
        patch.object(engine_main, "run_proof_sync", return_value=initial_proof),
        patch.object(engine_main.patcher, "run_preflight_verification", return_value=("PASS", True)),
        TestClient(engine_main.app) as client,
    ):
        resp = client.post("/api/audit?store=A&drafter=gemini")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "awaiting_approval"
    assert body["planner_source"] == "fallback"
    assert body["planner_diagnostics"]["fallback_reason"] == "api_error"
    assert secret_key not in (body["planner_diagnostics"]["error_message"] or "")
    assert body["patch_source"] == "deterministic"


def test_structured_json_logs_emitted_across_all_seven_pipeline_stages(
    caplog: pytest.LogCaptureFixture,
) -> None:
    plan = StoreTestPlan(
        plan_id="plan-log",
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
        run_id="run-log",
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
        run_id="run-log",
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

    class _DummySandboxServer:
        url = "http://127.0.0.1:19999"

        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc: Any) -> None:
            return None

    async def _fake_plan(_url: str):
        return plan

    def _fake_proof(_plan: Any, _run_id: str, phase: str = "initial", *_rest: Any):
        return initial_proof if phase == "initial" else re_proof

    with (
        caplog.at_level(logging.INFO, logger="sentinel.pipeline"),
        patch.object(engine_main, "_plan", side_effect=_fake_plan),
        patch.object(engine_main, "run_proof_sync", side_effect=_fake_proof),
        patch.object(engine_main.patcher, "run_preflight_verification", return_value=("PASS", True)),
        patch.object(engine_main, "SandboxServer", _DummySandboxServer),
        TestClient(engine_main.app) as client,
    ):
        r_audit = client.post("/api/audit?drafter=deterministic")
        assert r_audit.status_code == 200
        run_id = r_audit.json()["run_id"]
        diff_hash = r_audit.json()["diff_hash"]

        r_approve = client.post("/api/approve", json={"diff_hash": diff_hash})
        assert r_approve.status_code == 200

    parsed_logs = [
        json.loads(rec.getMessage())
        for rec in caplog.records
        if rec.name == "sentinel.pipeline"
    ]
    stages = [entry["stage"] for entry in parsed_logs]
    assert stages == [
        "connect",
        "plan",
        "prove",
        "draft_preflight",
        "approve",
        "re_prove",
        "seal",
    ]
    assert all(entry["run_id"] == run_id for entry in parsed_logs)


def test_deep_health_reports_separate_component_statuses_and_overall_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _http_all_ok(base_url: str, timeout_s: float = 3.0) -> dict[str, Any]:
        return {
            "ok": True,
            "status": "ok",
            "url": base_url,
            "http_status": 200,
            "latency_ms": 4,
            "detail": None,
        }

    async def _chromium_ok(timeout_s: float = 10.0) -> dict[str, Any]:
        return {
            "ok": True,
            "status": "ok",
            "version": "130.0.0.0",
            "latency_ms": 45,
            "detail": None,
        }

    # 1. All healthy (local JSONL mode when GCS_BUCKET is unset)
    monkeypatch.delenv("GCS_BUCKET", raising=False)
    with (
        patch.object(engine_main, "_probe_http_service", side_effect=_http_all_ok),
        patch.object(engine_main, "_probe_chromium", side_effect=_chromium_ok),
        TestClient(engine_main.app) as client,
    ):
        res_ok = client.get("/api/health/deep")

    assert res_ok.status_code == 200
    data_ok = res_ok.json()
    assert data_ok["status"] == "ok"
    assert data_ok["ok"] is True
    for key in ("store_a", "store_b", "chromium", "gcs_bucket"):
        assert key in data_ok["checks"]
        assert data_ok["checks"][key]["ok"] is True
    assert data_ok["checks"]["gcs_bucket"]["status"] == "not_configured"

    # 2. Degraded when Store B is down and configured GCS bucket is unreachable
    async def _http_store_b_down(base_url: str, timeout_s: float = 3.0) -> dict[str, Any]:
        is_a = "8000" in base_url
        return {
            "ok": is_a,
            "status": "ok" if is_a else "unreachable",
            "url": base_url,
            "http_status": 200 if is_a else None,
            "latency_ms": 5,
            "detail": None if is_a else "ConnectError",
        }

    class _BrokenGcsClient:
        def bucket(self, _name: str):
            raise RuntimeError("GCS network unreachable")

    monkeypatch.setenv("GCS_BUCKET", "sentinel-prod-ledger")
    engine_main.ledger._gcs_client = _BrokenGcsClient()
    try:
        with (
            patch.object(engine_main, "_probe_http_service", side_effect=_http_store_b_down),
            patch.object(engine_main, "_probe_chromium", side_effect=_chromium_ok),
            TestClient(engine_main.app) as client,
        ):
            res_deg = client.get("/api/health/deep")
    finally:
        engine_main.ledger._gcs_client = None

    data_deg = res_deg.json()
    assert data_deg["status"] == "degraded"
    assert data_deg["ok"] is False
    assert data_deg["checks"]["store_a"]["ok"] is True
    assert data_deg["checks"]["store_b"]["ok"] is False
    assert data_deg["checks"]["chromium"]["ok"] is True
    assert data_deg["checks"]["gcs_bucket"]["ok"] is False
    assert data_deg["checks"]["gcs_bucket"]["configured"] is True

    # 3. Unhealthy when Chromium cannot launch
    monkeypatch.delenv("GCS_BUCKET", raising=False)

    async def _chromium_fail(timeout_s: float = 10.0) -> dict[str, Any]:
        return {
            "ok": False,
            "status": "unavailable",
            "version": None,
            "latency_ms": 12,
            "detail": "Chromium binary missing",
        }

    with (
        patch.object(engine_main, "_probe_http_service", side_effect=_http_all_ok),
        patch.object(engine_main, "_probe_chromium", side_effect=_chromium_fail),
        TestClient(engine_main.app) as client,
    ):
        res_bad = client.get("/api/health/deep")

    data_bad = res_bad.json()
    assert data_bad["status"] == "unhealthy"
    assert data_bad["ok"] is False
    assert data_bad["checks"]["chromium"]["ok"] is False
