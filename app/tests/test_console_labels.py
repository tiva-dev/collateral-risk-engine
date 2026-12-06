"""Directive §13 / RELEASE_READINESS D2: the Control Centre must not present an unconfirmed
financial figure as a confirmed one. Static guard on the console's assessment panel."""

from pathlib import Path

APP = (Path(__file__).resolve().parents[1] / "platform" / "console" / "app.js").read_text()


def test_assessment_panel_separates_verified_capacity_from_the_in_sample_estimate() -> None:
    assert "CRI capacity (independently verified)" in APP
    assert "cri_capacity_verified_amount" in APP
    assert "estimate, not confirmed on independent paths" in APP
    assert "Independent CRI amount" not in APP          # the former label claimed independence


def test_unconfirmed_decisions_and_assessment_outcomes_are_labelled() -> None:
    assert "not a lending recommendation" in APP
    assert "assessment_outcome" in APP


def test_time_to_cash_decisions_show_their_five_numbers() -> None:
    for label in ("Why this LTV (time-to-cash)", "Days to sell", "Bad-case fall before the cash arrives",
                  "Interest until the cash arrives", "Room before a first-month margin call", "Margin call at",
                  "Independent resampling"):
        assert label in APP, label


def test_monitoring_shows_the_advance_margin_call_notice() -> None:
    assert "Margin call possible within 5 trading days" in APP
    assert "margin_call_warning" in APP


def test_stress_test_add_on_is_shown_with_its_credits() -> None:
    assert "Latest stress test (add-on, credits)" in APP


def test_margin_call_outlook_is_shown_at_any_ltv() -> None:
    for label in ("Margin calls over the loan", "Chance of a margin call during the loan",
                  "Margin calls (current data)", "What if the LTV were different?", "Fall that triggers a margin call",
                  "recovery-choice"):
        assert label in APP, label
