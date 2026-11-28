"""Genuine exchange sessions in prospective monitoring (Report 18 review, section 3)."""
from datetime import UTC, datetime

from app.platform.shadow import instrument_market, sessions_covered


def test_thanksgiving_week_2026_counts_genuine_sessions_only() -> None:
    # Hourly evaluations from Saturday 21 Nov to Saturday 28 Nov 2026 (UTC).
    stamps = [datetime(2026, 11, d, h, 15, tzinfo=UTC) for d in range(21, 29) for h in range(0, 24, 3)]
    us = sessions_covered(stamps, "XNYS")
    ngx = sessions_covered(stamps, "NGX")
    # Friday 20 Nov is covered: evaluated at 00:15 UTC on the 21st, after its close.
    assert us["dates"] == ["2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25", "2026-11-27"]  # 26th holiday
    assert ngx["dates"] == ["2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"]
    assert sessions_covered([], "XNYS")["sessions"] == 0


def test_session_without_a_post_close_evaluation_is_not_counted() -> None:
    # Only one evaluation, before the 24 Nov close: 23 Nov is covered (after its close), 24 Nov is not.
    stamps = [datetime(2026, 11, 24, 15, 0, tzinfo=UTC)]
    assert sessions_covered(stamps, "XNYS")["dates"] == ["2026-11-23"]


def test_early_close_and_weekend_first_evaluation() -> None:
    # Black Friday 2026 closes 13:00 New York (18:00 UTC): an evaluation at 19:00 UTC credits it.
    assert sessions_covered([datetime(2026, 11, 27, 19, 0, tzinfo=UTC)], "XNYS")["dates"] == ["2026-11-27"]
    # First evaluation on Sunday noon UTC belongs to Friday's session interval.
    assert sessions_covered([datetime(2026, 11, 22, 12, 0, tzinfo=UTC)], "XNYS")["dates"] == ["2026-11-20"]


def test_instrument_market_mapping() -> None:
    assert instrument_market("NGX:MTNN:NGN:LISTED_EQUITY:-") == "NGX"
    assert instrument_market("NASDAQ:AAPL:USD:LISTED_EQUITY:-") == "XNYS"
    assert instrument_market("CASH:USD:USD:CASH") is None
