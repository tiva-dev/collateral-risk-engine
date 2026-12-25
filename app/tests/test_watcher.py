"""The live price watcher's decisions and stream parsing (no network)."""

from __future__ import annotations

from app.platform import watcher as W


def _watch() -> W.Watch:
    w = W.Watch(move=0.01, cooldown=60)
    w.load([{"tenant_id": "t1", "loan_id": "L1", "holdings": [{"market": "CRYPTO", "symbol": "BTC", "quantity": 2},
                                                               {"market": "US", "symbol": "AAPL", "quantity": 100}]},
            {"tenant_id": "t1", "loan_id": "L2", "holdings": [{"market": "US", "symbol": "AAPL", "quantity": 10}]}])
    return w


def test_a_fall_past_the_move_rechecks_only_the_loans_holding_it() -> None:
    w = _watch()
    assert w.symbols() == {"CRYPTO": {"BTC"}, "US": {"AAPL"}}
    assert w.price("US", "AAPL", 200.0, 0) == []          # L2's reference set at 200
    assert w.price("CRYPTO", "BTC", 90_000.0, 0) == []     # L1's references set
    assert w.price("CRYPTO", "BTC", 89_500.0, 100) == []   # L1 down 0.5% of 200,000: not yet
    due = w.price("CRYPTO", "BTC", 88_000.0, 101)          # L1 down 2.0% (176,000 + 20,000 of 200,000)
    assert [lw.loan_id for lw, _ in due] == ["L1"] and "down 2.0%" in due[0][1]
    w.checked(due[0][0], 101)
    assert w.price("CRYPTO", "BTC", 87_900.0, 102) == []   # new reference after the check
    due = w.price("US", "AAPL", 196.0, 200)                # AAPL -2%: L2 -2%, L1 -0.9% (cooldown passed)
    assert [lw.loan_id for lw, _ in due] == ["L2"]


def test_a_thinning_order_book_rechecks_the_loans_on_that_coin() -> None:
    w = _watch()
    for i in range(30):
        assert w.book("CRYPTO", "BTC", 5_000_000.0, i) == []
    due = w.book("CRYPTO", "BTC", 1_500_000.0, 100)
    assert [lw.loan_id for lw, _ in due] == ["L1"] and "thinned to 30%" in due[0][1]


def test_reloading_the_watchlist_keeps_references_of_unchanged_loans() -> None:
    w = _watch()
    w.price("US", "AAPL", 200.0, 0)
    w.load([{"tenant_id": "t1", "loan_id": "L2", "holdings": [{"market": "US", "symbol": "AAPL", "quantity": 10}]}])
    assert list(w.loans) == ["t1:L2"] and w.loans["t1:L2"].ref == {("US", "AAPL"): 200.0}


def test_stream_messages() -> None:
    assert W.coinbase_ticker({"type": "ticker", "product_id": "BTC-USD", "price": "94000.5", "best_bid": "94000",
                              "best_ask": "94001"}) == ("BTC", 94000.5, 94000.0, 94001.0, None)
    assert W.coinbase_ticker({"type": "ticker", "product_id": "BTC-EUR", "price": "1"}) is None
    b = W.Book()
    b.apply({"type": "snapshot", "bids": [["100", "2"], ["99", "1"], ["90", "50"]], "asks": [["101", "1"]]})
    assert b.bid_depth() == 100 * 2 + 99 * 1                 # within 2% of the 100.5 mid
    b.apply({"type": "l2update", "changes": [["buy", "100", "0"], ["buy", "99.5", "4"]]})
    assert b.bid_depth() == 99.5 * 4 + 99 * 1
    assert W.alpaca_prices([{"T": "t", "S": "AAPL", "p": 230.1}, {"T": "q", "S": "AAPL", "bp": 230.0, "ap": 230.2},
                            {"T": "success"}]) == [("AAPL", 230.1, None, None, None), ("AAPL", 230.1, 230.0, 230.2, None)]


def test_every_price_is_compared_with_the_loans_current_levels() -> None:
    w = W.Watch(move=0.05, cooldown=60)
    # last check: collateral 1,000,000 for an obligation of 600,000; warning at 650,000 and margin
    # call at 750,000 of obligation for that collateral, i.e. values 923,077 and 800,000.
    from app.product.service import watch_levels
    lv = watch_levels({"collateral_value": 1_000_000, "debt": 600_000, "warning_level": 650_000,
                       "call_threshold": 750_000, "as_of": "2026-12-11"})
    assert round(lv["warning_value"]) == 923_077 and round(lv["call_value"]) == 800_000
    w.load([{"tenant_id": "t", "loan_id": "L", "holdings": [{"market": "CRYPTO", "symbol": "ETH", "quantity": 300}],
             "levels": lv}])
    assert w.price("CRYPTO", "ETH", 3_000.0, 0) == []                 # reference at the check
    assert w.price("CRYPTO", "ETH", 2_800.0, 1) == []                 # value 933,333: above the warning
    due = w.price("CRYPTO", "ETH", 2_760.0, 2)                        # 920,000: past the warning
    assert len(due) == 1 and "past the warning level" in due[0][1]
    assert w.price("CRYPTO", "ETH", 2_750.0, 3) == []                 # still past it: no repeat
    due = w.price("CRYPTO", "ETH", 2_390.0, 4)                        # 796,667: past the margin call
    assert len(due) == 1 and "past the call level" in due[0][1]       # no cooldown for a level
    # the re-check brings new levels (volatility rose: the call level is now higher)
    w.checked(due[0][0], 5, {**lv, "checked_value": 796_667, "call_value": 820_000, "warning_value": 900_000})
    assert w.loans["t:L"].levels["call_value"] == 820_000


def test_kraken_tokenized_ticker() -> None:
    msg = {"channel": "ticker", "type": "update", "data": [{"symbol": "TSLAx/USD", "bid": 354.1, "ask": 354.3, "last": 354.2}]}
    assert W.kraken_ticker(msg) == [("TSLAX", 354.2, 354.1, 354.3, None)]
    assert W.kraken_ticker({"channel": "heartbeat"}) == []


def test_markets_symbols_only_where_the_keeper_runs(monkeypatch):
    """Alpaca allows one live stream per account: an environment without the Markets keeper
    (production) must not subscribe to the on-chain assets' symbols (16 Dec 2026)."""
    from app.onchain import keeper
    from app.platform import watcher as w
    monkeypatch.setattr(keeper, "symbols", lambda: {"AAPL", "TSLA"})
    monkeypatch.delenv("CRI_MARKETS_KEEPER_KEY", raising=False)
    assert w.Watcher._markets_symbols() == set()
    monkeypatch.setattr(keeper, "keeper_key", lambda: 1)
    assert w.Watcher._markets_symbols() == {"AAPL", "TSLA"}


def test_a_price_keeps_the_time_it_was_made_and_a_wide_coin_quote_is_not_used() -> None:
    from datetime import UTC, datetime, timedelta

    from app.onchain.quotes import unix
    w = W.Watcher(None)
    old = datetime.now(UTC) - timedelta(hours=3)
    t = W.coinbase_ticker({"type": "ticker", "product_id": "BTC-USD", "price": "90000", "best_bid": "89990", "best_ask": "90030",
                           "time": old.isoformat().replace("+00:00", "Z")})        # a stream repeats its last ticker at every connection
    assert t
    w.on_price("CRYPTO", *t)
    got = W.onchain_prices(w.quotes)["CRYPTO:BTC"]
    assert got.price == 90_010 and abs(got.at - old.timestamp()) < 1
    w.on_price("CRYPTO", "BTC", 90_000, 50_000, 130_000)
    w.on_price("US", *W.alpaca_prices([{"T": "t", "S": "AAPL", "p": 230.1, "t": "2099-01-01T00:00:00.123456789Z"}])[0])
    prices = W.onchain_prices(w.quotes)
    assert list(prices) == ["AAPL"] and prices["AAPL"].at <= unix(datetime.now(UTC).isoformat())
