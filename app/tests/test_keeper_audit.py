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
        self.dead: set[str] = set()
        self.stopped = False
        self.pending_call = 0

    def call(self, url: str, to: str, data: bytes) -> bytes:
        def words(*x: int) -> bytes:
            return b"".join(v.to_bytes(32, "big") for v in x)
        sel, sig = data[:4], rpc.selector
        for a, o in ORACLES.items():
            if to.lower() == o.lower():
                if a in self.dead:
                    raise rpc.Reverted("execution reverted")
                return words(0, 2**256 - 1) if sel == sig("bounds()") else words(*self.price[a])
        if sel == sig("loanCount()"):
            return words(len(self.held))
        if sel == sig("assetConfig(address,address)"):
            asset = "0x" + data[16:36].hex()
            last = K.wanted_price(80_000.0, 8) if asset == COIN else K.wanted_price(100.0)
            return words(int(ORACLES[next(a for a in ORACLES if a.lower() == asset)], 16), 3600, 500, 1, 0, last)
        if sel == sig("callLtvBps(uint256)"):
            return words(self.ltv)
        if sel == sig("ltvBps(uint256)"):
            if self.stopped:
                raise rpc.Reverted("OldPrice")
            return words(self.ltv)
        if sel == sig("levelsNow(uint256)"):
            return words(6500, 7500, 5500)
        raise AssertionError((to, sel.hex()))

    def loan(self, url: str, market: str, i: int) -> dict[str, Any]:
        if i in self.broken:
            raise OSError("HTTP Error 429")
        return {"open": True, "debt": self.debt, "call_deadline": self.deadline, "maturity": NOW + 10**6,
                "pending_call": self.pending_call}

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
    monkeypatch.setattr(K.Q, "last_trade", lambda s, now: None)
    monkeypatch.setattr(K.Q, "_known", {})
    monkeypatch.setattr(K.Q, "_closes", {})
    monkeypatch.setattr(K.Q, "closes", None)
    monkeypatch.setattr(K, "_done", {})
    monkeypatch.setattr(K, "_compared", {})
    monkeypatch.setattr(K, "_wanted_now", set())
    monkeypatch.setattr(K, "block_time", lambda d: int(NOW) - 7)
    return c


def live(stock: float = 100.0, coin: float = 90_000.0, at: float = NOW) -> dict[str, Quote]:
    return {"ACME": Quote(stock, at), "CRYPTO:BTC": Quote(coin, at)}


def test_an_old_quote_is_never_pushed_as_new(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    quote = Quote(100.0, NOW - 60)
    assert K.push_prices("t", {"ACME": quote}, 1, now=NOW + 10 * 86400, fetch=lambda s, now: None) == []    # the chain has it already
    monkeypatch.setattr(K, "block_time", lambda d: int(NOW) + 86400)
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
    K.Q._known.clear()
    row = K.check_loans("t", 1, live(at=NOW - 3600), NOW)[0]                    # nothing live to compare with
    assert "no live price" in row["margin_call_held_back"][0] and not chain.sent
    row = K.check_loans("t", 1, live(76.0), NOW)[0]                             # the price is right after all
    assert row["margin_call_tx"] and row["sale"]["liquidate_tx"]


def test_a_price_moved_and_then_paused_does_not_start_a_sale(chain: Chain) -> None:
    """The stolen price key walks bitcoin down and pauses its feed: the contract counts 150% of the wrong price."""
    chain.held = {0: {STOCK: 900 * 10**18, COIN: 10**8}}
    chain.debt, chain.ltv = 108_000 * 10**6, 9_887
    chain.price[COIN] = (K.wanted_price(12_800.0, 8), NOW - 10**5)              # stopped long ago
    row = K.check_loans("t", 1, live(), NOW)[0]
    assert "LTV may be 60.0%" in row["margin_call_held_back"][-1] and row["sale"]["sale"] == "held back"
    chain.deadline = NOW - 10
    assert K.check_loans("t", 1, live(), NOW)[0]["sale"]["sale"] == "held back" and not chain.sent


def test_a_crumb_of_a_stock_does_not_stop_the_keeper_when_its_market_is_closed(chain: Chain) -> None:
    chain.held = {0: {STOCK: 1, COIN: 10**8}}
    chain.debt, chain.ltv = 80_000 * 10**6, 8_889
    friday = {**live(), "ACME": Quote(100.0, NOW - 2 * 86_400)}
    for prices in (friday, {"CRYPTO:BTC": Quote(90_000.0, NOW)}):               # closed, or nobody quotes it at all
        chain.sent = []
        row = K.check_loans("t", 1, prices, NOW)[0]
        assert row["margin_call_tx"] and row["sale"]["asset"] == COIN and row["sale"]["liquidate_tx"]
    chain.held = {0: {STOCK: 400 * 10**18, COIN: 5 * 10**7}}                    # a stock that matters counts at 110%
    chain.debt = 66_000 * 10**6                                                 # 66 of 44 + 45
    row = K.check_loans("t", 1, friday, NOW)[0]
    assert "74.2%" in row["sale"]["why"][-1]
    chain.debt = 67_000 * 10**6
    row = K.check_loans("t", 1, friday, NOW)[0]
    assert row["sale"]["asset"] == COIN                                         # never the one without a live price


def test_a_call_is_cleared_only_when_the_contract_would_clear_it(chain: Chain) -> None:
    chain.held = {0: {STOCK: 1000 * 10**18}}
    chain.ltv, chain.deadline, chain.stopped = 6_000, NOW + 100, True
    assert "call_cleared_tx" not in K.check_loans("t", 1, live(), NOW)[0]       # an old price: refresh would do nothing
    chain.stopped, chain.pending_call = False, 5_900
    assert "call_cleared_tx" not in K.check_loans("t", 1, live(), NOW)[0]       # a tighter level is waiting
    chain.pending_call = 6_100
    assert K.check_loans("t", 1, live(), NOW)[0]["call_cleared_tx"]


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
    chain.ltv, chain.debt, chain.deadline = 7000, 70_000 * 10**6, NOW - 10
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
    monkeypatch.setattr(rpc, "_sent", {})
    sign = rpc.evm.sign_legacy_tx
    monkeypatch.setattr(rpc.evm, "sign_legacy_tx", lambda key, **k: used.append(k["nonce"]) or sign(key, **k))
    for t in (0.0, 300.0, 700.0):
        clock["t"] = t
        rpc.send("https://x", 1, 1, "0x" + "11" * 20, b"")
    assert used == [7, 7, 5]


def test_a_lagging_node_does_not_give_a_number_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ethereum Sepolia, 25 and 26 Dec 2026: two prices in one pass, one of them "replacement transaction underpriced"."""
    clock, refuse = {"t": 0.0}, {"on": False}
    used: list[int] = []

    def request(url: str, m: str, p: list[Any]) -> str:
        if m == "eth_sendRawTransaction" and refuse["on"]:
            raise RuntimeError("the node refused it")
        return {"eth_estimateGas": hex(21_000), "eth_gasPrice": hex(10**9), "eth_sendRawTransaction": "0xh", "eth_getTransactionCount": hex(5)}[m]
    monkeypatch.setattr(rpc, "request", request)
    monkeypatch.setattr(rpc.time, "time", lambda: clock["t"])
    monkeypatch.setattr(rpc, "_waiting", {})
    monkeypatch.setattr(rpc, "_sent", {})
    sign = rpc.evm.sign_legacy_tx
    monkeypatch.setattr(rpc.evm, "sign_legacy_tx", lambda key, **k: used.append(k["nonce"]) or sign(key, **k))

    def send() -> None:
        rpc.send("https://x", 1, 1, "0x" + "11" * 20, b"")
    send()
    send()                                                           # the node still says 5
    refuse["on"] = True
    with pytest.raises(RuntimeError):
        send()
    refuse["on"] = False
    send()                                                           # a number that was never used is used
    clock["t"] = rpc.LAG + 1.0
    send()                                                           # a minute on, the node is right: ours were dropped
    assert used == [5, 6, 7, 7, 5]


def test_a_wide_quote_is_not_a_price() -> None:
    from app.platform.watcher import alpaca_prices
    out = alpaca_prices([{"T": "q", "S": "ACME", "bp": 1.0, "ap": 900.0}, {"T": "q", "S": "ACME", "bp": 99.9, "ap": 100.1}, {"T": "t", "S": "ACME", "p": 101}])
    assert [round(p, 2) for _, p, *_ in out] == [100.0, 101.0]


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


def test_a_networks_record_carries_everything_the_keeper_reads(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    import json
    from pathlib import Path

    from app.onchain import deployments as D
    rec = json.loads((Path(D.__file__).parent / "networks/base-sepolia.json").read_text())
    rec.update(key="t9", price_times=True)
    rec["assets"][0].update(independent=True, multiplier="uiMultiplier")
    (tmp_path / "networks").mkdir()
    (tmp_path / "networks/t9.json").write_text(json.dumps(rec))
    monkeypatch.setattr(D, "__file__", str(tmp_path / "deployments.py"))
    monkeypatch.setattr(D, "DEPLOYMENTS", dict(D.DEPLOYMENTS))
    monkeypatch.setattr(D, "NETWORK_LABELS", dict(D.NETWORK_LABELS))
    D._load_network_records()
    d = D.DEPLOYMENTS["t9"]
    first = d["assets"][rec["assets"][0]["token"]]
    assert d["price_times"] is True and first["independent"] and first["multiplier"] == "uiMultiplier"
    recorder = (Path(__file__).parents[2] / "infra/markets/record_network.py").read_text()
    assert '"price_times": True' in recorder


def test_an_empty_answer_neither_hides_a_loan_nor_hangs_the_keeper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rpc, "call", lambda *a: b"")
    monkeypatch.setattr(K.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="0 bytes"):
        rpc.loan_state("https://x", "0x" + "77" * 20, 0)
    with pytest.raises(RuntimeError, match="0 bytes"):
        K.loan_count({"rpc": "https://x", "market": "0x" + "77" * 20})


def test_a_node_failing_is_not_the_contract_refusing(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    for text in ("execution reverted", "execution reverted: panic: array out-of-bounds access (0x32)", "VM execution error.",
                 "VM Exception while processing transaction: revert", "Reverted 0x4e487b71"):
        assert rpc.REFUSED.search(text), text
    assert not rpc.REFUSED.search("Internal error: handler panicked") and not rpc.REFUSED.search("state reverting to snapshot")
    chain.held = {i: {STOCK: 10**18} for i in range(5)}
    chain.ltv = 5000
    good = chain.loan

    def one_refused(url: str, market: str, i: int) -> dict[str, Any]:
        if i == 1:
            raise rpc.Reverted("odd")
        return good(url, market, i)
    monkeypatch.setattr(K.rpc, "loan_state", one_refused)
    rows = K.check_loans("t", 1, live(), NOW)
    assert [r["loan_id"] for r in rows] == [0, 1, 2, 3, 4] and "odd" in rows[1]["error"]


def test_a_closed_loan_is_looked_at_again_in_case_the_network_took_the_block_back(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    chain.held = {0: {STOCK: 1000 * 10**18}}
    is_open = {"v": False}
    good = chain.loan
    monkeypatch.setattr(K.rpc, "loan_state", lambda u, m, i: {**good(u, m, i), "open": is_open["v"]})
    assert K.check_loans("t", 1, live(), NOW) == []
    is_open["v"] = True
    assert K.check_loans("t", 1, live(), NOW + 60) == []
    assert K.check_loans("t", 1, live(at=NOW + K.LOOK_AGAIN), NOW + K.LOOK_AGAIN)[0]["loan_id"] == 0


def test_the_last_trade_before_a_weekend_is_pushed_once(chain: Chain) -> None:
    chain.price[STOCK] = (K.wanted_price(100.0), int(NOW))
    later = NOW + K.PUSH_AGE + 60
    rows = K.push_prices("t", {"ACME": Quote(100.0, int(NOW) + 0.73)}, 1, later)
    assert not [r for r in rows if r.get("symbol") == "ACME"]


def test_the_market_says_which_oracle_it_uses(chain: Chain) -> None:
    """An asset our records miss, or whose feed the owner changed, is valued as the contract does and never skipped."""
    chain.held = {0: {STOCK: 400 * 10**18, COIN: 3 * 10**7}}
    d = {**K.DEPLOYMENTS["t"], "oracles": {}}
    value, held = K.holdings(d, 0, USD, NOW)
    assert value == 67_000 * 10**6 and len(held) == 2
    worth, doubt = K.judge({**d, "assets": {}}, held, live(), NOW, USD)
    assert worth == value * K.UNKNOWN and "not in Lombard's records" in doubt[STOCK]


def test_a_replacement_is_not_itself_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.onchain import evm
    used: list[tuple[int, int]] = []
    clock = [1_000.0]
    monkeypatch.setattr(rpc, "_waiting", {})
    monkeypatch.setattr(rpc, "_sent", {})
    monkeypatch.setattr(rpc.time, "time", lambda: clock[0])
    monkeypatch.setattr(evm, "sign_legacy_tx", lambda key, **k: used.append((k["nonce"], k["gas_price"])) or b"")

    def request(url: str, method: str, params: list[Any], timeout: float = 20.0) -> str:
        if method == "eth_getTransactionCount":
            return hex(7 if params[1] == "pending" else 5)
        return hex(240 * 10**9) if method == "eth_gasPrice" else "0x5208"
    monkeypatch.setattr(rpc, "request", request)
    for t in (0, rpc.STUCK_AFTER + 1, 1, rpc.STUCK_AFTER + 1):
        clock[0] += t
        rpc.send("https://x", 1, 1, "0x" + "11" * 20, b"")
    assert [n for n, _ in used] == [7, 5, 7, 5]
    assert max(p for _, p in used) <= 300 * 10**9


def test_a_quote_newer_than_the_last_block_is_pushed_at_the_blocks_time(chain: Chain) -> None:
    rows = K.push_prices("t", {"ACME": Quote(110.0, NOW)}, 1, NOW)
    assert rows[0]["tx"] and int.from_bytes(chain.sent[0][1][-32:], "big") == int(NOW) - 7


def test_a_dear_network_does_not_give_a_thief_more_room(chain: Chain) -> None:
    K.DEPLOYMENTS["t"]["push_move"] = 0.1
    chain.held = {0: {STOCK: 1000 * 10**18}}
    chain.debt = 80_000 * 10**6                                                 # past the level by the live price too
    chain.price[STOCK] = (K.wanted_price(94.0), NOW - 60)
    row = K.check_loans("t", 1, live(), NOW)[0]
    assert row["margin_call_tx"] and "6.0% from the live one" in row["sale"]["why"][0]      # called, but not sold at that price
    assert [r["symbol"] for r in K.push_prices("t", live(), 1, NOW)] == ["ACME"]            # and the right price goes now, not at 10%
    chain.price[STOCK] = (K.wanted_price(100.0), NOW - 60)
    K.check_loans("t", 1, live(), NOW)
    assert K.push_prices("t", live(96.0), 1, NOW) == []


def test_a_price_dated_after_every_real_quote_is_reported(chain: Chain) -> None:
    chain.price[STOCK] = (K.wanted_price(85.0), NOW)                            # set at night by whoever has the price key
    rows = K.push_prices("t", {"ACME": Quote(100.0, NOW - 3600)}, 1, NOW + 60)
    assert "from after our last quote" in rows[0]["error"]


def test_a_slow_network_delays_only_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    go, passes = threading.Event(), []
    d = {"test_network": True, "rpc": "u", "oracles": {}, "assets": {}}
    monkeypatch.setattr(K, "DEPLOYMENTS", {"slow": {**d, "chain_id": 1}, "fast": {**d, "chain_id": 2}})
    monkeypatch.setattr(K, "_running", {})
    monkeypatch.setattr(K, "TICK_WAIT", 0.3)
    monkeypatch.setattr(K, "keeper_key", lambda: 1)

    def one(items: list[Any], prices: Any, key: Any) -> dict[str, list[Any]]:
        passes.append(items[0][0])
        if items[0][0] == "slow":
            go.wait(5)
        return {"pushed": [items[0][0]], "loans": [], "allocated": [], "errors": []}
    monkeypatch.setattr(K, "_network_pass", one)
    out = K.tick({})
    assert out["pushed"] == ["fast"] and "slow: still busy" in out["errors"][0]
    assert K.tick({})["pushed"] == ["fast"] and passes.count("slow") == 1       # never two passes at once on one network
    go.set()
    assert sorted(K.tick({})["pushed"]) == ["fast", "slow"]


def test_every_sale_of_a_pass_has_its_own_quote_and_its_own_clock(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    chain.held = {i: {STOCK: 1000 * 10**18} for i in range(3)}
    chain.debt = 80_000 * 10**6
    clock = [NOW]
    monkeypatch.setattr(K.time, "time", lambda: clock[0])
    good = chain.loan

    def slow(url: str, market: str, i: int) -> dict[str, Any]:
        clock[0] = NOW + 400 * i
        return good(url, market, i)
    monkeypatch.setattr(K.rpc, "loan_state", slow)
    rows = K.check_loans("t", 1, live())
    sales = [d for _, d in chain.sent if d[:4] == K.rpc.selector("liquidate(uint256,address,uint256,address,bytes)")]
    assert len(sales) == 3 and len({d[4 + 32 * 12:4 + 32 * 13] for d in sales}) == 3          # each quote's own number
    clock[0] = NOW
    chain.held = {i: {STOCK: 1000 * 10**18} for i in range(4)}
    rows = K.check_loans("t", 1, live())
    assert "liquidate_tx" in rows[2]["sale"] and "no live price" in rows[3]["sale"]["why"][0]  # 1,200 seconds on, the quote is old


def test_a_sale_nobody_answered_for_is_not_made_twice(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    chain.held = {0: {STOCK: 400 * 10**18, COIN: 3 * 10**7}}

    def lost(*a: Any) -> str:
        chain.sent.append((a[3], a[4]))
        raise TimeoutError("read timed out")
    monkeypatch.setattr(K.rpc, "send", lost)
    row = K.check_loans("t", 1, live(), NOW)[0]
    assert "no answer" in row["sale"]["sale"] and len(chain.sent) == 2                          # the call, and one sale


def test_nothing_is_sold_on_a_pushed_price_that_nobody_can_check(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stolen price key walks the stock from 400 to 160 while no quote is in memory (a restart over a weekend)."""
    chain.held = {0: {STOCK: 225 * 10**18, COIN: 10**8}}                                        # 90,000 and 90,000
    chain.debt, chain.ltv = 108_000 * 10**6, 8_571                                              # really 60%
    chain.price[STOCK] = (K.wanted_price(160.0), NOW - 60)
    coin = {"CRYPTO:BTC": Quote(90_000.0, NOW)}
    row = K.check_loans("t", 1, coin, NOW)[0]                                                   # the provider is down too
    assert "no live price" in row["margin_call_held_back"][0] and not chain.sent
    friday = Quote(400.0, NOW - 2 * 86_400)
    monkeypatch.setattr(K.Q, "last_trade", lambda s, now: friday)                               # asked for: Friday's last trade
    row = K.check_loans("t", 1, coin, NOW)[0]
    assert row["margin_call_held_back"] and not chain.sent
    # and a loan that is bad by any price is sold, though nothing was in memory
    chain.price = {STOCK: (K.wanted_price(300.0), NOW - 60), COIN: (K.wanted_price(45_000.0, 8), NOW - 60)}
    friday, chain.ltv = Quote(300.0, NOW - 2 * 86_400), 9_600
    row = K.check_loans("t", 1, {"CRYPTO:BTC": Quote(45_000.0, NOW)}, NOW)[0]
    assert row["margin_call_tx"] and row["sale"]["asset"] == COIN and row["sale"]["liquidate_tx"]


def test_one_failed_request_after_hours_of_walking_the_price_sells_nothing(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    chain.held = {0: {STOCK: 225 * 10**18, COIN: 10**8}}
    chain.debt, chain.ltv = 108_000 * 10**6, 11_800                                             # really 60%
    chain.price[STOCK] = (K.wanted_price(8.0), NOW - 60)                                        # 400 before: ten times this is nothing
    K.check_loans("t", 1, live(400.0), NOW - 600)
    assert not chain.sent
    row = K.check_loans("t", 1, {}, NOW + 86_400 * 3)[0]                                        # no source answers any more
    assert row["margin_call_held_back"] and not chain.sent
    monkeypatch.setattr(K.Q, "_known", {})                                                      # and the service has just started again
    monkeypatch.setattr(K.Q, "closes", lambda market, symbol: Quote({"ACME": 395.0, "BTC": 89_000.0}[symbol], NOW - 90_000))
    row = K.check_loans("t", 1, {}, NOW)[0]
    assert row["margin_call_held_back"] and not chain.sent
    chain.debt = 280_000 * 10**6                                                                # bad even at half as much again
    assert K.check_loans("t", 1, {}, NOW)[0]["margin_call_tx"]


def test_the_last_trade_is_asked_for_once_a_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[set[str]] = []
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setattr(K.Q, "_last", {})
    monkeypatch.setattr(K.Q, "own", lambda s: asked.append(s) or {"ACME": Quote(7.0, 1.0)})
    assert K.Q.last_trade("ACME", 100.0) == K.Q.last_trade("ACME", 150.0) == Quote(7.0, 1.0) and len(asked) == 1
    K.Q.last_trade("ACME", 161.0)
    assert len(asked) == 2


def test_the_last_known_coin_quote_is_used_when_no_exchange_answers() -> None:
    old = {"CRYPTO:BTC": Quote(90_000.0, NOW - 3_600)}
    assert K.price_of({"symbol": "BTC", "market": "CRYPTO"}, old, lambda s, now: None, NOW) == old["CRYPTO:BTC"]


def test_an_oracle_that_refuses_to_answer_does_not_stop_the_keeper(chain: Chain) -> None:
    chain.held = {0: {STOCK: 1, COIN: 10**8}}
    chain.price[COIN] = (K.wanted_price(50_000.0, 8), NOW - 60)
    chain.debt, chain.ltv, chain.dead = 45_000 * 10**6, 9_000, {STOCK}
    row = K.check_loans("t", 1, live(coin=50_000.0), NOW)[0]
    assert row["margin_call_tx"] and row["sale"]["asset"] == COIN and row["sale"]["liquidate_tx"]


def test_a_bad_loan_that_the_chain_calls_healthy_is_said(chain: Chain) -> None:
    chain.held = {0: {COIN: 10**8}}
    chain.debt, chain.ltv = 50_000 * 10**6, 5_555                                               # 90,000 on chain
    row = K.check_loans("t", 1, live(coin=52_000.0), NOW)[0]
    assert "96.2% by the live prices, 55.5% on chain" in row["looks_better_on_chain"] and not chain.sent
    assert "looks_better_on_chain" not in K.check_loans("t", 1, live(coin=52_000.0), NOW + 60)[0]          # every ten minutes
    assert "looks_better_on_chain" not in K.check_loans("t", 1, live(), NOW + 700)[0]
    chain.deadline, chain.ltv = NOW + 86_400, 7_200                                              # called, and on chain not yet to be sold
    assert "looks_better_on_chain" in K.check_loans("t", 1, live(coin=52_000.0), NOW + 1_400)[0]


def test_an_asset_off_the_list_gets_no_benefit_and_a_close_is_never_live(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    held = [{"asset": COIN, "held": 10**8, "price": K.wanted_price(2_000.0, 8), "at": NOW, "fresh": True, "worth": 2_000 * 10**6,
             "counted": 2_000 * 10**6, "last": 2_000 * 10**6, "slippage_bps": 500, "listed": False}]
    old = {"CRYPTO:BTC": Quote(90_000.0, NOW - 80 * 86_400)}
    d = K.DEPLOYMENTS["t"]
    assert K.judge(d, held, old, NOW, USD, lambda s, now: None)[0] == 2_000 * 10**6
    held[0]["listed"] = True
    assert K.judge(d, held, old, NOW, USD, lambda s, now: None)[0] == 135_000 * 10**6
    monkeypatch.setattr(K.Q, "_known", {})
    monkeypatch.setattr(K.Q, "closes", lambda market, symbol: Quote(100.0, NOW + 86_400))
    worth, doubt = K.judge(d, held, {}, NOW, USD, lambda s, now: None)
    assert worth == 150 * 10**6 and doubt


def test_the_price_service_alone_never_waits_for_a_large_move(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    K.DEPLOYMENTS["t"]["push_move"] = 0.1
    assert K.push_prices("t", live(104.0), 1, NOW) == []
    monkeypatch.setenv("CRI_MARKETS_ROLE", "prices")                                            # it can't see that a loan is waiting
    assert [r["symbol"] for r in K.push_prices("t", live(104.0), 1, NOW)] == ["ACME"]


def test_a_sale_after_a_loans_end_is_written_down() -> None:
    fine = {"network": "n", "loan_id": 0, "ltv_bps": 3_787, "past_liquidation_level": False}
    assert not K.acted({"pushed": [], "errors": [], "loans": [fine]})
    assert K.acted({"loans": [{**fine, "sale": {"liquidate_tx": "0x1"}}]}) and K.acted({"errors": ["x"]})


def test_the_test_buyers_approval_is_in_a_block_before_the_sale(monkeypatch: pytest.MonkeyPatch) -> None:
    said: list[str] = []
    answers = iter([None, None, {"status": "0x1"}])
    monkeypatch.setattr(K.rpc, "call", lambda *a: b"\0" * 32)
    monkeypatch.setattr(K.rpc, "send", lambda *a: said.append("sent") or "0xtx")
    monkeypatch.setattr(K.rpc, "request", lambda *a: said.append("asked") or next(answers))
    monkeypatch.setattr(K.time, "sleep", lambda s: None)
    K._ensure_maker_allowance({"rpc": "https://x", "chain_id": 1}, 5, "0x" + "11" * 20, "0x" + "22" * 20, 7)
    assert said == ["sent", "asked", "asked", "asked"]


@pytest.mark.parametrize(("ago", "other", "age"), [
    (100, 0.2, 100), (1_800, 0.2005, 60), (1_800, 0.21, 1_800), (1_800, None, 1_800), (7 * 3_600, 0.2, 7 * 3_600)])
def test_a_quiet_coin_is_current_when_two_exchanges_quote_the_same(monkeypatch: pytest.MonkeyPatch, ago: int, other: float | None, age: int) -> None:
    from datetime import UTC, datetime

    from app.historical_data import crypto_venues
    from app.onchain import quotes as Q
    now = 1_800_000_000.0
    monkeypatch.setattr(crypto_venues, "coinbase_quote", lambda s: {"bid": 0.1999, "ask": 0.2001, "quoted_at": datetime.fromtimestamp(now - ago, UTC).isoformat()})
    monkeypatch.setattr(Q, "second_source", lambda *a: other)
    q = Q.live_coin("XPL", now)
    assert q is not None and q.price == pytest.approx(0.2) and now - q.at == age
