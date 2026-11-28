"""Genuine exchange sessions in prospective monitoring (Report 18 review, section 3)."""
from datetime import UTC, datetime

from app.platform.shadow import sessions_covered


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
