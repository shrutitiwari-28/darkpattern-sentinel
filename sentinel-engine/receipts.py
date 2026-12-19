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
            prev = receipt_digest(r)
    return {"valid": not errors, "count": count, "head": prev, "errors": errors}


def simulate_tamper(
    path: Path | str | None = None,
    index: int = 0,
    field: str = "diff_hash",
) -> dict:
    """Copy ledger to a temp file, mutate one field of receipt `index`, verify the copy, and delete temp file."""
    import shutil
    import tempfile

    src = Path(path or LEDGER_PATH)
    if not src.exists():
        raise ValueError("No receipts exist in ledger yet; complete at least one audit & approval first.")

    lines = [ln for ln in src.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        raise ValueError("Receipt ledger is empty.")

    target_idx = len(lines) + index if index < 0 else index
    if target_idx < 0 or target_idx >= len(lines):
        raise IndexError(f"Receipt index {index} out of range (0..{len(lines) - 1}).")

    allowed_mutations = {
        "diff_hash",
        "plan_hash",
        "before_proof_hash",
        "after_proof_hash",
        "approved_at",
        "run_id",
        "planner_source",
    }
    if field not in allowed_mutations:
        raise ValueError(f"Unsupported tamper field {field!r}; choose from {sorted(allowed_mutations)}.")

    fd, tmp_name = tempfile.mkstemp(prefix="sentinel-tamper-", suffix=".jsonl")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copyfile(src, tmp_path)
        copy_lines = [ln for ln in tmp_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        target_obj = json.loads(copy_lines[target_idx])
        stored_sha256 = str(target_obj.get("sha256", ""))

        if field in ("diff_hash", "plan_hash", "before_proof_hash", "after_proof_hash"):
            orig_val = str(target_obj.get(field, ""))
            suffix = "ffff" if not orig_val.endswith("ffff") else "0000"
            target_obj[field] = (orig_val[:60] if len(orig_val) >= 60 else orig_val.ljust(60, "0")) + suffix
        elif field == "approved_at":
            target_obj[field] = "1999-12-31T23:59:59+00:00"
        elif field == "planner_source":
            target_obj[field] = "gemini" if target_obj.get(field) == "fallback" else "fallback"
        elif field == "run_id":
            target_obj[field] = f"{target_obj.get('run_id', 'run')}-tampered"

        copy_lines[target_idx] = json.dumps(target_obj, separators=(",", ":"))
        tmp_path.write_text("\n".join(copy_lines) + "\n", encoding="utf-8")

        tampered_receipt = Receipt.model_validate(target_obj)
        recomputed_sha256 = receipt_digest(tampered_receipt)
        chain_check = verify_chain(tmp_path)
        downstream_indices = list(range(target_idx + 1, len(copy_lines)))

        return {
            "valid": chain_check["valid"],
            "broken_at": target_idx,
            "tampered_field": field,
            "stored_sha256": stored_sha256,
            "recomputed_sha256": recomputed_sha256,
            "downstream_unlinked": downstream_indices,
            "downstream_count": len(downstream_indices),
            "copy_errors": chain_check["errors"],
        }
    finally:
        tmp_path.unlink(missing_ok=True)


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
