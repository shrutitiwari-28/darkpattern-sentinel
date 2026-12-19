"""Append-only, hash-chained JSONL receipt ledger with optional GCS upload."""
import json
import logging
import os
from pathlib import Path
from threading import RLock
import uuid

from models import ProofResult, Receipt, TestPlan, PatchProposal, canonical_sha256, utc_now_iso

log = logging.getLogger("sentinel.receipts")
GENESIS = "0" * 64
LEDGER_PATH = Path(os.getenv("RECEIPTS_PATH") or Path(__file__).resolve().parent / "receipts.jsonl")
_EXCLUDED = {"sha256", "gcs_object", "gcs_generation"}


def receipt_digest(r: Receipt) -> str:
    """SHA-256 over the full receipt body (incl. embedded proofs) except sha256 and GCS metadata."""
    return canonical_sha256({k: v for k, v in r.model_dump(mode="json").items() if k not in _EXCLUDED})


def build_receipt(run_id: str, plan: TestPlan, proposal: PatchProposal, before: ProofResult,
                  after: ProofResult, approved_at: str | None = None) -> Receipt:
    return Receipt(
        receipt_id=f"rcpt-{uuid.uuid4().hex[:12]}", run_id=run_id, planner_source=plan.planner_source,
        patch_source=proposal.patch_source,
        plan_hash=plan.plan_hash, diff_hash=proposal.diff_hash, before_proof_hash=before.proof_hash,
        after_proof_hash=after.proof_hash, before_proof=before, after_proof=after,
        approved_at=approved_at or utc_now_iso())


def _upload_gcs(receipt: Receipt) -> None:
    bucket = os.getenv("GCS_BUCKET", "").strip()
    if not bucket:
        return
    try:
        from google.cloud import storage  # optional dependency
        blob = storage.Client().bucket(bucket).blob(f"receipts/{receipt.receipt_id}.json")
        blob.upload_from_string(receipt.model_dump_json(), content_type="application/json")
        receipt.gcs_object, receipt.gcs_generation = f"gs://{bucket}/{blob.name}", str(blob.generation)
    except Exception as exc:  # no creds / no package / network: local ledger still authoritative
        log.warning("GCS upload skipped: %s", exc)


def load_receipts(path: Path | str | None = None) -> list[Receipt]:
    p = Path(path or LEDGER_PATH)
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(Receipt.model_validate(json.loads(line)))
            except Exception:
                continue
    return out


def verify_chain(path: Path | str | None = None) -> dict:
    """Recompute every digest and link. Returns {valid, count, head, errors}."""
    p, errors, prev, count = Path(path or LEDGER_PATH), [], GENESIS, 0
    if p.exists():
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
                r = Receipt.model_validate(raw)
            except Exception as exc:
                errors.append(f"line {n}: unreadable ({exc.__class__.__name__})")
                continue
            count += 1
            if set(raw) - set(Receipt.model_fields):
                errors.append(f"line {n}: unexpected fields")
            if r.prev_sha256 != prev:
                errors.append(f"line {n}: broken link (prev_sha256 mismatch)")
            if receipt_digest(r) != r.sha256:
                errors.append(f"line {n}: content hash mismatch")
            if (r.before_proof.proof_hash != r.before_proof_hash or r.after_proof.proof_hash != r.after_proof_hash
                    or r.before_proof.plan_hash != r.plan_hash):
                errors.append(f"line {n}: embedded proof/plan hash mismatch")
            prev = r.sha256
    return {"valid": not errors, "count": count, "head": prev, "errors": errors}


class ReceiptLedger:
    def __init__(self, path: Path | str | None = None):
        self.path, self._lock = Path(path or LEDGER_PATH), RLock()

    def head(self) -> str:
        rs = load_receipts(self.path)
        return rs[-1].sha256 if rs else GENESIS

    def append(self, receipt: Receipt) -> Receipt:
        with self._lock:
            receipt.prev_sha256 = self.head()
            receipt.sha256 = receipt_digest(receipt)
            _upload_gcs(receipt)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8", newline="\n") as f:
                f.write(receipt.model_dump_json() + "\n")
                f.flush()
                os.fsync(f.fileno())
            return receipt
