"""The agents' audit of 25 December 2026: what the keeper did wrong with prices, and must not do again."""
from __future__ import annotations

from typing import Any

import pytest

from app.onchain import keeper as K
from app.onchain import rpc
from app.onchain.quotes import Quote

NOW = 1_900_000_000
STOCK, COIN, USD = "0x" + "51" * 20, "0x" + "c0" * 20, "0x" + "0d" * 20
ORACLES = {STOCK: "0x" + "a1" * 20, COIN: "0x" + "a2" * 20}


class Chain:
    """A market with two assets and as many loans as a test needs."""

    def __init__(self) -> None:
        self.price = {STOCK: (K.wanted_price(100.0), NOW - 60), COIN: (K.wanted_price(90_000.0, 8), NOW - 60)}
        self.held: dict[int, dict[str, int]] = {}
        self.debt = 60_000 * 10**6
        self.ltv = 7_600
        self.deadline = 0
        self.broken: set[int] = set()
        self.sent: list[tuple[str, bytes]] = []
        self.refuse: set[str] = set()

    def call(self, url: str, to: str, data: bytes) -> bytes:
        def words(*x: int) -> bytes:
            return b"".join(v.to_bytes(32, "big") for v in x)
        sel, sig = data[:4], rpc.selector
        for a, o in ORACLES.items():
            if to == o:
                return words(0, 2**256 - 1) if sel == sig("bounds()") else words(*self.price[a])
        if sel == sig("loanCount()"):
            return words(len(self.held))
        if sel == sig("assetConfig(address,address)"):
            return words(1, 3600, 500, 1, 0, K.wanted_price(80_000.0, 8))
        if sel == sig("callLtvBps(uint256)"):
            return words(self.ltv)
        if sel == sig("levelsNow(uint256)"):
            return words(6500, 7500, 5500)
        raise AssertionError((to, sel.hex()))

    def loan(self, url: str, market: str, i: int) -> dict[str, Any]:
        if i in self.broken:
            raise OSError("HTTP Error 429")
        return {"open": True, "debt": self.debt, "call_deadline": self.deadline, "maturity": NOW + 10**6}

    def send(self, url: str, cid: int, key: int, to: str, data: bytes) -> str:
        if any(a[2:].lower() in data.hex() for a in self.refuse):
            raise RuntimeError("execution reverted")
        self.sent.append((to, data))
        return "0xtx"


@pytest.fixture()
def chain(monkeypatch: pytest.MonkeyPatch) -> Chain:
    c = Chain()
    monkeypatch.setitem(K.DEPLOYMENTS, "t", {
        "rpc": "https://x", "chain_id": 9, "market": "0x" + "77" * 20, "price_updater": "0x1", "price_times": True, "test_network": True,
        "oracles": ORACLES, "loan_tokens": {USD: {"decimals": 6, "currency": "USD"}},
        "assets": {STOCK: {"symbol": "ACME", "market": "US"}, COIN: {"symbol": "BTC", "market": "CRYPTO"}},
        "sale": {"quote": {"adapter": "0x" + "ad" * 20, "test_maker": True}}})
    monkeypatch.setattr(K.rpc, "call", c.call)
    monkeypatch.setattr(K.rpc, "loan_state", c.loan)
    monkeypatch.setattr(K.rpc, "send", c.send)
    monkeypatch.setattr(K.rpc, "collateral", lambda url, m, i: (list(c.held[i]), list(c.held[i].values())))
    monkeypatch.setattr(K, "decimals", lambda d, t: {USD: 6, COIN: 8}.get(t, 18))
    monkeypatch.setattr(K, "_ensure_maker_allowance", lambda *a: None)
    monkeypatch.setattr(K.time, "sleep", lambda s: None)
    monkeypatch.setattr(K.Q, "second_source", lambda m, s, now=None: None)
    monkeypatch.setattr(K, "_done", {})
    return c


def live(stock: float = 100.0, coin: float = 90_000.0, at: float = NOW) -> dict[str, Quote]:
    return {"ACME": Quote(stock, at), "CRYPTO:BTC": Quote(coin, at)}


def test_an_old_quote_is_never_pushed_as_new(chain: Chain) -> None:
    quote = Quote(100.0, NOW - 60)
    assert K.push_prices("t", {"ACME": quote}, 1, now=NOW + 10 * 86400, fetch=lambda s, now: None) == []    # the chain has it already
    out = K.push_prices("t", {"ACME": Quote(101.0, NOW)}, 1, now=NOW + 86400, fetch=lambda s, now: None)
    assert out[0]["tx"] and int.from_bytes(chain.sent[0][1][-32:], "big") == NOW                            # stamped with its own time
    K.DEPLOYMENTS["t"]["price_times"] = False                                                               # an oracle without times
    assert K.push_prices("t", {"ACME": Quote(102.0, NOW)}, 1, now=NOW + 86400, fetch=lambda s, now: None) == []


def test_a_split_or_a_wrong_number_of_decimals_is_not_pushed(chain: Chain) -> None:
    out = K.push_prices("t", {"ACME": Quote(10.0, NOW)}, 1, now=NOW, fetch=lambda s, now: None)
    assert "a split or a mistake" in out[0]["error"] and not chain.sent


def test_a_token_is_priced_with_its_multiplier_and_only_in_dollars(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    d = K.DEPLOYMENTS["t"]
    monkeypatch.setattr(K.rpc, "call", lambda url, to, data: (10 * 10**18).to_bytes(32, "big"))
    assert K.token_dollars(d, STOCK, {"symbol": "ACME", "multiplier": "uiMultiplier"}, 10.0) == 100.0
    with pytest.raises(ValueError, match="wrap a rebasing one"):
        K.token_dollars(d, STOCK, {"symbol": "ACME", "multiplier": "rebasing"}, 10.0)
    with pytest.raises(ValueError, match="say how"):
        K.token_dollars({**d, "test_network": False}, STOCK, {"symbol": "ACME"}, 10.0)
    with pytest.raises(ValueError, match="NGN"):
        K._to_push({**d, "loan_tokens": {USD: {"currency": "NGN"}}}, STOCK, {"symbol": "ACME"}, Quote(1.0, NOW), 1, 1, NOW, USD)


def test_where_money_is_real_a_second_source_must_agree(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    d = {**K.DEPLOYMENTS["t"], "test_network": False}
    args = (STOCK, {"symbol": "ACME", "multiplier": "none"}, Quote(102.0, NOW), K.wanted_price(100.0), NOW - 60, NOW, USD)
    with pytest.raises(ValueError, match="no second source"):
        K._to_push(d, *args)
    monkeypatch.setattr(K.Q, "second_source", lambda m, s, now=None: 101.0)
    assert K._to_push(d, *args)[0] == K.wanted_price(102.0)


def test_a_failed_read_is_reported_and_hides_no_other_loan(chain: Chain) -> None:
    chain.held = {i: {STOCK: 10**18} for i in range(5)}
    chain.broken = {1}
    chain.ltv = 5000
    rows = K.check_loans("t", 1, live(), NOW)
    assert [r["loan_id"] for r in rows] == [0, 1, 2, 3, 4] and "429" in rows[1]["error"]


def test_the_keeper_does_not_act_on_a_price_far_from_the_live_one(chain: Chain) -> None:
    chain.held = {0: {STOCK: 1000 * 10**18}}
    chain.price[STOCK] = (K.wanted_price(76.0), NOW - 60)                       # pushed down by a stolen price key
    row = K.check_loans("t", 1, live(), NOW)[0]
    assert "24.0% from the live one" in row["margin_call_held_back"][0] and row["sale"]["sale"] == "held back"
    assert not chain.sent
    row = K.check_loans("t", 1, live(at=NOW - 3600), NOW)[0]                    # nothing live to compare with
    assert "no live price" in row["margin_call_held_back"][0] and not chain.sent
    row = K.check_loans("t", 1, live(76.0), NOW)[0]                             # the price is right after all
    assert row["margin_call_tx"] and row["sale"]["liquidate_tx"]


def test_a_sale_is_sized_by_the_contracts_own_valuation(chain: Chain) -> None:
    chain.held = {0: {STOCK: 400 * 10**18, COIN: 2 * 10**7}}
    chain.price[COIN] = (0, 0)                                                  # its feed gives nothing: the last price, half as much again
    chain.debt = 45_000 * 10**6
    value, _ = K.holdings(K.DEPLOYMENTS["t"], 0, USD, NOW)
    assert value == 40_000 * 10**6 + 24_000 * 10**6
    row = K.check_loans("t", 1, live(), NOW)[0]
    most = K.sale_size(chain.debt, value, 5500, False)
    assert row["sale"]["asset"] == STOCK and most * 99 // 100 < row["sale"]["value"] <= most


def test_when_the_largest_holding_cannot_be_sold_the_next_is(chain: Chain) -> None:
    chain.held = {0: {STOCK: 400 * 10**18, COIN: 3 * 10**7}}
    chain.refuse = {STOCK}
    row = K.check_loans("t", 1, live(), NOW)[0]
    assert row["sale"]["asset"] == COIN and row["sale"]["tried"][0]["sale"] == "every route refused"


def test_a_lapsed_margin_call_is_made_again(chain: Chain) -> None:
    chain.held = {0: {STOCK: 1000 * 10**18}}
    chain.ltv, chain.deadline = 7000, NOW - 10
    assert "sale" in K.check_loans("t", 1, live(), NOW)[0]                      # unanswered: sold
    chain.deadline = NOW - K.CALL_LIFE - 10
    row = K.check_loans("t", 1, live(), NOW)[0]
    assert row["margin_call_tx"] and "sale" not in row


def test_the_rpc_does_not_decide_what_we_pay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rpc, "request", lambda url, m, p: hex(5_000 * 10**9))
    with pytest.raises(RuntimeError, match="over the ceiling"):
        rpc.gas_price("https://x", 8453)
    with pytest.raises(RuntimeError, match="over the limit"):
        rpc.gas_limit(20_000_000)


def test_a_transaction_nobody_mines_is_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"t": 0.0}
    used: list[int] = []
    answers = {"eth_estimateGas": hex(21_000), "eth_gasPrice": hex(10**9), "eth_sendRawTransaction": "0xh"}
    monkeypatch.setattr(rpc, "request", lambda url, m, p: hex(5 if p[1] == "latest" else 7) if m == "eth_getTransactionCount" else answers[m])
    monkeypatch.setattr(rpc.time, "time", lambda: clock["t"])
    monkeypatch.setattr(rpc, "_waiting", {})
    sign = rpc.evm.sign_legacy_tx
    monkeypatch.setattr(rpc.evm, "sign_legacy_tx", lambda key, **k: used.append(k["nonce"]) or sign(key, **k))
    for t in (0.0, 300.0, 700.0):
        clock["t"] = t
        rpc.send("https://x", 1, 1, "0x" + "11" * 20, b"")
    assert used == [7, 7, 5]


def test_a_wide_quote_is_not_a_price() -> None:
    from app.platform.watcher import alpaca_prices
    out = alpaca_prices([{"T": "q", "S": "ACME", "bp": 1.0, "ap": 900.0}, {"T": "q", "S": "ACME", "bp": 99.9, "ap": 100.1}, {"T": "t", "S": "ACME", "p": 101}])
    assert [round(p, 2) for _, p, _, _ in out] == [100.0, 101.0]


def test_the_on_chain_markets_stocks_are_streamed_first(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.platform.watcher import Watcher
    w = Watcher.__new__(Watcher)
    w.watch = type("W", (), {"symbols": lambda self: {"US": {"AAA", "BBB", "ZZZ"}}})()
    monkeypatch.setattr(Watcher, "_markets_symbols", staticmethod(lambda: {"ZZZ", "YYY"}))
    assert w._us_stream(3) == (["YYY", "ZZZ", "AAA"], ["BBB"])


def test_a_solana_split_counts_from_the_moment_it_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    import struct

    from app.onchain import solana as SOL
    mint = bytes(165) + b"\x01" + struct.pack("<HH", 25, 56) + bytes(32) + struct.pack("<dqd", 1.0, 1_000, 10.0)
    reads: list[str] = []
    monkeypatch.setattr(SOL, "account_data", lambda url, m: reads.append(m) or mint)
    monkeypatch.setattr(SOL, "_mints", {})
    assert [SOL.multiplier("u", "m", t) for t in (900.0, 999.0, 1_001.0)] == [1.0, 1.0, 10.0]
    assert reads == ["m"]
