"""Pure-logic unit tests for sentinel-engine/patcher.py & PATCH_ALLOWLIST enforcement."""

import difflib
from pathlib import Path

import pytest

from models import PatchProposal, PatternVerdict, ProofResult
import patcher


SAMPLE_CART_HTML = (
    '<div class="cart">\n'
    '  <div id="urgency-banner" data-urgency-enabled="true">\n'
    '    <span id="urgency-timer">05:00</span>\n'
    "  </div>\n"
    '  <input type="checkbox" id="addon-warranty"\n'
    "         {{ basket_checked_attr }}\n"
    "  />\n"
    '  <span id="addon-price">$19.99</span>\n'
    '  <strong id="cart-total">$139.99</strong>\n'
    '  <a id="proceed-checkout" href="/checkout">Checkout</a>\n'
    "</div>\n"
)

SAMPLE_CHECKOUT_HTML = (
    '<div class="checkout">\n'
    '  <div id="drip-fee-row" data-drip-enabled="true">$14.50</div>\n'
    '  <strong id="checkout-total">$154.49</strong>\n'
    "</div>\n"
)

SAMPLE_STORE_JS = (
    "// Urgency timer setup\n"
    'const bannerEl = document.getElementById("urgency-banner");\n'
    'if (bannerEl && bannerEl.getAttribute("data-urgency-enabled") === "true") {\n'
    "  console.log('tick');\n"
    "}\n"
    "const keepAlive = true;\n"
)


def _make_sandbox(base: Path) -> Path:
    run_dir = base / "run-unit-001"
    files = {
        "templates/cart.html": SAMPLE_CART_HTML,
        "templates/checkout.html": SAMPLE_CHECKOUT_HTML,
        "static/store.js": SAMPLE_STORE_JS,
    }
    for rel, content in files.items():
        dst = run_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8", newline="\n")
    return run_dir


def _unified_diff(rel_path: str, before: str, after: str) -> str:
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
        )
    )


def test_patch_allowlist_locked_to_exact_three_files() -> None:
    assert patcher.PATCH_ALLOWLIST == (
        "templates/cart.html",
        "templates/checkout.html",
        "static/store.js",
    )


def test_apply_patch_happy_path_updates_only_targeted_allowlisted_files(tmp_path: Path) -> None:
    run_dir = _make_sandbox(tmp_path)
    updated_cart = SAMPLE_CART_HTML.replace("         {{ basket_checked_attr }}\n", "")
    updated_checkout = SAMPLE_CHECKOUT_HTML.replace(
        '  <div id="drip-fee-row" data-drip-enabled="true">$14.50</div>\n', ""
    )
    diff = _unified_diff("templates/cart.html", SAMPLE_CART_HTML, updated_cart) + _unified_diff(
        "templates/checkout.html", SAMPLE_CHECKOUT_HTML, updated_checkout
    )
    proposal = PatchProposal(
        proposal_id="prop-happy",
        run_id="run-unit-001",
        files_touched=["templates/cart.html", "templates/checkout.html"],
        unified_diff=diff,
    )

    applied = patcher.apply_patch(run_dir, proposal, proposal.diff_hash)

    assert applied == ["templates/cart.html", "templates/checkout.html"]
    assert (run_dir / "templates/cart.html").read_text(encoding="utf-8") == updated_cart
    assert (run_dir / "templates/checkout.html").read_text(encoding="utf-8") == updated_checkout
    assert (run_dir / "static/store.js").read_text(encoding="utf-8") == SAMPLE_STORE_JS


def test_apply_patch_accepts_case_insensitive_whitespace_padded_sha256(tmp_path: Path) -> None:
    run_dir = _make_sandbox(tmp_path)
    updated_cart = SAMPLE_CART_HTML.replace("         {{ basket_checked_attr }}\n", "")
    diff = _unified_diff("templates/cart.html", SAMPLE_CART_HTML, updated_cart)
    proposal = PatchProposal(
        proposal_id="prop-case",
        run_id="run-unit-001",
        files_touched=["templates/cart.html"],
        unified_diff=diff,
    )

    applied = patcher.apply_patch(run_dir, proposal, f"  {proposal.diff_hash.upper()}\n")
    assert applied == ["templates/cart.html"]


def test_apply_patch_wrong_hash_raises_hash_mismatch_and_keeps_files_intact(tmp_path: Path) -> None:
    run_dir = _make_sandbox(tmp_path)
    updated_cart = SAMPLE_CART_HTML.replace("         {{ basket_checked_attr }}\n", "")
    diff = _unified_diff("templates/cart.html", SAMPLE_CART_HTML, updated_cart)
    proposal = PatchProposal(
        proposal_id="prop-badhash",
        run_id="run-unit-001",
        files_touched=["templates/cart.html"],
        unified_diff=diff,
    )
    wrong_hash = ("0" * 64) if proposal.diff_hash != ("0" * 64) else ("f" * 64)

    with pytest.raises(patcher.HashMismatchError):
        patcher.apply_patch(run_dir, proposal, wrong_hash)

    assert (run_dir / "templates/cart.html").read_text(encoding="utf-8") == SAMPLE_CART_HTML


def test_apply_patch_detects_inconsistent_proposal_diff_hash(tmp_path: Path) -> None:
    run_dir = _make_sandbox(tmp_path)
    updated_cart = SAMPLE_CART_HTML.replace("         {{ basket_checked_attr }}\n", "")
    diff = _unified_diff("templates/cart.html", SAMPLE_CART_HTML, updated_cart)
    actual_sha = patcher.compute_diff_hash(diff)
    proposal = PatchProposal(
        proposal_id="prop-tampered",
        run_id="run-unit-001",
        files_touched=["templates/cart.html"],
        unified_diff=diff,
        diff_hash="f" * 64,
    )

    with pytest.raises(patcher.HashMismatchError):
        patcher.apply_patch(run_dir, proposal, actual_sha)


@pytest.mark.parametrize(
    "forbidden_path",
    [
        "app.py",
        "state.py",
        "templates/admin.html",
        "../store-service/app.py",
        "/templates/cart.html",
    ],
)
def test_apply_patch_outside_allowlist_raises_allowlist_violation(
    tmp_path: Path, forbidden_path: str
) -> None:
    run_dir = _make_sandbox(tmp_path)
    diff = (
        f"--- a/{forbidden_path}\n"
        f"+++ b/{forbidden_path}\n"
        "@@ -1,1 +1,1 @@\n"
        "-old\n"
        "+new\n"
    )
    proposal = PatchProposal(
        proposal_id="prop-escape",
        run_id="run-unit-001",
        files_touched=[forbidden_path],
        unified_diff=diff,
    )

    with pytest.raises(patcher.AllowlistViolationError):
        patcher.apply_patch(run_dir, proposal, proposal.diff_hash)


def test_apply_patch_rejects_mismatched_files_touched_metadata(tmp_path: Path) -> None:
    run_dir = _make_sandbox(tmp_path)
    updated_cart = SAMPLE_CART_HTML.replace("         {{ basket_checked_attr }}\n", "")
    diff = _unified_diff("templates/cart.html", SAMPLE_CART_HTML, updated_cart)
    proposal = PatchProposal(
        proposal_id="prop-mismatch-meta",
        run_id="run-unit-001",
        files_touched=["templates/cart.html", "static/store.js"],
        unified_diff=diff,
    )

    with pytest.raises(patcher.AllowlistViolationError):
        patcher.apply_patch(run_dir, proposal, proposal.diff_hash)


def test_apply_patch_context_mismatch_raises_and_aborts_atomically(tmp_path: Path) -> None:
    run_dir = _make_sandbox(tmp_path)
    updated_cart = SAMPLE_CART_HTML.replace("         {{ basket_checked_attr }}\n", "")
    valid_cart_diff = _unified_diff("templates/cart.html", SAMPLE_CART_HTML, updated_cart)
    stale_checkout_diff = (
        "--- a/templates/checkout.html\n"
        "+++ b/templates/checkout.html\n"
        "@@ -1,3 +1,2 @@\n"
        ' <div class="checkout">\n'
        '-  <div id="non-existent-stale-line">$99.99</div>\n'
        '   <strong id="checkout-total">$154.49</strong>\n'
    )
    combined_diff = valid_cart_diff + stale_checkout_diff
    proposal = PatchProposal(
        proposal_id="prop-stale",
        run_id="run-unit-001",
        files_touched=["templates/cart.html", "templates/checkout.html"],
        unified_diff=combined_diff,
    )

    with pytest.raises(patcher.PatchApplyError, match="context mismatch"):
        patcher.apply_patch(run_dir, proposal, proposal.diff_hash)

    # Atomic staging check: templates/cart.html must NOT have been partially written
    assert (run_dir / "templates/cart.html").read_text(encoding="utf-8") == SAMPLE_CART_HTML


def test_parse_unified_diff_rejects_file_rename_and_truncated_hunk() -> None:
    rename_diff = (
        "--- a/templates/cart.html\n"
        "+++ b/templates/checkout.html\n"
        "@@ -1,1 +1,1 @@\n"
        "-a\n"
        "+b\n"
    )
    with pytest.raises(patcher.PatchApplyError, match="Renames are not allowed"):
        patcher.parse_unified_diff(rename_diff)

    truncated_diff = (
        "--- a/templates/cart.html\n"
        "+++ b/templates/cart.html\n"
        "@@ -1,3 +1,3 @@\n"
        " only-one-line\n"
    )
    with pytest.raises(patcher.PatchApplyError, match="Truncated hunk"):
        patcher.parse_unified_diff(truncated_diff)


def test_deterministic_proposal_generation_and_apply_roundtrip(tmp_path: Path) -> None:
    run_dir = _make_sandbox(tmp_path)
    fail_verdict = lambda pat: PatternVerdict(
        pattern=pat,
        detected=True,
        context_verdicts=[True, True, True],
        unanimous=True,
    )
    proof = ProofResult(
        run_id="run-unit-001",
        phase="initial",
        plan_id="plan-unit",
        plan_hash="a" * 64,
        target_url="http://127.0.0.1:8000",
        unanimous_3_of_3=True,
        any_dark_pattern_detected=True,
        verdicts={
            "basket_sneaking": fail_verdict("basket_sneaking"),
            "drip_pricing": fail_verdict("drip_pricing"),
            "false_urgency": fail_verdict("false_urgency"),
        },
    )

    proposal = patcher.generate_proposal(
        run_dir=run_dir,
        run_id="run-unit-001",
        proof=proof,
        drafter="deterministic",
        plan=None,
    )

    assert proposal.patch_source == "deterministic"
    assert set(proposal.files_touched) == set(patcher.PATCH_ALLOWLIST)
    applied = patcher.apply_patch(run_dir, proposal, proposal.diff_hash)
    assert applied == sorted(patcher.PATCH_ALLOWLIST)
    assert "basket_checked_attr" not in (run_dir / "templates/cart.html").read_text(encoding="utf-8")
    assert "drip-fee-row" not in (run_dir / "templates/checkout.html").read_text(encoding="utf-8")
