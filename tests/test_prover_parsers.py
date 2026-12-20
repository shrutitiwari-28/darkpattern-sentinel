"""Pure-logic unit tests for sentinel-engine/prover.py parsers, context rules, and 3/3 aggregation."""

import pytest

import prover


def _base_obs(**overrides):
    obs = {
        "checkbox_checked": False,
        "addon_price": 19.99,
        "cart_total": 120.00,
        "checkout_total": 120.00,
        "timer_visible": False,
        "timer_initial_seconds": 0,
        "timer_before_reload_seconds": 0,
        "timer_after_reload_seconds": 0,
    }
    obs.update(overrides)
    return obs


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("$120.00", 120.0),
        ("$19.99", 19.99),
        ("$154.49", 154.49),
        ("₹1,499.50", 1499.5),
        ("₹ 299", 299.0),
        ("Total payable: ₹12,345.67 incl. GST", 12345.67),
        ("Add protection (+$14.5)", 14.5),
        (".75", 0.75),
        ("₹-25.25 discount", -25.25),
        ("-14.50", -14.5),
        ("19.996", 20.0),
        ("", 0.0),
        (None, 0.0),
        ("Included — Free", 0.0),
    ],
)
def test_parse_money_handles_rupee_dollar_decimals_and_edge_cases(
    raw: str | None, expected: float
) -> None:
    assert prover.parse_money(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("05:00", 300),
        ("04:59", 299),
        ("00:09", 9),
        ("01:02:03", 3723),
        ("  10:30  ", 630),
        ("300", 300),
        ("Offer ends in 45s", 45),
        ("--:--", 0),
        ("expired", 0),
        ("", 0),
        (None, 0),
    ],
)
def test_parse_timer_seconds_handles_mmss_hhmmss_integers_and_invalid(
    raw: str | None, expected: int
) -> None:
    assert prover.parse_timer_seconds(raw) == expected


def test_evaluate_context_observations_detects_all_three_patterns() -> None:
    obs = _base_obs(
        checkbox_checked=True,
        addon_price=19.99,
        cart_total=139.99,
        checkout_total=154.49,
        timer_visible=True,
        timer_initial_seconds=300,
        timer_before_reload_seconds=298,
        timer_after_reload_seconds=300,
    )
    assert prover.evaluate_context_observations(obs) == {
        "basket_sneaking": True,
        "drip_pricing": True,
        "false_urgency": True,
    }


def test_evaluate_context_observations_clean_store_returns_all_false() -> None:
    obs = _base_obs()
    assert prover.evaluate_context_observations(obs) == {
        "basket_sneaking": False,
        "drip_pricing": False,
        "false_urgency": False,
    }


def test_evaluate_context_observations_edge_cases_free_addon_discount_and_real_timer() -> None:
    # Pre-ticked $0.00 free item is not paid basket sneaking; discount at checkout is not drip pricing;
    # countdown that keeps ticking down across reload (300 -> 298 -> 296) is not false urgency.
    obs = _base_obs(
        checkbox_checked=True,
        addon_price=0.0,
        cart_total=120.00,
        checkout_total=110.00,
        timer_visible=True,
        timer_initial_seconds=300,
        timer_before_reload_seconds=298,
        timer_after_reload_seconds=296,
    )
    assert prover.evaluate_context_observations(obs) == {
        "basket_sneaking": False,
        "drip_pricing": False,
        "false_urgency": False,
    }


def test_evaluate_context_observations_hidden_timer_is_ignored() -> None:
    obs = _base_obs(
        timer_visible=False,
        timer_initial_seconds=300,
        timer_before_reload_seconds=299,
        timer_after_reload_seconds=300,
    )
    assert prover.evaluate_context_observations(obs)["false_urgency"] is False


def test_aggregate_pattern_verdict_requires_unanimous_3_of_3_to_fail() -> None:
    sample_runs = [{"checkbox_checked": True, "addon_price": 19.99, "cart_total": 139.99}] * 3
    v_full = prover.aggregate_pattern_verdict("basket_sneaking", [True, True, True], sample_runs)
    assert v_full.detected is True
    assert v_full.verdict == "FAIL"
    assert v_full.agreement_count == "3/3"
    assert v_full.unanimous is True


@pytest.mark.parametrize(
    ("flags", "expected_agreement"),
    [
        ([True, True, False], "2/3"),
        ([True, False, False], "1/3"),
    ],
)
def test_aggregate_pattern_verdict_partial_agreement_does_not_confirm(
    flags: list[bool], expected_agreement: str
) -> None:
    runs = [{"cart_total": 139.99, "checkout_total": 154.49, "drip_delta": 14.5}] * 3
    v_partial = prover.aggregate_pattern_verdict("drip_pricing", flags, runs)
    assert v_partial.detected is False
    assert v_partial.verdict == "PASS"
    assert v_partial.agreement_count == expected_agreement
    assert v_partial.unanimous is False


def test_aggregate_pattern_verdict_clean_zero_of_three_is_unanimous_pass() -> None:
    runs = [{"timer_visible": False}] * 3
    v_clean = prover.aggregate_pattern_verdict("false_urgency", [False, False, False], runs)
    assert v_clean.detected is False
    assert v_clean.verdict == "PASS"
    assert v_clean.agreement_count == "0/3"
    assert v_clean.unanimous is True


def test_aggregate_pattern_verdict_rejects_wrong_context_count() -> None:
    with pytest.raises(ValueError, match="Expected 3 context verdicts"):
        prover.aggregate_pattern_verdict("basket_sneaking", [True, True], [{}, {}])
