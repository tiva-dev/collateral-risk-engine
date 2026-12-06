"""Plain-language guide to the lending-policy choices (6 Dec 2026), shown in the console's policy
screen so a lender can see what each option does and what it meant on real prices before choosing.
The evidence figures come from the real-crash recovery comparison (run 47680602296) and the
methodology comparison (docs/research/LTV_METHODOLOGY_COMPARISON_20261206.md)."""

from __future__ import annotations

from typing import Any

GUIDE: dict[str, Any] = {
    "recovery_target": {
        "question": "When a borrower cannot top up and collateral must be sold, when should the selling stop?",
        "default": "notice",
        "options": [
            {"value": "notice", "label": "Sell until the loan is safe for a very bad week (recommended)",
             "meaning": "Stop selling once the remaining loan would survive a very bad week (one that happens about "
                        "once in 100 weeks) without another margin call.",
             "on_real_crashes": "Sold about 68% of the collateral. Afterwards about 1 loan in 14 (US) and none (NGX) "
                                "needed another sale within a month. Fewest losses.",
             "choose_if": "You want a recovery to be over in one go and to keep losses lowest."},
            {"value": "notice_1in10", "label": "Sell until the loan is safe for a bad week",
             "meaning": "Stop selling once the remaining loan would survive a bad week of the kind that happens about "
                        "once in 10 weeks.",
             "on_real_crashes": "Sold about 60% of the collateral. Afterwards about 1 loan in 6 (US) and 1 in 50 (NGX) "
                                "needed another sale within a month.",
             "choose_if": "You want borrowers to keep more of their collateral and accept more follow-up sales."},
            {"value": "escalation", "label": "Sell only until the loan is just below the warning level",
             "meaning": "Stop selling as soon as the loan is back just under the level where warnings stop.",
             "on_real_crashes": "Sold about 50% of the collateral. Afterwards about 1 loan in 3 (US) and 1 in 10 (NGX) "
                                "needed another sale within a month.",
             "choose_if": "Selling as little as possible each time matters more than avoiding repeat sales."},
        ],
    },
    "time_to_cash.first_month_call_share": {
        "question": "How many borrowers may get a margin call in their first month?",
        "default": 0.10,
        "meaning": "A lower share gives a lower starting LTV (more room before the first margin call); a higher share "
                   "gives a higher LTV and more early margin calls.",
        "on_real_prices": "At the default (about 1 in 10), 2.6% of NGX loans and 11% of US loans were called within "
                          "30 days in the backtest.",
    },
    "stress_test": {
        "question": "When should the full stress test (paid in credits) run?",
        "meaning": "loans_in_trouble: every day for loans with a warning or worse. rotation_sessions: every N trading "
                   "days for every loan (1 = daily). It can also be run for a loan on request.",
    },
}


def guide() -> dict[str, Any]:
    return GUIDE
