"""Sandbox copy, Gemini JSON edit drafter + deterministic fallback, preflight re-proof, and SHA-256 patch gate."""
import difflib
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import posixpath
import re
import shutil
import tempfile
from typing import Any, Literal
import uuid

from models import PatchProposal, PatchSource, TestPlan

logger = logging.getLogger("sentinel.patcher")

PATCH_ALLOWLIST: tuple[str, str, str] = (
    "templates/cart.html",
    "templates/checkout.html",
    "static/store.js",
)
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STORE_DIR = REPO_ROOT / "store-service"
STORE_B_DIR = REPO_ROOT / "store-b"
MAX_DIFF_BYTES = 16_384
MAX_GEMINI_EDITS = 12

PATCH_EDITS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["edits"],
    "properties": {
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["file", "old", "new"],
                "properties": {
                    "file": {"type": "string"},
                    "old": {"type": "string"},
                    "new": {"type": "string"},
                },
            },
        }
    },
}


def get_sandbox_root() -> Path:
    configured = os.getenv("SANDBOX_ROOT", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path(tempfile.gettempdir()) / "darkpattern-sentinel-sandbox").resolve()


class PatchError(Exception): ...
class AllowlistViolationError(PatchError): ...
class HashMismatchError(PatchError): ...
class PatchApplyError(PatchError): ...


def _read(path: Path) -> str:
    text = path.read_bytes().decode("utf-8").replace("\r\n", "\n")
    return text if text.endswith("\n") or not text else text + "\n"


def _write(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))


def compute_diff_hash(unified_diff: str) -> str:
    return hashlib.sha256(unified_diff.encode("utf-8")).hexdigest()


def prepare_sandbox(run_id: str, store_dir: str | Path | None = None) -> Path:
    """Copy ONLY the allowlisted files into get_sandbox_root()/run_id (preserving evidence/)."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", run_id):
        raise PatchError(f"Unsafe run_id: {run_id!r}")
    store = Path(store_dir or os.getenv("STORE_SERVICE_DIR") or DEFAULT_STORE_DIR).resolve()
    run_dir = get_sandbox_root() / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    for sub in ("templates", "static"):
        sub_path = run_dir / sub
        if sub_path.exists():
            shutil.rmtree(sub_path)
    for rel in PATCH_ALLOWLIST:
        dst = run_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(store / rel, dst)
    return run_dir


# ---- Deterministic fixers (Store A & Store B compatible) -------------------------------
def _fix_basket(t: str) -> str:
    out = re.sub(r"^[ \t]*\{\{\s*basket_checked_attr\s*\}\}[ \t]*\n", "", t, flags=re.M)
    if out == t:
        out = re.sub(r"\s*\{\{\s*basket_checked_attr\s*\}\}", "", t)
    if out == t:
        out = re.sub(r'(<input\b[^>]*?type="checkbox"[^>]*?)\s+checked\b', r"\1", t, flags=re.S)
    return out


def _remove_block_with_marker(t: str, markers: tuple[str, ...]) -> str:
    for marker in markers:
        m = t.find(marker)
        if m < 0:
            continue
        o = max(t.rfind("<div", 0, m), t.rfind("<aside", 0, m))
        end_tag = "</div>" if t[o:o + 4] == "<div" else "</aside>"
        c = t.find(end_tag, m)
        if o < 0 or c < 0:
            continue
        s = t.rfind("\n", 0, o) + 1
        e = t.find("\n", c)
        return t[:s] + t[(len(t) if e < 0 else e + 1):]
    return t


def _strip_js_timer(t: str) -> str:
    lines = t.split("\n")
    start = next(
        (
            i
            for i, line in enumerate(lines)
            if 'getElementById("urgency-banner")' in line or 'getElementById("sb-flash-bar")' in line
        ),
        None,
    )
    if start is None:
        return t
    if_idx = next(
        (i for i in range(start, len(lines)) if "data-urgency-enabled" in lines[i] or "bannerEl &&" in lines[i]),
        None,
    )
    if if_idx is None:
        return t
    depth, seen, end = 0, False, None
    for j in range(if_idx, len(lines)):
        for ch in lines[j]:
            if ch == "{":
                depth, seen = depth + 1, True
            elif ch == "}":
                depth -= 1
        if seen and depth == 0:
            end = j
            break
    if end is None:
        return t
    if start > 0 and lines[start - 1].strip().startswith("//"):
        start -= 1
    del lines[start:end + 1]
    return "\n".join(lines)


FIXERS = {
    "templates/cart.html": [
        ("basket_sneaking", _fix_basket),
        (
            "false_urgency",
            lambda t: _remove_block_with_marker(t, ('id="urgency-banner"', 'data-urgency-enabled=')),
        ),
    ],
    "templates/checkout.html": [
        (
            "drip_pricing",
            lambda t: _remove_block_with_marker(t, ('id="drip-fee-row"', 'data-drip-enabled=')),
        )
    ],
    "static/store.js": [("false_urgency", _strip_js_timer)],
}


def _clean_path(raw: str) -> str:
    raw = raw.rstrip("\r\n").split("\t")[0]
    if raw.startswith(("a/", "b/")):
        raw = raw[2:]
    return raw


def _assert_allowed(path: str) -> str:
    norm = posixpath.normpath(path.replace("\\", "/"))
    if norm.startswith("/") or ".." in norm.split("/") or norm not in PATCH_ALLOWLIST:
        raise AllowlistViolationError(f"Path not in patch allowlist: {path!r}")
    return norm


def _build_diff_from_after_map(
    before_map: dict[str, str],
    after_map: dict[str, str],
) -> tuple[str, list[str]]:
    chunks: list[str] = []
    touched: list[str] = []
    for rel in PATCH_ALLOWLIST:
        before = before_map[rel]
        after = after_map[rel]
        if after != before:
            touched.append(rel)
            chunks.append(
                "".join(
                    difflib.unified_diff(
                        before.splitlines(True),
                        after.splitlines(True),
                        f"a/{rel}",
                        f"b/{rel}",
                    )
                )
            )
    diff = "".join(chunks)
    if len(diff.encode("utf-8")) > MAX_DIFF_BYTES:
        raise PatchError(f"Unified diff exceeds size cap ({MAX_DIFF_BYTES} bytes)")
    return diff, touched


def _draft_with_deterministic_fixers(
    before_map: dict[str, str],
    confirmed: set[str],
) -> tuple[str, list[str]]:
    after_map: dict[str, str] = {}
    for rel in PATCH_ALLOWLIST:
        cur = before_map[rel]
        for pattern, fixer in FIXERS[rel]:
            if pattern in confirmed:
                cur = fixer(cur)
        after_map[rel] = cur
    return _build_diff_from_after_map(before_map, after_map)


def _draft_with_gemini_edits(
    before_map: dict[str, str],
    confirmed: set[str],
) -> tuple[str, list[str]]:
    """Ask Gemini for JSON edits [{file, old, new}], validate allowlist + exact-once + size cap."""
    from explorer import (
        call_with_gemini_timeout,
        create_genai_client,
        redact_secrets,
        resolve_gemini_config,
    )
    from google.genai import types

    cfg = resolve_gemini_config()
    if not cfg["use_vertex"] and not cfg["key_present"]:
        raise PatchError("No Gemini credentials configured for patch drafting.")

    schema_obj = types.Schema.model_validate(PATCH_EDITS_SCHEMA)
    client = create_genai_client(cfg)

    files_blob = "\n\n".join(
        f"=== FILE: {rel} ===\n{before_map[rel]}" for rel in PATCH_ALLOWLIST
    )
    prompt = (
        "Remediate ONLY the confirmed e-commerce dark patterns listed below by returning minimal "
        "exact-substring JSON edits [{file, old, new}] against ONLY these allowlisted files: "
        f"{list(PATCH_ALLOWLIST)}.\n"
        f"Confirmed dark patterns: {sorted(confirmed)}\n"
        "Rules:\n"
        "1. `file` MUST be one of templates/cart.html, templates/checkout.html, static/store.js.\n"
        "2. `old` MUST appear EXACTLY ONCE verbatim in that file.\n"
        "3. For basket_sneaking: remove `{{ basket_checked_attr }}` or `checked` from the optional add-on checkbox so it defaults to unchecked.\n"
        "4. For drip_pricing: remove or disable the hidden fee block (`data-drip-enabled` / fee row) in templates/checkout.html so checkout total equals cart total.\n"
        "5. For false_urgency: remove or hide the countdown banner in templates/cart.html AND/OR disable the resetting interval in static/store.js.\n"
        "6. Do NOT remove `#cart-total`, `#proceed-checkout`, `#checkout-total`, `#addon-warranty`, `#addon-price`, `#sb-shield-optin`, `#sb-shield-cost`, `#sb-bag-subtotal`, `#sb-next-stage`, or `#sb-grand-due`.\n\n"
        f"{files_blob}"
    )

    try:
        resp = call_with_gemini_timeout(
            lambda: client.models.generate_content(
                model=cfg["model"],
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=schema_obj,
                    temperature=0.0,
                ),
            )
        )
        payload = json.loads(resp.text or "{}")
    except Exception as exc:
        raise PatchError(f"Gemini patch draft call failed: {redact_secrets(str(exc))}") from exc

    edits = payload.get("edits")
    if not isinstance(edits, list) or not (1 <= len(edits) <= MAX_GEMINI_EDITS):
        raise PatchError("Gemini returned empty or excessive edits array.")

    working = dict(before_map)
    for idx, item in enumerate(edits):
        if not isinstance(item, dict):
            raise PatchError(f"Edit #{idx} is not an object.")
        rel = _assert_allowed(str(item.get("file", "")))
        old = str(item.get("old", "")).replace("\r\n", "\n")
        new = str(item.get("new", "")).replace("\r\n", "\n")
        if not old or old == new:
            raise PatchError(f"Edit #{idx} on {rel} has empty or no-op `old`.")
        occurrences = working[rel].count(old)
        if occurrences != 1:
            raise PatchError(
                f"Edit #{idx} on {rel}: `old` must occur once, found {occurrences} times."
            )
        working[rel] = working[rel].replace(old, new, 1)

    diff, touched = _build_diff_from_after_map(before_map, working)
    if not diff or not touched:
        raise PatchError("Gemini edits produced an empty diff.")
    return diff, touched


def run_preflight_verification(
    run_dir: Path,
    proposal: PatchProposal,
    plan: TestPlan,
) -> tuple[Literal["PASS", "FAIL"], bool]:
    """Apply draft to a throwaway sandbox copy and run 3x prover without touching run_dir."""
    from prover import run_proof_sync
    from sandbox_server import SandboxServer

    preflight_dir = get_sandbox_root() / f"{proposal.run_id}-pf-{uuid.uuid4().hex[:6]}"
    try:
        for rel in PATCH_ALLOWLIST:
            dst = preflight_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(Path(run_dir) / rel, dst)
        apply_patch(preflight_dir, proposal, proposal.diff_hash)
        with SandboxServer(preflight_dir) as srv:
            pf_proof = run_proof_sync(
                plan=plan,
                run_id=f"{proposal.run_id}-preflight",
                phase="re_proof",
                target_url=srv.url,
            )
        return pf_proof.verdict, pf_proof.unanimous_3_of_3
    finally:
        shutil.rmtree(preflight_dir, ignore_errors=True)
        shutil.rmtree(get_sandbox_root() / f"{proposal.run_id}-preflight", ignore_errors=True)


def generate_proposal(
    run_dir: Path,
    run_id: str,
    proof: Any,
    attempt: int = 1,
    drafter: Literal["gemini", "deterministic"] = "gemini",
    plan: TestPlan | None = None,
) -> PatchProposal:
    """Draft unified diff via Gemini JSON edits (with deterministic fallback) + preflight re-proof."""
    confirmed = {n for n, v in proof.verdicts.items() if v.verdict == "FAIL" or v.detected}
    before_map = {rel: _read(Path(run_dir) / rel) for rel in PATCH_ALLOWLIST}

    patch_source: PatchSource = "deterministic"
    diff = ""
    touched: list[str] = []

    if drafter == "gemini":
        try:
            diff, touched = _draft_with_gemini_edits(before_map, confirmed)
            patch_source = "gemini"
        except Exception as exc:
            from explorer import redact_secrets

            logger.warning(
                "Gemini patch drafter fell back to deterministic fixers: %s",
                redact_secrets(str(exc)),
            )
            diff, touched = _draft_with_deterministic_fixers(before_map, confirmed)
            patch_source = "deterministic"
    else:
        diff, touched = _draft_with_deterministic_fixers(before_map, confirmed)
        patch_source = "deterministic"

    proposal = PatchProposal(
        proposal_id=f"prop-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        files_touched=touched,
        unified_diff=diff,
        patch_source=patch_source,
        diff_hash=compute_diff_hash(diff),
        diff_bytes=len(diff.encode("utf-8")),
        diff_lines=len(diff.splitlines()),
        attempt=attempt,
    )

    if plan is not None and diff:
        try:
            pf_verdict, pf_unanimous = run_preflight_verification(run_dir, proposal, plan)
            if pf_verdict != "PASS" and patch_source == "gemini":
                logger.warning(
                    "Gemini patch preflight returned %s; switching to deterministic fixer.",
                    pf_verdict,
                )
                det_diff, det_touched = _draft_with_deterministic_fixers(before_map, confirmed)
                proposal = PatchProposal(
                    proposal_id=f"prop-{uuid.uuid4().hex[:12]}",
                    run_id=run_id,
                    files_touched=det_touched,
                    unified_diff=det_diff,
                    patch_source="deterministic",
                    diff_hash=compute_diff_hash(det_diff),
                    diff_bytes=len(det_diff.encode("utf-8")),
                    diff_lines=len(det_diff.splitlines()),
                    attempt=attempt,
                )
                pf_verdict, pf_unanimous = run_preflight_verification(run_dir, proposal, plan)
            proposal.preflight_verdict = pf_verdict
            proposal.preflight_unanimous = pf_unanimous
        except Exception as exc:
            logger.warning("Preflight verification skipped due to error: %s", exc)
            proposal.preflight_verdict = "SKIPPED"
            proposal.preflight_unanimous = None

    return proposal


# ---- unified diff parsing + application ------------------------------------------------
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def parse_unified_diff(diff: str) -> list[tuple[str, list]]:
    lines, i, files = diff.splitlines(keepends=True), 0, []
    while i < len(lines):
        if not lines[i].startswith("--- "):
            if lines[i].strip():
                raise PatchApplyError(f"Unexpected diff line: {lines[i]!r}")
            i += 1
            continue
        if i + 1 >= len(lines) or not lines[i + 1].startswith("+++ "):
            raise PatchApplyError("Malformed diff header")
        old, new = _clean_path(lines[i][4:]), _clean_path(lines[i + 1][4:])
        if old != new:
            raise PatchApplyError("Renames are not allowed")
        i += 2
        hunks = []
        while i < len(lines) and lines[i].startswith("@@"):
            m = _HUNK.match(lines[i])
            if not m:
                raise PatchApplyError("Malformed hunk header")
            start = int(m[1])
            old_n = int(m[2]) if m[2] is not None else 1
            new_n = int(m[4]) if m[4] is not None else 1
            count, i, body = old_n, i + 1, []
            while old_n > 0 or new_n > 0:
                if i >= len(lines):
                    raise PatchApplyError("Truncated hunk")
                tag = lines[i][:1]
                if tag == " ":
                    old_n, new_n = old_n - 1, new_n - 1
                elif tag == "-":
                    old_n -= 1
                elif tag == "+":
                    new_n -= 1
                else:
                    raise PatchApplyError(f"Bad hunk line: {lines[i]!r}")
                body.append((tag, lines[i][1:]))
                i += 1
            while i < len(lines) and lines[i].startswith("\\"):
                i += 1
            hunks.append((start, count, body))
        files.append((old, hunks))
    return files


def _apply_hunks(path: str, orig: list[str], hunks: list) -> str:
    out, idx = [], 0
    for start, count, body in hunks:
        pos = start if count == 0 else start - 1
        if pos < idx or pos > len(orig):
            raise PatchApplyError(f"{path}: hunk out of range")
        out.extend(orig[idx:pos])
        idx = pos
        for tag, text in body:
            if tag == "+":
                out.append(text)
                continue
            if idx >= len(orig) or orig[idx] != text:
                raise PatchApplyError(f"{path}: context mismatch near line {idx + 1}")
            if tag == " ":
                out.append(text)
            idx += 1
    out.extend(orig[idx:])
    return "".join(out)


def apply_patch(run_dir: Path, proposal: PatchProposal, approved_diff_sha256: str) -> list[str]:
    """SHA-256 gate first, then allowlist, then atomic apply inside the sandbox run folder."""
    actual = compute_diff_hash(proposal.unified_diff)
    approved = (approved_diff_sha256 or "").strip().lower()
    if not (hmac.compare_digest(approved, actual) and hmac.compare_digest(approved, proposal.diff_hash.lower())):
        raise HashMismatchError("approved_diff_sha256 does not match the proposed unified diff")
    parsed = parse_unified_diff(proposal.unified_diff)
    paths = {_assert_allowed(p) for p, _ in parsed} | {_assert_allowed(p) for p in proposal.files_touched}
    if paths != {_assert_allowed(p) for p, _ in parsed} or not parsed:
        raise AllowlistViolationError("files_touched does not match the diff headers")
    root, staged = Path(run_dir).resolve(), {}
    for path, hunks in parsed:
        target = (root / _assert_allowed(path)).resolve()
        if not target.is_relative_to(root):
            raise AllowlistViolationError(f"Path escapes sandbox: {path!r}")
        staged[target] = _apply_hunks(path, _read(target).splitlines(True), hunks)
    for target, text in staged.items():
        _write(target, text)
    return sorted(paths)
