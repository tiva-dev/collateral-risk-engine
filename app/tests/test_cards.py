"""Tiva card wallets: which assets pay for an authorisation, in what order, and how."""
import pytest

from app.onchain import cards as C


def H(net, sym, kind, value, **k):
    return C.Holding(net, sym, kind, value, **k)


def go(amount, hs, fl=10_000, left=10_000, **k):
    return C.plan(amount, hs, fl, left, **k)


def syms(p):
    return [(u["network"], u["symbol"]) for u in p.uses]


ETH = H("base", "ETH", "crypto", 3000)
USDC = H("base", "USDC", "usdc", 100)


def test_usdc_on_the_card_network_pays_alone():
    p = go(60, [ETH, USDC])
    assert (p.approved, p.method, syms(p)) == (True, "pay", [("base", "USDC")])
    assert p.uses[0]["sell_value"] == 0


def test_eth_covers_only_what_usdc_does_not():
    p = go(160, [ETH, USDC])
    assert p.method == "pay" and syms(p) == [("base", "USDC"), ("base", "ETH")]
    assert p.uses[1]["covers"] == 60 and 60 < p.uses[1]["sell_value"] < 61


def test_order_usdc_stablecoins_crypto_stocks():
    hs = [H("base", "NVDA", "stock", 900), H("arbitrum", "BTC", "crypto", 900), ETH, H("tron-evm", "USDT", "stablecoin", 50),
          H("base", "USDT", "stablecoin", 50), H("arbitrum", "USDC", "usdc", 50), USDC]
    assert [(h.network, h.symbol) for h in C.order(hs)] == [
        ("base", "USDC"), ("arbitrum", "USDC"), ("base", "USDT"), ("tron-evm", "USDT"), ("base", "ETH"),
        ("arbitrum", "BTC"), ("base", "NVDA")]


def test_an_asset_on_another_network_is_paid_by_the_float_in_one_transfer():
    p = go(80, [H("arbitrum", "ETH", "crypto", 500)])
    assert p.method == "advance" and p.uses[0]["covers"] == 80
    p = go(180, [USDC, H("arbitrum", "USDC", "usdc", 500), ETH])
    assert p.method == "advance" and syms(p) == [("base", "USDC"), ("arbitrum", "USDC")]


def test_without_float_the_card_network_still_pays_if_it_can():
    hs = [H("arbitrum", "USDC", "usdc", 500), ETH]
    assert go(80, hs).method == "advance"
    p = go(80, hs, fl=10)
    assert p.method == "pay" and syms(p) == [("base", "ETH")]
    assert go(80, hs[:1], fl=10).reason == "float_exhausted"


def test_one_asset_rather_than_two_of_the_same_kind():
    p = go(100, [H("base", "AERO", "crypto", 60, cost_bps=5), H("base", "ETH", "crypto", 3000, cost_bps=8)])
    assert syms(p) == [("base", "ETH")]


def test_the_customer_can_choose_and_exclude():
    btc = H("base", "BTC", "crypto", 1000, cost_bps=20)
    assert syms(go(50, [ETH, btc])) == [("base", "ETH")]
    assert syms(go(50, [ETH, btc], prefer=["BTC"])) == [("base", "BTC")]
    assert go(50, [ETH], never=["ETH"]).reason == "insufficient_funds"


def test_a_closed_market_a_reserved_balance_and_the_limit_decline():
    assert go(50, [H("base", "NVDA", "stock", 900, ready=False)]).reason == "insufficient_funds"
    assert go(50, [H("base", "USDC", "usdc", 100, reserved=60)]).reason == "insufficient_funds"
    assert go(50, [USDC], left=49).reason == "over_daily_limit"
    with pytest.raises(C.CardError):
        go(0, [USDC])


def test_volatile_balances_are_not_counted_in_full():
    assert not go(1000, [H("base", "ETH", "crypto", 1000)]).approved
    assert C.usable(H("base", "ETH", "crypto", 1000)) > C.usable(H("arbitrum", "ETH", "crypto", 1000))


def test_calldata_checks_the_authorisation_id():
    with pytest.raises(C.CardError):
        C.spend_calldata(b"x", 1, [])
    with pytest.raises(C.CardError):
        C.advance_calldata(b"x", "0x" + "11" * 20, 1)
