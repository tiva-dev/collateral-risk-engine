"""The keeper's pass over the networks: the same oracle address on two networks is two oracles, and a failed price
push does not stop a network's margin calls (both found on 24 Dec 2026)."""
from __future__ import annotations

from typing import Any

import pytest

from app.onchain import keeper


@pytest.fixture()
def pass_(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    d = {"test_network": True, "rpc": "u", "oracles": {"0xT": "0xO"}, "assets": {}}
    monkeypatch.setattr(keeper, "DEPLOYMENTS", {"a": {**d, "chain_id": 1}, "b": {**d, "chain_id": 2}, "a2": {**d, "chain_id": 1}})
    monkeypatch.setattr(keeper, "keeper_key", lambda: 1)
    seen: dict[str, list[str]] = {"pushed": [], "checked": []}

    def push(network: str, *_: Any) -> list[dict[str, Any]]:
        seen["pushed"].append(network)
        if seen.get("broke") == [network]:                # one network at a time shares the keys' numbers; chains run side by side
            raise RuntimeError("insufficient funds for gas")
        return []

    def check(network: str, *_: Any) -> list[dict[str, Any]]:
        seen["checked"].append(network)
        return []

    monkeypatch.setattr(keeper, "push_prices", push)
    monkeypatch.setattr(keeper, "push_stock_feeds", lambda *_: [])
    monkeypatch.setattr(keeper, "check_loans", check)
    monkeypatch.setattr(keeper, "allocate", lambda *_: [])
    monkeypatch.setattr(keeper, "allocate_defi", lambda *_: [])
    return seen


def test_prices_and_sales_can_run_apart(pass_: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch) -> None:
    for d in keeper.DEPLOYMENTS.values():
        d["price_updater"] = "0x1"
    monkeypatch.setenv("CRI_MARKETS_PRICE_KEY", hex(9))
    monkeypatch.setenv("CRI_MARKETS_ROLE", "sales")
    keeper.tick({})
    assert pass_["pushed"] == [] and len(pass_["checked"]) == 3
    monkeypatch.setenv("CRI_MARKETS_ROLE", "prices")
    monkeypatch.setattr(keeper, "keeper_key", lambda: None)               # that service can't even read it
    keeper.tick({})
    assert len(pass_["pushed"]) == 2 and len(pass_["checked"]) == 3


def test_the_same_oracle_address_on_two_networks_is_pushed_on_both(pass_: dict[str, list[str]]) -> None:
    keeper.tick({})
    assert sorted(pass_["pushed"]) == ["a", "b"]                # and once per network, though two records share it


def test_a_failed_push_is_reported_and_margin_calls_still_run(pass_: dict[str, list[str]]) -> None:
    pass_["broke"] = ["b"]
    out = keeper.tick({})
    assert sorted(pass_["checked"]) == ["a", "a2", "b"]
    assert len(out["errors"]) == 1 and "b: prices not pushed" in out["errors"][0] and "insufficient funds" in out["errors"][0]
