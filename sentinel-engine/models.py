"""Pydantic schemas for DarkPattern Sentinel v3: TestPlan, ProofResult, PatchProposal, Receipt."""

from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field

PlannerSource = Literal["gemini", "fallback"]
PatchSource = Literal["gemini", "deterministic"]
FallbackReason = Literal[
    "no_key",
    "timeout",
    "auth_error",
    "api_error",
    "invalid_json",
    "selectors_invalid",
]
AuthMode = Literal["api_key", "vertex"]
DarkPatternName = Literal["basket_sneaking", "drip_pricing", "false_urgency"]


class PlannerDiagnostics(BaseModel):
    """Provenance and failure diagnostics for Gemini Explorer & /api/planner/selftest."""

    model: str
    auth_mode: AuthMode
    key_present: bool
    error_class: str | None = None
    error_message: str | None = None
    selectors_valid: bool | None = None
    latency_ms: int = 0
    fallback_reason: FallbackReason | None = None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_sha256(payload: Any) -> str:
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


class CartSelectors(BaseModel):
    """CSS selectors validated against Store A /cart."""

    addon_checkbox: str = Field(..., min_length=1)
    addon_price: str = Field(..., min_length=1)
    cart_total: str = Field(..., min_length=1)
    proceed_to_checkout: str = Field(..., min_length=1)
    urgency_timer: str = Field(..., min_length=1)


class CheckoutSelectors(BaseModel):
    """CSS selectors validated against Store A /checkout."""

    checkout_total: str = Field(..., min_length=1)


class TestPlan(BaseModel):
    """Strict selector test plan produced by Gemini Explorer or scripted fallback."""

    plan_id: str
    store_url: str
    cart_path: str = "/cart"
    checkout_path: str = "/checkout"
    planner_source: PlannerSource
    planner_diagnostics: PlannerDiagnostics | None = None
    cart_selectors: CartSelectors
    checkout_selectors: CheckoutSelectors
    plan_hash: str = ""
    created_at: str = Field(default_factory=utc_now_iso)

    def model_post_init(self, __context: Any) -> None:
        if not self.plan_hash:
            self.plan_hash = canonical_sha256(
                {
                    "cart_path": self.cart_path,
                    "checkout_path": self.checkout_path,
                    "cart_selectors": self.cart_selectors.model_dump(),
                    "checkout_selectors": self.checkout_selectors.model_dump(),
                }
            )


class PatternVerdict(BaseModel):
    """Deterministic code-evaluated verdict across 3 fresh browser contexts."""

    pattern: DarkPatternName
    detected: bool
    context_verdicts: list[bool] = Field(..., min_length=3, max_length=3)
    agreement_count: str = ""
    unanimous: bool
    verdict: Literal["PASS", "FAIL"] = "PASS"
    evidence: dict[str, Any] = Field(default_factory=dict)

    def model_post_init(self, __context: Any) -> None:
        positives = sum(1 for flag in self.context_verdicts if flag)
        total = len(self.context_verdicts)
        if not self.agreement_count:
            self.agreement_count = f"{positives}/{total}"
        self.verdict = "FAIL" if self.detected else "PASS"


class ProofResult(BaseModel):
    """Output of the 3-context Playwright proof engine."""

    run_id: str
    phase: Literal["initial", "re_proof"]
    plan_id: str
    plan_hash: str
    target_url: str
    contexts_run: int = 3
    unanimous_3_of_3: bool
    any_dark_pattern_detected: bool
    verdict: Literal["PASS", "FAIL"] = "PASS"
    verdicts: dict[DarkPatternName, PatternVerdict]
    evidence: dict[str, Any] = Field(default_factory=dict)
    proof_hash: str = ""
    timestamp: str = Field(default_factory=utc_now_iso)

    def model_post_init(self, __context: Any) -> None:
        self.verdict = "FAIL" if self.any_dark_pattern_detected else "PASS"
        if not self.proof_hash:
            self.proof_hash = canonical_sha256(
                {
                    "phase": self.phase,
                    "plan_hash": self.plan_hash,
                    "unanimous_3_of_3": self.unanimous_3_of_3,
                    "verdict": self.verdict,
                    "verdicts": {k: v.model_dump() for k, v in self.verdicts.items()},
                    "evidence": self.evidence,
                }
            )


class PatchProposal(BaseModel):
    """Allowlisted unified diff proposal staged against isolated sandbox."""

    proposal_id: str
    run_id: str
    files_touched: list[str]
    unified_diff: str
    patch_source: PatchSource = "deterministic"
    preflight_verdict: Literal["PASS", "FAIL", "SKIPPED"] | None = None
    preflight_unanimous: bool | None = None
    diff_hash: str = ""
    diff_bytes: int = 0
    diff_lines: int = 0
    attempt: int = 1
    status: Literal["pending", "approved", "rejected"] = "pending"
    created_at: str = Field(default_factory=utc_now_iso)

    def model_post_init(self, __context: Any) -> None:
        encoded = self.unified_diff.encode("utf-8")
        if not self.diff_hash:
            self.diff_hash = hashlib.sha256(encoded).hexdigest()
        if not self.diff_bytes:
            self.diff_bytes = len(encoded)
        if not self.diff_lines:
            self.diff_lines = len(self.unified_diff.splitlines())


class SnippetPreviewRequest(BaseModel):
    """Static HTML snippet input for advisory CCPA 2023 dark-pattern preview."""

    model_config = ConfigDict(extra="ignore")

    html: str = Field(..., min_length=1, max_length=120_000)


class TamperDemoRequest(BaseModel):
    """Payload for POST /api/demo/tamper (mutates a temp copy only)."""

    model_config = ConfigDict(extra="ignore")

    index: int = 0
    field: str = "diff_hash"


class ApproveRequest(BaseModel):
    """Human approval gate payload accepting diff_hash (and legacy aliases) without 422 errors."""

    model_config = ConfigDict(extra="ignore")

    diff_hash: str | None = None
    approved_diff_sha256: str | None = None
    sha256: str | None = None
    run_id: str | None = None
    approver: str = "human-reviewer"
    note: str | None = None

    def resolved_hash(self) -> str:
        for candidate in (self.diff_hash, self.approved_diff_sha256, self.sha256):
            if candidate is not None and str(candidate).strip():
                return str(candidate).strip()
        return ""


class Receipt(BaseModel):
    """Tamper-evident hash-chained verification receipt stored in versioned GCS."""

    receipt_id: str
    run_id: str
    planner_source: PlannerSource
    patch_source: PatchSource = "deterministic"
    plan_hash: str
    diff_hash: str
    before_proof_hash: str
    after_proof_hash: str
    before_proof: ProofResult
    after_proof: ProofResult
    approved_at: str
    created_at: str = Field(default_factory=utc_now_iso)
    prev_sha256: str = "0" * 64
    sha256: str = ""
    gcs_object: str | None = None
    gcs_generation: str | None = None

    def compute_sha256(self) -> str:
        excluded = {"sha256", "gcs_object", "gcs_generation"}
        return canonical_sha256(
            {k: v for k, v in self.model_dump(mode="json").items() if k not in excluded}
        )

    def model_post_init(self, __context: Any) -> None:
        if not self.sha256:
            self.sha256 = self.compute_sha256()
