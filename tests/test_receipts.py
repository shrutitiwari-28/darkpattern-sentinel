"""Pure-logic unit tests for sentinel-engine/receipts.py hash-chained ledger & tamper checks."""

import json
from pathlib import Path

import pytest

from models import (
    CartSelectors,
    CheckoutSelectors,
    PatchProposal,
    PatternVerdict,
    ProofResult,
    Receipt,
    TestPlan as StoreTestPlan,
)
import receipts


def _sample_receipt_bundle(run_id: str = "run-rcpt-01") -> Receipt:
    plan = StoreTestPlan(
        plan_id=f"plan-{run_id}",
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
    before = ProofResult(
        run_id=run_id,
        phase="initial",
        plan_id=plan.plan_id,
        plan_hash=plan.plan_hash,
        target_url=plan.store_url,
        unanimous_3_of_3=True,
        any_dark_pattern_detected=True,
        verdicts={
            "basket_sneaking": PatternVerdict(
                pattern="basket_sneaking", detected=True, context_verdicts=[True, True, True], unanimous=True
            ),
            "drip_pricing": PatternVerdict(
                pattern="drip_pricing", detected=True, context_verdicts=[True, True, True], unanimous=True
            ),
            "false_urgency": PatternVerdict(
                pattern="false_urgency", detected=True, context_verdicts=[True, True, True], unanimous=True
            ),
        },
    )
    after = ProofResult(
        run_id=run_id,
        phase="re_proof",
        plan_id=plan.plan_id,
        plan_hash=plan.plan_hash,
        target_url="http://127.0.0.1:9999",
        unanimous_3_of_3=True,
        any_dark_pattern_detected=False,
        verdicts={
            "basket_sneaking": PatternVerdict(
                pattern="basket_sneaking", detected=False, context_verdicts=[False, False, False], unanimous=True
            ),
            "drip_pricing": PatternVerdict(
                pattern="drip_pricing", detected=False, context_verdicts=[False, False, False], unanimous=True
            ),
            "false_urgency": PatternVerdict(
                pattern="false_urgency", detected=False, context_verdicts=[False, False, False], unanimous=True
            ),
        },
    )
    proposal = PatchProposal(
        proposal_id=f"prop-{run_id}",
        run_id=run_id,
        files_touched=["templates/cart.html"],
        unified_diff="--- a/templates/cart.html\n+++ b/templates/cart.html\n@@ -1 +1 @@\n-a\n+b\n",
        patch_source="deterministic",
    )
    return receipts.build_receipt(
        run_id=run_id,
        plan=plan,
        proposal=proposal,
        before=before,
        after=after,
        approved_at="2026-12-20T09:00:00+00:00",
    )


def test_empty_ledger_verifies_cleanly_at_genesis(tmp_path: Path) -> None:
    ledger_file = tmp_path / "empty.jsonl"
    ledger = receipts.ReceiptLedger(path=ledger_file)

    assert ledger.head() == receipts.GENESIS
    status = receipts.verify_chain(ledger_file)
    assert status == {"valid": True, "count": 0, "head": receipts.GENESIS, "errors": []}


def test_append_links_prev_sha256_and_verify_chain_passes(tmp_path: Path) -> None:
    ledger_file = tmp_path / "receipts.jsonl"
    ledger = receipts.ReceiptLedger(path=ledger_file)

    r1 = ledger.append(_sample_receipt_bundle("run-001"))
    r2 = ledger.append(_sample_receipt_bundle("run-002"))
    r3 = ledger.append(_sample_receipt_bundle("run-003"))

    assert r1.prev_sha256 == receipts.GENESIS
    assert r2.prev_sha256 == r1.sha256
    assert r3.prev_sha256 == r2.sha256
    assert ledger.head() == r3.sha256

    verified = receipts.verify_chain(ledger_file)
    assert verified["valid"] is True
    assert verified["count"] == 3
    assert verified["head"] == r3.sha256
    assert verified["errors"] == []


def test_receipt_digest_ignores_gcs_metadata_but_binds_patch_source() -> None:
    rcpt = _sample_receipt_bundle("run-meta")
    base_digest = receipts.receipt_digest(rcpt)

    rcpt.gcs_object = "gs://sentinel-bucket/receipts/000001.json"
    rcpt.gcs_generation = "987654321"
    assert receipts.receipt_digest(rcpt) == base_digest

    rcpt.patch_source = "gemini"
    assert receipts.receipt_digest(rcpt) != base_digest


@pytest.mark.parametrize(
    ("field", "mutated_value"),
    [
        ("diff_hash", "f" * 64),
        ("approved_at", "1999-01-01T00:00:00+00:00"),
        ("planner_source", "gemini"),
        ("patch_source", "gemini"),
    ],
)
def test_single_field_tamper_detected_and_unlinks_downstream(
    tmp_path: Path, field: str, mutated_value: str
) -> None:
    ledger_file = tmp_path / "tamper.jsonl"
    ledger = receipts.ReceiptLedger(path=ledger_file)
    ledger.append(_sample_receipt_bundle("run-a"))
    ledger.append(_sample_receipt_bundle("run-b"))

    lines = ledger_file.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first[field] = mutated_value
    lines[0] = json.dumps(first, separators=(",", ":"))
    ledger_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    check = receipts.verify_chain(ledger_file)
    assert check["valid"] is False
    assert any("line 1: content hash mismatch" in err for err in check["errors"])
    assert any("line 2: broken link (prev_sha256 mismatch)" in err for err in check["errors"])


def test_broken_prev_sha256_link_detected_even_when_entry_sha256_is_recomputed(
    tmp_path: Path,
) -> None:
    ledger_file = tmp_path / "broken-link.jsonl"
    ledger = receipts.ReceiptLedger(path=ledger_file)
    ledger.append(_sample_receipt_bundle("run-1"))
    ledger.append(_sample_receipt_bundle("run-2"))

    lines = ledger_file.read_text(encoding="utf-8").splitlines()
    forged = json.loads(lines[1])
    forged["prev_sha256"] = "b" * 64
    forged_model = Receipt.model_validate(forged)
    forged["sha256"] = receipts.receipt_digest(forged_model)
    lines[1] = json.dumps(forged, separators=(",", ":"))
    ledger_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    check = receipts.verify_chain(ledger_file)
    assert check["valid"] is False
    assert "line 2: broken link (prev_sha256 mismatch)" in check["errors"]


def test_verify_chain_flags_unexpected_json_fields(tmp_path: Path) -> None:
    ledger_file = tmp_path / "unexpected.jsonl"
    ledger = receipts.ReceiptLedger(path=ledger_file)
    ledger.append(_sample_receipt_bundle("run-extra"))

    raw = json.loads(ledger_file.read_text(encoding="utf-8").strip())
    raw["injected_field"] = "unauthorized"
    ledger_file.write_text(json.dumps(raw) + "\n", encoding="utf-8")

    check = receipts.verify_chain(ledger_file)
    assert check["valid"] is False
    assert "line 1: unexpected fields" in check["errors"]


def test_simulate_tamper_operates_on_temp_copy_without_mutating_real_ledger(tmp_path: Path) -> None:
    ledger_file = tmp_path / "sim.jsonl"
    ledger = receipts.ReceiptLedger(path=ledger_file)
    ledger.append(_sample_receipt_bundle("run-s1"))
    ledger.append(_sample_receipt_bundle("run-s2"))
    ledger.append(_sample_receipt_bundle("run-s3"))

    sim = receipts.simulate_tamper(path=ledger_file, index=0, field="diff_hash")
    assert sim["valid"] is False
    assert sim["broken_at"] == 0
    assert sim["stored_sha256"] != sim["recomputed_sha256"]
    assert sim["downstream_unlinked"] == [1, 2]

    real_after = receipts.verify_chain(ledger_file)
    assert real_after["valid"] is True
    assert real_after["count"] == 3
