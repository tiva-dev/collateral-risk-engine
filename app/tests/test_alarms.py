"""What lasts is told once, what passes is not (app.onchain.alarms)."""
from __future__ import annotations

import pytest

from app.onchain import alarms


@pytest.fixture(autouse=True)
def _quiet() -> None:
    alarms._since.clear()


def _run(errors: list[str], start: int, minutes: int) -> list[str]:
    return [t for m in range(minutes + 1) for t in alarms.due(errors, start + 60.0 * m)]


def test_a_short_trouble_is_not_told_and_a_lasting_one_is_told_once() -> None:
    e = ["base-sepolia: price of ETH not pushed: URLError: timed out"]
    assert _run(e, 0, 14) == []
    assert _run(e, 15 * 60, 60) == [f"{e[0]} (for 15 minutes)"]
    assert len(_run(e, 76 * 60, 5 * 60)) == 1                         # six hours later, once more


def test_it_starts_anew_after_it_was_over() -> None:
    e = ["base: loan 3 held back: ETH: the price on chain is 4.1% from the live one"]
    assert _run(e, 0, 10) == [] and _run([], 11 * 60, 10) == [] and _run(e, 22 * 60, 10) == []


def test_other_figures_are_the_same_trouble_and_another_loan_is_not() -> None:
    say = [f"base: loan {n} held back: LTV may be {70 + m / 10}%" for m in range(1) for n in (3, 4)]
    out = []
    for m in range(16):
        out += alarms.due([f"base: loan {n} held back: LTV may be {70 + m / 10}%" for n in (3, 4)], 60.0 * m)
    assert len(out) == len(say) == 2


def test_two_assets_are_two_troubles() -> None:
    assert len(_run(["prices: ETH has had no new one for 1.0 hours", "prices: BTC has had no new one for 1.0 hours"], 0, 15)) == 2
