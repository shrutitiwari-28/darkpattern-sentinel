"""Sandbox copy, real unified diffs, SHA-256 approval gate, allowlisted patch application."""
import difflib
import hashlib
import hmac
import os
from pathlib import Path
import posixpath
import re
import shutil
import tempfile
import uuid

from models import PatchProposal

PATCH_ALLOWLIST: tuple[str, str, str] = (
    "templates/cart.html",
    "templates/checkout.html",
    "static/store.js",
)
DEFAULT_STORE_DIR = Path(__file__).resolve().parent.parent / "store-service"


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
    """Copy ONLY the allowlisted files into get_sandbox_root()/run_id."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", run_id):
        raise PatchError(f"Unsafe run_id: {run_id!r}")
    store = Path(store_dir or os.getenv("STORE_SERVICE_DIR") or DEFAULT_STORE_DIR).resolve()
    run_dir = get_sandbox_root() / run_id
    if run_dir.exists():
        shutil.rmtree(run_dir)
    for rel in PATCH_ALLOWLIST:
        dst = run_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(store / rel, dst)
    return run_dir


# ---- fixers: each takes file text and returns fixed text -------------------------------
def _fix_basket(t: str) -> str:
    out = re.sub(r"^[ \t]*\{\{\s*basket_checked_attr\s*\}\}[ \t]*\n", "", t, flags=re.M)
    if out == t:
        out = re.sub(r'(<input\b[^>]*?id="addon-warranty"[^>]*?)\s+checked\b', r"\1", t, flags=re.S)
    return out


def _remove_div(t: str, marker: str) -> str:
    m = t.find(marker)
    if m < 0:
        return t
    o, c = t.rfind("<div", 0, m), t.find("</div>", m)
    if o < 0 or c < 0:
        return t
    s = t.rfind("\n", 0, o) + 1
    e = t.find("\n", c)
    return t[:s] + t[(len(t) if e < 0 else e + 1):]


def _strip_js_timer(t: str) -> str:
    lines = t.split("\n")
    start = next((i for i, l in enumerate(lines) if 'getElementById("urgency-banner")' in l), None)
    if start is None:
        return t
    if_idx = next((i for i in range(start, len(lines)) if "bannerEl &&" in lines[i]), None)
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
        ("false_urgency", lambda t: _remove_div(t, 'id="urgency-banner"')),
    ],
    "templates/checkout.html": [("drip_pricing", lambda t: _remove_div(t, 'id="drip-fee-row"'))],
    "static/store.js": [("false_urgency", _strip_js_timer)],
}


def generate_proposal(run_dir: Path, run_id: str, proof, attempt: int = 1) -> PatchProposal:
    """Build a real unified diff (sandbox copy -> fixed) for every confirmed dark pattern."""
    confirmed = {n for n, v in proof.verdicts.items() if v.verdict == "FAIL" or v.detected}
    chunks, touched = [], []
    for rel in PATCH_ALLOWLIST:
        before = _read(Path(run_dir) / rel)
        after = before
        for pattern, fixer in FIXERS[rel]:
            if pattern in confirmed:
                after = fixer(after)
        if after != before:
            touched.append(rel)
            chunks.append("".join(difflib.unified_diff(
                before.splitlines(True), after.splitlines(True), f"a/{rel}", f"b/{rel}")))
    diff = "".join(chunks)
    return PatchProposal(
        proposal_id=f"prop-{uuid.uuid4().hex[:12]}", run_id=run_id, files_touched=touched,
        unified_diff=diff, diff_hash=compute_diff_hash(diff),
        diff_bytes=len(diff.encode("utf-8")), diff_lines=len(diff.splitlines()), attempt=attempt)


# ---- unified diff parsing + application ------------------------------------------------
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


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
