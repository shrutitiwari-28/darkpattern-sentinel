"""Append-only, hash-chained JSONL receipt ledger with GCS create-only persistence & startup rebuild."""
import json
import logging
import os
from pathlib import Path
import shutil
import tempfile
from threading import RLock
from typing import Any
import uuid

from models import PatchProposal, ProofResult, Receipt, TestPlan, canonical_sha256, utc_now_iso
from patcher import get_sandbox_root

log = logging.getLogger("sentinel.receipts")
GENESIS = "0" * 64
LEDGER_PATH = Path(os.getenv("RECEIPTS_PATH") or Path(__file__).resolve().parent / "receipts.jsonl")
_EXCLUDED = {"sha256", "gcs_object", "gcs_generation"}


def receipt_digest(r: Receipt) -> str:
    """SHA-256 over the full receipt body (incl. embedded proofs & patch_source) except sha256 and GCS metadata."""
    return canonical_sha256({k: v for k, v in r.model_dump(mode="json").items() if k not in _EXCLUDED})


def build_receipt(
    run_id: str,
    plan: TestPlan,
    proposal: PatchProposal,
    before: ProofResult,
    after: ProofResult,
    approved_at: str | None = None,
) -> Receipt:
    return Receipt(
        receipt_id=f"rcpt-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        planner_source=plan.planner_source,
        patch_source=proposal.patch_source,
        plan_hash=plan.plan_hash,
        diff_hash=proposal.diff_hash,
        before_proof_hash=before.proof_hash,
        after_proof_hash=after.proof_hash,
        before_proof=before,
        after_proof=after,
        approved_at=approved_at or utc_now_iso(),
    )


def _get_gcs_client(client: Any = None):
    if client is not None:
        return client
    from google.cloud import storage

    return storage.Client()


def _upload_gcs(receipt: Receipt, seq: int, gcs_client: Any = None) -> None:
    """Upload receipt JSON (if_generation_match=0 create-only) and run evidence PNGs to GCS."""
    bucket_name = os.getenv("GCS_BUCKET", "").strip()
    if not bucket_name:
        return
    try:
        client = _get_gcs_client(gcs_client)
        bucket = client.bucket(bucket_name)

        obj_name = f"receipts/{seq:06d}-{receipt.receipt_id}.json"
        blob = bucket.blob(obj_name)
        blob.upload_from_string(
            receipt.model_dump_json(),
            content_type="application/json",
            if_generation_match=0,
        )
        receipt.gcs_object = f"gs://{bucket_name}/{obj_name}"
        receipt.gcs_generation = str(blob.generation)

        ev_dir = get_sandbox_root() / receipt.run_id / "evidence"
        if ev_dir.is_dir():
            for png_file in sorted(ev_dir.glob("*.png")):
                ev_blob = bucket.blob(f"evidence/{receipt.run_id}/{png_file.name}")
                try:
                    ev_blob.upload_from_filename(
                        str(png_file),
                        content_type="image/png",
                        if_generation_match=0,
                    )
                except Exception as ev_exc:
                    log.debug("Evidence PNG upload skipped for %s: %s", png_file.name, ev_exc)
    except Exception as exc:
        log.warning("GCS upload skipped: %s", exc)


def download_evidence_from_gcs(run_id: str, filename: str, dest: Path, gcs_client: Any = None) -> bool:
    """Restore a missing evidence PNG from GCS on container restart if GCS_BUCKET is configured."""
    bucket_name = os.getenv("GCS_BUCKET", "").strip()
    if not bucket_name:
        return False
    try:
        client = _get_gcs_client(gcs_client)
        blob = client.bucket(bucket_name).blob(f"evidence/{run_id}/{filename}")
        if not blob.exists():
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        blob.download_to_filename(str(dest))
        return True
    except Exception as exc:
        log.warning("GCS evidence fetch failed for %s/%s: %s", run_id, filename, exc)
        return False


def rebuild_ledger_from_gcs(
    path: Path | str | None = None,
    gcs_client: Any = None,
) -> int:
    """Rebuild local receipts.jsonl in sequence order from gs://$GCS_BUCKET/receipts/ on startup."""
    bucket_name = os.getenv("GCS_BUCKET", "").strip()
    if not bucket_name:
        return 0
    target_path = Path(path or LEDGER_PATH)
    try:
        client = _get_gcs_client(gcs_client)
        blobs = sorted(
            client.list_blobs(bucket_name, prefix="receipts/"),
            key=lambda b: b.name,
        )
        valid_lines: list[str] = []
        for blob in blobs:
            if not blob.name.endswith(".json"):
                continue
            raw_text = blob.download_as_text(encoding="utf-8")
            parsed = Receipt.model_validate(json.loads(raw_text))
            if not parsed.gcs_object:
                parsed.gcs_object = f"gs://{bucket_name}/{blob.name}"
            if blob.generation and not parsed.gcs_generation:
                parsed.gcs_generation = str(blob.generation)
            valid_lines.append(parsed.model_dump_json())

        target_path.parent.mkdir(parents=True, exist_ok=True)
        with open(target_path, "w", encoding="utf-8", newline="\n") as f:
            for ln in valid_lines:
                f.write(ln + "\n")
            f.flush()
            os.fsync(f.fileno())
        log.info("Rebuilt %d receipt(s) from gs://%s/receipts/", len(valid_lines), bucket_name)
        return len(valid_lines)
    except Exception as exc:
        log.warning("Startup GCS ledger rebuild skipped/failed: %s", exc)
        return 0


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
            if (
                r.before_proof.proof_hash != r.before_proof_hash
                or r.after_proof.proof_hash != r.after_proof_hash
                or r.before_proof.plan_hash != r.plan_hash
            ):
                errors.append(f"line {n}: embedded proof/plan hash mismatch")
            prev = receipt_digest(r)
    return {"valid": not errors, "count": count, "head": prev, "errors": errors}


def simulate_tamper(
    path: Path | str | None = None,
    index: int = 0,
    field: str = "diff_hash",
) -> dict:
    """Copy ledger to a temp file, mutate one field of receipt `index`, verify the copy, and delete temp file."""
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
    def __init__(self, path: Path | str | None = None, gcs_client: Any = None):
        self.path = Path(path or LEDGER_PATH)
        self._lock = RLock()
        self._gcs_client = gcs_client

    def rebuild(self) -> int:
        with self._lock:
            return rebuild_ledger_from_gcs(self.path, gcs_client=self._gcs_client)

    def head(self) -> str:
        rs = load_receipts(self.path)
        return rs[-1].sha256 if rs else GENESIS

    def append(self, receipt: Receipt) -> Receipt:
        with self._lock:
            existing = load_receipts(self.path)
            seq = len(existing) + 1
            receipt.prev_sha256 = existing[-1].sha256 if existing else GENESIS
            receipt.sha256 = receipt_digest(receipt)
            _upload_gcs(receipt, seq=seq, gcs_client=self._gcs_client)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8", newline="\n") as f:
                f.write(receipt.model_dump_json() + "\n")
                f.flush()
                os.fsync(f.fileno())
            return receipt
