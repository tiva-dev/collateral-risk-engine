"""Every tokenized stock (founder, 23 Dec 2026): the registry maps each issuer's token to its stock."""
from __future__ import annotations

import importlib.util
from pathlib import Path

from app.onchain import stocks as S

US = {"NVDA", "META", "SPY", "TSLA", "AAPL", "BRK.B", "GOOGL", "GLD", "COIN"}


def test_every_issuers_naming_maps_to_the_stock():
    is_us = US.__contains__
    assert S.underlying("nvdax", "NVIDIA xStock", is_us) == "NVDA"
    assert S.underlying("NVDAon", "NVIDIA (Ondo Tokenized)", is_us) == "NVDA"
    assert S.underlying("xnvda", "XNVDA", is_us) == "NVDA"
    assert S.underlying("TSLA", "Tesla (Robinhood)", is_us) == "TSLA"
    assert S.underlying("META.d", "Meta dShare", is_us) == "META"
    assert S.underlying("brk.bx", "Berkshire Hathaway xStock", is_us) == "BRK.B"
    assert S.underlying("coinx", "Coinbase xStock", is_us) == "COIN"
    assert S.underlying("xrp", "XRP", is_us) is None            # not a stock, whatever its letters


def test_the_registry_joins_categories_with_every_networks_address(monkeypatch):
    monkeypatch.setenv("COINGECKO_API_KEY", "test")                    # no pacing between calls
    calls = []

    def get(path, params=None):
        calls.append(path)
        if path == "/coins/markets":
            cat = params["category"]
            return {"xstocks-ecosystem": [{"id": "nvidia-xstock"}], "ondo-global-markets": [{"id": "nvidia-ondo"}],
                    "tokenized-stock": [{"id": "nvidia-xstock"}, {"id": "nvidia-ondo"}, {"id": "mystery-token"}]}.get(cat.replace("ondo-tokenized-assets", "ondo-global-markets"), [])
        if path == "/asset_platforms":
            return [{"id": "ethereum", "chain_identifier": 1}, {"id": "x-layer", "chain_identifier": 196},
                    {"id": "solana", "chain_identifier": None}]
        return [{"id": "nvidia-xstock", "symbol": "nvdax", "name": "NVIDIA xStock",
                 "platforms": {"x-layer": "0xaa", "solana": "Xs123", "ethereum": "0xbb"}},
                {"id": "nvidia-ondo", "symbol": "nvdaon", "name": "NVIDIA (Ondo Tokenized Stock)", "platforms": {"ethereum": "0xcc"}},
                {"id": "mystery-token", "symbol": "zzzzzz", "name": "Mystery", "platforms": {"ethereum": "0xdd"}},
                {"id": "bitcoin", "symbol": "btc", "name": "Bitcoin", "platforms": {}}]

    rows = S.registry(US.__contains__, get=get)
    nv = [r for r in rows if r["underlying"] == "NVDA"]
    assert {(r["issuer"], r["network"]) for r in nv} == {("xStocks (Backed)", "x-layer"), ("xStocks (Backed)", "solana"),
                                                         ("xStocks (Backed)", "ethereum"), ("Ondo Global Markets", "ethereum")}
    assert next(r for r in nv if r["network"] == "x-layer")["chain_id"] == 196
    assert next(r for r in nv if r["network"] == "solana")["evm"] is False
    summ = S.summary(rows)
    assert summ["stocks"] == 1 and summ["unmapped"] == ["ZZZZZZ"]


def test_the_stocks_testnet_run_is_recorded_with_morpho_params():
    spec = importlib.util.spec_from_file_location("rs", Path(__file__).resolve().parents[2] / "infra/markets/record_stocks.py")
    rs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rs)
    log = "\n".join([
        "x [arc-testnet]   MARKETSDEPLOY morpho 0x" + "11" * 20,
        "x [arc-testnet]   MARKETSDEPLOY morpho_irm 0x" + "22" * 20,
        "x [arc-testnet]   MARKETSDEPLOY stock_markets 0x" + "33" * 20,
        "x [arc-testnet]   MARKETSDEPLOY xstock NVDAx NVDA 0x" + "44" * 20,
        "x [arc-testnet]   MARKETSDEPLOY stock_market NVDA 0x" + "44" * 20 + " 0x" + "55" * 20,
        "x [bnb-testnet]   MARKETSDEPLOY stock_markets 0x" + "66" * 20,
        "x [bnb-testnet] Error: revert"])
    nets = rs.parse(log)
    assert list(nets) == ["arc-testnet"]                      # a network whose sends failed is not recorded
    assert nets["arc-testnet"]["opened"][0]["symbol"] == "NVDA" and nets["arc-testnet"]["xstocks"]["NVDAx"]["symbol"] == "NVDA"


def test_the_keeper_moves_lombard_stock_feeds_in_steps_and_leaves_chainlink_alone():
    from app.onchain import keeper as K
    d = {"rpc": "x", "stock_markets_opened": [
        {"symbol": "NVDA", "feed": "0xA", "decimals": 18},
        {"symbol": "META", "feed": "0xB", "decimals": 18},
        {"symbol": "SPY", "feed": "0xC", "decimals": 18, "independent": True}]}
    have = {"0xA": (K.wanted_price(100.0, 18, 6), 1000), "0xB": (K.wanted_price(700.0, 18, 6), 1000)}
    out = K.stock_feed_pushes(d, {"NVDA": 200.0, "META": 700.0, "SPY": 600.0}, now=1010, read=lambda rpc, f: have[f])
    assert [(f, sym) for f, _, sym in out] == [("0xA", "NVDA")]          # META unchanged and fresh; SPY is Chainlink's
    assert out[0][1] == int(have["0xA"][0] * 1.24)                        # a doubling, taken a step at a time


def test_keeper_push_stays_inside_the_contracts_window(monkeypatch):
    from app.onchain import keeper as K
    monkeypatch.setitem(K.DEPLOYMENTS, "t", {"rpc": "https://x", "chain_id": 1, "stock_markets": "0x" + "11" * 20})
    monkeypatch.setattr(K, "stock_feed_pushes", lambda d, prices, now: [("0x" + "22" * 20, 700, "META"), ("0x" + "22" * 20, 80, "NVDA")])
    monkeypatch.setattr(K.rpc, "call", lambda rpc, to, data: (75).to_bytes(32, "big") + (125).to_bytes(32, "big"))
    sent = {}
    monkeypatch.setattr(K.rpc, "send", lambda rpc, cid, key, to, data: sent.setdefault("data", data) and "0xabc")
    assert [r["symbol"] for r in K.push_stock_feeds("t", {}, 1)] == ["META", "NVDA"]
    assert sent["data"][-64:-32] == (125).to_bytes(32, "big") and sent["data"][-32:] == (80).to_bytes(32, "big")


def test_keeper_clears_an_answered_call_and_one_old_price_does_not_stop_the_rest(monkeypatch):
    from app.onchain import keeper as K
    monkeypatch.setitem(K.DEPLOYMENTS, "t", {"rpc": "https://x", "chain_id": 1, "market": "0x" + "11" * 20})

    def state(rpc, market, i):
        if i > 1:
            raise RuntimeError("no such loan")
        return {"open": True, "call_deadline": 10, "maturity": 4_000_000_000}

    def call(rpc, to, data):
        if data[:4] == K.rpc.selector("ltvBps(uint256)"):
            if int.from_bytes(data[4:], "big") == 0:
                raise RuntimeError("StaleOracle")
            return (5000).to_bytes(32, "big")
        return b"".join(x.to_bytes(32, "big") for x in (6500, 7500, 5500))

    sent = []
    monkeypatch.setattr(K.rpc, "loan_state", state)
    monkeypatch.setattr(K.rpc, "call", call)
    monkeypatch.setattr(K.rpc, "send", lambda rpc, cid, key, to, data: sent.append(data) or "0xabc")
    out = K.check_loans("t", 1)
    assert "unpriced" in out[0] and out[1]["call_cleared_tx"] == "0xabc"
    assert sent == [K.rpc.selector("refresh(uint256)") + (1).to_bytes(32, "big")]


def test_prices_and_sales_use_different_keys(monkeypatch):
    from app.onchain import keeper as K
    monkeypatch.delenv("CRI_MARKETS_PRICE_KEY", raising=False)
    assert K.price_key({}, 7) == 7                               # deployed before the split
    assert K.price_key({"price_updater": "0x1"}, 7) is None      # never the keeper's key instead
    monkeypatch.setenv("CRI_MARKETS_PRICE_KEY", hex(9))
    assert K.price_key({"price_updater": "0x1"}, 7) == 9


def test_a_big_move_is_pushed_only_as_far_as_the_oracle_allows(monkeypatch):
    from app.onchain import keeper as K
    monkeypatch.setitem(K.DEPLOYMENTS, "t", {"rpc": "https://x", "chain_id": 1, "oracles": {"0xT": "0x" + "33" * 20},
                                             "assets": {"0xT": {"symbol": "TSLA", "decimals": 18}}})
    monkeypatch.setattr(K, "oracle_price", lambda url, o: (K.wanted_price(100.0), 0))
    monkeypatch.setattr(K.rpc, "call", lambda url, to, data: K.wanted_price(85.0).to_bytes(32, "big") + K.wanted_price(115.0).to_bytes(32, "big"))
    sent = []
    monkeypatch.setattr(K.rpc, "send", lambda url, cid, key, to, data: sent.append(data) or "0xabc")
    K.push_prices("t", {"TSLA": 60.0}, 1, now=1.0)
    assert sent[0][4:] == K.wanted_price(85.0).to_bytes(32, "big")
